"""WP6 acceptance tests: rebalance_account with fakes (PRD §8)."""

import asyncio
import io
import logging
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ib_async import IB, Stock

import sys as _sys

REPO = Path(__file__).resolve().parents[1]
_sys.path.insert(0, str(REPO / "rebalancer"))

from app_config import AppConfig, IBKRConfig  # noqa: E402
from broker_connector_base import (  # noqa: E402
    AccountDataError,
    AccountState,
    NoPriceError,
    OrderRequest,
    OrderState,
    OrderStatus,
    Position,
    Quote,
    Side,
    WorkingOrder,
)
from ibkr_connector import IBKRConnection  # noqa: E402
from rebalance_calculator import OptimizationError, PlannedOrder, plan_buys  # noqa: E402

from app.accounts import AccountConfig  # noqa: E402
from app.allocations import AllocationsUnavailable  # noqa: E402
from app.rebalance import (  # noqa: E402
    UNEXPECTED_ORDER_PLACEMENT_MESSAGE,
    RunDeps,
    _wait_for_orders,
    rebalance_account as _rebalance_account,
)
from app.results import (  # noqa: E402
    BuyAcknowledgement,
    ExecutionStage,
    INTERNAL_ERROR_MESSAGE,
    FailureReason,
    RunMode,
    RunOutcome,
    RunSource,
)
from app.services.notification_service import (  # noqa: E402
    NotificationContext,
    NotificationKind,
    render,
)
from app.settings import RuntimeSettings  # noqa: E402

from fakes import FakeAllocations, FakeBrokerConnection, FakeClock  # noqa: E402

ACCOUNT = AccountConfig(account_id="U123456", type="paper", enabled=True,
                        strategy_name="strategy-one")

ALLOCS = {"strategy-one": {"SPY": 0.45, "TLT": 0.35, "GLD": 0.20}}
QUOTES = {
    "SPY": Quote("SPY", bid=599.90, ask=600.10),
    "TLT": Quote("TLT", bid=89.95, ask=90.05),
    "GLD": Quote("GLD", bid=249.90, ask=250.10),
    "XLE": Quote("XLE", bid=84.95, ask=85.05),
}
STATE = AccountState(
    account_id="U123456", cash=2500.0, net_liquidation=104000.0,
    positions=(
        Position("SPY", 70), Position("TLT", 400),
        Position("GLD", 60), Position("XLE", 100.37),
    ),
)
FILLS = {
    "SPY": ("fill", 600.0),
    "TLT": ("fill", 90.0),
    "GLD": ("fill", 250.0),
    "XLE": ("fill", 84.95),
}


async def rebalance_account(account, mode, source, deps):
    """Keep the trading regression cases focused on behavior, not ID creation."""
    if source == "manual":
        source = "dashboard"
    return await _rebalance_account(
        account,
        mode,
        source,
        deps,
        run_id=f"test-{account.account_id}",
    )


def cfg(reserve_percent=0.25) -> AppConfig:
    c = AppConfig(
        trading={
            "minimum_cash_reserve_percent": reserve_percent,
            "buy_slippage_percent": 0.5,
            "optimization_timeout_seconds": 10.0,
            "sell_inactivity_timeout_seconds": 10,
            "buy_order_timeout_seconds": 1,
            "order_status_check_interval_seconds": 0.1,
            "cancel_confirm_timeout_seconds": 1,
            "post_sell_account_refresh_max_retries": 5,
            "post_sell_account_refresh_retry_delay_seconds": 30,
        }
    )
    # speed up the never-fill timeout test without weakening production validation
    return c.model_copy(
        update={
            "trading": c.trading.model_copy(update={
                "sell_inactivity_timeout_seconds": 0,
            })
        }
    )


def with_buy_timeout(seconds: float) -> AppConfig:
    config = cfg()
    return config.model_copy(update={
        "trading": config.trading.model_copy(
            update={"buy_order_timeout_seconds": seconds}
        )
    })


def with_sell_timer(timeout_seconds: float, interval_seconds: float) -> AppConfig:
    config = cfg()
    return config.model_copy(update={
        "trading": config.trading.model_copy(update={
            "sell_inactivity_timeout_seconds": timeout_seconds,
            "order_status_check_interval_seconds": interval_seconds,
        })
    })


def make_deps(conn, clock, allocs=None, app_config=None, timer=None):
    timer = timer or DeterministicTimer()
    return RunDeps(
        app_config=app_config or cfg(),
        settings=SimpleNamespace(trading_mode="paper", ib_port=None),
        allocations=allocs or FakeAllocations(dict(ALLOCS)),
        connection_factory=lambda account: conn,
        clock=clock,
        logger=logging.getLogger("test_rebalance"),
        monotonic=timer.monotonic,
        sleep=timer.sleep,
    )


def open_clock(hour=10):
    return FakeClock(datetime(2026, 11, 20, hour, 0))


class DeterministicTimer:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def sell_observation(
    fills: list[float],
    statuses: list[OrderStatus] | None = None,
):
    def observe(conn, handles):
        observed = []
        for index, handle in enumerate(handles):
            current = conn._orders[handle]
            status = statuses[index] if statuses is not None else (
                OrderStatus.FILLED
                if fills[index] >= current.quantity
                else OrderStatus.WORKING
            )
            observed.append(replace(
                current,
                status=status,
                filled_quantity=fills[index],
                remaining_quantity=max(current.quantity - fills[index], 0.0),
                broker_status={
                    OrderStatus.FILLED: "Filled",
                    OrderStatus.CANCELLED: "Cancelled",
                    OrderStatus.REJECTED: "Inactive",
                    OrderStatus.WORKING: "Submitted",
                }[status],
            ))
        return observed

    return observe


