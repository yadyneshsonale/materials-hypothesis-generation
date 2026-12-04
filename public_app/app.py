"""Public site of the per-paper hypothesis agent (production: no knowledge cutoff).

Visitors sign in with a name, an email and the shared password, then
  - submit a research question; the agents (live_agent.run with cutoff=None: gpt-6.1-terra agents, gpt-5.4-mini
    screen) retrieve open-access papers, generate and critique hypotheses per paper and pick the best in a tournament;
  - follow the run live, optionally with the full agent conversation (every model call's input and output);
  - see their earlier sessions and rate each hypothesis on plausibility, testability, usefulness and novelty (1-5).
Everything is recorded in data/app.db (SQLite, WAL), backed up hourly to data/backups/.

Config (app.env, read by run.sh): MHG_SHARED_PASSWORD, MHG_ADMIN_PASSWORD, MHG_SECRET, MHG_STOP_AT (epoch),
MHG_HTTPS_ONLY (1 behind the public HTTPS link), MHG_MAX_PARALLEL_RUNS (default 5), MHG_DATA_DIR (default data/).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
os.environ.setdefault("MATHG_MAX_PER_DEPLOYMENT", "32")  # a burst probe: 0 refusals at 24 in flight per instance
os.environ.setdefault("MATHG_PERPAPER_WORKERS", "6")
os.environ.setdefault("MATHG_TRAPI_INSTANCES", "https://trapi.research.microsoft.com/gcr/shared,"
                                               "https://trapi.research.microsoft.com/redmond/interactive")
os.environ.setdefault("MATHG_WORKLOAD_ID", "mathypogen-public")

import live_agent as LA  # noqa: E402 - after the environment above
import llm_client as lc  # noqa: E402

import asyncio  # noqa: E402
import datetime as dt  # noqa: E402
import contextlib  # noqa: E402
import csv  # noqa: E402
import hashlib  # noqa: E402
import hmac  # noqa: E402
import html  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import queue  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import uuid  # noqa: E402
from collections import defaultdict, deque  # noqa: E402
from typing import Any  # noqa: E402

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

SHARED = os.environ["MHG_SHARED_PASSWORD"]
ADMIN = os.environ["MHG_ADMIN_PASSWORD"]
SECRET = os.environ["MHG_SECRET"]
STOP_AT = float(os.environ.get("MHG_STOP_AT", "0") or 0)
MAX_PARALLEL = int(os.environ.get("MHG_MAX_PARALLEL_RUNS", "5"))
DATA = Path(os.environ.get("MHG_DATA_DIR") or HERE / "data")
DB = DATA / "app.db"
BACKUPS = DATA / "backups"
STATIC = HERE / "static"
MAX_QUEUED = 40
NGROK_REQ, NGROK_BYTES = 20000, 1024 ** 3  # free-plan monthly quotas
LIMITS = {"n_papers": (1, 10, 6), "max_rounds": (1, 20, 5)}  # min, max, default ("fast")
TRAPI_UNBLOCK = 3900  # TRAPI lifts a retry-flood block after 60 min
RUNNER = LA.run  # tests replace it
SAMPLES = [
    "For a refractory high-entropy alloy such as NbMoTaW intended for turbine components, what single intervention "
    "could improve oxidation resistance at 1000-1200 °C without losing room-temperature compressive ductility?",
    "How could the creep resistance of a B2-strengthened AlCrFeNi-type high-entropy alloy be raised at 700-800 °C "
    "while keeping its density below 7.5 g/cm³?",
    "Which processing route could suppress the embrittling sigma phase in CoCrFeNi-based high-entropy alloys during "
    "long-term exposure at 700 °C, while keeping their high-temperature strength?",
    "What alloying change could stabilise L1₂ precipitates in a CoCrFeNiAlTi high-entropy superalloy against "
    "coarsening at 900 °C?",
    "How can the room-temperature ductility of a refractory high-entropy alloy (e.g. HfNbTaTiZr or NbMoTaW) be "
    "improved without lowering its yield strength at 1200 °C?",
]
RATING = {  # the 1-5 anchors of the expert rating (rq_judge.RQ_SYSTEM), plus novelty
    "plausibility": ("Is it scientifically sound for this material and these conditions?",
                     ["Physically wrong, or contradicts well-established knowledge", "Doubtful: major scientific "
                      "problems", "Possible, but with notable gaps or questionable steps", "Sound, with minor issues",
                      "Fully sound and convincing"]),
    "testability": ("Could it be clearly tested, and would the proposed test decide it?",
                    ["Cannot be tested as written, or too vague to test", "A test is mentioned, but it would not "
                     "really decide the question", "Testable, but the test is weak, incomplete or impractical",
                     "Clear, feasible test with minor gaps", "Clear, feasible test with a decisive criterion for "
                     "proving it wrong"]),
    "usefulness": ("Would it help a researcher working on exactly this question?",
                   ["Not useful: off-topic, trivial or wrong", "Of little use", "Moderately useful",
                    "Useful: worth testing", "Very useful: I would want to see it tested"]),
    "novelty": ("Does it go beyond what is already known or done?",
                ["Already known or standard practice", "A minor variation of known work",
                 "Some new element, but close to existing work", "A clearly new combination, mechanism or condition",
                 "Highly original, yet credible"]),
}

# ---------------------------------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  created REAL NOT NULL, last_login REAL, logins INTEGER DEFAULT 0, welcomed REAL);
CREATE TABLE IF NOT EXISTS logins (id INTEGER PRIMARY KEY, user_id INTEGER, ts REAL, ip_hash TEXT, user_agent TEXT,
  ok INTEGER);
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, query TEXT NOT NULL,
  n_papers INTEGER NOT NULL, max_rounds INTEGER NOT NULL, status TEXT NOT NULL, stage TEXT, submitted REAL NOT NULL,
  started REAL, finished REAL, papers_json TEXT, retrieval_json TEXT, result_json TEXT, error TEXT, trace TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, calls INTEGER, minutes REAL);
CREATE TABLE IF NOT EXISTS run_events (run_id TEXT NOT NULL, seq INTEGER NOT NULL, ts REAL NOT NULL, type TEXT,
  data TEXT NOT NULL, PRIMARY KEY (run_id, seq));
CREATE TABLE IF NOT EXISTS ratings (id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, user_id INTEGER NOT NULL,
  plausibility INTEGER NOT NULL, testability INTEGER NOT NULL, usefulness INTEGER NOT NULL, novelty INTEGER NOT NULL,
  comment TEXT, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, requests INTEGER DEFAULT 0, bytes INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS runs_user ON runs(user_id);
CREATE INDEX IF NOT EXISTS ratings_run ON ratings(run_id);
"""
_db_lock = threading.Lock()


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def q1(sql: str, *a: Any) -> sqlite3.Row | None:
    with contextlib.closing(db()) as con:
        return con.execute(sql, a).fetchone()


