"""The account run: `rebalance_account(...)` — the one operation (PRD §8)."""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from broker_connector_base import (
    BrokerConnection,
    CancelNotConfirmedError,
    NoPriceError,
    OrderRequest,
    OrderState,
    OrderStatus,
    Position,
    PricingError,
    Side,
    AccountDataError,
    ConnectionFailedError,
    OrderPlacementError,
)
from rebalance_calculator import (
    REPLACEMENT_SETS,
    BuyPlan,
    InvalidTargetsError,
    Note,
    OptimizationError,
    PlannedOrder,
    RawAllocation,
    SellPlan,
    Targets,
    apply_replacements,
    plan_buys,
    plan_sells,
    validate_and_scale,
)
from app_config import AppConfig

from .accounts import AccountConfig
from .allocations import AllocationsClient, AllocationsUnavailable
from .market_clock import MarketClock
from .results import (
    AccountRunResult,
    BuyAcknowledgement,
    BuyOrderResult,
    ExecutionStage,
    ExecutedOrder,
    FailureReason,
    INTERNAL_ERROR_MESSAGE,
    NoteOut,
    PriceEvidence,
    PlannedOrderOut,
    RecordedAllocation,
    RecordedAccountState,
    RecordedPosition,
    RunMode,
    RunOutcome,
    RunRecord,
    RunSource,
)
from .settings import RuntimeSettings

ET = ZoneInfo("America/New_York")
EPS = 1e-9
UNEXPECTED_ORDER_PLACEMENT_MESSAGE = (
    "An unexpected broker error occurred while placing orders."
)

_SOURCE_PHRASE = {
    "last": "last trade",
    "close": "last close",
    "bar": "bar",
    "bid": "bid",
}

_ACCEPTED_BUY_STATUSES = frozenset({"PreSubmitted", "Submitted", "Filled"})
_REJECTED_BUY_STATUSES = frozenset({"Cancelled", "ApiCancelled", "Inactive"})


@dataclass
class RunDeps:
    app_config: AppConfig
    settings: RuntimeSettings
    allocations: AllocationsClient
    connection_factory: Callable[[AccountConfig], BrokerConnection]
    clock: MarketClock
    logger: logging.Logger
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


class _RunFailed(Exception):
    def __init__(
        self,
        reason: FailureReason,
        message: str,
        sell_evidence: Optional[list[ExecutedOrder]] = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.sell_evidence = sell_evidence


def _note(level: str, text: str) -> NoteOut:
    return NoteOut(level=level, text=text)  # type: ignore[arg-type]


def _plans_out(orders: Sequence[PlannedOrder]) -> list[PlannedOrderOut]:
    return [
        PlannedOrderOut(
            symbol=o.symbol, side=o.side.value, quantity=o.quantity,
            limit_price=o.limit_price,
        )
        for o in orders
    ]


def _sell_evidence(states: Sequence[OrderState]) -> list[ExecutedOrder]:
    return [
        ExecutedOrder(
            symbol=state.symbol,
            side=state.side.value,
            quantity=state.quantity,
            filled_quantity=state.filled_quantity,
            average_fill_price=state.average_fill_price,
            status=state.status.value,
            broker_status=state.broker_status or None,
            broker_error_code=state.broker_error_code,
            broker_error_message=state.broker_error_message,
            remaining_quantity=state.remaining_quantity,
            hold_reason=state.hold_reason,
            market_cap_price=state.market_cap_price,
        )
        for state in states
    ]


def _validate_sell_states(
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
    states: Sequence[OrderState],
) -> list[OrderState]:
    expected = {handle: order for order, handle in orders_and_handles}
    actual_handles = [state.handle for state in states]
    if (
        len(expected) != len(orders_and_handles)
        or len(actual_handles) != len(set(actual_handles))
        or set(actual_handles) != set(expected)
    ):
        raise _RunFailed(
            FailureReason.ORDERS_FAILED,
            "The broker returned incomplete or inconsistent sell-order status.",
        )

    for state in states:
        order = expected[state.handle]
        quantities_are_valid = (
            math.isfinite(state.quantity)
            and math.isfinite(state.filled_quantity)
            and state.quantity > 0
            and state.filled_quantity >= 0
            and state.filled_quantity <= state.quantity + EPS
        )
        matches_order = (
            state.side == Side.SELL
            and order.side == Side.SELL
            and state.symbol == order.symbol
            and abs(state.quantity - order.quantity) <= EPS
        )
        remaining_is_consistent = (
            state.remaining_quantity is None
            or (
                math.isfinite(state.remaining_quantity)
                and state.remaining_quantity >= 0
                and state.remaining_quantity <= state.quantity + EPS
                and abs(
                    state.filled_quantity
                    + state.remaining_quantity
                    - state.quantity
                ) <= EPS
            )
        )
        status_is_consistent = (
            state.status == OrderStatus.FILLED
            and abs(state.filled_quantity - state.quantity) <= EPS
            and (
                state.remaining_quantity is None
                or state.remaining_quantity <= EPS
            )
        ) or (
            state.status != OrderStatus.FILLED
            and state.filled_quantity < state.quantity - EPS
        )
        if (
            not quantities_are_valid
            or not matches_order
            or not remaining_is_consistent
            or not status_is_consistent
        ):
            raise _RunFailed(
                FailureReason.ORDERS_FAILED,
                "The broker returned incomplete or inconsistent sell-order status.",
            )
    return list(states)


async def _sell_fills(
    conn: BrokerConnection,
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
) -> list[ExecutedOrder]:
    if not orders_and_handles:
        return []
    states = await conn.order_states([
        handle for _order, handle in orders_and_handles
    ])
    return _sell_evidence(_validate_sell_states(orders_and_handles, states))


def _buy_result(
    order: PlannedOrder,
    acknowledgement: BuyAcknowledgement,
    state: Optional[OrderState] = None,
    *,
    broker_error_code: Optional[int] = None,
    broker_error_message: Optional[str] = None,
) -> BuyOrderResult:
    if order.limit_price is None:
        raise ValueError(f"Buy order for {order.symbol} has no limit price")
    return BuyOrderResult(
        symbol=order.symbol,
        requested_quantity=order.quantity,
        limit_price=order.limit_price,
        acknowledgement=acknowledgement,
        broker_status=(state.broker_status or None) if state is not None else None,
        broker_error_code=(
            state.broker_error_code if state is not None else broker_error_code
        ),
        broker_error_message=(
            state.broker_error_message if state is not None else broker_error_message
        ),
    )


def _buy_acknowledgement(state: OrderState) -> BuyAcknowledgement:
    if (
        state.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED}
        or state.broker_status in _REJECTED_BUY_STATUSES
    ):
        return BuyAcknowledgement.REJECTED
    if state.broker_status in _ACCEPTED_BUY_STATUSES:
        return BuyAcknowledgement.ACCEPTED
    return BuyAcknowledgement.NOT_ACKNOWLEDGED


