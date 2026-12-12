# Slice 4 evidence: AI runtime (gateway, ledger, typed graph, seven specialists, enrichment)

Date: 2026-12-12. Labels: **live** = real service, measured; **fixture** = scripted provider and synthetic data in tests; **unverified** = not run.

## What exists
- **One provider gateway** (`ai_gateway.py`). Every paid call: settings and price check, worst-case cost estimate, atomic reservation, `dispatched` committed before any byte is sent, settlement from provider usage (`usage.cost`, else priced tokens). The key is read from `OPENROUTER_API_KEY` per call and never stored, logged or placed in an error.
- **Atomic spend ledger** (`ai_ledger.py`, migration 0007). Integer micro-USD, allowance dated in the user's timezone, reservations counted across concurrent questions and enrichment batches. States: reserved, dispatched, settled, unsent, unknown. A call that may have been sent keeps its hold as `unknown`; nothing for that step is re-issued until the user records "charged" or "not charged". Restart recovery: reserved becomes unsent, dispatched becomes unknown.
- **Typed LangGraph** (`ai_graph.py`): `route, clarify, direct_sql, job_question, analyst, trend_analyst, researcher, planner, reviewer, validate`, with conditional routing. Each completed tool or specialist step is checkpointed (`ai_steps`); a resumed run replays stored outputs and does not re-send them.
- **Seven specialists** (`ai_agents.py`), each a LangChain `Runnable` with typed input and output, its own prompt and a tool allow-list enforced by the server (`ai_tools.ALLOWED`). Tools bind the pinned snapshot and filters on the server; an agent's own scope request is ignored and noted.
- **Fact and passage registries**: numbers are `F<n>`, archived passages `P<n>`. Agents may cite only those IDs. The renderer takes numbers from facts; prose numbers must match a cited fact; quotes must sit inside the cited passage, at the reported offsets, in the archived text, in the question's market.
- **Enrichment route** (`ai_enrich.py`): separate LangGraph, user-started, one call per posting version and field, cached by version, field, taxonomy and prompt version. Suggestions wait in a review queue; accepting a role suggestion writes a versioned override (older snapshots keep their answer).
- **API**: `/ai/settings`, `/ai/models`, `/ai/models/refresh`, `/ai/charges/{id}/resolve`, `/questions` (202, idempotency key, poll, clarify, cancel, resume), `/enrichment` and its review queue.
- Free text is first classified by rules (no call); only an unclassifiable question reaches the router model. Built-in intents and the dashboard cost zero calls.

## Specialist table (trigger, tools, output, test)
| Specialist | Trigger | Tools | Output | Test |
|---|---|---|---|---|
| Market Analyst | comparison and study questions | coverage, rank_skills, compare_markets | tool plan, evidence terms, limitations | `test_study_question_runs_each_specialist_once...` |
| Evidence Researcher | after analyst or trend analyst; job questions | find_evidence, get_job | claims: passage ID, verbatim quote, wording | `test_fabricated_and_out_of_scope_quotations...`, `test_wording_label_is_corrected...`, `test_job_question...` |
| Study Planner | study questions with enough data | none | skill, cited blocks, exercise, completion test | `test_numbers_must_be_bound...`, `test_sparse_market_skips_the_planner...` |
| Role Classifier | enrichment, flagged roles | none | family, seniority, verbatim span, or abstain | `test_enrichment_batch_review_queue_cache_and_accept` |
| Skill Curator | enrichment, flagged mentions | none | skill, level, negation, span, unknown alias | same, plus `test_enrichment_rejects_unsupported_spans...` |
| Trend Analyst | change-over-time questions | compare_snapshots | period-tagged cited blocks | `test_trend_uses_two_snapshots_and_period_tagged_facts` |
| Claims Reviewer | before any recommendation or trend interpretation | none | verdict per claim | `test_reviewer_verdict_withholds_contradicted_claims...` |

