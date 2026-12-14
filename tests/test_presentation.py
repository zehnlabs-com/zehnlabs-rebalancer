"""User-facing timestamp presentation tests."""

from datetime import datetime, timezone

import pytest

from app.presentation import (
    format_action_source,
    format_action_status,
    format_dashboard_time,
    format_eastern_time,
    format_strategy_name,
)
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
    RecordedAccountState,
    RecordedAllocation,
    RecordedPosition,
    RunMode,
    RunOutcome,
    RunRecord,
    RunSource,
)
from app.run_detail_presentation import (
    FAILURE_REASON_PRESENTATION,
    RUN_OUTCOME_PRESENTATION,
    RUN_STATUS_PRESENTATION,
    build_run_detail_view,
)
from app.state.models import RunStatus, StoredRun, WorkSource, WorkStatus


def test_eastern_time_distinguishes_winter_and_summer() -> None:
    assert format_eastern_time("2026-11-27T14:35:00.000000Z") == (
        "2026-11-27 09:35 EST (America/New_York)"
    )
    assert format_eastern_time(datetime(2026, 7, 1, 13, 35, tzinfo=timezone.utc)) == (
        "2026-07-01 09:35 EDT (America/New_York)"
    )
    assert format_dashboard_time("2026-11-27T14:35:00.000000Z") == (
        "2026-11-27 09:35"
    )


def test_strategy_slug_fallback_is_readable() -> None:
    assert format_strategy_name("strategy-one") == "Strategy One"
    assert format_strategy_name("etf-income") == "ETF Income"


def test_action_labels_hide_internal_queue_terminology() -> None:
    assert format_action_source(WorkSource.DASHBOARD) == "Requested by you"
    assert format_action_source(WorkSource.RETRY) == "Automatic retry"
    assert format_action_status(WorkStatus.PENDING, WorkSource.DASHBOARD) == "Queued"
    assert format_action_status(WorkStatus.PENDING, WorkSource.SCHEDULED) == "Scheduled"
    assert format_action_status(WorkStatus.RUNNING, WorkSource.DASHBOARD) == "In progress"


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 11, 27, 9, 35), "2026-11-27T14:35:00", "not-a-time"],
)
def test_eastern_time_rejects_naive_or_invalid_values(value: datetime | str) -> None:
    with pytest.raises(ValueError):
        format_eastern_time(value)


def _stored_run(
    *,
    status: RunStatus = RunStatus.TERMINAL,
    mode: RunMode = RunMode.LIVE,
    outcome: RunOutcome | None = RunOutcome.FAILED,
    reason: FailureReason | None = FailureReason.INTERNAL_ERROR,
    stage: ExecutionStage | None = None,
    evidence_complete: bool | None = None,
    executed: list[ExecutedOrder] | None = None,
    buy_orders: list[BuyOrderResult] | None = None,
    planned_sells: list[PlannedOrderOut] | None = None,
    planned_buys: list[PlannedOrderOut] | None = None,
    notes: list[NoteOut] | None = None,
    raw_weights: dict[str, float] | None = None,
    targets: dict[str, float] | None = None,
    estimated_cash_remaining: float | None = None,
    prices: dict[str, PriceEvidence] | None = None,
    replacement_set: str | None = None,
) -> StoredRun:
    requested_at = "2026-11-27T14:35:00.000000Z"
    if status != RunStatus.TERMINAL:
        return StoredRun(
            run_id=f"{status.value}-run",
            batch_id="presentation-batch",
            account_id="U300001",
            strategy_name="strategy-one",
            trading_mode="paper",
            run_mode=mode,
            source=RunSource.DASHBOARD,
            status=status,
            requested_at=requested_at,
        )

    sell_results = list(executed or [])
    buys = list(buy_orders or [])
    sell_plan = list(planned_sells or [])
    buy_plan = list(planned_buys or [])
    run_notes = list(notes or [])
    record = RunRecord(
        run_id="presentation-run",
        account_id="U300001",
        strategy_name="strategy-one",
        mode=mode,
        source=RunSource.DASHBOARD,
        started_at="2026-11-27T14:35:05.000000Z",
        finished_at="2026-11-27T14:36:10.000000Z",
        outcome=outcome,
        failure_reason=reason,
        error_message="Stored <safe> detail",
        execution_stage=stage,
        final_order_evidence_complete=evidence_complete,
        planned_sells=sell_plan,
        planned_buys=buy_plan,
        executed=sell_results,
        buy_orders=buys,
        notes=run_notes,
        raw_weights=raw_weights,
        targets=targets,
        replacement_set=replacement_set,
        estimated_cash_remaining=estimated_cash_remaining,
        prices=prices or {},
    )
    result = AccountRunResult(
        run_id=record.run_id,
        account_id=record.account_id,
        strategy_name=record.strategy_name,
        mode=mode,
        source=record.source,
        outcome=outcome or RunOutcome.FAILED,
        failure_reason=reason,
        error_message=record.error_message,
        executed=sell_results,
        buy_orders=buys,
        planned_sells=sell_plan,
        planned_buys=buy_plan,
        notes=run_notes,
        record=record,
    )
    return StoredRun(
        run_id=record.run_id,
        batch_id="presentation-batch",
        account_id=record.account_id,
        strategy_name=record.strategy_name,
        trading_mode="paper",
        run_mode=mode,
        source=record.source,
        status=status,
        outcome=outcome,
        failure_reason=reason,
        error_message=record.error_message,
        requested_at=requested_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        result=result,
    )


