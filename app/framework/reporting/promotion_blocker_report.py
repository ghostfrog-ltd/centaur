from __future__ import annotations

import time
from typing import Any

from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = "Read-only promotion blocker report. No paper trades, approvals, or live settings were changed."


class PromotionBlockerReport:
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
        self.portfolio_planner: Any | None = None

    def build_report(self) -> dict[str, Any]:
        if self.portfolio_planner is None:
            from app.framework.reporting.strategy_portfolio_research_planner import (
                StrategyPortfolioResearchPlannerReport,
            )

            self.portfolio_planner = StrategyPortfolioResearchPlannerReport(
                config=self.config,
                usage_ledger=self.usage_ledger,
                operator_mode=True,
            )
        self._configure_planner_fast_path()
        planner_started = time.perf_counter()
        planner_report = self.portfolio_planner.build_report()
        planner_elapsed_ms = int((time.perf_counter() - planner_started) * 1000)
        coverage_diagnostics = list(planner_report.get("expensive_coverage_scan_diagnostics", []) or [])
        skipped_diagnostics = [
            dict(item)
            for item in coverage_diagnostics
            if str(item.get("status", "") or "") == "skipped"
        ]
        ranked = list(planner_report.get("ranked_strategies", []) or [])
        rows = [self._build_candidate_row(item) for item in ranked]
        return {
            "title": "Promotion Blocker Report",
            "candidate_count": len(rows),
            "tracked_exact_research_candidates": self._tracked_exact_research_candidates(),
            "planner_build_elapsed_ms": planner_elapsed_ms,
            "skipped_expensive_coverage_scan": "yes" if skipped_diagnostics else "no",
            "skipped_expensive_coverage_scan_reason": str((skipped_diagnostics[0] if skipped_diagnostics else {}).get("reason", "") or ""),
            "deep_scan_command": str((skipped_diagnostics[0] if skipped_diagnostics else {}).get("deep_scan_command", "") or ""),
            "expensive_coverage_scan_diagnostics": coverage_diagnostics,
            "current_known_best_candidate": self._identity_string(
                planner_report.get("current_known_best_candidate")
            ),
            "blocked_or_parked_candidate": self._identity_string(
                planner_report.get("blocked_or_parked_candidate")
            ),
            "next_actionable_research_candidate": self._identity_string(
                planner_report.get("next_actionable_research_candidate")
            ),
            "rows": rows,
            "runtime_manual_approval_contract": {
                "required": True,
                "enforced_at_runtime": True,
                "details": (
                    "Broker paper approval now requires a persisted strategy_promotions row "
                    "with paper_approved=true before _build_paper_trade_approval can pass."
                ),
            },
            "safety_statement": SAFETY_STATEMENT,
        }

    def render(self) -> str:
        report = self.build_report()
        lines = [
            str(report.get("title", "Promotion Blocker Report")),
            f"candidate_count={int(report.get('candidate_count', 0) or 0)}",
            f"planner_build_elapsed_ms={int(report.get('planner_build_elapsed_ms', 0) or 0)}",
            f"skipped_expensive_coverage_scan={report.get('skipped_expensive_coverage_scan', 'no')}",
            f"skipped_expensive_coverage_scan_reason={report.get('skipped_expensive_coverage_scan_reason', '')}",
            f"deep_scan_command={report.get('deep_scan_command', '')}",
            f"current_known_best_candidate={report.get('current_known_best_candidate', '') or ''}",
            f"blocked_or_parked_candidate={report.get('blocked_or_parked_candidate', '') or ''}",
            f"next_actionable_research_candidate={report.get('next_actionable_research_candidate', '') or ''}",
            "",
        ]
        for diagnostic in list(report.get("expensive_coverage_scan_diagnostics", []) or []):
            lines.append(
                "coverage_scan_diagnostic="
                f"phase={diagnostic.get('phase', '-')}"
                f" | strategy_id={diagnostic.get('strategy_id', '-')}"
                f" | profile_id={diagnostic.get('profile_id', '-')}"
                f" | timeframe={diagnostic.get('timeframe', '-')}"
                f" | status={diagnostic.get('status', '-')}"
                f" | elapsed_ms={diagnostic.get('elapsed_ms', 0)}"
                f" | reason={diagnostic.get('reason', '-')}"
                f" | deep_scan_command={diagnostic.get('deep_scan_command', '-')}"
            )
        if report.get("expensive_coverage_scan_diagnostics"):
            lines.append("")
        for row in report.get("rows", []) or []:
            lines.extend(
                [
                    f"candidate={row.get('candidate', '')}",
                    f"current_state={row.get('current_state', '')}",
                    f"final_blocker_reason={row.get('final_blocker_reason', '')}",
                    f"next_action={row.get('next_action', '')}",
                    f"manual_approval_status={row.get('manual_approval_status', '')}",
                    f"enabled_variant_status={row.get('enabled_variant_status', '')}",
                    f"planner_evidence_source={row.get('planner_evidence_source', '')}",
                    f"blocker_evidence_source={row.get('blocker_evidence_source', '')}",
                    f"best_research_variant={self._compact_metrics(row.get('best_research_variant'))}",
                    f"latest_portfolio_baseline_metrics={self._compact_metrics(row.get('latest_portfolio_baseline_metrics'))}",
                    f"wider_symbol_stability_evidence={self._compact_wider_stability(row.get('wider_symbol_stability_evidence'))}",
                    f"wider_symbol_stability_variant_id={row.get('wider_symbol_stability_variant_id', '')}",
                    f"wider_symbol_stability_sample_size={row.get('wider_symbol_stability_sample_size', 0)}",
                    f"wider_symbol_stability_net_return_after_costs={row.get('wider_symbol_stability_net_return_after_costs', 0.0)}",
                    f"wider_symbol_stability_win_rate={row.get('wider_symbol_stability_win_rate', 0.0)}",
                    f"wider_symbol_stability_drawdown={row.get('wider_symbol_stability_drawdown')}",
                    f"wider_symbol_stability_verdict={row.get('wider_symbol_stability_verdict', '')}",
                    f"wider_symbol_stability_concentration_status={row.get('wider_symbol_stability_concentration_status', '')}",
                    f"wider_symbol_stability_drawdown_policy_pass={'yes' if row.get('wider_symbol_stability_drawdown_policy_pass') else 'no'}",
                    f"wider_symbol_stability_paper_eligible={'yes' if row.get('wider_symbol_stability_paper_eligible') else 'no'}",
                    f"best_wider_period_stability_variant={row.get('best_wider_period_stability_variant', '')}",
                    f"best_wider_period_paper_candidate_variant={row.get('best_wider_period_paper_candidate_variant', '')}",
                    f"paper_candidate_eligible_exact_variant={self._compact_exact_variant(row.get('paper_candidate_eligible_exact_variant'))}",
                    f"paper_candidate_exact_variant_explanation={row.get('paper_candidate_exact_variant_explanation', '')}",
                    f"blocker_audit_evidence_source={row.get('blocker_audit_evidence_source', '')}",
                    f"last_evaluation_timestamp={row.get('last_evaluation_timestamp', '')}",
                    f"best_ever_metrics={self._compact_metrics(row.get('best_ever_metrics'))}",
                    f"latest_metrics={self._compact_metrics(row.get('latest_metrics'))}",
                    f"near_miss_evidence_status={row.get('near_miss_evidence_status', '')}",
                ]
            )
            for gate in row.get("hard_gates", []) or []:
                lines.append(
                    "gate="
                    f"{gate.get('name', '')}"
                    f" | current={gate.get('current_value', '-')}"
                    f" | required={gate.get('required_value', '-')}"
                    f" | pass={'yes' if gate.get('passed') else 'no'}"
                    f" | source={gate.get('source', '-')}"
            )
            lines.append("")
        tracked = list(report.get("tracked_exact_research_candidates", []) or [])
        if tracked:
            lines.append("Tracked Exact Research Candidates")
            for item in tracked:
                lines.append(
                    f"tracked_exact_research_candidate={item.get('variant_id', '-')}"
                    f" | name={item.get('variant_name', '-')}"
                    f" | base_variant_id={item.get('base_variant_id', '-')}"
                    f" | sample_size={item.get('sample_size', 0)}"
                    f" | net_return_after_costs={item.get('net_return_after_costs', 0.0)}"
                    f" | win_rate={item.get('win_rate', 0.0)}"
                    f" | drawdown={item.get('drawdown')}"
                    f" | stable_across_symbols={item.get('stable_across_symbols', '-')}"
                    f" | concentration_status={item.get('concentration_status', '-')}"
                    f" | enabled={item.get('enabled', 'no')}"
                    f" | paper_trading_allowed={item.get('paper_trading_allowed', 'no')}"
                    f" | blocker={item.get('blocker', '-')}"
                )
            lines.append("")
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)

    def _configure_planner_fast_path(self) -> None:
        if self.portfolio_planner is None:
            return
        if hasattr(self.portfolio_planner, "skip_expensive_coverage_scan"):
            self.portfolio_planner.skip_expensive_coverage_scan = True
        if hasattr(self.portfolio_planner, "expensive_coverage_scan_skip_reason"):
            self.portfolio_planner.expensive_coverage_scan_skip_reason = (
                "PromotionBlockerReport uses persisted evaluation summaries and skips deep audit historical coverage scans by default"
            )
        if hasattr(self.portfolio_planner, "expensive_coverage_scan_diagnostics"):
            self.portfolio_planner.expensive_coverage_scan_diagnostics = []

    def _build_candidate_row(self, item: dict[str, Any]) -> dict[str, Any]:
        identity = self._identity(item)
        decision = self.portfolio_planner._matching_research_cycle_decision(identity)
        audit_report = dict(item.get("audit_report", {}) or {})
        promotion = self.usage_ledger.get_strategy_promotion(
            strategy_id=identity.base_strategy_id,
            profile_id=identity.profile_id,
        ) or {}
        enabled_variant = self._enabled_variant(
            strategy_id=identity.base_strategy_id,
            profile_id=identity.profile_id,
            timeframe=identity.timeframe,
            variant_id=str(item.get("selected_variant_id", "") or ""),
        )
        current_sample_size = int(item.get("latest_sample_size", 0) or 0)
        current_net = float(item.get("latest_net_return_after_costs", 0.0) or 0.0)
        current_win_rate = float(item.get("win_rate", 0.0) or 0.0)
        current_drawdown = item.get("drawdown")
        current_windows = int(decision.get("windows_tested_count", 0) or 0)
        current_symbol_count = self._current_symbol_count(audit_report)
        gross_positive_net_negative_count = self._gross_positive_net_negative_count(audit_report)
        cost_drag_threshold = max(10, current_sample_size // 10) if current_sample_size > 0 else 10
        audit_scan_skipped = str(audit_report.get("skipped_expensive_coverage_scan", "") or "") == "yes"
        promotion_required = bool(item.get("research_status") == "paper_candidate_requires_manual_approval")
        paper_approved = bool(promotion.get("paper_approved"))
        wider_stability_evidence = self._best_wider_symbol_stability_evidence(
            base_strategy_id=identity.base_strategy_id,
            profile_id=identity.profile_id,
            timeframe=identity.timeframe,
        )
        hard_gates = [
            self._gate(
                name="replay_windows",
                current_value=current_windows,
                required_value=int(self.config.research_min_windows),
                passed=current_windows >= int(self.config.research_min_windows),
                source="research_cycle_decision.windows_tested_count",
            ),
            self._gate(
                name="minimum_sample_size",
                current_value=current_sample_size,
                required_value=int(self.config.research_min_proposals),
                passed=current_sample_size >= int(self.config.research_min_proposals),
                source="portfolio.latest_sample_size",
            ),
            self._gate(
                name="minimum_net_return_after_costs",
                current_value=round(current_net, 6),
                required_value=float(self.config.research_min_net_return_pct),
                passed=current_net >= float(self.config.research_min_net_return_pct),
                source="portfolio.latest_net_return_after_costs",
            ),
            self._gate(
                name="minimum_win_rate",
                current_value=round(current_win_rate, 6),
                required_value=float(self.config.research_min_net_win_rate),
                passed=current_win_rate >= float(self.config.research_min_net_win_rate),
                source="portfolio.win_rate",
            ),
            self._gate(
                name="drawdown_vs_return",
                current_value=current_drawdown if current_drawdown is not None else "-",
                required_value=f"<= abs(net_return) ({abs(current_net):.6f})",
                passed=(
                    current_drawdown is None
                    or float(current_drawdown or 0.0) <= max(0.0, abs(float(current_net or 0.0)))
                ),
                source="variant_failure.max_drawdown_too_high",
            ),
            self._gate(
                name="concentration_symbol_diversity",
                current_value=current_symbol_count if current_symbol_count is not None else "-",
                required_value="> 1 symbol with decisions",
                passed=current_symbol_count is None or current_symbol_count > 1,
                source="variant_failure.concentration_fragility",
            ),
            self._gate(
                name="audit_sample_size",
                current_value=current_sample_size,
                required_value=">= 150 preferred / >= 50 hard minimum",
                passed=current_sample_size >= int(self.config.research_min_proposals),
                source="paper_candidate_audit.too_few_samples",
            ),
            self._gate(
                name="audit_concentration",
                current_value=self._symbol_concentration(audit_report),
                required_value="< 50% profit from one symbol and < 75% from one month",
                passed=str(audit_report.get("audit_verdict", "") or "") != "paper_candidate_reject_due_to_concentration",
                source="paper_candidate_audit.one_symbol_dominates_profit/one_month_dominates_profit",
            ),
            self._gate(
                name="audit_drawdown",
                current_value=current_drawdown if current_drawdown is not None else "-",
                required_value="< 0.9",
                passed=str(audit_report.get("audit_verdict", "") or "") != "paper_candidate_reject_due_to_drawdown",
                source="paper_candidate_audit.high_drawdown_despite_positive_return",
            ),
            self._gate(
                name="cost_drag",
                current_value=gross_positive_net_negative_count,
                required_value=f"< {cost_drag_threshold}",
                passed=gross_positive_net_negative_count < cost_drag_threshold,
                source="paper_candidate_audit.costs_turn_many_gross_winners_negative",
            ),
            self._gate(
                name="audit_deep_scan_coverage",
                current_value="skipped" if audit_scan_skipped else "available_or_not_required",
                required_value="deep audit scan completed when audit evidence is required",
                passed=not audit_scan_skipped,
                source="promotion_blocker_report.skipped_expensive_coverage_scan",
            ),
            self._gate(
                name="manual_paper_approval",
                current_value="approved" if paper_approved else "missing",
                required_value="persisted paper_approved=true",
                passed=paper_approved,
                source="strategy_promotions.paper_approved",
            ),
            self._gate(
                name="enabled_exact_variant",
                current_value=str(enabled_variant.get("variant_id", "") or "-"),
                required_value="enabled exact variant row",
                passed=bool(enabled_variant),
                source="strategy_variant_definitions.enabled",
            ),
        ]
        wider_required = self._requires_wider_replay(item)
        if wider_required:
            wider_passed = self._wider_symbol_stability_passed(wider_stability_evidence)
            hard_gates.append(
                self._gate(
                    name="wider_replay_out_of_sample",
                    current_value=self._wider_replay_state(item, wider_stability_evidence=wider_stability_evidence),
                    required_value="fresh wider replay evidence with adequate sample and non-fragile verdict",
                    passed=wider_passed,
                    source="paper_candidate_decision_report / audit follow-up",
                )
            )
        next_action = self._next_action(item, promotion_required, paper_approved, enabled_variant)
        best_research_variant = dict(item.get("best_ever_metrics", {}) or {})
        latest_portfolio_baseline_metrics = dict(item.get("latest_metrics", {}) or {})
        exact_variant = self._paper_candidate_exact_variant(
            item=item,
            promotion=promotion,
            enabled_variant=enabled_variant,
            hard_gates=hard_gates,
        )
        return {
            "candidate": self._identity_string(item),
            "strategy_id": identity.base_strategy_id,
            "profile_id": identity.profile_id,
            "timeframe": identity.timeframe,
            "current_state": str(item.get("research_status", "") or "unknown"),
            "hard_gates": hard_gates,
            "final_blocker_reason": self._final_blocker_reason(
                item=item,
                audit_report=audit_report,
                promotion=promotion,
                enabled_variant=enabled_variant,
                hard_gates=hard_gates,
                wider_stability_evidence=wider_stability_evidence,
            ),
            "next_action": next_action,
            "manual_approval_status": "approved" if paper_approved else "required",
            "enabled_variant_status": "enabled" if enabled_variant else "not_enabled",
            "planner_evidence_source": str(item.get("planner_evidence_source", "") or ""),
            "blocker_evidence_source": str(item.get("blocker_evidence_source", "") or "portfolio.latest_variant_report_baseline_metrics"),
            "best_research_variant": best_research_variant,
            "latest_portfolio_baseline_metrics": latest_portfolio_baseline_metrics,
            "paper_candidate_eligible_exact_variant": exact_variant,
            "paper_candidate_exact_variant_explanation": self._paper_candidate_exact_variant_explanation(
                exact_variant=exact_variant,
                wider_stability_evidence=wider_stability_evidence,
            ),
            "wider_symbol_stability_evidence": wider_stability_evidence,
            "wider_symbol_stability_variant_id": str(wider_stability_evidence.get("variant_id", "") or ""),
            "wider_symbol_stability_sample_size": int(wider_stability_evidence.get("sample_size", 0) or 0),
            "wider_symbol_stability_net_return_after_costs": float(wider_stability_evidence.get("net_return_after_costs", 0.0) or 0.0),
            "wider_symbol_stability_win_rate": float(wider_stability_evidence.get("win_rate", 0.0) or 0.0),
            "wider_symbol_stability_drawdown": wider_stability_evidence.get("drawdown"),
            "wider_symbol_stability_verdict": str(wider_stability_evidence.get("verdict", "") or ""),
            "wider_symbol_stability_concentration_status": str(wider_stability_evidence.get("concentration_status", "") or ""),
            "wider_symbol_stability_drawdown_policy_pass": self._wider_drawdown_policy_passed(wider_stability_evidence),
            "wider_symbol_stability_paper_eligible": self._wider_symbol_stability_paper_eligible(wider_stability_evidence),
            "best_wider_period_stability_variant": (
                str(wider_stability_evidence.get("variant_id", "") or "")
                if self._wider_symbol_stability_passed(wider_stability_evidence)
                else ""
            ),
            "best_wider_period_paper_candidate_variant": (
                str(wider_stability_evidence.get("variant_id", "") or "")
                if self._wider_symbol_stability_paper_eligible(wider_stability_evidence)
                else ""
            ),
            "blocker_audit_evidence_source": self._blocker_audit_evidence_source(
                audit_report=audit_report,
                latest_metrics=latest_portfolio_baseline_metrics,
            ),
            "last_evaluation_timestamp": str(item.get("last_evaluation_timestamp", "") or ""),
            "best_ever_metrics": best_research_variant,
            "latest_metrics": latest_portfolio_baseline_metrics,
            "near_miss_evidence_status": str(item.get("near_miss_evidence_status", "") or ""),
            "near_miss_deprioritised_reason": str(item.get("near_miss_deprioritised_reason", "") or ""),
        }

    def _tracked_exact_research_candidates(self) -> list[dict[str, Any]]:
        definitions = self.usage_ledger.list_strategy_variant_definitions()
        tracked_definitions = [
            dict(row)
            for row in definitions
            if str(row.get("generation_reason", "") or "") == "pullback_severity_exclude_1_00_1_10"
        ]
        if not tracked_definitions:
            return []
        evaluations = self.usage_ledger.list_strategy_variant_evaluations(limit=500)
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for evaluation in evaluations:
            variant_id = str(evaluation.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = dict(evaluation)
        rows: list[dict[str, Any]] = []
        for definition in tracked_definitions:
            variant_id = str(definition.get("variant_id", "") or "")
            evaluation = dict(latest_by_variant.get(variant_id, {}) or {})
            raw = dict(evaluation.get("raw_json", {}) or {})
            aggregate = dict(raw.get("aggregate_summary", {}) or {})
            concentration = dict(raw.get("concentration_risk", {}) or {})
            source_branch = dict(raw.get("source_branch_report", {}) or {})
            rows.append(
                {
                    "variant_id": variant_id,
                    "variant_name": str(definition.get("generation_reason", "") or ""),
                    "base_variant_id": str(definition.get("parent_variant_id", "") or source_branch.get("base_variant_id", "") or ""),
                    "strategy_id": str(definition.get("base_strategy_id", "") or ""),
                    "profile_id": str(definition.get("profile_id", "") or ""),
                    "timeframe": str(definition.get("timeframe", "") or ""),
                    "sample_size": int(evaluation.get("sample_size", aggregate.get("sample_size", 0)) or 0),
                    "net_return_after_costs": float(
                        evaluation.get("net_return_after_costs", aggregate.get("net_return_after_costs", 0.0)) or 0.0
                    ),
                    "win_rate": float(evaluation.get("win_rate", aggregate.get("win_rate", 0.0)) or 0.0),
                    "drawdown": evaluation.get("drawdown", aggregate.get("drawdown")),
                    "stable_across_symbols": "yes" if str(raw.get("overall_verdict", "") or "") == "stable_across_symbols" else "no",
                    "concentration_status": str(concentration.get("status", "") or ""),
                    "enabled": "yes" if bool(definition.get("enabled")) else "no",
                    "paper_trading_allowed": str(raw.get("paper_trading_allowed", "no") or "no"),
                    "evaluation_id": str(evaluation.get("evaluation_id", "") or ""),
                    "evaluated_at": evaluation.get("evaluated_at"),
                    "blocker": "research_only_variant_not_enabled_for_paper",
                }
            )
        rows.sort(
            key=lambda item: (
                str(item.get("strategy_id", "") or ""),
                str(item.get("profile_id", "") or ""),
                str(item.get("timeframe", "") or ""),
                str(item.get("variant_id", "") or ""),
            )
        )
        return rows

    def _identity(self, item: dict[str, Any]):
        from types import SimpleNamespace

        return SimpleNamespace(
            base_strategy_id=str(item.get("base_strategy_id", "") or ""),
            profile_id=str(item.get("profile_id", "") or ""),
            timeframe=str(item.get("timeframe", "") or ""),
        )

    def _identity_string(self, item: Any) -> str:
        item = dict(item or {})
        if not item:
            return ""
        return (
            f"{str(item.get('base_strategy_id', '') or '')}/"
            f"{str(item.get('profile_id', '') or '')}/"
            f"{str(item.get('timeframe', '') or '')}"
        )

    def _gate(
        self,
        *,
        name: str,
        current_value: Any,
        required_value: Any,
        passed: bool,
        source: str,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "current_value": current_value,
            "required_value": required_value,
            "passed": bool(passed),
            "source": source,
        }

    def _enabled_variant(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> dict[str, Any]:
        rows = self.usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        enabled = [row for row in rows if bool(row.get("enabled"))]
        if variant_id:
            for row in enabled:
                if str(row.get("variant_id", "") or "") == variant_id:
                    return dict(row)
            return {}
        return dict(enabled[0]) if enabled else {}

    def _current_symbol_count(self, audit_report: dict[str, Any]) -> int | None:
        candidate_metrics = dict(audit_report.get("candidate_metrics", {}) or {})
        symbols = list(candidate_metrics.get("symbols_tested", []) or [])
        return len(symbols) if symbols else None

    def _gross_positive_net_negative_count(self, audit_report: dict[str, Any]) -> int:
        candidate_metrics = dict(audit_report.get("candidate_metrics", {}) or {})
        return int(candidate_metrics.get("gross_positive_net_negative_count", 0) or 0)

    def _symbol_concentration(self, audit_report: dict[str, Any]) -> str:
        return str(audit_report.get("symbol_concentration", "") or "-")

    def _compact_metrics(self, metrics: Any) -> str:
        item = dict(metrics or {})
        if not item:
            return ""
        parts = [
            f"source={str(item.get('source', '') or '')}",
            f"sample_size={int(item.get('sample_size', 0) or 0)}",
            f"net_return_after_costs={float(item.get('net_return_after_costs', 0.0) or 0.0):.6f}",
            f"win_rate={float(item.get('win_rate', 0.0) or 0.0):.6f}",
        ]
        if item.get("drawdown") not in (None, ""):
            parts.append(f"drawdown={item.get('drawdown')}")
        if item.get("evaluated_at"):
            parts.append(f"evaluated_at={item.get('evaluated_at')}")
        if item.get("variant_id"):
            parts.append(f"variant_id={item.get('variant_id')}")
        for key in (
            "evaluation_id",
            "report_type",
            "dataset_id",
            "replay_id",
            "replay_window_start",
            "replay_window_end",
            "recommended_status",
        ):
            if item.get(key):
                parts.append(f"{key}={item.get(key)}")
        return ",".join(parts)

    def _compact_wider_stability(self, metrics: Any) -> str:
        item = dict(metrics or {})
        if not item:
            return "unavailable"
        parts = [
            f"source={str(item.get('source', '') or '')}",
            f"variant_id={str(item.get('variant_id', '') or '')}",
            f"sample_size={int(item.get('sample_size', 0) or 0)}",
            f"net_return_after_costs={float(item.get('net_return_after_costs', 0.0) or 0.0):.6f}",
            f"win_rate={float(item.get('win_rate', 0.0) or 0.0):.6f}",
            f"drawdown={item.get('drawdown')}",
            f"verdict={str(item.get('verdict', '') or '')}",
            f"concentration_status={str(item.get('concentration_status', '') or '')}",
            f"drawdown_policy_pass={'yes' if self._wider_drawdown_policy_passed(item) else 'no'}",
        ]
        for key in (
            "evaluation_id",
            "report_type",
            "dataset_id",
            "replay_id",
            "replay_window_start",
            "replay_window_end",
            "evaluated_at",
        ):
            if item.get(key):
                parts.append(f"{key}={item.get(key)}")
        return ",".join(parts)

    def _compact_exact_variant(self, payload: Any) -> str:
        item = dict(payload or {})
        if not item:
            return ""
        parts = [
            f"variant_id={str(item.get('variant_id', '') or '-')}",
            f"paper_eligible={'yes' if item.get('paper_eligible') else 'no'}",
            f"manual_approval={'approved' if item.get('manual_approval') else 'missing'}",
            f"enabled_exact_variant={'yes' if item.get('enabled_exact_variant') else 'no'}",
        ]
        failed = list(item.get("failed_hard_gates", []) or [])
        if failed:
            parts.append(f"failed_hard_gates={','.join(str(name) for name in failed)}")
        if item.get("evidence_source"):
            parts.append(f"evidence_source={item.get('evidence_source')}")
        return ",".join(parts)

    def _paper_candidate_exact_variant(
        self,
        *,
        item: dict[str, Any],
        promotion: dict[str, Any],
        enabled_variant: dict[str, Any],
        hard_gates: list[dict[str, Any]],
    ) -> dict[str, Any]:
        best_metrics = dict(item.get("best_ever_metrics", {}) or {})
        variant_id = str(
            item.get("selected_variant_id", "")
            or best_metrics.get("variant_id", "")
            or ""
        )
        failed = [
            str(gate.get("name", "") or "")
            for gate in hard_gates
            if not bool(gate.get("passed")) and str(gate.get("name", "") or "")
        ]
        return {
            "variant_id": variant_id,
            "paper_eligible": not failed,
            "manual_approval": bool(promotion.get("paper_approved")),
            "enabled_exact_variant": bool(enabled_variant),
            "failed_hard_gates": failed,
            "evidence_source": str(best_metrics.get("source", "") or item.get("planner_evidence_source", "") or ""),
            "evaluation_id": str(best_metrics.get("evaluation_id", "") or ""),
            "recommended_status": str(best_metrics.get("recommended_status", "") or ""),
        }

    def _paper_candidate_exact_variant_explanation(
        self,
        *,
        exact_variant: dict[str, Any],
        wider_stability_evidence: dict[str, Any],
    ) -> str:
        exact_variant_id = str((exact_variant or {}).get("variant_id", "") or "")
        wider_variant_id = str((wider_stability_evidence or {}).get("variant_id", "") or "")
        if not exact_variant_id and not wider_variant_id:
            return "no exact paper candidate variant or wider all-symbol stability variant was found"
        if wider_variant_id and exact_variant_id and wider_variant_id != exact_variant_id:
            return (
                "paper_candidate_eligible_exact_variant comes from the portfolio planner selected_variant_id/best metrics lane; "
                "wider_symbol_stability_variant_id comes from persisted symbol_subset_stability_all_symbols evidence and does not enable or replace the exact paper variant"
            )
        if wider_variant_id and exact_variant_id == wider_variant_id:
            return "the portfolio planner exact variant matches the wider all-symbol stability evidence variant"
        if exact_variant_id:
            return "paper_candidate_eligible_exact_variant comes from the portfolio planner selected_variant_id/best metrics lane; no wider all-symbol stability evidence was found"
        return "wider all-symbol stability evidence exists, but the portfolio planner did not expose an exact paper candidate variant"

    def _best_wider_symbol_stability_evidence(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        if getter is None:
            return {}
        rows = getter(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=300,
        )
        candidates: list[dict[str, Any]] = []
        for row in list(rows or []):
            raw = dict(row.get("raw_json", {}) or {})
            if str(raw.get("report_type", "") or "") != "symbol_subset_stability_all_symbols":
                continue
            if not bool(raw.get("wider_period")):
                continue
            concentration = dict(raw.get("concentration_risk", {}) or {})
            replay_window = dict(raw.get("replay_window", {}) or {})
            aggregate = dict(raw.get("aggregate_summary", {}) or {})
            candidates.append(
                {
                    "source": "strategy_variant_evaluations.symbol_subset_stability_all_symbols",
                    "variant_id": str(row.get("variant_id", "") or ""),
                    "evaluation_id": str(row.get("evaluation_id", "") or ""),
                    "report_type": str(raw.get("report_type", "") or ""),
                    "dataset_id": str(row.get("dataset_id", "") or ""),
                    "replay_id": str(row.get("replay_id", "") or ""),
                    "replay_window_start": replay_window.get("start_at"),
                    "replay_window_end": replay_window.get("end_at"),
                    "evaluated_at": row.get("evaluated_at"),
                    "sample_size": int(row.get("sample_size", aggregate.get("sample_size", 0)) or 0),
                    "net_return_after_costs": float(
                        row.get("net_return_after_costs", aggregate.get("net_return_after_costs", 0.0)) or 0.0
                    ),
                    "win_rate": float(row.get("win_rate", aggregate.get("win_rate", 0.0)) or 0.0),
                    "drawdown": row.get("drawdown", aggregate.get("drawdown")),
                    "verdict": str(raw.get("overall_verdict", "") or raw.get("stability_verdict", "") or ""),
                    "concentration_status": str(concentration.get("status", "") or ""),
                    "symbols_tested": list(raw.get("symbols_tested", row.get("symbols_tested", [])) or []),
                    "symbols_profitable": list(raw.get("symbols_profitable", []) or []),
                    "symbols_unprofitable": list(raw.get("symbols_unprofitable", []) or []),
                    "raw": raw,
                }
            )
        if not candidates:
            return {}
        candidates.sort(key=self._wider_symbol_stability_sort_key, reverse=True)
        return dict(candidates[0])

    def _wider_symbol_stability_sort_key(self, item: dict[str, Any]) -> tuple[Any, ...]:
        stable = 1 if self._wider_symbol_stability_passed(item) else 0
        drawdown_policy = 1 if self._wider_drawdown_policy_passed(item) else 0
        return (
            stable,
            drawdown_policy,
            int(item.get("sample_size", 0) or 0),
            float(item.get("net_return_after_costs", 0.0) or 0.0),
            float(item.get("win_rate", 0.0) or 0.0),
            str(item.get("evaluated_at", "") or ""),
            str(item.get("evaluation_id", "") or ""),
        )

    def _wider_symbol_stability_passed(self, evidence: dict[str, Any]) -> bool:
        if not evidence:
            return False
        return (
            str(evidence.get("verdict", "") or "") == "stable_across_symbols"
            and str(evidence.get("concentration_status", "") or "") == "not_concentrated"
            and int(evidence.get("sample_size", 0) or 0) >= int(self.config.research_min_proposals)
            and float(evidence.get("net_return_after_costs", 0.0) or 0.0) >= float(self.config.research_min_net_return_pct)
            and float(evidence.get("win_rate", 0.0) or 0.0) >= float(self.config.research_min_net_win_rate)
        )

    def _wider_drawdown_policy_passed(self, evidence: dict[str, Any]) -> bool:
        if not evidence:
            return False
        drawdown = evidence.get("drawdown")
        if drawdown in (None, ""):
            return True
        net = float(evidence.get("net_return_after_costs", 0.0) or 0.0)
        return float(drawdown or 0.0) <= max(0.0, abs(net))

    def _wider_symbol_stability_paper_eligible(self, evidence: dict[str, Any]) -> bool:
        return self._wider_symbol_stability_passed(evidence) and self._wider_drawdown_policy_passed(evidence)

    def _blocker_audit_evidence_source(
        self,
        *,
        audit_report: dict[str, Any],
        latest_metrics: dict[str, Any],
    ) -> str:
        verdict = str((audit_report or {}).get("audit_verdict", "") or "")
        if verdict:
            return f"paper_candidate_audit.{verdict}"
        return str(latest_metrics.get("source", "") or "portfolio.latest_variant_report_baseline_metrics")

    def _requires_wider_replay(self, item: dict[str, Any]) -> bool:
        research_status = str(item.get("research_status", "") or "")
        audit_verdict = str(((item.get("audit_report", {}) or {}).get("audit_verdict", "")) or "")
        return research_status == "promising_but_failed_audit" or audit_verdict in {
            "paper_candidate_needs_more_replay",
            "paper_candidate_reject_due_to_concentration",
        }

    def _wider_replay_state(
        self,
        item: dict[str, Any],
        *,
        wider_stability_evidence: dict[str, Any] | None = None,
    ) -> str:
        if wider_stability_evidence:
            return str(wider_stability_evidence.get("verdict", "") or "wide_replay_present")
        wide = dict(item.get("wide_symbol_stability", {}) or {})
        if wide:
            return str(wide.get("stability_verdict", "") or "wide_replay_present")
        return "not_run"

    def _next_action(
        self,
        item: dict[str, Any],
        promotion_required: bool,
        paper_approved: bool,
        enabled_variant: dict[str, Any],
    ) -> str:
        if promotion_required and paper_approved and enabled_variant:
            return "enable paper"
        if promotion_required and not paper_approved:
            return "require manual approval"
        research_status = str(item.get("research_status", "") or "")
        audit_verdict = str(((item.get("audit_report", {}) or {}).get("audit_verdict", "")) or "")
        if audit_verdict == "paper_candidate_reject_due_to_concentration":
            return "run wider replay"
        if audit_verdict == "paper_candidate_needs_more_replay":
            return "collect more replay data"
        if research_status in {"insufficient_data", "untested_strategy", "audit_required", "active_research"}:
            return "collect more replay data"
        if research_status in {"deprioritise", "retire_candidate"} or audit_verdict == "paper_candidate_reject_due_to_drawdown":
            return "reject permanently"
        if promotion_required:
            return "require manual approval"
        return "collect more replay data"

    def _final_blocker_reason(
        self,
        *,
        item: dict[str, Any],
        audit_report: dict[str, Any],
        promotion: dict[str, Any],
        enabled_variant: dict[str, Any],
        hard_gates: list[dict[str, Any]],
        wider_stability_evidence: dict[str, Any],
    ) -> str:
        failed_gate_names = [
            str(gate.get("name", "") or "")
            for gate in hard_gates
            if not bool(gate.get("passed")) and str(gate.get("name", "") or "")
        ]
        baseline_failures = [
            name
            for name in failed_gate_names
            if name not in {
                "manual_paper_approval",
                "enabled_exact_variant",
                "wider_replay_out_of_sample",
                "audit_deep_scan_coverage",
            }
        ]
        parts: list[str] = []
        if baseline_failures:
            parts.append(f"latest_baseline_hard_gate_failures:{','.join(baseline_failures)}")
        if "audit_deep_scan_coverage" in failed_gate_names:
            parts.append("deep_audit_scan_skipped")
        if wider_stability_evidence:
            if self._wider_symbol_stability_passed(wider_stability_evidence):
                parts.append("wider_symbol_stability=passed")
            else:
                verdict = str(wider_stability_evidence.get("verdict", "") or "present_but_not_passing")
                parts.append(f"wider_symbol_stability={verdict}")
            if not self._wider_drawdown_policy_passed(wider_stability_evidence):
                parts.append("wider_drawdown_policy=failed")
        elif "wider_replay_out_of_sample" in failed_gate_names:
            parts.append("wider_symbol_stability=missing")
        if "enabled_exact_variant" in failed_gate_names:
            parts.append("exact_paper_variant_not_enabled")
        if "manual_paper_approval" in failed_gate_names:
            parts.append("manual_paper_approval_missing")
        if parts:
            return ";".join(parts)
        if not bool(promotion.get("paper_approved")) and str(item.get("research_status", "") or "") == "paper_candidate_requires_manual_approval":
            return "manual_paper_approval_missing"
        if str(((audit_report or {}).get("audit_verdict", "")) or ""):
            return str(audit_report.get("audit_verdict", "") or "")
        if not enabled_variant and str(item.get("research_status", "") or "") == "paper_candidate_requires_manual_approval":
            return "enabled_exact_variant_missing"
        return str(item.get("paper_candidate_path", "") or item.get("research_status", "") or "unknown")