class ScriptedSellBroker(FakeBrokerConnection):
    def __init__(self, *args, sell_observations=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.sell_observations = list(sell_observations)
        self.events: list[tuple] = []

    async def place(self, order):
        handle = await super().place(order)
        self.events.append(("place", order.side, order.symbol))
        return handle

    async def order_states(self, handles):
        if handles and all(self._orders[handle].side == Side.SELL for handle in handles):
            self.events.append(("sell_status", tuple(handles)))
            if self.sell_observations:
                observation = self.sell_observations.pop(0)
                if isinstance(observation, Exception):
                    raise observation
                states = observation(self, tuple(handles))
                for state in states:
                    if state.handle in self._orders:
                        self._orders[state.handle] = state
                return states
        return await super().order_states(handles)


@contextmanager
def capture_worker_logs():
    from app.services import trading_executor as te

    handler = te._worker_logger.handlers[0]
    buffer = io.StringIO()
    old_stream = handler.setStream(buffer)
    old_level = te._worker_logger.level
    te._worker_logger.setLevel(logging.ERROR)
    try:
        yield te, buffer
    finally:
        handler.setStream(old_stream)
        te._worker_logger.setLevel(old_level)


class HappyPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_happy_path(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result = await rebalance_account(ACCOUNT, "live", "signal", make_deps(conn, open_clock()))
        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(conn.cancel_calls, 1)
        self.assertEqual(conn.closes, 1)
        self.assertEqual(len(result.executed), 1)
        self.assertEqual(len(result.buy_orders), 3)
        sell = result.executed[0]
        self.assertEqual(sell.filled_quantity, 100)
        self.assertEqual(sell.average_fill_price, 84.95)
        self.assertEqual(result.record.cash_base, 10995.0)
        expected_cash = result.record.cash_base - sum(
            order.quantity * order.limit_price for order in result.planned_buys
        )
        self.assertAlmostEqual(result.estimated_cash_remaining, expected_cash, places=2)
        self.assertAlmostEqual(result.value_end, 104026.45, places=2)
        self.assertEqual([o.symbol for o in result.planned_sells], ["XLE"])
        self.assertEqual(len(result.planned_buys), 3)
        self.assertEqual(
            result.record.execution_stage,
            ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
        )
        self.assertTrue(result.record.final_order_evidence_complete)


class WorkerLoggingTests(unittest.IsolatedAsyncioTestCase):
    """LOG-1 / WRK-2: run lines reach the worker handler with all three fields."""

    async def _run_captured(self, conn, mode):
        import io
        from app.services import trading_executor as te

        handler = te._worker_logger.handlers[0]
        buf = io.StringIO()
        old_stream = handler.setStream(buf)
        old_level = te._worker_logger.level
        # In production the level comes from the parent's basicConfig (LOG_LEVEL,
        # default INFO), inherited by the forked worker; tests have no basicConfig.
        te._worker_logger.setLevel(logging.INFO)
        try:
            adapter = logging.LoggerAdapter(
                te._worker_logger,
                {"strategy": "strategy-one", "account_id": ACCOUNT.account_id},
            )
            deps = make_deps(conn, open_clock())
            deps.logger = adapter  # exactly how trading_executor wires it
            result = await rebalance_account(ACCOUNT, mode, "signal", deps)
        finally:
            handler.setStream(old_stream)
            te._worker_logger.setLevel(old_level)
        out = buf.getvalue()
        self.assertNotIn(" -] ", out)  # no line fell back to a missing run_id
        return result, out, f"[strategy-one {ACCOUNT.account_id} {result.run_id}]"

    async def test_run_lines_carry_strategy_account_and_run_id(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result, out, tag = await self._run_captured(conn, "live")
        self.assertIn(f"{tag} PLAN sells: XLE -100", out)
        self.assertIn(f"{tag} PLAN buys: GLD +23", out)
        self.assertIn(f"{tag} outcome: SUCCEEDED value_end=104,026.45", out)
        self.assertIn("estimated_cash_remaining=", out)
        self.assertEqual(out.count("outcome:"), 1)

    async def test_preview_and_failure_log_their_outcome(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result, out, tag = await self._run_captured(conn, "preview")
        self.assertEqual(result.outcome, RunOutcome.PREVIEWED)
        self.assertIn(f"{tag} outcome: PREVIEWED value_end=104,031.45", out)

        foreign = [WorkingOrder("QQQ", Side.BUY, 50, own=False)]
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS, working=foreign)
        result, out, tag = await self._run_captured(conn, "live")
        self.assertIn(f"{tag} outcome: FAILED reason=FOREIGN_ORDERS error=BUY 50 QQQ", out)

    def test_worker_logger_does_not_propagate_to_root(self):
        from app.services import trading_executor as te

        self.assertFalse(te._worker_logger.propagate)


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_places_nothing_and_does_not_cancel(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result = await rebalance_account(ACCOUNT, "preview", "manual", make_deps(conn, open_clock()))
        self.assertEqual(result.outcome, RunOutcome.PREVIEWED)
        self.assertEqual(conn.placed, [])
        self.assertEqual(conn.cancel_calls, 0)
        self.assertEqual(len(result.planned_sells), 1)
        self.assertGreater(len(result.planned_buys), 0)
        self.assertAlmostEqual(result.value_end, 104031.45, places=2)

    async def test_preview_runs_when_market_is_closed(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result = await rebalance_account(ACCOUNT, "preview", "manual",
                                         make_deps(conn, open_clock(hour=8)))
        self.assertEqual(result.outcome, RunOutcome.PREVIEWED)


class OptimizedExecutionShapeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=0.0,
            net_liquidation=1_000.0,
            positions=(Position("A", 1), Position("B", 90)),
        )
        self.quotes = {
            "A": Quote("A", bid=100.0, ask=100.0),
            "B": Quote("B", bid=10.0, ask=10.0),
        }
        self.allocations = FakeAllocations({
            ACCOUNT.strategy_name: {"A": 0.06, "B": 0.94},
        })

    async def test_preview_and_live_reuse_initial_sells_but_recalculate_final_buys(self):
        preview_conn = FakeBrokerConnection(
            state=self.state,
            quotes=self.quotes,
            fill={"A": ("fill", 80.0), "B": ("fill", 10.0)},
        )
        live_conn = FakeBrokerConnection(
            state=self.state,
            quotes=self.quotes,
            fill={"A": ("fill", 80.0), "B": ("fill", 10.0)},
        )

        preview = await rebalance_account(
            ACCOUNT,
            "preview",
            "manual",
            make_deps(preview_conn, open_clock(), allocs=self.allocations),
        )
        live = await rebalance_account(
            ACCOUNT,
            "live",
            "manual",
            make_deps(live_conn, open_clock(), allocs=self.allocations),
        )

        self.assertEqual(preview.outcome, RunOutcome.PREVIEWED)
        self.assertEqual(live.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(preview.planned_sells, live.planned_sells)
        self.assertEqual(
            [(order.symbol, order.quantity) for order in preview.planned_buys],
            [("B", 4)],
        )
        self.assertEqual(
            [(order.symbol, order.quantity) for order in live.planned_buys],
            [("B", 2)],
        )
        self.assertEqual(preview_conn.placed, [])
        self.assertEqual(
            [(order.symbol, order.side, order.quantity) for order in live_conn.placed],
            [("A", Side.SELL, 1), ("B", Side.BUY, 2)],
        )
        self.assertEqual(live.record.trimmed, ["A"])
        self.assertEqual(
            [(order.symbol, order.quantity) for order in live.record.planned_buys],
            [("B", 2)],
        )

    async def test_initial_optimization_failure_places_no_orders(self):
        conn = FakeBrokerConnection(state=self.state, quotes=self.quotes)
        with patch(
            "app.rebalance.plan_sells",
            side_effect=OptimizationError("initial optimization failed"),
        ):
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "manual",
                make_deps(conn, open_clock(), allocs=self.allocations),
            )
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.OPTIMIZATION_FAILED)
        self.assertEqual(conn.placed, [])
        self.assertEqual(result.record.state0.net_liquidation, self.state.net_liquidation)
        self.assertEqual(result.record.V0, 1000.0)
        self.assertEqual(result.record.reserve, 2.5)
        self.assertEqual(result.record.prices["A"].bid, self.quotes["A"].bid)

    async def test_preview_buy_optimization_failure_places_no_orders(self):
        conn = FakeBrokerConnection(state=self.state, quotes=self.quotes)
        with patch(
            "app.rebalance.plan_buys",
            side_effect=OptimizationError("preview optimization failed"),
        ):
            result = await rebalance_account(
                ACCOUNT,
                "preview",
                "manual",
                make_deps(conn, open_clock(), allocs=self.allocations),
            )
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.OPTIMIZATION_FAILED)
        self.assertEqual(conn.placed, [])
        self.assertEqual(result.record.cash_base, 100.0)
        self.assertEqual([(order.symbol, order.quantity) for order in result.planned_sells], [("A", 1)])
        self.assertEqual(result.planned_buys, [])

    async def test_live_buy_optimization_failure_preserves_completed_sells(self):
        conn = FakeBrokerConnection(
            state=self.state,
            quotes=self.quotes,
            fill={"A": ("fill", 80.0)},
        )
        with patch(
            "app.rebalance.plan_buys",
            side_effect=OptimizationError("live optimization failed"),
        ):
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "manual",
                make_deps(conn, open_clock(), allocs=self.allocations),
            )
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.OPTIMIZATION_FAILED)
        self.assertEqual(
            [(order.symbol, order.side, order.filled_quantity) for order in result.executed],
            [("A", Side.SELL.value, 1)],
        )
        self.assertEqual(
            [(order.symbol, order.side) for order in conn.placed],
            [("A", Side.SELL)],
        )
        self.assertEqual(result.planned_buys, [])
        self.assertEqual(result.record.execution_stage, ExecutionStage.PLANNING_BUYS)

    async def test_missing_required_optimizer_price_is_a_pricing_failure(self):
        conn = FakeBrokerConnection(state=self.state, quotes=self.quotes)
        with patch(
            "app.rebalance.plan_sells",
            side_effect=NoPriceError("missing optimizer price"),
        ):
            result = await rebalance_account(
                ACCOUNT,
                "preview",
                "manual",
                make_deps(conn, open_clock(), allocs=self.allocations),
            )
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.PRICING_FAILED)
        self.assertEqual(conn.placed, [])


class BuyTrimmingPropagationTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_and_live_report_only_final_trimmed_symbols(self):
        state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=50100.0,
            net_liquidation=100000.0,
            positions=(Position("A", 1990), Position("B", 300)),
        )
        quotes = {
            "A": Quote("A", bid=10.0, ask=10.0),
            "B": Quote("B", bid=100.0, ask=100.0),
            "C": Quote("C", bid=710.0, ask=710.0),
        }
        allocations = FakeAllocations({
            ACCOUNT.strategy_name: {"A": 0.20, "B": 0.30, "C": 0.50},
        })

        for mode, outcome, notification_kind in (
            ("preview", RunOutcome.PREVIEWED, NotificationKind.PREVIEW),
            ("live", RunOutcome.SUCCEEDED, NotificationKind.SUCCESS),
        ):
            with self.subTest(mode=mode):
                conn = FakeBrokerConnection(
                    state=state,
                    quotes=quotes,
                    fill={"A": ("fill", 10.0), "C": ("fill", 710.0)},
                )
                result = await rebalance_account(
                    ACCOUNT, mode, "manual",
                    make_deps(conn, open_clock(), allocs=allocations),
                )

                self.assertEqual(result.outcome, outcome)
                self.assertEqual(
                    [(order.symbol, order.quantity) for order in result.planned_buys],
                    [("C", 70)],
                )
                self.assertEqual(result.record.trimmed, ["A"])
                warnings = [note.text for note in result.notes if note.level == "warning"]
                self.assertEqual(
                    warnings,
                    ["Not enough cash for all buys: A reduced by 5 shares."],
                )

                message = render(
                    result,
                    NotificationContext(kind=notification_kind),
                )
                self.assertNotIn(warnings[0], message.body)
                self.assertNotIn("C skipped", message.body)
                self.assertNotIn("C reduced", message.body)


class ReserveAwareIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_and_live_share_fixed_reserve_and_target_base_rules(self):
        state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=50.0,
            net_liquidation=1000.0,
            positions=(Position("H", 850), Position("X", 100)),
        )
        targets = FakeAllocations({
            ACCOUNT.strategy_name: {"H": 0.80, "M": 0.15, "L": 0.05},
        })
        quotes = {
            symbol: Quote(symbol, bid=0.9, ask=1.1)
            for symbol in ("H", "M", "L", "X")
        }
        fill = {
            "H": ("fill", 0.9), "X": ("fill", 0.9),
            "M": ("fill", 1.0), "L": ("fill", 1.0),
        }
        results = {}

        for mode, outcome in (
            ("preview", RunOutcome.PREVIEWED),
            ("live", RunOutcome.SUCCEEDED),
        ):
            conn = FakeBrokerConnection(state=state, quotes=quotes, fill=fill)
            result = await rebalance_account(
                ACCOUNT, mode, "manual",
                make_deps(conn, open_clock(), allocs=targets, app_config=cfg(5.0)),
            )
            self.assertEqual(result.outcome, outcome)
            self.assertEqual(result.record.V0, 1000.0)
            self.assertEqual(result.record.reserve, 50.0)
            self.assertEqual(result.record.V0 - result.record.reserve, 950.0)
            self.assertEqual(result.record.cash_base, 221.0)
            self.assertEqual(result.record.V1, 981.0)
            self.assertEqual(result.record.V1 - result.record.reserve, 931.0)
            self.assertEqual(
                [(order.symbol, order.quantity) for order in result.planned_sells],
                [("H", 90), ("X", 100)],
            )
            self.assertEqual(
                [(order.symbol, order.quantity) for order in result.planned_buys],
                [("L", 15), ("M", 139)],
            )
            self.assertEqual(result.record.trimmed, ["L", "M"])
            warnings = [note.text for note in result.notes if note.level == "warning"]
            self.assertEqual(
                warnings,
                [
                    "Not enough cash for all buys: L reduced by 32 shares; "
                    "M reduced by 1 share."
                ],
            )
            if mode == "preview":
                self.assertEqual(conn.placed, [])
            results[mode] = result

        self.assertEqual(results["preview"].planned_sells, results["live"].planned_sells)
        self.assertEqual(results["preview"].planned_buys, results["live"].planned_buys)
        self.assertEqual(results["preview"].record.trimmed, results["live"].record.trimmed)

    async def test_initial_plan_fails_when_even_all_sells_cannot_establish_reserve(self):
        state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=0.0,
            net_liquidation=1000.0,
            positions=(Position("X", 10),),
        )
        quotes = {
            "H": Quote("H", bid=1.0, ask=199.0),
            "X": Quote("X", bid=1.0, ask=199.0),
        }
        allocations = FakeAllocations({ACCOUNT.strategy_name: {"H": 1.0}})

        for mode in ("preview", "live"):
            conn = FakeBrokerConnection(
                state=state, quotes=quotes, fill={"X": ("fill", 1.0)}
            )
            result = await rebalance_account(
                ACCOUNT, mode, "manual",
                make_deps(conn, open_clock(), allocs=allocations, app_config=cfg(5.0)),
            )

            self.assertEqual(result.outcome, RunOutcome.FAILED)
            self.assertEqual(result.failure_reason, FailureReason.OPTIMIZATION_FAILED)
            self.assertEqual(result.record.reserve, 50.0)
            self.assertIsNone(result.record.cash_base)
            self.assertIsNone(result.record.V1)
            self.assertEqual(conn.placed, [])
            self.assertEqual(result.planned_buys, [])


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_market_closed_never_connects(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        result = await rebalance_account(ACCOUNT, "live", "signal",
                                         make_deps(conn, open_clock(hour=8)))
        self.assertEqual(result.outcome, RunOutcome.MARKET_CLOSED)
        self.assertEqual(result.error_message, "The market was closed.")
        self.assertEqual(conn.connects, 0)
        self.assertEqual(result.record.execution_stage, ExecutionStage.CHECKING_MARKET)

    async def test_foreign_order_stops_before_orders(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS,
                                    working=[WorkingOrder("QQQ", Side.BUY, 50, own=False)])
        result = await rebalance_account(ACCOUNT, "live", "signal", make_deps(conn, open_clock()))
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.FOREIGN_ORDERS)
        self.assertIn("BUY 50 QQQ", result.error_message)
        self.assertEqual(conn.placed, [])

    async def test_cancel_not_confirmed_fails_before_snapshot(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS,
                                    cancel_confirmed=False)
        result = await rebalance_account(ACCOUNT, "live", "signal", make_deps(conn, open_clock()))
        self.assertEqual(result.failure_reason, FailureReason.CANCEL_NOT_CONFIRMED)
        self.assertEqual(conn.account_state_calls, 0)

    async def test_nlv_mismatch_fails_live(self):
        state = AccountState(
            account_id="U123456", cash=2500.0, net_liquidation=100000.0,
            positions=(Position("SPY", 70), Position("TLT", 400),
                       Position("GLD", 60), Position("XLE", 100.37)),
        )
        conn = FakeBrokerConnection(state=state, quotes=QUOTES, fill=FILLS)
        result = await rebalance_account(ACCOUNT, "live", "signal", make_deps(conn, open_clock()))
        self.assertEqual(result.failure_reason, FailureReason.ACCOUNT_DATA_MISMATCH)
        # REC-2: the failed run's record keeps the snapshot it was judged on.
        self.assertAlmostEqual(result.record.V0, 104031.45, places=6)
        state0 = result.record.state0
        self.assertIsNotNone(state0)
        assert state0 is not None
        self.assertEqual(state0.cash, 2500.0)
        self.assertEqual(state0.net_liquidation, 100000.0)
        self.assertEqual(
            [position.model_dump() for position in state0.positions],
            [{"symbol": "SPY", "quantity": 70}, {"symbol": "TLT", "quantity": 400},
             {"symbol": "GLD", "quantity": 60}, {"symbol": "XLE", "quantity": 100.37}],
        )


class OrderFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_sell_rejected_means_no_buys_and_what_happened_lists_fills(self):
        fills = dict(FILLS)
        fills["XLE"] = ("reject", "synthetic-secret")
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)
        result = await rebalance_account(ACCOUNT, "live", "signal", make_deps(conn, open_clock()))
        self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
        self.assertIn("synthetic-secret", result.model_dump_json())
        self.assertEqual(len(conn.placed), 1)  # only the sell was placed
        self.assertEqual(len(result.executed), 1)
        self.assertEqual(result.executed[0].status, "REJECTED")
        self.assertEqual(result.executed[0].broker_error_message, "synthetic-secret")
        self.assertTrue(any(
            "synthetic-secret" in note.text for note in result.notes
        ))

    async def test_buy_timeout_does_not_cancel(self):
        fills = dict(FILLS)
        fills["TLT"] = ("never", None)
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)
        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), app_config=with_buy_timeout(0)),
        )
        self.assertEqual(result.failure_reason, FailureReason.ORDERS_TIMED_OUT)
        # RUN-2: no cancel on failure; the only cancel was the step-6 own-order cancel.
        self.assertEqual(conn.cancel_calls, 1)
        tlt = next(e for e in result.buy_orders if e.symbol == "TLT")
        self.assertEqual(tlt.acknowledgement, "not_acknowledged")


class ProgressAwareSellTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_broker_status_when_one_sell_is_still_pending_submit(self):
        config = with_sell_timer(300, 1)
        ib = IB()
        client_id = 42
        ib.wrapper.clientId = client_id
        conn = IBKRConnection(
            ACCOUNT.account_id, client_id, IBKRConfig(order_placement_delay_seconds=0),
            SimpleNamespace(trading_mode="paper", ib_port=None),
        )
        conn._ib = ib
        conn._contracts = {symbol: Stock(symbol, "SMART", "USD") for symbol in ("A", "B")}

        def record_fill(handle, quantity):
            ib.wrapper.orderStatus(
                int(handle), "Filled", quantity, 0, 10, 1000 + int(handle),
                0, 10, client_id, "", 0,
            )

        with (
            patch.object(ib, "isConnected", return_value=True),
            patch.object(ib.client, "getReqId", side_effect=[1, 2]),
            patch.object(ib.client, "placeOrder") as submit,
        ):
            first = await conn.place(OrderRequest("A", Side.SELL, 3, None, "run"))
            record_fill(first, 3)
            second = await conn.place(OrderRequest("B", Side.SELL, 4, None, "run"))

            timer = DeterministicTimer()

            async def fill_pending_sell(seconds):
                await timer.sleep(seconds)
                record_fill(second, 4)

            deps = replace(
                make_deps(conn, open_clock(), app_config=config, timer=timer),
                sleep=fill_pending_sell,
            )
            fills = await _wait_for_orders(
                conn,
                [
                    (PlannedOrder("A", Side.SELL, 3), first),
                    (PlannedOrder("B", Side.SELL, 4), second),
                ],
                deps,
                deps.logger,
            )

        self.assertEqual(timer.sleeps, [1])
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(
            [(order.symbol, order.filled_quantity) for order in fills],
            [("A", 3), ("B", 4)],
        )

    def single_sell_connection(self, observations):
        fills = dict(FILLS)
        fills["XLE"] = ("never", None)
        return ScriptedSellBroker(
            state=STATE,
            quotes=QUOTES,
            fill=fills,
            sell_observations=observations,
        )

    def multiple_sell_connection(self, observations):
        state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=0.0,
            net_liquidation=200.0,
            positions=(Position("A", 10), Position("B", 10)),
        )
        quotes = {
            symbol: Quote(symbol, bid=10.0, ask=10.0)
            for symbol in ("A", "B", "C")
        }
        allocations = FakeAllocations({ACCOUNT.strategy_name: {"C": 1.0}})
        connection = ScriptedSellBroker(
            state=state,
            quotes=quotes,
            fill={"A": ("never", None), "B": ("never", None), "C": ("fill", 10.0)},
            sell_observations=observations,
        )
        return connection, allocations

    async def test_sell_progress_can_continue_beyond_five_total_minutes(self):
        timer = DeterministicTimer()
        connection = self.single_sell_connection([
            sell_observation([10]),
            sell_observation([20]),
            sell_observation([30]),
            sell_observation([100]),
        ])

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(
                connection,
                open_clock(),
                app_config=with_sell_timer(300, 240),
                timer=timer,
            ),
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(timer.now, 720)
        self.assertEqual(result.executed[0].filled_quantity, 100)

    async def test_five_minutes_without_progress_times_out_with_final_evidence(self):
        timer = DeterministicTimer()

        def stalled_with_diagnostics(connection, handles):
            state = sell_observation([10])(connection, handles)[0]
            return [replace(
                state,
                hold_reason="locate pending",
                market_cap_price=84.75,
            )]

        connection = self.single_sell_connection([
            stalled_with_diagnostics,
            stalled_with_diagnostics,
        ])

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(
                connection,
                open_clock(),
                app_config=with_sell_timer(300, 300),
                timer=timer,
            ),
        )

        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.ORDERS_TIMED_OUT)
        self.assertEqual(result.record.execution_stage, ExecutionStage.WAITING_FOR_SELLS)
        self.assertTrue(result.record.final_order_evidence_complete)
        self.assertEqual(timer.sleeps, [300])
        self.assertEqual(connection.cancel_calls, 1)
        self.assertFalse(any(order.side == Side.BUY for order in connection.placed))
        sell = result.executed[0]
        self.assertEqual(sell.filled_quantity, 10)
        self.assertEqual(sell.remaining_quantity, 90)
        self.assertEqual(sell.hold_reason, "locate pending")
        self.assertEqual(sell.market_cap_price, 84.75)

    async def test_progress_by_either_sell_resets_one_leg_deadline(self):
        timer = DeterministicTimer()
        connection, allocations = self.multiple_sell_connection([
            sell_observation([1, 0]),
            sell_observation([1, 1]),
            sell_observation([2, 1]),
            sell_observation([10, 10]),
        ])

        def tracked_plan_buys(*args, **kwargs):
            self.assertTrue(all(
                state.status == OrderStatus.FILLED
                for state in connection._orders.values()
                if state.side == Side.SELL
            ))
            connection.events.append(("plan_buys",))
            return plan_buys(*args, **kwargs)

        with patch("app.rebalance.plan_buys", side_effect=tracked_plan_buys):
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "signal",
                make_deps(
                    connection,
                    open_clock(),
                    allocs=allocations,
                    app_config=with_sell_timer(300, 240),
                    timer=timer,
                ),
            )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(timer.now, 720)
        first_poll = next(
            index for index, event in enumerate(connection.events)
            if event[0] == "sell_status"
        )
        sell_placements = [
            index for index, event in enumerate(connection.events)
            if event[0] == "place" and event[1] == Side.SELL
        ]
        buy_plan = connection.events.index(("plan_buys",))
        polls_before_buy_plan = [
            event for event in connection.events[:buy_plan]
            if event[0] == "sell_status"
        ]
        self.assertEqual(len(sell_placements), 2)
        self.assertLess(max(sell_placements), first_poll)
        self.assertEqual(len(polls_before_buy_plan), 4)
        self.assertEqual(
            len([event for event in connection.events if event[0] == "sell_status"]),
            4,
        )

    async def test_terminal_incomplete_sell_fails_immediately(self):
        for terminal in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            with self.subTest(terminal=terminal):
                timer = DeterministicTimer()
                connection, allocations = self.multiple_sell_connection([
                    sell_observation(
                        [1, 0],
                        statuses=[terminal, OrderStatus.WORKING],
                    ),
                ])

                result = await rebalance_account(
                    ACCOUNT,
                    "live",
                    "signal",
                    make_deps(
                        connection,
                        open_clock(),
                        allocs=allocations,
                        app_config=with_sell_timer(300, 60),
                        timer=timer,
                    ),
                )

                self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
                self.assertEqual(timer.sleeps, [])
                self.assertFalse(any(
                    order.side == Side.BUY for order in connection.placed
                ))

    async def test_filled_quantity_regression_fails_closed(self):
        timer = DeterministicTimer()
        connection, allocations = self.multiple_sell_connection([
            sell_observation([5, 0]),
            sell_observation([4, 1]),
        ])

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(
                connection,
                open_clock(),
                allocs=allocations,
                app_config=with_sell_timer(300, 60),
                timer=timer,
            ),
        )

        self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
        self.assertEqual(timer.sleeps, [60])
        self.assertFalse(any(
            order.side == Side.BUY for order in connection.placed
        ))

    async def test_invalid_sell_observation_fails_closed(self):
        def missing(_connection, _handles):
            return []

        def duplicate(connection, handles):
            state = sell_observation([0])(connection, handles)[0]
            return [state, state]

        def unexpected(connection, handles):
            state = sell_observation([0])(connection, handles)[0]
            return [replace(state, handle="unexpected")]

        def mismatched(connection, handles):
            state = sell_observation([0])(connection, handles)[0]
            return [replace(state, symbol="WRONG")]

        def contradictory(connection, handles):
            state = sell_observation(
                [99], statuses=[OrderStatus.FILLED]
            )(connection, handles)[0]
            return [state]

        def contradictory_remaining(connection, handles):
            state = sell_observation([0])(connection, handles)[0]
            return [replace(state, broker_status="PendingSubmit", remaining_quantity=0)]

        for name, observation in (
            ("missing", missing),
            ("duplicate", duplicate),
            ("unexpected", unexpected),
            ("mismatched", mismatched),
            ("contradictory", contradictory),
            ("contradictory remaining", contradictory_remaining),
            ("unavailable", RuntimeError("synthetic-secret")),
        ):
            with self.subTest(name=name):
                timer = DeterministicTimer()
                connection = self.single_sell_connection([observation])

                result = await rebalance_account(
                    ACCOUNT,
                    "live",
                    "signal",
                    make_deps(
                        connection,
                        open_clock(),
                        app_config=with_sell_timer(300, 60),
                        timer=timer,
                    ),
                )

                self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
                self.assertNotIn("synthetic-secret", result.model_dump_json())
                self.assertEqual(timer.sleeps, [])
                self.assertFalse(any(
                    order.side == Side.BUY for order in connection.placed
                ))

    async def test_final_evidence_failure_preserves_original_failure(self):
        timer = DeterministicTimer()
        connection = self.single_sell_connection([
            sell_observation([5], statuses=[OrderStatus.REJECTED]),
            RuntimeError("synthetic-secret"),
        ])

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(
                connection,
                open_clock(),
                app_config=with_sell_timer(300, 60),
                timer=timer,
            ),
        )

        self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertFalse(result.record.final_order_evidence_complete)
        self.assertEqual(result.executed[0].status, OrderStatus.REJECTED)
        self.assertTrue(any(
            note.level == "warning" and "evidence" in note.text.lower()
            for note in result.notes
        ))