def _current_buy_results(
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
    states: Sequence[OrderState],
) -> list[BuyOrderResult]:
    by_handle = {state.handle: state for state in states}
    return [
        _buy_result(
            order,
            _buy_acknowledgement(by_handle[handle])
            if handle in by_handle
            else BuyAcknowledgement.NOT_ACKNOWLEDGED,
            by_handle.get(handle),
        )
        for order, handle in orders_and_handles
    ]


def _buy_failure_message(results: Sequence[BuyOrderResult]) -> str:
    rejected = [order for order in results if order.acknowledgement == BuyAcknowledgement.REJECTED]
    if rejected:
        descriptions = []
        for order in rejected:
            detail = order.broker_status or "rejected"
            if order.broker_error_code is not None:
                detail += f"; broker error {order.broker_error_code}"
            if order.broker_error_message:
                detail += f": {order.broker_error_message}"
            descriptions.append(
                f"BUY {int(order.requested_quantity)} {order.symbol}: {detail}"
            )
        return "; ".join(descriptions)
    uncertain = [
        f"BUY {int(order.requested_quantity)} {order.symbol}"
        for order in results
        if order.acknowledgement == BuyAcknowledgement.NOT_ACKNOWLEDGED
    ]
    return (
        f"Acknowledgement was not received for {', '.join(uncertain)}; "
        "the order may still be active."
    )


def _append_broker_error_notes(
    notes: list[NoteOut],
    sells: Sequence[ExecutedOrder],
    buys: Sequence[BuyOrderResult],
) -> None:
    existing = {note.text for note in notes}
    for order in [*sells, *buys]:
        code = order.broker_error_code
        message = order.broker_error_message
        if code is None and not message:
            continue
        detail = f"{code}: {message}" if code is not None and message else str(code or message)
        quantity = (
            order.quantity if isinstance(order, ExecutedOrder) else order.requested_quantity
        )
        text = f"Broker error for {order.side} {int(quantity)} {order.symbol}: {detail}"
        if text not in existing:
            notes.append(_note("warning", text))
            existing.add(text)


