"""Local web interface for the per-paper hypothesis agent (live_agent.py).

    ./.venv/bin/python live_server.py [--port 8790]
then open http://localhost:8790. Runs execute one at a time (others queue); each run is saved under live_app/runs/.
"""

from __future__ import annotations

import live_agent as LA  # noqa: I001 - first: it sets the environment before the method modules load

import argparse
import datetime as dt
import json
import queue
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent / "live_app"
RUNS = HERE / "runs"
RUNS.mkdir(parents=True, exist_ok=True)
JOBS: dict[str, dict[str, Any]] = {}
LOCK = threading.Lock()
QUEUE: queue.Queue[str] = queue.Queue()
app = FastAPI(title="Per-paper hypothesis agent")


class RunRequest(BaseModel):
    query: str = Field(min_length=20, max_length=4000)
    cutoff: str = Field(default_factory=lambda: dt.date.today().isoformat(), pattern=r"^\d{4}-\d{2}-\d{2}$")
    n_papers: int = Field(default=10, ge=1, le=15)
    max_rounds: int = Field(default=20, ge=1, le=20)
    agent_model: str = Field(default=LA.DEFAULT_AGENT, pattern="^(" + "|".join(map(__import__("re").escape, LA.AGENT_MODELS)) + ")$")


def save(job: dict[str, Any]) -> None:
    tmp = RUNS / f"{job['id']}.json.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False, default=str))
    tmp.replace(RUNS / f"{job['id']}.json")


def worker() -> None:
    while True:
        job_id = QUEUE.get()
        job = JOBS[job_id]
        last_save = [0.0]

        def emit(event: dict[str, Any]) -> None:
            with LOCK:
                event["t"] = round(time.time() - job["started_at"], 1)
                job["events"].append(event)
                if event["type"] == "stage":
                    job["stage"] = event["text"]
                if event["type"] == "papers":
                    job["papers"], job["retrieval"] = event["papers"], event["retrieval"]
                if time.time() - last_save[0] > 10:
                    save(job)
                    last_save[0] = time.time()

        job.update(status="running", started_at=time.time())
        try:
            result = LA.run(job["query"], job["cutoff"], job["n_papers"], job["max_rounds"], emit,
                            job.get("agent_model", LA.DEFAULT_AGENT))
            with LOCK:
                job.update(status="done", result=result, stage="done")
        except Exception as error:  # noqa: BLE001 - shown in the interface
            with LOCK:
                job.update(status="failed", error=f"{type(error).__name__}: {error}",
                           trace=traceback.format_exc()[-3000:])
        job["finished_at"] = time.time()
        save(job)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(HERE / "index.html")


@app.post("/api/runs")
def start(req: RunRequest) -> dict[str, Any]:
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    job = {"id": job_id, **req.model_dump(), "status": "queued", "stage": "queued", "events": [],
           "created_at": time.time(), "started_at": time.time(), "papers": [], "retrieval": None}
    with LOCK:
        JOBS[job_id] = job
    save(job)
    QUEUE.put(job_id)
    return {"id": job_id, "position": QUEUE.qsize()}


@app.get("/api/runs")
def runs() -> list[dict[str, Any]]:
    with LOCK:
        jobs = list(JOBS.values())
    return sorted(({k: j.get(k) for k in ("id", "query", "status", "created_at", "cutoff")} for j in jobs),
                  key=lambda j: -j["created_at"])


@app.get("/api/runs/{job_id}")
def get(job_id: str, since: int = 0) -> dict[str, Any]:
    with LOCK:
        job = JOBS.get(job_id)
        if job is None:
            raise HTTPException(404, "unknown run")
        out = {k: v for k, v in job.items() if k != "events"}
        out["events"] = job["events"][since:]
        out["n_events"] = len(job["events"])
        out["elapsed"] = round((job.get("finished_at") or time.time()) - job["started_at"], 1) \
            if job["status"] != "queued" else 0
    return out


def load_saved() -> None:
    for path in sorted(RUNS.glob("*.json")):
        job = json.loads(path.read_text())
        if job.get("status") in ("queued", "running"):
            job.update(status="failed", error="the server stopped before this run finished")
        JOBS[job["id"]] = job


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    load_saved()
    threading.Thread(target=worker, daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
