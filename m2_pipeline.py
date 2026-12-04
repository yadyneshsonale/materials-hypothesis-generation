"""M2 pipeline: per-paper + 2-3 paper cross-paper synthesis, non-GPT critic (DeepSeek-V4-Pro), novelty verification
(Europe PMC + OpenAlex) and Supervisor 0-6 final enrichment (existing solutions, multi-paper scientific basis,
experimental approach, validity protocol & pitfalls, literature-anchored uncertainty).

Works in both:
- controlled/benchmark mode (cutoff is an ISO date and flt is a websearch.CaseFilter: all novelty searches are
  date-filtered before cutoff and exclude the case paper and held-out set);
- production mode (cutoff=None, flt=None: open literature up to today).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import citegraph as cg
import hypo_loop as H
import llm_client as lc
import loop_methods as LM
import perpaper_loop as P
import websearch as ws
from temporal_hypothesis_benchmark import RetrievalRecord

Emit = Callable[[dict[str, Any]], None]

PROD_MAIN = "gpt-6.1-terra_2026-10-26"
PROD_FALLBACK = "gpt-6.1-sol_2026-09-29"
CRITIC_DEPLOY = "grok-4-20-reasoning_1"
CRITIC_FALLBACK = "DeepSeek-V4-Pro_2026-04-23"
SCREEN_DEPLOY = "gpt-5.4-mini_2026-03-17"


def register_m2_models() -> None:
    """Register M2 deployments on H.MODELS: gpt-6.1-terra for generation/synthesis/tournament, grok-4-20-reasoning_1
    (non-GPT reasoning model, independent of both GPT and DeepSeek) for critique & novelty verification with
    DeepSeek-V4-Pro fallback, gpt-5.4-mini for screening."""
    base = {"token_field": "max_completion_tokens", "temperature": None, "max_out": 20000}
    H.MODELS["live"] = {**base, "deployment": PROD_MAIN}
    H.MODELS["live_high"] = {**base, "deployment": PROD_MAIN, "max_out": 40000, "reasoning_effort": "high"}
    H.MODELS["live_fb"] = {**base, "deployment": PROD_FALLBACK}
    H.MODELS["live_high_fb"] = {**H.MODELS["live_fb"], "max_out": 40000, "reasoning_effort": "high"}
    H.MODELS["critic_ds"] = {"deployment": CRITIC_DEPLOY, "token_field": "max_tokens", "temperature": 0.2,
                             "max_out": 8000}
    H.MODELS["critic_fb"] = {"deployment": CRITIC_FALLBACK, "token_field": "max_tokens", "temperature": 0.2,
                             "max_out": 8000}
    H.MODELS["screen"] = {**base, "deployment": SCREEN_DEPLOY, "max_out": 8000, "reasoning_effort": "low"}


# ---------------------------------------------------------------- prompts

EXISTING_SYSTEM = (
    "You are a senior materials scientist summarizing what the retrieved literature ALREADY reports for a research "
    "question, before proposing any new hypothesis.\n"
    "You receive the research question and summaries (title, abstract, and key excerpts) of the retrieved papers, "
    "each labelled P1, P2, ...\n"
    "1. Decide whether the retrieved papers ALREADY directly solve the question's stated target/constraints "
    "(already_solved: true/false).\n"
    "2. Write a concise 2-4 sentence summary of the state of the art in these papers.\n"
    "3. List up to 5 concrete existing solutions/approaches already reported in these papers, citing their paper "
    "label (e.g. P1), the reported outcome (with numbers if stated), and remaining limitations.\n"
    "Only report what is actually in the supplied papers; do not invent findings.\n"
    'Return JSON {"already_solved": bool, "summary": str, "known_solutions": '
    '[{"paper": "P1", "pmcid": str, "solution": str, "outcome": str, "limitations": str}]}.'
)

CRITIC_SYSTEM_M2 = (
    "You are a demanding senior materials scientist reviewing research hypotheses derived from one or more papers. "
    "You receive the source paper(s) (passages with record IDs), background knowledge (teaching-text passages and "
    "knowledge-graph statistics, with record IDs) and the hypotheses. Most first drafts have at least one real flaw; "
    "your job is to find it, not to approve.\n\n"
    "First, list what the paper(s) already did (materials, interventions, conditions), what it reported (main results "
    "and mechanisms), and what it proposes as future work.\n"
    "Then judge each hypothesis on three criteria, independently:\n"
    "1. \"sound\": fails if it contradicts the paper's data or established materials science; if the mechanism is "
    "generic (would read the same for almost any alloy) rather than specific to this material system and regime; "
    "if the predicted direction does not follow from the mechanism; or if a key physical assumption is unsupported. "
    "Do NOT fail \"sound\" merely because the exact target value or new composition has not yet been measured in the "
    "source paper, as long as the physical mechanism is grounded and the target is framed as a testable prediction.\n"
    "2. \"testable\": fails if the proposed intervention or conditions are too vague to execute, if the experiment "
    "lacks a matched control or baseline, if it cannot separate the proposed mechanism from obvious confounders "
    "(such as grain size, texture, interstitial contamination, or phase-path mismatch), or if the decision criterion "
    "has no explicit threshold or comparison.\n"
    "3. \"beyond_paper\": fails if the hypothesis matches anything on your list of what the source paper(s) already "
    "did, reported, or proposed as future work; if it only tweaks a parameter without a new mechanistic reason; or "
    "if it is a standard textbook remedy with no specific reason drawn from the paper(s).\n"
    "Pass a criterion only when you can state concretely why it holds. When a criterion fails, quote the relevant "
    "passage if there is one and give one concrete fix.\n"
    'Return JSON {"paper_did": [str], "paper_reported": [str], "paper_proposed": [str], "reviews": '
    '[{"id": "H1", "sound": {"pass": bool, "reason": str}, "testable": {"pass": bool, "reason": str}, '
    '"beyond_paper": {"pass": bool, "reason": str}, "evidence_quote": str, "fix": str}]}.'
)

SYNTH_SYSTEM = (
    "You are a senior materials scientist synthesizing CROSS-PAPER research hypotheses. You receive a research "
    "question, the best accepted single-paper hypotheses from several distinct papers, and summaries/key passages "
    "of those papers (with record IDs).\n\n"
    "Write up to 2 genuinely multi-paper hypotheses that combine complementary mechanisms, composition strategies, "
    "or processing routes from 2 or 3 DIFFERENT papers to solve the research question better than any single paper "
    "alone.\n"
    "- Each hypothesis MUST draw specific, non-trivial insights from at least 2 different papers and cite record IDs "
    "from multiple papers.\n"
    "- Do NOT merely concatenate two unrelated ideas or produce a vague average: explain the physical synergy or "
    "trade-off resolution between the insights from Paper A and Paper B (and optionally Paper C).\n"
    "- Stay concrete (specific compositions, temperatures, processing steps, controls) and physically sound.\n"
    "- If no genuine synergy exists across the supplied papers, return an empty list [].\n"
    'Return JSON {"hypotheses": [ ... each with all standard fields: ' + P._ITEM[:-1]
    + ',\n  "source_papers": ["PMC...", "PMC..."]\n} ]}.'
)

NOVELTY_QUERY_SYSTEM = (
    "You write 2 or 3 short, precise literature-search queries to check whether a proposed materials-science "
    "hypothesis (specific composition, coating, processing route, or mechanism) has ALREADY been reported in "
    "published literature.\n"
    "Each query should be 2 to 6 key technical terms (exact alloy composition/family + key intervention/property), "
    "plain words without boolean operators.\n"
    'Return JSON {"queries": ["query 1", "query 2"]}.'
)

NOVELTY_VERIFY_SYSTEM = (
    "You are a strict materials-science novelty auditor. You receive a proposed hypothesis and a list of existing "
    "published papers (titles, dates, abstracts) found by targeted literature search and initial retrieval.\n"
    "Classify the proposed hypothesis as one of:\n"
    "- \"already_reported\": an existing paper already tests or reports essentially the same composition/intervention "
    "for the same target property (not novel).\n"
    "- \"partially_reported\": closely related work exists (e.g., same alloy family or same treatment on a similar "
    "system), leaving a clear, specific gap that the proposal addresses.\n"
    "- \"novel\": none of the found papers report this combination of material, intervention, and mechanism.\n"
    "List up to 4 closest prior papers (title, year, identifier) and explain concisely how the proposal overlaps "
    "with or differs from them.\n"
    'Return JSON {"status": "novel" | "partially_reported" | "already_reported", "summary": str, '
    '"closest_prior_work": [{"title": str, "year": str, "id": str, "relation": str}], '
    '"matching_paper": {"title": str, "year": str, "id": str, "what_it_did": str} | null}.'
)

ENRICH_SYSTEM = (
    "You are a senior materials scientist preparing the final, publication-grade research plan for ONE winning "
    "hypothesis. You receive the research question, the winning hypothesis, its novelty-check result, and "
    "excerpts from ALL retrieved papers (labelled P1, P2, ... with record IDs).\n\n"
    "Produce four rigorous, concrete sections grounded across MULTIPLE retrieved papers (not just the single seed "
    "paper):\n"
    "1. \"scientific_basis\": A clear, thorough scientific justification synthesizing physical mechanisms, "
    "quantitative trends, and supporting/conflicting evidence across MULTIPLE retrieved papers. Cite papers inline "
    "as [P1], [P3], etc., and include exact record IDs in supporting_evidence_ids / conflicting_evidence_ids.\n"
    "2. \"experimental_approach\": A concrete, step-by-step experimental (or computational + experimental) workflow "
    "to prepare, characterize, and test the proposed solution against appropriate baselines.\n"
    "3. \"validity_protocol\": Strict experimental and analytical rules required to guarantee validity and clean "
    "interpretation, PLUS well-known procedural flaws and common mistakes to avoid in this material system (e.g., "
    "oxygen/interstitial contamination, incipient melting, confounding grain size or texture with chemistry, "
    "phase-path mismatch, insufficient replicates).\n"
    "4. \"quantified_uncertainty\": Quantified approximations and expected uncertainty ranges anchored to numbers "
    "reported in analogous systems from the retrieved papers (cite which paper each bound comes from), explicitly "
    "distinguishing (a) literature-anchored estimates/ranges from (b) genuinely unquantifiable unknowns that require "
    "pilot measurement. Never invent fake precision.\n"
    "5. \"concrete_prediction\": A sharp, measurable expected outcome (direction + literature-anchored range where "
    "possible, not a vague restatement of the hypothesis).\n\n"
    'Return JSON {"scientific_basis": str, "papers_cited": ["P1", ...], '
    '"supporting_evidence_ids": [str], "conflicting_evidence_ids": [str], '
    '"experimental_approach": {"overview": str, "steps": [{"step": str, "details": str, "measurements": [str]}]}, '
    '"validity_protocol": {"strict_rules": [str], "common_pitfalls": [{"pitfall": str, "how_to_avoid": str}]}, '
    '"quantified_uncertainty": {"anchored_estimates": [{"quantity": str, "expected_range": str, "basis": str}], '
    '"unquantifiable_unknowns": [str]}, "concrete_prediction": str}.'
)


# ---------------------------------------------------------------- helpers

def _clean_title(title: Any) -> str:
    import html
    return re.sub(r"<[^>]+>", "", html.unescape(str(title or "")))


def _paper_digest(paper: dict[str, Any], idx: int, max_chars: int = 2400) -> tuple[dict[str, Any], list[RetrievalRecord]]:
    """Compact digest of one paper (title, date, first & conclusion passages) plus its RetrievalRecords."""
    recs = P.paper_text(paper, budget=12000)
    picked: list[RetrievalRecord] = []
    if recs:
        picked.append(recs[0])
        for r in recs[1:]:
            if re.search(r"conclu|discuss|result|abstract|summary", str(r.kind), re.I):
                picked.append(r)
                if sum(len(x.text) for x in picked) >= max_chars:
                    break
        if len(picked) < 2 and len(recs) > 1:
            picked.append(recs[-1])
    excerpt = "\n".join(f"[{r.record_id}] {' '.join(r.text.split())[:700]}" for r in picked)[:max_chars]
    digest = {"label": f"P{idx + 1}", "pmcid": paper["pmcid"], "title": _clean_title(paper.get("title")),
              "date": paper.get("date", ""), "journal": paper.get("journal", ""), "excerpt": excerpt}
    return digest, picked


def _emit(emit: Emit | None, event: dict[str, Any]) -> None:
    if emit is not None:
        emit(event)


def _ask_critic(h: H.Harness, role: str, system: str, payload: dict[str, Any], max_out: int = 6000) -> Any:
    """Call the non-GPT critic (DeepSeek-V4-Pro) with automatic fallback to grok-4-20-reasoning_1."""
    try:
        return h.ask(role, "critic_ds", system, payload, max_out=max_out)
    except lc.TrapiBlocked:
        raise
    except lc.LLMError:
        return h.ask(role, "critic_fb", system, payload, max_out=max_out)


# ---------------------------------------------------------------- Stage 0: existing solutions

def existing_solutions(h: H.Harness, papers: list[dict[str, Any]], emit: Emit | None = None) -> dict[str, Any]:
    _emit(emit, {"type": "stage", "stage": "existing", "text": "checking existing solutions in the retrieved papers"})
    digests = [_paper_digest(p, i, max_chars=1800)[0] for i, p in enumerate(papers)]
    payload = {"research_question": h.query, "papers": digests}
    raw = h.ask("existing_solutions", "live", EXISTING_SYSTEM, payload, max_out=6000)
    raw = raw if isinstance(raw, dict) else {}
    return {
        "already_solved": bool(raw.get("already_solved")),
        "summary": str(raw.get("summary", ""))[:1500],
        "known_solutions": [x for x in (raw.get("known_solutions") or []) if isinstance(x, dict)][:6],
    }


# ---------------------------------------------------------------- Stage 1: per-paper with non-GPT reasoning critic

CRITIQUE_MAX_PER_ROUND = 2
CRITIQUE_MAX_TOTAL = 4


def _dedupe_records(records: list[RetrievalRecord], seen_sigs: set[str] | None = None) -> list[RetrievalRecord]:
    """Remove near-duplicate passages (e.g. DoITPoMS printall vs single page) using normalized prefix."""
    sigs = set(seen_sigs or ())
    out = []
    for r in records:
        sig = re.sub(r"\W+", " ", r.text.lower()).strip()[:140]
        if sig and sig in sigs:
            continue
        if sig:
            sigs.add(sig)
        out.append(r)
    return out


def _critique_retrieve(h: H.Harness, paper_pmcid: str, reviews: list[dict[str, Any]],
                       other_pool: list[RetrievalRecord], allowed: set[str],
                       seen_sigs: set[str]) -> list[RetrievalRecord]:
    """Bounded in-memory retrieval triggered ONLY when at least one hypothesis fails 'sound'.
    Searches (a) passages from the OTHER N-1 already-retrieved papers and (b) deduped teaching texts
    using the critic's failed 'sound' reasons + fixes. Returns at most 2 new passages."""
    sound_fails = [r for r in reviews if not (r.get("sound") or {}).get("pass")]
    if not sound_fails:
        return []
    qtext = " ".join(f"{(r.get('sound') or {}).get('reason', '')} {r.get('fix', '')}" for r in sound_fails).strip()
    terms = list(dict.fromkeys(P.S2.clean_terms(qtext)))
    if not terms:
        return []

    added: list[RetrievalRecord] = []
    # (a) Best 1 passage from the OTHER N-1 already-retrieved papers
    candidates = [r for r in other_pool if r.paper_id != paper_pmcid and r.record_id not in allowed]
    if candidates:
        docs = {r.record_id: P.S2.clean_terms(r.text) for r in candidates}
        scores = P.S2.bm25_scores(terms, docs)
        best = sorted((r for r in candidates if scores.get(r.record_id, 0.0) > 0),
                      key=lambda r: (-scores[r.record_id], r.record_id))
        for r in _dedupe_records(best, seen_sigs):
            added.append(r)
            seen_sigs.add(re.sub(r"\W+", " ", r.text.lower()).strip()[:140])
            break

    # (b) Best 1 deduped teaching-text passage not already in allowed
    txt_hits = [r for r in P.text_records(qtext, {"title": ""}, h.cutoff, n=8) if r.record_id not in allowed]
    for r in _dedupe_records(txt_hits, seen_sigs):
        added.append(r)
        seen_sigs.add(re.sub(r"\W+", " ", r.text.lower()).strip()[:140])
        break

    return added[:CRITIQUE_MAX_PER_ROUND]


