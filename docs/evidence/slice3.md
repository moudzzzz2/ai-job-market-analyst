# Slice 3 evidence: geography, role labels, cohorts, snapshots, analytics tools

Date: 2026-12-12. Labels: **live** = real boards, measured; **fixture** = synthetic data in tests; **unverified** = not run.

## What exists
- `geo-v2` country/city/state dictionary and versioned presets (US, EU 27, GCC, Middle East), listed by `GET /api/v1/geo`.
- `roles-v1` rule taxonomy (11 families, 7 seniority levels) from the title; low confidence marks what the model enrichment (slice 4) should review.
- Per-version derived rows: `job_locations` (physical / remote-in-country / remote-worldwide / remote-unknown / unknown), `role_labels` (+ arrangement).
- Append-only `job_overrides` (role family, seniority, countries). Snapshots pin the override sequence, so later corrections never change a saved answer.
- One cohort builder (`analytics.cohort_sql`), evaluated once into an indexed TEMP table per request; `coverage`, `rank_skills`, `skill_jobs`, `compare_markets`, `find_evidence`, `get_job_version`, `compare_snapshots`, all deterministic SQL, zero model calls.
- Snapshots: taken after every refresh run and on demand; identical content stored once. Trends use only boards read completely in both snapshots, and refuse when definitions differ.

## Gates
| Gate | Result | Label |
|---|---|---|
| `./scripts/verify.sh` (ruff, mypy, pytest, build) | OK, 143 tests | live toolchain |
| PRD section 13 worked dataset: 5 UAE jobs (A1/B1 merged, C1 UK-only excluded), 4 analyzable, 3 employers; Python 4 any / 2 required / 1 preferred; RAG 2 positive (1 preferred, 1 unqualified), A2 negated out of requirements; Fine-tuning 1 required; Saudi = B2; GCC counts B2 once; sparse rule fires | pass | fixture |
| Snapshot scenario: remove A1 in a complete read, interrupt B1's fetch (job stays active), edit M1; saved answer, quotation and denominator identical; archived version still opens | pass | fixture |
| Broad fixture (12 jobs, 4 employers) is not sparse, so planning is allowed | pass | fixture |
| Trend: common complete boards only, disappearing board gives no trend, differing definitions refused | pass | fixture |
| Real data upgrade v4 to v6: all versions labelled at startup in 2 s; results identical after the second migration | pass | live |
| Live refresh of 15 boards creates a snapshot; trend between two live snapshots: available, 15 common boards, 0.0 pp change | pass | live |

## Live measurements (5,726 listings, this Mac, warm)
Coverage 9-59 ms, skill ranking 31-34 ms, evidence retrieval 17 ms, two-market compare 53 ms. A first version ran each cohort query repeatedly (982 ms ranking, 2,608 ms evidence); materializing the cohort once removed that. The formal 10,000-job / 100,000-passage benchmark is slice 7, not claimed here.

## Findings from real data (each fixed or reported)
1. **"UAE" is mostly remote-worldwide.** 217 jobs match UAE, but only 34 are physically there; 183 qualify through worldwide remote eligibility ("Home based - Worldwide" and similar). Coverage now reports `remote_eligible_only_jobs` and `unlocated_jobs` beside the count, and `remote=exclude` gives on-site only. Any later answer must state this split.
2. 5% of versions (280) have no resolvable country; many are bare "Hybrid" or "Home based - EMEA". Reported as `unlocated_jobs`, never silently dropped.
3. Dictionary gaps found live (NYC, SF, Washington D.C., Ontario, CAN, Costa Rica, "Home based") fixed in geo-v2.
4. Live families: 3,048 other (mostly non-technical roles), 335 AI/ML engineer, 94 AI research. Seniority is `unspecified` for 2,589; accuracy of labels is NOT measured.

## Not claimed
- Role and geography rule accuracy is unmeasured; the labelled eval is slice 7. Ambiguous 2-letter codes (CA, DE, IN ...) are ignored unless a name confirms them.
- No Gulf-headquartered board is tracked, so GCC results come from a handful of US employers' UAE postings.
- Skill-level overrides and enrichment suggestions need the model route (slice 4).
- No UI yet for filters, coverage or the overview (slice 5).
- Known slice 1 behaviour left as is: editing a manual import creates a new posting rather than a new version.

## Review findings fixed (code + security reviewers, each with a test)
- "Remote - US or Canada" was stored as remote in the US and on-site in Canada; now both remote.
- Pinned snapshots read derived labels in place, so a rule change altered saved answers. Derived rows are now keyed by definitions (`geo-v2/roles-v1`) and kept while a snapshot refers to them; old unreferenced rows are pruned.
- `unlocated_jobs` ignored cleared country overrides.
- PATCH overrides could half-apply; now validated first and written in one transaction, and unchanged values add no row.
- A pinned job list dropped jobs merged later, so count and list disagreed.
- Search term "c++" collapsed to the bare letter "c"; single-letter candidates are skipped.
- Three weak tests made exact (trend denominators, alias expansion string, injection string).
Known and left: refresh snapshots have no retention limit; "Remote - US; Canada" (semicolon) is still read as remote US plus on-site Canada; per-request cost grows with the cohort (fine at 5.7k jobs, checked in slice 7 at 10k).