def qall(sql: str, *a: Any) -> list[sqlite3.Row]:
    with contextlib.closing(db()) as con:
        return con.execute(sql, a).fetchall()


def exe(sql: str, *a: Any) -> int:
    with _db_lock, contextlib.closing(db()) as con:
        return con.execute(sql, a).lastrowid


def init_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(db()) as con:
        con.executescript(SCHEMA)


# ---------------------------------------------------------------------------------------------- runs
JOBS: queue.Queue[str] = queue.Queue()
BLOCKED_AT = [0.0]


def _unblock_trapi() -> None:
    """A 403 stops every TRAPI call of the process (llm_client); TRAPI lifts such a block after 60 min."""
    if lc._TRAPI_BLOCKED.is_set():
        if not BLOCKED_AT[0]:
            BLOCKED_AT[0] = time.time()
        elif time.time() - BLOCKED_AT[0] > TRAPI_UNBLOCK:
            lc._TRAPI_BLOCKED.clear()
            BLOCKED_AT[0] = 0.0


def run_job(rid: str) -> None:
    row = q1("SELECT * FROM runs WHERE id=?", rid)
    if not row or row["status"] != "queued":
        return
    _unblock_trapi()
    started = time.time()
    exe("UPDATE runs SET status='running', started=?, stage='starting' WHERE id=?", started, rid)
    lock = threading.Lock()
    seq = [0]

    def emit(event: dict[str, Any]) -> None:
        with lock:
            event["t"] = round(time.time() - started, 1)
            exe("INSERT INTO run_events(run_id, seq, ts, type, data) VALUES (?,?,?,?,?)", rid, seq[0], time.time(),
                event.get("type"), json.dumps(event, ensure_ascii=False, default=str))
            seq[0] += 1
            if event.get("type") == "stage":
                exe("UPDATE runs SET stage=? WHERE id=?", str(event.get("text", ""))[:300], rid)
            elif event.get("type") == "papers":
                exe("UPDATE runs SET papers_json=?, retrieval_json=? WHERE id=?",
                    json.dumps(event.get("papers"), ensure_ascii=False),
                    json.dumps(event.get("retrieval"), ensure_ascii=False, default=str), rid)

    try:
        result = RUNNER(row["query"], None, row["n_papers"], row["max_rounds"], emit)
        tokens = result.get("tokens") or {}
        exe("UPDATE runs SET status='done', stage='done', finished=?, result_json=?, prompt_tokens=?, "
            "completion_tokens=?, calls=?, minutes=? WHERE id=?", time.time(),
            json.dumps(result, ensure_ascii=False, default=str), tokens.get("prompt"), tokens.get("completion"),
            result.get("calls"), result.get("minutes"), rid)
    except Exception as error:  # noqa: BLE001 - shown to the user
        if isinstance(error, lc.TrapiBlocked):
            message = "The model service is temporarily blocking requests; please try again in about an hour."
        elif isinstance(error, ValueError):
            message = str(error)
        else:
            message = f"The run failed ({type(error).__name__}). Please try again or rephrase the question."
        exe("UPDATE runs SET status='failed', stage='failed', finished=?, error=?, trace=? WHERE id=?", time.time(),
            message, f"{type(error).__name__}: {error}\n{traceback.format_exc()[-4000:]}", rid)


