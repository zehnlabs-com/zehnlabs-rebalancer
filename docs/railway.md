# Deploy the Rebalancer on Railway

The [Zehnlabs Rebalancer - IBKR template](https://railway.com/deploy/33JkWU) uses Railway
Hobby or higher. Railway builds the application from GitHub `main` and pulls the existing pinned
stock Gateway image. The template is shared by direct link.

## Deploy and open the dashboard

1. Open the [Zehnlabs deployment form](https://railway.com/new/template/33JkWU). If Railway
   takes you to its dashboard or generic **New Project** menu after sign-in, reopen the form.
   Choose **New Project** on the form if prompted. Configure both services and supply the required
   credentials directly in Railway. For the initial deployment, use separate IBKR paper credentials.
2. Enter a trading mode and choose whether to enable notifications in the required fields.
   Save each service's configuration, then click **Deploy**.
3. Open the `rebalancer` HTTPS domain. Sign in as `admin` with `DASHBOARD_ADMIN_PASSWORD` from
   the service's **Variables** tab. Use the eye button to reveal the value or the copy button to
   copy it. The same controls are available for `VNC_PASSWORD` in `ibkr-gateway`.
4. Wait for Gateway and Zehnlabs readiness, then add and Preview a paper Account. Follow the
   [paper acceptance procedure](paper-acceptance.md#remaining-railway-acceptance).

If the form shows a resource provision limit, check that the destination workspace is on Hobby or
higher. The template needs capacity for two services and their persistent volumes.

| Form field | Service | Value |
|---|---|---|
| `IB_USERNAME` | `ibkr-gateway` | IBKR username |
| `IB_PASSWORD` | `ibkr-gateway` | IBKR password |
| `TRADING_MODE` | `ibkr-gateway` | Enter `paper` for the first deployment. Use `live` after paper acceptance. |
| `ZEHNLABS_API_KEY` | `rebalancer` | Your Zehnlabs API key |
| `USER_NOTIFICATIONS_ENABLED` | `rebalancer` | Enter `false` to keep notifications off or `true` to opt in. |
| `USER_NOTIFICATIONS_CHANNEL` | `rebalancer` | A unique channel name when notifications are enabled. Otherwise leave blank. |

Railway stages variable edits. Click **Deploy** after editing, and deploy both affected services
when you change `ibkr-gateway`'s `TRADING_MODE`. The Overview page reports whether notification
settings are configured. It does not verify delivery.

## Gateway VNC access

Gateway has neither a public API endpoint nor a public VNC endpoint. For a login prompt that
needs the Gateway UI, use Railway SSH local port forwarding to port `5900` inside the running
`ibkr-gateway` instance. Use its deployment instance ID as the SSH username and register an SSH
key with Railway first.

```bash
ssh -N -L 5900:127.0.0.1:5900 <gateway-deployment-instance-id>@ssh.railway.com
```

With the tunnel open, point the VNC client at `127.0.0.1:5900` and use the generated
`VNC_PASSWORD`. [Railway SSH and port forwarding](https://docs.railway.com/cli/ssh)

## Template settings

Both services use one replica and Railway's `On Failure` restart policy with up to 10 retries.
The template uses this policy so the same configuration can run on the Trial workspace used
for the smoke test. [Railway restart policies](https://docs.railway.com/deployments/restart-policy)

### `rebalancer`

The GitHub source is `zehnlabs-com/zehnlabs-rebalancer` on `main`. Keep the build context at the
repository root so the Dockerfile can copy the local packages. Mount a persistent volume at
`/app/state`, generate one HTTPS domain targeting `18778`, and use `/healthz` for health checks.
The container uses its Dockerfile's default entrypoint and command.

```dotenv
RAILWAY_DOCKERFILE_PATH=/rebalancer/Dockerfile
PORT=18778
DASHBOARD_PORT=18778
DASHBOARD_ADMIN_PASSWORD=${{secret(32)}}
TRADING_MODE=${{ibkr-gateway.TRADING_MODE}}
ZEHNLABS_API_KEY=
USER_NOTIFICATIONS_ENABLED=
USER_NOTIFICATIONS_CHANNEL=
IB_HOST=${{ibkr-gateway.RAILWAY_PRIVATE_DOMAIN}}
RAILWAY_RUN_UID=0
RAILWAY_DEPLOYMENT_OVERLAP_SECONDS=0
RAILWAY_DEPLOYMENT_DRAINING_SECONDS=900
```

The entrypoint repairs the state volume and starts Python as `appuser`. On shutdown Railway sends
`SIGTERM`, waits up to 15 minutes, and then force-stops a process that has yet to exit. On the next
startup the application marks unfinished Runs and Work Items as interrupted without replay.

### `ibkr-gateway`

The image source is
`gnzsnz/ib-gateway:10.51.1e@sha256:85975f493bcacc8341cb42e6946c460868d165e5f64d9924b1958c8f03e7bee4`.
Mount a persistent volume at `/home/ibgateway/tws_settings`. Use private networking for the API
on port `4004` in paper mode and `4003` in live mode.

```dotenv
IB_USERNAME=
IB_PASSWORD=
TRADING_MODE=
VNC_PASSWORD=${{secret(8)}}
TWS_USERID=${{IB_USERNAME}}
TWS_PASSWORD=${{IB_PASSWORD}}
TWS_USERID_PAPER=${{IB_USERNAME}}
TWS_PASSWORD_PAPER=${{IB_PASSWORD}}
TWOFA_DEVICE=IB Key
TWS_SETTINGS_PATH=/home/ibgateway/tws_settings
READ_ONLY_API=no
BYPASS_WARNING=yes
AUTO_RESTART_TIME=10:00 PM
TWOFA_TIMEOUT_ACTION=restart
RELOGIN_AFTER_TWOFA_TIMEOUT=yes
VNC_SERVER_PASSWORD=${{VNC_PASSWORD}}
TIME_ZONE=America/New_York
TZ=America/New_York
JAVA_HEAP_SIZE=1024
RAILWAY_RUN_UID=0
```

The Gateway starts with the following custom command to initialize the mounted settings directory.
It immediately switches to UID and GID 1000 before executing the stock image command.

```bash
/bin/sh -ec 'chown -R 1000:1000 /home/ibgateway/tws_settings && export HOME=/home/ibgateway USER=ibgateway LOGNAME=ibgateway && exec setpriv --reuid=1000 --regid=1000 --init-groups /home/ibgateway/scripts/run.sh'
```

## Backups

Open the **Backups** tab for each service and enable daily and weekly backups for both volumes.
Take a manual backup of both volumes before every Rebalancer or Gateway upgrade. Complete a restore
drill in your paper installation and record the result. Railway restores within the same project
and environment. [Railway volume backups](https://docs.railway.com/volumes/backups)

## Upgrades and recovery

Review the intended GitHub revision before updating the application. In installations where
Railway enables GitHub autodeploy, disable it if you need to schedule upgrades around the market
and take backups first. [Railway GitHub deployment controls](https://docs.railway.com/deployments/github-autodeploys)

1. Confirm there is no active Run or working broker order and take both volume backups.
2. Review and deploy the upstream source change in Railway. Upgrade the Gateway separately, with
   a reviewed digest and a paper login test.
3. Verify dashboard health, login, Account discovery, and Run history. Run a paper Preview before
   resuming live operation.
4. If a rollback crosses a SQLite schema migration, restore the matching pre-upgrade state volume
   along with the previous deployment. Check paper mode after the restore.