async def _wait_for_buy_acknowledgements(
    conn: BrokerConnection,
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
    deps: RunDeps,
    deadline: float,
) -> tuple[
    list[BuyOrderResult],
    Optional[FailureReason],
    Optional[str],
    bool,
]:
    """Wait for one complete buy set under the caller's single deadline."""
    interval = deps.app_config.trading.order_status_check_interval_seconds
    loop = asyncio.get_running_loop()
    accepted_before_deadline: set[str] = set()
    while True:
        try:
            states = await conn.order_states([
                handle for _order, handle in orders_and_handles
            ])
        except Exception:  # noqa: BLE001 - broker status must fail closed
            return (
                _current_buy_results(orders_and_handles, []),
                FailureReason.ORDERS_FAILED,
                "The broker's buy-order status became unavailable.",
                False,
            )
        results = _current_buy_results(orders_and_handles, states)
        if any(
            order.acknowledgement == BuyAcknowledgement.REJECTED
            for order in results
        ):
            return (
                results,
                FailureReason.ORDERS_FAILED,
                _buy_failure_message(results),
                True,
            )
        if loop.time() >= deadline:
            results = [
                result
                if handle in accepted_before_deadline
                else result.model_copy(
                    update={"acknowledgement": BuyAcknowledgement.NOT_ACKNOWLEDGED}
                )
                for result, (_order, handle) in zip(results, orders_and_handles)
            ]
            return (
                results,
                FailureReason.ORDERS_TIMED_OUT,
                _buy_failure_message(results),
                True,
            )
        accepted_before_deadline.update(
            handle
            for result, (_order, handle) in zip(results, orders_and_handles)
            if result.acknowledgement == BuyAcknowledgement.ACCEPTED
        )
        if all(
            order.acknowledgement == BuyAcknowledgement.ACCEPTED
            for order in results
        ):
            return results, None, None, True
        await asyncio.sleep(interval)


async def _incomplete_buy_placement_results(
    conn: BrokerConnection,
    intended_orders: Sequence[PlannedOrder],
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
    *,
    broker_error_code: Optional[int] = None,
    broker_error_message: Optional[str] = None,
    attempted_order_unknown: bool = False,
) -> tuple[list[BuyOrderResult], bool]:
    """Snapshot placed buys and mark the unsent tail after placement stops."""
    try:
        states = await conn.order_states(
            [handle for _order, handle in orders_and_handles]
        )
    except Exception:  # noqa: BLE001 - preserve the original placement failure
        states = []
        evidence_complete = False
    else:
        evidence_complete = True
    results = _current_buy_results(orders_and_handles, states)
    for index, unplaced_order in enumerate(
        intended_orders[len(orders_and_handles):]
    ):
        results.append(_buy_result(
            unplaced_order,
            (
                BuyAcknowledgement.NOT_ACKNOWLEDGED
                if attempted_order_unknown and index == 0
                else BuyAcknowledgement.NOT_PLACED
            ),
            broker_error_code=broker_error_code if index == 0 else None,
            broker_error_message=broker_error_message if index == 0 else None,
        ))
    return results, evidence_complete and not attempted_order_unknown


def _trimmed_symbols(plan: BuyPlan) -> list[str]:
    return list(plan.trimmed_symbols)


async def _wait_for_orders(
    conn: BrokerConnection,
    orders_and_handles: Sequence[tuple[PlannedOrder, str]],
    deps: RunDeps,
    logger: logging.Logger,
) -> list[ExecutedOrder]:
    """Wait until every sell fills or the sell leg stops making progress."""
    cfg = deps.app_config.trading
    interval = cfg.order_status_check_interval_seconds
    handles = [handle for _order, handle in orders_and_handles]
    inactivity_started_at = deps.monotonic()
    high_water_filled = 0.0
    highest_filled_by_handle: dict[str, float] = {}
    while True:
        try:
            states = _validate_sell_states(
                orders_and_handles,
                await conn.order_states(handles),
            )
        except _RunFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - broker status must fail closed
            logger.warning(
                "sell-order status unavailable (%s)", type(exc).__name__
            )
            raise _RunFailed(
                FailureReason.ORDERS_FAILED,
                "The broker's sell-order status became unavailable.",
            ) from None

        terminal = [
            state for state in states
            if state.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED}
        ]
        evidence = _sell_evidence(states)
        if any(
            state.filled_quantity + EPS
            < highest_filled_by_handle.get(state.handle, 0.0)
            for state in states
        ):
            raise _RunFailed(
                FailureReason.ORDERS_FAILED,
                "The broker returned contradictory sell-order progress.",
                sell_evidence=evidence,
            )
        highest_filled_by_handle.update(
            (state.handle, state.filled_quantity) for state in states
        )
        if terminal:
            listing = ", ".join(
                f"{state.side.value} {int(state.quantity)} {state.symbol}: "
                f"{state.status.value}"
                for state in terminal
            )
            raise _RunFailed(
                FailureReason.ORDERS_FAILED,
                listing,
                sell_evidence=evidence,
            )
        if all(state.status == OrderStatus.FILLED for state in states):
            return evidence

        combined_filled = sum(state.filled_quantity for state in states)
        observed_at = deps.monotonic()
        if combined_filled > high_water_filled + EPS:
            high_water_filled = combined_filled
            inactivity_started_at = observed_at
        if (
            observed_at - inactivity_started_at
            >= cfg.sell_inactivity_timeout_seconds
        ):
            working = [
                state for state in states
                if state.status == OrderStatus.WORKING
            ]
            listing = ", ".join(
                f"{state.side.value} {int(state.filled_quantity)} of "
                f"{int(state.quantity)} {state.symbol}"
                for state in working
            )
            raise _RunFailed(
                FailureReason.ORDERS_TIMED_OUT,
                listing,
                sell_evidence=evidence,
            )
        await deps.sleep(interval)


