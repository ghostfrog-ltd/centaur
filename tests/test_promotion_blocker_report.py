from __future__ import annotations

from types import SimpleNamespace
import unittest

from app.framework.reporting.promotion_blocker_report import PromotionBlockerReport


class _StubLedger:
    def __init__(self) -> None:
        self.promotions = {
            ("mean_reversion.snapback", "snapback"): {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "paper_approved": 0,
                "paper_execution_profile": 0,
                "max_paper_notional_usd": 0.0,
                "max_open_trades": 0,
                "cooldown_minutes": 0,
            },
            ("momentum.volatility_breakout", "volatility_breakout"): {
                "strategy_id": "momentum.volatility_breakout",
                "profile_id": "volatility_breakout",
                "paper_approved": 1,
                "paper_execution_profile": 1,
                "max_paper_notional_usd": 10.0,
                "max_open_trades": 1,
                "cooldown_minutes": 60,
            },
        }

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
        return dict(self.promotions.get((strategy_id, profile_id), {}))

    def list_strategy_variant_definitions(self, *, base_strategy_id: str = "", profile_id: str = "", timeframe: str = ""):
        rows = [
            {
                "variant_id": "snap-variant",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "enabled": True,
            },
            {
                "variant_id": "vb-variant",
                "base_strategy_id": "momentum.volatility_breakout",
                "profile_id": "volatility_breakout",
                "timeframe": "15Min",
                "enabled": False,
            },
        ]
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        return [dict(row) for row in rows]


class _StubPortfolioPlanner:
    def build_report(self):
        ranked = [
            {
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "research_status": "paper_candidate_requires_manual_approval",
                "paper_candidate_path": "eligible_for_paper_candidate_audit",
                "latest_sample_size": 51,
                "latest_net_return_after_costs": 1.048814,
                "win_rate": 0.707231,
                "drawdown": 0.2,
                "selected_variant_id": "snap-variant",
                "audit_report": {
                    "audit_verdict": "paper_candidate_audit_pass",
                    "candidate_metrics": {
                        "symbols_tested": ["WDC", "AAPL"],
                        "gross_positive_net_negative_count": 0,
                    },
                    "symbol_concentration": "WDC:0.320",
                },
                "wide_symbol_stability": {},
            },
            {
                "base_strategy_id": "momentum.volatility_breakout",
                "profile_id": "volatility_breakout",
                "timeframe": "15Min",
                "research_status": "promising_but_failed_audit",
                "paper_candidate_path": "eligible_for_read_only_paper_candidate_audit",
                "latest_sample_size": 180,
                "latest_net_return_after_costs": 0.22,
                "win_rate": 0.58,
                "drawdown": 0.3,
                "selected_variant_id": "vb-variant",
                "audit_report": {
                    "audit_verdict": "paper_candidate_reject_due_to_concentration",
                    "candidate_metrics": {
                        "symbols_tested": ["MRVL"],
                        "gross_positive_net_negative_count": 0,
                    },
                    "symbol_concentration": "MRVL:0.810",
                },
                "wide_symbol_stability": {},
            },
        ]
        return {
            "ranked_strategies": ranked,
            "current_known_best_candidate": ranked[0],
            "blocked_or_parked_candidate": ranked[1],
            "next_actionable_research_candidate": ranked[0],
        }


class PromotionBlockerReportTests(unittest.TestCase):
    def test_report_shows_gate_values_and_next_action(self) -> None:
        reporter = PromotionBlockerReport(
            config=SimpleNamespace(
                research_min_windows=4,
                research_min_proposals=50,
                research_min_net_return_pct=0.10,
                research_min_net_win_rate=0.55,
            ),
            usage_ledger=_StubLedger(),
        )
        reporter.portfolio_planner = _StubPortfolioPlanner()
        reporter.portfolio_planner._matching_research_cycle_decision = lambda identity: (
            {"windows_tested_count": 4}
            if identity.base_strategy_id == "mean_reversion.snapback"
            else {"windows_tested_count": 3}
        )

        built = reporter.build_report()

        self.assertEqual(built["candidate_count"], 2)
        first, second = built["rows"]
        self.assertEqual(first["candidate"], "mean_reversion.snapback/snapback/1Hour")
        self.assertEqual(first["final_blocker_reason"], "manual_paper_approval_missing")
        self.assertEqual(first["next_action"], "require manual approval")
        self.assertEqual(second["candidate"], "momentum.volatility_breakout/volatility_breakout/15Min")
        self.assertEqual(second["final_blocker_reason"], "paper_candidate_reject_due_to_concentration")
        self.assertEqual(second["next_action"], "run wider replay")
        replay_window_gate = next(gate for gate in second["hard_gates"] if gate["name"] == "replay_windows")
        self.assertEqual(replay_window_gate["current_value"], 3)
        self.assertEqual(replay_window_gate["required_value"], 4)
        self.assertFalse(replay_window_gate["passed"])
        manual_gate = next(gate for gate in first["hard_gates"] if gate["name"] == "manual_paper_approval")
        self.assertEqual(manual_gate["current_value"], "missing")
        self.assertFalse(manual_gate["passed"])

