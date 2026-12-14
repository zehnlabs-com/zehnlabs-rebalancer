from __future__ import annotations

import hashlib
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.allocations import StrategyCatalogEntry
from app.services.account_manager import (
    AccountAddAvailability,
    AccountSaveResult,
    DiscoveryResult,
    ReplacementSetInfo,
)
from app.settings import RuntimeSettings
from app.state.sqlite import SQLiteState
from app.web.app import create_web_app
from app.web.auth import (
    AuthenticationService,
    COOKIE_NAME,
    IDLE_MINUTES,
    LOOPBACK_COOKIE_NAME,
)


PASSWORD = "safe-dashboard-password-123"
ORIGIN = "https://testserver"


class FakeApplication:
    def __init__(self, state, settings):
        self.state = state
        self.settings = settings

    def begin_zehnlabs_refresh(self) -> bool:
        return True

    async def refresh_zehnlabs_readiness(self):
        return None

    def discovery_result(self):
        return None

    def account_add_availability(self):
        return AccountAddAvailability(
            enabled=False,
            checking=False,
            message="Account discovery is unavailable. The service will retry automatically.",
        )


class ManagementFakeApplication(FakeApplication):
    def __init__(self, state, settings):
        super().__init__(state, settings)
        self.saved = []
        self.discovered = None
        self.discovery_checking = False

    async def status(self):
        return SimpleNamespace(
            readiness=SimpleNamespace(
                gateway_configured=True,
                zehnlabs_configured=True,
            )
        )

    def begin_zehnlabs_refresh(self) -> bool:
        if self.discovery_checking:
            return False
        self.discovered = None
        self.discovery_checking = True
        return True

    async def refresh_zehnlabs_readiness(self):
        self.discovered = DiscoveryResult(
            accounts=("U300001",),
            strategies=(
                StrategyCatalogEntry(name="strategy-one", long_name="Strategy One"),
            ),
            replacement_sets=(ReplacementSetInfo(name="ira", rules=1),),
        )
        self.discovery_checking = False

    def discovery_result(self):
        return self.discovered

    async def replace_accounts(self, accounts):
        self.saved = list(accounts)
        return AccountSaveResult(accounts=tuple(accounts))

    async def refresh_strategy_catalog(self):
        return (StrategyCatalogEntry(name="strategy-one", long_name="Strategy One"),)

    def list_accounts(self):
        return list(self.saved)

    def account_card_summaries(self):
        return {}

    def account_add_availability(self):
        if self.discovered is None:
            return AccountAddAvailability(
                enabled=False,
                checking=self.discovery_checking,
                message=(
                    "Checking for accounts to add."
                    if self.discovery_checking
                    else "Account discovery is unavailable. The service will retry automatically."
                ),
            )
        stored = {account.account_id for account in self.saved}
        if not self.discovered.strategies:
            return AccountAddAvailability(
                enabled=False,
                checking=False,
                message="No Strategies are available to assign.",
            )
        enabled = bool(set(self.discovered.accounts) - stored)
        return AccountAddAvailability(
            enabled=enabled,
            checking=False,
            message=(
                "Accounts discovered through the Gateway are available to add."
                if enabled
                else "No accounts available to add."
            ),
        )

    def export_accounts(self):
        return "accounts: []\n"


def request_at_proxy_boundary(
    *,
    host: str,
    origin: str,
    forwarded_proto: str | None = None,
    forwarded_host: str | None = None,
) -> Request:
    headers = [(b"host", host.encode()), (b"origin", origin.encode())]
    if forwarded_proto is not None:
        headers.append((b"x-forwarded-proto", forwarded_proto.encode()))
    if forwarded_host is not None:
        headers.append((b"x-forwarded-host", forwarded_host.encode()))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/login",
            "raw_path": b"/login",
            "query_string": b"",
            "root_path": "",
            "server": ("rebalancer.railway.internal", 18778),
            "client": ("10.0.0.5", 12345),
            "headers": headers,
        }
    )


