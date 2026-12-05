# Progress-aware sell completion and useful Run diagnostics

## This document supersedes any previous contradicting previous decisions.

Status: ready-for-agent

## Problem Statement

The Rebalancer can report a failed Run even while IBKR is still making steady progress on its sell orders. Today, one absolute five-minute deadline starts after the sell leg is submitted. When that deadline expires, the Run fails regardless of whether additional shares have continued to sell. Because every required sell must complete before buys begin, this can leave an Account partway between its old and new Strategy allocations even though the broker never rejected the sell.

The Run dashboard does not reliably explain what happened. It displays a stored error string and selected order fields, but it does not know the execution stage at which a Run stopped. Several failure reasons can occur either before trading or after completed sells, so the dashboard cannot safely tell the user whether no orders were submitted, sells changed the Account, buys were submitted, orders may still be active, or the impact is unknown. Some useful broker evidence is discarded before the Run record is persisted, while other evidence is persisted but hidden by the current template.

The Overview also gives no indication that user notifications are disabled or misconfigured. A configured notification topic must remain secret, but the user needs to know whether notifications are disabled, misconfigured, or configured.

## Solution

Replace the sell leg's absolute completion deadline with a rolling five-minute inactivity deadline. The deadline resets whenever the combined filled quantity across the Run's sell orders reaches a new high. There is no absolute maximum duration. The Run fails only when no additional sell shares fill for five consecutive minutes, a sell reaches an incomplete terminal state, or required broker status becomes unavailable. Every required sell must still be confirmed filled before buy planning and submission may continue.

Improve the durable Run record with the minimum additional facts needed to explain failures truthfully: the execution stage reached, raw Strategy allocations when available, final-order-evidence completeness, and relevant broker sell evidence such as remaining quantity, hold reason, and market-cap price. Do not create a second investigation record or store an unbounded broker event log.

Introduce one pure Run-detail presentation module. Its interface converts a `StoredRun` into a complete typed dashboard view. The module owns the exhaustive mapping from Run state and durable evidence to a plain-language result, Account impact, next action, timing, broker activity, planned orders, and investigation details. Jinja renders this view without reconstructing trading meaning.

Add a Notifications card to Overview's existing Readiness section. It reports `Disabled`, `Misconfigured`, or `Configured` without exposing the notification topic and without claiming that configured delivery has been verified.

## User Stories

