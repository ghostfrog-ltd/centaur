"""Heartbeat step implementation owned by `30_execution_paper`."""

from __future__ import annotations

from app.framework.reporting.paper_candidate_decision_report import (
    PaperCandidateDecisionReport,
)
from app.heartbeat.support import (
    Any,
    ExecutionRouter,
    PipelineResult,
    TickContext,
    _paper_execution_status,
)

_BLOCK_REASON_MAP = {
    "no_signal": "no_signal",
    "paper_trading_not_allowed": "paper_trading_not_allowed",
    "market_closed": "market_closed",
    "alpaca_market_closed": "market_closed",
    "trading212_market_closed": "market_closed",
    "equity_entry_cutoff_no_overnight_carry": "market_closed",
    "strategy.skipped_no_fresh_market_data": "stale_market_data",
    "skipped_no_fresh_market_data": "stale_market_data",
    "cooldown_duplicate": "proposal_deduped",
    "promotion_cooldown_active": "proposal_deduped",
    "position_already_open": "duplicate_open_position",
    "order_already_open": "duplicate_open_position",
    "max_open_positions_reached": "max_slots_reached",
    "promotion_max_open_trades_reached": "max_slots_reached",
    "insufficient_buying_power": "insufficient_cash",
    "insufficient_cash": "insufficient_cash",
    "qty_too_small": "invalid_order_size",
    "invalid_entry_price": "invalid_order_size",
    "invalid_order_size": "invalid_order_size",
    "spread_too_high": "spread_too_high",
    "symbol_not_tradable": "symbol_not_tradable",
    "instrument_not_tradable": "symbol_not_tradable",
    "invalid_stop_loss": "exit_contract_missing",
    "invalid_target_price": "exit_contract_missing",
    "paper_execution_contract_unresolved": "exit_contract_missing",
    "broker_order_error": "broker_order_error",
    "broker_order_build_failed": "broker_order_error",
}


