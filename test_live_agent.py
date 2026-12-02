"""Tests for the live interface's engine (live_agent.py). No API calls."""

from __future__ import annotations

import unittest

import live_agent as LA


class LiveAgentTests(unittest.TestCase):
    def test_broader_searches_start_from_material_groups_and_skip_done(self) -> None:
        plan = {"groups": {"material": ["x"], "material_class": ["y"], "property": ["p"], "regime": ["r"]},
                "searches": [["material", "property"]]}
        out = LA.broader_searches(plan, {("material", "property")})
        self.assertNotIn(["material", "property"], out)
        self.assertEqual(out[0], ["material", "regime"])
        self.assertIn(["material_class"], out)
        self.assertEqual(out[-1], ["property", "regime"])

    def test_live_filter_applies_the_date_and_type_rules_only(self) -> None:
        flt = LA.LiveFilter("2024-06-01")
        row = {"pmcid": "PMC1", "source": "MED", "pubTypeList": {"pubType": ["research-article"]}, "title": "t",
               "firstPublicationDate": "2023-01-02", "electronicPublicationDate": "2023-01-01", "doi": "10.1/x"}
        self.assertIsNone(flt.check_row(row))
        self.assertEqual(flt.check_row({**row, "firstPublicationDate": "2024-06-01"}), "after_cutoff")
        self.assertIsNone(flt.check_parsed({"refs": [], "text": "word " * 5000}))

    def test_summaries_of_agent_outputs(self) -> None:
        review = {"sound": {"pass": True}, "testable": {"pass": True}, "beyond_paper": {"pass": False}}
        self.assertIn("H1 ✓✓✗", LA.summarise("critic", {}, {"reviews": [{"id": "H1", **review}]}))
        self.assertTrue(LA.summarise("narrow", {}, {"winner": "B", "reason": "r"}).startswith("winner B"))
        self.assertEqual(LA._paper_of({"paper": [{"record_id": "PMC9::web::000::abstract"}]}), "PMC9")
        self.assertEqual(LA.clean_title("Al&lt;sub&gt;0.4&lt;/sub&gt;Co<i>x</i>"), "Al0.4Cox")

    def test_agent_model_choice_replaces_o3mini_keys(self) -> None:
        LA.use_agent_model("gpt-5.4-mini")
        self.assertEqual(LA.H.MODELS["live_high"]["deployment"], "gpt-5.4-mini_2026-03-17")
        self.assertEqual(LA.H.MODELS["live_high"]["reasoning_effort"], "high")
        self.assertEqual(LA._REMAP["o3mini_high"], "live_high")

    def test_production_filter_admits_recent_papers_without_a_crossref_date(self) -> None:
        flt = LA.LiveFilter("2099-01-01", production=True)
        row = {"pmcid": "PMC1", "source": "MED", "pubTypeList": {"pubType": ["research-article"]}, "title": "t",
               "firstPublicationDate": "2026-11-01", "doi": "10.1/x"}
        self.assertIsNone(flt.check_row(row))
        self.assertIsNone(flt.check_crossref(None))
        self.assertEqual(flt.check_crossref({"published": "2026-11-01", "type": "posted-content"}),
                         "excluded_type_crossref")
        self.assertEqual(LA.LiveFilter("2099-01-01").check_crossref(None), "no_crossref_date")

    def test_production_calls_drop_the_cutoff_and_fall_back_to_the_second_model(self) -> None:
        LA.use_production_models()
        seen = []

        def fake_ask(h, role, model, system, payload, max_out=None):  # noqa: ANN001, ANN202
            seen.append((model, system, payload))
            if model == "live":
                raise LA.lc.LLMError("terra failed")
            return {"hypotheses": []}

        original = LA.H.Harness.ask
        LA.H.Harness.ask = fake_ask
        try:
            events = []
            h = LA.LiveHarness("question", "2099-01-01", events.append, production=True)
            h.ask("generator", "o3mini", LA.P.GENERATOR_SYSTEM, {"research_question": "q", "knowledge_cutoff": "x"})
        finally:
            LA.H.Harness.ask = original
        self.assertEqual([m for m, _, _ in seen], ["live", "live_fb"])
        self.assertNotIn("cutoff", seen[1][1].lower())
        self.assertNotIn("knowledge_cutoff", seen[1][2])
        self.assertEqual(LA.H.MODELS["live_fb"]["deployment"], LA.PROD_FALLBACK)
        self.assertEqual(events[-1]["model"], LA.PROD_FALLBACK)
        self.assertEqual(LA._PROD_REMAP[LA.FS.SCREEN_MODEL], "screen")

    def test_each_papers_context_is_reported_once_from_its_first_generator_call(self) -> None:
        original = LA.H.Harness.ask
        LA.H.Harness.ask = lambda h, role, model, system, payload, max_out=None: {"hypotheses": []}
        try:
            events = []
            h = LA.LiveHarness("q", "2099-01-01", events.append, production=True)
            payload = {"paper": [{"record_id": "PMC7::web::000::x", "text": "t"}], "background": [{"record_id": "b"}]}
            for role in ("generator", "critic", "generator_revise"):
                h.ask(role, "o3mini", "s", payload)
        finally:
            LA.H.Harness.ask = original
        context = [e for e in events if e["type"] == "context"]
        self.assertEqual(len(context), 1)
        self.assertEqual((context[0]["paper"], context[0]["background"]), ("PMC7", [{"record_id": "b"}]))

    def test_parallel_searches_and_screen_match_the_sequential_ones(self) -> None:
        def fake_search(query, limit, core=False):  # noqa: ANN001, ANN202 - hits depend on the query, few for 3 groups
            n = 1 if query.count("TITLE_ABS") >= 3 else 4
            ids = [f"PMC{abs(hash(query)) % 97}{i}" for i in range(n)] + ["PMC0"]
            return {"query": query, "hit_count": n + 1, "fetched": n + 1, "searched_at": "d",
                    "rows": [{"pmcid": p} for p in ids]}

        def fake_ask(h, role, model, system, payload, max_out=None):  # noqa: ANN001, ANN202
            return {"grades": [{"id": p["id"], "grade": len(p["title"]) % 4, "why": p["title"]}
                               for p in payload["papers"]]}

        plan = {"groups": {"a": ["x"], "b": ["y"], "c": ["z"]}, "searches": [["a", "b"], ["a", "b", "c"], ["b", "c"]]}
        flt = LA.LiveFilter("2099-01-01", production=True)
        original = LA.ws.search, LA.H.Harness.ask
        LA.ws.search, LA.H.Harness.ask = fake_search, fake_ask
        try:
            self.assertEqual(LA.run_searches(plan, flt), LA.FS.run_searches(plan, flt))
            rows = [{"pmcid": f"PMC{i}", "title": "t" * i} for i in range(45)]
            harness = lambda: LA.LiveHarness("q", "2099-01-01", lambda e: None)  # noqa: E731
            self.assertEqual(LA.screen(harness(), rows), LA.FS.screen(harness(), rows))
        finally:
            LA.ws.search, LA.H.Harness.ask = original


if __name__ == "__main__":
    unittest.main()
