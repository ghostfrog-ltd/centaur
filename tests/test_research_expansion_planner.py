from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
import unittest

from app.framework.reporting.research_expansion_planner import ResearchExpansionPlannerReport


class _StubPortfolioPlanner:
    def __init__(self, report, refreshed_report=None):
        self.reports = [dict(report)]
        if refreshed_report is not None:
            self.reports.append(dict(refreshed_report))
        self.calls = 0

    def build_report(self):
        index = min(self.calls, len(self.reports) - 1)
        self.calls += 1
        return dict(self.reports[index])


class _StubWriteLedger:
    def __init__(self) -> None:
        self.rows = []
        self.definitions = []
        self.evaluations = []
        self.status_updates = []

    def ensure_strategy_variant_definition(self, **kwargs):
        row = dict(kwargs)
        self.rows.append(row)
        return {"variant_id": kwargs["variant_id"]}

    def list_strategy_variant_definitions(self, **kwargs):
        rows = []
        for row in self.definitions:
            if kwargs.get("base_strategy_id") and row.get("base_strategy_id") != kwargs["base_strategy_id"]:
                continue
            if kwargs.get("profile_id") and row.get("profile_id") != kwargs["profile_id"]:
                continue
            if kwargs.get("timeframe") and row.get("timeframe") != kwargs["timeframe"]:
                continue
            rows.append(dict(row))
        return rows

    def list_strategy_variant_evaluations(self, **kwargs):
        rows = []
        for row in self.evaluations:
            if kwargs.get("base_strategy_id") and row.get("base_strategy_id") != kwargs["base_strategy_id"]:
                continue
            if kwargs.get("profile_id") and row.get("profile_id") != kwargs["profile_id"]:
                continue
            if kwargs.get("timeframe") and row.get("timeframe") != kwargs["timeframe"]:
                continue
            rows.append(dict(row))
        return rows[: int(kwargs.get("limit", len(rows)) or len(rows))]

    def update_strategy_variant_definition_status(self, **kwargs):
        self.status_updates.append(dict(kwargs))


class _StubVariantService:
    def _resolve_profile(self, **_kwargs):
        return SimpleNamespace(
            parameters={
                "min_movement_pct": 0.12,
                "min_discovery_score": 3.0,
                "min_volume_ratio": 1.25,
                "min_atr_pct": 0.25,
            },
            holding_window_minutes=60,
            stop_loss_pct=0.01,
            target_multiple=2.0,
        )


