# Zehnlabs Portfolio Rebalancer

The Rebalancer follows Zehnlabs Strategies in subscriber-owned Interactive Brokers Accounts. It runs as two containers:

- `rebalancer`: signal subscriber, scheduler, trade executor, FastAPI dashboard, and one parent-owned SQLite database;
- `ibkr-gateway`: the pinned stock Interactive Brokers Gateway image.

Zehnlabs does not receive brokerage credentials or operate subscriber deployments. IBKR credentials are passed only to the Gateway. The Zehnlabs API key is passed only to `rebalancer`.

> Live trading can lose money. Preview first, verify Account assignments and market data, and complete the paper acceptance plan before enabling live mode.

## Requirements

- Docker Engine with Docker Compose 5.3.0 or newer
- an IBKR Pro Account and the required market-data subscription
- a Zehnlabs API key
- a unique dashboard password of at least 16 characters

Railway requires Hobby or higher because this stack needs two persistent volumes. Railway Free is not supported.

A failed planning Run retains the Account and price inputs collected before the failure. Review its stored evidence and broker activity before retrying.

## VPS installation

1. Copy the example environment file and set `IB_USERNAME`, `IB_PASSWORD`, `ZEHNLABS_API_KEY`, `TRADING_MODE`, and a unique `DASHBOARD_ADMIN_PASSWORD`:

   ```bash
   cp .env.example .env
   ```

2. Start the stack:

   ```bash
   docker compose up -d --build
   docker compose logs -f rebalancer
   ```

   On a new `ib_settings` volume, Compose runs a one-time initialization step
   from the pinned stock Gateway image to give UID 1000 ownership of its
   settings directory. The long-running Gateway container still runs as the
   stock image's unprivileged user.

3. Open `http://localhost:18778` (or the port you set with `DASHBOARD_PORT` in `.env`), log in as `admin`, and add your broker Accounts. The supplied Compose file binds the dashboard, Gateway API ports, and VNC to host loopback. It does not expose them on a public interface.

For a remote VPS, reach the dashboard through an SSH tunnel, private VPN, or a separately configured HTTPS reverse proxy. Do not publish its plain HTTP port.

Successful login refreshes the available Strategies once. The managed IBKR Account list comes from the background Gateway monitor, and the Accounts Add action renders that cached result without another external request. Saving validates every assignment and stores the complete Account set in SQLite. Preview and rebalance actions are available after an Account is saved. No `accounts.yaml` or `config.yaml` edit is part of normal operation.

See [Docker operations](docs/docker.md) for backups, upgrades, and multi-instance port settings.

## Railway