async def _refresh_post_sell_account_state(
    conn: BrokerConnection,
    deps: RunDeps,
) -> AccountState:
    retries = deps.app_config.trading.post_sell_account_refresh_max_retries
    delay = (
        deps.app_config.trading.post_sell_account_refresh_retry_delay_seconds
    )
    for attempt in range(retries + 1):
        try:
            return await conn.refresh_account_state()
        except AccountDataError:
            if attempt == retries:
                raise
            await deps.sleep(delay)
    raise AssertionError("post-sell Account-state refresh loop did not return")


def _subtract_sells(
    positions: Sequence[Position], fills: Sequence[ExecutedOrder]
) -> list[Position]:
    """Simulate post-sell positions for Preview; live runs use refreshed broker positions."""
    sold: dict[str, float] = {}
    for f in fills:
        if f.side == Side.SELL.value:
            sold[f.symbol] = sold.get(f.symbol, 0.0) + f.filled_quantity
    result: list[Position] = []
    for p in positions:
        remaining = p.quantity - sold.get(p.symbol, 0.0)
        if remaining > EPS:
            result.append(Position(p.symbol, remaining))
    return result


def new_run_id(now: datetime, account_id: str) -> str:
    """§8.1 step 1: `<stamp>-<account>-<4 hex>` (also used for parent-side results)."""
    stamp = now.astimezone(ET).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{account_id}-{secrets.token_hex(2)}"