class ResearchExpansionPlannerTests(unittest.TestCase):
    def test_exhausted_universe_returns_research_only_expansion_plan(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "generate_new_research_candidates",
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_required_operator_action": "generate_new_research_candidates",
                "next_data_runtime_action": {},
                "next_actionable_research_candidate": {},
            }
        )
        built = report.build_report()
        self.assertEqual(built["research_universe_status"], "exhausted_current_strategy_set")
        self.assertEqual(built["next_research_expansion_action"], "generate_new_strategy_family_research_only")
        self.assertEqual(built["next_required_operator_action"], "generate_new_research_candidates")
        self.assertEqual(built["paper_trading_allowed"], "no")
        self.assertEqual(built["live_state"], "unchanged")
        self.assertEqual(built["threshold_state"], "unchanged")
        self.assertEqual(built["promotion_policy_state"], "unchanged")

    def test_generates_distinct_range_breakout_candidate_specs(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = _StubWriteLedger()
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [
                    {
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout_wide_signal",
                        "timeframe": "15Min",
                        "research_status": "insufficient_history_after_variant_research",
                        "generated_candidate_metadata": {
                            "candidate_id": "generated.crypto_research.range_breakout.range_breakout_wide_signal.15Min.v1",
                            "source_profile_id": "range_breakout",
                        },
                    }
                ],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "expand_signal_generation_research_only",
                    "next_research_expansion_action": "widen_range_breakout_signal_search_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_required_operator_action": "expand_signal_generation_research_only",
                "next_data_runtime_action": {},
                "next_actionable_research_candidate": {},
            }
        )

        built = report.build_report()

        self.assertTrue(built["generated_candidate_specs"])
        spec = built["generated_candidate_specs"][0]
        self.assertEqual(spec["base_strategy_id"], "crypto_research.dip_rebound")
        self.assertTrue(spec["profile_id"].startswith("dip_rebound_intraday_retest_"))
        self.assertEqual(spec["source_profile_id"], "dip_rebound")
        self.assertEqual(spec["timeframe"], "15Min")
        self.assertEqual(spec["template_id"], "crypto_dip_rebound_intraday_retest_v1")
        self.assertTrue(spec["parameter_set"])
        self.assertEqual(spec["status"], "queued_for_research")
        self.assertTrue(spec["created_at"])
        self.assertTrue(spec["symbols_universe"])
        self.assertTrue(spec["entry_logic_summary"])
        self.assertTrue(spec["exit_logic_summary"])
        self.assertTrue(spec["risk_assumptions"])
        self.assertTrue(spec["expected_failure_modes"])
        self.assertEqual(spec["paper_trading_allowed"], "no")
        self.assertEqual(spec["command_execution_mode"], "allowlisted_research_only")
        self.assertIn("--run-strategy-variant-research", spec["next_recommended_command"])
        self.assertIn("executable template mutation", spec["why_this_is_different_from_failed_candidates"])
        self.assertEqual(report.research_usage_ledger.rows[0]["evaluation_status"], "queued_for_research")
        self.assertTrue(report.research_usage_ledger.rows[0]["profile_id"].startswith("dip_rebound_intraday_retest_"))
        metadata = report.research_usage_ledger.rows[0]["params"]["__research_candidate_metadata__"]
        self.assertTrue(metadata["actionable_generated_candidate"])
        self.assertEqual(metadata["status"], "queued_for_research")
        self.assertTrue(metadata["created_at"])
        self.assertEqual(metadata["strategy_family"], "crypto_research.dip_rebound")
        self.assertEqual(metadata["asset_class"], "crypto")
        self.assertTrue(metadata["symbols_universe"])
        self.assertTrue(metadata["entry_logic_summary"])
        self.assertTrue(metadata["exit_logic_summary"])
        self.assertTrue(metadata["risk_assumptions"])
        self.assertTrue(metadata["expected_failure_modes"])
        self.assertTrue(metadata["generated_at"])
        self.assertEqual(metadata["template_id"], "crypto_dip_rebound_intraday_retest_v1")
        self.assertTrue(metadata["parameter_set"])

    def test_failed_generated_candidate_is_excluded_until_newer_evidence_exists(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = _StubWriteLedger()
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [
                    {
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout_wide_signal",
                        "timeframe": "15Min",
                        "research_status": "insufficient_history_after_variant_research",
                        "generated_candidate_metadata": {"candidate_id": "wide-v1"},
                    },
                    {
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout_compression_release",
                        "timeframe": "1Hour",
                        "research_status": "insufficient_data",
                        "generated_candidate_metadata": {"candidate_id": "compression-v1"},
                        "generated_candidate_zero_sample_outcome": {
                            "reason": "variant_research_completed_but_zero_samples",
                        },
                    },
                ],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "expand_signal_generation_research_only",
                    "next_research_expansion_action": "widen_range_breakout_signal_search_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_required_operator_action": "expand_signal_generation_research_only",
                "next_data_runtime_action": {},
                "next_actionable_research_candidate": {},
            }
        )

        built = report.build_report()

        spec = built["generated_candidate_specs"][0]
        self.assertEqual(spec["generation_decision"], "template_parameter_mutation")
        self.assertIn(spec["timeframe"], {"15Min", "1Hour", "1Day"})
        self.assertNotEqual(spec["timeframe"], "4Hour")
        self.assertEqual(built["previous_generated_candidate_excluded"], "no")
        self.assertEqual(spec["paper_trading_allowed"], "no")
        self.assertTrue(report.research_usage_ledger.rows[0]["profile_id"].startswith("dip_rebound_"))

    def test_exhausted_universe_generates_new_liquidation_wick_family_candidate(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = _StubWriteLedger()
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [
                    {
                        "base_strategy_id": "mean_reversion.snapback",
                        "profile_id": "snapback",
                        "timeframe": "1Hour",
                        "research_status": "promising_but_failed_audit",
                    },
                    {
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout",
                        "timeframe": "15Min",
                        "research_status": "insufficient_history_after_variant_research",
                    },
                ],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "generate_new_research_candidates",
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_required_operator_action": "generate_new_research_candidates",
                "next_data_runtime_action": {},
                "next_actionable_research_candidate": {},
            }
        )

        built = report.build_report()

        self.assertTrue(built["generated_candidate_specs"])
        self.assertEqual(len(built["generated_candidate_specs"]), 5)
        self.assertEqual(built["ideas_queued_count"], 5)
        spec = built["generated_candidate_specs"][0]
        self.assertEqual(spec["base_strategy_id"], "crypto_research.dip_rebound")
        self.assertTrue(spec["profile_id"].startswith("dip_rebound_intraday_retest_"))
        self.assertEqual(spec["timeframe"], "15Min")
        self.assertEqual(spec["asset_class"], "crypto")
        self.assertEqual(spec["paper_trading_allowed"], "no")
        self.assertEqual(spec["allowlist_status"], "allowlisted_research_only")
        self.assertIn("executable template mutation", spec["why_this_is_different_from_failed_candidates"])
        self.assertIn("--run-strategy-variant-research", spec["next_recommended_command"])
        self.assertEqual(report.research_usage_ledger.rows[0]["base_strategy_id"], "crypto_research.dip_rebound")
        metadata = report.research_usage_ledger.rows[0]["params"]["__research_candidate_metadata__"]
        self.assertEqual(metadata["source_profile_id"], "dip_rebound")
        self.assertTrue(metadata["research_only"])
        self.assertEqual(metadata["template_id"], "crypto_dip_rebound_intraday_retest_v1")

    def test_no_viable_existing_pool_generates_even_when_generic_runtime_prep_is_surfaced(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = _StubWriteLedger()
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [
                    {
                        "base_strategy_id": "crypto_momentum.trend",
                        "profile_id": "trend",
                        "timeframe": "15Min",
                        "research_status": "runtime_blocked",
                    },
                    {
                        "base_strategy_id": "momentum.volatility_breakout",
                        "profile_id": "volatility_breakout",
                        "timeframe": "15Min",
                        "research_status": "deprioritise",
                    },
                ],
                "bad_strategies": [
                    {
                        "base_strategy_id": "momentum.volatility_breakout",
                        "profile_id": "volatility_breakout",
                        "timeframe": "15Min",
                    }
                ],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "blocked_on_data_or_runtime",
                "research_expansion": {
                    "next_required_operator_action": "optimise_or_precompute_crypto_replay_dataset",
                    "next_research_expansion_action": "wait_for_new_market_data",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_required_operator_action": "optimise_or_precompute_crypto_replay_dataset",
                "next_data_runtime_action": {
                    "action": "optimise_or_precompute_replay_dataset",
                    "data_or_runtime_action": "optimise_or_precompute_crypto_replay_dataset",
                },
                "next_actionable_research_candidate": {},
            }
        )

        built = report.build_report()

        self.assertTrue(built["generated_candidate_specs"])
        spec = built["generated_candidate_specs"][0]
        self.assertEqual(spec["status"], "queued_for_research")
        self.assertEqual(spec["paper_trading_allowed"], "no")
        self.assertEqual(report.research_usage_ledger.rows[0]["evaluation_status"], "queued_for_research")

    def test_template_factory_honours_max_generated_ideas_and_persists_parameters(self) -> None:
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = _StubWriteLedger()
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [],
                "bad_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "generate_new_research_candidates",
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_actionable_research_candidate": {},
                "next_data_runtime_action": {},
            }
        )

        built = report.build_report(idea_batch_size=5, max_generated_ideas=3)

        self.assertEqual(len(built["generated_candidate_specs"]), 3)
        self.assertEqual(built["max_generated_ideas"], 3)
        self.assertTrue(built["templates_available"])
        self.assertEqual(
            built["templates_used"],
            [
                "crypto_dip_rebound_intraday_retest_v1",
                "equity_volatility_breakout_research_v1",
                "crypto_liquidation_wick_reclaim_native_v1",
            ],
        )
        for spec in built["generated_candidate_specs"]:
            self.assertEqual(spec["generation_decision"], "template_parameter_mutation")
            self.assertTrue(spec["template_id"])
            self.assertTrue(spec["parameter_set"])
            self.assertTrue(spec["profile_id"].startswith(f"{spec['source_profile_id']}_"))
            self.assertNotEqual(spec["timeframe"], "4Hour")
        metadata = report.research_usage_ledger.rows[0]["params"]["__research_candidate_metadata__"]
        self.assertEqual(metadata["template_id"], "crypto_dip_rebound_intraday_retest_v1")
        self.assertTrue(metadata["parameter_set"])

    def test_existing_evaluated_generated_candidate_without_full_history_is_requeued(self) -> None:
        ledger = _StubWriteLedger()
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace()
        report.research_usage_ledger = ledger
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [],
                "bad_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "generate_new_research_candidates",
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_actionable_research_candidate": {},
                "next_data_runtime_action": {},
            }
        )
        template = report._generation_templates()[0]  # noqa: SLF001
        spec = report._template_candidate_spec(  # noqa: SLF001
            template=template,
            baseline=report.variant_service._resolve_profile(),
            timeframe=template.supported_timeframes[0],
            parameter_set=dict(template.parameter_sets[0]),
            planner={},
        )
        ledger.definitions = [
            {
                "variant_id": spec["candidate_id"],
                "base_strategy_id": spec["base_strategy_id"],
                "profile_id": spec["profile_id"],
                "timeframe": spec["timeframe"],
                "evaluation_status": "evaluated",
                "params_json": {
                    "__research_candidate_metadata__": {
                        "candidate_id": spec["candidate_id"],
                        "template_id": spec["template_id"],
                    }
                },
                "notes": {"template_id": spec["template_id"]},
            }
        ]

        built = report.build_report(idea_batch_size=1, max_generated_ideas=25)

        self.assertEqual(built["generated_candidate_specs"][0]["status"], "needs_full_history_replay")
        self.assertEqual(built["generated_candidate_specs"][0]["created_this_run"], "no")
        self.assertEqual(ledger.status_updates[0]["variant_id"], spec["candidate_id"])
        self.assertEqual(ledger.status_updates[0]["evaluation_status"], "needs_full_history_replay")
        self.assertGreater(built["remaining_generation_capacity"], 0)

    def test_preflight_rejects_generated_idea_with_existing_bad_replay_result(self) -> None:
        ledger = _StubWriteLedger()
        ledger.evaluations = [
            {
                "variant_id": "research-autopilot",
                "dataset_id": "research_autopilot_step_summary",
                "base_strategy_id": "crypto_research.dip_rebound",
                "profile_id": "dip_rebound_intraday_liquidity_retest",
                "timeframe": "15Min",
                "sample_size": 0,
                "net_return_after_costs": 0.0,
                "win_rate": 0.0,
                "notes": "Bounded research-only autopilot.",
            },
            {
                "base_strategy_id": "crypto_research.dip_rebound",
                "profile_id": "dip_rebound_intraday_liquidity_retest",
                "timeframe": "15Min",
                "sample_size": 1,
                "net_return_after_costs": -0.704026,
                "win_rate": 0.0,
                "raw_json": {
                    "diagnostics": {
                        "replay_coverage": {
                            "full_available_history_used": "yes",
                            "coverage_status": "fully_evaluated",
                            "outcomes_recorded": 1,
                        }
                    }
                },
            }
        ]
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = ledger
        report.research_usage_ledger = ledger
        report.variant_service = _StubVariantService()
        spec = {
            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_liquidity_retest.15Min.v1",
            "base_strategy_id": "crypto_research.dip_rebound",
            "profile_id": "dip_rebound_intraday_liquidity_retest",
            "source_profile_id": "dip_rebound",
            "timeframe": "15Min",
            "asset_class": "crypto",
            "params": {"min_pullback_pct": 0.35},
            "next_recommended_command": (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                "--base-strategy crypto_research.dip_rebound "
                "--profile-id dip_rebound_intraday_liquidity_retest --timeframe 15Min"
            ),
        }

        validated, rejected = report._preflight_generated_spec(spec=spec)

        self.assertEqual(validated, {})
        self.assertEqual(rejected["status"], "rejected_generated_idea")
        self.assertEqual(rejected["failure_category"], "performance_bad")
        self.assertIn("sample_size=1", rejected["failure_reason"])
        self.assertEqual(rejected["preflight_diagnostics"]["candidate_can_be_picked_up_by_planner"], "no")
        self.assertEqual(rejected["preflight_diagnostics"]["replay_command_ran"], "yes")

    def test_preflight_classifies_full_history_positive_near_miss_without_rejection(self) -> None:
        ledger = _StubWriteLedger()
        ledger.evaluations = [
            {
                "base_strategy_id": "crypto_research.dip_rebound",
                "profile_id": "dip_rebound_intraday_liquidity_retest",
                "timeframe": "15Min",
                "sample_size": 1200,
                "net_return_after_costs": 0.12,
                "win_rate": 0.51,
                "evaluated_at": datetime(2026, 6, 13, 12, 0, 0).astimezone(),
                "raw_json": {
                    "diagnostics": {
                        "replay_coverage": {
                            "full_available_history_used": "yes",
                            "coverage_status": "fully_evaluated",
                            "outcomes_recorded": 1200,
                        }
                    }
                },
            }
        ]
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = ledger
        report.research_usage_ledger = ledger
        report.variant_service = _StubVariantService()
        spec = {
            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_liquidity_retest.15Min.v1",
            "base_strategy_id": "crypto_research.dip_rebound",
            "profile_id": "dip_rebound_intraday_liquidity_retest",
            "source_profile_id": "dip_rebound",
            "timeframe": "15Min",
            "asset_class": "crypto",
            "params": {"min_pullback_pct": 0.35, "min_discovery_score": 3.0},
            "parameter_set": {"min_pullback_pct": 0.35, "min_discovery_score": 3.0},
            "safe_parameter_ranges": {"min_discovery_score": (3.0, 5.0)},
            "next_recommended_command": (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                "--base-strategy crypto_research.dip_rebound "
                "--profile-id dip_rebound_intraday_liquidity_retest --timeframe 15Min"
            ),
        }

        validated, rejected = report._preflight_generated_spec(spec=spec)

        self.assertIsNone(rejected)
        self.assertEqual(validated["classification"], "near_miss_research_candidate")
        self.assertEqual(validated["status"], "near_miss_research_candidate")
        self.assertEqual(validated["candidate_can_be_picked_up_by_planner"], "yes")
        self.assertEqual(validated["preflight_diagnostics"]["sample_size"], 1200)
        self.assertEqual(validated["preflight_diagnostics"]["net_return_after_costs"], 0.12)
        self.assertEqual(validated["preflight_diagnostics"]["win_rate"], 0.51)
        self.assertEqual(validated["paper_trading_allowed"], "no")
        self.assertEqual(validated["promotion_policy_state"], "unchanged")
        self.assertTrue(validated["follow_on_mutations"])
        self.assertEqual(validated["follow_on_mutations"][0]["goal"], "improve_win_rate_above_55_percent_research_only")
        self.assertIn("--variant-research-cycle", validated["follow_on_recommended_command"])

    def test_build_persists_near_miss_diagnostics_without_rejecting_generated_idea(self) -> None:
        ledger = _StubWriteLedger()
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = SimpleNamespace(
            list_strategy_variant_evaluations=ledger.list_strategy_variant_evaluations,
        )
        report.research_usage_ledger = ledger
        report.variant_service = _StubVariantService()
        report.portfolio_planner = _StubPortfolioPlanner(
            {
                "ranked_strategies": [],
                "bad_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "research_expansion": {
                    "next_required_operator_action": "generate_new_research_candidates",
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "next_recommended_command": ".venv-mac/bin/python main.py --research-expansion-planner",
                },
                "next_actionable_research_candidate": {},
                "next_data_runtime_action": {},
            }
        )
        template = report._generation_templates()[0]  # noqa: SLF001
        spec = report._template_candidate_spec(  # noqa: SLF001
            template=template,
            baseline=report.variant_service._resolve_profile(),
            timeframe=template.supported_timeframes[0],
            parameter_set=dict(template.parameter_sets[0]),
            planner={},
        )
        ledger.evaluations = [
            {
                "base_strategy_id": spec["base_strategy_id"],
                "profile_id": spec["profile_id"],
                "timeframe": spec["timeframe"],
                "sample_size": 1500,
                "net_return_after_costs": 0.11,
                "win_rate": 0.52,
                "evaluated_at": datetime(2026, 6, 13, 12, 0, 0).astimezone(),
                "raw_json": {
                    "diagnostics": {
                        "replay_coverage": {
                            "full_available_history_used": "yes",
                            "coverage_status": "fully_evaluated",
                            "outcomes_recorded": 1500,
                        }
                    }
                },
            }
        ]

        built = report.build_report(idea_batch_size=1, max_generated_ideas=1)

        self.assertEqual(built["rejected_generated_candidate_specs"], [])
        persisted = built["generated_candidate_specs"][0]
        self.assertEqual(persisted["status"], "near_miss_research_candidate")
        self.assertEqual(persisted["paper_trading_allowed"], "no")
        self.assertEqual(persisted["promotion_policy_state"], "unchanged")
        self.assertEqual(ledger.rows[0]["evaluation_status"], "evaluated")
        metadata = ledger.rows[0]["params"]["__research_candidate_metadata__"]
        self.assertEqual(metadata["classification"], "near_miss_research_candidate")
        self.assertEqual(metadata["near_miss_diagnostics"]["sample_size"], 1500)
        self.assertEqual(metadata["near_miss_diagnostics"]["net_return_after_costs"], 0.11)
        self.assertEqual(metadata["near_miss_diagnostics"]["win_rate"], 0.52)
        self.assertEqual(metadata["candidate_can_be_picked_up_by_planner"], "yes")
        self.assertTrue(metadata["follow_on_mutations"])
        self.assertEqual(ledger.status_updates[0]["evaluation_status"], "evaluated")

    def test_preflight_keeps_existing_bad_replay_actionable_without_full_history_coverage(self) -> None:
        ledger = _StubWriteLedger()
        ledger.evaluations = [
            {
                "base_strategy_id": "crypto_research.dip_rebound",
                "profile_id": "dip_rebound_intraday_liquidity_retest",
                "timeframe": "15Min",
                "sample_size": 1,
                "net_return_after_costs": -0.704026,
                "win_rate": 0.0,
                "raw_json": {"diagnostics": {}},
            }
        ]
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.config = SimpleNamespace()
        report.usage_ledger = ledger
        report.research_usage_ledger = ledger
        report.variant_service = _StubVariantService()
        spec = {
            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_liquidity_retest.15Min.v1",
            "base_strategy_id": "crypto_research.dip_rebound",
            "profile_id": "dip_rebound_intraday_liquidity_retest",
            "source_profile_id": "dip_rebound",
            "timeframe": "15Min",
            "asset_class": "crypto",
            "params": {"min_pullback_pct": 0.35},
            "next_recommended_command": (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                "--base-strategy crypto_research.dip_rebound "
                "--profile-id dip_rebound_intraday_liquidity_retest --timeframe 15Min"
            ),
        }

        validated, rejected = report._preflight_generated_spec(spec=spec)

        self.assertTrue(validated)
        self.assertIsNone(rejected)
        self.assertEqual(validated["can_be_picked_up_by_planner"], "yes")

    def test_persist_rejected_generated_spec_updates_existing_definition_status(self) -> None:
        ledger = _StubWriteLedger()
        report = ResearchExpansionPlannerReport.__new__(ResearchExpansionPlannerReport)
        report.research_usage_ledger = ledger
        rejected = {
            "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_liquidity_retest.15Min.v1",
            "base_strategy_id": "crypto_research.dip_rebound",
            "profile_id": "dip_rebound_intraday_liquidity_retest",
            "source_profile_id": "dip_rebound",
            "timeframe": "15Min",
            "asset_class": "crypto",
            "failure_category": "performance_bad",
            "failure_reason": "performance_bad:existing_replay_result_rejected:sample_size=1",
            "preflight_status": "failed",
        }

        persisted = report._persist_rejected_generated_spec(
            spec=rejected,
            created_at=datetime(2026, 6, 13, 12, 0, 0).astimezone(),
        )

        self.assertEqual(persisted["persistence_status"], "recorded")
        self.assertEqual(ledger.rows[0]["evaluation_status"], "rejected_generated_idea")
        self.assertEqual(ledger.status_updates[0]["variant_id"], rejected["candidate_id"])
        self.assertEqual(ledger.status_updates[0]["evaluation_status"], "rejected_generated_idea")


if __name__ == "__main__":
    unittest.main()
