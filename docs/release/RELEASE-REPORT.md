# Release report: Personal AI Job Market Analyst 0.1.0

Designation: **release candidate**, not production-ready. One required live gate is blocked (no OpenRouter key or allowance), and extraction quality has no independent labels.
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
| Live dependencies | **unverified / blocked** | No `OPENROUTER_API_KEY`, no allowance: no model call has ever been made. Greenhouse, Lever and Ashby fetches were verified live in slices 1 and 2 on starter boards; not re-run for this report. | needs a key and allowance from the user |

## Defects found by this slice's evidence
- Job search by word was quadratic (7.5 s at 4,000 jobs): fixed.
- Extractor misread "Helpful, but not required", "beyond basic X" and company "About" text: fixed, tests added.
- Setup overflowed at narrow width: fixed.

## Known limits
Bare "Go" is not matched; levels are conservative (many required items read "mentioned"); backups are unencrypted and unscheduled; restore is CLI-only; no price cap is sent to OpenRouter; reviewer subagents were not run on slice 7.
