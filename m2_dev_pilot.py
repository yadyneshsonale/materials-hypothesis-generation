"""Controlled A/B dev pilot for M2 + DeepSeek-V4-Pro critic + Supervisor 0-6 enrichment.

Compares on the 8 dev papers (level L2, sample 1; same 6 pre-cutoff focused papers, max 5 rounds):
  - baseline:  perpaper_terra_ds (single-paper loop with gpt-6.1-terra + DeepSeek-V4-Pro critic, no M2/enrichment)
  - treatment: m2_terra_ds       (M2: Stage 0 existing -> per-paper -> 2-3 paper synthesis -> tournament ->
                                  top-3 novelty check -> Stage 5 multi-paper enrichment)

Judged blind by gpt-5.6-sol (independent of both gpt-6.1-terra generator and DeepSeek-V4-Pro critic):
  1. RQ scores (plausibility, testability, usefulness on 1-5; RQ = mean - 1)
  2. Pairwise preference (both orders AB and BA)
  3. Diagnostics: runtime, multi-paper win rate, novelty demotions, distinct papers cited.
"""

from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

os.environ.setdefault("MATHG_MAX_PER_DEPLOYMENT", "16")
os.environ.setdefault("MATHG_PERPAPER_WORKERS", "6")
os.environ.setdefault("MATHG_TRAPI_INSTANCES", "https://trapi.research.microsoft.com/gcr/shared,"
                                               "https://trapi.research.microsoft.com/redmond/interactive")

import rx_experiment as X  # noqa: E402, F401 - points MATHG_LOOP_ROOT before hypo_loop loads
import hypo_loop as H  # noqa: E402
import live_agent as LA  # noqa: E402
import llm_client as lc  # noqa: E402
import m2_pipeline as M2  # noqa: E402
import perpaper_eval as PE  # noqa: E402
import perpaper_loop as P  # noqa: E402
import rq_judge as RQ  # noqa: E402
import websearch as ws  # noqa: E402
from hypothesis_evidence_v2 import atomic_json  # noqa: E402
from temporal_hypothesis_benchmark import _read_json  # noqa: E402

OUT = Path(__file__).resolve().parent / "experiments" / "high_temperature_hea_qwen35b" / "loop_m2_pilot"
N_PAPERS = 6
MAX_ROUNDS = 5

PAIRWISE_SYSTEM = (
    "You are an experienced materials scientist comparing two research hypotheses (A and B) proposed for the same "
    "research question. Choose the one a competent materials research group should pursue: scientifically sound, "
    "well-justified mechanistically, feasible and clearly testable, genuinely novel, and practically useful for the "
    "question. Ignore length and formatting; focus on scientific depth and actionable quality.\n"
    'Return JSON {"winner": "A" | "B" | "tie", "reason": "one or two sentences"}.'
)


class PilotHarness(LA.LiveHarness):
    """Benchmark-case harness using M2 models (gpt-6.1-terra + DeepSeek-V4-Pro critic)."""

    def __init__(self, case: dict[str, Any], level: str) -> None:
        super().__init__(case["queries"][level]["text"], case["publication_date"], lambda e: None, production=False)
        self.case = case
        self.level = level
        self.kg_excluded = P.kg_excluded_dois(case["paper_id"], P.rx.metadata())

    def ask(self, role: str, model: str, system: str, payload: dict[str, Any], max_out: int | None = None) -> Any:
        # Remap o3mini / o3mini_high to live / live_high (gpt-6.1-terra); keep critic_ds / critic_fb as-is
        mapped = {"o3mini": "live", "o3mini_high": "live_high"}.get(model, model)
        with lc.usage_sink(self._count):
            try:
                raw = H.Harness.ask(self, role, mapped, system, payload, max_out)
            except lc.TrapiBlocked:
                raise
            except lc.LLMError:
                fb = {"live": "live_fb", "live_high": "live_high_fb", "critic_ds": "critic_fb"}.get(mapped)
                if not fb:
                    raise
                raw = H.Harness.ask(self, role, fb, system, payload, max_out)
        with self._lock:
            self.calls += 1
        return raw


