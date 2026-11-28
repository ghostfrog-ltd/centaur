from __future__ import annotations

import contextlib
from datetime import datetime
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import main as main_module
import app.framework.runtime.autonomous_learning as autonomous_learning_module
from app.framework.reporting.research_god_cycle import ResearchGodCycleRunner
from app.framework.reporting.research_expansion_planner import ResearchExpansionPlannerReport
from app.framework.runtime.autonomous_learning import run_autonomous_learning_cycle
from app.framework.runtime.models import TickContext


class _StubAutopilot:
    def __init__(self, report: dict[str, object]) -> None:
        self.report = report
        self.calls: list[dict[str, object]] = []

    def run(self, **kwargs):
        self.calls.append(dict(kwargs))
        return dict(self.report)


class _SequenceAutopilot:
    def __init__(self, reports: list[dict[str, object]]) -> None:
        self.reports = [dict(report) for report in reports]
        self.calls: list[dict[str, object]] = []

    def run(self, **kwargs):
        self.calls.append(dict(kwargs))
        index = min(len(self.calls) - 1, len(self.reports) - 1)
        return dict(self.reports[index])


class _StubPlanner:
    def __init__(self, report: dict[str, object]) -> None:
        self.report = report

    def build_report(self):
        return dict(self.report)


class _StubExpansion:
    def __init__(self, report: dict[str, object]) -> None:
        self.report = report
        self.calls = 0

    def build_report(self):
        self.calls += 1
        return dict(self.report)


class _SequencePlanner:
    def __init__(self, reports: list[dict[str, object]]) -> None:
        self.reports = [dict(report) for report in reports]
        self.calls = 0

    def build_report(self):
        index = min(self.calls, len(self.reports) - 1)
        self.calls += 1
        return dict(self.reports[index])


class _StubLedger:
    def __init__(self) -> None:
        self.persisted: list[dict[str, object]] = []
        self.status_updates: list[dict[str, object]] = []
        self.definitions: list[dict[str, object]] = []
        self.evaluations: list[dict[str, object]] = []

    def record_strategy_variant_evaluation(self, **kwargs):
        self.persisted.append(dict(kwargs))
        return dict(kwargs)

    def update_strategy_variant_definition_status(self, **kwargs):
        self.status_updates.append(dict(kwargs))

    def list_strategy_variant_definitions(self, **_kwargs):
        return [dict(row) for row in self.definitions]

    def list_strategy_variant_evaluations(self, **kwargs):
        strategy = kwargs.get("base_strategy_id")
        profile = kwargs.get("profile_id")
        timeframe = kwargs.get("timeframe")
        variant_id = kwargs.get("variant_id")
        matched = []
        for row in self.evaluations:
            if variant_id and row.get("variant_id") != variant_id:
                continue
            row_strategy = row.get("base_strategy_id") or row.get("strategy_id")
            if strategy and row_strategy != strategy:
                continue
            if profile and row.get("profile_id") != profile:
                continue
            if timeframe and row.get("timeframe") != timeframe:
                continue
            matched.append(dict(row))
        return matched


class _LookupLedger:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    def list_strategy_variant_evaluations(self, **kwargs):
        strategy = kwargs.get("base_strategy_id")
        profile = kwargs.get("profile_id")
        timeframe = kwargs.get("timeframe")
        variant_id = kwargs.get("variant_id")
        matched = []
        for row in self.rows:
            if variant_id and row.get("variant_id") != variant_id:
                continue
            if strategy and row.get("strategy_id") != strategy:
                continue
            if profile and row.get("profile_id") != profile:
                continue
            if timeframe and row.get("timeframe") != timeframe:
                continue
            matched.append(dict(row))
        return matched


class _FakeEmail:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    def send_message(self, **kwargs) -> None:
        self.messages.append(dict(kwargs))


class _FakeSlack:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def post_message(self, text: str) -> None:
        self.messages.append(text)