def per_paper_m2(h: H.Harness, paper: dict[str, Any], max_rounds: int,
                 other_pool: list[RetrievalRecord] | None = None,
                 emit: Emit | None = None) -> dict[str, Any]:
    """perpaper_loop.per_paper with non-GPT reasoning critic (grok-4-20-reasoning_1) and bounded
    critique-guided retrieval on 'sound' failures (other retrieved papers + deduped teaching texts)."""
    text = P.paper_text(paper)
    texts = _dedupe_records(P.text_records(h.query, paper, h.cutoff))
    background = texts + P.kg_records(h, paper)
    records = text + background
    with P._seen_lock(h):
        for r in records:
            h.seen[r.record_id] = r
    allowed = {r.record_id for r in records}
    seen_sigs = {re.sub(r"\W+", " ", r.text.lower()).strip()[:140] for r in records}
    paper_items, base_bg = [P.item(r) for r in text], [P.item(r) for r in background]
    critique_bg: list[dict[str, Any]] = []
    log: dict[str, Any] = {
        "paper": paper["pmcid"], "title": _clean_title(paper.get("title"))[:200],
        "grade": paper.get("grade"), "paper_chars": sum(len(r.text) for r in text),
        "background": {"texts": sum(1 for r in background if r.paper_id.startswith("TXT")),
                       "kg_facts": sum(1 for r in background if r.paper_id == "KG")},
        "rounds": [], "accepted": [], "critique_retrieved": 0,
    }
    full = getattr(h, "full_log", False)
    if full:
        log["background_items"] = [{"record_id": b["record_id"], "source": b["source"], "section": b["section"],
                                    "text": b["text"][:400]} for b in base_bg]
    hyps = P.generate(h, paper_items, base_bg, allowed)
    for round_no in range(1, max_rounds + 1):
        if not hyps:
            log["rounds"].append({"round": round_no, "error": "no valid hypotheses"})
            break
        cur_bg = base_bg + critique_bg
        summary: dict[str, Any] = {}
        raw = _ask_critic(h, "critic", CRITIC_SYSTEM_M2,
                          {"paper": paper_items, "background": cur_bg, "hypotheses": P.shown(hyps)})
        if full and isinstance(raw, dict):
            for key in ("paper_did", "paper_reported", "paper_proposed"):
                summary[key] = [str(x)[:400] for x in (raw.get(key) or []) if isinstance(raw.get(key), list)][:12]
        reviews = P.parse_reviews(raw, len(hyps))
        log["rounds"].append({"round": round_no, "verdicts": [
            {"intervention": str(hy["fields"].get("intervention", ""))[:160],
             **{c: rv[c]["pass"] for c in P.CRITERIA}, "fix": rv["fix"][:300]} for hy, rv in zip(hyps, reviews)]})
        if full:
            log["rounds"][-1].update({"critic_summary": summary, "hypotheses": P.shown(hyps), "reviews": reviews})
        accepted = [{**hy, "paper": paper["pmcid"], "source_papers": [paper["pmcid"]], "origin": "single_paper",
                     "round": round_no} for hy, rv in zip(hyps, reviews) if rv["accepted"]]
        if accepted:
            log["accepted"] = accepted
            break
        if round_no < max_rounds:
            new_recs = _critique_retrieve(h, paper["pmcid"], reviews, other_pool or [], allowed, seen_sigs)
            if new_recs:
                with P._seen_lock(h):
                    for r in new_recs:
                        h.seen[r.record_id] = r
                        allowed.add(r.record_id)
                for r in new_recs:
                    critique_bg.append({**P.item(r), "section": f"critique_evidence: {P.item(r)['section']}"})
                critique_bg = critique_bg[-CRITIQUE_MAX_TOTAL:]
                log["critique_retrieved"] += len(new_recs)
                _emit(emit, {"type": "critique_retrieval", "paper": paper["pmcid"], "round": round_no,
                             "added": [{"record_id": r.record_id, "source": (r.structured or {}).get("title", ""),
                                        "text": r.text[:240]} for r in new_recs]})
            hyps = P.generate(h, paper_items, base_bg + critique_bg, allowed, previous=hyps, critique=reviews)
    log["n_rounds"] = len(log["rounds"])
    return log