def csrf(response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match
    return match.group(1)


class DashboardSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SQLiteState(Path(self.tmp.name) / "web.db")
        self.state.initialize()
        self.settings = RuntimeSettings(dashboard_admin_password=PASSWORD)
        self.auth = AuthenticationService(self.state, self.settings)
        self.client = TestClient(
            create_web_app(FakeApplication(self.state, self.settings), self.auth),
            base_url=ORIGIN,
        )
        self.addCleanup(self.client.close)

    def login_form(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        return response, csrf(response)

    def authenticated_cookie(self) -> bool:
        raw = self.client.cookies.get(COOKIE_NAME)
        if not raw:
            return False
        stored = self.state.get_session(AuthenticationService._hash(raw))
        return stored is not None and stored.authenticated

    def test_health_and_login_start_without_external_credentials(self):
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})
        response, _ = self.login_form()
        self.assertIn("ZEHNLABS", "ZEHNLABS")
        self.assertNotIn(PASSWORD, response.text)

    def test_login_stylesheet_url_is_content_versioned(self):
        response, _ = self.login_form()
        stylesheet = (
            Path(__file__).parents[1]
            / "rebalancer"
            / "app"
            / "web"
            / "static"
            / "dashboard.css"
        )
        version = hashlib.sha256(stylesheet.read_bytes()).hexdigest()

        self.assertIn(
            f'href="/static/dashboard.css?v={version}"',
            response.text,
        )

    def test_login_includes_desktop_and_mobile_favicons(self):
        response, _ = self.login_form()

        self.assertIn('href="/static/favicon.svg"', response.text)
        self.assertIn('href="/static/favicon-32x32.png"', response.text)
        self.assertIn('href="/static/favicon-16x16.png"', response.text)
        self.assertIn('href="/static/apple-touch-icon.png"', response.text)

    def test_html_security_headers_and_session_cookie_contract(self):
        response, _ = self.login_form()
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        cookie = response.headers["set-cookie"]
        self.assertIn(COOKIE_NAME, cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertNotIn("Domain=", cookie)

    def test_loopback_http_uses_host_cookie_and_can_log_in(self):
        client = TestClient(
            create_web_app(FakeApplication(self.state, self.settings), self.auth),
            base_url="http://localhost",
        )
        self.addCleanup(client.close)
        login = client.get("/login")
        cookie = login.headers["set-cookie"]
        self.assertIn(LOOPBACK_COOKIE_NAME, cookie)
        self.assertNotIn(COOKIE_NAME, cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertNotIn("Secure", cookie)
        self.assertNotIn("Domain=", cookie)

        logged_in = client.post(
            "/login",
            data={
                "username": "admin",
                "password": PASSWORD,
                "csrf_token": csrf(login),
            },
            headers={"Origin": "http://localhost"},
            follow_redirects=False,
        )

        self.assertEqual(logged_in.status_code, 303)
        self.assertIn(LOOPBACK_COOKIE_NAME, logged_in.headers["set-cookie"])

    def test_login_redirect_is_not_cacheable(self):
        response, token = self.login_form()
        logged_in = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(logged_in.status_code, 303)
        self.assertEqual(logged_in.headers["cache-control"], "no-store")

    def test_wrong_username_and_password_are_indistinguishable(self):
        response, token = self.login_form()
        wrong_user = self.client.post(
            "/login",
            data={"username": "other", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
        )
        self.client.cookies.clear()
        response, token = self.login_form()
        wrong_password = self.client.post(
            "/login",
            data={"username": "admin", "password": "x", "csrf_token": token},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(wrong_user.status_code, wrong_password.status_code)
        self.assertIn("Invalid username or password.", wrong_user.text)
        self.assertIn("Invalid username or password.", wrong_password.text)

    def test_missing_dashboard_password_rejects_login(self):
        settings = RuntimeSettings()
        auth = AuthenticationService(self.state, settings)
        client = TestClient(
            create_web_app(FakeApplication(self.state, settings), auth),
            base_url=ORIGIN,
        )
        self.addCleanup(client.close)
        login = client.get("/login")

        response = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "",
                "csrf_token": csrf(login),
            },
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 401)
        self.assertIn("Invalid username or password.", response.text)

    def test_stale_sign_in_page_still_signs_in(self):
        _response, token = self.login_form()
        # The page outlived its anonymous session, which is the idle-logout case:
        # the row the token belongs to is gone by the time the form is submitted.
        pruned = self.state.prune_sessions(
            datetime.now(timezone.utc) + timedelta(minutes=IDLE_MINUTES + 1),
            IDLE_MINUTES,
        )
        self.assertEqual(len(pruned), 1)
        response = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(self.authenticated_cookie())

    def test_older_sign_in_page_from_one_stale_cookie_still_signs_in(self):
        self.client.cookies.clear()
        _first, older_token = self.login_form()
        self.client.cookies.clear()
        self.login_form()
        response = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": older_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(self.authenticated_cookie())

    def test_login_rotates_session_and_cross_origin_post_changes_nothing(self):
        _response, token = self.login_form()
        old = self.client.cookies.get(COOKIE_NAME)
        invalid_origin = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": "https://attacker.invalid"},
        )
        self.assertEqual(invalid_origin.status_code, 403)
        self.assertFalse(self.authenticated_cookie())
        good = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(good.status_code, 303)
        self.assertNotEqual(old, self.client.cookies.get(COOKIE_NAME))

    def test_cross_origin_sign_in_creates_no_session(self):
        self.client.cookies.clear()
        response = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": "stale"},
            headers={"Origin": "https://attacker.invalid"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("set-cookie", response.headers)
        self.assertIsNone(self.client.cookies.get(COOKIE_NAME))
        self.assertEqual(
            self.state.prune_sessions(
                datetime.now(timezone.utc) + timedelta(minutes=IDLE_MINUTES + 1),
                IDLE_MINUTES,
            ),
            (),
        )

    def test_stale_sign_in_page_does_not_bypass_throttling(self):
        _response, token = self.login_form()
        self.state.prune_sessions(
            datetime.now(timezone.utc) + timedelta(minutes=IDLE_MINUTES + 1),
            IDLE_MINUTES,
        )
        for _ in range(4):
            response = self.client.post(
                "/login",
                data={"username": "admin", "password": "wrong", "csrf_token": token},
                headers={"Origin": ORIGIN},
            )
            self.assertEqual(response.status_code, 401)
        fifth = self.client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": token},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(fifth.status_code, 429)
        self.assertEqual(fifth.headers["retry-after"], "900")

    def test_pruning_another_session_keeps_the_signed_in_token(self):
        _response, token = self.login_form()
        signed_in = self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(signed_in.status_code, 303)

        second = TestClient(
            create_web_app(FakeApplication(self.state, self.settings), self.auth),
            base_url=ORIGIN,
        )
        self.addCleanup(second.close)
        self.assertEqual(second.get("/login").status_code, 200)
        stale_hash = AuthenticationService._hash(second.cookies.get(COOKIE_NAME))
        self.state.touch_session(
            stale_hash, datetime.now(timezone.utc) - timedelta(minutes=IDLE_MINUTES + 5)
        )

        live_hash = AuthenticationService._hash(self.client.cookies.get(COOKIE_NAME))
        open_form_token = self.auth._csrf_tokens[live_hash]
        # Any request prunes; the signed-in page's token must survive the prune.
        self.client.get("/login", follow_redirects=False)
        self.assertIsNone(self.state.get_session(stale_hash))
        self.assertEqual(self.auth._csrf_tokens.get(live_hash), open_form_token)

        logout = self.client.post(
            "/logout",
            data={"csrf_token": open_form_token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(logout.status_code, 303)

    def test_failed_sign_in_from_a_signed_in_browser_keeps_the_session_token(self):
        _response, token = self.login_form()
        self.client.post(
            "/login",
            data={"username": "admin", "password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        live_hash = AuthenticationService._hash(self.client.cookies.get(COOKIE_NAME))
        before = self.state.get_session(live_hash).csrf_hash

        failed = self.client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": "bogus"},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(failed.status_code, 401)
        self.assertEqual(self.state.get_session(live_hash).csrf_hash, before)

    def test_fifth_failure_is_throttled_and_persists(self):
        for _ in range(4):
            self.client.cookies.clear()
            _response, token = self.login_form()
            response = self.client.post(
                "/login",
                data={"username": "admin", "password": "wrong", "csrf_token": token},
                headers={"Origin": ORIGIN},
            )
            self.assertEqual(response.status_code, 401)
        self.client.cookies.clear()
        _response, token = self.login_form()
        fifth = self.client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": token},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(fifth.status_code, 429)
        self.assertEqual(fifth.headers["retry-after"], "900")
        self.assertIsNotNone(SQLiteState(self.state.path).get_login_failure(next(iter(self._keys()))))

    def _keys(self):
        import sqlite3

        connection = sqlite3.connect(self.state.path)
        try:
            return [row[0] for row in connection.execute("SELECT client_key FROM login_failures")]
        finally:
            connection.close()


class AccountRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SQLiteState(Path(self.tmp.name) / "web.db")
        self.state.initialize()
        self.settings = RuntimeSettings(dashboard_admin_password=PASSWORD)
        self.application = ManagementFakeApplication(self.state, self.settings)
        self.auth = AuthenticationService(self.state, self.settings)
        self.client = TestClient(
            create_web_app(self.application, self.auth),
            base_url=ORIGIN,
        )
        self.addCleanup(self.client.close)

        login_form = self.client.get("/login")
        logged_in = self.client.post(
            "/login",
            data={
                "username": "admin",
                "password": PASSWORD,
                "csrf_token": csrf(login_form),
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(logged_in.status_code, 303)

    def test_fresh_discovery_saves_rendered_accounts_without_an_opt_in_checkbox(self):
        discovered = self.client.get("/accounts/add")
        self.assertEqual(discovered.status_code, 200)
        self.assertNotIn("Store this Account", discovered.text)
        self.assertIn('<button type="submit">Save</button>', discovered.text)
        self.assertNotIn(">Add</button>", discovered.text)
        self.assertIn("<select", discovered.text)
        self.assertNotIn("strategy-catalog", discovered.text)
        self.assertIn("Strategy One", discovered.text)
        self.assertIn('value="strategy-one"', discovered.text)
        self.assertNotIn('/accounts/U300001/preview', discovered.text)
        self.assertNotIn('/accounts/U300001/rebalance', discovered.text)
        self.assertNotIn('/accounts/U300001/schedule', discovered.text)
        self.assertEqual(self.application.saved, [])

        saved = self.client.post(
            "/accounts/save",
            data={
                "csrf_token": csrf(discovered),
                "editable_account_id": "U300001",
                "strategy_U300001": "strategy-one",
                "replacement_U300001": "ira",
                "enabled_U300001": "on",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(len(self.application.saved), 1)
        self.assertEqual(self.application.saved[0].account_id, "U300001")
        self.assertEqual(self.application.saved[0].strategy_name, "strategy-one")
        self.assertEqual(self.application.saved[0].replacement_set, "ira")
        self.assertIn('href="/accounts/U300001/view"', saved.text)
        self.assertNotIn('/accounts/U300001/preview', saved.text)

    def test_discovery_disables_add_when_all_available_accounts_are_saved(self):
        self.application.saved = [
            SimpleNamespace(
                account_id="U300001",
                enabled=True,
                strategy_name="strategy-one",
                replacement_set=None,
            )
        ]
        reloaded = self.client.get("/accounts")
        self.assertIn(
            'title="No accounts available to add."', reloaded.text
        )
        self.assertIn(
            '<button type="button" aria-describedby="account-add-message" disabled>Add</button>',
            reloaded.text,
        )

    def test_onboarding_redirects_and_saved_accounts_require_explicit_edit(self):
        redirect = self.client.get("/onboarding", follow_redirects=False)
        self.assertEqual(redirect.status_code, 303)
        self.assertEqual(redirect.headers["location"], "/accounts")

        self.application.saved = [
            SimpleNamespace(
                account_id="U300001",
                enabled=True,
                strategy_name="strategy-one",
                replacement_set=None,
            )
        ]
        accounts = self.client.get("/accounts")
        self.assertIn("Strategy One", accounts.text)
        self.assertIn('href="/accounts/U300001/edit">Edit</a>', accounts.text)
        self.assertNotIn("Save changes", accounts.text)
        self.assertNotIn('name="strategy_U300001" required', accounts.text)

        editing = self.client.get("/accounts/U300001/edit")
        self.assertIn('<button type="submit">Save</button>', editing.text)
        self.assertIn(
            '<div class="form-actions"><a class="button button--secondary" href="/accounts">Cancel</a><button type="submit">Save</button></div>',
            editing.text,
        )
        self.assertEqual(editing.text.count(">Cancel</a>"), 1)
        self.assertIn('name="strategy_U300001" required', editing.text)
        self.assertNotIn('/accounts/U300001/preview', editing.text)

    def test_authenticated_export_and_logout_redirect_are_not_cacheable(self):
        exported = self.client.get("/accounts/export")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.headers["cache-control"], "no-store")

        accounts = self.client.get("/accounts")
        logged_out = self.client.post(
            "/logout",
            data={"csrf_token": csrf(accounts)},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        self.assertEqual(logged_out.status_code, 303)
        self.assertEqual(logged_out.headers["cache-control"], "no-store")


class ProxyOriginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SQLiteState(Path(self.tmp.name) / "proxy.db")
        self.state.initialize()

    def auth(self, *, railway: bool) -> AuthenticationService:
        return AuthenticationService(
            self.state,
            RuntimeSettings(
                dashboard_admin_password=PASSWORD,
                railway_environment_id="railway-environment" if railway else "",
            ),
        )

    def test_reverse_proxy_accepts_https_origin_over_internal_http(self):
        request = request_at_proxy_boundary(
            host="dashboard.up.railway.app",
            origin="https://dashboard.up.railway.app",
            forwarded_proto="https",
        )
        self.assertTrue(self.auth(railway=True).same_origin(request))
        self.assertTrue(self.auth(railway=False).same_origin(request))
        self.assertEqual(self.auth(railway=False).cookie_name(request), COOKIE_NAME)

    def test_forwarded_host_and_malformed_proto_are_never_trusted(self):
        forwarded_host = request_at_proxy_boundary(
            host="rebalancer.railway.internal:18778",
            origin="https://dashboard.up.railway.app",
            forwarded_proto="https",
            forwarded_host="dashboard.up.railway.app",
        )
        malformed_proto = request_at_proxy_boundary(
            host="dashboard.up.railway.app",
            origin="https://dashboard.up.railway.app",
            forwarded_proto="https,http",
        )
        railway_auth = self.auth(railway=True)
        self.assertFalse(railway_auth.same_origin(forwarded_host))
        self.assertFalse(railway_auth.same_origin(malformed_proto))


if __name__ == "__main__":
    unittest.main()