## Gates
| Gate | Result | Label |
|---|---|---|
| `./scripts/verify.sh` (ruff, mypy, pytest, build) | OK, 207 tests | live toolchain |
| Real compiled graphs driven by a scripted provider adapter: node order per intent, scope, handoff contents, per-call cost | pass | fixture |
| Model refusal, malformed output (one repair attempt, counted), unsupported model, unknown pricing, missing key | pass | fixture |
| Concurrent spending near the cap: of four simultaneous calls exactly one is funded (repeated 10 times) | pass | fixture |
| Ambiguous failure after dispatch: hold kept, same step blocked until the user decides, then resumed; completed steps not re-sent | pass | fixture |
| Process restart with a request in flight: marked unknown, zero automatic redispatch | pass | fixture |
| Cancellation while a call is in flight: later dispatches suppressed, incurred usage kept | pass | fixture |
| Eight-call ceiling counts retries; budget exhaustion mid-question returns verified facts and quotations, never overspends | pass | fixture |
| Zero model calls: dashboard counts, built-in intents with AI off, refresh and analytics modules do not import the AI runtime | pass | fixture |
| Grounding: fabricated quote, out-of-market citation, preferred wording labelled required, number not in a cited fact, contradicted claim, unreviewed claim | all withheld or corrected | fixture |
| Trend with no earlier snapshot, no common boards or differing definitions: no model call, reason shown | pass | fixture |
| Model catalog fetched from OpenRouter: 466 models parsed, prices converted, variable-price entries excluded | pass | **live** (public endpoint, no key) |
| Dashboard question over 5,726 live listings: 80 ms, 0 calls; UAE: 217 postings, 9 employers | pass | **live** |
| Study question with AI off over live data: partial answer with measured counts and verified quotations, each missing step named | pass | **live** |
| A paid OpenRouter call | **not run** | unverified: needs `OPENROUTER_API_KEY` and a chosen spending limit |

## Pending live checks (need you)
1. Export `OPENROUTER_API_KEY`, pick a model in Settings (catalog and prices are fetched), set a small daily limit (for example $0.50), enable paid calls, ask one question. This verifies strict JSON-schema acceptance (my schemas use `maxItems` on lists; a provider may reject that), real `usage.cost` settlement and the invalid-key path.
2. No default model is chosen: a model is a spending decision, so the first run needs your pick.

## Not claimed
- Accepting a **skill** suggestion records the decision but does not change skill counts yet: that needs skill-level overrides in the counting SQL, which I left for the review-UI slice rather than touch every analytics query now. Accepting a **role** suggestion does apply.
- Extraction and agent answer quality (the labelled 30-posting evaluation) are slice 7. These tests prove the guard rails and routing, not that a real model answers well.
- Prices are read from the catalog; if OpenRouter bills differently the ledger settles from `usage.cost`, but a catalog price drift is not detected.
- `free` catalog models price at $0, so they are never budget-limited; a limit above zero is still required to enable calls.

## Review findings fixed (code + security reviewers, each with a test where practical)
- Two `compare_markets` calls with different second markets shared fact IDs, so the second call's numbers were dropped; facts now carry the market definition.
- `preferred`-level skill facts reported the any-level employer count; fixed in `analytics` and the tool.
- A model-chosen tool argument that failed validation crashed the whole question after paid steps; now refused cleanly. Skill lists are capped in the schema and at the call sites.
- Operations could stay `running` after a worker crash, and a `clarify`/`resume` landing as a run finished could be lost; both fixed. A stale cancel flag no longer blocks a resume.
- 408, 5xx and error-inside-200 responses are now treated as possibly charged (user decision required), not as safe to re-send.
- Enrichment makes one paid call per posting per field (no repair retry); invalid proposals are remembered so a re-run does not pay again.
- Model-written prose with links or addresses is dropped; study tasks must name a skill that appears in a cited fact.
- Idempotency compares what the client sent, not the resolved snapshot; question and enrichment ids no longer cross routes; accepting a suggestion cannot apply twice; limit and disable changes apply at the next reservation; settings and charge decisions are logged; provider error text is not surfaced; the chat call has its own 90 s timeout.

## Known gaps left (reported, not fixed)
- A step that failed after paying (for example malformed twice) is not checkpointed, so a user resume can pay for it again, within the 8-call ceiling.
- Changing the timezone mid-day starts a new day bucket, so that day's earlier spend no longer counts against the limit.
- A quote's wording label uses the strongest skill in the sentence, not the claimed skill.
- Trend passages come from the current snapshot only; the suggestion list has a limit but no cursor.
- No price cap is sent to OpenRouter, so one call can cost more than its estimate; `ai_steps` has no retention.
