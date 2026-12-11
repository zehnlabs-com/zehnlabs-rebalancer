"""Scheduled IBKR Gateway check before each open and close.

A rebalance round can only start if the Gateway is reachable and authenticated.
The parent process therefore checks the cached probe result once before the
regular open and once before the regular close, so a dead, logged-out, or
session-taken-over Gateway is reported while there is still time to fix it
instead of at the next signal.

The check never opens a connection: ``GatewayMonitor`` owns the one API
connection and refreshes it every interval. A failed sample is re-checked once
more before the operator is notified, and a stale cache counts as unverified.
The check never blocks, cancels, or delays trading work.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Optional, Protocol

from app_config import AppConfig

from ..market_clock import MarketClock, MarketSession
from ..readiness import GatewayStatus
from .notification_service import Message, MessageSender
from .scheduler_service import CheckJob

# Extra wait over one probe interval, so the confirmation sample is a new one.
_CONFIRMATION_MARGIN_SECONDS = 10.0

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

    ``AccountManager`` implements it by delegating to the Gateway monitor.
    """

    def has_enabled_accounts(self) -> bool: ...

    def gateway_status(self) -> GatewayStatus: ...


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
        confirmation_delay_seconds: Optional[float] = None,
        max_age_seconds: Optional[float] = None,
    ):
        self.config = config
        self.clock = clock
        self.probe = probe
        self.sender = sender
        self.log = logger or logging.getLogger(__name__)
        interval = config.scheduler.gateway_probe_interval_seconds
        self.confirmation_delay_seconds = (
            interval + _CONFIRMATION_MARGIN_SECONDS
            if confirmation_delay_seconds is None
            else confirmation_delay_seconds
        )
        # Three missed samples mean the cached result is no longer evidence.
        self.max_age_seconds = (
            3 * interval if max_age_seconds is None else max_age_seconds
        )
        # The session each check already covered in this process, so a catch-up
        # is never scheduled twice for the same window. A restart checks again.
        self._checked_on: dict[GatewayCheckKind, date] = {}
        # The confirmation instant for a failed first sample, fixed when the
        # check defers so repeated re-placements cannot push it back.
        self._pending: dict[GatewayCheckKind, datetime] = {}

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
            pending_at = self._pending.get(kind)
            if pending_at is not None:
                if start <= pending_at < end:
                    return pending_at
                # A pending confirmation from another session (a suspend across
                # days, a clock jump) must never be replayed in a loop.
                self._pending.pop(kind, None)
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
            self._pending.pop(kind, None)
            self.log.warning("gateway check skipped (%s): outside its window", kind)
            return
        if not self.probe.has_enabled_accounts():
            # Recorded even when skipped, so this window is never offered twice.
            self._checked_on[kind] = session.day
            self._pending.pop(kind, None)
            self.log.debug("gateway check skipped (%s): no enabled accounts", kind)
            return
        pending_at = self._pending.get(kind)
        if pending_at is not None and now < pending_at:
            # A premature run (a manual call or a re-placement race); the
            # confirmation sample is not due yet.
            return
        status = self.probe.gateway_status()
        if self._verified(status, now):
            self._checked_on[kind] = session.day
            self._pending.pop(kind, None)
            self.log.info("gateway check passed (%s)", kind)
            return
        if pending_at is None:
            confirmation = now + timedelta(seconds=self.confirmation_delay_seconds)
            if confirmation < end:
                # One more sample, so a single blip or a stale cache is never
                # paged. The scheduler re-places this check at that instant.
                self._pending[kind] = confirmation
                self.log.info("gateway check awaiting confirmation (%s)", kind)
                return
        self._checked_on[kind] = session.day
        self._pending.pop(kind, None)
        self.log.error("gateway check failed (%s)", kind)
        await self.sender.send_message(
            Message(title=_TITLE, body=_BODY, tags=["warning"])
        )

    def _verified(self, status: GatewayStatus, now: datetime) -> bool:
        return status.ready_within(now=now, max_age_seconds=self.max_age_seconds)


def _boundary(session: MarketSession, kind: GatewayCheckKind) -> datetime:
    """The session instant that `kind` is measured back from."""

    if kind is GatewayCheckKind.BEFORE_OPEN:
        return session.open
    return session.close
