# Slice 5 evidence: the six screens

Date: 2026-12-12. Labels: **live** = real data in the real app; **fixture** = scripted provider and synthetic data; **unverified** = not run.

## What exists
- Six screens under one shell: Setup and sources, Market overview, Job explorer (with correction form and suggestion review queue), Ask the analyst, Study list, Settings. Design tokens adapted from a dense dark product style (own palette and system fonts).
- One filter object (region, country, role, seniority, remote, arrangement, snapshot) lives in the URL, is shared by Market, Jobs and Ask, and survives reload, back/forward and sidebar navigation.
- Market overview: coverage first (denominator, employers, remote-eligible-only and unlocated postings, date ranges, stale boards, sparse warning), ranked skills with required / preferred / any counts and employer breadth, click-through to the exact postings, "why N?" exclusion explanation, market comparison with separate denominators, snapshot trends.
- Ask: visible filters, snapshot and coverage above every answer, measured facts with IDs, verbatim employer wording with wording label and a link to the posting, suggested practice labelled as a recommendation, partial-answer list, per-agent usage and cost, clarification, cancel/retry, uncertain-charge decision, earlier questions as deep links.
- Study list (new backend `study_tasks`, migration 0008): saving copies the facts and quotations into the task, so it stays readable after the listing closes; progress and notes are local.
- Settings: key status, model catalog and price, daily limit, timezone, enable switch, exact disclosure of what leaves the machine, today's spend / held / left.

## Gates
| Gate | Result | Label |
|---|---|---|
| `./scripts/verify.sh` (ruff, mypy, pytest, tsc, production build) | OK, 209 tests | live toolchain |
| Market overview on 5,726 listings (UAE: 217 postings, 9 employers, 183 remote-eligible only): clicking "Linux, required 83" lists exactly 83 postings and moves focus into the list | pass | live |
| Settings: refresh catalog, choose a model, set a $5 limit, enable; allowance shows $5 left | pass | fixture |
| Ask a study question from the UI, answer with cited fact IDs and quotation, save the task, open the Study list, evidence kept | pass | fixture |
| Study save is idempotent, survives every job closing, rejects a bad status, unknown id, missing token | pass | fixture (pytest) |
| Compare and trend on a snapshot-pinned market (previously a 422) | pass | fixture |
| Every deep link (`/market?...`, `/jobs/7`, `/ask/3`, `/study`, `/settings`) serves the app; unknown API paths stay API errors | pass | pytest |
| Every form control has an accessible name; no horizontal scroll at 375 px (after a layout fix) | pass | fixture, browser pane |
| Offline state: every screen shows "Cannot reach the local service" and polling retries | implemented | unverified in a browser |
| Automated browser suite against the release build, keyboard-only first-session walkthrough | **not run** | unverified (slice 7) |
| A paid model call from the UI | **not run** | unverified: no key |

## Review findings fixed (React/UI reviewer and security reviewer)
Trend header printed a list as a count; compare and trends returned 422 when a snapshot was pinned; "Take a snapshot now" could blank the page; Ask polling leaked timers and raced between questions and stopped on one failed poll; Ask ignored the snapshot in the URL and dropped filters on navigation; Resume offered for cancelled questions; coverage stat blank without a geography filter; drill-down lost focus on close and hid truncation; stale Study updates; saved state shared across actions; session token cached after a failed fetch (now refreshed once on 403); Settings stuck after a stale revision; whole answer in a live region; Setup run progress lost on reload; duplicate merge not refreshing; filter value from a deep link shown as Any; idempotency key reused after editing; task id unbounded; study list capped at 500.

## Not claimed
- Backup export is not built (slice 6); Settings says so.
- Quotes link to the posting's latest version page, and show the stored version number; there is no per-version viewer yet.
- Intent "trend" answers show facts and interpretation but not the dedicated trend table.
- The Jobs explorer does not yet offer skill-level corrections (backend deferred in slice 4).
- No automated browser test; verification was manual in the built-in browser pane.