def test_filled_orders_hide_the_redundant_status_line() -> None:
    filled_sell = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=5,
        filled_quantity=5,
        remaining_quantity=0,
        average_fill_price=10.0,
        status="FILLED",
        broker_status="Filled",
    )
    working_sell = ExecutedOrder(
        symbol="BBB",
        side="SELL",
        quantity=5,
        filled_quantity=2,
        remaining_quantity=3,
        average_fill_price=9.5,
        status="WORKING",
        broker_status="Submitted",
    )
    filled_buy = BuyOrderResult(
        symbol="CCC",
        requested_quantity=2,
        limit_price=11.0,
        acknowledgement=BuyAcknowledgement.ACCEPTED,
        broker_status="Filled",
    )
    submitted_buy = BuyOrderResult(
        symbol="DDD",
        requested_quantity=2,
        limit_price=11.0,
        acknowledgement=BuyAcknowledgement.ACCEPTED,
        broker_status="Submitted",
    )
    view = build_run_detail_view(
        _stored_run(
            outcome=RunOutcome.SUCCEEDED,
            reason=None,
            stage=ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
            evidence_complete=True,
            executed=[filled_sell, working_sell],
            buy_orders=[filled_buy, submitted_buy],
        )
    )
    sells = {order.symbol: order for order in view.broker_activity.sells}
    buys = {order.symbol: order for order in view.broker_activity.buys}

    assert not any("Application status" in line for line in sells["AAA"].evidence_lines)
    assert (
        "Application status WORKING · Broker status Submitted"
        in sells["BBB"].evidence_lines
    )
    assert not any("Broker status" in line for line in buys["CCC"].evidence_lines)
    assert "Broker status Submitted" in buys["DDD"].evidence_lines


def test_allocations_view_formats_weights_cash_and_missing_data() -> None:
    view = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            outcome=RunOutcome.PREVIEWED,
            reason=None,
            stage=ExecutionStage.PLANNING_BUYS,
            raw_weights={"BBB": 0.6, "AAA": 0.4},
            targets={"AAA": 0.5, "BBB": 0.5},
            estimated_cash_remaining=1234.5,
        )
    )

    assert [item.symbol for item in view.allocations.strategy] == ["AAA", "BBB"]
    assert [item.weight for item in view.allocations.strategy] == ["40.00%", "60.00%"]
    assert [item.weight for item in view.allocations.optimized] == ["50.00%", "50.00%"]
    assert view.allocations.estimated_cash_remaining == "$1,234.50"

    empty = build_run_detail_view(
        _stored_run(
            reason=FailureReason.ALLOCATIONS_UNAVAILABLE,
            stage=ExecutionStage.FETCHING_ALLOCATIONS,
            evidence_complete=True,
        )
    )
    assert empty.allocations.strategy is None
    assert empty.allocations.optimized is None
    assert empty.allocations.estimated_cash_remaining is None


