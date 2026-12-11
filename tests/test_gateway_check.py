"""Scheduled IBKR Gateway connection check (before each open and close)."""

from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app_config import AppConfig
from app.market_clock import MarketClock
from app.readiness import GatewayStatus, ReadinessState
from app.services.gateway_check_service import (
    GatewayCheckKind,
    GatewayCheckService,
)
from app.services.notification_service import Message
from app.services.scheduler_service import CheckJob, SchedulerService
from app.state.sqlite import SQLiteState

ET = ZoneInfo("America/New_York")
BODY = (
    "Connection to your brokerage has been disrupted. Please log off from "
    "your brokerage account on all other devices and restart the IBKR gateway."
)
READY_MESSAGE = "IBKR Gateway connectivity and authentication are verified."
DOWN_MESSAGE = "IBKR Gateway is unreachable or unauthenticated."
# A fixed sample instant inside every test's check window, so freshness does not
# depend on the wall clock the suite runs at.
CHECKED_AT = datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)
MAX_AGE_SECONDS = 24 * 60 * 60


def gateway_status(
    *,
    state: ReadinessState = ReadinessState.READY,
    message: str = READY_MESSAGE,
    checked_at: datetime | None = None,
    accounts: tuple[str, ...] = ("U100001",),
) -> GatewayStatus:
    return GatewayStatus(
        state=state,
        message=message,
        accounts=accounts,
        checked_at=checked_at or CHECKED_AT,
    )



def at(*parts: int) -> datetime:
    """An Eastern wall-clock instant, e.g. ``at(2026, 12, 10, 8, 30)``."""

    return datetime(*parts, tzinfo=ET)


class MutableClock:
    """An Eastern clock a test can advance between checks."""

    def __init__(self, moment: datetime):
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


def clock_at(moment: datetime) -> MarketClock:
    return MarketClock("09:35", now=MutableClock(moment))


class RecordingSender:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def send_message(self, message: Message) -> None:
        self.messages.append(message)


class ScriptedGateway:
    """A GatewayStatusSource returning queued results, one per read."""

    def __init__(self, *statuses: GatewayStatus, accounts: bool = True):
        self.statuses = list(statuses) or [gateway_status()]
        self.accounts = accounts
        self.max_age_seconds = 180.0
        self.reads = 0

    def has_enabled_accounts(self) -> bool:
        return self.accounts

    def gateway_status(self) -> GatewayStatus:
        index = min(self.reads, len(self.statuses) - 1)
        self.reads += 1
        return self.statuses[index]


class _NoWork:
    def recover_overdue(self) -> None:
        pass

    async def dispatch_due(self) -> None:
        pass


