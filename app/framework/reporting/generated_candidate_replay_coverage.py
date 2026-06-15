from __future__ import annotations

from datetime import datetime
from hashlib import sha1
import json
from typing import Any

from app.framework.reporting.research_expansion_planner import (
    ResearchExpansionPlannerReport,
)
from app.framework.runtime.settings import PROJECT_ROOT, RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


DEFAULT_REPORT_DIR = PROJECT_ROOT / "storage" / "reports" / "generated_candidate_replay_coverage"
SAFETY_STATEMENT = (
    "Read-only generated-candidate replay coverage audit. No paper/live approvals, broker routes, "
    "thresholds, or live trading were changed."
)


class GeneratedCandidateReplayCoverageReport:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        write_artifact: bool = True,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=True,
            skip_schema_bootstrap=True,
            query_timeout_ms=30_000,
            lock_timeout_ms=None,
        )
        self.write_artifact = bool(write_artifact)
        self._coverage_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def build_report(self) -> dict[str, Any]:
        source_row, source_report = self._latest_god_cycle_with_processed_ideas()
        processed_ideas = list(
            (source_report.get("new_strategy_ideas", {}) or {}).get("processed_ideas", [])
            or []
        )
        step_log_by_variant = self._step_log_by_variant(source_report=source_report)
        rows = [
            self._candidate_coverage_row(
                item=item,
                step_log=step_log_by_variant.get(
                    str(item.get("candidate_id", "") or item.get("variant_id", "") or ""),
                    {},
                ),
            )
            for item in processed_ideas
        ]
        template_registry = self._template_registry()
        categories = self._coverage_categories(rows)
        report = {
            "title": "Generated Candidate Replay Coverage Report",
            "source_god_cycle_evaluated_at": source_row.get("evaluated_at") if source_row else None,
            "source_god_cycle_report_path": str(source_report.get("report_artifact_path", "") or ""),
            "processed_generated_candidates": len(processed_ideas),
            "candidate_coverage": rows,
            "fully_evaluated_generated_candidates": categories["fully_evaluated"],
            "coverage_unproven_generated_candidates": categories["coverage_unproven"],
            "zero_signal_generated_candidates": categories["zero_signal"],
            "performance_failed_generated_candidates": categories["performance_failed"],
            "unexecutable_generated_candidates": categories["unexecutable"],
            "fully_evaluated_generated_candidates_count": len(categories["fully_evaluated"]),
            "coverage_unproven_generated_candidates_count": len(categories["coverage_unproven"]),
            "zero_signal_generated_candidates_count": len(categories["zero_signal"]),
            "performance_failed_generated_candidates_count": len(categories["performance_failed"]),
            "unexecutable_generated_candidates_count": len(categories["unexecutable"]),
            "full_available_history_used_count": len(
                [item for item in rows if str(item.get("full_available_history_used", "") or "") == "yes"]
            ),
            "bounded_or_unproven_count": len(
                [item for item in rows if str(item.get("full_available_history_used", "") or "") != "yes"]
            ),
            "generated_template_registry": template_registry,
            "generated_ideas_currently_crypto_only": (
                "yes"
                if template_registry.get("crypto_templates_available")
                and not template_registry.get("equity_templates_available")
                else "no"
            ),
            "crypto_only_intentional": (
                "yes_until_equity_templates_are_preflighted"
                if template_registry.get("crypto_templates_available")
                and not template_registry.get("equity_templates_available")
                else "no"
            ),
            "executable_equity_generation_templates": list(
                template_registry.get("equity_templates_available", []) or []
            ),
            "equity_generated_template_expansion_plan": list(
                template_registry.get("equity_generated_template_expansion_plan", []) or []
            ),
            "safety_statement": SAFETY_STATEMENT,
        }
        if self.write_artifact:
            report["artifact_path"] = self._write_artifact(report=report)
        return report

    def render(self) -> str:
        return self._render_report(self.build_report())

    def _candidate_coverage_row(self, *, item: dict[str, Any], step_log: dict[str, Any] | None = None) -> dict[str, Any]:
        variant_id = str(item.get("candidate_id", "") or item.get("variant_id", "") or "")
        base_strategy_id, profile_id, timeframe = self._identity_parts(item=item)
        definition = self._definition_for_variant(
            variant_id=variant_id,
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        metadata = self._metadata_from_definition(definition=definition)
        evaluation = self._latest_evaluation(variant_id=variant_id)
        if not evaluation:
            evaluation = self._latest_evaluation_for_identity(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        raw = dict(evaluation.get("raw_json", {}) or {}) if evaluation else {}
        diagnostics = dict(raw.get("diagnostics", {}) or {})
        coverage_diag = dict(diagnostics.get("replay_coverage", {}) or {})
        resolved_variant_id = str(
            (evaluation or {}).get("variant_id", "")
            or coverage_diag.get("variant_id", "")
            or variant_id
            or ""
        )
        asset_class = self._asset_class(
            item=item,
            definition=definition,
            metadata=metadata,
            evaluation=evaluation,
            base_strategy_id=base_strategy_id,
        )
        available = self._available_coverage(asset_class=asset_class, timeframe=timeframe)
        tested_start = self._coerce_datetime(
            coverage_diag.get("tested_replay_start") or diagnostics.get("replay_window_start")
        )
        tested_end = self._coerce_datetime(
            coverage_diag.get("tested_replay_end") or diagnostics.get("replay_window_end")
        )
        replay_rows_used = int(
            coverage_diag.get("replay_rows_used")
            or diagnostics.get("bars_loaded", 0)
            or raw.get("bars_read", 0)
            or 0
        )
        tested_symbol_source = (
            coverage_diag.get("tested_symbols")
            or diagnostics.get("stored_symbols_seen")
            or diagnostics.get("requested_symbols")
        )
        if not tested_symbol_source and evaluation:
            tested_symbol_source = evaluation.get("symbols_tested", [])
        tested_symbols = self._symbols(tested_symbol_source)
        outcome_symbol_source = diagnostics.get("symbols_with_decisions")
        if not outcome_symbol_source and evaluation:
            outcome_symbol_source = evaluation.get("symbols_tested", [])
        outcome_symbols = self._symbols(outcome_symbol_source)
        processed_sample_size = self._metric_from_reason(
            reason=str(item.get("failure_reason", "") or ""),
            key="sample_size",
            default=0,
        )
        processed_net_return = self._metric_from_reason(
            reason=str(item.get("failure_reason", "") or ""),
            key="net_return_after_costs",
            default=0.0,
        )
        outcomes_recorded = int(
            (evaluation or {}).get("sample_size", 0)
            or diagnostics.get("usable_decision_count", 0)
            or processed_sample_size
            or 0
        )
        step_log = dict(step_log or {})
        reasons = self._bounded_reasons(
            evaluation=evaluation,
            diagnostics=diagnostics,
            available=available,
            tested_start=tested_start,
            tested_end=tested_end,
            replay_rows_used=replay_rows_used,
            tested_symbols=tested_symbols,
            coverage_diag=coverage_diag,
        )
        full_available_history_used = str(
            coverage_diag.get("full_available_history_used", "") or ""
        )
        if not full_available_history_used:
            full_available_history_used = "no" if reasons else "yes"
        available_symbols = (
            self._symbols(coverage_diag.get("available_symbols"))
            if coverage_diag
            else list(available.get("available_symbols", []) or [])
        )
        available_rows = int(
            coverage_diag.get("available_rows")
            or available.get("available_rows", 0)
            or 0
        )
        zero_outcome_reason = str(
            coverage_diag.get("zero_outcome_reason")
            or diagnostics.get("zero_outcome_reason")
            or ""
        )
        coverage_status = str(
            coverage_diag.get("coverage_status")
            or ("fully_evaluated" if full_available_history_used == "yes" else "coverage_unproven")
        )
        category = self._candidate_category(
            full_available_history_used=full_available_history_used,
            coverage_status=coverage_status,
            outcomes_recorded=outcomes_recorded,
            zero_outcome_reason=zero_outcome_reason,
            processed_status=str(item.get("status", "") or ""),
            processed_failure_category=str(item.get("failure_category", "") or ""),
            evaluation=evaluation or {},
        )
        return {
            "variant_id": resolved_variant_id,
            "template_id": str(
                metadata.get("template_id", "")
                or self._template_id_from_profile(base_strategy_id=base_strategy_id, profile_id=profile_id)
            ),
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "asset_class": asset_class,
            "timeframe": timeframe,
            "available_data_start": self._iso_or_dash(
                coverage_diag.get("available_data_start") or available.get("available_data_start")
            ),
            "available_data_end": self._iso_or_dash(
                coverage_diag.get("available_data_end") or available.get("available_data_end")
            ),
            "tested_replay_start": self._iso_or_dash(tested_start),
            "tested_replay_end": self._iso_or_dash(tested_end),
            "tested_replay_days": self._days_between(tested_start, tested_end),
            "available_symbols": available_symbols,
            "tested_symbols": tested_symbols,
            "available_rows": available_rows,
            "replay_rows_used": replay_rows_used,
            "replay_windows_tested": int(
                coverage_diag.get("replay_windows_tested")
                or diagnostics.get("eligible_replay_timestamps_count", 0)
                or 0
            ),
            "outcomes_recorded": outcomes_recorded,
            "zero_outcome_reason": zero_outcome_reason,
            "coverage_status": coverage_status,
            "coverage_category": category,
            "outcome_symbols": outcome_symbols,
            "god_cycle_step_command_executed": "yes" if step_log else "no",
            "god_cycle_step_exit_code": int(step_log.get("exit_code", -1) if step_log else -1),
            "god_cycle_step_evidence_status": str(step_log.get("evidence_status", "") or ""),
            "god_cycle_step_result_status": str(step_log.get("result_status", "") or ""),
            "actual_variant_evaluation_recorded": "yes" if evaluation else "no",
            "full_available_history_used": full_available_history_used,
            "if_no_why_not": "; ".join(reasons) if reasons else "-",
            "processed_status": str(item.get("status", "") or ""),
            "processed_failure_category": str(item.get("failure_category", "") or ""),
            "processed_failure_reason": str(item.get("failure_reason", "") or ""),
            "evaluation_status": str((evaluation or {}).get("recommended_status", "") or ""),
            "evaluation_sample_size": int((evaluation or {}).get("sample_size", 0) or 0),
            "evaluation_net_return_after_costs": float(
                (evaluation or {}).get("net_return_after_costs", None)
                if (evaluation or {}).get("net_return_after_costs", None) is not None
                else processed_net_return
            ),
        }

    def _bounded_reasons(
        self,
        *,
        evaluation: dict[str, Any],
        diagnostics: dict[str, Any],
        available: dict[str, Any],
        tested_start: datetime | None,
        tested_end: datetime | None,
        replay_rows_used: int,
        tested_symbols: list[str],
        coverage_diag: dict[str, Any],
    ) -> list[str]:
        if coverage_diag:
            reason = str(coverage_diag.get("if_no_exact_reason", "") or "").strip()
            return [item.strip() for item in reason.split(";") if item.strip()]
        reasons: list[str] = []
        if not evaluation:
            reasons.append("no_strategy_variant_evaluation_row_recorded_for_processed_generated_idea")
        if evaluation and not diagnostics:
            reasons.append("missing_variant_research_diagnostics")
        available_rows = int(available.get("available_rows", 0) or 0)
        available_symbols = set(available.get("available_symbols", []) or [])
        tested_symbol_set = set(tested_symbols)
        available_start = self._coerce_datetime(available.get("available_data_start"))
        available_end = self._coerce_datetime(available.get("available_data_end"))
        if available_rows <= 0:
            reasons.append("no_available_data_for_asset_class_timeframe")
        if available_start and tested_start and tested_start > available_start:
            reasons.append("replay_window_start_after_available_data_start")
        if available_end and tested_end and tested_end < available_end:
            reasons.append("replay_window_end_before_available_data_end")
        if available_symbols and not available_symbols.issubset(tested_symbol_set):
            reasons.append("replay_loaded_symbol_subset")
        if available_rows > 0 and replay_rows_used < available_rows:
            reasons.append("replay_loaded_fewer_rows_than_available_rows")
        configured_cap = int(diagnostics.get("configured_max_bars_per_symbol", 0) or 0)
        effective_cap = int(diagnostics.get("effective_max_bars_per_symbol", 0) or 0)
        if configured_cap > 0:
            reasons.append(f"configured_per_symbol_bar_cap={configured_cap}")
        if effective_cap > 0 and effective_cap != configured_cap:
            reasons.append(f"effective_per_symbol_bar_cap={effective_cap}")
        return list(dict.fromkeys(reasons))

    def _coverage_categories(self, rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        categories = {
            "fully_evaluated": [],
            "coverage_unproven": [],
            "zero_signal": [],
            "performance_failed": [],
            "unexecutable": [],
        }
        for row in rows:
            category = str(row.get("coverage_category", "") or "coverage_unproven")
            if category not in categories:
                category = "coverage_unproven"
            categories[category].append(row)
        return categories

    def _candidate_category(
        self,
        *,
        full_available_history_used: str,
        coverage_status: str,
        outcomes_recorded: int,
        zero_outcome_reason: str,
        processed_status: str,
        processed_failure_category: str,
        evaluation: dict[str, Any],
    ) -> str:
        structural_categories = {
            "missing_strategy_implementation",
            "planner_cannot_map_generated_profile",
            "unsupported_timeframe",
            "unsupported_asset_class",
            "invalid_parameter_set",
            "replay_command_failed",
            "missing_data",
            "no_data",
        }
        if processed_status in {"unexecutable", "failed_replay_prep"} or processed_failure_category in structural_categories:
            return "unexecutable"
        if str(full_available_history_used or "") != "yes" or str(coverage_status or "") == "coverage_unproven":
            return "coverage_unproven"
        if int(outcomes_recorded or 0) <= 0:
            return "zero_signal"
        if (
            processed_failure_category == "performance_bad"
            or not bool(evaluation.get("beats_thresholds", False))
            or float(evaluation.get("net_return_after_costs", 0.0) or 0.0) <= 0.0
        ):
            return "performance_failed"
        return "fully_evaluated"

    def _latest_god_cycle_with_processed_ideas(self) -> tuple[dict[str, Any], dict[str, Any]]:
        rows = self.usage_ledger.list_strategy_variant_evaluations(limit=300)
        for row in rows:
            raw = dict(row.get("raw_json", {}) or {})
            if str(raw.get("report_type", "") or "") != "research_god_cycle_final_report":
                continue
            ideas = dict(raw.get("new_strategy_ideas", {}) or {})
            if list(ideas.get("processed_ideas", []) or []):
                return dict(row), raw
        return {}, {}

    def _step_log_by_variant(self, *, source_report: dict[str, Any]) -> dict[str, dict[str, Any]]:
        autopilot = dict(source_report.get("autopilot_report", {}) or {})
        result: dict[str, dict[str, Any]] = {}
        for item in list(autopilot.get("step_log", []) or []):
            variant_id = str(
                item.get("generated_candidate_id", "")
                or item.get("candidate_id", "")
                or ""
            )
            if variant_id:
                result[variant_id] = dict(item)
        return result

    def _definition_for_variant(
        self,
        *,
        variant_id: str,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        rows = self.usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        for row in rows:
            if str(row.get("variant_id", "") or "") == variant_id:
                return dict(row)
        return dict(rows[-1]) if rows else {}

    def _metadata_from_definition(self, *, definition: dict[str, Any]) -> dict[str, Any]:
        params = dict(definition.get("params_json", {}) or {})
        metadata = dict(params.get("__research_candidate_metadata__", {}) or {})
        if metadata:
            return metadata
        try:
            notes = json.loads(str(definition.get("notes", "") or "{}"))
        except json.JSONDecodeError:
            return {}
        return dict(notes) if isinstance(notes, dict) else {}

    def _latest_evaluation(self, *, variant_id: str) -> dict[str, Any]:
        if not variant_id:
            return {}
        rows = self.usage_ledger.list_strategy_variant_evaluations(
            variant_id=variant_id,
            limit=1,
        )
        return dict(rows[0]) if rows else {}

    def _latest_evaluation_for_identity(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        if not all((base_strategy_id, profile_id, timeframe)):
            return {}
        rows = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=25,
        )
        for row in rows:
            raw = dict(row.get("raw_json", {}) or {})
            if str(row.get("variant_id", "") or "") == "research-autopilot":
                continue
            if str(row.get("dataset_id", "") or "") == "research_autopilot_step_summary":
                continue
            if str(raw.get("report_type", "") or "") == "research_autopilot_step_summary":
                continue
            return dict(row)
        return {}

    def _available_coverage(self, *, asset_class: str, timeframe: str) -> dict[str, Any]:
        key = (asset_class, timeframe)
        if key in self._coverage_cache:
            return dict(self._coverage_cache[key])
        rows = self.usage_ledger.summarize_historical_bar_coverage(
            asset_class=asset_class or None,
            timeframes=[timeframe] if timeframe else [],
        )
        starts = [
            self._coerce_datetime(row.get("earliest_bar_timestamp"))
            for row in rows
            if self._coerce_datetime(row.get("earliest_bar_timestamp"))
        ]
        ends = [
            self._coerce_datetime(row.get("latest_bar_timestamp"))
            for row in rows
            if self._coerce_datetime(row.get("latest_bar_timestamp"))
        ]
        coverage = {
            "available_data_start": min(starts) if starts else None,
            "available_data_end": max(ends) if ends else None,
            "available_symbols": sorted(
                {
                    str(row.get("symbol", "") or "").upper()
                    for row in rows
                    if str(row.get("symbol", "") or "").strip()
                }
            ),
            "available_rows": sum(int(row.get("row_count", 0) or 0) for row in rows),
        }
        self._coverage_cache[key] = dict(coverage)
        return coverage

    def _template_registry(self) -> dict[str, Any]:
        planner = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        templates = planner._generation_templates()  # noqa: SLF001
        return planner._template_registry_summary(templates=templates)  # noqa: SLF001

    def _identity_parts(self, *, item: dict[str, Any]) -> tuple[str, str, str]:
        candidate = str(item.get("candidate", "") or "")
        parts = candidate.split("/")
        if len(parts) >= 3:
            return parts[0], parts[1], parts[2]
        return (
            str(item.get("base_strategy_id", "") or ""),
            str(item.get("profile_id", "") or ""),
            str(item.get("timeframe", "") or ""),
        )

    def _asset_class(
        self,
        *,
        item: dict[str, Any],
        definition: dict[str, Any],
        metadata: dict[str, Any],
        evaluation: dict[str, Any],
        base_strategy_id: str,
    ) -> str:
        value = (
            str((evaluation or {}).get("asset_class", "") or "")
            or str(metadata.get("asset_class", "") or "")
            or str((definition.get("params_json", {}) or {}).get("asset_class", "") or "")
            or str(item.get("asset_class", "") or "")
        ).strip().lower()
        if value:
            return value
        if base_strategy_id.startswith(("crypto_", "crypto.")):
            return "crypto"
        if base_strategy_id.startswith(("momentum.", "mean_reversion.", "liquidity_probe.")):
            return "equity"
        return ""

    def _template_id_from_profile(self, *, base_strategy_id: str, profile_id: str) -> str:
        if base_strategy_id == "crypto_research.dip_rebound" and profile_id.startswith("dip_rebound_intraday_retest"):
            return "crypto_dip_rebound_intraday_retest_v1"
        if (
            base_strategy_id == "crypto_research.liquidation_wick_reclaim"
            and profile_id.startswith("liquidation_wick_reclaim_native_reclaim")
        ):
            return "crypto_liquidation_wick_reclaim_native_v1"
        if base_strategy_id == "crypto_research.range_breakout" and profile_id.startswith("range_breakout_native_continuation"):
            return "crypto_range_breakout_native_continuation_v1"
        if base_strategy_id == "momentum.volatility_breakout" and profile_id.startswith("volatility_breakout_generated_equity"):
            return "equity_volatility_breakout_research_v1"
        if base_strategy_id == "mean_reversion.snapback" and profile_id.startswith("snapback_generated_equity"):
            return "equity_snapback_research_v1"
        if base_strategy_id == "liquidity_probe.steady_flow" and profile_id.startswith("steady_flow_generated_equity"):
            return "equity_liquidity_probe_research_v1"
        return ""

    def _symbols(self, value: Any) -> list[str]:
        if isinstance(value, str):
            raw_items = [value]
        else:
            raw_items = list(value or [])
        return sorted({str(item or "").upper() for item in raw_items if str(item or "").strip()})

    def _metric_from_reason(self, *, reason: str, key: str, default: Any) -> Any:
        marker = f"{key}="
        if marker not in str(reason or ""):
            return default
        tail = str(reason).split(marker, 1)[1]
        value = tail.split(":", 1)[0]
        try:
            if isinstance(default, int):
                return int(float(value))
            if isinstance(default, float):
                return float(value)
        except ValueError:
            return default
        return value

    def _coerce_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if value in (None, ""):
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _iso_or_dash(self, value: Any) -> str:
        dt = self._coerce_datetime(value)
        if dt is None:
            return "-"
        return dt.isoformat()

    def _days_between(self, start: datetime | None, end: datetime | None) -> float:
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            return 0.0
        return round(max(0.0, (end - start).total_seconds() / 86400.0), 6)

    def _write_artifact(self, *, report: dict[str, Any]) -> str:
        DEFAULT_REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        digest = sha1(
            json.dumps(
                {
                    "source": str(report.get("source_god_cycle_report_path", "") or ""),
                    "count": int(report.get("processed_generated_candidates", 0) or 0),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:10]
        path = DEFAULT_REPORT_DIR / f"generated-candidate-replay-coverage-{stamp}-{digest}.md"
        draft = dict(report)
        draft["artifact_path"] = str(path)
        path.write_text(self._render_report(draft), encoding="utf-8")
        return str(path)

    def _render_report(self, report: dict[str, Any]) -> str:
        registry = dict(report.get("generated_template_registry", {}) or {})
        lines = [
            str(report.get("title", "Generated Candidate Replay Coverage Report")),
            f"source_god_cycle_report_path={report.get('source_god_cycle_report_path', '') or '-'}",
            f"source_god_cycle_evaluated_at={self._iso_or_dash(report.get('source_god_cycle_evaluated_at'))}",
            f"processed_generated_candidates={report.get('processed_generated_candidates', 0) or 0}",
            f"full_available_history_used_count={report.get('full_available_history_used_count', 0) or 0}",
            f"bounded_or_unproven_count={report.get('bounded_or_unproven_count', 0) or 0}",
            f"fully_evaluated_generated_candidates_count={report.get('fully_evaluated_generated_candidates_count', 0) or 0}",
            f"coverage_unproven_generated_candidates_count={report.get('coverage_unproven_generated_candidates_count', 0) or 0}",
            f"zero_signal_generated_candidates_count={report.get('zero_signal_generated_candidates_count', 0) or 0}",
            f"performance_failed_generated_candidates_count={report.get('performance_failed_generated_candidates_count', 0) or 0}",
            f"unexecutable_generated_candidates_count={report.get('unexecutable_generated_candidates_count', 0) or 0}",
            f"artifact_path={report.get('artifact_path', '') or '-'}",
            "",
            "Generated Template Registry",
            f"- crypto_templates_available={','.join(registry.get('crypto_templates_available', []) or []) or '-'}",
            f"- equity_templates_available={','.join(registry.get('equity_templates_available', []) or []) or '-'}",
            f"- generated_ideas_currently_crypto_only={report.get('generated_ideas_currently_crypto_only', '') or ''}",
            f"- crypto_only_intentional={report.get('crypto_only_intentional', '') or ''}",
            f"- executable_equity_generation_templates={','.join(report.get('executable_equity_generation_templates', []) or []) or '-'}",
            "- equity_generated_template_expansion_plan:",
        ]
        for plan in list(report.get("equity_generated_template_expansion_plan", []) or []):
            lines.append(
                "  "
                f"{plan.get('template_id', '')}: "
                f"{plan.get('base_strategy_id', '')}/{plan.get('implemented_profile_id', '')} "
                f"timeframes={','.join(plan.get('candidate_timeframes', []) or [])} "
                f"mutable={','.join(plan.get('mutable_parameters', []) or [])} "
                f"activation_blocker={plan.get('activation_blocker', '')}"
            )
        lines.extend(["", "Candidate Coverage"])
        for index, row in enumerate(list(report.get("candidate_coverage", []) or []), start=1):
            lines.extend(
                [
                    f"{index}. variant_id={row.get('variant_id', '') or '-'}",
                    f"   template_id={row.get('template_id', '') or '-'}",
                    f"   generated_strategy_profile_timeframe={row.get('base_strategy_id', '')}/{row.get('profile_id', '')}/{row.get('timeframe', '')}",
                    f"   asset_class={row.get('asset_class', '') or '-'}",
                    f"   timeframe={row.get('timeframe', '') or '-'}",
                    f"   available_data_start={row.get('available_data_start', '-')}",
                    f"   available_data_end={row.get('available_data_end', '-')}",
                    f"   tested_replay_start={row.get('tested_replay_start', '-')}",
                    f"   tested_replay_end={row.get('tested_replay_end', '-')}",
                    f"   tested_replay_days={row.get('tested_replay_days', 0)}",
                    f"   available_symbols={json.dumps(row.get('available_symbols', []) or [])}",
                    f"   tested_symbols={json.dumps(row.get('tested_symbols', []) or [])}",
                    f"   available_rows={row.get('available_rows', 0) or 0}",
                    f"   replay_rows_used={row.get('replay_rows_used', 0) or 0}",
                    f"   replay_windows_tested={row.get('replay_windows_tested', 0) or 0}",
                    f"   outcomes_recorded={row.get('outcomes_recorded', 0) or 0}",
                    f"   zero_outcome_reason={row.get('zero_outcome_reason', '') or '-'}",
                    f"   coverage_category={row.get('coverage_category', '') or '-'}",
                    f"   coverage_status={row.get('coverage_status', '') or '-'}",
                    f"   god_cycle_step_command_executed={row.get('god_cycle_step_command_executed', '')}",
                    f"   god_cycle_step_exit_code={row.get('god_cycle_step_exit_code', '')}",
                    f"   god_cycle_step_evidence_status={row.get('god_cycle_step_evidence_status', '')}",
                    f"   god_cycle_step_result_status={row.get('god_cycle_step_result_status', '')}",
                    f"   actual_variant_evaluation_recorded={row.get('actual_variant_evaluation_recorded', '')}",
                    f"   whether_full_available_history_was_used={row.get('full_available_history_used', '')}",
                    f"   if_no_why_not={row.get('if_no_why_not', '')}",
                    f"   processed_status={row.get('processed_status', '')}",
                    f"   processed_failure_category={row.get('processed_failure_category', '')}",
                    f"   processed_failure_reason={row.get('processed_failure_reason', '')}",
                ]
            )
        lines.extend(["", "Generated Candidate Categories"])
        for key, label in (
            ("fully_evaluated_generated_candidates", "fully_evaluated"),
            ("coverage_unproven_generated_candidates", "coverage_unproven"),
            ("zero_signal_generated_candidates", "zero_signal"),
            ("performance_failed_generated_candidates", "performance_failed"),
            ("unexecutable_generated_candidates", "unexecutable"),
        ):
            rows = list(report.get(key, []) or [])
            lines.append(f"{label}_count={len(rows)}")
            for row in rows:
                lines.append(
                    f"- {row.get('variant_id', '') or '-'} "
                    f"{row.get('base_strategy_id', '')}/{row.get('profile_id', '')}/{row.get('timeframe', '')} "
                    f"outcomes={row.get('outcomes_recorded', 0) or 0} "
                    f"full_history={row.get('full_available_history_used', '') or '-'} "
                    f"reason={row.get('zero_outcome_reason', '') or row.get('if_no_why_not', '') or '-'}"
                )
        lines.extend(["", str(report.get("safety_statement", SAFETY_STATEMENT))])
        return "\n".join(lines)