def test_allocations_keep_strategy_order_and_name_replaced_symbols() -> None:
    view = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            outcome=RunOutcome.PREVIEWED,
            reason=None,
            stage=ExecutionStage.PLANNING_BUYS,
            raw_weights={"AAPL": 0.6, "DBC": 0.2, "UVXY": 0.2},
            targets={"AAPL": 0.55, "PDBC": 0.19, "VXX": 0.26},
            replacement_set="ira",
        )
    )
    assert [item.symbol for item in view.allocations.optimized] == [
        "AAPL", "PDBC", "VXX"
    ]
    assert view.allocations.optimized[1].replaced_from == ("DBC",)


def test_replacement_scale_only_names_symbols_the_strategy_holds() -> None:
    view = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            outcome=RunOutcome.PREVIEWED,
            reason=None,
            stage=ExecutionStage.PLANNING_BUYS,
            raw_weights={"VIXY": 0.5, "UVXY": 0.5},
            targets={"VXX": 1.0},
            replacement_set="ira",
        )
    )
    assert [item.symbol for item in view.allocations.optimized] == ["VXX"]
    assert view.allocations.optimized[0].replaced_from == ("UVXY", "VIXY")


def test_allocations_distinguish_recorded_empty_from_not_recorded() -> None:
    empty = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            outcome=RunOutcome.PREVIEWED,
            reason=None,
            raw_weights={},
            targets={},
            estimated_cash_remaining=50000.0,
        )
    )
    assert empty.allocations.strategy == ()
    assert empty.allocations.optimized == ()
    assert empty.allocations.estimated_cash_remaining == "$50,000.00"

    missing = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            outcome=RunOutcome.PREVIEWED,
            reason=None,
        )
    )
    assert missing.allocations.strategy is None
    assert missing.allocations.optimized is None


def test_investigation_marks_json_values_for_code_rendering() -> None:
    view = build_run_detail_view(
        _stored_run(
            stage=ExecutionStage.PLANNING_BUYS,
            evidence_complete=True,
            targets={"AAA": 0.5},
            prices={"AAA": PriceEvidence(used_mark=10.0)},
        )
    )
    items = {
        item.label: item for section in view.investigation for item in section.items
    }

    assert items["Targets"].is_json
    assert items["Recorded prices"].is_json
    assert not items["Execution stage"].is_json
    assert not items["Final broker evidence"].is_json


def test_run_detail_mappings_are_exhaustive() -> None:
    assert set(FAILURE_REASON_PRESENTATION) == set(FailureReason)
    assert set(RUN_OUTCOME_PRESENTATION) == set(RunOutcome)
    assert set(RUN_STATUS_PRESENTATION) == set(RunStatus)


@pytest.mark.parametrize("reason", list(FailureReason))
def test_every_failure_reason_has_complete_presented_copy(reason: FailureReason) -> None:
    view = build_run_detail_view(
        _stored_run(
            reason=reason,
            stage=ExecutionStage.PRE_EXECUTION,
            evidence_complete=True,
        )
    )

    assert view.verdict == FAILURE_REASON_PRESENTATION[reason].verdict
    assert view.summary == FAILURE_REASON_PRESENTATION[reason].summary
    assert view.verdict
    assert view.summary