1. As an Account owner, I want a sell Run to continue while shares are still selling, so that normal partial fills do not create a false failure.
2. As an Account owner, I want the five-minute sell timer to measure a lack of progress, so that the timer represents a genuinely stalled sell rather than total elapsed time.
3. As an Account owner, I want any increase in the combined filled sell quantity to reset the inactivity timer, so that progress by any sell in the leg keeps the Run active.
4. As an Account owner, I want the Rebalancer to wait without an absolute maximum while sells continue to progress, so that a large or illiquid order is not failed solely because it takes a long time.
5. As an Account owner, I want a sell that makes no progress for five consecutive minutes to fail, so that a genuinely stalled Run does not wait forever.
6. As an Account owner, I want a rejected, cancelled, or otherwise terminal incomplete sell to fail immediately, so that the Run does not wait for progress that cannot occur.
7. As an Account owner, I want missing broker status for any stored sell handle to fail closed, so that an unknown sell is never mistaken for a completed sell.
8. As an Account owner, I want duplicate or mismatched broker status results to fail closed, so that buys cannot begin from contradictory sell evidence.
9. As an Account owner, I want every required sell confirmed filled and complete Account state refreshed from IBKR before any buy is planned or submitted, so that the buy leg uses the broker's current cash and positions.
10. As an Account owner, I want a Run failure to state plainly what stopped it, so that I do not have to interpret terse internal messages.
11. As an Account owner, I want the dashboard to tell me whether the Run submitted no orders, completed sells, submitted buys, left possible working orders, or has unknown impact, so that I understand the Account's current risk.
12. As an Account owner, I want failures before broker contact to say that no new orders were submitted, so that I know the Account was not traded by that Run.
13. As an Account owner, I want failures after sell submission to identify completed, incomplete, and possibly active sells, so that I can check the correct orders in broker dashboard..
14. As an Account owner, I want failures after completed sells but before buys to say that the Account changed and buys did not begin, so that I know it is not at the intended Strategy allocation.
15. As an Account owner, I want buy-submission failures to distinguish accepted, rejected, unacknowledged, and unplaced buys, so that I know which orders may still be active.
16. As an Account owner, I want worker crashes and interrupted Runs to say that broker impact is unknown, so that absence of evidence is never presented as no Account change.
17. As an Account owner, I want the dashboard to give me a specific next action only when action is required, so that important instructions are prominent without cluttering successful Runs.
18. As an Account owner, I want a possible-working-order failure to tell me to inspect broker open orders and positions before starting another rebalance, so that a second Run does not overlap unresolved broker activity.
19. As an Account owner, I want a foreign-order failure to tell me that the Run stopped and that the other working orders must be resolved, so that I understand why no new trading occurred.
20. As an Account owner, I want a cancellation-confirmation failure to tell me that earlier application orders may remain active, so that I can verify them in IBKR.
21. As an Account owner, I want a pricing, Account-data, market-hours, or optimization failure to identify whether it occurred before or after sells, so that the same failure reason does not hide materially different Account impact.
22. As an Account owner, I want a Strategy-allocation validation failure to retain the received allocations, so that the invalid input can be investigated.
23. As an Account owner, I want sell activity to show requested, filled, and remaining quantities, so that partial execution is immediately understandable.
24. As an Account owner, I want sell activity to show the application status separately from the broker status, so that I can distinguish the Rebalancer's interpretation from IBKR's report.
25. As an Account owner, I want available broker errors, hold reasons, and market-cap prices displayed with the affected orders, so that broker-supplied explanations are not lost.
26. As an Account owner, I want the dashboard to say when final broker evidence could not be collected, so that an empty order list is not mistaken for proof that nothing happened.
27. As an Account owner, I want planned orders separated from orders actually submitted, so that a plan is never presented as broker activity.
28. As an Account owner, I want Preview Runs to state explicitly that they placed and cancelled no orders, so that Preview failures cannot imply Account changes.
29. As an Account owner, I want successful Runs to remain concise, so that additional diagnostics do not make normal operation difficult to scan.
30. As an Account owner, I want requested, started, and finished times shown on the Run page, so that I can establish when the event occurred and how long it ran.
31. As an Account owner, I want the human-readable failure reason and stored safe error detail shown together, so that I get both a useful category and the specific evidence.
32. As an Account owner, I want calculation notes to retain their information or warning severity, so that important warnings are distinguishable from ordinary context.
33. As an Account owner, I want relevant recorded Account state, Targets, reserve, and price evidence available as investigation details, so that difficult failures can be diagnosed without relying only on container logs.
34. As an Account owner, I want the dashboard to handle historical Run records that lack new diagnostic fields, so that an application upgrade does not make retained history unreadable.
35. As an Account owner, I want every future failure reason to require an explicit dashboard explanation before tests pass, so that new failures cannot silently fall back to useless output.
36. As an Account owner, I want Overview to show whether notifications are disabled, misconfigured, or configured, so that I know whether Run notifications will be attempted.
37. As an Account owner, I want the notification topic hidden from every dashboard page, so that operational secrets are not exposed.
38. As an Account owner, I want a configured notification state to avoid claiming delivery is verified, so that configuration is not confused with successful delivery.
39. As an operator, I want startup and Run diagnostics to remain safe and typed, so that errors do not disclose credentials, tracebacks, SQL, or filesystem paths.
40. As a maintainer, I want one presentation interface to own Run interpretation, so that routes, templates, and tests do not duplicate trading rules.
41. As a maintainer, I want durable evidence to remain factual rather than pre-rendered prose, so that dashboard wording can evolve without rewriting retained Runs.
42. As a maintainer, I want the sell-inactivity behavior tested through a complete Account Run, so that orchestration rather than a private timer implementation is the contract.
43. As a maintainer, I want Run-detail behavior tested through the same presentation interface used by the route, so that tests remain stable across template refactors.
44. As a maintainer, I want a SQLite-to-presentation round trip test, so that diagnostic evidence is proven to survive process-result serialization and durable storage.
45. As a maintainer, I want the Linux production-image validation to remain authoritative for the process boundary, so that this change does not accidentally redesign worker execution.
46. As an Account owner I want to see words like `account`, `strategy`, `run`, `work` in their normal lowercase form as opposed to first letter being capitalized, when these words appear in the middle of sentences.
47. As an Account owner, I want all changes in this effort to maintain dashboard's professionalism and and cleanliness.
48. As a maintainer, I want all code to adhere to software best practices, including principles like `DRY`.

