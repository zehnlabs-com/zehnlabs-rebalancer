# Consistent Run notes and notifications

## Problem Statement

When I review a rebalance, I need to know what happened to my Account, what remains uncertain, and whether I need to act. If the same warning appears twice, I cannot tell whether the rebalancer observed two separate problems. If the notification says that no sells filled while the Run page says the broker outcome is unknown, I cannot rely on either explanation.

The Run page separately describes the outcome, the effect on the Account, and the availability of broker information. The notification formatter makes its own interpretation. Both also receive sentences recorded during execution. Some decisions about what to show depend on the exact English wording of those sentences.

## Solution

A Run is one attempt to preview or rebalance one Account. Notes are the explanations and observations on its results page. A Run notification is the message sent through Ntfy or a configured webhook. Activity describes the action that requested a Run, when such an action exists.

Give each reportable condition one meaning and one standard way to express it. The rebalancer will assemble the messages for a Run, select those appropriate for each destination, and remove repetitions before rendering. A subscriber who reads both the dashboard and a notification should get the same account of events, even when the notification contains less detail.

The existing Run page, Activity page, and notification formats stay in place. This change concerns which facts they communicate and how consistently they communicate them.

## User Stories

1. As a subscriber, I want each observation to appear once in a Run’s Notes, so that I can tell how many distinct issues need my attention.
2. As a subscriber, I want a notification and the corresponding Run to agree, so that I can act on the notification without reconciling two explanations.
3. As a subscriber, I want to see when the rebalancer used two different price sources for one symbol, so that I can investigate the change.
4. As a subscriber, I want to see separate warnings for different symbols, so that I know which holdings or orders to inspect.
5. As a subscriber reviewing a Preview, I want to know that it placed and cancelled no orders, so that I can distinguish a calculated plan from actual trading.
6. As a subscriber reviewing an interrupted Preview, I want advice appropriate to a simulation, so that I do not investigate broker activity that the Preview could not have caused.
7. As a subscriber reviewing a running rebalance, I want to know that its outcome is still pending, so that I do not mistake an empty order list for a final result.
8. As a subscriber, I want a completed Run to distinguish no orders, sells only, buys only, and both sides, so that I know what it actually did.
9. As a subscriber, I want to distinguish an accepted buy from a confirmed fill, so that I know whether an order could still be working.
10. As a subscriber, I want to see a broker warning even when the order was accepted, so that I can investigate the warning without mistaking it for a rejection.
11. As a subscriber, I want the Run to retain the fact that it cancelled earlier orders even if it submitted no new ones, so that I understand what changed.
12. As a subscriber, I want to know when cancellation could not be confirmed or another source has working orders, so that I can check the correct orders.
13. As a subscriber, I want confirmed sell fills to remain visible if a later step fails, so that I know which part of the rebalance took effect.
14. As a subscriber, I want to distinguish a partial fill, a rejection, an unacknowledged order, and an order that was never placed, so that I know what may still happen at the broker.
15. As a subscriber, I want a clear warning when the rebalancer cannot establish broker activity, so that I can check open orders and positions before starting another rebalance.
16. As a subscriber, I want to know whether a retry was created, an existing action was reused, or no automatic retry will occur, so that I do not request the same rebalance twice.
17. As a subscriber, I want the notification to give the actual scheduled time when one exists, so that I can distinguish an already queued action from a retry at the next market open.
18. As a subscriber, I want to review detailed adjustments to buy quantities on the dashboard, so that routine planning details do not crowd out important notification content.
19. As a subscriber, I want the Activity message to agree with its linked Run while retaining scheduling and restart information, so that I can tell what happened to my request.
20. As a subscriber, I want to keep reading older Runs after an upgrade, so that I can investigate past decisions without losing recorded observations.

## Implementation Decisions

### 1. Give each message a single author

Introduce an application class named `RunMessages`. Its static methods describe specific conditions, such as a fallback price, an unconfirmed cancellation, or the reuse of a pending rebalance. Each method accepts only the facts needed for that condition. It owns the wording, the severity, and the audience. A caller supplies facts such as the symbol and price source. It cannot supply a sentence template or override the destination.

Each method returns the existing `NoteOut` value. Retain its text and severity, and add an `audience` field of type `Audience` with three values.

| Audience | Where the message is eligible to appear |
| --- | --- |
| `NOTES` | The Run’s Notes on the dashboard. |
| `NOTIFICATION` | The notification for that Run. |
| `BOTH` | Each destination independently. |

Severity remains either information or warning. A cash adjustment can be a warning for Notes only. An informational cancellation count can belong in both places. Severity never decides the audience.

