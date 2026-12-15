# Docker Compose operations

The Compose stack defines exactly `rebalancer` and `ibkr-gateway`, with named volumes `rebalancer_state` and `ib_settings`.

Docker Compose 5.3.0 or newer is required. Before the stock Gateway container
starts, its `pre_start` step gives the image's UID 1000 ownership of the mounted
`ib_settings` directory. This is required for a fresh named volume. The step
runs from the same pinned stock image; the long-running Gateway process remains
the image's unprivileged user.

```bash
docker compose up -d --build
docker compose logs -f rebalancer
docker compose logs -f ibkr-gateway
```

The dashboard listens on host loopback at `127.0.0.1:18778` by default. To change the port, set `DASHBOARD_PORT=19000` in `.env`, run `docker compose up -d rebalancer`, and open `http://127.0.0.1:19000`. Compose uses the same port inside the container.

Gateway live, paper, and VNC mappings are also loopback-only by default. Use an SSH tunnel, private VPN, or separately managed HTTPS proxy for remote access.

Account configuration and management use the dashboard. Do not add bind mounts for `accounts.yaml`, `config.yaml`, or `data/`.

The rebalancer image includes the whole-share solver. Rebuild that service when upgrading the planner and verify a paper Preview before submitting orders.

For an order-handling fix, verify a paper Rebalance that requires sells and buys. Use the Run details to check sell fills and buy acknowledgements, and the rebalancer logs to verify the sequence.

## Notification configuration

On Overview, select **Settings** in the Notifications card. Enable notifications,
choose a destination, and save.

- **Ntfy** accepts a public topic name on [ntfy.sh](https://ntfy.sh/) and sends
  text. Choose a hard-to-guess name and subscribe to the same topic on your
  phone or desktop.
- **Webhook** accepts a full HTTP or HTTPS URL. Choose **Text** for self-hosted ntfy
  and include the topic path, such as `https://ntfy.example.com/my-topic`.
  **Text** is the default and sends a UTF-8 plain-text body with `Title`,
  `Priority: default`, and comma-separated `Tags` headers. **JSON** sends an
  object with `title` and `message` strings and a `tags` array.

For a private topic on a paid ntfy.sh account, reserve the topic with private
access and create an access token. Choose **Webhook** with **Text** and enter
`https://:ACCESS_TOKEN@ntfy.sh/TOPIC`. Keep the colon before the token. Rebalancer
uses it for HTTPS Basic authentication. [Ntfy access token documentation](https://docs.ntfy.sh/publish/#access-tokens)

SQLite stores one notification configuration for all Accounts in that database.
Settings apply to the next notification. The authenticated form shows the saved
Ntfy topic and indicates whether a webhook URL is saved. Leaving a destination
blank keeps the value for the same provider. Overview reports configuration
status. Saving checks the settings locally without sending a notification.

## Backups

Stop `rebalancer` or use SQLite's online backup operation from a trusted maintenance environment; do not copy a live database file blindly. Back up `rebalancer_state` and `ib_settings` separately. Take both backups before application or Gateway upgrades and verify restores in paper mode.

## Multiple installations

Give each installation a unique `COMPOSE_PROJECT_NAME` and separate ports for `DASHBOARD_PORT`, `IB_LIVE_API_PORT`, `IB_PAPER_API_PORT`, and `VNC_PORT` in its `.env`. Each Compose project then receives separate named volumes and a separate network.
