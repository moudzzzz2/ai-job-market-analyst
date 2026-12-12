# Slice 2 evidence: Lever + Ashby, dedup, connection test

Date: 2026-12-12. Labels: **live** = real provider, measured this session; **fixture** = synthetic payload in tests; **unverified** = not run.

## Gates
| Gate | Result | Label |
|---|---|---|
| `./scripts/verify.sh` (ruff, mypy, pytest, frontend build) | OK, 87 tests | live toolchain |
| Lever contract: pagination end, exact-multiple page, repeated page, mid-page failure keeps prior snapshot, EU host, malformed | pass | fixture |
| Ashby contract: unlisted skipped, secondary locations, malformed, plain-text fallback | pass | fixture |
| Dedup worked dataset: shared requisition merges, separate requisition stays, closing one copy keeps job active, closing both inactivates with both sources kept, partial read keeps active | pass | fixture |
| Weak title+location match is flagged, never auto-merged; merge/dismiss/split audited; dismissed and split pairs never re-suggested | pass | fixture |
| Connection test fetches without saving; unreachable and bad URL reported | pass | fixture + live (Palantir 309) |
| Upgrade drill v3 to v4 on real data: pre-upgrade backup taken, 5,726 listings kept, integrity ok, all versions re-extracted | pass | live |

## Live refresh, 15 boards, fresh data dir (2026-12-12)
Greenhouse 8 boards: 3,863. Lever Palantir 309. Ashby OpenAI 905, Linear 30, Cohere 116, Perplexity 146, Ramp 185, Notion 172. Total 5,726 listings, 0 merges, 0 candidates. Repeat refresh: 5,726 unchanged, 0 new, 0 changed, 0 closed. `/ready` stayed 200 throughout (first run 134.8 s, repeat 90.4 s). Restart kept all rows.

## Real-data bugs found and fixed (each has a regression test)
1. Requisition-id merge collapsed 1,298 distinct openings, because Stripe and Canonical reuse one requisition across many openings. Merges now only join *different sources*.
2. Employer-hosted URLs (`?gh_jid=`) were reduced to one path. Identifying query ids are now kept in the canonical URL.
3. `clean_url` rejected employer-hosted https links. Now any plain https URL is kept.
4. Lever "What We Require" was not classified as requirements. Heading rule fixed, extractor bumped to alias-v2 and old rows re-derived at startup.

## Not claimed
- Extraction precision is not measured (30-job labeled eval is slice 7).
- No Gulf-headquartered starter board exists. Palantir has about one UAE-located posting; geography coverage is slice 3.
- No OpenRouter call was made.
- Weak-match review UI exercised only by tests, because live data produced no candidates.

## Review findings fixed (code + security reviewers, each with a test)
URL merge now requires same employer; Lever read has a 300 s total budget; connection tests capped at 2 concurrent; URLs with credentials rejected; old rows' canonical URL backfilled in Python and repaired on refresh; content hash no longer includes provider extras (no spurious versions after upgrade); shared job title not overwritten by one source; merged jobs excluded from import duplicates and replays; candidate list capped at 200; index on employer+title.
Known and left: merge/dismiss buttons are not disabled in flight (a double click shows a 409 message).
