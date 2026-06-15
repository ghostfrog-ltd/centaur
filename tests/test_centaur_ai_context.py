from __future__ import annotations

from io import StringIO
import contextlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import main as main_module
from app.framework.reporting.centaur_ai_context import CentaurAIContextReport
from app.framework.runtime.settings import load_runtime_config


class _StubLedger:
    backend = "stub"
    backend_detail = "stub:read_only"

    def __init__(self) -> None:
        self.mutations: list[str] = []

    def list_recent_tick_runs(self, *, limit: int = 24):
        return []

    def list_research_cycle_decisions(self, *, cycle_id: str | None = None, limit: int = 200):
        return []

    def list_latest_research_cycle_decisions(self):
        return []

    def summarize_historical_bar_coverage(self, **kwargs):
        return []

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str):
        return None

    def list_strategy_promotions(self):
        return []

    def list_strategy_variant_definitions(self, *, base_strategy_id: str = "", profile_id: str = "", timeframe: str = ""):
        rows = [
            {
                "variant_id": "snap-generated-1",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_001",
                "timeframe": "15Min",
                "created_by": "research_expansion_planner",
                "generation_reason": "generated_candidate",
                "enabled": 0,
                "evaluation_status": "pending",
                "asset_class": "equity",
                "params_json": {
                    "stop_loss_pct": 0.01,
                    "target_multiple": 1.8,
                    "holding_window_minutes": 60,
                },
            }
        ]
        if base_strategy_id:
            rows = [row for row in rows if row["base_strategy_id"] == base_strategy_id]
        if profile_id:
            rows = [row for row in rows if row["profile_id"] == profile_id]
        if timeframe:
            rows = [row for row in rows if row["timeframe"] == timeframe]
        return [dict(row) for row in rows]

    def list_strategy_variant_evaluations(self, *, limit: int = 500, **kwargs):
        return [
            {
                "variant_id": "snap-generated-1",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_001",
                "timeframe": "15Min",
                "sample_size": 64,
                "net_return_after_costs": 0.12,
                "win_rate": 0.58,
                "target_hit_count": 30,
                "stop_hit_count": 20,
                "time_exit_count": 14,
                "recommended_status": "paper_candidate_requires_manual_approval",
                "raw_json": {"diagnostics": {"candidate_id": "generated-1"}},
            }
        ][:limit]

    def list_recent_execution_lane_trade_orders(self, *, limit: int = 5):
        return []

    def list_recent_shadow_trade_proposals(self, *, limit: int = 5):
        return [
            {
                "proposal_id": "proposal-1",
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_001",
                "symbol": "AAPL",
                "asset_class": "equity",
                "status": "active",
                "target_price": 101.8,
                "target_return_pct": 1.8,
                "stop_loss_price": 99.0,
                "holding_window_minutes": 60,
            }
        ][:limit]

    def list_recent_execution_router_intents(self, *, limit: int = 20):
        return []

    def record_paper_trade_orders(self, *args, **kwargs):
        self.mutations.append("record_paper_trade_orders")
        raise AssertionError("report must not record orders")

    def record_shadow_trade_proposals(self, *args, **kwargs):
        self.mutations.append("record_shadow_trade_proposals")
        raise AssertionError("report must not record proposals")

    def record_execution_router_intent(self, *args, **kwargs):
        self.mutations.append("record_execution_router_intent")
        raise AssertionError("report must not record router intents")

    def approve_strategy_for_paper(self, *args, **kwargs):
        self.mutations.append("approve_strategy_for_paper")
        raise AssertionError("report must not approve paper")

    def reject_strategy_promotion(self, *args, **kwargs):
        self.mutations.append("reject_strategy_promotion")
        raise AssertionError("report must not reject promotions")

    def record_strategy_promotion_evaluation(self, *args, **kwargs):
        self.mutations.append("record_strategy_promotion_evaluation")
        raise AssertionError("report must not record promotion evaluations")

    def set_strategy_variant_enabled(self, *args, **kwargs):
        self.mutations.append("set_strategy_variant_enabled")
        raise AssertionError("report must not enable variants")

    def enable_only_strategy_variant(self, *args, **kwargs):
        self.mutations.append("enable_only_strategy_variant")
        raise AssertionError("report must not enable variants")


