"""WP7 acceptance: notifications (PRD §11, §16.2)."""

import logging
import sys
import unittest
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import ValidationError
from yarl import URL

_ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ / "rebalancer"))

from app.results import (  # noqa: E402
    AccountRunResult,
    BuyAcknowledgement,
    BuyOrderResult,
    ExecutedOrder,
    FailureReason,
    NoteOut,
    PlannedOrderOut,
    RunOutcome,
    RunRecord,
    WorkAction,
)
from app.services.notification_service import (  # noqa: E402
    Message,
    NotificationContext,
    NotificationKind,
    WebhookNotifier,
    render,
)
from app.state.models import (  # noqa: E402
    NotificationPostFormat,
    NotificationProvider,
    NotificationSettings,
    RetryDecision,
    RetryDisposition,
    WorkItem,
    WorkSource,
    WorkStatus,
)
from app.state.sqlite import SQLiteState  # noqa: E402

ACCOUNT_ID = "U123456"


def base_result(**kw) -> AccountRunResult:
    data = dict(
        run_id="20261120-155210-U123456-a3f9",
        account_id=ACCOUNT_ID,
        strategy_name="etf-blend-200-35",
        mode="live",
        source="signal",
        outcome=RunOutcome.SUCCEEDED,
    )
    data.update(kw)
    data["record"] = RunRecord(
        run_id=data["run_id"],
        account_id=data["account_id"],
        strategy_name=data["strategy_name"],
        mode=data["mode"],
        source=data["source"],
        started_at="2026-11-20T20:52:10Z",
        finished_at="2026-11-20T20:52:10Z",
        outcome=data["outcome"],
        failure_reason=data.get("failure_reason"),
        error_message=data.get("error_message"),
    )
    return AccountRunResult(**data)