def worker() -> None:
    while True:
        rid = JOBS.get()
        try:
            run_job(rid)
        except Exception:  # noqa: BLE001 - a worker must survive
            traceback.print_exc()


def queue_position(submitted: float) -> int:
    """Runs that must start before this queued one can (beyond the free run slots)."""
    ahead = q1("SELECT COUNT(*) c FROM runs WHERE status='queued' AND submitted < ?", submitted)["c"]
    running = q1("SELECT COUNT(*) c FROM runs WHERE status='running'")["c"]
    return max(0, ahead + running - MAX_PARALLEL + 1)


def last_drafts(paper: dict[str, Any]) -> list[dict[str, Any]]:
    """A paper's hypotheses of its last critique round, each with the critic's verdict: the accepted ones (some may
    have been merged as near-duplicates before the tournament) and, for a dropped paper, its final rejected drafts."""
    rounds = [r for r in paper.get("rounds") or [] if r.get("hypotheses")]
    if not rounds:
        return []
    last = rounds[-1]
    out = []
    for hy, review in zip(last["hypotheses"], last.get("reviews") or []):
        out.append({"round": last["round"], "accepted": bool(review.get("accepted")),
                    "builds_on": hy.get("builds_on", ""), "what_is_new": hy.get("what_is_new", ""),
                    "fields": {k: v for k, v in hy.items() if k not in ("id", "builds_on", "what_is_new")},
                    "review": {**{c: review.get(c) for c in LA.P.CRITERIA}, "fix": review.get("fix", "")}})
    return out


def slim_result(result: dict[str, Any]) -> dict[str, Any]:
    """What the page shows: no per-round logs (the conversation view has them) and no per-paper backgrounds; each
    paper's last-round hypotheses with their verdicts."""
    out = {k: v for k, v in result.items() if k != "per_paper"}
    out["per_paper"] = [{**{k: p.get(k) for k in ("paper", "title", "grade", "n_rounds", "n_accepted")},
                         "drafts": last_drafts(p)} for p in result.get("per_paper") or []]
    return out


LIGHT_DROP = ("input", "output", "system", "paper_passages", "background")


def light(event: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in event.items() if k not in LIGHT_DROP}


def run_payload(row: sqlite3.Row, since: int | None) -> dict[str, Any]:
    out: dict[str, Any] = {k: row[k] for k in ("id", "query", "n_papers", "max_rounds", "status", "stage",
                                               "submitted", "started", "finished", "error", "calls", "minutes")}
    end = row["finished"] or time.time()
    out["elapsed"] = round(end - row["started"], 1) if row["started"] else 0
    out["position"] = queue_position(row["submitted"]) if row["status"] == "queued" else 0
    out["papers"] = json.loads(row["papers_json"]) if row["papers_json"] else []
    out["retrieval"] = json.loads(row["retrieval_json"]) if row["retrieval_json"] else None
    out["result"] = slim_result(json.loads(row["result_json"])) if row["result_json"] else None
    if since is not None:
        events = qall("SELECT seq, data FROM run_events WHERE run_id=? AND seq>=? ORDER BY seq", row["id"], since)
        out["events"] = [{**light(json.loads(e["data"])), "seq": e["seq"]} for e in events]
        out["n_events"] = since + len(events)
    rating = q1("SELECT plausibility, testability, usefulness, novelty, comment, ts FROM ratings WHERE run_id=? "
                "ORDER BY id DESC LIMIT 1", row["id"])
    out["rating"] = dict(rating) if rating else None
    return out


