from __future__ import annotations

from typing import Any

from app.framework.reporting.strategy_portfolio_research_planner import (
    StrategyPortfolioResearchPlannerReport,
    _StrategyIdentity,
)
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
        self.portfolio_planner = StrategyPortfolioResearchPlannerReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
            operator_mode=True,
        )

    def build_report(self) -> dict[str, Any]:
        planner_report = self.portfolio_planner.build_report()
        ranked = list(planner_report.get("ranked_strategies", []) or [])
        rows = [self._build_candidate_row(item) for item in ranked]
        return {
            "title": "Promotion Blocker Report",
            "candidate_count": len(rows),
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
            f"current_known_best_candidate={report.get('current_known_best_candidate', '') or ''}",
            f"blocked_or_parked_candidate={report.get('blocked_or_parked_candidate', '') or ''}",
            f"next_actionable_research_candidate={report.get('next_actionable_research_candidate', '') or ''}",
            "",
        ]
        for row in report.get("rows", []) or []:
            lines.extend(
                [
                    f"candidate={row.get('candidate', '')}",
                    f"current_state={row.get('current_state', '')}",
                    f"final_blocker_reason={row.get('final_blocker_reason', '')}",
                    f"next_action={row.get('next_action', '')}",
                    f"manual_approval_status={row.get('manual_approval_status', '')}",
                    f"enabled_variant_status={row.get('enabled_variant_status', '')}",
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
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)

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
        promotion_required = bool(item.get("research_status") == "paper_candidate_requires_manual_approval")
        paper_approved = bool(promotion.get("paper_approved"))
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
            hard_gates.append(
                self._gate(
                    name="wider_replay_out_of_sample",
                    current_value=self._wider_replay_state(item),
                    required_value="fresh wider replay evidence with adequate sample and non-fragile verdict",
                    passed=False,
                    source="paper_candidate_decision_report / audit follow-up",
                )
            )
        next_action = self._next_action(item, promotion_required, paper_approved, enabled_variant)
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
            ),
            "next_action": next_action,
            "manual_approval_status": "approved" if paper_approved else "required",
            "enabled_variant_status": "enabled" if enabled_variant else "not_enabled",
        }

    def _identity(self, item: dict[str, Any]):
        return _StrategyIdentity(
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

    def _requires_wider_replay(self, item: dict[str, Any]) -> bool:
        research_status = str(item.get("research_status", "") or "")
        audit_verdict = str(((item.get("audit_report", {}) or {}).get("audit_verdict", "")) or "")
        return research_status == "promising_but_failed_audit" or audit_verdict in {
            "paper_candidate_needs_more_replay",
            "paper_candidate_reject_due_to_concentration",
        }

    def _wider_replay_state(self, item: dict[str, Any]) -> str:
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
    ) -> str:
        if not bool(promotion.get("paper_approved")) and str(item.get("research_status", "") or "") == "paper_candidate_requires_manual_approval":
            return "manual_paper_approval_missing"
        if str(((audit_report or {}).get("audit_verdict", "")) or ""):
            return str(audit_report.get("audit_verdict", "") or "")
        if not enabled_variant and str(item.get("research_status", "") or "") == "paper_candidate_requires_manual_approval":
            return "enabled_exact_variant_missing"
        return str(item.get("paper_candidate_path", "") or item.get("research_status", "") or "unknown")
