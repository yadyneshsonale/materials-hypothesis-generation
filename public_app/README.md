# Public site of the hypothesis agent

A password-protected web app, shared through an ngrok tunnel, that runs the per-paper method (`perpaper_loop.py`,
loop.md 28) live on any research question. Users can:
- follow the agents as they work;
- optionally read the full agent conversation;
- reopen their earlier sessions;
- rate each final hypothesis.

It is the production version of the local interface (`live_server.py`). There is **no knowledge cutoff**: papers up to
today are searched, and runs are not leakage-controlled.

## What a run does (`live_agent.run(query, cutoff=None, ...)`)
1. **Search.** gpt-6.1-terra plans a literature search. Europe PMC finds open-access full-text research articles (no
   reviews or preprints); the searches run in parallel.
2. **Screen and read.** gpt-5.4-mini grades titles and abstracts. The most relevant papers, at most one per first
   author, are read in full.
3. **Per paper, in parallel:** the generator writes 3 hypotheses from the paper and background knowledge (teaching
   texts and MatKG). The critic checks them; it never sees the question. The generator revises until one passes, or
   until the round limit, in which case the paper is dropped.
4. **Tournament.** The accepted hypotheses compete pairwise on the question.

Models:
- gpt-6.1-terra runs every agent except the screen. The critic and the tournament judge use high reasoning effort.
- gpt-6.1-sol is used if a terra call fails.
- gpt-6.1-terra was chosen after a burst probe on 2026-11-21. It answered 72/72 calls with up to 24 in flight on
  each of gcr/shared and redmond/interactive, at about 24 s per call. gpt-6.1-sol was refused on redmond and took
  about 68 s per call.

Run size: "fast" by default (6 papers, at most 5 rounds); users may raise it to 10 papers and 20 rounds.

## Running it
```
cp public_app/app.env.example public_app/app.env   # fill in the passwords and a random secret; never commit it
public_app/run.sh                                   # run detached; ./run.sh stop stops everything
```
`run.sh` supervises two processes and restarts either if it dies (checked every 20 s):
- uvicorn, on 127.0.0.1:8810;
- `ngrok http 8810`.

The public URL is written to `public_url.txt`. Everything stops 72 h after the first launch (the deadline is kept in
`.stop_at`). Logs are in `logs/`; `logs/trapi.jsonl` has one line per TRAPI response.

## Concurrency
- Up to `MHG_MAX_PARALLEL_RUNS` (5) runs at once; the others wait in a queue, and each user has one run at a time.
- Up to 32 requests are in flight per deployment, split over both TRAPI instances.
- The shared Retry-After gate and the 403 stop of `llm_client.py` apply.

## Data (`data/app.db`, SQLite; hourly backups in `data/backups/`, newest 96 kept)
| Table | Contents |
|---|---|
| `users` | name, email, first and last login, login count |
| `logins` | every attempt, with a hashed IP |
| `runs` | question, run size, status, timings, papers, retrieval, full result, tokens, error |
| `run_events` | every stage and model call of a run (input, output, system prompt) |
| `ratings` | plausibility, testability, usefulness, novelty (1–5, the anchors of `rq_judge.py` plus novelty) and a comment; edits are new rows |
| `usage` | requests and bytes per day (ngrok free plan: 20k requests and 1 GB a month) |

`/admin` (admin password in `app.env`) shows statistics and exports every table.

Tests: `test_public_app.py`, `test_live_agent.py`.