@pytest.mark.parametrize("outcome", list(RunOutcome))
def test_every_outcome_uses_explicit_presented_copy(outcome: RunOutcome) -> None:
    buy_orders = None
    if outcome == RunOutcome.SUCCEEDED:
        buy_orders = [
            BuyOrderResult(
                symbol="AAA",
                requested_quantity=1,
                limit_price=10,
                acknowledgement=BuyAcknowledgement.ACCEPTED,
                broker_status="Submitted",
            )
        ]
    view = build_run_detail_view(
        _stored_run(
            outcome=outcome,
            reason=None,
            stage=ExecutionStage.PRE_EXECUTION,
            evidence_complete=True,
            buy_orders=buy_orders,
        )
    )

    assert view.verdict == RUN_OUTCOME_PRESENTATION[outcome].verdict
    assert view.summary == RUN_OUTCOME_PRESENTATION[outcome].summary


def test_preview_never_implies_broker_activity() -> None:
    view = build_run_detail_view(
        _stored_run(
            mode=RunMode.PREVIEW,
            stage=ExecutionStage.PLANNING_BUYS,
            planned_sells=[PlannedOrderOut(symbol="AAA", side="SELL", quantity=2)],
            planned_buys=[
                PlannedOrderOut(
                    symbol="BBB", side="BUY", quantity=3, limit_price=12.34
                )
            ],
        )
    )

    assert view.account_impact == "Preview placed and cancelled no orders."
    assert view.broker_activity.evidence_message == "Broker evidence is not applicable to Preview."
    assert not view.broker_activity.sells
    assert not view.broker_activity.buys
    assert len(view.planned_sells) == 1
    assert len(view.planned_buys) == 1


def test_interrupted_preview_never_requests_broker_inspection() -> None:
    view = build_run_detail_view(
        _stored_run(status=RunStatus.INTERRUPTED, mode=RunMode.PREVIEW)
    )

    assert view.account_impact == "Preview placed and cancelled no orders."
    assert view.next_action is None


@pytest.mark.parametrize(
    ("status", "summary", "impact", "has_action"),
    [
        (
            RunStatus.RUNNING,
            "Execution is in progress.",
            "Broker activity may still be active; account impact is not yet final.",
            False,
        ),
        (
            RunStatus.INTERRUPTED,
            "The process stopped before a durable result was recorded.",
            "Broker impact is unknown.",
            True,
        ),
    ],
)
def test_nonterminal_live_runs_do_not_invent_impact(
    status: RunStatus,
    summary: str,
    impact: str,
    has_action: bool,
) -> None:
    view = build_run_detail_view(_stored_run(status=status))

    assert view.summary == summary
    assert view.account_impact == impact
    assert (view.next_action is not None) is has_action


def test_pretrade_failure_reports_no_new_orders_and_retains_raw_allocations() -> None:
    run = _stored_run(
        reason=FailureReason.TARGETS_INVALID,
        stage=ExecutionStage.VALIDATING_TARGETS,
        evidence_complete=True,
    )
    assert run.result is not None
    run.result.record.raw_allocations = [
        RecordedAllocation(symbol="AAA", weight=0.6),
        RecordedAllocation(symbol={"invalid": "shape"}, weight=True),
    ]

    view = build_run_detail_view(run)

    assert view.verdict == "Strategy allocations invalid"
    assert view.account_impact == (
        "This run submitted no new orders and did not change the account."
    )
    assert view.broker_activity.evidence_message == (
        "Order submission was not reached, so final broker evidence was not applicable."
    )
    assert any(
        item.label == "Raw strategy allocations" and "invalid" in item.value
        for section in view.investigation
        for item in section.items
    )


@pytest.mark.parametrize(
    ("reason", "stage", "impact_fragment", "action_fragment"),
    [
        (
            FailureReason.CANCEL_NOT_CONFIRMED,
            ExecutionStage.CANCELLING_OWN_ORDERS,
            "earlier application orders may remain active",
            "Inspect broker open orders and positions",
        ),
        (
            FailureReason.FOREIGN_ORDERS,
            ExecutionStage.CHECKING_WORKING_ORDERS,
            "other working orders prevented this run from trading",
            "Resolve the other working orders",
        ),
    ],
)
def test_pretrade_order_checks_have_specific_impact_and_action(
    reason: FailureReason,
    stage: ExecutionStage,
    impact_fragment: str,
    action_fragment: str,
) -> None:
    view = build_run_detail_view(
        _stored_run(
            reason=reason,
            stage=stage,
            evidence_complete=True,
        )
    )

    assert impact_fragment in view.account_impact
    assert action_fragment in (view.next_action or "")


