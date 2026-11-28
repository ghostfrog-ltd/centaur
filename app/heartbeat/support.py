"""Shared heartbeat step support.

Step orchestration lives under `app.heartbeat.steps`. This module keeps
cross-step helpers and framework adapter imports in one explicit place so
individual heartbeat step folders can own their actual runner bodies without
duplicating shared safety and execution helpers.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.framework.adapters.execution import ExecutionAdapterError, get_execution_adapter
from app.framework.adapters.market_data import MarketDataAdapterError, get_market_data_adapter
from app.framework.runtime.execution_router import ExecutionRouter
from app.framework.runtime.mode_context import mode_context_from_config
from app.framework.runtime.paper_execution_contract import (
    EXACT_REPLAY_CONTRACT_POLICY,
    contract_stop_price,
    contract_target_price,
    execution_contract_from_variant_definition,
)

from app.framework.adapters.alpaca import summarize_latest_bars
from app.framework.adapters.brokers import BrokerAdapterError, get_broker_adapter
from app.framework.core.fx import EcbReferenceRateClient, rate_is_stale
from app.framework.runtime.attention_alerts import (
    approval_request_id as _approval_request_id,
    build_event_id as _build_attention_event_id,
    create_attention_alert as _create_attention_alert,
)
from app.framework.reporting.operator_summary import OperatorSummaryReport
from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.reporting.threshold_advisor import ThresholdAdvisor
from app.framework.runtime.models import TickContext
from app.framework.runtime.slack import SlackNotificationError, SlackWebhookClient
from app.framework.strategies.registry import evaluate_strategies

from app.framework.engine.candidate_engine import rank_candidates
from app.framework.engine.fitness_engine import allocate_strategy_signals, enrich_strategy_fitness_rows
from app.framework.engine.prediction_engine import GeminiApiError, get_gemini_client
from app.framework.engine.shadow import build_shadow_proposals, evaluate_shadow_checkpoint
from app.framework.engine.technicals import (
    build_live_bar_row,
    compute_volatility_breakout_context,
    merge_bar_rows,
)

PipelineResult = dict[str, Any]
PipelineRunner = Callable[[TickContext], PipelineResult]

# FINRA PDT minimum for US equity day-trading. Live equity entries fail closed
# below this until observed broker/API behaviour and human approval say otherwise.
ALPACA_PDT_MIN_EQUITY_USD = 25_000.0
EXIT_QUALITY_TARGET_PCTS = (1.25, 1.5, 1.75, 2.0)


def _enabled_paper_variant(
    context: TickContext,
    *,
    strategy_id: str,
    profile_id: str,
    proposal_variant_id: str = "",
) -> dict[str, Any] | None:
    definitions = getattr(context.usage_ledger, "list_strategy_variant_definitions", None)
    if not callable(definitions):
        return None
    matches = [
        row
        for row in definitions(base_strategy_id=strategy_id, profile_id=profile_id)
        if bool(row.get("enabled"))
    ]
    if proposal_variant_id:
        for row in matches:
            if str(row.get("variant_id", "") or "") == proposal_variant_id:
                return row
        return None
    if not matches:
        return None
    matches.sort(
        key=lambda row: (
            row.get("latest_evaluation_at")
            or row.get("created_at")
            or datetime(1970, 1, 1).astimezone(),
            str(row.get("variant_id", "") or ""),
        ),
        reverse=True,
    )
    return matches[0]


def _paper_contract_for_enabled_variant(
    context: TickContext,
    enabled_variant: dict[str, Any] | None,
) -> dict[str, Any]:
    if not enabled_variant:
        return {}
    profile = None
    params = dict(enabled_variant.get("params_json", {}) or {})
    if not all(
        params.get(key) not in (None, "")
        for key in ("stop_loss_pct", "target_multiple", "holding_window_minutes")
    ):
        try:
            profile = StrategyVariantResearchService(
                config=context.config,
                usage_ledger=context.usage_ledger,
            )._resolve_profile(  # noqa: SLF001
                base_strategy_id=str(enabled_variant.get("base_strategy_id", "") or ""),
                profile_id=str(enabled_variant.get("profile_id", "") or ""),
                timeframe=str(enabled_variant.get("timeframe", "") or ""),
            )
        except Exception:
            profile = None
    return execution_contract_from_variant_definition(
        dict(enabled_variant),
        profile=profile,
    )


def _paper_min_projected_gain_pct(config: Any, asset_class: str) -> float:
    """Return the paper gain floor for the asset class without widening risk."""

    asset = str(asset_class).strip().lower()
    if asset == "crypto":
        return float(config.paper_execution_crypto_min_projected_gain_pct)
    return float(config.paper_execution_min_projected_gain_pct)

def _paper_limit_buffer_bps(config: Any, asset_class: str) -> float:
    asset = str(asset_class).strip().lower()
    if asset == "crypto":
        return float(
            getattr(
                config,
                "paper_execution_crypto_limit_buffer_bps",
                config.paper_execution_limit_buffer_bps,
            )
        )
    return float(config.paper_execution_limit_buffer_bps)

def _live_min_projected_gain_pct(config: Any, asset_class: str) -> float:
    asset = str(asset_class).strip().lower()
    if asset == "crypto":
        return float(
            getattr(
                config,
                "live_execution_crypto_min_projected_gain_pct",
                config.live_execution_min_projected_gain_pct,
            )
        )
    return float(config.live_execution_min_projected_gain_pct)

def _live_limit_buffer_bps(config: Any, asset_class: str) -> float:
    asset = str(asset_class).strip().lower()
    if asset == "crypto":
        return float(
            getattr(
                config,
                "live_execution_crypto_limit_buffer_bps",
                config.live_execution_limit_buffer_bps,
            )
        )
    return float(config.live_execution_limit_buffer_bps)

def _live_runtime_allows_broker_reads(context: TickContext) -> bool:
    """Central read gate for live broker state."""

    return mode_context_from_config(context.config).can_read_live_broker

def _live_runtime_allows_order_mutation(context: TickContext) -> bool:
    """Central mutation gate for live order side effects."""

    return mode_context_from_config(context.config).can_mutate_live_broker

def _symbol_from_broker_payload(payload: dict[str, Any]) -> str:
    symbol = str(payload.get("symbol") or "").strip().upper()
    if symbol:
        return symbol
    ticker = str(payload.get("ticker") or "").strip().upper()
    if "_US_EQ" in ticker:
        return ticker.split("_US_EQ", 1)[0]
    if "_" in ticker:
        return ticker.split("_", 1)[0]
    return ticker

def _empty_live_broker_state(context: TickContext, *, reason: str) -> dict[str, Any]:
    result = {
        "broker_id": "alpaca_live",
        "mode": "skipped",
        "reason": reason,
    }
    context.state["alpaca_live_account"] = {
        "broker_id": "alpaca_live",
        "summary": {},
        "raw": {},
    }
    context.state["alpaca_live_positions"] = {
        "broker_id": "alpaca_live",
        "summary": {"open_positions": 0, "symbols": []},
        "raw": [],
    }
    context.state["alpaca_live_orders"] = {
        "broker_id": "alpaca_live",
        "summary": {"open_orders": 0, "open_order_symbols": []},
        "raw": [],
    }
    return result

def _empty_trading212_paper_state(
    context: TickContext,
    *,
    reason: str,
    mode: str = "skipped",
) -> dict[str, Any]:
    result = {
        "broker_id": "trading212_paper",
        "mode": mode,
        "reason": reason,
    }
    context.state["trading212_paper_account"] = {
        "broker_id": "trading212_paper",
        "summary": {},
        "raw": {},
    }
    context.state["trading212_paper_positions"] = {
        "broker_id": "trading212_paper",
        "summary": {"open_positions": 0, "symbols": []},
        "raw": [],
    }
    context.state["trading212_paper_orders"] = {
        "broker_id": "trading212_paper",
        "summary": {"open_orders": 0, "open_order_symbols": []},
        "raw": [],
    }
    return result

def _equity_no_overnight_carry_enabled(config: Any) -> bool:
    return bool(
        getattr(config, "paper_execution_equity_no_weekend_carry_enabled", False)
    )

def _is_equity_asset_class(asset_class: str) -> bool:
    """Normalize broker equity labels before applying no-overnight exits."""
    normalized = str(asset_class).strip().lower()
    return normalized in {"equity", "us_equity", "etf"}

def _market_session_minutes(
    as_of: datetime,
    market_timezone: str,
    *,
    next_close: Any = None,
) -> tuple[int, int] | None:
    market_now = as_of.astimezone(ZoneInfo(market_timezone))
    if market_now.weekday() > 4:
        return None
    close_at = _coerce_datetime(next_close)
    if close_at is not None:
        market_close = close_at.astimezone(ZoneInfo(market_timezone))
        if market_close.date() == market_now.date():
            regular_close_minutes = (market_close.hour * 60) + market_close.minute
        else:
            regular_close_minutes = 16 * 60
    else:
        regular_close_minutes = 16 * 60
    minutes_since_midnight = (market_now.hour * 60) + market_now.minute
    return minutes_since_midnight, regular_close_minutes

def _equity_entry_cutoff_active(
    config: Any,
    as_of: datetime,
    *,
    next_close: Any = None,
) -> bool:
    """Protect equity entries from creating overnight hold drift."""
    if not _equity_no_overnight_carry_enabled(config):
        return False
    session = _market_session_minutes(
        as_of,
        config.market_timezone,
        next_close=next_close,
    )
    if session is None:
        return False
    minutes_since_midnight, regular_close_minutes = session
    cutoff_minutes = max(
        0,
        int(
            getattr(
                config,
                "paper_execution_equity_friday_entry_cutoff_minutes_before_close",
                60,
            )
        ),
    )
    cutoff_at = regular_close_minutes - cutoff_minutes
    return cutoff_at <= minutes_since_midnight < regular_close_minutes

def _equity_flatten_due(
    config: Any,
    *,
    asset_class: str,
    as_of: datetime,
    next_close: Any = None,
) -> bool:
    """Return true when an equity managed exit should avoid overnight carry."""
    if not _is_equity_asset_class(asset_class):
        return False
    if not _equity_no_overnight_carry_enabled(config):
        return False
    session = _market_session_minutes(
        as_of,
        config.market_timezone,
        next_close=next_close,
    )
    if session is None:
        return False
    minutes_since_midnight, regular_close_minutes = session
    flatten_minutes = max(
        0,
        int(
            getattr(
                config,
                "paper_execution_equity_friday_flatten_minutes_before_close",
                15,
            )
        ),
    )
    flatten_at = regular_close_minutes - flatten_minutes
    return minutes_since_midnight >= flatten_at

def _build_unmanaged_equity_flatten_entry_order(
    *,
    position: dict[str, Any],
    broker_id: str,
    symbol: str,
) -> dict[str, Any]:
    """Build a synthetic entry plan only for no-overnight equity flattening.

    Missing entry plans are an audit defect, but they must not let equity
    positions drift overnight. This placeholder carries enough provenance to
    submit a sell-to-flatten order while preserving the fact that the original
    managed plan was missing.
    """
    return {
        "order_id": "",
        "broker_id": broker_id,
        "symbol": symbol,
        "asset_class": "equity",
        "strategy_id": "unmanaged_position",
        "strategy_family": "risk",
        "profile_id": "no_overnight_carry",
        "source": "broker_position",
        "filled_avg_price": _as_float(position.get("avg_entry_price")),
        "submitted_at": _coerce_datetime(
            position.get("created_at") or position.get("asset_created_at")
        ),
        "raw_json": {
            "missing_entry_plan": True,
            "planned_managed_exit_policy": "unmanaged_no_overnight_carry",
        },
    }

def _paper_allocation_suppress_thresholds(
    context: TickContext,
    *,
    equity_threshold: float,
) -> dict[str, float]:
    return {
        "equity": float(equity_threshold),
        "crypto": float(context.config.strategy_allocation_crypto_suppress_threshold),
    }

def _account_trade_ready(summary: dict[str, Any]) -> tuple[bool, str]:
    """Normalize Alpaca account readiness checks for paper and live gates."""
    status = str(summary.get("status", "")).upper()
    account_active = status == "ACTIVE"
    trading_blocked = bool(
        summary.get("trading_blocked") or summary.get("account_blocked")
    )
    user_suspended = bool(summary.get("trade_suspended_by_user"))
    if not account_active:
        return False, "account_not_active"
    if trading_blocked:
        return False, "account_blocked"
    if user_suspended:
        return False, "user_trade_suspension"
    return True, "account_trade_ready"

def _broker_equity_market_snapshots(
    *,
    context: TickContext,
    account_trade_ready: bool,
    account_ready_reason: str,
    alpaca_market_open: bool,
    alpaca_clock: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Expose broker-specific equity sessions without weakening global gates.

    The legacy equity scanner still uses Alpaca market data, so the top-level
    gate remains Alpaca/US-backed. Broker lane snapshots let CFO approvals make
    their own market-hours decision once a broker-specific proposal/data source
    exists, and keep the audit trail honest while unsupported lanes fail closed.
    """
    alpaca_ready = account_trade_ready and alpaca_market_open
    snapshots: dict[str, dict[str, Any]] = {
        "alpaca_paper": {
            "broker_id": "alpaca_paper",
            "market_open": alpaca_market_open,
            "equity_scan_ready": alpaca_ready,
            "reason": "market_open" if alpaca_ready else (
                account_ready_reason if not account_trade_ready else "market_closed"
            ),
            "timezone": getattr(context.config, "market_timezone", "America/New_York"),
            "source": "alpaca_clock",
            "next_open": alpaca_clock.get("next_open"),
            "next_close": alpaca_clock.get("next_close"),
        }
    }
    if _paper_trading212_enabled(context):
        trading212_account_ready, trading212_account_reason = (
            _trading212_paper_account_trade_ready(context)
        )
        configured_window = _configured_weekday_market_window(
            as_of=context.started_at,
            market_timezone=getattr(
                context.config,
                "trading212_paper_market_timezone",
                "Europe/London",
            ),
            open_time=getattr(
                context.config,
                "trading212_paper_market_open_time",
                "08:00",
            ),
            close_time=getattr(
                context.config,
                "trading212_paper_market_close_time",
                "16:30",
            ),
        )
        trading212_ready = trading212_account_ready and bool(configured_window["market_open"])
        snapshots["trading212_paper"] = {
            **configured_window,
            "broker_id": "trading212_paper",
            "equity_scan_ready": trading212_ready,
            "reason": "market_open" if trading212_ready else (
                trading212_account_reason
                if not trading212_account_ready
                else configured_window["reason"]
            ),
            "source": "configured_weekday_window",
        }
    return snapshots

