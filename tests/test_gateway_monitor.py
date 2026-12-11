"""The background IBKR Gateway probe and its cached result."""

from __future__ import annotations

import asyncio
import logging
import unittest
from datetime import datetime, timedelta, timezone

from app_config import AppConfig
from app.readiness import ReadinessState
from app.services.gateway_monitor import GatewayMonitor
from app.settings import RuntimeSettings
from ibkr_connector import AccountDiscoveryError, AccountDiscoveryResult

NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, value: datetime = NOW):
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


class ScriptedDiscover:
    """Returns queued results, or raises queued exceptions, in order."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or [
            AccountDiscoveryResult(accounts=("U100001",))
        ]
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def settings(**overrides) -> RuntimeSettings:
    values = {"ib_host": "gateway.test"}
    values.update(overrides)
    return RuntimeSettings(**values)


def monitor(*, discover=None, now=None, logger=None, **setting_overrides):
    return GatewayMonitor(
        config=AppConfig(),
        settings=settings(**setting_overrides),
        discover=discover or ScriptedDiscover(),
        now=now or Clock(),
        logger=logger or logging.getLogger("test_gateway_monitor"),
    )


class ScheduleTests(unittest.TestCase):
    def test_first_probe_is_immediate_then_one_interval_apart(self):
        clock = Clock()
        service = monitor(now=clock)

        self.assertEqual(service.next_run_at(), NOW)

        asyncio.run(service.poll())
        self.assertEqual(service.next_run_at(), NOW + timedelta(seconds=60))

    def test_missing_host_disables_the_job(self):
        service = monitor(ib_host="")

        self.assertIsNone(service.next_run_at())
        self.assertEqual(service.status().state, ReadinessState.MISSING)

    def test_jobs_reuse_the_monitor_run_and_schedule(self):
        service = monitor()

        jobs = service.jobs()

        self.assertEqual([job.job_id for job in jobs], ["gateway_probe"])
        self.assertEqual(jobs[0].run, service.poll)
        self.assertEqual(jobs[0].next_run_at, service.next_run_at)


class PollTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_probe_caches_accounts_and_readiness(self):
        discover = ScriptedDiscover(
            AccountDiscoveryResult(accounts=("U100001", "U100002"))
        )
        service = monitor(discover=discover)

        await service.poll()

        status = service.status()
        self.assertEqual(status.state, ReadinessState.READY)
        self.assertEqual(status.accounts, ("U100001", "U100002"))
        self.assertEqual(status.checked_at, NOW)
        self.assertEqual(discover.calls[0]["host"], "gateway.test")

    async def test_failed_probe_keeps_the_last_known_accounts(self):
        clock = Clock()
        discover = ScriptedDiscover(
            AccountDiscoveryResult(accounts=("U100001",)),
            AccountDiscoveryError("secret gateway response"),
        )
        service = monitor(discover=discover, now=clock)

        await service.poll()
        clock.advance(60)
        await service.poll()

        status = service.status()
        self.assertEqual(status.state, ReadinessState.UNAVAILABLE)
        self.assertEqual(status.accounts, ("U100001",))
        self.assertEqual(status.checked_at, NOW + timedelta(seconds=60))
        self.assertNotIn("secret gateway response", status.message)

    async def test_failed_probe_without_a_previous_success_has_no_accounts(self):
        service = monitor(discover=ScriptedDiscover(AccountDiscoveryError("down")))

        await service.poll()

        self.assertEqual(service.status().state, ReadinessState.UNAVAILABLE)
        self.assertEqual(service.status().accounts, ())

    async def test_unexpected_exception_is_safe_and_reports_only_its_type(self):
        logger = logging.getLogger("test_gateway_monitor_unexpected")
        service = monitor(
            discover=ScriptedDiscover(RuntimeError("secret gateway response")),
            logger=logger,
        )

        with self.assertLogs(logger.name, level="WARNING") as captured:
            await service.poll()

        self.assertEqual(service.status().state, ReadinessState.UNAVAILABLE)
        self.assertEqual(
            service.status().message, "Gateway readiness could not be determined."
        )
        output = "\n".join(captured.output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn("secret gateway response", output)
        self.assertNotIn("secret gateway response", service.status().message)

    async def test_a_hung_probe_times_out(self):
        class HangingDiscover:
            async def __call__(self, **_kwargs):
                await asyncio.sleep(5)

        service = monitor(discover=HangingDiscover())
        service.probe_timeout_seconds = 0.05

        await service.poll()

        self.assertEqual(service.status().state, ReadinessState.UNAVAILABLE)
        self.assertEqual(
            service.status().message, "IBKR Gateway is unreachable or unauthenticated."
        )

    async def test_a_placement_while_a_probe_runs_waits_an_interval(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingDiscover:
            async def __call__(self, **_kwargs):
                started.set()
                await release.wait()
                return AccountDiscoveryResult(accounts=("U100001",))

        service = monitor(discover=BlockingDiscover())
        probe = asyncio.create_task(service.poll())
        await started.wait()
        try:
            self.assertEqual(service.next_run_at(), NOW + timedelta(seconds=60))
        finally:
            release.set()
            await probe
        self.assertEqual(service.next_run_at(), NOW + timedelta(seconds=60))

    async def test_a_second_poll_while_one_is_running_is_skipped(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        class BlockingDiscover:
            async def __call__(self, **_kwargs):
                calls.append(1)
                started.set()
                await release.wait()
                return AccountDiscoveryResult(accounts=("U100001",))

        service = monitor(discover=BlockingDiscover())
        first = asyncio.create_task(service.poll())
        await started.wait()

        await service.poll()

        release.set()
        await first
        self.assertEqual(len(calls), 1)

    async def test_missing_host_reports_missing_without_probing(self):
        discover = ScriptedDiscover()
        service = monitor(discover=discover, ib_host="  ")

        await service.poll()

        self.assertEqual(discover.calls, [])
        self.assertEqual(service.status().state, ReadinessState.MISSING)
        self.assertEqual(service.status().message, "IB_HOST is missing.")

    async def test_port_selection_prefers_settings_then_the_trading_mode(self):
        configured = ScriptedDiscover()
        await monitor(discover=configured, ib_port=4002).poll()
        self.assertEqual(configured.calls[0]["port"], 4002)

        paper = ScriptedDiscover()
        await monitor(discover=paper).poll()
        self.assertEqual(paper.calls[0]["port"], 4004)

        live = ScriptedDiscover()
        await monitor(discover=live, trading_mode="live").poll()
        self.assertEqual(live.calls[0]["port"], 4003)


class LoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_transition_to_ready_is_logged_once(self):
        logger = logging.getLogger("test_gateway_monitor_ready")
        service = monitor(logger=logger)

        with self.assertLogs(logger.name, level="INFO") as captured:
            await service.poll()

        self.assertEqual(
            len([line for line in captured.output if "gateway probe ready" in line]),
            1,
        )

        with self.assertNoLogs(logger.name, level="INFO"):
            await service.poll()

    async def test_a_transition_to_unavailable_is_logged_once(self):
        logger = logging.getLogger("test_gateway_monitor_down")
        service = monitor(
            discover=ScriptedDiscover(AccountDiscoveryError("down")), logger=logger
        )

        with self.assertLogs(logger.name, level="WARNING") as captured:
            await service.poll()
        self.assertIn("gateway probe not verified: unavailable", captured.output[0])

        with self.assertNoLogs(logger.name, level="WARNING"):
            await service.poll()


class FreshnessTests(unittest.TestCase):
    def test_ready_within_honours_the_age_boundary(self):
        initial = monitor().status()
        self.assertFalse(initial.ready_within(now=NOW, max_age_seconds=180))

        ready = initial.model_copy(
            update={"state": ReadinessState.READY, "checked_at": NOW}
        )
        self.assertTrue(ready.ready_within(now=NOW, max_age_seconds=180))
        self.assertFalse(
            ready.ready_within(now=NOW + timedelta(seconds=181), max_age_seconds=180)
        )

    def test_failed_status_is_never_ready(self):
        status = monitor().status().model_copy(
            update={"state": ReadinessState.UNAVAILABLE, "checked_at": NOW}
        )

        self.assertFalse(status.ready_within(now=NOW, max_age_seconds=180))


if __name__ == "__main__":
    unittest.main()