def test_partial_sell_failure_reports_diagnostics_and_possible_active_order() -> None:
    partial = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=10,
        filled_quantity=4,
        remaining_quantity=6,
        average_fill_price=9.75,
        status="WORKING",
        broker_status="Submitted",
        broker_error_code=399,
        broker_error_message="Order held",
        hold_reason="locate pending",
        market_cap_price=9.8,
    )
    view = build_run_detail_view(
        _stored_run(
            reason=FailureReason.ORDERS_TIMED_OUT,
            stage=ExecutionStage.WAITING_FOR_SELLS,
            evidence_complete=True,
            executed=[partial],
        )
    )

    assert "partially filled" in view.account_impact
    assert "may still be active" in view.account_impact
    assert "Inspect broker open orders and positions" in (view.next_action or "")
    assert len(view.broker_activity.sells) == 1
    sell = view.broker_activity.sells[0]
    assert sell.requested_quantity == "10"
    assert sell.filled_quantity == "4"
    assert sell.remaining_quantity == "6"
    assert sell.application_status == "WORKING"
    assert sell.broker_status == "Submitted"
    assert sell.broker_error == "399: Order held"
    assert sell.hold_reason == "locate pending"
    assert sell.market_cap_price == "9.8"


def test_missing_average_fill_price_is_displayed_as_unknown() -> None:
    filled = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=2,
        filled_quantity=2,
        remaining_quantity=0,
        average_fill_price=None,
        status="FILLED",
        broker_status="Filled",
    )

    view = build_run_detail_view(
        _stored_run(
            stage=ExecutionStage.REFRESHING_POST_SELL_ACCOUNT_STATE,
            evidence_complete=True,
            executed=[filled],
        )
    )

    assert view.broker_activity.sells[0].average_fill_price == "Unknown"


def test_post_sell_failure_says_account_changed_and_buys_did_not_begin() -> None:
    filled = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=2,
        filled_quantity=2,
        remaining_quantity=0,
        status="FILLED",
        broker_status="Filled",
    )
    view = build_run_detail_view(
        _stored_run(
            reason=FailureReason.PRICING_FAILED,
            stage=ExecutionStage.READING_BUY_PRICES,
            evidence_complete=True,
            executed=[filled],
        )
    )

    assert view.account_impact == (
        "Required sells completed and changed the account; buy submission did not begin."
    )


def test_order_evidence_outranks_reused_checking_market_stage() -> None:
    filled = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=2,
        filled_quantity=2,
        remaining_quantity=0,
        status="FILLED",
        broker_status="Filled",
    )
    post_sell = build_run_detail_view(
        _stored_run(
            reason=FailureReason.MARKET_CLOSED_DURING_RUN,
            stage=ExecutionStage.CHECKING_MARKET,
            evidence_complete=True,
            executed=[filled],
        )
    )
    buy_started = build_run_detail_view(
        _stored_run(
            reason=FailureReason.ORDERS_FAILED,
            stage=ExecutionStage.CHECKING_MARKET,
            evidence_complete=True,
            executed=[filled],
            buy_orders=[
                BuyOrderResult(
                    symbol="BBB",
                    requested_quantity=3,
                    limit_price=12.34,
                    acknowledgement=BuyAcknowledgement.ACCEPTED,
                    broker_status="Submitted",
                )
            ],
        )
    )

    assert post_sell.account_impact == (
        "Required sells completed and changed the account; buy submission did not begin."
    )
    assert "1 accepted" in buy_started.account_impact
    assert "may still be active" not in post_sell.account_impact
    assert post_sell.broker_activity.evidence_message == (
        "Final broker evidence was collected."
    )
    assert buy_started.broker_activity.evidence_message == (
        "Final broker evidence was collected."
    )