## Settled Implementation Decisions

- Rename the immutable application default `sell_order_timeout_seconds` to `sell_inactivity_timeout_seconds`. Its default remains 300 seconds and its existing validation range remains appropriate. It is not an environment-backed deployment setting.
- The inactivity period starts after the complete sell leg has been submitted. The existing order-status polling interval remains unchanged.
- Track the highest combined filled quantity observed across all sell handles. Reset the inactivity deadline only when a later valid observation exceeds that high-water mark. A status change without additional filled shares does not reset the deadline.
- Do not impose an absolute maximum sell duration. A Run may continue for as long as new sell fills occur within every rolling five-minute window.
- Preserve the existing ordering invariant: submit every sell in symbol order, wait for every required sell to fill, then plan and submit buys. No buy planning or submission may occur while any required sell is working or unconfirmed.
- Preserve the existing failure rule that the Run does not cancel its own newly placed orders when sell completion fails. The dashboard must warn when those orders may still be active. A later Run continues to cancel earlier own working orders during its normal pre-trade checks.
- Validate each order-status observation against the exact stored sell-handle set. Missing, duplicate, unexpected, or contradictory results fail the Run and block buys. Unknown or blank broker statuses remain working, never filled.
- Introduce a typed execution-stage field in the existing Run record. It records the stage being attempted when the Run finishes and is optional for backward compatibility with retained historical records.
- The execution-stage vocabulary must distinguish at least: fetching allocations, validating Targets, checking the market, connecting to the broker, cancelling own orders, checking working orders, reading initial Account state, reading initial prices, planning sells, submitting sells, waiting for sells, refreshing post-sell Account state, reading buy prices, planning buys, submitting buys, and waiting for buy acknowledgements.
- Parent-generated synthetic results record a known pre-execution stage when no worker or broker call occurred. Results whose worker evidence was lost leave the stage unknown rather than inventing one.
- Record raw Strategy allocations immediately after a successful fetch and before validation, so a `TARGETS_INVALID` result retains the input that failed validation.
- Extend typed broker sell state and durable executed-sell evidence with optional broker-reported remaining quantity, hold reason, and market-cap price. Preserve the existing broker status, error code, and error message.
- Do not retain an unbounded raw broker event history. Container logs remain the detailed chronology; the Run record retains bounded facts needed for user diagnosis.
- Record whether final broker order evidence was collected successfully. If final status collection fails, keep the original Run failure, mark order evidence incomplete, and add a safe warning rather than silently presenting an empty collection as complete.
- Keep the existing SQLite schema. New stage and order-evidence fields live in the typed `result_json`; no DDL migration or new database table is required.
- New Run-record fields are optional or defaulted so retained historical JSON remains readable. Missing historical evidence is rendered as unknown or not recorded.
- Do not persist derived user-facing Account impact. Derive it from Run status, mode, stage, order evidence, and evidence completeness so it cannot drift from the facts.
- Add one pure Run-detail presentation module with a single primary interface: convert one `StoredRun` into one immutable `RunDetailView`.
- The presentation interface performs no broker, SQLite, network, clock, configuration, or notification I/O. The route retrieves the Run; the presentation module interprets it; the template renders it.
- The presentation module owns exhaustive mappings for every Run outcome, Run status, and `FailureReason`. Tests compare the complete enum to the mapping so a new failure reason cannot be added without presentation behavior.
- The presentation module derives a verdict, plain-language summary, Account impact, required next action, timing facts, sell activity, buy activity, planned orders, retry information, notes, and relevant investigation details.
- The presentation module must never convert unknown evidence into a claim that no orders were placed or the Account was unchanged.
- Preview always reports that it placed and cancelled no orders. A live success reports that Required sell orders filled and broker accepted all required buy orders; it does not claim that buys filled.
- Running Runs report that execution is in progress. Interrupted Runs report that the process stopped before a durable result was recorded and that broker impact is unknown. Worker-crash and unknown internal-error cases likewise require IBKR inspection when broker activity cannot be ruled out.
- Keep the Run page's information hierarchy: verdict; Account impact; required next action; Run facts; broker activity; planned orders; investigation details.
- Separate planned orders from broker activity visually and semantically. Empty broker activity must be labelled according to evidence: none submitted, stage not reached, or evidence unavailable.
- Show requested, filled, and remaining sell quantities; application and broker statuses; average fill price or `Unknown`; broker error; hold reason; and market-cap price when available. Average fill price is display-only and never supplies the buy budget.
- Show requested, started, and finished times using the existing dashboard timezone convention. Show duration when both endpoints are available.
- Render the stored safe error as supporting detail, not as the only explanation. Render calculation notes with their recorded information or warning severity.
- Put additional recorded Account state, Targets, reserve, and price evidence in a progressive investigation section so common successful Runs remain concise.
- Remove trading interpretation from Jinja conditionals. Jinja remains an HTML adapter responsible for escaping, accessibility markup, and display loops.
- Add a Notifications card as the fourth item in Overview's existing Readiness section. The card is derived solely from safe runtime settings and never includes the channel value.
- Notification state is `Disabled` when notifications are off, `Misconfigured` when enabled with a blank channel, and `Configured` when enabled with a nonblank channel. `Configured` explicitly does not claim that delivery has been verified.
- Preserve all current notification sending, masking, timeout, retry wording, and failure isolation behavior. This change exposes configuration state; it does not make notification delivery durable.
- Update the current behavior documentation and add an ADR recording the rolling sell-inactivity decision, absence of an absolute cap, fail-closed handle validation, and the invariant that buys wait for completed sells. Historical reports remain historical.
- Do not add locks, leases, threads, pool warming, a new worker, or any other concurrency mechanism.

