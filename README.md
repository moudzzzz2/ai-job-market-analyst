# Personal AI Job Market Analyst

Local app: collect public employer job boards, measure skill demand, ask cited questions.
Status: **slice 1** — Greenhouse boards, manual import, refresh queue, job explorer with highlighted skill passages. Lever/Ashby, analytics and AI come in later slices. Evidence: `docs/evidence/`.

## Supported environment
macOS 26.7 (Apple Silicon), Python 3.13 (pinned, `.python-version`), Node 24, pnpm 12, uv 0.10, SQLite 3.53 with FTS5.

## First run
```bash
uv sync
(cd frontend && pnpm install && pnpm build)
uv run jma start            # opens http://127.0.0.1:8765
```
Second `jma start` opens the running instance. If the port is busy it picks the next free loopback port.
Stop with Ctrl-C (or SIGTERM); the worker stops and the lock file is removed.

## Verify
```bash
./scripts/verify.sh
```

## Data
`~/Library/Application Support/JobMarketAnalyst/` (override with `JMA_DATA_DIR`): `jma.sqlite3`, `logs/`, `backups/`, `instance.json` (running-instance lock).
The OpenRouter key is read only from the `OPENROUTER_API_KEY` environment variable; without it the app runs fully for collection and counting.

## Design choices
- Loopback only; Host header allow-list; state-changing requests need same-origin `Origin` plus per-launch `X-JMA-Token` (from `GET /api/v1/session`).
- Ops: `jma backup`, `jma restore <file> [--drill]` (app stopped), `jma check [--rebuild]`; Settings shows status, backups and a redacted diagnostics export.
- Migrations: numbered SQL files, one transaction each, pre-upgrade backup when data exists, refuses a newer schema.
- One error envelope: `{error:{code,message,request_id,retry}}`.
- `/api/v1/ready` reports database, migrations, FTS5 and worker; OpenRouter is a separate capability so the app starts offline.

## Slice 1 design notes
- **Offsets:** Unicode code-point indexes into the stored NFC text, half-open `[start, end)`. The API ships pre-split segments so the browser never slices by UTF-16 units.
- **Publication:** one short `BEGIN IMMEDIATE` transaction per board; the worker's attempt token is checked inside it, so a stalled worker's late commit is dropped. Network I/O happens outside transactions.
- **Closure:** a listing missing from a *complete* board read becomes inactive; a read whose count disagrees with the provider's total keeps prior listings and marks the board stale. Manual imports are never closed by a board read.
- **Extraction:** versioned alias dictionary (`src/jma/data/skills.v1.json`), word-boundary match, level per sentence (negated > preferred > required > section default > mentioned). Known ceilings: one negated sentence suppresses all skills in it; `Go`/`R`/`C` are not matched; `React`/`Spark`/`Rust`/`Git` need an initial capital. Precision is not yet measured.
- **Per-request SQLite connections** (no shared transactions across threads). Launcher binds its socket once and hands it to uvicorn.
- **Starter boards** are Greenhouse employers verified 2026-12-12; none is a Gulf employer.

## Sources (slice 2)
Greenhouse, Lever (global and EU hosts) and Ashby boards, plus manual import. Paste a careers link into Setup and use **Test connection** to preview a board without saving. The same posting seen on two sources merges only on a shared canonical URL or requisition; weaker matches appear under **Possible duplicates** for you to merge or dismiss, and a merged job can be split again.

## Analytics (slice 3)
Filters (role family, seniority, work arrangement, country or preset, remote handling, snapshot) drive one cohort used by every count and list. Counts use distinct active jobs with a description; each job counts once per skill. `GET /api/v1/coverage` shows the denominator, excluded jobs, employers, dates, stale boards and how many jobs match a country only through remote eligibility. Snapshots (one per refresh) let a saved answer be reproduced after the data moves on. Under 10 analyzable jobs or 3 employers a sample is labelled small and no ranked recommendation is made.

## AI runtime (slice 4)
Off by default. Collecting, searching and counting never call a model. To enable questions that need one:

1. `export OPENROUTER_API_KEY=...` before starting the app (it is read from the environment only).
2. `POST /api/v1/ai/models/refresh`, choose a model from `GET /api/v1/ai/models` (structured output and a known price are required), then `PUT /api/v1/ai/settings` with a daily limit in micro-USD (1,000,000 = $1), your timezone and `enabled: true`.
3. `POST /api/v1/questions` with `question`, `filters`, an `idempotency_key`; poll the returned `status_url`.

Each question is capped at eight model calls and the day's allowance. If a connection drops after a request was sent, its estimate stays reserved and the question waits in `needs_decision` until you mark the charge (`POST /api/v1/ai/charges/{id}/resolve`). Enrichment (`POST /api/v1/enrichment`) is a separate, user-started batch with a review queue. See `docs/evidence/slice4.md`.

## Screens (slice 5)
Open the app in the browser: Setup and sources, Market overview, Job explorer, Ask the analyst, Study list, Settings. Filters live in the address bar, so any view can be bookmarked or reopened. Saved study tasks keep their evidence. See `docs/evidence/slice5.md`.
