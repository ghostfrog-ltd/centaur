from __future__ import annotations

from typing import Any

from app.framework.reporting.strategy_portfolio_research_planner import (
    StrategyPortfolioResearchPlannerReport,
)
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


class GeneratedCandidateStateReport:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=True,
            skip_schema_bootstrap=True,
            query_timeout_ms=15_000,
            lock_timeout_ms=None,
        )
        self.planner = StrategyPortfolioResearchPlannerReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
            operator_mode=True,
        )

    def build_report(self) -> dict[str, Any]:
        planner_report = self.planner.build_report()
        rows: list[dict[str, Any]] = []
        for item in list(planner_report.get("ranked_strategies", []) or []):
            metadata = dict(item.get("generated_candidate_metadata") or {})
            if not metadata:
                continue
            zero_sample = dict(item.get("generated_candidate_zero_sample_outcome") or {})
            latest_no_progress = dict(item.get("latest_autopilot_no_progress") or {})
            runtime_summary = dict(item.get("generated_candidate_runtime_summary") or {})
            data_adequacy = dict(item.get("data_adequacy") or {})
            diagnosis_reason = self.planner._generated_candidate_ineligible_reason(item)  # noqa: SLF001
            excluded = bool(
                zero_sample
                or str(item.get("research_status", "") or "") in {
                    "deprioritise",
                    "deprioritise_until_new_data",
                    "no_viable_signal_after_variant_research",
                    "insufficient_history_after_variant_research",
                    "retire_candidate",
                }
            )
            eligible = self.planner._is_actionable_research_candidate(  # noqa: SLF001
                item,
                blocked_or_parked_candidate={},
                ranked=list(planner_report.get("ranked_strategies", []) or []),
            )
            baseline_sample_size = int(
                item.get("latest_sample_size")
                or metadata.get("baseline_sample_size")
                or zero_sample.get("baseline_sample_size", 0)
                or 0
            )
            best_variant_sample_size = int(
                runtime_summary.get("best_variant_sample_size")
                or metadata.get("best_variant_sample_size")
                or zero_sample.get("best_variant_sample_size", 0)
                or 0
            )
            exclusion_reason = str(
                zero_sample.get("reason", "")
                or latest_no_progress.get("classification_reason", "")
                or ""
            )
            asset_class = str(
                metadata.get("asset_class", "")
                or item.get("asset_class", "")
                or self._asset_class_from_strategy(str(item.get("base_strategy_id", "") or ""))
            )
            timeframe = str(item.get("timeframe", "") or metadata.get("timeframe", "") or "")
            source_profile_id = str(metadata.get("source_profile_id", "") or item.get("profile_id", "") or "")
            runtime_failure_category = self._failure_category_from_runtime(
                    item=item,
                    zero_sample=zero_sample,
                    data_adequacy=data_adequacy,
                    latest_no_progress=latest_no_progress,
                )
            failure_category = str(
                runtime_failure_category
                or metadata.get("failure_category", "")
                or latest_no_progress.get("generated_candidate_failure_category", "")
            )
            failure_reason = str(
                self._failure_reason_from_runtime(
                    item=item,
                    zero_sample=zero_sample,
                    data_adequacy=data_adequacy,
                )
                or metadata.get("failure_reason", "")
                or latest_no_progress.get("generated_candidate_failure_reason", "")
                or latest_no_progress.get("classification_reason", "")
                or zero_sample.get("no_progress_reason", "")
                or zero_sample.get("zero_sample_reason", "")
                or zero_sample.get("reason", "")
                or ""
            )
            preflight = dict(metadata.get("preflight_diagnostics", {}) or {})
            bars_total = int(data_adequacy.get("total_bars", 0) or runtime_summary.get("bars_read", 0) or 0)
            replay_command = str(
                metadata.get("next_recommended_command", "")
                or item.get("next_action", "")
                or self._replay_command_for_item(item)
            )
            latest_variant_evidence_at = str(item.get("latest_variant_evaluation_timestamp", "") or "")
            rows.append(
                {
                    "candidate": self.planner._summary_identity(item),  # noqa: SLF001
                    "candidate_id": str(metadata.get("candidate_id", "") or ""),
                    "variant_id": str(metadata.get("candidate_id", "") or ""),
                    "base_strategy_id": str(item.get("base_strategy_id", "") or ""),
                    "profile_id": str(item.get("profile_id", "") or ""),
                    "timeframe": str(item.get("timeframe", "") or ""),
                    "generated_strategy_profile_timeframe": self.planner._summary_identity(item),  # noqa: SLF001
                    "asset_class": asset_class,
                    "source_profile_id": source_profile_id,
                    "generated_at": str(metadata.get("generated_at", "") or ""),
                    "lifecycle_status": str(item.get("generated_candidate_lifecycle_status", "") or ""),
                    "evaluation_status": str(metadata.get("evaluation_status", "") or ""),
                    "baseline_sample_size": baseline_sample_size,
                    "best_variant_sample_size": best_variant_sample_size,
                    "terminal_status": str(zero_sample.get("research_status", "") or ""),
                    "terminal_reason": str(zero_sample.get("reason", "") or ""),
                    "research_status": str(item.get("research_status", "") or ""),
                    "generated_candidate_evidence_at": str(metadata.get("generated_candidate_evidence_at", "") or ""),
                    "latest_variant_evidence_at": latest_variant_evidence_at,
                    "latest_diagnosis_at": str(item.get("latest_diagnosis_timestamp", "") or ""),
                    "strategy_logic_implemented": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="strategy_logic_implemented",
                        fallback="yes" if self._profile_maps_to_executable_logic(item=item, source_profile_id=source_profile_id) else "no",
                    ),
                    "profile_maps_to_executable_logic": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="profile_maps_to_executable_logic",
                        fallback="yes" if self._profile_maps_to_executable_logic(item=item, source_profile_id=source_profile_id) else "no",
                    ),
                    "timeframe_supported_by_replay_engine": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="timeframe_supported_by_replay_engine",
                        fallback="yes" if self._supported_timeframe(timeframe) else "no",
                    ),
                    "required_bars_data_exist": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="required_bars_data_exist",
                        fallback="yes" if bars_total > 0 else "no",
                    ),
                    "resampling_exists_if_native_bars_missing": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="resampling_exists_if_native_bars_missing",
                        fallback="yes" if self._resampling_exists(asset_class=asset_class, timeframe=timeframe) else "no",
                    ),
                    "replay_command_created": self._diagnostic_value(
                        metadata=metadata,
                        preflight=preflight,
                        key="replay_command_created",
                        fallback="yes" if replay_command else "no",
                    ),
                    "replay_command": replay_command,
                    "replay_command_ran": "yes" if latest_variant_evidence_at else "no",
                    "exact_replay_prep_failure_category": failure_category,
                    "exact_gate_failed": str(
                        metadata.get("exact_gate_failed", "")
                        or preflight.get("exact_gate_failed", "")
                        or zero_sample.get("no_progress_classification", "")
                        or data_adequacy.get("zero_decision_reason", "")
                        or ""
                    ),
                    "generated_idea_failure_classification": failure_category,
                    "generated_idea_failure_reason": failure_reason,
                    "data_total_bars": bars_total,
                    "data_zero_decision_reason": str(data_adequacy.get("zero_decision_reason", "") or ""),
                    "eligible_for_diagnosis": "yes" if not diagnosis_reason else "no",
                    "excluded_from_planner": "yes" if excluded else "no",
                    "exclusion_reason": exclusion_reason if excluded else "",
                    "eligible_for_portfolio_selection": "yes" if eligible else "no",
                    "reason_if_not_eligible": (
                        ""
                        if eligible
                        else str(
                            diagnosis_reason
                            or zero_sample.get("reason", "")
                            or latest_no_progress.get("classification_reason", "")
                            or item.get("research_status", "")
                            or "not_actionable_under_current_portfolio_filters"
                        )
                    ),
                    "reason_if_not_diagnosis_eligible": diagnosis_reason,
                }
            )
        return {
            "title": "Generated Candidate State Report",
            "generated_candidates": rows,
            "portfolio_research_status": str(planner_report.get("portfolio_research_status", "") or ""),
            "research_universe_status": str(planner_report.get("research_universe_status", "") or ""),
            "next_actionable_research_candidate": self.planner._summary_identity(  # noqa: SLF001
                planner_report.get("next_actionable_research_candidate")
            ),
            "next_actionable_research_command": str(planner_report.get("next_actionable_research_command", "") or ""),
            "next_portfolio_action": str(planner_report.get("next_portfolio_action", "") or ""),
        }

    def _diagnostic_value(
        self,
        *,
        metadata: dict[str, Any],
        preflight: dict[str, Any],
        key: str,
        fallback: str,
    ) -> str:
        value = metadata.get(key)
        if value in (None, ""):
            value = preflight.get(key)
        return str(value if value not in (None, "") else fallback)

    def _profile_maps_to_executable_logic(self, *, item: dict[str, Any], source_profile_id: str) -> bool:
        base_strategy_id = str(item.get("base_strategy_id", "") or "")
        profile_id = str(item.get("profile_id", "") or "")
        prefixes = {
            "crypto_research.dip_rebound": "dip_rebound",
            "crypto_research.range_breakout": "range_breakout",
            "crypto_research.liquidation_wick_reclaim": "liquidation_wick_reclaim",
            "crypto_momentum.trend": "trend",
        }
        expected = prefixes.get(base_strategy_id)
        if not expected:
            return bool(source_profile_id and source_profile_id == profile_id)
        return source_profile_id == expected and (
            profile_id == expected or profile_id.startswith(f"{expected}_")
        )

    def _supported_timeframe(self, timeframe: str) -> bool:
        text = str(timeframe or "").strip().lower()
        if text.endswith("min"):
            value = text[:-3]
        elif text.endswith("hour"):
            value = text[:-4]
        elif text.endswith("day"):
            value = text[:-3]
        else:
            return False
        try:
            return int(value) > 0
        except ValueError:
            return False

    def _resampling_exists(self, *, asset_class: str, timeframe: str) -> bool:
        return (str(asset_class or "").lower(), str(timeframe or "")) in {
            ("crypto", "15Min"),
            ("crypto", "1Day"),
        }

    def _asset_class_from_strategy(self, base_strategy_id: str) -> str:
        if str(base_strategy_id or "").startswith(("crypto_", "crypto.")):
            return "crypto"
        if str(base_strategy_id or "").startswith(("momentum.", "mean_reversion.", "liquidity_probe.")):
            return "equity"
        return ""

    def _replay_command_for_item(self, item: dict[str, Any]) -> str:
        base_strategy_id = str(item.get("base_strategy_id", "") or "")
        profile_id = str(item.get("profile_id", "") or "")
        timeframe = str(item.get("timeframe", "") or "")
        if not all((base_strategy_id, profile_id, timeframe)):
            return ""
        return (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            f"--base-strategy {base_strategy_id} --profile-id {profile_id} --timeframe {timeframe}"
        )

    def _failure_category_from_runtime(
        self,
        *,
        item: dict[str, Any],
        zero_sample: dict[str, Any],
        data_adequacy: dict[str, Any],
        latest_no_progress: dict[str, Any],
    ) -> str:
        sample_size = int(item.get("latest_sample_size", 0) or 0)
        net = float(item.get("latest_net_return_after_costs", 0.0) or 0.0)
        if sample_size > 0:
            return "performance_bad" if net <= 0.0 else ""
        classification = str(zero_sample.get("no_progress_classification", "") or "")
        zero_reason = str(data_adequacy.get("zero_decision_reason", "") or zero_sample.get("zero_sample_reason", "") or "")
        latest_reason = str(latest_no_progress.get("classification_reason", "") or "")
        if classification in {"missing_required_features", "insufficient_history"}:
            return "missing_data"
        if zero_reason in {"no_bars_for_timeframe", "insufficient_crypto_history", "insufficient_history"}:
            return "missing_data"
        if classification in {"signal_rules_too_strict", "no_usable_signals"}:
            return "insufficient_signals"
        if "same_generated_candidate" in latest_reason:
            return "unlock_gate_failed"
        return ""

    def _failure_reason_from_runtime(
        self,
        *,
        item: dict[str, Any],
        zero_sample: dict[str, Any],
        data_adequacy: dict[str, Any],
    ) -> str:
        sample_size = int(item.get("latest_sample_size", 0) or 0)
        net = float(item.get("latest_net_return_after_costs", 0.0) or 0.0)
        win_rate = float(item.get("win_rate", 0.0) or 0.0)
        if sample_size > 0 and net <= 0.0:
            return (
                "performance_bad:nonzero_replay_result_rejected:"
                f"sample_size={sample_size}:net_return_after_costs={net}:win_rate={win_rate}"
            )
        classification = str(zero_sample.get("no_progress_classification", "") or "")
        zero_reason = str(data_adequacy.get("zero_decision_reason", "") or zero_sample.get("zero_sample_reason", "") or "")
        if classification in {"signal_rules_too_strict", "no_usable_signals"} or zero_reason == "strategy_filters_too_strict":
            return f"insufficient_signals:{zero_reason or classification}"
        if classification in {"missing_required_features", "insufficient_history"} or zero_reason in {
            "no_bars_for_timeframe",
            "insufficient_crypto_history",
            "insufficient_history",
        }:
            return f"missing_data:{zero_reason or classification}"
        return ""

    def render(self) -> str:
        report = self.build_report()
        lines = [
            str(report.get("title", "Generated Candidate State Report")),
            f"portfolio_research_status={report.get('portfolio_research_status', '') or ''}",
            f"research_universe_status={report.get('research_universe_status', '') or ''}",
            f"next_actionable_research_candidate={report.get('next_actionable_research_candidate', '') or ''}",
            f"next_actionable_research_command={report.get('next_actionable_research_command', '') or ''}",
            f"next_portfolio_action={report.get('next_portfolio_action', '') or ''}",
        ]
        for row in list(report.get("generated_candidates", []) or []):
            lines.extend(
                [
                    f"generated_candidate={row.get('candidate', '')}",
                    f"candidate_id={row.get('candidate_id', '')}",
                    f"base_strategy_id={row.get('base_strategy_id', '')}",
                    f"profile_id={row.get('profile_id', '')}",
                    f"timeframe={row.get('timeframe', '')}",
                    f"generated_at={row.get('generated_at', '')}",
                    f"lifecycle_status={row.get('lifecycle_status', '')}",
                    f"evaluation_status={row.get('evaluation_status', '')}",
                    f"baseline_sample_size={row.get('baseline_sample_size', '')}",
                    f"best_variant_sample_size={row.get('best_variant_sample_size', '')}",
                    f"terminal_status={row.get('terminal_status', '')}",
                    f"terminal_reason={row.get('terminal_reason', '')}",
                    f"research_status={row.get('research_status', '')}",
                    f"generated_candidate_evidence_at={row.get('generated_candidate_evidence_at', '')}",
                    f"latest_variant_evidence_at={row.get('latest_variant_evidence_at', '')}",
                    f"latest_diagnosis_at={row.get('latest_diagnosis_at', '')}",
                    f"asset_class={row.get('asset_class', '')}",
                    f"strategy_logic_implemented={row.get('strategy_logic_implemented', '')}",
                    f"profile_maps_to_executable_logic={row.get('profile_maps_to_executable_logic', '')}",
                    f"timeframe_supported_by_replay_engine={row.get('timeframe_supported_by_replay_engine', '')}",
                    f"required_bars_data_exist={row.get('required_bars_data_exist', '')}",
                    f"resampling_exists_if_native_bars_missing={row.get('resampling_exists_if_native_bars_missing', '')}",
                    f"replay_command_created={row.get('replay_command_created', '')}",
                    f"replay_command_ran={row.get('replay_command_ran', '')}",
                    f"exact_replay_prep_failure_category={row.get('exact_replay_prep_failure_category', '')}",
                    f"exact_gate_failed={row.get('exact_gate_failed', '')}",
                    f"generated_idea_failure_classification={row.get('generated_idea_failure_classification', '')}",
                    f"generated_idea_failure_reason={row.get('generated_idea_failure_reason', '')}",
                    f"eligible_for_diagnosis={row.get('eligible_for_diagnosis', '')}",
                    f"excluded_from_planner={row.get('excluded_from_planner', '')}",
                    f"exclusion_reason={row.get('exclusion_reason', '')}",
                    f"eligible_for_portfolio_selection={row.get('eligible_for_portfolio_selection', '')}",
                    f"reason_if_not_eligible={row.get('reason_if_not_eligible', '')}",
                    f"reason_if_not_diagnosis_eligible={row.get('reason_if_not_diagnosis_eligible', '')}",
                ]
            )
        return "\n".join(lines)