class RenderTests(unittest.TestCase):
    def test_success_title_and_key_lines(self):
        result = base_result(
            executed=[ExecutedOrder(symbol="XLE", side="SELL", quantity=100,
                                    filled_quantity=100, average_fill_price=84.95,
                                    status="FILLED")],
            buy_orders=[BuyOrderResult(
                symbol="TLT",
                requested_quantity=12,
                limit_price=92.11,
                acknowledgement=BuyAcknowledgement.ACCEPTED,
                broker_status="Submitted",
            )],
            value_end=104031.45, estimated_cash_remaining=335.0,
            notes=[NoteOut(level="info", text="Priced XLE from last trade (no live quote).")],
        )
        msg = render(result, NotificationContext(kind=NotificationKind.SUCCESS))
        self.assertEqual(msg.title, "✅ Rebalance complete")
        self.assertIn("Account: U***456", msg.body)
        self.assertIn("Strategy: ETF Blend 200-35", msg.body)
        self.assertIn("Source: Signal", msg.body)
        self.assertIn(
            "Time: 2026-11-20 15:52 EST (America/New_York)", msg.body
        )
        self.assertNotIn(result.run_id, msg.body)
        self.assertIn("Orders: 1 sells, 1 buys", msg.body)
        self.assertIn(
            "Required sells filled and your broker accepted all required buys.", msg.body
        )
        self.assertIn("Portfolio value ≈ $104,031.45", msg.body)
        self.assertIn("Estimated remaining cash ≈ $335.00", msg.body)
        self.assertIn("Priced XLE from last trade (no live quote).", msg.body)

    def test_each_kind_title_and_key_line(self):
        cases = [
            (NotificationKind.SUCCESS, "✅ Rebalance complete", "Orders:"),
            (
                NotificationKind.FAILED_WILL_RETRY,
                "⚠️ Rebalance failed: will retry",
                "Next-open retry:",
            ),
            (
                NotificationKind.QUEUED_MARKET_CLOSED,
                "🕒 Market closed: rebalance queued",
                "Next-open retry will run:",
            ),
            (
                NotificationKind.FAILED_FINAL,
                "❌ Rebalance failed: not retried",
                "This rebalance attempt will not be automatically retried.",
            ),
            (NotificationKind.SKIPPED_FINAL, "⏭️ Rebalance request skipped", "already running"),
            (NotificationKind.PREVIEW, "🔎 Rebalance preview", "Portfolio value ≈"),
            (NotificationKind.PREVIEW_FAILED, "❌ Rebalance preview failed", "Error:"),
        ]
        for kind, title, key in cases:
            with self.subTest(kind=kind):
                kw = {"outcome": RunOutcome.FAILED, "error_message": "boom"}
                if kind == NotificationKind.SUCCESS:
                    kw = {"value_end": 1.0, "estimated_cash_remaining": 2.0}
                if kind == NotificationKind.PREVIEW:
                    kw = {"planned_sells": [PlannedOrderOut(symbol="XLE", side="SELL",
                                                            quantity=55, limit_price=None)],
                          "planned_buys": [PlannedOrderOut(symbol="TLT", side="BUY",
                                                           quantity=62, limit_price=92.11)],
                          "value_end": 1000.0}
                result = base_result(**kw)
                ctx = NotificationContext(kind=kind)
                if kind in (NotificationKind.FAILED_WILL_RETRY, NotificationKind.QUEUED_MARKET_CLOSED):
                    ctx = _retry_context(kind)
                msg = render(result, ctx)
                self.assertEqual(msg.title, title)
                self.assertIn(key, msg.body)
                self.assertNotIn(result.run_id, msg.body)
                self.assertNotIn(ACCOUNT_ID, msg.body)

    def test_preview_order_lines_and_cap(self):
        result = base_result(
            planned_sells=[PlannedOrderOut(symbol="XLE", side="SELL", quantity=55, limit_price=None)],
            planned_buys=[PlannedOrderOut(symbol="TLT", side="BUY", quantity=62, limit_price=92.11)],
            value_end=104031.45,
        )
        msg = render(result, NotificationContext(kind=NotificationKind.PREVIEW))
        self.assertIn("Planned: 1 sells, 1 buys", msg.body)
        self.assertIn("SELL 55 XLE (market)", msg.body)
        self.assertIn("BUY 62 TLT ≤ $92.11", msg.body)
        self.assertIn("Portfolio value ≈ $104,031.45", msg.body)

    def test_body_capped_at_3500_bytes_with_200_notes(self):
        result = base_result(
            notes=[NoteOut(level="info", text=f"note {i}") for i in range(200)]
        )
        msg = render(result, NotificationContext(kind=NotificationKind.SUCCESS))
        self.assertLessEqual(len(msg.body.encode("utf-8")), 3500)

    def test_long_body_is_truncated_without_run_id(self):
        long_text = "x" * 120
        result = base_result(
            notes=[NoteOut(level="info", text=f"{long_text} {i}") for i in range(200)]
        )
        msg = render(result, NotificationContext(kind=NotificationKind.SUCCESS))
        self.assertLessEqual(len(msg.body.encode("utf-8")), 3500)
        self.assertIn("…and", msg.body)
        self.assertIn("see logs", msg.body)
        self.assertNotIn(result.run_id, msg.body)

    def test_sensitive_identifiers_are_redacted_at_render_boundary(self):
        result = base_result(
            outcome=RunOutcome.FAILED,
            error_message=f"Account {ACCOUNT_ID} is unavailable for run "
                          "20261120-155210-U123456-a3f9.",
            notes=[NoteOut(level="warning", text=f"Check account {ACCOUNT_ID}.")],
        )
        for kind in (
            NotificationKind.SUCCESS,
            NotificationKind.FAILED_WILL_RETRY,
            NotificationKind.FAILED_FINAL,
            NotificationKind.PREVIEW,
            NotificationKind.PREVIEW_FAILED,
        ):
            with self.subTest(kind=kind):
                msg = render(result, NotificationContext(kind=kind))
                self.assertNotIn(ACCOUNT_ID, msg.body)
                self.assertNotIn(result.run_id, msg.body)

    def test_masks_valid_account_id_without_three_consecutive_digits(self):
        result = base_result(account_id="A1B2C3", run_id="safe-run")
        msg = render(result, NotificationContext(kind=NotificationKind.SUCCESS))
        self.assertIn("Account: A*B*C*", msg.body)
        self.assertNotIn("A1B2C3", msg.body)

    def test_what_happened_lines(self):
        none = base_result(outcome=RunOutcome.FAILED, error_message="e")
        body = render(none, NotificationContext(kind=NotificationKind.FAILED_FINAL)).body
        self.assertIn("No sells filled.", body)

        partial = base_result(
            outcome=RunOutcome.FAILED, error_message="e",
            executed=[ExecutedOrder(symbol="XLE", side="SELL", quantity=40,
                                    filled_quantity=30, average_fill_price=84.97,
                                    status="WORKING")],
            planned_sells=[PlannedOrderOut(symbol="XLE", side="SELL", quantity=40, limit_price=None)],
            planned_buys=[PlannedOrderOut(symbol="GLD", side="BUY", quantity=12,
                                          limit_price=250.0)],
            buy_orders=[
                BuyOrderResult(
                    symbol="GLD",
                    requested_quantity=12,
                    limit_price=250.0,
                    acknowledgement=BuyAcknowledgement.NOT_ACKNOWLEDGED,
                    broker_status="PendingSubmit",
                )
            ],
        )
        body = render(partial, _retry_context(NotificationKind.FAILED_WILL_RETRY)).body
        self.assertIn("SOLD 30 of 40 XLE", body)
        self.assertIn(
            "Your broker did not accept all orders and currently the account may not be in the desired state.",
            body,
        )
        self.assertIn("Uncertain buys: BUY 12 GLD ≤ $250.00 (not acknowledged)", body)
        self.assertNotIn("filled", body.split("Uncertain buys:", 1)[1])

    def test_retry_message_describes_durable_created_or_reused_work(self):
        failed = base_result(outcome=RunOutcome.FAILED, error_message="e")
        created = render(
            failed,
            _retry_context(NotificationKind.FAILED_WILL_RETRY),
        ).body
        self.assertIn("2026-11-21 09:35 EST (America/New_York)", created)
        self.assertIn("An automatic retry was scheduled.", created)
        self.assertIn("Next-open retry", created)
        self.assertIn("next market open", created)

        reused_scheduled = render(
            failed,
            _retry_context(
                NotificationKind.FAILED_WILL_RETRY,
                disposition=RetryDisposition.REUSED,
                source=WorkSource.SCHEDULED,
            ),
        ).body
        self.assertIn("already scheduled", reused_scheduled)
        self.assertIn("next market open", reused_scheduled)

        reused_immediate = render(
            failed,
            _retry_context(
                NotificationKind.FAILED_WILL_RETRY,
                disposition=RetryDisposition.REUSED,
                source=WorkSource.DASHBOARD,
                execute_at="2026-11-20T20:50:00.000000Z",
            ),
        ).body
        self.assertIn("2026-11-20 15:50 EST (America/New_York)", reused_immediate)
        self.assertNotIn("next market open", reused_immediate.lower())

        final = render(
            failed.model_copy(update={"source": "dashboard"}),
            NotificationContext(kind=NotificationKind.FAILED_FINAL),
        ).body
        self.assertIn(
            "This rebalance attempt will not be automatically retried.", final
        )

    def test_retry_sentences_are_not_duplicated_from_run_notes(self):
        retry_sentence = "An automatic retry was scheduled."
        will_retry = base_result(
            outcome=RunOutcome.FAILED,
            error_message="e",
            notes=[NoteOut(level="info", text=retry_sentence)],
        )
        retry_body = render(
            will_retry,
            _retry_context(NotificationKind.FAILED_WILL_RETRY),
        ).body
        self.assertEqual(retry_body.count(retry_sentence), 1)

        no_retry_sentence = "This rebalance attempt will not be automatically retried."
        final = will_retry.model_copy(update={
            "source": "dashboard",
            "notes": [NoteOut(level="info", text=no_retry_sentence)],
        })
        final_body = render(
            final, NotificationContext(kind=NotificationKind.FAILED_FINAL)
        ).body
        self.assertEqual(final_body.count(no_retry_sentence), 1)

    def test_ntfy_omits_optimizer_cash_and_broker_error_notes(self):
        result = base_result(
            notes=[
                NoteOut(level="warning", text="Not enough cash for all buys: M reduced by 1 share."),
                NoteOut(
                    level="info",
                    text="A: target $40.00 would buy less than one share at $100.00; not bought.",
                ),
                NoteOut(level="warning", text="Broker error 201: Order rejected."),
            ]
        )

        body = render(result, NotificationContext(kind=NotificationKind.SUCCESS)).body

        self.assertNotIn("Not enough cash", body)
        self.assertNotIn("less than one share", body)
        self.assertNotIn("Broker error 201: Order rejected.", body)

    def test_source_labels_and_strategy_busy_message(self):
        for source, label in [
            ("signal", "Signal"),
            ("dashboard", "Dashboard"),
            ("initial", "Initial setup"),
            ("scheduled", "Scheduled"),
            ("retry", "Next-open retry"),
        ]:
            with self.subTest(source=source):
                result = base_result(source=source)
                body = render(
                    result, NotificationContext(kind=NotificationKind.SUCCESS)
                ).body
                self.assertIn(f"Source: {label}", body)

        busy = base_result(
            source="scheduled",
            outcome=RunOutcome.FAILED,
            failure_reason=FailureReason.STRATEGY_BUSY,
        )
        body = render(
            busy, NotificationContext(kind=NotificationKind.FAILED_FINAL)
        ).body
        self.assertIn(
            "The strategy was already running; this request did not reach the broker.",
            body,
        )
        self.assertIn(
            "This rebalance attempt will not be automatically retried.", body
        )