def run_implementation(context: TickContext) -> PipelineResult:
    """Submit only CFO-approved paper entries and persist broker responses.

    Execution does not re-rank or resize proposals. It sends the exact approved
    order request through the selected broker adapter, captures any broker error,
    and writes submitted orders with their planned exits for later management.
    """
    approvals = list(context.state["risk_cfo"].get("approved_order_requests", []))
    paper_decision = PaperCandidateDecisionReport(
        config=context.config,
        usage_ledger=context.usage_ledger,
    ).build_report()
    if (
        str(paper_decision.get("paper_trading_allowed", "no") or "no").lower() != "yes"
    ):
        result = {
            "broker": "blocked",
            "orders_submitted": 0,
            "orders_saved": 0,
            "execution_status": "blocked",
            "reason": "paper_trading_not_allowed",
            "paper_candidate_status": str(paper_decision.get("paper_candidate_status", "") or ""),
            "paper_block_reason": str(paper_decision.get("paper_block_reason", "") or ""),
            "failed_audit_reason": str(paper_decision.get("failed_audit_reason", "") or ""),
            "current_known_best_candidate": str(paper_decision.get("current_known_best_candidate", "") or ""),
            "current_paper_candidate": paper_decision.get("current_paper_candidate"),
        }
        context.state["execution"] = result
        _record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[],
            submission_errors=[],
            execution_result=result,
        )
        return result
    if not approvals:
        default_brokers = sorted(
            {
                context.config.paper_execution_equity_broker_id,
                context.config.paper_execution_crypto_broker_id,
            }
        )
        result = {
            "broker": default_brokers[0] if len(default_brokers) == 1 else "multiple",
            "orders_submitted": 0,
            "orders_saved": 0,
            "execution_status": "idle",
        }
        if len(default_brokers) > 1:
            result["brokers"] = default_brokers
        context.state["execution"] = result
        _record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[],
            submission_errors=[],
            execution_result=result,
        )
        return result

    submitted_orders: list[dict[str, Any]] = []
    submission_errors: list[dict[str, Any]] = []
    router = ExecutionRouter()
    for approval in approvals:
        routed = router.route_entry_approval(
            context=context,
            approval=approval,
            lane="paper",
        )
        if routed.submitted and routed.order is not None:
            submitted_orders.append(
                {
                    **routed.order,
                    "broker_id": approval["broker_id"],
                    "proposal_id": approval["proposal_id"],
                    "strategy_id": approval["strategy_id"],
                    "strategy_family": approval["strategy_family"],
                    "profile_id": approval["profile_id"],
                    "source": approval["source"],
                    "asset_class": approval["asset_class"],
                    "planned_take_profit_price": approval.get("target_price"),
                    "planned_stop_loss_price": approval.get("stop_loss_price"),
                    "planned_holding_window_code": approval.get("holding_window_code"),
                    "planned_holding_window_minutes": approval.get(
                        "holding_window_minutes"
                    ),
                    "planned_managed_exit_policy": approval.get(
                        "managed_exit_policy"
                    ),
                    "planned_profit_exit_window_minutes": approval.get(
                        "profit_exit_window_minutes"
                    ),
                    "planned_max_hold_window_minutes": approval.get(
                        "max_hold_window_minutes"
                    ),
                    "planned_profit_capture_pct": approval.get(
                        "profit_capture_pct",
                        context.config.paper_execution_profit_capture_pct,
                    ),
                    "planned_execution_contract_policy": approval.get(
                        "execution_contract_policy",
                        "",
                    ),
                    "replay_stop_loss_pct": approval.get("replay_stop_loss_pct"),
                    "replay_target_pct": approval.get("replay_target_pct"),
                    "replay_target_multiple": approval.get("replay_target_multiple"),
                    "replay_holding_window_minutes": approval.get(
                        "replay_holding_window_minutes"
                    ),
                    "paper_stop_loss_pct": approval.get("paper_stop_loss_pct"),
                    "paper_target_pct": approval.get("paper_target_pct"),
                    "paper_target_multiple": approval.get("paper_target_multiple"),
                    "paper_holding_window_minutes": approval.get(
                        "paper_holding_window_minutes"
                    ),
                    "planned_break_even_trigger_price": approval.get(
                        "break_even_trigger_price"
                    ),
                    "planned_break_even_trigger_price_gbp": approval.get(
                        "break_even_trigger_price_gbp"
                    ),
                    "planned_trailing_stop_mode": approval.get("trailing_stop_mode"),
                    "variant_id": str(approval.get("variant_id", "") or ""),
                    "execution_mode": str(
                        approval.get("execution_mode", "paper")
                    ),
                    "mode": str(approval.get("mode", "paper")),
                    "timeframe": str(approval.get("timeframe", "") or ""),
                }
            )
        elif routed.error:
            submission_errors.append(
                {
                    "symbol": approval["symbol"],
                    "broker_id": approval["broker_id"],
                    "strategy_id": approval["strategy_id"],
                    "error": routed.error,
                }
            )

    orders_saved = context.usage_ledger.record_paper_trade_orders(
        tick_id=context.tick_id,
        captured_at=context.started_at,
        orders=submitted_orders,
    )
    broker_ids = sorted(
        {
            str(item.get("broker_id", "")).strip().lower()
            for item in submitted_orders or approvals
            if str(item.get("broker_id", "")).strip()
        }
    )
    result = {
        "broker": broker_ids[0] if len(broker_ids) == 1 else "multiple",
        "orders_submitted": len(submitted_orders),
        "orders_saved": orders_saved,
        "execution_status": _paper_execution_status(
            submitted_count=len(submitted_orders),
            error_count=len(submission_errors),
        ),
    }
    if len(broker_ids) > 1:
        result["brokers"] = broker_ids
    if submitted_orders:
        result["submitted_symbols"] = [
            str(order.get("symbol", "")).upper() for order in submitted_orders
        ]
        result["latest_status"] = submitted_orders[0].get("status", "")
        result["execution_mode"] = "paper"
    if submission_errors:
        result["error_count"] = len(submission_errors)
        result["first_error"] = submission_errors[0]["error"]
    context.state["execution"] = {
        **result,
        "orders": submitted_orders,
        "errors": submission_errors,
    }
    _record_paper_runtime_decisions(
        context=context,
        paper_decision=paper_decision,
        submitted_orders=submitted_orders,
        submission_errors=submission_errors,
        execution_result=result,
    )
    return result