# ---------------------------------------------------------------- Stage 2: 2-3 paper cross-paper synthesis (M2)

def cross_paper_synthesis(h: H.Harness, papers: list[dict[str, Any]], pool: list[dict[str, Any]],
                          max_rounds: int = 2, emit: Emit | None = None) -> list[dict[str, Any]]:
    """Synthesize up to 2 cross-paper hypotheses combining complementary insights from 2-3 distinct papers,
    then critique them with DeepSeek-V4-Pro against the combined paper excerpts."""
    distinct_papers = list(dict.fromkeys(hy["paper"] for hy in pool))
    if len(distinct_papers) < 2:
        return []
    _emit(emit, {"type": "stage", "stage": "synthesize",
                 "text": f"synthesizing cross-paper hypotheses across {len(distinct_papers)} papers"})
    by_pmcid = {p["pmcid"]: p for p in papers}
    digests, all_recs = [], []
    for i, p in enumerate(papers):
        d, recs = _paper_digest(p, i, max_chars=2200)
        digests.append(d)
        all_recs.extend(recs)
    with P._seen_lock(h):
        for r in all_recs:
            h.seen.setdefault(r.record_id, r)
        allowed = set(h.seen)
    seeds = [{"id": f"S{i + 1}", "paper": hy["paper"],
              "paper_title": _clean_title(by_pmcid.get(hy["paper"], {}).get("title", "")),
              "hypothesis": hy["fields"].get("hypothesis", ""),
              "intervention": hy["fields"].get("intervention", ""),
              "mechanism": hy["fields"].get("mechanism", ""),
              "uncertainty": hy["fields"].get("uncertainty", "")} for i, hy in enumerate(pool[:8])]
    payload: dict[str, Any] = {"research_question": h.query, "single_paper_hypotheses": seeds, "papers": digests}
    raw = h.ask("synthesizer", "live_high", SYNTH_SYSTEM, payload, max_out=16000)
    hyps = P.parse_hypotheses(raw, allowed)[:2]
    # preserve source_papers metadata from raw items
    raw_items = [x for x in (raw.get("hypotheses") or []) if isinstance(x, dict)] if isinstance(raw, dict) else []
    for hy, raw_item in zip(hyps, raw_items):
        srcs = [str(s) for s in (raw_item.get("source_papers") or []) if str(s) in by_pmcid]
        if len(srcs) < 2:
            cited_pmc = list(dict.fromkeys(c.split("::")[0] for c in hy["fields"].get("supporting_evidence_ids", [])
                                           if c.split("::")[0] in by_pmcid))
            srcs = list(dict.fromkeys(srcs + cited_pmc))
        hy["source_papers"] = srcs or distinct_papers[:2]
    if not hyps:
        return []
    critic_papers = [P.item(r) for r in all_recs[:30]]
    for round_no in range(1, max_rounds + 1):
        c_raw = _ask_critic(h, "critic_synth", CRITIC_SYSTEM_M2,
                            {"paper": critic_papers, "background": [], "hypotheses": P.shown(hyps)})
        reviews = P.parse_reviews(c_raw, len(hyps))
        accepted = [{**hy, "paper": hy["source_papers"][0], "origin": "multi_paper", "round": round_no}
                    for hy, rv in zip(hyps, reviews) if rv["accepted"]]
        if accepted:
            return accepted
        if round_no < max_rounds:
            rev_payload = {**payload, "previous_hypotheses": P.shown(hyps), "critique": reviews}
            raw = h.ask("synthesizer_revise", "live_high", SYNTH_SYSTEM, rev_payload, max_out=16000)
            hyps = P.parse_hypotheses(raw, allowed)[:2]
            for hy in hyps:
                cited_pmc = list(dict.fromkeys(c.split("::")[0] for c in hy["fields"].get("supporting_evidence_ids", [])
                                               if c.split("::")[0] in by_pmcid))
                hy["source_papers"] = cited_pmc if len(cited_pmc) >= 2 else distinct_papers[:2]
            if not hyps:
                break
    return []


