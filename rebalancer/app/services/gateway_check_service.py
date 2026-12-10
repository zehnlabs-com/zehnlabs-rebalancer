"""Scheduled IBKR Gateway connection check before each open and close.

A rebalance round can only start if the Gateway is reachable and authenticated.
The parent process therefore checks it once before the regular open and once
before the regular close, so a dead, logged-out, or session-taken-over Gateway
is reported while there is still time to fix it instead of at the next signal.

The check reuses the dashboard readiness probe: the same single read-only API
connection proves both connectivity and authentication. It never blocks,
cancels, or delays trading work.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Optional, Protocol

from app_config import AppConfig

from ..market_clock import MarketClock, MarketSession
from .notification_service import Message, MessageSender
from .scheduler_service import CheckJob

# One retry rides out a Gateway that is finishing a restart or login, and also
# absorbs the one collision this check can cause itself: the dashboard readiness
# badge probing with the same reserved client ID at the same moment (error 326).
_ATTEMPTS = 2
_RETRY_DELAY_SECONDS = 20.0
# Margin over the configured connect timeout so a half-open socket cannot keep
# the check (and the shutdown that waits for it) hanging.
_ATTEMPT_TIMEOUT_MARGIN_SECONDS = 5.0

_TITLE = "⚠️ Brokerage connection disrupted"
# Sent as-is to the operator's notification channel.
_BODY = (
    "Connection to your brokerage has been disrupted. Please log off from "
    "your brokerage account on all other devices and restart the IBKR gateway."
)


class GatewayCheckKind(StrEnum):
    """Which end of the regular session the check precedes."""

    BEFORE_OPEN = "before_open"
    BEFORE_CLOSE = "before_close"


class GatewayProbe(Protocol):
    """The parent-owned Gateway operations this check reuses.

    `AccountManager` implements it: the probe is the dashboard readiness path.
    """

    def has_enabled_accounts(self) -> bool: ...

    async def check_gateway_connectivity(self) -> tuple[str, ...]: ...


class GatewayCheckService:
    """Decides when to check the Gateway and reports a failure once per check."""

    def __init__(
        self,
        *,
        config: AppConfig,
        clock: MarketClock,
        probe: GatewayProbe,
        sender: MessageSender,
        logger: Optional[logging.Logger] = None,
        attempt_timeout_seconds: Optional[float] = None,
        retry_delay_seconds: Optional[float] = None,
    ):
        self.config = config
        self.clock = clock
        self.probe = probe
        self.sender = sender
        self.log = logger or logging.getLogger(__name__)
        self.attempt_timeout_seconds = (
            config.ibkr.connection_timeout_seconds + _ATTEMPT_TIMEOUT_MARGIN_SECONDS
            if attempt_timeout_seconds is None
            else attempt_timeout_seconds
        )
        self.retry_delay_seconds = (
            _RETRY_DELAY_SECONDS
            if retry_delay_seconds is None
            else retry_delay_seconds
        )
        # The session each check already covered in this process, so a catch-up
        # is never scheduled twice for the same window. A restart checks again.
        self._checked_on: dict[GatewayCheckKind, date] = {}

    # ------------------------------------------------------------------ #
    def jobs(self) -> tuple[CheckJob, CheckJob]:
        """The two scheduler jobs, one per check kind."""

        return (
            CheckJob(
                job_id="gateway_check_before_open",
                next_run_at=partial(self.next_run, GatewayCheckKind.BEFORE_OPEN),
                run=partial(self.run, GatewayCheckKind.BEFORE_OPEN),
            ),
            CheckJob(
                job_id="gateway_check_before_close",
                next_run_at=partial(self.next_run, GatewayCheckKind.BEFORE_CLOSE),
                run=partial(self.run, GatewayCheckKind.BEFORE_CLOSE),
            ),
        )

    def next_run(self, kind: GatewayCheckKind) -> Optional[datetime]:
        """When `kind` next runs, or None when the check is turned off.

        A check whose moment passed while the process was down still runs once,
        at startup, as long as its window is still open.
        """

        if not self.config.scheduler.gateway_check_enabled:
            return None
        now = self.clock.market_time()
        session = self.clock.session_on_or_after(now)
        while True:
            start, end = self._window(session, kind)
            if start > now:
                return start
            if now < end and self._checked_on.get(kind) != session.day:
                return now
            session = self.clock.next_session_after(session)

    def _window(
        self, session: MarketSession, kind: GatewayCheckKind
    ) -> tuple[datetime, datetime]:
        """The instants between which `kind` is due for `session`."""

        scheduler = self.config.scheduler
        minutes = (
            scheduler.gateway_check_minutes_before_open
            if kind is GatewayCheckKind.BEFORE_OPEN
            else scheduler.gateway_check_minutes_before_close
        )
        end = _boundary(session, kind)
        return end - timedelta(minutes=minutes), end

    # ------------------------------------------------------------------ #
    async def run(self, kind: GatewayCheckKind) -> None:
        """Run one check for `kind`. Never raises; a failure notifies."""

        try:
            await self._check(kind)
        except Exception as exc:  # noqa: BLE001 - a scheduled job must not die
            self.log.error(
                "gateway check failed unexpectedly (%s)", type(exc).__name__
            )

    async def _check(self, kind: GatewayCheckKind) -> None:
        if not self.config.scheduler.gateway_check_enabled:
            return
        now = self.clock.market_time()
        session = self.clock.session_on_or_after(now)
        start, end = self._window(session, kind)
        # A check that fires long after its window (a stalled loop, a paused
        # container, a suspended host) would page about a Gateway that may
        # legitimately be down, so it is dropped instead.
        if not start <= now < end:
            self.log.warning("gateway check skipped (%s): outside its window", kind)
            return
        # Recorded even when the check below is skipped, so this process never
        # offers the same window twice. A restart deliberately checks again.
        self._checked_on[kind] = session.day
        if not self.probe.has_enabled_accounts():
            self.log.debug("gateway check skipped (%s): no enabled accounts", kind)
            return
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                await asyncio.wait_for(
                    self.probe.check_gateway_connectivity(),
                    self.attempt_timeout_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - any failure means "not verified"
                self.log.warning(
                    "gateway check attempt %s/%s failed (%s)",
                    attempt,
                    _ATTEMPTS,
                    type(exc).__name__,
                )
                if attempt < _ATTEMPTS:
                    await asyncio.sleep(self.retry_delay_seconds)
                continue
            self.log.info("gateway check passed (%s)", kind)
            return
        self.log.error("gateway check failed (%s)", kind)
        await self.sender.send_message(
            Message(title=_TITLE, body=_BODY, tags=["warning"])
        )


def _boundary(session: MarketSession, kind: GatewayCheckKind) -> datetime:
    """The session instant that `kind` is measured back from."""

    if kind is GatewayCheckKind.BEFORE_OPEN:
        return session.open
    return session.close
