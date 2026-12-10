"""Scheduled jobs: the earliest durable Work Item, plus non-Work date jobs."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional, Protocol, Sequence

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from ..state.models import parse_utc
from ..state.sqlite import SQLiteState


class WorkDispatcher(Protocol):
    def recover_overdue(self) -> None: ...

    async def dispatch_due(self) -> None: ...


@dataclass(frozen=True)
class CheckJob:
    """A date job owned by a service other than the Work manager.

    `next_run_at` is asked again before every placement, so a job always points
    at the next real occurrence rather than at a fixed interval.
    """

    job_id: str
    next_run_at: Callable[[], Optional[datetime]]
    run: Callable[[], Awaitable[None]]


class SchedulerService:
    def __init__(
        self,
        *,
        state: SQLiteState,
        work_manager: WorkDispatcher,
        checks: Sequence[CheckJob] = (),
        logger: Optional[logging.Logger] = None,
    ):
        self.state = state
        self.work_manager = work_manager
        self.checks = tuple(checks)
        self.logger = logger or logging.getLogger(__name__)
        self.scheduler: Optional[AsyncIOScheduler] = None
        # Every job currently running on the event loop; `stop` waits for all of
        # them because APScheduler cancels pending jobs on a non-waiting shutdown.
        self._active_jobs: set[asyncio.Task[None]] = set()
        self.running = False

    async def start(self) -> None:
        if self.running:
            return
        self.scheduler = AsyncIOScheduler(timezone=timezone.utc)
        self.scheduler.start()
        self.running = True
        self.work_manager.recover_overdue()
        self.recalculate()
        self.schedule_checks()

    async def stop(self) -> None:
        if not self.running:
            return
        scheduler, self.scheduler = self.scheduler, None
        self.running = False
        if scheduler is not None:
            scheduler.pause()
        active = [
            job for job in self._active_jobs if job is not asyncio.current_task()
        ]
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        if scheduler is not None:
            scheduler.shutdown(wait=False)

    def recalculate(self) -> None:
        if not self.running or self.scheduler is None:
            return
        existing = self.scheduler.get_job("pending_work")
        if existing is not None:
            self.scheduler.remove_job("pending_work")
        earliest = self.state.earliest_pending_execution_time()
        if earliest is None:
            return
        run_date = parse_utc(earliest)
        now = datetime.now(timezone.utc)
        if run_date < now:
            run_date = now
        self.scheduler.add_job(
            self._dispatch,
            DateTrigger(run_date=run_date),
            id="pending_work",
            name="Earliest pending rebalancer work",
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=None,
            max_instances=1,
        )

    async def _dispatch(self) -> None:
        task = self._track_current_job()
        try:
            await self.work_manager.dispatch_due()
        except Exception as exc:
            self.logger.error("Pending Work dispatch failed (%s)", type(exc).__name__)
        finally:
            try:
                self.recalculate()
            finally:
                self._release_job(task)

    def schedule_checks(self) -> None:
        """(Re)place every non-work date job at its next occurrence."""

        if not self.running or self.scheduler is None:
            return
        for check in self.checks:
            try:
                run_at = check.next_run_at()
            except Exception as exc:  # noqa: BLE001 - a check must never block boot
                self.logger.error(
                    "%s could not be scheduled (%s)",
                    check.job_id,
                    type(exc).__name__,
                )
                continue
            if run_at is None:
                if self.scheduler.get_job(check.job_id) is not None:
                    self.scheduler.remove_job(check.job_id)
                continue
            self.scheduler.add_job(
                self._run_check,
                DateTrigger(run_date=run_at),
                args=[check],
                id=check.job_id,
                name=check.job_id,
                replace_existing=True,
                # Run a late check rather than drop it; the check itself skips
                # when it fires outside its own window.
                misfire_grace_time=None,
            )

    async def _run_check(self, check: CheckJob) -> None:
        task = self._track_current_job()
        try:
            await check.run()
        except Exception as exc:
            self.logger.error("%s failed (%s)", check.job_id, type(exc).__name__)
        finally:
            try:
                self.schedule_checks()
            finally:
                self._release_job(task)

    def _track_current_job(self) -> Optional[asyncio.Task[None]]:
        task = asyncio.current_task()
        if task is not None:
            self._active_jobs.add(task)
        return task

    def _release_job(self, task: Optional[asyncio.Task[None]]) -> None:
        if task is not None:
            self._active_jobs.discard(task)

    def get_next_run_time(self) -> Optional[str]:
        if self.scheduler is None:
            return None
        job = self.scheduler.get_job("pending_work")
        return job.next_run_time.isoformat() if job and job.next_run_time else None
