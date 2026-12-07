# Upgrade to SQLite and the dashboard

This is a breaking state-interface migration.

1. Ensure no Run or broker order is active. Stop the old stack.
2. Back up `.env`, the legacy `accounts.yaml`, `config.yaml`, `data/`, and `ib_settings`.
3. Compare the legacy `config.yaml` with the shipped v3 defaults. The new release does not import it and uses exact immutable code defaults. Record explicit acceptance of every lost customization before activation.
4. Start the new stack with a fresh `rebalancer_state` volume and set a strong `DASHBOARD_ADMIN_PASSWORD`.
5. Log in and confirm Overview briefly shows `Checking` before automatically updating Gateway and Zehnlabs readiness; an external outage must become `Unknown` with a safe explanation without rejecting login. Confirm Overview `Add accounts` only navigates to Accounts and Accounts Add enables only when that login found an unsaved Account and usable Strategy choices. Then use the one-time Account YAML import. Import validates both modes and saves nothing unless every selected Strategy and Replacement Set is valid.
6. Log out and back in to refresh Account discovery, then Preview every enabled Account with separately supplied paper credentials.
7. Review old pending schedules and recreate only intended work in the dashboard.
8. Do not replay a legacy manual-request file: whether it executed is ambiguous.
9. Keep legacy JSONL Run files unchanged in the pre-upgrade backup for their remaining retention period; they are not imported.
10. Complete the paper acceptance and restore drill before live activation. Include a transition between Strategies that requires whole-share sells and buys. In Run results, follow the Account link for a configured paper Account and verify per-symbol broker evidence in **Sells** and **Buys**. Compare execution quantities and the cash reserve against the stored Run details.

Retained SQLite Run JSON from an earlier dashboard release remains readable when it lacks execution-stage or final-order-evidence fields; the dashboard labels that evidence unknown rather than reconstructing it. Changes to `USER_NOTIFICATIONS_ENABLED` or `USER_NOTIFICATIONS_CHANNEL` take effect only after the deployment is recreated or redeployed. Overview reports configuration state but does not verify delivery or reveal the channel.

Never let the stopped old deployment and new deployment trade the same Account simultaneously. Rollback means stopping the new stack, confirming no broker work is active, restoring the complete old deployment and volumes, and re-verifying in paper mode.

For upgrades of an existing Railway installation, follow the source deployment and volume backup
procedure in the [Railway guide](railway.md#upgrades-and-recovery).
