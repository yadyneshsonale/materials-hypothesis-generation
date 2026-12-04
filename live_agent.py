"""Live mode of the per-paper method (loop.md 28): run it on any research question, not only benchmark cases.

The agents and prompts are those of perpaper_loop.py. What differs from the benchmark runs:
- retrieval is live: o3-mini plans the searches, Europe PMC finds open-access full-text research articles published
  before the knowledge cutoff (two date sources, no preprints or reviews), gpt-4o screens titles and abstracts, and
  the most relevant papers (one per first author) are read in full; there is no co-citation expansion;
- there is no hidden paper, so no identity or family exclusion and no answer-key guard;
- the agent model is selectable: TRAPI retired o3-mini (the benchmark's agent model) after 2026-11-20, so the agents
  that used o3-mini (search plan, generator, critic, tournament) run on AGENT_MODELS[agent_model]; the critic and the
  tournament keep their high reasoning effort. gpt-4o still screens. These models were trained on later data than
  o3-mini, so with an early cutoff they may already know later results: live runs are not leakage-controlled.

Every model call is recorded as an event (role, model, paper, short summary, output) for the interface
(live_server.py).

Production mode (run(..., cutoff=None); the public site, public_app/): there is no knowledge cutoff. Papers up to
today are searched, a paper needs no second (Crossref) date, the prompts lose their cutoff wording, gpt-6.1-terra runs
every agent but the screen (gpt-6.1-sol if a terra call fails) and gpt-5.4-mini screens (gpt-4o as its fallback).
"""

from __future__ import annotations

import os

_E = os.path.join(os.path.dirname(os.path.abspath(__file__)), "experiments", "high_temperature_hea_qwen35b")
os.environ.setdefault("MATHG_CASES_DIR", os.path.join(_E, "benchmark_v3_1", "cases"))
os.environ.setdefault("MATHG_MAX_PER_DEPLOYMENT", "6")  # must_obey.md 7: at most 6 requests per model in flight

import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import html  # noqa: E402
import json  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from typing import Any, Callable  # noqa: E402

import focused_search as FS  # noqa: E402
import hypo_loop as H  # noqa: E402
import llm_client as lc  # noqa: E402
import m2_pipeline as M2  # noqa: E402
import perpaper_loop as P  # noqa: E402
import websearch as ws  # noqa: E402

Emit = Callable[[dict[str, Any]], None]
AGENT_MODELS = {"gpt-5-mini": "gpt-5-mini_2025-08-07", "gpt-5.4-mini": "gpt-5.4-mini_2026-03-17",
                "gpt-5": "gpt-5_2025-08-07"}
DEFAULT_AGENT = "gpt-5-mini"
_REMAP = {"o3mini": "live", "o3mini_high": "live_high"}
# Production: the most parallel strong model of a burst probe (2026-11-21: 72/72 calls OK with up to 24 at once on
# each of gcr/shared and redmond/interactive, about 24 s each; gpt-6.1-sol was refused on redmond and took 68 s).
PROD_MAIN, PROD_FALLBACK, PROD_SCREEN = M2.PROD_MAIN, M2.PROD_FALLBACK, M2.SCREEN_DEPLOY
PROD_CRITIC = M2.CRITIC_DEPLOY
_PROD_REMAP = {**_REMAP, FS.SCREEN_MODEL: "screen"}
_FALLBACK = {"live": "live_fb", "live_high": "live_high_fb", "screen": "4o", "critic_ds": "critic_fb"}
_CUTOFF_TEXT = (  # production prompts: the method's cutoff sentences, without the cutoff
    (" Use only knowledge from before the knowledge cutoff; never claim knowledge of later work.", ""),
    ("a research question with a knowledge cutoff, ONE earlier paper", "a research question, ONE published paper"),
    ("Use only the question and materials-science knowledge from before the knowledge cutoff.",
     "Use the question and your materials-science knowledge."),
)


def use_agent_model(name: str) -> None:
    """Point the live model keys at the chosen deployment (o3-mini's settings: no temperature, JSON output)."""
    deployment = AGENT_MODELS[name]
    H.MODELS["live"] = {"deployment": deployment, "token_field": "max_completion_tokens", "temperature": None,
                        "max_out": 20000}
    H.MODELS["live_high"] = {**H.MODELS["live"], "max_out": 40000, "reasoning_effort": "high"}


def use_production_models() -> None:
    """Production keys: terra for agents, sol as fallback, DeepSeek-V4-Pro for critic (grok fallback),
    gpt-5.4-mini for screen."""
    M2.register_m2_models()


