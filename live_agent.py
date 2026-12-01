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
"""

from __future__ import annotations

import os

_E = os.path.join(os.path.dirname(os.path.abspath(__file__)), "experiments", "high_temperature_hea_qwen35b")
os.environ.setdefault("MATHG_CASES_DIR", os.path.join(_E, "benchmark_v3_1", "cases"))
os.environ.setdefault("MATHG_MAX_PER_DEPLOYMENT", "6")  # must_obey.md 7: at most 6 requests per model in flight

import hashlib  # noqa: E402
import json  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from typing import Any, Callable  # noqa: E402

import focused_search as FS  # noqa: E402
import hypo_loop as H  # noqa: E402
import perpaper_loop as P  # noqa: E402
import websearch as ws  # noqa: E402

Emit = Callable[[dict[str, Any]], None]
AGENT_MODELS = {"gpt-5-mini": "gpt-5-mini_2025-08-07", "gpt-5.4-mini": "gpt-5.4-mini_2026-03-17",
                "gpt-5": "gpt-5_2025-08-07"}
DEFAULT_AGENT = "gpt-5-mini"
_REMAP = {"o3mini": "live", "o3mini_high": "live_high"}


def use_agent_model(name: str) -> None:
    """Point the live model keys at the chosen deployment (o3-mini's settings: no temperature, JSON output)."""
    deployment = AGENT_MODELS[name]
    H.MODELS["live"] = {"deployment": deployment, "token_field": "max_completion_tokens", "temperature": None,
                        "max_out": 20000}
    H.MODELS["live_high"] = {**H.MODELS["live"], "max_out": 40000, "reasoning_effort": "high"}


class LiveFilter(ws.CaseFilter):
    """websearch's paper rules with a date cutoff only: no case paper, family or held-out set to exclude."""

    def __init__(self, cutoff: str) -> None:  # noqa: D107 - the parent needs a benchmark case
        self.case_id, self.cutoff = "LIVE", cutoff
        self.dois, self.title, self.first_author = set(), set(), ""
        self.held_pmcids, self.held_dois, self.held_titles = set(), set(), []

    def case_shingles(self) -> set[int]:
        return set()


class LiveHarness(H.Harness):
    """A Harness without a benchmark case; every model call is reported through emit."""

    def __init__(self, query: str, cutoff: str, emit: Emit) -> None:  # noqa: D107 - no case, no hidden target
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
        self._lock = threading.Lock()

    def ask(self, role: str, model: str, system: str, payload: dict[str, Any], max_out: int | None = None) -> Any:
        started = time.time()
        model = _REMAP.get(model, model)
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
    if role == "critic":
        out = []
        for r in raw.get("reviews") or []:
            if isinstance(r, dict):
                marks = "".join("✓" if isinstance(r.get(c), dict) and r[c].get("pass") is True else "✗"
                                for c in P.CRITERIA)
                out.append(f"{r.get('id', '?')} {marks}")
        return "sound·testable·beyond: " + ", ".join(out)
    if role == "narrow":
        return f"winner {raw.get('winner', '?')}: {str(raw.get('reason', ''))[:160]}"
    return ""


WANTED_CANDIDATES = 6  # broaden the search until there are about 6 usable candidate papers per paper wanted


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
    flt = LiveFilter(h.cutoff)
    reasons: Counter[str] = Counter()
    emit({"type": "stage", "stage": "plan", "text": f"{H.MODELS['live']['deployment']} plans the literature search"})
    plan = FS.make_plan(h)
    emit({"type": "stage", "stage": "search", "text": f"Europe PMC: {len(plan['searches'])} searches"})
    searched, searches = FS.run_searches(plan, flt)
    rows = ws.admit(flt, ws.core_records(searched), reasons)
    for extra in broader_searches(plan, {tuple(x) for x in plan["searches"]}):
        if len(rows) >= WANTED_CANDIDATES * n_papers:
            break
        emit({"type": "stage", "stage": "search", "text": f"only {len(rows)} usable papers so far; broader search: "
                                                           f"{' AND '.join(extra)}"})
        more, log = FS.run_searches({"groups": plan["groups"], "searches": [extra]}, flt)
        searches += log
        new = [x for x in more if x not in rows]
        searched = list(dict.fromkeys(searched + more))
        rows.update(ws.admit(flt, ws.core_records(new), reasons))
    order = ws.bm25_rank(FS.plan_terms(plan["groups"]), rows)
    emit({"type": "stage", "stage": "screen", "text": f"{len(searched)} papers found, {len(rows)} pass the date and "
                                                       f"type rules; gpt-4o screens the best {min(len(order), FS.SCREEN_TOP)}"})
    grades = FS.screen(h, [rows[p] for p in order[:FS.SCREEN_TOP]])
    emit({"type": "stage", "stage": "select", "text": "reading full texts of the most relevant papers"})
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
            "screen_grades": {p: {**grades[p], "title": re.sub(r"<[^>]+>", "", str(rows[p].get("title", ""))),
                                  "date": str(rows[p].get("firstPublicationDate", ""))[:10],
                                  "journal": rows[p].get("journal", "")} for p in order[:FS.SCREEN_TOP]
                              if p in grades}}
    return papers, info