class ResearchGodCycleTests(unittest.TestCase):
    def test_runner_creates_report_artifact_and_notifies(self) -> None:
        with TemporaryDirectory() as temp_dir:
            email = _FakeEmail()
            slack = _FakeSlack()
            ledger = _StubLedger()
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=ledger,
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 1,
                        "stop_reason": "no_alternative_candidate",
                        "last_result_status": "executed_research_only",
                        "paper_candidate_status": "blocked",
                        "paper_trading_allowed": "no",
                        "step_log": [
                            {
                                "candidate": "crypto_momentum.trend/trend/15Min",
                                "before_candidate": "crypto_momentum.trend/trend/15Min",
                                "primary_flag": "--diagnose-next-best-strategy",
                                "result_status": "executed_research_only",
                                "evidence_id": "research-autopilot:1:abc",
                                "paper_candidate_status_after": "blocked",
                            }
                        ],
                    }
                ),
                planner_factory=lambda: _StubPlanner(
                    {
                        "current_known_best_candidate": {
                            "base_strategy_id": "crypto_momentum.trend",
                            "profile_id": "trend",
                            "timeframe": "15Min",
                        },
                        "ranked_strategies": [
                            {
                                "base_strategy_id": "crypto_momentum.trend",
                                "profile_id": "trend",
                                "timeframe": "15Min",
                                "asset_class": "crypto",
                                "latest_sample_size": 42,
                                "latest_net_return_after_costs": 0.17,
                                "win_rate": 0.61,
                                "drawdown": -0.04,
                                "research_status": "active_research",
                            }
                        ],
                    }
                ),
                email_client=email,
                slack_client=slack,
                report_dir=Path(temp_dir),
                now_provider=lambda: datetime(2026, 6, 13, 12, 0, 0).astimezone(),
            )

            report = runner.run(max_steps=5, max_runtime_minutes=10)

            self.assertEqual(report["final_verdict"], "No Candidate Found")
            self.assertEqual(report["paper_candidate_found"], "no")
            self.assertEqual(report["safety_status"]["paper_live_gates_loosened"], "no")
            self.assertEqual(report["safety_status"]["live_trades_placed"], 0)
            self.assertTrue(Path(report["report_artifact_path"]).exists())
            self.assertEqual(len(email.messages), 1)
            self.assertIn("html_body", email.messages[0])
            self.assertEqual(len(slack.messages), 1)
            self.assertEqual(report["email_requested"], "yes")
            self.assertEqual(report["email_sent"], "yes")
            self.assertEqual(report["slack_requested"], "yes")
            self.assertEqual(report["slack_sent"], "yes")
            self.assertEqual(ledger.persisted[0]["variant_id"], "research-god-cycle")
            self.assertEqual(ledger.persisted[0]["raw"]["email_requested"], "yes")
            self.assertEqual(ledger.persisted[0]["raw"]["email_sent"], "yes")
            self.assertEqual(ledger.persisted[0]["raw"]["slack_requested"], "yes")
            self.assertEqual(ledger.persisted[0]["raw"]["slack_sent"], "yes")

    def test_no_notify_suppresses_email_and_slack(self) -> None:
        with TemporaryDirectory() as temp_dir:
            email = _FakeEmail()
            slack = _FakeSlack()
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=_StubAutopilot(self._autopilot_report()),
                planner_factory=lambda: _StubPlanner({}),
                email_client=email,
                slack_client=slack,
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)

            self.assertEqual(report["notification_result"]["skipped_reason"], "no_notify_requested")
            self.assertEqual(email.messages, [])
            self.assertEqual(slack.messages, [])

    def test_dry_run_is_passed_to_shared_autopilot_runner(self) -> None:
        with TemporaryDirectory() as temp_dir:
            autopilot = _StubAutopilot(
                {
                    **self._autopilot_report(),
                    "research_autopilot_status": "dry_run",
                    "stop_reason": "dry_run_planned",
                    "last_result_status": "dry_run_planned",
                }
            )
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: _StubPlanner({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(dry_run=True, no_notify=True)

            self.assertTrue(autopilot.calls[0]["dry_run"])
            self.assertEqual(report["dry_run"], "yes")
            self.assertEqual(report["final_verdict"], "Dry Run - Planned Safe Research Action")

    def test_exact_generated_candidate_already_paper_approved_is_monitor_state(self) -> None:
        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 0,
                        "stop_reason": "stopped_because_exact_paper_candidate_already_approved",
                        "last_result_status": "not_run",
                        "current_known_best_candidate": "mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour",
                        "current_paper_candidate": variant_id,
                        "enabled_exact_variant_id": variant_id,
                        "paper_candidate_status": "approved",
                        "paper_approval_readiness": "approved",
                        "paper_trading_allowed": "yes",
                        "paper_orders_placed": 0,
                        "live_trading_allowed": "no",
                        "next_required_operator_action": "monitor_exact_paper_candidate",
                        "step_log": [],
                    }
                ),
                planner_factory=lambda: _StubPlanner(
                    {
                        "current_known_best_candidate": {
                            "base_strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback",
                            "timeframe": "1Hour",
                            "research_status": "blocked",
                        },
                        "ranked_strategies": [],
                    }
                ),
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)
            rendered = runner.render(report=report)

            self.assertEqual(report["paper_candidate_found"], "yes")
            self.assertEqual(report["manual_approval_needed"], "no")
            self.assertEqual(report["paper_execution_state"]["exact_candidate_already_paper_approved"], "yes")
            self.assertEqual(report["paper_execution_state"]["manual_approval_required"], "no")
            self.assertEqual(report["paper_execution_state"]["enabled_exact_variant_id"], variant_id)
            self.assertIn(
                "Monitor exact paper candidate; paper is approved/armed but no paper orders have been placed yet.",
                report["next_action_sentence"],
            )
            self.assertIn(
                "Paper is armed, waiting for a matching live proposal and runtime CFO/execution gates.",
                report["next_action_sentence"],
            )
            self.assertIn("Live remains disabled/not approved.", report["next_action_sentence"])
            self.assertNotIn("Gary manual approval required before paper trading", report["next_action_sentence"])
            self.assertIn("Paper Execution State", rendered)
            self.assertIn(f"- current_paper_candidate={variant_id}", rendered)
            self.assertIn(f"- enabled_exact_variant_id={variant_id}", rendered)
            self.assertIn("- paper_candidate_status=approved", rendered)
            self.assertIn("- paper_approval_readiness=approved", rendered)
            self.assertIn("- paper_trading_allowed=yes", rendered)
            self.assertIn("- paper_orders_placed=0", rendered)
            self.assertIn("- live_trading_allowed=no", rendered)
            self.assertIn("- next_required_operator_action=monitor_exact_paper_candidate", rendered)
            self.assertNotIn("Gary manual approval required before paper trading", rendered)

    def test_exact_candidate_not_paper_approved_still_requires_manual_approval(self) -> None:
        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 0,
                        "stop_reason": "candidate_ready_for_manual_paper_audit",
                        "last_result_status": "not_run",
                        "current_known_best_candidate": "mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour",
                        "current_paper_candidate": variant_id,
                        "enabled_exact_variant_id": variant_id,
                        "paper_candidate_status": "eligible",
                        "paper_approval_readiness": "ready_for_manual_paper_approval",
                        "paper_trading_allowed": "no",
                        "paper_orders_placed": 0,
                        "live_trading_allowed": "no",
                        "next_required_operator_action": "manual_paper_approval_required",
                        "step_log": [],
                    }
                ),
                planner_factory=lambda: _StubPlanner({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)

            self.assertEqual(report["paper_candidate_found"], "yes")
            self.assertEqual(report["manual_approval_needed"], "yes")
            self.assertEqual(report["paper_execution_state"]["exact_candidate_already_paper_approved"], "no")
            self.assertEqual(report["paper_execution_state"]["manual_approval_required"], "yes")
            self.assertEqual(
                report["next_action_sentence"],
                "Gary manual approval required before paper trading.",
            )

    def test_loop_detected_negative_deprioritised_candidate_is_not_paper_candidate(self) -> None:
        candidate_key = "crypto_research.dip_rebound/dip_rebound/15Min"
        stale_mrvl_command = (
            ".venv-mac/bin/python main.py --symbol-subset-stability-report "
            "--base-strategy momentum.volatility_breakout --profile-id volatility_breakout "
            "--timeframe 15Min --variant-id v-mrvl --symbol MRVL"
        )
        own_range_command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_compression_release --timeframe 1Hour"
        )
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 5,
                        "stop_reason": "loop_detected",
                        "last_result_status": "executed_research_only",
                        "paper_candidate_status": "blocked",
                        "paper_trading_allowed": "no",
                        "candidate_ready_for_manual_paper_audit": "yes",
                        "current_known_best_candidate": candidate_key,
                        "current_paper_candidate": "",
                        "step_log": [
                            {
                                "candidate": candidate_key,
                                "before_candidate": candidate_key,
                                "primary_flag": "--diagnose-next-best-strategy",
                                "result_status": "executed_research_only",
                                "evidence_id": "research-autopilot:1:dip",
                                "paper_candidate_status_after": "blocked",
                                "classification_applied": "deprioritise_until_new_data",
                                "classification_reason": "precompute_completed_but_only_3_negative_samples",
                            },
                            {
                                "candidate": "",
                                "before_candidate": "",
                                "primary_flag": "--strategy-portfolio-research-planner",
                                "result_status": "executed_research_only",
                                "classification_applied": "deprioritise_until_new_data",
                                "classification_reason": "no_progress_after_research_step_with_negative_replay_edge",
                            },
                            {"candidate": "liquidity_probe.steady_flow/steady_flow/15Min"},
                            {"candidate": "crypto_research.range_breakout/range_breakout/1Hour"},
                            {"candidate": "crypto_pullback/downside_reversal_watch/1Day"},
                        ],
                    }
                ),
                planner_factory=lambda: _StubPlanner(
                    {
                        "next_portfolio_action": "audit_paper_candidate",
                        "next_paper_candidate": {
                            "base_strategy_id": "crypto_research.dip_rebound",
                            "profile_id": "dip_rebound",
                            "timeframe": "15Min",
                        },
                        "current_known_best_candidate": {
                            "base_strategy_id": "crypto_research.dip_rebound",
                            "profile_id": "dip_rebound",
                            "timeframe": "15Min",
                        },
                        "next_actionable_research_candidate": {
                            "base_strategy_id": "crypto_research.dip_rebound",
                            "profile_id": "dip_rebound",
                            "timeframe": "15Min",
                        },
                        "next_actionable_research_command": stale_mrvl_command,
                        "ranked_strategies": [
                            {
                                "base_strategy_id": "crypto_research.dip_rebound",
                                "profile_id": "dip_rebound",
                                "timeframe": "15Min",
                                "latest_sample_size": 3,
                                "latest_net_return_after_costs": -0.305701,
                                "win_rate": 0.333333,
                                "research_status": "deprioritise_until_new_data",
                            }
                        ],
                        "untested_strategies": [
                            {
                                "base_strategy_id": "crypto_research.range_breakout",
                                "profile_id": "range_breakout_compression_release",
                                "timeframe": "1Hour",
                                "research_status": "untested_strategy",
                                "latest_planner_command": own_range_command,
                            },
                            {
                                "base_strategy_id": "crypto_pullback",
                                "profile_id": "downside_reversal_watch",
                                "timeframe": "1Day",
                                "research_status": "untested_strategy",
                            },
                            {
                                "base_strategy_id": "crypto_research.dip_rebound",
                                "profile_id": "dip_rebound",
                                "timeframe": "1Hour",
                                "research_status": "untested_strategy",
                                "latest_planner_command": stale_mrvl_command,
                            },
                        ],
                    }
                ),
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)
            rendered = runner.render(report=report)

            self.assertEqual(report["paper_candidate_found"], "no")
            self.assertEqual(report["manual_approval_needed"], "no")
            self.assertEqual(report["final_verdict"], "No Paper Candidate Found - stopped due to loop_detected")
            self.assertEqual(report["blocker_or_error"], "yes")
            self.assertIn("loop detection", report["next_action_sentence"])
            self.assertEqual(report["best_candidate"]["strategy"], "")
            self.assertEqual(report["best_candidate"]["status"], "none")
            self.assertEqual(report["best_candidate"]["reason"], "No viable candidate found.")
            self.assertIn("Strategy: none", rendered)
            self.assertNotIn("Final verdict: Paper Candidate Found", rendered)
            rejected_candidates = [item["candidate"] for item in report["rejected_or_exhausted_candidates"]]
            self.assertNotIn("", rejected_candidates)
            self.assertNotIn("-", rejected_candidates)
            under_tested = {
                item["candidate"]: item["next_action"]
                for item in report["under_tested_candidates"]
            }
            self.assertEqual(
                under_tested["crypto_research.range_breakout/range_breakout_compression_release/1Hour"],
                own_range_command,
            )
            self.assertEqual(under_tested["crypto_pullback/downside_reversal_watch/1Day"], "-")
            self.assertEqual(under_tested["crypto_research.dip_rebound/dip_rebound/1Hour"], "-")

    def test_no_viable_existing_candidate_triggers_research_only_idea_generation(self) -> None:
        with TemporaryDirectory() as temp_dir:
            ledger = _StubLedger()
            planner_reports = [
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "blocked_on_data_or_runtime",
                    "next_actionable_research_candidate": {},
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "ranked_strategies": [
                        {
                            "base_strategy_id": "momentum.volatility_breakout",
                            "profile_id": "volatility_breakout",
                            "timeframe": "15Min",
                            "latest_sample_size": 5,
                            "latest_net_return_after_costs": -0.104988,
                            "research_status": "deprioritise",
                        }
                    ],
                    "bad_strategies": [
                        {
                            "base_strategy_id": "momentum.volatility_breakout",
                            "profile_id": "volatility_breakout",
                            "timeframe": "15Min",
                        }
                    ],
                },
                {
                    "portfolio_research_status": "research_in_progress",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {
                        "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                        "profile_id": "liquidation_wick_reclaim_confirmed",
                        "timeframe": "15Min",
                    },
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                },
            ]

            def planner_factory():
                index = 0 if len(planner_reports) == 1 else 0
                return _StubPlanner(planner_reports.pop(index))

            expansion = _StubExpansion(
                {
                    "next_research_expansion_action": "generate_new_strategy_family_research_only",
                    "generated_candidate_specs": [
                        {
                            "candidate_id": "generated.crypto_research.liquidation_wick_reclaim.liquidation_wick_reclaim_confirmed.15Min.v1",
                            "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                            "profile_id": "liquidation_wick_reclaim_confirmed",
                            "timeframe": "15Min",
                            "asset_class": "crypto",
                            "strategy_family": "crypto_research.liquidation_wick_reclaim",
                            "strategy_name": "Crypto Research Liquidation Wick Reclaim Confirmed",
                            "hypothesis": "Flush-and-reclaim bars may produce better bounded crypto reversal samples.",
                            "symbols_universe": "configured crypto research universe",
                            "entry_logic_summary": "Require liquidation-style flush, reclaim, volume, and VWAP confirmation.",
                            "exit_logic_summary": "Research-only managed replay exits with bounded holding window.",
                            "risk_assumptions": ["Research-only candidate. Not approved for paper or live."],
                            "expected_failure_modes": ["zero usable samples", "negative edge after costs"],
                            "created_at": "2026-06-13T12:00:00+01:00",
                            "status": "queued_for_research",
                            "next_recommended_command": ".venv-mac/bin/python main.py --run-strategy-variant-research --base-strategy crypto_research.liquidation_wick_reclaim --profile-id liquidation_wick_reclaim_confirmed --timeframe 15Min",
                        }
                    ],
                    "paper_trading_allowed": "no",
                    "live_state": "unchanged",
                    "threshold_state": "unchanged",
                    "promotion_policy_state": "unchanged",
                }
            )
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=ledger,
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 11,
                        "stop_reason": "stopped_because_replay_prep_did_not_unlock_candidate",
                        "last_result_status": "executed_research_only",
                        "paper_candidate_status": "blocked",
                        "paper_trading_allowed": "no",
                        "step_log": [],
                    }
                ),
                planner_factory=planner_factory,
                expansion_factory=lambda: expansion,
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)
            rendered = runner.render(report=report)

            self.assertEqual(expansion.calls, 1)
            self.assertEqual(report["no_viable_existing_candidate_found"], "yes")
            self.assertEqual(report["paper_candidate_found"], "no")
            self.assertEqual(report["manual_approval_needed"], "no")
            self.assertEqual(report["new_strategy_ideas"]["triggered"], "yes")
            self.assertEqual(report["new_strategy_ideas"]["queued_for_research"], "yes")
            self.assertIn(
                "crypto_research.liquidation_wick_reclaim/liquidation_wick_reclaim_confirmed/15Min",
                report["new_strategy_ideas"]["created_or_selected"],
            )
            self.assertIn("No viable existing candidate found: yes", rendered)
            self.assertIn("Queued for research: yes", rendered)
            self.assertEqual(report["safety_status"]["paper_live_gates_loosened"], "no")
            self.assertEqual(report["safety_status"]["broker_routes_enabled"], "no")

    def test_generated_idea_replay_prep_failure_triggers_batch_and_continues(self) -> None:
        failed_candidate = "crypto_research.range_breakout/range_breakout_trend_reclaim/4Hour"
        next_candidate = "crypto_research.liquidation_wick_reclaim/liquidation_wick_reclaim_hourly_retest/1Hour"
        next_command = (
            ".venv-mac/bin/python main.py --strategy-research-planner "
            "--base-strategy crypto_research.liquidation_wick_reclaim "
            "--profile-id liquidation_wick_reclaim_hourly_retest --timeframe 1Hour"
        )
        autopilot = _SequenceAutopilot(
            [
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": failed_candidate,
                            "before_candidate": failed_candidate,
                            "command": (
                                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                                "--base-strategy crypto_research.range_breakout "
                                "--profile-id range_breakout_trend_reclaim --timeframe 4Hour"
                            ),
                            "primary_flag": "--run-strategy-variant-research",
                            "result_status": "executed_research_only",
                            "classification_applied": "rejected_generated_idea",
                            "classification_reason": "generated_candidate_insufficient_history_for_variant_research",
                            "generated_candidate_id": "generated.crypto_research.range_breakout.range_breakout_trend_reclaim.4Hour.v1",
                            "generated_candidate_failure_status": "failed_replay_prep",
                            "generated_candidate_failure_category": "missing_data",
                            "generated_candidate_failure_reason": "generated_candidate_insufficient_history_for_variant_research",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                },
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": next_candidate,
                            "before_candidate": next_candidate,
                            "command": next_command,
                            "primary_flag": "--strategy-research-planner",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                },
            ]
        )
        planner_sequence = [
            {
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "next_actionable_research_candidate": {},
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "bad_strategies": [{}],
            },
            {
                "portfolio_research_status": "research_in_progress",
                "research_universe_status": "active_current_strategy_set",
                "next_actionable_research_candidate": {
                    "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                    "profile_id": "liquidation_wick_reclaim_hourly_retest",
                    "timeframe": "1Hour",
                },
                "next_actionable_research_command": next_command,
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
            },
            {
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "next_actionable_research_candidate": {},
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "bad_strategies": [{}],
            },
        ]
        planner = _SequencePlanner(planner_sequence)
        expansion = _StubExpansion(
            {
                "next_research_expansion_action": "generate_new_strategy_family_research_only",
                "idea_batch_size": 5,
                "ideas_generated_count": 5,
                "ideas_queued_count": 5,
                "generated_candidate_specs": [
                    {
                        "candidate_id": f"generated.idea.{index}",
                        "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                        "profile_id": f"liquidation_wick_reclaim_generated_{index}",
                        "timeframe": "1Hour",
                        "asset_class": "crypto",
                        "status": "queued_for_research",
                        "next_recommended_command": next_command,
                    }
                    for index in range(5)
                ],
                "rejected_generated_candidate_specs": [],
            }
        )
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: expansion,
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=100, max_runtime_minutes=60, no_notify=True)

        self.assertGreaterEqual(len(autopilot.calls), 2)
        self.assertGreaterEqual(expansion.calls, 1)
        self.assertEqual(report["stop_reason"], "no_alternative_candidate")
        self.assertNotEqual(report["stop_reason"], "stopped_because_replay_prep_did_not_unlock_candidate")
        self.assertEqual(report["new_strategy_ideas"]["ideas_queued_count"], 5)
        self.assertGreaterEqual(report["new_strategy_ideas"]["ideas_processed_count"], 2)
        self.assertEqual(report["new_strategy_ideas"]["ideas_rejected_as_unexecutable_count"], 1)
        self.assertIn(next_candidate, [item["candidate"] for item in report["strategies_tested"]])
        self.assertEqual(report["paper_candidate_found"], "no")
        self.assertEqual(report["manual_approval_needed"], "no")

    def test_existing_queued_generated_candidate_continues_when_generation_queues_none(self) -> None:
        next_candidate = "crypto_research.range_breakout/range_breakout_atr_expansion/4Hour"
        next_command = (
            ".venv-mac/bin/python main.py --strategy-research-planner "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_atr_expansion --timeframe 4Hour"
        )
        autopilot = _SequenceAutopilot(
            [
                {
                    "research_autopilot_status": "stopped_without_execution",
                    "steps_run": 0,
                    "stop_reason": "stopped_because_replay_prep_did_not_unlock_candidate",
                    "last_result_status": "not_run",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [],
                },
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": next_candidate,
                            "before_candidate": next_candidate,
                            "command": next_command,
                            "primary_flag": "--strategy-research-planner",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                },
            ]
        )
        planner = _SequencePlanner(
            [
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "exhausted_current_strategy_set",
                    "next_actionable_research_candidate": {},
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                },
                {
                    "portfolio_research_status": "research_in_progress",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout_atr_expansion",
                        "timeframe": "4Hour",
                    },
                    "next_actionable_research_command": next_command,
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                },
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "exhausted_current_strategy_set",
                    "next_actionable_research_candidate": {},
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                },
            ]
        )
        expansion = _StubExpansion(
            {
                "next_research_expansion_action": "wait_for_new_market_data",
                "idea_batch_size": 5,
                "ideas_generated_count": 2,
                "ideas_queued_count": 0,
                "generated_candidate_specs": [],
                "rejected_generated_candidate_specs": [
                    {
                        "candidate_id": "generated.old.terminal",
                        "base_strategy_id": "crypto_research.range_breakout",
                        "profile_id": "range_breakout_old",
                        "timeframe": "4Hour",
                        "status": "rejected_generated_idea",
                        "failure_category": "other_exact_reason",
                        "failure_reason": "candidate_already_terminal:rejected_generated_idea",
                    }
                ],
            }
        )
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: expansion,
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=100, max_runtime_minutes=60, no_notify=True)

        self.assertGreaterEqual(len(autopilot.calls), 2)
        self.assertIn(next_candidate, [item["candidate"] for item in report["strategies_tested"]])
        self.assertEqual(report["paper_candidate_found"], "no")
        self.assertEqual(report["manual_approval_needed"], "no")

    def test_existing_generated_queue_processes_more_than_two_until_no_eligible_remain(self) -> None:
        candidates = [
            (
                "crypto_research.range_breakout",
                "range_breakout_native_continuation_a",
                "1Hour",
            ),
            (
                "crypto_research.range_breakout",
                "range_breakout_native_continuation_b",
                "1Hour",
            ),
            (
                "liquidity_probe.steady_flow",
                "steady_flow_generated_equity_c",
                "15Min",
            ),
        ]

        def candidate_key(parts: tuple[str, str, str]) -> str:
            return "/".join(parts)

        def command(parts: tuple[str, str, str]) -> str:
            strategy, profile, timeframe = parts
            return (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                f"--base-strategy {strategy} --profile-id {profile} --timeframe {timeframe}"
            )

        autopilot = _SequenceAutopilot(
            [
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": candidate_key(parts),
                            "before_candidate": candidate_key(parts),
                            "command": command(parts),
                            "primary_flag": "--run-strategy-variant-research",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                }
                for parts in candidates
            ]
        )
        planner = _SequencePlanner(
            [
                {
                    "portfolio_research_status": "research_in_progress",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {
                        "base_strategy_id": parts[0],
                        "profile_id": parts[1],
                        "timeframe": parts[2],
                    },
                    "next_actionable_research_command": command(parts),
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                }
                for parts in candidates[1:]
            ]
            + [
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {},
                    "next_actionable_research_command": "",
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                }
            ]
        )
        ledger = _StubLedger()
        ledger.definitions = [
            {
                "variant_id": f"generated.{parts[0]}.{parts[1]}.{parts[2]}.v1",
                "base_strategy_id": parts[0],
                "profile_id": parts[1],
                "timeframe": parts[2],
                "generation_reason": "research_expansion_candidate",
                "evaluation_status": "needs_full_history_replay",
                "params_json": {
                    "__research_candidate_metadata__": {
                        "candidate_id": f"generated.{parts[0]}.{parts[1]}.{parts[2]}.v1",
                    }
                },
            }
            for parts in candidates
        ]

        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=ledger,
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: _StubExpansion({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=6, max_runtime_minutes=60, no_notify=True)

        self.assertEqual(len(autopilot.calls), 3)
        self.assertEqual(report["steps_run"], 3)
        self.assertEqual(report["stop_reason"], "no_alternative_candidate")
        self.assertEqual(report["new_strategy_ideas"]["ideas_processed_count"], 3)
        self.assertEqual(report["new_strategy_ideas"]["generated_candidates_replayed_count"], 3)
        self.assertEqual(report["paper_candidate_found"], "no")

    def test_no_progress_after_generated_replay_with_next_candidate_continues(self) -> None:
        first = (
            "crypto_research.range_breakout",
            "range_breakout_native_continuation_a",
            "1Hour",
        )
        second = (
            "crypto_research.range_breakout",
            "range_breakout_native_continuation_b",
            "1Hour",
        )

        def candidate_key(parts: tuple[str, str, str]) -> str:
            return "/".join(parts)

        def command(parts: tuple[str, str, str]) -> str:
            strategy, profile, timeframe = parts
            return (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                f"--base-strategy {strategy} --profile-id {profile} --timeframe {timeframe}"
            )

        autopilot = _SequenceAutopilot(
            [
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "stopped_because_no_progress",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": candidate_key(first),
                            "before_candidate": candidate_key(first),
                            "command": command(first),
                            "primary_flag": "--run-strategy-variant-research",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                },
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": candidate_key(second),
                            "before_candidate": candidate_key(second),
                            "command": command(second),
                            "primary_flag": "--run-strategy-variant-research",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                },
            ]
        )
        planner = _SequencePlanner(
            [
                {
                    "portfolio_research_status": "research_in_progress",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {
                        "base_strategy_id": second[0],
                        "profile_id": second[1],
                        "timeframe": second[2],
                    },
                    "next_actionable_research_command": command(second),
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                },
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {},
                    "next_actionable_research_command": "",
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                },
            ]
        )

        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: _StubExpansion({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=4, max_runtime_minutes=60, no_notify=True)

        self.assertEqual(len(autopilot.calls), 2)
        self.assertEqual(report["steps_run"], 2)
        self.assertEqual(report["new_strategy_ideas"]["generated_candidates_replayed_count"], 2)
        self.assertNotEqual(report["stop_reason"], "stopped_because_no_progress")

    def test_generated_replay_no_progress_without_next_candidate_reports_orchestration_stop(self) -> None:
        candidate = "crypto_research.range_breakout/range_breakout_native_continuation_a/1Hour"
        command = (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            "--base-strategy crypto_research.range_breakout "
            "--profile-id range_breakout_native_continuation_a --timeframe 1Hour"
        )
        autopilot = _StubAutopilot(
            {
                "research_autopilot_status": "stopped",
                "steps_run": 1,
                "stop_reason": "stopped_because_no_progress",
                "last_result_status": "executed_research_only",
                "paper_candidate_status": "blocked",
                "paper_trading_allowed": "no",
                "step_log": [
                    {
                        "candidate": candidate,
                        "before_candidate": candidate,
                        "command": command,
                        "primary_flag": "--run-strategy-variant-research",
                        "result_status": "executed_research_only",
                        "paper_candidate_status_after": "blocked",
                    }
                ],
            }
        )
        planner = _StubPlanner(
            {
                "portfolio_research_status": "research_in_progress",
                "research_universe_status": "active_current_strategy_set",
                "next_actionable_research_candidate": {},
                "next_actionable_research_command": "",
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "bad_strategies": [{}],
            }
        )

        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: _StubExpansion({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=2, max_runtime_minutes=60, no_notify=True)

        self.assertEqual(report["steps_run"], 1)
        self.assertEqual(report["new_strategy_ideas"]["generated_candidates_replayed_count"], 1)
        self.assertEqual(report["stop_reason"], "stopped_because_generated_queue_not_advanced")
        self.assertIn("Orchestration/config blocker", report["next_action_sentence"])

    def test_live_style_generated_queue_processes_more_than_one_candidate(self) -> None:
        candidates = [
            (
                "crypto_research.range_breakout",
                f"range_breakout_native_continuation_{index}",
                "1Hour",
            )
            for index in range(10)
        ]

        def candidate_key(parts: tuple[str, str, str]) -> str:
            return "/".join(parts)

        def command(parts: tuple[str, str, str]) -> str:
            strategy, profile, timeframe = parts
            return (
                ".venv-mac/bin/python main.py --run-strategy-variant-research "
                f"--base-strategy {strategy} --profile-id {profile} --timeframe {timeframe}"
            )

        autopilot = _SequenceAutopilot(
            [
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "last_result_status": "executed_research_only",
                    "paper_candidate_status": "blocked",
                    "paper_trading_allowed": "no",
                    "step_log": [
                        {
                            "candidate": candidate_key(parts),
                            "before_candidate": candidate_key(parts),
                            "command": command(parts),
                            "primary_flag": "--run-strategy-variant-research",
                            "result_status": "executed_research_only",
                            "paper_candidate_status_after": "blocked",
                        }
                    ],
                }
                for parts in candidates
            ]
        )
        planner = _SequencePlanner(
            [
                {
                    "portfolio_research_status": "research_in_progress",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {
                        "base_strategy_id": parts[0],
                        "profile_id": parts[1],
                        "timeframe": parts[2],
                    },
                    "next_actionable_research_command": command(parts),
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                }
                for parts in candidates[1:]
            ]
            + [
                {
                    "portfolio_research_status": "no_actionable_candidate",
                    "research_universe_status": "active_current_strategy_set",
                    "next_actionable_research_candidate": {},
                    "next_actionable_research_command": "",
                    "ranked_strategies": [],
                    "untested_strategies": [],
                    "data_gap_strategies": [],
                    "promising_but_failed_audit": [],
                    "bad_strategies": [{}],
                }
            ]
        )

        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: _StubExpansion({}),
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=10, max_runtime_minutes=60, no_notify=True)

        self.assertGreater(report["steps_run"], 1)
        self.assertEqual(report["steps_run"], 10)
        self.assertEqual(report["new_strategy_ideas"]["generated_candidates_replayed_count"], 10)

    def test_registered_templates_are_reported_when_generation_not_triggered(self) -> None:
        autopilot = _StubAutopilot(
            {
                "research_autopilot_status": "stopped",
                "steps_run": 0,
                "stop_reason": "no_alternative_candidate",
                "last_result_status": "not_run",
                "paper_candidate_status": "blocked",
                "paper_trading_allowed": "no",
                "step_log": [],
            }
        )
        planner = _StubPlanner(
            {
                "portfolio_research_status": "research_in_progress",
                "research_universe_status": "active_current_strategy_set",
                "next_actionable_research_candidate": {},
                "next_actionable_research_command": "",
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "bad_strategies": [],
            }
        )
        ledger = _StubLedger()

        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=ledger,
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: ResearchExpansionPlannerReport(
                    config=self._config(),
                    usage_ledger=ledger,
                ),
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=2, max_runtime_minutes=60, no_notify=True)

        ideas = report["new_strategy_ideas"]
        self.assertGreaterEqual(ideas["templates_available_count"], 6)
        self.assertEqual(ideas["equity_templates_active_executable"], "yes")
        self.assertNotEqual(
            ideas["equity_template_block_reasons"].get("equity_templates"),
            "not_available_in_generation_registry",
        )

    def test_template_space_exhausted_does_not_claim_more_ideas_next_cycle(self) -> None:
        autopilot = _StubAutopilot(
            {
                "research_autopilot_status": "stopped_without_execution",
                "steps_run": 0,
                "stop_reason": "stopped_because_strategy_universe_exhausted",
                "last_result_status": "not_run",
                "paper_candidate_status": "blocked",
                "paper_trading_allowed": "no",
                "step_log": [],
            }
        )
        planner = _StubPlanner(
            {
                "portfolio_research_status": "no_actionable_candidate",
                "research_universe_status": "exhausted_current_strategy_set",
                "next_actionable_research_candidate": {},
                "ranked_strategies": [],
                "untested_strategies": [],
                "data_gap_strategies": [],
                "promising_but_failed_audit": [],
                "bad_strategies": [],
            }
        )
        expansion = _StubExpansion(
            {
                "next_research_expansion_action": "wait_for_new_market_data",
                "idea_batch_size": 5,
                "max_generated_ideas": 25,
                "ideas_generated_count": 0,
                "ideas_queued_count": 0,
                "generated_candidate_specs": [],
                "rejected_generated_candidate_specs": [],
                "templates_available": [
                    "crypto_dip_rebound_intraday_retest_v1",
                    "crypto_liquidation_wick_reclaim_native_v1",
                ],
                "templates_available_count": 2,
                "templates_used": [],
                "templates_used_count": 0,
                "remaining_generation_capacity": 0,
                "template_space_exhausted": "yes",
                "exhausted_templates": [
                    "crypto_dip_rebound_intraday_retest_v1",
                    "crypto_liquidation_wick_reclaim_native_v1",
                ],
            }
        )
        with TemporaryDirectory() as temp_dir:
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=_StubLedger(),
                autopilot_runner=autopilot,
                planner_factory=lambda: planner,
                expansion_factory=lambda: expansion,
                report_dir=Path(temp_dir),
            )

            report = runner.run(max_steps=100, max_runtime_minutes=60, no_notify=True)

        self.assertEqual(report["stop_reason"], "generated_template_space_exhausted")
        self.assertEqual(report["steps_run"], 0)
        self.assertEqual(report["new_strategy_ideas"]["remaining_generation_capacity"], 0)
        self.assertEqual(report["new_strategy_ideas"]["template_space_exhausted"], "yes")
        self.assertEqual(report["new_strategy_ideas"]["more_ideas_will_be_generated_next_cycle"], "no")
        self.assertIn("Generated template space exhausted", report["next_action_sentence"])

    def test_stale_generation_spec_status_does_not_force_full_history_stop_reason(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        stop_reason = runner._generated_idea_stop_reason(
            generation={
                "generated_candidate_specs": [
                    {
                        "candidate_id": "generated.momentum.volatility_breakout.breakout_generated.1Day.v1",
                        "base_strategy_id": "momentum.volatility_breakout",
                        "profile_id": "breakout_generated",
                        "timeframe": "1Day",
                        "status": "needs_full_history_replay",
                    }
                ],
                "template_space_exhausted": "no",
                "generation_failure_category_counts": {},
                "generation_skip_reason_counts": {},
            },
            final_planner={
                "next_actionable_research_candidate": {},
                "ranked_strategies": [
                    {
                        "base_strategy_id": "momentum.volatility_breakout",
                        "profile_id": "breakout_generated",
                        "timeframe": "1Day",
                        "research_status": "rejected_generated_idea",
                        "generated_candidate_lifecycle_status": "rejected_generated_idea",
                        "generated_candidate_metadata": {
                            "candidate_id": "generated.momentum.volatility_breakout.breakout_generated.1Day.v1",
                            "evaluation_status": "rejected_generated_idea",
                        },
                        "generated_candidate_runtime_summary": {
                            "full_available_history_used": "yes",
                            "coverage_unproven": False,
                        },
                    }
                ],
            },
        )

        self.assertEqual(stop_reason, "")

    def test_historical_performance_skip_does_not_force_performance_stop_reason(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        stop_reason = runner._generated_idea_stop_reason(
            generation={
                "generated_candidate_specs": [],
                "rejected_generated_candidate_specs": [],
                "template_space_exhausted": "no",
                "generation_failure_category_counts": {},
                "generation_skip_reason_counts": {
                    "existing_replay_result:performance_bad": 12,
                },
            },
            final_planner={
                "next_actionable_research_candidate": {},
                "ranked_strategies": [],
            },
        )

        self.assertEqual(stop_reason, "")

    def test_generated_candidate_queue_section_separates_pending_processed_and_historical(self) -> None:
        with TemporaryDirectory() as temp_dir:
            ledger = _StubLedger()
            ledger.definitions = [
                {
                    "variant_id": "generated.crypto_research.range_breakout.pending.1Hour.v1",
                    "base_strategy_id": "crypto_research.range_breakout",
                    "profile_id": "pending",
                    "timeframe": "1Hour",
                    "evaluation_status": "queued_for_research",
                    "generation_reason": "research_expansion_candidate",
                    "params_json": {"__research_candidate_metadata__": {"template_id": "crypto_range"}},
                    "notes": {"template_id": "crypto_range"},
                },
                {
                    "variant_id": "generated.crypto_research.range_breakout.done.1Hour.v1",
                    "base_strategy_id": "crypto_research.range_breakout",
                    "profile_id": "done",
                    "timeframe": "1Hour",
                    "evaluation_status": "evaluated",
                    "generation_reason": "research_expansion_candidate",
                    "params_json": {"__research_candidate_metadata__": {"template_id": "crypto_range"}},
                    "notes": {"template_id": "crypto_range"},
                },
            ]
            processed_candidate = "crypto_research.range_breakout/pending/1Hour"
            runner = ResearchGodCycleRunner(
                config=self._config(),
                usage_ledger=ledger,
                autopilot_runner=_StubAutopilot(
                    {
                        "research_autopilot_status": "stopped",
                        "steps_run": 1,
                        "stop_reason": "no_alternative_candidate",
                        "last_result_status": "executed_research_only",
                        "paper_candidate_status": "blocked",
                        "paper_trading_allowed": "no",
                        "step_log": [
                            {
                                "candidate": processed_candidate,
                                "before_candidate": processed_candidate,
                                "primary_flag": "--run-strategy-variant-research",
                                "result_status": "executed_research_only",
                                "generated_candidate_id": "generated.crypto_research.range_breakout.pending.1Hour.v1",
                                "paper_candidate_status_after": "blocked",
                            }
                        ],
                    }
                ),
                planner_factory=lambda: _StubPlanner(
                    {
                        "portfolio_research_status": "no_actionable_candidate",
                        "research_universe_status": "blocked_on_data_or_runtime",
                        "next_actionable_research_candidate": {},
                        "ranked_strategies": [],
                    }
                ),
                expansion_factory=lambda: _StubExpansion(
                    {
                        "generated_candidate_specs": [],
                        "rejected_generated_candidate_specs": [],
                        "remaining_generation_capacity": 25,
                        "template_space_exhausted": "no",
                    }
                ),
                report_dir=Path(temp_dir),
            )

            report = runner.run(no_notify=True)

        queue = report["new_strategy_ideas"]["generated_candidate_queue"]
        self.assertEqual(report["new_strategy_ideas"]["generated_candidates_available_before_run"], 2)
        self.assertEqual(queue["eligible_pending_generated_candidates_count"], 0)
        self.assertEqual(queue["processed_this_run_count"], 1)
        self.assertEqual(queue["already_evaluated_historical_candidates_count"], 1)
        rendered = runner.render(report=report)
        self.assertIn("Generated Candidate Queue", rendered)
        self.assertIn("Processed this run: 1", rendered)

    def test_generated_candidate_queue_defers_deprioritised_pending_without_eligible_duplicate(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        pending = {
            "candidate": "liquidity_probe.steady_flow/steady_flow_generated_equity_c922b87049/15Min",
            "candidate_id": "generated.liquidity_probe.steady_flow.steady_flow_generated_equity_c922b87049.15Min.v1",
            "base_strategy_id": "liquidity_probe.steady_flow",
            "profile_id": "steady_flow_generated_equity_c922b87049",
            "timeframe": "15Min",
            "asset_class": "equity",
            "template_id": "equity_liquidity_probe_steady_flow_v1",
            "status": "queued_for_research",
            "reason": "pending_status:queued_for_research",
        }
        historical = {
            "candidate": "crypto_research.range_breakout/done/1Hour",
            "candidate_id": "generated.crypto_research.range_breakout.done.1Hour.v1",
            "base_strategy_id": "crypto_research.range_breakout",
            "profile_id": "done",
            "timeframe": "1Hour",
            "asset_class": "crypto",
            "template_id": "crypto_range",
            "status": "evaluated",
            "reason": "historical_status:evaluated",
        }
        duplicate_historical = {
            **historical,
            "candidate_id": "generated.crypto_research.range_breakout.done.1Hour.v0",
        }

        queue = runner._generated_candidate_queue_section(
            initial_inventory={
                "total": 3,
                "eligible_pending": [pending],
                "historical_evaluated": [historical, duplicate_historical],
                "blocked": [],
                "candidates": [pending, historical, duplicate_historical],
            },
            generated=[],
            rejected_generated=[],
            processed_ideas=[],
            final_planner={"ranked_strategies": []},
            autopilot_report={
                "ranked_alternatives_considered": [
                    {
                        "candidate_key": pending["candidate"],
                        "rejection_reason": "research_status_deprioritise",
                    }
                ]
            },
        )

        self.assertEqual(queue["eligible_pending_generated_candidates_count"], 0)
        self.assertEqual(queue["deferred_this_run_count"], 1)
        self.assertEqual(
            queue["deferred_this_run"][0]["status"],
            "pending_but_deferred_due_to_research_status_deprioritise",
        )
        self.assertEqual(queue["duplicate_or_superseded_generated_definitions_count"], 1)
        self.assertEqual(
            queue["definition_reconciliation"],
            {
                "available_before_run": 3,
                "visible_unique_bucket_count": 2,
                "duplicate_or_superseded_count": 1,
                "unclassified_count": 0,
                "reconciled_total": 3,
                "delta": 0,
            },
        )

    def test_variant_universe_summary_separates_non_generated_pending_scope(self) -> None:
        ledger = _StubLedger()
        ledger.definitions = [
            {
                "variant_id": "generated.crypto_research.dip_rebound.test.15Min.v1",
                "base_strategy_id": "crypto_research.dip_rebound",
                "profile_id": "test",
                "timeframe": "15Min",
                "params_json": {"__research_candidate_metadata__": {"candidate_id": "generated.crypto_research.dip_rebound.test.15Min.v1"}},
                "created_by": "research_expansion_planner",
                "generation_reason": "research_expansion_candidate",
                "evaluation_status": "queued_for_research",
                "enabled": 0,
            },
            {
                "variant_id": "crypto_research.liquidation_wick_reclaim:profile:1Hour:repair",
                "base_strategy_id": "crypto_research.liquidation_wick_reclaim",
                "profile_id": "profile",
                "timeframe": "1Hour",
                "params_json": {},
                "created_by": "strategy_variant_research",
                "generation_reason": "deeper_pullback_020",
                "evaluation_status": "needs_full_history_replay",
                "enabled": 0,
            },
            {
                "variant_id": "momentum.volatility_breakout:breakout:1Day:pending",
                "base_strategy_id": "momentum.volatility_breakout",
                "profile_id": "breakout",
                "timeframe": "1Day",
                "params_json": {},
                "created_by": "strategy_portfolio_research_planner",
                "generation_reason": "baseline_profile",
                "evaluation_status": "pending",
                "enabled": 0,
            },
            {
                "variant_id": "mean_reversion.snapback:snapback:15Min:done",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {},
                "created_by": "strategy_variant_research",
                "generation_reason": "baseline_profile",
                "evaluation_status": "evaluated",
                "enabled": 0,
            },
            {
                "variant_id": "mean_reversion.snapback:snapback:15Min:bad",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "params_json": {},
                "created_by": "variant_failure_follow_on",
                "generation_reason": "lower_stop_loss",
                "evaluation_status": "rejected",
                "enabled": 0,
            },
        ]
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = ledger

        summary = runner._variant_universe_summary()

        self.assertEqual(summary["total_strategy_variant_definitions"], 5)
        self.assertEqual(
            summary["pending_variants_by_created_by"],
            {
                "strategy_portfolio_research_planner": 1,
            },
        )
        self.assertEqual(summary["needs_full_history_replay_variants_count"], 1)
        self.assertEqual(summary["queued_for_research_variants_count"], 1)
        self.assertEqual(summary["evaluated_variants_count"], 1)
        self.assertEqual(summary["rejected_variants_count"], 1)
        self.assertEqual(summary["enabled_variants_count"], 0)
        self.assertEqual(summary["pending_but_outside_god_cycle_scope_count"], 2)
        self.assertEqual(
            summary["needs_full_history_replay_variants"][0]["replay_owner"],
            "strategy_variant_research_replay_repair",
        )
        self.assertIn("--run-strategy-variant-research", summary["needs_full_history_replay_variants"][0]["recommended_repair_command"])
        self.assertEqual(
            summary["pending_but_outside_god_cycle_scope"][0]["scope_reason"],
            "wrong_replay_path:strategy_variant_research_replay_repair",
        )

    def test_render_includes_variant_universe_summary_and_outside_scope_bucket(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        rendered = runner.render(
            report={
                "final_verdict": "No Candidate Found",
                "paper_candidate_found": "no",
                "manual_approval_needed": "no",
                "no_viable_existing_candidate_found": "yes",
                "strategy_pool_exhausted": "no",
                "blocker_or_error": "no",
                "steps_run": 0,
                "stop_reason": "no_alternative_candidate",
                "best_candidate": {},
                "strategies_tested": [],
                "rejected_or_exhausted_candidates": [],
                "under_tested_candidates": [],
                "new_strategy_ideas": {"generated_candidate_queue": {}},
                "variant_universe_summary": {
                    "total_strategy_variant_definitions": 1667,
                    "pending_variants_by_created_by": {
                        "strategy_variant_research": 248,
                    },
                    "needs_full_history_replay_variants_count": 5,
                    "queued_for_research_variants_count": 1,
                    "evaluated_variants_count": 482,
                    "rejected_variants_count": 767,
                    "enabled_variants_count": 0,
                    "pending_but_outside_god_cycle_scope_count": 417,
                    "pending_but_outside_god_cycle_scope_reason_counts": {
                        "not_generated_candidate:strategy_variant_research_parameter_sweep": 248,
                    },
                    "pending_but_outside_god_cycle_scope": [
                        {
                            "candidate": "crypto_research.liquidation_wick_reclaim/profile/1Hour",
                            "created_by": "strategy_variant_research",
                            "status": "needs_full_history_replay",
                            "scope_reason": "wrong_replay_path:strategy_variant_research_replay_repair",
                        }
                    ],
                    "needs_full_history_replay_variants": [
                        {
                            "candidate": "crypto_research.liquidation_wick_reclaim/profile/1Hour",
                            "created_by": "strategy_variant_research",
                            "replay_owner": "strategy_variant_research_replay_repair",
                            "recommended_repair_command": ".venv-mac/bin/python main.py --run-strategy-variant-research --base-strategy crypto_research.liquidation_wick_reclaim --profile-id profile --timeframe 1Hour",
                        }
                    ],
                },
                "safety_status": {},
                "next_action_sentence": "No runnable generated candidates remain in God Cycle scope.",
            }
        )

        self.assertIn("Variant Universe Summary", rendered)
        self.assertIn("Total strategy_variant_definitions: 1667", rendered)
        self.assertIn("Pending but outside God Cycle scope: 417", rendered)
        self.assertIn("Needs full-history replay detail:", rendered)

    def test_new_strategy_ideas_does_not_pause_generation_for_deferred_deprioritised_queue(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = _StubLedger()
        pending = {
            "candidate": "liquidity_probe.steady_flow/steady_flow_generated_equity_c922b87049/15Min",
            "candidate_id": "generated.liquidity_probe.steady_flow.steady_flow_generated_equity_c922b87049.15Min.v1",
            "base_strategy_id": "liquidity_probe.steady_flow",
            "profile_id": "steady_flow_generated_equity_c922b87049",
            "timeframe": "15Min",
            "asset_class": "equity",
            "template_id": "equity_liquidity_probe_steady_flow_v1",
            "status": "queued_for_research",
            "reason": "pending_status:queued_for_research",
        }

        ideas = runner._new_strategy_ideas(
            steps=[],
            autopilot_report={
                "ranked_alternatives_considered": [
                    {
                        "candidate_key": pending["candidate"],
                        "rejection_reason": "research_status_deprioritise",
                    }
                ]
            },
            final_planner={"next_actionable_research_candidate": {}, "ranked_strategies": []},
            strategy_idea_generation={
                "max_generated_ideas": 25,
                "remaining_generation_capacity": 24,
                "current_generation_capacity_remaining": 24,
                "template_space_remaining_after_historical": 0,
                "template_space_exhausted": "no",
            },
            initial_generated_inventory={
                "total": 1,
                "eligible_pending": [pending],
                "historical_evaluated": [],
                "blocked": [],
                "candidates": [pending],
            },
            template_registry={
                "templates_available": ["equity_liquidity_probe_steady_flow_v1"],
                "templates_available_count": 1,
                "equity_templates_available": ["equity_liquidity_probe_steady_flow_v1"],
            },
        )

        self.assertEqual(ideas["more_ideas_will_be_generated_next_cycle"], "yes")
        self.assertEqual(ideas["generated_queue_drain_required_before_new_generation"], "no")
        self.assertEqual(ideas["generation_capacity_consumed_by_unresolved_count"], 0)
        self.assertEqual(ideas["generation_pause_reason"], "")
        self.assertEqual(ideas["research_can_continue_next_cycle"], "yes_new_generation_scheduled")
        self.assertEqual(ideas["next_generated_candidate_to_try"], "")
        self.assertEqual(ideas["next_deferred_generated_candidate"], pending["candidate"])

    def test_generated_inventory_reclassifies_rejected_snapback_as_near_miss_from_replay_evidence(self) -> None:
        candidate_id = "generated.mean_reversion.snapback.snapback_generated_equity_6ac8a2d355.1Hour.v1"
        ledger = _StubLedger()
        ledger.definitions = [
            {
                "variant_id": candidate_id,
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "generation_reason": "research_expansion_candidate",
                "evaluation_status": "rejected_generated_idea",
                "params_json": {
                    "__research_candidate_metadata__": {
                        "candidate_id": candidate_id,
                        "status": "queued_for_research",
                        "asset_class": "equity",
                        "template_id": "equity_snapback_research_v1",
                    }
                },
                "notes": (
                    "{\"status\":\"rejected_generated_idea\","
                    "\"failure_category\":\"performance_bad\","
                    "\"failure_reason\":\"performance_bad:nonzero_replay_result_rejected:"
                    "sample_size=2146:net_return_after_costs=0.121416:win_rate=0.515377\"}"
                ),
            }
        ]
        ledger.evaluations = [
            {
                "evaluation_id": "e016e28441d2786bea6a1979",
                "variant_id": "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:5df7c1658ec4",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "sample_size": 2146,
                "net_return_after_costs": 0.121416,
                "win_rate": 0.515377,
                "evaluated_at": "2026-06-13T17:07:23+01:00",
                "raw_json": {
                    "diagnostics": {
                        "replay_coverage": {
                            "generated_candidate_id": candidate_id,
                            "full_available_history_used": "yes",
                            "outcomes_recorded": 2146,
                        }
                    }
                },
            }
        ]
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = ledger

        inventory = runner._generated_candidate_inventory()

        self.assertEqual(inventory["by_status"]["near_miss_research_candidate"], 1)
        self.assertEqual(inventory["eligible_pending"][0]["candidate"], "mean_reversion.snapback/snapback_generated_equity_6ac8a2d355/1Hour")
        self.assertEqual(inventory["eligible_pending"][0]["status"], "near_miss_research_candidate")
        self.assertEqual(inventory["eligible_pending"][0]["sample_size"], 2146)
        self.assertEqual(inventory["historical_evaluated"], [])

    def test_no_candidate_zero_capacity_non_exhausted_pool_flags_blocker_action(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        new_strategy_ideas = {
            "triggered": "no",
            "more_ideas_will_be_generated_next_cycle": "no",
            "remaining_generation_capacity": 0,
            "template_space_exhausted": "no",
            "queued_for_research": "no",
            "ideas_rejected_as_unexecutable_count": 0,
        }

        self.assertTrue(
            runner._orchestration_config_blocker(
                paper_candidate_found=False,
                no_viable_existing_candidate=True,
                new_strategy_ideas=new_strategy_ideas,
                strategy_pool_exhausted=False,
            )
        )

        sentence = runner._next_action_sentence(
            paper_candidate_found=False,
            new_strategy_ideas=new_strategy_ideas,
            strategy_pool_exhausted=False,
            blocked_or_error=False,
            dry_run=False,
            stop_reason="no_alternative_candidate",
            autopilot_report={},
        )

        self.assertIn("Orchestration/config blocker", sentence)
        self.assertNotIn("No Gary action required", sentence)

    def test_deferred_generated_candidates_next_action_is_not_no_action(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        sentence = runner._next_action_sentence(
            paper_candidate_found=False,
            new_strategy_ideas={
                "queued_for_research": "no",
                "more_ideas_will_be_generated_next_cycle": "no",
                "remaining_generation_capacity": 23,
                "ideas_rejected_as_unexecutable_count": 0,
            },
            strategy_pool_exhausted=False,
            blocked_or_error=False,
            dry_run=False,
            stop_reason="generated_candidates_deferred_after_processing",
            autopilot_report={},
        )

        self.assertIn("Generated candidates remain pending/deferred", sentence)
        self.assertNotIn("No Gary action required", sentence)

    def test_next_action_qualifies_non_generated_pending_variants_outside_scope(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        sentence = runner._next_action_sentence(
            paper_candidate_found=False,
            new_strategy_ideas={
                "queued_for_research": "no",
                "more_ideas_will_be_generated_next_cycle": "no",
                "remaining_generation_capacity": 24,
                "ideas_rejected_as_unexecutable_count": 0,
                "generated_candidate_queue": {
                    "eligible_pending_generated_candidates_count": 0,
                    "processed_this_run_count": 0,
                    "deferred_this_run_count": 0,
                },
                "variant_universe_summary": {
                    "pending_but_outside_god_cycle_scope_count": 417,
                },
            },
            strategy_pool_exhausted=False,
            blocked_or_error=False,
            dry_run=False,
            stop_reason="no_alternative_candidate",
            autopilot_report={},
        )

        self.assertIn("No runnable generated candidates remain in God Cycle scope", sentence)
        self.assertIn("417 non-generated pending variants", sentence)
        self.assertNotIn("No Gary action required", sentence)

    def test_render_candidate_funnel_separates_zero_signal_from_thin_sample(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)

        rendered = runner.render(
            report={
                "final_verdict": "No Candidate Found",
                "paper_candidate_found": "no",
                "manual_approval_needed": "no",
                "no_viable_existing_candidate_found": "yes",
                "strategy_pool_exhausted": "no",
                "blocker_or_error": "no",
                "steps_run": 1,
                "stop_reason": "no_alternative_candidate",
                "best_candidate": {},
                "strategies_tested": [],
                "rejected_or_exhausted_candidates": [],
                "under_tested_candidates": [],
                "new_strategy_ideas": {
                    "generated_candidates_created_count": 3,
                    "generated_candidates_preflight_passed_count": 3,
                    "generated_candidates_full_history_replayed_count": 3,
                    "zero_signal_generated_candidates_count": 2,
                    "thin_sample_generated_candidates_count": 1,
                    "rejected_for_bad_performance_count": 0,
                    "rejected_as_unexecutable_count": 0,
                },
                "safety_status": {},
                "next_action_sentence": "No viable candidate found.",
            }
        )

        self.assertIn(
            "Candidate generation funnel: generated=3 -> preflight_passed=3 -> "
            "full_history_replayed=3 -> zero_signal=2 / thin=1 / performance=0 / unexecutable=0",
            rendered,
        )

    def test_full_history_report_lookup_prefers_matching_replay_coverage_row(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = _LookupLedger(
            [
                {
                    "variant_id": "stale-sensitivity-row",
                    "strategy_id": "momentum.volatility_breakout",
                    "profile_id": "breakout_generated",
                    "timeframe": "1Day",
                    "raw_json": {"diagnostics": {"replay_coverage": {"full_available_history_used": "no"}}},
                },
                {
                    "variant_id": "generated.momentum.volatility_breakout.breakout_generated.1Day.v1",
                    "strategy_id": "momentum.volatility_breakout",
                    "profile_id": "breakout_generated",
                    "timeframe": "1Day",
                    "raw_json": {
                        "diagnostics": {
                            "replay_coverage": {
                                "generated_candidate_id": "generated.momentum.volatility_breakout.breakout_generated.1Day.v1",
                                "full_available_history_used": "yes",
                                "available_rows": 25553,
                                "replay_rows_used": 25553,
                                "replay_windows_tested": 248,
                                "outcomes_recorded": 559,
                            }
                        }
                    },
                },
            ]
        )

        replayed = runner._full_history_replayed_generated_ideas(
            [
                {
                    "candidate": "momentum.volatility_breakout/breakout_generated/1Day",
                    "base_strategy_id": "momentum.volatility_breakout",
                    "profile_id": "breakout_generated",
                    "timeframe": "1Day",
                    "candidate_id": "",
                }
            ]
        )

        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["full_available_history_used"], "yes")
        self.assertEqual(replayed[0]["replay_rows_used"], 25553)

    def test_failed_replay_prep_processed_candidate_is_not_counted_full_history_replayed(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        candidate_id = "generated.crypto_research.dip_rebound.dip_rebound_intraday_retest_8a8b6b4744.15Min.v1"
        runner.usage_ledger = _LookupLedger(
            [
                {
                    "variant_id": candidate_id,
                    "strategy_id": "crypto_research.dip_rebound",
                    "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                    "timeframe": "15Min",
                    "raw_json": {
                        "diagnostics": {
                            "replay_coverage": {
                                "generated_candidate_id": candidate_id,
                                "full_available_history_used": "yes",
                                "available_rows": 25553,
                                "replay_rows_used": 25553,
                                "replay_windows_tested": 248,
                                "outcomes_recorded": 559,
                            }
                        }
                    },
                }
            ]
        )

        replayed = runner._full_history_replayed_generated_ideas(
            [
                {
                    "candidate": "crypto_research.dip_rebound/dip_rebound_intraday_retest_8a8b6b4744/15Min",
                    "base_strategy_id": "crypto_research.dip_rebound",
                    "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                    "timeframe": "15Min",
                    "candidate_id": candidate_id,
                    "status": "failed_replay_prep",
                    "failure_category": "unlock_gate_failed",
                    "failure_reason": "generated_candidate_still_needs_full_history_replay_after_replay",
                }
            ]
        )

        self.assertEqual(replayed, [])

    def test_full_history_lookup_resolves_generated_definition_when_step_lacks_candidate_id(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        candidate_id = "generated.crypto_research.dip_rebound.dip_rebound_intraday_retest_8a8b6b4744.15Min.v1"
        test_case = self

        class _DefinitionLookupLedger(_LookupLedger):
            def list_strategy_variant_definitions(self, **kwargs):
                test_case.assertEqual(kwargs["base_strategy_id"], "crypto_research.dip_rebound")
                test_case.assertEqual(kwargs["profile_id"], "dip_rebound_intraday_retest_8a8b6b4744")
                test_case.assertEqual(kwargs["timeframe"], "15Min")
                return [
                    {
                        "variant_id": candidate_id,
                        "base_strategy_id": "crypto_research.dip_rebound",
                        "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                        "timeframe": "15Min",
                        "generation_reason": "research_expansion_candidate",
                        "params_json": {
                            "__research_candidate_metadata__": {
                                "candidate_id": candidate_id,
                            }
                        },
                    },
                    {
                        "variant_id": "crypto_research.dip_rebound:dip_rebound_intraday_retest_8a8b6b4744:15Min:baseline",
                        "base_strategy_id": "crypto_research.dip_rebound",
                        "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                        "timeframe": "15Min",
                        "generation_reason": "baseline_profile",
                        "params_json": {},
                    },
                ]

        runner.usage_ledger = _DefinitionLookupLedger(
            [
                {
                    "variant_id": "crypto_research.dip_rebound:dip_rebound_intraday_retest_8a8b6b4744:15Min:baseline",
                    "base_strategy_id": "crypto_research.dip_rebound",
                    "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                    "timeframe": "15Min",
                    "raw_json": {},
                },
                {
                    "variant_id": candidate_id,
                    "base_strategy_id": "crypto_research.dip_rebound",
                    "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                    "timeframe": "15Min",
                    "raw_json": {
                        "diagnostics": {
                            "replay_coverage": {
                                "generated_candidate_id": candidate_id,
                                "full_available_history_used": "yes",
                                "available_rows": 40593,
                                "replay_rows_used": 40593,
                                "replay_windows_tested": 3024,
                                "outcomes_recorded": 4,
                            }
                        }
                    },
                },
            ]
        )

        replayed = runner._full_history_replayed_generated_ideas(
            [
                {
                    "candidate": "crypto_research.dip_rebound/dip_rebound_intraday_retest_8a8b6b4744/15Min",
                    "base_strategy_id": "crypto_research.dip_rebound",
                    "profile_id": "dip_rebound_intraday_retest_8a8b6b4744",
                    "timeframe": "15Min",
                    "candidate_id": "crypto_research.dip_rebound:dip_rebound_intraday_retest_8a8b6b4744:15Min:baseline",
                    "status": "deprioritise_until_new_data",
                    "failure_reason": "no_progress_after_research_step_with_negative_replay_edge",
                }
            ]
        )

        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["full_available_history_used"], "yes")
        self.assertEqual(replayed[0]["replay_rows_used"], 40593)

    def test_replay_prep_stop_does_not_reject_queued_generated_candidate_without_executed_step(self) -> None:
        ledger = _StubLedger()
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = ledger
        runner.now_provider = lambda: datetime(2026, 6, 13, 12, 0, 0).astimezone()
        candidate = {
            "base_strategy_id": "crypto_research.dip_rebound",
            "profile_id": "dip_rebound_intraday_liquidity_retest",
            "timeframe": "15Min",
            "generated_candidate_metadata": {
                "candidate_id": "generated.crypto_research.dip_rebound.dip_rebound_intraday_liquidity_retest.15Min.v1",
                "preflight_status": "passed",
                "status": "queued_for_research",
            },
        }

        failure = runner._persist_generated_replay_prep_stop(
            autopilot_report={
                "stop_reason": "stopped_because_replay_prep_did_not_unlock_candidate",
                "step_log": [],
            },
            final_planner={"next_actionable_research_candidate": candidate},
        )

        self.assertEqual(failure, {})
        self.assertEqual(ledger.status_updates, [])

    def test_replay_prep_stop_persists_generated_failure_only_after_executed_step(self) -> None:
        ledger = _StubLedger()
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        runner.usage_ledger = ledger
        runner.now_provider = lambda: datetime(2026, 6, 13, 12, 0, 0).astimezone()
        candidate_id = "generated.crypto_research.range_breakout.range_breakout_atr_expansion.4Hour.v1"
        candidate = {
            "base_strategy_id": "crypto_research.range_breakout",
            "profile_id": "range_breakout_atr_expansion",
            "timeframe": "4Hour",
            "generated_candidate_metadata": {"candidate_id": candidate_id},
        }

        failure = runner._persist_generated_replay_prep_stop(
            autopilot_report={
                "stop_reason": "stopped_because_replay_prep_did_not_unlock_candidate",
                "step_log": [
                    {
                        "candidate": "crypto_research.range_breakout/range_breakout_atr_expansion/4Hour",
                        "command": (
                            ".venv-mac/bin/python main.py --run-strategy-variant-research "
                            "--base-strategy crypto_research.range_breakout "
                            "--profile-id range_breakout_atr_expansion --timeframe 4Hour"
                        ),
                        "primary_flag": "--run-strategy-variant-research",
                        "generated_candidate_id": candidate_id,
                        "generated_candidate_failure_status": "failed_replay_prep",
                        "generated_candidate_failure_category": "missing_data",
                        "generated_candidate_failure_reason": "no_bars_for_timeframe",
                        "evidence_id": "research-autopilot:1:abc",
                    }
                ],
            },
            final_planner={"next_actionable_research_candidate": candidate},
        )

        self.assertEqual(failure["candidate_id"], candidate_id)
        self.assertEqual(failure["failure_category"], "missing_data")
        self.assertEqual(failure["failure_reason"], "no_bars_for_timeframe")
        self.assertEqual(failure["replay_command_ran"], "yes")
        self.assertEqual(len(ledger.status_updates), 1)
        self.assertEqual(ledger.status_updates[0]["variant_id"], candidate_id)
        self.assertEqual(ledger.status_updates[0]["evaluation_status"], "rejected_generated_idea")

    def test_autopilot_round_merge_deduplicates_same_evidence_step(self) -> None:
        runner = ResearchGodCycleRunner.__new__(ResearchGodCycleRunner)
        step = {
            "candidate": "crypto_research.range_breakout/range_breakout_atr_expansion/4Hour",
            "command": ".venv-mac/bin/python main.py --run-strategy-variant-research",
            "primary_flag": "--run-strategy-variant-research",
            "evidence_id": "research-autopilot:1:abc",
            "result_status": "executed_research_only",
        }

        merged = runner._merge_autopilot_reports(
            [
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "step_log": [dict(step)],
                },
                {
                    "research_autopilot_status": "stopped",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "step_log": [dict(step)],
                },
            ]
        )

        self.assertEqual(len(merged["step_log"]), 1)
        self.assertEqual(merged["steps_run"], 1)

    def test_main_cli_invokes_research_god_cycle_runner(self) -> None:
        original_runner = main_module.ResearchGodCycleRunner
        calls: list[dict[str, object]] = []

        class _CliRunner:
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self, **kwargs):
                calls.append(dict(kwargs))
                return {
                    "final_verdict": "No Candidate Found",
                    "paper_candidate_found": "no",
                    "manual_approval_needed": "no",
                    "strategy_pool_exhausted": "no",
                    "blocker_or_error": "no",
                    "steps_run": 0,
                    "stop_reason": "dry_run_planned",
                    "best_candidate": {},
                    "strategies_tested": [],
                    "rejected_or_exhausted_candidates": [],
                    "under_tested_candidates": [],
                    "new_strategy_ideas": {},
                    "safety_status": {},
                    "next_action_sentence": "No Gary action required.",
                    "safety_statement": "Research-only.",
                }

            def render(self, *, report):
                return f"final_verdict={report['final_verdict']}"

        main_module.ResearchGodCycleRunner = _CliRunner
        sys.argv = [
            "main.py",
            "--research-god-cycle",
            "--max-steps",
            "7",
            "--max-runtime-minutes",
            "9",
            "--idea-batch-size",
            "4",
            "--max-generated-ideas",
            "11",
            "--dry-run",
            "--no-notify",
        ]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.ResearchGodCycleRunner = original_runner

        self.assertEqual(calls[0]["max_steps"], 7)
        self.assertEqual(calls[0]["max_runtime_minutes"], 9)
        self.assertEqual(calls[0]["idea_batch_size"], 4)
        self.assertEqual(calls[0]["max_generated_ideas"], 11)
        self.assertTrue(calls[0]["dry_run"])
        self.assertTrue(calls[0]["no_notify"])
        self.assertIn("final_verdict=No Candidate Found", stdout.getvalue())

    def test_main_cli_suppresses_god_cycle_notify_when_config_disabled(self) -> None:
        original_runner = main_module.ResearchGodCycleRunner
        original_load_config = main_module.load_runtime_config
        calls: list[dict[str, object]] = []

        class _CliRunner:
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self, **kwargs):
                calls.append(dict(kwargs))
                return {
                    "final_verdict": "No Candidate Found",
                    "paper_candidate_found": "no",
                    "manual_approval_needed": "no",
                    "strategy_pool_exhausted": "no",
                    "blocker_or_error": "no",
                    "steps_run": 0,
                    "stop_reason": "dry_run_planned",
                    "best_candidate": {},
                    "strategies_tested": [],
                    "rejected_or_exhausted_candidates": [],
                    "under_tested_candidates": [],
                    "new_strategy_ideas": {},
                    "safety_status": {},
                    "next_action_sentence": "No Gary action required.",
                    "safety_statement": "Research-only.",
                }

            def render(self, *, report):
                return f"final_verdict={report['final_verdict']}"

        main_module.ResearchGodCycleRunner = _CliRunner
        main_module.load_runtime_config = lambda: SimpleNamespace(
            research_god_cycle_notify_enabled=False
        )
        sys.argv = ["main.py", "--research-god-cycle", "--dry-run"]
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.ResearchGodCycleRunner = original_runner
            main_module.load_runtime_config = original_load_config

        self.assertTrue(calls[0]["no_notify"])
        self.assertIn("final_verdict=No Candidate Found", stdout.getvalue())

    def test_heartbeat_uses_same_research_god_cycle_runner(self) -> None:
        original_research_runner = autonomous_learning_module.ResearchCycleRunner
        original_variant_runner = autonomous_learning_module.VariantResearchCycleRunner
        original_god_runner = autonomous_learning_module.ResearchGodCycleRunner
        original_discover = autonomous_learning_module._discover_strategy_profiles
        god_calls: list[dict[str, object]] = []

        class _ResearchRunner:
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self):
                return SimpleNamespace(
                    tick_id="researchcycle-god",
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
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self, **_kwargs):
                return {
                    "promotion_happened": "no",
                    "paper_execution_has_enabled_exact_variant_available": "no",
                }

        class _GodRunner:
            def __init__(self, **_kwargs) -> None:
                pass

            def run(self, **kwargs):
                god_calls.append(dict(kwargs))
                return {
                    "research_god_cycle_status": "completed",
                    "final_verdict": "No Candidate Found",
                    "steps_run": 1,
                    "stop_reason": "no_alternative_candidate",
                    "report_artifact_path": "/tmp/research-god-cycle.md",
                    "new_strategy_ideas": {
                        "generated_candidates_created_count": 3,
                        "generated_candidates_replayed_count": 2,
                    },
                }

        autonomous_learning_module.ResearchCycleRunner = _ResearchRunner
        autonomous_learning_module.VariantResearchCycleRunner = _VariantRunner
        autonomous_learning_module.ResearchGodCycleRunner = _GodRunner
        autonomous_learning_module._discover_strategy_profiles = lambda **_kwargs: []
        try:
            context = TickContext(
                tick_id="tick-god",
                started_at=datetime.now().astimezone(),
                config=SimpleNamespace(
                    research_cycle_enabled=True,
                    autonomous_runtime_phase_max_iterations=4,
                    forced_one_shot_research_max_runtime_seconds=600,
                ),
                usage_ledger=SimpleNamespace(
                    latest_real_heartbeat_research_cycle_summary=lambda: {},
                ),
                state={},
            )
            result = run_autonomous_learning_cycle(context)
        finally:
            autonomous_learning_module.ResearchCycleRunner = original_research_runner
            autonomous_learning_module.VariantResearchCycleRunner = original_variant_runner
            autonomous_learning_module.ResearchGodCycleRunner = original_god_runner
            autonomous_learning_module._discover_strategy_profiles = original_discover

        self.assertEqual(god_calls[0]["max_steps"], 4)
        self.assertTrue(god_calls[0]["automatic"])
        self.assertEqual(result["research_god_cycle_status"], "completed")
        self.assertEqual(result["scheduled_research_action_type"], "research_cycle_variant_research_god_cycle")
        self.assertEqual(result["scheduled_generated_candidates_count"], 3)
        self.assertEqual(result["scheduled_generated_candidates_replayed_count"], 2)
        self.assertEqual(
            context.state["heartbeat"]["autonomous_learning"]["research_god_cycle_steps_run"],
            1,
        )

    def _autopilot_report(self) -> dict[str, object]:
        return {
            "research_autopilot_status": "stopped",
            "steps_run": 0,
            "stop_reason": "no_alternative_candidate",
            "last_result_status": "not_run",
            "paper_candidate_status": "blocked",
            "paper_trading_allowed": "no",
            "step_log": [],
        }

    def _config(self) -> SimpleNamespace:
        return SimpleNamespace(
            smtp_host="smtp.example.test",
            smtp_port=465,
            smtp_user="",
            smtp_pass="",
            smtp_from="centaur@example.test",
            smtp_to=("gary@example.test",),
            smtp_use_ssl=True,
            smtp_timeout_seconds=1,
            slack_webhook_url="https://hooks.slack.test/example",
            slack_request_timeout_seconds=1,
        )


if __name__ == "__main__":
    unittest.main()
