# Architecture

The supported topology has exactly two deployable services: `rebalancer` and the pinned stock `ibkr-gateway`. `rebalancer/` remains the Python source directory; it is not a third service.

`rebalancer` has one Uvicorn worker and one parent Python process. That process owns FastAPI, Account and Work management, Ably subscriptions, the scheduler, the existing `ProcessPoolExecutor`, notifications, and SQLite. The explicit Linux `fork` pool remains an internal execution boundary. Workers receive immutable typed Account/configuration/run inputs and return typed results; they never receive SQLite, FastAPI, or Ably objects.

SQLite at `/app/state/rebalancer.db` stores Account configuration, Work submissions and their Work Items, onboarding initialization receipts, Run history, dashboard sessions, and login throttles. Only the parent opens it. Short-lived connections use foreign keys, DELETE journaling, FULL synchronous durability, initial schema version 1, and integrity checks. SQLite files from earlier development schemas are not backward-compatible and must not be reused.

A Work submission is the durable identity of one dashboard form submission. Bulk Preview and initial-setup Work Items share that identity, while executor batches retain their separate Run `batch_id`. Initial onboarding completion also stores a durable receipt for the enabled Account configuration so replay cannot create a second initial batch after terminal Work history is pruned. Onboarding status itself remains derived from current Account rows.

Workers capture the attempted execution stage, raw Strategy allocations, Account state, reserve, price evidence, and bounded final order evidence in the typed Run record. These inputs survive validation, solver, and broker failures without storing an unbounded event log. Historical records without the newer optional fields remain readable. Live buy results retain each intended order's acknowledgement, last broker status, and broker error details without storing buy fills. Sell evidence also retains requested, filled, and remaining quantity plus available hold, market-cap-price, status, and broker-error facts. A successful result stores estimated remaining cash after every buy fills at its limit, not an observed broker balance.

After every required sell is confirmed filled, the worker stops reading those sell handles and explicitly refreshes complete Account state from IBKR. The initial refresh plus up to five retries, 30 seconds apart, must produce valid cash and positions before buy planning begins. Buy quantities use that refreshed state; sell average fill price is display-only evidence and is never substituted with zero or used as the buy budget.

The run-detail route converts one `StoredRun` through a pure presentation interface before rendering. That interface owns the exhaustive Run-status, outcome, failure-reason, execution-stage, Account-impact, and next-action mapping; Jinja remains an escaping and display adapter.

The dashboard is always started. A new installation directs the user to add Accounts; unavailable Gateway/Zehnlabs/Ably dependencies appear as readiness errors rather than terminating the web process. `/healthz` checks the responsive event loop and SQLite only. The UI calls durable Work Items Account actions and groups them under Activity, with every pending/running action shown before bounded recent history; internal model and database names remain unchanged. Opening a saved Account for editing is a local read and remains available during external outages; validation is required for new, changed-Strategy, or re-enabled Accounts.

Signals execute through the same typed application services used by dashboard work. A Signal that collides with its Strategy's active Run keeps the established log-and-drop behavior. Durable dashboard/scheduled work instead finishes once with `STRATEGY_BUSY` and no broker call.

There is no PostgreSQL, Redis, separate dashboard, separate worker service, management CLI, lock, lease, or leader election. One application process and one SQLite writer are the supported topology.