def _trading212_paper_account_trade_ready(context: TickContext) -> tuple[bool, str]:
    account_state = context.state.get("trading212_paper_account", {})
    summary = account_state.get("summary", {}) if isinstance(account_state, dict) else {}
    if not isinstance(summary, dict) or not summary:
        return False, "trading212_paper_account_unavailable"
    status = str(summary.get("status", "")).upper()
    account_ready = status in {"ACTIVE", "DEMO"}
    trading_blocked = bool(
        summary.get("trading_blocked") or summary.get("account_blocked")
    )
    user_suspended = bool(summary.get("trade_suspended_by_user"))
    if not account_ready:
        return False, "trading212_paper_account_not_active"
    if trading_blocked:
        return False, "trading212_paper_account_blocked"
    if user_suspended:
        return False, "trading212_paper_user_trade_suspension"
    return True, "account_trade_ready"

def _configured_weekday_market_window(
    *,
    as_of: datetime,
    market_timezone: str,
    open_time: str,
    close_time: str,
) -> dict[str, Any]:
    market_tz = ZoneInfo(str(market_timezone or "Europe/London"))
    local_now = as_of.astimezone(market_tz)
    open_at_time = _parse_clock_time(open_time, default=time(hour=8, minute=0))
    close_at_time = _parse_clock_time(close_time, default=time(hour=16, minute=30))
    today_open = local_now.replace(
        hour=open_at_time.hour,
        minute=open_at_time.minute,
        second=0,
        microsecond=0,
    )
    today_close = local_now.replace(
        hour=close_at_time.hour,
        minute=close_at_time.minute,
        second=0,
        microsecond=0,
    )
    if today_close <= today_open:
        today_close = today_close + timedelta(days=1)
    is_weekday = local_now.weekday() < 5
    market_open = is_weekday and today_open <= local_now < today_close
    if market_open:
        next_open = today_open
        next_close = today_close
        reason = "market_open"
    else:
        next_open = _next_weekday_open(
            local_now=local_now,
            today_open=today_open,
        )
        next_close = next_open.replace(
            hour=close_at_time.hour,
            minute=close_at_time.minute,
            second=0,
            microsecond=0,
        )
        if next_close <= next_open:
            next_close = next_close + timedelta(days=1)
        reason = "market_closed"
    return {
        "market_open": market_open,
        "timezone": str(market_timezone or "Europe/London"),
        "session_date": local_now.date().isoformat(),
        "open_time": f"{open_at_time.hour:02d}:{open_at_time.minute:02d}",
        "close_time": f"{close_at_time.hour:02d}:{close_at_time.minute:02d}",
        "next_open": next_open.isoformat(),
        "next_close": next_close.isoformat(),
        "reason": reason,
    }

def _parse_clock_time(value: str, *, default: time) -> time:
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return default
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return default
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default
    return time(hour=hour, minute=minute)

def _next_weekday_open(*, local_now: datetime, today_open: datetime) -> datetime:
    if local_now.weekday() < 5 and local_now < today_open:
        return today_open
    candidate = today_open + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate = candidate + timedelta(days=1)
    return candidate

def _trading212_position_price_bars(
    *,
    context: TickContext,
    allowed_symbols: list[str],
) -> dict[str, dict[str, Any]]:
    allowed = {
        str(symbol).strip().upper()
        for symbol in allowed_symbols
        if str(symbol).strip()
    }
    positions = list(context.state.get("trading212_paper_positions", {}).get("raw", []))
    bars: dict[str, dict[str, Any]] = {}
    for position in positions:
        if not isinstance(position, dict):
            continue
        ticker = _trading212_position_ticker(position)
        symbol = (
            _trading212_config_symbol_from_ticker(context.config, ticker)
            or _trading212_symbol_from_ticker(ticker)
        )
        if not symbol or (allowed and symbol not in allowed):
            continue
        quantity = _as_float(position.get("quantity"))
        current_price = _as_float(position.get("currentPrice"))
        if quantity in (None, 0.0) or current_price is None or current_price <= 0:
            continue
        quote_currency = _trading212_position_currency(position)
        bars[symbol] = {
            "t": str(position.get("updatedAt") or position.get("createdAt") or context.started_at.isoformat()),
            "o": current_price,
            "h": current_price,
            "l": current_price,
            "c": current_price,
            "v": None,
            "n": None,
            "vw": current_price,
            "asset_class": "equity",
            "canonical_instrument_id": str(
                position.get("canonical_instrument_id") or f"{symbol}-TRADING212-EQUITY"
            ),
            "venue": "trading212",
            "venue_symbol": ticker,
            "quote_currency": quote_currency,
            "source": "trading212_market_data",
            "data_provider": "trading212_market_data",
            "market_data_provider": "trading212_market_data",
        }
    return bars

def _trading212_position_ticker(position: dict[str, Any]) -> str:
    instrument = position.get("instrument")
    if isinstance(instrument, dict):
        ticker = str(instrument.get("ticker") or "").strip()
        if ticker:
            return ticker
    return str(position.get("ticker") or position.get("venue_symbol") or "").strip()

def _trading212_symbol_from_ticker(ticker: str) -> str:
    normalized = str(ticker or "").strip()
    if not normalized:
        return ""
    prefix = normalized.split("_", 1)[0]
    if prefix.lower().endswith("l") and len(prefix) > 1:
        prefix = prefix[:-1]
    return prefix.upper()

def _trading212_position_currency(position: dict[str, Any]) -> str:
    instrument = position.get("instrument")
    if isinstance(instrument, dict):
        currency = str(
            instrument.get("currencyCode")
            or instrument.get("currency")
            or ""
        ).strip().upper()
        if currency:
            return currency
    return str(position.get("currencyCode") or position.get("currency") or "GBP").strip().upper() or "GBP"

def _count_reason_occurrences(items: list[dict[str, Any]], *, key: str = "reason") -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = str(item.get(key, "")).strip() or "unknown"
        counts[reason] = counts.get(reason, 0) + 1
    return counts

def _top_reason(counts: dict[str, int]) -> str:
    if not counts:
        return ""
    return max(
        counts.items(),
        key=lambda item: (int(item[1]), str(item[0])),
    )[0]

def _build_tick_blocker_summary(context: TickContext) -> dict[str, Any]:
    market_gate_state = context.state.get("market_gate", {})
    strategy_state = context.state.get("strategy_signals", {})
    allocation_state = strategy_state.get("allocation", {})
    shadow_proposals_state = context.state.get("shadow_trade_proposals", {})
    risk_cfo_state = context.state.get("risk_cfo", {})
    exit_state = context.state.get("paper_exit_management", {})

    rejected_candidates = list(risk_cfo_state.get("rejected_candidates", []))
    rejected_reason_counts = _count_reason_occurrences(rejected_candidates)
    skipped_positions = list(exit_state.get("skipped", []))
    exit_skip_reason_counts = _count_reason_occurrences(skipped_positions)

    raw_signals = int(allocation_state.get("signals_in", 0) or 0)
    suppressed_signals = int(
        allocation_state.get(
            "suppressed",
            strategy_state.get("signals_suppressed", 0),
        )
        or 0
    )
    high_score_overrides = int(allocation_state.get("high_score_overrides", 0) or 0)
    surviving_signals = int(
        allocation_state.get(
            "signals_out",
            strategy_state.get("signals_generated", 0),
        )
        or 0
    )
    proposals_created = int(shadow_proposals_state.get("proposals_created", 0) or 0)
    approved_trades = int(risk_cfo_state.get("approved_trades", 0) or 0)
    rejected_trades = int(risk_cfo_state.get("rejected_trades", 0) or 0)

    primary_entry_blocker = str(risk_cfo_state.get("reason", "")).strip() or "unknown"
    if raw_signals <= 0:
        primary_stage = "no_raw_signals"
    elif suppressed_signals >= raw_signals and raw_signals > 0:
        primary_stage = "all_signals_suppressed"
    elif proposals_created <= 0:
        primary_stage = "no_shadow_proposals"
    elif approved_trades <= 0 and rejected_trades > 0:
        primary_stage = "proposal_rejected"
    elif approved_trades > 0:
        primary_stage = "trade_approved"
    else:
        primary_stage = "hold"

    summary = {
        "primary_stage": primary_stage,
        "market_reason": str(market_gate_state.get("reason", "")).strip() or "unknown",
        "cfo_reason": primary_entry_blocker,
        "raw_signals": raw_signals,
        "suppressed_signals": suppressed_signals,
        "high_score_overrides": high_score_overrides,
        "surviving_signals": surviving_signals,
        "proposals_created": proposals_created,
        "approved_trades": approved_trades,
        "rejected_trades": rejected_trades,
        "rejection_reason_counts": rejected_reason_counts,
        "top_rejection_reason": _top_reason(rejected_reason_counts),
        "positions_checked_for_exit": int(exit_state.get("positions_checked", 0) or 0),
        "exit_orders_submitted": int(exit_state.get("exit_orders_submitted", 0) or 0),
        "exit_skip_reason_counts": exit_skip_reason_counts,
        "top_exit_skip_reason": _top_reason(exit_skip_reason_counts),
    }
    return summary

def _build_slack_alerts(context: TickContext) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    hourly_status = _build_slack_hourly_status_alert(context)
    if hourly_status is not None:
        alerts.append(hourly_status)

    live_exit = context.state.get("live_exit_management", {})
    if isinstance(live_exit, dict):
        for item in live_exit.get("errors", []) or []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "-").upper()
            reason = str(item.get("error") or "live exit error").strip()
            alerts.append(
                {
                    "level": "critical",
                    "event_key": f"live_exit_error:{symbol}:{_alert_key(reason)}",
                    "summary": f"Live exit error for {symbol}",
                    "detail": reason,
                }
            )

    pdt_basis = _live_alpaca_pdt_basis_equity(context)
    if pdt_basis is not None and pdt_basis < ALPACA_PDT_MIN_EQUITY_USD:
        alerts.append(
            {
                "level": "warning",
                "event_key": "alpaca_live_equity_pdt_guard_active",
                "summary": "Alpaca Live equity entries are blocked by PDT guard",
                "detail": (
                    f"PDT basis ${pdt_basis:.2f} is below "
                    f"${ALPACA_PDT_MIN_EQUITY_USD:.2f}; crypto is unaffected."
                ),
            }
        )
        review_start_date = _parse_iso_date(
            getattr(
                context.config,
                "live_equity_pdt_review_reminder_start_date",
                "2026-06-04",
            )
        )
        review_reminders_enabled = bool(
            getattr(context.config, "live_equity_pdt_review_reminders_enabled", True)
        )
        review_interval_minutes = max(
            1,
            int(
                getattr(
                    context.config,
                    "live_equity_pdt_review_reminder_interval_minutes",
                    30,
                )
                or 30
            ),
        )
        if (
            review_reminders_enabled
            and review_start_date is not None
            and context.started_at.date() >= review_start_date
        ):
            alerts.append(
                {
                    "level": "warning",
                    "event_key": "alpaca_intraday_margin_review_due_20260604",
                    "summary": "Action required: review live equity PDT unblock",
                    "detail": (
                        "Alpaca announced the new intraday margin framework for "
                        f"{review_start_date.isoformat()}, but Centaur must observe "
                        "live API/account behavior before explicitly unblocking "
                        "equities. This reminder repeats until "
                        "LIVE_EQUITY_PDT_REVIEW_REMINDERS_ENABLED is turned off "
                        "or the guard is explicitly reviewed."
                    ),
                    "dedupe_minutes": review_interval_minutes,
                }
            )
    return alerts

def _build_slack_hourly_status_alert(context: TickContext) -> dict[str, Any] | None:
    """Build a one-way operator liveness/status reminder for Slack.

    This is deliberately informational: it proves the scheduled control loop ran
    recently and summarizes already-computed gates, but it must not feed back
    into execution decisions or widen any trading envelope.
    """
    if not bool(getattr(context.config, "slack_hourly_status_enabled", True)):
        return None
    interval_minutes = max(
        1,
        int(getattr(context.config, "slack_hourly_status_interval_minutes", 60) or 60),
    )
    market_gate = context.state.get("market_gate", {})
    risk_cfo = context.state.get("risk_cfo", {})
    execution = context.state.get("execution", {})
    protection = context.state.get("daily_protection", {})
    account = context.state.get("alpaca_account", {})
    if not isinstance(market_gate, dict):
        market_gate = {}
    if not isinstance(risk_cfo, dict):
        risk_cfo = {}
    if not isinstance(execution, dict):
        execution = {}
    if not isinstance(protection, dict):
        protection = {}
    if not isinstance(account, dict):
        account = {}
    account_summary = account.get("summary", {})
    if not isinstance(account_summary, dict):
        account_summary = {}

    operator_summary = OperatorSummaryReport(
        config=context.config,
        usage_ledger=context.usage_ledger,
    ).render_slack()
    detail_parts = [
        operator_summary,
        "",
        f"tick={context.tick_id}",
        f"started={context.started_at.isoformat(timespec='seconds')}",
        (
            f"runtime={getattr(context.config, 'centaur_mode', '-')}/"
            f"{getattr(context.config, 'centaur_environment', '-')}"
        ),
        (
            f"market={market_gate.get('reason', '-')}"
            f" equity_ready={bool(market_gate.get('equity_scan_ready'))}"
            f" crypto_ready={bool(market_gate.get('crypto_scan_ready'))}"
        ),
        (
            f"cfo={risk_cfo.get('decision', '-')}"
            f" reason={risk_cfo.get('reason', '-')}"
        ),
        (
            f"orders_submitted={int(execution.get('orders_submitted', 0) or 0)}"
            f" status={execution.get('execution_status', '-')}"
        ),
        (
            f"positions={int(risk_cfo.get('open_positions', 0) or 0)}"
            f" open_orders={int(risk_cfo.get('open_orders', 0) or 0)}"
            f" slots_free={int(risk_cfo.get('available_slots', 0) or 0)}"
        ),
        (
            f"protection={protection.get('system_status', '-')}"
            f" drawdown=${_fmt_optional_float(protection.get('equity_drawdown_usd'))}"
            f"/${_fmt_optional_float(protection.get('max_daily_drawdown_usd'))}"
        ),
        (
            f"paper_equity=${_fmt_optional_float(account_summary.get('equity'))}"
            f" open_pl=${_fmt_optional_float(account_summary.get('open_position_unrealized_pl'))}"
        ),
    ]
    autonomous = dict(context.state.get("autonomous_learning", {}) or {})
    if autonomous:
        detail_parts.append(
            "research_loop"
            f" exhausted={autonomous.get('variant_research_previous_identity_exhausted', '-') or '-'}"
            f" next={autonomous.get('variant_research_next_identity_selected', '-') or '-'}"
            f" ran={autonomous.get('variant_research_next_identity_ran', '-') or '-'}"
            f" promoted={autonomous.get('variant_research_follow_up_promotion_happened', '-') or '-'}"
            " paper_exact_variant="
            f"{autonomous.get('variant_research_follow_up_paper_execution_has_enabled_exact_variant', '-') or '-'}"
        )
    detail_parts.extend(
        [
        (
            "If this hourly status stops arriving, check the Centaur scheduler "
            "before trusting dashboard freshness."
        ),
        ]
    )
    return {
        "level": "info",
        "event_key": "centaur_hourly_status",
        "summary": "Centaur hourly status",
        "detail": " | ".join(detail_parts),
        "dedupe_minutes": interval_minutes,
    }