def decutoff(system: str) -> str:
    for old, new in _CUTOFF_TEXT:
        system = system.replace(old, new)
    return system


class LiveFilter(ws.CaseFilter):
    """websearch's paper rules with a date cutoff only: no case paper, family or held-out set to exclude. In
    production a paper needs no Crossref record (only Crossref's type rules apply when there is one)."""

    def __init__(self, cutoff: str, production: bool = False) -> None:  # noqa: D107 - the parent needs a case
        self.case_id, self.cutoff, self.production = "LIVE", cutoff, production
        self.dois, self.title, self.first_author = set(), set(), ""
        self.held_pmcids, self.held_dois, self.held_titles = set(), set(), []

    def case_shingles(self) -> set[int]:
        return set()

    def check_crossref(self, work: dict[str, Any] | None) -> str | None:
        if not self.production:
            return super().check_crossref(work)
        if work and str(work.get("type") or "").lower() in ws.BAD_CROSSREF_TYPES:
            return "excluded_type_crossref"
        return None


class LiveHarness(H.Harness):
    """A Harness without a benchmark case; every model call is reported through emit."""

    def __init__(self, query: str, cutoff: str, emit: Emit, production: bool = False) -> None:  # noqa: D107
        self.case = {"paper_id": "LIVE", "publication_date": cutoff, "queries": {}}
        self.level, self.sample = "live", 1
        self.query, self.cutoff = query, cutoff
        self.trace, self.models, self.seen, self.notes = [], {}, {}, {}
        self.source = "web"
        self._forbidden: list[str] = []
        self.rng = random.Random(int(hashlib.sha1(query.encode()).hexdigest()[:8], 16))
        self.full_log = True
        self.kg_excluded: set[str] = set()
        self.emit = emit
        self.calls = 0
        self.production = production
        self.tokens = {"prompt": 0, "completion": 0, "calls": 0}
        self._lock = threading.Lock()
        self._context_sent: set[str] = set()

    def _count(self, usage: dict[str, Any]) -> None:
        with self._lock:
            self.tokens["prompt"] += int(usage.get("prompt_tokens") or 0)
            self.tokens["completion"] += int(usage.get("completion_tokens") or 0)
            self.tokens["calls"] += 1

    def _report_context(self, payload: dict[str, Any]) -> None:
        """Once per paper, the context its generator and critic read: the paper's passages and the background."""
        paper = _paper_of(payload)
        if not paper or "background" not in payload:
            return
        with self._lock:
            if paper in self._context_sent:
                return
            self._context_sent.add(paper)
        self.emit({"type": "context", "paper": paper, "paper_passages": payload.get("paper") or [],
                   "background": payload.get("background") or []})

    def ask(self, role: str, model: str, system: str, payload: dict[str, Any], max_out: int | None = None) -> Any:
        started = time.time()
        if role.startswith("generator"):
            self._report_context(payload)
        if self.production:
            model = _PROD_REMAP.get(model, model)
            system = decutoff(system)
            payload = {k: v for k, v in payload.items() if k != "knowledge_cutoff"}
        else:
            model = _REMAP.get(model, model)
        with lc.usage_sink(self._count):
            try:
                raw = super().ask(role, model, system, payload, max_out)
            except lc.TrapiBlocked:
                raise
            except lc.LLMError as error:
                if not (self.production and model in _FALLBACK):
                    raise
                self.emit({"type": "stage", "stage": "fallback", "text": f"{role}: {H.MODELS[model]['deployment']} "
                           f"failed ({type(error).__name__}); retrying on {H.MODELS[_FALLBACK[model]]['deployment']}"})
                model = _FALLBACK[model]
                raw = super().ask(role, model, system, payload, max_out)
        with self._lock:
            self.calls += 1
            n = self.calls
        self.emit({"type": "call", "n": n, "role": role, "model": H.MODELS[model]["deployment"]
                   + (" (high effort)" if H.MODELS[model].get("reasoning_effort") == "high" else ""),
                   "paper": _paper_of(payload), "seconds": round(time.time() - started, 1),
                   "summary": summarise(role, payload, raw), "input": _clip_input(payload),
                   "output": raw, "system": system})
        return raw


def _paper_of(payload: dict[str, Any]) -> str | None:
    items = payload.get("paper") or []
    if items and isinstance(items[0], dict):
        return str(items[0].get("record_id", "")).split("::")[0] or None
    return None