### Post-sell Account-state amendment

- After all required sells are confirmed filled, retain that completed snapshot and do not read those sell handles again during the Run.
- Before buy planning, call the broker's explicit complete Account-state refresh and use its returned cash and positions directly. Do not estimate the buy budget from sell average fill prices and do not derive positions by subtracting sells from the initial snapshot.
- Make one initial refresh request. On `AccountDataError`, wait a configurable delay and retry up to a configurable maximum. The immutable defaults are five retries after the initial request and 30 seconds between attempts.
- If every refresh attempt fails, return `FAILED / ACCOUNT_DATA_UNAVAILABLE` and place no buys.
- Missing sell average fill price remains `None` in durable evidence and renders as `Unknown`; never substitute zero.

## Settled Testing Decisions

- Tests assert observable behavior through the highest practical seam rather than private implementation details. A test should describe what a complete Account Run returns, what durable evidence survives, or what an authenticated user sees.
- The primary sell-monitoring seam is a complete live `rebalance_account` call with a fake broker adapter and deterministic time control. The test must prove that fills can continue beyond five total minutes without failure while avoiding real-time sleeps.
- Add a sell-progress test in which combined filled quantity increases inside each rolling five-minute window and the sell eventually fills. The Run succeeds through the sell leg rather than returning `ORDERS_TIMED_OUT` at five total minutes.
- Add a no-progress test in which a working sell remains unchanged for five consecutive minutes. The Run returns `FAILED / ORDERS_TIMED_OUT`, records the final sell evidence, places no buys, and does not cancel the new sell.
- Add multiple-sell tests proving that progress by any sell raises the combined high-water mark and resets the one sell-leg inactivity deadline.
- Add terminal-incomplete tests proving that rejected and cancelled sells fail immediately without waiting for the inactivity deadline.
- Add missing, duplicate, unexpected, and contradictory order-state tests proving that each condition fails closed and places no buys.
- Preserve and strengthen the existing orchestration assertion that every sell is submitted before any buy and that no buy is planned or submitted until every sell is confirmed filled.
- Add complete-Run tests proving buy planning uses the refreshed post-sell cash and positions, succeeds on the sixth request after five failed refreshes, fails before buys after six failed requests, waits 30 seconds between retries, and does not read completed sell handles again.
- Add presentation coverage proving a missing average sell fill price renders as `Unknown`.
- Add IBKR adapter tests proving remaining quantity, hold reason, and market-cap price map into typed broker state, with blank and zero values normalized safely.
- Add typed-result serialization tests proving execution stage, evidence completeness, and new sell fields survive parent/worker serialization.
- Add SQLite round-trip tests proving the complete typed result persists losslessly and retained historical JSON without new optional fields still loads.
- The primary dashboard test seam is the pure `StoredRun -> RunDetailView` interface. Use table-driven tests covering every `FailureReason`, every outcome, running and interrupted statuses, Preview and live modes, known and unknown stages, complete and incomplete broker evidence, and pre-trade versus post-sell failures.
- Assert exhaustiveness directly: the tested presentation mapping keys must equal the complete `FailureReason` enum.
- Add Account-impact tests for no broker call, earlier-order cancellation uncertainty, partial sells, completed sells with no buys, partial buy submission, possible active orders, successful rebalance, Preview, and unknown worker/interruption impact.
- Add presentation tests proving planned orders are never described as submitted orders and missing evidence is never rendered as success or no change.
- Add a small number of authenticated route acceptance tests: normal success, safe pre-trade failure, post-sell failure, interrupted/unknown result, and HTML escaping. These prove route/template integration without duplicating the presentation matrix.
- Add Overview acceptance tests for Disabled, Misconfigured, and Configured notification states. Assert that the configured channel value is absent from response bodies in every state.
- Reuse existing fake broker, fake clock, temporary SQLite, notification rendering, web acceptance, state persistence, and process-boundary patterns already established in the test suite.
- Tests must use temporary SQLite paths, synthetic Account IDs, fake external dependencies, and no real Gateway, ntfy, production credentials, or working `accounts.yaml`/`.env` files.
- Run the complete `tools/validate.sh` workflow. The Python suite, Compose validation, and production-image smoke test must pass. The Linux production-image probe remains authoritative for the existing `fork` and descriptor boundary.

