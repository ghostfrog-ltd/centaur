from __future__ import annotations

from datetime import datetime
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from datetime import timedelta
import json
from zoneinfo import ZoneInfo

import app.framework.runtime.autonomous_learning as autonomous_learning_module
import app.framework.runtime.autonomous_learning_worker as autonomous_learning_worker_module
import app.framework.engine.research_cycle as research_cycle_module
from app.framework.runtime.autonomous_learning import run_autonomous_learning_cycle
from app.framework.runtime.models import TickContext
from app.framework.engine.research_cycle import (
    ResearchCycleAlreadyRunningError,
    ResearchCycleRunner,
    ResearchCycleRuntimeBlockedError,
)
from app.framework.reporting.variant_research_cycle import (
    VariantResearchCycleAlreadyRunningError,
)

control_step_main = import_module(
    "app.heartbeat.steps.01_control_heartbeat.implementation.main"
)


class AutonomousLearningTests(unittest.TestCase):
    def test_autonomous_learning_skips_cleanly_when_disabled(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        autonomous_learning_module.ResearchCycleRunner = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("research cycle should not run when disabled")
        )
        autonomous_learning_module.VariantResearchCycleRunner = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("variant research cycle should not run when disabled")
        )
        try:
            context = TickContext(
                tick_id="tick-disabled",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(
                    research_cycle_enabled=False,
                    research_cycle_enabled_raw_value="false",
                    research_cycle_enabled_env_file_value="false",
                    research_cycle_enabled_value_source=".env",
                    research_cycle_env_path="/tmp/test.env",
                ),
                usage_ledger=SimpleNamespace(),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner

        self.assertEqual(result["status"], "disabled")
        self.assertFalse(result["triggered"])
        self.assertEqual(result["broker_orders_created"], 0)
        self.assertEqual(result["auto_paper_approved"], 0)
        self.assertTrue(result["autonomous_learning_called"])
        self.assertFalse(result["research_cycle_enabled"])
        self.assertEqual(result["research_cycle_skipped_reason"], "research_disabled")
        self.assertEqual(result["research_cycle_enabled_value_source"], ".env")

    def test_autonomous_god_cycle_can_be_disabled_by_config(self) -> None:
        context = TickContext(
            tick_id="tick-god-cycle-disabled",
            started_at=datetime.now().astimezone(),
            config=SimpleNamespace(research_god_cycle_enabled=False),
            usage_ledger=SimpleNamespace(),
            state={},
        )
        result: dict[str, object] = {}

        autonomous_learning_module._attach_research_god_cycle_result(
            context=context,
            result=result,
        )

        self.assertEqual(result["research_god_cycle_status"], "skipped")
        self.assertEqual(
            result["research_god_cycle_not_run_reason"],
            "research_god_cycle_disabled_by_config",
        )
        self.assertEqual(result["research_god_cycle_enabled_for_autonomous"], "no")
        self.assertEqual(result["research_god_cycle_max_runtime_minutes"], 0)

    def test_autonomous_learning_runs_one_safe_cycle_without_manual_intervention(self) -> None:
        calls: list[str] = []
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles

        class _FakeRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                calls.append("run")
                return SimpleNamespace(
                    tick_id="researchcycle-proof",
                    state_snapshot={
                        "research_cycle": {
                            "decisions": [
                                {
                                    "strategy_id": "s1",
                                    "profile_id": "p1",
                                    "recommendation": "paper_sim_candidate",
                                    "outcomes_recorded": 5,
                                    "data_integrity_status": "pass",
                                }
                            ],
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        }
                    },
                )

        class _FakeVariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                calls.append("variant")
                return {
                    "variants_evaluated_this_run": 2,
                    "pending_variants_marked_evaluated_this_run": ["pending-a"],
                    "promotion_happened": "no",
                    "paper_execution_has_enabled_exact_variant": "yes",
                }

        autonomous_learning_module.ResearchCycleRunner = _FakeRunner
        autonomous_learning_module.VariantResearchCycleRunner = _FakeVariantRunner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: [
            {
                "strategy_id": "s1",
                "profile_id": "p1",
                "asset_classes": ["crypto"],
                "research_only_profile": True,
                "paper_allowed": False,
                "live_allowed": False,
            }
        ]
        try:
            with TemporaryDirectory() as temp_dir:
                status_path = Path(temp_dir) / "latest_status.json"
                started_at = datetime.now().astimezone()
                context = TickContext(
                    tick_id="tick-enabled",
                    started_at=started_at,
                    config=SimpleNamespace(
                        research_cycle_enabled=True,
                        research_god_cycle_max_runtime_minutes=2,
                    ),
                    usage_ledger=SimpleNamespace(
                        get_strategy_promotion=lambda **_kwargs: {
                            "strategy_id": "s1",
                            "profile_id": "p1",
                            "stage": "paper_candidate",
                            "paper_approved": 0,
                            "live_approved": 0,
                        },
                        get_attention_alert=lambda **_kwargs: {
                            "attention_status": "open",
                        },
                    ),
                    state={},
                    metadata={
                        "process_mode": "autonomous_learning_worker",
                        "command_source": "app.framework.runtime.autonomous_learning_worker",
                        "autonomous_worker_status_path": str(status_path),
                        "autonomous_worker_log_path": str(Path(temp_dir) / "worker.log"),
                        "autonomous_worker_started_at": started_at.isoformat(),
                        "autonomous_worker_command": "python -m app.framework.runtime.autonomous_learning_worker",
                    },
                )
                result = run_autonomous_learning_cycle(context)
                worker_status = json.loads(status_path.read_text(encoding="utf-8"))
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(calls, ["run", "variant"])
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["triggered"])
        self.assertTrue(result["manual_approval_required"])
        self.assertEqual(result["broker_orders_created"], 0)
        self.assertEqual(result["live_orders_created"], 0)
        self.assertEqual(result["auto_paper_approved"], 0)
        self.assertEqual(result["auto_live_approved"], 0)
        self.assertEqual(result["research_cycle_source"], "real_heartbeat")
        self.assertTrue(result["research_cycle_started"])
        self.assertTrue(result["research_cycle_completed"])
        self.assertEqual(result["usable_decisions_count"], 1)
        self.assertEqual(result["scheduled_research_action_type"], "research_cycle_variant_research")
        self.assertEqual(result["scheduled_variant_evaluations_count"], 2)
        self.assertEqual(result["scheduled_pending_variants_consumed_count"], 1)
        self.assertEqual(result["paper_candidates_created"], 1)
        heartbeat = context.state["heartbeat"]["autonomous_learning"]
        self.assertTrue(heartbeat["autonomous_learning_called"])
        self.assertEqual(heartbeat["research_cycle_id"], "researchcycle-proof")
        self.assertTrue(heartbeat["variant_research_cycle_completed"])
        self.assertEqual(worker_status["current_step"], "run_autonomous_learning_cycle")
        self.assertEqual(worker_status["current_phase"], "finalising")
        self.assertEqual(
            worker_status["current_action"],
            "finalising:storing_final_autonomous_learning_result",
        )
        self.assertEqual(worker_status["rows_processed"], 1)
        self.assertEqual(worker_status["variants_processed"], 2)
        self.assertEqual(worker_status["profiles_processed"], 1)
        self.assertEqual(worker_status["whole_worker_runtime_cap"], "none")
        self.assertEqual(worker_status["basic_research_cycle_budget"], "none")
        self.assertEqual(worker_status["god_cycle_budget"], "2m")
        self.assertIn("last_progress_at", worker_status)
        self.assertIn("current_phase_elapsed_seconds", worker_status)

    def test_autonomous_learning_skips_when_real_cycle_is_not_due(self) -> None:
        context = TickContext(
            tick_id="tick-not-due",
            started_at=datetime.now().astimezone(),
            config=SimpleNamespace(
                research_cycle_enabled=True,
                research_cycle_enabled_raw_value="true",
                research_cycle_enabled_env_file_value="true",
                research_cycle_enabled_value_source=".env",
                research_cycle_env_path="/tmp/test.env",
                research_cycle_min_interval_minutes=60,
            ),
            usage_ledger=SimpleNamespace(
                latest_real_heartbeat_research_cycle_summary=lambda: {
                    "latest_real_research_cycle_started_at": datetime.now().astimezone().isoformat(),
                }
            ),
            state={"heartbeat": {"tick_id": "tick-not-due"}},
        )

        result = run_autonomous_learning_cycle(context)

        self.assertEqual(result["status"], "skipped")
        self.assertFalse(result["triggered"])
        self.assertTrue(result["autonomous_learning_called"])
        self.assertTrue(result["research_cycle_enabled"])
        self.assertFalse(result["research_cycle_due"])
        self.assertEqual(result["research_cycle_skipped_reason"], "not_due_yet")

    def test_autonomous_learning_force_only_bypasses_interval_gate(self) -> None:
        calls: list[str] = []
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles

        class _ForcedRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                calls.append("run")
                return SimpleNamespace(
                    tick_id="researchcycle-forced",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _ForcedVariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                calls.append("variant")
                return {
                    "promotion_happened": "no",
                    "paper_execution_has_enabled_exact_variant": "no",
                }

        autonomous_learning_module.ResearchCycleRunner = _ForcedRunner
        autonomous_learning_module.VariantResearchCycleRunner = _ForcedVariantRunner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: []
        try:
            context = TickContext(
                tick_id="tick-forced",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(
                    research_cycle_enabled=True,
                    research_cycle_min_interval_minutes=60,
                ),
                usage_ledger=SimpleNamespace(
                    latest_real_heartbeat_research_cycle_summary=lambda: {
                        "latest_real_research_cycle_started_at": datetime.now().astimezone().isoformat(),
                    }
                ),
                state={"diagnostics": {"force_research_cycle": True}},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(calls, ["run", "variant"])
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["research_cycle_due"])
        self.assertTrue(result["forced_research_cycle"])

    def test_autonomous_learning_continues_after_no_promotion_cycle(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles

        class _Runner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-no-promotion",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _VariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return {
                    "promotion_happened": "no",
                    "if_no_promotion_why_not": "best_disabled_variant_failed_thresholds",
                    "next_automatic_research_action": "evaluate_new_failure_diagnosis_variants",
                    "next_variants_selected_or_created": [{"variant_id": "v-next", "selection_reason": "diagnosis_driven_follow_on_variant"}],
                    "paper_execution_has_enabled_exact_variant_available": "no",
                }

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.VariantResearchCycleRunner = _VariantRunner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: []
        try:
            context = TickContext(
                tick_id="tick-no-promotion",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["variant_research_cycle_completed"])
        self.assertEqual(
            result["variant_research_cycle"]["next_automatic_research_action"],
            "evaluate_new_failure_diagnosis_variants",
        )
        self.assertEqual(
            result["variant_research_cycle"]["if_no_promotion_why_not"],
            "best_disabled_variant_failed_thresholds",
        )
        self.assertEqual(result["research_cycle_skipped_reason"], "no_usable_decisions")
        self.assertEqual(result["broker_orders_created"], 0)
        self.assertEqual(result["live_orders_created"], 0)
        self.assertEqual(result["auto_paper_approved"], 0)
        self.assertEqual(result["auto_live_approved"], 0)

    def test_autonomous_learning_automatically_replans_and_runs_next_identity(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles
        original_planner = autonomous_learning_module.StrategyPortfolioResearchPlannerReport

        variant_calls: list[dict[str, object]] = []
        parked_calls: list[list[str]] = []
        recorded_payloads: list[dict[str, object]] = []

        class _Runner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-auto-loop",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _VariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self, **kwargs):
                variant_calls.append(dict(kwargs))
                if len(variant_calls) == 1:
                    return {
                        "promotion_happened": "no",
                        "next_automatic_research_action": "move_to_another_strategy_profile_timeframe",
                        "paper_execution_has_enabled_exact_variant_available": "no",
                        "strategy_summaries": [
                            {
                                "base_strategy_id": "mean_reversion.snapback",
                                "profile_id": "snapback",
                                "timeframe": "15Min",
                                "next_automatic_research_action": "move_to_another_strategy_profile_timeframe",
                                "failed_promotion_gate_reasons": ["net_return_below_threshold"],
                                "best_failed_variant": "mean_reversion.snapback/snapback/15Min/v-bad",
                                "best_failed_variant_score": 0.42,
                                "best_failed_variant_net_return": -0.31,
                                "best_failed_variant_win_rate": 0.47,
                                "best_failed_variant_sample_size": 18,
                                "best_challenger_net_return": -0.31,
                            }
                        ],
                    }
                return {
                    "promotion_happened": "no",
                    "next_automatic_research_action": "evaluate_new_failure_diagnosis_variants",
                    "paper_execution_has_enabled_exact_variant_available": "yes",
                }

        class _Planner:
            def __init__(self, *, config=None, usage_ledger=None, operator_mode=True) -> None:
                _ = (config, usage_ledger, operator_mode)

            def build_report(self, *, parked_candidate_keys_this_run=None):
                parked = list(parked_candidate_keys_this_run or [])
                parked_calls.append(parked)
                if parked:
                    return {
                        "next_actionable_research_candidate": {
                            "base_strategy_id": "crypto_momentum.trend",
                            "profile_id": "trend",
                            "timeframe": "1Hour",
                        },
                        "reason": "Next safe alternative is a different strategy family/timeframe.",
                        "ranked_strategies": [],
                    }
                return {
                    "ranked_strategies": [
                        {
                            "base_strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback",
                            "timeframe": "15Min",
                        }
                    ]
                }

            def _proposed_next_command(self, item, ranked):
                _ = ranked
                return (
                    ".venv-mac/bin/python main.py --variant-research-cycle "
                    f"--base-strategy {item.get('base_strategy_id', '')} "
                    f"--profile-id {item.get('profile_id', '')} "
                    f"--timeframe {item.get('timeframe', '')}"
                )

            def _next_portfolio_action(self, item, ranked):
                _ = (item, ranked)
                return "run_bounded_variant_research_cycle"

            def _command_flag_value(self, command_text, flag):
                _ = flag
                return "v-bad" if "--variant-research-cycle" in command_text else ""

            def _command_type(self, command_text):
                return "variant-research-cycle" if "--variant-research-cycle" in command_text else ""

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.VariantResearchCycleRunner = _VariantRunner
        autonomous_learning_module.StrategyPortfolioResearchPlannerReport = _Planner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: []
        try:
            context = TickContext(
                tick_id="tick-auto-loop",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(
                    record_strategy_variant_evaluation=lambda **kwargs: recorded_payloads.append(kwargs),
                ),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module.StrategyPortfolioResearchPlannerReport = original_planner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(len(variant_calls), 2)
        self.assertEqual(
            variant_calls[1],
            {
                "base_strategy_id": "crypto_momentum.trend",
                "profile_id": "trend",
                "timeframe": "1Hour",
            },
        )
        self.assertEqual(
            parked_calls[-1],
            ["mean_reversion.snapback/snapback/15Min"],
        )
        self.assertEqual(len(recorded_payloads), 1)
        self.assertEqual(
            recorded_payloads[0]["raw"]["classification_reason"],
            "variant_research_identity_exhausted_after_failed_promotion_gate",
        )
        follow_up = result["variant_research_cycle"]["autonomous_research_follow_up"]
        self.assertEqual(
            follow_up["previous_identity_exhausted"],
            "mean_reversion.snapback/snapback/15Min",
        )
        self.assertEqual(
            follow_up["next_identity_selected"],
            "crypto_momentum.trend/trend/1Hour",
        )
        self.assertEqual(follow_up["next_identity_ran"], "yes")
        self.assertEqual(
            result["variant_research_next_identity_selected"],
            "crypto_momentum.trend/trend/1Hour",
        )

    def test_autonomous_learning_reports_when_no_safe_follow_up_candidate_exists(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles
        original_planner = autonomous_learning_module.StrategyPortfolioResearchPlannerReport

        class _Runner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-no-next",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _VariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self, **kwargs):
                _ = kwargs
                return {
                    "promotion_happened": "no",
                    "next_automatic_research_action": "move_to_another_strategy_profile_timeframe",
                    "paper_execution_has_enabled_exact_variant_available": "no",
                    "strategy_summaries": [
                        {
                            "base_strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback",
                            "timeframe": "15Min",
                            "next_automatic_research_action": "move_to_another_strategy_profile_timeframe",
                            "failed_promotion_gate_reasons": ["sample_size_too_small"],
                            "best_failed_variant": "mean_reversion.snapback/snapback/15Min/v-thin",
                            "best_failed_variant_score": 0.1,
                            "best_failed_variant_net_return": -0.02,
                            "best_failed_variant_win_rate": 0.5,
                            "best_failed_variant_sample_size": 4,
                            "best_challenger_net_return": -0.02,
                        }
                    ],
                }

        class _Planner:
            def __init__(self, *, config=None, usage_ledger=None, operator_mode=True) -> None:
                _ = (config, usage_ledger, operator_mode)

            def build_report(self, *, parked_candidate_keys_this_run=None):
                _ = parked_candidate_keys_this_run
                return {
                    "ranked_strategies": [],
                    "next_actionable_research_candidate": {},
                    "no_actionable_reason": "All current and generated candidates are exhausted, blocked, or zero-sample.",
                    "minimum_new_data_required": "fresh 1Hour bars",
                    "next_safe_operator_action": "collect_more_data",
                    "reason": "Nothing safe remains to run automatically.",
                }

            def _proposed_next_command(self, item, ranked):
                _ = (item, ranked)
                return ""

            def _next_portfolio_action(self, item, ranked):
                _ = (item, ranked)
                return ""

            def _command_flag_value(self, command_text, flag):
                _ = (command_text, flag)
                return ""

            def _command_type(self, command_text):
                _ = command_text
                return ""

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.VariantResearchCycleRunner = _VariantRunner
        autonomous_learning_module.StrategyPortfolioResearchPlannerReport = _Planner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: []
        try:
            context = TickContext(
                tick_id="tick-no-next",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(
                    record_strategy_variant_evaluation=lambda **_kwargs: {},
                ),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module.StrategyPortfolioResearchPlannerReport = original_planner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        follow_up = result["variant_research_cycle"]["autonomous_research_follow_up"]
        self.assertEqual(follow_up["status"], "no_actionable_research_candidate")
        self.assertEqual(
            follow_up["why_not"],
            "All current and generated candidates are exhausted, blocked, or zero-sample.",
        )
        self.assertEqual(follow_up["more_data_needed"], "yes")
        self.assertEqual(follow_up["operator_action_needed"], "yes")
        self.assertEqual(result["variant_research_next_identity_ran"], "no")

    def test_autonomous_learning_persists_handoff_before_optional_post_handoff_work(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles

        class _Runner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-handoff-first",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _VariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self, **kwargs):
                _ = kwargs
                return {
                    "promotion_happened": "no",
                    "next_automatic_research_action": "evaluate_new_failure_diagnosis_variants",
                    "paper_execution_has_enabled_exact_variant_available": "no",
                }

        def _raise_after_handoff(**_kwargs):
            raise RuntimeError("optional post handoff inspection failed")

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.VariantResearchCycleRunner = _VariantRunner
        autonomous_learning_module._discover_strategy_profiles = _raise_after_handoff
        try:
            context = TickContext(
                tick_id="tick-handoff-first",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["variant_research_cycle_completed"])
        self.assertEqual(result["optional_post_handoff_status"], "failed")
        self.assertIn("optional post handoff inspection failed", result["optional_post_handoff_reason"])
        heartbeat = context.state["heartbeat"]["autonomous_learning"]
        self.assertEqual(heartbeat["variant_research_cycle_completed"], True)

    def test_forced_one_shot_skips_cleanly_when_research_cycle_already_running(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner

        class _BusyRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                raise ResearchCycleAlreadyRunningError(
                    "Another research cycle is already running; skipping overlapping forced one-shot.",
                    owner_metadata={
                        "owner_pid": "52915",
                        "owner_command": "main.py --heartbeat-service --interval-seconds 10",
                        "owner_research_cycle_id": "researchcycle-live",
                        "owner_started_at": "2026-06-11T22:27:15+01:00",
                        "owner_elapsed_seconds": 42.5,
                        "owner_runtime_phase": "historical_replay_diagnostics",
                        "owner_db_operation": "list_historical_bars",
                        "owner_last_progress_at": "2026-06-11T22:27:55+01:00",
                        "owner_making_progress": "yes",
                    },
                )

        autonomous_learning_module.ResearchCycleRunner = _BusyRunner
        try:
            context = TickContext(
                tick_id="tick-overlap",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(
                    research_cycle_enabled=True,
                    research_cycle_min_interval_minutes=60,
                ),
                usage_ledger=SimpleNamespace(
                    latest_real_heartbeat_research_cycle_summary=lambda: {}
                ),
                state={"diagnostics": {"force_research_cycle": True}},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner

        self.assertEqual(result["status"], "skipped")
        self.assertFalse(result["triggered"])
        self.assertEqual(result["research_cycle_skipped_reason"], "research_cycle_already_running")
        self.assertEqual(result["broker_orders_created"], 0)
        self.assertEqual(result["live_orders_created"], 0)
        self.assertEqual(result["auto_paper_approved"], 0)
        self.assertEqual(result["auto_live_approved"], 0)
        self.assertEqual(result["lock_owner_pid"], "52915")
        self.assertEqual(
            result["lock_owner_command"],
            "main.py --heartbeat-service --interval-seconds 10",
        )
        self.assertEqual(result["lock_owner_research_cycle_id"], "researchcycle-live")
        self.assertEqual(result["lock_owner_runtime_phase"], "historical_replay_diagnostics")
        self.assertEqual(result["lock_owner_db_operation"], "list_historical_bars")
        self.assertEqual(result["lock_owner_making_progress"], "yes")

    def test_autonomous_learning_skips_cleanly_when_variant_cycle_already_running(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner

        class _Runner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-ok",
                    persisted_tick_run=True,
                    persistence_error="",
                    state_snapshot={
                        "run": {"source": "real_heartbeat"},
                        "research_cycle": {
                            "decisions": [],
                            "research_decisions_written": 0,
                            "timeframes_used": ["15Min"],
                            "timeframes_skipped": [],
                            "live_execution_remains_disabled": True,
                        },
                    },
                )

        class _BusyVariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                raise VariantResearchCycleAlreadyRunningError(
                    "Another variant research cycle is already running; skipping overlap."
                )

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.VariantResearchCycleRunner = _BusyVariantRunner
        try:
            context = TickContext(
                tick_id="tick-variant-overlap",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(latest_real_heartbeat_research_cycle_summary=lambda: {}),
                state={"diagnostics": {"force_research_cycle": True}},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner

        self.assertEqual(result["status"], "skipped")
        self.assertFalse(result["triggered"])
        self.assertEqual(result["research_cycle_skipped_reason"], "variant_research_cycle_already_running")
        self.assertEqual(
            result["scheduled_research_action_type"],
            "research_cycle_then_variant_research_overlap_skip",
        )
        self.assertEqual(result["scheduled_research_basic_cycle"], "completed")
        self.assertEqual(result["scheduled_research_variant_cycle"], "skipped_overlap")
        self.assertEqual(result["scheduled_worker_skip_reason"], "variant_research_cycle_already_running")
        self.assertGreaterEqual(result["research_god_cycle_max_runtime_minutes"], 1)

    def test_autonomous_learning_persists_clean_blocked_result_before_variant_handoff(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        recorded_payloads: list[dict[str, object]] = []

        class _BlockedRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                raise ResearchCycleRuntimeBlockedError(
                    "autonomous_forced_one_shot_runtime_phase_iteration_limit_exceeded",
                    research_cycle_id="researchcycle-blocked",
                    runtime_phase="historical_replay_diagnostics",
                    db_operation="list_historical_bars",
                    elapsed_seconds=121.5,
                    retry_count=3,
                    details="deadlock detected while reading historical bars",
                )

        autonomous_learning_module.ResearchCycleRunner = _BlockedRunner
        try:
            context = TickContext(
                tick_id="tick-blocked",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(
                    record_strategy_variant_evaluation=lambda **kwargs: recorded_payloads.append(kwargs),
                    latest_runtime_db_diagnostic=lambda: {
                        "runtime_phase": "historical_replay_diagnostics",
                        "db_operation": "list_historical_bars",
                        "retry_count": "3",
                        "error": "deadlock detected",
                    },
                ),
                state={"diagnostics": {"force_research_cycle": True}},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["classification_reason"],
            "autonomous_runtime_blocked_before_variant_handoff",
        )
        self.assertEqual(result["research_cycle_id"], "researchcycle-blocked")
        self.assertEqual(result["runtime_phase"], "historical_replay_diagnostics")
        self.assertEqual(result["db_operation"], "list_historical_bars")
        self.assertEqual(result["retry_count"], 3)
        self.assertEqual(len(recorded_payloads), 1)
        self.assertEqual(
            recorded_payloads[0]["raw"]["classification_reason"],
            "autonomous_runtime_blocked_before_variant_handoff",
        )

    def test_autonomous_learning_worker_payload_separates_process_and_blocked_job(self) -> None:
        now = datetime.now().astimezone()

        payload = autonomous_learning_worker_module._completed_status_payload(
            result={
                "status": "blocked",
                "triggered": True,
                "research_cycle_id": "researchcycle-blocked",
                "classification_reason": "autonomous_runtime_blocked_before_variant_handoff",
                "top_blocker": "blocked_before_god_cycle",
                "blockers": ["blocked_before_god_cycle"],
            },
            pid=12345,
            started_at=now,
            completed_at=now,
            parent_tick_id="tick-parent",
            worker_tick_id="autonomous-worker-test",
            cycle_origin="launchd_scheduled",
            log_path=Path("/tmp/autonomous-worker.log"),
        )

        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["worker_process_status"], "completed")
        self.assertEqual(payload["worker_job_status"], "blocked")
        self.assertEqual(payload["research_cycle_status"], "blocked")
        self.assertEqual(payload["research_god_cycle_status"], "not_run")
        self.assertEqual(
            payload["research_god_cycle_not_run_reason"],
            "blocked_before_god_cycle",
        )
        self.assertEqual(payload["latest_report_path"], "-")
        self.assertEqual(payload["latest_report_path_reason"], "blocked_before_god_cycle")
        self.assertEqual(payload["top_blocker"], "blocked_before_god_cycle")
        self.assertEqual(payload["blockers"], ["blocked_before_god_cycle"])
        self.assertEqual(payload["current_step"], "completed")
        self.assertEqual(payload["current_action"], "worker_completed")
        self.assertEqual(payload["current_command"], "run_autonomous_learning_cycle(context)")
        self.assertGreaterEqual(payload["elapsed_seconds"], 0.0)
        self.assertIn("last_log_timestamp", payload)

    def test_heartbeat_handoffs_full_autonomous_learning_worker_before_replay(self) -> None:
        original_runner = autonomous_learning_module.ResearchCycleRunner
        original_popen = autonomous_learning_module.subprocess.Popen
        original_paths_default = autonomous_learning_module.AutonomousLearningWorkerPaths.__dict__["default"]
        popen_calls: list[dict[str, object]] = []

        class _Runner:
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self):
                raise AssertionError("heartbeat must not run historical replay inline")

        class _FakePopen:
            def __init__(self, command, cwd=None, stdout=None, stderr=None, start_new_session=False):
                popen_calls.append(
                    {
                        "command": list(command),
                        "cwd": cwd,
                        "stdout": stdout,
                        "stderr": stderr,
                        "start_new_session": start_new_session,
                    }
                )
                self.pid = 43210

        autonomous_learning_module.ResearchCycleRunner = _Runner
        autonomous_learning_module.subprocess.Popen = _FakePopen
        try:
            with TemporaryDirectory() as temp_dir:
                paths = autonomous_learning_module.AutonomousLearningWorkerPaths(
                    root=Path(temp_dir) / "autonomous-worker"
                )
                autonomous_learning_module.AutonomousLearningWorkerPaths.default = classmethod(
                    lambda cls: paths
                )
                context = TickContext(
                    tick_id="tick-async-autonomous",
                    started_at=datetime.now().astimezone(),
                    config=SimpleNamespace(
                        research_cycle_enabled=True,
                        research_cycle_min_interval_minutes=0,
                    ),
                    usage_ledger=SimpleNamespace(
                        latest_real_heartbeat_research_cycle_summary=lambda: {},
                    ),
                    state={},
                    metadata={
                        "process_mode": "control_heartbeat_once",
                        "command_source": "main.py --heartbeat-autonomous-learning-once",
                    },
                )
                result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_runner
            autonomous_learning_module.subprocess.Popen = original_popen
            autonomous_learning_module.AutonomousLearningWorkerPaths.default = original_paths_default

        self.assertEqual(result["status"], "handoff")
        self.assertEqual(result["reason"], "autonomous_learning_worker_started")
        self.assertEqual(result["research_cycle_skipped_reason"], "spawned_as_async_worker")
        self.assertFalse(result["research_cycle_started"])
        self.assertEqual(result["autonomous_learning_async"], "yes")
        self.assertEqual(result["autonomous_learning_worker_status"], "started")
        self.assertTrue(result["autonomous_learning_worker_started"])
        self.assertEqual(result["autonomous_learning_worker_pid"], "43210")
        self.assertEqual(len(popen_calls), 1)
        command = popen_calls[0]["command"]
        self.assertIn("app.framework.runtime.autonomous_learning_worker", command)
        self.assertIn("--parent-tick-id", command)
        self.assertIn("tick-async-autonomous", command)
        heartbeat = context.state["heartbeat"]["autonomous_learning"]
        self.assertEqual(heartbeat["autonomous_learning_async"], "yes")
        self.assertEqual(heartbeat["autonomous_learning_worker_status"], "started")

    def test_autonomous_learning_worker_skip_if_already_running(self) -> None:
        with TemporaryDirectory() as temp_dir:
            paths = autonomous_learning_module.AutonomousLearningWorkerPaths(
                root=Path(temp_dir) / "autonomous-worker"
            )
            paths.root.mkdir(parents=True, exist_ok=True)
            paths.worker_lock_path.write_text(
                '{"pid": "%s", "status": "started_by_heartbeat"}'
                % autonomous_learning_module.os.getpid(),
                encoding="utf-8",
            )

            result = autonomous_learning_module.start_autonomous_learning_worker_if_idle(
                parent_tick_id="tick-busy",
                cycle_origin="launchd_scheduled",
                force_research_cycle=False,
                paths=paths,
            )

        self.assertEqual(result["worker_status"], "already_running")
        self.assertFalse(result["worker_started"])
        self.assertEqual(result["worker_pid"], str(autonomous_learning_module.os.getpid()))

    def test_autonomous_learning_worker_recovers_stale_pid_lock(self) -> None:
        original_popen = autonomous_learning_module.subprocess.Popen
        popen_calls: list[list[str]] = []

        class _FakePopen:
            def __init__(self, command, cwd=None, stdout=None, stderr=None, start_new_session=False):
                _ = (cwd, stdout, stderr, start_new_session)
                popen_calls.append(list(command))
                self.pid = 54321

        autonomous_learning_module.subprocess.Popen = _FakePopen
        try:
            with TemporaryDirectory() as temp_dir:
                paths = autonomous_learning_module.AutonomousLearningWorkerPaths(
                    root=Path(temp_dir) / "autonomous-worker"
                )
                paths.root.mkdir(parents=True, exist_ok=True)
                paths.worker_lock_path.write_text(
                    '{"pid": "999999999", "status": "started_by_heartbeat"}',
                    encoding="utf-8",
                )

                result = autonomous_learning_module.start_autonomous_learning_worker_if_idle(
                    parent_tick_id="tick-stale",
                    cycle_origin="launchd_scheduled",
                    force_research_cycle=False,
                    paths=paths,
                )
        finally:
            autonomous_learning_module.subprocess.Popen = original_popen

        self.assertEqual(result["worker_status"], "started")
        self.assertTrue(result["worker_started"])
        self.assertEqual(result["worker_pid"], "54321")
        self.assertEqual(result["stale_recovered"], "yes")
        self.assertEqual(result["stale_pid"], "999999999")
        self.assertEqual(len(popen_calls), 1)

    def test_control_heartbeat_triggers_autonomous_learning_hook(self) -> None:
        calls: list[str] = []
        original = control_step_main.run_autonomous_learning_cycle
        control_step_main.run_autonomous_learning_cycle = lambda context: calls.append(context.tick_id) or {
            "status": "ok"
        }
        try:
            context = TickContext(
                tick_id="tick-heartbeat",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(research_cycle_enabled=True),
                usage_ledger=SimpleNamespace(),
                state={},
            )
            result = control_step_main.run_implementation(context)
        finally:
            control_step_main.run_autonomous_learning_cycle = original

        self.assertEqual(result["status"], "alive")
        self.assertEqual(calls, ["tick-heartbeat"])

    def test_natural_scheduled_cycle_uses_same_historical_window_selection_as_forced_path(self) -> None:
        tz = ZoneInfo("UTC")
        lock_root = TemporaryDirectory()
        research_cycle_lock_dir = str(Path(lock_root.name) / "research-cycle.lock")
        latest_bar = datetime(2026, 6, 5, 9, 45, tzinfo=tz)
        earliest_bar = latest_bar - timedelta(days=20)
        rows = []
        current = earliest_bar
        while current <= latest_bar:
            rows.append(
                {
                    "source": "alpaca_crypto_data",
                    "asset_class": "crypto",
                    "symbol": "AVAX/USD",
                    "timeframe": "15Min",
                    "bar_timestamp": current,
                }
            )
            current += timedelta(minutes=15)
        current = earliest_bar
        while current <= (latest_bar - timedelta(minutes=45)):
            rows.append(
                {
                    "source": "alpaca_crypto_data",
                    "asset_class": "crypto",
                    "symbol": "AVAX/USD",
                    "timeframe": "1Hour",
                    "bar_timestamp": current,
                }
            )
            current += timedelta(hours=1)

        class _CoverageLedger:
            backend = "sqlite"
            backend_detail = "test"

            def __init__(self) -> None:
                self.tick_runs: list[object] = []
                self.decisions: list[dict[str, object]] = []
                self.promotion_updates: list[dict[str, object]] = []
                self.attention_alerts: dict[str, dict[str, object]] = {}

            def list_historical_bars(
                self,
                *,
                timeframe: str,
                sources: list[str],
                start_at: datetime | None = None,
                end_at: datetime | None = None,
                symbols: list[str] | None = None,
            ) -> list[dict[str, object]]:
                _ = (sources, symbols)
                selected = [dict(row) for row in rows if str(row.get("timeframe")) == timeframe]
                if start_at is not None:
                    selected = [row for row in selected if row["bar_timestamp"] >= start_at]
                if end_at is not None:
                    selected = [row for row in selected if row["bar_timestamp"] <= end_at]
                return selected

            def summarize_historical_bars(self, *, as_of: datetime | None = None) -> dict[str, object]:
                _ = as_of
                return {
                    "backend": self.backend,
                    "backend_detail": self.backend_detail,
                    "historical": {
                        "rows_by_source": [{"source": "alpaca_crypto_data", "rows": len(rows)}],
                        "rows_by_timeframe": [
                            {"timeframe": "15Min", "rows": sum(1 for row in rows if row["timeframe"] == "15Min")},
                            {"timeframe": "1Hour", "rows": sum(1 for row in rows if row["timeframe"] == "1Hour")},
                        ],
                        "symbol_rows": [{"symbol": "AVAX/USD"}],
                        "min_bar_timestamp": earliest_bar,
                        "max_bar_timestamp": latest_bar,
                        "distinct_symbols": 1,
                    },
                    "latest": {},
                    "replay_readiness": {},
                }

            def record_tick_run(self, report: object) -> bool:
                self.tick_runs.append(report)
                return True

            def record_research_cycle_decisions(self, *, decisions: list[dict[str, object]]) -> int:
                self.decisions.extend(decisions)
                return len(decisions)

            def record_strategy_promotion_evaluation(self, **kwargs) -> None:
                self.promotion_updates.append(kwargs)

            def list_shadow_trade_proposals_by_note_prefix(self, *, note_prefix: str) -> list[dict[str, object]]:
                if "15Min-run-1" not in note_prefix:
                    return []
                return [
                    {
                        "proposal_id": "p1",
                        "strategy_id": "crypto_pullback.downside_continuation_watch",
                        "profile_id": "downside_continuation_watch",
                        "symbol": "AVAX/USD",
                    }
                ]

            def list_shadow_trade_outcomes_by_note_prefix(self, *, note_prefix: str) -> list[dict[str, object]]:
                if "15Min-run-1" not in note_prefix:
                    return []
                return [
                    {
                        "proposal_id": "p1",
                        "strategy_id": "crypto_pullback.downside_continuation_watch",
                        "profile_id": "downside_continuation_watch",
                        "symbol": "AVAX/USD",
                        "realized_return_pct": 0.44,
                        "max_adverse_excursion_pct": -0.18,
                    }
                ]

            def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
                _ = (strategy_id, profile_id)
                return None

            def latest_real_heartbeat_research_cycle_summary(self) -> dict[str, object]:
                return {
                    "latest_real_research_cycle_started_at": (
                        latest_bar - timedelta(days=10)
                    ).isoformat()
                }

            def get_attention_alert(self, *, event_id: str):
                return self.attention_alerts.get(event_id)

            def upsert_attention_alert(self, *, alert: dict[str, object]) -> None:
                self.attention_alerts[str(alert.get("event_id", ""))] = dict(alert)

            def resolve_attention_alert(self, **_kwargs) -> None:
                return None

            def list_due_attention_alerts(self, *, due_at: datetime):
                _ = due_at
                return []

            def mark_attention_alert_sent(self, **_kwargs) -> None:
                return None

        class _FakeProfile:
            strategy_id = "crypto_pullback.downside_continuation_watch"
            profile_id = "downside_continuation_watch"
            asset_classes = ("crypto",)
            parameters = {"research_only": True}

        class _FakeStrategy:
            def build_profiles(self, _config) -> list[_FakeProfile]:
                return [_FakeProfile()]

        def _config():
            return SimpleNamespace(
                research_cycle_enabled=True,
                research_cycle_enabled_raw_value="true",
                research_cycle_enabled_env_file_value="true",
                research_cycle_enabled_value_source=".env",
                research_cycle_env_path="/tmp/test.env",
                research_cycle_min_interval_minutes=60,
                research_cycle_singleton_dir=research_cycle_lock_dir,
                research_replay_days=5,
                research_replay_timeframe="15Min",
                research_max_replay_timestamps=500,
                research_min_windows=4,
                research_min_proposals=1,
                research_min_net_return_pct=0.10,
                research_min_net_win_rate=0.55,
                research_allowed_strategies=("crypto_pullback.downside_continuation_watch",),
                discovery_equity_symbols=(),
                discovery_crypto_symbols=("AVAX/USD",),
                include_backtest_evidence_in_paper_fitness=False,
                include_backtest_evidence_in_live_fitness=False,
                simulated_crypto_fee_bps=10.0,
                simulated_crypto_slippage_bps=8.0,
                simulated_crypto_spread_bps=12.0,
                shadow_checkpoint_windows=("15m", "1h", "1d", "7d"),
                historical_replay_default_days=5,
                historical_replay_default_timeframe="15Min",
                shadow_enabled=True,
            )

        class _NaturalRunner(ResearchCycleRunner):
            def __init__(self, **kwargs) -> None:
                super().__init__(
                    **kwargs,
                )
                self.replay_runner = SimpleNamespace(
                    run=lambda **kwargs: self._replay_run(**kwargs)
                )
                self.summary_report = SimpleNamespace(
                    build_report=lambda replay_run_id: {
                        "status": "ok",
                        "replay_run_id": replay_run_id,
                        "candidates_evaluated": 12,
                    }
                )
                self.comparison_report = SimpleNamespace(
                    build_report=lambda replay_limit: {"status": "ok", "replay_limit": replay_limit}
                )

            def run(self):
                return super().run()

            def _replay_run(self, **kwargs):
                timeframe = str(kwargs.get("timeframe", ""))
                run_id = f"{timeframe}-run-1"
                return SimpleNamespace(tick_id=run_id)

        original_auto_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_auto_registry = autonomous_learning_module.build_strategy_registry
        original_research_registry = research_cycle_module.build_strategy_registry

        class _NaturalVariantRunner:
            def __init__(self, *, config=None, usage_ledger=None) -> None:
                _ = (config, usage_ledger)

            def run(self):
                return {
                    "promotion_happened": "no",
                    "paper_execution_has_enabled_exact_variant": "no",
                }

        autonomous_learning_module.ResearchCycleRunner = _NaturalRunner
        autonomous_learning_module.VariantResearchCycleRunner = _NaturalVariantRunner
        autonomous_learning_module.build_strategy_registry = lambda: [_FakeStrategy()]
        research_cycle_module.build_strategy_registry = lambda: [_FakeStrategy()]
        try:
            forced_ledger = _CoverageLedger()
            forced_report = _NaturalRunner(
                config=_config(),
                usage_ledger=forced_ledger,
                source="real_heartbeat",
                parent_tick_id="forced-heartbeat",
            ).run()
            forced_state = forced_report.state_snapshot["research_cycle"]

            natural_ledger = _CoverageLedger()
            context = TickContext(
                tick_id="natural-heartbeat",
                started_at=datetime(2026, 6, 20, 12, 15, tzinfo=tz),
                config=_config(),
                usage_ledger=natural_ledger,
                state={"heartbeat": {"tick_id": "natural-heartbeat"}},
            )
            result = run_autonomous_learning_cycle(context)
            self.assertEqual(result["status"], "ok")
            natural_row = next(
                report for report in natural_ledger.tick_runs if getattr(report, "tick_id", "").startswith("researchcycle-")
            )
            natural_state = natural_row.state_snapshot["research_cycle"]
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_auto_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module.build_strategy_registry = original_auto_registry
            research_cycle_module.build_strategy_registry = original_research_registry
            lock_root.cleanup()

        self.assertEqual(forced_state["historical_windows_selected"], 8)
        self.assertEqual(natural_state["historical_windows_selected"], 8)
        self.assertEqual(
            forced_state["replay_window_acceptances"],
            natural_state["replay_window_acceptances"],
        )
        self.assertEqual(
            forced_state["latest_available_historical_bar_at"],
            natural_state["latest_available_historical_bar_at"],
        )
        self.assertEqual(
            forced_state["latest_valid_replay_window_end"],
            natural_state["latest_valid_replay_window_end"],
        )
        self.assertEqual(
            forced_state["max_required_future_horizon"],
            natural_state["max_required_future_horizon"],
        )


if __name__ == "__main__":
    unittest.main()