# ---------------------------------------------------------------- Stage 4: targeted novelty verification (Comment 6)

def _openalex_search(query: str, cutoff: str | None, limit: int = 8) -> list[dict[str, Any]]:
    """Search OpenAlex works by keyword query; date-filtered before cutoff when cutoff is given."""
    params: dict[str, Any] = {
        "search": query, "per-page": limit,
        "select": "id,doi,title,publication_date,publication_year,abstract_inverted_index",
    }
    if cutoff:
        params["filter"] = f"to_publication_date:{ws.day_before(cutoff)}"
    try:
        data = cg._get(cg.OPENALEX, params, timeout=30, tries=2) or {}
    except Exception:  # noqa: BLE001 - OpenAlex failure must not fail the whole run
        return []
    out = []
    for w in data.get("results") or []:
        pub = str(w.get("publication_date") or f"{w.get('publication_year') or ''}-12-31")[:10]
        if cutoff and pub and pub >= cutoff:
            continue
        inv = w.get("abstract_inverted_index") or {}
        abstract = ""
        if inv:
            pairs = sorted((pos, word) for word, positions in inv.items() for pos in positions)
            abstract = " ".join(word for _, word in pairs)[:900]
        out.append({"id": cg.norm_doi(w.get("doi")) or cg.short_oa(w.get("id", "")),
                    "title": _clean_title(w.get("title")), "year": str(w.get("publication_year") or pub[:4]),
                    "date": pub, "abstract": abstract, "source": "openalex"})
    return out


