# Napkin
- Chained `a && b; c` in Bash: if `a` fails, `c` still runs in the wrong cwd. Use `set -e` or separate calls (frontend files once landed in repo root).
- BSD sed on macOS: avoid `sed -i` with `\n`; use python for edits.
- uvicorn re-raises SIGTERM after shutdown: cleanup belongs in the FastAPI lifespan, not in `finally` after `uvicorn.run`.
- The Bash safety hook pattern-matches destructive command text, even inside heredoc content. Do not write recursive-delete command strings into files; reword them.
- FastAPI: a locally defined `Annotated[..., Depends()]` alias breaks under `from __future__ import annotations` (param silently becomes a query field). Omit the future import in route modules.
- zsh: quote URLs containing `?` in curl (otherwise "no matches found").
- Starter board employers sort first: pick "other" test ids by `!= id`, not by list position.
- Reviewer-suggested limits must be checked against real data: a 10 MB response cap rejected Anthropic's real Greenhouse board; live runs catch what synthetic fixtures cannot.
- Heartbeat must run on its own thread; beating between tasks fails when one task exceeds the readiness window.

- Never merge on requisition id within one board: Stripe/Canonical reuse one id across many openings (found live, 1,298 false merges).
- Probe real boards before trusting a dedup or cap rule; synthetic fixtures passed while live data failed.
- Bump extract.EXTRACTOR_VERSION on any rule or dictionary change; startup re-derives stale versions.

- A country filter mixes on-site and remote-eligible jobs: live UAE was 34 on-site vs 183 worldwide-remote. Always surface the split (coverage.remote_eligible_only_jobs).
- Run a cohort once into a TEMP table; re-running the cohort SQL per tool call made ranking 30x slower.
- Bump geo/roles data version on any dictionary change; startup re-derives stale versions.

- LangGraph passes `config` to a node only when the parameter is annotated `RunnableConfig`; `config: Any` raises a missing-argument error.
- A sqlite3 connection from a pytest fixture must not be used from worker threads: build the thing that needs it once before spawning threads.
- Write the paid-call hold to the ledger (committed) before sending; an unexpected exception after dispatch is an uncertain charge, not a lost one.
- Real-data runs found a fallback quote that spanned a line break: bound quotes to one line and sentence.

- Typecheck cannot catch API shape mismatches (a list typed as number rendered "1,2,3 boards"); read the backend return before typing the response.
- A pinned snapshot_id breaks /compare (both sides need it) and /trends (rejects it); strip or mirror it per endpoint.
- Browser-pane harness: run the app from a Python script with Deps(extra={"ai_provider": ScriptedProvider}) and frontend_dir set to drive the AI UI without a key.
- Poll loops need a generation counter, not just a timer ref, or overlapping chains and in-flight responses overwrite newer state.
- Integrity/FTS checks write (the FTS integrity-check pseudo-insert), so never open a backup read-only/immutable to verify it; verify a temp copy.
- Restore = stage in a sibling dir, migrate there, verify, then rename; never touch the active dir before staging passes. Tests that call cli.main("start") must not hold the real instance lock.
- Shared test fixtures (env, CATALOG) live in conftest/ai_fixtures, not importable across test modules.