def _format_slack_alert(alert: dict[str, Any]) -> str:
    level = str(alert.get("level", "info")).upper()
    summary = str(alert.get("summary", "")).strip() or "Centaur alert"
    detail = str(alert.get("detail", "")).strip()
    if detail:
        return f"[Project Centaur] {level}: {summary}\n{detail}"
    return f"[Project Centaur] {level}: {summary}"

def _promotion_supports_paper_approval_alert(*, promotion: dict[str, Any] | None) -> bool:
    if not isinstance(promotion, dict) or not promotion:
        return False
    return str(promotion.get("stage", "") or "").strip() == "paper_candidate"

def _safe_alert_strategy_profile(
    *,
    strategy_id: str,
    profile_id: str,
    promotions_by_strategy: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[str, str]:
    normalized_strategy_id = str(strategy_id or "").strip()
    normalized_profile_id = str(profile_id or "").strip()
    if normalized_strategy_id and normalized_profile_id:
        return normalized_strategy_id, normalized_profile_id
    if not normalized_strategy_id or not isinstance(promotions_by_strategy, dict):
        return normalized_strategy_id, normalized_profile_id
    matches = [
        item
        for item in promotions_by_strategy.get(normalized_strategy_id, [])
        if str(item.get("profile_id", "") or "").strip()
    ]
    if len(matches) != 1:
        return normalized_strategy_id, normalized_profile_id
    return normalized_strategy_id, str(matches[0].get("profile_id", "") or "").strip()

def _resolve_stale_paper_approval_alerts(context: TickContext) -> None:
    list_open = getattr(context.usage_ledger, "list_open_attention_alerts", None)
    resolve = getattr(context.usage_ledger, "resolve_attention_alert", None)
    get_promotion = getattr(context.usage_ledger, "get_strategy_promotion", None)
    if not callable(list_open) or not callable(resolve):
        return
    for alert in list_open(limit=200) or []:
        if not isinstance(alert, dict):
            continue
        event_type = str(alert.get("event_type", "") or "")
        if event_type not in {"paper_approval_missing", "paper_candidate"}:
            continue
        event_id = str(alert.get("event_id", "") or "").strip()
        if not event_id:
            continue
        strategy_id = str(alert.get("strategy_id", "") or "").strip()
        profile_id = str(alert.get("profile_id", "") or "").strip()
        if not profile_id:
            resolve(
                event_id=event_id,
                status="resolved",
                reason="stale_or_invalid_paper_approval_alert_missing_profile_id",
            )
            continue
        promotion = None
        if callable(get_promotion):
            promotion = get_promotion(strategy_id=strategy_id, profile_id=profile_id)
        if _promotion_supports_paper_approval_alert(promotion=promotion):
            continue
        current_stage = str((promotion or {}).get("stage", "") or "missing_promotion")
        resolve(
            event_id=event_id,
            status="resolved",
            reason=f"stale_paper_approval_alert_current_stage={current_stage}",
        )

def _sync_attention_alerts(context: TickContext) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    _resolve_stale_paper_approval_alerts(context)
    risk_cfo = context.state.get("risk_cfo", {})
    if isinstance(risk_cfo, dict):
        for item in risk_cfo.get("rejected_candidates", []) or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("reason", "")) == "paper_promotion_required":
                strategy_id = str(item.get("strategy_id", "") or "")
                profile_id = str(item.get("profile_id", "") or "")
                if not profile_id:
                    alerts.append(
                        _create_attention_alert(
                            usage_ledger=context.usage_ledger,
                            now=context.started_at,
                            event_id=_build_attention_event_id(
                                event_type="paper_approval_invalid",
                                strategy_id=strategy_id,
                            ),
                            severity="warning",
                            event_type="paper_approval_invalid",
                            title="Broker paper block event missing profile_id",
                            message=(
                                f"{strategy_id or 'unknown_strategy'} was blocked from broker paper "
                                "execution, but the block event omitted profile_id."
                            ),
                            evidence_summary={
                                "stage": "invalid_broker_paper_block",
                                "open_reason": "Broker paper block event is missing profile_id.",
                            },
                            recommended_action=(
                                "Inspect the broker-paper block source and repair the missing "
                                "strategy/profile identity before reviewing approval state."
                            ),
                            requires_attention=True,
                            strategy_id=strategy_id,
                            profile_id="",
                            approval_request_id_value="",
                            source="real_heartbeat",
                        )
                    )
                    break
                promotion = context.usage_ledger.get_strategy_promotion(
                    strategy_id=strategy_id,
                    profile_id=profile_id,
                )
                if not _promotion_supports_paper_approval_alert(promotion=promotion):
                    break
                approval_id = _approval_request_id(
                    strategy_id=strategy_id,
                    profile_id=profile_id,
                )
                alerts.append(
                    _create_attention_alert(
                        usage_ledger=context.usage_ledger,
                        now=context.started_at,
                        event_id=_build_attention_event_id(
                            event_type="paper_approval_missing",
                            strategy_id=strategy_id,
                            profile_id=profile_id,
                            approval_id=approval_id,
                        ),
                        severity="warning",
                        event_type="paper_approval_missing",
                        title="Broker paper blocked by missing manual approval",
                        message=(
                            f"{strategy_id}/{profile_id} is blocked from broker paper execution "
                            "until manual approval exists."
                        ),
                        evidence_summary={
                            "stage": "paper_candidate",
                            "approval_command": (
                                "python main.py --promotion-approve-paper "
                                f"--strategy-id {strategy_id} --profile-id {profile_id} "
                                "--max-paper-notional 10 --max-open-trades 1 "
                                "--cooldown-minutes 60 --confirm-promotion-approval"
                            ),
                            "reject_command": (
                                "python main.py --promotion-reject "
                                f"--strategy-id {strategy_id} --profile-id {profile_id} "
                                '--reason "manual review rejected"'
                            ),
                        },
                        recommended_action="Approve or reject this request.",
                        requires_attention=True,
                        strategy_id=strategy_id,
                        profile_id=profile_id,
                        approval_request_id_value=approval_id,
                        source="real_heartbeat",
                    )
                )
                break
    live_risk = context.state.get("live_risk_cfo", {})
    if isinstance(live_risk, dict):
        live_reason = str(live_risk.get("reason", "") or "")
        if live_reason in {
            "live_execution_disabled",
            "live_kill_switch_on",
            "activation_ack_missing",
        } and int(live_risk.get("watch_candidates", 0) or 0) > 0:
            promotions_by_strategy: dict[str, list[dict[str, Any]]] = {}
            list_promotions = getattr(context.usage_ledger, "list_strategy_promotions", None)
            if callable(list_promotions):
                for promotion in list_promotions() or []:
                    if not isinstance(promotion, dict):
                        continue
                    strategy_id = str(promotion.get("strategy_id", "") or "").strip()
                    if not strategy_id:
                        continue
                    promotions_by_strategy.setdefault(strategy_id, []).append(promotion)
            live_rejected = list(live_risk.get("rejected_candidates", []) or [])
            live_candidate = live_rejected[0] if live_rejected and isinstance(live_rejected[0], dict) else {}
            strategy_id, profile_id = _safe_alert_strategy_profile(
                strategy_id=str(live_candidate.get("strategy_id", "") or ""),
                profile_id=str(live_candidate.get("profile_id", "") or ""),
                promotions_by_strategy=promotions_by_strategy,
            )
            if not profile_id:
                alerts.append(
                    _create_attention_alert(
                        usage_ledger=context.usage_ledger,
                        now=context.started_at,
                        event_id=_build_attention_event_id(
                            event_type="live_execution_requested_while_disabled_invalid",
                            strategy_id=strategy_id,
                        ),
                        severity="warning",
                        event_type="live_execution_requested_while_disabled_invalid",
                        title="Live execution block event missing strategy/profile identity",
                        message=(
                            "Live proposals were present while live execution was disabled, "
                            "but the blocking event could not be mapped to a valid strategy/profile."
                        ),
                        evidence_summary={
                            "stage": "live_blocked_invalid_identity",
                            "reason": live_reason,
                            "open_reason": (
                                "Live execution remained disabled, and the alert was downgraded "
                                "to diagnostic because no safe strategy/profile mapping was available."
                            ),
                        },
                        recommended_action=(
                            "Inspect the live request source and rejected candidate payload so future "
                            "disabled-live alerts can include a valid strategy/profile identity."
                        ),
                        requires_attention=False,
                        strategy_id=strategy_id,
                        profile_id="",
                        source="real_heartbeat",
                    )
                )
                return alerts
            alerts.append(
                _create_attention_alert(
                    usage_ledger=context.usage_ledger,
                    now=context.started_at,
                    event_id=_build_attention_event_id(
                        event_type="live_execution_requested_while_disabled",
                        strategy_id=strategy_id,
                        profile_id=profile_id,
                    ),
                    severity="critical",
                    event_type="live_execution_requested_while_disabled",
                    title="Live execution requested while disabled",
                    message=(
                        "Live proposals were present, but live execution remains disabled. "
                        "No live trading was enabled."
                    ),
                    evidence_summary={"stage": "live_blocked", "reason": live_reason},
                    recommended_action="Review live request source; keep live disabled unless explicitly approved.",
                    requires_attention=True,
                    strategy_id=strategy_id,
                    profile_id=profile_id,
                    source="real_heartbeat",
                )
            )
    return alerts

def _live_alpaca_pdt_basis_equity(context: TickContext) -> float | None:
    account_state = context.state.get("alpaca_live_account", {})
    if not isinstance(account_state, dict):
        return None
    raw_account = account_state.get("raw", {})
    summary = account_state.get("summary", {})
    if not isinstance(raw_account, dict):
        raw_account = {}
    if not isinstance(summary, dict):
        summary = {}
    return (
        _as_float(raw_account.get("last_equity"))
        or _as_float(summary.get("last_equity"))
        or _as_float(raw_account.get("equity"))
        or _as_float(summary.get("equity"))
    )

def _alert_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:80] or "alert"

def _fmt_optional_float(value: Any, *, decimals: int = 2) -> str:
    number = _as_float(value)
    if number is None:
        return "-"
    return f"{number:.{decimals}f}"

def _parse_iso_date(value: Any) -> date | None:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return date.fromisoformat(text)
    except ValueError:
        return None

