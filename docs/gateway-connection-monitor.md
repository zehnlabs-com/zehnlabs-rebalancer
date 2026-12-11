# Gateway connection monitor

Status: approved for implementation (2026-12-10).
Scope: the IBKR Gateway readiness signal, the Overview readiness card, and the
twice-daily Gateway check. Trading behavior is unchanged.

This document is authoritative for this change. Where it conflicts with
`docs/railway-dashboard-implementation-spec.md`, this document wins for the
Gateway readiness behavior, and the spec must be updated in the same change as
described in §9.

## 1. Problem

The parent process probes the IBKR Gateway in exactly three situations today:

1. once after each dashboard login (`web/routes.py`, post-login background task),
2. 60 minutes before each regular session open and close
   (`services/gateway_check_service.py`), and
3. never otherwise.

Consequences:

- The Overview badge reflects a probe that may be hours old, and it renders
  `Unknown` when the Gateway is unreachable, which tells the operator nothing.
- Account discovery (`Add accounts`) is tied to the login probe, so the list of
  managed accounts can only be refreshed by logging out and back in.
- The twice-daily check is the only time a dead Gateway is reported, and it
  re-probes rather than reusing a fresh observation.

## 2. Approved decisions

These were decided by Faisal and are not open:

- **D1.** One background loop probes the Gateway every 60 seconds, around the
  clock, while the container is up. Not a market-hours window.
- **D2.** The dashboard does not probe the Gateway on login. The Overview renders
  the latest cached result on page load.
- **D3.** A page timer refreshes the readiness fragment every 60 seconds.
- **D4.** The IBKR Gateway card displays exactly two states: `Ready` when the
  connection is positively verified, otherwise `Disconnected`. It never displays
  `Unknown`, `Unverified`, or `Checking` for the Gateway.
- **D5.** The twice-daily check reads the cached result instead of probing.
- **D6.** Logs record state transitions only, never every attempt.
- **D7.** The loop's successful probe also supplies the managed-Account list used
  by the `Add accounts` flow.

## 3. Non-goals

- No new container, process, thread, lock, lease, or leader election. The loop is
  an `AsyncIOScheduler` job in the existing parent process (the `CheckJob`
  mechanism already used for the twice-daily check).
- No change to trading, retries, scheduling, order placement, or notifications
  other than the alert source described in §7.
- No persistence of the cached result to SQLite. The cache is in-memory; after a
  restart the card is `Disconnected` until the first probe completes (fail
  closed).
- No change to the Zehnlabs, Strategy-signals, or Notifications cards. They keep
  their current states, including `Unverified`/`Unknown` where applicable.
- No alert on a state change. The operator is notified only at the two session
  windows.

## 4. Architecture

**One prober.** `GatewayMonitor` (new, `rebalancer/app/services/gateway_monitor.py`)
is the only code that opens an IBKR API connection for readiness. It calls the
existing `discover_managed_accounts()` probe (read-only, reserved client ID
`2147483647`) and stores the result.

**Readers.** The Overview, the `/readiness` fragment, the `Add accounts` flow, and
the twice-daily check all read `GatewayMonitor.status()`. None of them probe.

**Scheduling.** `GatewayMonitor.jobs()` returns one `CheckJob` with
`job_id="gateway_probe"`. `next_run_at()` returns the current time when no attempt
has completed yet (so the first probe runs at startup) and `now + interval`
afterwards. The scheduler re-places the job after each run, and the monitor
refuses a second concurrent `poll()`, so there is a single in-flight probe
without a lock.

**Shared vocabulary.** `ReadinessState`, `ExternalReadiness`, `ReadinessError`,
`GatewayStatus`, and `GatewayStatusSource` move to
`rebalancer/app/readiness.py`. `account_manager` re-exports the three existing
names so current imports keep working. This avoids an import cycle between the
monitor and the account manager.

## 5. Data model

```python
class GatewayStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ReadinessState          # READY, UNAVAILABLE, MISSING, or UNVERIFIED
    message: str                   # safe for dashboard rendering
    accounts: tuple[str, ...] = () # last successful managed-Account list
    checked_at: Optional[datetime] # UTC; set when an attempt completes

    def ready_within(self, *, now: datetime, max_age_seconds: float) -> bool:
        """Ready only when the last attempt succeeded and is fresh."""
```

Initial status: `UNVERIFIED` with no `checked_at` when `IB_HOST` is set, `MISSING`
when it is not.

Configuration (`packages/app-config/.../models.py`, `SchedulerConfig`):

```python
gateway_probe_interval_seconds: int = Field(default=60, ge=30, le=600)
```

Derived, not configured: the probe timeout is
`ibkr.connection_timeout_seconds + 5`; the freshness window is
`3 * gateway_probe_interval_seconds` (180 s by default).

## 6. Algorithms

### 6.1 One probe (MON-1 … MON-4)