# ---------------------------------------------------------------------------------------------- app
def backups() -> None:
    BACKUPS.mkdir(parents=True, exist_ok=True)
    while True:
        time.sleep(3600)
        try:
            dst = BACKUPS / f"app_{time.strftime('%Y%m%d_%H%M')}.db"
            with contextlib.closing(db()) as src, contextlib.closing(sqlite3.connect(dst)) as copy:
                src.backup(copy)
            for old in sorted(BACKUPS.glob("app_*.db"))[:-96]:
                old.unlink()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def recover() -> None:
    """After a restart: a run that was running cannot resume (it is marked failed); queued runs are queued again."""
    exe("UPDATE runs SET status='failed', stage='failed', finished=?, error='The server restarted during this run; "
        "please submit it again.' WHERE status='running'", time.time())
    for r in qall("SELECT id FROM runs WHERE status='queued' ORDER BY submitted"):
        JOBS.put(r["id"])


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):  # noqa: ANN201
    init_db()
    LA.use_production_models()
    recover()
    for _ in range(MAX_PARALLEL):
        threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=backups, daemon=True).start()
    threading.Thread(target=warm_contexts, daemon=True).start()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=800)
app.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie="mhg_session", max_age=7 * 86400,
                   same_site="lax", https_only=os.environ.get("MHG_HTTPS_ONLY") == "1")


@app.middleware("http")  # registered last = outermost: counts the compressed bytes that leave through the tunnel
async def usage(request: Request, call_next):  # noqa: ANN001, ANN201
    resp = await call_next(request)
    size = int(resp.headers.get("content-length") or 0)
    try:
        exe("INSERT INTO usage(day, requests, bytes) VALUES (?,1,?) ON CONFLICT(day) DO UPDATE SET "
            "requests=requests+1, bytes=bytes+?", time.strftime("%Y-%m-%d"), size, size)
    except sqlite3.Error:
        pass
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


app.mount("/static", StaticFiles(directory=STATIC), name="static")
FAILS: dict[str, deque[float]] = defaultdict(deque)
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")
    return forwarded.split(",")[0].strip()


def ip_hash(ip: str) -> str:
    return hmac.new(SECRET.encode(), ip.encode(), hashlib.sha256).hexdigest()[:16]


def user_id(request: Request) -> int:
    uid = request.session.get("uid")
    if not uid or not q1("SELECT id FROM users WHERE id=?", uid):
        raise HTTPException(401, "not signed in")
    return int(uid)


def viewer(request: Request) -> tuple[int | None, bool]:
    """(signed-in user id or None, admin). The admin (signed in at /admin) may view every run, read-only."""
    uid = request.session.get("uid")
    if uid and not q1("SELECT id FROM users WHERE id=?", uid):
        uid = None
    admin = bool(request.session.get("admin"))
    if not uid and not admin:
        raise HTTPException(401, "not signed in")
    return (int(uid) if uid else None), admin


def own_run(request: Request, rid: str) -> sqlite3.Row:
    """The run, if the viewer owns it or is the admin."""
    uid, admin = viewer(request)
    row = q1("SELECT * FROM runs WHERE id=?", rid)
    if not row or not (admin or row["user_id"] == uid):
        raise HTTPException(404, "unknown run")
    return row


def until_text() -> str:
    return time.strftime("%a %d %b, %H:%M UTC", time.gmtime(STOP_AT)) if STOP_AT else ""


def login_page(msg: str = "") -> HTMLResponse:
    page = (STATIC / "login.html").read_text()
    return HTMLResponse(page.replace("{{MSG}}", html.escape(msg)).replace("{{UNTIL}}", html.escape(until_text())))


@app.get("/login")
def login_get(request: Request):  # noqa: ANN201
    if request.session.get("uid"):
        return RedirectResponse("/", 303)
    return login_page()


