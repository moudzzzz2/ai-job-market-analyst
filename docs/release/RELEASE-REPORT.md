# Release report: Personal AI Job Market Analyst 0.1.0

Designation: **release candidate**, not production-ready. The live gate ran once and produced a partial answer; extraction quality has no independent labels.
Environment: macOS 26.7 arm64, Python 3.13, SQLite 3.53 with FTS5, Node 24, pnpm 12. Run date 2026-12-12.
Artifact: `dist/jma-0.1.0-py3-none-any.whl`, `dist/SHA256SUMS`, `dist/uv.lock`, `dist/pnpm-lock.yaml` (built by `./scripts/release.sh`; `dist/` is not committed). Launch: `jma start` after installing the wheel.

Labels: **live** = real app and real browser or real data; **fixture** = synthetic or stored data; **unverified** = not run.

| Gate | Label | Result | Reproduce |
|---|---|---|---|
| Query performance | fixture | 10,000 jobs / 100,000 passages, 30 warm runs each. Worst p95: skill ranking 420 ms (1 s), job page 18 ms (500 ms), evidence 68 ms (1 s). Warm cache, one process, synthetic text. | `uv run python scripts/benchmark.py --jobs 10000` (`docs/release/benchmark.json`) |
| Extraction quality | live text, labels by Claude | 32 jobs, 142 labelled mentions. Unmodified extractor: precision 90.3%, recall 91.5%. Fixed extractor `alias-v3`: 93.7% / 93.7%, a development-set figure because fixes came from this sample. Level confusion in `docs/release/extraction-eval.json`. Not an independent human label set. Worked-fixture assertions pass in `tests/`. | `uv run python scripts/extraction_eval.py <data-dir>` (dataset is local, hash-pinned; not in the repo) |
| Agent grounding | fixture | Seven specialists, grounding validation, evidence-gap termination and out-of-cohort citation tests pass against a scripted provider. | `uv run pytest tests/test_ai_graph.py tests/test_ai_api.py` |
| Reliability and spending | fixture | Reservation lifecycle, restart, post-dispatch loss, concurrent cap and no-redispatch tests pass against a scripted provider. | `uv run pytest tests/test_ai_gateway.py tests/test_ai_api.py` |
| User journey and accessibility | live browser (Chromium headless) on the installed wheel; one step fixture | 38 of 38 checks: six views at 1280 and 390 px, no sideways scroll, no console errors, empty and no-key states, keyboard-only import (Tab, Enter), count to postings to highlighted passage, offline message, restart. Saving a study task used a stored answer inserted into the DB (fixture), because a real answer costs money. Found and fixed: Setup overflowed at 390 px. Not tested: screen readers, other browsers. | `./scripts/release.sh`, then `JMA_CHROMIUM=<chrome-headless-shell> python3.14 scripts/browser_suite.py dist/*.whl` (needs Python playwright) |
| Distribution and recovery | live | Clean venv install, launch, clean shutdown, backup, check and restore drill with the installed binary; wheel has no secrets. Older-fixture upgrade, failed-migration rollback and restore round trip in tests and a drill on a 5,726-listing copy (slice 6). Dependencies resolved from the index/cache, not `uv.lock`. | `./scripts/release.sh`; `uv run pytest tests/test_ops.py` |
| Live dependencies | **live, partial** | 2026-12-12, one bounded study question on a copy of a 5,726-listing dataset, provider OpenRouter, model `anthropic/claude-haiku-5.5` (route as reported by the provider, cost status `reported`). 5 calls, **$0.0043**, allowance cap $1, 0 held, 0 unresolved. All 8 displayed quotes found in their archived postings; counts came from SQL. Status `partial`: the evidence researcher's reply was unusable once and the reviewer withheld 2 interpretations and the study task, so no practice task was produced. Found and fixed: the gateway sent `temperature`, which this route refuses (first attempt made 0 calls). Not verified live: other models, retries, cancellation, a Gulf-only cohort (the sample has no Gulf employers). Two diagnostic probes (about $0.00005) ran outside the ledger. | `uv run --env-file .env jma start`, enable AI in Settings, ask a question (`docs/release/live-check-op.json`) |

## Defects found by this slice's evidence
- Job search by word was quadratic (7.5 s at 4,000 jobs): fixed.
- Extractor misread "Helpful, but not required", "beyond basic X" and company "About" text: fixed, tests added.
- Setup overflowed at narrow width: fixed.

## Reviewer pass on slice 7
Security reviewer: nothing at medium or above; low findings fixed (fixed ports, unread pipe, full environment passed to the app, uncleaned provider error text). Code reviewer: 6 findings reproduced and fixed with tests: company-heading filter dropped requirement sections, soft negation leaked across clauses, `beyond basic X and Y`, gateway crash on a non-dict error, scripts that could pass against a stale server, and benchmark/migration/offline checks that could pass without data. Extraction numbers unchanged after the fixes (93.7% / 93.7%). Not acted on: recall is reported but not gated; the committed live-check file holds 8 short employer quotes.

## Known limits
Bare "Go" is not matched; levels are conservative (many required items read "mentioned"); backups are unencrypted and unscheduled; restore is CLI-only; no price cap is sent to OpenRouter; a code and a security reviewer ran on slice 7; their confirmed findings are fixed (see below).