def _record_paper_runtime_decisions(
    *,
    context: TickContext,
    paper_decision: dict[str, Any],
    submitted_orders: list[dict[str, Any]],
    submission_errors: list[dict[str, Any]],
    execution_result: dict[str, Any],
) -> None:
    """Write paper-only observability rows after existing gates have decided."""
    identity = _paper_candidate_identity(paper_decision)
    if not identity["strategy_id"]:
        return
    strategy_state = context.state.get("strategy_signals", {})
    allocation_state = strategy_state.get("allocation", {})
    signals = [
        item
        for item in list(strategy_state.get("signals", []) or [])
        if _matches_candidate(item, identity)
    ]
    raw_signals = [
        item
        for item in list(allocation_state.get("raw_signals", []) or [])
        if _matches_candidate(item, identity)
    ]
    suppressed_signals = [
        item
        for item in list(allocation_state.get("suppressed_signals", []) or [])
        if _matches_candidate(item, identity)
    ]
    non_exact_suppressed_signals = [
        item
        for item in list(allocation_state.get("suppressed_signals", []) or [])
        if _same_strategy(item, identity) and not _matches_candidate(item, identity)
    ]
    proposals = [
        item
        for item in list(
            context.state.get("shadow_trade_proposals", {}).get("proposals", []) or []
        )
        if _matches_candidate(item, identity)
    ]
    risk_cfo = context.state.get("risk_cfo", {})
    approvals = [
        item
        for item in list(risk_cfo.get("approved_order_requests", []) or [])
        if _matches_candidate(item, identity)
    ]
    rejected = [
        item
        for item in list(risk_cfo.get("rejected_candidates", []) or [])
        if _matches_candidate(item, identity, allow_blank_symbol=True)
    ]

    decisions: list[dict[str, Any]] = []
    signal_seen_by_symbol = {
        str(item.get("symbol", "") or "").strip().upper()
        for item in [*signals, *raw_signals, *suppressed_signals]
        if str(item.get("symbol", "") or "").strip()
    }
    proposal_by_symbol = {
        str(item.get("symbol", "") or "").strip().upper(): item
        for item in proposals
        if str(item.get("symbol", "") or "").strip()
    }

    for order in submitted_orders:
        if not _matches_candidate(order, identity):
            continue
        symbol = str(order.get("symbol", "") or "").strip().upper()
        decisions.append(
            _decision_row(
                context=context,
                identity=identity,
                symbol=symbol,
                signal_seen=symbol in signal_seen_by_symbol or bool(signals or raw_signals),
                proposal_created=symbol in proposal_by_symbol or bool(proposals),
                decision="placed",
                order_id=str(order.get("id", "") or ""),
                metadata={
                    "broker_id": order.get("broker_id", ""),
                    "proposal_id": order.get("proposal_id", ""),
                    "status": order.get("status", ""),
                    "execution_status": execution_result.get("execution_status", ""),
                },
            )
        )

    for error in submission_errors:
        if not _matches_candidate(error, identity, allow_blank_symbol=True):
            continue
        symbol = str(error.get("symbol", "") or "").strip().upper()
        decisions.append(
            _decision_row(
                context=context,
                identity=identity,
                symbol=symbol,
                signal_seen=symbol in signal_seen_by_symbol or bool(signals or raw_signals),
                proposal_created=symbol in proposal_by_symbol or bool(proposals),
                decision="order_error",
                block_reason="broker_order_error",
                block_reason_detail=str(error.get("error", "") or ""),
                metadata={
                    "broker_id": error.get("broker_id", ""),
                    "raw_reason": error.get("error", ""),
                    "execution_status": execution_result.get("execution_status", ""),
                },
            )
        )

    if not decisions:
        blocked_by_candidate_report = (
            str(paper_decision.get("paper_trading_allowed", "no") or "no").lower()
            != "yes"
        )
        if blocked_by_candidate_report:
            decisions.append(
                _decision_row(
                    context=context,
                    identity=identity,
                    symbol=_first_symbol([*proposals, *signals, *raw_signals]),
                    signal_seen=bool(signals or raw_signals or suppressed_signals),
                    proposal_created=bool(proposals),
                    decision="blocked",
                    block_reason="paper_trading_not_allowed",
                    block_reason_detail=str(
                        paper_decision.get("paper_block_reason", "")
                        or paper_decision.get("failed_audit_reason", "")
                        or "paper_trading_allowed=no"
                    ),
                    metadata=_runtime_metadata(
                        context=context,
                        execution_result=execution_result,
                        raw_reason="paper_trading_allowed=no",
                    ),
                )
            )
        elif rejected:
            for rejection in _expand_rejections(rejected, proposals):
                symbol = str(rejection.get("symbol", "") or "").strip().upper()
                raw_reason = str(rejection.get("reason", "") or "").strip()
                decisions.append(
                    _decision_row(
                        context=context,
                        identity=identity,
                        symbol=symbol,
                        signal_seen=symbol in signal_seen_by_symbol or bool(signals or raw_signals),
                        proposal_created=symbol in proposal_by_symbol or bool(proposals),
                        decision="blocked",
                        block_reason=_normalize_block_reason(raw_reason),
                        block_reason_detail=_rejection_detail(rejection),
                        metadata=_runtime_metadata(
                            context=context,
                            execution_result=execution_result,
                            raw_reason=raw_reason,
                            extra={"rejection": rejection},
                        ),
                    )
                )
        elif proposals and approvals:
            for approval in approvals:
                symbol = str(approval.get("symbol", "") or "").strip().upper()
                decisions.append(
                    _decision_row(
                        context=context,
                        identity=identity,
                        symbol=symbol,
                        signal_seen=symbol in signal_seen_by_symbol or bool(signals or raw_signals),
                        proposal_created=True,
                        decision="skipped",
                        block_reason="unknown_runtime_error",
                        block_reason_detail="approval_reached_execution_without_order_or_error",
                        metadata=_runtime_metadata(
                            context=context,
                            execution_result=execution_result,
                            raw_reason="approval_without_order_or_error",
                        ),
                    )
                )
        elif proposals:
            for proposal in proposals:
                symbol = str(proposal.get("symbol", "") or "").strip().upper()
                decisions.append(
                    _decision_row(
                        context=context,
                        identity=identity,
                        symbol=symbol,
                        signal_seen=symbol in signal_seen_by_symbol or bool(signals or raw_signals),
                        proposal_created=True,
                        decision="skipped",
                        block_reason=_normalize_block_reason(
                            str(risk_cfo.get("reason", "") or "")
                        ),
                        block_reason_detail=str(risk_cfo.get("reason", "") or "proposal_not_approved"),
                        metadata=_runtime_metadata(
                            context=context,
                            execution_result=execution_result,
                            raw_reason=str(risk_cfo.get("reason", "") or ""),
                        ),
                    )
                )
        elif signals or raw_signals or suppressed_signals:
            for signal in [*signals, *raw_signals, *suppressed_signals]:
                symbol = str(signal.get("symbol", "") or "").strip().upper()
                decisions.append(
                    _decision_row(
                        context=context,
                        identity=identity,
                        symbol=symbol,
                        signal_seen=True,
                        proposal_created=False,
                        decision="skipped",
                        block_reason=_signal_without_proposal_block_reason(signal),
                        block_reason_detail=_signal_skip_detail(signal),
                        metadata=_runtime_metadata(
                            context=context,
                            execution_result=execution_result,
                            raw_reason="signal_without_proposal",
                            extra={"signal": signal},
                        ),
                    )
                )
        elif non_exact_suppressed_signals:
            decisions.append(
                _decision_row(
                    context=context,
                    identity=identity,
                    symbol=_first_symbol(non_exact_suppressed_signals),
                    signal_seen=False,
                    proposal_created=False,
                    decision="skipped",
                    block_reason="non_paper_candidate_signal_suppressed",
                    block_reason_detail=_non_exact_signal_detail(
                        non_exact_suppressed_signals[0],
                    ),
                    metadata=_runtime_metadata(
                        context=context,
                        execution_result=execution_result,
                        raw_reason="same_strategy_signal_not_exact_paper_candidate",
                        extra={
                            "signal": non_exact_suppressed_signals[0],
                            "non_exact_suppressed_signal_count": len(
                                non_exact_suppressed_signals
                            ),
                            "approved_candidate_identity": identity,
                        },
                    ),
                )
            )
            no_signal_decision = _exact_candidate_no_signal_decision_row(
                context=context,
                identity=identity,
                strategy_state=strategy_state,
                execution_result=execution_result,
            )
            if no_signal_decision["block_reason"] in {
                "exact_candidate_not_evaluated",
                "exact_candidate_evaluated_no_signal",
            }:
                decisions.append(no_signal_decision)
        else:
            decisions.append(
                _exact_candidate_no_signal_decision_row(
                    context=context,
                    identity=identity,
                    strategy_state=strategy_state,
                    execution_result=execution_result,
                )
            )
    decisions = _dedupe_decision_rows(decisions)
    context.usage_ledger.record_paper_execution_decisions(
        tick_id=context.tick_id,
        captured_at=context.started_at,
        decisions=decisions,
    )