def _build_paper_trade_approval(
    *,
    context: TickContext,
    proposal: dict[str, Any],
    tick_id: str,
    config: Any,
    market_gate: dict[str, Any],
    position_symbols: set[str],
    open_order_symbols: set[str],
    broker_id: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Convert one shadow proposal into an auditable paper approval or veto.

    The returned approval carries the broker id, fixed notional, entry/exit plan,
    and order request that will be persisted if submitted. Rejections are kept as
    structured reasons so status can explain why a signal did not become a trade.
    """
    symbol = str(proposal.get("symbol", "")).upper()
    strategy_id = str(proposal.get("strategy_id", ""))
    asset_class = str(proposal.get("asset_class", "")).lower()
    direction = str(proposal.get("direction", "long")).lower()
    entry_price = _as_float(proposal.get("entry_price"))
    stop_loss_price = _as_float(proposal.get("stop_loss_price"))
    target_price = _as_float(proposal.get("target_price"))
    broker_id = (
        str(broker_id or "").strip().lower()
        or _paper_execution_broker_id_for_asset_class(
            config=config,
            asset_class=asset_class,
        )
    )

    if not symbol:
        return None, {"symbol": "", "strategy_id": strategy_id, "reason": "missing_symbol"}
    if asset_class not in {"equity", "crypto"}:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "unsupported_asset_class"}
    if config.paper_execution_equity_only and asset_class != "equity":
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "non_equity_blocked"}
    if (
        asset_class == "equity"
        and config.paper_execution_require_market_open
        and not _broker_equity_market_open(
            market_gate=market_gate,
            broker_id=broker_id,
        )
    ):
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": _broker_equity_market_reason(
                market_gate=market_gate,
                broker_id=broker_id,
            ),
        }
    if asset_class == "equity" and _equity_entry_cutoff_active(
        config,
        context.started_at,
        next_close=_broker_equity_next_close(
            market_gate=market_gate,
            broker_id=broker_id,
        ),
    ):
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": "equity_entry_cutoff_no_overnight_carry",
        }
    if asset_class == "crypto" and not bool(market_gate.get("crypto_scan_ready")):
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "crypto_unavailable"}
    if direction != "long":
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "direction_not_supported"}
    if symbol in position_symbols:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "position_already_open"}
    if symbol in open_order_symbols:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "order_already_open"}
    if entry_price is None or entry_price <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_entry_price"}
    if stop_loss_price is None or stop_loss_price <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_stop_loss"}
    if target_price is None or target_price <= entry_price:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_target_price"}
    enabled_variant = _enabled_paper_variant(
        context,
        strategy_id=strategy_id,
        profile_id=str(proposal.get("profile_id", "")),
        proposal_variant_id=str(proposal.get("variant_id", "") or ""),
    )
    paper_contract = _paper_contract_for_enabled_variant(context, enabled_variant)
    paper_contract_loaded = str(paper_contract.get("paper_contract_loaded", "no")) == "yes"
    paper_contract_matches = str(paper_contract.get("paper_would_execute_exact_same_rules", "no")) == "yes"
    paper_contract_blockers = list(paper_contract.get("paper_contract_match_blockers", []) or [])
    if paper_contract_loaded and paper_contract_matches:
        contract_stop = contract_stop_price(entry_price=entry_price, contract=paper_contract)
        contract_target = contract_target_price(entry_price=entry_price, contract=paper_contract)
        if contract_stop is None or contract_stop <= 0:
            return None, {
                "symbol": symbol,
                "strategy_id": strategy_id,
                "reason": "paper_execution_contract_unresolved",
                "contract_blockers": ["paper_stop_loss_price_unresolved"],
            }
        if contract_target is None or contract_target <= entry_price:
            return None, {
                "symbol": symbol,
                "strategy_id": strategy_id,
                "reason": "paper_execution_contract_unresolved",
                "contract_blockers": ["paper_target_price_unresolved"],
            }
        stop_loss_price = contract_stop
        target_price = contract_target
        proposal = {
            **proposal,
            "stop_loss_price": stop_loss_price,
            "target_price": target_price,
            "risk_pct": round(float(paper_contract["paper_stop_loss_pct"]) * 100.0, 6),
            "target_return_pct": round(float(paper_contract["paper_target_pct"]) * 100.0, 6),
            "holding_window_code": f"{int(paper_contract['paper_holding_window_minutes'])}m",
            "holding_window_minutes": int(paper_contract["paper_holding_window_minutes"]),
            "managed_exit_policy": paper_contract["paper_managed_exit_policy"],
            "profit_exit_window_minutes": int(paper_contract["paper_profit_exit_window_minutes"] or 0),
            "max_hold_window_minutes": int(paper_contract["paper_max_hold_window_minutes"] or 0),
        }
    projected_gain_pct = (target_price - entry_price) / entry_price
    # Exact replay-contract variants use their frozen replay target as the
    # candidate-specific gain gate; otherwise a global paper floor would silently
    # block or reshape the candidate that was reviewed for manual approval.
    min_projected_gain_pct = (
        float(paper_contract["paper_target_pct"])
        if paper_contract_loaded and paper_contract_matches
        else _paper_min_projected_gain_pct(config, asset_class)
    )
    if projected_gain_pct + 0.000000001 < min_projected_gain_pct:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "reason": "projected_gain_too_thin",
        }

    get_strategy_promotion = getattr(context.usage_ledger, "get_strategy_promotion", None)
    promotion: dict[str, Any] | None = None
    if callable(get_strategy_promotion):
        raw_promotion = get_strategy_promotion(
            strategy_id=strategy_id,
            profile_id=str(proposal.get("profile_id", "")),
        )
        if isinstance(raw_promotion, dict):
            promotion = raw_promotion
    if not promotion or not bool(promotion.get("paper_approved")):
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "profile_id": str(proposal.get("profile_id", "")),
            "broker_id": broker_id,
            "reason": "paper_promotion_required",
        }

    if enabled_variant is None:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "reason": "paper_variant_not_enabled",
        }
    if not paper_contract_loaded or not paper_contract_matches:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "profile_id": str(proposal.get("profile_id", "")),
            "variant_id": str(enabled_variant.get("variant_id", "") or ""),
            "reason": "paper_execution_contract_unresolved",
            "contract_blockers": paper_contract_blockers
            or list(paper_contract.get("paper_contract_blockers", []) or [])
            or list(paper_contract.get("replay_contract_blockers", []) or []),
        }
    notional_usd = _notional_usd_for_broker(context, broker_id)
    if notional_usd <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "qty_too_small"}
    max_paper_notional_usd = float(promotion.get("max_paper_notional_usd", 0.0) or 0.0)
    if max_paper_notional_usd > 0 and notional_usd > max_paper_notional_usd:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "profile_id": str(proposal.get("profile_id", "")),
            "broker_id": broker_id,
            "reason": "promotion_notional_cap_exceeded",
        }

    recent_strategy_orders = [
        item
        for item in context.usage_ledger.list_recent_paper_trade_orders(limit=250)
        if str(item.get("strategy_id", "")) == strategy_id
        and str(item.get("profile_id", "")) == str(proposal.get("profile_id", ""))
        and str(item.get("broker_id", "")).strip().lower() == broker_id
    ]
    latest_submitted_at = None
    active_order_like_count = 0
    for item in recent_strategy_orders:
        status = str(item.get("status", "") or "").strip().lower()
        side = str(item.get("side", "buy") or "buy").strip().lower()
        submitted_at = _coerce_datetime(item.get("submitted_at")) or _coerce_datetime(
            item.get("captured_at")
        )
        if latest_submitted_at is None or (
            submitted_at is not None and submitted_at > latest_submitted_at
        ):
            latest_submitted_at = submitted_at
        if side == "buy" and status not in {"canceled", "cancelled", "rejected"}:
            active_order_like_count += 1
    cooldown_minutes = int(promotion.get("cooldown_minutes", 0) or 0)
    if cooldown_minutes > 0 and latest_submitted_at is not None:
        minutes_since_last = (context.started_at - latest_submitted_at).total_seconds() / 60.0
        if minutes_since_last < cooldown_minutes:
            return None, {
                "symbol": symbol,
                "strategy_id": strategy_id,
                "reason": "promotion_cooldown_active",
            }
    max_open_trades = int(promotion.get("max_open_trades", 0) or 0)
    if max_open_trades > 0 and active_order_like_count >= max_open_trades:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "reason": "promotion_max_open_trades_reached",
        }

    try:
        adapter = get_execution_adapter(context, broker_id)
    except ExecutionAdapterError:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": "broker_unavailable",
        }

    broker_rejection = adapter.validate_entry_constraints(
        context=context,
        proposal=proposal,
        notional_usd=notional_usd,
        usd_to_gbp=_as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp")),
    )
    if broker_rejection is not None:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": broker_rejection,
        }

    client_order_id = _build_client_order_id(
        tick_id=tick_id,
        symbol=symbol,
        strategy_id=strategy_id,
        lane=broker_id,
    )
    try:
        order_request = adapter.build_entry_order_request(
            context=context,
            proposal=proposal,
            client_order_id=client_order_id,
            notional_usd=notional_usd,
            limit_buffer_bps=_paper_limit_buffer_bps(config, asset_class),
            usd_to_gbp=_as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp")),
        )
    except ExecutionAdapterError:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": "broker_order_build_failed",
        }
    return (
        {
            "broker_id": broker_id,
            "proposal_id": str(proposal.get("proposal_id", "")),
            "strategy_id": strategy_id,
            "strategy_family": str(proposal.get("strategy_family", "")),
            "profile_id": str(proposal.get("profile_id", "")),
            "source": str(proposal.get("source", "")),
            "symbol": symbol,
            "asset_class": asset_class,
            "notional_usd": notional_usd,
            "client_order_id": client_order_id,
            "entry_price": entry_price,
            "stop_loss_price": stop_loss_price,
            "target_price": target_price,
            "projected_gain_pct": round(projected_gain_pct, 6),
            "variant_id": str(enabled_variant.get("variant_id", "") or str(proposal.get("variant_id", "") or "")),
            "execution_contract_policy": paper_contract.get("execution_contract_policy", ""),
            "replay_stop_loss_pct": paper_contract.get("replay_stop_loss_pct"),
            "replay_target_pct": paper_contract.get("replay_target_pct"),
            "replay_target_multiple": paper_contract.get("replay_target_multiple"),
            "replay_holding_window_minutes": paper_contract.get("replay_holding_window_minutes"),
            "paper_stop_loss_pct": paper_contract.get("paper_stop_loss_pct"),
            "paper_target_pct": paper_contract.get("paper_target_pct"),
            "paper_target_multiple": paper_contract.get("paper_target_multiple"),
            "paper_holding_window_minutes": paper_contract.get("paper_holding_window_minutes"),
            "execution_mode": "paper",
            "mode": "paper",
            "timeframe": str(proposal.get("timeframe", "") or enabled_variant.get("timeframe", "") or ""),
            "holding_window_code": (
                f"{int(paper_contract['paper_holding_window_minutes'])}m"
                if paper_contract_loaded and paper_contract_matches
                else _paper_exit_policy_holding_window_code(
                    strategy_id=strategy_id,
                    proposal=proposal,
                )
            ),
            "holding_window_minutes": (
                int(paper_contract["paper_holding_window_minutes"])
                if paper_contract_loaded and paper_contract_matches
                else _paper_exit_policy_holding_window_minutes(
                    strategy_id=strategy_id,
                    proposal=proposal,
                )
            ),
            "managed_exit_policy": (
                str(paper_contract["paper_managed_exit_policy"])
                if paper_contract_loaded and paper_contract_matches
                else _paper_managed_exit_policy(strategy_id=strategy_id)
            ),
            "profit_exit_window_minutes": (
                int(paper_contract["paper_profit_exit_window_minutes"] or 0)
                if paper_contract_loaded and paper_contract_matches
                else _paper_profit_exit_window_minutes(
                    strategy_id=strategy_id,
                )
            ),
            "max_hold_window_minutes": (
                int(paper_contract["paper_max_hold_window_minutes"] or 0)
                if paper_contract_loaded and paper_contract_matches
                else _paper_max_hold_window_minutes(
                    strategy_id=strategy_id,
                    proposal=proposal,
                )
            ),
            "profit_capture_pct": paper_contract.get("paper_profit_capture_pct")
            if paper_contract_loaded and paper_contract_matches
            else getattr(config, "paper_execution_profit_capture_pct", None),
            "order_request": order_request,
        },
        None,
    )

def _broker_equity_market_state(
    *,
    market_gate: dict[str, Any],
    broker_id: str | None,
) -> dict[str, Any]:
    normalized = str(broker_id or "").strip().lower()
    broker_markets = market_gate.get("broker_equity_markets", {})
    if isinstance(broker_markets, dict):
        broker_state = broker_markets.get(normalized)
        if isinstance(broker_state, dict):
            return broker_state
    return {
        "market_open": bool(market_gate.get("market_open")),
        "reason": market_gate.get("equity_reason") or market_gate.get("reason") or "market_closed",
        "next_close": market_gate.get("next_close"),
    }

def _broker_equity_market_open(
    *,
    market_gate: dict[str, Any],
    broker_id: str | None,
) -> bool:
    return bool(
        _broker_equity_market_state(
            market_gate=market_gate,
            broker_id=broker_id,
        ).get("market_open")
    )

def _broker_equity_market_reason(
    *,
    market_gate: dict[str, Any],
    broker_id: str | None,
) -> str:
    reason = str(
        _broker_equity_market_state(
            market_gate=market_gate,
            broker_id=broker_id,
        ).get("reason")
        or "market_closed"
    ).strip()
    return reason or "market_closed"

def _broker_equity_next_close(
    *,
    market_gate: dict[str, Any],
    broker_id: str | None,
) -> Any:
    return _broker_equity_market_state(
        market_gate=market_gate,
        broker_id=broker_id,
    ).get("next_close")

def _build_live_trade_approval(
    *,
    context: TickContext,
    proposal: dict[str, Any],
    tick_id: str,
    config: Any,
    market_gate: dict[str, Any],
    position_symbols: set[str],
    open_order_symbols: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Apply live-lane entry checks from shared proposals and `LIVE_*` dials.

    Live approvals use the shared strategy evidence stream but are governed by
    the live broker, live daily protection, activation acknowledgement, account
    readiness, configured live dials, and final router guard. This helper only
    builds a candidate request after those capital-preservation assumptions are
    still true.
    """
    symbol = str(proposal.get("symbol", "")).upper()
    strategy_id = str(proposal.get("strategy_id", ""))
    asset_class = str(proposal.get("asset_class", "")).lower()
    direction = str(proposal.get("direction", "long")).lower()
    entry_price = _as_float(proposal.get("entry_price"))
    stop_loss_price = _as_float(proposal.get("stop_loss_price"))
    target_price = _as_float(proposal.get("target_price"))

    if not symbol:
        return None, {"symbol": "", "strategy_id": strategy_id, "reason": "missing_symbol"}
    if asset_class not in {"equity", "crypto"}:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "unsupported_asset_class"}
    broker_id = _live_execution_broker_id_for_asset_class(
        config=config,
        asset_class=asset_class,
    )
    if config.live_execution_equity_only and asset_class != "equity":
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "non_equity_blocked_live"}
    if (
        asset_class == "equity"
        and config.live_execution_require_market_open
        and not bool(market_gate.get("market_open"))
    ):
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "market_closed"}
    pdt_rejection = _live_equity_pdt_entry_rejection(
        context=context,
        broker_id=broker_id,
        asset_class=asset_class,
    )
    if pdt_rejection is not None:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": pdt_rejection,
        }
    if asset_class == "equity" and _equity_entry_cutoff_active(
        config,
        context.started_at,
        next_close=market_gate.get("next_close"),
    ):
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "reason": "equity_entry_cutoff_no_overnight_carry_live",
        }
    if asset_class == "crypto" and not bool(market_gate.get("crypto_scan_ready")):
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "crypto_unavailable"}
    if direction != "long":
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "direction_not_supported"}
    if symbol in position_symbols:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "position_already_open_live"}
    if symbol in open_order_symbols:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "order_already_open_live"}
    if entry_price is None or entry_price <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_entry_price"}
    if stop_loss_price is None or stop_loss_price <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_stop_loss"}
    if target_price is None or target_price <= entry_price:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "invalid_target_price"}
    projected_gain_pct = (target_price - entry_price) / entry_price
    min_projected_gain_pct = _live_min_projected_gain_pct(config, asset_class)
    if projected_gain_pct < min_projected_gain_pct:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "reason": "projected_gain_too_thin_live",
        }

    notional_usd = round(float(config.live_execution_default_notional_usd), 2)
    if notional_usd <= 0:
        return None, {"symbol": symbol, "strategy_id": strategy_id, "reason": "qty_too_small"}

    try:
        adapter = get_execution_adapter(context, broker_id)
    except ExecutionAdapterError:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": "broker_unavailable",
        }

    broker_rejection = adapter.validate_entry_constraints(
        context=context,
        proposal=proposal,
        notional_usd=notional_usd,
        usd_to_gbp=_as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp")),
    )
    if broker_rejection is not None:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": broker_rejection,
        }

    client_order_id = _build_client_order_id(
        tick_id=tick_id,
        symbol=symbol,
        strategy_id=strategy_id,
        lane="live",
    )
    try:
        order_request = adapter.build_entry_order_request(
            context=context,
            proposal=proposal,
            client_order_id=client_order_id,
            notional_usd=notional_usd,
            limit_buffer_bps=_live_limit_buffer_bps(config, asset_class),
            usd_to_gbp=_as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp")),
        )
    except ExecutionAdapterError:
        return None, {
            "symbol": symbol,
            "strategy_id": strategy_id,
            "broker_id": broker_id,
            "reason": "broker_order_build_failed",
        }
    return (
        {
            "broker_id": broker_id,
            "proposal_id": str(proposal.get("proposal_id", "")),
            "strategy_id": strategy_id,
            "strategy_family": str(proposal.get("strategy_family", "")),
            "profile_id": str(proposal.get("profile_id", "")),
            "source": str(proposal.get("source", "")),
            "symbol": symbol,
            "asset_class": asset_class,
            "notional_usd": notional_usd,
            "client_order_id": client_order_id,
            "entry_price": entry_price,
            "stop_loss_price": stop_loss_price,
            "target_price": target_price,
            "projected_gain_pct": round(projected_gain_pct, 6),
            "holding_window_code": _paper_exit_policy_holding_window_code(
                strategy_id=strategy_id,
                proposal=proposal,
            ),
            "holding_window_minutes": _paper_exit_policy_holding_window_minutes(
                strategy_id=strategy_id,
                proposal=proposal,
            ),
            "managed_exit_policy": _paper_managed_exit_policy(strategy_id=strategy_id),
            "profit_exit_window_minutes": _paper_profit_exit_window_minutes(
                strategy_id=strategy_id,
            ),
            "max_hold_window_minutes": _paper_max_hold_window_minutes(
                strategy_id=strategy_id,
                proposal=proposal,
            ),
            "order_request": order_request,
        },
        None,
    )