async def rebalance_account(
    account: AccountConfig,
    mode: RunMode,
    source: RunSource,
    deps: RunDeps,
    *,
    run_id: str,
) -> AccountRunResult:
    """Run one rebalance attempt for one account. Never raises."""
    # LOG-1: one adapter carrying strategy/account_id (from the worker) + run_id.
    # LoggerAdapter.process replaces `extra` rather than merging, so wrapping the
    # worker's adapter would let it overwrite run_id. Copy its fields and wrap
    # the underlying logger instead.
    if isinstance(deps.logger, logging.LoggerAdapter):
        _extra = dict(deps.logger.extra or {})
        base_logger = deps.logger.logger
    else:
        _extra = {}
        base_logger = deps.logger
    _extra["run_id"] = run_id
    adapter = logging.LoggerAdapter(base_logger, _extra)
    started_at = _utc_timestamp(deps.clock.now())

    record = RunRecord(
        run_id=run_id,
        account_id=account.account_id,
        strategy_name=account.strategy_name,
        mode=mode,
        source=source,
        started_at=started_at,
        replacement_set=account.replacement_set,
        execution_stage=ExecutionStage.FETCHING_ALLOCATIONS,
        final_order_evidence_complete=None,
    )

    result = AccountRunResult(
        run_id=run_id,
        account_id=account.account_id,
        strategy_name=account.strategy_name,
        mode=mode,
        source=source,
        outcome=RunOutcome.FAILED,
        record=record,
    )
    executed: list[ExecutedOrder] = []
    buy_orders: list[BuyOrderResult] = []
    notes: list[NoteOut] = []
    planned_sells: list[PlannedOrderOut] = []
    planned_buys: list[PlannedOrderOut] = []
    conn: Optional[BrokerConnection] = None
    sell_orders_and_handles: list[tuple[PlannedOrder, str]] = []
    sells_confirmed_filled = False

    def finish(
        outcome: RunOutcome,
        *,
        reason: Optional[FailureReason] = None,
        error_message: Optional[str] = None,
        value_end: Optional[float] = None,
        estimated_cash_remaining: Optional[float] = None,
    ) -> AccountRunResult:
        _append_broker_error_notes(notes, executed, buy_orders)
        result.outcome = outcome
        result.failure_reason = reason
        result.error_message = error_message
        result.executed = executed
        result.buy_orders = buy_orders
        result.planned_sells = planned_sells
        result.planned_buys = planned_buys
        result.notes = notes
        result.value_end = value_end
        result.estimated_cash_remaining = estimated_cash_remaining
        record.finished_at = _utc_timestamp(deps.clock.now())
        record.outcome = outcome
        record.failure_reason = reason
        record.error_message = error_message
        record.planned_sells = list(planned_sells)
        record.planned_buys = list(planned_buys)
        record.executed = list(executed)
        record.buy_orders = list(buy_orders)
        record.estimated_cash_remaining = estimated_cash_remaining
        record.notes = list(notes)
        result.record = record
        # LOG-1: one outcome line for every run (success, preview, failure, closed).
        parts = [f"outcome: {outcome.value}"]
        if reason is not None:
            parts.append(f"reason={reason.value}")
        if value_end is not None:
            parts.append(f"value_end={value_end:,.2f}")
        if estimated_cash_remaining is not None:
            parts.append(f"estimated_cash_remaining={estimated_cash_remaining:,.2f}")
        if error_message:
            parts.append(f"error={error_message}")
        adapter.info(" ".join(parts))
        return result

    def mark_final_evidence_incomplete() -> None:
        record.final_order_evidence_complete = False
        warning = "Final broker order evidence could not be collected."
        if all(note.text != warning for note in notes):
            notes.append(_note("warning", warning))

    async def fail(reason: FailureReason, message: str) -> AccountRunResult:
        if (
            conn is not None
            and sell_orders_and_handles
            and not sells_confirmed_filled
        ):
            try:
                executed[:] = await _sell_fills(conn, sell_orders_and_handles)
            except Exception:  # noqa: BLE001 - never raise out of fail()
                mark_final_evidence_incomplete()
            else:
                if record.final_order_evidence_complete is not False:
                    record.final_order_evidence_complete = True
        return finish(RunOutcome.FAILED, reason=reason, error_message=message)

    try:
        # ---- 2. allocations ------------------------------------------------ #
        try:
            raw_allocs: list[RawAllocation] = await deps.allocations.fetch(account.strategy_name)
        except AllocationsUnavailable as exc:
            return await fail(FailureReason.ALLOCATIONS_UNAVAILABLE, str(exc))
        record.raw_allocations = [
            RecordedAllocation(symbol=allocation.symbol, weight=allocation.weight)
            for allocation in raw_allocs
        ]

        # ---- 3. validate + scale + replacements --------------------------- #
        record.execution_stage = ExecutionStage.VALIDATING_TARGETS
        try:
            targets: Targets = validate_and_scale(raw_allocs)
        except InvalidTargetsError as exc:
            return await fail(FailureReason.TARGETS_INVALID, str(exc))

        for n in targets.notes:
            notes.append(_note(n.level, n.text))

        final_targets: dict[str, float] = targets.weights
        if account.replacement_set is not None:
            final_targets, repl_notes = apply_replacements(
                targets.weights, REPLACEMENT_SETS[account.replacement_set]
            )
            for n in repl_notes:
                notes.append(_note(n.level, n.text))

        adapter.info("raw weights: %s", targets.raw)
        adapter.info("scaled weights: %s", targets.scaled)
        adapter.info("final targets: %s", final_targets)
        record.raw_weights = targets.raw
        record.scaled_weights = targets.scaled
        record.targets = final_targets

        # ---- 4. market closed (live only, before any connection) ---------- #
        record.execution_stage = ExecutionStage.CHECKING_MARKET
        if mode == "live" and not deps.clock.is_open(deps.clock.now()):
            return finish(RunOutcome.MARKET_CLOSED, error_message="The market was closed.")

        # ---- 5-18. inside the connection ----------------------------------- #
        cfg = deps.app_config
        slippage = cfg.trading.buy_slippage_percent
        optimization_timeout = cfg.trading.optimization_timeout_seconds
        record.execution_stage = ExecutionStage.CONNECTING_TO_BROKER
        conn = deps.connection_factory(account)
        async with conn:
                # ---- 6. cancel own orders (live only) ---------------------- #
                cancelled = 0
                if mode == "live":
                    record.execution_stage = ExecutionStage.CANCELLING_OWN_ORDERS
                    try:
                        cancelled = await conn.cancel_own_orders(
                            cfg.trading.cancel_confirm_timeout_seconds
                        )
                    except CancelNotConfirmedError as exc:
                        return await fail(FailureReason.CANCEL_NOT_CONFIRMED, str(exc))
                    if cancelled > 0:
                        notes.append(_note(
                            "info", f"Cancelled {cancelled} earlier orders left by this app."
                        ))

                # ---- 7. working orders -------------------------------------- #
                record.execution_stage = ExecutionStage.CHECKING_WORKING_ORDERS
                working = await conn.working_orders()
                foreign = [w for w in working if not w.own]
                if foreign:
                    listing = ", ".join(
                        f"{w.side.value} {int(w.quantity)} {w.symbol}" for w in foreign
                    )
                    if mode == "live":
                        return await fail(FailureReason.FOREIGN_ORDERS, listing)
                    notes.append(_note("info", f"Foreign working orders: {listing}"))

                # ---- 8. state0 ---------------------------------------------- #
                record.execution_stage = ExecutionStage.READING_INITIAL_ACCOUNT_STATE
                try:
                    state0 = (
                        await conn.refresh_account_state()
                        if mode == "live" and cancelled > 0
                        else await conn.account_state()
                    )
                except AccountDataError as exc:
                    return await fail(FailureReason.ACCOUNT_DATA_UNAVAILABLE, str(exc))
                adapter.info("state0: cash=%s nlv=%s positions=%s",
                             state0.cash, state0.net_liquidation,
                             [(p.symbol, p.quantity) for p in state0.positions])

                # ---- 9. quotes0 + marks -------------------------------------- #
                record.execution_stage = ExecutionStage.READING_INITIAL_PRICES
                needed0 = sorted(
                    set(final_targets) | {p.symbol for p in state0.positions}
                )
                try:
                    q0 = await conn.quotes(needed0)
                except PricingError as exc:
                    return await fail(FailureReason.PRICING_FAILED, str(exc))
                marks: dict[str, float] = {}
                for symbol in needed0:
                    quote = q0.get(symbol)
                    if quote is None:
                        return await fail(FailureReason.PRICING_FAILED,
                                          f"No price available for {symbol}")
                    try:
                        price, source = quote.mark()
                    except NoPriceError:
                        return await fail(FailureReason.PRICING_FAILED,
                                          f"No price available for {symbol}")
                    marks[symbol] = price
                    if source.value != "mid":
                        notes.append(_note(
                            "info",
                            f"Priced {symbol} from {_SOURCE_PHRASE.get(source.value, source.value)} "
                            f"(no live quote).",
                        ))

                # ---- 10. fixed reserve + sell plan --------------------------- #
                record.execution_stage = ExecutionStage.PLANNING_SELLS
                V0 = state0.cash + sum(
                    p.quantity * marks[p.symbol] for p in state0.positions
                )
                reserve = (cfg.trading.minimum_cash_reserve_percent / 100.0) * V0
                record.V0 = V0
                record.reserve = reserve
                record.state0 = RecordedAccountState(
                    cash=state0.cash,
                    net_liquidation=state0.net_liquidation,
                    positions=[
                        RecordedPosition(symbol=p.symbol, quantity=p.quantity)
                        for p in state0.positions
                    ],
                )
                record.prices = _prices_record(q0, marks)
                sell_plan = plan_sells(
                    state0.positions,
                    final_targets,
                    q0,
                    state0.cash,
                    reserve,
                    slippage,
                    conn.supports_fractional,
                    optimization_timeout,
                )
                for n in sell_plan.notes:
                    notes.append(_note(n.level, n.text))
                nlv = state0.net_liquidation
                nlv_mismatch = (nlv > 0 and abs(V0 - nlv) / nlv > 0.02) or (nlv <= 0 and V0 > 0)
                if nlv_mismatch:
                    message = (f"Computed portfolio value ${V0:,.2f} differs from the broker's "
                               f"reported net liquidation value ${nlv:,.2f} by more than 2%.")
                    if mode == "live":
                        return await fail(FailureReason.ACCOUNT_DATA_MISMATCH, message)
                    notes.append(_note("warning", message))

                # ---- 11. log + preview --------------------------------------- #
                adapter.info(
                    "PLAN sells: %s | V0 $%s reserve $%s",
                    ", ".join(f"{o.symbol} -{int(o.quantity)}" for o in sell_plan.orders),
                    f"{V0:,.2f}", f"{reserve:,.2f}",
                )
                # REC-2 / M2: record the planned sell orders as soon as the plan is
                # final, so a later failure still shows what the run was about to do.
                planned_sells.extend(_plans_out(sell_plan.orders))

                if mode == "preview":
                    # simulate sells at the sell reference, then plan buys
                    proceeds = 0.0
                    for order in sell_plan.orders:
                        try:
                            ref, _src = q0[order.symbol].sell_reference()
                        except NoPriceError:
                            return await fail(FailureReason.PRICING_FAILED,
                                              f"No sell reference for {order.symbol}")
                        proceeds += order.quantity * ref
                    cash_after = state0.cash + proceeds
                    record.cash_base = cash_after
                    pos_after = _subtract_sells(
                        state0.positions,
                        [ExecutedOrder(symbol=o.symbol, side=o.side.value,
                                       quantity=o.quantity, filled_quantity=o.quantity,
                                       average_fill_price=None, status="FILLED")
                         for o in sell_plan.orders],
                    )
                    record.execution_stage = ExecutionStage.PLANNING_BUYS
                    buy_plan = plan_buys(
                        pos_after,
                        final_targets,
                        q0,
                        cash_after,
                        reserve,
                        slippage,
                        conn.supports_fractional,
                        optimization_timeout,
                    )
                    for n in buy_plan.notes:
                        notes.append(_note(n.level, n.text))
                    planned_buys.extend(_plans_out(buy_plan.orders))
                    record.planned_sells = list(planned_sells)
                    record.planned_buys = list(planned_buys)
                    record.trimmed = _trimmed_symbols(buy_plan)
                    record.V1 = buy_plan.total_value
                    estimated_cash_remaining = cash_after - sum(
                        order.quantity * (order.limit_price or 0.0)
                        for order in buy_plan.orders
                    )
                    return finish(
                        RunOutcome.PREVIEWED,
                        value_end=V0,
                        estimated_cash_remaining=estimated_cash_remaining,
                    )

                # ---- 12. sell leg -------------------------------------------- #
                if sell_plan.orders:
                    record.execution_stage = ExecutionStage.CHECKING_MARKET
                    if not deps.clock.is_open(deps.clock.now()):
                        return await fail(FailureReason.MARKET_CLOSED_DURING_RUN,
                                          "The market closed while the run was in progress.")
                    try:
                        record.execution_stage = ExecutionStage.SUBMITTING_SELLS
                        for order in sell_plan.orders:
                            handle = await conn.place(OrderRequest(
                                order.symbol, order.side, order.quantity,
                                order.limit_price, run_id,
                            ))
                            sell_orders_and_handles.append((order, handle))
                    except OrderPlacementError as exc:
                        if exc.code is not None:
                            notes.append(_note("warning", f"Broker error {exc.code}: {exc.message}"))
                        return await fail(FailureReason.ORDER_PLACEMENT_FAILED, str(exc))
                    except Exception as exc:  # noqa: BLE001 - any transport error = placement failure
                        adapter.error(
                            "unexpected sell order placement error (%s)",
                            type(exc).__name__,
                        )
                        mark_final_evidence_incomplete()
                        return await fail(
                            FailureReason.ORDER_PLACEMENT_FAILED,
                            UNEXPECTED_ORDER_PLACEMENT_MESSAGE,
                        )
                    try:
                        record.execution_stage = ExecutionStage.WAITING_FOR_SELLS
                        executed[:] = await _wait_for_orders(
                            conn, sell_orders_and_handles, deps, adapter
                        )
                        sells_confirmed_filled = True
                        record.final_order_evidence_complete = True
                    except _RunFailed as rf:
                        if rf.sell_evidence is not None:
                            executed[:] = rf.sell_evidence
                        return await fail(rf.reason, rf.message)

                # ---- 13. post-sell Account state ------------------------------ #
                if sell_plan.orders:
                    record.execution_stage = (
                        ExecutionStage.REFRESHING_POST_SELL_ACCOUNT_STATE
                    )
                    try:
                        post_sell_state = await _refresh_post_sell_account_state(
                            conn, deps
                        )
                    except AccountDataError as exc:
                        return await fail(
                            FailureReason.ACCOUNT_DATA_UNAVAILABLE,
                            str(exc),
                        )
                    cash_base = post_sell_state.cash
                    positions_after = list(post_sell_state.positions)
                else:
                    cash_base = state0.cash
                    positions_after = list(state0.positions)
                record.cash_base = cash_base

                # ---- 15. quotes1 ---------------------------------------------- #
                record.execution_stage = ExecutionStage.READING_BUY_PRICES
                needed1 = sorted(set(final_targets) | {p.symbol for p in positions_after})
                try:
                    q1 = await conn.quotes(needed1)
                except PricingError as exc:
                    return await fail(FailureReason.PRICING_FAILED, str(exc))
                for symbol in needed1:
                    if symbol not in q1:
                        return await fail(FailureReason.PRICING_FAILED,
                                          f"No price available for {symbol}")
                    try:
                        _ref, bsource = q1[symbol].buy_reference()
                    except NoPriceError:
                        return await fail(FailureReason.PRICING_FAILED,
                                          f"No buy reference for {symbol}")
                    if bsource.value != "ask":
                        notes.append(_note(
                            "info",
                            f"Priced {symbol} from {_SOURCE_PHRASE.get(bsource.value, bsource.value)} "
                            f"(no live quote).",
                        ))

                # ---- 16. buy plan --------------------------------------------- #
                record.execution_stage = ExecutionStage.PLANNING_BUYS
                record.prices = _prices_record(q1, marks)
                buy_plan = plan_buys(
                    positions_after,
                    final_targets,
                    q1,
                    cash_base,
                    reserve,
                    slippage,
                    conn.supports_fractional,
                    optimization_timeout,
                )
                for n in buy_plan.notes:
                    notes.append(_note(n.level, n.text))
                cost = sum(o.quantity * (o.limit_price or 0.0) for o in buy_plan.orders)
                adapter.info(
                    "PLAN buys: %s | cash_base $%s budget $%s cost<= $%s",
                    ", ".join(
                        f"{o.symbol} +{int(o.quantity)} "
                        f"{'' if o.limit_price is None else f'≤${o.limit_price:,.2f}'}"
                        for o in buy_plan.orders
                    ),
                    f"{cash_base:,.2f}", f"{buy_plan.budget:,.2f}", f"{cost:,.2f}",
                )
                # REC-2 / M2: record the planned buys + prices/V1/trimmed now so a
                # buy-leg failure keeps them (and the notification can say "BUY orders
                # did not complete.").
                planned_buys.extend(_plans_out(buy_plan.orders))
                record.V1 = buy_plan.total_value
                record.trimmed = _trimmed_symbols(buy_plan)

                # ---- 17. buy leg ---------------------------------------------- #
                if buy_plan.orders:
                    record.execution_stage = ExecutionStage.CHECKING_MARKET
                    if not deps.clock.is_open(deps.clock.now()):
                        return await fail(FailureReason.MARKET_CLOSED_DURING_RUN,
                                          "The market closed while the run was in progress.")
                    orders_and_handles: list[tuple[PlannedOrder, str]] = []
                    try:
                        record.execution_stage = ExecutionStage.SUBMITTING_BUYS
                        for order in buy_plan.orders:
                            handle = await conn.place(OrderRequest(
                                order.symbol, order.side, order.quantity,
                                order.limit_price, run_id,
                            ))
                            orders_and_handles.append((order, handle))
                    except OrderPlacementError as exc:
                        buy_results, evidence_complete = (
                            await _incomplete_buy_placement_results(
                                conn,
                                buy_plan.orders,
                                orders_and_handles,
                                broker_error_code=exc.code,
                                broker_error_message=exc.message,
                            )
                        )
                        buy_orders[:] = buy_results
                        if evidence_complete:
                            record.final_order_evidence_complete = True
                        else:
                            mark_final_evidence_incomplete()
                        return await fail(FailureReason.ORDER_PLACEMENT_FAILED, str(exc))
                    except Exception as exc:  # noqa: BLE001 - any transport error = placement failure
                        adapter.error(
                            "unexpected buy order placement error (%s)",
                            type(exc).__name__,
                        )
                        buy_results, evidence_complete = (
                            await _incomplete_buy_placement_results(
                                conn,
                                buy_plan.orders,
                                orders_and_handles,
                                attempted_order_unknown=True,
                            )
                        )
                        buy_orders[:] = buy_results
                        if evidence_complete:
                            record.final_order_evidence_complete = True
                        else:
                            mark_final_evidence_incomplete()
                        return await fail(
                            FailureReason.ORDER_PLACEMENT_FAILED,
                            UNEXPECTED_ORDER_PLACEMENT_MESSAGE,
                        )
                    record.execution_stage = (
                        ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS
                    )
                    loop = asyncio.get_running_loop()
                    buy_deadline = loop.time() + cfg.trading.buy_order_timeout_seconds
                    (
                        buy_results,
                        failure_reason,
                        failure_message,
                        evidence_complete,
                    ) = (
                        await _wait_for_buy_acknowledgements(
                            conn, orders_and_handles, deps, buy_deadline
                        )
                    )
                    buy_orders[:] = buy_results
                    if evidence_complete:
                        record.final_order_evidence_complete = True
                    else:
                        mark_final_evidence_incomplete()
                    if failure_reason is not None:
                        return await fail(failure_reason, failure_message or "Buy orders failed.")

                # ---- 18. success ---------------------------------------------- #
                estimated_cash_remaining = cash_base - cost
                record.planned_sells = list(planned_sells)
                record.planned_buys = list(planned_buys)
                record.trimmed = _trimmed_symbols(buy_plan)
                record.V1 = buy_plan.total_value
                record.executed = list(executed)
                record.buy_orders = list(buy_orders)
                for order in executed:
                    adapter.info(
                        "order %s %s qty=%s filled=%s avg=%s status=%s",
                        order.side, order.symbol, order.quantity,
                        order.filled_quantity, order.average_fill_price, order.status,
                    )
                return finish(
                    RunOutcome.SUCCEEDED,
                    value_end=buy_plan.total_value,
                    estimated_cash_remaining=estimated_cash_remaining,
                )
    except ConnectionFailedError as exc:
        return await fail(FailureReason.CONNECTION_FAILED, str(exc))
    except NoPriceError as exc:
        return await fail(FailureReason.PRICING_FAILED, str(exc))
    except OptimizationError as exc:
        return await fail(FailureReason.OPTIMIZATION_FAILED, str(exc))
    except _RunFailed as rf:
        return await fail(rf.reason, rf.message)
    except BaseException as exc:  # noqa: BLE001 - unexpected -> INTERNAL_ERROR
        type_name = type(exc).__name__
        adapter.error("internal error during run (%s)", type_name)
        return await fail(FailureReason.INTERNAL_ERROR, INTERNAL_ERROR_MESSAGE)


def _prices_record(q: dict, marks: dict[str, float]) -> dict[str, PriceEvidence]:
    """REC-2 `prices` block from a quote map: raw fields + used mark/buy refs."""
    out: dict[str, PriceEvidence] = {}
    for symbol, quote in q.items():
        entry = PriceEvidence(
            bid=quote.bid,
            ask=quote.ask,
            last=quote.last,
            close=quote.close,
            bar_close=quote.bar_close,
            used_mark=marks.get(symbol),
        )
        try:
            _m, m_src = quote.mark()
            entry.mark_source = m_src.value
        except NoPriceError:
            pass
        try:
            _b, b_src = quote.buy_reference()
            entry.buy_reference = _b
            entry.buy_source = b_src.value
        except NoPriceError:
            pass
        out[symbol] = entry
    return out


def _utc_timestamp(value: datetime) -> str:
    """Return a durable RFC 3339 UTC timestamp ending in ``Z``."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=ET)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