## Out of Scope

- Changing buy acknowledgement semantics, deadlines, accepted statuses, or the rule that accepted buys may remain working after a terminal Run.
- Adding an absolute maximum duration to sell completion.
- Cancelling newly placed sell or buy orders when a Run fails.
- Changing Strategy calculations, portfolio-wide optimization, reserve policy, order quantities, order types, symbol order, or buy limit prices.
- Adding post-Run order reconciliation, a background order monitor, a management CLI, or another process.
- Adding locks, leases, leader election, threads, or any new concurrency mechanism.
- Changing retry eligibility or the one-retry policy for Signal Runs.
- Persisting the complete IBKR trade event log.
- Adding SQLite columns, tables, an ORM, PostgreSQL, Redis, or a message broker.
- Making notification delivery durable, recording delivery receipts, sending a test notification, or displaying the notification channel.
- Retrofactively reconstructing missing evidence for historical Runs.
- Automatically modifying the deployment `.env`, recreating containers, deploying the branch, or checking real IBKR orders as part of implementation.

## Further Notes

- The incident that motivated this change involved a scheduled paper Run in which IBKR accepted a market sell and continued filling it in small batches. The application reached its absolute five-minute deadline while the sell was still progressing and incorrectly treated total elapsed time as a stall.
- The agreed policy is explicitly a rolling inactivity deadline with no hard maximum. “Indefinite” means the Run may continue without a total-time ceiling while new sell fills keep arriving; it still fails after five consecutive minutes without additional filled shares or when the broker reports an incomplete terminal state.
- The notification miss in the incident was a deployment configuration issue. `USER_NOTIFICATIONS_ENABLED` has since been changed by the user, but the running container must be recreated or redeployed for the environment change to take effect. Container recreation is not part of this specification.
- A notification state of `Configured` means only that notifications are enabled and a nonblank channel exists. It must not be described as verified or healthy without delivery evidence.
- The current relevant regression baseline was 109 passing tests before implementation. Two temporary deterministic probes demonstrated the absolute-deadline defect and the missing-order-state success defect; the probes were removed after confirming the behavior and must be replaced by permanent tests at the approved seams.
- No commit is authorized by this specification.