```
poll():
  if IB_HOST is blank:
      status = MISSING("IB_HOST is missing."), keep previous accounts,
               checked_at = now
      return
  try:
      result = await wait_for(discover(host, port, connection_timeout),
                              connection_timeout + 5)
  except AccountDiscoveryError:
      status = UNAVAILABLE("IBKR Gateway is unreachable or unauthenticated.")
  except asyncio.TimeoutError:
      status = UNAVAILABLE("IBKR Gateway is unreachable or unauthenticated.")
  except Exception as exc:
      status = UNAVAILABLE("Gateway readiness could not be determined.")
      log warning with type(exc).__name__ only
  else:
      status = READY("IBKR Gateway connectivity and authentication are verified.")
      accounts = result.accounts
  checked_at = now
  log the transition only (INFO for READY, WARNING for a failure); otherwise DEBUG
```

- A failed probe **keeps the last successful `accounts` tuple** so the Add flow
  does not flap while the Gateway is down.
- A successful probe replaces `accounts` even with an empty tuple.
- `poll()` never raises; the scheduler wrapper also catches.
- `next_run_at()` returns `None` when `IB_HOST` is blank (nothing to probe).

### 6.2 Overview display (DASH-1 … DASH-3)

`application.status()` maps the Gateway result:

| Cached status | Badge | Message |
|---|---|---|
| `READY` and fresh | `Ready` | "IBKR Gateway connectivity and authentication are verified." |
| `READY` but stale | `Disconnected` | "Gateway status is stale. The connection cannot be verified." |
| `UNAVAILABLE` | `Disconnected` | the stored safe message |
| `MISSING` | `Disconnected` | "IB_HOST is missing." |
| `UNVERIFIED` (no attempt yet) | `Disconnected` | "Gateway connectivity and authentication have not been verified." |

`ReadinessDisplayState` gains `DISCONNECTED = "disconnected"`; `components.html`
gives it the `danger` tone. `checking` is now true only while the Zehnlabs
catalog read runs.

### 6.3 Login and page polling (D2, D3)

- `POST /login` no longer starts a Gateway probe. It starts only the Zehnlabs
  catalog read (`begin_zehnlabs_refresh` / `refresh_zehnlabs_readiness`), which
  keeps the `Add accounts` strategy choices current.
- `readiness.html` carries `data-poll-interval="60000"`.
- `fragment_poll.js` keeps polling every 1 s while `data-checking="true"`, and
  polls every `data-poll-interval` ms otherwise. Fragments without
  `data-poll-interval` (the Accounts Add fragment) keep the old behavior and stop
  when checking finishes.
- `status.html` copy becomes "Gateway connectivity is checked every minute.
  Zehnlabs access is checked after sign-in."

### 6.4 Account discovery (D7, DISC-1 … DISC-3)

- `AccountManager` receives a `GatewayStatusSource` and exposes
  `gateway_status()`.
- `discovery_result()` is computed, not stored: it returns a `DiscoveryResult`
  when the monitor has at least one known account **and** the Strategy catalog has
  been fetched; otherwise `None`.
- `save()` validates against `gateway_status().accounts`.
- `account_add_availability()` messages:
  - Zehnlabs check running → "Checking for accounts to add." (`checking=True`)
  - no Gateway attempt yet → "Waiting for IBKR Gateway account discovery."
  - attempted, no accounts → "Account discovery is unavailable. The service will
    retry automatically."
  - accounts available → "Accounts discovered through the Gateway are available
    to add."
  - no strategies → "No Strategies are available to assign."
- `begin_readiness_refresh` / `refresh_readiness` / `check_gateway_connectivity`
  are removed from `AccountManager`.

### 6.5 Twice-daily check (D5, ALERT-1 … ALERT-4)

Window derivation, dedupe per session, disabled flag, "no enabled accounts"
guard, and the notification text are unchanged. Only the source of truth changes:

```
run(kind):
  window guard (unchanged)
  if not has_enabled_accounts(): record checked_on; return
  status = gateway_status()
  if ready_within(status, now, max_age):
      record checked_on; log info "gateway check passed (kind)"; return
  if no confirmation is pending for this session
     and now + confirmation_delay < window end:
      mark confirmation pending; log info "awaiting confirmation"
      return                       # the scheduler re-places this check at
                                   # now + confirmation_delay
  record checked_on; log error "gateway check failed (kind)"
  send_message(title, body, tags=["warning"])   # text unchanged
```

- A single failed sample never pages: the confirmation run reads a new sample.
  This replaces the old "retry 20 s later" and also catches a dead loop.
- The check never sleeps, so scheduler shutdown stays immediate. The scheduler
  already re-places every check after each run; `next_run` returns the
  confirmation time while a confirmation is pending.
- If the confirmation would fall outside the window (a catch-up run in the last
  seconds of the window), the check notifies on the first sample rather than
  waiting past the boundary.
- A stale-but-ready cache counts as not verified, because an unmaintained cache
  is not evidence.
- `attempt_timeout_seconds` and `retry_delay_seconds` are replaced by
  `confirmation_delay_seconds` and `max_age_seconds` (injectable for tests).

## 7. Failure semantics