def _paper_execution_status(*, submitted_count: int, error_count: int) -> str:
    if submitted_count and error_count:
        return "partial"
    if submitted_count:
        return "submitted"
    if error_count:
        return "error"
    return "idle"

def _build_client_order_id(
    *,
    tick_id: str,
    symbol: str,
    strategy_id: str,
    lane: str = "paper",
) -> str:
    lane_part = re.sub(r"[^a-z0-9]+", "", lane.lower())[:5]
    symbol_part = re.sub(r"[^a-z0-9]+", "", symbol.lower())[:8]
    strategy_part = re.sub(r"[^a-z0-9]+", "", strategy_id.lower())[:12]
    return f"centaur-{lane_part}-{tick_id[-6:]}-{symbol_part}-{strategy_part}"[:48]

def _live_equity_pdt_entry_rejection(
    *,
    context: TickContext,
    broker_id: str,
    asset_class: str,
) -> str | None:
    """Fail closed before live equity entries that may become broker-blocked exits.

    Alpaca Live can reject same-day equity exits under pattern-day-trading
    protection when prior closing equity is below the regulatory threshold.
    Centaur's live lane must not enter an equity position unless it can
    prove the account is above that threshold; existing exits still route so the
    operator can reduce exposure whenever the broker permits it.
    """
    if str(asset_class).strip().lower() != "equity":
        return None
    if str(broker_id).strip().lower() != "alpaca_live":
        return None

    account_state = context.state.get("alpaca_live_account", {})
    if not isinstance(account_state, dict):
        return "pdt_equity_status_unknown_live"
    raw_account = account_state.get("raw", {})
    summary = account_state.get("summary", {})
    if not isinstance(raw_account, dict):
        raw_account = {}
    if not isinstance(summary, dict):
        summary = {}

    pdt_basis_equity = (
        _as_float(raw_account.get("last_equity"))
        or _as_float(summary.get("last_equity"))
        or _as_float(raw_account.get("equity"))
        or _as_float(summary.get("equity"))
    )
    if pdt_basis_equity is None:
        return "pdt_equity_status_unknown_live"
    if pdt_basis_equity < ALPACA_PDT_MIN_EQUITY_USD:
        return "pdt_equity_entry_blocked_live"
    return None

def _paper_execution_broker_id_for_asset_class(*, config: Any, asset_class: str) -> str:
    normalized = str(asset_class or "").strip().lower()
    if normalized == "crypto":
        return str(config.paper_execution_crypto_broker_id or "alpaca_paper").strip().lower()
    return str(config.paper_execution_equity_broker_id or "alpaca_paper").strip().lower()

def _paper_execution_broker_ids_for_asset_class(
    *,
    context: TickContext,
    asset_class: str,
) -> list[str]:
    config = context.config
    normalized = str(asset_class or "").strip().lower()
    primary = _paper_execution_broker_id_for_asset_class(
        config=config,
        asset_class=asset_class,
    )
    broker_ids = [primary] if primary else []
    if normalized == "equity" and _paper_trading212_enabled(context):
        broker_ids.append("trading212_paper")
    deduped: list[str] = []
    for broker_id in broker_ids:
        if broker_id and broker_id not in deduped:
            deduped.append(broker_id)
    return deduped

def _active_paper_broker_ids(context: TickContext) -> list[str]:
    broker_ids: list[str] = []
    for asset_class in ("equity", "crypto"):
        for broker_id in _paper_execution_broker_ids_for_asset_class(
            context=context,
            asset_class=asset_class,
        ):
            if broker_id not in broker_ids:
                broker_ids.append(broker_id)
    return broker_ids

def _paper_trading212_enabled(context: TickContext) -> bool:
    return bool(
        getattr(context.config, "trading212_paper_execution_enabled", True)
        and getattr(context.config, "trading212_paper_api_configured", False)
    )

def _live_execution_broker_id_for_asset_class(*, config: Any, asset_class: str) -> str:
    normalized = str(asset_class or "").strip().lower()
    if normalized == "crypto":
        return str(config.live_execution_crypto_broker_id or "alpaca_live").strip().lower()
    return str(config.live_execution_equity_broker_id or "alpaca_live").strip().lower()

