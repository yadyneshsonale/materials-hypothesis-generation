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

    def test_agent_model_choice_replaces_o3mini_keys(self) -> None:
        LA.use_agent_model("gpt-5.4-mini")
        self.assertEqual(LA.H.MODELS["live_high"]["deployment"], "gpt-5.4-mini_2026-03-17")
        self.assertEqual(LA.H.MODELS["live_high"]["reasoning_effort"], "high")
        self.assertEqual(LA._REMAP["o3mini_high"], "live_high")


if __name__ == "__main__":
    unittest.main()