@app.post("/login")
async def login_post(request: Request):  # noqa: ANN201
    form = await request.form()
    ip = client_ip(request)
    now = time.time()
    fails = FAILS[ip]
    while fails and now - fails[0] > 600:
        fails.popleft()
    if len(fails) >= 10:
        return login_page("Too many failed attempts. Please wait 10 minutes.")
    name = str(form.get("name") or "").strip()[:80]
    email = str(form.get("email") or "").strip().lower()[:254]
    password = str(form.get("password") or "")
    if not name or not EMAIL.match(email):
        return login_page("Please enter your name and a valid email address.")
    if form.get("consent") != "on":
        return login_page("Please accept the research-recording notice to continue.")
    agent = request.headers.get("user-agent", "")[:300]
    if not hmac.compare_digest(password.encode(), SHARED.encode()):
        fails.append(now)
        exe("INSERT INTO logins(user_id, ts, ip_hash, user_agent, ok) VALUES (NULL,?,?,?,0)", now, ip_hash(ip), agent)
        return login_page("Wrong password.")
    row = q1("SELECT id FROM users WHERE email=?", email)
    if row:
        uid = row["id"]
        exe("UPDATE users SET name=?, last_login=?, logins=logins+1 WHERE id=?", name, now, uid)
    else:
        uid = exe("INSERT INTO users(email, name, created, last_login, logins) VALUES (?,?,?,?,1)", email, name, now,
                  now)
    exe("INSERT INTO logins(user_id, ts, ip_hash, user_agent, ok) VALUES (?,?,?,?,1)", uid, now, ip_hash(ip), agent)
    request.session.clear()
    request.session["uid"] = uid
    return RedirectResponse("/", 303)


@app.get("/logout")
def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/login", 303)


@app.get("/")
def index(request: Request):  # noqa: ANN201
    if not request.session.get("uid") and not request.session.get("admin"):
        return RedirectResponse("/login", 303)
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/me")
def me(request: Request) -> dict[str, Any]:
    uid, admin = viewer(request)
    row = q1("SELECT name, email, welcomed FROM users WHERE id=?", uid) if uid else None
    who = {"name": row["name"], "email": row["email"], "welcomed": bool(row["welcomed"])} if row else \
        {"name": "Admin", "email": "", "welcomed": True}
    return {**who, "admin": admin, "readonly": row is None, "until": until_text(), "limits": LIMITS, "samples": SAMPLES,
            "rating": RATING, "parallel": MAX_PARALLEL,
            "models": {"agents": LA.PROD_MAIN, "critic": LA.PROD_CRITIC, "fallback": LA.PROD_FALLBACK,
                       "screen": LA.PROD_SCREEN}}


@app.post("/api/welcome")
def welcomed(request: Request) -> dict[str, bool]:
    exe("UPDATE users SET welcomed=? WHERE id=?", time.time(), user_id(request))
    return {"ok": True}


def _int(value: Any, name: str) -> int:
    low, high, default = LIMITS[name]
    try:
        n = int(value if value not in (None, "") else default)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{name} must be a whole number") from None
    if not low <= n <= high:
        raise HTTPException(400, f"{name} must be between {low} and {high}")
    return n


@app.post("/api/runs")
async def submit(request: Request) -> dict[str, Any]:
    uid = user_id(request)
    body = await request.json()
    query = " ".join(str(body.get("query") or "").split())
    if not 20 <= len(query) <= 4000:
        raise HTTPException(400, "Please write a full research question (20 to 4000 characters).")
    n_papers, max_rounds = _int(body.get("n_papers"), "n_papers"), _int(body.get("max_rounds"), "max_rounds")
    if STOP_AT and time.time() > STOP_AT:
        raise HTTPException(503, "The site has closed.")
    with _db_lock, contextlib.closing(db()) as con:  # the checks and the insert are one step
        if con.execute("SELECT 1 FROM runs WHERE user_id=? AND status IN ('queued','running')", (uid,)).fetchone():
            raise HTTPException(409, "You already have a run in progress; please wait for it to finish.")
        if con.execute("SELECT COUNT(*) FROM runs WHERE status='queued'").fetchone()[0] >= MAX_QUEUED:
            raise HTTPException(503, "The queue is full; please try again in a few minutes.")
        rid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        submitted = time.time()
        con.execute("INSERT INTO runs(id, user_id, query, n_papers, max_rounds, status, stage, submitted) VALUES "
                    "(?,?,?,?,?,'queued','queued',?)", (rid, uid, query, n_papers, max_rounds, submitted))
    JOBS.put(rid)
    return {"id": rid, "position": queue_position(submitted)}


@app.get("/api/runs")
def my_runs(request: Request, all: int = 0) -> list[dict[str, Any]]:  # noqa: A002 - the query parameter's name
    """The viewer's runs; with all=1, the admin gets every user's runs."""
    uid, admin = viewer(request)
    if all and not admin:
        raise HTTPException(403, "admin only")
    if not all and uid is None:
        return []
    rows = qall("SELECT r.id, r.query, r.status, r.submitted, r.minutes, r.n_papers, r.max_rounds, r.error, "
                "u.name, u.email, (SELECT COUNT(*) FROM ratings x WHERE x.run_id=r.id) rated, "
                "json_extract(r.result_json, '$.final.hypothesis') final, "
                "json_extract(r.result_json, '$.summary.accepted') accepted FROM runs r JOIN users u ON u.id=r.user_id "
                + ("" if all else "WHERE r.user_id=? ") + "ORDER BY r.submitted DESC", *([] if all else [uid]))
    return [{**dict(r), "rated": bool(r["rated"]), "final": (r["final"] or "")[:400]} for r in rows]


