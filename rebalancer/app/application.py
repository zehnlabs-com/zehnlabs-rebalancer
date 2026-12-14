"""Typed in-process façade used by the server-rendered dashboard."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .accounts import AccountConfig
from .allocations import StrategyCatalogEntry
from .presentation import format_strategy_name
from .readiness import GatewayStatus
from .results import RunOutcome, RunSource, WorkAction
from .services.account_manager import (
    AccountAddAvailability,
    AccountManager,
    AccountSaveResult,
    DiscoveryResult,
    ExternalReadiness,
    ReadinessState,
    ReplacementSetInfo,
)
from .services.strategy_executor import StrategyExecutor
from .services.work_manager import WorkManager
from .settings import RuntimeSettings
from .state.models import (
    NotificationPostFormat,
    NotificationProvider,
    NotificationSettings,
    OnboardingInitializationResult,
    StoredRun,
    WorkCreation,
    WorkItem,
    WorkSource,
    WorkStatus,
    WorkSubmissionReceipt,
    parse_utc,
    utc_now_text,
)
from .state.sqlite import SQLiteState

RECENT_HISTORY_DAYS = 7
HISTORY_PREVIEW_LIMIT = 10
HISTORY_PAGE_SIZE = 50
MAX_HISTORY_PAGE = 10_000


def _work_history_time(item: WorkItem) -> str:
    """The timestamp the activity preview orders and windows by."""
    return item.finished_at or item.started_at or item.created_at


def _history_cutoff(anchor: str) -> str:
    """Seven days before the newest displayed record."""
    return utc_now_text(parse_utc(anchor) - timedelta(days=RECENT_HISTORY_DAYS))


def _run_account(
    account: Optional[AccountConfig], run: StoredRun
) -> Optional[AccountConfig]:
    """The Account page target for a run, or ``None`` when it must stay plain text."""
    if account is None or account.type != run.trading_mode:
        return None
    return account

_TERMINAL_WORK_STATUSES = (
    WorkStatus.COMPLETED,
    WorkStatus.CANCELLED,
    WorkStatus.INTERRUPTED,
)
_ACTIVE_WORK_STATUSES = (WorkStatus.PENDING, WorkStatus.RUNNING)


def _history_offset(page: int) -> int:
    """Bound a history page so a hand-edited URL can never overflow SQLite."""

    if page < 1:
        raise ValueError("page must be at least 1")
    return (min(page, MAX_HISTORY_PAGE) - 1) * HISTORY_PAGE_SIZE


class NotificationState(StrEnum):
    DISABLED = "disabled"
    CONFIGURED = "configured"


class ReadinessDisplayState(StrEnum):
    CHECKING = "checking"
    READY = "ready"
    UNVERIFIED = "unverified"
    UNKNOWN = "unknown"
    DISCONNECTED = "disconnected"


def _display_readiness_state(state: ReadinessState) -> ReadinessDisplayState:
    if state == ReadinessState.CHECKING:
        return ReadinessDisplayState.CHECKING
    if state == ReadinessState.READY:
        return ReadinessDisplayState.READY
    if state in (
        ReadinessState.MISSING,
        ReadinessState.REJECTED,
        ReadinessState.UNVERIFIED,
    ):
        return ReadinessDisplayState.UNVERIFIED
    return ReadinessDisplayState.UNKNOWN


def _gateway_display(
    status: GatewayStatus, *, now: datetime, max_age_seconds: float
) -> tuple[ReadinessDisplayState, str]:
    """The Gateway card shows Ready only for a fresh, successful probe.

    Every other case, including a cache that stopped being refreshed, is
    Disconnected: an unmaintained cache is not evidence.
    """

    if status.state is not ReadinessState.READY:
        return ReadinessDisplayState.DISCONNECTED, status.message
    if status.ready_within(now=now, max_age_seconds=max_age_seconds):
        return ReadinessDisplayState.READY, status.message
    return (
        ReadinessDisplayState.DISCONNECTED,
        "Gateway status is stale. The connection cannot be verified.",
    )


class NotificationReadiness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: NotificationState
    message: str


class NotificationSettingsChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    enabled: bool
    provider: NotificationProvider
    destination: str = Field(repr=False)
    post_format: NotificationPostFormat


class ReadinessStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    database_ready: bool
    gateway_configured: bool
    zehnlabs_configured: bool
    ably_ready: bool
    gateway_state: ReadinessDisplayState
    gateway_message: str
    zehnlabs_state: ReadinessDisplayState
    zehnlabs_message: str
    ably_state: ReadinessDisplayState
    ably_message: str
    notifications: NotificationReadiness
    checking: bool
    degraded_error: Optional[str] = None


class RecentRunRow(BaseModel):
    """One Overview → Recent Runs row, with its account link availability."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run: StoredRun
    account_available: bool


class DashboardStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trading_mode: str
    onboarded: bool
    accepting_mutations: bool
    pending_work: int
    recent_runs: tuple[RecentRunRow, ...]
    readiness: ReadinessStatus
    critical_storage_error: Optional[str] = None


class WorkConfirmation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    account: AccountConfig
    action: WorkAction
    execute_at: datetime
    scheduled: bool
    live_ack_required: bool


class AccountCardSummary(BaseModel):
    """Latest Run and queued action shown on one Accounts-page card."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    last_run: Optional[StoredRun] = None
    queued: Optional[WorkItem] = None


class AccountHistoryPreview(BaseModel):
    """One Account's current actions plus its recent history window."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    active: tuple[WorkItem, ...]
    activity: tuple[WorkItem, ...]
    runs: tuple[StoredRun, ...]
    more_activity: bool
    more_runs: bool


class AccountActivityPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[WorkItem, ...]
    has_more: bool


class AccountRunPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    runs: tuple[StoredRun, ...]
    has_more: bool


class RebalancerApplication:
    """Small typed surface; HTTP routes contain no domain orchestration."""

    def __init__(
        self,
        *,
        settings: RuntimeSettings,
        state: SQLiteState,
        accounts: AccountManager,
        work: WorkManager,
        executor: StrategyExecutor,
    ):
        self.settings = settings
        self.state = state
        self.accounts = accounts
        self.work = work
        self.executor = executor
        self.accepting_mutations = True

    def notification_settings(self) -> NotificationSettings:
        return self.state.get_notification_settings()

    def save_notification_settings(self, change: NotificationSettingsChange) -> None:
        self._require_mutations()
        destination = change.destination
        if not destination.strip():
            existing = self.notification_settings()
            if existing.provider is change.provider:
                destination = existing.destination
        self.state.save_notification_settings(
            NotificationSettings(
                enabled=change.enabled,
                provider=change.provider,
                destination=destination,
                post_format=change.post_format,
            )
        )

    async def status(self) -> DashboardStatus:
        subscriber_status = await self.accounts.subscriber_status()
        pending = self.state.list_work_items(statuses=[WorkStatus.PENDING], limit=1000)
        gateway_state, gateway_message = _gateway_display(
            self.accounts.gateway_status(),
            now=datetime.now(timezone.utc),
            max_age_seconds=self.accounts.gateway_max_age_seconds,
        )
        zehnlabs = getattr(
            self.accounts,
            "zehnlabs_readiness",
            ExternalReadiness(
                state=(
                    ReadinessState.UNVERIFIED
                    if self.settings.zehnlabs_api_key.strip()
                    else ReadinessState.MISSING
                ),
                message=(
                    "Zehnlabs API-key access has not been verified."
                    if self.settings.zehnlabs_api_key.strip()
                    else "Zehnlabs API key is missing."
                ),
            ),
        )
        subscriber_error = getattr(subscriber_status, "degraded_error", None)
        if subscriber_status.ably_connected:
            ably = ExternalReadiness(
                state=ReadinessState.READY,
                message="Strategy signal subscriptions are connected.",
            )
        elif subscriber_error or self.accounts.degraded_error:
            ably = ExternalReadiness(
                state=ReadinessState.DEGRADED,
                message="Strategy signal subscriptions are degraded and will retry automatically.",
            )
        else:
            ably = ExternalReadiness(
                state=ReadinessState.UNVERIFIED,
                message="Strategy signal connectivity has not been verified.",
            )
        if not self.notification_settings().enabled:
            notifications = NotificationReadiness(
                state=NotificationState.DISABLED,
                message="Notifications are disabled.",
            )
        else:
            notifications = NotificationReadiness(
                state=NotificationState.CONFIGURED,
                message="Notifications are configured.",
            )
        accounts = self.list_accounts()
        by_id = {account.account_id: account for account in accounts}
        recent_runs = tuple(
            RecentRunRow(
                run=run,
                account_available=_run_account(by_id.get(run.account_id), run) is not None,
            )
            for run in self.state.list_runs(limit=10)
        )
        return DashboardStatus(
            trading_mode=self.settings.trading_mode,
            onboarded=self._onboarded(accounts),
            accepting_mutations=self.accepting_mutations and self.executor.accepting,
            pending_work=len(pending),
            recent_runs=recent_runs,
            readiness=ReadinessStatus(
                database_ready=self.state.health_check(),
                gateway_configured=bool(self.settings.ib_host),
                zehnlabs_configured=bool(self.settings.zehnlabs_api_key.strip()),
                ably_ready=subscriber_status.ably_connected,
                gateway_state=gateway_state,
                gateway_message=gateway_message,
                zehnlabs_state=_display_readiness_state(zehnlabs.state),
                zehnlabs_message=zehnlabs.message,
                ably_state=_display_readiness_state(ably.state),
                ably_message=ably.message,
                notifications=notifications,
                checking=(zehnlabs.state == ReadinessState.CHECKING),
                degraded_error=self.accounts.degraded_error or subscriber_error,
            ),
            critical_storage_error=self.executor.critical_storage_error,
        )

    def begin_zehnlabs_refresh(self) -> bool:
        return self.accounts.begin_zehnlabs_refresh()

    async def refresh_zehnlabs_readiness(self) -> None:
        await self.accounts.refresh_zehnlabs_readiness()

    def discovery_result(self) -> Optional[DiscoveryResult]:
        return self.accounts.discovery_result()

    def account_add_availability(self) -> AccountAddAvailability:
        return self.accounts.account_add_availability()

    async def replace_accounts(
        self, accounts: Sequence[AccountConfig]
    ) -> AccountSaveResult:
        self._require_mutations()
        result = await self.accounts.save(accounts)
        self.work.account_configuration_changed()
        return result

    async def import_accounts(self, document: str) -> AccountSaveResult:
        self._require_mutations()
        result = await self.accounts.import_yaml(document)
        self.work.account_configuration_changed()
        return result

    def export_accounts(self) -> str:
        return self.accounts.export_yaml()

    def list_accounts(self) -> list[AccountConfig]:
        return self.state.list_accounts(self.settings.trading_mode)

    def strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        catalog = getattr(self.accounts, "strategy_catalog", None)
        return tuple(catalog()) if catalog is not None else ()

    async def refresh_strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        refresh = getattr(self.accounts, "refresh_strategy_catalog", None)
        return tuple(await refresh()) if refresh is not None else self.strategy_catalog()

    def replacement_sets(self) -> tuple[ReplacementSetInfo, ...]:
        replacements = getattr(self.accounts, "replacement_sets", None)
        return tuple(replacements()) if replacements is not None else ()

    def strategy_display_name(self, strategy_name: str) -> str:
        formatter = getattr(self.accounts, "strategy_display_name", None)
        return (
            formatter(strategy_name)
            if formatter is not None
            else format_strategy_name(strategy_name)
        )

    def submit_work(
        self,
        account_id: str,
        action: WorkAction,
        request_token: str,
        *,
        schedule_next_open: bool = False,
        source: WorkSource = WorkSource.DASHBOARD,
    ) -> WorkCreation:
        self._require_mutations()
        return self.work.submit(
            account_id,
            action,
            request_token,
            source=source,
            schedule_next_open=schedule_next_open,
        )

    def work_confirmation(
        self,
        account_id: str,
        action: WorkAction,
        *,
        schedule_next_open: bool = False,
    ) -> WorkConfirmation:
        self._require_mutations()
        plan = self.work.plan(
            account_id,
            action,
            schedule_next_open=schedule_next_open,
        )
        return WorkConfirmation(
            account=plan.account,
            action=action,
            execute_at=plan.execute_at,
            scheduled=plan.scheduled,
            live_ack_required=(
                self.settings.trading_mode == "live"
                and action == WorkAction.REBALANCE
            ),
        )

    def preview_all(self, request_token: str) -> WorkSubmissionReceipt:
        self._require_mutations()
        enabled = [account.account_id for account in self.accounts.registry.accounts]
        return self.work.submit_bulk(
            enabled,
            WorkAction.PREVIEW,
            request_token,
            source=WorkSource.INITIAL,
        )

    def onboarding_confirmations(self) -> list[WorkConfirmation]:
        confirmations: list[WorkConfirmation] = []
        for account in self.accounts.registry.accounts:
            plan = self.work.plan(
                account.account_id,
                WorkAction.REBALANCE,
                source=WorkSource.INITIAL,
            )
            confirmations.append(
                WorkConfirmation(
                    account=plan.account,
                    action=WorkAction.REBALANCE,
                    execute_at=plan.execute_at,
                    scheduled=plan.scheduled,
                    live_ack_required=self.settings.trading_mode == "live",
                )
            )
        return confirmations

    def finish_onboarding(self, request_token: str) -> OnboardingInitializationResult:
        self._require_mutations()
        enabled = self.accounts.registry.accounts
        if not enabled:
            raise ValueError("At least one enabled account is required to finish onboarding.")
        fingerprint = self.state.current_onboarding_configuration_fingerprint(
            self.settings.trading_mode
        )
        existing = self.state.get_onboarding_initialization(
            self.settings.trading_mode,
            fingerprint,
            [account.account_id for account in enabled],
        )
        if existing is not None:
            return existing
        missing: list[str] = []
        for account in enabled:
            updated = self.state.account_updated_at(account.account_id)
            if updated is None or not self.state.has_successful_preview_since(
                account.account_id, updated
            ):
                missing.append(account.account_id)
        if missing:
            raise ValueError(
                "Every enabled account needs a successful preview after its latest configuration save."
            )
        return self.work.finish_onboarding(
            [account.account_id for account in enabled],
            request_token,
            trading_mode=self.settings.trading_mode,
            configuration_fingerprint=fingerprint,
        )

    def _onboarded(self, accounts: Optional[Sequence[AccountConfig]] = None) -> bool:
        rows = self.list_accounts() if accounts is None else accounts
        return bool(rows) and all(
            not account.enabled or bool(account.strategy_name) for account in rows
        )

    def cancel_work(self, work_id: str) -> Optional[WorkItem]:
        self._require_mutations()
        return self.work.cancel(work_id)

    def account(self, account_id: str) -> Optional[AccountConfig]:
        return next(
            (
                account
                for account in self.list_accounts()
                if account.account_id == account_id
            ),
            None,
        )

    def run_account(self, run: StoredRun) -> Optional[AccountConfig]:
        """The Account page target for a run, or ``None`` when it must stay plain text."""
        return _run_account(self.account(run.account_id), run)

    def account_card_summaries(self) -> dict[str, AccountCardSummary]:
        summaries: dict[str, AccountCardSummary] = {}
        for account in self.list_accounts():
            last_run = self.state.list_runs(account_id=account.account_id, limit=1)
            queued = self.state.list_work_items(
                account_id=account.account_id,
                statuses=(WorkStatus.PENDING,),
                limit=1,
            )
            summaries[account.account_id] = AccountCardSummary(
                last_run=last_run[0] if last_run else None,
                queued=queued[0] if queued else None,
            )
        return summaries

    def account_history_preview(self, account_id: str) -> AccountHistoryPreview:
        """Recent actions and Runs for one Account, with older-history flags.

        The preview spans at most seven days back from the newest retained record,
        not from now, so a dormant Account still shows its most recent history.
        """

        work_items = self.state.list_work_items(
            account_id=account_id,
            statuses=_TERMINAL_WORK_STATUSES,
            limit=HISTORY_PREVIEW_LIMIT + 1,
            newest_first=True,
        )
        runs = self.state.list_runs(
            account_id=account_id,
            limit=HISTORY_PREVIEW_LIMIT + 1,
        )
        work_cutoff = (
            _history_cutoff(_work_history_time(work_items[0])) if work_items else None
        )
        run_cutoff = _history_cutoff(runs[0].requested_at) if runs else None
        recent_work = (
            [item for item in work_items if _work_history_time(item) >= work_cutoff]
            if work_cutoff is not None
            else []
        )
        recent_runs = (
            [run for run in runs if run.requested_at >= run_cutoff]
            if run_cutoff is not None
            else []
        )
        return AccountHistoryPreview(
            active=tuple(
                self.state.list_work_items(
                    account_id=account_id,
                    statuses=_ACTIVE_WORK_STATUSES,
                    limit=None,
                )
            ),
            activity=tuple(recent_work[:HISTORY_PREVIEW_LIMIT]),
            runs=tuple(recent_runs[:HISTORY_PREVIEW_LIMIT]),
            more_activity=(
                len(recent_work) > HISTORY_PREVIEW_LIMIT
                or (
                    work_cutoff is not None
                    and self.state.has_work_items_before(
                        account_id,
                        statuses=_TERMINAL_WORK_STATUSES,
                        finished_before=work_cutoff,
                    )
                )
            ),
            more_runs=(
                len(recent_runs) > HISTORY_PREVIEW_LIMIT
                or (
                    run_cutoff is not None
                    and self.state.has_runs_before(
                        account_id, requested_before=run_cutoff
                    )
                )
            ),
        )

    def account_activity_page(self, account_id: str, *, page: int) -> AccountActivityPage:
        history = self.state.list_work_items(
            account_id=account_id,
            statuses=_TERMINAL_WORK_STATUSES,
            limit=HISTORY_PAGE_SIZE + 1,
            offset=_history_offset(page),
            newest_first=True,
        )
        return AccountActivityPage(
            items=tuple(history[:HISTORY_PAGE_SIZE]),
            has_more=len(history) > HISTORY_PAGE_SIZE,
        )

    def account_run_page(self, account_id: str, *, page: int) -> AccountRunPage:
        runs = self.state.list_runs(
            account_id=account_id,
            limit=HISTORY_PAGE_SIZE + 1,
            offset=_history_offset(page),
        )
        return AccountRunPage(
            runs=tuple(runs[:HISTORY_PAGE_SIZE]),
            has_more=len(runs) > HISTORY_PAGE_SIZE,
        )

    def get_work(self, work_id: str) -> Optional[WorkItem]:
        return self.state.get_work_item(work_id)

    def list_runs(
        self,
        *,
        account_id: Optional[str] = None,
        outcome: Optional[RunOutcome] = None,
        source: Optional[RunSource] = None,
        since: Optional[date] = None,
        limit: Optional[int] = 200,
        offset: int = 0,
    ) -> list[StoredRun]:
        since_text = f"{since.isoformat()}T00:00:00.000000Z" if since else None
        return self.state.list_runs(
            account_id=account_id,
            outcome=outcome,
            source=source,
            since=since_text,
            limit=limit,
            offset=offset,
        )

    def get_run(self, run_id: str) -> Optional[StoredRun]:
        return self.state.get_run(run_id)

    def get_run_work_id(self, run: StoredRun) -> Optional[str]:
        return self.state.get_run_work_id(run)

    def stop_accepting(self) -> None:
        self.accepting_mutations = False
        self.work.stop_accepting()
        self.executor.stop_accepting()

    def _require_mutations(self) -> None:
        if not self.accepting_mutations or not self.executor.accepting:
            raise RuntimeError("The application is shutting down or durable state is unavailable.")
