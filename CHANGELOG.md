# Changelog

## Unreleased

- Dashboard fixes. A stale sign-in page no longer rejects a correct password after an idle
  logout; the same-origin check still applies. Overview's Recent Runs now leads with the
  requested time (linked to the run) and shows the run's Strategy under its Account, which
  links to the Account page. Run results link the Account number to that page and show a new
  Allocations section before Sells and Buys. Filled orders no longer repeat their status
  line, JSON evidence in Details renders in `<code>`, and run copy says "broker" instead of
  "IBKR". The Account page shows its newest retained activity and runs regardless of age,
  spanning at most seven days back from the newest record. The Accounts import panel states
  why import is unavailable when accounts exist, and the Notifications readiness copy no
  longer claims unverified delivery. The duplicated run-result notes remain a known,
  separately tracked issue (`docs/notes-issue.md`).

- Reworked the run-result Allocations card: strategy and planned allocations sit side by side
  under `Strategy and planned allocations`, a symbol moved by the Replacement Set reads
  `SOURCE → TARGET` in the planned table so both tables keep Strategy order, and estimated
  remaining cash sits beneath the planned table instead of in its own column. The card stacks
  its tables on narrow screens, and the `Run facts` panel is now `Run summary`.

- Replaced whole-share floor sizing and cash-shortfall priority trimming with a portfolio-wide
  PuLP/native-HiGHS optimization that minimizes total absolute dollar drift. The initial model
  selects the single sell wave; after actual sells, a buy-only model selects the single buy wave.
  Fractional-broker planning is unchanged.
- Added strictly validated `trading.optimization_timeout_seconds` (default `10.0`, range
  `0.1`–`60.0`) and fail-closed optimization error reporting.
- Fixed concurrent IBKR account runs failing with warning 2101 by replacing the legacy
  single-account update subscription with one targeted multi-account subscription per connection.
- Stopped failed Dashboard and Initial setup Runs from creating automatic next-open retries;
  Signal-triggered Runs retain retry-once behavior.
- Dashboard polish: Notification settings places the delivery form beside the provider guide on
  desktop, the header mode badge is green when live and grey when paper, account card actions
  share one button style, and Accounts are listed in ascending account-number order.
- Added a background IBKR Gateway monitor that probes the connection once a minute and caches
  the result. Overview renders the cached status immediately and refreshes it every minute; the
  Gateway card now shows only `Ready` or `Disconnected`, and a stale cache shows `Disconnected`.
  Login no longer probes the Gateway, and the twice-daily pre-open/pre-close check reads the
  cached result, confirming with one more sample before notifying. The managed-Account list used
  by `Add accounts` now comes from the monitor and survives a temporary Gateway outage.
- Added a scheduled IBKR Gateway connection check before each regular open and regular close
  (60 minutes by default, set in code, derived from the exchange calendar including half days).
  A failed check notifies the operator through the existing notification channel; it never
  blocks, cancels, or delays trading work.

## 3.0.0 — Rebalancer refactor

Breaking configuration changes; see §3.1 of `docs/refactor-prd.md` for the
full list and the upgrade notes in the README.

Behaviour changes:

- **SCOPE-1** The 0.5-point allocation band is removed. Every run aligns every
  symbol to its target as closely as whole shares allow. Deposits are invested
  on the next run.
- **SCOPE-2** The 1% commission divisor is removed.
- **SCOPE-3** Buy scaling, the adjustment pass, `max_account_utilization`, the
  "skip if cash is low and all symbols are held" shortcut, and the separate
  affordability filter are removed. One rule replaces them: when cash is short,
  reduce the **lowest-weight** buys first, share by share.
- **SCOPE-4** Share quantities are always rounded **down** to whole shares. A
  target smaller than one share is not bought.
- **SCOPE-5** `cash_reserve_percent` (per account) and
  `minimum_cash_reserve_usd` ($100) are replaced by one global setting,
  `trading.minimum_cash_reserve_percent` (default `0.25`).
- **SCOPE-6** PDT protection is removed completely.
- **SCOPE-7** Replacement sets move into code; `replacement-sets.yaml` is
  deleted. The replacement algorithm is fixed.
- **SCOPE-8** Target weights must total within 1%; they are then scaled to
  exactly 100%, or the run fails. An empty list means "sell everything".
- **SCOPE-9** A live run triggered while the market is closed places no orders
  and is queued for the next market open. A live run that fails is queued for
  the next market open. A failed market-open run is not retried.
- **SCOPE-10** The market-open job moves from 09:30 to **09:35 ET**.
- **SCOPE-11** At the start of every live run the app cancels this account's
  own working orders. If the account has foreign working orders, the run stops
  and the user is told.
- **SCOPE-12** `config.yaml` and `accounts.yaml` are validated strictly at
  startup; unknown or removed keys stop the service, naming each key.
- **SCOPE-13** One notification per account per run, with warnings folded in.
- **SCOPE-14** 30 days of per-run investigation records in `data/runs/`.
- **SCOPE-15** Missing account data (cash, NetLiquidation, positions feed)
  fails the run; it is never treated as zero.