class ScheduleTests(unittest.TestCase):
    """When each check runs, derived from the exchange calendar."""

    def next_run(self, moment: datetime, kind: GatewayCheckKind, **scheduler):
        service = GatewayCheckService(
            config=AppConfig(scheduler=scheduler) if scheduler else AppConfig(),
            clock=clock_at(moment),
            probe=ScriptedGateway(),
            sender=RecordingSender(),
        )
        return service.next_run(kind)

    def assertRunsAt(self, actual: datetime, expected: datetime) -> None:
        self.assertEqual(actual.astimezone(ET), expected)

    def test_checks_run_sixty_minutes_before_each_boundary(self):
        moment = at(2026, 12, 10, 8, 0)
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_OPEN),
            at(2026, 12, 10, 8, 30),
        )
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_CLOSE),
            at(2026, 12, 10, 15, 0),
        )

    def test_passed_open_check_moves_to_the_next_trading_day(self):
        moment = at(2026, 12, 10, 10, 0)
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_OPEN),
            at(2026, 12, 11, 8, 30),
        )
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_CLOSE),
            at(2026, 12, 10, 15, 0),
        )

    def test_after_both_checks_both_move_to_the_next_trading_day(self):
        moment = at(2026, 12, 10, 16, 30)
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_OPEN),
            at(2026, 12, 11, 8, 30),
        )
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_CLOSE),
            at(2026, 12, 11, 15, 0),
        )

    def test_weekend_is_skipped(self):
        moment = at(2026, 12, 11, 17, 0)
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_OPEN),
            at(2026, 12, 14, 8, 30),
        )

    def test_holiday_is_skipped_after_an_early_close(self):
        moment = at(2026, 12, 24, 14, 0)
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_OPEN),
            at(2026, 12, 28, 8, 30),
        )

    def test_half_day_close_moves_the_close_check_to_noon(self):
        moment = at(2026, 11, 27, 9, 0)
        session = clock_at(moment).session_on_or_after(moment)
        self.assertEqual(session.close.astimezone(ET), at(2026, 11, 27, 13, 0))
        self.assertRunsAt(
            self.next_run(moment, GatewayCheckKind.BEFORE_CLOSE),
            at(2026, 11, 27, 12, 0),
        )

    def test_daylight_saving_keeps_the_eastern_wall_clock(self):
        self.assertRunsAt(
            self.next_run(at(2026, 3, 6, 18, 0), GatewayCheckKind.BEFORE_OPEN),
            at(2026, 3, 9, 8, 30),
        )
        self.assertRunsAt(
            self.next_run(at(2026, 10, 30, 18, 0), GatewayCheckKind.BEFORE_OPEN),
            at(2026, 11, 2, 8, 30),
        )

    def test_offsets_are_configurable(self):
        moment = at(2026, 12, 10, 8, 0)
        self.assertRunsAt(
            self.next_run(
                moment,
                GatewayCheckKind.BEFORE_OPEN,
                gateway_check_minutes_before_open=30,
            ),
            at(2026, 12, 10, 9, 0),
        )
        self.assertRunsAt(
            self.next_run(
                moment,
                GatewayCheckKind.BEFORE_CLOSE,
                gateway_check_minutes_before_close=90,
            ),
            at(2026, 12, 10, 14, 30),
        )

    def test_zero_offset_runs_at_the_boundary(self):
        self.assertRunsAt(
            self.next_run(
                at(2026, 12, 10, 8, 0),
                GatewayCheckKind.BEFORE_OPEN,
                gateway_check_minutes_before_open=0,
            ),
            at(2026, 12, 10, 9, 30),
        )

    def test_disabled_check_has_no_run_time(self):
        moment = at(2026, 12, 10, 8, 0)
        self.assertIsNone(
            self.next_run(
                moment, GatewayCheckKind.BEFORE_OPEN, gateway_check_enabled=False
            )
        )

    def test_jobs_cover_both_kinds(self):
        service = GatewayCheckService(
            config=AppConfig(),
            clock=clock_at(at(2026, 12, 10, 8, 0)),
            probe=ScriptedGateway(),
            sender=RecordingSender(),
        )
        jobs = service.jobs()
        self.assertEqual(
            [job.job_id for job in jobs],
            ["gateway_check_before_open", "gateway_check_before_close"],
        )
        self.assertTrue(all(isinstance(job, CheckJob) for job in jobs))