class BuyAcknowledgementTests(unittest.IsolatedAsyncioTestCase):
    async def test_buy_status_unavailable_fails_closed_with_incomplete_evidence(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        original_order_states = conn.order_states

        async def unavailable_for_buys(handles):
            if handles and all(conn._orders[handle].side == Side.BUY for handle in handles):
                raise RuntimeError("synthetic-secret")
            return await original_order_states(handles)

        conn.order_states = unavailable_for_buys

        result = await rebalance_account(
            ACCOUNT, "live", "signal", make_deps(conn, open_clock())
        )

        self.assertEqual(result.failure_reason, FailureReason.ORDERS_FAILED)
        self.assertNotEqual(result.failure_reason, FailureReason.INTERNAL_ERROR)
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertFalse(result.record.final_order_evidence_complete)
        self.assertTrue(any(
            note.level == "warning" and "evidence" in note.text.lower()
            for note in result.notes
        ))

    async def test_buy_placement_failure_keeps_reason_when_status_is_unavailable(self):
        fills = dict(FILLS)
        fills["GLD"] = ("submitted", (0.0, None))
        fills["SPY"] = ("placement_error", (201, "Broker rejected the buy"))
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)
        original_order_states = conn.order_states

        async def unavailable_for_buys(handles):
            if handles and all(conn._orders[handle].side == Side.BUY for handle in handles):
                raise RuntimeError("synthetic-secret")
            return await original_order_states(handles)

        conn.order_states = unavailable_for_buys

        result = await rebalance_account(
            ACCOUNT, "live", "signal", make_deps(conn, open_clock())
        )

        self.assertEqual(result.failure_reason, FailureReason.ORDER_PLACEMENT_FAILED)
        self.assertEqual(result.error_message, "Broker rejected the buy")
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertFalse(result.record.final_order_evidence_complete)
        by_symbol = {order.symbol: order for order in result.buy_orders}
        self.assertEqual(
            by_symbol["GLD"].acknowledgement,
            BuyAcknowledgement.NOT_ACKNOWLEDGED,
        )
        self.assertEqual(
            by_symbol["SPY"].acknowledgement,
            BuyAcknowledgement.NOT_PLACED,
        )

    async def test_accepted_broker_states_finish_without_waiting_for_fills(self):
        for kind in ("pre_submitted", "submitted", "fill"):
            with self.subTest(kind=kind):
                payload = (1.0, 100.0) if kind != "fill" else 100.0
                fills = {
                    "XLE": ("fill", 84.95),
                    "GLD": (kind, payload),
                    "SPY": (kind, payload),
                    "TLT": (kind, payload),
                }
                conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)

                result = await rebalance_account(
                    ACCOUNT, "live", "signal", make_deps(conn, open_clock())
                )

                self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
                self.assertTrue(result.buy_orders)
                self.assertEqual(
                    {order.acknowledgement for order in result.buy_orders},
                    {BuyAcknowledgement.ACCEPTED},
                )
                self.assertEqual(conn.cancel_calls, 1)
                self.assertEqual(conn.refresh_account_state_calls, 1)

    async def test_pending_blank_and_unknown_states_fail_after_batch_deadline(self):
        for kind in ("api_pending", "pending_submit", "pending_cancel", "blank", "unknown"):
            with self.subTest(kind=kind):
                fills = dict(FILLS)
                fills["GLD"] = (kind, None)
                conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)

                result = await rebalance_account(
                    ACCOUNT,
                    "live",
                    "signal",
                    make_deps(conn, open_clock(), app_config=with_buy_timeout(0)),
                )

                self.assertEqual(result.failure_reason, FailureReason.ORDERS_TIMED_OUT)
                gl = next(order for order in result.buy_orders if order.symbol == "GLD")
                self.assertEqual(gl.acknowledgement, BuyAcknowledgement.NOT_ACKNOWLEDGED)
                self.assertIn("may still be active", result.error_message)
                self.assertNotIn("reject", result.error_message.lower())

    async def test_terminal_and_placement_failures_fail_immediately(self):
        cases = (
            ("cancelled", FailureReason.ORDERS_FAILED, BuyAcknowledgement.REJECTED),
            ("api_cancelled", FailureReason.ORDERS_FAILED, BuyAcknowledgement.REJECTED),
            ("reject", FailureReason.ORDERS_FAILED, BuyAcknowledgement.REJECTED),
            ("placement_error", FailureReason.ORDER_PLACEMENT_FAILED,
             BuyAcknowledgement.NOT_PLACED),
        )
        for kind, reason, acknowledgement in cases:
            with self.subTest(kind=kind):
                fills = dict(FILLS)
                fills["GLD"] = (
                    kind,
                    (201, "synthetic broker rejection")
                    if kind in {"reject", "placement_error"}
                    else None,
                )
                conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)

                result = await rebalance_account(
                    ACCOUNT, "live", "signal", make_deps(conn, open_clock())
                )

                self.assertEqual(result.failure_reason, reason)
                gl = next(order for order in result.buy_orders if order.symbol == "GLD")
                self.assertEqual(gl.acknowledgement, acknowledgement)

    async def test_submitted_warning_is_accepted_and_preserved(self):
        fills = dict(FILLS)
        fills["GLD"] = ("submitted_error", (2109, "Order held outside RTH"))
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)

        result = await rebalance_account(
            ACCOUNT, "live", "signal", make_deps(conn, open_clock())
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        gl = next(order for order in result.buy_orders if order.symbol == "GLD")
        self.assertEqual(gl.acknowledgement, BuyAcknowledgement.ACCEPTED)
        self.assertEqual(gl.broker_error_code, 2109)
        self.assertEqual(gl.broker_error_message, "Order held outside RTH")
        self.assertTrue(any(
            "2109: Order held outside RTH" in note.text for note in result.notes
        ))

    async def test_acknowledgement_deadline_starts_after_complete_buy_placement(self):
        fills = {
            "XLE": ("fill", 84.95),
            "GLD": ("submitted", (0.0, None)),
            "SPY": ("submitted", (0.0, None)),
            "TLT": ("submitted", (0.0, None)),
        }
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)
        original_place = conn.place

        async def delayed_place(order):
            if order.side == Side.BUY:
                await asyncio.sleep(0.05)
            return await original_place(order)

        conn.place = delayed_place
        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), app_config=with_buy_timeout(0.1)),
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertTrue(result.buy_orders)
        self.assertEqual(
            {order.acknowledgement for order in result.buy_orders},
            {BuyAcknowledgement.ACCEPTED},
        )
        self.assertEqual(
            {order.broker_status for order in result.buy_orders}, {"Submitted"}
        )

    async def test_partial_acceptance_preserves_orders_and_broker_error(self):
        fills = dict(FILLS)
        fills["GLD"] = ("submitted", (1.0, 250.0))
        fills["SPY"] = ("reject", (201, "Order rejected by broker"))
        fills["TLT"] = ("pending_submit", None)
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=fills)

        result = await rebalance_account(
            ACCOUNT, "live", "signal", make_deps(conn, open_clock())
        )

        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(conn.cancel_calls, 1)
        by_symbol = {order.symbol: order for order in result.buy_orders}
        self.assertEqual(by_symbol["GLD"].acknowledgement, BuyAcknowledgement.ACCEPTED)
        self.assertEqual(by_symbol["SPY"].acknowledgement, BuyAcknowledgement.REJECTED)
        self.assertEqual(by_symbol["TLT"].acknowledgement,
                         BuyAcknowledgement.NOT_ACKNOWLEDGED)
        self.assertEqual(by_symbol["SPY"].broker_error_code, 201)
        self.assertEqual(by_symbol["SPY"].broker_error_message, "Order rejected by broker")
        self.assertTrue(any(
            "201: Order rejected by broker" in note.text for note in result.notes
        ))
        restored = type(result).model_validate_json(result.model_dump_json())
        self.assertEqual(restored.buy_orders, result.buy_orders)

    async def test_live_run_uses_refreshed_state_after_earlier_order_cancellation(self):
        stale = AccountState(
            account_id=ACCOUNT.account_id,
            cash=100.0,
            net_liquidation=100.0,
            positions=(),
        )
        fresh = AccountState(
            account_id=ACCOUNT.account_id,
            cash=1000.0,
            net_liquidation=1000.0,
            positions=(),
        )
        allocations = FakeAllocations({ACCOUNT.strategy_name: {"SPY": 1.0}})
        conn = FakeBrokerConnection(
            state=stale,
            refreshed_state=fresh,
            quotes={"SPY": QUOTES["SPY"]},
            fill={"SPY": ("submitted", (0.0, None))},
            working=[WorkingOrder("SPY", Side.BUY, 1, own=True)],
        )

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), allocs=allocations),
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(conn.refresh_account_state_calls, 1)
        self.assertEqual(result.record.state0.cash, 1000.0)
        self.assertEqual(conn.cancel_calls, 1)

    async def test_ftls_submitted_partial_quantity_succeeds_without_fill_wait(self):
        state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=66_340.0,
            net_liquidation=66_340.0,
            positions=(),
        )
        allocations = FakeAllocations({ACCOUNT.strategy_name: {"FTLS": 1.0}})
        conn = FakeBrokerConnection(
            state=state,
            quotes={"FTLS": Quote("FTLS", bid=10.0, ask=10.0)},
            fill={"FTLS": ("submitted", (2304.0, 10.0))},
        )

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), allocs=allocations),
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(result.planned_buys[0].symbol, "FTLS")
        self.assertEqual(result.planned_buys[0].quantity, 6584)
        self.assertEqual(result.buy_orders[0].broker_status, "Submitted")
        self.assertFalse(hasattr(result.buy_orders[0], "filled_quantity"))


class CashTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_buy_plan_uses_fresh_post_sell_cash_and_positions(self):
        initial_state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=0.0,
            net_liquidation=1_000.0,
            positions=(Position("A", 1), Position("B", 90)),
        )
        post_sell_state = AccountState(
            account_id=ACCOUNT.account_id,
            cash=123.0,
            net_liquidation=1_023.0,
            positions=(Position("B", 90),),
        )
        quotes = {
            "A": Quote("A", bid=100.0, ask=100.0),
            "B": Quote("B", bid=10.0, ask=10.0),
        }
        allocations = FakeAllocations({
            ACCOUNT.strategy_name: {"A": 0.06, "B": 0.94},
        })
        conn = FakeBrokerConnection(
            state=initial_state,
            refreshed_state=post_sell_state,
            quotes=quotes,
            fill={"A": ("fill", 80.0), "B": ("fill", 10.0)},
        )
        original_order_states = conn.order_states
        sell_status_reads = 0

        async def order_states_without_sell_average(handles):
            nonlocal sell_status_reads
            states = await original_order_states(handles)
            if states and all(state.side == Side.SELL for state in states):
                sell_status_reads += 1
                return [replace(state, average_fill_price=None) for state in states]
            return states

        conn.order_states = order_states_without_sell_average
        observed_buy_inputs = []

        def tracked_plan_buys(positions, targets, prices, cash, *args, **kwargs):
            observed_buy_inputs.append((tuple(positions), cash))
            return plan_buys(positions, targets, prices, cash, *args, **kwargs)

        with patch("app.rebalance.plan_buys", side_effect=tracked_plan_buys):
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "signal",
                make_deps(conn, open_clock(), allocs=allocations),
            )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(conn.refresh_account_state_calls, 1)
        self.assertEqual(observed_buy_inputs, [((Position("B", 90),), 123.0)])
        self.assertEqual(result.record.cash_base, 123.0)
        self.assertIsNone(result.executed[0].average_fill_price)
        self.assertEqual(sell_status_reads, 1)

    async def test_post_sell_account_refresh_retries_five_times_then_succeeds(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        original_refresh = conn.refresh_account_state
        attempts = 0

        async def refresh_account_state():
            nonlocal attempts
            attempts += 1
            if attempts <= 5:
                raise AccountDataError("Fresh account state unavailable.")
            return await original_refresh()

        conn.refresh_account_state = refresh_account_state
        timer = DeterministicTimer()
        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), timer=timer),
        )

        self.assertEqual(result.outcome, RunOutcome.SUCCEEDED)
        self.assertEqual(attempts, 6)
        self.assertEqual(timer.sleeps, [30, 30, 30, 30, 30])
        self.assertTrue(any(order.side == Side.BUY for order in conn.placed))

    async def test_post_sell_account_refresh_exhaustion_fails_before_buys(self):
        conn = ScriptedSellBroker(state=STATE, quotes=QUOTES, fill=FILLS)
        attempts = 0

        async def refresh_account_state():
            nonlocal attempts
            attempts += 1
            raise AccountDataError("Fresh account state unavailable.")

        conn.refresh_account_state = refresh_account_state
        timer = DeterministicTimer()
        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), timer=timer),
        )

        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(
            result.failure_reason,
            FailureReason.ACCOUNT_DATA_UNAVAILABLE,
        )
        self.assertEqual(
            result.record.execution_stage,
            ExecutionStage.REFRESHING_POST_SELL_ACCOUNT_STATE,
        )
        self.assertEqual(attempts, 6)
        self.assertEqual(timer.sleeps, [30, 30, 30, 30, 30])
        self.assertFalse(any(order.side == Side.BUY for order in conn.placed))
        self.assertEqual(
            len([event for event in conn.events if event[0] == "sell_status"]),
            1,
        )


class PlacementErrorSanitizationTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_safe(self, *, fail_on: Side) -> None:
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        original_place = conn.place

        async def place(order):
            if order.side == fail_on:
                raise RuntimeError("synthetic-secret")
            return await original_place(order)

        conn.place = place
        with self.assertLogs("test_rebalance", level="ERROR") as captured:
            result = await rebalance_account(
                ACCOUNT, "live", "signal", make_deps(conn, open_clock())
            )

        self.assertEqual(result.failure_reason, FailureReason.ORDER_PLACEMENT_FAILED)
        self.assertEqual(result.error_message, UNEXPECTED_ORDER_PLACEMENT_MESSAGE)
        self.assertFalse(result.record.final_order_evidence_complete)
        if fail_on == Side.BUY:
            self.assertTrue(any(
                order.acknowledgement == BuyAcknowledgement.NOT_ACKNOWLEDGED
                for order in result.buy_orders
            ))
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertNotIn("synthetic-secret", "\n".join(captured.output))

    async def test_unexpected_sell_placement_error_is_safe(self):
        await self._assert_safe(fail_on=Side.SELL)

    async def test_unexpected_buy_placement_error_is_safe(self):
        await self._assert_safe(fail_on=Side.BUY)


class InternalErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_allocation_symbol_is_not_exposed(self):
        secret = "synthetic-secret"
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        allocations = FakeAllocations({ACCOUNT.strategy_name: {secret: 1.0}})

        with self.assertLogs("test_rebalance", level="INFO") as captured:
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "signal",
                make_deps(conn, open_clock(), allocs=allocations),
            )

        self.assertEqual(result.failure_reason, FailureReason.TARGETS_INVALID)
        self.assertEqual(result.error_message, "Strategy contains an invalid symbol.")
        self.assertEqual(result.record.execution_stage, ExecutionStage.VALIDATING_TARGETS)
        self.assertEqual(result.record.raw_allocations[0].symbol, secret)
        self.assertNotIn(secret, result.error_message)
        self.assertNotIn(secret, "\n".join(captured.output))

    async def test_non_string_allocation_symbol_is_a_target_validation_failure(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        allocations = FakeAllocations({ACCOUNT.strategy_name: {123: 1.0}})

        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), allocs=allocations),
        )

        self.assertEqual(result.failure_reason, FailureReason.TARGETS_INVALID)
        self.assertEqual(result.error_message, "Strategy contains an invalid symbol.")
        self.assertEqual(result.record.raw_allocations[0].symbol, 123)

    async def test_expected_allocation_failure_remains_specific(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        allocations = FakeAllocations(dict(ALLOCS))

        async def unavailable(strategy):
            raise AllocationsUnavailable("Allocations are temporarily unavailable.")

        allocations.fetch = unavailable
        result = await rebalance_account(
            ACCOUNT,
            "live",
            "signal",
            make_deps(conn, open_clock(), allocs=allocations),
        )

        self.assertEqual(result.failure_reason, FailureReason.ALLOCATIONS_UNAVAILABLE)
        self.assertEqual(
            result.record.execution_stage,
            ExecutionStage.FETCHING_ALLOCATIONS,
        )
        self.assertIsNone(result.record.raw_allocations)
        self.assertIsNone(result.record.final_order_evidence_complete)
        self.assertEqual(
            result.error_message,
            "Allocations are temporarily unavailable.",
        )

    async def test_unexpected_allocation_failure_is_safe(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)
        allocations = FakeAllocations(dict(ALLOCS))

        async def boom(strategy):
            raise RuntimeError("synthetic-secret")

        allocations.fetch = boom
        with self.assertLogs("test_rebalance", level="ERROR") as captured:
            result = await rebalance_account(
                ACCOUNT,
                "live",
                "signal",
                make_deps(conn, open_clock(), allocs=allocations),
            )

        self.assertEqual(result.failure_reason, FailureReason.INTERNAL_ERROR)
        self.assertEqual(result.error_message, INTERNAL_ERROR_MESSAGE)
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertNotIn("synthetic-secret", "\n".join(captured.output))

    async def test_unexpected_exception_becomes_internal_error_and_never_raises(self):
        conn = FakeBrokerConnection(state=STATE, quotes=QUOTES, fill=FILLS)

        async def boom(symbols):
            raise ValueError("synthetic-secret")
        conn.quotes = boom
        with self.assertLogs("test_rebalance", level="ERROR") as captured:
            result = await rebalance_account(
                ACCOUNT, "live", "signal", make_deps(conn, open_clock())
            )
        self.assertEqual(result.outcome, RunOutcome.FAILED)
        self.assertEqual(result.failure_reason, FailureReason.INTERNAL_ERROR)
        self.assertEqual(result.error_message, INTERNAL_ERROR_MESSAGE)
        self.assertNotIn("synthetic-secret", result.model_dump_json())
        self.assertNotIn("synthetic-secret", "\n".join(captured.output))

    async def test_per_account_worker_failure_is_safe_in_result_and_log(self):
        from app.services.trading_executor import WorkerRunRequest

        request = WorkerRunRequest(
            ACCOUNT, "safe-account-error", RunMode.LIVE, RunSource.SIGNAL
        )
        settings = RuntimeSettings(
            dashboard_admin_password="safe-dashboard-password-123",
            trading_mode="paper",
            zehnlabs_api_key="synthetic-key",
        ).for_worker()
        with capture_worker_logs() as (te, buffer), patch.object(
            te,
            "AllocationsClient",
            return_value=FakeAllocations(dict(ALLOCS)),
        ), patch.object(
            te,
            "rebalance_account",
            side_effect=RuntimeError("synthetic-secret"),
        ):
            results = await te._run_batch("strategy-one", [request], cfg(), settings)

        self.assertEqual(results[0].error_message, INTERNAL_ERROR_MESSAGE)
        self.assertNotIn("synthetic-secret", results[0].model_dump_json())
        self.assertNotIn("synthetic-secret", buffer.getvalue())

    def test_batch_worker_failure_is_safe_in_result_and_log(self):
        from app.services.trading_executor import WorkerRunRequest

        request = WorkerRunRequest(
            ACCOUNT, "safe-batch-error", RunMode.LIVE, RunSource.SIGNAL
        )
        settings = RuntimeSettings(
            dashboard_admin_password="safe-dashboard-password-123",
            trading_mode="paper",
            zehnlabs_api_key="synthetic-key",
        ).for_worker()
        with capture_worker_logs() as (te, buffer), patch.object(
            te,
            "_run_batch",
            side_effect=RuntimeError("synthetic-secret"),
        ):
            results = te.execute_strategy_batch(
                "strategy-one", [request], cfg(), settings
            )

        self.assertEqual(results[0].error_message, INTERNAL_ERROR_MESSAGE)
        self.assertNotIn("synthetic-secret", results[0].model_dump_json())
        self.assertNotIn("synthetic-secret", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