class _UnknownTradeRuleLedger(_StubLedger):
    def list_strategy_variant_definitions(self, *, base_strategy_id: str = "", profile_id: str = "", timeframe: str = ""):
        return []

    def list_strategy_variant_evaluations(self, *, limit: int = 500, **kwargs):
        return []

    def list_recent_shadow_trade_proposals(self, *, limit: int = 5):
        return []


class _MixedPipelineLedger(_StubLedger):
    def list_recent_tick_runs(self, *, limit: int = 24):
        return [
            {
                "tick_id": "replay-newer",
                "status": "ok",
                "started_at": "2026-06-14T10:01:00+00:00",
                "state_snapshot_json": {
                    "run": {"pipeline": "historical_replay", "tick_id": "replay-newer"},
                    "metadata": {"command_source": "manual"},
                },
            },
            {
                "tick_id": "heartbeat-older",
                "status": "ok",
                "started_at": "2026-06-14T10:00:00+00:00",
                "state_snapshot_json": {
                    "run": {"pipeline": "heartbeat", "tick_id": "heartbeat-older"},
                    "metadata": {"command_source": "heartbeat-service"},
                },
            },
        ][:limit]


class CentaurAIContextReportTests(unittest.TestCase):
    def test_cli_command_is_registered(self) -> None:
        original_argv = sys.argv
        sys.argv = ["main.py", "--centaur-ai-context"]
        try:
            args = main_module.parse_args()
        finally:
            sys.argv = original_argv

        self.assertTrue(args.centaur_ai_context)
        self.assertEqual(args.lane, "current")

    def test_cli_lane_argument_is_registered(self) -> None:
        original_argv = sys.argv
        sys.argv = ["main.py", "--centaur-ai-context", "--lane", "live"]
        try:
            args = main_module.parse_args()
        finally:
            sys.argv = original_argv

        self.assertTrue(args.centaur_ai_context)
        self.assertEqual(args.lane, "live")

    def test_main_dispatch_writes_context_report(self) -> None:
        original_reporter = main_module.CentaurAIContextReport
        original_argv = sys.argv
        calls: list[str] = []

        class _Reporter:
            def __init__(self, *, lane: str = "current"):
                calls.append(f"lane={lane}")

            def write_latest(self):
                calls.append("write_latest")
                return {
                    "status": "ok",
                    "markdown_path": "/tmp/centaur.md",
                    "json_path": "/tmp/centaur.json",
                    "generated_at": "2026-06-14T00:00:00+00:00",
                    "selected_lane": "paper",
                    "primary_explained_lane": "paper",
                }

        sys.argv = ["main.py", "--centaur-ai-context", "--lane", "paper"]
        main_module.CentaurAIContextReport = _Reporter
        stdout = StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                main_module.main()
        finally:
            main_module.CentaurAIContextReport = original_reporter
            sys.argv = original_argv

        self.assertEqual(calls, ["lane=paper", "write_latest"])
        self.assertIn("markdown_path=/tmp/centaur.md", stdout.getvalue())
        self.assertIn("selected_lane=paper", stdout.getvalue())

    def test_markdown_and_json_files_are_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = CentaurAIContextReport(
                config=load_runtime_config(),
                usage_ledger=_StubLedger(),
                report_dir=Path(tmp),
            ).write_latest()

            markdown_path = Path(result["markdown_path"])
            json_path = Path(result["json_path"])
            self.assertTrue(markdown_path.exists())
            self.assertTrue(json_path.exists())
            parsed = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["title"], "Centaur AI Context")
            self.assertEqual(parsed["selected_lane"], "current")
            self.assertIn("primary_explained_lane", parsed)
            self.assertIn("# Centaur AI Context", markdown_path.read_text(encoding="utf-8"))

    def test_report_includes_required_major_sections(self) -> None:
        report = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        ).build_report()
        markdown = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        ).render_markdown(report)

        for title in CentaurAIContextReport.REQUIRED_SECTION_TITLES:
            self.assertIn(f"## {title}", markdown)

    def test_operating_model_sections_render_runtime_flows(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        for heading in (
            "## Current Operating Model Summary",
            "## Heartbeat Tick Flow",
            "## Research Flow",
            "## Strategy/Candidate/Proposal Flow",
            "## Paper Execution Flow",
            "## Live Execution Flow",
            "## Position Exit Flow",
            "## Market Close / Overnight Behaviour",
        ):
            self.assertIn(heading, markdown)

        self.assertIn("order=29 | name=risk.cfo", markdown)
        self.assertIn("order=30 | name=execution.paper", markdown)
        self.assertIn("behaviour=paper_cfo_approval", markdown)
        self.assertIn("lane_detail_level: summary_only", markdown)
        self.assertIn("behaviour=paper_position_exit_management", markdown)

    def test_heartbeat_flow_filters_latest_heartbeat_tick(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_MixedPipelineLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        heartbeat = report["sections"]["heartbeat_tick_flow"]["latest_heartbeat_tick"]

        self.assertEqual(heartbeat["tick_id"], "heartbeat-older")
        self.assertEqual(heartbeat["pipeline"], "heartbeat")
        heartbeat_section = markdown.split("## Heartbeat Tick Flow", 1)[1].split(
            "## Research Flow",
            1,
        )[0]
        self.assertIn("latest_heartbeat_tick", heartbeat_section)
        self.assertNotIn("historical_replay", heartbeat_section)

    def test_research_commands_are_research_only_not_paper_related(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )

        for command in (
            "--research-autopilot",
            "--research-cycle",
            "--research-god-cycle",
            "--research-profile-branch",
        ):
            self.assertEqual(
                reporter._command_category(  # noqa: SLF001
                    command,
                    "Run a research-only flow that may mention paper candidates but does not approve or trade.",
                ),
                "research-only",
            )

    def test_operating_model_renders_config_state_stores_and_unknowns(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_UnknownTradeRuleLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        self.assertIn("## Runtime Env / Config Snapshot", markdown)
        self.assertIn("PAPER_EXECUTION_ENABLED", markdown)
        self.assertIn("PAPER_EXECUTION_PROFIT_CAPTURE_PCT", markdown)
        self.assertIn("## Authoritative State Stores", markdown)
        self.assertIn("store=strategy_variant_definitions", markdown)
        self.assertIn("## Current Effective State", markdown)
        self.assertIn("paper_approval_status", markdown)
        self.assertIn("## Known Unknowns", markdown)
        self.assertIn("not_ready_trade_rules_unknown", markdown)
        self.assertIn("## Do Not Guess Instructions", markdown)

    def test_default_current_lane_selects_paper_when_live_blocked(self) -> None:
        config = load_runtime_config()
        reporter = CentaurAIContextReport(
            config=config,
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        self.assertEqual(report["selected_lane"], "current")
        self.assertEqual(report["available_lanes"], ["current", "paper", "live", "both"])
        self.assertIn("selected_lane: current", markdown)
        self.assertIn("centaur_mode:", markdown)
        self.assertIn("lane_note:", markdown)
        if config.paper_execution_enabled and (
            not config.live_execution_enabled or config.live_execution_kill_switch
        ):
            self.assertEqual(report["primary_explained_lane"], "paper")
            self.assertIn("paper_execution_enabled=true", report["lane_selection_reason"])
            self.assertIn("live_execution_enabled=", report["lane_selection_reason"])
            self.assertIn("live_execution_kill_switch=", report["lane_selection_reason"])

    def test_lane_paper_includes_paper_values_and_only_live_summary(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
            lane="paper",
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        self.assertEqual(report["selected_lane"], "paper")
        self.assertEqual(report["primary_explained_lane"], "paper")
        self.assertIn("PAPER_EXECUTION_ENABLED", markdown)
        self.assertIn("PAPER_EXECUTION_PROFIT_CAPTURE_PCT", markdown)
        self.assertIn("PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT", markdown)
        self.assertIn("SHADOW_STOP_LOSS_PCT", markdown)
        self.assertIn("live_safety_summary", markdown)
        runtime_section = markdown.split("## Runtime Env / Config Snapshot", 1)[1].split(
            "## Authoritative State Stores",
            1,
        )[0]
        self.assertNotIn("LIVE_EXECUTION_PROFIT_CAPTURE_PCT", runtime_section)
        self.assertNotIn("LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT", runtime_section)
        self.assertIn("paper_runtime_execution_contract", markdown)
        self.assertNotIn("live_runtime_execution_contract", markdown)

    def test_lane_live_includes_live_values_and_live_contract(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
            lane="live",
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        self.assertEqual(report["selected_lane"], "live")
        self.assertEqual(report["primary_explained_lane"], "live")
        self.assertIn("LIVE_EXECUTION_ENABLED", markdown)
        self.assertIn("LIVE_EXECUTION_PROFIT_CAPTURE_PCT", markdown)
        self.assertIn("LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT", markdown)
        self.assertIn("live_does_not_inherit_paper_approval", markdown)
        self.assertIn("paper_runtime_execution_contract", markdown)
        self.assertIn("live_runtime_execution_contract", markdown)

    def test_lane_both_includes_paper_and_live_side_by_side(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
            lane="both",
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)

        self.assertEqual(report["selected_lane"], "both")
        self.assertEqual(report["primary_explained_lane"], "both")
        self.assertIn("PAPER_EXECUTION_PROFIT_CAPTURE_PCT", markdown)
        self.assertIn("LIVE_EXECUTION_PROFIT_CAPTURE_PCT", markdown)
        self.assertIn("paper_runtime_execution_contract", markdown)
        self.assertIn("live_runtime_execution_contract", markdown)

    def test_secrets_are_redacted_from_lane_reports(self) -> None:
        config = load_runtime_config()
        markdown = CentaurAIContextReport(
            config=config,
            usage_ledger=_StubLedger(),
            lane="both",
        ).render_markdown(
            CentaurAIContextReport(
                config=config,
                usage_ledger=_StubLedger(),
                lane="both",
            ).build_report()
        )

        self.assertIn("redacted_", markdown)
        for attr in (
            "alpaca_api_key",
            "alpaca_live_api_key",
            "gemini_api_key",
            "trading212_paper_api_key",
            "trading212_paper_api_secret",
            "trading212_live_api_key",
            "trading212_live_api_secret",
        ):
            value = str(getattr(config, attr, "") or "")
            if value:
                self.assertNotIn(value, markdown)

    def test_paper_and_live_status_are_explicit(self) -> None:
        report = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        ).build_report()
        db_state = report["sections"]["current_research_state_from_database"]
        safety = report["sections"]["safety_model"]

        self.assertIn("paper_runtime_allowed", db_state)
        self.assertIn("paper_trading_allowed", db_state)
        self.assertIn("live_runtime_allowed", db_state)
        self.assertIn("live_trading_allowed", db_state)
        self.assertIn("paper_runtime_allowed", safety)
        self.assertIn("paper_trading_allowed", safety)
        self.assertIn("live_runtime_allowed", safety)
        self.assertIn("live_trading_allowed", safety)
        self.assertNotEqual(db_state["paper_runtime_allowed"], "")
        self.assertNotEqual(db_state["paper_trading_allowed"], "")
        self.assertNotEqual(db_state["live_runtime_allowed"], "")
        self.assertNotEqual(db_state["live_trading_allowed"], "")

    def test_unknown_db_state_is_handled_gracefully(self) -> None:
        report = CentaurAIContextReport(
            config=load_runtime_config(),
            ledger_factory=lambda: (_ for _ in ()).throw(RuntimeError("db offline")),
        ).build_report()
        db_state = report["sections"]["current_research_state_from_database"]

        self.assertEqual(db_state["db_available"], "no")
        self.assertIn("db offline", db_state["db_error"])
        self.assertEqual(db_state["paper_runtime_allowed"], "unknown")
        self.assertEqual(db_state["paper_trading_allowed"], "unknown")
        self.assertEqual(db_state["live_runtime_allowed"], "unknown")
        self.assertEqual(db_state["live_trading_allowed"], "unknown")

    def test_unknown_db_state_does_not_crash_proposal_lifecycle_section(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            ledger_factory=lambda: (_ for _ in ()).throw(RuntimeError("db offline")),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        lifecycle = report["sections"]["proposal_lifecycle_execution_gate_map"]
        diagnostics = lifecycle["current_proposal_order_diagnostics"]

        self.assertIn("## Proposal Lifecycle / Execution Gate Map", markdown)
        self.assertEqual(diagnostics["db_available"], "no")
        self.assertEqual(diagnostics["recent_proposals_count"], "unknown_db_unavailable")
        self.assertEqual(diagnostics["recent_paper_order_attempts"], "unknown_db_unavailable")

    def test_no_paper_live_or_trading_side_effects_occur(self) -> None:
        ledger = _StubLedger()

        CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=ledger,
        ).build_report()

        self.assertEqual(ledger.mutations, [])

    def test_proposal_lifecycle_renders_creation_source_and_paper_gates(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        lifecycle = report["sections"]["proposal_lifecycle_execution_gate_map"]
        creation_sources = [
            item["source"]
            for item in lifecycle["proposal_creation_path"]
        ]
        paper_gate_names = {
            item["gate_name"]
            for item in lifecycle["paper_execution_gate_map"]
        }

        self.assertIn("## Proposal Lifecycle / Execution Gate Map", markdown)
        self.assertTrue(any("build_shadow_proposals" in source for source in creation_sources))
        self.assertGreaterEqual(len(lifecycle["paper_execution_gate_map"]), 1)
        self.assertIn("manual_paper_approval_required", paper_gate_names)
        self.assertIn("exact_enabled_variant_required", paper_gate_names)
        self.assertIn("gate=manual_paper_approval_required", markdown)
        self.assertIn("gate=exact_enabled_variant_required", markdown)

    def test_trade_rules_section_renders_candidate_values(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        section = report["sections"]["trade_rules_entry_exit_contract"]
        values = section["current_paper_candidate_values"]

        self.assertIn("## Trade Rules / Entry and Exit Contract", markdown)
        for key in (
            "strategy_id",
            "profile_id",
            "timeframe",
            "variant_id",
            "target",
            "target_multiple",
            "target_pct",
            "stop_loss_pct",
            "holding_window_minutes",
            "asset_class",
        ):
            self.assertIn(key, values)
            self.assertNotEqual(values[key], "")

    def test_trade_rules_render_market_close_and_same_bar_policy(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        section = report["sections"]["trade_rules_entry_exit_contract"]
        overnight = section["market_close_overnight_risk"]
        same_bar = section["same_bar_target_stop_ambiguity"]

        self.assertIn("market_close_exit_enabled", markdown)
        self.assertIn("overnight_allowed", markdown)
        self.assertIn("### Market Close / Overnight Risk", markdown)
        self.assertIn("### Same-Bar Target/Stop Ambiguity", markdown)
        self.assertIn("are_equity_positions_force_closed_before_market_close", overnight)
        self.assertIn("if_bar_touches_both_target_and_stop", same_bar)
        self.assertNotEqual(overnight["are_equity_positions_force_closed_before_market_close"], "")
        self.assertNotEqual(same_bar["if_bar_touches_both_target_and_stop"], "")

    def test_current_candidate_trade_rules_render_exact_contract_values(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        section = report["sections"]["current_candidate_trade_rules"]
        fields = section["fields"]

        self.assertEqual(section["readiness"], "trade_rules_known_review_still_required")
        self.assertEqual(fields["strategy_id"]["value"], "mean_reversion.snapback")
        self.assertEqual(fields["asset_class"]["value"], "equity")
        self.assertEqual(fields["stop_loss_pct"]["value"], 0.01)
        self.assertEqual(fields["target_multiple"]["value"], 1.8)
        self.assertEqual(
            fields["target_pct_or_effective_target_rule"]["value"]["target_pct"],
            0.018,
        )
        self.assertEqual(fields["holding_window_minutes"]["value"], 60)
        self.assertEqual(fields["max_hold_minutes"]["value"], 60)
        self.assertEqual(fields["time_exit_policy"]["value"], "time_exit")
        self.assertEqual(
            fields["paper_profit_capture_pct"]["value"],
            "none_exact_replay_target_is_authoritative",
        )
        self.assertIn("## Current Candidate Trade Rules", markdown)
        self.assertIn("stop_loss_pct: 0.01", markdown)
        self.assertIn("target_pct_or_effective_target_rule", markdown)

    def test_trade_rules_unknowns_block_paper_approval_readiness(self) -> None:
        report = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_UnknownTradeRuleLedger(),
        ).build_report()
        section = report["sections"]["trade_rules_entry_exit_contract"]

        self.assertEqual(
            section["paper_approval_readiness"],
            "not_ready_trade_rules_unknown",
        )
        self.assertEqual(
            section["ai_advice_readiness"],
            "not_ready_trade_rules_unknown",
        )
        self.assertIn(
            "profit_target_rule_current_candidate_value",
            section["paper_approval_readiness_reasons"],
        )

    def test_fresh_chat_summary_separates_runtime_from_ai_readiness(self) -> None:
        reporter = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_UnknownTradeRuleLedger(),
        )
        report = reporter.build_report()
        markdown = reporter.render_markdown(report)
        summary = report["fresh_chat_summary"]

        self.assertIn("fresh_chat_summary", report)
        self.assertEqual(report["sections"]["fresh_chat_summary"], summary)
        self.assertIn("paper_runtime_allowed", summary)
        self.assertIn("ai_advice_readiness", summary)
        self.assertIn("broker_paper_orders_created_recently", summary)
        self.assertEqual(summary["ai_advice_readiness"], "not_ready_trade_rules_unknown")
        self.assertIn("## Fresh Chat Summary", markdown)
        self.assertLess(
            markdown.index("## Fresh Chat Summary"),
            markdown.index("## Prime Directive / Product Goal"),
        )
        self.assertIn("paper_runtime_allowed:", markdown)
        self.assertIn("current_candidate_trade_rule_readiness:", markdown)
        self.assertIn(".venv-mac/bin/python main.py --candidate-paper-readiness", markdown)
        self.assertIn(
            "CENTAUR_MODE=live does not mean live trading is allowed. Live requires independent live approval, live_execution_enabled=true, kill switch off, and live guard pass.",
            markdown,
        )

    def test_promotion_gate_is_rendered_with_threshold_and_source(self) -> None:
        report = CentaurAIContextReport(
            config=load_runtime_config(),
            usage_ledger=_StubLedger(),
        ).build_report()
        gates = report["sections"]["current_promotion_gates"]["gates"]
        sample_gate = next(item for item in gates if item["gate_name"] == "minimum_sample_size")

        self.assertIsInstance(sample_gate["threshold"], int)
        self.assertGreaterEqual(sample_gate["threshold"], 1)
        self.assertIn("variant_research_cycle.py", sample_gate["source"])


if __name__ == "__main__":
    unittest.main()
