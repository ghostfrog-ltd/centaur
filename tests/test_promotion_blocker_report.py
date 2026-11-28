from __future__ import annotations

from types import SimpleNamespace
import unittest

from app.framework.reporting.promotion_blocker_report import PromotionBlockerReport


class _StubLedger:
    def __init__(self, evaluations=None) -> None:
        self.evaluations = list(evaluations or [])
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

    def list_strategy_variant_evaluations(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        variant_id: str = "",
        limit: int = 500,
    ):
        rows = [dict(row) for row in self.evaluations]
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        if variant_id:
            rows = [row for row in rows if row["variant_id"] == variant_id]
        return rows[:limit]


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
                "planner_evidence_source": "strategy_variant_evaluations.best_net_return_after_costs",
                "blocker_evidence_source": "portfolio.latest_variant_report_baseline_metrics",
                "last_evaluation_timestamp": "2026-06-14T10:00:00+01:00",
                "best_ever_metrics": {
                    "source": "strategy_variant_evaluations.best_net_return_after_costs",
                    "sample_size": 51,
                    "net_return_after_costs": 1.048814,
                    "win_rate": 0.707231,
                    "drawdown": 0.2,
                    "evaluated_at": "2026-06-14T10:00:00+01:00",
                },
                "latest_metrics": {
                    "source": "portfolio.latest_variant_report_baseline_metrics",
                    "sample_size": 51,
                    "net_return_after_costs": 1.048814,
                    "win_rate": 0.707231,
                    "drawdown": 0.2,
                    "evaluated_at": "2026-06-14T10:00:00+01:00",
                },
                "near_miss_evidence_status": "genuine_near_miss",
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