[![Deploy to Railway](https://railway.com/button.svg)](https://railway.com/new/template/33JkWU)

The template builds `rebalancer` from this repository's `main` branch and deploys the pinned
stock `ibkr-gateway` image. It creates two persistent volumes, exposes the dashboard over HTTPS,
and keeps Gateway and VNC on the private network. Use Railway Hobby or higher.

1. Sign in to Railway if prompted. If Railway takes you to its dashboard or generic **New Project**
   menu after sign-in, click the button above again. On **Deploy Zehnlabs Rebalancer - IBKR**,
   choose **New Project** if prompted, then configure both services. Supply `IB_USERNAME`,
   `IB_PASSWORD`, and `ZEHNLABS_API_KEY`. Use separate IBKR paper credentials for your first deployment.
2. Enter `paper` for `TRADING_MODE` on your first deployment. Click **Save Config** for
   each service, then **Deploy**. Configure optional Run notifications from the
   dashboard after signing in.
3. After deployment, open each service's **Variables** tab to reveal or copy the generated
   passwords. Use `rebalancer` → `DASHBOARD_ADMIN_PASSWORD` to log into the dashboard as `admin`.
   Use `ibkr-gateway` → `VNC_PASSWORD` for [private VNC access](docs/railway.md#gateway-vnc-access).

After a Railway variable change, click **Deploy** to apply it. Change `TRADING_MODE` on
`ibkr-gateway` and deploy the changes for both services. `rebalancer` references that value.

The Railway smoke test verified service startup with synthetic inputs. Complete the
[Railway paper acceptance checks](docs/paper-acceptance.md#remaining-railway-acceptance) before
enabling live mode. The [Railway guide](docs/railway.md) records the template settings and upgrade
steps.

### Mandatory post-deploy checklist

Before relying on the installation:

1. In the `rebalancer` service **Backups** tab, enable daily and weekly schedules for the `/app/state` volume.
2. In the `ibkr-gateway` service **Backups** tab, enable daily and weekly schedules for its settings volume.
3. Take a manual backup of both volumes before every application or Gateway upgrade.
4. In the paper-only installation, restore both backups in the same Railway project and environment
   and record a successful restore drill. Railway backups cannot be restored into another project.

Railway provides backup tooling; templates do not guarantee that backup schedules are enabled.

## Dashboard operations

The dashboard is the management interface on both platforms. The service monitors the IBKR Gateway in the background; login refreshes the Strategy catalog, and the dashboard uses that state for Account assignment, Preview, immediate or next-open rebalance, pending-action cancellation, enablement changes, and 365-day Run history. History and actions belong to the Account: each Account card shows its latest Run and any queued action and opens a `Details` view, where an enabled Account exposes Preview, Rebalance, and Schedule, a Queue lists queued and running actions, and Activity and Runs tables sit side by side when width allows (stacking below the wide breakpoint) with up to ten of the newest retained records, spanning at most seven days back from the newest one, plus 50-per-page `View more` pages. Account import is offered only on an empty installation; Export remains available afterward, preserves the `accounts.yaml` document shape, and the panel states that import is unavailable because accounts already exist.

A Preview never places or cancels orders. Live confirmations name the Account, Strategy, Replacement Set, action, and execution time and require an explicit acknowledgement. Disabling, removing, or changing an Account cancels its pending previews and rebalances. It does not stop a Run already in progress or cancel broker orders already submitted by that Run.

Open **View results** from an Account's activity details to inspect a Run. The back link on Run results returns to that Account's view page. While `Run in progress` is displayed, select **Refresh** beneath the alert for the latest result. Select the Account number to open its Account page when the Account is configured in the current trading mode. **Sells** and **Buys** show planned orders and retained broker activity by symbol. **Details** contains supporting Run evidence.

The fixed username is `admin`. Rotating `DASHBOARD_ADMIN_PASSWORD` and restarting `rebalancer` invalidates every old dashboard session. A successful login starts a best-effort Zehnlabs Strategy-catalog read without delaying the redirect; an overlapping login shares the in-flight read. Login never contacts IBKR Gateway: the service probes it once a minute in the background and caches the result, including the managed Account list. Overview renders that result immediately and refreshes the Readiness cards every minute. The IBKR Gateway card shows `Ready` when the last probe succeeded and is recent, otherwise `Disconnected`; a cache that stops being refreshed also shows `Disconnected`. Accounts displays the reason in a right-aligned row above the Account list while Add is disabled. Add becomes available automatically when the latest probe found an unsaved Account and the catalog has usable Strategy choices. A Gateway outage keeps the last known Account list, so Add stays available.

## Durable state and restart behavior

`rebalancer_state:/app/state` contains `rebalancer.db`, which owns Accounts, Work submissions and Work Items, durable initial-onboarding receipts, Run history, sessions, and login throttles. `ib_settings` remains a separate Gateway volume. Replaying the same unchanged onboarding completion returns its original submission even after normal Work history expires.

The parent application process is the only SQLite owner. Process-pool workers receive immutable typed inputs and return typed results; they do not open SQLite. Work and Runs left `running` after a stop are marked `interrupted` on startup and are never replayed automatically. Pending work remains scheduled.

The dashboard stays available when Gateway, Zehnlabs, or Ably is unavailable and reports those conditions as readiness errors. The Notifications card on Overview shows the current status and links to Settings. `/healthz` checks only that the event loop and SQLite are responsive.

## Trading behavior

Each run fetches allocations, validates/scales targets, applies an optional built-in Replacement Set, cancels this application's earlier working orders, and refreshes account state before planning. Live execution submits market sells and waits for every required fill, then requests fresh cash and positions from IBKR before planning limit buys. That post-sell Account-state request is attempted once and retried up to five times, 30 seconds apart; if every attempt fails, the Run stops before buys. The sell wait has a rolling five-minute inactivity deadline: progress by any sell resets the timer, and there is no total-time cap while fills continue. The run finishes when IBKR acknowledges every intended buy; it does not wait for accepted buys to fill. IBKR is whole-share-only in this application.

A newly submitted sell can briefly show `PendingSubmit` while the rebalancer waits for its first broker status.

Safety behavior includes a fixed 0.25% cash reserve outside strategy capital, 0.5% buy-limit slippage, own-order cancellation, refusal to trade over foreign working orders, no invented prices, a 2% value cross-check, deterministic portfolio-wide optimization, and exactly one next-open retry for every failed or market-closed signal run. Dashboard, initial-setup, scheduled, and retry runs never retry automatically.

See [Rebalancing logic](docs/rebalancing-logic.md) and the ADRs under `docs/adr/`.

## Configuration

Trading defaults are immutable typed Python configuration. The former `config.yaml` is deliberately removed and its shipped values are the code defaults. They are not dashboard-editable.

Deployment settings remain environment-backed:

- `DASHBOARD_ADMIN_PASSWORD` (16+ characters, no known default; missing or unsafe values disable login and log an error);
- `DASHBOARD_PORT` (dashboard listener and Compose host port, default `18778`);
- `TRADING_MODE` (`paper` or `live`);
- `ZEHNLABS_API_KEY` and `ZEHNLABS_API_BASE_URL` for `rebalancer`;
- `IB_USERNAME` and `IB_PASSWORD` for `ibkr-gateway` only;
- optional logging, Gateway restart, and loopback port settings in `.env.example`.

Account-to-Strategy assignments and notification settings live in SQLite.

To receive Run notifications, open **Settings** on the Overview Notifications card.
Enable notifications and choose **Ntfy** for a public topic on `ntfy.sh` or
**Webhook** for a full URL, including a private ntfy topic. The settings page
includes setup instructions and payload examples. Saved settings apply to the next notification.
See [notification configuration](docs/docker.md#notification-configuration).

## Existing subscriber upgrade

This release intentionally does not import `config.yaml`, scheduled JSON, manual-request files, or JSONL Run history. Before activation, compare the old `config.yaml` with the former shipped defaults and explicitly accept that custom values will be replaced by code defaults. Review and recreate pending schedules in the dashboard. Never replay a legacy manual-request file because its execution state is ambiguous. Preserve old JSONL Runs in the pre-upgrade backup for their remaining retention period.

Follow [Dashboard upgrade](docs/upgrade-dashboard.md). Never operate old and new deployments against the same live Accounts at the same time.

If you already use the dashboard, follow the
[SQLite version 2 upgrade](docs/upgrade-dashboard.md#upgrade-an-existing-sqlite-installation-to-schema-version-2).

## Development and validation

Application source is under `rebalancer/`. Run the complete release validation with:

```bash
./tools/validate.sh
```

The command runs the complete Python suite with `PYTHONPATH=rebalancer`, validates Compose with synthetic values, and runs an isolated production-image smoke test. It never reads the repository's `accounts.yaml` or developer credentials.

Reload Compose changes with `./tools/reload.sh`.

## License

MIT. See [LICENSE](LICENSE).