def _paper_candidate_identity(paper_decision: dict[str, Any]) -> dict[str, str]:
    exact_variant_id = str(
        paper_decision.get("current_paper_candidate")
        or paper_decision.get("enabled_exact_variant_id")
        or paper_decision.get("enabled_variant_id")
        or ""
    )
    return {
        "strategy_id": str(paper_decision.get("strategy_id", "") or ""),
        "profile_id": str(paper_decision.get("profile_id", "") or ""),
        "timeframe": str(paper_decision.get("timeframe", "") or ""),
        "variant_id": exact_variant_id,
        "exact_variant_id": exact_variant_id,
    }


def _exact_candidate_no_signal_decision_row(
    *,
    context: TickContext,
    identity: dict[str, str],
    strategy_state: dict[str, Any],
    execution_result: dict[str, Any],
) -> dict[str, Any]:
    evaluation = _exact_candidate_evaluation_diagnostic(
        strategy_state=strategy_state,
        identity=identity,
    )
    state = str(evaluation.get("state", "") or "")
    block_reason = "no_signal"
    detail = "no matching paper-candidate signal in this heartbeat"
    if state == "exact_candidate_not_evaluated":
        block_reason = "exact_candidate_not_evaluated"
        detail = _exact_candidate_evaluation_detail(evaluation)
    elif state == "exact_candidate_evaluated_but_no_signal":
        if _candidate_market_window_incompatible(evaluation):
            block_reason = "exact_candidate_market_window_incompatible"
        else:
            block_reason = "exact_candidate_evaluated_no_signal"
        detail = _exact_candidate_evaluation_detail(evaluation)
    return _decision_row(
        context=context,
        identity=identity,
        symbol="",
        signal_seen=False,
        proposal_created=False,
        decision="no_signal",
        block_reason=block_reason,
        block_reason_detail=detail,
        metadata=_runtime_metadata(
            context=context,
            execution_result=execution_result,
            raw_reason=block_reason,
            extra={"exact_candidate_evaluation": evaluation},
        ),
    )


