"""Dashboard acceptance coverage for the Railway implementation specification."""

from __future__ import annotations

import asyncio
import hashlib
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.accounts import AccountConfig, AccountRegistry, export_accounts_yaml, parse_accounts_yaml
from app.allocations import StrategyCatalogEntry
from app.application import RebalancerApplication
from app.results import (
    AccountRunResult,
    BuyAcknowledgement,
    BuyOrderResult,
    ExecutionStage,
    ExecutedOrder,
    FailureReason,
    NoteOut,
    PlannedOrderOut,
    PriceEvidence,
    RecordedAllocation,
    RunMode,
    RunOutcome,
    RunRecord,
    RunSource,
    WorkAction,
)
from app.services.account_manager import (
    AccountAddAvailability,
    AccountSaveResult,
    DiscoveryResult,
    ExternalReadiness,
    GatewayStatus,
    ReadinessError,
    ReadinessState,
)
from app.services.strategy_executor import ExecutionDecision
from app.services.work_manager import WorkManager
from app.presentation import format_dashboard_time
from app.settings import RuntimeSettings
from app.state.models import (
    NotificationPostFormat,
    NotificationProvider,
    NotificationSettings,
    RunStart,
    WebSession,
    WorkItem,
    WorkRunStart,
    WorkSource,
    WorkStatus,
    utc_now_text,
)
from app.state.sqlite import SQLiteState
from app.web.app import create_web_app
from app.web.auth import AuthenticationService, COOKIE_NAME


PASSWORD = "safe-dashboard-password-123"
ORIGIN = "https://testserver"
ACCOUNT_ID = "U300001"


def _hidden(response, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]+)"', response.text)
    if match is None:
        raise AssertionError(f"missing hidden field {name!r}")
    return match.group(1)


def _request(*, peer: str, headers: list[tuple[bytes, bytes]]) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/login",
            "raw_path": b"/login",
            "query_string": b"",
            "root_path": "",
            "server": ("testserver", 443),
            "client": (peer, 12345),
            "headers": headers,
        }
    )


class FakeClock:
    def __init__(self, *, market_open: bool = True):
        self.current = datetime.now(timezone.utc) + timedelta(minutes=1)
        self.market_open = market_open

    def now(self) -> datetime:
        return self.current

    def is_open(self, _now: datetime | None = None) -> bool:
        return self.market_open

    def next_scheduled_run(self, now: datetime | None = None) -> datetime:
        return (now or self.current) + timedelta(days=1)

    def scheduled_time_has_passed(self, _now: datetime | None = None) -> bool:
        return True


class FakeSubscriber:
    def __init__(self):
        self.status_calls = 0

    async def get_status(self):
        self.status_calls += 1
        return {"ably_connected": False}


class FakeAccountManager:
    def __init__(
        self,
        *,
        state: SQLiteState,
        settings: RuntimeSettings,
        registry: AccountRegistry,
    ):
        self.state = state
        self.settings = settings
        self.registry = registry
        self.subscriber = FakeSubscriber()
        self.degraded_error = None
        self.catalog_refresh_calls = 0
        self.catalog_error: Exception | None = None
        self.save_error: Exception | None = None
        self._strategy_catalog: tuple[StrategyCatalogEntry, ...] = ()
        self._catalog_fetched = False
        self.gateway_max_age_seconds = 180.0
        self.gateway = GatewayStatus(
            state=ReadinessState.READY,
            message="IBKR Gateway connectivity and authentication are verified.",
            accounts=(ACCOUNT_ID,),
            checked_at=datetime.now(timezone.utc),
        )
        self.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.UNVERIFIED,
            message="Zehnlabs API-key access has not been verified.",
        )

    async def subscriber_status(self):
        return SimpleNamespace(ably_connected=False)

    def gateway_status(self) -> GatewayStatus:
        return self.gateway

    def begin_zehnlabs_refresh(self) -> bool:
        if self.zehnlabs_readiness.state == ReadinessState.CHECKING:
            return False
        self.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.CHECKING,
            message="Checking Zehnlabs API-key access.",
        )
        return True

    async def refresh_zehnlabs_readiness(self) -> None:
        self.catalog_refresh_calls += 1
        if self.catalog_error is not None:
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.UNAVAILABLE,
                message="Zehnlabs readiness could not be determined.",
            )
            return
        if not self.settings.zehnlabs_api_key.strip():
            self.zehnlabs_readiness = ExternalReadiness(
                state=ReadinessState.MISSING,
                message="Zehnlabs API key is missing.",
            )
            return
        self.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.READY,
            message="Zehnlabs API-key access is verified.",
        )
        self._strategy_catalog = (
            StrategyCatalogEntry(name="strategy-one", long_name="Strategy One"),
            StrategyCatalogEntry(name="strategy-two", long_name="Strategy Two"),
        )
        self._catalog_fetched = True

    def discovery_result(self) -> DiscoveryResult | None:
        accounts = self.gateway.accounts
        if not accounts or not self._catalog_fetched:
            return None
        return DiscoveryResult(
            accounts=accounts,
            strategies=self._strategy_catalog,
            replacement_sets=(),
        )

    def account_add_availability(self) -> AccountAddAvailability:
        discovery = self.discovery_result()
        if discovery is None:
            checking = self.zehnlabs_readiness.state == ReadinessState.CHECKING
            if checking:
                message = "Checking for accounts to add."
            elif self.gateway.checked_at is None:
                message = "Waiting for IBKR Gateway account discovery."
            else:
                message = (
                    "Account discovery is unavailable. The service will retry "
                    "automatically."
                )
            return AccountAddAvailability(
                enabled=False,
                checking=checking,
                message=message,
            )
        stored = {
            account.account_id
            for account in self.state.list_accounts(self.settings.trading_mode)
        }
        if not discovery.strategies:
            return AccountAddAvailability(
                enabled=False,
                checking=False,
                message="No Strategies are available to assign.",
            )
        enabled = bool(set(discovery.accounts) - stored)
        return AccountAddAvailability(
            enabled=enabled,
            checking=False,
            message=(
                "Accounts discovered through the Gateway are available to add."
                if enabled
                else "No accounts available to add."
            ),
        )

    async def refresh_strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        self.catalog_refresh_calls += 1
        if self.catalog_error is not None:
            raise self.catalog_error
        self._strategy_catalog = (
            StrategyCatalogEntry(name="strategy-one", long_name="Strategy One"),
            StrategyCatalogEntry(name="strategy-two", long_name="Strategy Two"),
        )
        self._catalog_fetched = True
        return self._strategy_catalog

    def strategy_catalog(self) -> tuple[StrategyCatalogEntry, ...]:
        return self._strategy_catalog

    async def save(self, accounts) -> AccountSaveResult:
        if self.save_error is not None:
            raise self.save_error
        candidate = list(accounts)
        self.state.replace_accounts(self.settings.trading_mode, candidate)
        self.registry.refresh(candidate, self.settings.trading_mode)
        return AccountSaveResult(accounts=tuple(candidate))

    async def import_yaml(self, document: str) -> AccountSaveResult:
        accounts = parse_accounts_yaml(document)
        self.state.replace_all_accounts(accounts)
        self.registry.refresh(accounts, self.settings.trading_mode)
        return AccountSaveResult(accounts=tuple(accounts))

    def export_yaml(self) -> str:
        return export_accounts_yaml(self.state.list_accounts())


class FakeExecutor:
    def __init__(self):
        self.accepting = True
        self.critical_storage_error = None
        self.broker_calls = 0
        self.place_calls = 0
        self.cancel_calls = 0
        self.execution_calls: list[tuple[str, tuple[RunStart, ...]]] = []
        self.postprocessed: list[AccountRunResult] = []
        self.running: set[str] = set()

    def try_accept(self, strategy: str) -> ExecutionDecision:
        if not self.accepting:
            return ExecutionDecision.STORAGE_UNAVAILABLE
        if strategy in self.running:
            return ExecutionDecision.BUSY
        self.running.add(strategy)
        return ExecutionDecision.ACCEPTED

    def release(self, strategy: str) -> None:
        self.running.discard(strategy)

    def build_starts(
        self,
        accounts,
        mode: RunMode,
        source: RunSource,
        *,
        batch_id: str | None = None,
        requested_at: str | None = None,
    ) -> list[RunStart]:
        return [
            RunStart(
                run_id=f"acceptance-{account.account_id}-{uuid4()}",
                batch_id=batch_id or str(uuid4()),
                account=account,
                trading_mode=account.type,
                run_mode=mode,
                source=source,
                requested_at=requested_at or utc_now_text(datetime.now(timezone.utc)),
            )
            for account in accounts
        ]

    def static_result(
        self,
        start: RunStart,
        outcome: RunOutcome,
        *,
        reason: FailureReason | None = None,
        error: str | None = None,
        execution_stage: ExecutionStage | None = None,
    ) -> AccountRunResult:
        finished_at = utc_now_text(datetime.now(timezone.utc))
        record = RunRecord(
            run_id=start.run_id,
            account_id=start.account.account_id,
            strategy_name=start.account.strategy_name,
            mode=start.run_mode,
            source=start.source,
            started_at=finished_at,
            finished_at=finished_at,
            outcome=outcome,
            failure_reason=reason,
            error_message=error,
            execution_stage=execution_stage,
        )
        return AccountRunResult(
            run_id=start.run_id,
            account_id=start.account.account_id,
            strategy_name=start.account.strategy_name,
            mode=start.run_mode,
            source=start.source,
            outcome=outcome,
            failure_reason=reason,
            error_message=error,
            record=record,
        )

    async def execute_reserved(
        self, strategy: str, starts: list[RunStart]
    ) -> list[AccountRunResult]:
        captured = tuple(starts)
        self.execution_calls.append((strategy, captured))
        self.broker_calls += 1
        if starts and starts[0].run_mode == RunMode.LIVE:
            self.place_calls += len(starts)
        return [
            self.static_result(
                start,
                (
                    RunOutcome.PREVIEWED
                    if start.run_mode == RunMode.PREVIEW
                    else RunOutcome.SUCCEEDED
                ),
            )
            for start in starts
        ]

    async def postprocess(
        self, result: AccountRunResult, *, retry_decision=None
    ) -> None:
        self.postprocessed.append(result)

    def record_storage_failure(self, _exc: BaseException) -> None:
        self.accepting = False

    def stop_accepting(self) -> None:
        self.accepting = False