def run(query: str, cutoff: str, n_papers: int, max_rounds: int, emit: Emit,
        agent_model: str = DEFAULT_AGENT) -> dict[str, Any]:
    use_agent_model(agent_model)
    h = LiveHarness(query, cutoff, emit)
    started = time.time()
    papers, retrieval = retrieve(h, n_papers, emit)
    emit({"type": "papers", "papers": [_paper_card(p) for p in papers], "retrieval": {
        k: v for k, v in retrieval.items() if k != "screen_grades"}})
    if not papers:
        raise ValueError("no relevant open-access paper was found before the cutoff; try a broader question or a "
                         "later cutoff")
    emit({"type": "stage", "stage": "loops", "text": f"generate → critique → revise, {len(papers)} papers in parallel"})
    final = P.m_perpaper(h, len(papers), max_rounds, papers=papers)
    pool = {c["label"]: c for c in h.notes.get("pool", [])}
    ranked = h.notes.get("ranking", [])
    swiss = h.notes.get("tournament", {}).get("swiss_points") or []
    rest = sorted((i for i, c in enumerate(h.notes.get("pool", [])) if c["label"] not in ranked),
                  key=lambda i: -(swiss[i] if i < len(swiss) else 0))
    order = ranked + [h.notes["pool"][i]["label"] for i in rest]
    return {"query": query, "cutoff": cutoff, "agent_model": AGENT_MODELS[agent_model], "final": final, "top3": h.notes.get("top3", []),
            "ranked": [pool[label] for label in order if label in pool],
            "papers": [_paper_card(p) for p in papers], "retrieval": retrieval,
            "per_paper": h.notes.get("papers", []), "tournament": h.notes.get("tournament", {}),
            "matches": h.notes.get("matches", []), "summary": h.notes.get("summary", {}),
            "calls": h.calls, "minutes": round((time.time() - started) / 60, 1),
            "cited_evidence": [{"record_id": c, "text": h.seen[c].text[:1500],
                                "source": (h.seen[c].structured or {}).get("title", "")}
                               for c in final.get("supporting_evidence_ids", []) + final.get(
                                   "conflicting_evidence_ids", []) if c in h.seen]}


def _paper_card(p: dict[str, Any]) -> dict[str, Any]:
    return {"pmcid": p["pmcid"], "title": re.sub(r"<[^>]+>", "", str(p.get("title", ""))), "doi": p.get("doi"),
            "date": p.get("date"), "journal": p.get("journal", ""), "first_author": p.get("first_author", ""),
            "grade": p.get("grade"), "why": p.get("why", ""),
            "url": f"https://europepmc.org/article/PMC/{p['pmcid']}"}
