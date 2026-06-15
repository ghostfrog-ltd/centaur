from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import json
from typing import Any
from zoneinfo import ZoneInfo

from app.framework.engine.candidate_engine import rank_candidates
from app.framework.engine.replay import (
    _eligible_replay_timestamps,
    _max_checkpoint_window_minutes,
    _recent_strategy_keys,
    _replay_tick_id,
    _safe_slug,
    _supported_checkpoint_windows,
    _timeframe_to_minutes,
)
from app.framework.engine.shadow import build_shadow_proposals, evaluate_shadow_checkpoint
from app.framework.engine.technicals import compute_volatility_breakout_context
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger
from app.framework.strategies.common import liquidity_component
from app.framework.strategies.momentum_breakout import MomentumVolatilityBreakoutStrategy
from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService


@dataclass(frozen=True, slots=True)
class _SweepVariant:
    variant_id: str
    label: str
    volume_ratio_min: float
    atr_floor_pct: float
    lookback_periods: int
    cooldown_minutes: int
    top_n: int
    proposal_limit: int


class MomentumBreakoutReplayFunnelReport:
    """Read-only replay funnel for the equity volatility breakout strategy."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)

    def build_report(
        self,
        *,
        days: int | None = None,
        timeframe: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
        max_timestamps: int | None = None,
    ) -> dict[str, Any]:
        strategy = MomentumVolatilityBreakoutStrategy()
        profile = strategy.build_profiles(self.config)[0]
        resolved_timeframe = (timeframe or self.config.historical_replay_default_timeframe).strip() or "15Min"
        resolved_end_at = end_at or datetime.now().astimezone()
        resolved_days = max(1, int(days or self.config.historical_replay_default_days or 30))
        resolved_start_at = start_at or (resolved_end_at - timedelta(days=resolved_days))
        resolved_symbols = tuple(symbols or self.config.discovery_equity_symbols)
        supported_windows = _supported_checkpoint_windows(
            timeframe=resolved_timeframe,
            checkpoint_windows=self.config.shadow_checkpoint_windows,
        )
        timeframe_minutes = _timeframe_to_minutes(resolved_timeframe)
        lookahead_minutes = _max_checkpoint_window_minutes(supported_windows)
        data_end_at = resolved_end_at + timedelta(minutes=lookahead_minutes)
        rows = self.usage_ledger.list_historical_bars(
            timeframe=resolved_timeframe,
            sources=["alpaca_market_data"],
            start_at=resolved_start_at,
            end_at=data_end_at,
            symbols=list(resolved_symbols),
        )

        grouped_by_timestamp: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]] = defaultdict(list)
        bars_available_by_symbol: Counter[str] = Counter()
        bars_inside_window_by_symbol: Counter[str] = Counter()
        bars_basic_valid_by_symbol: Counter[str] = Counter()
        bars_session_pass_by_symbol: Counter[str] = Counter()
        basic_invalid_reasons: Counter[str] = Counter()
        session_reject_reasons: Counter[str] = Counter()

        for row in rows:
            bar_timestamp = row.get("bar_timestamp")
            if not isinstance(bar_timestamp, datetime):
                basic_invalid_reasons["missing_bar_timestamp"] += 1
                continue
            normalized = dict(row)
            normalized["captured_at"] = bar_timestamp
            symbol = str(normalized.get("symbol", "") or "").upper()
            source = str(normalized.get("source", "") or "")
            key = (source, symbol)
            grouped_by_timestamp[bar_timestamp].append(normalized)
            bars_by_symbol[key].append(normalized)
            timestamps_by_symbol[key].append(bar_timestamp)
            bars_available_by_symbol[symbol] += 1
            if not (resolved_start_at <= bar_timestamp < resolved_end_at):
                continue
            bars_inside_window_by_symbol[symbol] += 1
            valid, reason = self._basic_validity(normalized)
            if not valid:
                basic_invalid_reasons[reason] += 1
                continue
            bars_basic_valid_by_symbol[symbol] += 1
            session_ok, session_reason = self._market_session_valid(normalized)
            if not session_ok:
                session_reject_reasons[session_reason] += 1
                continue
            bars_session_pass_by_symbol[symbol] += 1

        ordered_timestamps = sorted(grouped_by_timestamp.keys())
        replay_timestamps = [
            timestamp
            for timestamp in ordered_timestamps
            if resolved_start_at <= timestamp < resolved_end_at
        ]
        eligible_timestamps = _eligible_replay_timestamps(
            timestamps=ordered_timestamps,
            replay_timestamps=replay_timestamps,
            supported_windows=supported_windows,
            max_timestamps=max(0, int(max_timestamps if max_timestamps is not None else self.config.historical_replay_max_timestamps or 0)),
        )

        counters: Counter[str] = Counter()
        rejects: Counter[str] = Counter()
        outcomes_by_symbol: Counter[str] = Counter()
        proposals_by_symbol: Counter[str] = Counter()
        raw_breakouts_by_symbol: Counter[str] = Counter()
        previous_by_symbol: dict[tuple[str, str], dict[str, Any]] = {}
        recent_proposal_times: dict[tuple[str, str, str], datetime] = {}
        existing_events = self._load_existing_events(
            start_at=resolved_start_at,
            end_at=resolved_end_at,
        )
        event_index = 0
        proposal_rows: list[dict[str, Any]] = []
        outcome_rows: list[dict[str, Any]] = []

        for replay_timestamp in eligible_timestamps:
            while event_index < len(existing_events):
                event = existing_events[event_index]
                proposed_at = event.get("proposed_at")
                if not isinstance(proposed_at, datetime) or proposed_at >= replay_timestamp:
                    break
                recent_proposal_times[
                    (
                        str(event.get("strategy_id", "")),
                        str(event.get("source", "")),
                        str(event.get("symbol", "")),
                    )
                ] = proposed_at
                event_index += 1

            current_rows = list(grouped_by_timestamp.get(replay_timestamp, []))
            if not current_rows:
                continue
            ranked = rank_candidates(
                current_rows=current_rows,
                previous_by_symbol=previous_by_symbol,
                target_count=self.config.discovery_target_count,
            )
            for row in current_rows:
                previous_by_symbol[(str(row["source"]), str(row["symbol"]))] = row
            candidate_dicts = [item.as_dict() for item in ranked]
            enriched_candidates = self._enrich_candidates(
                candidates=candidate_dicts,
                bars_by_symbol=bars_by_symbol,
                timestamps_by_symbol=timestamps_by_symbol,
                replay_timestamp=replay_timestamp,
                lookback_periods=20,
            )
            counters["strategy_candidates_evaluated"] += len(enriched_candidates)
            candidate_signals: list[dict[str, Any]] = []
            for candidate in enriched_candidates:
                if self._is_raw_breakout_candidate(profile=profile, candidate=candidate):
                    counters["raw_breakout_signal"] += 1
                    raw_breakouts_by_symbol[str(candidate.get("symbol", "") or "").upper()] += 1
                status = self._classify_candidate(profile=profile, candidate=candidate)
                if status == "pass_signal":
                    counters[status] += 1
                elif status.startswith("reject."):
                    counters[status] += 1
                    rejects[status.replace("reject.", "", 1)] += 1
                    continue
                else:
                    continue
                market_context = {
                    "market_gate": {"can_scan": True, "reason": "historical_replay_funnel"},
                    "account_equity": 100000.0,
                    "replay_timeframe": resolved_timeframe,
                    "strategy_rejections": [],
                }
                signal = strategy.evaluate_candidate(
                    profile=profile,
                    candidate=candidate,
                    market_context=market_context,
                )
                if signal is None:
                    for item in market_context["strategy_rejections"]:
                        rejects[str(item.get("reason", "strategy_rejected") or "strategy_rejected")] += 1
                    continue
                candidate_signals.append(
                    signal.as_dict(
                        tick_id=_replay_tick_id(
                            timeframe=_safe_slug(resolved_timeframe),
                            replay_timestamp=replay_timestamp,
                        )
                    )
                )

            if len(candidate_signals) > profile.max_signals_per_tick:
                rejects["profile_signal_limit"] += len(candidate_signals) - profile.max_signals_per_tick
            signal_dicts = sorted(
                candidate_signals,
                key=lambda item: (
                    float(item.get("signal_score", 0) or 0),
                    float(item.get("confidence", 0) or 0),
                    str(item.get("symbol", "")),
                ),
                reverse=True,
            )[: max(1, profile.max_signals_per_tick)]
            counters["signals_after_strategy_limit"] += len(signal_dicts)
            if not signal_dicts:
                continue

            recent_keys = _recent_strategy_keys(
                recent_proposal_times=recent_proposal_times,
                as_of=replay_timestamp,
                cooldown_minutes=self.config.shadow_proposal_cooldown_minutes,
            )
            rejects["cooldown"] += self._cooldown_reject_count(
                signal_dicts=signal_dicts,
                recent_keys=recent_keys,
            )
            proposals = build_shadow_proposals(
                tick_id=_replay_tick_id(
                    timeframe=_safe_slug(resolved_timeframe),
                    replay_timestamp=replay_timestamp,
                ),
                proposed_at=replay_timestamp,
                strategy_signals=signal_dicts,
                recent_strategy_keys=recent_keys,
                proposal_limit=self.config.shadow_proposal_limit,
                min_signal_score=self.config.shadow_min_opportunity_score,
                checkpoint_windows=supported_windows,
            )
            if not proposals:
                continue
            candidate_context_by_key = {
                (str(item.get("source", "")), str(item.get("symbol", "")).upper()): item
                for item in enriched_candidates
            }
            for proposal in proposals:
                symbol = str(proposal.get("symbol", "") or "").upper()
                proposals_by_symbol[symbol] += 1
                proposal_rows.append(dict(proposal))
                recent_proposal_times[
                    (
                        str(proposal.get("strategy_id", "")),
                        str(proposal.get("source", "")),
                        symbol,
                    )
                ] = replay_timestamp
                self._attach_candidate_context(
                    proposal=proposal,
                    candidate=candidate_context_by_key.get((str(proposal.get("source", "")), symbol), {}),
                )
                outcome = self._evaluate_holding_window_outcome(
                    proposal=proposal,
                    bars_by_symbol=bars_by_symbol,
                    timestamps_by_symbol=timestamps_by_symbol,
                    replay_timestamp=replay_timestamp,
                    timeframe_minutes=timeframe_minutes,
                    holding_window_minutes=profile.holding_window_minutes,
                )
                if outcome is None:
                    rejects["outcome_missing_future_data"] += 1
                    continue
                outcomes_by_symbol[symbol] += 1
                outcome_rows.append(outcome)

        report = {
            "status": "ok",
            "backend": self.usage_ledger.backend,
            "strategy_id": profile.strategy_id,
            "profile_id": profile.profile_id,
            "timeframe": resolved_timeframe,
            "range_start": resolved_start_at.isoformat(),
            "range_end": resolved_end_at.isoformat(),
            "data_range_end": data_end_at.isoformat(),
            "supported_windows": list(supported_windows),
            "holding_window_minutes": profile.holding_window_minutes,
            "symbols_requested": len(resolved_symbols),
            "timestamps_loaded": len(ordered_timestamps),
            "timestamps_inside_replay_window": len(replay_timestamps),
            "eligible_replay_timestamps": len(eligible_timestamps),
            "funnel": {
                "available_bars": sum(bars_available_by_symbol.values()),
                "bars_inside_replay_windows": sum(bars_inside_window_by_symbol.values()),
                "bars_passing_basic_data_validity": sum(bars_basic_valid_by_symbol.values()),
                "bars_passing_market_session_filters": sum(bars_session_pass_by_symbol.values()),
                "strategy_candidates_evaluated": counters["strategy_candidates_evaluated"],
                "raw_breakout_signals": counters["raw_breakout_signal"],
                "signals_after_strategy_limit": counters["signals_after_strategy_limit"],
                "proposals_created": len(proposal_rows),
                "trades_opened": len(proposal_rows),
                "trades_closed": len(outcome_rows),
                "outcomes_recorded": len(outcome_rows),
            },
            "rejects": dict(sorted(rejects.items())),
            "basic_invalid_reasons": dict(sorted(basic_invalid_reasons.items())),
            "market_session_reject_reasons": dict(sorted(session_reject_reasons.items())),
            "filter_rejects": {
                "volatility": int(rejects.get("atr_below_floor", 0) + rejects.get("missing_confirmation_context", 0)),
                "volume": int(rejects.get("volume_ratio_below_min", 0)),
                "trend": int(rejects.get("score_below_min", 0) + rejects.get("profile_signal_limit", 0)),
                "cooldown": int(rejects.get("cooldown", 0)),
            },
            "available_bars_by_symbol": self._counter_rows(bars_available_by_symbol),
            "bars_inside_replay_windows_by_symbol": self._counter_rows(bars_inside_window_by_symbol),
            "basic_valid_bars_by_symbol": self._counter_rows(bars_basic_valid_by_symbol),
            "market_session_bars_by_symbol": self._counter_rows(bars_session_pass_by_symbol),
            "raw_breakouts_by_symbol": self._counter_rows(raw_breakouts_by_symbol),
            "proposals_by_symbol": self._counter_rows(proposals_by_symbol),
            "outcomes_by_symbol": self._counter_rows(outcomes_by_symbol),
            "interpretation": self._interpret(
                available=sum(bars_inside_window_by_symbol.values()),
                raw_breakouts=counters["raw_breakout_signal"],
                proposals=len(proposal_rows),
                outcomes=len(outcome_rows),
                rejects=rejects,
            ),
            "notes": [
                "Read-only diagnostic. No paper/live approvals, gates, or broker routes were changed.",
                "Trades opened/closed are simulated shadow replay proposals/outcomes, not broker paper trades.",
                "Market/session counts are diagnostic regular-session checks; historical replay itself runs with market_gate=historical_replay.",
            ],
        }
        return report

    def render(self, *, report: dict[str, Any] | None = None, top_symbols: int = 25) -> str:
        report = report or self.build_report(timeframe="15Min")
        if report.get("status") != "ok":
            return f"Momentum Breakout Replay Funnel\nStatus: {report.get('status', 'unknown')}"
        funnel = dict(report.get("funnel", {}) or {})
        lines = [
            "Momentum Breakout Replay Funnel",
            (
                f"strategy={report.get('strategy_id', '-')}/{report.get('profile_id', '-')}"
                f" | timeframe={report.get('timeframe', '-')}"
                f" | backend={report.get('backend', '-')}"
            ),
            (
                f"range={report.get('range_start', '-')}..{report.get('range_end', '-')}"
                f" | eligible_timestamps={report.get('eligible_replay_timestamps', 0)}"
                f" | holding_window_minutes={report.get('holding_window_minutes', 0)}"
            ),
            "",
            "Funnel",
        ]
        for key in (
            "available_bars",
            "bars_inside_replay_windows",
            "bars_passing_basic_data_validity",
            "bars_passing_market_session_filters",
            "strategy_candidates_evaluated",
            "raw_breakout_signals",
            "signals_after_strategy_limit",
            "proposals_created",
            "trades_opened",
            "trades_closed",
            "outcomes_recorded",
        ):
            lines.append(f"- {key}={int(funnel.get(key, 0) or 0)}")
        filter_rejects = dict(report.get("filter_rejects", {}) or {})
        lines.extend(
            [
                "",
                "Filter Rejects",
                f"- volatility={int(filter_rejects.get('volatility', 0) or 0)}",
                f"- volume={int(filter_rejects.get('volume', 0) or 0)}",
                f"- trend={int(filter_rejects.get('trend', 0) or 0)}",
                f"- cooldown={int(filter_rejects.get('cooldown', 0) or 0)}",
            ]
        )
        rejects = dict(report.get("rejects", {}) or {})
        if rejects:
            lines.append("- by_reason=" + ", ".join(f"{key}:{value}" for key, value in sorted(rejects.items(), key=lambda item: (-int(item[1]), item[0]))[:12]))
        lines.extend(
            [
                "",
                "Outcomes By Symbol",
                self._render_symbol_rows(report.get("outcomes_by_symbol", []) or [], top_symbols=top_symbols),
                "",
                "Raw Breakouts By Symbol",
                self._render_symbol_rows(report.get("raw_breakouts_by_symbol", []) or [], top_symbols=top_symbols),
                "",
                "Available Bars By Symbol",
                self._render_symbol_rows(report.get("available_bars_by_symbol", []) or [], top_symbols=top_symbols),
                "",
                f"Interpretation: {report.get('interpretation', '-')}",
            ]
        )
        for note in list(report.get("notes", []) or []):
            lines.append(f"- note={note}")
        return "\n".join(lines)

    def build_sensitivity_report(
        self,
        *,
        days: int | None = None,
        timeframe: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
        max_timestamps: int | None = None,
        window_days: tuple[int, ...] = (30, 90, 180, 365),
    ) -> dict[str, Any]:
        strategy = MomentumVolatilityBreakoutStrategy()
        profile = strategy.build_profiles(self.config)[0]
        resolved_timeframe = (timeframe or self.config.historical_replay_default_timeframe).strip() or "15Min"
        resolved_end_at = end_at or datetime.now().astimezone()
        resolved_days = max(1, int(days or max(window_days or (365,)) or 365))
        resolved_start_at = start_at or (resolved_end_at - timedelta(days=resolved_days))
        resolved_symbols = tuple(symbols or self.config.discovery_equity_symbols)
        supported_windows = _supported_checkpoint_windows(
            timeframe=resolved_timeframe,
            checkpoint_windows=self.config.shadow_checkpoint_windows,
        )
        timeframe_minutes = _timeframe_to_minutes(resolved_timeframe)
        lookahead_minutes = _max_checkpoint_window_minutes(supported_windows)
        data_end_at = resolved_end_at + timedelta(minutes=lookahead_minutes)
        rows = self.usage_ledger.list_historical_bars(
            timeframe=resolved_timeframe,
            sources=["alpaca_market_data"],
            start_at=resolved_start_at,
            end_at=data_end_at,
            symbols=list(resolved_symbols),
        )
        grouped_by_timestamp, bars_by_symbol, timestamps_by_symbol = self._group_history_rows(rows)
        ordered_timestamps = sorted(grouped_by_timestamp.keys())
        replay_timestamps = [
            timestamp
            for timestamp in ordered_timestamps
            if resolved_start_at <= timestamp < resolved_end_at
        ]
        eligible_timestamps = _eligible_replay_timestamps(
            timestamps=ordered_timestamps,
            replay_timestamps=replay_timestamps,
            supported_windows=supported_windows,
            max_timestamps=max(0, int(max_timestamps if max_timestamps is not None else self.config.historical_replay_max_timestamps or 0)),
        )
        variants = self._default_sweep_variants(profile=profile)
        variants_by_lookback: dict[int, list[_SweepVariant]] = defaultdict(list)
        for variant in variants:
            variants_by_lookback[variant.lookback_periods].append(variant)

        states = {
            variant.variant_id: {
                "variant": variant,
                "raw_breakout_signals": 0,
                "signals_after_strategy_limit": 0,
                "proposals": [],
                "outcomes": [],
                "symbols": Counter(),
                "recent_proposal_times": {},
                "rejects": Counter(),
            }
            for variant in variants
        }

        for lookback_periods, lookback_variants in sorted(variants_by_lookback.items()):
            previous_by_symbol: dict[tuple[str, str], dict[str, Any]] = {}
            for replay_timestamp in eligible_timestamps:
                current_rows = list(grouped_by_timestamp.get(replay_timestamp, []))
                if not current_rows:
                    continue
                ranked = rank_candidates(
                    current_rows=current_rows,
                    previous_by_symbol=previous_by_symbol,
                    target_count=self.config.discovery_target_count,
                )
                for row in current_rows:
                    previous_by_symbol[(str(row["source"]), str(row["symbol"]))] = row
                enriched_candidates = self._enrich_candidates(
                    candidates=[item.as_dict() for item in ranked],
                    bars_by_symbol=bars_by_symbol,
                    timestamps_by_symbol=timestamps_by_symbol,
                    replay_timestamp=replay_timestamp,
                    lookback_periods=lookback_periods,
                )
                for variant in lookback_variants:
                    state = states[variant.variant_id]
                    signals = self._signals_for_variant(
                        profile=profile,
                        variant=variant,
                        candidates=enriched_candidates,
                        rejects=state["rejects"],
                    )
                    state["raw_breakout_signals"] += sum(
                        1
                        for candidate in enriched_candidates
                        if self._is_raw_breakout_candidate(profile=profile, candidate=candidate)
                    )
                    if len(signals) > variant.top_n:
                        state["rejects"]["top_n_limit"] += len(signals) - variant.top_n
                    signal_dicts = sorted(
                        signals,
                        key=lambda item: (
                            float(item.get("signal_score", 0) or 0),
                            float(item.get("confidence", 0) or 0),
                            str(item.get("symbol", "")),
                        ),
                        reverse=True,
                    )[: max(1, variant.top_n)]
                    state["signals_after_strategy_limit"] += len(signal_dicts)
                    if not signal_dicts:
                        continue
                    recent_keys = _recent_strategy_keys(
                        recent_proposal_times=state["recent_proposal_times"],
                        as_of=replay_timestamp,
                        cooldown_minutes=variant.cooldown_minutes,
                    )
                    state["rejects"]["cooldown"] += self._cooldown_reject_count(
                        signal_dicts=signal_dicts,
                        recent_keys=recent_keys,
                    )
                    proposals = build_shadow_proposals(
                        tick_id=(
                            f"{variant.variant_id}:"
                            f"{_replay_tick_id(timeframe=_safe_slug(resolved_timeframe), replay_timestamp=replay_timestamp)}"
                        ),
                        proposed_at=replay_timestamp,
                        strategy_signals=signal_dicts,
                        recent_strategy_keys=recent_keys,
                        proposal_limit=variant.proposal_limit,
                        min_signal_score=self.config.shadow_min_opportunity_score,
                        checkpoint_windows=supported_windows,
                    )
                    candidate_context_by_key = {
                        (str(item.get("source", "")), str(item.get("symbol", "")).upper()): item
                        for item in enriched_candidates
                    }
                    for proposal in proposals:
                        symbol = str(proposal.get("symbol", "") or "").upper()
                        self._attach_candidate_context(
                            proposal=proposal,
                            candidate=candidate_context_by_key.get((str(proposal.get("source", "")), symbol), {}),
                        )
                        proposal["variant_id"] = variant.variant_id
                        proposal["variant_label"] = variant.label
                        state["proposals"].append(dict(proposal))
                        state["recent_proposal_times"][
                            (
                                str(proposal.get("strategy_id", "")),
                                str(proposal.get("source", "")),
                                symbol,
                            )
                        ] = replay_timestamp
                        outcome = self._evaluate_holding_window_outcome(
                            proposal=proposal,
                            bars_by_symbol=bars_by_symbol,
                            timestamps_by_symbol=timestamps_by_symbol,
                            replay_timestamp=replay_timestamp,
                            timeframe_minutes=timeframe_minutes,
                            holding_window_minutes=profile.holding_window_minutes,
                        )
                        if outcome is None:
                            state["rejects"]["outcome_missing_future_data"] += 1
                            continue
                        enriched_outcome = dict(outcome)
                        enriched_outcome["symbol"] = symbol
                        enriched_outcome["proposed_at"] = proposal.get("proposed_at")
                        enriched_outcome["variant_id"] = variant.variant_id
                        state["outcomes"].append(enriched_outcome)
                        state["symbols"][symbol] += 1

        window_days = tuple(sorted({max(1, int(value)) for value in window_days}))
        variant_rows = []
        for state in states.values():
            variant = state["variant"]
            windows = {
                str(days_value): self._performance_summary(
                    outcomes=[
                        outcome
                        for outcome in state["outcomes"]
                        if self._outcome_in_window(
                            outcome=outcome,
                            end_at=resolved_end_at,
                            days=days_value,
                        )
                    ],
                    days=days_value,
                )
                for days_value in window_days
            }
            full_days = max(window_days) if window_days else resolved_days
            summary = self._performance_summary(outcomes=state["outcomes"], days=full_days)
            variant_rows.append(
                {
                    "variant_id": variant.variant_id,
                    "label": variant.label,
                    "parameters": {
                        "volume_ratio_min": variant.volume_ratio_min,
                        "atr_floor_pct": variant.atr_floor_pct,
                        "breakout_lookback_periods": variant.lookback_periods,
                        "cooldown_minutes": variant.cooldown_minutes,
                        "top_n": variant.top_n,
                        "proposal_limit": variant.proposal_limit,
                    },
                    "raw_breakout_signals": int(state["raw_breakout_signals"]),
                    "proposals_created": len(state["proposals"]),
                    "trades_opened": len(state["proposals"]),
                    "outcomes_recorded": len(state["outcomes"]),
                    **summary,
                    "symbols_traded": self._counter_rows(state["symbols"]),
                    "rejects": dict(sorted(state["rejects"].items())),
                    "windows": windows,
                    "survives_recent_windows": all(
                        str(windows[str(days_value)].get("survival_status")) == "pass"
                        for days_value in window_days
                    ),
                }
            )
        variant_rows.sort(
            key=lambda item: (
                str(item.get("survives_recent_windows")) == "True",
                int(item.get("outcomes_recorded", 0) or 0) >= 50,
                float(item.get("net_return_avg_pct", -999.0) or -999.0),
                int(item.get("outcomes_recorded", 0) or 0),
            ),
            reverse=True,
        )
        return {
            "status": "ok",
            "backend": self.usage_ledger.backend,
            "strategy_id": profile.strategy_id,
            "profile_id": profile.profile_id,
            "timeframe": resolved_timeframe,
            "range_start": resolved_start_at.isoformat(),
            "range_end": resolved_end_at.isoformat(),
            "data_range_end": data_end_at.isoformat(),
            "available_bars": len(rows),
            "eligible_replay_timestamps": len(eligible_timestamps),
            "variant_count": len(variant_rows),
            "window_days": list(window_days),
            "friction": {
                "execution_spread_bps": self.config.shadow_execution_spread_bps,
                "entry_slippage_bps": self.config.shadow_entry_slippage_bps,
                "exit_slippage_bps": self.config.shadow_exit_slippage_bps,
                "fixed_round_trip_cost_usd": self.config.shadow_fixed_round_trip_cost_usd,
                "reference_notional_usd": self.config.paper_execution_default_notional_usd,
            },
            "variants": variant_rows,
            "notes": [
                "Read-only sensitivity sweep. No paper/live approvals, gates, or broker routes were changed.",
                "Trades opened/closed are simulated shadow replay proposals/outcomes, not broker paper trades.",
                "Survival status is pass only when a window has at least 10 outcomes, positive average net return, and win_rate >= 0.50.",
            ],
        }

    def render_sensitivity(self, *, report: dict[str, Any] | None = None, top_variants: int = 30) -> str:
        report = report or self.build_sensitivity_report(timeframe="15Min")
        if report.get("status") != "ok":
            return f"Momentum Breakout Sensitivity Sweep\nStatus: {report.get('status', 'unknown')}"
        lines = [
            "Momentum Breakout Sensitivity Sweep",
            (
                f"strategy={report.get('strategy_id', '-')}/{report.get('profile_id', '-')}"
                f" | timeframe={report.get('timeframe', '-')}"
                f" | backend={report.get('backend', '-')}"
            ),
            (
                f"range={report.get('range_start', '-')}..{report.get('range_end', '-')}"
                f" | bars={report.get('available_bars', 0)}"
                f" | eligible_timestamps={report.get('eligible_replay_timestamps', 0)}"
                f" | variants={report.get('variant_count', 0)}"
            ),
            "",
            "Top Variants",
        ]
        header = (
            "variant | raw | proposals | outcomes | avg_gross | avg_net | "
            "cum_net | win | avg_win | avg_loss | max_dd | trades_30d | windows | symbols"
        )
        lines.append(header)
        for row in list(report.get("variants", []) or [])[: max(1, top_variants)]:
            symbols = ",".join(item["symbol"] for item in list(row.get("symbols_traded", []) or [])[:6]) or "-"
            windows = ",".join(
                f"{days}d:{dict(row.get('windows', {}) or {}).get(str(days), {}).get('survival_status', '-')}"
                for days in report.get("window_days", []) or []
            )
            lines.append(
                " | ".join(
                    [
                        str(row.get("variant_id", "-")),
                        str(int(row.get("raw_breakout_signals", 0) or 0)),
                        str(int(row.get("proposals_created", 0) or 0)),
                        str(int(row.get("outcomes_recorded", 0) or 0)),
                        f"{float(row.get('gross_return_avg_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('net_return_avg_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('net_return_cumulative_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('win_rate', 0.0) or 0.0):.3f}",
                        f"{float(row.get('average_win_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('average_loss_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('max_drawdown_pct', 0.0) or 0.0):.3f}",
                        f"{float(row.get('trades_per_30_days', 0.0) or 0.0):.2f}",
                        windows,
                        symbols,
                    ]
                )
            )
        baseline = next(
            (row for row in list(report.get("variants", []) or []) if row.get("variant_id") == "baseline_current"),
            None,
        )
        if baseline:
            lines.extend(
                [
                    "",
                    "Baseline Current",
                    (
                        f"outcomes={baseline.get('outcomes_recorded', 0)}"
                        f" | avg_net={float(baseline.get('net_return_avg_pct', 0.0) or 0.0):.3f}"
                        f" | win_rate={float(baseline.get('win_rate', 0.0) or 0.0):.3f}"
                        f" | trades_per_30d={float(baseline.get('trades_per_30_days', 0.0) or 0.0):.2f}"
                    ),
                ]
            )
        for note in list(report.get("notes", []) or []):
            lines.append(f"- note={note}")
        return "\n".join(lines)

    def persist_sensitivity_rejection(
        self,
        *,
        report: dict[str, Any] | None = None,
        days: int | None = None,
        timeframe: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
        max_timestamps: int | None = None,
    ) -> dict[str, Any]:
        sweep = report or self.build_sensitivity_report(
            days=days,
            timeframe=timeframe or "15Min",
            start_at=start_at,
            end_at=end_at,
            symbols=symbols,
            max_timestamps=max_timestamps,
        )
        if sweep.get("status") != "ok":
            return {
                "status": "not_persisted",
                "reason": str(sweep.get("status", "sweep_failed") or "sweep_failed"),
                "safety_statement": "Research-only persistence. No paper/live approvals, gates, or broker routes were changed.",
            }
        variants = list(sweep.get("variants", []) or [])
        baseline = next((row for row in variants if row.get("variant_id") == "baseline_current"), None)
        if baseline is None:
            baseline = variants[0] if variants else {}
        assessment = self._sweep_rejection_assessment(sweep=sweep, baseline=baseline)
        if not assessment["should_persist_rejection"]:
            return {
                "status": "not_persisted",
                "reason": str(assessment.get("reason", "") or "sweep_did_not_meet_rejection_persistence_rules"),
                "assessment": assessment,
                "safety_statement": "Research-only persistence. No paper/live approvals, gates, or broker routes were changed.",
            }

        strategy = MomentumVolatilityBreakoutStrategy()
        profile = strategy.build_profiles(self.config)[0]
        resolved_timeframe = str(sweep.get("timeframe", "") or timeframe or "15Min")
        service = StrategyVariantResearchService(config=self.config, usage_ledger=self.usage_ledger)
        now = datetime.now().astimezone()
        baseline_params = service._variant_params_from_profile(profile)
        baseline_definition = self.usage_ledger.ensure_strategy_variant_definition(
            variant_id=service._build_variant_id(
                base_strategy_id=profile.strategy_id,
                profile_id=profile.profile_id,
                timeframe=resolved_timeframe,
                params=baseline_params,
            ),
            base_strategy_id=profile.strategy_id,
            profile_id=profile.profile_id,
            timeframe=resolved_timeframe,
            params=baseline_params,
            created_at=now,
            created_by="momentum_breakout_sensitivity_sweep",
            generation_reason="baseline_profile",
            evaluation_status="pending",
        )
        symbols_tested = sorted(
            {
                str(item.get("symbol", "") or "").upper()
                for row in variants
                for item in list(row.get("symbols_traded", []) or [])
                if str(item.get("symbol", "") or "").strip()
            }
        )
        raw_payload = {
            "report_type": "momentum_breakout_sensitivity_sweep",
            "recommendation": "rejected_research",
            "small_subset_test_reason": "full_available_history_tested",
            "sample_size_status": "sufficient",
            "reason": "completed_sensitivity_sweep_rejected_or_parked",
            "blocker_reasons": [
                "all_variants_negative_avg_net_after_costs",
                "no_variant_survived_30_90_180_365_windows",
                "volume_atr_loosening_worsened_net_return_or_drawdown",
                "cooldown_top_n_changes_did_not_rescue_edge",
                "net_return_below_threshold",
                "win_rate_below_threshold",
            ],
            "net_return_summary": {"avg_pct": float(baseline.get("net_return_avg_pct", 0.0) or 0.0)},
            "win_rate_summary": {"avg": float(baseline.get("win_rate", 0.0) or 0.0)},
            "baseline": baseline,
            "assessment": assessment,
            "sweep": {
                "range_start": sweep.get("range_start"),
                "range_end": sweep.get("range_end"),
                "available_bars": int(sweep.get("available_bars", 0) or 0),
                "eligible_replay_timestamps": int(sweep.get("eligible_replay_timestamps", 0) or 0),
                "variant_count": int(sweep.get("variant_count", 0) or len(variants)),
                "window_days": list(sweep.get("window_days", []) or []),
                "friction": dict(sweep.get("friction", {}) or {}),
            },
            "variants": [
                {
                    "variant_id": row.get("variant_id"),
                    "label": row.get("label"),
                    "parameters": dict(row.get("parameters", {}) or {}),
                    "raw_breakout_signals": int(row.get("raw_breakout_signals", 0) or 0),
                    "proposals_created": int(row.get("proposals_created", 0) or 0),
                    "trades_opened": int(row.get("trades_opened", 0) or 0),
                    "outcomes_recorded": int(row.get("outcomes_recorded", 0) or 0),
                    "gross_return_avg_pct": float(row.get("gross_return_avg_pct", 0.0) or 0.0),
                    "net_return_avg_pct": float(row.get("net_return_avg_pct", 0.0) or 0.0),
                    "net_return_cumulative_pct": float(row.get("net_return_cumulative_pct", 0.0) or 0.0),
                    "win_rate": float(row.get("win_rate", 0.0) or 0.0),
                    "average_win_pct": float(row.get("average_win_pct", 0.0) or 0.0),
                    "average_loss_pct": float(row.get("average_loss_pct", 0.0) or 0.0),
                    "max_drawdown_pct": float(row.get("max_drawdown_pct", 0.0) or 0.0),
                    "trades_per_30_days": float(row.get("trades_per_30_days", 0.0) or 0.0),
                    "survives_recent_windows": bool(row.get("survives_recent_windows")),
                }
                for row in variants
            ],
            "evaluated_at": now.isoformat(),
        }
        evaluation = self.usage_ledger.record_strategy_variant_evaluation(
            evaluation_id=f"momentum-breakout-sweep-rejection-{now.strftime('%Y%m%d-%H%M%S-%f')}",
            variant_id=str(baseline_definition.get("variant_id", "") or ""),
            base_strategy_id=profile.strategy_id,
            profile_id=profile.profile_id,
            timeframe=resolved_timeframe,
            replay_id="momentum-breakout-sensitivity-sweep",
            cycle_id="momentum-breakout-sensitivity-rejection",
            dataset_id=f"historical-bars:{resolved_timeframe}:{sweep.get('range_start', '')}:{sweep.get('range_end', '')}",
            asset_class="equity",
            symbols_tested=symbols_tested,
            sample_size=int(baseline.get("outcomes_recorded", 0) or 0),
            gross_return=float(baseline.get("gross_return_avg_pct", 0.0) or 0.0),
            net_return_after_costs=float(baseline.get("net_return_avg_pct", 0.0) or 0.0),
            fees_cost=0.0,
            spread_cost=0.0,
            slippage_cost=0.0,
            win_rate=float(baseline.get("win_rate", 0.0) or 0.0),
            drawdown=baseline.get("max_drawdown_pct"),
            baseline_variant_id=str(baseline_definition.get("variant_id", "") or ""),
            baseline_strategy_key=f"{profile.strategy_id}/{profile.profile_id}/{resolved_timeframe}",
            baseline_net_return_after_costs=float(baseline.get("net_return_avg_pct", 0.0) or 0.0),
            baseline_win_rate=float(baseline.get("win_rate", 0.0) or 0.0),
            beats_baseline=False,
            beats_thresholds=False,
            recommended_status="rejected",
            evaluated_at=now,
            notes="Parked/rejected from completed momentum breakout sensitivity sweep. No paper/live approval changed.",
            raw=raw_payload,
        )
        self.usage_ledger.update_strategy_variant_definition_status(
            variant_id=str(baseline_definition.get("variant_id", "") or ""),
            evaluation_status="rejected",
            latest_evaluation_at=now,
            notes=json.dumps(
                {
                    "lifecycle_status": "parked_until_new_data",
                    "research_status": "exhausted",
                    "reason": "completed_momentum_breakout_sensitivity_sweep_rejected",
                    "sweep_evaluation_id": evaluation.get("evaluation_id"),
                    "updated_at": now.isoformat(),
                },
                sort_keys=True,
            ),
        )
        return {
            "status": "persisted",
            "strategy_id": profile.strategy_id,
            "profile_id": profile.profile_id,
            "timeframe": resolved_timeframe,
            "variant_id": str(baseline_definition.get("variant_id", "") or ""),
            "evaluation_id": str(evaluation.get("evaluation_id", "") or ""),
            "assessment": assessment,
            "next_safe_operator_command": ".venv-mac/bin/python main.py --strategy-portfolio-research-planner",
            "safety_statement": "Research-only persistence. No paper/live approvals, gates, or broker routes were changed.",
        }

    def render_persisted_sensitivity_rejection(self, *, report: dict[str, Any]) -> str:
        lines = [
            "Momentum Breakout Sensitivity Rejection Persistence",
            f"status={report.get('status', '-')}",
            f"strategy={report.get('strategy_id', '-')}/{report.get('profile_id', '-')}/{report.get('timeframe', '-')}",
            f"variant_id={report.get('variant_id', '-') or '-'}",
            f"evaluation_id={report.get('evaluation_id', '-') or '-'}",
        ]
        assessment = dict(report.get("assessment", {}) or {})
        if assessment:
            lines.extend(
                [
                    f"all_variants_negative_avg_net={assessment.get('all_variants_negative_avg_net', 'no')}",
                    f"no_variant_survived_recent_windows={assessment.get('no_variant_survived_recent_windows', 'no')}",
                    f"cooldown_top_n_did_not_rescue_edge={assessment.get('cooldown_top_n_did_not_rescue_edge', 'no')}",
                    f"volume_atr_loosening_did_not_rescue_edge={assessment.get('volume_atr_loosening_did_not_rescue_edge', 'no')}",
                ]
            )
        lines.append(f"reason={report.get('reason', '') or ''}")
        lines.append(f"next_safe_operator_command={report.get('next_safe_operator_command', '') or ''}")
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)

    def _sweep_rejection_assessment(
        self,
        *,
        sweep: dict[str, Any],
        baseline: dict[str, Any],
    ) -> dict[str, Any]:
        variants = list(sweep.get("variants", []) or [])
        if not variants:
            return {
                "should_persist_rejection": False,
                "reason": "no_sweep_variants",
            }
        all_negative = all(float(row.get("net_return_avg_pct", 0.0) or 0.0) < 0.0 for row in variants)
        no_survivors = not any(bool(row.get("survives_recent_windows")) for row in variants)
        adjustable = [
            row for row in variants
            if str(row.get("variant_id", "") or "").startswith(("volume_", "atr_", "mild_"))
        ]
        cooldown_top_n = [
            row for row in variants
            if str(row.get("variant_id", "") or "").startswith(("cooldown_", "top_n_"))
        ]
        volume_atr_no_rescue = bool(adjustable) and all(
            float(row.get("net_return_avg_pct", 0.0) or 0.0) < 0.0
            and not bool(row.get("survives_recent_windows"))
            for row in adjustable
        )
        cooldown_top_n_no_rescue = bool(cooldown_top_n) and all(
            float(row.get("net_return_avg_pct", 0.0) or 0.0) < 0.0
            and not bool(row.get("survives_recent_windows"))
            for row in cooldown_top_n
        )
        should_persist = all_negative and no_survivors and volume_atr_no_rescue and cooldown_top_n_no_rescue
        reason = (
            "completed_sweep_all_variants_failed_after_costs"
            if should_persist
            else "sweep_does_not_show_universal_negative_after_costs"
        )
        return {
            "should_persist_rejection": should_persist,
            "reason": reason,
            "baseline_outcomes_recorded": int(baseline.get("outcomes_recorded", 0) or 0),
            "baseline_net_return_avg_pct": float(baseline.get("net_return_avg_pct", 0.0) or 0.0),
            "baseline_win_rate": float(baseline.get("win_rate", 0.0) or 0.0),
            "baseline_max_drawdown_pct": float(baseline.get("max_drawdown_pct", 0.0) or 0.0),
            "all_variants_negative_avg_net": "yes" if all_negative else "no",
            "no_variant_survived_recent_windows": "yes" if no_survivors else "no",
            "volume_atr_loosening_did_not_rescue_edge": "yes" if volume_atr_no_rescue else "no",
            "cooldown_top_n_did_not_rescue_edge": "yes" if cooldown_top_n_no_rescue else "no",
            "variant_count": len(variants),
        }

    def _classify_candidate(self, *, profile: Any, candidate: dict[str, Any]) -> str:
        if str(candidate.get("asset_class", "") or "") not in profile.asset_classes:
            return "reject.asset_class_not_allowed"
        if not str(candidate.get("canonical_instrument_id", "") or "").strip():
            return "reject.missing_instrument_identity"
        entry_price = self._to_float(candidate.get("close_price"))
        if entry_price is None or entry_price <= 0:
            return "reject.missing_entry_price"
        if not bool(candidate.get("technical_context_ready")):
            return "reject.technical_context_not_ready"
        breakout_high = self._to_float(candidate.get("breakout_high_20"))
        average_volume = self._to_float(candidate.get("avg_volume_20"))
        atr_value = self._to_float(candidate.get("atr_20"))
        atr_pct = self._to_float(candidate.get("atr_pct_20"))
        volume_ratio = self._to_float(candidate.get("volume_ratio_20"))
        if breakout_high is None or average_volume is None or atr_value is None or atr_value <= 0:
            return "reject.missing_breakout_context"
        if atr_pct is None or volume_ratio is None:
            return "reject.missing_confirmation_context"
        if not bool(candidate.get("price_trigger_20")):
            return "reject.price_trigger_missing"
        if volume_ratio <= float(profile.parameters["volume_surge_multiple"]):
            return "reject.volume_ratio_below_min"
        if atr_pct <= float(profile.parameters["atr_floor_pct"]):
            return "reject.atr_below_floor"
        signal_score = self._score_candidate(candidate=candidate)
        if signal_score < float(profile.min_signal_score):
            return "reject.score_below_min"
        return "pass_signal"

    def _is_raw_breakout_candidate(self, *, profile: Any, candidate: dict[str, Any]) -> bool:
        if str(candidate.get("asset_class", "") or "") not in profile.asset_classes:
            return False
        if not str(candidate.get("canonical_instrument_id", "") or "").strip():
            return False
        entry_price = self._to_float(candidate.get("close_price"))
        if entry_price is None or entry_price <= 0:
            return False
        if not bool(candidate.get("technical_context_ready")):
            return False
        breakout_high = self._to_float(candidate.get("breakout_high_20"))
        if breakout_high is None or breakout_high <= 0:
            return False
        return bool(candidate.get("price_trigger_20"))

    def _default_sweep_variants(self, *, profile: Any) -> list[_SweepVariant]:
        base_volume = float(profile.parameters.get("volume_surge_multiple", 2.0) or 2.0)
        base_atr = float(profile.parameters.get("atr_floor_pct", 1.0) or 1.0)
        base_lookback = int(profile.parameters.get("lookback_periods", 20) or 20)
        base_cooldown = int(self.config.shadow_proposal_cooldown_minutes or 60)
        base_top_n = int(profile.max_signals_per_tick or 2)
        base_proposal_limit = int(self.config.shadow_proposal_limit or 3)

        def variant(
            variant_id: str,
            label: str,
            *,
            volume: float = base_volume,
            atr: float = base_atr,
            lookback: int = base_lookback,
            cooldown: int = base_cooldown,
            top_n: int = base_top_n,
            proposal_limit: int | None = None,
        ) -> _SweepVariant:
            return _SweepVariant(
                variant_id=variant_id,
                label=label,
                volume_ratio_min=round(float(volume), 6),
                atr_floor_pct=round(float(atr), 6),
                lookback_periods=max(2, int(lookback)),
                cooldown_minutes=max(0, int(cooldown)),
                top_n=max(1, int(top_n)),
                proposal_limit=max(1, int(proposal_limit if proposal_limit is not None else max(base_proposal_limit, top_n))),
            )

        return [
            variant("baseline_current", "Current filters"),
            variant("volume_1_25", "Lower volume confirmation to 1.25x", volume=1.25),
            variant("volume_1_50", "Lower volume confirmation to 1.50x", volume=1.50),
            variant("volume_1_75", "Lower volume confirmation to 1.75x", volume=1.75),
            variant("volume_2_50", "Raise volume confirmation to 2.50x", volume=2.50),
            variant("volume_3_00", "Raise volume confirmation to 3.00x", volume=3.00),
            variant("atr_0_50", "Lower ATR floor to 0.50%", atr=0.50),
            variant("atr_0_75", "Lower ATR floor to 0.75%", atr=0.75),
            variant("atr_1_25", "Raise ATR floor to 1.25%", atr=1.25),
            variant("atr_1_50", "Raise ATR floor to 1.50%", atr=1.50),
            variant("lookback_10", "10-bar breakout lookback", lookback=10),
            variant("lookback_30", "30-bar breakout lookback", lookback=30),
            variant("lookback_50", "50-bar breakout lookback", lookback=50),
            variant("cooldown_15", "15-minute proposal cooldown", cooldown=15),
            variant("cooldown_30", "30-minute proposal cooldown", cooldown=30),
            variant("cooldown_120", "120-minute proposal cooldown", cooldown=120),
            variant("top_n_1", "Top 1 signal per timestamp", top_n=1, proposal_limit=1),
            variant("top_n_3", "Top 3 signals per timestamp", top_n=3, proposal_limit=3),
            variant("top_n_5", "Top 5 signals per timestamp", top_n=5, proposal_limit=5),
            variant("mild_less_strict", "Volume 1.50x and ATR 0.75%", volume=1.50, atr=0.75),
            variant("mild_more_strict", "Volume 2.50x and ATR 1.25%", volume=2.50, atr=1.25),
        ]

    def _signals_for_variant(
        self,
        *,
        profile: Any,
        variant: _SweepVariant,
        candidates: list[dict[str, Any]],
        rejects: Counter[str],
    ) -> list[dict[str, Any]]:
        signals: list[dict[str, Any]] = []
        for candidate in candidates:
            if str(candidate.get("asset_class", "") or "") not in profile.asset_classes:
                rejects["asset_class_not_allowed"] += 1
                continue
            if not str(candidate.get("canonical_instrument_id", "") or "").strip():
                rejects["missing_instrument_identity"] += 1
                continue
            entry_price = self._to_float(candidate.get("close_price"))
            if entry_price is None or entry_price <= 0:
                rejects["missing_entry_price"] += 1
                continue
            if not bool(candidate.get("technical_context_ready")):
                rejects["technical_context_not_ready"] += 1
                continue
            breakout_high = self._to_float(candidate.get("breakout_high_20"))
            average_volume = self._to_float(candidate.get("avg_volume_20"))
            atr_value = self._to_float(candidate.get("atr_20"))
            atr_pct = self._to_float(candidate.get("atr_pct_20"))
            volume_ratio = self._to_float(candidate.get("volume_ratio_20"))
            if breakout_high is None or average_volume is None or atr_value is None or atr_value <= 0:
                rejects["missing_breakout_context"] += 1
                continue
            if atr_pct is None or volume_ratio is None:
                rejects["missing_confirmation_context"] += 1
                continue
            if not bool(candidate.get("price_trigger_20")):
                rejects["price_trigger_missing"] += 1
                continue
            if volume_ratio <= variant.volume_ratio_min:
                rejects["volume_ratio_below_min"] += 1
                continue
            if atr_pct <= variant.atr_floor_pct:
                rejects["atr_below_floor"] += 1
                continue
            signal_score = self._score_candidate(candidate=candidate)
            if signal_score < float(profile.min_signal_score):
                rejects["score_below_min"] += 1
                continue
            signal = self._build_variant_signal(
                profile=profile,
                candidate=candidate,
                variant=variant,
                signal_score=signal_score,
            )
            if signal:
                signals.append(signal)
        return signals

    def _build_variant_signal(
        self,
        *,
        profile: Any,
        candidate: dict[str, Any],
        variant: _SweepVariant,
        signal_score: float,
    ) -> dict[str, Any] | None:
        entry_price = self._to_float(candidate.get("close_price"))
        atr_value = self._to_float(candidate.get("atr_20"))
        if entry_price is None or entry_price <= 0 or atr_value is None or atr_value <= 0:
            return None
        stop_loss_price = round(
            entry_price - (atr_value * float(profile.parameters["stop_atr_multiple"])),
            8,
        )
        target_price = round(
            entry_price + (atr_value * float(profile.parameters["target_atr_multiple"])),
            8,
        )
        break_even_trigger_price = round(
            entry_price + (atr_value * float(profile.parameters["break_even_atr_multiple"])),
            8,
        )
        if stop_loss_price <= 0 or target_price <= entry_price:
            return None
        entry_price_gbp = self._to_float(candidate.get("close_price_gbp"))
        price_ratio = (
            (entry_price_gbp / entry_price)
            if entry_price_gbp not in (None, 0) and entry_price > 0
            else None
        )
        atr_pct = self._to_float(candidate.get("atr_pct_20")) or 0.0
        volume_ratio = self._to_float(candidate.get("volume_ratio_20")) or 0.0
        breakout_margin_pct = self._to_float(candidate.get("breakout_margin_pct_20")) or 0.0
        confidence = round(
            min(
                0.97,
                0.45
                + min(volume_ratio / 10.0, 0.22)
                + min(atr_pct / 12.0, 0.16)
                + min(max(0.0, breakout_margin_pct) / 5.0, 0.12),
            ),
            6,
        )
        return {
            "strategy_id": profile.strategy_id,
            "strategy_family": profile.family,
            "profile_id": profile.profile_id,
            "variant_id": variant.variant_id,
            "source": str(candidate.get("source", "")),
            "symbol": str(candidate.get("symbol", "")).upper(),
            "asset_class": str(candidate.get("asset_class", "equity") or "equity"),
            "canonical_instrument_id": str(candidate.get("canonical_instrument_id", "")).strip(),
            "venue": str(candidate.get("venue", "")),
            "venue_symbol": str(candidate.get("venue_symbol", "")),
            "direction": "long",
            "signal_rank": 0,
            "signal_score": signal_score,
            "confidence": confidence,
            "entry_price": round(entry_price, 8),
            "entry_price_gbp": round(entry_price_gbp, 8) if entry_price_gbp is not None else None,
            "stop_loss_price": stop_loss_price,
            "stop_loss_price_gbp": self._convert_with_ratio(stop_loss_price, price_ratio),
            "target_price": target_price,
            "target_price_gbp": self._convert_with_ratio(target_price, price_ratio),
            "risk_pct": round(((entry_price - stop_loss_price) / entry_price) * 100.0, 6),
            "target_return_pct": round(((target_price - entry_price) / entry_price) * 100.0, 6),
            "holding_window_code": profile.holding_window_code,
            "holding_window_minutes": profile.holding_window_minutes,
            "movement_pct": self._to_float(candidate.get("movement_pct")),
            "discovery_score": round(self._to_float(candidate.get("discovery_score")) or 0.0, 6),
            "rationale": f"{variant.label} replay sensitivity signal.",
            "note": f"read_only_momentum_breakout_sensitivity:{variant.variant_id}",
            "atr_value": round(atr_value, 8),
            "atr_pct": round(atr_pct, 6),
            "breakout_high_price": self._to_float(candidate.get("breakout_high_20")),
            "avg_volume_lookback": self._to_float(candidate.get("avg_volume_20")),
            "volume_ratio": round(volume_ratio, 6),
            "break_even_trigger_price": break_even_trigger_price,
            "break_even_trigger_price_gbp": self._convert_with_ratio(break_even_trigger_price, price_ratio),
            "trailing_stop_mode": "break_even_next_bar",
        }

    def _group_history_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[
        dict[datetime, list[dict[str, Any]]],
        dict[tuple[str, str], list[dict[str, Any]]],
        dict[tuple[str, str], list[datetime]],
    ]:
        grouped_by_timestamp: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]] = defaultdict(list)
        for row in rows:
            bar_timestamp = row.get("bar_timestamp")
            if not isinstance(bar_timestamp, datetime):
                continue
            normalized = dict(row)
            normalized["captured_at"] = bar_timestamp
            grouped_by_timestamp[bar_timestamp].append(normalized)
            key = (
                str(normalized.get("source", "")),
                str(normalized.get("symbol", "")).upper(),
            )
            bars_by_symbol[key].append(normalized)
            timestamps_by_symbol[key].append(bar_timestamp)
        return grouped_by_timestamp, bars_by_symbol, timestamps_by_symbol

    def _performance_summary(self, *, outcomes: list[dict[str, Any]], days: int) -> dict[str, Any]:
        net_returns = [float(item.get("realized_return_pct", 0.0) or 0.0) for item in outcomes]
        gross_returns = [float(item.get("gross_realized_return_pct", 0.0) or 0.0) for item in outcomes]
        winners = [value for value in net_returns if value > 0]
        losers = [value for value in net_returns if value < 0]
        return {
            "gross_return_avg_pct": round(self._mean(gross_returns), 6),
            "gross_return_cumulative_pct": round(sum(gross_returns), 6),
            "net_return_avg_pct": round(self._mean(net_returns), 6),
            "net_return_cumulative_pct": round(sum(net_returns), 6),
            "win_rate": round(len(winners) / len(net_returns), 6) if net_returns else 0.0,
            "average_win_pct": round(self._mean(winners), 6) if winners else 0.0,
            "average_loss_pct": round(self._mean(losers), 6) if losers else 0.0,
            "max_drawdown_pct": round(self._max_drawdown(net_returns), 6),
            "trades_per_30_days": round((len(outcomes) / max(1, days)) * 30.0, 6),
            "survival_status": self._survival_status(net_returns=net_returns),
        }

    def _survival_status(self, *, net_returns: list[float]) -> str:
        if len(net_returns) < 10:
            return "thin"
        winners = [value for value in net_returns if value > 0]
        win_rate = len(winners) / len(net_returns)
        if self._mean(net_returns) > 0 and win_rate >= 0.5:
            return "pass"
        return "fail"

    def _outcome_in_window(self, *, outcome: dict[str, Any], end_at: datetime, days: int) -> bool:
        proposed_at = self._to_datetime(outcome.get("proposed_at"))
        if proposed_at is None:
            return False
        return end_at - timedelta(days=days) <= proposed_at < end_at

    def _mean(self, values: list[float]) -> float:
        if not values:
            return 0.0
        return sum(values) / len(values)

    def _max_drawdown(self, values: list[float]) -> float:
        cumulative = 0.0
        peak = 0.0
        max_drawdown = 0.0
        for value in values:
            cumulative += value
            peak = max(peak, cumulative)
            max_drawdown = min(max_drawdown, cumulative - peak)
        return max_drawdown

    def _score_candidate(self, *, candidate: dict[str, Any]) -> float:
        volume_ratio = self._to_float(candidate.get("volume_ratio_20")) or 0.0
        atr_pct = self._to_float(candidate.get("atr_pct_20")) or 0.0
        breakout_margin_pct = self._to_float(candidate.get("breakout_margin_pct_20")) or 0.0
        discovery_score = self._to_float(candidate.get("discovery_score")) or 0.0
        return round(
            min(
                100.0,
                42.0
                + (max(0.0, breakout_margin_pct) * 18.0)
                + (min(volume_ratio, 5.0) * 8.0)
                + (min(atr_pct, 6.0) * 4.0)
                + (discovery_score * 2.0),
            ),
            6,
        )

    def _enrich_candidates(
        self,
        *,
        candidates: list[dict[str, Any]],
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]],
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]],
        replay_timestamp: datetime,
        lookback_periods: int,
    ) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        minimum_bars = lookback_periods + 1
        for candidate in candidates:
            source = str(candidate.get("source", "")).strip()
            symbol = str(candidate.get("symbol", "")).upper()
            symbol_key = (source, symbol)
            symbol_history = list(bars_by_symbol.get(symbol_key, []))
            symbol_timestamps = list(timestamps_by_symbol.get(symbol_key, []))
            if not symbol_history or not symbol_timestamps:
                enriched.append(dict(candidate))
                continue
            cutoff = bisect_left(symbol_timestamps, replay_timestamp)
            if cutoff < len(symbol_timestamps) and symbol_timestamps[cutoff] == replay_timestamp:
                cutoff += 1
            history_slice = symbol_history[max(0, cutoff - minimum_bars) : cutoff]
            enriched.append(
                {
                    **candidate,
                    **compute_volatility_breakout_context(
                        bars=history_slice,
                        lookback_periods=lookback_periods,
                    ),
                }
            )
        return enriched

    def _evaluate_holding_window_outcome(
        self,
        *,
        proposal: dict[str, Any],
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]],
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]],
        replay_timestamp: datetime,
        timeframe_minutes: int,
        holding_window_minutes: int,
    ) -> dict[str, Any] | None:
        symbol_key = (str(proposal["source"]), str(proposal["symbol"]))
        symbol_history = list(bars_by_symbol.get(symbol_key, []))
        symbol_timestamps = list(timestamps_by_symbol.get(symbol_key, []))
        if not symbol_history or not symbol_timestamps:
            return None
        future_index = bisect_left(symbol_timestamps, replay_timestamp)
        future_bars = symbol_history[future_index:]
        if not future_bars:
            return None
        for checkpoint in proposal.get("checkpoint_windows", []):
            if int(checkpoint.get("checkpoint_minutes", 0) or 0) != int(holding_window_minutes):
                continue
            due_at = self._to_datetime(checkpoint.get("due_at"))
            if due_at is None:
                return None
            return evaluate_shadow_checkpoint(
                checkpoint={
                    "proposal_id": proposal["proposal_id"],
                    "checkpoint_code": checkpoint["checkpoint_code"],
                    "checkpoint_minutes": checkpoint["checkpoint_minutes"],
                    "due_at": checkpoint["due_at"],
                    "proposed_at": proposal["proposed_at"],
                    "source": proposal["source"],
                    "symbol": proposal["symbol"],
                    "asset_class": proposal["asset_class"],
                    "entry_price": proposal["entry_price"],
                    "entry_price_gbp": proposal.get("entry_price_gbp"),
                    "stop_loss_price": proposal["stop_loss_price"],
                    "target_price": proposal["target_price"],
                    "environment": "paper",
                    "mode": "shadow",
                    "source_environment": "backtest",
                    "data_provider": "historical_store",
                    "execution_provider": "simulator",
                    "risk_pct": proposal.get("risk_pct", 0),
                    "holding_window_code": proposal["holding_window_code"],
                    "holding_window_minutes": proposal["holding_window_minutes"],
                    "break_even_trigger_price": proposal.get("break_even_trigger_price"),
                    "trailing_stop_mode": proposal.get("trailing_stop_mode"),
                    "raw_json": proposal,
                },
                bars=future_bars,
                as_of=due_at + timedelta(minutes=timeframe_minutes),
                execution_spread_bps=self.config.shadow_execution_spread_bps,
                entry_slippage_bps=self.config.shadow_entry_slippage_bps,
                exit_slippage_bps=self.config.shadow_exit_slippage_bps,
                fixed_round_trip_cost_usd=self.config.shadow_fixed_round_trip_cost_usd,
                reference_notional_usd=self.config.paper_execution_default_notional_usd,
                profit_target_ladder_pct=self.config.shadow_profit_target_ladder_pct,
            )
        return None

    def _attach_candidate_context(self, *, proposal: dict[str, Any], candidate: dict[str, Any]) -> None:
        trade_count = self._to_int(candidate.get("trade_count"))
        volume = self._to_int(candidate.get("volume"))
        volume_gbp = self._to_float(candidate.get("volume_gbp"))
        if volume_gbp is None:
            close_price_gbp = self._to_float(candidate.get("close_price_gbp"))
            if close_price_gbp is not None and volume is not None:
                volume_gbp = close_price_gbp * volume
        proposal["movement_pct"] = self._to_float(candidate.get("movement_pct"))
        proposal["discovery_score"] = self._to_float(candidate.get("discovery_score", proposal.get("discovery_score")))
        proposal["trade_count"] = trade_count
        proposal["volume"] = volume
        proposal["volume_gbp"] = volume_gbp
        proposal["liquidity_score"] = liquidity_component(volume=volume, trade_count=trade_count)

    def _load_existing_events(self, *, start_at: datetime, end_at: datetime) -> list[dict[str, Any]]:
        if not hasattr(self.usage_ledger, "list_shadow_proposal_events"):
            return []
        return list(
            self.usage_ledger.list_shadow_proposal_events(
                start_at=start_at - timedelta(minutes=self.config.shadow_proposal_cooldown_minutes),
                end_at=end_at,
            )
        )

    def _cooldown_reject_count(
        self,
        *,
        signal_dicts: list[dict[str, Any]],
        recent_keys: set[tuple[str, str, str]],
    ) -> int:
        count = 0
        for signal in signal_dicts:
            key = (
                str(signal.get("strategy_id", "")),
                str(signal.get("source", "")),
                str(signal.get("symbol", "")).upper(),
            )
            if key in recent_keys:
                count += 1
        return count

    def _basic_validity(self, row: dict[str, Any]) -> tuple[bool, str]:
        open_price = self._to_float(row.get("open_price"))
        high_price = self._to_float(row.get("high_price"))
        low_price = self._to_float(row.get("low_price"))
        close_price = self._to_float(row.get("close_price"))
        if not str(row.get("symbol", "") or "").strip():
            return False, "missing_symbol"
        if close_price is None or close_price <= 0:
            return False, "missing_or_nonpositive_close"
        if open_price is None or high_price is None or low_price is None:
            return False, "missing_ohl"
        if min(open_price, high_price, low_price) <= 0:
            return False, "nonpositive_ohl"
        if high_price < max(open_price, close_price) or low_price > min(open_price, close_price):
            return False, "inconsistent_ohlc"
        return True, "ok"

    def _market_session_valid(self, row: dict[str, Any]) -> tuple[bool, str]:
        timestamp = self._to_datetime(row.get("bar_timestamp"))
        if timestamp is None:
            return False, "missing_bar_timestamp"
        if str(row.get("source", "") or "") != "alpaca_market_data":
            return False, "source_not_equity_market_data"
        ny_time = timestamp.astimezone(ZoneInfo("America/New_York"))
        if ny_time.weekday() >= 5:
            return False, "weekend"
        local_clock = ny_time.time()
        if local_clock < time(9, 30) or local_clock >= time(16, 0):
            return False, "outside_regular_session"
        return True, "ok"

    def _interpret(
        self,
        *,
        available: int,
        raw_breakouts: int,
        proposals: int,
        outcomes: int,
        rejects: Counter[str],
    ) -> str:
        if available <= 0:
            return "No replay-window bars were available for this strategy/timeframe."
        raw_rate = raw_breakouts / max(1, available)
        proposal_rate = proposals / max(1, raw_breakouts)
        if raw_breakouts <= 0:
            return "No raw 20-bar breakouts survived warmup and basic technical context; investigate data continuity or breakout rarity."
        if rejects.get("technical_context_not_ready", 0) > raw_breakouts * 5:
            return "Most candidates never reached technical readiness; history continuity or warmup coverage is the main suspect."
        if rejects.get("volume_ratio_below_min", 0) > raw_breakouts:
            return "Breakouts exist but volume confirmation rejects most of them; the setup may be over-strict for this universe."
        if rejects.get("atr_below_floor", 0) > raw_breakouts:
            return "Breakouts exist but ATR confirmation rejects most of them; volatility floor is the main sample reducer."
        if rejects.get("cooldown", 0) > proposals:
            return "Cooldown is suppressing many otherwise valid signals; rarity may be partly operational rather than technical."
        if raw_rate < 0.001 and proposal_rate > 0.2 and outcomes > 0:
            return "Raw breakouts are naturally rare, but the downstream funnel is not obviously broken."
        if outcomes < max(10, proposals // 2):
            return "Signals/proposals are present, but too few close into holding-window outcomes; inspect future-bar availability."
        return "The funnel shows usable but sparse breakouts; review returns and symbol concentration before treating it as promising."

    def _counter_rows(self, counter: Counter[str]) -> list[dict[str, Any]]:
        return [
            {"symbol": symbol, "count": int(count)}
            for symbol, count in sorted(counter.items(), key=lambda item: (-int(item[1]), item[0]))
        ]

    def _render_symbol_rows(self, rows: list[dict[str, Any]], *, top_symbols: int) -> str:
        trimmed = list(rows)[: max(1, top_symbols)]
        if not trimmed:
            return "- none"
        return "\n".join(
            f"- {str(row.get('symbol', '-') or '-')}: {int(row.get('count', 0) or 0)}"
            for row in trimmed
        )

    def _to_float(self, value: Any) -> float | None:
        try:
            if value in (None, ""):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _to_int(self, value: Any) -> int | None:
        try:
            if value in (None, ""):
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    def _to_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if value in (None, ""):
            return None
        return datetime.fromisoformat(str(value))

    def _convert_with_ratio(self, value: float | None, ratio: float | None) -> float | None:
        if value is None or ratio is None:
            return None
        return round(value * ratio, 8)