def _clip_input(payload: dict[str, Any]) -> dict[str, Any]:
    """The call's input, with long lists (paper passages, background, papers to screen) shortened for display."""
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, list) and len(json.dumps(value, ensure_ascii=False)) > 3000:
            out[key] = [*value[:2], f"... {len(value) - 2} more items ({len(json.dumps(value)) // 1000}k characters)"]
        else:
            out[key] = value
    return out


def summarise(role: str, payload: dict[str, Any], raw: Any) -> str:
    raw = raw if isinstance(raw, dict) else {}
    if role.startswith("search_planner"):
        return f"{len(raw.get('groups') or {})} concept groups, {len(raw.get('searches') or [])} searches"
    if role.startswith("screener"):
        grades = Counter(int(g.get("grade", 0)) for g in raw.get("grades") or [] if isinstance(g, dict))
        return "grades " + ", ".join(f"{k}: {grades[k]}" for k in (3, 2, 1, 0))
    if role.startswith("generator"):
        hyps = raw.get("hypotheses") or []
        return f"{len(hyps)} hypotheses: " + " | ".join(str(x.get("intervention", ""))[:90] for x in hyps
                                                         if isinstance(x, dict))
    if role == "critic" or role == "critic_synth":
        out = []
        for r in raw.get("reviews") or []:
            if isinstance(r, dict):
                marks = "".join("✓" if isinstance(r.get(c), dict) and r[c].get("pass") is True else "✗"
                                for c in P.CRITERIA)
                out.append(f"{r.get('id', '?')} {marks}")
        return "sound·testable·beyond: " + ", ".join(out)
    if role == "narrow":
        return f"winner {raw.get('winner', '?')}: {str(raw.get('reason', ''))[:160]}"
    if role == "existing_solutions":
        return f"already_solved={bool(raw.get('already_solved'))}, {len(raw.get('known_solutions') or [])} known solutions"
    if role.startswith("synthesizer"):
        hyps = raw.get("hypotheses") or []
        return f"{len(hyps)} cross-paper hypotheses"
    if role == "novelty_query":
        return "queries: " + " | ".join(str(q) for q in (raw.get("queries") or [])[:3])
    if role == "novelty_verify":
        return f"{raw.get('status', '?')}: {str(raw.get('summary', ''))[:150]}"
    if role == "final_enricher":
        return f"multi-paper basis ({len(raw.get('papers_cited') or [])} papers cited)"
    return ""


WANTED_CANDIDATES = 6  # broaden the search until there are about 6 usable candidate papers per paper wanted
THREADS = 8  # Europe PMC answers a search in about 20 s and a full text in a few seconds: searches, full-text
# downloads and screening batches run in parallel (results are combined in the sequential order, so they are the same)


def _one_search(plan: dict[str, Any], names: list[str], flt: ws.CaseFilter) -> tuple[list[str], dict[str, Any]]:
    """focused_search.run_searches for one search."""
    tried = names
    result = ws.search(FS.query_for(plan["groups"], tried, flt.cutoff), FS.SEARCH_LIMIT, core=True)
    if result["hit_count"] < FS.MIN_HITS and len(names) == 3:
        tried = names[:2]
        result = ws.search(FS.query_for(plan["groups"], tried, flt.cutoff), FS.SEARCH_LIMIT, core=True)
    log = {"groups": tried, "requested": names, "query": result["query"], "hit_count": result["hit_count"],
           "fetched": result["fetched"], "searched_at": result["searched_at"]}
    return [r["pmcid"] for r in result["rows"] if r.get("pmcid")], log


def run_searches(plan: dict[str, Any], flt: ws.CaseFilter) -> tuple[list[str], list[dict[str, Any]]]:
    """focused_search.run_searches with the searches in parallel."""
    with ThreadPoolExecutor(THREADS) as ex:
        results = list(ex.map(lambda names: _one_search(plan, names, flt), plan["searches"]))
    return list(dict.fromkeys(p for ids, _ in results for p in ids)), [log for _, log in results]