def _exact_candidate_evaluation_diagnostic(
    *,
    strategy_state: dict[str, Any],
    identity: dict[str, str],
) -> dict[str, Any]:
    rejection_summary = strategy_state.get("rejection_summary", {})
    if not isinstance(rejection_summary, dict):
        rejection_summary = {}
    profile_evaluations = rejection_summary.get("profile_evaluations")
    if not isinstance(profile_evaluations, list):
        profile_evaluations = strategy_state.get("profile_evaluations")
    if not isinstance(profile_evaluations, list):
        profile_evaluations = []
    exact = [
        item
        for item in profile_evaluations
        if isinstance(item, dict) and _matches_candidate(item, identity)
    ]
    base = {
        "strategy_evaluation_lane": str(
            strategy_state.get("strategy_evaluation_lane", "") or ""
        ),
        "profiles_tested": int(strategy_state.get("profiles_tested", 0) or 0),
        "candidates_evaluated": int(
            strategy_state.get("candidates_evaluated", 0) or 0
        ),
    }
    if not profile_evaluations:
        return {
            **base,
            "state": "evaluation_diagnostics_unavailable",
            "approved_candidate_identity": identity,
        }
    if not exact:
        return {
            **base,
            "state": "exact_candidate_not_evaluated",
            "approved_candidate_identity": identity,
            "profile_evaluations_recorded": len(profile_evaluations),
        }
    latest = dict(exact[-1])
    signals_emitted = int(latest.get("signals_emitted", 0) or 0)
    return {
        **base,
        **latest,
        "state": (
            "exact_candidate_signal_created"
            if signals_emitted > 0
            else "exact_candidate_evaluated_but_no_signal"
        ),
        "approved_candidate_identity": identity,
    }


