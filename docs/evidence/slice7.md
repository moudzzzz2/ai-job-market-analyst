# Slice 7 evidence (full gate table: docs/release/RELEASE-REPORT.md)

| Gate | Label | Result | Command |
|---|---|---|---|
| Query performance | fixture (synthetic postings, this Mac, arm64) | 10,000 jobs / 100,000 passages. Worst p95: skill ranking 420 ms (target 1 s), job page 18 ms (500 ms), evidence 68 ms (1 s) | `uv run python scripts/benchmark.py --jobs 10000` -> `docs/release/benchmark.json` |
| Distribution | live (installed wheel, clean venv) | Wheel has UI, 8 migrations, data files, no secrets. Launch, clean shutdown, backup, check, restore drill pass. Deps came from the index/cache, not `uv.lock` | `./scripts/release.sh` -> `docs/release/install-check.json` |
| Extraction quality | labels by Claude, not an independent human | 32 jobs, 142 labelled mentions. Unmodified extractor: precision 90.3%, recall 91.5% (margin within noise). After fixes 93.7% / 93.7%, a development-set number | `uv run python scripts/extraction_eval.py <data-dir>` |
| User journey and accessibility | live browser; one fixture step | 38 of 38 checks pass on the installed wheel (desktop and 390 px, keyboard-only import, count to passage, restart, offline). Fixed a narrow-width overflow on Setup | `scripts/browser_suite.py` |
| Live OpenRouter check | blocked | No key or allowance; no paid call has ever run | - |

## Found and fixed
- Job page word search was O(jobs x matches): 7.5 s at 4,000 jobs, now about 10 ms.
- Extractor `alias-v3`: "Helpful, but not required" is preferred, not negated; "beyond basic X" is not a mention; "About <Company>" sections are skipped. 3 tests added.
- Label amendment for job 26, recorded in the label file.

## Known ceilings
Bare "Go" is not matched (6 of 9 misses). 45 of 111 required-labelled hits are levelled "mentioned". Company-intro text outside "About" headings still yields false positives.

## Not done
Reviewer subagent pass on slice 7, README update.