def _epmc_novelty_search(query: str, cutoff: str | None, limit: int = 8) -> list[dict[str, Any]]:
    """Search Europe PMC abstracts (not restricted to open-access full text, so paywalled abstracts are checked too)."""
    clean = re.sub(r"[^A-Za-z0-9 .\-+]", " ", query).strip()
    if not clean:
        return []
    q = f"({clean})"
    if cutoff:
        q += f" AND FIRST_PDATE:[1900-01-01 TO {ws.day_before(cutoff)}]"
    try:
        data = cg._get(f"{cg.EPMC}/search", {"query": q, "format": "json", "resultType": "core",
                                             "pageSize": limit}, timeout=40, tries=2) or {}
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in (data.get("resultList") or {}).get("result") or []:
        pub = str(r.get("firstPublicationDate") or "")[:10]
        if cutoff and pub and pub >= cutoff:
            continue
        out.append({"id": r.get("pmcid") or cg.norm_doi(r.get("doi")) or str(r.get("pmid") or ""),
                    "title": _clean_title(r.get("title")), "year": pub[:4], "date": pub,
                    "abstract": str(r.get("abstractText") or "")[:900], "source": "epmc"})
    return out


def verify_one_novelty(h: H.Harness, cand: dict[str, Any], papers: list[dict[str, Any]],
                       flt: ws.CaseFilter | None, cutoff: str | None) -> dict[str, Any]:
    """Run targeted Europe PMC + OpenAlex searches for one candidate hypothesis, then judge novelty with
    DeepSeek-V4-Pro."""
    f = cand["fields"]
    qraw = h.ask("novelty_query", "live", NOVELTY_QUERY_SYSTEM,
                 {"hypothesis": f.get("hypothesis", ""), "intervention": f.get("intervention", ""),
                  "material": f.get("material_initial_state", "")}, max_out=2000)
    queries = [str(q).strip() for q in ((qraw.get("queries") if isinstance(qraw, dict) else None) or [])
               if str(q).strip()][:3]
    if not queries:
        queries = [f"{f.get('material_initial_state', '')[:40]} {f.get('intervention', '')[:60]}".strip()]

    found: list[dict[str, Any]] = []
    # Include all N initially retrieved papers so we check against the full retrieved set too
    for p in papers:
        found.append({"id": p["pmcid"], "title": _clean_title(p.get("title")),
                      "year": str(p.get("date") or "")[:4], "date": str(p.get("date") or ""),
                      "abstract": "", "source": "retrieved"})
    with ThreadPoolExecutor(4) as ex:
        futs = [ex.submit(_epmc_novelty_search, q, cutoff) for q in queries] + \
               [ex.submit(_openalex_search, q, cutoff) for q in queries]
        for fut in futs:
            found.extend(fut.result())

    # Deduplicate and exclude case paper / held-out papers in benchmark mode
    deduped, seen_titles = [], set()
    for item in found:
        key = re.sub(r"\W+", "", item["title"].lower())[:80]
        if not key or key in seen_titles:
            continue
        if flt is not None and flt.identity(pmcid=item["id"] if item["id"].startswith("PMC") else "",
                                            doi=item["id"] if "/" in item["id"] else "", title=item["title"]):
            continue
        seen_titles.add(key)
        deduped.append(item)

    vraw = _ask_critic(h, "novelty_verify", NOVELTY_VERIFY_SYSTEM,
                       {"proposed_hypothesis": {"hypothesis": f.get("hypothesis", ""),
                                                "material_initial_state": f.get("material_initial_state", ""),
                                                "intervention": f.get("intervention", ""),
                                                "mechanism": f.get("mechanism", "")},
                        "existing_papers": deduped[:24]}, max_out=4000)
    vraw = vraw if isinstance(vraw, dict) else {}
    status = str(vraw.get("status", "novel")).strip().lower()
    if status not in ("novel", "partially_reported", "already_reported"):
        status = "novel"
    return {
        "label": cand.get("label"),
        "status": status,
        "summary": str(vraw.get("summary", ""))[:1000],
        "queries": queries,
        "papers_checked": len(deduped),
        "closest_prior_work": [x for x in (vraw.get("closest_prior_work") or []) if isinstance(x, dict)][:4],
        "matching_paper": vraw.get("matching_paper") if isinstance(vraw.get("matching_paper"), dict) else None,
        "scope_note": "Checked against open abstracts/metadata in Europe PMC, OpenAlex, and all retrieved papers.",
    }