class DashboardHarness:
    def __init__(
        self,
        *,
        trading_mode: str = "paper",
        include_account: bool = True,
        market_open: bool = True,
        railway_environment_id: str = "",
        zehnlabs_api_key: str = "",
    ):
        self.temp = tempfile.TemporaryDirectory()
        self.state = SQLiteState(Path(self.temp.name) / "state.db")
        self.state.initialize()
        self.settings = RuntimeSettings(
            trading_mode=trading_mode,
            dashboard_admin_password=PASSWORD,
            railway_environment_id=railway_environment_id,
            zehnlabs_api_key=zehnlabs_api_key,
        )
        self.account = AccountConfig(
            account_id=ACCOUNT_ID,
            type=trading_mode,
            enabled=True,
            strategy_name="strategy-one",
        )
        if include_account:
            self.state.replace_accounts(trading_mode, [self.account])
        self.registry = AccountRegistry.from_accounts(
            self.state.list_accounts(trading_mode), trading_mode
        )
        self.clock = FakeClock(market_open=market_open)
        self.executor = FakeExecutor()
        self.work = WorkManager(
            state=self.state,
            registry=self.registry,
            settings=self.settings,
            clock=self.clock,
            executor=self.executor,
        )
        self.accounts = FakeAccountManager(
            state=self.state,
            settings=self.settings,
            registry=self.registry,
        )
        self.application = RebalancerApplication(
            settings=self.settings,
            state=self.state,
            accounts=self.accounts,
            work=self.work,
            executor=self.executor,
        )
        self.auth = AuthenticationService(self.state, self.settings)
        self.web = create_web_app(self.application, self.auth)
        self.clients: list[TestClient] = []

    def client(self) -> TestClient:
        client = TestClient(self.web, base_url=ORIGIN)
        self.clients.append(client)
        return client

    def login(self, client: TestClient | None = None) -> tuple[TestClient, str]:
        active = client or self.client()
        login = active.get("/login")
        response = active.post(
            "/login",
            data={
                "username": "admin",
                "password": PASSWORD,
                "csrf_token": _hidden(login, "csrf_token"),
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        if response.status_code != 303:
            raise AssertionError(response.text)
        page = active.get("/accounts")
        return active, _hidden(page, "csrf_token")

    def record_successful_preview(
        self,
        account: AccountConfig | None = None,
        *,
        run_id: str | None = None,
        requested_at: datetime | None = None,
    ) -> str:
        selected = account or self.account
        requested = requested_at or (self.clock.now() + timedelta(seconds=1))
        started = utc_now_text(requested)
        finished = utc_now_text(requested + timedelta(seconds=1))
        selected_run_id = run_id or f"acceptance-preview-{selected.account_id}"
        start = RunStart(
            run_id=selected_run_id,
            batch_id="acceptance-preview-batch",
            account=selected,
            trading_mode=selected.type,
            run_mode=RunMode.PREVIEW,
            source=RunSource.INITIAL,
            requested_at=started,
        )
        self.state.start_runs([start])
        record = RunRecord(
            run_id=selected_run_id,
            account_id=selected.account_id,
            strategy_name=selected.strategy_name,
            mode=RunMode.PREVIEW,
            source=RunSource.INITIAL,
            started_at=started,
            finished_at=finished,
            outcome=RunOutcome.PREVIEWED,
        )
        self.state.finish_run(
            AccountRunResult(
                run_id=selected_run_id,
                account_id=selected.account_id,
                strategy_name=selected.strategy_name,
                mode=RunMode.PREVIEW,
                source=RunSource.INITIAL,
                outcome=RunOutcome.PREVIEWED,
                record=record,
            )
        )
        return selected_run_id

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.temp.cleanup()


class DashboardRouteAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.harness = DashboardHarness()

    def tearDown(self):
        self.harness.close()

    def test_route_authentication_and_method_contract(self):
        client = self.harness.client()
        self.assertEqual(client.get("/healthz").status_code, 200)
        self.assertEqual(client.get("/login").status_code, 200)

        protected_gets = (
            "/",
            "/readiness",
            "/onboarding",
            "/accounts",
            "/accounts/add",
            "/accounts/add-action",
            f"/accounts/{ACCOUNT_ID}/preview",
            f"/accounts/{ACCOUNT_ID}/rebalance",
            f"/accounts/{ACCOUNT_ID}/schedule",
            f"/accounts/{ACCOUNT_ID}/remove",
            f"/accounts/{ACCOUNT_ID}/edit",
            f"/accounts/{ACCOUNT_ID}/view",
            f"/accounts/{ACCOUNT_ID}/activity",
            f"/accounts/{ACCOUNT_ID}/runs",
            "/accounts/export",
            "/work/not-a-work-id",
            "/runs/not-a-run-id",
        )
        for path in protected_gets:
            with self.subTest(path=path):
                response = client.get(path, follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/login")

        protected_posts = (
            "/logout",
            "/onboarding/save",
            "/onboarding/preview",
            "/onboarding/finish",
            "/accounts/save",
            "/accounts/import",
            f"/accounts/{ACCOUNT_ID}/remove",
            f"/accounts/{ACCOUNT_ID}/preview",
            f"/accounts/{ACCOUNT_ID}/rebalance",
            f"/accounts/{ACCOUNT_ID}/schedule",
            "/work/not-a-work-id/cancel",
        )
        for path in protected_posts:
            with self.subTest(path=path):
                self.assertEqual(client.post(path, follow_redirects=False).status_code, 403)

        self.harness.login(client)
        for method, path in (
            ("GET", "/logout"),
            ("POST", "/healthz"),
            ("POST", "/accounts"),
            ("POST", f"/accounts/{ACCOUNT_ID}/view"),
            ("POST", f"/accounts/{ACCOUNT_ID}/runs"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(client.request(method, path).status_code, 405)

        for removed_path in (
            "/onboarding/discover",
            "/accounts/discover",
            "/work",
            "/runs",
            "/work/submissions/not-a-submission-id",
        ):
            with self.subTest(removed_path=removed_path):
                self.assertEqual(client.get(removed_path).status_code, 404)

    def test_authenticated_html_security_headers_and_no_cors(self):
        client, _ = self.harness.login()
        response = client.get("/accounts", headers={"Origin": "https://attacker.invalid"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertEqual(response.headers["referrer-policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertIn("camera=()", response.headers["permissions-policy"])
        self.assertNotIn("access-control-allow-origin", response.headers)
        status = client.get("/")
        self.assertIn("Gateway", status.text)
        self.assertIn("Zehnlabs", status.text)
        self.assertIn("Strategy signals", status.text)
        self.assertNotIn("Ably", status.text)
        self.assertIn("New requests can be submitted", status.text)
        self.assertNotIn("Submissions are available", status.text)

    def test_successful_login_refreshes_only_zehnlabs_readiness(self):
        self.harness.login()

        self.assertEqual(self.harness.accounts.catalog_refresh_calls, 1)

    def test_failed_login_does_not_refresh_external_readiness(self):
        client = self.harness.client()
        login = client.get("/login")

        response = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "wrong-password",
                "csrf_token": _hidden(login, "csrf_token"),
            },
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.harness.accounts.catalog_refresh_calls, 0)

    def test_readiness_refresh_failure_does_not_block_successful_login(self):
        self.harness.accounts.catalog_error = RuntimeError("synthetic outage")

        client, _ = self.harness.login()

        self.assertEqual(self.harness.accounts.catalog_refresh_calls, 1)
        self.assertEqual(client.get("/").status_code, 200)
        accounts = client.get("/accounts")
        self.assertIn(
            '<button type="button" aria-describedby="account-add-message" disabled>Add</button>',
            accounts.text,
        )
        self.assertIn(
            '<p id="account-add-message" class="small muted">'
            'Account discovery is unavailable. The service will retry automatically.</p>',
            accounts.text,
        )

    def test_discovery_result_disables_add_when_every_account_is_saved(self):
        self.harness.close()
        self.harness = DashboardHarness(zehnlabs_api_key="synthetic-key")
        client, _ = self.harness.login()

        accounts = client.get("/accounts")

        self.assertEqual(self.harness.accounts.catalog_refresh_calls, 1)
        self.assertIn('title="No accounts available to add."', accounts.text)
        self.assertRegex(
            accounts.text,
            r'<div class="page-header__actions">\s*<div id="account-add-control">\s*<span[^>]*>\s*'
            r'<button type="button" aria-describedby="account-add-message" disabled>Add</button>\s*</span>\s*'
            r'</div>\s*</div>\s*</div>\s*<div id="account-add-status"[^>]*aria-live="polite"[^>]*>\s*'
            r'<p id="account-add-message" class="small muted">No accounts available to add\.</p>'
            r'(?s:.*?)<div class="account-list">',
        )

        self.harness.state.replace_accounts("paper", [])
        accounts = client.get("/accounts")
        self.assertNotIn('id="account-add-message"', accounts.text)
        self.assertIn('href="/accounts/add">Add</a>', accounts.text)

    def test_overview_and_add_use_only_the_cached_gateway_discovery_result(self):
        self.harness.close()
        self.harness = DashboardHarness(
            include_account=False,
            zehnlabs_api_key="synthetic-key",
        )
        client, _ = self.harness.login()
        catalog_calls = self.harness.accounts.catalog_refresh_calls

        overview = client.get("/")
        accounts = client.get("/accounts")
        add = client.get("/accounts/add")

        self.assertIn('<a class="button" href="/accounts">Add accounts</a>', overview.text)
        self.assertIn('<span class="metric-card__label">Activity</span>', overview.text)
        self.assertNotIn("/accounts/discover", overview.text)
        self.assertIn('href="/accounts/add">Add</a>', accounts.text)
        self.assertEqual(add.status_code, 200)
        self.assertIn('<button type="submit">Save</button>', add.text)
        self.assertEqual(self.harness.accounts.catalog_refresh_calls, catalog_calls)

    def test_accounts_add_action_updates_when_discovery_result_finishes(self):
        self.harness.close()
        self.harness = DashboardHarness(
            include_account=False,
            zehnlabs_api_key="synthetic-key",
        )
        client, _ = self.harness.login()
        self.harness.accounts._catalog_fetched = False
        self.harness.accounts.begin_zehnlabs_refresh()

        checking = client.get("/accounts")
        self.assertIn('data-checking="true"', checking.text)
        self.assertIn(
            '<button type="button" aria-describedby="account-add-message" disabled>Add</button>',
            checking.text,
        )
        self.assertIn("/static/fragment_poll.js?v=", checking.text)
        self.assertIn(
            '<p id="account-add-message" class="small muted">Checking for accounts to add.</p>',
            checking.text,
        )

        asyncio.run(self.harness.accounts.refresh_zehnlabs_readiness())
        available = client.get("/accounts/add-action")

        self.assertIn('data-checking="false"', available.text)
        self.assertIn('href="/accounts/add">Add</a>', available.text)
        self.assertIn('id="account-add-status"', available.text)
        self.assertIn('id="account-add-control"', available.text)
        self.assertNotIn('<h1>', available.text)
        self.assertIn('class="visually-hidden">Accounts discovered through the Gateway are available to add.', available.text)
        self.assertNotIn('id="account-add-message"', available.text)

        self.harness.accounts._strategy_catalog = ()
        unavailable = client.get("/accounts/add-action")
        self.assertIn(
            '<p id="account-add-message" class="small muted">No Strategies are available to assign.</p>',
            unavailable.text,
        )

    def test_readiness_states_are_specific_and_safe(self):
        # The Gateway cache is aged out by wall-clock time, so refresh the sample
        # immediately before rendering to keep a slow run deterministic.
        self.harness.accounts.gateway = self.harness.accounts.gateway.model_copy(
            update={"checked_at": datetime.now(timezone.utc)}
        )
        client, _ = self.harness.login()
        initial = client.get("/")
        self.assertIn('data-status="ready"', initial.text)
        self.assertIn('data-status="unverified"', initial.text)
        self.assertIn("Zehnlabs API key is missing", initial.text)

        self.harness.accounts.gateway = GatewayStatus(
            state=ReadinessState.UNAVAILABLE,
            message="IBKR Gateway is unreachable or unauthenticated.",
            accounts=(ACCOUNT_ID,),
            checked_at=datetime.now(timezone.utc),
        )
        self.harness.accounts.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.REJECTED,
            message="Zehnlabs rejected the configured API key.",
        )
        self.harness.accounts.degraded_error = (
            "Signal subscriptions are unavailable. The service will retry automatically."
        )
        response = client.get("/")
        self.assertNotIn('data-status="unavailable"', response.text)
        self.assertNotIn('data-status="rejected"', response.text)
        self.assertEqual(response.text.count('data-status="disconnected"'), 1)
        self.assertIn('data-status="unverified"', response.text)
        self.assertGreaterEqual(response.text.count('data-status="unknown"'), 1)
        self.assertIn("unreachable or unauthenticated", response.text)
        self.assertIn("configured API key", response.text)
        self.assertNotIn("upstream-secret", response.text)
        self.assertNotIn("SELECT *", response.text)

    def test_stale_gateway_status_is_disconnected(self):
        client, _ = self.harness.login()
        self.harness.accounts.gateway = GatewayStatus(
            state=ReadinessState.READY,
            message="IBKR Gateway connectivity and authentication are verified.",
            accounts=(ACCOUNT_ID,),
            checked_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )

        response = client.get("/")

        self.assertIn('data-status="disconnected"', response.text)
        self.assertIn("Gateway status is stale", response.text)

    def test_readiness_checking_fragment_updates_to_terminal_display_states(self):
        client, _ = self.harness.login()
        self.harness.accounts.begin_zehnlabs_refresh()

        checking = client.get("/")

        self.assertIn('data-checking="true"', checking.text)
        self.assertEqual(checking.text.count('data-status="checking"'), 1)
        self.assertIn('data-poll-interval="60000"', checking.text)
        self.assertIn("/static/fragment_poll.js?v=", checking.text)

        self.harness.accounts.zehnlabs_readiness = ExternalReadiness(
            state=ReadinessState.UNAVAILABLE,
            message="Zehnlabs connectivity could not be verified.",
        )
        terminal = client.get("/readiness")

        self.assertIn('data-checking="false"', terminal.text)
        self.assertIn('data-status="ready"', terminal.text)
        self.assertIn('data-status="unknown"', terminal.text)
        self.assertNotIn('data-status="unavailable"', terminal.text)

    def test_notification_settings_require_authentication_and_csrf(self):
        anonymous_client = self.harness.client()
        unauthenticated = anonymous_client.get("/notifications", follow_redirects=False)
        self.assertEqual(unauthenticated.status_code, 303)
        self.assertEqual(unauthenticated.headers["Location"], "/login")
        data = {"enabled": "on", "provider": "ntfy", "topic": "synthetic-test-topic"}
        self.assertEqual(
            anonymous_client.post("/notifications", data=data, headers={"Origin": ORIGIN}).status_code,
            403,
        )
        client, csrf = self.harness.login()
        self.assertEqual(
            client.post("/notifications", data=data, headers={"Origin": ORIGIN}).status_code,
            403,
        )
        self.assertEqual(
            client.post(
                "/notifications",
                data={**data, "csrf_token": csrf},
                headers={"Origin": "https://other.example.test"},
            ).status_code,
            403,
        )
        self.assertFalse(self.harness.application.notification_settings().enabled)

    def test_notification_save_is_rejected_after_shutdown_begins(self):
        settings = NotificationSettings(enabled=True, destination="synthetic-saved-topic")
        self.harness.state.save_notification_settings(settings)
        client, csrf = self.harness.login()
        self.harness.application.stop_accepting()

        response = client.post(
            "/notifications",
            data={
                "csrf_token": csrf,
                "provider": "ntfy",
                "topic": "synthetic-replacement-topic",
            },
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn("Notification settings could not be saved.", response.text)
        self.assertEqual(self.harness.state.get_notification_settings(), settings)

    def test_ntfy_settings_show_saved_topic_on_authenticated_form_only(self):
        client, _ = self.harness.login()
        overview = client.get("/")
        self.assertIn('href="/notifications"', overview.text)
        self.assertIn("Notifications are disabled.", overview.text)
        settings_page = client.get("/notifications")
        self.assertEqual(settings_page.status_code, 200)
        self.assertIn("<h1>Notification settings</h1>", settings_page.text)
        self.assertIn('<h2 id="notification-guide-title">How notifications work</h2>', settings_page.text)
        self.assertIn('href="https://ntfy.sh/"', settings_page.text)
        self.assertIn("https://:ACCESS_TOKEN@ntfy.sh/TOPIC", settings_page.text)
        topic = "synthetic-private-topic"
        response = client.post(
            "/notifications",
            data={
                "csrf_token": _hidden(settings_page, "csrf_token"),
                "enabled": "on",
                "provider": "ntfy",
                "topic": topic,
                "post_url": "irrelevant webhook value",
                "post_format": "irrelevant-format",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Notification settings saved.", response.text)
        settings = self.harness.application.notification_settings()
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.provider, NotificationProvider.NTFY)
        self.assertEqual(settings.destination, topic)
        self.assertEqual(settings.post_format, NotificationPostFormat.TEXT)

        overview = client.get("/")
        self.assertIn(
            'class="status-badge status-badge--success" data-status="configured"',
            overview.text,
        )
        settings_page = client.get("/notifications")
        self.assertEqual(settings_page.headers["Cache-Control"], "no-store")
        for page in (response, settings_page):
            self.assertIn(f'name="topic" value="{topic}"', page.text)
        anonymous = self.harness.client().get("/notifications", follow_redirects=False)
        self.assertEqual(anonymous.status_code, 303)
        for page in (overview, client.get("/readiness"), anonymous):
            self.assertNotIn(topic, page.text)

    def test_webhook_settings_keep_private_url_when_only_format_or_enabled_changes(self):
        client, csrf = self.harness.login()
        private_url = "https://hooks.example.test/run?token=synthetic-private-token"
        form = {"csrf_token": csrf, "provider": "webhook", "enabled": "on"}
        response = client.post(
            "/notifications",
            data={**form, "post_url": private_url, "post_format": "json"},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("A webhook URL is saved.", response.text)
        self.assertRegex(response.text, r'<option value="json"\s+selected>')
        self.assertNotIn("synthetic-private-token", response.text)
        self.assertNotIn("synthetic-private-token", client.get("/notifications").text)
        settings = self.harness.application.notification_settings()
        self.assertEqual(settings.provider, NotificationProvider.WEBHOOK)
        self.assertEqual(settings.destination, private_url)
        self.assertEqual(settings.post_format, NotificationPostFormat.JSON)

        disabled = client.post(
            "/notifications",
            data={**form, "enabled": "", "post_url": "", "post_format": "text"},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertIn("Notifications are disabled.", client.get("/").text)
        settings = self.harness.application.notification_settings()
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.destination, private_url)
        self.assertEqual(settings.post_format, NotificationPostFormat.TEXT)

        enabled = client.post("/notifications", data=form, headers={"Origin": ORIGIN})
        self.assertEqual(enabled.status_code, 200)
        settings = self.harness.application.notification_settings()
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.destination, private_url)
        self.assertEqual(settings.post_format, NotificationPostFormat.TEXT)

    def test_invalid_notification_settings_do_not_persist_or_disclose_input(self):
        client, csrf = self.harness.login()
        sentinels = {
            "topic": "synthetic/invalid-topic",
            "post_url": "https://hooks.example.test/run%zz?token=synthetic-secret%",
            "provider": "synthetic-invalid-provider",
            "post_format": "synthetic-invalid-format",
        }
        cases = (
            ("topic", {"provider": "ntfy"}),
            ("topic", {"provider": "ntfy", "topic": sentinels["topic"]}),
            ("post_url", {"provider": "webhook"}),
            ("post_url", {"provider": "webhook", "post_url": sentinels["post_url"]}),
            ("provider", {"provider": sentinels["provider"]}),
            ("post_format", {"provider": "webhook", "post_format": sentinels["post_format"]}),
        )
        original = self.harness.application.notification_settings()
        for error_field, invalid_fields in cases:
            with self.subTest(fields=invalid_fields):
                response = client.post(
                    "/notifications",
                    data={"csrf_token": csrf, "enabled": "on", **invalid_fields},
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn("Check your notification settings", response.text)
                suffix = error_field.replace("_", "-")
                error_id = f"notification-{suffix}-error"
                control_id = (
                    "notifications-provider-ntfy"
                    if error_field == "provider"
                    else f"notification-{suffix}"
                )
                self.assertIn(f'<li><a href="#{control_id}">', response.text)
                self.assertIn(f'<p id="{error_id}" class="field-error">', response.text)
                self.assertRegex(
                    response.text,
                    rf'<(?:input|select) id="{control_id}"[^>]*aria-invalid="true"'
                    rf'[^>]*aria-describedby="[^"]*{error_id}[^"]*"',
                )
                for sentinel in sentinels.values():
                    self.assertNotIn(sentinel, response.text)
                self.assertEqual(self.harness.application.notification_settings(), original)

    def test_get_routes_do_not_mutate_domain_state_or_call_broker(self):
        preview = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.PREVIEW, "purity-preview-token"
        ).item
        rebalance = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "purity-rebalance-token"
        ).item
        run_id = self.harness.record_successful_preview()
        before_notifications = NotificationSettings(
            enabled=True,
            provider=NotificationProvider.WEBHOOK,
            destination="https://hooks.example.test/purity",
            post_format=NotificationPostFormat.JSON,
        )
        self.harness.state.save_notification_settings(before_notifications)
        client, _ = self.harness.login()

        before_accounts = [row.model_dump() for row in self.harness.state.list_accounts()]
        before_work = [row.model_dump() for row in self.harness.state.list_work_items(limit=200)]
        before_runs = [row.model_dump() for row in self.harness.state.list_runs(limit=200)]
        before_broker_calls = self.harness.executor.broker_calls

        paths = (
            "/",
            "/readiness",
            "/notifications",
            "/onboarding",
            "/accounts",
            "/accounts/add-action",
            f"/accounts/{ACCOUNT_ID}/preview",
            f"/accounts/{ACCOUNT_ID}/rebalance",
            f"/accounts/{ACCOUNT_ID}/schedule",
            f"/accounts/{ACCOUNT_ID}/edit",
            f"/accounts/{ACCOUNT_ID}/view",
            f"/accounts/{ACCOUNT_ID}/activity",
            f"/accounts/{ACCOUNT_ID}/runs",
            "/accounts/export",
            f"/work/{preview.work_id}",
            f"/work/{rebalance.work_id}",
            f"/runs/{run_id}",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 200)

        self.assertEqual(
            [row.model_dump() for row in self.harness.state.list_accounts()], before_accounts
        )
        self.assertEqual(
            [row.model_dump() for row in self.harness.state.list_work_items(limit=200)],
            before_work,
        )
        self.assertEqual(
            [row.model_dump() for row in self.harness.state.list_runs(limit=200)], before_runs
        )
        self.assertEqual(self.harness.state.get_notification_settings(), before_notifications)
        self.assertEqual(self.harness.executor.broker_calls, before_broker_calls)

    def test_edit_opens_locally_without_gateway_discovery(self):
        client, _ = self.harness.login()
        self.harness.accounts.catalog_error = ReadinessError("synthetic outage")

        edit = client.get(f"/accounts/{ACCOUNT_ID}/edit")

        self.assertEqual(edit.status_code, 200)
        self.assertIn('<button type="submit">Save</button>', edit.text)
        self.assertIn("Strategy One", edit.text)
        self.assertNotIn(f"/accounts/{ACCOUNT_ID}/preview", edit.text)

    def test_edit_can_change_to_another_available_strategy(self):
        client, csrf_token = self.harness.login()

        edit = client.get(f"/accounts/{ACCOUNT_ID}/edit")
        saved = client.post(
            "/accounts/save",
            data={
                "csrf_token": csrf_token,
                "editable_account_id": ACCOUNT_ID,
                f"strategy_{ACCOUNT_ID}": "strategy-two",
                f"replacement_{ACCOUNT_ID}": "",
                f"enabled_{ACCOUNT_ID}": "on",
            },
            headers={"Origin": ORIGIN},
        )

        self.assertIn('value="strategy-two"', edit.text)
        # One catalog read after login and one from the Edit view.
        self.assertEqual(self.harness.accounts.catalog_refresh_calls, 2)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(
            self.harness.state.list_accounts("paper")[0].strategy_name,
            "strategy-two",
        )

    def test_add_is_disabled_when_login_finds_no_new_accounts(self):
        self.harness.close()
        self.harness = DashboardHarness(zehnlabs_api_key="synthetic-key")
        client, _ = self.harness.login()

        accounts = client.get("/accounts")

        self.assertIn(
            '<p id="account-add-message" class="small muted">No accounts available to add.</p>',
            accounts.text,
        )
        self.assertIn(
            '<button type="button" aria-describedby="account-add-message" disabled>Add</button>',
            accounts.text,
        )

    def test_cross_session_csrf_and_cross_origin_posts_create_no_work(self):
        first, first_csrf = self.harness.login()
        second, _ = self.harness.login()

        response = second.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": first_csrf, "request_token": "cross-session-token"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)

        response = first.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": first_csrf, "request_token": "cross-origin-token"},
            headers={"Origin": "https://attacker.invalid"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

    def test_onboarding_requires_accounts_and_a_current_successful_preview(self):
        client, csrf_token = self.harness.login()
        blocked = client.post(
            "/onboarding/finish",
            data={"csrf_token": csrf_token, "request_token": "finish-before-preview"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

        self.harness.record_successful_preview()
        csrf_token = _hidden(client.get("/onboarding"), "csrf_token")
        accepted = client.post(
            "/onboarding/finish",
            data={"csrf_token": csrf_token, "request_token": "finish-after-preview"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertIn("Setup complete.", accepted.text)
        work = self.harness.state.list_work_items(limit=200)
        self.assertEqual(len(work), 1)
        self.assertEqual(work[0].action, WorkAction.REBALANCE)
        self.assertEqual(work[0].source, WorkSource.INITIAL)

        empty = DashboardHarness(include_account=False)
        try:
            empty_client, empty_csrf = empty.login()
            response = empty_client.post(
                "/onboarding/finish",
                data={"csrf_token": empty_csrf, "request_token": "empty-onboarding"},
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(empty.state.list_work_items(limit=200), [])
        finally:
            empty.close()

    def test_onboarding_redirects_to_account_management(self):
        client, _csrf_token = self.harness.login()
        response = client.get("/onboarding", follow_redirects=False)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/accounts")

    def test_duplicate_submission_is_idempotent_or_links_to_existing_receipt(self):
        client, csrf_token = self.harness.login()
        first_confirmation = client.get(f"/accounts/{ACCOUNT_ID}/preview")
        second_confirmation = client.get(f"/accounts/{ACCOUNT_ID}/preview")
        first_token = _hidden(first_confirmation, "request_token")
        second_token = _hidden(second_confirmation, "request_token")
        self.assertNotEqual(first_token, second_token)

        first = client.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": csrf_token, "request_token": first_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(first.status_code, 303)
        receipt = first.headers["location"]

        replay = client.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": csrf_token, "request_token": first_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(replay.status_code, 303)
        self.assertEqual(replay.headers["location"], receipt)

        conflict = client.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": csrf_token, "request_token": second_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertIn(receipt, conflict.text)
        self.assertEqual(len(self.harness.state.list_work_items(limit=200)), 1)
        asyncio.run(self.harness.work.dispatch_due())
        self.assertEqual(len(self.harness.executor.execution_calls), 1)
        self.assertEqual(self.harness.executor.place_calls, 0)
        self.assertEqual(self.harness.executor.cancel_calls, 0)

    def test_closed_market_rebalance_confirmation_and_receipt_are_scheduled(self):
        closed = DashboardHarness(market_open=False)
        try:
            client, csrf_token = closed.login()
            confirmation = client.get(f"/accounts/{ACCOUNT_ID}/rebalance")
            expected_time = format_dashboard_time(
                closed.clock.next_scheduled_run(closed.clock.now())
            )
            self.assertIn(expected_time, confirmation.text)
            self.assertIn("next market open", confirmation.text)
            self.assertIn(
                "Rebalance will run at the the execution time shown below.",
                confirmation.text,
            )
            self.assertEqual(confirmation.text.count("America/New_York"), 1)
            submitted = client.post(
                f"/accounts/{ACCOUNT_ID}/rebalance",
                data={
                    "csrf_token": csrf_token,
                    "request_token": _hidden(confirmation, "request_token"),
                },
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(submitted.status_code, 303)
            item = closed.state.list_work_items(limit=1)[0]
            self.assertEqual(item.source, WorkSource.SCHEDULED)
            receipt = client.get(submitted.headers["location"])
            self.assertIn("Scheduled time", receipt.text)
            self.assertIn(expected_time, receipt.text)
            self.assertIn("next market open", receipt.text)
        finally:
            closed.close()

    def test_preview_and_rebalance_coexist_with_durable_cancellation_receipt(self):
        client, csrf_token = self.harness.login()
        preview_token = _hidden(
            client.get(f"/accounts/{ACCOUNT_ID}/preview"), "request_token"
        )
        rebalance_token = _hidden(
            client.get(f"/accounts/{ACCOUNT_ID}/rebalance"), "request_token"
        )
        preview = client.post(
            f"/accounts/{ACCOUNT_ID}/preview",
            data={"csrf_token": csrf_token, "request_token": preview_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        rebalance = client.post(
            f"/accounts/{ACCOUNT_ID}/rebalance",
            data={"csrf_token": csrf_token, "request_token": rebalance_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual((preview.status_code, rebalance.status_code), (303, 303))
        outstanding = self.harness.state.list_work_items(limit=200)
        self.assertEqual({item.action for item in outstanding}, {WorkAction.PREVIEW, WorkAction.REBALANCE})

        rebalance_id = rebalance.headers["location"].rsplit("/", 1)[-1]
        receipt = client.get(f"/work/{rebalance_id}")
        self.assertIn(ACCOUNT_ID, receipt.text)
        self.assertIn("rebalance", receipt.text)
        self.assertIn("pending", receipt.text)
        self.assertIn("Cancel rebalance", receipt.text)
        self.assertNotIn("Refresh status", receipt.text)
        self.assertNotIn("Work Item", receipt.text)

        cancelled = client.post(
            f"/work/{rebalance_id}/cancel",
            data={"csrf_token": csrf_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(cancelled.status_code, 303)
        stored = self.harness.state.get_work_item(rebalance_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.status, WorkStatus.CANCELLED)
        self.assertIn("No already-sent broker order was cancelled", stored.message or "")
        self.assertIn(
            "No already-sent broker order was cancelled",
            client.get(f"/work/{rebalance_id}").text,
        )
        self.assertEqual(self.harness.executor.broker_calls, 0)

    def test_queue_holds_current_actions_and_activity_pages_history(self):
        for index in range(205):
            token = f"historical-action-{index}"
            item = WorkItem(
                work_id=token,
                submission_id=f"submission-{index}",
                account_id=ACCOUNT_ID,
                action=WorkAction.PREVIEW,
                source=WorkSource.DASHBOARD,
                status=WorkStatus.PENDING,
                execute_at=f"2026-01-{(index % 28) + 1:02d}T15:00:00.000000Z",
                request_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                created_at=f"2026-01-{(index % 28) + 1:02d}T14:00:00.000000Z",
            )
            self.harness.state.create_work_item(item)
            self.harness.state.cancel_work_item(item.work_id, "Historical action")

        pending = self.harness.application.submit_work(
            ACCOUNT_ID,
            WorkAction.PREVIEW,
            "current-pending-action",
        ).item
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertIn('<section class="section" aria-labelledby="account-queue-title">', view)
        self.assertIn('<h2 id="account-queue-title">Queue</h2>', view)
        self.assertIn("Actions waiting to run or running now.", view)
        queue, activity = view.split('id="account-queue-title"', 1)[1].split(
            'id="account-activity-title"', 1
        )
        self.assertIn(pending.work_id, queue)
        self.assertNotIn(pending.work_id, activity)

        first = client.get(f"/accounts/{ACCOUNT_ID}/activity")
        self.assertEqual(first.status_code, 200)
        self.assertNotIn(pending.work_id, first.text)
        self.assertNotIn("Current", first.text)
        self.assertEqual(first.text.count("historical-action-"), 50)
        self.assertIn("Next", first.text)
        self.assertNotIn(">Previous<", first.text)

        second = client.get(f"/accounts/{ACCOUNT_ID}/activity?page=2")
        self.assertEqual(second.text.count("historical-action-"), 50)
        self.assertIn(">Previous<", second.text)

        last = client.get(f"/accounts/{ACCOUNT_ID}/activity?page=5")
        self.assertEqual(last.text.count("historical-action-"), 5)
        self.assertNotIn(">Next<", last.text)

        self.assertEqual(
            client.get(f"/accounts/{ACCOUNT_ID}/activity?page=not-a-number").status_code, 200
        )

    def test_navigation_no_longer_exposes_global_history_pages(self):
        client, _csrf = self.harness.login()
        overview = client.get("/")
        self.assertNotIn('<a href="/work"', overview.text)
        self.assertNotIn('<a href="/runs"', overview.text)
        self.assertNotIn("View all runs", overview.text)

        accounts = client.get("/accounts")
        self.assertIn(f'href="/accounts/{ACCOUNT_ID}/view">Details</a>', accounts.text)

    def test_view_more_appears_only_past_the_preview_cap_or_window(self):
        for index in range(10):
            self.harness.record_successful_preview(run_id=f"recent-{index}")
        client, _ = self.harness.login()

        self.assertEqual(client.get(f"/accounts/{ACCOUNT_ID}/view").text.count(">View more</a>"), 0)

        self.harness.record_successful_preview(run_id="recent-10")
        capped = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertEqual(capped.count(">View more</a>"), 1)
        self.assertIn(f'aria-label="View more runs for account {ACCOUNT_ID}"', capped)

    def test_activity_preview_includes_the_newest_record_regardless_of_age(self):
        old = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "window-old"
        ).item
        self.harness.state.cancel_work_item(
            old.work_id, "old", now=datetime.now(timezone.utc) - timedelta(days=8)
        )
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertIn(old.work_id, view)
        self.assertNotIn(f'aria-label="View more activity for account {ACCOUNT_ID}"', view)

        history = client.get(f"/accounts/{ACCOUNT_ID}/activity").text
        self.assertIn(old.work_id, history)
        self.assertIn('<th scope="col">Time</th>', history)
        self.assertIn('<th scope="col">Details</th>', history)
        self.assertIn('<span class="visually-hidden">Trigger: </span>Requested by you', history)
        self.assertIn('<span class="visually-hidden">Action: </span>Rebalance', history)

        recent = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.PREVIEW, "window-recent"
        ).item
        self.harness.state.cancel_work_item(recent.work_id, "recent")
        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertIn(recent.work_id, view)
        # The window now ends at the newest record, so the eight-day-old one is
        # outside it and the full history is one click away.
        self.assertNotIn(old.work_id, view)
        self.assertIn(f'aria-label="View more activity for account {ACCOUNT_ID}"', view)

    def test_activity_preview_window_ends_at_the_newest_record(self):
        now = datetime.now(timezone.utc)
        old = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "anchor-old"
        ).item
        self.harness.state.cancel_work_item(
            old.work_id, "old", now=now - timedelta(days=60)
        )
        recent = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.PREVIEW, "anchor-recent"
        ).item
        self.harness.state.cancel_work_item(
            recent.work_id, "recent", now=now - timedelta(days=2)
        )
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertIn(recent.work_id, view)
        self.assertNotIn(old.work_id, view)
        self.assertIn(f'aria-label="View more activity for account {ACCOUNT_ID}"', view)

    def test_history_pages_cover_every_record_without_duplicates(self):
        now = datetime.now(timezone.utc)
        for index in range(51):
            token = f"page-activity-{index:03d}"
            self.harness.state.create_work_item(
                WorkItem(
                    work_id=token,
                    submission_id=f"sub-{token}",
                    account_id=ACCOUNT_ID,
                    action=WorkAction.PREVIEW,
                    source=WorkSource.DASHBOARD,
                    status=WorkStatus.PENDING,
                    execute_at=utc_now_text(now - timedelta(days=1)),
                    request_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    created_at=utc_now_text(now - timedelta(days=1)),
                )
            )
            self.harness.state.cancel_work_item(
                token, "done", now=now - timedelta(days=1)
            )
            self.harness.record_successful_preview(
                run_id=f"page-run-{index:03d}",
                requested_at=now - timedelta(days=1, seconds=index),
            )
        client, _ = self.harness.login()

        activity_ids: list[str] = []
        run_ids: list[str] = []
        for page in (1, 2):
            activity_ids.extend(
                re.findall(
                    r'href="/work/([^"]+)"',
                    client.get(f"/accounts/{ACCOUNT_ID}/activity?page={page}").text,
                )
            )
            run_ids.extend(
                re.findall(
                    r'href="/runs/([^"]+)"',
                    client.get(f"/accounts/{ACCOUNT_ID}/runs?page={page}").text,
                )
            )

        self.assertEqual((len(activity_ids), len(set(activity_ids))), (51, 51))
        self.assertEqual((len(run_ids), len(set(run_ids))), (51, 51))

    def test_account_view_caps_the_window_and_labels_time(self):
        now = datetime.now(timezone.utc)
        for index in range(11):
            token = f"cap-{index:02d}"
            self.harness.state.create_work_item(
                WorkItem(
                    work_id=token,
                    submission_id=f"sub-{token}",
                    account_id=ACCOUNT_ID,
                    action=WorkAction.PREVIEW,
                    source=WorkSource.DASHBOARD,
                    status=WorkStatus.PENDING,
                    execute_at=utc_now_text(now - timedelta(hours=index + 1)),
                    request_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    created_at=utc_now_text(now - timedelta(hours=index + 1)),
                )
            )
            self.harness.state.cancel_work_item(
                token, "done", now=now - timedelta(hours=index + 1)
            )
        self.harness.record_successful_preview(
            run_id="only-old-run", requested_at=now - timedelta(days=10)
        )
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text

        self.assertIn('<th scope="col">Time</th>', view)
        self.assertEqual(view.count('href="/work/'), 10)
        self.assertIn('aria-label="View more activity for account', view)
        # The ten-day-old run is the newest run, so it is inside the window.
        self.assertIn('href="/runs/only-old-run"', view)
        self.assertNotIn('aria-label="View more runs for account', view)

    def test_account_view_groups_history_and_renders_two_line_details(self):
        self.harness.record_successful_preview(run_id="layout-run")
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text

        self.assertIn('class="history-grid"', view)
        self.assertIn('class="data-table data-table--compact"', view)
        self.assertIn(
            '<span class="table-primary"><span class="visually-hidden">Source: </span>'
            'Initial setup</span><span class="table-secondary">'
            '<span class="visually-hidden">Type: </span>Preview</span>',
            view,
        )
        self.assertIn('<th scope="col">Requested</th>', view)
        self.assertIn('<th scope="col">Outcome</th>', view)
        self.assertIn('<div class="account-page">', view)
        self.assertNotIn('<span class="table-secondary mono">', view)
        self.assertNotIn("layout-run</span>", view)

    def test_work_detail_badge_is_not_success_when_the_run_failed(self):
        item = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.PREVIEW, "failed-run"
        ).item
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="failed-run-id",
            batch_id="failed-run-batch",
            account=self.harness.account,
            trading_mode="paper",
            run_mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_work_batch(
            [WorkRunStart(work_id=item.work_id, run=start)], requested
        )
        record = RunRecord(
            run_id="failed-run-id",
            account_id=ACCOUNT_ID,
            strategy_name="strategy-one",
            mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            started_at=requested,
            finished_at=utc_now_text(self.harness.clock.now()),
            outcome=RunOutcome.FAILED,
            failure_reason=FailureReason.ALLOCATIONS_UNAVAILABLE,
        )
        self.harness.state.complete_work_item(
            item.work_id,
            AccountRunResult(
                run_id="failed-run-id",
                account_id=ACCOUNT_ID,
                strategy_name="strategy-one",
                mode=RunMode.PREVIEW,
                source=RunSource.DASHBOARD,
                outcome=RunOutcome.FAILED,
                failure_reason=FailureReason.ALLOCATIONS_UNAVAILABLE,
                record=record,
            ),
        )
        client, _ = self.harness.login()

        detail = client.get(f"/work/{item.work_id}").text

        self.assertIn('data-status="finished"', detail)
        self.assertNotIn("status-badge--success", detail)

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        self.assertIn('status-badge--success" data-status="finished"', view)

    def test_disabled_account_hides_actions_and_adjusts_guidance(self):
        self.harness.state.replace_accounts(
            "paper",
            [
                AccountConfig(
                    account_id=ACCOUNT_ID,
                    type="paper",
                    strategy_name="strategy-one",
                    enabled=False,
                )
            ],
        )
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text

        for action in ("preview", "rebalance", "schedule"):
            with self.subTest(action=action):
                self.assertNotIn(f'href="/accounts/{ACCOUNT_ID}/{action}"', view)
        self.assertIn("This account is disabled.", view)
        self.assertIn("Enable this account on the Accounts page", view)

    def test_queue_announces_a_running_action_as_running(self):
        item = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "queue-running"
        ).item
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="queue-running-run",
            batch_id="queue-running-batch",
            account=self.harness.account,
            trading_mode="paper",
            run_mode=RunMode.LIVE,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_work_batch(
            [WorkRunStart(work_id=item.work_id, run=start)], requested
        )
        client, _ = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        queue = view.split('id="account-queue-title"', 1)[1].split(
            'id="account-activity-title"', 1
        )[0]

        self.assertIn("running since", queue)
        self.assertIn("In Progress", queue)

    def test_history_pages_bound_page_numbers(self):
        client, _ = self.harness.login()
        for query in ("page=0", "page=-3", "page=abc", "page=1000000000000000000000000"):
            with self.subTest(query=query):
                self.assertEqual(
                    client.get(f"/accounts/{ACCOUNT_ID}/activity?{query}").status_code, 200
                )
                self.assertEqual(
                    client.get(f"/accounts/{ACCOUNT_ID}/runs?{query}").status_code, 200
                )

    def test_history_pages_require_the_current_mode_account(self):
        other = DashboardHarness(trading_mode="live")
        try:
            other.state.replace_accounts(
                "paper",
                [
                    AccountConfig(
                        account_id="U7654321",
                        type="paper",
                        strategy_name="strategy-one",
                    )
                ],
            )
            client, _ = other.login()
            for suffix in ("view", "activity", "runs"):
                with self.subTest(suffix=suffix):
                    self.assertEqual(
                        client.get(f"/accounts/U7654321/{suffix}").status_code, 404
                    )
        finally:
            other.close()

    def test_removed_account_history_is_unreachable(self):
        client, csrf = self.harness.login()
        removed = client.post(
            f"/accounts/{ACCOUNT_ID}/remove",
            data={"csrf_token": csrf},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(removed.status_code, 200)

        for suffix in ("view", "activity", "runs"):
            with self.subTest(suffix=suffix):
                self.assertEqual(client.get(f"/accounts/{ACCOUNT_ID}/{suffix}").status_code, 404)

    def test_preview_confirmation_uses_its_own_banner_title(self):
        self.harness.record_successful_preview()
        client, csrf = self.harness.login()

        response = client.post(
            "/onboarding/preview",
            data={"csrf_token": csrf, "request_token": "banner-title"},
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('<strong class="alert__title">Preview requested</strong>', response.text)
        self.assertNotIn("Accounts updated", response.text)

    def test_account_view_shows_recent_window_with_history_links(self):
        recent = self.harness.record_successful_preview(run_id="recent-preview")
        old = self.harness.record_successful_preview(
            run_id="old-preview",
            requested_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
        client, _csrf = self.harness.login()

        view = client.get(f"/accounts/{ACCOUNT_ID}/view")
        self.assertEqual(view.status_code, 200)
        self.assertIn(f'href="/runs/{recent}"', view.text)
        self.assertNotIn(f'href="/runs/{old}"', view.text)
        self.assertEqual(view.text.count(">View more</a>"), 1)
        self.assertLess(view.text.index(">View more</a>"), view.text.index("</table>"))
        self.assertIn(f'href="/accounts/{ACCOUNT_ID}/runs"', view.text)
        self.assertIn(f'aria-label="View more runs for account {ACCOUNT_ID}"', view.text)

        history = client.get(f"/accounts/{ACCOUNT_ID}/runs")
        self.assertIn(f'href="/runs/{recent}"', history.text)
        self.assertIn(f'href="/runs/{old}"', history.text)

    def test_account_card_shows_last_run_and_queued_action(self):
        self.harness.record_successful_preview()
        self.harness.application.submit_work(ACCOUNT_ID, WorkAction.PREVIEW, "card-pending")
        client, _csrf = self.harness.login()

        accounts = client.get("/accounts").text

        self.assertIn("Last run: Previewed", accounts)
        self.assertIn("Queued: Preview", accounts)

    def test_detail_back_links_target_the_account_view(self):
        item = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "back-link-run"
        ).item
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="back-link-run-id",
            batch_id="back-link-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.LIVE,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_work_batch(
            [WorkRunStart(work_id=item.work_id, run=start)], requested
        )
        client, csrf = self.harness.login()

        self.assertIn(
            f'href="/accounts/{ACCOUNT_ID}/view">Back to account</a>',
            client.get(f"/runs/{start.run_id}").text,
        )
        self.assertIn(
            f'href="/accounts/{ACCOUNT_ID}/view">Back to account</a>',
            client.get(f"/work/{item.work_id}").text,
        )

        client.post(
            f"/accounts/{ACCOUNT_ID}/remove",
            data={"csrf_token": csrf},
            headers={"Origin": ORIGIN},
        )

        self.assertIn(
            'href="/accounts">Back to accounts</a>',
            client.get(f"/runs/{start.run_id}").text,
        )
        self.assertIn(
            'href="/accounts">Back to accounts</a>',
            client.get(f"/work/{item.work_id}").text,
        )

    def test_run_views_distinguish_outcome_mode_and_preview_order_language(self):
        run_id = self.harness.record_successful_preview()
        client, _ = self.harness.login()

        listing = client.get(f"/accounts/{ACCOUNT_ID}/runs")
        detail = client.get(f"/runs/{run_id}")

        self.assertIn(f'<a class="mono" href="/runs/{run_id}"', listing.text)
        self.assertNotIn('<span class="table-secondary mono">', listing.text)
        self.assertNotIn(f">{run_id}</span>", listing.text)
        self.assertIn('data-status="previewed"', listing.text)
        self.assertIn('<th scope="col">Details</th>', listing.text)
        self.assertIn('<th scope="col">Outcome</th>', listing.text)
        self.assertNotIn('<th scope="col">Type</th>', listing.text)
        self.assertIn("Initial setup", listing.text)
        self.assertIn(">Preview<", listing.text)
        self.assertNotIn("PAPER · Preview", listing.text)
        self.assertIn("Trading mode", detail.text)
        self.assertIn("Run type", detail.text)
        self.assertIn("Sell order activity", detail.text)
        self.assertIn("Buy order activity", detail.text)
        self.assertIn("The preview calculated a plan without placing or cancelling orders.", detail.text)
        self.assertNotIn('class="run-refresh"', detail.text)
        self.assertNotIn("Activity ID", detail.text)

    def test_running_run_links_to_its_account_and_activity_and_can_refresh(self):
        item = self.harness.application.submit_work(
            ACCOUNT_ID, WorkAction.REBALANCE, "run-detail-navigation"
        ).item
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="running-dashboard-action",
            batch_id="running-dashboard-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.LIVE,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_work_batch(
            [WorkRunStart(work_id=item.work_id, run=start)], requested
        )
        client, _ = self.harness.login()

        path = f"/runs/{start.run_id}"
        detail = client.get(path).text
        self.assertIn("Run in progress", detail)
        self.assertIn(
            "<li>Final broker evidence is not available while execution is in progress.</li>",
            detail,
        )
        self.assertRegex(detail, rf'class="run-refresh">\s*<a href="{path}">\s*Refresh')
        self.assertIn(
            f'<dd><a href="/accounts/{ACCOUNT_ID}/view">{ACCOUNT_ID}</a></dd>', detail
        )
        self.assertIn(f'id="account-{ACCOUNT_ID}"', client.get("/accounts").text)
        self.assertIn(f'href="/work/{item.work_id}">{item.work_id}</a>', detail)
        self.assertEqual(client.get(f"/work/{item.work_id}").status_code, 200)

        self.harness.state.recover_interrupted(self.harness.clock.now())
        interrupted = client.get(path).text
        self.assertNotIn('class="run-refresh"', interrupted)
        self.assertIn("<li>No durable final broker evidence was recorded.</li>", interrupted)

    def test_retained_run_shows_removed_account_without_a_card_link(self):
        run_id = self.harness.record_successful_preview()
        client, csrf = self.harness.login()
        removal = client.post(
            f"/accounts/{ACCOUNT_ID}/remove",
            data={"csrf_token": csrf},
            headers={"Origin": ORIGIN},
        )
        self.assertIn(f"Account {ACCOUNT_ID} removed.", removal.text)

        detail = client.get(f"/runs/{run_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(f"<dd>{ACCOUNT_ID}</dd>", detail.text)
        self.assertNotIn(f'<dd><a href="/accounts/{ACCOUNT_ID}/view">', detail.text)

    def test_retained_run_does_not_link_to_an_account_in_another_mode(self):
        live_account = self.harness.account.model_copy(update={"type": "live"})
        run_id = self.harness.record_successful_preview(live_account)
        client, _ = self.harness.login()

        self.assertIn(f'id="account-{ACCOUNT_ID}"', client.get("/accounts").text)
        detail = client.get(f"/runs/{run_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(f"<dd>{ACCOUNT_ID}</dd>", detail.text)
        self.assertNotIn(f'<dd><a href="/accounts/{ACCOUNT_ID}/view">', detail.text)

    def test_live_run_detail_describes_buy_acknowledgement_and_estimated_cash(self):
        requested = utc_now_text(self.harness.clock.now())
        success_start = RunStart(
            run_id="live-success-presentation",
            batch_id="live-success-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.LIVE,
            source=RunSource.SIGNAL,
            requested_at=requested,
        )
        sell = ExecutedOrder(
            symbol="AAA",
            side="SELL",
            quantity=2,
            filled_quantity=2,
            average_fill_price=10.0,
            status="FILLED",
            broker_status="Filled",
            remaining_quantity=0,
        )
        accepted_buy = BuyOrderResult(
            symbol="BBB",
            requested_quantity=3,
            limit_price=12.34,
            acknowledgement=BuyAcknowledgement.ACCEPTED,
            broker_status="Submitted",
        )
        success_record = RunRecord(
            run_id=success_start.run_id,
            account_id=ACCOUNT_ID,
            strategy_name=self.harness.account.strategy_name,
            mode=RunMode.LIVE,
            source=RunSource.SIGNAL,
            started_at=requested,
            finished_at=requested,
            outcome=RunOutcome.SUCCEEDED,
            execution_stage=ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
            final_order_evidence_complete=True,
            executed=[sell],
            planned_buys=[PlannedOrderOut(symbol="BBB", side="BUY", quantity=3, limit_price=12.34)],
            buy_orders=[accepted_buy],
            estimated_cash_remaining=42.25,
        )
        self.harness.state.start_runs([success_start])
        self.harness.state.finish_run(
            AccountRunResult(
                run_id=success_start.run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.LIVE,
                source=RunSource.SIGNAL,
                outcome=RunOutcome.SUCCEEDED,
                executed=[sell],
                buy_orders=[accepted_buy],
                value_end=1000.0,
                estimated_cash_remaining=42.25,
                record=success_record,
            )
        )

        failed_start = success_start.model_copy(
            update={
                "run_id": "live-failed-presentation",
                "batch_id": "live-failed-batch",
                "source": RunSource.DASHBOARD,
            }
        )
        rejected_buy = BuyOrderResult(
            symbol="CCC",
            requested_quantity=4,
            limit_price=25.50,
            acknowledgement=BuyAcknowledgement.REJECTED,
            broker_status="Inactive",
            broker_error_code=201,
            broker_error_message="Order rejected.",
        )
        failure_notes = [
            NoteOut(level="warning", text="Broker error 201: Order rejected."),
            NoteOut(
                level="info",
                text="This rebalance attempt will not be automatically retried.",
            ),
        ]
        failed_record = RunRecord(
            run_id=failed_start.run_id,
            account_id=ACCOUNT_ID,
            strategy_name=self.harness.account.strategy_name,
            mode=RunMode.LIVE,
            source=RunSource.DASHBOARD,
            started_at=requested,
            finished_at=requested,
            outcome=RunOutcome.FAILED,
            failure_reason=FailureReason.ORDERS_FAILED,
            error_message="One or more buy orders were not accepted.",
            execution_stage=ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
            final_order_evidence_complete=True,
            buy_orders=[rejected_buy],
            notes=failure_notes,
        )
        self.harness.state.start_runs([failed_start])
        self.harness.state.finish_run(
            AccountRunResult(
                run_id=failed_start.run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.LIVE,
                source=RunSource.DASHBOARD,
                outcome=RunOutcome.FAILED,
                failure_reason=FailureReason.ORDERS_FAILED,
                error_message="One or more buy orders were not accepted.",
                buy_orders=[rejected_buy],
                notes=failure_notes,
                record=failed_record,
            )
        )

        client, _ = self.harness.login()
        success = client.get(f"/runs/{success_start.run_id}")
        failed = client.get(f"/runs/{failed_start.run_id}")

        self.assertIn(
            "Required sell orders filled and broker accepted all required buy orders.",
            success.text,
        )
        self.assertNotIn(">Broker activity<", success.text)
        self.assertNotIn(">Account impact<", success.text)
        self.assertIn("<h2>Sells</h2><p>Sell order activity</p>", success.text)
        self.assertIn("<h2>Buys</h2><p>Buy order activity</p>", success.text)
        self.assertRegex(success.text, r"(?s)<strong>AAA</strong>\s*<ul[^>]*>\s*<li>\s*<div>Requested 2")
        self.assertRegex(
            success.text,
            r'\s*<strong>BBB</strong>\s*<ul[^>]*>\s*<li>Planned 3 shares at limit 12.34</li>'
            r'\s*<li>\s*<div>BUY 3 requested',
        )
        self.assertIn("BUY 3 requested", success.text)
        self.assertIn("LIMIT @ 12.34", success.text)
        self.assertIn("Broker status Submitted", success.text)
        self.assertNotIn("Application status FILLED · Broker status Filled", success.text)
        self.assertNotIn("BUY 3 filled", success.text)
        self.assertNotIn("avg 12.34", success.text)
        self.assertIn("Estimated cash after all buys fill at their limit prices", success.text)
        self.assertIn("42.25", success.text)
        self.assertIn('<h2 id="investigation-title">Details</h2>', success.text)

        self.assertIn(
            "Required order state failed validation",
            failed.text,
        )
        self.assertIn("0 accepted", failed.text)
        self.assertIn("1 rejected", failed.text)
        self.assertIn("Broker error 201", failed.text)
        self.assertIn("<li>Broker error 201: Order rejected.</li>", failed.text)
        self.assertIn(
            "This rebalance attempt will not be automatically retried.", failed.text
        )
        self.assertNotIn("Estimated cash after all buys fill", failed.text)

    def test_run_detail_truthfully_handles_stage_interruption_and_html_escaping(self):
        requested = utc_now_text(self.harness.clock.now())

        def persist_failure(
            run_id: str,
            reason: FailureReason,
            stage: ExecutionStage,
            *,
            executed: list[ExecutedOrder] | None = None,
            raw_allocations: list[RecordedAllocation] | None = None,
        ) -> None:
            start = RunStart(
                run_id=run_id,
                batch_id=f"{run_id}-batch",
                account=self.harness.account,
                trading_mode=self.harness.settings.trading_mode,
                run_mode=RunMode.LIVE,
                source=RunSource.DASHBOARD,
                requested_at=requested,
            )
            sell_results = list(executed or [])
            record = RunRecord(
                run_id=run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.LIVE,
                source=RunSource.DASHBOARD,
                started_at=requested,
                finished_at=requested,
                outcome=RunOutcome.FAILED,
                failure_reason=reason,
                error_message="Stored <safe> detail",
                execution_stage=stage,
                raw_allocations=raw_allocations,
                final_order_evidence_complete=True,
                executed=sell_results,
            )
            self.harness.state.start_runs([start])
            self.harness.state.finish_run(
                AccountRunResult(
                    run_id=run_id,
                    account_id=ACCOUNT_ID,
                    strategy_name=self.harness.account.strategy_name,
                    mode=RunMode.LIVE,
                    source=RunSource.DASHBOARD,
                    outcome=RunOutcome.FAILED,
                    failure_reason=reason,
                    error_message=record.error_message,
                    executed=sell_results,
                    record=record,
                )
            )

        persist_failure(
            "pretrade-failure-presentation",
            FailureReason.TARGETS_INVALID,
            ExecutionStage.VALIDATING_TARGETS,
            raw_allocations=[
                RecordedAllocation(symbol="<script>alert(1)</script>", weight=1)
            ],
        )
        persist_failure(
            "post-sell-failure-presentation",
            FailureReason.PRICING_FAILED,
            ExecutionStage.READING_BUY_PRICES,
            executed=[
                ExecutedOrder(
                    symbol="AAA",
                    side="SELL",
                    quantity=2,
                    filled_quantity=2,
                    remaining_quantity=0,
                    status="FILLED",
                    broker_status="Filled",
                )
            ],
        )
        interrupted_start = RunStart(
            run_id="interrupted-presentation",
            batch_id="interrupted-presentation-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.LIVE,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_runs([interrupted_start])
        self.harness.state.recover_interrupted(self.harness.clock.now())

        client, _ = self.harness.login()
        pretrade = client.get("/runs/pretrade-failure-presentation")
        post_sell = client.get("/runs/post-sell-failure-presentation")
        interrupted = client.get("/runs/interrupted-presentation")

        self.assertIn(
            "This run submitted no new orders and did not change the account.",
            pretrade.text,
        )
        self.assertIn("Stored &lt;safe&gt; detail", pretrade.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", pretrade.text)
        self.assertNotIn("<script>alert(1)</script>", pretrade.text)
        self.assertIn(
            "Required sells completed and changed the account; buy submission did not begin.",
            post_sell.text,
        )
        self.assertIn(
            "The process stopped before a durable result was recorded.",
            interrupted.text,
        )
        self.assertIn("Broker impact is unknown.", interrupted.text)
        self.assertIn(
            "Inspect broker open orders and positions before starting another rebalance.",
            interrupted.text,
        )

    def test_import_panel_explains_why_import_is_unavailable(self):
        client, _ = self.harness.login()

        accounts = client.get("/accounts").text
        self.assertIn(
            "Import is not available because you have existing accounts.", accounts
        )
        self.assertNotIn('action="/accounts/import"', accounts)

        empty = DashboardHarness(include_account=False)
        self.addCleanup(empty.close)
        empty_client, _ = empty.login()
        empty_page = empty_client.get("/accounts").text
        self.assertNotIn(
            "Import is not available because you have existing accounts.", empty_page
        )
        self.assertIn('action="/accounts/import"', empty_page)

    def test_overview_recent_runs_orders_columns_and_links(self):
        run_id = self.harness.record_successful_preview(run_id="overview-row")
        client, _ = self.harness.login()

        page = client.get("/").text
        self.assertIn(
            '<th scope="col">Requested</th><th scope="col">Account</th>'
            '<th scope="col">Type</th><th scope="col">Status</th>'
            '<th scope="col">Outcome</th>',
            page,
        )
        self.assertIn(f'href="/runs/{run_id}"', page)
        self.assertIn(
            f'<a href="/accounts/{ACCOUNT_ID}/view">{ACCOUNT_ID}</a>', page
        )
        self.assertIn(
            '<span class="table-secondary"><span class="visually-hidden">Strategy: </span>'
            "Strategy One</span>",
            page,
        )
        self.assertLess(page.index(f'href="/runs/{run_id}"'), page.index(f">{ACCOUNT_ID}</a>"))

        self.harness.state.replace_accounts("paper", [])
        removed = client.get("/").text
        self.assertIn(ACCOUNT_ID, removed)
        self.assertNotIn(f'<a href="/accounts/{ACCOUNT_ID}/view">', removed)

    def test_run_detail_shows_allocations_and_code_json(self):
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="allocations-presentation",
            batch_id="allocations-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        record = RunRecord(
            run_id=start.run_id,
            account_id=ACCOUNT_ID,
            strategy_name=self.harness.account.strategy_name,
            mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            started_at=requested,
            finished_at=requested,
            outcome=RunOutcome.PREVIEWED,
            raw_weights={"BBB": 0.6, "AAA": 0.4},
            targets={"AAA": 0.5, "BBB": 0.5},
            estimated_cash_remaining=42.25,
            prices={"AAA": PriceEvidence(used_mark=10.0, mark_source="last")},
        )
        self.harness.state.start_runs([start])
        self.harness.state.finish_run(
            AccountRunResult(
                run_id=start.run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.PREVIEW,
                source=RunSource.DASHBOARD,
                outcome=RunOutcome.PREVIEWED,
                estimated_cash_remaining=42.25,
                record=record,
            )
        )
        client, _ = self.harness.login()

        page = client.get(f"/runs/{start.run_id}").text
        self.assertIn(
            "<p>Strategy and planned allocations</p>", page
        )
        self.assertIn('<h3 id="strategy-allocations-title">Strategy allocations</h3>', page)
        self.assertIn('<h3 id="optimized-allocations-title">Planned allocations</h3>', page)
        self.assertIn(
            '<span class="allocation-summary__label">Estimated remaining cash</span>', page
        )
        self.assertIn("40.00%", page)
        self.assertIn("60.00%", page)
        self.assertIn("50.00%", page)
        self.assertIn("$42.25", page)
        self.assertLess(page.index('id="allocations-title"'), page.index("<h2>Sells</h2>"))
        planned_table = page.index('id="optimized-allocations-title"')
        self.assertLess(
            page.index("</table>", planned_table), page.index("Estimated remaining cash")
        )
        self.assertIn("<code>", page)

    def test_run_detail_planned_allocations_follow_strategy_order(self):
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="planned-order-presentation",
            batch_id="planned-order-batch",
            account=self.harness.account,
            trading_mode=self.harness.settings.trading_mode,
            run_mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        record = RunRecord(
            run_id=start.run_id,
            account_id=ACCOUNT_ID,
            strategy_name=self.harness.account.strategy_name,
            mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            started_at=requested,
            finished_at=requested,
            outcome=RunOutcome.PREVIEWED,
            raw_weights={"AAPL": 0.6, "DBC": 0.2, "UVXY": 0.2},
            targets={"AAPL": 0.55, "PDBC": 0.19, "VXX": 0.26},
            replacement_set="ira",
        )
        self.harness.state.start_runs([start])
        self.harness.state.finish_run(
            AccountRunResult(
                run_id=start.run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.PREVIEW,
                source=RunSource.DASHBOARD,
                outcome=RunOutcome.PREVIEWED,
                record=record,
            )
        )
        client, _ = self.harness.login()

        page = client.get(f"/runs/{start.run_id}").text
        planned = page[page.index('id="optimized-allocations-title"') :]
        planned = planned[: planned.index("</table>")]
        self.assertIn('<span class="allocation-replaced">DBC →</span> PDBC', planned)
        self.assertIn('<span class="allocation-replaced">UVXY →</span> VXX', planned)

        planned_symbols = [
            cell.split("</td>")[0].split("</span>")[-1].strip()
            for cell in planned.split("<td>")[1::2]
        ]
        self.assertEqual(planned_symbols, ["AAPL", "PDBC", "VXX"])

    def test_recent_runs_leave_an_account_from_another_mode_unlinked(self):
        requested = utc_now_text(self.harness.clock.now())
        start = RunStart(
            run_id="other-mode-run",
            batch_id="other-mode-batch",
            account=self.harness.account,
            trading_mode="live",
            run_mode=RunMode.PREVIEW,
            source=RunSource.DASHBOARD,
            requested_at=requested,
        )
        self.harness.state.start_runs([start])
        client, _ = self.harness.login()

        overview = client.get("/").text
        self.assertIn(ACCOUNT_ID, overview)
        self.assertNotIn(f'<a href="/accounts/{ACCOUNT_ID}/view">', overview)

        detail = client.get("/runs/other-mode-run").text
        self.assertIn(f"<dd>{ACCOUNT_ID}</dd>", detail)
        self.assertIn(">Back to accounts</a>", detail)

    def test_run_detail_allocations_distinguish_empty_from_missing(self):
        def record(run_id, **record_kwargs):
            requested = utc_now_text(self.harness.clock.now())
            start = RunStart(
                run_id=run_id,
                batch_id="allocations-batch",
                account=self.harness.account,
                trading_mode=self.harness.settings.trading_mode,
                run_mode=RunMode.PREVIEW,
                source=RunSource.DASHBOARD,
                requested_at=requested,
            )
            self.harness.state.start_runs([start])
            run_record = RunRecord(
                run_id=run_id,
                account_id=ACCOUNT_ID,
                strategy_name=self.harness.account.strategy_name,
                mode=RunMode.PREVIEW,
                source=RunSource.DASHBOARD,
                started_at=requested,
                finished_at=requested,
                outcome=RunOutcome.PREVIEWED,
                **record_kwargs,
            )
            self.harness.state.finish_run(
                AccountRunResult(
                    run_id=run_id,
                    account_id=ACCOUNT_ID,
                    strategy_name=self.harness.account.strategy_name,
                    mode=RunMode.PREVIEW,
                    source=RunSource.DASHBOARD,
                    outcome=RunOutcome.PREVIEWED,
                    estimated_cash_remaining=run_record.estimated_cash_remaining,
                    record=run_record,
                )
            )
            return run_id

        empty_id = record(
            "allocations-empty",
            raw_weights={},
            targets={},
            estimated_cash_remaining=50000.0,
        )
        missing_id = record("allocations-missing")
        client, _ = self.harness.login()

        empty_page = client.get(f"/runs/{empty_id}").text
        block = empty_page[
            empty_page.index('id="allocations-title"') : empty_page.index("<h2>Sells</h2>")
        ]
        self.assertIn("No allocations.", block)
        self.assertNotIn("Not recorded", block)
        self.assertIn("$50,000.00", block)

        missing_page = client.get(f"/runs/{missing_id}").text
        self.assertNotIn('id="allocations-title"', missing_page)

        partial_id = record(
            "allocations-partial",
            raw_weights={"AAA": 0.5},
            targets={"AAA": 1.0},
        )
        partial_page = client.get(f"/runs/{partial_id}").text
        partial_block = partial_page[
            partial_page.index('id="allocations-title"') : partial_page.index("<h2>Sells</h2>")
        ]
        self.assertIn("<td>AAA</td>", partial_block)
        self.assertIn('<span class="muted small">Not recorded</span>', partial_block)
        self.assertIn("Estimated remaining cash", partial_block)
        self.assertNotIn("allocation-summary__value", partial_block)

    def test_readiness_does_not_claim_unverified_delivery(self):
        self.harness.state.save_notification_settings(
            NotificationSettings(
                enabled=True,
                provider=NotificationProvider.NTFY,
                destination="topic",
                post_format=NotificationPostFormat.TEXT,
            )
        )
        client, _ = self.harness.login()

        page = client.get("/").text
        self.assertIn("Notifications are configured.", page)
        self.assertNotIn("Delivery has not been verified", page)

    def test_preview_and_rebalance_dispatch_sequentially_in_priority_order(self):
        self.harness.application.submit_work(
            ACCOUNT_ID,
            WorkAction.PREVIEW,
            "sequential-preview",
        )
        self.harness.application.submit_work(
            ACCOUNT_ID,
            WorkAction.REBALANCE,
            "sequential-rebalance",
        )

        asyncio.run(self.harness.work.dispatch_due())
        first_cycle = self.harness.state.list_work_items(limit=200)
        statuses = {item.action: item.status for item in first_cycle}
        self.assertEqual(statuses[WorkAction.REBALANCE], WorkStatus.COMPLETED)
        self.assertEqual(statuses[WorkAction.PREVIEW], WorkStatus.PENDING)
        self.assertEqual(
            [call[1][0].run_mode for call in self.harness.executor.execution_calls],
            [RunMode.LIVE],
        )

        asyncio.run(self.harness.work.dispatch_due())
        self.assertTrue(
            all(
                item.status == WorkStatus.COMPLETED
                for item in self.harness.state.list_work_items(limit=200)
            )
        )
        self.assertEqual(
            [call[1][0].run_mode for call in self.harness.executor.execution_calls],
            [RunMode.LIVE, RunMode.PREVIEW],
        )
        self.assertEqual(self.harness.executor.place_calls, 1)
        self.assertEqual(self.harness.executor.cancel_calls, 0)

    def test_disabled_account_is_cancelled_before_executor_invocation(self):
        creation = self.harness.application.submit_work(
            ACCOUNT_ID,
            WorkAction.PREVIEW,
            "disable-before-dispatch",
        )
        disabled = self.harness.account.model_copy(update={"enabled": False})
        self.harness.state.replace_accounts("paper", [disabled])
        self.harness.registry.refresh([disabled], "paper")

        asyncio.run(self.harness.work.dispatch_due())

        stored = self.harness.state.get_work_item(creation.item.work_id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.status, WorkStatus.CANCELLED)
        self.assertIn("account configuration changed", stored.message or "")
        self.assertEqual(self.harness.executor.execution_calls, [])
        self.assertEqual(self.harness.executor.place_calls, 0)
        self.assertEqual(self.harness.executor.cancel_calls, 0)

    def test_assignment_and_allocation_failures_are_safe_and_atomic(self):
        client, csrf_token = self.harness.login()
        invalid_assignment = client.post(
            "/onboarding/save",
            data={
                "csrf_token": csrf_token,
                "selected_account_id": ACCOUNT_ID,
                f"enabled_{ACCOUNT_ID}": "on",
                f"strategy_{ACCOUNT_ID}": "",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(invalid_assignment.status_code, 422)
        self.assertIn("strategy_name", invalid_assignment.text)

        preserved = client.post(
            "/onboarding/save",
            data={
                "csrf_token": csrf_token,
                "selected_account_id": ACCOUNT_ID,
                f"strategy_{ACCOUNT_ID}": "<script>alert(1)</script>",
                f"replacement_{ACCOUNT_ID}": "submitted-choice",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(preserved.status_code, 422)
        self.assertIn('aria-invalid="true"', preserved.text)
        self.assertIn('aria-describedby="strategy-error-', preserved.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", preserved.text)
        self.assertNotIn("<script>alert(1)</script>", preserved.text)
        self.assertIn('value="submitted-choice" selected', preserved.text)
        self.assertNotIn(
            f'name="enabled_{ACCOUNT_ID}" checked', preserved.text
        )

        before = [account.model_dump() for account in self.harness.state.list_accounts()]
        unsafe_error = "<script>alert(1)</script> Strategy could not be validated."
        self.harness.accounts.save_error = ValueError(unsafe_error)
        allocation = client.post(
            "/onboarding/save",
            data={
                "csrf_token": csrf_token,
                "selected_account_id": ACCOUNT_ID,
                f"enabled_{ACCOUNT_ID}": "on",
                f"strategy_{ACCOUNT_ID}": "strategy-one",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(allocation.status_code, 422)
        self.assertNotIn("<script>", allocation.text)
        self.assertIn("&lt;script&gt;", allocation.text)
        self.assertNotIn("Traceback", allocation.text)
        self.assertNotIn(PASSWORD, allocation.text)
        self.assertEqual(
            [account.model_dump() for account in self.harness.state.list_accounts()],
            before,
        )

    def test_one_missing_preview_blocks_every_initial_rebalance(self):
        second_account = AccountConfig(
            account_id="U300002",
            type="paper",
            enabled=True,
            strategy_name="strategy-two",
        )
        accounts = [self.harness.account, second_account]
        self.harness.state.replace_accounts("paper", accounts)
        self.harness.registry.refresh(accounts, "paper")
        self.harness.record_successful_preview(self.harness.account)
        client, csrf_token = self.harness.login()

        response = client.post(
            "/onboarding/finish",
            data={"csrf_token": csrf_token, "request_token": "all-or-nothing"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Every enabled account", response.text)
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

    def test_two_account_preview_submission_shows_every_result_and_replays(self):
        second_account = AccountConfig(
            account_id="U300002",
            type="paper",
            enabled=True,
            strategy_name="strategy-two",
        )
        accounts = [self.harness.account, second_account]
        self.harness.state.replace_accounts("paper", accounts)
        self.harness.registry.refresh(accounts, "paper")
        client, csrf = self.harness.login()
        token = "two-account-preview"

        first = client.post(
            "/onboarding/preview",
            data={"csrf_token": csrf, "request_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(first.status_code, 200)
        self.assertIn("Preview requested for 2 accounts.", first.text)
        self.assertIn(self.harness.account.account_id, first.text)
        self.assertIn(second_account.account_id, first.text)
        self.assertEqual(first.text.count("Queued: Preview"), 2)

        replay = client.post(
            "/onboarding/preview",
            data={"csrf_token": csrf, "request_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(len(self.harness.state.list_work_items(limit=200)), 2)

        asyncio.run(self.harness.work.dispatch_due())

        for account in accounts:
            with self.subTest(account=account.account_id):
                view = client.get(f"/accounts/{account.account_id}/view")
                self.assertEqual(view.status_code, 200)
                self.assertIn("Previewed", view.text)
                self.assertIn("Finished", view.text)
                self.assertIn('status-badge--success" data-status="finished"', view.text)
        self.assertEqual(self.harness.executor.place_calls, 0)
        self.assertEqual(self.harness.executor.cancel_calls, 0)
        self.assertEqual(len(self.harness.state.list_work_items(limit=200)), 2)

    def test_preview_requested_before_account_edit_does_not_qualify(self):
        requested = self.harness.clock.now()
        start = RunStart(
            run_id="overlapping-preview",
            batch_id="overlapping-preview-batch",
            account=self.harness.account,
            trading_mode="paper",
            run_mode=RunMode.PREVIEW,
            source=RunSource.INITIAL,
            requested_at=utc_now_text(requested),
        )
        self.harness.state.start_runs([start])
        changed = self.harness.account.model_copy(update={"strategy_name": "strategy-two"})
        self.harness.state.replace_accounts(
            "paper", [changed], now=requested + timedelta(seconds=1)
        )
        self.harness.registry.refresh([changed], "paper")
        finished = utc_now_text(requested + timedelta(seconds=2))
        record = RunRecord(
            run_id=start.run_id,
            account_id=start.account.account_id,
            strategy_name=start.account.strategy_name,
            mode=RunMode.PREVIEW,
            source=RunSource.INITIAL,
            started_at=utc_now_text(requested),
            finished_at=finished,
            outcome=RunOutcome.PREVIEWED,
        )
        self.harness.state.finish_run(
            AccountRunResult(
                run_id=start.run_id,
                account_id=start.account.account_id,
                strategy_name=start.account.strategy_name,
                mode=RunMode.PREVIEW,
                source=RunSource.INITIAL,
                outcome=RunOutcome.PREVIEWED,
                record=record,
            )
        )
        client, csrf = self.harness.login()

        response = client.post(
            "/onboarding/finish",
            data={"csrf_token": csrf, "request_token": "overlap-finish"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("after its latest configuration save", response.text)
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

    def test_different_token_onboarding_finish_returns_the_original_receipt(self):
        second_account = AccountConfig(
            account_id="U300002",
            type="paper",
            enabled=True,
            strategy_name="strategy-two",
        )
        accounts = [self.harness.account, second_account]
        self.harness.state.replace_accounts("paper", accounts)
        self.harness.registry.refresh(accounts, "paper")
        self.harness.record_successful_preview()
        self.harness.record_successful_preview(second_account)
        client, csrf = self.harness.login()
        token = "initial-actions-first-token"
        first = client.post(
            "/onboarding/finish",
            data={"csrf_token": csrf, "request_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(first.status_code, 200)
        self.assertIn("Setup complete.", first.text)
        asyncio.run(self.harness.work.dispatch_due())
        replay_token = "initial-actions-second-token"
        self.assertNotEqual(replay_token, token)
        replay = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": replay_token,
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(replay.status_code, 200)
        self.assertIn("Setup complete.", replay.text)
        initial = [
            item
            for item in self.harness.state.list_work_items(limit=200)
            if item.action == WorkAction.REBALANCE
        ]
        self.assertEqual(len(initial), 2)
        self.assertEqual(
            {item.account_id for item in initial},
            {self.harness.account.account_id, second_account.account_id},
        )
        self.assertEqual(len({item.request_token_hash for item in initial}), 2)

    def test_pruned_initial_work_keeps_archived_submission_receipt(self):
        self.harness.record_successful_preview()
        client, csrf = self.harness.login()
        first = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": "archived-initial-actions",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(first.status_code, 200)
        asyncio.run(self.harness.work.dispatch_due())
        self.harness.state.prune_terminal(
            datetime.now(timezone.utc) + timedelta(days=366)
        )
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

        archived = client.get(f"/accounts/{ACCOUNT_ID}/view")

        self.assertEqual(archived.status_code, 200)
        self.assertIn("No activity yet", archived.text)
        self.assertIn("No Runs yet", archived.text)

        replay = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": "archived-initial-actions-replay",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(replay.status_code, 200)
        self.assertIn("Setup complete.", replay.text)
        self.assertEqual(self.harness.state.list_work_items(limit=200), [])

    def test_real_account_configuration_change_requires_new_preview_and_initialization(self):
        self.harness.record_successful_preview()
        client, csrf = self.harness.login()
        first = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": "configuration-initial-actions",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(first.status_code, 200)
        asyncio.run(self.harness.work.dispatch_due())
        changed_at = self.harness.clock.now() + timedelta(minutes=1)
        changed = self.harness.account.model_copy(
            update={"strategy_name": "strategy-two"}
        )
        self.harness.state.replace_accounts("paper", [changed], now=changed_at)
        self.harness.registry.refresh([changed], "paper")

        blocked = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": "configuration-blocked-actions",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("successful preview", blocked.text)

        self.harness.clock.current = changed_at + timedelta(minutes=1)
        self.harness.record_successful_preview(changed, run_id="changed-preview")
        second = client.post(
            "/onboarding/finish",
            data={
                "csrf_token": csrf,
                "request_token": "configuration-ready-actions",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(second.status_code, 200)
        self.assertIn("Setup complete.", second.text)
        initial = [
            item
            for item in self.harness.state.list_work_items(limit=200)
            if item.action == WorkAction.REBALANCE
        ]
        self.assertEqual(len(initial), 2)

    def test_closed_market_onboarding_finish_persists_scheduled_receipt(self):
        closed = DashboardHarness(market_open=False)
        try:
            client, csrf = closed.login()
            next_run = utc_now_text(
                closed.clock.next_scheduled_run(closed.clock.now())
            )
            expected_time = format_dashboard_time(next_run)
            closed.record_successful_preview()

            response = client.post(
                "/onboarding/finish",
                data={
                    "csrf_token": csrf,
                    "request_token": "closed-market-initial-actions",
                },
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )

            self.assertEqual(response.status_code, 200)
            self.assertIn("Scheduled: Rebalance", response.text)
            self.assertIn('<strong class="alert__title">Setup complete</strong>', response.text)
            items = closed.state.list_work_items(limit=200)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].source, WorkSource.SCHEDULED)
            self.assertEqual(items[0].execute_at, next_run)
            self.assertTrue(items[0].execute_at.endswith("Z"))
            self.assertIn(expected_time, response.text)
        finally:
            closed.close()

    def test_account_status_follows_current_mode_accounts(self):
        client, _csrf = self.harness.login()
        before = client.get("/")
        self.assertIn("Accounts are configured", before.text)

        self.harness.state.replace_accounts("paper", [])
        self.harness.registry.refresh([], "paper")

        after = client.get("/")
        self.assertIn("Add at least one account", after.text)
        self.assertIn('<a class="button" href="/accounts">Add accounts</a>', after.text)
        self.assertNotIn("/accounts/discover", after.text)
        self.assertNotIn("Go to Accounts", after.text)
        self.assertNotIn("onboarding", after.text.lower())

    def test_accounts_are_listed_in_alphanumeric_account_order(self):
        client, _csrf = self.harness.login()
        self.harness.state.replace_accounts(
            "paper",
            [
                AccountConfig(
                    account_id=account_id,
                    type="paper",
                    enabled=True,
                    strategy_name="strategy-one",
                )
                for account_id in ("DU1000", "DU999", "U3", "DU9", "DU9999")
            ],
        )

        page = client.get("/accounts")

        self.assertEqual(
            re.findall(r"<legend>([^<]+)</legend>", page.text),
            ["DU9", "DU999", "DU1000", "DU9999", "U3"],
        )

    def test_account_details_page_owns_the_actions_and_cards_do_not(self):
        client, _csrf = self.harness.login()

        accounts = client.get("/accounts").text
        for action in ("preview", "rebalance", "schedule"):
            with self.subTest(action=action):
                self.assertNotIn(f'href="/accounts/{ACCOUNT_ID}/{action}"', accounts)

        details = client.get(f"/accounts/{ACCOUNT_ID}/view").text
        for action, label in (
            ("preview", "Preview"),
            ("rebalance", "Rebalance"),
            ("schedule", "Schedule"),
        ):
            with self.subTest(action=action):
                self.assertIn(
                    f'<a class="button button--text button--small" '
                    f'href="/accounts/{ACCOUNT_ID}/{action}">{label}</a>',
                    details,
                )
        self.assertNotIn(f'href="/accounts/{ACCOUNT_ID}/edit"', details)

    def test_empty_overview_add_accounts_only_navigates_to_accounts(self):
        fresh = DashboardHarness(
            include_account=False,
            zehnlabs_api_key="synthetic-key",
        )
        try:
            client, _ = fresh.login()
            catalog_calls = fresh.accounts.catalog_refresh_calls
            overview = client.get("/")

            self.assertIn('<a class="button" href="/accounts">Add accounts</a>', overview.text)
            accounts = client.get("/accounts")

            self.assertEqual(accounts.status_code, 200)
            self.assertIn('href="/accounts/add">Add</a>', accounts.text)
            self.assertEqual(fresh.accounts.catalog_refresh_calls, catalog_calls)
        finally:
            fresh.close()

    def test_unknown_account_history_page_is_404_without_state_leak(self):
        client, _csrf = self.harness.login()
        for suffix in ("view", "activity", "runs"):
            with self.subTest(suffix=suffix):
                response = client.get(f"/accounts/U999999/{suffix}")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.text, "Not found.")

    def test_unknown_account_action_post_is_404_without_state_change(self):
        client, csrf = self.harness.login()
        before = self.harness.state.list_work_items(limit=200)

        response = client.post(
            "/accounts/U999999/preview",
            data={"csrf_token": csrf, "request_token": "unknown-account-action"},
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.text, "Not found.")
        self.assertEqual(self.harness.state.list_work_items(limit=200), before)

    def test_account_removal_is_explicit_and_confirmed(self):
        self.harness.close()
        self.harness = DashboardHarness(zehnlabs_api_key="synthetic-key")
        client, csrf = self.harness.login()
        accounts = client.get("/accounts")
        self.assertNotIn("Store this Account", accounts.text)
        self.assertIn("Edit", accounts.text)
        self.assertNotIn("Save accounts", accounts.text)
        self.assertIn("Remove account", accounts.text)

        confirmation = client.get(f"/accounts/{ACCOUNT_ID}/remove")
        self.assertEqual(confirmation.status_code, 200)
        self.assertIn("CAUTION", confirmation.text)
        self.assertIn(
            "Removing this account cancels future actions and hides its activity "
            "and Run history from the dashboard.",
            confirmation.text,
        )
        self.assertIn(
            "It does not change positions in your brokerage account.",
            confirmation.text,
        )
        self.assertNotIn("Keep account", confirmation.text)
        self.assertIn(ACCOUNT_ID, confirmation.text)

        removed = client.post(
            f"/accounts/{ACCOUNT_ID}/remove",
            data={"csrf_token": csrf},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(removed.status_code, 200)
        self.assertIn(f"Account {ACCOUNT_ID} removed.", removed.text)
        self.assertIn('href="/accounts/add">Add</a>', removed.text)
        self.assertNotIn(
            '<button type="button" aria-describedby="account-add-message" disabled>Add</button>',
            removed.text,
        )
        self.assertEqual(self.harness.state.list_accounts(), [])
        self.assertEqual(self.harness.executor.broker_calls, 0)

    def test_account_save_recalculates_after_pending_work_is_cancelled(self):
        class RecordingScheduler:
            def __init__(self):
                self.calls = 0

            def recalculate(self):
                self.calls += 1

        scheduler = RecordingScheduler()
        self.harness.work.set_scheduler(scheduler)
        self.harness.work.submit(
            ACCOUNT_ID,
            WorkAction.REBALANCE,
            "pending-before-disable",
            schedule_next_open=True,
        )
        scheduler.calls = 0

        disabled = self.harness.account.model_copy(update={"enabled": False})
        asyncio.run(self.harness.application.replace_accounts([disabled]))

        self.assertEqual(scheduler.calls, 1)
        self.assertEqual(
            self.harness.state.list_work_items(statuses=[WorkStatus.PENDING]),
            [],
        )

    def test_first_run_requires_only_adding_an_account(self):
        fresh = DashboardHarness(
            include_account=False,
            zehnlabs_api_key="synthetic-key",
        )
        try:
            client, csrf_token = fresh.login()
            discovery = client.get("/accounts/add")
            self.assertEqual(discovery.status_code, 200)
            self.assertIn("Choose a strategy", discovery.text)
            self.assertNotIn(f"/accounts/{ACCOUNT_ID}/preview", discovery.text)
            self.assertNotIn(f"/accounts/{ACCOUNT_ID}/rebalance", discovery.text)
            self.assertNotIn(f"/accounts/{ACCOUNT_ID}/schedule", discovery.text)

            saved = client.post(
                "/accounts/save",
                data={
                    "csrf_token": csrf_token,
                    "editable_account_id": ACCOUNT_ID,
                    f"enabled_{ACCOUNT_ID}": "on",
                    f"strategy_{ACCOUNT_ID}": "strategy-one",
                },
                headers={"Origin": ORIGIN},
            )
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(
                [account.account_id for account in fresh.state.list_accounts("paper")],
                [ACCOUNT_ID],
            )
            self.assertIn(f'href="/accounts/{ACCOUNT_ID}/view"', saved.text)
            self.assertNotIn(f"/accounts/{ACCOUNT_ID}/preview", saved.text)
            self.assertIn("Strategy One", saved.text)
            self.assertEqual(fresh.state.list_work_items(limit=200), [])
            self.assertEqual(fresh.state.list_runs(limit=1), [])

            details = client.get(f"/accounts/{ACCOUNT_ID}/view")
            self.assertEqual(details.status_code, 200)
            for action in ("preview", "rebalance", "schedule"):
                with self.subTest(action=action):
                    self.assertIn(f'href="/accounts/{ACCOUNT_ID}/{action}"', details.text)

            overview = client.get("/")
            self.assertIn("Accounts are configured", overview.text)
            self.assertNotIn("onboarding", overview.text.lower())
        finally:
            fresh.close()


class DashboardSessionAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.harness = DashboardHarness()

    def tearDown(self):
        self.harness.close()

    def test_logout_expiry_and_restart_invalidate_session_cookie(self):
        client, csrf_token = self.harness.login()
        old_cookie = client.cookies.get(COOKIE_NAME)
        self.assertIsNotNone(old_cookie)
        response = client.post(
            "/logout",
            data={"csrf_token": csrf_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)

        replay = self.harness.client()
        replay.cookies.set(COOKIE_NAME, old_cookie)
        self.assertEqual(replay.get("/accounts", follow_redirects=False).status_code, 303)

        now = datetime.now(timezone.utc)
        for label, last_seen, absolute_expires in (
            ("idle", now - timedelta(minutes=31), now + timedelta(hours=1)),
            ("absolute", now, now - timedelta(seconds=1)),
        ):
            raw = f"expired-{label}-session"
            session_hash = hashlib.sha256(raw.encode()).hexdigest()
            self.harness.state.create_session(
                WebSession(
                    session_hash=session_hash,
                    csrf_hash=hashlib.sha256(b"unused-csrf").hexdigest(),
                    authenticated=True,
                    created_at=utc_now_text(now - timedelta(hours=1)),
                    last_seen_at=utc_now_text(last_seen),
                    absolute_expires_at=utc_now_text(absolute_expires),
                )
            )
            expired_client = self.harness.client()
            expired_client.cookies.set(COOKIE_NAME, raw)
            with self.subTest(expiry=label):
                self.assertEqual(
                    expired_client.get("/accounts", follow_redirects=False).status_code, 303
                )
                self.assertIsNone(self.harness.state.get_session(session_hash))

        restarted, _ = self.harness.login()
        restart_cookie = restarted.cookies.get(COOKIE_NAME)
        self.assertEqual(self.harness.state.invalidate_sessions(), 1)
        after_restart = self.harness.client()
        after_restart.cookies.set(COOKIE_NAME, restart_cookie)
        self.assertEqual(
            after_restart.get("/accounts", follow_redirects=False).status_code, 303
        )

    def test_stale_session_and_login_failure_rows_are_pruned_by_requests(self):
        now = datetime.now(timezone.utc)
        stale_raw = "stale-unrelated-session"
        stale_hash = hashlib.sha256(stale_raw.encode()).hexdigest()
        self.harness.state.create_session(
            WebSession(
                session_hash=stale_hash,
                csrf_hash=hashlib.sha256(b"stale-csrf").hexdigest(),
                authenticated=False,
                created_at=utc_now_text(now - timedelta(days=2)),
                last_seen_at=utc_now_text(now - timedelta(days=2)),
                absolute_expires_at=utc_now_text(now - timedelta(days=1)),
            )
        )
        stale_client_key = "f" * 64
        self.harness.state.record_login_failure(stale_client_key, now - timedelta(hours=26))

        client = self.harness.client()
        login = client.get("/login")
        self.assertIsNone(self.harness.state.get_session(stale_hash))
        response = client.post(
            "/login",
            data={
                "username": "admin",
                "password": PASSWORD,
                "csrf_token": _hidden(login, "csrf_token"),
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.harness.state.get_login_failure(stale_client_key))


class DashboardDeploymentSecurityTests(unittest.TestCase):
    def test_railway_uses_only_valid_real_ip_and_vps_uses_socket_peer(self):
        railway = DashboardHarness(railway_environment_id="railway-environment")
        vps = DashboardHarness()
        try:
            valid = _request(
                peer="10.0.0.5",
                headers=[
                    (b"x-real-ip", b"203.0.113.9"),
                    (b"x-forwarded-for", b"198.51.100.1"),
                ],
            )
            self.assertEqual(
                railway.auth.client_key(valid),
                hashlib.sha256(b"203.0.113.9").hexdigest(),
            )
            invalid = _request(
                peer="10.0.0.6",
                headers=[
                    (b"x-real-ip", b"not-an-ip"),
                    (b"x-forwarded-for", b"203.0.113.10"),
                ],
            )
            missing = _request(
                peer="10.0.0.7", headers=[(b"x-forwarded-for", b"203.0.113.11")]
            )
            unknown = hashlib.sha256(b"railway-unknown-client").hexdigest()
            self.assertEqual(railway.auth.client_key(invalid), unknown)
            self.assertEqual(railway.auth.client_key(missing), unknown)

            spoofed = _request(
                peer="192.0.2.44",
                headers=[
                    (b"x-real-ip", b"203.0.113.12"),
                    (b"x-forwarded-for", b"203.0.113.13"),
                ],
            )
            self.assertEqual(
                vps.auth.client_key(spoofed),
                hashlib.sha256(b"192.0.2.44").hexdigest(),
            )
        finally:
            railway.close()
            vps.close()

    def test_live_rebalance_requires_explicit_acknowledgement(self):
        harness = DashboardHarness(trading_mode="live")
        try:
            client, csrf_token = harness.login()
            token = _hidden(
                client.get(f"/accounts/{ACCOUNT_ID}/rebalance"), "request_token"
            )
            rejected = client.post(
                f"/accounts/{ACCOUNT_ID}/rebalance",
                data={"csrf_token": csrf_token, "request_token": token},
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(rejected.status_code, 422)
            self.assertEqual(harness.state.list_work_items(limit=200), [])

            accepted = client.post(
                f"/accounts/{ACCOUNT_ID}/rebalance",
                data={
                    "csrf_token": csrf_token,
                    "request_token": token,
                    "live_acknowledgement": "on",
                },
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(accepted.status_code, 303)
            self.assertEqual(len(harness.state.list_work_items(limit=200)), 1)
        finally:
            harness.close()

    def test_legacy_initial_action_endpoint_keeps_live_acknowledgement(self):
        live = DashboardHarness(trading_mode="live")
        paper = DashboardHarness(trading_mode="paper")
        try:
            live.record_successful_preview()
            client, csrf = live.login()
            token = "live-initial-actions"
            rejected = client.post(
                "/onboarding/finish",
                data={"csrf_token": csrf, "request_token": token},
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(rejected.status_code, 422)
            self.assertEqual(live.state.list_work_items(limit=200), [])
            accepted = client.post(
                "/onboarding/finish",
                data={
                    "csrf_token": csrf,
                    "request_token": token,
                    "live_acknowledgement": "on",
                },
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(accepted.status_code, 200)
            self.assertIn("Setup complete.", accepted.text)

            paper.record_successful_preview()
            paper_client, paper_csrf = paper.login()
            paper_result = paper_client.post(
                "/onboarding/finish",
                data={
                    "csrf_token": paper_csrf,
                    "request_token": "paper-initial-actions",
                },
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            self.assertEqual(paper_result.status_code, 200)
            self.assertIn("Setup complete.", paper_result.text)
        finally:
            live.close()
            paper.close()

    def test_account_run_history_pages_and_ignores_obsolete_filter_queries(self):
        harness = DashboardHarness()
        try:
            for index in range(55):
                harness.record_successful_preview(run_id=f"history-{index:03d}")
            client, _csrf = harness.login()

            response = client.get(
                f"/accounts/{ACCOUNT_ID}/runs?since=not-a-date&page=not-a-number"
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text.count('href="/runs/history-'), 50)
            self.assertIn('href="/runs/history-054"', response.text)
            self.assertIn(">Next<", response.text)
            self.assertNotIn(">Previous<", response.text)
            self.assertNotIn("Filter Runs", response.text)

            second = client.get(f"/accounts/{ACCOUNT_ID}/runs?page=2")
            self.assertEqual(second.text.count('href="/runs/history-'), 5)
            self.assertIn('href="/runs/history-000"', second.text)
            self.assertIn(">Previous<", second.text)
            self.assertNotIn(">Next<", second.text)
        finally:
            harness.close()


if __name__ == "__main__":
    unittest.main()
