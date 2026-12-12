# Personal AI Job Market Analyst

Local app: collect public employer job boards, measure skill demand, ask cited questions.
Status: **slice 0 (foundation)** — launcher, health, migrations, setup screen. Boards, analytics and AI come in later slices.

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
- Migrations: numbered SQL files, one transaction each, pre-upgrade backup when data exists, refuses a newer schema.
- One error envelope: `{error:{code,message,request_id,retry}}`.
- `/api/v1/ready` reports database, migrations, FTS5 and worker; OpenRouter is a separate capability so the app starts offline.