def _retry_context(
    kind,
    *,
    disposition=RetryDisposition.CREATED,
    source=WorkSource.RETRY,
    execute_at="2026-11-21T14:35:00.000000Z",
):
    item = WorkItem(
        work_id="retry-work",
        submission_id="retry-submission",
        account_id=ACCOUNT_ID,
        action=WorkAction.REBALANCE,
        source=source,
        status=WorkStatus.PENDING,
        execute_at=execute_at,
        request_token_hash="0" * 64,
        created_at="2026-11-20T20:52:10.000000Z",
    )
    return NotificationContext(
        kind=kind,
        retry_decision=RetryDecision(disposition=disposition, item=item),
    )


class NotificationSettingsTests(unittest.TestCase):
    def test_webhook_destination_is_hidden_from_representations(self):
        settings = NotificationSettings(
            provider=NotificationProvider.WEBHOOK,
            destination="https://hooks.example.test/run?key=synthetic-secret",
        )
        self.assertNotIn("synthetic-secret", str(settings))

    def test_webhook_settings_reject_malformed_urls(self):
        for destination in (
            r"https://hooks.example.test\wrong/path",
            "https://hooks.example.test/invalid\x00path",
            "https://hooks.example.test/notify%zz",
            "https://hooks.example.test/notify?token=example%",
            "https://|.test/notify",
            "https://hooks.example.test/path{value}",
            "https://hooks.example.test/notify?token=a|b",
            "https://user|name@hooks.example.test/notify",
            "https://éxample.test/café?token=a|b",
        ):
            with self.subTest(destination=destination), self.assertRaisesRegex(
                ValidationError, "Enter a valid HTTP or HTTPS"
            ):
                NotificationSettings(
                    provider=NotificationProvider.WEBHOOK, destination=destination
                )

    def test_webhook_settings_encode_unicode_without_rewriting_escapes(self):
        settings = NotificationSettings(
            provider=NotificationProvider.WEBHOOK,
            destination="https://éxample.test/café?token=a%2Fb%2Bc",
        )
        url = settings.post_url()
        self.assertEqual(url.raw_host, "xn--xample-9ua.test")
        self.assertEqual(url.raw_path_qs, "/caf%C3%A9?token=a%2Fb%2Bc")

    def test_webhook_settings_preserve_escaped_request_target_on_ipv6(self):
        target = "/notify%7bvalue%7D?token=a%2fb%7C+%25"
        settings = NotificationSettings(
            provider=NotificationProvider.WEBHOOK,
            destination=f"http://[::1]:8080{target}",
        )
        url = settings.post_url()
        self.assertEqual(url.raw_host, "::1")
        self.assertEqual(url.port, 8080)
        self.assertEqual(url.raw_path_qs, target)

    def test_ntfy_rejects_a_path_or_query_as_the_topic(self):
        with self.assertRaisesRegex(ValidationError, "Enter an ntfy topic"):
            NotificationSettings(enabled=True, destination="topic?token=secret")


class WebhookNotifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_skips_delivery(self):
        with patch("app.services.notification_service.aiohttp.ClientSession") as session:
            await WebhookNotifier(NotificationSettings).send(
                base_result(), NotificationContext(kind=NotificationKind.SUCCESS)
            )
        session.assert_not_called()

    async def test_send_message_delivers_a_non_run_message(self):
        message = Message(
            title="\u26a0\ufe0f Brokerage connection disrupted",
            body="Connection to your brokerage has been disrupted.",
            tags=["warning"],
        )
        settings = NotificationSettings(enabled=True, destination="synthetic-topic")
        logger = logging.getLogger("test_send_message")
        with patch(
            "app.services.notification_service.aiohttp.ClientSession"
        ) as client_session:
            session = MagicMock()
            client_session.return_value.__aenter__.return_value = session
            session.post.return_value.__aenter__.return_value.status = 200
            with self.assertNoLogs(logger, level="ERROR"):
                await WebhookNotifier(
                    lambda: settings, logger=logger
                ).send_message(message)
        session.post.assert_called_once_with(
            URL("https://ntfy.sh/synthetic-topic"),
            data=b"Connection to your brokerage has been disrupted.",
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Title": message.title,
                "Priority": "default",
                "Tags": "warning",
            },
            allow_redirects=False,
        )

    async def test_send_message_is_silent_when_notifications_are_disabled(self):
        with patch("app.services.notification_service.aiohttp.ClientSession") as session:
            await WebhookNotifier(NotificationSettings).send_message(
                Message(title="title", body="body", tags=[])
            )
        session.assert_not_called()

    async def test_send_message_failure_is_logged_not_raised(self):
        logger = logging.getLogger("test_send_message_failure")
        settings = NotificationSettings(enabled=True, destination="synthetic-topic")
        with patch(
            "app.services.notification_service.aiohttp.ClientSession"
        ) as client_session:
            client_session.side_effect = RuntimeError("raw-secret")
            with self.assertLogs(logger, level="ERROR") as captured:
                await WebhookNotifier(lambda: settings, logger=logger).send_message(
                    Message(title="title", body="body", tags=[])
                )
        output = "\n".join(captured.output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn("raw-secret", output)

    async def test_each_send_uses_latest_sqlite_settings_and_expected_payload(self):
        url = "https://hooks.example.test/path%2Frun?callback=path%2Fto%2Fresource"
        result = base_result()
        context = NotificationContext(kind=NotificationKind.SUCCESS)
        message = render(result, context)
        logger = logging.getLogger("test_webhook_payload")
        text_request = {
            "data": message.body.encode("utf-8"),
            "headers": {
                "Content-Type": "text/plain; charset=utf-8",
                "Title": message.title,
                "Priority": "default",
                "Tags": ",".join(message.tags),
            },
        }
        scenarios = (
            (
                NotificationSettings(enabled=True, destination="synthetic-topic"),
                URL("https://ntfy.sh/synthetic-topic"),
                200,
                text_request,
            ),
            (
                NotificationSettings(
                    enabled=True,
                    provider=NotificationProvider.WEBHOOK,
                    destination=url,
                ),
                URL(url, encoded=True),
                200,
                text_request,
            ),
            (
                NotificationSettings(
                    enabled=True,
                    provider=NotificationProvider.WEBHOOK,
                    destination=url,
                    post_format=NotificationPostFormat.JSON,
                ),
                URL(url, encoded=True),
                204,
                {
                    "json": {
                        "title": message.title,
                        "message": message.body,
                        "tags": message.tags,
                    },
                },
            ),
        )
        with TemporaryDirectory() as directory:
            state = SQLiteState(Path(directory) / "test-rebalancer.db")
            state.initialize()
            notifier = WebhookNotifier(state.get_notification_settings, logger=logger)
            for settings, target, status, payload in scenarios:
                state.save_notification_settings(settings)
                with self.subTest(provider=settings.provider, status=status), patch(
                    "app.services.notification_service.aiohttp.ClientSession"
                ) as client_session:
                    session = MagicMock()
                    client_session.return_value.__aenter__.return_value = session
                    session.post.return_value.__aenter__.return_value.status = status
                    with self.assertNoLogs(logger, level="ERROR"):
                        await notifier.send(result, context)
                    client_session.assert_called_once()
                    self.assertEqual(client_session.call_args.kwargs["timeout"].total, 10)
                    session.post.assert_called_once_with(
                        target, allow_redirects=False, **payload
                    )

    async def test_private_ntfy_url_sends_token_as_basic_auth(self):
        token = "tk_synthetic_access_token"
        received: list[tuple[str, str | None, str]] = []
        result = base_result()
        context = NotificationContext(kind=NotificationKind.SUCCESS)

        async def receive(request: web.Request) -> web.Response:
            received.append((request.path, request.headers.get("Authorization"), await request.text()))
            return web.Response(status=204)

        app = web.Application()
        app.router.add_post("/private-topic", receive)
        async with TestServer(app, host="127.0.0.1") as server:
            endpoint = server.make_url("/private-topic")
            settings = NotificationSettings(
                enabled=True,
                provider=NotificationProvider.WEBHOOK,
                destination=f"http://:{token}@{endpoint.raw_authority}{endpoint.raw_path}",
            )
            logger = logging.getLogger("test_private_ntfy_auth")
            with self.assertNoLogs(logger, level="ERROR"):
                await WebhookNotifier(lambda: settings, logger=logger).send(result, context)

        authorization = "Basic " + b64encode(f":{token}".encode("ascii")).decode("ascii")
        self.assertEqual(received, [("/private-topic", authorization, render(result, context).body)])

    async def test_notification_failure_does_not_log_exception_or_url(self):
        notifier = WebhookNotifier(
            lambda: NotificationSettings(
                enabled=True,
                provider=NotificationProvider.WEBHOOK,
                destination="https://hooks.example.test/synthetic-secret",
            ),
            logger=logging.getLogger("test_webhook_exception"),
        )
        with patch.object(
            notifier,
            "_post",
            side_effect=RuntimeError("synthetic-secret"),
        ), self.assertLogs("test_webhook_exception", level="ERROR") as captured:
            await notifier.send(
                base_result(), NotificationContext(kind=NotificationKind.SUCCESS)
            )

        self.assertNotIn("synthetic-secret", "\n".join(captured.output))

    async def test_unsuccessful_response_does_not_log_url(self):
        notifier = WebhookNotifier(
            lambda: NotificationSettings(
                enabled=True,
                provider=NotificationProvider.WEBHOOK,
                destination="https://hooks.example.test/synthetic-secret",
            ),
            logger=logging.getLogger("test_webhook_status"),
        )
        with (
            patch("app.services.notification_service.aiohttp.ClientSession") as client_session,
            self.assertLogs("test_webhook_status", level="ERROR") as captured,
        ):
            session = MagicMock()
            client_session.return_value.__aenter__.return_value = session
            session.post.return_value.__aenter__.return_value.status = 503
            await notifier.send(
                base_result(), NotificationContext(kind=NotificationKind.SUCCESS)
            )

        output = "\n".join(captured.output)
        self.assertIn("Notification POST returned HTTP 503", output)
        self.assertNotIn("synthetic-secret", output)