def verify_top_novelty(h: H.Harness, ranked: list[dict[str, Any]], papers: list[dict[str, Any]],
                       existing: dict[str, Any], flt: ws.CaseFilter | None, cutoff: str | None,
                       top_k: int = 3, emit: Emit | None = None
                       ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify novelty of top-K tournament candidates. Demote any already_reported candidate to existing solutions
    and promote the highest-ranked novel/partially_reported candidate."""
    _emit(emit, {"type": "stage", "stage": "novelty",
                 "text": f"verifying novelty of top {min(top_k, len(ranked))} candidates via Europe PMC & OpenAlex"})
    checks: list[dict[str, Any]] = []
    demoted: list[dict[str, Any]] = []
    winner: dict[str, Any] | None = None
    for cand in ranked[:top_k]:
        nv = verify_one_novelty(h, cand, papers, flt, cutoff)
        checks.append(nv)
        if nv["status"] == "already_reported":
            demoted.append({"label": cand.get("label"), "hypothesis": cand["fields"].get("hypothesis", ""),
                            "matching_paper": nv.get("matching_paper"), "summary": nv["summary"]})
            mp = nv.get("matching_paper") or {}
            existing["known_solutions"].append({
                "paper": mp.get("id") or "prior literature",
                "pmcid": mp.get("id") or "",
                "solution": cand["fields"].get("hypothesis", ""),
                "outcome": mp.get("what_it_did") or nv["summary"],
                "limitations": "Identified during novelty check as already reported.",
            })
        elif winner is None:
            winner = cand
    if winner is None:
        winner = ranked[0]
    return winner, checks, demoted


# ---------------------------------------------------------------- Stage 5: Supervisor 0-6 final enrichment

def enrich_final(h: H.Harness, winner: dict[str, Any], papers: list[dict[str, Any]],
                 novelty: dict[str, Any], emit: Emit | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build multi-paper scientific basis, experimental approach, validity protocol, and literature-anchored
    quantified uncertainty ONLY for the winning hypothesis, using excerpts from ALL retrieved papers."""
    _emit(emit, {"type": "stage", "stage": "enrich",
                 "text": f"building multi-paper scientific basis & experimental protocol across {len(papers)} papers"})
    digests, all_recs = [], []
    for i, p in enumerate(papers):
        d, recs = _paper_digest(p, i, max_chars=2400)
        digests.append(d)
        all_recs.extend(recs)
    with P._seen_lock(h):
        for r in all_recs:
            h.seen.setdefault(r.record_id, r)
        allowed = set(h.seen)

    payload = {
        "research_question": h.query,
        "winning_hypothesis": {k: v for k, v in winner["fields"].items() if k != "citation_validation"},
        "novelty_check": novelty,
        "retrieved_papers": digests,
    }
    raw = h.ask("final_enricher", "live_high", ENRICH_SYSTEM, payload, max_out=16000)
    raw = raw if isinstance(raw, dict) else {}

    # Filter cited IDs strictly to h.seen so citations stay valid
    supp = list(dict.fromkeys(list(winner["fields"].get("supporting_evidence_ids", []))
                              + [str(c) for c in (raw.get("supporting_evidence_ids") or []) if str(c) in allowed]))
    conf = list(dict.fromkeys(list(winner["fields"].get("conflicting_evidence_ids", []))
                              + [str(c) for c in (raw.get("conflicting_evidence_ids") or []) if str(c) in allowed]))

    enriched_fields = dict(winner["fields"])
    if str(raw.get("scientific_basis") or "").strip():
        enriched_fields["mechanism"] = str(raw["scientific_basis"]).strip()
    if str(raw.get("concrete_prediction") or "").strip():
        enriched_fields["predicted_outcome"] = str(raw["concrete_prediction"]).strip()
    qu = raw.get("quantified_uncertainty") if isinstance(raw.get("quantified_uncertainty"), dict) else {}
    est_lines = [f"{e.get('quantity', '')}: {e.get('expected_range', '')} ({e.get('basis', '')})"
                 for e in (qu.get("anchored_estimates") or []) if isinstance(e, dict)]
    unk_lines = [str(u) for u in (qu.get("unquantifiable_unknowns") or []) if str(u).strip()]
    if est_lines or unk_lines:
        parts = []
        if est_lines:
            parts.append("Literature-anchored estimates: " + "; ".join(est_lines))
        if unk_lines:
            parts.append("Unquantifiable without pilot data: " + "; ".join(unk_lines))
        enriched_fields["uncertainty"] = " ".join(parts)
    ea = raw.get("experimental_approach") if isinstance(raw.get("experimental_approach"), dict) else {}
    vp = raw.get("validity_protocol") if isinstance(raw.get("validity_protocol"), dict) else {}
    if ea.get("steps"):
        step_txt = "; ".join(f"{s.get('step', '')}: {s.get('details', '')}" for s in ea["steps"] if isinstance(s, dict))
        meas = [str(m) for s in ea["steps"] if isinstance(s, dict) for m in (s.get("measurements") or [])]
        fe = dict(enriched_fields.get("falsification_experiment") or {})
        fe["design"] = f"{ea.get('overview', '')} {step_txt}".strip()
        if meas:
            fe["measurements"] = list(dict.fromkeys(meas))[:12]
        enriched_fields["falsification_experiment"] = fe
    enriched_fields["supporting_evidence_ids"] = supp
    enriched_fields["conflicting_evidence_ids"] = conf

    sections = {
        "scientific_basis": str(raw.get("scientific_basis") or enriched_fields.get("mechanism", "")),
        "papers_cited": [str(x) for x in (raw.get("papers_cited") or []) if str(x).strip()],
        "experimental_approach": ea,
        "validity_protocol": vp,
        "quantified_uncertainty": qu,
        "concrete_prediction": str(raw.get("concrete_prediction") or ""),
    }
    return enriched_fields, sections


# ---------------------------------------------------------------- full M2 orchestrator

def run_m2(h: H.Harness, papers: list[dict[str, Any]], max_rounds: int = 5,
           flt: ws.CaseFilter | None = None, cutoff: str | None = None,
           emit: Emit | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the full M2 pipeline on already-retrieved papers. Returns (final_fields, structured_report)."""
    h.source = "web"
    if not papers:
        raise ValueError("no eligible papers")

    # Stage 0: Existing literature solutions
    existing = existing_solutions(h, papers, emit)

    # Stage 1: Per-paper generate -> critique (grok-4-20-reasoning_1) -> bounded sound-failure retrieval -> revise
    _emit(emit, {"type": "stage", "stage": "loops",
                 "text": f"generate → {CRITIC_DEPLOY} critique → revise, {len(papers)} papers in parallel"})
    # Pre-load passages from all N papers once in memory for zero-latency cross-paper critique retrieval
    all_paper_recs: list[RetrievalRecord] = []
    for p in papers:
        try:
            all_paper_recs.extend(P.paper_text(p))
        except Exception:  # noqa: BLE001
            pass

    def safe(paper: dict[str, Any]) -> dict[str, Any]:
        try:
            return per_paper_m2(h, paper, max_rounds, other_pool=all_paper_recs, emit=emit)
        except H.TargetLeak:
            raise
        except Exception as error:  # noqa: BLE001
            return {"paper": paper["pmcid"], "error": f"{type(error).__name__}: {str(error)[:300]}", "rounds": [],
                    "n_rounds": 0, "accepted": []}

    with ThreadPoolExecutor(min(P.PAPER_WORKERS, len(papers))) as ex:
        logs = list(ex.map(safe, papers))

    single_pool = P.dedupe([hy for log in logs for hy in log["accepted"]])
    h.notes["papers"] = [{k: v for k, v in log.items() if k != "accepted"} | {"n_accepted": len(log["accepted"])}
                         for log in logs]

    # Stage 2: Cross-paper synthesis (2-3 papers) entering the same tournament
    multi_pool = cross_paper_synthesis(h, papers, single_pool, max_rounds=2, emit=emit) if len(single_pool) >= 2 else []
    pool = P.dedupe(single_pool + multi_pool)
    h.notes["summary"] = {
        "papers": len(papers), "papers_with_accepted": sum(bool(lg["accepted"]) for lg in logs),
        "accepted": sum(len(lg["accepted"]) for lg in logs),
        "multi_paper_accepted": len(multi_pool),
        "pool_after_dedupe": len(pool),
        "rounds": [lg["n_rounds"] for lg in logs],
        "accepted_round_1": sum(bool(lg["accepted"]) and lg["n_rounds"] == 1 for lg in logs),
    }
    if not pool:
        raise ValueError(f"no hypothesis was accepted for any of {len(papers)} papers")
    for n, hy in enumerate(pool):
        hy["label"] = f"C{n + 1}"
    if getattr(h, "full_log", False):
        h.notes["pool"] = [{"label": hy["label"], "paper": hy["paper"],
                            "source_papers": hy.get("source_papers", [hy["paper"]]),
                            "origin": hy.get("origin", "single_paper"), "round": hy["round"],
                            "builds_on": hy["builds_on"], "what_is_new": hy["what_is_new"], "fields": hy["fields"]}
                           for hy in pool]

    # Stage 3: Tournament narrowing
    _emit(emit, {"type": "stage", "stage": "tournament",
                 "text": f"tournament across {len(pool)} accepted hypotheses ({len(multi_pool)} cross-paper)"})
    ranked, tournament = P.narrow(h, pool)
    points = tournament.get("final_points") or tournament.get("points") or []
    tournament["rank1_tied"] = len(points) > 1 and points[0] == points[1]
    h.notes["tournament"] = tournament
    h.notes["ranking"] = [hy["label"] for hy in ranked]
    h.notes["top3"] = [{"label": hy["label"], "paper": hy["paper"],
                        "source_papers": hy.get("source_papers", [hy["paper"]]),
                        "origin": hy.get("origin", "single_paper"), "round": hy["round"],
                        "builds_on": hy["builds_on"], "what_is_new": hy["what_is_new"], "fields": hy["fields"]}
                       for hy in ranked[:3]]

    # Stage 4: Novelty verification on top 3 (demotes already_reported to Section 0)
    winner, novelty_checks, demoted = verify_top_novelty(h, ranked, papers, existing, flt, cutoff, top_k=3, emit=emit)
    winner_novelty = next((n for n in novelty_checks if n.get("label") == winner.get("label")),
                          novelty_checks[0] if novelty_checks else {})

    # Stage 5: Final-only Supervisor 0-6 enrichment across all N retrieved papers
    enriched_fields, sections = enrich_final(h, winner, papers, winner_novelty, emit=emit)
    winner_copy = {**winner, "fields": enriched_fields}
    # Put the verified/enriched winner first in ranked order if a demotion happened
    if ranked[0]["label"] != winner["label"]:
        ranked = [winner_copy] + [c for c in ranked if c["label"] != winner["label"]]
    else:
        ranked[0] = winner_copy
    h.notes["top3"][0] = {"label": winner["label"], "paper": winner["paper"],
                          "source_papers": winner.get("source_papers", [winner["paper"]]),
                          "origin": winner.get("origin", "single_paper"), "round": winner["round"],
                          "builds_on": winner["builds_on"], "what_is_new": winner["what_is_new"],
                          "fields": enriched_fields}

    report = {
        "existing_solutions": existing,
        "winner_origin": winner.get("origin", "single_paper"),
        "winner_source_papers": winner.get("source_papers", [winner["paper"]]),
        "novelty": winner_novelty,
        "novelty_checks": novelty_checks,
        "demoted_as_existing": demoted,
        **sections,
    }
    h.notes["m2_report"] = report
    return enriched_fields, report