class CheckRunTests(unittest.IsolatedAsyncioTestCase):
    """What one check does: read the cache, confirm once, then notify."""

    def service(self, gateway, moment=None, **scheduler) -> GatewayCheckService:
        self.sender = RecordingSender()
        self.clock = MutableClock(moment or at(2026, 12, 10, 8, 30))
        return GatewayCheckService(
            config=AppConfig(scheduler=scheduler) if scheduler else AppConfig(),
            clock=MarketClock("09:35", now=self.clock),
            probe=gateway,
            sender=self.sender,
            logger=logging.getLogger("test_gateway_check"),
            confirmation_delay_seconds=70,
            max_age_seconds=MAX_AGE_SECONDS,
        )

    async def test_missed_check_runs_once_at_startup(self):
        gateway = ScriptedGateway()
        service = self.service(gateway, moment=at(2026, 12, 10, 8, 45))
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 10, 8, 45),
        )
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 1)
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )

    async def test_missed_check_after_the_boundary_waits_for_the_next_session(self):
        service = self.service(ScriptedGateway(), moment=at(2026, 12, 10, 16, 30))
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_CLOSE).astimezone(ET),
            at(2026, 12, 11, 15, 0),
        )

    async def test_check_that_fires_outside_its_window_is_dropped(self):
        gateway = ScriptedGateway()
        service = self.service(gateway, moment=at(2026, 12, 10, 17, 30))
        with self.assertLogs("test_gateway_check", level="WARNING") as captured:
            await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 0)
        self.assertEqual(self.sender.messages, [])
        self.assertIn("outside its window", "\n".join(captured.output))

    async def test_late_check_inside_its_window_still_runs(self):
        gateway = ScriptedGateway()
        service = self.service(gateway, moment=at(2026, 12, 10, 9, 0))
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 1)

    async def test_close_check_runs_inside_its_own_window(self):
        gateway = ScriptedGateway()
        service = self.service(gateway, moment=at(2026, 12, 10, 15, 0))
        await service.run(GatewayCheckKind.BEFORE_CLOSE)
        self.assertEqual(gateway.reads, 1)

    async def test_skipped_check_does_not_repeat_in_the_same_window(self):
        gateway = ScriptedGateway(accounts=False)
        service = self.service(gateway, moment=at(2026, 12, 10, 8, 45))
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 0)
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )

    async def test_passing_check_is_silent(self):
        gateway = ScriptedGateway()
        service = self.service(gateway)
        with self.assertLogs("test_gateway_check", level="INFO") as captured:
            await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 1)
        self.assertEqual(self.sender.messages, [])
        self.assertIn("gateway check passed (before_open)", "\n".join(captured.output))

    async def test_a_failed_sample_is_confirmed_before_notifying(self):
        gateway = ScriptedGateway(
            gateway_status(state=ReadinessState.UNAVAILABLE, message=DOWN_MESSAGE),
            gateway_status(),
        )
        service = self.service(gateway)

        await service.run(GatewayCheckKind.BEFORE_OPEN)

        self.assertEqual(gateway.reads, 1)
        self.assertEqual(self.sender.messages, [])
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 10, 8, 31, 10),
        )
        # A later re-placement (another check finishing) must not push it back.
        self.clock.advance(30)
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 10, 8, 31, 10),
        )

        self.clock.advance(40)
        await service.run(GatewayCheckKind.BEFORE_OPEN)

        self.assertEqual(gateway.reads, 2)
        self.assertEqual(self.sender.messages, [])

    async def test_two_failed_samples_notify_once_with_the_operator_message(self):
        down = gateway_status(state=ReadinessState.UNAVAILABLE, message=DOWN_MESSAGE)
        gateway = ScriptedGateway(down, down)
        service = self.service(gateway)

        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.clock.advance(70)
        await service.run(GatewayCheckKind.BEFORE_OPEN)

        self.assertEqual(gateway.reads, 2)
        self.assertEqual(len(self.sender.messages), 1)
        message = self.sender.messages[0]
        self.assertEqual(message.body, BODY)
        self.assertEqual(message.title, "\u26a0\ufe0f Brokerage connection disrupted")
        self.assertEqual(message.tags, ["warning"])
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )

    async def test_a_confirmation_that_would_cross_the_boundary_notifies_now(self):
        down = gateway_status(state=ReadinessState.UNAVAILABLE, message=DOWN_MESSAGE)
        gateway = ScriptedGateway(down)
        service = self.service(gateway, moment=at(2026, 12, 10, 15, 59, 30))

        await service.run(GatewayCheckKind.BEFORE_CLOSE)

        self.assertEqual(gateway.reads, 1)
        self.assertEqual(len(self.sender.messages), 1)

    async def test_a_pending_confirmation_from_another_session_is_dropped(self):
        down = gateway_status(state=ReadinessState.UNAVAILABLE, message=DOWN_MESSAGE)
        gateway = ScriptedGateway(down)
        service = self.service(gateway, moment=at(2026, 12, 10, 8, 30))

        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertIn(GatewayCheckKind.BEFORE_OPEN, service._pending)

        # A suspend across days must not replay yesterday's confirmation.
        self.clock.moment = at(2026, 12, 11, 3, 0)

        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )
        self.assertNotIn(GatewayCheckKind.BEFORE_OPEN, service._pending)

    async def test_stale_ready_cache_counts_as_unverified(self):
        stale = gateway_status(
            checked_at=datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)
        )
        gateway = ScriptedGateway(stale)
        service = self.service(gateway)

        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(self.sender.messages, [])
        self.clock.advance(70)
        await service.run(GatewayCheckKind.BEFORE_OPEN)

        self.assertEqual(gateway.reads, 2)
        self.assertEqual(len(self.sender.messages), 1)

    async def test_no_enabled_accounts_skips_the_cache(self):
        gateway = ScriptedGateway(accounts=False)
        service = self.service(gateway)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 0)
        self.assertEqual(self.sender.messages, [])

    async def test_disabled_check_skips_the_cache(self):
        gateway = ScriptedGateway()
        service = self.service(gateway, gateway_check_enabled=False)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(gateway.reads, 0)
        self.assertEqual(self.sender.messages, [])