@app.get("/api/runs/{rid}")
async def get_run(request: Request, rid: str, since: int = 0, wait: int = 0) -> dict[str, Any]:
    """With wait=1, waits (up to 25 s) until the run has new events and 6 s have passed, or the run ends, so a
    watching page sends few requests through the tunnel."""
    row = own_run(request, rid)
    if wait and row["status"] in ("queued", "running"):
        started = time.time()
        while time.time() - started < 25:
            await asyncio.sleep(1.0)
            row = q1("SELECT * FROM runs WHERE id=?", rid)
            if row["status"] not in ("queued", "running"):
                break
            if time.time() - started >= 6 and q1("SELECT 1 FROM run_events WHERE run_id=? AND seq>=?", rid, since):
                break
    out = run_payload(row, since)
    uid, admin = viewer(request)
    out["mine"] = row["user_id"] == uid
    if admin:
        owner = q1("SELECT name, email FROM users WHERE id=?", row["user_id"])
        out["owner"] = dict(owner) if owner else None
    return out


CHAT_DROP = ("supporting_evidence_ids", "conflicting_evidence_ids", "citation_validation", "id")


@app.get("/api/runs/{rid}/chat")
def chat(request: Request, rid: str, paper: str) -> dict[str, Any]:
    """One paper's generator and critic calls (or cross-paper synthesizer and critic_synth when paper='__synth__'),
    in order, as compact chat messages."""
    own_run(request, rid)
    if paper == "__synth__":
        rows = qall("SELECT seq, data FROM run_events WHERE run_id=? AND type='call' AND "
                    "json_extract(data, '$.role') IN ('synthesizer','synthesizer_revise','critic_synth') "
                    "ORDER BY seq", rid)
    else:
        rows = qall("SELECT seq, type, data FROM run_events WHERE run_id=? AND type IN ('call','critique_retrieval') "
                    "AND json_extract(data, '$.paper')=? ORDER BY seq", rid, paper)
    messages = []
    for row in rows:
        event = json.loads(row["data"])
        if event.get("type") == "critique_retrieval":
            messages.append({"seq": row["seq"], "kind": "retrieval", "round": event.get("round"),
                             "added": event.get("added") or []})
            continue
        role = str(event.get("role", ""))
        out = event.get("output") if isinstance(event.get("output"), dict) else {}
        base = {"seq": row["seq"], "role": role, "model": event.get("model"), "seconds": event.get("seconds"),
                "t": event.get("t")}
        if role.startswith(("generator", "synthesizer")):
            hyps = [{k: v for k, v in h.items() if k not in CHAT_DROP} for h in out.get("hypotheses") or []
                    if isinstance(h, dict)]
            messages.append({**base, "kind": "generator", "hypotheses": hyps})
        elif role in ("critic", "critic_synth"):
            reviews = []
            for review in out.get("reviews") or []:
                if not isinstance(review, dict):
                    continue
                verdict = {c: {"pass": (review.get(c) or {}).get("pass") is True,
                               "reason": str((review.get(c) or {}).get("reason", ""))}
                           if isinstance(review.get(c), dict) else {"pass": False, "reason": ""}
                           for c in LA.P.CRITERIA}
                reviews.append({"id": review.get("id"), **verdict, "fix": review.get("fix", ""),
                                "evidence_quote": review.get("evidence_quote", ""),
                                "accepted": all(v["pass"] for v in verdict.values())})
            messages.append({**base, "kind": "critic", "reviews": reviews,
                             **{k: out.get(k) or [] for k in ("paper_did", "paper_reported", "paper_proposed")}})
    return {"paper": paper, "messages": messages,
            "context": None if paper == "__synth__" else paper_context(rid, paper)}