class _SkipAwarePortfolioPlanner(_StubPortfolioPlanner):
    def __init__(self) -> None:
        self.skip_expensive_coverage_scan = False
        self.expensive_coverage_scan_skip_reason = ""
        self.expensive_coverage_scan_diagnostics = []

    def build_report(self):
        report = super().build_report()
        if self.skip_expensive_coverage_scan:
            diagnostic = {
                "phase": "planner_audit_historical_coverage_lookup",
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "1Hour",
                "status": "skipped",
                "elapsed_ms": 0,
                "reason": self.expensive_coverage_scan_skip_reason,
                "deep_scan_command": ".venv-mac/bin/python main.py --paper-candidate-audit --strategy-id mean_reversion.snapback --profile-id snapback --timeframe 1Hour",
            }
            self.expensive_coverage_scan_diagnostics = [diagnostic]
            report["ranked_strategies"][0]["audit_report"] = {
                "audit_verdict": "paper_candidate_audit_skipped_expensive_coverage_scan",
                "skipped_expensive_coverage_scan": "yes",
                "reason": self.expensive_coverage_scan_skip_reason,
                "deep_scan_command": diagnostic["deep_scan_command"],
                "candidate_metrics": {},
            }
            report["skipped_expensive_coverage_scan"] = "yes"
            report["expensive_coverage_scan_diagnostics"] = [diagnostic]
        return report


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
        self.assertEqual(first["planner_evidence_source"], "strategy_variant_evaluations.best_net_return_after_costs")
        self.assertEqual(first["blocker_evidence_source"], "portfolio.latest_variant_report_baseline_metrics")
        self.assertEqual(first["best_research_variant"]["source"], "strategy_variant_evaluations.best_net_return_after_costs")
        self.assertEqual(first["latest_portfolio_baseline_metrics"]["source"], "portfolio.latest_variant_report_baseline_metrics")
        self.assertTrue(first["paper_candidate_eligible_exact_variant"]["manual_approval"] is False)
        self.assertIn("manual_paper_approval", first["paper_candidate_eligible_exact_variant"]["failed_hard_gates"])
        self.assertEqual(first["blocker_audit_evidence_source"], "paper_candidate_audit.paper_candidate_audit_pass")
        self.assertEqual(first["last_evaluation_timestamp"], "2026-06-14T10:00:00+01:00")
        self.assertEqual(first["best_ever_metrics"]["net_return_after_costs"], 1.048814)
        self.assertEqual(first["latest_metrics"]["win_rate"], 0.707231)
        self.assertEqual(first["near_miss_evidence_status"], "genuine_near_miss")
        self.assertEqual(second["candidate"], "momentum.volatility_breakout/volatility_breakout/15Min")
        self.assertTrue(second["final_blocker_reason"].startswith("latest_baseline_hard_gate_failures:"))
        self.assertIn("replay_windows", second["final_blocker_reason"])
        self.assertIn("exact_paper_variant_not_enabled", second["final_blocker_reason"])
        self.assertIn("wider_symbol_stability=missing", second["final_blocker_reason"])
        self.assertEqual(second["blocker_audit_evidence_source"], "paper_candidate_audit.paper_candidate_reject_due_to_concentration")
        self.assertEqual(second["next_action"], "run wider replay")
        replay_window_gate = next(gate for gate in second["hard_gates"] if gate["name"] == "replay_windows")
        self.assertEqual(replay_window_gate["current_value"], 3)
        self.assertEqual(replay_window_gate["required_value"], 4)
        self.assertFalse(replay_window_gate["passed"])
        manual_gate = next(gate for gate in first["hard_gates"] if gate["name"] == "manual_paper_approval")
        self.assertEqual(manual_gate["current_value"], "missing")
        self.assertFalse(manual_gate["passed"])

    def test_report_shows_wider_symbol_stability_as_separate_evidence_lane(self) -> None:
        wide_variant_id = "crypto_pullback.extreme_drop_reversal_watch:extreme_drop_reversal_watch:1Hour:14996a7d95f1"
        reporter = PromotionBlockerReport(
            config=SimpleNamespace(
                research_min_windows=4,
                research_min_proposals=50,
                research_min_net_return_pct=0.10,
                research_min_net_win_rate=0.55,
            ),
            usage_ledger=_StubLedger(
                evaluations=[
                    {
                        "evaluation_id": f"{wide_variant_id}:symbol-stability-wide-all:abc123",
                        "variant_id": wide_variant_id,
                        "base_strategy_id": "momentum.volatility_breakout",
                        "profile_id": "volatility_breakout",
                        "timeframe": "15Min",
                        "dataset_id": "historical_crypto_bars:1Hour:wide_all_symbol_subset",
                        "replay_id": "symbol-stability-wide-ALL-SYMBOLS-20260622-120000",
                        "sample_size": 2547,
                        "net_return_after_costs": 0.347575,
                        "win_rate": 0.595603,
                        "drawdown": 0.7717,
                        "evaluated_at": "2026-06-22T12:00:00+01:00",
                        "symbols_tested": ["AAVE/USD", "BTC/USD"],
                        "raw_json": {
                            "report_type": "symbol_subset_stability_all_symbols",
                            "wider_period": True,
                            "overall_verdict": "stable_across_symbols",
                            "aggregate_summary": {
                                "sample_size": 2547,
                                "net_return_after_costs": 0.347575,
                                "win_rate": 0.595603,
                                "drawdown": 0.7717,
                            },
                            "symbols_tested": ["AAVE/USD", "BTC/USD"],
                            "symbols_profitable": ["AAVE/USD", "BTC/USD"],
                            "symbols_unprofitable": [],
                            "concentration_risk": {
                                "status": "not_concentrated",
                            },
                            "replay_window": {
                                "start_at": "2025-06-01T00:00:00+00:00",
                                "end_at": "2026-06-01T00:00:00+00:00",
                            },
                        },
                    }
                ]
            ),
        )
        reporter.portfolio_planner = _StubPortfolioPlanner()
        reporter.portfolio_planner._matching_research_cycle_decision = lambda identity: (
            {"windows_tested_count": 3}
            if identity.base_strategy_id == "momentum.volatility_breakout"
            else {"windows_tested_count": 4}
        )

        built = reporter.build_report()
        second = built["rows"][1]

        self.assertEqual(second["wider_symbol_stability_variant_id"], wide_variant_id)
        self.assertEqual(second["wider_symbol_stability_sample_size"], 2547)
        self.assertEqual(second["wider_symbol_stability_verdict"], "stable_across_symbols")
        self.assertEqual(second["wider_symbol_stability_concentration_status"], "not_concentrated")
        self.assertFalse(second["wider_symbol_stability_drawdown_policy_pass"])
        self.assertFalse(second["wider_symbol_stability_paper_eligible"])
        self.assertEqual(second["best_wider_period_stability_variant"], wide_variant_id)
        self.assertEqual(second["best_wider_period_paper_candidate_variant"], "")
        self.assertEqual(second["paper_candidate_eligible_exact_variant"]["variant_id"], "vb-variant")
        self.assertIn("does not enable or replace the exact paper variant", second["paper_candidate_exact_variant_explanation"])
        self.assertIn("latest_baseline_hard_gate_failures:", second["final_blocker_reason"])
        self.assertIn("wider_symbol_stability=passed", second["final_blocker_reason"])
        self.assertIn("wider_drawdown_policy=failed", second["final_blocker_reason"])
        wider_gate = next(gate for gate in second["hard_gates"] if gate["name"] == "wider_replay_out_of_sample")
        self.assertTrue(wider_gate["passed"])

    def test_report_uses_bounded_planner_path_and_marks_skipped_audit_scan(self) -> None:
        reporter = PromotionBlockerReport(
            config=SimpleNamespace(
                research_min_windows=4,
                research_min_proposals=50,
                research_min_net_return_pct=0.10,
                research_min_net_win_rate=0.55,
            ),
            usage_ledger=_StubLedger(),
        )
        planner = _SkipAwarePortfolioPlanner()
        reporter.portfolio_planner = planner
        reporter.portfolio_planner._matching_research_cycle_decision = lambda identity: {"windows_tested_count": 4}

        built = reporter.build_report()
        first = built["rows"][0]

        self.assertTrue(planner.skip_expensive_coverage_scan)
        self.assertEqual(built["skipped_expensive_coverage_scan"], "yes")
        self.assertIn("PromotionBlockerReport uses persisted evaluation summaries", built["skipped_expensive_coverage_scan_reason"])
        self.assertIn("--paper-candidate-audit", built["deep_scan_command"])
        self.assertIn("deep_audit_scan_skipped", first["final_blocker_reason"])
        audit_gate = next(gate for gate in first["hard_gates"] if gate["name"] == "audit_deep_scan_coverage")
        self.assertFalse(audit_gate["passed"])