| Condition | Card | Twice-daily alert |
|---|---|---|
| Probe succeeds | Ready | none |
| Gateway down / unauthenticated | Disconnected | after two failed samples |
| Probe times out | Disconnected | after two failed samples |
| IB_HOST missing | Disconnected | yes, when enabled accounts exist |
| Monitor never ran (startup) | Disconnected | yes (stale) |
| Monitor died / stopped polling | Disconnected once stale | yes (stale) |
| No enabled accounts | Ready or Disconnected, truthful | none |
| Probe raises unexpectedly | Disconnected, generic message | after two failed samples |

The probe connection is read-only and never gates, delays, or cancels trading.

## 8. Files

New:

- `rebalancer/app/readiness.py`
- `rebalancer/app/services/gateway_monitor.py`
- `tests/test_gateway_monitor.py`
- `docs/gateway-connection-monitor.md` (this document)

Changed:

- `packages/app-config/src/app_config/models.py` — interval field.
- `rebalancer/app/services/account_manager.py` — remove Gateway probe and login
  discovery state; computed discovery; new add messages.
- `rebalancer/app/services/gateway_check_service.py` — cache-based check.
- `rebalancer/app/services/scheduler_service.py` — none expected; confirm.
- `rebalancer/app/main.py` — build the monitor, pass its job and the status
  source.
- `rebalancer/app/application.py` — display mapping, renamed refresh methods.
- `rebalancer/app/web/routes.py` — login starts only the Zehnlabs read.
- `rebalancer/app/web/templates/readiness.html`, `status.html`,
  `components.html` — interval attribute, copy, `disconnected` tone.
- `rebalancer/app/web/static/fragment_poll.js` — idle interval.
- `docs/railway-dashboard-implementation-spec.md` — §9.1/§9.2/§10 and the
  acceptance bullets listed in §10 below.
- `README.md` — the login/readiness paragraph.
- `CHANGELOG.md` — one entry.
- Tests: `test_gateway_check.py`, `test_account_manager.py`, `test_web.py`,
  `test_web_acceptance.py`, `test_config.py`.

## 9. Documentation changes (required)

`docs/railway-dashboard-implementation-spec.md` currently states, and must be
rewritten to state the new behavior:

1. The routes table row for `/readiness` ("used while login-triggered checks are
   running" → "used by the Overview timer").
2. The `POST /login` paragraph: remove Gateway discovery and the `Checking`
   badge; keep only the Zehnlabs catalog read.
3. The §9.2 paragraph: discovery is continuous, not login-scoped; `Add` reflects
   the latest Gateway result; the retry is automatic.
4. The acceptance bullets for successful login and for Add.
5. The badge vocabulary sentence: the Gateway badge exposes `Ready` and
   `Disconnected` only.

## 10. Tests and acceptance

New `tests/test_gateway_monitor.py`:

- first `next_run_at` is immediate; later ones are `now + interval`; `None` when
  `IB_HOST` is blank.
- success stores `READY`, accounts, `checked_at`; failure stores `UNAVAILABLE`,
  keeps the previous accounts, and advances `checked_at`.
- unexpected exception → generic message, no secret in the message or logs.
- timeout → `UNAVAILABLE`.
- transition-only logging: one INFO on first success, one WARNING on transition,
  nothing at INFO/DEBUG on repeats.
- `ready_within` honours the age boundary.

`tests/test_gateway_check.py`:

- ready-and-fresh cache → silent, no confirmation wait.
- first sample not ready, second ready → silent (one confirmation wait).
- two failed samples → exactly one notification with the unchanged body/title.
- stale ready cache → notification.
- no enabled accounts → no wait, no notification.
- disabled → no wait, no notification.
- window, dedupe, scheduling, and logging tests unchanged.

`tests/test_account_manager.py`:

- Zehnlabs-only refresh and `Checking` state.
- computed discovery from monitor accounts + catalog; `None` until both exist.
- `save()` rejects an account absent from the monitor's list.
- add-availability messages for each case.
- no Gateway probe call from any AccountManager method.

`tests/test_web.py` / `tests/test_web_acceptance.py`:

- login performs no Gateway probe (`discovery_calls == 0`) and one catalog read.
- Overview renders `Ready` for a fresh ready status and `Disconnected` for
  unavailable, stale, missing, and never-checked statuses.
- the readiness fragment carries `data-poll-interval="60000"` and `checking` is
  true only for Zehnlabs.
- Accounts Add reflects the monitor's account list and the new messages.

`tests/test_config.py`: the interval default and bounds.

Acceptance: `./tools/validate.sh` passes (full suite, Compose config, production
image smoke test). No live Gateway is contacted by the suite.

## 11. Out of scope / follow-ups

- Paper soak (24 h) to confirm Gateway log and `ib_settings` volume growth are
  flat at 1,440 probes/day and that the nightly 10:00 PM restart leaves no stale
  client ID. This is an operational check, not a code change.
- `discovery.py`'s docstring claims the probe performs no position fetch; the
  pinned `ib_async` always requests positions during `connectAsync`. Correct the
  docstring in this change (comment-only).
