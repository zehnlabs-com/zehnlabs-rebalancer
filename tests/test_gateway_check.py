"""Scheduled IBKR Gateway connection check (before each open and close)."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app_config import AppConfig
from app.market_clock import MarketClock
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


def at(*parts: int) -> datetime:
    """An Eastern wall-clock instant, e.g. ``at(2026, 12, 10, 8, 30)``."""

    return datetime(*parts, tzinfo=ET)


def clock_at(moment: datetime) -> MarketClock:
    return MarketClock("09:35", now=lambda: moment)


class RecordingSender:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def send_message(self, message: Message) -> None:
        self.messages.append(message)


class ScriptedProbe:
    """A Gateway probe that fails a fixed number of times before succeeding."""

    def __init__(self, *, failures: int = 0, accounts: bool = True, delay: float = 0.0):
        self.failures = failures
        self.accounts = accounts
        self.delay = delay
        self.calls = 0

    def has_enabled_accounts(self) -> bool:
        return self.accounts

    async def check_gateway_connectivity(self) -> None:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.calls <= self.failures:
            raise RuntimeError("gateway down")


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
            probe=ScriptedProbe(),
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
            probe=ScriptedProbe(),
            sender=RecordingSender(),
        )
        jobs = service.jobs()
        self.assertEqual(
            [job.job_id for job in jobs],
            ["gateway_check_before_open", "gateway_check_before_close"],
        )
        self.assertTrue(all(isinstance(job, CheckJob) for job in jobs))


class CheckRunTests(unittest.IsolatedAsyncioTestCase):
    """What one check does: probe, retry once, then notify."""

    def service(self, probe, moment=None, **scheduler) -> GatewayCheckService:
        self.sender = RecordingSender()
        return GatewayCheckService(
            config=AppConfig(scheduler=scheduler) if scheduler else AppConfig(),
            clock=clock_at(moment or at(2026, 12, 10, 8, 30)),
            probe=probe,
            sender=self.sender,
            logger=logging.getLogger("test_gateway_check"),
            attempt_timeout_seconds=0.05,
            retry_delay_seconds=0,
        )

    async def test_missed_check_runs_once_at_startup(self):
        probe = ScriptedProbe()
        service = self.service(probe, moment=at(2026, 12, 10, 8, 45))
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 10, 8, 45),
        )
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 1)
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )

    async def test_missed_check_after_the_boundary_waits_for_the_next_session(self):
        service = self.service(ScriptedProbe(), moment=at(2026, 12, 10, 16, 30))
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_CLOSE).astimezone(ET),
            at(2026, 12, 11, 15, 0),
        )

    async def test_check_that_fires_outside_its_window_is_dropped(self):
        probe = ScriptedProbe(failures=2)
        service = self.service(probe, moment=at(2026, 12, 10, 17, 30))
        with self.assertLogs("test_gateway_check", level="WARNING") as captured:
            await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 0)
        self.assertEqual(self.sender.messages, [])
        self.assertIn("outside its window", "\n".join(captured.output))

    async def test_late_check_inside_its_window_still_runs(self):
        probe = ScriptedProbe()
        service = self.service(probe, moment=at(2026, 12, 10, 9, 0))
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 1)

    async def test_close_check_runs_inside_its_own_window(self):
        probe = ScriptedProbe()
        service = self.service(probe, moment=at(2026, 12, 10, 15, 0))
        await service.run(GatewayCheckKind.BEFORE_CLOSE)
        self.assertEqual(probe.calls, 1)

    async def test_skipped_check_does_not_repeat_in_the_same_window(self):
        probe = ScriptedProbe(accounts=False)
        service = self.service(probe, moment=at(2026, 12, 10, 8, 45))
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 0)
        self.assertEqual(
            service.next_run(GatewayCheckKind.BEFORE_OPEN).astimezone(ET),
            at(2026, 12, 11, 8, 30),
        )

    async def test_passing_check_is_silent(self):
        probe = ScriptedProbe()
        service = self.service(probe)
        with self.assertLogs("test_gateway_check", level="INFO") as captured:
            await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 1)
        self.assertEqual(self.sender.messages, [])
        self.assertIn("gateway check passed (before_open)", "\n".join(captured.output))

    async def test_transient_failure_is_retried_without_notifying(self):
        probe = ScriptedProbe(failures=1)
        service = self.service(probe)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 2)
        self.assertEqual(self.sender.messages, [])

    async def test_failed_check_notifies_once_with_the_operator_message(self):
        probe = ScriptedProbe(failures=2)
        service = self.service(probe)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 2)
        self.assertEqual(len(self.sender.messages), 1)
        message = self.sender.messages[0]
        self.assertEqual(message.body, BODY)
        self.assertEqual(message.title, "\u26a0\ufe0f Brokerage connection disrupted")
        self.assertEqual(message.tags, ["warning"])

    async def test_unresponsive_gateway_counts_as_a_failure(self):
        probe = ScriptedProbe(failures=2, delay=1.0)
        service = self.service(probe)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(len(self.sender.messages), 1)

    async def test_no_enabled_accounts_skips_the_probe(self):
        probe = ScriptedProbe(failures=2, accounts=False)
        service = self.service(probe)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 0)
        self.assertEqual(self.sender.messages, [])

    async def test_disabled_check_skips_the_probe(self):
        probe = ScriptedProbe(failures=2)
        service = self.service(probe, gateway_check_enabled=False)
        await service.run(GatewayCheckKind.BEFORE_OPEN)
        self.assertEqual(probe.calls, 0)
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