def _earned_slot_policy(
    *,
    context: TickContext,
    broker_id: str,
    account_state_key: str,
    base_max_positions: int,
    slot_size_usd: float,
) -> dict[str, Any]:
    """Calculate dynamic slots from tracked P/L without changing order size.

    The earned-slot rule compounds capacity only in full fixed-notional units
    above the pre-first-order baseline. It never widens per-trade notional, and
    the returned values are recorded so slot changes are auditable.
    """
    base_slots = max(0, int(base_max_positions))
    slot_size = max(0.0, float(slot_size_usd or 0.0))
    account_state = context.state.get(account_state_key, {})
    summary = account_state.get("summary", {}) if isinstance(account_state, dict) else {}
    raw_account = account_state.get("raw", {}) if isinstance(account_state, dict) else {}
    current_equity = _as_float(summary.get("equity"))
    if current_equity is None:
        current_equity = _as_float(raw_account.get("equity"))

    baseline_equity: float | None = None
    tracking_started_at: datetime | None = None
    first_order = context.usage_ledger.get_first_paper_trade_order(broker_id=broker_id)
    if first_order is not None:
        started_at = first_order.get("submitted_at") or first_order.get("captured_at")
        if isinstance(started_at, datetime):
            tracking_started_at = started_at
            baseline_tick = context.usage_ledger.get_latest_tick_run_before(
                started_before=started_at
            )
            baseline_snapshot = (
                baseline_tick.get("state_snapshot_json", {})
                if isinstance(baseline_tick, dict)
                else {}
            )
            if isinstance(baseline_snapshot, dict):
                baseline_account_state = baseline_snapshot.get(account_state_key, {})
                if isinstance(baseline_account_state, dict):
                    baseline_summary = baseline_account_state.get("summary", {})
                    baseline_raw = baseline_account_state.get("raw", {})
                    if isinstance(baseline_summary, dict):
                        baseline_equity = _as_float(baseline_summary.get("equity"))
                    if baseline_equity is None and isinstance(baseline_raw, dict):
                        baseline_equity = _as_float(baseline_raw.get("last_equity"))
                    if baseline_equity is None and isinstance(baseline_raw, dict):
                        baseline_equity = _as_float(baseline_raw.get("equity"))

    total_pnl_usd = 0.0
    if baseline_equity is not None and current_equity is not None:
        total_pnl_usd = round(current_equity - baseline_equity, 6)
    earned_slots = int(max(total_pnl_usd, 0.0) // slot_size) if slot_size > 0 else 0
    return {
        "broker_id": broker_id,
        "base_max_open_positions": base_slots,
        "slot_size_usd": slot_size,
        "baseline_equity": baseline_equity,
        "current_equity": current_equity,
        "total_pnl_usd": total_pnl_usd,
        "earned_slots": earned_slots,
        "effective_max_open_positions": base_slots + earned_slots,
        "tracking_started_at": tracking_started_at,
    }

def _account_state_key_for_broker(broker_id: str) -> str:
    normalized = str(broker_id or "").strip().lower()
    if normalized == "alpaca_live":
        return "alpaca_live_account"
    if normalized == "alpaca_paper":
        return "alpaca_account"
    if normalized == "trading212_paper":
        return "trading212_paper_account"
    return f"{normalized}_account"

def _positions_state_key_for_broker(broker_id: str) -> str:
    normalized = str(broker_id or "").strip().lower()
    if normalized == "alpaca_live":
        return "alpaca_live_positions"
    if normalized == "alpaca_paper":
        return "alpaca_positions"
    return f"{normalized}_positions"

def _orders_state_key_for_broker(broker_id: str) -> str:
    normalized = str(broker_id or "").strip().lower()
    if normalized == "alpaca_live":
        return "alpaca_live_orders"
    if normalized == "alpaca_paper":
        return "alpaca_orders"
    return f"{normalized}_orders"

def _paper_protection_state_key_for_broker(broker_id: str) -> str:
    normalized = str(broker_id or "").strip().lower()
    if normalized == "alpaca_paper":
        return "daily_protection"
    return f"{normalized}_daily_protection"

def _slot_size_native_for_broker(context: TickContext, broker_id: str) -> float:
    slot_size_usd = float(context.config.paper_execution_default_notional_usd)
    if str(broker_id or "").strip().lower() == "trading212_paper":
        return float(
            getattr(
                context.config,
                "trading212_paper_default_notional_native",
                10.0,
            )
        )
    return slot_size_usd

def _position_symbol_for_broker(
    position: dict[str, Any],
    broker_id: str,
    *,
    config: Any | None = None,
) -> str:
    symbol = str(position.get("symbol") or "").strip().upper()
    if symbol:
        return symbol
    venue_symbol = str(position.get("ticker") or position.get("venue_symbol") or "").strip()
    instrument = position.get("instrument")
    if isinstance(instrument, dict) and not venue_symbol:
        venue_symbol = str(instrument.get("ticker") or "").strip()
    if str(broker_id or "").strip().lower() == "trading212_paper":
        configured_symbol = _trading212_config_symbol_from_ticker(config, venue_symbol)
        if configured_symbol:
            return configured_symbol
        return _trading212_symbol_from_ticker(venue_symbol)
    return _symbol_from_broker_payload({**position, "ticker": venue_symbol})

def _trading212_config_symbol_from_ticker(config: Any | None, ticker: str) -> str:
    normalized_ticker = str(ticker or "").strip().upper()
    if not normalized_ticker or config is None:
        return ""
    overrides = getattr(config, "trading212_paper_ticker_overrides", {}) or {}
    for symbol, venue_ticker in overrides.items():
        if str(venue_ticker or "").strip().upper() == normalized_ticker:
            return str(symbol or "").strip().upper()
    return ""

def _trading212_price_seed_symbols(config: Any) -> set[str]:
    configured = getattr(config, "trading212_paper_price_seed_symbols", None)
    if configured is None:
        configured = getattr(config, "trading212_paper_equity_symbols", ())
    return {str(symbol).strip().upper() for symbol in configured or () if str(symbol).strip()}

def _has_managed_entry_order(
    *,
    symbol: str,
    broker_id: str,
    orders: list[dict[str, Any]],
) -> bool:
    symbol_upper = str(symbol or "").strip().upper()
    symbol_key = _normalized_symbol_key(symbol_upper)
    broker_filter = str(broker_id or "").strip().lower()
    for order in orders:
        if broker_filter and str(order.get("broker_id", "")).strip().lower() != broker_filter:
            continue
        if str(order.get("side", "")).strip().lower() != "buy":
            continue
        order_symbol = str(order.get("symbol", "")).strip().upper()
        if order_symbol != symbol_upper and _normalized_symbol_key(order_symbol) != symbol_key:
            continue
        if _order_filled_qty(order) <= 0:
            continue
        if _order_has_managed_exit_plan(order):
            return True
    return False

def _is_trading212_price_seed_position(
    *,
    context: TickContext,
    position: dict[str, Any],
    broker_id: str,
    symbol: str,
    recent_orders: list[dict[str, Any]],
) -> bool:
    if str(broker_id or "").strip().lower() != "trading212_paper":
        return False
    symbol_upper = str(symbol or "").strip().upper()
    if not symbol_upper or symbol_upper not in _trading212_price_seed_symbols(context.config):
        return False
    quantity = _as_float(position.get("qty"))
    if quantity is None:
        quantity = _as_float(position.get("quantity"))
    if quantity is not None and quantity <= 0:
        return False
    # Seed positions are a Trading 212 API price-feed workaround. Once Centaur
    # has a filled managed buy for the same broker/symbol, the aggregated broker
    # position is managed normally and no longer exempt from exits or slot use.
    return not _has_managed_entry_order(
        symbol=symbol_upper,
        broker_id=broker_id,
        orders=recent_orders,
    )

def _paper_lane_position_state(
    context: TickContext,
    broker_id: str,
    *,
    recent_orders: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    state_key = _positions_state_key_for_broker(broker_id)
    positions_state = context.state.get(state_key, {})
    summary = positions_state.get("summary", {}) if isinstance(positions_state, dict) else {}
    raw_positions = positions_state.get("raw", []) if isinstance(positions_state, dict) else []
    normalized_broker = str(broker_id or "").strip().lower()
    orders = recent_orders if recent_orders is not None else []

    if normalized_broker != "trading212_paper" or not isinstance(raw_positions, list):
        symbols = {
            str(symbol).strip().upper()
            for symbol in summary.get("symbols", [])
            if str(symbol).strip()
        }
        return {
            "open_positions": int(summary.get("open_positions", 0) or 0),
            "symbols": symbols,
            "price_seed_positions": 0,
            "price_seed_symbols": set(),
        }

    managed_symbols: set[str] = set()
    seed_symbols: set[str] = set()
    open_positions = 0
    price_seed_positions = 0
    for position in raw_positions:
        if not isinstance(position, dict):
            continue
        symbol = _position_symbol_for_broker(
            position,
            normalized_broker,
            config=context.config,
        )
        if not symbol:
            continue
        symbol_upper = symbol.upper()
        if _is_trading212_price_seed_position(
            context=context,
            position=position,
            broker_id=normalized_broker,
            symbol=symbol_upper,
            recent_orders=orders,
        ):
            price_seed_positions += 1
            seed_symbols.add(symbol_upper)
            continue
        open_positions += 1
        managed_symbols.add(symbol_upper)

    return {
        "open_positions": open_positions,
        "symbols": managed_symbols,
        "price_seed_positions": price_seed_positions,
        "price_seed_symbols": seed_symbols,
    }

def _notional_usd_for_broker(context: TickContext, broker_id: str) -> float:
    if str(broker_id or "").strip().lower() == "trading212_paper":
        native_notional = float(
            getattr(
                context.config,
                "trading212_paper_default_notional_native",
                10.0,
            )
        )
        usd_to_gbp = _as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp"))
        if usd_to_gbp is not None and usd_to_gbp > 0:
            return round(native_notional / usd_to_gbp, 2)
    return round(float(context.config.paper_execution_default_notional_usd), 2)

def _native_equity_to_usd(
    value: float | None,
    *,
    currency: str,
    usd_to_gbp: float | None,
) -> float | None:
    if value is None:
        return None
    if str(currency or "").strip().upper() == "GBP":
        rate = float(usd_to_gbp or 0.0)
        if rate <= 0:
            return None
        return round(float(value) / rate, 6)
    return float(value)

def _build_trailing_drawdown_observation(
    *,
    context: TickContext,
    broker_id: str,
    account_state_key: str,
    session_open_at: datetime,
    threshold_usd: float,
    threshold_pct: float,
) -> dict[str, Any]:
    account_state = context.state.get(account_state_key, {})
    summary = account_state.get("summary", {}) if isinstance(account_state, dict) else {}
    raw_account = account_state.get("raw", {}) if isinstance(account_state, dict) else {}
    current_equity = _as_float(summary.get("equity"))
    if current_equity is None and isinstance(raw_account, dict):
        current_equity = _as_float(raw_account.get("equity"))
    high_water_row = context.usage_ledger.get_broker_account_high_water(
        broker_id=broker_id,
        since=session_open_at,
    )
    high_water_equity = (
        _as_float(high_water_row.get("equity")) if isinstance(high_water_row, dict) else None
    )
    if high_water_equity is None:
        high_water_equity = current_equity
    if current_equity is None or high_water_equity is None or high_water_equity <= 0:
        return {
            "broker_id": broker_id,
            "mode": "observe_only",
            "status": "unknown",
            "reason": "equity_unavailable",
            "threshold_usd": max(0.0, threshold_usd),
            "threshold_pct": max(0.0, threshold_pct),
            "would_block_new_entries": False,
            "affects_execution": False,
        }

    giveback_usd = round(max(0.0, high_water_equity - current_equity), 6)
    giveback_pct = round(giveback_usd / high_water_equity, 8)
    usd_triggered = threshold_usd > 0 and giveback_usd >= threshold_usd
    pct_triggered = threshold_pct > 0 and giveback_pct >= threshold_pct
    would_block = bool(usd_triggered or pct_triggered)
    action = "would_block_new_entries" if would_block else "would_allow_new_entries"
    observation = {
        "broker_id": broker_id,
        "mode": "observe_only",
        "status": "observed",
        "current_equity": current_equity,
        "high_water_equity": high_water_equity,
        "high_water_tick_id": (
            high_water_row.get("tick_id") if isinstance(high_water_row, dict) else None
        ),
        "high_water_at": (
            high_water_row.get("captured_at") if isinstance(high_water_row, dict) else None
        ),
        "giveback_usd": giveback_usd,
        "giveback_pct": giveback_pct,
        "threshold_usd": max(0.0, threshold_usd),
        "threshold_pct": max(0.0, threshold_pct),
        "would_block_new_entries": would_block,
        "would_trigger_usd": bool(usd_triggered),
        "would_trigger_pct": bool(pct_triggered),
        "hypothetical_action": action,
        "affects_execution": False,
    }
    return observation

def _as_float(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None

def _latest_bars_by_symbol(context: TickContext) -> dict[str, dict[str, Any]]:
    bars: dict[str, dict[str, Any]] = {}
    for state_key in (
        "market_data_latest_bars",
        "crypto_data_latest_bars",
        "trading212_data_latest_bars",
    ):
        raw = context.state.get(state_key, {}).get("raw", {})
        if isinstance(raw, dict):
            for symbol, bar in raw.items():
                if isinstance(symbol, str) and isinstance(bar, dict):
                    symbol_upper = symbol.upper()
                    bars[symbol_upper] = bar
                    bars[_normalized_symbol_key(symbol_upper)] = bar
    return bars

def _position_reference_latest_bar(
    *,
    position: dict[str, Any],
    as_of: datetime,
) -> dict[str, Any] | None:
    price = _as_float(position.get("current_price"))
    if price is None:
        market_value = _as_float(position.get("market_value"))
        qty = _as_float(position.get("qty"))
        if market_value is not None and qty is not None and qty > 0:
            price = market_value / qty
    if price is None:
        price = _as_float(position.get("avg_entry_price"))
    if price is None or price <= 0:
        return None
    return {
        "t": as_of.isoformat(),
        "l": price,
        "h": price,
        "c": price,
        "source_kind": "broker_position_data",
    }

def _normalized_symbol_key(symbol: str) -> str:
    return str(symbol or "").upper().replace("/", "").replace("-", "").strip()

def _centaur_symbol_from_venue_symbol(value: str) -> str:
    normalized = str(value or "").strip()
    upper = normalized.upper()
    if "_US_EQ" in upper:
        return upper.split("_US_EQ", 1)[0]
    if "_" in normalized:
        return normalized.split("_", 1)[0].upper()
    return upper

def _latest_raw_bars_by_key(context: TickContext) -> dict[tuple[str, str], dict[str, Any]]:
    bars: dict[tuple[str, str], dict[str, Any]] = {}
    source_map = {
        "market_data_latest_bars": "alpaca_market_data",
        "crypto_data_latest_bars": "alpaca_crypto_data",
        "trading212_data_latest_bars": "trading212_market_data",
    }
    for state_key, source in source_map.items():
        raw = context.state.get(state_key, {}).get("raw", {})
        if isinstance(raw, dict):
            for symbol, bar in raw.items():
                if isinstance(symbol, str) and isinstance(bar, dict):
                    bars[(source, symbol.upper())] = bar
    return bars

def _enrich_candidates_with_technicals(
    context: TickContext,
    *,
    candidates: list[dict[str, Any]],
    lookback_periods: int,
) -> list[dict[str, Any]]:
    raw_bars = _latest_raw_bars_by_key(context)
    enriched: list[dict[str, Any]] = []
    history_window_minutes = max(60, lookback_periods * 3)

    for candidate in candidates:
        source = str(candidate.get("source", "")).strip()
        symbol = str(candidate.get("symbol", "")).upper()
        if not source or not symbol:
            enriched.append(dict(candidate))
            continue

        end_at = _coerce_datetime(candidate.get("bar_timestamp")) or context.started_at
        start_at = end_at - timedelta(minutes=history_window_minutes)
        historical_rows = context.usage_ledger.get_market_bars_for_window(
            source=source,
            symbol=symbol,
            start_at=start_at,
            end_at=end_at,
        )
        live_bar = raw_bars.get((source, symbol))
        live_row = None
        if isinstance(live_bar, dict):
            live_row = build_live_bar_row(
                source=source,
                symbol=symbol,
                raw_bar=live_bar,
                close_price_gbp=_as_float(candidate.get("close_price_gbp")),
            )
        technical_rows = merge_bar_rows(
            historical_rows=historical_rows,
            live_row=live_row,
        )
        technical_context = compute_volatility_breakout_context(
            bars=technical_rows,
            lookback_periods=lookback_periods,
        )
        enriched.append(
            {
                **candidate,
                **technical_context,
            }
        )

    return enriched

def _find_most_protective_managed_entry_order(
    *,
    symbol: str,
    orders: list[dict[str, Any]],
    broker_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the safest still-open managed entry plan for an aggregated position.

    Alpaca aggregates same-symbol buys into one long position, but Centaur can
    enter that symbol more than once with different persisted stops. The exit
    manager sells the whole broker position, so it must use the highest
    still-open stop for capital preservation instead of simply using the latest
    entry plan and letting an older lot drift past its own stop.
    """
    symbol_upper = symbol.upper()
    symbol_key = _normalized_symbol_key(symbol_upper)
    broker_filter = str(broker_id or "").strip().lower()
    open_lots: list[dict[str, Any]] = []

    ordered = sorted(
        orders,
        key=lambda order: (
            _order_activity_timestamp(order),
            str(order.get("order_id") or order.get("id") or ""),
        ),
    )
    for order in ordered:
        order_symbol = str(order.get("symbol", "")).upper()
        if order_symbol != symbol_upper and _normalized_symbol_key(order_symbol) != symbol_key:
            continue
        if broker_filter and str(order.get("broker_id", "")).strip().lower() != broker_filter:
            continue
        side = str(order.get("side", "")).lower()
        if side not in {"buy", "sell"}:
            continue
        qty = _order_filled_qty(order)
        if qty <= 0:
            continue

        if side == "buy":
            open_lots.append(
                {
                    "qty": qty,
                    "order": order,
                    "managed": _order_has_managed_exit_plan(order),
                }
            )
            continue

        remaining = qty
        while remaining > 0 and open_lots:
            lot = open_lots[0]
            lot_qty = _as_float(lot.get("qty")) or 0.0
            if lot_qty <= 0:
                open_lots.pop(0)
                continue
            matched = min(lot_qty, remaining)
            lot["qty"] = lot_qty - matched
            remaining -= matched
            if (_as_float(lot.get("qty")) or 0.0) <= 0.000000001:
                open_lots.pop(0)

    managed_lots = [
        lot
        for lot in open_lots
        if lot.get("managed") and (_as_float(lot.get("qty")) or 0.0) > 0
    ]
    if not managed_lots:
        return None

    selected = max(
        managed_lots,
        key=lambda lot: (
            _managed_entry_stop_loss_price(lot.get("order", {})) or 0.0,
            _order_activity_timestamp(lot.get("order", {})),
        ),
    )
    selected_order = dict(selected.get("order", {}))
    if len(managed_lots) > 1:
        raw = selected_order.get("raw_json", {})
        if not isinstance(raw, dict):
            raw = {}
        raw = dict(raw)
        raw["managed_entry_selection"] = "most_protective_open_lot"
        raw["managed_open_lots_considered"] = len(managed_lots)
        raw["managed_selected_stop_loss_price"] = _managed_entry_stop_loss_price(
            selected_order
        )
        selected_order["raw_json"] = raw
    return selected_order

def _find_latest_managed_entry_order(
    *,
    symbol: str,
    orders: list[dict[str, Any]],
    broker_id: str | None = None,
) -> dict[str, Any] | None:
    return _find_most_protective_managed_entry_order(
        symbol=symbol,
        orders=orders,
        broker_id=broker_id,
    )

def _order_has_managed_exit_plan(order: dict[str, Any]) -> bool:
    raw = order.get("raw_json", {})
    if not isinstance(raw, dict):
        raw = {}
    has_planned_raw = any(
        value not in (None, "", 0, 0.0)
        for key in (
            "planned_stop_loss_price",
            "planned_take_profit_price",
            "planned_holding_window_minutes",
        )
        for value in (raw.get(key),)
    )
    has_persisted_plan = (
        order.get("stop_loss_price") not in (None, "", 0, 0.0)
        or order.get("take_profit_price") not in (None, "", 0, 0.0)
    )
    return has_planned_raw or has_persisted_plan

def _managed_entry_stop_loss_price(order: dict[str, Any]) -> float | None:
    raw = order.get("raw_json", {})
    if not isinstance(raw, dict):
        raw = {}
    return _as_float(
        raw.get("planned_stop_loss_price", order.get("stop_loss_price"))
    )

def _order_filled_qty(order: dict[str, Any]) -> float:
    filled_qty = _as_float(order.get("filled_qty"))
    if filled_qty is not None:
        return filled_qty
    filled_quantity = _as_float(order.get("filledQuantity"))
    if filled_quantity is not None:
        return filled_quantity
    status = str(order.get("status", "")).strip().lower()
    if status and status not in {"filled", "partially_filled"}:
        return 0.0
    return _as_float(order.get("qty")) or _as_float(order.get("quantity")) or 0.0

def _order_activity_timestamp(order: dict[str, Any]) -> float:
    activity_at = _coerce_datetime(
        order.get("submitted_at") or order.get("captured_at") or order.get("updated_at")
    )
    if activity_at is None:
        return 0.0
    try:
        return activity_at.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0

def _datetime_epoch(value: datetime | None) -> float | None:
    if value is None:
        return None
    try:
        return value.timestamp()
    except (OverflowError, OSError, ValueError):
        return None

def _bar_high_value(bar: dict[str, Any]) -> float | None:
    return (
        _as_float(bar.get("high_price"))
        or _as_float(bar.get("h"))
        or _as_float(bar.get("high"))
    )

def _bar_close_value(bar: dict[str, Any]) -> float | None:
    return (
        _as_float(bar.get("close_price"))
        or _as_float(bar.get("c"))
        or _as_float(bar.get("close"))
    )

def _bar_observed_at(bar: dict[str, Any]) -> datetime | None:
    return _coerce_datetime(
        bar.get("bar_timestamp")
        or bar.get("captured_at")
        or bar.get("timestamp")
        or bar.get("t")
    )

def _build_exit_quality_audit(
    *,
    entry_reference_price: float | None,
    exit_reference_price: float | None,
    latest_bar: dict[str, Any],
    bar_history: list[dict[str, Any]],
    entry_submitted_at: datetime | None,
    as_of: datetime,
    exit_reason: str,
) -> dict[str, Any]:
    """Capture read-only exit quality evidence; never feeds the sell decision."""
    latest_close = _bar_close_value(latest_bar)
    latest_high = _bar_high_value(latest_bar)
    audit: dict[str, Any] = {
        "schema_version": 1,
        "mode": "audit_only_exit_quality_evidence",
        "affects_execution": False,
        "entry_price": entry_reference_price,
        "exit_reference_price": exit_reference_price,
        "latest_bar_high": latest_high,
        "latest_bar_close": latest_close,
        "entry_submitted_at": entry_submitted_at.isoformat() if entry_submitted_at else None,
        "exit_evaluated_at": as_of.isoformat(),
        "exit_reason": exit_reason,
        "targets_pct": list(EXIT_QUALITY_TARGET_PCTS),
        "target_touch_flags": {
            f"{target:.2f}": False for target in EXIT_QUALITY_TARGET_PCTS
        },
        "quality_source": "latest_bar_and_persisted_bar_history",
    }
    if entry_reference_price is None or entry_reference_price <= 0:
        audit["availability"] = "missing_entry_reference_price"
        return audit

    entry_epoch = _datetime_epoch(entry_submitted_at)
    exit_epoch = _datetime_epoch(as_of)
    observed: list[dict[str, Any]] = []
    for bar in [*bar_history, latest_bar]:
        if not isinstance(bar, dict):
            continue
        high = _bar_high_value(bar)
        if high is None or high <= 0:
            continue
        observed_at = _bar_observed_at(bar)
        observed_epoch = _datetime_epoch(observed_at)
        if entry_epoch is not None and observed_epoch is not None and observed_epoch < entry_epoch:
            continue
        if exit_epoch is not None and observed_epoch is not None and observed_epoch > exit_epoch + 120:
            continue
        observed.append(
            {
                "high_price": high,
                "observed_at": observed_at.isoformat() if observed_at else None,
            }
        )

    if not observed:
        audit["availability"] = "no_high_prices_observed"
        return audit

    best = max(observed, key=lambda item: float(item["high_price"]))
    highest_price = float(best["high_price"])
    max_favorable_return_pct = (
        (highest_price - entry_reference_price) / entry_reference_price
    ) * 100.0
    estimated_exit_return_pct = None
    if exit_reference_price is not None and exit_reference_price > 0:
        estimated_exit_return_pct = (
            (exit_reference_price - entry_reference_price) / entry_reference_price
        ) * 100.0
    faded_from_high_pct = None
    if estimated_exit_return_pct is not None:
        faded_from_high_pct = max(0.0, max_favorable_return_pct - estimated_exit_return_pct)

    audit.update(
        {
            "availability": "observed",
            "bars_observed": len(observed),
            "highest_price_seen": round(highest_price, 8),
            "highest_price_seen_at": best.get("observed_at"),
            "max_favorable_return_pct": round(max_favorable_return_pct, 4),
            "estimated_exit_return_pct": (
                round(estimated_exit_return_pct, 4)
                if estimated_exit_return_pct is not None
                else None
            ),
            "faded_from_high_pct": (
                round(faded_from_high_pct, 4)
                if faded_from_high_pct is not None
                else None
            ),
            "faded_before_exit": bool(
                faded_from_high_pct is not None and faded_from_high_pct >= 0.05
            ),
            "target_touch_flags": {
                f"{target:.2f}": bool(max_favorable_return_pct >= target)
                for target in EXIT_QUALITY_TARGET_PCTS
            },
        }
    )
    return audit

def _latest_price_basis(
    *,
    latest_bar: dict[str, Any],
    close_price: float | None,
    current_price: float | None,
    fallback_price: float | None,
) -> tuple[str, float | None]:
    source_kind = str(latest_bar.get("source_kind", "") or "").strip().lower()
    if close_price is not None:
        if source_kind == "broker_position_data":
            return "broker_position_data", close_price
        return "latest_bar_data", close_price
    if current_price is not None:
        return "broker_position_data", current_price
    if fallback_price is not None:
        return "fallback_data", fallback_price
    return "fallback_data", None

def _build_exit_trigger_evidence(
    *,
    latest_bar: dict[str, Any],
    current_bar_timestamp: datetime,
    exit_reason: str,
    low_price: float | None,
    high_price: float | None,
    close_price: float | None,
    current_price: float | None,
    entry_reference_price: float | None,
    planned_stop_price: float | None,
    planned_target_price: float | None,
    profit_capture_price: float | None,
    reference_exit_price: float | None,
) -> dict[str, Any]:
    stop_condition_checked = planned_stop_price is not None and low_price is not None
    stop_condition_met = bool(
        stop_condition_checked and low_price is not None and low_price <= planned_stop_price
    )
    target_condition_checked = (
        profit_capture_price is None and planned_target_price is not None and high_price is not None
    )
    target_condition_met = bool(
        target_condition_checked
        and high_price is not None
        and high_price >= planned_target_price
    )
    profit_condition_checked = profit_capture_price is not None and high_price is not None
    profit_condition_met = bool(
        profit_condition_checked
        and high_price is not None
        and high_price >= profit_capture_price
    )
    data_basis, latest_price_used = _latest_price_basis(
        latest_bar=latest_bar,
        close_price=close_price,
        current_price=current_price,
        fallback_price=reference_exit_price,
    )
    trigger_source = "policy_time_gate"
    trigger_price = latest_price_used
    if exit_reason == "stop_loss_hit":
        trigger_source = (
            "broker_position_low"
            if data_basis == "broker_position_data"
            else "latest_bar_low"
        )
        trigger_price = low_price
    elif exit_reason == "profit_capture_hit":
        trigger_source = (
            "broker_position_high"
            if data_basis == "broker_position_data"
            else "latest_bar_high"
        )
        trigger_price = high_price
    elif exit_reason == "take_profit_hit":
        trigger_source = (
            "broker_position_high"
            if data_basis == "broker_position_data"
            else "latest_bar_high"
        )
        trigger_price = high_price
    elif exit_reason == "profit_after_one_hour":
        trigger_source = (
            "broker_position_current_price"
            if data_basis == "broker_position_data"
            else "latest_bar_close"
            if data_basis == "latest_bar_data"
            else "fallback_reference_price"
        )
        trigger_price = latest_price_used
    elif exit_reason in {
        "equity_no_overnight_carry",
        "max_holding_window_elapsed",
        "holding_window_elapsed",
    }:
        trigger_source = "policy_time_gate"
        trigger_price = latest_price_used
    else:
        trigger_source = (
            "latest_bar_close"
            if data_basis == "latest_bar_data"
            else "broker_position_current_price"
            if data_basis == "broker_position_data"
            else "fallback_reference_price"
        )
        trigger_price = latest_price_used
    return {
        "schema_version": 1,
        "affects_execution": False,
        "exit_trigger_reason": exit_reason,
        "trigger_source": trigger_source,
        "trigger_price": trigger_price,
        "latest_price_used": latest_price_used,
        "source_timestamp_used": current_bar_timestamp.isoformat(),
        "entry_price": entry_reference_price,
        "planned_stop": planned_stop_price,
        "planned_target": planned_target_price,
        "stop_condition_checked": bool(stop_condition_checked),
        "stop_condition_met": stop_condition_met,
        "target_condition_checked": bool(target_condition_checked),
        "target_condition_met": target_condition_met,
        "profit_condition_checked": bool(profit_condition_checked),
        "profit_condition_met": profit_condition_met,
        "which_condition_won": exit_reason,
        "decision_data_basis": data_basis,
    }

def _build_exit_order_request(
    *,
    context: TickContext,
    tick_id: str,
    position: dict[str, Any],
    entry_order: dict[str, Any],
    latest_bar: dict[str, Any],
    bar_history: list[dict[str, Any]],
    as_of: datetime,
    limit_buffer_bps: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Build one managed sell request or a skip reason for audit.

    The decision order is capital-preservation first: stop, current runtime
    profit capture, legacy target fallback, same-day equity flatten, and then
    policy-specific time exits.  Max-hold limits are hard backstops; they do
    not defer just because the position is red.
    """
    symbol = str(position.get("symbol", "")).upper()
    broker_symbol = str(entry_order.get("symbol") or symbol).upper()
    raw_qty = str(position.get("qty", "")).strip()
    qty = _as_float(raw_qty)
    if qty is None or qty <= 0:
        return None, "invalid_position_qty"

    raw = entry_order.get("raw_json", {})
    if not isinstance(raw, dict):
        raw = {}
    proposal_plan = _lookup_entry_proposal_plan(
        context=context,
        proposal_id=str(entry_order.get("proposal_id", "")).strip(),
    )
    proposal_raw = proposal_plan.get("raw_json", {})
    if not isinstance(proposal_raw, dict):
        proposal_raw = {}
    stop_loss_price = _as_float(
        raw.get(
            "planned_stop_loss_price",
            entry_order.get("stop_loss_price", proposal_plan.get("stop_loss_price")),
        )
    )
    target_price = _as_float(
        raw.get(
            "planned_take_profit_price",
            entry_order.get("take_profit_price", proposal_plan.get("target_price")),
        )
    )
    break_even_trigger_price = _as_float(
        raw.get(
            "planned_break_even_trigger_price",
            proposal_raw.get("break_even_trigger_price"),
        )
    )
    trailing_stop_mode = str(
        raw.get(
            "planned_trailing_stop_mode",
            proposal_raw.get("trailing_stop_mode", ""),
        )
    ).strip()
    holding_window_minutes = int(
        raw.get(
            "planned_holding_window_minutes",
            proposal_plan.get("holding_window_minutes", 0),
        )
        or 0
    )
    holding_window_code = str(
        raw.get(
            "planned_holding_window_code",
            proposal_plan.get("holding_window_code", ""),
        )
        or ""
    ).strip()
    if stop_loss_price is None:
        stop_loss_price = _as_float(proposal_raw.get("stop_loss_price"))
    if target_price is None:
        target_price = _as_float(proposal_raw.get("target_price"))
    if holding_window_minutes <= 0:
        holding_window_minutes = int(proposal_raw.get("holding_window_minutes", 0) or 0)
    if not holding_window_code:
        holding_window_code = str(proposal_raw.get("holding_window_code", "") or "").strip()
    strategy_id = str(entry_order.get("strategy_id", "")).strip()
    managed_exit_policy = str(
        raw.get(
            "planned_managed_exit_policy",
            proposal_raw.get(
                "managed_exit_policy",
                _paper_managed_exit_policy(strategy_id=strategy_id),
            ),
        )
        or ""
    ).strip()
    profit_exit_window_minutes = int(
        raw.get(
            "planned_profit_exit_window_minutes",
            proposal_raw.get(
                "profit_exit_window_minutes",
                _paper_profit_exit_window_minutes(strategy_id=strategy_id),
            ),
        )
        or 0
    )
    max_hold_window_minutes = int(
        raw.get(
            "planned_max_hold_window_minutes",
            proposal_raw.get(
                "max_hold_window_minutes",
                _paper_max_hold_window_minutes(
                    strategy_id=strategy_id,
                    proposal=proposal_plan,
                ),
            ),
        )
        or holding_window_minutes
        or 0
    )
    if strategy_id == "crypto_momentum.trend":
        managed_exit_policy = _paper_managed_exit_policy(strategy_id=strategy_id)
        holding_window_code = _paper_exit_policy_holding_window_code(
            strategy_id=strategy_id,
            proposal=proposal_plan,
        )
        holding_window_minutes = _paper_exit_policy_holding_window_minutes(
            strategy_id=strategy_id,
            proposal=proposal_plan,
        )
        max_hold_window_minutes = _paper_max_hold_window_minutes(
            strategy_id=strategy_id,
            proposal=proposal_plan,
        )
    broker_id = str(
        entry_order.get("broker_id") or position.get("broker_id") or "alpaca_paper"
    ).strip().lower() or "alpaca_paper"
    # Exact replay-contract paper entries must not be reshaped later by the
    # mutable global profit-capture knob; their stored target/hold contract is
    # the approval audit trail reviewed before broker paper enablement.
    exact_replay_contract = (
        str(raw.get("planned_execution_contract_policy", "") or "")
        == EXACT_REPLAY_CONTRACT_POLICY
    )
    if exact_replay_contract:
        profit_capture_pct = _as_float(raw.get("planned_profit_capture_pct"))
    else:
        profit_capture_pct = _current_profit_capture_pct(
            context=context,
            broker_id=broker_id,
        )
    entry_submitted_at = _coerce_datetime(
        entry_order.get("submitted_at") or entry_order.get("captured_at")
    )
    asset_class = str(entry_order.get("asset_class", "")).strip().lower()

    low_price = _as_float(latest_bar.get("l"))
    high_price = _as_float(latest_bar.get("h"))
    close_price = _as_float(latest_bar.get("c"))
    current_price = _as_float(position.get("current_price"))
    current_bar_timestamp = _coerce_datetime(latest_bar.get("t")) or as_of

    effective_stop_loss = stop_loss_price
    if (
        trailing_stop_mode == "break_even_next_bar"
        and break_even_trigger_price is not None
        and entry_submitted_at is not None
        and _break_even_active_before_bar(
            entry_submitted_at=entry_submitted_at,
            current_bar_timestamp=current_bar_timestamp,
            break_even_trigger_price=break_even_trigger_price,
            bars=bar_history,
        )
    ):
        effective_stop_loss = (
            _as_float(entry_order.get("filled_avg_price"))
            or _as_float(position.get("avg_entry_price"))
            or _as_float(raw.get("entry_price"))
            or stop_loss_price
        )

    entry_reference_price = (
        _as_float(entry_order.get("filled_avg_price"))
        or _as_float(position.get("avg_entry_price"))
        or _as_float(raw.get("entry_price"))
        or _as_float(raw.get("filled_avg_price"))
        or _as_float(proposal_plan.get("entry_price"))
        or _as_float(proposal_raw.get("entry_price"))
    )
    profit_capture_price = (
        round(entry_reference_price * (1.0 + profit_capture_pct), 8)
        if entry_reference_price is not None
        and profit_capture_pct is not None
        and profit_capture_pct > 0
        else None
    )

    exit_reason: str | None = None
    if effective_stop_loss is not None and low_price is not None and low_price <= effective_stop_loss:
        exit_reason = "stop_loss_hit"
    elif (
        profit_capture_price is not None
        and high_price is not None
        and high_price >= profit_capture_price
    ):
        exit_reason = "profit_capture_hit"
    elif (
        profit_capture_price is None
        and target_price is not None
        and high_price is not None
        and high_price >= target_price
    ):
        exit_reason = "take_profit_hit"
    elif _equity_flatten_due(
        context.config,
        asset_class=asset_class,
        as_of=as_of,
        next_close=context.state.get("market_gate", {}).get("next_close"),
    ):
        exit_reason = "equity_no_overnight_carry"
    elif (
        managed_exit_policy == "profit_after_1h_else_1d"
        and entry_submitted_at is not None
        and profit_exit_window_minutes > 0
        and as_of >= entry_submitted_at + timedelta(minutes=profit_exit_window_minutes)
    ):
        profit_reference_price = (
            close_price
            or current_price
        )
        if (
            profit_reference_price is not None
            and entry_reference_price is not None
            and profit_reference_price > entry_reference_price
            and (
                not exact_replay_contract
                or target_price is None
                or profit_reference_price >= target_price
            )
        ):
            exit_reason = "profit_after_one_hour"
        elif (
            max_hold_window_minutes > 0
            and as_of >= entry_submitted_at + timedelta(minutes=max_hold_window_minutes)
        ):
            exit_reason = "max_holding_window_elapsed"
        else:
            return None, "exit_not_due"
    elif (
        holding_window_minutes > 0
        and entry_submitted_at is not None
        and as_of >= entry_submitted_at + timedelta(minutes=holding_window_minutes)
    ):
        if managed_exit_policy == "profit_capture_else_1d":
            exit_reason = "max_holding_window_elapsed"
        else:
            exit_reason = "holding_window_elapsed"
    else:
        return None, "exit_not_due"

    paper_execution_mode = str(
        raw.get("execution_mode")
        or entry_order.get("execution_mode")
        or entry_order.get("mode")
        or "paper"
    ).strip().lower()
    if (
        exit_reason == "stop_loss_hit"
        and paper_execution_mode == "paper"
        and effective_stop_loss is not None
    ):
        # Paper exits infer stop hits from the latest bar, so anchor the exit
        # request to the planned stop instead of the later bar close/current
        # price. That keeps paper-loss measurement aligned with the audited
        # contract rather than overstating losses during a falling bar.
        reference_exit_price = effective_stop_loss
    elif (
        exit_reason == "take_profit_hit"
        and paper_execution_mode == "paper"
        and exact_replay_contract
        and target_price is not None
    ):
        # Exact replay-contract paper exits infer target hits from the latest
        # bar high, so anchor the exit request to the reviewed replay target
        # instead of the later bar close/current price. Fills below this target
        # remain reported as not following the planned contract.
        reference_exit_price = target_price
    else:
        reference_exit_price = (
            close_price
            or current_price
            or _as_float(position.get("avg_entry_price"))
            or target_price
            or effective_stop_loss
        )
    if reference_exit_price is None or reference_exit_price <= 0:
        return None, "invalid_exit_reference_price"
    client_order_id = _build_client_order_id(
        tick_id=tick_id,
        symbol=symbol,
        strategy_id=f"{strategy_id or 'paper'}exit",
    )
    try:
        adapter = get_execution_adapter(context, broker_id)
        order_request = adapter.build_exit_order_request(
            context=context,
            symbol=broker_symbol,
            asset_class=asset_class,
            qty=raw_qty,
            reference_price=reference_exit_price,
            client_order_id=client_order_id,
            limit_buffer_bps=limit_buffer_bps,
            entry_order=entry_order,
            latest_bar=latest_bar,
            usd_to_gbp=_as_float(context.state.get("fx_gbp_reference", {}).get("usd_to_gbp")),
        )
    except ExecutionAdapterError:
        return None, "broker_order_build_failed"
    exit_quality_audit = _build_exit_quality_audit(
        entry_reference_price=entry_reference_price,
        exit_reference_price=reference_exit_price,
        latest_bar=latest_bar,
        bar_history=bar_history,
        entry_submitted_at=entry_submitted_at,
        as_of=as_of,
        exit_reason=exit_reason,
    )
    exit_trigger_evidence = _build_exit_trigger_evidence(
        latest_bar=latest_bar,
        current_bar_timestamp=current_bar_timestamp,
        exit_reason=exit_reason,
        low_price=low_price,
        high_price=high_price,
        close_price=close_price,
        current_price=current_price,
        entry_reference_price=entry_reference_price,
        planned_stop_price=effective_stop_loss,
        planned_target_price=target_price,
        profit_capture_price=profit_capture_price,
        reference_exit_price=reference_exit_price,
    )
    return (
        {
            "broker_id": broker_id,
            "proposal_id": str(entry_order.get("proposal_id", "")).strip(),
            "strategy_id": strategy_id,
            "strategy_family": str(entry_order.get("strategy_family", "")).strip(),
            "profile_id": str(entry_order.get("profile_id", "")).strip(),
            "source": str(entry_order.get("source", "")).strip(),
            "symbol": broker_symbol,
            "asset_class": asset_class,
            "linked_order_id": str(entry_order.get("order_id", "")).strip(),
            "planned_take_profit_price": target_price,
            "planned_stop_loss_price": effective_stop_loss,
            "planned_holding_window_code": holding_window_code,
            "planned_holding_window_minutes": holding_window_minutes,
            "planned_managed_exit_policy": managed_exit_policy,
            "planned_profit_exit_window_minutes": profit_exit_window_minutes,
            "planned_max_hold_window_minutes": max_hold_window_minutes,
            "planned_profit_capture_pct": profit_capture_pct,
            "planned_profit_capture_price": profit_capture_price,
            "planned_break_even_trigger_price": break_even_trigger_price,
            "planned_trailing_stop_mode": trailing_stop_mode,
            "exit_reason": exit_reason,
            "exit_quality_audit": exit_quality_audit,
            "exit_trigger_evidence": exit_trigger_evidence,
            "latest_close_price": close_price,
            "variant_id": str(
                raw.get("variant_id")
                or entry_order.get("variant_id")
                or ""
            ),
            "execution_mode": str(
                raw.get("execution_mode")
                or entry_order.get("execution_mode")
                or entry_order.get("mode")
                or "paper"
            ),
            "mode": str(
                raw.get("execution_mode")
                or entry_order.get("mode")
                or "paper"
            ),
            "order_request": order_request,
        },
        None,
    )

def _current_profit_capture_pct(*, context: TickContext, broker_id: str) -> float | None:
    """Return the current config knob for profit capture, not stored order history."""
    normalized_broker = str(broker_id or "").strip().lower()
    if normalized_broker == "alpaca_live":
        return _as_float(getattr(context.config, "live_execution_profit_capture_pct", None))
    return _as_float(getattr(context.config, "paper_execution_profit_capture_pct", None))

def _lookup_entry_proposal_plan(
    *,
    context: TickContext,
    proposal_id: str,
) -> dict[str, Any]:
    if not proposal_id:
        return {}
    try:
        proposal = context.usage_ledger.get_shadow_trade_proposal(
            proposal_id=proposal_id
        )
    except Exception:
        return {}
    return proposal if isinstance(proposal, dict) else {}

def _paper_managed_exit_policy(*, strategy_id: str) -> str:
    if strategy_id == "mean_reversion.snapback":
        return "profit_after_1h_else_1d"
    if strategy_id == "crypto_momentum.trend":
        return "profit_capture_else_1d"
    return "time_exit"

def _paper_profit_exit_window_minutes(*, strategy_id: str) -> int:
    if strategy_id == "mean_reversion.snapback":
        return 60
    return 0

def _paper_max_hold_window_minutes(*, strategy_id: str, proposal: dict[str, Any]) -> int:
    if strategy_id == "mean_reversion.snapback":
        return 1440
    if strategy_id == "crypto_momentum.trend":
        return 1440
    return int(proposal.get("holding_window_minutes", 0) or 0)

def _paper_exit_policy_holding_window_code(
    *,
    strategy_id: str,
    proposal: dict[str, Any],
) -> str:
    if strategy_id == "mean_reversion.snapback":
        return "profit_after_1h_else_1d"
    if strategy_id == "crypto_momentum.trend":
        return "profit_capture_else_1d"
    return str(proposal.get("holding_window_code", ""))

def _paper_exit_policy_holding_window_minutes(
    *,
    strategy_id: str,
    proposal: dict[str, Any],
) -> int:
    if strategy_id == "mean_reversion.snapback":
        return 1440
    if strategy_id == "crypto_momentum.trend":
        return 1440
    return int(proposal.get("holding_window_minutes", 0) or 0)

def _break_even_active_before_bar(
    *,
    entry_submitted_at: datetime,
    current_bar_timestamp: datetime,
    break_even_trigger_price: float,
    bars: list[dict[str, Any]],
) -> bool:
    if break_even_trigger_price <= 0:
        return False

    prior_bars: list[dict[str, Any]] = []
    for row in bars:
        captured_at = _coerce_datetime(row.get("captured_at") or row.get("bar_timestamp"))
        if captured_at is None:
            continue
        if captured_at < entry_submitted_at or captured_at >= current_bar_timestamp:
            continue
        prior_bars.append(
            {
                "captured_at": captured_at,
                "high_price": _as_float(row.get("high_price")),
            }
        )

    prior_bars.sort(key=lambda item: item["captured_at"])
    return any(
        bar["high_price"] is not None and bar["high_price"] >= break_even_trigger_price
        for bar in prior_bars
    )

def _coerce_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        normalized = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None

def _current_market_session(*, started_at: datetime, market_timezone: str) -> tuple[date, datetime]:
    market_tz = ZoneInfo(market_timezone)
    market_now = started_at.astimezone(market_tz)
    market_date = market_now.date()
    market_open = market_now.replace(hour=9, minute=30, second=0, microsecond=0)

    if market_now.weekday() >= 5:
        market_date = _previous_business_date(market_date)
    elif market_now < market_open:
        market_date = _previous_business_date(market_date)

    session_open = datetime(
        year=market_date.year,
        month=market_date.month,
        day=market_date.day,
        hour=9,
        minute=30,
        tzinfo=market_tz,
    ).astimezone(started_at.tzinfo)
    return market_date, session_open

def _previous_business_date(value: date) -> date:
    prior = value - timedelta(days=1)
    while prior.weekday() >= 5:
        prior -= timedelta(days=1)
    return prior

def _is_stale_entry_order(
    *,
    order: dict[str, Any],
    as_of: datetime,
    stale_after_minutes: int,
) -> bool:
    status = str(order.get("status", "")).strip().lower()
    side = str(order.get("side", "")).strip().lower()
    order_type = str(order.get("type", "")).strip().lower()
    symbol = str(order.get("symbol", "")).upper()
    asset_class = str(order.get("asset_class", "")).strip().lower()
    if not asset_class:
        asset_class = "crypto" if "/" in symbol else "equity"
    if not _order_status_is_open(status):
        return False
    if asset_class != "equity":
        return False
    if side != "buy" or order_type != "limit":
        return False
    filled_qty = _as_float(order.get("filled_qty")) or 0.0
    if filled_qty > 0:
        return False
    submitted_at = _coerce_datetime(order.get("submitted_at") or order.get("created_at"))
    if submitted_at is None:
        return False
    return as_of >= submitted_at + timedelta(minutes=max(1, stale_after_minutes))

def _open_exit_order_refresh_reason(
    *,
    order: dict[str, Any],
    position: dict[str, Any],
    latest_bar: dict[str, Any],
    as_of: datetime,
    stale_after_minutes: int,
) -> str | None:
    status = str(order.get("status", "")).strip().lower()
    side = str(order.get("side", "")).strip().lower()
    order_type = str(order.get("type") or order.get("order_type") or "").strip().lower()
    if not _order_status_is_open(status):
        return None
    if side != "sell" or order_type != "limit":
        return None

    limit_price = _as_float(order.get("limit_price"))
    current_price = (
        _as_float(position.get("current_price"))
        or _as_float(latest_bar.get("c"))
    )
    if (
        limit_price is not None
        and current_price is not None
        and limit_price > current_price
    ):
        return "exit_limit_not_marketable"

    submitted_at = _coerce_datetime(
        order.get("submitted_at") or order.get("created_at") or order.get("captured_at")
    )
    if (
        submitted_at is not None
        and as_of >= submitted_at + timedelta(minutes=max(1, stale_after_minutes))
    ):
        return "exit_limit_stale"
    return None

def _order_status_is_open(status: str) -> bool:
    return str(status).strip().lower() in {
        "new",
        "accepted",
        "pending_new",
        "accepted_for_bidding",
        "partially_filled",
        "held",
        "pending_replace",
        "pending_cancel",
    }

def _normalize_gemini_analyses(
    *,
    requested_candidates: list[dict[str, Any]],
    analysis_payload: dict[str, Any],
) -> list[dict[str, Any]]:
    requested_by_symbol = {
        str(candidate["symbol"]).upper(): candidate for candidate in requested_candidates
    }
    returned_candidates = analysis_payload.get("candidates", [])
    normalized: list[dict[str, Any]] = []
    used_symbols: set[str] = set()

    for item in returned_candidates:
        symbol = str(item.get("symbol", "")).upper()
        if not symbol or symbol not in requested_by_symbol or symbol in used_symbols:
            continue

        normalized.append(
            {
                "symbol": symbol,
                "action_bias": str(item.get("action_bias", "hold")).lower(),
                "opportunity_score": float(item.get("opportunity_score", 0)),
                "confidence": float(item.get("confidence", 0)),
                "thesis": str(item.get("thesis", "")).strip(),
                "risks": [str(risk) for risk in item.get("risks", [])][:5],
            }
        )
        used_symbols.add(symbol)

    for candidate in requested_candidates:
        symbol = str(candidate["symbol"]).upper()
        if symbol in used_symbols:
            continue
        normalized.append(
            {
                "symbol": symbol,
                "action_bias": "hold",
                "opportunity_score": 0.0,
                "confidence": 0.0,
                "thesis": "No structured Gemini output returned for this symbol.",
                "risks": ["insufficient_model_output"],
            }
        )

    normalized.sort(
        key=lambda item: (item["opportunity_score"], item["confidence"], item["symbol"]),
        reverse=True,
    )
    return normalized

def _build_fallback_analyses(
    *,
    requested_candidates: list[dict[str, Any]],
    error: str,
) -> list[dict[str, Any]]:
    if not requested_candidates:
        return []

    max_discovery_score = max(
        float(item.get("discovery_score", 0) or 0) for item in requested_candidates
    )
    normalized: list[dict[str, Any]] = []
    for rank, candidate in enumerate(requested_candidates, start=1):
        symbol = str(candidate.get("symbol", "")).upper()
        discovery_score = float(candidate.get("discovery_score", 0) or 0)
        opportunity_score = 0.0
        if max_discovery_score > 0:
            opportunity_score = round((discovery_score / max_discovery_score) * 100.0, 3)
        action_bias = "watch" if rank <= 2 and opportunity_score >= 50.0 else "hold"
        normalized.append(
            {
                "symbol": symbol,
                "action_bias": action_bias,
                "opportunity_score": opportunity_score,
                "confidence": 0.2,
                "thesis": "Fallback analysis from discovery ranking because Gemini output was unusable.",
                "risks": ["gemini_output_unstructured", error[:120]],
            }
        )

    normalized.sort(
        key=lambda item: (item["opportunity_score"], item["confidence"], item["symbol"]),
        reverse=True,
    )
    return normalized


__all__ = tuple(name for name in globals() if not name.startswith("__"))