The calculator remains an independent package. It owns the descriptions of its calculations, including symbols, quantities, and amounts. Its existing `Note` contains only a level and text. Add a small typed distinction for cash trimming and a Target below one whole share. All other calculation notes can use the ordinary case. When converting a calculator note, pass the typed observation to `RunMessages`. Preserve its description and severity and assign the audience from the type of observation. The calculator needs no knowledge of the dashboard or notifications.

Broker responses and recorded error details are inputs. Preserve their original text in the Run record. Use the shared methods for the rebalancer’s explanation of those inputs. Keep logs, field labels, order data, and notification delivery metadata outside the message collection.

### 2. Decide each fact once

The execution engine records observations as they occur. The Work Manager reports the retry decision in the parent process. One shared function interprets the Run’s mode, status, outcome, failure reason, execution stage, available order results, and whether final order information was collected. It returns the explanation and any follow-up action using only the data supplied by its caller. It must work for running and interrupted Runs that have no returned worker result.

The Run page and notification formatter use this same interpretation. Replace the independent decisions about successful activity, Account impact, broker evidence, and whether any sells filled. Each renderer can select the messages that apply to its destination and add the appropriate order details. Neither renderer should decide for itself what an empty list of orders means.

Use the following rules in the interpretation.

| Recorded facts | What the reader should learn |
| --- | --- |
| Preview, including failed or interrupted Preview | The Run placed and cancelled no orders. Keep plans separate from actual orders. Never tell the subscriber to inspect broker orders because the Preview stopped. |
| Live Run still running | The outcome is pending. Explain once that final broker information is unavailable. |
| Interrupted live Run or worker failure with no reliable execution information | Broker activity is unknown. Advise checking open orders and positions before another rebalance. A known failure before execution can instead say that no new orders were submitted. |
| Failure before new orders, including earlier cancellation activity | Say that no new orders were submitted when that is known. Preserve any reported cancellation count. Warn separately if earlier orders may still be active. Avoid claiming the Account was unchanged. |
| Foreign working orders | In Preview, report the observed orders. In a live Run, explain that they prevented trading and retain the specific orders for investigation. |
| Successful live Run | Describe only the activity that occurred. Distinguish no new orders, sells only, buys only, and both. Explain buy acceptance without promising execution. If planned orders have no corresponding results in an older Run, explain the gap instead of claiming no orders were needed. |
| Incomplete sell execution | Preserve recorded fills and distinguish working orders from terminal rejections or cancellations. Report uncertainty when the final state cannot be established. |
| Sells confirmed, followed by failure during refresh, pricing, planning, or the market check before buys | Keep the confirmed fills and explain that buy submission did not begin. The market check also runs before sells, so its name alone cannot establish which orders were sent. |
| Buy submission started | Preserve accepted, rejected, unacknowledged, and explicitly unplaced results. An unacknowledged buy may still be active. Preserve confirmed sells even when buy status is uncertain. |

Use actual order results before drawing conclusions from the execution stage. A plan alone proves neither placement nor rejection. A complete status observation can still show a working order. Missing information cannot establish zero fills. If the Run lacks enough information to make a narrower claim, describe what is unknown and retain what is known.

Keep the acknowledgement deadline separate from the broker’s reported status. For example, the rebalancer can first observe a buy as filled after the deadline. The Run can still fail because it did not receive a timely acknowledgement. In that case, retain both the timeout and the reported fill. Do not describe that filled order as possibly still working.

### 3. Assign the audience at message creation

The table sets the audience for each family of messages. It applies after the rebalancer has determined what happened. For example, an accepted buy with a broker warning keeps its accepted status. The warning belongs with the order and does not turn the Run into a failure.

| Condition | Audience | Information to preserve |
| --- | --- | --- |
| The Run has an outcome, a failure cause, or an important effect on the Account | Both | Use the shared explanation. The verdict or notification title may already communicate part of it. |
| A price came from a fallback source | Both | Symbol and source, such as last trade, last close, or historical bar. |
| Earlier application orders were cancelled | Both | The number of earlier orders reported cancelled. |
| Fractional shares remain | Both | Symbol, remaining quantity, and existing follow-up guidance. |
| The Strategy returned no Allocations | Both | The effect on the plan. Do not imply that planned sales have already occurred. |
| A Replacement Set caused the calculator to rescale weights | Both | The affected symbols or adjustment described by the calculator. |
| Preview found a valuation discrepancy | Both | The computed value and broker value. In live mode this is a failure cause. |
| Cash is at or below the reserve | Both | The cash, reserve, and effect on buy planning. |
| Insufficient cash caused buys to be reduced or skipped | Notes | The affected symbols and adjustments. |
| A Target would buy less than one whole share | Notes | The symbol, Target value, and reference price. |
| Preview observed foreign working orders | Both | The orders the Preview encountered. |
| Broker activity is uncertain or manual follow-up is required | Both | What remains uncertain and the applicable next step. |
| The parent decided whether to retry a failed or market-closed live Run | Both | Whether a retry was created, a pending rebalance was reused, or no automatic retry will occur. |
| A notification summarizes orders | Notification | Planned orders in Preview, order counts on success, and recorded fills and buy acknowledgements on failure. Keep the dashboard’s per-symbol order details separate. |
| A notification gives the time of the pending rebalance | Notification | The execution time and whether the action is scheduled for the next market open. |