def _exact_candidate_evaluation_detail(evaluation: dict[str, Any]) -> str:
    state = str(evaluation.get("state", "") or "")
    lane = str(evaluation.get("strategy_evaluation_lane", "") or "-")
    profiles_tested = evaluation.get("profiles_tested", 0)
    candidates_evaluated = evaluation.get("candidates_evaluated", 0)
    if state == "exact_candidate_not_evaluated":
        return (
            "exact paper candidate profile was not tested in strategy evaluation"
            f" | strategy_evaluation_lane={lane}"
            f" | profiles_tested={profiles_tested}"
            f" | candidates_evaluated={candidates_evaluated}"
        )
    if _candidate_market_window_incompatible(evaluation):
        return (
            "exact paper candidate evaluated against runtime candidates with no eligible asset class"
            f" | strategy_evaluation_lane={lane}"
            f" | candidates_evaluated={evaluation.get('candidates_evaluated', candidates_evaluated)}"
            f" | {_market_window_mismatch_detail(evaluation)}"
            f" | top_rejection_reasons={_rejection_reason_text(evaluation)}"
        )
    reasons = evaluation.get("top_rejection_reasons", [])
    reason_text = "-"
    if isinstance(reasons, list) and reasons:
        reason_text = ",".join(
            f"{item.get('reason', '-')}: {item.get('count', 0)}"
            for item in reasons[:3]
            if isinstance(item, dict)
        )
    return (
        "exact paper candidate evaluated but emitted no signal"
        f" | strategy_evaluation_lane={lane}"
        f" | candidates_evaluated={evaluation.get('candidates_evaluated', candidates_evaluated)}"
        f" | signals_emitted={evaluation.get('signals_emitted', 0)}"
        f" | top_rejection_reasons={reason_text}"
    )


def _candidate_market_window_incompatible(evaluation: dict[str, Any]) -> bool:
    if str(evaluation.get("state", "") or "") != "exact_candidate_evaluated_but_no_signal":
        return False
    if int(evaluation.get("signals_emitted", 0) or 0) > 0:
        return False
    candidates_evaluated = int(evaluation.get("candidates_evaluated", 0) or 0)
    if candidates_evaluated <= 0:
        return False
    profile_assets = {
        str(item).strip().lower()
        for item in evaluation.get("asset_classes", []) or []
        if str(item).strip()
    }
    runtime_assets = _positive_asset_classes(
        evaluation.get("runtime_candidate_asset_classes", {})
    )
    if profile_assets and runtime_assets and profile_assets.isdisjoint(runtime_assets):
        return True
    reason_counts = _rejection_reason_counts(evaluation)
    return int(reason_counts.get("asset_class_not_allowed", 0) or 0) >= candidates_evaluated


def _positive_asset_classes(value: Any) -> set[str]:
    if not isinstance(value, dict):
        return set()
    return {
        str(asset_class).strip().lower()
        for asset_class, count in value.items()
        if str(asset_class).strip() and int(count or 0) > 0
    }


