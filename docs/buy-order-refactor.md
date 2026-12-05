# Buy order refactor: required changes

Status: Accepted design; not yet implemented
Date: 2026-11-30

This is a delta specification. It describes only the behavior that must change.
Existing behavior not explicitly changed here must remain unchanged.

This effort includes DDL changes to the SQLite database in order to properly represent the data we store. The system is currently not in production so no migration or backward compatibility is required.

## 1. Finish live Runs after buy acknowledgement

Replace the post-buy full-fill wait with a broker-acknowledgement wait. Do not
wait for accepted buys to fill.

Treat these IBKR states as accepted:

- `PreSubmitted`
- `Submitted`
- `Filled`

Do not yet treat these states as accepted:

- `ApiPending`
- `PendingSubmit`
- `PendingCancel`
- blank or unknown status

Treat `Cancelled`, `ApiCancelled`, `Inactive`, an explicit broker rejection, blank/unknown states,
and a placement exception as failures.

Add an immutable validated buy-acknowledgement timeout `buy_order_timeout_seconds` to `TradingConfig`, with a
default of 30 seconds. This is one deadline for the complete buy set, not 30
seconds per order. It is separate from the existing sell-completion and
cancellation-confirmation timeouts. Existing `order_timeout_seconds` in `TradingConfig` must be renamed to `sell_order_timeout_seconds`.

If every intended buy reaches an accepted state before the deadline, finish the
Run as `SUCCEEDED`. No `SUBMITTED` outcome is required anymore.

The sell leg does not change: required sells must still fill before buy planning
and placement.

## 2. Do not cancel buys after an incomplete submission

If IBKR accepts some buys but another buy is rejected, fails during placement,
or is not acknowledged before the deadline:

- finish the Run as `FAILED`;
- leave already accepted buys working;
- record which intended buys were accepted, rejected, not acknowledged, or not
  placed; and
- record the actual broker error code and message when IBKR supplied them. This must appear in dashboard notes.

If no broker error was supplied, report that acknowledgement was not received
and that the order may still be active. Do not describe a missing
acknowledgement as a broker rejection.

## 3. Refresh Account state after cancelling earlier orders

The next Run will use the existing behavior that cancels working orders placed
by this application. Because accepted buys may now remain working after a
successful Run, an order may fill while that cancellation is in progress.

After those cancellations reach terminal states, explicitly refresh positions
and cash before calculating new sells or buys. The new plan must not rely only
on Account values cached before cancellation. If fresh Account state cannot be
obtained within the applicable timeout, fail before placing new trades.

Do not add a thread, lock, lease, background reconciler, or other concurrency
mechanism for this refresh.

## 4. Change the durable buy-order result

For live buys, replace fill-oriented output with submission-oriented output.
The typed Run result and `runs.result_json` must retain, for each intended buy:

- symbol;
- side;
- requested quantity;
- order type and limit price;
- acknowledgement result;
- last relevant broker status; and
- broker error code and message, when present.

Do not store or display buy filled quantity or average fill price. Do not add
post-Run fill reconciliation; a terminal Run remains immutable.

Broker errors must survive conversion from the IBKR adapter through the typed
worker result and SQLite persistence. The dashboard must not have to reconstruct
them from logs.

This change does not alter the sell calculations that require fill information
during execution.

## 5. Replace final cash with estimated remaining cash

Stop presenting `cash_end` as observed final Account cash.

For a successful Run, calculate:

```text
estimated_cash_remaining = conservative_post_sell_cash
                         - sum(buy quantity * buy limit price)
```

Display it as:

> Estimated cash after all buys fill at their limit prices

Do not present this value as a broker balance. On an incomplete buy submission,
show the accepted and uncertain orders instead of presenting the estimate as an
expected final balance.

Presentation, code, and storage should reflect this change.

## 6. Change automatic retry eligibility

Retry eligibility depends only on the Run source, not on the failure reason.

| Run source | Retry after `FAILED` or `MARKET_CLOSED` |
| --- | --- |
| Signal | Schedule exactly one Retry for the next configured market open |
| Dashboard | Do not retry |
| Initial setup | Do not retry |
| Scheduled | Do not retry |
| Retry | Do not retry again |

This applies to every failure reason. A pending rebalance that already satisfies
the Signal retry may be reused under the existing durable-work rules.

## 7. Change dashboard and notification wording

For a successful live Run, state that required sells filled and broker accepted
all required buys. Do not say or imply that all buys filled or that the Account
has already reached its final target holdings.

For an incomplete buy submission, state that:

- `Your broker did not accept all orders and currently the account may not be in the desired state.`
- whether an automatic Retry was scheduled.

The Run detail Notes section must show the actual broker error code and message
for every broker error, including sell and buy errors. A summary such as
`BUY 2304 of 6584 FTLS` is not an adequate broker-error explanation.

The retry sentence must match the source:

- Signal: `An automatic retry was scheduled`.
- Dashboard, Initial setup, Scheduled, or Retry: `This rebalance attempt will not be automatically retried.`.

## 9. User facing capitalization

Currently the application capitalizes words such as Account, Strategy, Run, etc. in the middle of a sentence. Look for all such user facing instances and replace the first capital letters a normal lowercase letter. This does not apply to headings, or other instances where the word should appear with the first letter being capital.

## 10. Ntfy notifications
- Notifications need not include `Not enough cash for all buys...` or `would buy less than one share` messages.
- Rename `Cash` to `Estimated remaining cash`

## 11. Required regression coverage

Add tests proving that:

1. `PreSubmitted`, `Submitted`, and `Filled` satisfy buy acknowledgement.
2. Pending, blank, and unknown states fail after the configured 30-second batch
   deadline.
3. Cancelled, inactive, rejected, and placement-error buys fail immediately.
4. A partially filled `Submitted` buy succeeds without waiting for the rest.
5. A partially accepted buy set fails without cancelling accepted buys.
6. Broker errors survive typed result serialization and appear in Run Notes.
7. A missing acknowledgement is not mislabeled as a broker rejection.
8. Account state is refreshed after cancellation before a new plan is built.
9. Every failed or market-closed Signal Run receives exactly one next-open
   Retry.
10. Dashboard, Initial setup, Scheduled, and Retry Runs never create an
    automatic Retry.
11. Success wording describes buy acceptance and labels remaining cash as an
    estimate.
12. The November 30 FTLS case succeeds once the order reaches `PreSubmitted` or
    `Submitted`, without waiting for its remaining quantity to fill.

Update existing documentation only where it conflicts with these changes.