def paper_context(rid: str, paper: str) -> dict[str, Any] | None:
    """The paper passages and background the paper's generator and critic read (recorded since 2 Dec). Older runs:
    a finished run's stored background record IDs, with the teaching-text passages in full from the corpus, and the
    paper's passages rebuilt from the cached full text by the same function; a failed run (nothing stored) has its
    context recomputed with the same functions and inputs."""
    row = q1("SELECT data FROM run_events WHERE run_id=? AND type='context' AND json_extract(data, '$.paper')=?",
             rid, paper)
    if row:
        event = json.loads(row["data"])
        return {"paper_passages": event.get("paper_passages") or [], "background": event.get("background") or [],
                "source": "recorded"}
    run = q1("SELECT query, submitted, papers_json, result_json FROM runs WHERE id=?", rid)
    card = next((p for p in json.loads(run["papers_json"] or "[]") if p.get("pmcid") == paper), None) if run else None
    if card is None:
        return None
    result = json.loads(run["result_json"]) if run["result_json"] else {}
    log = next((p for p in result.get("per_paper") or [] if p.get("paper") == paper), None)
    if log is None:
        return {**rebuild_context(run["query"], run["submitted"], card), "source": "recomputed"}
    texts = {r["record_id"]: r for r in LA.P.MT.load()}
    background = [{**b, "text": texts[b["record_id"]]["text"]} if b.get("record_id") in texts else b
                  for b in log.get("background_items") or []]
    return {"paper_passages": paper_passages(card), "background": background, "source": "stored"}


def paper_passages(card: dict[str, Any]) -> list[dict[str, Any]]:
    entry = {"pmcid": card["pmcid"], "title": card.get("title", ""), "doi": card.get("doi"), "latest_date": "",
             "dates": {}}
    try:
        return [LA.P.item(r) for r in LA.P.paper_text(entry)]
    except Exception:  # noqa: BLE001 - the cached full text may be missing
        return []


_REBUILT: dict[tuple[str, float, str], dict[str, Any]] = {}


def rebuild_context(query: str, submitted: float, card: dict[str, Any]) -> dict[str, Any]:
    key = (query, submitted, card["pmcid"])
    if key not in _REBUILT:
        cutoff = (dt.date.fromtimestamp(submitted) + dt.timedelta(days=1)).isoformat()  # as live_agent.run set it
        entry = {"pmcid": card["pmcid"], "title": card.get("title", "")}
        harness = LA.LiveHarness(query, cutoff, lambda event: None, production=True)
        background = LA.P.text_records(query, entry, cutoff) + LA.P.kg_records(harness, entry)
        _REBUILT[key] = {"paper_passages": paper_passages(card), "background": [LA.P.item(r) for r in background]}
    return _REBUILT[key]


def warm_contexts() -> None:
    """Recompute, once at startup, the contexts of failed runs from before the context was recorded (slow)."""
    for run in qall("SELECT id, query, submitted, papers_json FROM runs WHERE status='failed' AND result_json IS NULL "
                    "AND papers_json IS NOT NULL"):
        if q1("SELECT 1 FROM run_events WHERE run_id=? AND type='context'", run["id"]):
            continue
        for card in json.loads(run["papers_json"]):
            try:
                rebuild_context(run["query"], run["submitted"], card)
            except Exception:  # noqa: BLE001 - shown as unavailable later
                traceback.print_exc()


@app.get("/api/runs/{rid}/events/{seq}")
def get_event(request: Request, rid: str, seq: int) -> dict[str, Any]:
    own_run(request, rid)
    row = q1("SELECT data FROM run_events WHERE run_id=? AND seq=?", rid, seq)
    if not row:
        raise HTTPException(404, "unknown event")
    return json.loads(row["data"])


@app.post("/api/runs/{rid}/rating")
async def rate(request: Request, rid: str) -> dict[str, Any]:
    row = own_run(request, rid)
    if row["user_id"] != request.session.get("uid"):
        raise HTTPException(403, "Only the person who asked the question can rate it.")
    if row["status"] != "done":
        raise HTTPException(400, "Only a finished run can be rated.")
    body = await request.json()
    scores = {}
    for key in RATING:
        try:
            scores[key] = int(body.get(key))
        except (TypeError, ValueError):
            scores[key] = 0
        if not 1 <= scores[key] <= 5:
            raise HTTPException(400, f"Please rate {key} from 1 to 5.")
    exe("INSERT INTO ratings(run_id, user_id, plausibility, testability, usefulness, novelty, comment, ts) VALUES "
        "(?,?,?,?,?,?,?,?)", rid, row["user_id"], *scores.values(), str(body.get("comment") or "").strip()[:4000],
        time.time())
    return {"ok": True}


# ---------------------------------------------------------------------------------------------- admin
def is_admin(request: Request) -> bool:
    return bool(request.session.get("admin"))


LATEST = "id IN (SELECT MAX(id) FROM ratings GROUP BY run_id)"
TABLES = ("users", "logins", "runs", "ratings", "usage", "run_events")