Audience determines eligibility. The existing notification kind determines which information the notification includes. Neither the presence of a note nor its audience triggers a send.

- A successful rebalance, an ordinary live failure, and a completed Preview include eligible supplementary observations.
- A failed Preview reports the cause without the general list of observations. A worker crash can leave a generic error saying that orders may have been placed. Preserve that original error in storage. Use the Preview explanation on the Run page, in Activity, and in the notification so none suggests that the Preview traded.
- A market-closed Signal queued for a later attempt reports the closure and retry information without the general list of observations.
- Running and interrupted Runs have no completion notification. Disabling notifications continues to prevent delivery.

### 4. Assemble each destination once

1. Start with the messages selected from the shared interpretation, the parent’s retry message, and the recorded observations for this Run. The notification can use the observations on the returned result. The dashboard can use the saved Run record. Never concatenate the two copies.
2. Select the messages eligible for the destination and the applicable notification kind. Keep the current sequence of explanation, next action, retry information, and remaining observations in their original order.
3. Give a fact one place in that output. If the existing verdict and summary already explain it, do not add another Notes bullet. If a notification title communicates the retry decision, let the body add only the missing details, such as timing or reuse. A repeated statement in the stored error must not become a second explanation. Keep distinct safe error details available.
4. Remove remaining exact duplicates within that destination and Run. Use the complete message text before adding labels, formatting, or masking. Preserve the first occurrence’s position. If identical text has different severity, keep the warning. Do not merge separate Runs, distinct symbols, different price sources, or separate order rows.
5. Render the selected messages once. Keep the existing title, tone, layout, and per-symbol order presentation. Omit empty message slots. The Notes list receives the finished selection. The template must not add its own unconditional Account impact or broker evidence sentences.

For example, if the Preview summary explains that no orders were placed or cancelled, the Run page has already communicated that fact. The builder leaves it out of Notes. This decision follows from the Preview mode and the purpose of the summary. Exact equality cannot resolve two differently worded explanations. Do not introduce fuzzy matching, prefix tests, or keyword searches to decide what new messages mean.

**Order and error details.** For new Runs, keep the broker error code and description on the order. Stop creating a supplementary note from those same fields. Keep the flag that records whether final order information was collected. Use it in the shared interpretation and existing diagnostics without also generating a generic warning about the flag.

Some stored errors are summaries assembled from the order results. For example, a rejected buy can already identify its symbol, quantity, broker status, and error in the order row. When the application builds an error from those facts, leave the details to the row and use the shared explanation for the consequence. Preserve distinct safe details such as a missing price for a named symbol, inconsistent sell progress, or a failure that has no corresponding order row. A failure reason by itself is insufficient to decide that all error details are redundant.

**Notification content.** Omit supplementary copies of broker errors. Include the failure cause and relevant order results once. Mask the Account identifier, redact the Run identifier, and retain the 3,500-byte UTF-8 body limit. Place any essential warning, next action, and retry time before lengthy error descriptions, order lists, and optional observations so that truncation cannot remove the guidance. Preserve the existing Preview order limit and the same selected content for text and JSON delivery.

### 5. Keep Activity and retry messages consistent with the Run

Activity is a separate view of an action. It does not receive the Notes list. When the Activity message describes a linked Run, use the shared explanation. For example, a busy Strategy should have the same explanation in Activity, the Run results, and the notification. Keep the fact that an interrupted action was not replayed. Preserve action-specific messages about scheduling, rescheduling, and cancellation. A completed action means that processing finished. The linked Run determines whether trading succeeded.

The Work Manager already decides whether to create a retry or reuse a pending rebalance. Use its existing `RetryDecision` to create one optional `retry_message` of type `NoteOut` on the nested Run record before saving the result. Keep it separate from the general observations. This lets both renderers identify the retry message without matching English sentences. Store it in the same transaction as the Run and any new Work Item. Send a notification only after successful persistence.

The saved message describes the decision at the time of the Run. A later success can cancel a pending retry. Do not promise that an action recorded in history is still pending. Use the existing notification context for the execution time. There is no need to store another copy of the Work Item.

| Decision for a failed or market-closed live Run | Run’s Notes | Notification |
| --- | --- | --- |
| A Signal created a retry | State once that the rebalancer scheduled an automatic retry. | The title communicates the retry or queued action. Give the scheduled time in Eastern time and identify the next market open. |
| A Signal reused a pending rebalance | State that an existing rebalance was used and identify the pending action by its Activity reference. | Give the existing action’s time and explain that it was already scheduled. Use the next market open description only for Scheduled or Retry actions. An immediate action can also be reused. Keep the Activity reference out of the notification. |
| The action cannot retry automatically | State once that this attempt will not be retried automatically. | Let the final failure title communicate that decision. |

