"""One periodic IBKR Gateway probe whose cached result every reader shares.

The dashboard, the ``Add accounts`` flow, and the pre-open/pre-close check all
read this cache instead of opening their own connection, so the reserved
discovery client ID always has exactly one owner and never collides with itself.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from app_config import AppConfig
from ibkr_connector import (
    AccountDiscoveryError,
    AccountDiscoveryResult,
    discover_managed_accounts,
)

from ..readiness import GatewayStatus, ReadinessState
from ..settings import RuntimeSettings
from .scheduler_service import CheckJob

# Margin over the configured connect timeout so a half-open socket cannot keep a
# probe (and the shutdown that waits for it) hanging.
_PROBE_TIMEOUT_MARGIN_SECONDS = 5.0

_READY_MESSAGE = "IBKR Gateway connectivity and authentication are verified."
_UNREACHABLE_MESSAGE = "IBKR Gateway is unreachable or unauthenticated."
_UNEXPECTED_MESSAGE = "Gateway readiness could not be determined."
_MISSING_HOST_MESSAGE = "IB_HOST is missing."
_UNVERIFIED_MESSAGE = "Gateway connectivity and authentication have not been verified."

Discover = Callable[..., Awaitable[AccountDiscoveryResult]]


class GatewayMonitor:
    """Probes the Gateway on an interval and keeps the last result in memory."""

    def __init__(
        self,
        *,
        config: AppConfig,
        settings: RuntimeSettings,
        discover: Discover = discover_managed_accounts,
        now: Optional[Callable[[], datetime]] = None,
        logger: Optional[logging.Logger] = None,
    ):
        self.config = config
        self.settings = settings
        self.interval_seconds = config.scheduler.gateway_probe_interval_seconds
        # Three missed samples mean the cache is no longer evidence.
        self.max_age_seconds = 3 * self.interval_seconds
        self.probe_timeout_seconds = (
            config.ibkr.connection_timeout_seconds + _PROBE_TIMEOUT_MARGIN_SECONDS
        )
        self._discover = discover
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.log = logger or logging.getLogger(__name__)
        self._status = self._initial_status()
        self._probe_in_flight = False

    def _initial_status(self) -> GatewayStatus:
        if not self.settings.ib_host.strip():
            return GatewayStatus(state=ReadinessState.MISSING, message=_MISSING_HOST_MESSAGE)
        return GatewayStatus(state=ReadinessState.UNVERIFIED, message=_UNVERIFIED_MESSAGE)

    # ------------------------------------------------------------------ #
    def jobs(self) -> tuple[CheckJob, ...]:
        """The one scheduler job that keeps the cache fresh."""

        return (
            CheckJob(
                job_id="gateway_probe",
                next_run_at=self.next_run_at,
                run=self.poll,
            ),
        )

    def next_run_at(self) -> Optional[datetime]:
        """Probe immediately at startup, then once per interval.

        A placement made while a probe is still running waits for the next
        interval, so the reserved client ID can never be held twice.
        """

        if not self.settings.ib_host.strip():
            return None
        if self._probe_in_flight or self._status.checked_at is not None:
            return self._now() + timedelta(seconds=self.interval_seconds)
        return self._now()

    def status(self) -> GatewayStatus:
        return self._status

    # ------------------------------------------------------------------ #
    async def poll(self) -> None:
        """Run one probe and replace the cache. Never raises.

        The scheduler already runs one instance at a time; this guard keeps the
        single-owner invariant local so no future caller can open a second
        connection with the reserved client ID.
        """

        if self._probe_in_flight:
            self.log.debug("gateway probe already in flight; skipping")
            return
        self._probe_in_flight = True
        try:
            previous = self._status
            state, message, accounts, detail = await self._probe(previous.accounts)
            status = GatewayStatus(
                state=state,
                message=message,
                accounts=accounts,
                checked_at=self._now(),
            )
            self._status = status
            self._log_transition(previous, status, detail)
        finally:
            self._probe_in_flight = False

    async def _probe(
        self, previous_accounts: tuple[str, ...]
    ) -> tuple[ReadinessState, str, tuple[str, ...], str]:
        """Return the new state, its safe message, accounts, and a safe detail."""

        if not self.settings.ib_host.strip():
            return (
                ReadinessState.MISSING,
                _MISSING_HOST_MESSAGE,
                previous_accounts,
                "",
            )
        try:
            result = await asyncio.wait_for(
                self._discover(
                    host=self.settings.ib_host,
                    port=self._port(),
                    timeout_seconds=self.config.ibkr.connection_timeout_seconds,
                ),
                timeout=self.probe_timeout_seconds,
            )
        except (AccountDiscoveryError, asyncio.TimeoutError):
            return (
                ReadinessState.UNAVAILABLE,
                _UNREACHABLE_MESSAGE,
                previous_accounts,
                "",
            )
        except Exception as exc:  # noqa: BLE001 - any failure means "not verified"
            return (
                ReadinessState.UNAVAILABLE,
                _UNEXPECTED_MESSAGE,
                previous_accounts,
                type(exc).__name__,
            )
        return ReadinessState.READY, _READY_MESSAGE, result.accounts, ""

    def _port(self) -> int:
        return self.settings.ib_port or (
            self.config.ibkr.ports.live_internal
            if self.settings.trading_mode == "live"
            else self.config.ibkr.ports.paper_internal
        )

    def _log_transition(
        self, previous: GatewayStatus, status: GatewayStatus, detail: str
    ) -> None:
        """Log the state change only; repeated samples stay at DEBUG."""

        if status.state is ReadinessState.READY:
            if previous.state is not ReadinessState.READY:
                self.log.info("gateway probe ready")
            else:
                self.log.debug("gateway probe ready")
            return
        if previous.state is not status.state or previous.checked_at is None:
            self.log.warning(
                "gateway probe not verified: %s%s",
                status.state.value,
                f" ({detail})" if detail else "",
            )
        else:
            self.log.debug("gateway probe not verified: %s", status.state.value)
