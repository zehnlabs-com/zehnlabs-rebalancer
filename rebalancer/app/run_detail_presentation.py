"""Pure interpretation of durable run facts for the run-detail dashboard."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from types import MappingProxyType
from typing import Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field
from rebalance_calculator import REPLACEMENT_SETS

from .presentation import format_dashboard_time, format_strategy_name
from .results import (
    BuyAcknowledgement,
    ExecutionStage,
    FailureReason,
    PlannedOrderOut,
    RunMode,
    RunOutcome,
    RunRecord,
)
from .state.models import RunStatus, StoredRun, parse_utc


Tone = Literal["success", "warning", "error", "info", "neutral"]
SuccessActivity = Literal[
    "accepted_buys",
    "unavailable_buy_evidence",
    "sell_only",
    "no_orders",
]
_INSPECT_BROKER_ACTION = (
    "Inspect broker open orders and positions before starting another rebalance."
)


class _ViewModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PresentationCopy(_ViewModel):
    verdict: str
    summary: str
    tone: Tone
    next_action: Optional[str] = None


FAILURE_REASON_PRESENTATION: Mapping[FailureReason, PresentationCopy] = MappingProxyType(
    {
        FailureReason.ALLOCATIONS_UNAVAILABLE: PresentationCopy(
            verdict="Strategy allocations unavailable",
            summary="The run could not retrieve allocations from the strategy.",
            tone="error",
            next_action="Check Zehnlabs connectivity and try the run again.",
        ),
        FailureReason.TARGETS_INVALID: PresentationCopy(
            verdict="Strategy allocations invalid",
            summary="The received strategy allocations could not be converted into valid targets.",
            tone="error",
            next_action="Review the recorded allocations and correct the strategy before retrying.",
        ),
        FailureReason.CONNECTION_FAILED: PresentationCopy(
            verdict="Broker connection failed",
            summary="The run could not establish the required broker connection.",
            tone="error",
            next_action="Check the Gateway connection and authentication before retrying.",
        ),
        FailureReason.CANCEL_NOT_CONFIRMED: PresentationCopy(
            verdict="Earlier order cancellation unconfirmed",
            summary="The run could not confirm that earlier application orders were cancelled.",
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
        FailureReason.FOREIGN_ORDERS: PresentationCopy(
            verdict="Other working orders detected",
            summary="The run stopped because the broker reported working orders from another source.",
            tone="error",
            next_action="Resolve the other working orders at the broker before starting another rebalance.",
        ),
        FailureReason.ACCOUNT_DATA_UNAVAILABLE: PresentationCopy(
            verdict="Account data unavailable",
            summary="The run could not read all required account data from the broker.",
            tone="error",
            next_action="Check the broker's account data and try the run again.",
        ),
        FailureReason.ACCOUNT_DATA_MISMATCH: PresentationCopy(
            verdict="Account value changed unexpectedly",
            summary="The account values did not pass the run's safety cross-check.",
            tone="error",
            next_action="Review the recorded account state and current broker positions before retrying.",
        ),
        FailureReason.PRICING_FAILED: PresentationCopy(
            verdict="Required prices unavailable",
            summary="The run could not obtain safe prices for every required symbol.",
            tone="error",
            next_action="Check market-data availability before trying the run again.",
        ),
        FailureReason.OPTIMIZATION_FAILED: PresentationCopy(
            verdict="Order planning failed",
            summary="The run could not produce a safe, valid order plan.",
            tone="error",
            next_action="Review the recorded targets, account state, and prices before retrying.",
        ),
        FailureReason.MARKET_CLOSED_DURING_RUN: PresentationCopy(
            verdict="Market closed during the run",
            summary="The run stopped because the market was not open for live trading.",
            tone="warning",
            next_action="Wait for the next market session before starting another live rebalance.",
        ),
        FailureReason.ORDER_PLACEMENT_FAILED: PresentationCopy(
            verdict="Order submission failed",
            summary="The run stopped while submitting an order to the broker.",
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
        FailureReason.ORDERS_FAILED: PresentationCopy(
            verdict="Required order state failed validation",
            summary=(
                "A required order failed or its broker status was unavailable or inconsistent."
            ),
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
        FailureReason.ORDERS_TIMED_OUT: PresentationCopy(
            verdict="Order progress timed out",
            summary="A required order stopped making progress before the inactivity deadline.",
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
        FailureReason.STRATEGY_BUSY: PresentationCopy(
            verdict="Strategy already running",
            summary="The run stopped before execution because this strategy already had an active batch.",
            tone="warning",
            next_action="Wait for the active strategy run to finish before trying again.",
        ),
        FailureReason.WORKER_CRASHED: PresentationCopy(
            verdict="Execution worker stopped",
            summary="The worker stopped before it could return complete run evidence.",
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
        FailureReason.INTERNAL_ERROR: PresentationCopy(
            verdict="Internal execution error",
            summary="The run stopped because of an unexpected internal error.",
            tone="error",
            next_action="Check the broker for working orders and positions when activity cannot be ruled out, then review the application logs.",
        ),
    }
)


RUN_OUTCOME_PRESENTATION: Mapping[RunOutcome, PresentationCopy] = MappingProxyType(
    {
        RunOutcome.SUCCEEDED: PresentationCopy(
            verdict="Rebalance completed",
            summary="Required sell orders filled and broker accepted all required buy orders.",
            tone="success",
        ),
        RunOutcome.FAILED: PresentationCopy(
            verdict="Run failed",
            summary="The run stopped before it completed.",
            tone="error",
        ),
        RunOutcome.MARKET_CLOSED: PresentationCopy(
            verdict="Market closed",
            summary="The run stopped before live trading because the market was closed.",
            tone="warning",
            next_action="Wait for the next market session before starting another live rebalance.",
        ),
        RunOutcome.PREVIEWED: PresentationCopy(
            verdict="Preview completed",
            summary="The preview calculated a plan without placing or cancelling orders.",
            tone="success",
        ),
    }
)


RUN_STATUS_PRESENTATION: Mapping[RunStatus, PresentationCopy] = MappingProxyType(
    {
        RunStatus.RUNNING: PresentationCopy(
            verdict="Run in progress",
            summary="Execution is in progress.",
            tone="warning",
        ),
        RunStatus.TERMINAL: PresentationCopy(
            verdict="Run finished",
            summary="The run has a durable terminal result.",
            tone="neutral",
        ),
        RunStatus.INTERRUPTED: PresentationCopy(
            verdict="Run interrupted",
            summary="The process stopped before a durable result was recorded.",
            tone="error",
            next_action=_INSPECT_BROKER_ACTION,
        ),
    }
)


class RunFactView(_ViewModel):
    label: str
    value: str


class AllocationView(_ViewModel):
    """One allocation row.

    ``replaced_from`` names the Strategy symbols a Replacement Set moved into
    ``symbol``, so the template can keep both tables in Strategy order.
    """

    symbol: str
    weight: str
    replaced_from: tuple[str, ...] = ()


class AllocationsView(_ViewModel):
    """Strategy targets, the targets used for planning, and the cash left over.

    ``None`` means the value was not recorded; an empty tuple means the run
    recorded that the strategy holds nothing.
    """

    strategy: Optional[tuple[AllocationView, ...]] = None
    optimized: Optional[tuple[AllocationView, ...]] = None
    estimated_cash_remaining: Optional[str] = None


class RunTimingView(_ViewModel):
    requested_at: str
    requested: str
    started_at: Optional[str] = None
    started: Optional[str] = None
    finished_at: Optional[str] = None
    finished: Optional[str] = None
    duration: Optional[str] = None


class SellActivityView(_ViewModel):
    symbol: str
    requested_quantity: str
    filled_quantity: str
    remaining_quantity: str
    application_status: str
    broker_status: str
    average_fill_price: str
    broker_error: Optional[str] = None
    hold_reason: Optional[str] = None
    market_cap_price: Optional[str] = None

    @property
    def evidence_lines(self) -> tuple[str, ...]:
        lines = [
            f"Requested {self.requested_quantity} · Filled {self.filled_quantity}"
            f" · Remaining {self.remaining_quantity}",
        ]
        if not (_is_filled(self.application_status) and _is_filled(self.broker_status)):
            lines.append(
                f"Application status {self.application_status}"
                f" · Broker status {self.broker_status}"
            )
        lines.append(f"Average fill price {self.average_fill_price}")
        if self.hold_reason:
            lines.append(f"Hold reason {self.hold_reason}")
        if self.market_cap_price:
            lines.append(f"Market-cap price {self.market_cap_price}")
        return tuple(lines)


class BuyActivityView(_ViewModel):
    symbol: str
    requested_quantity: str
    order_type: str
    limit_price: str
    acknowledgement: str
    broker_status: str
    broker_error: Optional[str] = None

    @property
    def evidence_lines(self) -> tuple[str, ...]:
        lines = [
            f"BUY {self.requested_quantity} requested · {self.order_type} @ {self.limit_price}"
            f" · {self.acknowledgement}",
        ]
        if not _is_filled(self.broker_status):
            lines.append(f"Broker status {self.broker_status}")
        return tuple(lines)


class BrokerActivityView(_ViewModel):
    evidence_message: str
    sells: tuple[SellActivityView, ...] = ()
    buys: tuple[BuyActivityView, ...] = ()


class PlannedOrderView(_ViewModel):
    symbol: str
    quantity: str
    limit_price: Optional[str] = None


class SymbolOrdersView(_ViewModel):
    symbol: str
    plans: tuple[PlannedOrderView, ...]
    activity: tuple[SellActivityView | BuyActivityView, ...]


class RunNoteView(_ViewModel):
    level: Literal["info", "warning"]
    label: str
    text: str


class InvestigationItemView(_ViewModel):
    label: str
    value: str
    is_json: bool = False


class InvestigationSectionView(_ViewModel):
    title: str
    items: tuple[InvestigationItemView, ...]


class RunDetailView(_ViewModel):
    run_id: str
    account_id: str
    strategy_name: str
    verdict: str
    verdict_tone: Tone
    summary: str
    in_progress: bool
    account_impact: str
    next_action: Optional[str] = None
    safe_error_detail: Optional[str] = None
    facts: tuple[RunFactView, ...]
    timing: RunTimingView
    broker_activity: BrokerActivityView
    planned_sells: tuple[PlannedOrderView, ...]
    planned_buys: tuple[PlannedOrderView, ...]
    allocations: AllocationsView = Field(default_factory=AllocationsView)
    retry_information: Optional[str] = None
    notes: tuple[RunNoteView, ...] = ()
    investigation: tuple[InvestigationSectionView, ...] = ()

    @property
    def sells(self) -> tuple[SymbolOrdersView, ...]:
        return _symbol_orders(self.planned_sells, self.broker_activity.sells)

    @property
    def buys(self) -> tuple[SymbolOrdersView, ...]:
        return _symbol_orders(self.planned_buys, self.broker_activity.buys)


def _symbol_orders(
    plans: Sequence[PlannedOrderView],
    activity: Sequence[SellActivityView | BuyActivityView],
) -> tuple[SymbolOrdersView, ...]:
    plans_by_symbol: dict[str, list[PlannedOrderView]] = defaultdict(list)
    activity_by_symbol: dict[str, list[SellActivityView | BuyActivityView]] = defaultdict(list)
    for order in plans:
        plans_by_symbol[order.symbol].append(order)
    for order in activity:
        activity_by_symbol[order.symbol].append(order)
    return tuple(
        SymbolOrdersView(
            symbol=symbol,
            plans=tuple(plans_by_symbol.get(symbol, ())),
            activity=tuple(activity_by_symbol.get(symbol, ())),
        )
        for symbol in dict.fromkeys((*plans_by_symbol, *activity_by_symbol))
    )


_PRE_ORDER_STAGES = frozenset(
    {
        ExecutionStage.PRE_EXECUTION,
        ExecutionStage.FETCHING_ALLOCATIONS,
        ExecutionStage.VALIDATING_TARGETS,
        ExecutionStage.CHECKING_MARKET,
        ExecutionStage.CONNECTING_TO_BROKER,
        ExecutionStage.CANCELLING_OWN_ORDERS,
        ExecutionStage.CHECKING_WORKING_ORDERS,
        ExecutionStage.READING_INITIAL_ACCOUNT_STATE,
        ExecutionStage.READING_INITIAL_PRICES,
        ExecutionStage.PLANNING_SELLS,
    }
)
_SELL_STAGES = frozenset(
    {ExecutionStage.SUBMITTING_SELLS, ExecutionStage.WAITING_FOR_SELLS}
)
_POST_SELL_STAGES = frozenset(
    {
        ExecutionStage.REFRESHING_POST_SELL_ACCOUNT_STATE,
        ExecutionStage.READING_BUY_PRICES,
        ExecutionStage.PLANNING_BUYS,
    }
)
_BUY_STAGES = frozenset(
    {
        ExecutionStage.SUBMITTING_BUYS,
        ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
    }
)
_RETRY_NOTES = frozenset(
    {
        "An automatic retry was scheduled.",
        "This rebalance attempt will not be automatically retried.",
    }
)


def _number(value: float) -> str:
    return f"{value:g}"


def _is_filled(value: str) -> bool:
    """True when a stored status says the order filled, in any letter case."""
    return value.strip().lower() == "filled"


def _broker_error(code: Optional[int], message: Optional[str]) -> Optional[str]:
    if code is not None and message:
        return f"{code}: {message}"
    if code is not None:
        return str(code)
    return message or None


def _duration(started_at: Optional[str], finished_at: Optional[str]) -> Optional[str]:
    if started_at is None or finished_at is None:
        return None
    seconds = max(0, int((parse_utc(finished_at) - parse_utc(started_at)).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


def _copy_for(run: StoredRun) -> PresentationCopy:
    if run.status != RunStatus.TERMINAL:
        return RUN_STATUS_PRESENTATION[run.status]
    if run.failure_reason is not None:
        return FAILURE_REASON_PRESENTATION[run.failure_reason]
    if run.outcome is not None:
        return RUN_OUTCOME_PRESENTATION[run.outcome]
    return RUN_STATUS_PRESENTATION[run.status]


def _record(run: StoredRun) -> Optional[RunRecord]:
    return run.result.record if run.result is not None else None


def _sell_views(record: Optional[RunRecord]) -> tuple[SellActivityView, ...]:
    if record is None:
        return ()
    return tuple(
        SellActivityView(
            symbol=order.symbol,
            requested_quantity=_number(order.quantity),
            filled_quantity=_number(order.filled_quantity),
            remaining_quantity=(
                _number(order.remaining_quantity)
                if order.remaining_quantity is not None
                else "Not recorded"
            ),
            application_status=order.status or "Unknown",
            broker_status=order.broker_status or "Not recorded",
            average_fill_price=(
                _number(order.average_fill_price)
                if order.average_fill_price is not None
                else "Unknown"
            ),
            broker_error=_broker_error(order.broker_error_code, order.broker_error_message),
            hold_reason=order.hold_reason or None,
            market_cap_price=(
                _number(order.market_cap_price)
                if order.market_cap_price is not None
                else None
            ),
        )
        for order in record.executed
    )


def _buy_views(record: Optional[RunRecord]) -> tuple[BuyActivityView, ...]:
    if record is None:
        return ()
    return tuple(
        BuyActivityView(
            symbol=order.symbol,
            requested_quantity=_number(order.requested_quantity),
            order_type=order.order_type,
            limit_price=_number(order.limit_price),
            acknowledgement=order.acknowledgement.value.replace("_", " ").capitalize(),
            broker_status=order.broker_status or "Not recorded",
            broker_error=_broker_error(order.broker_error_code, order.broker_error_message),
        )
        for order in record.buy_orders
    )


def _planned_views(orders: Sequence[PlannedOrderOut]) -> tuple[PlannedOrderView, ...]:
    return tuple(
        PlannedOrderView(
            symbol=order.symbol,
            quantity=_number(order.quantity),
            limit_price=_number(order.limit_price) if order.limit_price is not None else None,
        )
        for order in orders
    )


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _allocation_views(
    weights: Optional[Mapping[str, float]],
) -> Optional[tuple[AllocationView, ...]]:
    if weights is None:
        return None
    return tuple(
        AllocationView(symbol=symbol, weight=f"{weight:.2%}")
        for symbol, weight in sorted(weights.items())
    )


def _replacement_sources(
    weights: Optional[Mapping[str, float]], replacement_set: Optional[str]
) -> Mapping[str, tuple[str, ...]]:
    """Map each planned symbol to the Strategy symbols a Replacement Set moved."""
    if weights is None or replacement_set is None:
        return {}
    grouped: dict[str, list[str]] = defaultdict(list)
    for rule in REPLACEMENT_SETS.get(replacement_set, ()):
        if weights.get(rule.source, 0) != 0:
            grouped[rule.target].append(rule.source)
    return {target: tuple(sorted(sources)) for target, sources in grouped.items()}


def _optimized_allocation_views(
    targets: Optional[Mapping[str, float]],
    weights: Optional[Mapping[str, float]],
    replacement_set: Optional[str],
) -> Optional[tuple[AllocationView, ...]]:
    """Planned targets followed in Strategy order so both tables line up."""
    if targets is None:
        return None
    sources_by_target = _replacement_sources(weights, replacement_set)
    positions = {symbol: index for index, symbol in enumerate(sorted(weights or {}))}
    rows: list[tuple[int, str, tuple[str, ...], float]] = []
    for symbol, weight in targets.items():
        replaced_from = tuple(
            source
            for source in sources_by_target.get(symbol, ())
            if source in positions
        )
        position = min(
            (positions[source] for source in replaced_from),
            default=positions.get(symbol, len(positions)),
        )
        rows.append((position, symbol, replaced_from, weight))
    rows.sort(key=lambda row: (row[0], row[1]))
    return tuple(
        AllocationView(
            symbol=symbol,
            weight=f"{weight:.2%}",
            replaced_from=replaced_from,
        )
        for _, symbol, replaced_from, weight in rows
    )


def _allocations(run: StoredRun, record: Optional[RunRecord]) -> AllocationsView:
    if record is None:
        return AllocationsView()
    cash = record.estimated_cash_remaining
    if cash is None:
        cash = run.estimated_cash_remaining
    return AllocationsView(
        strategy=_allocation_views(record.raw_weights),
        optimized=_optimized_allocation_views(
            record.targets, record.raw_weights, record.replacement_set
        ),
        estimated_cash_remaining=_money(cash) if cash is not None else None,
    )


def _evidence_message(run: StoredRun, record: Optional[RunRecord]) -> str:
    if run.run_mode == RunMode.PREVIEW:
        return "Broker evidence is not applicable to Preview."
    if run.status == RunStatus.RUNNING:
        return "Final broker evidence is not available while execution is in progress."
    if run.status == RunStatus.INTERRUPTED:
        return "No durable final broker evidence was recorded."
    if (
        run.outcome == RunOutcome.SUCCEEDED
        and record is not None
        and not record.executed
        and not record.buy_orders
        and not record.planned_sells
        and not record.planned_buys
    ):
        return (
            "No final broker-order evidence was required because this run "
            "submitted no new orders."
        )
    if (
        record is not None
        and record.execution_stage in _PRE_ORDER_STAGES
        and not record.executed
        and not record.buy_orders
    ):
        return (
            "Order submission was not reached, so final broker evidence was not applicable."
        )
    if record is None or record.final_order_evidence_complete is None:
        return "Final broker evidence is unavailable for this run."
    if not record.final_order_evidence_complete:
        return "Final broker evidence could not be collected completely."
    return "Final broker evidence was collected."


def _buy_counts(record: RunRecord) -> tuple[int, int, int, int]:
    acknowledgements = [order.acknowledgement for order in record.buy_orders]
    accepted = acknowledgements.count(BuyAcknowledgement.ACCEPTED)
    rejected = acknowledgements.count(BuyAcknowledgement.REJECTED)
    unacknowledged = acknowledgements.count(BuyAcknowledgement.NOT_ACKNOWLEDGED)
    explicit_unplaced = acknowledgements.count(BuyAcknowledgement.NOT_PLACED)
    missing_results = max(0, len(record.planned_buys) - len(record.buy_orders))
    return accepted, rejected, unacknowledged, explicit_unplaced + missing_results


def _sell_impact(
    record: RunRecord, default_action: Optional[str]
) -> tuple[str, Optional[str]]:
    if not record.executed:
        return (
            "Sell submission began, but broker impact cannot be confirmed.",
            _INSPECT_BROKER_ACTION,
        )
    fully_filled = all(
        order.filled_quantity >= order.quantity
        and order.status.strip().upper() == "FILLED"
        for order in record.executed
    )
    if fully_filled:
        return (
            "Required sells completed and changed the account; buy submission did not begin.",
            default_action,
        )
    if any(order.filled_quantity > 0 for order in record.executed):
        return (
            "Sell orders partially filled and incomplete sells may still be active.",
            _INSPECT_BROKER_ACTION,
        )
    return "Sell orders were submitted and may still be active.", _INSPECT_BROKER_ACTION


def _buy_impact(
    record: RunRecord, default_action: Optional[str]
) -> tuple[str, Optional[str]]:
    accepted, rejected, unacknowledged, unplaced = _buy_counts(record)
    impact = (
        "Required sells completed. Buy submission status: "
        f"{accepted} accepted, {rejected} rejected, "
        f"{unacknowledged} unacknowledged, and {unplaced} unplaced."
    )
    return (
        impact,
        _INSPECT_BROKER_ACTION if accepted or unacknowledged else default_action,
    )


def _success_activity(record: RunRecord) -> SuccessActivity:
    if record.buy_orders:
        return "accepted_buys"
    if record.planned_buys:
        return "unavailable_buy_evidence"
    if record.executed:
        return "sell_only"
    return "no_orders"


def _impact_and_action(
    run: StoredRun, record: Optional[RunRecord], default_action: Optional[str]
) -> tuple[str, Optional[str]]:
    if run.run_mode == RunMode.PREVIEW:
        if run.status == RunStatus.INTERRUPTED:
            return "Preview placed and cancelled no orders.", None
        if run.failure_reason in {
            FailureReason.WORKER_CRASHED,
            FailureReason.INTERNAL_ERROR,
        }:
            return (
                "Preview placed and cancelled no orders.",
                "Review application logs before trying the preview again.",
            )
        return "Preview placed and cancelled no orders.", default_action
    if run.status == RunStatus.RUNNING:
        return "Broker activity may still be active; account impact is not yet final.", None
    if run.status == RunStatus.INTERRUPTED:
        return "Broker impact is unknown.", _INSPECT_BROKER_ACTION
    if run.outcome == RunOutcome.SUCCEEDED:
        if record is None:
            return "Broker impact is unknown.", _INSPECT_BROKER_ACTION
        activity = _success_activity(record)
        if activity == "accepted_buys":
            return (
                "The account reached buy acceptance; accepted buys may still be "
                "working and execution is not confirmed.",
                None,
            )
        if activity == "unavailable_buy_evidence":
            return "Broker impact is unknown.", _INSPECT_BROKER_ACTION
        if activity == "sell_only":
            return (
                "Required sells completed and changed the account; no buy orders were required.",
                None,
            )
        return (
            "No new broker orders were required; holdings and cash did not change.",
            None,
        )
    if record is None or record.execution_stage is None:
        return "Broker impact is unknown.", _INSPECT_BROKER_ACTION

    stage = record.execution_stage
    if record.final_order_evidence_complete is False and (
        stage not in _PRE_ORDER_STAGES or record.executed or record.buy_orders
    ):
        return "Broker impact is unknown.", _INSPECT_BROKER_ACTION
    if record.buy_orders:
        return _buy_impact(record, default_action)
    if record.executed and stage in _PRE_ORDER_STAGES:
        return _sell_impact(record, default_action)
    if stage in _PRE_ORDER_STAGES:
        if (
            run.failure_reason == FailureReason.CANCEL_NOT_CONFIRMED
            or stage == ExecutionStage.CANCELLING_OWN_ORDERS
        ):
            return (
                "No new orders were submitted, but earlier application orders may remain active.",
                _INSPECT_BROKER_ACTION,
            )
        if run.failure_reason == FailureReason.FOREIGN_ORDERS:
            return (
                "No new orders were submitted; other working orders prevented this run from trading.",
                FAILURE_REASON_PRESENTATION[FailureReason.FOREIGN_ORDERS].next_action,
            )
        if run.failure_reason in {
            FailureReason.WORKER_CRASHED,
            FailureReason.INTERNAL_ERROR,
        }:
            return (
                "This run submitted no new orders and did not change the account.",
                "Review application logs before trying the run again.",
            )
        return "This run submitted no new orders and did not change the account.", default_action
    if stage in _SELL_STAGES:
        return _sell_impact(record, default_action)
    if stage in _POST_SELL_STAGES:
        if record.executed:
            return (
                "Required sells completed and changed the account; buy submission did not begin.",
                default_action,
            )
        return "The sell leg completed; buy submission did not begin.", default_action
    if stage in _BUY_STAGES:
        return _buy_impact(record, default_action)
    return "Broker impact is unknown.", _INSPECT_BROKER_ACTION


def _json(value: object) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, list):
        value = [
            item.model_dump(mode="json") if isinstance(item, BaseModel) else item
            for item in value
        ]
    if isinstance(value, dict):
        value = {
            key: item.model_dump(mode="json") if isinstance(item, BaseModel) else item
            for key, item in value.items()
        }
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_item(label: str, value: object) -> InvestigationItemView:
    return InvestigationItemView(label=label, value=_json(value), is_json=True)


def _investigation(record: Optional[RunRecord]) -> tuple[InvestigationSectionView, ...]:
    if record is None:
        return ()
    sections: list[InvestigationSectionView] = []
    diagnostics: list[InvestigationItemView] = []
    if record.execution_stage is not None:
        diagnostics.append(
            InvestigationItemView(
                label="Execution stage", value=record.execution_stage.value.replace("_", " ")
            )
        )
    if record.final_order_evidence_complete is not None:
        diagnostics.append(
            InvestigationItemView(
                label="Final broker evidence",
                value="Complete" if record.final_order_evidence_complete else "Incomplete",
            )
        )
    if record.raw_allocations is not None:
        diagnostics.append(_json_item("Raw strategy allocations", record.raw_allocations))
    if diagnostics:
        sections.append(InvestigationSectionView(title="Run diagnostics", items=tuple(diagnostics)))

    if record.state0 is not None:
        sections.append(
            InvestigationSectionView(
                title="Recorded account state",
                items=(
                    InvestigationItemView(label="Initial cash", value=_number(record.state0.cash)),
                    InvestigationItemView(
                        label="Initial net liquidation", value=_number(record.state0.net_liquidation)
                    ),
                    _json_item("Initial positions", record.state0.positions),
                ),
            )
        )

    planning: list[InvestigationItemView] = []
    for label, value in (
        ("Raw weights", record.raw_weights),
        ("Scaled weights", record.scaled_weights),
        ("Targets", record.targets),
    ):
        if value is not None:
            planning.append(_json_item(label, value))
    for label, value in (
        ("Initial account value", record.V0),
        ("Reserve", record.reserve),
        ("Post-sell cash base", record.cash_base),
        ("Post-sell account value", record.V1),
        (
            "Estimated cash after all buys fill at their limit prices",
            record.estimated_cash_remaining,
        ),
    ):
        if value is not None:
            planning.append(InvestigationItemView(label=label, value=_number(value)))
    if record.trimmed:
        planning.append(_json_item("Trimmed symbols", record.trimmed))
    if planning:
        sections.append(
            InvestigationSectionView(title="Targets and planning", items=tuple(planning))
        )
    if record.prices:
        sections.append(
            InvestigationSectionView(
                title="Price evidence",
                items=(_json_item("Recorded prices", record.prices),),
            )
        )
    return tuple(sections)


def build_run_detail_view(run: StoredRun) -> RunDetailView:
    """Convert one stored run into the complete immutable dashboard view."""

    copy = _copy_for(run)
    record = _record(run)
    impact, next_action = _impact_and_action(run, record, copy.next_action)
    summary = copy.summary
    if run.outcome == RunOutcome.SUCCEEDED and record is not None:
        activity = _success_activity(record)
        if activity == "accepted_buys":
            summary = copy.summary
        elif activity == "unavailable_buy_evidence":
            summary = "The rebalance completed, but submitted-buy evidence is unavailable."
        elif activity == "sell_only":
            summary = "Required sells filled; no buy orders were required."
        else:
            summary = "The rebalance completed without requiring broker orders."
    started_at = run.started_at or (record.started_at if record is not None else None)
    finished_at = run.finished_at or (record.finished_at if record is not None else None)

    if record is None or run.run_mode == RunMode.PREVIEW:
        sells: tuple[SellActivityView, ...] = ()
        buys: tuple[BuyActivityView, ...] = ()
    else:
        sells = _sell_views(record)
        buys = _buy_views(record)
    broker_activity = BrokerActivityView(
        evidence_message=_evidence_message(run, record),
        sells=sells,
        buys=buys,
    )

    source_labels = {
        "signal": "Signal",
        "dashboard": "Dashboard",
        "initial": "Initial setup",
        "scheduled": "Scheduled",
        "retry": "Next-open retry",
    }
    outcome_label = (
        run.outcome.value.replace("_", " ").title()
        if run.outcome is not None
        else RUN_STATUS_PRESENTATION[run.status].verdict
    )
    facts = (
        RunFactView(label="Strategy", value=format_strategy_name(run.strategy_name)),
        RunFactView(label="Trading mode", value=run.trading_mode.upper()),
        RunFactView(
            label="Run type", value="Preview" if run.run_mode == RunMode.PREVIEW else "Live rebalance"
        ),
        RunFactView(label="Source", value=source_labels[run.source.value]),
        RunFactView(label="Outcome", value=outcome_label),
    )
    record_notes = record.notes if record is not None else []
    retry_information = next(
        (note.text for note in record_notes if note.text in _RETRY_NOTES), None
    )
    notes = tuple(
        RunNoteView(
            level=note.level,
            label="Warning" if note.level == "warning" else "Information",
            text=note.text,
        )
        for note in record_notes
        if note.text not in _RETRY_NOTES
    )
    planned_sells = record.planned_sells if record is not None else []
    planned_buys = record.planned_buys if record is not None else []
    return RunDetailView(
        run_id=run.run_id,
        account_id=run.account_id,
        strategy_name=format_strategy_name(run.strategy_name),
        verdict=copy.verdict,
        verdict_tone=copy.tone,
        summary=summary,
        in_progress=run.status == RunStatus.RUNNING,
        account_impact=impact,
        next_action=next_action,
        safe_error_detail=(
            run.error_message
            or (record.error_message if record is not None else None)
        ),
        facts=facts,
        timing=RunTimingView(
            requested_at=run.requested_at,
            requested=format_dashboard_time(run.requested_at),
            started_at=started_at,
            started=format_dashboard_time(started_at) if started_at else None,
            finished_at=finished_at,
            finished=format_dashboard_time(finished_at) if finished_at else None,
            duration=_duration(started_at, finished_at),
        ),
        broker_activity=broker_activity,
        planned_sells=_planned_views(planned_sells),
        planned_buys=_planned_views(planned_buys),
        allocations=_allocations(run, record),
        retry_information=retry_information,
        notes=notes,
        investigation=_investigation(record),
    )
