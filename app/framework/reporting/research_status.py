from __future__ import annotations

from datetime import timedelta
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from app.framework.reporting.promotion_gate import PromotionGateReport
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


class ResearchStatusReport:
    DEFAULT_STRATEGY_EXHAUSTION_COOLDOWN_HOURS = 168
    ASSET_CLASS_FIX_MARKERS = (
        "tested_symbols_source",
        "asset_class_resolved",
    )
    WIDENED_HISTORY_FIX_MARKERS = (
        "available_data_start",
        "available_data_end",
        "available_data_days",
        "available_rows",
        "tested_replay_days",
        "tested_replay_windows",
        "tested_symbols",
        "evidence_status",
        "next_automatic_research_action",
    )

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)
        self._coverage_cache: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}

    def build_report(self) -> dict[str, Any]:
        cycle = self._latest_research_cycle()
        if cycle is None:
            return {"status": "not_found", "reason": "No research cycle has been recorded yet."}
        snapshot = cycle.get("state_snapshot_json", {}) if isinstance(cycle, dict) else {}
        state = snapshot.get("research_cycle", {}) if isinstance(snapshot, dict) else {}
        run = snapshot.get("run", {}) if isinstance(snapshot, dict) else {}
        decisions = self.usage_ledger.list_research_cycle_decisions(
            cycle_id=str(cycle.get("tick_id", "") or ""),
            limit=500,
        )
        if not decisions:
            decisions = self.usage_ledger.list_latest_research_cycle_decisions()
        historical_decisions = self.usage_ledger.list_research_cycle_decisions(limit=5000)
        promotion_gate = PromotionGateReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )
        decisions_with_history = [
            self._merge_accumulated_evidence(
                item=item,
                history=historical_decisions,
            )
            for item in decisions
        ]
        snapshot_predates_fix = all(
            self._decision_predates_widened_history_fix(item)
            for item in decisions_with_history
        ) if decisions_with_history else False
        snapshot_predates_asset_class_fix = all(
            self._decision_predates_asset_class_fix(item)
            for item in decisions_with_history
        ) if decisions_with_history else False
        family_summary = self._strategy_family_summary(decisions_with_history)
        current_strategy_pool_exhausted = (
            "yes" if family_summary and all(int(item.get("exhausted", 0) or 0) >= int(item.get("identities", 0) or 0) for item in family_summary) else "no"
        )
        return {
            "status": "ok",
            "status_snapshot_generated_at": datetime.now().astimezone(),
            "source_research_cycle_id": cycle.get("tick_id"),
            "source_research_cycle_started_at": cycle.get("started_at"),
            "snapshot_predates_widened_history_fix": snapshot_predates_fix,
            "snapshot_predates_asset_class_fix": snapshot_predates_asset_class_fix,
            "new_normal_research_cycle_required": snapshot_predates_fix or snapshot_predates_asset_class_fix,
            "research_cycle_id": cycle.get("tick_id"),
            "last_research_cycle_time": cycle.get("started_at"),
            "timeframe": run.get("timeframe"),
            "days": run.get("days"),
            "replay_windows_tested": state.get("replay_windows_tested", []),
            "timeframes_used": state.get("timeframes_used", []),
            "timeframes_skipped": state.get("timeframes_skipped", []),
            "strategies": state.get("strategies", {}),
            "strategy_family_summary": family_summary,
            "current_strategy_pool_exhausted": current_strategy_pool_exhausted,
            "next_action": (
                "generate_new_strategy_ideas"
                if current_strategy_pool_exhausted == "yes"
                else "continue_research_cycle"
            ),
            "decisions": [
                {
                    **item,
                    "broker_paper_approved": bool(
                        (
                            promotion_gate.get_paper_approval(
                                strategy_id=str(item.get("strategy_id", "")),
                                profile_id=str(item.get("profile_id", "")),
                            )
                            or SimpleNamespace(paper_approved=False)
                        ).paper_approved
                    ),
                }
                for item in decisions_with_history
            ],
            "allocation_guardrails": state.get("allocation_guardrails", {}),
            "crypto_pullback_forward_validation_watch": self._crypto_pullback_forward_validation_watch(),
            "live_execution_remains_disabled": True,
        }

    def render(self) -> str:
        report = self.build_report()
        if report.get("status") != "ok":
            return (
                "Research Status\n"
                f"Status: {report.get('status', 'unknown')}\n"
                f"Reason: {report.get('reason', '-')}"
            )
        lines = [
            "Research Status",
            (
                f"last_research_cycle_time={self._fmt_dt(report.get('last_research_cycle_time'))}"
                f" | research_cycle_id={report.get('research_cycle_id', '-')}"
                f" | timeframe={report.get('timeframe', '-')}"
                f" | days={report.get('days', '-')}"
            ),
            (
                f"status_snapshot_generated_at={self._fmt_dt(report.get('status_snapshot_generated_at'))}"
                f" | source_research_cycle_id={report.get('source_research_cycle_id', '-')}"
                f" | source_research_cycle_started_at={self._fmt_dt(report.get('source_research_cycle_started_at'))}"
            ),
            (
                f"snapshot_predates_widened_history_fix={'yes' if report.get('snapshot_predates_widened_history_fix') else 'no'}"
                f" | new_normal_research_cycle_required={'yes' if report.get('new_normal_research_cycle_required') else 'no'}"
            ),
            f"snapshot_predates_asset_class_fix={'yes' if report.get('snapshot_predates_asset_class_fix') else 'no'}",
            f"replay_windows_tested={len(report.get('replay_windows_tested', []) or [])}",
            f"timeframes_used={','.join(report.get('timeframes_used', []) or ['-'])}",
            f"current_strategy_pool_exhausted={report.get('current_strategy_pool_exhausted', 'no')}",
            f"next_action={report.get('next_action', '-')}",
        ]
        skipped = report.get("timeframes_skipped", []) or []
        if skipped:
            lines.append(
                "timeframes_skipped="
                + ",".join(
                    f"{item.get('timeframe', '-')}/{item.get('reason', '-')}" for item in skipped
                )
            )
        guardrails = report.get("allocation_guardrails", {}) or {}
        lines.append(
            "backtest_evidence_in_allocation="
            f"paper:{'yes' if guardrails.get('include_backtest_evidence_in_paper_fitness') else 'no'}"
            f"/live:{'yes' if guardrails.get('include_backtest_evidence_in_live_fitness') else 'no'}"
        )
        watch = dict(report.get("crypto_pullback_forward_validation_watch", {}) or {})
        if watch:
            lines.append(
                "crypto_pullback_forward_watch="
                f"branches={watch.get('branch_count_under_forward_watch', 0)}"
                f" | newest_freeze_timestamp={self._fmt_dt(watch.get('newest_freeze_timestamp'))}"
                f" | new_forward_decisions_since_freeze={watch.get('new_forward_decisions_since_freeze', 0)}"
                f" | best_forward_verdict={watch.get('best_forward_verdict', '-')}"
                f" | any_confirming={watch.get('any_branch_confirming', '-')}"
                f" | any_degrading={watch.get('any_branch_degrading', '-')}"
                f" | any_failed={watch.get('any_branch_failed', '-')}"
                f" | paper_approval_reminder={watch.get('paper_approval_reminder', '-')}"
            )
        decisions = report.get("decisions", []) or []
        if not decisions:
            lines.append("strategies_evaluated=none")
        else:
            for item in decisions:
                lines.append(
                    f"strategy={item.get('strategy_id', '-')}"
                    f" | profile={item.get('profile_id', '-')}"
                    f" | timeframe={item.get('timeframe', '-')}"
                    f" | asset_class={item.get('asset_class', '-')}"
                )
                lines.append(
                    f"- recommendation={item.get('recommendation', '-')}"
                    f" | windows_tested={int(item.get('windows_tested_count', 0) or 0)}"
                    f" | tested_replay_days={int(item.get('tested_replay_days', 0) or 0)}"
                    f" | sample_size_status={item.get('sample_size_status', '-')}"
                    f" | data_integrity_status={item.get('data_integrity_status', '-')}"
                )
                lines.append(
                    f"- available_data_start={self._fmt_dt(item.get('available_data_start'))}"
                    f" | available_data_end={self._fmt_dt(item.get('available_data_end'))}"
                    f" | available_data_days={int(item.get('available_data_days', 0) or 0)}"
                    f" | available_rows={int(item.get('available_rows', 0) or 0)}"
                )
                lines.append(
                    f"- tested_replay_windows={int(item.get('tested_replay_windows', item.get('windows_tested_count', 0)) or 0)}"
                    f" | tested_symbols={','.join(item.get('tested_symbols', []) or ['-'])}"
                    f" | tested_symbols_source={item.get('tested_symbols_source', '-')}"
                    f" | evidence_status={item.get('evidence_status', '-')}"
                )
                gross = item.get("gross_return_summary_json", {}) or {}
                net = item.get("net_return_summary_json", {}) or {}
                win = item.get("win_rate_summary_json", {}) or {}
                lines.append(
                    f"- gross_performance_pct={gross.get('avg_pct', 0)}"
                    f" | net_performance_pct={net.get('avg_pct', 0)}"
                    f" | net_win_rate={win.get('avg', 0)}"
                    f" | outcomes_recorded={int(item.get('outcomes_recorded', 0) or 0)}"
                )
                lines.append(
                    f"- blocker_reasons={','.join(item.get('blocker_reasons_json', []) or ['none'])}"
                )
                lines.append(
                    f"- small_subset_test_reason={item.get('small_subset_test_reason', '-')}"
                    f" | next_automatic_research_action={item.get('next_automatic_research_action', '-') or '-'}"
                )
                lines.append(
                    f"- broker_paper_approved={'yes' if item.get('broker_paper_approved') else 'no'}"
                )
        family_summary = list(report.get("strategy_family_summary", []) or [])
        for item in family_summary:
            lines.append(
                "strategy_family="
                f"{item.get('strategy_family_id', '-')}"
                f" | active={int(item.get('active', 0) or 0)}"
                f" | under_tested={int(item.get('under_tested', 0) or 0)}"
                f" | rejected={int(item.get('rejected', 0) or 0)}"
                f" | exhausted={int(item.get('exhausted', 0) or 0)}"
                f" | parked_until={item.get('parked_until', '-') or '-'}"
                f" | next_action={item.get('next_action', '-') or '-'}"
            )
        lines.append(
            "live_execution_status=disabled_manual_only"
        )
        return "\n".join(lines)

    def _crypto_pullback_forward_validation_watch(self) -> dict[str, Any]:
        try:
            from app.framework.reporting.crypto_pullback_forward_watch_status import (
                CryptoPullbackForwardWatchStatus,
            )

            return CryptoPullbackForwardWatchStatus(
                config=self.config,
                usage_ledger=self.usage_ledger,
            ).build_summary()
        except Exception as exc:
            return {
                "status": "unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "branch_count_under_forward_watch": 0,
                "newest_freeze_timestamp": "-",
                "new_forward_decisions_since_freeze": 0,
                "best_forward_verdict": "too_early",
                "any_branch_confirming": "no",
                "any_branch_degrading": "no",
                "any_branch_failed": "no",
                "paper_approval_reminder": "no_branch_paper_approved; monitoring_only",
            }

    def _latest_research_cycle(self) -> dict[str, Any] | None:
        for row in self.usage_ledger.list_recent_tick_runs(limit=200):
            snapshot = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            run = snapshot.get("run", {}) if isinstance(snapshot, dict) else {}
            if str(run.get("pipeline", "") or "") == "research_cycle":
                return row
        return None

    def _fmt_dt(self, value: Any) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value or "-")

    def _merge_accumulated_evidence(
        self,
        *,
        item: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        strategy_id = str(item.get("strategy_id", "") or "")
        profile_id = str(item.get("profile_id", "") or "")
        timeframe = str(item.get("timeframe", "") or "")
        matching = [
            row
            for row in history
            if str(row.get("strategy_id", "") or "") == strategy_id
            and str(row.get("profile_id", "") or "") == profile_id
            and str(row.get("timeframe", "") or "") == timeframe
        ]
        if not matching:
            return self._enrich_decision_from_current_store(dict(item))
        merged = dict(item)
        merged["available_data_start"] = self._min_datetime(
            [self._read_raw_value(row, "available_data_start") for row in matching]
        )
        merged["available_data_end"] = self._max_datetime(
            [self._read_raw_value(row, "available_data_end") for row in matching]
        )
        merged["available_data_days"] = max(
            int(self._read_raw_value(row, "available_data_days") or 0) for row in matching
        )
        merged["available_rows"] = max(
            int(self._read_raw_value(row, "available_rows") or 0) for row in matching
        )
        merged["tested_replay_days"] = max(
            int(self._read_raw_value(row, "tested_replay_days") or 0) for row in matching
        )
        merged["tested_replay_windows"] = max(
            int(self._read_raw_value(row, "tested_replay_windows") or row.get("windows_tested_count", 0) or 0)
            for row in matching
        )
        tested_symbols, tested_symbols_source = self._resolved_tested_symbols(
            item=merged,
            matching=matching,
        )
        merged["asset_class"] = self._asset_class_for_item(merged)
        merged["tested_symbols"] = tested_symbols
        merged["tested_symbols_source"] = tested_symbols_source
        evidence_statuses = {
            str(self._read_raw_value(row, "evidence_status") or "").strip()
            for row in matching
            if str(self._read_raw_value(row, "evidence_status") or "").strip()
        }
        if "under_tested_not_data_missing" in evidence_statuses:
            merged["evidence_status"] = "under_tested_not_data_missing"
        elif "data_gap" in evidence_statuses:
            merged["evidence_status"] = "data_gap"
        else:
            merged["evidence_status"] = str(
                self._read_raw_value(matching[0], "evidence_status") or merged.get("evidence_status", "")
            )
        merged["small_subset_test_reason"] = str(
            self._read_raw_value(matching[0], "small_subset_test_reason")
            or merged.get("small_subset_test_reason", "")
        )
        merged["next_automatic_research_action"] = str(
            self._read_raw_value(matching[0], "next_automatic_research_action")
            or merged.get("next_automatic_research_action", "")
        )
        return self._enrich_decision_from_current_store(merged)

    def _enrich_decision_from_current_store(self, item: dict[str, Any]) -> dict[str, Any]:
        merged = dict(item)
        if int(merged.get("tested_replay_days", 0) or 0) <= 0:
            merged["tested_replay_days"] = self._tested_replay_days_fallback(merged)
        if int(merged.get("tested_replay_windows", 0) or 0) <= 0:
            merged["tested_replay_windows"] = int(
                merged.get("windows_tested_count", 0) or 0
            )
        merged["asset_class"] = self._asset_class_for_item(merged)
        tested_symbols, tested_symbols_source = self._resolved_tested_symbols(
            item=merged,
            matching=[],
        )
        merged["tested_symbols"] = tested_symbols
        merged["tested_symbols_source"] = tested_symbols_source
        needs_coverage = (
            int(merged.get("available_data_days", 0) or 0) <= 0
            or int(merged.get("available_rows", 0) or 0) <= 0
            or not merged.get("available_data_start")
            or not merged.get("available_data_end")
        )
        if needs_coverage:
            coverage = self._coverage_from_current_store(merged)
            if coverage:
                merged["available_data_start"] = coverage.get("available_data_start")
                merged["available_data_end"] = coverage.get("available_data_end")
                merged["available_data_days"] = int(coverage.get("available_data_days", 0) or 0)
                merged["available_rows"] = int(coverage.get("available_rows", 0) or 0)
        if not str(merged.get("small_subset_test_reason", "") or "").strip():
            merged["small_subset_test_reason"] = self._small_subset_reason_fallback(merged)
        if not str(merged.get("evidence_status", "") or "").strip():
            merged["evidence_status"] = self._evidence_status_fallback(merged)
        if not str(merged.get("next_automatic_research_action", "") or "").strip():
            merged["next_automatic_research_action"] = self._next_action_fallback(merged)
        return merged

    def _decision_predates_widened_history_fix(self, item: dict[str, Any]) -> bool:
        raw = item.get("raw_json", {}) if isinstance(item.get("raw_json", {}), dict) else {}
        if not raw:
            return True
        return not any(key in raw for key in self.WIDENED_HISTORY_FIX_MARKERS)

    def _decision_predates_asset_class_fix(self, item: dict[str, Any]) -> bool:
        raw = item.get("raw_json", {}) if isinstance(item.get("raw_json", {}), dict) else {}
        if not raw:
            return True
        return not any(key in raw for key in self.ASSET_CLASS_FIX_MARKERS)

    def _strategy_family_summary(self, decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in decisions:
            family_id = str(item.get("strategy_id", "") or "")
            grouped.setdefault(family_id, []).append(item)
        summary: list[dict[str, Any]] = []
        for family_id, rows in sorted(grouped.items()):
            active = 0
            under_tested = 0
            rejected = 0
            exhausted = 0
            parked_until_values: list[str] = []
            for row in rows:
                exhaustion = self._decision_exhaustion_state(row)
                if bool(exhaustion.get("active")):
                    exhausted += 1
                    parked_until_values.append(str(exhaustion.get("parked_until", "") or ""))
                    continue
                recommendation = str(row.get("recommendation", "") or "")
                sample_status = str(row.get("sample_size_status", "") or "")
                evidence_status = str(row.get("evidence_status", "") or "")
                if recommendation == "rejected_research":
                    rejected += 1
                elif recommendation in {"paper_candidate", "promising_research", "paper_sim_candidate"}:
                    active += 1
                elif sample_status != "sufficient" or evidence_status in {"under_tested_not_data_missing", "data_gap"}:
                    under_tested += 1
                else:
                    rejected += 1
            identities = len(rows)
            next_action = "generate_new_strategy_ideas" if identities and exhausted >= identities else "continue_research_cycle"
            summary.append(
                {
                    "strategy_family_id": family_id,
                    "identities": identities,
                    "active": active,
                    "under_tested": under_tested,
                    "rejected": rejected,
                    "exhausted": exhausted,
                    "parked_until": max(parked_until_values) if parked_until_values else "",
                    "next_action": next_action,
                }
            )
        return summary

    def _decision_exhaustion_state(self, item: dict[str, Any]) -> dict[str, Any]:
        recommendation = str(item.get("recommendation", "") or "")
        subset_reason = str(item.get("small_subset_test_reason", "") or "")
        sample_status = str(item.get("sample_size_status", "") or "")
        net_avg = (
            float(item.get("net_return_summary_json", {}).get("avg_pct", 0.0) or 0.0)
            if isinstance(item.get("net_return_summary_json"), dict)
            else 0.0
        )
        win_rate = (
            float(item.get("win_rate_summary_json", {}).get("avg", 0.0) or 0.0)
            if isinstance(item.get("win_rate_summary_json"), dict)
            else 0.0
        )
        blockers = {
            str(reason or "")
            for reason in list(item.get("blocker_reasons_json", []) or [])
            if str(reason or "").strip()
        }
        min_net = float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0)
        min_win = float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0)
        qualifies = (
            recommendation == "rejected_research"
            and subset_reason == "full_available_history_tested"
            and sample_status == "sufficient"
            and ("net_return_below_threshold" in blockers or net_avg < min_net)
            and ("win_rate_below_threshold" in blockers or win_rate < min_win)
        )
        if not qualifies:
            return {"active": False, "parked_until": ""}
        exhausted_at = self._coerce_datetime(item.get("evaluated_at")) or datetime.now().astimezone()
        cooldown_hours = max(
            1,
            int(
                getattr(
                    self.config,
                    "strategy_family_exhaustion_cooldown_hours",
                    self.DEFAULT_STRATEGY_EXHAUSTION_COOLDOWN_HOURS,
                )
                or self.DEFAULT_STRATEGY_EXHAUSTION_COOLDOWN_HOURS
            ),
        )
        parked_until = exhausted_at + timedelta(hours=cooldown_hours)
        return {
            "active": datetime.now().astimezone() < parked_until,
            "parked_until": parked_until.isoformat(),
        }

    def _tested_replay_days_fallback(self, item: dict[str, Any]) -> int:
        start_at = self._coerce_datetime(item.get("replay_window_start"))
        end_at = self._coerce_datetime(item.get("replay_window_end"))
        if not isinstance(start_at, datetime) or not isinstance(end_at, datetime):
            return 0
        return max(1, int((end_at - start_at).total_seconds() // 86400))

    def _tested_symbols_fallback(self, item: dict[str, Any]) -> list[str]:
        symbols = [str(symbol).strip() for symbol in list(item.get("symbol_universe_json", []) or []) if str(symbol).strip()]
        if symbols:
            return sorted(dict.fromkeys(self._symbols_matching_asset_class(symbols, item=item)))
        asset_class = self._asset_class_for_item(item)
        if asset_class == "equity":
            return sorted(str(symbol).strip() for symbol in list(getattr(self.config, "discovery_equity_symbols", ()) or ()) if str(symbol).strip())
        if asset_class == "crypto":
            return sorted(str(symbol).strip() for symbol in list(getattr(self.config, "discovery_crypto_symbols", ()) or ()) if str(symbol).strip())
        return sorted(
            {
                str(symbol).strip()
                for symbol in [
                    *list(getattr(self.config, "discovery_equity_symbols", ()) or ()),
                    *list(getattr(self.config, "discovery_crypto_symbols", ()) or ()),
                ]
                if str(symbol).strip()
            }
        )

    def _coverage_from_current_store(self, item: dict[str, Any]) -> dict[str, Any]:
        summarize = getattr(self.usage_ledger, "summarize_historical_bar_coverage", None)
        if not callable(summarize):
            return {}
        timeframe = str(item.get("timeframe", "") or "").strip()
        symbols = self._tested_symbols_fallback(item)
        if not timeframe or not symbols:
            return {}
        asset_class = self._asset_class_for_item(item)
        cache_key = (asset_class, timeframe, tuple(symbols))
        cached = self._coverage_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
        rows = list(
            summarize(
                asset_class=asset_class or None,
                symbols=symbols,
                timeframes=[timeframe],
            )
            or []
        )
        if not rows:
            return {}
        earliest = self._min_datetime([row.get("earliest_bar_timestamp") for row in rows])
        latest = self._max_datetime([row.get("latest_bar_timestamp") for row in rows])
        coverage = {
            "available_data_start": earliest,
            "available_data_end": latest,
            "available_data_days": max(int(row.get("distinct_bar_days", 0) or 0) for row in rows),
            "available_rows": sum(int(row.get("row_count", 0) or 0) for row in rows),
        }
        self._coverage_cache[cache_key] = dict(coverage)
        return coverage

    def _resolved_tested_symbols(
        self,
        *,
        item: dict[str, Any],
        matching: list[dict[str, Any]],
    ) -> tuple[list[str], str]:
        candidates = matching or [item]
        raw_symbols = sorted(
            {
                normalized
                for row in candidates
                for normalized in self._symbols_matching_asset_class(
                    list(self._read_raw_value(row, "tested_symbols") or []),
                    item={**item, **row},
                )
            }
        )
        if raw_symbols:
            return raw_symbols, "raw_json"
        persisted_symbols = self._tested_symbols_fallback_from_symbol_universe(item)
        if persisted_symbols:
            return persisted_symbols, "persisted"
        coverage_symbols = self._tested_symbols_from_current_coverage(item)
        if coverage_symbols:
            return coverage_symbols, "current_coverage"
        return self._tested_symbols_fallback(item), "backfilled"

    def _tested_symbols_fallback_from_symbol_universe(self, item: dict[str, Any]) -> list[str]:
        symbols = [str(symbol).strip() for symbol in list(item.get("symbol_universe_json", []) or []) if str(symbol).strip()]
        if not symbols:
            return []
        return sorted(dict.fromkeys(self._symbols_matching_asset_class(symbols, item=item)))

    def _tested_symbols_from_current_coverage(self, item: dict[str, Any]) -> list[str]:
        summarize = getattr(self.usage_ledger, "summarize_historical_bar_coverage", None)
        if not callable(summarize):
            return []
        timeframe = str(item.get("timeframe", "") or "").strip()
        asset_class = self._asset_class_for_item(item)
        if not timeframe or asset_class not in {"equity", "crypto"}:
            return []
        if asset_class == "crypto":
            symbols = list(getattr(self.config, "discovery_crypto_symbols", ()) or ())
        else:
            symbols = list(getattr(self.config, "discovery_equity_symbols", ()) or ())
        rows = list(
            summarize(
                asset_class=asset_class,
                symbols=symbols,
                timeframes=[timeframe],
            )
            or []
        )
        return sorted(
            {
                str(row.get("symbol", "")).strip().upper()
                for row in rows
                if str(row.get("symbol", "")).strip()
            }
        )

    def _asset_class_for_item(self, item: dict[str, Any]) -> str:
        explicit = str(item.get("asset_class", "") or "").strip().lower()
        if explicit in {"equity", "crypto"}:
            return explicit
        strategy_id = str(item.get("strategy_id", "") or "").strip().lower()
        if strategy_id.startswith("crypto_"):
            return "crypto"
        if strategy_id:
            return "equity"
        return explicit

    def _symbols_matching_asset_class(self, symbols: list[str], *, item: dict[str, Any]) -> list[str]:
        asset_class = self._asset_class_for_item(item)
        matched: list[str] = []
        for symbol in symbols:
            normalized = str(symbol).strip().upper()
            if not normalized:
                continue
            is_crypto = "/" in normalized
            if asset_class == "crypto" and not is_crypto:
                continue
            if asset_class == "equity" and is_crypto:
                continue
            if normalized not in matched:
                matched.append(normalized)
        return matched

    def _small_subset_reason_fallback(self, item: dict[str, Any]) -> str:
        available_days = int(item.get("available_data_days", 0) or 0)
        available_rows = int(item.get("available_rows", 0) or 0)
        tested_days = int(item.get("tested_replay_days", 0) or 0)
        blockers = [str(label).strip() for label in list(item.get("blocker_reasons_json", []) or []) if str(label).strip()]
        if available_days <= 0 or available_rows <= 0:
            return "data_gap"
        if tested_days and tested_days < available_days:
            return "latest_cycle_only_tested_bounded_replay_slice"
        if "insufficient_replay_windows" in blockers:
            return "available_history_tested_but_strategy_produced_too_few_windows_with_data"
        return ""

    def _evidence_status_fallback(self, item: dict[str, Any]) -> str:
        available_days = int(item.get("available_data_days", 0) or 0)
        available_rows = int(item.get("available_rows", 0) or 0)
        tested_days = int(item.get("tested_replay_days", 0) or 0)
        blockers = [str(label).strip() for label in list(item.get("blocker_reasons_json", []) or []) if str(label).strip()]
        if available_days <= 0 or available_rows <= 0:
            return "data_gap"
        if "insufficient_replay_windows" in blockers and available_days > tested_days:
            return "under_tested_not_data_missing"
        return "ready"

    def _next_action_fallback(self, item: dict[str, Any]) -> str:
        evidence_status = str(item.get("evidence_status", "") or "").strip()
        blockers = [str(label).strip() for label in list(item.get("blocker_reasons_json", []) or []) if str(label).strip()]
        if evidence_status == "under_tested_not_data_missing" and "insufficient_replay_windows" in blockers:
            return "run_wider_replay_using_available_history"
        return ""

    def _read_raw_value(self, row: dict[str, Any], key: str) -> Any:
        return ((row.get("raw_json", {}) if isinstance(row.get("raw_json", {}), dict) else {}) or {}).get(key)

    def _min_datetime(self, values: list[Any]) -> datetime | None:
        items = [self._coerce_datetime(value) for value in values]
        items = [value for value in items if isinstance(value, datetime)]
        return min(items) if items else None

    def _max_datetime(self, values: list[Any]) -> datetime | None:
        items = [self._coerce_datetime(value) for value in values]
        items = [value for value in items if isinstance(value, datetime)]
        return max(items) if items else None

    def _coerce_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