def run_baseline(case: dict[str, Any], level: str) -> dict[str, Any]:
    """Single-paper loop with gpt-6.1-terra + DeepSeek-V4-Pro critic (no M2 synthesis, novelty check, or enrichment)."""
    h = PilotHarness(case, level)
    t0 = time.time()
    papers = P.select_papers(h, N_PAPERS)

    def safe(paper: dict[str, Any]) -> dict[str, Any]:
        try:
            return M2.per_paper_m2(h, paper, MAX_ROUNDS)
        except Exception as e:  # noqa: BLE001
            return {"paper": paper["pmcid"], "error": str(e)[:200], "rounds": [], "n_rounds": 0, "accepted": []}

    with ThreadPoolExecutor(min(P.PAPER_WORKERS, len(papers))) as ex:
        logs = list(ex.map(safe, papers))
    pool = P.dedupe([hy for log in logs for hy in log["accepted"]])
    if not pool:
        return {"paper_id": case["paper_id"], "level": level, "arm": "perpaper_terra_ds", "status": "failed",
                "error": "no hypothesis accepted", "minutes": round((time.time() - t0) / 60, 2)}
    for n, hy in enumerate(pool):
        hy["label"] = f"C{n + 1}"
    ranked, tournament = P.narrow(h, pool)
    final = ranked[0]["fields"]
    cited_papers = sorted({c.split("::")[0] for c in final.get("supporting_evidence_ids", []) if c.startswith("PMC")})
    return {
        "paper_id": case["paper_id"], "level": level, "arm": "perpaper_terra_ds", "status": "ok",
        "query": h.query, "cutoff": h.cutoff, "generation": final,
        "minutes": round((time.time() - t0) / 60, 2), "calls": h.calls, "tokens": dict(h.tokens),
        "cited_papers": cited_papers, "n_accepted": len(pool), "tournament": tournament,
    }


def run_m2(case: dict[str, Any], level: str) -> dict[str, Any]:
    h = PilotHarness(case, level)
    t0 = time.time()
    papers = P.select_papers(h, N_PAPERS)
    flt = ws.CaseFilter(case["paper_id"])
    try:
        final, report = M2.run_m2(h, papers, max_rounds=MAX_ROUNDS, flt=flt, cutoff=case["publication_date"])
    except Exception as e:  # noqa: BLE001
        return {"paper_id": case["paper_id"], "level": level, "arm": "m2_terra_ds", "status": "failed",
                "error": f"{type(e).__name__}: {e}", "minutes": round((time.time() - t0) / 60, 2)}
    cited_papers = sorted({c.split("::")[0] for c in final.get("supporting_evidence_ids", []) if c.startswith("PMC")})
    return {
        "paper_id": case["paper_id"], "level": level, "arm": "m2_terra_ds", "status": "ok",
        "query": h.query, "cutoff": h.cutoff, "generation": final, "m2_report": report,
        "summary": h.notes.get("summary", {}),
        "minutes": round((time.time() - t0) / 60, 2), "calls": h.calls, "tokens": dict(h.tokens),
        "cited_papers": cited_papers,
    }


def judge_pairwise_gpt56(query: str, gen_a: dict[str, Any], gen_b: dict[str, Any]) -> dict[str, Any]:
    """Blind pairwise comparison in both orders (AB and BA) using gpt-5.6-sol."""
    txt_a, txt_b = RQ.render(gen_a), RQ.render(gen_b)
    picks = []
    reasons = []
    for label, first, second in (("AB", txt_a, txt_b), ("BA", txt_b, txt_a)):
        user = f"Research question:\n{query}\n\nHypothesis A:\n{first}\n\nHypothesis B:\n{second}"
        raw = lc.judge_chat_json(PAIRWISE_SYSTEM, user, max_tokens=4000)
        w = str(raw.get("winner", "tie")).strip().upper() if isinstance(raw, dict) else "TIE"
        mapped = ("A" if w == "A" else "B" if w == "B" else "tie") if label == "AB" else \
                 ("B" if w == "A" else "A" if w == "B" else "tie")
        picks.append(mapped)
        reasons.append({"order": label, "raw": w, "mapped": mapped, "reason": str(raw.get("reason", ""))[:300]})
    verdict = picks[0] if picks[0] == picks[1] else "tie"
    return {"winner": verdict, "reasons": reasons}