def _rejection_reason_counts(evaluation: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    reasons = evaluation.get("top_rejection_reasons", [])
    if not isinstance(reasons, list):
        return counts
    for item in reasons:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason", "") or "").strip()
        if not reason:
            continue
        counts[reason] = int(item.get("count", 0) or 0)
    return counts


def _rejection_reason_text(evaluation: dict[str, Any]) -> str:
    reasons = evaluation.get("top_rejection_reasons", [])
    if not isinstance(reasons, list) or not reasons:
        return "-"
    return ",".join(
        f"{item.get('reason', '-')}: {item.get('count', 0)}"
        for item in reasons[:3]
        if isinstance(item, dict)
    ) or "-"


def _market_window_mismatch_detail(evaluation: dict[str, Any]) -> str:
    profile_assets = ",".join(
        str(item).strip().lower()
        for item in evaluation.get("asset_classes", []) or []
        if str(item).strip()
    ) or "unknown"
    runtime_assets = _format_asset_counts(
        evaluation.get("runtime_candidate_asset_classes", {})
    )
    market_window = evaluation.get("market_window", {})
    if not isinstance(market_window, dict):
        market_window = {}
    return (
        f"paper candidate asset_class={profile_assets}"
        f", available runtime candidates asset_class={runtime_assets}"
        f", equity_ready={str(bool(market_window.get('equity_ready'))).lower()}"
        f", crypto_ready={str(bool(market_window.get('crypto_ready'))).lower()}"
        f", market_reason={market_window.get('reason', '-') or '-'}"
    )


def _format_asset_counts(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return "unknown"
    parts = [
        f"{str(asset_class).strip().lower()}:{int(count or 0)}"
        for asset_class, count in sorted(value.items())
        if str(asset_class).strip() and int(count or 0) > 0
    ]
    return ",".join(parts) or "none"


def _matches_candidate(
    item: dict[str, Any],
    identity: dict[str, str],
    *,
    allow_blank_symbol: bool = False,
) -> bool:
    item_strategy = str(item.get("strategy_id", "") or item.get("base_strategy_id", "") or "")
    if item_strategy != identity["strategy_id"]:
        return False
    item_profile = str(item.get("profile_id", "") or "")
    if identity["profile_id"] and item_profile != identity["profile_id"]:
        if not (allow_blank_symbol and not item_profile):
            return False
    item_timeframe = str(item.get("timeframe", "") or "")
    if item_timeframe and identity["timeframe"] and item_timeframe != identity["timeframe"]:
        return False
    item_variant = str(item.get("variant_id", "") or item.get("exact_variant_id", "") or "")
    if identity["exact_variant_id"] and item_variant != identity["exact_variant_id"]:
        if not (allow_blank_symbol and not item_variant):
            return False
    return True


def _same_strategy(item: dict[str, Any], identity: dict[str, str]) -> bool:
    return (
        str(item.get("strategy_id", "") or item.get("base_strategy_id", "") or "")
        == identity["strategy_id"]
    )


def _decision_row(
    *,
    context: TickContext,
    identity: dict[str, str],
    symbol: str,
    signal_seen: bool,
    proposal_created: bool,
    decision: str,
    block_reason: str = "",
    block_reason_detail: str = "",
    order_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "timestamp": context.started_at,
        "cycle_id": context.tick_id,
        "strategy_id": identity["strategy_id"],
        "profile_id": identity["profile_id"],
        "timeframe": identity["timeframe"],
        "variant_id": identity["variant_id"],
        "exact_variant_id": identity["exact_variant_id"],
        "symbol": symbol,
        "signal_seen": signal_seen,
        "proposal_created": proposal_created,
        "decision": decision,
        "block_reason": block_reason,
        "block_reason_detail": block_reason_detail,
        "order_id": order_id,
        "metadata_json": metadata or {},
    }


def _normalize_block_reason(raw_reason: str) -> str:
    reason = str(raw_reason or "").strip().lower()
    if not reason:
        return "risk_gate_blocked"
    return _BLOCK_REASON_MAP.get(reason, "risk_gate_blocked")


def _expand_rejections(
    rejected: list[dict[str, Any]],
    proposals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    proposal_symbols = [
        str(item.get("symbol", "") or "").strip().upper()
        for item in proposals
        if str(item.get("symbol", "") or "").strip()
    ]
    for item in rejected:
        symbol = str(item.get("symbol", "") or "").strip().upper()
        if symbol or not proposal_symbols:
            expanded.append(item)
            continue
        for proposal_symbol in proposal_symbols:
            expanded.append({**item, "symbol": proposal_symbol})
    return expanded


def _rejection_detail(rejection: dict[str, Any]) -> str:
    blockers = rejection.get("contract_blockers")
    if isinstance(blockers, list) and blockers:
        return ",".join(str(item) for item in blockers)
    return str(rejection.get("reason", "") or "")


def _signal_skip_detail(signal: dict[str, Any]) -> str:
    status = str(signal.get("allocation_status", "") or "").strip()
    if status == "suppressed":
        return (
            "signal_without_proposal: allocation_status=suppressed"
            f" | fitness_composite_score={signal.get('fitness_composite_score', '-')}"
            f" | suppress_threshold_used={signal.get('suppress_threshold_used', '-')}"
            f" | allocation_note={signal.get('allocation_note', '') or '-'}"
        )
    if status:
        return f"signal_without_proposal: allocation_status={status}"
    return "signal_without_proposal"


def _non_exact_signal_detail(signal: dict[str, Any]) -> str:
    check = signal.get("allocation_identity_check", {})
    mismatch = ""
    if isinstance(check, dict):
        mismatch = str(check.get("mismatch_reason", "") or "")
    identity_bits = (
        f"signal_strategy_id={signal.get('strategy_id', '') or '-'}"
        f" signal_profile_id={signal.get('profile_id', '') or '-'}"
        f" signal_timeframe={signal.get('timeframe', '') or '-'}"
        f" signal_variant_id={signal.get('variant_id', '') or signal.get('exact_variant_id', '') or '-'}"
    )
    suffix = f" mismatch={mismatch}" if mismatch else ""
    return f"non_paper_candidate_signal_suppressed: {identity_bits}{suffix}"


def _signal_without_proposal_block_reason(signal: dict[str, Any]) -> str:
    status = str(signal.get("allocation_status", "") or "").strip()
    if status == "suppressed":
        return "allocation_suppressed"
    return "risk_gate_blocked"


def _dedupe_decision_rows(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for decision in decisions:
        key = (
            str(decision.get("cycle_id", "") or ""),
            str(decision.get("strategy_id", "") or ""),
            str(decision.get("profile_id", "") or ""),
            str(decision.get("timeframe", "") or ""),
            str(decision.get("exact_variant_id", "") or decision.get("variant_id", "") or ""),
            str(decision.get("symbol", "") or "").upper(),
            str(decision.get("decision", "") or ""),
            str(decision.get("block_reason", "") or ""),
            str(decision.get("order_id", "") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(decision)
    return deduped


def _first_symbol(items: list[dict[str, Any]]) -> str:
    for item in items:
        symbol = str(item.get("symbol", "") or "").strip().upper()
        if symbol:
            return symbol
    return ""


def _runtime_metadata(
    *,
    context: TickContext,
    execution_result: dict[str, Any],
    raw_reason: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    risk_cfo = context.state.get("risk_cfo", {})
    market_gate = context.state.get("market_gate", {})
    payload: dict[str, Any] = {
        "raw_reason": raw_reason,
        "execution_status": execution_result.get("execution_status", ""),
        "cfo_reason": risk_cfo.get("reason", ""),
        "market_reason": market_gate.get("reason", ""),
        "approved_trades": risk_cfo.get("approved_trades", 0),
        "rejected_trades": risk_cfo.get("rejected_trades", 0),
        "orders_submitted": execution_result.get("orders_submitted", 0),
        "orders_saved": execution_result.get("orders_saved", 0),
    }
    if extra:
        payload.update(extra)
    return payload