def test_buy_stage_distinguishes_acknowledgements_and_unplaced_plan() -> None:
    planned = [
        PlannedOrderOut(symbol="BBB", side="BUY", quantity=3, limit_price=12.34),
        PlannedOrderOut(symbol="CCC", side="BUY", quantity=4, limit_price=25.5),
        PlannedOrderOut(symbol="DDD", side="BUY", quantity=5, limit_price=8.0),
        PlannedOrderOut(symbol="EEE", side="BUY", quantity=6, limit_price=4.0),
        PlannedOrderOut(symbol="FFF", side="BUY", quantity=7, limit_price=3.0),
    ]
    buys = [
        BuyOrderResult(
            symbol="BBB",
            requested_quantity=3,
            limit_price=12.34,
            acknowledgement=BuyAcknowledgement.ACCEPTED,
            broker_status="Submitted",
        ),
        BuyOrderResult(
            symbol="CCC",
            requested_quantity=4,
            limit_price=25.5,
            acknowledgement=BuyAcknowledgement.REJECTED,
            broker_status="Inactive",
        ),
        BuyOrderResult(
            symbol="DDD",
            requested_quantity=5,
            limit_price=8.0,
            acknowledgement=BuyAcknowledgement.NOT_ACKNOWLEDGED,
        ),
        BuyOrderResult(
            symbol="EEE",
            requested_quantity=6,
            limit_price=4.0,
            acknowledgement=BuyAcknowledgement.NOT_PLACED,
        ),
    ]
    view = build_run_detail_view(
        _stored_run(
            reason=FailureReason.ORDERS_FAILED,
            stage=ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
            evidence_complete=True,
            planned_buys=planned,
            buy_orders=buys,
        )
    )

    assert "1 accepted" in view.account_impact
    assert "1 rejected" in view.account_impact
    assert "1 unacknowledged" in view.account_impact
    assert "2 unplaced" in view.account_impact
    assert len(view.planned_buys) == 5
    assert len(view.broker_activity.buys) == 4


def test_incomplete_or_unknown_evidence_never_becomes_no_change() -> None:
    incomplete = build_run_detail_view(
        _stored_run(
            stage=ExecutionStage.WAITING_FOR_SELLS,
            evidence_complete=False,
        )
    )
    crashed = build_run_detail_view(
        _stored_run(
            reason=FailureReason.WORKER_CRASHED,
            stage=None,
            evidence_complete=None,
        )
    )

    assert incomplete.broker_activity.evidence_message == (
        "Final broker evidence could not be collected completely."
    )
    assert incomplete.account_impact == "Broker impact is unknown."
    assert crashed.account_impact == "Broker impact is unknown."
    assert "Inspect broker" in (crashed.next_action or "")


def test_known_preexecution_internal_failure_does_not_request_broker_inspection() -> None:
    view = build_run_detail_view(
        _stored_run(
            reason=FailureReason.INTERNAL_ERROR,
            stage=ExecutionStage.PRE_EXECUTION,
            evidence_complete=None,
        )
    )

    assert view.account_impact == (
        "This run submitted no new orders and did not change the account."
    )
    assert view.next_action == "Review application logs before trying the run again."


def test_live_success_is_concise_and_does_not_claim_buys_filled() -> None:
    accepted = BuyOrderResult(
        symbol="BBB",
        requested_quantity=3,
        limit_price=12.34,
        acknowledgement=BuyAcknowledgement.ACCEPTED,
        broker_status="Submitted",
    )
    view = build_run_detail_view(
        _stored_run(
            outcome=RunOutcome.SUCCEEDED,
            reason=None,
            stage=ExecutionStage.WAITING_FOR_BUY_ACKNOWLEDGEMENTS,
            evidence_complete=True,
            buy_orders=[accepted],
        )
    )

    assert view.summary == (
        "Required sell orders filled and broker accepted all required buy orders."
    )
    assert "may still be working" in view.account_impact
    assert "filled" not in view.account_impact.lower()
    assert view.next_action is None