def screen(h: LiveHarness, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """focused_search.screen (same shuffle, batches and grading) with the batches in parallel."""
    rows = list(rows)
    h.rng.shuffle(rows)
    batches = [rows[i:i + FS.SCREEN_BATCH] for i in range(0, len(rows), FS.SCREEN_BATCH)]

    def grade(batch: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        items = [{"id": n + 1, "title": re.sub(r"<[^>]+>", "", str(r.get("title", ""))),
                  "abstract": str(r.get("abstractText", ""))[:FS.ABSTRACT_CHARS]} for n, r in enumerate(batch)]
        raw = h.ask("screener", FS.SCREEN_MODEL, FS.SCREEN_SYSTEM, {"question": h.query, "papers": items},
                    max_out=4000)
        graded = FS._grades(raw, [i["id"] for i in items])
        return {r["pmcid"]: graded.get(n + 1, {"grade": 0, "why": "ungraded"}) for n, r in enumerate(batch)}

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(THREADS) as ex:
        for part in ex.map(grade, batches):
            out.update(part)
    return out


def prefetch(rows: dict[str, dict[str, Any]], grades: dict[str, dict[str, Any]], order: list[str], n: int) -> None:
    """Download and parse, in parallel, the full texts focused_search.select will read first (it reads them from the
    cache): the n best candidates in its order."""
    rank = {p: i for i, p in enumerate(order)}
    first = sorted((p for p in grades if grades[p]["grade"] >= FS.KEEP_GRADE and p in rows),
                   key=lambda p: (-grades[p]["grade"], rank.get(p, len(rank)), p))[:n]
    with ThreadPoolExecutor(THREADS) as ex:
        list(ex.map(ws.parsed_paper, first))


def broader_searches(plan: dict[str, Any], done: set[tuple[str, ...]]) -> list[list[str]]:
    """Looser searches when the planned ones find too little (the benchmark added a stored corpus instead): each
    material group with each other group, then each material group alone, then each pair of other groups."""
    names = list(plan["groups"])
    anchors = [n for n in names if "material" in n] or names[:1]
    others = [n for n in names if n not in anchors]
    out = [[a, o] for a in anchors for o in others] + [[a] for a in anchors] + \
          [[x, y] for i, x in enumerate(others) for y in others[i + 1:]]
    return [x for x in out if tuple(x) not in done]


def retrieve(h: LiveHarness, n_papers: int, emit: Emit) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    flt = LiveFilter(h.cutoff, h.production)
    reasons: Counter[str] = Counter()
    planner = H.MODELS["live"]["deployment"]
    screener = H.MODELS["screen" if h.production else FS.SCREEN_MODEL]["deployment"]
    emit({"type": "stage", "stage": "plan", "text": f"{planner} plans the literature search"})
    plan = FS.make_plan(h)
    emit({"type": "stage", "stage": "search", "text": f"Europe PMC: {len(plan['searches'])} searches in parallel"})
    searched, searches = run_searches(plan, flt)
    rows = ws.admit(flt, ws.core_records(searched), reasons)
    extras = broader_searches(plan, {tuple(x) for x in plan["searches"]})
    while extras and len(rows) < WANTED_CANDIDATES * n_papers:
        batch, extras = extras[:THREADS], extras[THREADS:]
        emit({"type": "stage", "stage": "search", "text": f"only {len(rows)} usable papers so far; {len(batch)} "
                                                           "broader searches: " + "; ".join(" AND ".join(x)
                                                                                            for x in batch)})
        more, log = run_searches({"groups": plan["groups"], "searches": batch}, flt)
        searches += log
        new = [x for x in more if x not in rows]
        searched = list(dict.fromkeys(searched + more))
        rows.update(ws.admit(flt, ws.core_records(new), reasons))
    order = ws.bm25_rank(FS.plan_terms(plan["groups"]), rows)
    rules = "type rules" if h.production else "date and type rules"
    emit({"type": "stage", "stage": "screen", "text": f"{len(searched)} papers found, {len(rows)} pass the {rules}; "
                                                       f"{screener} screens the best {min(len(order), FS.SCREEN_TOP)}"})
    grades = screen(h, [rows[p] for p in order[:FS.SCREEN_TOP]])
    emit({"type": "stage", "stage": "select", "text": "reading full texts of the most relevant papers"})
    prefetch(rows, grades, order, 3 * n_papers)
    chosen = FS.select(flt, rows, grades, order, 3 * n_papers, "live", reasons)
    papers, authors = [], set()
    for paper in chosen:  # perpaper_loop.select_papers: by grade, one per first author
        author = str(paper.get("first_author") or paper["pmcid"]).lower()
        if author not in authors:
            papers.append(paper)
            authors.add(author)
        if len(papers) >= n_papers:
            break
    info = {"plan": plan, "searches": searches, "found": len(searched), "admitted": len(rows),
            "screened": len(grades), "relevant": sum(g["grade"] >= FS.KEEP_GRADE for g in grades.values()),
            "rejected": dict(reasons),
            "screen_grades": {p: {**grades[p], "title": clean_title(rows[p].get("title")),
                                  "date": str(rows[p].get("firstPublicationDate", ""))[:10],
                                  "journal": rows[p].get("journal", "")} for p in order[:FS.SCREEN_TOP]
                              if p in grades}}
    return papers, info


def run(query: str, cutoff: str | None, n_papers: int, max_rounds: int, emit: Emit,
        agent_model: str = DEFAULT_AGENT) -> dict[str, Any]:
    """One live run. cutoff=None is production: no knowledge cutoff (papers up to today) and the production models
    (use_production_models must have been called once by the server)."""
    production = cutoff is None
    if production:
        cutoff = (dt.date.today() + dt.timedelta(days=1)).isoformat()  # every date rule then admits up to today
    else:
        use_agent_model(agent_model)
    h = LiveHarness(query, cutoff, emit, production)
    started = time.time()
    papers, retrieval = retrieve(h, n_papers, emit)
    emit({"type": "papers", "papers": [_paper_card(p) for p in papers], "retrieval": {
        k: v for k, v in retrieval.items() if k != "screen_grades"}})
    if not papers:
        raise ValueError("no relevant open-access paper was found; try a broader question" if production else
                         "no relevant open-access paper was found before the cutoff; try a broader question or a "
                         "later cutoff")
    if production:
        final, m2_report = M2.run_m2(h, papers, max_rounds=max_rounds, flt=None, cutoff=None, emit=emit)
    else:
        emit({"type": "stage", "stage": "loops", "text": f"generate → critique → revise, {len(papers)} papers in parallel"})
        final = P.m_perpaper(h, len(papers), max_rounds, papers=papers)
        m2_report = None
    pool = {c["label"]: c for c in h.notes.get("pool", [])}
    ranked = h.notes.get("ranking", [])
    swiss = h.notes.get("tournament", {}).get("swiss_points") or []
    rest = sorted((i for i, c in enumerate(h.notes.get("pool", [])) if c["label"] not in ranked),
                  key=lambda i: -(swiss[i] if i < len(swiss) else 0))
    order = ranked + [h.notes["pool"][i]["label"] for i in rest]
    ranked_list = [pool[label] for label in order if label in pool]
    if production and h.notes.get("top3"):
        top0 = h.notes["top3"][0]
        ranked_list = [top0] + [c for c in ranked_list if c["label"] != top0["label"]]
    return {"query": query, "cutoff": None if production else cutoff, "production": production,
            "agent_model": H.MODELS["live"]["deployment"],
            "models": {"agents": H.MODELS["live"]["deployment"],
                       "critic": M2.CRITIC_DEPLOY if production else H.MODELS["live_high"]["deployment"],
                       "screen": H.MODELS["screen" if production else FS.SCREEN_MODEL]["deployment"]},
            "final": final, "m2_report": m2_report, "top3": h.notes.get("top3", []),
            "ranked": ranked_list,
            "papers": [_paper_card(p) for p in papers], "retrieval": retrieval,
            "per_paper": h.notes.get("papers", []), "tournament": h.notes.get("tournament", {}),
            "matches": h.notes.get("matches", []), "summary": h.notes.get("summary", {}),
            "calls": h.calls, "tokens": dict(h.tokens), "minutes": round((time.time() - started) / 60, 1),
            "cited_evidence": [{"record_id": c, "text": h.seen[c].text[:1500],
                                "source": (h.seen[c].structured or {}).get("title", "")}
                               for c in dict.fromkeys(final.get("supporting_evidence_ids", []) + final.get(
                                   "conflicting_evidence_ids", [])) if c in h.seen]}


def clean_title(title: Any) -> str:
    """A display title: Europe PMC titles carry tags, sometimes HTML-escaped (&lt;sub&gt;)."""
    return re.sub(r"<[^>]+>", "", html.unescape(str(title or "")))


def _paper_card(p: dict[str, Any]) -> dict[str, Any]:
    return {"pmcid": p["pmcid"], "title": clean_title(p.get("title")), "doi": p.get("doi"),
            "date": p.get("date"), "journal": p.get("journal", ""), "first_author": p.get("first_author", ""),
            "grade": p.get("grade"), "why": p.get("why", ""),
            "url": f"https://europepmc.org/article/PMC/{p['pmcid']}"}