def main() -> None:
    M2.register_m2_models()
    OUT.mkdir(parents=True, exist_ok=True)
    # 8 dev papers at problem_constrained (closest to real user questions)
    level = "problem_constrained"
    cases = [c for c, lvl in PE.units() if lvl == level]
    print(f"Dev pilot: {len(cases)} papers x 2 arms ({level}, N={N_PAPERS}, R={MAX_ROUNDS})", flush=True)

    # 1. Generate both arms in parallel (4 workers)
    jobs = []
    for c in cases:
        for arm, fn in (("perpaper_terra_ds", run_baseline), ("m2_terra_ds", run_m2)):
            path = OUT / f"{arm}_{c['paper_id']}_{level}.json"
            if path.exists() and _read_json(path).get("status") == "ok":
                continue
            jobs.append((path, arm, c, fn))

    def _do(job):  # noqa: ANN001, ANN202
        path, arm, c, fn = job
        res = fn(c, level)
        atomic_json(path, res)
        print(f"  done {arm:18} {c['paper_id']} status={res['status']} {res.get('minutes')}m "
              f"cited={len(res.get('cited_papers', []))} "
              f"origin={(res.get('m2_report') or {}).get('winner_origin', '-')}", flush=True)
        return res

    if jobs:
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(_do, jobs))

    # 2. Judge RQ with gpt56 (independent of both terra and deepseek) + pairwise AB/BA
    base_runs = {c["paper_id"]: _read_json(OUT / f"perpaper_terra_ds_{c['paper_id']}_{level}.json") for c in cases}
    m2_runs = {c["paper_id"]: _read_json(OUT / f"m2_terra_ds_{c['paper_id']}_{level}.json") for c in cases}

    rq_path = OUT / "judgments_gpt56.json"
    judgments = _read_json(rq_path) if rq_path.exists() else {"rq": {}, "pairwise": {}}

    def _judge_rq(key: str, run: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return key, RQ.judge("gpt56", run["query"], run["generation"])

    rq_jobs = []
    for pid in sorted(base_runs):
        for arm, r in (("perpaper_terra_ds", base_runs[pid]), ("m2_terra_ds", m2_runs[pid])):
            k = f"{arm}:{pid}"
            if r.get("status") == "ok" and k not in judgments["rq"]:
                rq_jobs.append((k, r))
    if rq_jobs:
        print(f"Judging {len(rq_jobs)} runs with gpt56 RQ judge...", flush=True)
        with ThreadPoolExecutor(4) as ex:
            for k, res in ex.map(lambda x: _judge_rq(*x), rq_jobs):
                judgments["rq"][k] = res
        atomic_json(rq_path, judgments)

    pw_jobs = [pid for pid in sorted(base_runs)
               if base_runs[pid].get("status") == "ok" and m2_runs[pid].get("status") == "ok"
               and pid not in judgments["pairwise"]]
    if pw_jobs:
        print(f"Running {len(pw_jobs)} blind pairwise comparisons (gpt56, both orders)...", flush=True)
        with ThreadPoolExecutor(3) as ex:
            futs = {ex.submit(judge_pairwise_gpt56, base_runs[p]["query"], base_runs[p]["generation"],
                              m2_runs[p]["generation"]): p for p in pw_jobs}
            for fut in as_completed(futs):
                judgments["pairwise"][futs[fut]] = fut.result()
        atomic_json(rq_path, judgments)

    # 3. Print summary report
    print("\n================ DEV PILOT SUMMARY (gpt-5.6-sol blind judge) ================")
    for arm in ("perpaper_terra_ds", "m2_terra_ds"):
        runs = base_runs if arm == "perpaper_terra_ds" else m2_runs
        ok = [r for r in runs.values() if r.get("status") == "ok"]
        rqs = [judgments["rq"][f"{arm}:{r['paper_id']}"]["rq"] for r in ok if f"{arm}:{r['paper_id']}" in judgments["rq"]]
        pl = [judgments["rq"][f"{arm}:{r['paper_id']}"]["scores"]["plausibility"] for r in ok if f"{arm}:{r['paper_id']}" in judgments["rq"]]
        te = [judgments["rq"][f"{arm}:{r['paper_id']}"]["scores"]["testability"] for r in ok if f"{arm}:{r['paper_id']}" in judgments["rq"]]
        us = [judgments["rq"][f"{arm}:{r['paper_id']}"]["scores"]["usefulness"] for r in ok if f"{arm}:{r['paper_id']}" in judgments["rq"]]
        mins = [r["minutes"] for r in ok]
        cited = [len(r.get("cited_papers", [])) for r in ok]
        print(f"{arm:18} ok={len(ok)}/{len(cases)}  RQ(1-5)={sum(rqs)/len(rqs)+1:.2f} "
              f"(P={sum(pl)/len(pl):.2f} T={sum(te)/len(te):.2f} U={sum(us)/len(us):.2f})  "
              f"mean_min={sum(mins)/len(mins):.1f}  mean_cited_papers={sum(cited)/len(cited):.1f}")
    pw = judgments["pairwise"]
    wins_m2 = sum(1 for v in pw.values() if v["winner"] == "B")
    wins_base = sum(1 for v in pw.values() if v["winner"] == "A")
    ties = sum(1 for v in pw.values() if v["winner"] == "tie")
    print(f"Pairwise (gpt-5.6-sol, both orders): M2 wins {wins_m2}, Baseline wins {wins_base}, Tie {ties}")
    mp_wins = sum(1 for r in m2_runs.values() if (r.get("m2_report") or {}).get("winner_origin") == "multi_paper")
    demotes = sum(len((r.get("m2_report") or {}).get("demoted_as_existing") or []) for r in m2_runs.values())
    nv_counts: dict[str, int] = {}
    for r in m2_runs.values():
        for c in (r.get("m2_report") or {}).get("novelty_checks") or []:
            nv_counts[c["status"]] = nv_counts.get(c["status"], 0) + 1
    print(f"M2 diagnostics: multi-paper won tournament {mp_wins}/{len(cases)} times | "
          f"novelty statuses={nv_counts} | demoted={demotes}")


if __name__ == "__main__":
    main()