def test_sell_only_success_does_not_claim_buys_were_submitted() -> None:
    filled = ExecutedOrder(
        symbol="AAA",
        side="SELL",
        quantity=2,
        filled_quantity=2,
        remaining_quantity=0,
        status="FILLED",
        broker_status="Filled",
    )
    view = build_run_detail_view(
        _stored_run(
            outcome=RunOutcome.SUCCEEDED,
            reason=None,
            stage=ExecutionStage.PLANNING_BUYS,
            evidence_complete=True,
            executed=[filled],
        )
    )

    assert view.summary == "Required sells filled; no buy orders were required."
    assert view.account_impact == (
        "Required sells completed and changed the account; no buy orders were required."
    )
    assert "working" not in view.account_impact.lower()
    assert view.next_action is None


def test_no_order_success_does_not_claim_sells_or_buys() -> None:
    view = build_run_detail_view(
        _stored_run(
            outcome=RunOutcome.SUCCEEDED,
            reason=None,
            stage=ExecutionStage.PLANNING_BUYS,
            evidence_complete=None,
        )
    )

    assert view.summary == "The rebalance completed without requiring broker orders."
    assert view.account_impact == (
        "No new broker orders were required; holdings and cash did not change."
    )
    assert view.broker_activity.evidence_message == (
        "No final broker-order evidence was required because this run submitted no new orders."
    )
    assert view.next_action is None


def test_timing_notes_retry_and_investigation_are_typed_for_rendering() -> None:
    run = _stored_run(
        stage=ExecutionStage.PLANNING_BUYS,
        evidence_complete=True,
        notes=[
            NoteOut(level="warning", text="Important calculation warning."),
            NoteOut(level="info", text="An automatic retry was scheduled."),
        ],
    )
    assert run.result is not None
    run.result.record.state0 = RecordedAccountState(
        cash=100,
        net_liquidation=1000,
        positions=[RecordedPosition(symbol="AAA", quantity=2)],
    )
    run.result.record.targets = {"AAA": 1.0}
    run.result.record.reserve = 2.5
    run.result.record.prices = {
        "AAA": PriceEvidence(used_mark=10.0, mark_source="mid")
    }

    view = build_run_detail_view(run)

    assert view.timing.requested == "2026-11-27 09:35"
    assert view.timing.requested_at == "2026-11-27T14:35:00.000000Z"
    assert view.timing.started == "2026-11-27 09:35"
    assert view.timing.started_at == "2026-11-27T14:35:05.000000Z"
    assert view.timing.finished == "2026-11-27 09:36"
    assert view.timing.finished_at == "2026-11-27T14:36:10.000000Z"
    assert view.timing.duration == "1m 5s"
    assert view.retry_information == "An automatic retry was scheduled."
    assert [(note.level, note.label) for note in view.notes] == [
        ("warning", "Warning")
    ]
    assert {section.title for section in view.investigation} >= {
        "Recorded account state",
        "Targets and planning",
        "Price evidence",
    }


@pytest.mark.parametrize(
    ("stage", "evidence_complete"),
    [
        (ExecutionStage.PRE_EXECUTION, None),
        (ExecutionStage.CHECKING_MARKET, None),
        (ExecutionStage.FETCHING_ALLOCATIONS, True),
    ],
)
def test_parent_result_explains_that_order_evidence_did_not_apply(
    stage: ExecutionStage,
    evidence_complete: bool | None,
) -> None:
    view = build_run_detail_view(
        _stored_run(stage=stage, evidence_complete=evidence_complete)
    )

    assert view.account_impact == (
        "This run submitted no new orders and did not change the account."
    )
    assert view.broker_activity.evidence_message == (
        "Order submission was not reached, so final broker evidence was not applicable."
    )


def test_failure_without_diagnostic_fields_reports_unavailable_evidence() -> None:
    view = build_run_detail_view(
        _stored_run(stage=None, evidence_complete=None)
    )

    assert view.account_impact == "Broker impact is unknown."
    assert view.broker_activity.evidence_message == (
        "Final broker evidence is unavailable for this run."
    )
