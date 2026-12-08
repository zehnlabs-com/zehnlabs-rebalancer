# Rebalancing logic

This document summarizes the current execution contract. The Railway/dashboard implementation specification and ADRs are authoritative.

## One Account Run

1. The parent creates `run_id` and `batch_id` and persists a `running` Run before worker submission.
2. The worker fetches allocations, validates/scales targets, and applies the Account's built-in Replacement Set.
3. A live Run checks the XNYS market before opening a broker connection.
4. A live Run cancels only this application's working orders; any foreign working order stops it. After those cancellations become terminal, it explicitly refreshes positions and cash before planning. Preview cancels nothing.
5. Read fresh Account cash, NetLiquidation, positions, and quotes. Missing values or prices fail closed.
6. Calculate `V0`, the fixed reserve, and a portfolio-wide sell plan. A live value mismatch above 2% stops before orders.
7. Preview simulates sell proceeds, plans buys, records both plans, and places no orders.
8. Live execution submits market sells in symbol order and waits for all required sells to fill. One five-minute inactivity deadline covers the sell leg and resets whenever the combined filled quantity reaches a new high. There is no absolute duration cap while fills progress. Missing, duplicate, unexpected, contradictory, or terminal-incomplete sell evidence fails closed and blocks buy planning.
9. After all sells are confirmed filled, retain that final sell evidence and stop reading the completed sell handles. Explicitly refresh complete Account state from IBKR, using one initial request plus up to five retries 30 seconds apart. If every request fails, stop before buys. Use the refreshed cash and positions with fresh quotes to plan buys under the same reserve; average sell fill price is display-only.
10. Submit DAY limit buys in symbol order and wait on one Batch deadline for every intended buy to reach `PreSubmitted`, `Submitted`, or `Filled`. Accepted buys are not required to fill before the Run finishes, and an incomplete submission leaves accepted buys working.
11. On success, record estimated remaining cash after all buys fill at their limit prices. Return one typed `AccountRunResult`; the parent stores its complete typed record losslessly, including execution stage and final-evidence completeness, and finishes any linked Work Item.

## Durable work

Dashboard Preview is due immediately, including outside market hours. Rebalance Now and initial work are immediate only while the market is open; otherwise they are scheduled for the exact next configured XNYS time. “Schedule for Next Market Open” is always scheduled.

The scheduler owns dispatch. It selects at most one pending item per Account in order of `execute_at`, rebalance before Preview, `created_at`, and `work_id`; groups by action and Strategy; and awaits groups sequentially. A pending/running Preview and rebalance may coexist for one Account, but duplicate Account/action work may not.

Overdue Preview work runs immediately after restart. Overdue rebalance work runs only after that session's configured time while the market is open; otherwise its time moves to the next scheduled session. Interrupted work is never replayed.

## Retry policy

A failed or market-closed live Signal creates exactly one `retry` rebalance Work Item for the next market open. A pending rebalance already satisfies that requirement. Dashboard, Initial setup, Scheduled, and Retry Runs never retry automatically. Preview never retries and never blocks the one pending rebalance.

A successful eligible Run cancels any still-pending retry. Ably Signals do not create Work Items. A Signal colliding with its Strategy's active Batch is logged and dropped; durable Work instead completes once with `STRATEGY_BUSY` and no broker call.

## Sources

Run source labels are Signal (`signal`), Dashboard (`dashboard`), Initial setup (`initial`), Scheduled (`scheduled`), and Next-open retry (`retry`). Work sources omit Signal and use Dashboard, Initial, Scheduled, or Retry.

## Restart and retention

Startup marks leftover `running` Runs and Work Items `interrupted` and never replays them. Terminal Runs and completed/cancelled Work Items older than 365 days are pruned. Pending, running, and interrupted records are retained.
