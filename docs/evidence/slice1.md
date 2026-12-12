# Slice 1 evidence — first vertical slice

Environment: macOS 26.7.3 arm64, Python 3.13.12, Node 24.18, SQLite 3.53.4 (FTS5), run date 2026-12-12.
No `OPENROUTER_API_KEY` was set; no model calls exist in this slice.

| Check | Method | Result | Source type |
|---|---|---|---|
| Greenhouse live board (UI) | UI: "Retry / refresh" on Canonical via `jma start` | succeeded, +320 new (matches API `meta.total` 320) | **live public board** |
| All 8 starter boards (after hardening) | API refresh of all boards, fresh data dir | succeeded: 320 + 718 + 734 + 802 + 551 + 347 + 229 + 162 = 3,863 listings | **live public boards** |
| Repeat refresh at scale | same 8 boards again | 0 new / 0 changed / 3,863 unchanged / 0 closed; `/ready` stayed 200; 57.7 s total | live public boards |
| Repeat refresh | `POST /refresh` again on the same data dir | 0 new / 0 changed / 320 unchanged / 0 closed; job count stayed 320 | live public board |
| Restart persistence | SIGTERM, relaunch, same port 8765 | 320 active listings; lock file removed on stop | live data, real process |
| Skill passage highlight | Browser: opened job 174, selected a Kubernetes passage | section "Additional skills that would be nice to have (preferred)" shown, selected match emphasized | live data, browser |
| Live extraction snapshot (not a quality claim) | SQL over the stored Canonical data | 1,616 evidence rows over 320 versions; most frequent: Linux 215, Python 130, Kubernetes 100 jobs | unlabeled; precision NOT measured (Stage 3 gate) |
| Adapter contract and hostile input | `tests/test_collection.py` (pagination n/a for Greenhouse; repeated record, 429 + Retry-After, bounded retries, malformed, deep nesting, redirect, oversize, total mismatch, slow-drip deadline, field caps, unsafe URL) | pass | synthetic fixtures |
| Publication semantics | same file (repeat refresh, changed version, closure only on complete read, failed fetch keeps data, stale-lease commit dropped, interrupted publish rolls back) | pass | synthetic fixtures |
| API + manual import | `tests/test_api_slice1.py` (works with no key; preview/confirm bound to hash; idempotent by operation id) | pass | synthetic fixtures |

Findings from the live runs: a first hardening pass lowered the response cap to 10 MB and Anthropic's real board (718 jobs) was rejected as too large (failed safely, other boards unaffected); cap restored to 25 MB. `/ready` briefly returned 503 mid-refresh until the heartbeat moved to its own thread.
Reviews: code-reviewer (12 findings) and security-reviewer (6 findings) were applied; each has a regression test in `tests/`.

Not covered in this slice: Lever and Ashby adapters (slice 2), connection-test button, geography and role families (slice 3), any AI path.
Starter boards verified reachable 2026-12-12: canonical, anthropic, stripe, databricks, cloudflare, scaleai, elastic, gitlab (Greenhouse). None is a Gulf employer; regional coverage is not claimed.