class SchedulerCheckJobTests(unittest.IsolatedAsyncioTestCase):
    """`SchedulerService` places and replaces non-work date jobs."""

    async def test_check_runs_are_scheduled_and_rescheduled(self):
        first = datetime.now(ET) + timedelta(hours=1)
        second = first + timedelta(hours=1)
        pending = iter([first, second, second])
        runs: list[int] = []

        async def run() -> None:
            runs.append(1)

        job = CheckJob(
            job_id="gateway_check_before_open",
            next_run_at=lambda: next(pending),
            run=run,
        )
        with tempfile.TemporaryDirectory() as directory:
            state = SQLiteState(Path(directory) / "state.db")
            state.initialize()
            service = SchedulerService(
                state=state, work_manager=_NoWork(), checks=(job,)
            )
            await service.start()
            try:
                scheduled = service.scheduler.get_job(job.job_id)
                self.assertIsNotNone(scheduled)
                self.assertEqual(scheduled.next_run_time, first)

                await service._run_check(job)
                self.assertEqual(runs, [1])
                rescheduled = service.scheduler.get_job(job.job_id)
                self.assertEqual(rescheduled.next_run_time, second)
            finally:
                await service.stop()

    async def test_check_failure_is_logged_by_type_only(self):
        secret = "raw-gateway-secret"

        async def run() -> None:
            raise RuntimeError(secret)

        job = CheckJob(
            job_id="gateway_check_before_open",
            next_run_at=lambda: datetime.now(ET) + timedelta(hours=1),
            run=run,
        )
        logger = logging.getLogger("test_scheduler_check_failure")
        with tempfile.TemporaryDirectory() as directory:
            state = SQLiteState(Path(directory) / "state.db")
            state.initialize()
            service = SchedulerService(
                state=state, work_manager=_NoWork(), checks=(job,), logger=logger
            )
            with self.assertLogs(logger.name, level="ERROR") as captured:
                await service._run_check(job)
        output = "\n".join(captured.output)
        self.assertNotIn(secret, output)
        self.assertIn("RuntimeError", output)


    async def test_unplannable_check_does_not_block_startup(self):
        async def run() -> None:
            raise AssertionError("an unplannable check must never run")

        def boom():
            raise RuntimeError("calendar exhausted")

        job = CheckJob(job_id="gateway_check", next_run_at=boom, run=run)
        logger = logging.getLogger("test_scheduler_unschedulable_check")
        with tempfile.TemporaryDirectory() as directory:
            state = SQLiteState(Path(directory) / "state.db")
            state.initialize()
            service = SchedulerService(
                state=state, work_manager=_NoWork(), checks=(job,), logger=logger
            )
            with self.assertLogs(logger.name, level="ERROR") as captured:
                await service.start()
            try:
                self.assertIsNone(service.scheduler.get_job(job.job_id))
            finally:
                await service.stop()
        self.assertIn("RuntimeError", "\n".join(captured.output))


if __name__ == "__main__":
    unittest.main()
