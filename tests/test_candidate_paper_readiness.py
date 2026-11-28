from __future__ import annotations

from types import SimpleNamespace
import contextlib
from io import StringIO
import sys
import unittest

import main as main_module
from app.framework.reporting import candidate_paper_readiness as readiness_module
from app.framework.reporting.candidate_paper_readiness import CandidatePaperReadinessReport


VARIANT_ID = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"


class _Ledger:
    def __init__(
        self,
        *,
        enabled: bool = True,
        params: dict[str, object] | None = None,
        promotion: dict[str, object] | None = None,
        evaluations: list[dict[str, object]] | None = None,
    ) -> None:
        self.definitions = [
            {
                "variant_id": VARIANT_ID,
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "enabled": enabled,
                "params_json": params
                if params is not None
                else {
                    "stop_loss_pct": 0.01,
                    "target_multiple": 1.1,
                    "holding_window_minutes": 240,
                },
            }
        ]
        self.promotion = promotion or {"paper_approved": False, "live_approved": False}
        self.evaluations = list(evaluations or [])

    def list_strategy_variant_definitions(self, *, base_strategy_id: str = "", profile_id: str = "", timeframe: str = ""):
        rows = list(self.definitions)
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        return [dict(row) for row in rows]

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
        if strategy_id == "mean_reversion.snapback" and profile_id == "snapback_generated_equity_6ac8a2d355":
            return dict(self.promotion)
        return None

    def list_strategy_variant_evaluations(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        variant_id: str = "",
        limit: int = 500,
        report_type: str = "",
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
        rows = rows[:limit]
        if report_type:
            rows = [row for row in rows if dict(row.get("raw_json", {}) or {}).get("report_type") == report_type]
        return rows


def _config(**overrides):
    values = {
        "paper_execution_default_notional_usd": 10.0,
        "paper_execution_max_open_positions": 10,
        "paper_execution_max_orders_per_tick": 1,
        "slack_alerts_enabled": True,
        "smtp_host": "smtp.example.test",
        "smtp_to": ("gary@example.test",),
        "live_execution_enabled": False,
        "live_execution_kill_switch": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class CandidatePaperReadinessTests(unittest.TestCase):
    def _report(self, *, ledger: _Ledger | None = None, config=None) -> CandidatePaperReadinessReport:
        return CandidatePaperReadinessReport(
            config=config or _config(),
            usage_ledger=ledger or _Ledger(),
        )

    def _build(self, report: CandidatePaperReadinessReport):
        return report.build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=VARIANT_ID,
        )

    def test_readiness_becomes_ready_only_when_paper_contract_matches_replay(self) -> None:
        built = self._build(self._report())

        self.assertEqual(built["replay_contract_loaded"], "yes")
        self.assertEqual(built["paper_contract_loaded"], "yes")
        self.assertEqual(built["replay_stop_loss_pct"], 0.01)
        self.assertEqual(built["paper_stop_loss_pct"], 0.01)
        self.assertEqual(built["replay_target_pct"], 0.011)
        self.assertEqual(built["paper_target_pct"], 0.011)
        self.assertEqual(built["replay_target_multiple"], 1.1)
        self.assertEqual(built["paper_target_multiple"], 1.1)
        self.assertEqual(built["replay_holding_window_minutes"], 240)
        self.assertEqual(built["paper_holding_window_minutes"], 240)
        self.assertEqual(built["replay_vs_paper_contract_match"], "yes")
        self.assertEqual(built["paper_would_execute_exact_same_rules"], "yes")
        self.assertEqual(built["paper_approval_readiness"], "ready_for_manual_paper_approval")
        self.assertEqual(built["paper_orders_placed"], 0)
        self.assertEqual(built["live_orders_placed"], 0)
        self.assertEqual(built["live_trading_allowed"], "no")

    def test_readiness_stays_blocked_when_paper_contract_differs_from_replay(self) -> None:
        original = readiness_module.paper_contract_from_replay_contract

        def mismatched_contract(replay_contract):
            contract = original(replay_contract)
            contract["paper_target_pct"] = 0.0165
            contract["paper_target_multiple"] = 1.65
            contract["paper_profit_capture_pct"] = 0.0165
            contract["paper_managed_exit_policy"] = "profit_after_1h_else_1d"
            contract["paper_holding_window_minutes"] = 1440
            contract["paper_max_hold_window_minutes"] = 1440
            return contract

        readiness_module.paper_contract_from_replay_contract = mismatched_contract
        try:
            built = self._build(self._report())
        finally:
            readiness_module.paper_contract_from_replay_contract = original

        self.assertEqual(built["replay_vs_paper_contract_match"], "no")
        self.assertEqual(built["paper_would_execute_exact_same_rules"], "no")
        self.assertEqual(
            built["paper_approval_readiness"],
            "blocked_replay_runtime_contract_mismatch",
        )
        self.assertIn("target_pct_mismatch", built["blockers"])
        self.assertIn("paper_profit_capture_pct_overrides_replay_target", built["blockers"])

    def test_unresolved_stop_or_target_fails_closed(self) -> None:
        built = self._build(self._report(ledger=_Ledger(params={"holding_window_minutes": 240})))

        self.assertEqual(built["replay_contract_loaded"], "no")
        self.assertEqual(built["paper_contract_loaded"], "no")
        self.assertEqual(
            built["paper_approval_readiness"],
            "blocked_replay_runtime_contract_mismatch",
        )
        self.assertIn("replay_stop_loss_pct_unresolved", built["blockers"])
        self.assertIn("replay_target_pct_unresolved", built["blockers"])

    def test_missing_stop_can_resolve_from_generated_profile(self) -> None:
        original_service = readiness_module.StrategyVariantResearchService

        class _Service:
            def __init__(self, **_kwargs):
                pass

            def _resolve_profile(self, **_kwargs):
                return SimpleNamespace(
                    stop_loss_pct=0.01,
                    target_multiple=1.75,
                    holding_window_minutes=240,
                )

        readiness_module.StrategyVariantResearchService = _Service
        try:
            built = self._build(
                self._report(
                    ledger=_Ledger(
                        params={
                            "target_multiple": 1.1,
                            "holding_window_minutes": 240,
                        }
                    )
                )
            )
        finally:
            readiness_module.StrategyVariantResearchService = original_service

        self.assertEqual(built["replay_contract_loaded"], "yes")
        self.assertEqual(built["replay_stop_loss_pct"], 0.01)
        self.assertEqual(built["replay_stop_loss_pct_source"], "resolved_strategy_profile")
        self.assertEqual(built["replay_target_pct"], 0.011)
        self.assertEqual(built["paper_approval_readiness"], "ready_for_manual_paper_approval")

    def test_disabled_exact_variant_blocks_readiness(self) -> None:
        built = self._build(self._report(ledger=_Ledger(enabled=False)))

        self.assertEqual(built["enabled_exact_variant_exists"], "no")
        self.assertEqual(
            built["paper_approval_readiness"],
            "blocked_replay_runtime_contract_mismatch",
        )
        self.assertIn("enabled_exact_variant_missing", built["blockers"])

    def test_readiness_shows_wider_stability_variant_without_overriding_exact_variant(self) -> None:
        wider_variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:14996a7d95f1"
        built = self._build(
            self._report(
                ledger=_Ledger(
                    evaluations=[
                        {
                            "variant_id": wider_variant_id,
                            "base_strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback_generated_equity_6ac8a2d355",
                            "timeframe": "1Hour",
                            "sample_size": 2547,
                            "net_return_after_costs": 0.347575,
                            "win_rate": 0.595603,
                            "drawdown": 0.7717,
                            "evaluated_at": "2026-06-22T12:00:00+01:00",
                            "raw_json": {
                                "report_type": "symbol_subset_stability_all_symbols",
                                "wider_period": True,
                                "overall_verdict": "stable_across_symbols",
                                "concentration_risk": {"status": "not_concentrated"},
                                "aggregate_summary": {
                                    "sample_size": 2547,
                                    "net_return_after_costs": 0.347575,
                                    "win_rate": 0.595603,
                                    "drawdown": 0.7717,
                                },
                            },
                        }
                    ]
                )
            )
        )

        self.assertEqual(built["candidate_variant_id"], VARIANT_ID)
        self.assertEqual(built["wider_symbol_stability_variant_id"], wider_variant_id)
        self.assertEqual(built["wider_symbol_stability_verdict"], "stable_across_symbols")
        self.assertEqual(built["exact_variant_matches_wider_symbol_stability"], "no")

    def test_cli_wires_candidate_paper_readiness(self) -> None:
        original_reporter = main_module.CandidatePaperReadinessReport
        original_argv = sys.argv
        captured: dict[str, object] = {}

        class _Reporter:
            def render(self, **kwargs):
                captured.update(kwargs)
                return "Candidate Paper Readiness Report\npaper_orders_placed=0\nlive_orders_placed=0"

        main_module.CandidatePaperReadinessReport = _Reporter
        sys.argv = [
            "main.py",
            "--candidate-paper-readiness",
            "--strategy-id",
            "mean_reversion.snapback",
            "--profile-id",
            "snapback_generated_equity_6ac8a2d355",
            "--timeframe",
            "1Hour",
            "--variant-id",
            VARIANT_ID,
        ]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.CandidatePaperReadinessReport = original_reporter
            sys.argv = original_argv
        self.assertIn("Candidate Paper Readiness Report", stdout.getvalue())
        self.assertEqual(captured["variant_id"], VARIANT_ID)
        self.assertEqual(captured["timeframe"], "1Hour")

    def test_short_variant_suffix_resolves_enabled_exact_variant(self) -> None:
        built = self._report().build_report(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id="7bb2d5e1c655",
        )

        self.assertEqual(built["variant_definition_loaded"], "yes")
        self.assertEqual(built["enabled_exact_variant_exists"], "yes")
        self.assertEqual(built["paper_approval_readiness"], "ready_for_manual_paper_approval")


if __name__ == "__main__":
    unittest.main()