@app.get("/admin")
def admin(request: Request) -> HTMLResponse:
    if not is_admin(request):
        return HTMLResponse('<form method="post" style="font-family:sans-serif;margin:3em">Admin password: '
                            '<input type="password" name="password" autofocus> <button>Enter</button></form>')
    use = q1("SELECT COALESCE(SUM(requests),0) r, COALESCE(SUM(bytes),0) b FROM usage WHERE day LIKE ?",
             time.strftime("%Y-%m") + "%")
    tokens = q1("SELECT COALESCE(SUM(prompt_tokens),0) p, COALESCE(SUM(completion_tokens),0) c FROM runs")
    stats = {
        "users": q1("SELECT COUNT(*) c FROM users")["c"],
        "runs": {s: q1("SELECT COUNT(*) c FROM runs WHERE status=?", s)["c"]
                 for s in ("queued", "running", "done", "failed")},
        "ratings": q1("SELECT COUNT(*) c FROM ratings")["c"],
        "rated_runs": q1("SELECT COUNT(DISTINCT run_id) c FROM ratings")["c"],
        "mean_rating": {k: q1(f"SELECT AVG({k}) a FROM ratings WHERE {LATEST}")["a"] for k in RATING},
        "tokens": {"prompt": tokens["p"], "completion": tokens["c"]},
        "mean_minutes": q1("SELECT AVG(minutes) m FROM runs WHERE status='done'")["m"],
        "trapi_blocked": lc._TRAPI_BLOCKED.is_set(),
        "ngrok_requests_this_month": f"{use['r']} / {NGROK_REQ} ({100 * use['r'] / NGROK_REQ:.0f}%)",
        "ngrok_bytes_this_month": f"{use['b'] / 1e6:.1f} MB / 1024 MB ({100 * use['b'] / NGROK_BYTES:.0f}%)",
        "stops_at": until_text(),
    }
    recent = qall("SELECT r.id, u.name, r.status, r.minutes, substr(r.query, 1, 90) q, r.error FROM runs r "
                  "JOIN users u ON u.id=r.user_id ORDER BY r.submitted DESC LIMIT 200")
    warn = "<p style='color:#b00'><b>Warning: over 70% of an ngrok free-plan quota.</b></p>" if (
        use["r"] > 0.7 * NGROK_REQ or use["b"] > 0.7 * NGROK_BYTES) else ""
    links = " | ".join(f'<a href="/admin/export/{t}.csv">{t}.csv</a>' for t in TABLES)
    table = "".join(f"<tr><td><a href='/#{html.escape(r['id'])}'>{html.escape(r['id'])}</a></td><td>{html.escape(r['name'])}</td><td>{r['status']}</td>"
                    f"<td>{r['minutes'] or ''}</td><td>{html.escape(r['q'])}</td>"
                    f"<td>{html.escape(r['error'] or '')}</td></tr>" for r in recent)
    return HTMLResponse(f"<div style='font-family:sans-serif;margin:2em'><h2>Hypothesis agent admin</h2>{warn}"
                        f"<p style='font-size:16px'><a href='/#all'><b>Browse every user's sessions →</b></a> (results, papers, "
                        f"the generator–critic chat and ratings; read-only)</p>"
                        f"<pre>{html.escape(json.dumps(stats, indent=1, default=str))}</pre><p>Export: {links} | "
                        f"<a href='/admin/export/all.json'>all.json</a> (without run_events)</p>"
                        f"<table border=1 cellpadding=4 style='border-collapse:collapse;font-size:13px'>"
                        f"<tr><th>run</th><th>user</th><th>status</th><th>min</th><th>question</th><th>error</th></tr>"
                        f"{table}</table></div>")


@app.post("/admin")
async def admin_login(request: Request) -> RedirectResponse:
    form = await request.form()
    if hmac.compare_digest(str(form.get("password") or "").encode(), ADMIN.encode()):
        request.session["admin"] = True
    return RedirectResponse("/admin", 303)


@app.get("/admin/export/{name}")
def export(request: Request, name: str) -> Response:
    if not is_admin(request):
        raise HTTPException(403)
    if name == "all.json":
        return JSONResponse({t: [dict(r) for r in qall(f"SELECT * FROM {t}")] for t in TABLES if t != "run_events"})
    table = name.removesuffix(".csv")
    if table not in TABLES:
        raise HTTPException(404)
    rows = qall(f"SELECT * FROM {table}")
    buf = io.StringIO()
    writer = csv.writer(buf)
    if rows:
        writer.writerow(rows[0].keys())
        writer.writerows(tuple(r) for r in rows)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{table}.csv"'})


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "queued": JOBS.qsize(), "trapi_blocked": lc._TRAPI_BLOCKED.is_set()}
