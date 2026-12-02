"""Tests for the public site (public_app/app.py): sign-in, run ownership, one run per user, ratings. No API calls."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
_ENV = dict(os.environ)
os.environ.update(MHG_SHARED_PASSWORD="pw-test", MHG_ADMIN_PASSWORD="admin-test", MHG_SECRET="s" * 32,
                  MHG_DATA_DIR=_TMP.name, MHG_MAX_PARALLEL_RUNS="2")
_SPEC = importlib.util.spec_from_file_location("public_app_server",
                                               Path(__file__).resolve().parent / "public_app" / "app.py")
PA = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(PA)
os.environ.clear()
os.environ.update(_ENV)  # the app sets TRAPI defaults (instances, limits) that other test modules must not see

from fastapi.testclient import TestClient  # noqa: E402

RELEASE = threading.Event()


def fake_run(query, cutoff, n_papers, max_rounds, emit):  # noqa: ANN001, ANN201
    assert cutoff is None  # production: no knowledge cutoff
    emit({"type": "stage", "stage": "plan", "text": "planning"})
    emit({"type": "papers", "papers": [{"pmcid": "PMC1", "title": "t"}], "retrieval": {"found": 1}})
    emit({"type": "context", "paper": "PMC1", "paper_passages": [{"record_id": "PMC1::web::000", "text": "body"}],
          "background": [{"record_id": "KG1", "source": "MatKG co-occurrence", "text": "fact"}]})
    emit({"type": "call", "n": 1, "role": "generator", "model": "m", "paper": "PMC1", "seconds": 1, "summary": "s",
          "input": {"q": query}, "output": {"hypotheses": []}, "system": "sys"})
    emit({"type": "call", "n": 2, "role": "critic", "model": "m", "paper": "PMC1", "seconds": 2, "summary": "s",
          "input": {}, "system": "sys", "output": {"paper_did": ["x"], "reviews": [
              {"id": "H1", "sound": {"pass": True, "reason": "ok"}, "testable": {"pass": False, "reason": "no control"},
               "beyond_paper": {"pass": True, "reason": "ok"}, "fix": "add a control"}]}})
    RELEASE.wait(10)
    review = {"sound": {"pass": True, "reason": "r"}, "testable": {"pass": True, "reason": "r"},
              "beyond_paper": {"pass": True, "reason": "r"}, "fix": "", "accepted": True}
    rejected = {**review, "testable": {"pass": False, "reason": "no control"}, "fix": "add one", "accepted": False}
    rounds = [{"round": 1, "verdicts": []},
              {"round": 2, "verdicts": [], "hypotheses": [{"id": "H1", "hypothesis": "H", "builds_on": "b"},
                                                         {"id": "H2", "hypothesis": "G", "what_is_new": "w"}],
               "reviews": [review, rejected]}]
    return {"final": {"hypothesis": "H"}, "ranked": [], "papers": [],
            "per_paper": [{"paper": "PMC1", "rounds": rounds, "background_items": ["big"], "n_accepted": 1}],
            "calls": 1, "minutes": 0.1, "tokens": {"prompt": 10, "completion": 5}}


PA.RUNNER = fake_run
QUESTION = "How can the creep resistance of a refractory high-entropy alloy be improved at 1200 C?"


def login(client: TestClient, email: str, password: str = "pw-test", ip: str = "1.1.1.1") -> str:
    return client.post("/login", data={"name": "N", "email": email, "password": password, "consent": "on"},
                       headers={"x-forwarded-for": ip}).text


def wait_status(client: TestClient, rid: str, status: str) -> dict:
    for _ in range(100):
        job = client.get(f"/api/runs/{rid}").json()
        if job["status"] == status:
            return job
        time.sleep(0.05)
    raise AssertionError(f"run {rid} never reached {status}: {job['status']}")


class PublicAppTests(unittest.TestCase):
    def test_sign_in_needs_the_shared_password_and_locks_out_after_ten_failures(self) -> None:
        with TestClient(PA.app) as client:
            self.assertIn("Wrong password", login(client, "a@x.org", "nope", ip="9.9.9.9"))
            self.assertEqual(client.get("/api/me").status_code, 401)
            for _ in range(9):
                login(client, "a@x.org", "nope", ip="9.9.9.9")
            self.assertIn("Too many failed attempts", login(client, "a@x.org", ip="9.9.9.9"))
            login(client, "a@x.org", ip="8.8.8.8")
            me = client.get("/api/me").json()
            self.assertEqual(me["email"], "a@x.org")
            self.assertEqual(set(me["rating"]), {"plausibility", "testability", "usefulness", "novelty"})

    def test_runs_are_private_one_at_a_time_and_ratings_are_appended(self) -> None:
        RELEASE.clear()
        with TestClient(PA.app) as alice, TestClient(PA.app) as bob:
            login(alice, "alice@x.org")
            login(bob, "bob@x.org", ip="2.2.2.2")
            self.assertEqual(alice.post("/api/runs", json={"query": "too short"}).status_code, 400)
            self.assertEqual(alice.post("/api/runs", json={"query": QUESTION, "n_papers": 11}).status_code, 400)
            rid = alice.post("/api/runs", json={"query": QUESTION}).json()["id"]
            self.assertEqual(alice.post("/api/runs", json={"query": QUESTION}).status_code, 409)
            job = wait_status(alice, rid, "running")
            self.assertEqual((job["n_papers"], job["max_rounds"]), (6, 5))  # the "fast" defaults
            self.assertEqual(bob.get(f"/api/runs/{rid}").status_code, 404)
            self.assertEqual(alice.post(f"/api/runs/{rid}/rating", json={}).status_code, 400)  # not finished
            RELEASE.set()
            job = wait_status(alice, rid, "done")
            call = next(e for e in job["events"] if e["type"] == "call")
            self.assertNotIn("output", call)  # the light list; the full call is fetched on demand
            self.assertEqual(alice.get(f"/api/runs/{rid}/events/{call['seq']}").json()["system"], "sys")
            self.assertEqual(bob.get(f"/api/runs/{rid}/events/{call['seq']}").status_code, 404)
            paper = job["result"]["per_paper"][0]
            self.assertNotIn("rounds", paper)
            self.assertEqual([(d["fields"], d["accepted"], d["round"]) for d in paper["drafts"]],
                             [({"hypothesis": "H"}, True, 2), ({"hypothesis": "G"}, False, 2)])
            self.assertEqual(paper["drafts"][1]["review"]["testable"]["reason"], "no control")
            self.assertEqual(paper["drafts"][1]["what_is_new"], "w")
            scores = {"plausibility": 4, "testability": 3, "usefulness": 5, "novelty": 2}
            self.assertEqual(alice.post(f"/api/runs/{rid}/rating", json={**scores, "novelty": 6}).status_code, 400)
            self.assertEqual(bob.post(f"/api/runs/{rid}/rating", json=scores).status_code, 404)
            self.assertEqual(alice.post(f"/api/runs/{rid}/rating", json=scores).status_code, 200)
            self.assertEqual(alice.post(f"/api/runs/{rid}/rating", json={**scores, "novelty": 3}).status_code, 200)
            self.assertEqual(alice.get(f"/api/runs/{rid}").json()["rating"]["novelty"], 3)
            self.assertEqual(PA.q1("SELECT COUNT(*) c FROM ratings WHERE run_id=?", rid)["c"], 2)
            runs = alice.get("/api/runs").json()
            self.assertEqual((runs[0]["final"], runs[0]["rated"]), ("H", True))
            self.assertEqual(bob.get("/api/runs").json(), [])
            chat = alice.get(f"/api/runs/{rid}/chat", params={"paper": "PMC1"}).json()["messages"]
            self.assertEqual([m["kind"] for m in chat], ["generator", "critic"])
            context = alice.get(f"/api/runs/{rid}/chat", params={"paper": "PMC1"}).json()["context"]
            self.assertEqual((context["paper_passages"][0]["text"], context["background"][0]["text"],
                              context["source"]), ("body", "fact", "recorded"))
            light = next(e for e in alice.get(f"/api/runs/{rid}").json()["events"] if e["type"] == "context")
            self.assertNotIn("paper_passages", light)  # polling never sends the context itself
            self.assertEqual((chat[1]["reviews"][0]["testable"]["reason"], chat[1]["reviews"][0]["accepted"]),
                             ("no control", False))
            self.assertEqual(bob.get(f"/api/runs/{rid}/chat", params={"paper": "PMC1"}).status_code, 404)
            self.assertEqual(bob.get("/api/runs", params={"all": 1}).status_code, 403)
            bob.post("/admin", data={"password": "admin-test"})  # bob is now also the admin: read-only access
            self.assertEqual([r["email"] for r in bob.get("/api/runs", params={"all": 1}).json()], ["alice@x.org"])
            job = bob.get(f"/api/runs/{rid}").json()
            self.assertEqual((job["mine"], job["owner"]["email"]), (False, "alice@x.org"))
            self.assertEqual(len(bob.get(f"/api/runs/{rid}/chat", params={"paper": "PMC1"}).json()["messages"]), 2)
            self.assertEqual(bob.post(f"/api/runs/{rid}/rating", json=scores).status_code, 403)

    def test_admin_without_an_account_can_open_the_viewer(self) -> None:
        with TestClient(PA.app) as client:
            self.assertEqual(client.get("/", follow_redirects=False).status_code, 303)
            client.post("/admin", data={"password": "wrong"})
            self.assertEqual(client.get("/api/me").status_code, 401)
            client.post("/admin", data={"password": "admin-test"})
            self.assertEqual(client.get("/", follow_redirects=False).status_code, 200)
            me = client.get("/api/me").json()
            self.assertEqual((me["admin"], me["readonly"]), (True, True))
            self.assertEqual(client.post("/api/runs", json={"query": QUESTION}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