For failed Dashboard, Initial setup, Scheduled, and Retry Runs in live mode, report that no automatic retry will occur. Omit retry messages for Preview and successful Runs. A Signal dropped because its Strategy is already running still creates no Run or notification. A busy dashboard action still receives its recorded failure.

### 6. Keep saved Runs accessible after an upgrade

Keep the existing SQLite query and the existing call to Pydantic that loads the saved Run result from JSON. Runs saved before this change lack two fields. Define defaults on the Pydantic models so those Runs continue to load automatically.

- `NoteOut.audience` defaults to `Audience.BOTH`. An older note keeps its original text and severity and remains eligible for display in Notes. Opening a saved Run never sends a notification.
- `RunRecord.retry_message` defaults to `None`. An older Run may still contain a retry sentence among its notes. If the Run contains no retry information, show no retry message.

Pydantic applies these defaults in memory. No database migration or update to saved Runs is required.

Confine recognition of old retry sentences and duplicate order or evidence notes to records that lack the new fields. Suppress a historical note only when the same fact is accounted for elsewhere. Older records may say only that a retry was scheduled. Keep that level of detail. Do not guess whether the parent created a new action or reused one, or infer the decision from today’s queue.

## Testing Decisions

Use the existing Run page, Activity page, notification renderer, and saved-record checks. A good test verifies the facts a subscriber sees, what they do not see, and the agreement between destinations. It should remain useful if the internal method names or the collection implementation change. Use synthetic Accounts, temporary state, and controlled broker inputs. Inspect the rendered message without contacting an external destination.

1. Follow the existing dashboard acceptance checks. Compare the rendered Run and linked Activity for the same action. Verify the verdict, message, next step, and order details together. Check that no other part of the page restates the same fact. Include running and interrupted live Runs, interrupted Preview, and actions without a linked Run.
2. Follow the existing notification rendering checks. Compare the notification with the same Run result that supplied the dashboard. Where no notification is sent, verify that absence. Cover all three audiences, both severities, notification kinds that omit supplementary notes, and identifier masking. Use a long order list to verify that essential guidance survives the size limit. Confirm that Ntfy and webhook delivery use the same selected content.
3. Exercise a live Run whose two pricing stages select the same source for a symbol, then a Run whose sources differ. Check the rendered Notes and notification for exact counts and ordering. Include another symbol so that removing one duplicate cannot erase a separate observation. Verify that Notes-only messages stay off notifications even if their wording changes.
4. Cover each combination of successful order activity and the failure cases in the interpretation table. Include earlier cancellations followed by a pricing failure, a market closure after filled sells, partial sells, an accepted buy carrying a warning, a fill observed after the acknowledgement deadline, and missing worker results. Verify that a worker crash in Preview cannot produce a live trading warning. Check for unsupported claims as well as repeated sentences.
5. Follow the existing Work Manager and notification checks for a new retry, reuse of an immediate or scheduled action, and a final failure. Verify a single explanation, correct timing, and no notification claiming a retry when persistence failed. A Signal Run need not have an Activity entry.
6. Follow the existing Run result round-trip checks using temporary SQLite state. Reload a new result with audience metadata and a separate retry message, then an older result with a retry sentence among its notes. Verify retained text, severity, order, and dashboard visibility, including an unfamiliar historical note. Confirm that reading the old result leaves it unchanged.

## Out of Scope

- Redesigning the dashboard, moving panels, changing verdict titles or tones, or changing order rows.
- Changing quote requests, price selection, allocation calculations, order handling, broker connections, retry scheduling, or restart recovery.
- Adding notification preferences, providers, delivery events, or a new service.
- Introducing a new SQLite schema, rewriting saved Runs, or changing retention.
- Changing standalone notifications such as Gateway checks.

## Further Notes

The two price observations in the example serve different purposes. Initial valuation selects a Mark. A live Run that reaches buy planning requests quotes again and checks the Buy reference for every Target and remaining holding, even when it ultimately places no buys. Preview reuses its initial quotes. A repeated source describes the choice made at each stage. The broker library can retain a previous close, so the message cannot establish that two fresh closing prices arrived.

**Rolling back to an older release.** The release that predates this change rejects unfamiliar fields in saved Run results. If you roll back after saving Runs with `audience` or `retry_message`, that release will fail to load those results. Document this limitation in the upgrade guidance when implementing the change.

The existing notes issue describes the original symptoms. This specification defines the intended behavior wherever older examples require separate messages for Account impact and broker evidence.
