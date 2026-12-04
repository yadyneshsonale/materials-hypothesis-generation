"""Unit tests for m2_pipeline.py (no network or TRAPI calls)."""

from __future__ import annotations

import unittest

import hypo_loop as H
import live_agent as LA
import m2_pipeline as M2
import perpaper_loop as P
from temporal_hypothesis_benchmark import RetrievalRecord


class _StubHarness(LA.LiveHarness):
    def __init__(self, query: str, cutoff: str, handler):  # noqa: ANN001
        super().__init__(query, cutoff, lambda e: None, production=False)
        self._handler = handler
        self.calls_log: list[tuple[str, str]] = []

    def ask(self, role: str, model: str, system: str, payload: dict, max_out: int | None = None):  # noqa: ANN201
        self.calls_log.append((role, model))
        return self._handler(role, model, system, payload)


class M2PipelineTests(unittest.TestCase):
    def test_register_models_uses_non_gpt_critic_with_fallback(self) -> None:
        M2.register_m2_models()
        self.assertEqual(H.MODELS["critic_ds"]["deployment"], M2.CRITIC_DEPLOY)
        self.assertEqual(H.MODELS["critic_fb"]["deployment"], M2.CRITIC_FALLBACK)
        self.assertNotIn("gpt", H.MODELS["critic_ds"]["deployment"].lower())
        self.assertNotIn("gpt", H.MODELS["critic_fb"]["deployment"].lower())

        seen = []

        def handler(role, model, system, payload):  # noqa: ANN001, ANN202
            seen.append(model)
            if model == "critic_ds":
                raise M2.lc.LLMError("ds transient failure")
            return {"reviews": []}

        h = _StubHarness("q", "2024-06-01", handler)
        M2._ask_critic(h, "critic", "sys", {})
        self.assertEqual(seen, ["critic_ds", "critic_fb"])

    def test_novelty_demotes_already_reported_rank1_and_promotes_rank2(self) -> None:
        papers = [{"pmcid": "PMC1", "title": "Paper One", "date": "2022-01-01", "doi": "10.1/a"},
                  {"pmcid": "PMC2", "title": "Paper Two", "date": "2022-02-01", "doi": "10.1/b"}]
        ranked = [
            {"label": "C1", "paper": "PMC1", "fields": {"hypothesis": "Already done", "intervention": "X",
                                                        "material_initial_state": "NbMoTaW", "mechanism": "m"}},
            {"label": "C2", "paper": "PMC2", "fields": {"hypothesis": "Truly novel", "intervention": "Y",
                                                        "material_initial_state": "NbMoTaW", "mechanism": "m2"}},
        ]
        existing = {"already_solved": False, "summary": "", "known_solutions": []}

        def handler(role, model, system, payload):  # noqa: ANN001, ANN202
            if role == "novelty_query":
                return {"queries": ["NbMoTaW test"]}
            if role == "novelty_verify":
                hyp = payload["proposed_hypothesis"]["hypothesis"]
                if hyp == "Already done":
                    return {"status": "already_reported", "summary": "Done in PMC9",
                            "matching_paper": {"title": "Old Paper", "year": "2021", "id": "PMC9", "what_it_did": "X"},
                            "closest_prior_work": []}
                return {"status": "novel", "summary": "Not found", "matching_paper": None, "closest_prior_work": []}
            return {}

        h = _StubHarness("q", "2024-06-01", handler)
        orig_epmc, orig_oa = M2._epmc_novelty_search, M2._openalex_search
        M2._epmc_novelty_search = lambda q, c, limit=8: [{"id": "PMC9", "title": "Old Paper", "year": "2021",
                                                          "date": "2021-05-01", "abstract": "did X", "source": "epmc"}]
        M2._openalex_search = lambda q, c, limit=8: []
        try:
            winner, checks, demoted = M2.verify_top_novelty(h, ranked, papers, existing, flt=None, cutoff="2024-06-01")
        finally:
            M2._epmc_novelty_search, M2._openalex_search = orig_epmc, orig_oa

        self.assertEqual(winner["label"], "C2")
        self.assertEqual(len(demoted), 1)
        self.assertEqual(demoted[0]["label"], "C1")
        self.assertEqual(len(existing["known_solutions"]), 1)
        self.assertEqual(existing["known_solutions"][0]["pmcid"], "PMC9")
        self.assertEqual([c["status"] for c in checks], ["already_reported", "novel"])

    def test_run_m2_end_to_end_with_stubs(self) -> None:
        papers = [
            {"pmcid": "PMC10", "title": "Aluminizing NbMoTaW", "date": "2022-01-01", "doi": "10.1/10", "grade": 3},
            {"pmcid": "PMC20", "title": "Ti addition to RHEA", "date": "2022-06-01", "doi": "10.1/20", "grade": 3},
        ]

        def fake_paper_text(paper, budget=30000):  # noqa: ANN001, ANN202
            pid = paper["pmcid"]
            return [RetrievalRecord(f"{pid}::web::000::intro", pid, "2022-01-01", "web:intro",
                                    f"Full text of {paper['title']} showing key mechanism.", {"title": paper["title"]})]

        def _hyp(text: str, rid: str, srcs: list[str] | None = None) -> dict:
            d = {
                "hypothesis": text, "material_initial_state": "NbMoTaW", "intervention": f"Do {text}",
                "conditions": "1200 C", "structural_mediator": "scale", "mechanism": "Alumina barrier",
                "predicted_outcome": "Lower recession", "baseline": "untreated", "boundary": "air",
                "uncertainty": "unknown", "supporting_evidence_ids": [rid], "conflicting_evidence_ids": [],
                "falsification_experiment": {"design": "test", "measurements": ["mass"], "falsification_rule": "fail"},
                "builds_on": "paper", "what_is_new": "new",
            }
            if srcs:
                d["source_papers"] = srcs
            return d

        def handler(role, model, system, payload):  # noqa: ANN001, ANN202
            if role == "existing_solutions":
                return {"already_solved": False, "summary": "Partial solutions exist.",
                        "known_solutions": [{"paper": "P1", "pmcid": "PMC10", "solution": "Al", "outcome": "ok",
                                             "limitations": "brittle"}]}
            if role == "generator":
                rid = payload["paper"][0]["record_id"]
                if rid.startswith("PMC10"):
                    return {"hypotheses": [_hyp("Pack aluminizing surface barrier", rid)]}
                return {"hypotheses": [_hyp("Titanium microalloying for ductility", rid)]}
            if role in ("critic", "critic_synth"):
                return {"paper_did": [], "paper_reported": [], "paper_proposed": [],
                        "reviews": [{"id": "H1", "sound": {"pass": True, "reason": "ok"},
                                     "testable": {"pass": True, "reason": "ok"},
                                     "beyond_paper": {"pass": True, "reason": "ok"}, "evidence_quote": "", "fix": ""}]}
            if role == "synthesizer":
                return {"hypotheses": [_hyp("Combined Al+Ti synergy", "PMC10::web::000::intro", ["PMC10", "PMC20"])]}
            if role == "narrow":
                # Prefer the combined multi-paper hypothesis
                a = payload["candidate_A"]["hypothesis"]
                return {"winner": "A" if "Combined" in a else "B", "reason": "synergy"}
            if role == "novelty_query":
                return {"queries": ["NbMoTaW Al Ti"]}
            if role == "novelty_verify":
                return {"status": "novel", "summary": "No prior combo", "matching_paper": None,
                        "closest_prior_work": []}
            if role == "final_enricher":
                return {
                    "scientific_basis": "Synthesizes [P1] alumina barrier with [P2] Ti ductilization.",
                    "papers_cited": ["P1", "P2"],
                    "supporting_evidence_ids": ["PMC10::web::000::intro", "PMC20::web::000::intro"],
                    "conflicting_evidence_ids": [],
                    "experimental_approach": {"overview": "Two-step test", "steps": [{"step": "1", "details": "Coat",
                                                                                      "measurements": ["SEM"]}]},
                    "validity_protocol": {"strict_rules": ["Control O2"], "common_pitfalls": [
                        {"pitfall": "Spallation", "how_to_avoid": "Slow cool"}]},
                    "quantified_uncertainty": {"anchored_estimates": [{"quantity": "mass gain",
                                                                       "expected_range": "2-5 mg/cm2", "basis": "P1"}],
                                               "unquantifiable_unknowns": ["long-term cycling"]},
                    "concrete_prediction": "50-70% lower mass gain at 1200 C.",
                }
            return {}

        h = _StubHarness("How to improve NbMoTaW oxidation?", "2024-06-01", handler)
        origs = (P.paper_text, P.text_records, P.kg_records, M2._epmc_novelty_search, M2._openalex_search)
        P.paper_text = fake_paper_text
        P.text_records = lambda q, p, c, n=6: []
        P.kg_records = lambda h_, p, n=8: []
        M2._epmc_novelty_search = lambda q, c, limit=8: []
        M2._openalex_search = lambda q, c, limit=8: []
        try:
            final, report = M2.run_m2(h, papers, max_rounds=2, flt=None, cutoff="2024-06-01")
        finally:
            P.paper_text, P.text_records, P.kg_records, M2._epmc_novelty_search, M2._openalex_search = origs

        self.assertEqual(report["winner_origin"], "multi_paper")
        self.assertEqual(report["winner_source_papers"], ["PMC10", "PMC20"])
        self.assertIn("[P1]", report["scientific_basis"])
        self.assertIn("[P2]", report["scientific_basis"])
        self.assertEqual(len(final["supporting_evidence_ids"]), 2)
        self.assertIn("Literature-anchored estimates:", final["uncertainty"])
        self.assertEqual(report["novelty"]["status"], "novel")
        self.assertTrue(any(m == "critic_ds" for _, m in h.calls_log))

    def test_critique_retrieve_triggers_only_on_sound_failures_and_respects_cap(self) -> None:
        other_pool = [
            RetrievalRecord("PMC2::web::001::res", "PMC2", "2022-01-01", "web:results",
                            "Boron segregation to grain boundaries improves cohesion in CoCrFeNi alloys.",
                            {"title": "Other Paper"}),
            RetrievalRecord("PMC1::web::001::res", "PMC1", "2022-01-01", "web:results",
                            "Same paper boron segregation should be excluded.", {"title": "Same Paper"}),
        ]
        txt_rec = RetrievalRecord("TXT::doitpoms::gb::001", "TXT::doitpoms::gb", "2020-01-01", "text:doitpoms",
                                  "Grain boundary cohesion and segregation thermodynamics in metals.",
                                  {"title": "DoITPoMS GB"})
        orig_txt = P.text_records
        P.text_records = lambda q, p, c, n=8: [txt_rec]
        try:
            h = _StubHarness("q", "2024-06-01", lambda *a: {})
            # 1. Only testable failed -> must NOT retrieve anything
            only_testable = [{"sound": {"pass": True, "reason": "ok"}, "testable": {"pass": False, "reason": "no control"},
                              "beyond_paper": {"pass": True, "reason": "ok"}, "fix": "add control"}]
            self.assertEqual(M2._critique_retrieve(h, "PMC1", only_testable, other_pool, set(), set()), [])

            # 2. Sound failed -> retrieves 1 from OTHER paper (not PMC1) + 1 from textbook = 2 max
            sound_fail = [{"sound": {"pass": False, "reason": "boron grain boundary cohesion unsupported"},
                           "testable": {"pass": True, "reason": "ok"},
                           "beyond_paper": {"pass": True, "reason": "ok"}, "fix": "check grain boundary segregation"}]
            got = M2._critique_retrieve(h, "PMC1", sound_fail, other_pool, set(), set())
            self.assertEqual([r.record_id for r in got], ["PMC2::web::001::res", "TXT::doitpoms::gb::001"])
        finally:
            P.text_records = orig_txt


if __name__ == "__main__":
    unittest.main()
