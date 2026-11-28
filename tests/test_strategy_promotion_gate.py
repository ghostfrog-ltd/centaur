from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest

from app.heartbeat import support
from app.framework.runtime.models import TickContext


class _FakeUsageLedger:
    def __init__(
        self,
        promotion: dict[str, object] | None = None,
        *,
        fitness_summary: dict[str, object] | None = None,
        variant_definitions: list[dict[str, object]] | None = None,
        variant_evaluations: list[dict[str, object]] | None = None,
    ) -> None:
        self._promotion = promotion
        self._orders: list[dict[str, object]] = []
        self.recorded_evaluations: list[dict[str, object]] = []
        self.approval_calls: list[dict[str, object]] = []
        self.resolve_calls: list[dict[str, object]] = []
        self.enable_only_calls: list[str] = []
        self._fitness_summary = fitness_summary
        self._variant_definitions = variant_definitions
        self._variant_evaluations = variant_evaluations or []

    def get_strategy_promotion(self, *, strategy_id: str, profile_id: str) -> dict[str, object] | None:
        if not self._promotion:
            return None
        if (
            self._promotion.get("strategy_id") == strategy_id
            and self._promotion.get("profile_id") == profile_id
        ):
            return self._promotion
        return None

    def list_recent_paper_trade_orders(self, *, limit: int = 250) -> list[dict[str, object]]:
        return list(self._orders[:limit])

    def list_strategy_variant_definitions(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
    ) -> list[dict[str, object]]:
        rows = self._variant_definitions or [
            {
                "variant_id": "enabled-variant",
                "base_strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "timeframe": "15Min",
                "enabled": True,
                "params_json": {
                    "stop_loss_pct": 0.01,
                    "target_multiple": 2.0,
                    "holding_window_minutes": 60,
                },
            }
        ]
        if base_strategy_id:
            rows = [item for item in rows if str(item.get("base_strategy_id", "")) == base_strategy_id]
        if profile_id:
            rows = [item for item in rows if str(item.get("profile_id", "")) == profile_id]
        if timeframe:
            rows = [item for item in rows if str(item.get("timeframe", "")) == timeframe]
        return [dict(item) for item in rows]

    def list_strategy_variant_evaluations(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        variant_id: str = "",
        limit: int = 1000,
        report_type: str = "",
    ) -> list[dict[str, object]]:
        rows = list(self._variant_evaluations)
        if base_strategy_id:
            rows = [item for item in rows if str(item.get("base_strategy_id", "")) == base_strategy_id]
        if profile_id:
            rows = [item for item in rows if str(item.get("profile_id", "")) == profile_id]
        if timeframe:
            rows = [item for item in rows if str(item.get("timeframe", "")) == timeframe]
        if variant_id:
            rows = [item for item in rows if str(item.get("variant_id", "")) == variant_id]
        rows = rows[:limit]
        if report_type:
            rows = [item for item in rows if dict(item.get("raw_json", {}) or {}).get("report_type") == report_type]
        return [dict(item) for item in rows]

    def record_strategy_promotion_evaluation(self, **kwargs: object) -> None:
        self.recorded_evaluations.append(dict(kwargs))

    def approve_strategy_for_paper(self, **kwargs: object) -> None:
        self.approval_calls.append(dict(kwargs))
        self._promotion = {
            "strategy_id": str(kwargs.get("strategy_id", "")),
            "profile_id": str(kwargs.get("profile_id", "")),
            "stage": "paper_approved",
            "paper_approved": 1,
            "live_approved": 0,
            "paper_execution_profile": 1,
            "research_only_profile": 1 if kwargs.get("research_only_profile") else 0,
            "max_paper_notional_usd": float(kwargs.get("max_paper_notional_usd", 0.0) or 0.0),
            "max_open_trades": int(kwargs.get("max_open_trades", 0) or 0),
            "cooldown_minutes": int(kwargs.get("cooldown_minutes", 0) or 0),
            "rejected": 0,
            "data_integrity_json": {
                "manual_promotion_approval": dict(kwargs.get("exact_variant_approval", {}) or {})
            },
        }

    def resolve_attention_alerts_for_approval_request(self, **kwargs: object) -> None:
        self.resolve_calls.append(dict(kwargs))

    def reject_strategy_promotion(self, **kwargs: object) -> None:
        self._promotion = {
            "strategy_id": str(kwargs.get("strategy_id", "")),
            "profile_id": str(kwargs.get("profile_id", "")),
            "stage": "rejected",
            "paper_approved": 0,
            "live_approved": 0,
            "rejected": 1,
            "rejection_reason": str(kwargs.get("reason", "")),
        }

    def enable_only_strategy_variant(self, *, variant_id: str) -> None:
        self.enable_only_calls.append(str(variant_id))
        target = ""
        for row in self._variant_definitions:
            if str(row.get("variant_id", "")) == str(variant_id):
                target = (
                    f"{row.get('base_strategy_id', '')}/"
                    f"{row.get('profile_id', '')}/"
                    f"{row.get('timeframe', '')}"
                )
                break
        for row in self._variant_definitions:
            identity = (
                f"{row.get('base_strategy_id', '')}/"
                f"{row.get('profile_id', '')}/"
                f"{row.get('timeframe', '')}"
            )
            if identity == target:
                row["enabled"] = str(row.get("variant_id", "")) == str(variant_id)

    def get_latest_strategy_fitness_summary(self, *, strategy_id: str, profile_id: str):
        _ = (strategy_id, profile_id)
        return self._fitness_summary if self._fitness_summary is not None else {
            "composite_fitness_score": 0.75,
            "avg_realized_return_pct": 0.22,
            "win_rate": 0.63,
            "evaluated_proposals": 12,
            "avg_max_adverse_excursion_pct": -0.08,
            "checkpoint_code": "paper_sim_ok",
            "captured_at": datetime.now().astimezone(),
        }


class StrategyPromotionGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original_get_execution_adapter = support.get_execution_adapter

        class _FakeAdapter:
            def validate_entry_constraints(self, **_kwargs):
                return None

            def build_entry_order_request(self, **_kwargs):
                return {"symbol": "AAPL", "side": "buy"}

        support.get_execution_adapter = lambda *_args, **_kwargs: _FakeAdapter()

    def tearDown(self) -> None:
        support.get_execution_adapter = self._original_get_execution_adapter

    def test_record_research_evidence_preserves_internal_safe_stage(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        ledger = _FakeUsageLedger()
        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=False,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter.record_research_evidence(
            strategy_id="crypto_pullback.downside_continuation_watch",
            profile_id="downside_continuation_watch",
            recommendation="paper_sim_candidate",
            blocker_reasons=[],
            replay_summary={"classification": "paper_sim_candidate"},
            paper_sim_summary={"sample_size": 0},
            data_integrity={"status": "pass", "failure_reasons": []},
            research_only_profile=True,
        )

        self.assertEqual(ledger.recorded_evaluations[-1]["stage"], "paper_sim_candidate")

    def test_evaluate_marks_paper_removal_candidate_without_auto_unapproving(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        ledger = _FakeUsageLedger(
            {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "stage": "paper_approved",
                "paper_approved": 1,
                "live_approved": 0,
                "paper_execution_profile": 1,
                "research_only_profile": 0,
                "max_paper_notional_usd": 10.0,
                "max_open_trades": 1,
                "cooldown_minutes": 30,
                "rejected": 0,
            }
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=False,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            parameters={},
        )
        reporter._latest_research_entry = lambda **_kwargs: {
            "classification": "research_only",
            "promotion_recommendation": "research_only",
            "net_performance_pct": 0.0,
            "net_win_rate": 0.0,
            "proposal_count": 3,
            "replay_windows_with_data": 1,
            "replay_windows_required": 4,
        }
        reporter._diagnostic_strategy = lambda **_kwargs: {"paper_execution_allowed": True}

        import app.framework.reporting.research_status as research_status_module
        import app.framework.reporting.proposal_pipeline_diagnostics as diagnostics_module

        original_research = research_status_module.ResearchStatusReport
        original_diag = diagnostics_module.ProposalPipelineDiagnosticsReport
        research_status_module.ResearchStatusReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {}
        )
        diagnostics_module.ProposalPipelineDiagnosticsReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {"proposal_data_integrity": {"status": "pass", "failure_reasons": []}}
        )
        try:
            report = reporter.evaluate(strategy_id="mean_reversion.snapback", profile_id="snapback")
        finally:
            research_status_module.ResearchStatusReport = original_research
            diagnostics_module.ProposalPipelineDiagnosticsReport = original_diag

        self.assertEqual(report["current_stage"], "paper_removal_candidate")
        self.assertEqual(report["recommendation"], "manual_paper_removal_review")
        self.assertIn("manual_paper_removal_required", report["blocker_reasons"])
        self.assertEqual(ledger.recorded_evaluations[-1]["stage"], "paper_removal_candidate")

    def _context(self, ledger: _FakeUsageLedger) -> TickContext:
        return TickContext(
            tick_id="20260606-120000",
            started_at=datetime.now().astimezone(),
            config=SimpleNamespace(
                paper_execution_equity_broker_id="alpaca_paper",
                paper_execution_crypto_broker_id="alpaca_paper",
                paper_execution_equity_only=False,
                paper_execution_require_market_open=False,
                paper_execution_min_projected_gain_pct=0.01,
                paper_execution_crypto_min_projected_gain_pct=0.01,
                paper_execution_limit_buffer_bps=5.0,
                paper_execution_crypto_limit_buffer_bps=25.0,
                paper_execution_default_notional_usd=10.0,
            ),
            usage_ledger=ledger,
            state={},
        )

    def _proposal(self) -> dict[str, object]:
        return {
            "proposal_id": "p1",
            "strategy_id": "mean_reversion.snapback",
            "strategy_family": "mean_reversion",
            "profile_id": "snapback",
            "source": "alpaca_equity_data",
            "symbol": "AAPL",
            "asset_class": "equity",
            "direction": "long",
            "entry_price": 100.0,
            "stop_loss_price": 99.0,
            "target_price": 102.0,
        }

    def test_requires_manual_paper_promotion(self) -> None:
        approval, rejection = support._build_paper_trade_approval(
            context=self._context(_FakeUsageLedger()),
            proposal=self._proposal(),
            tick_id="20260606-120000",
            config=self._context(_FakeUsageLedger()).config,
            market_gate={},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )

        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "paper_promotion_required")

    def test_respects_manual_cooldown_and_notional_caps(self) -> None:
        ledger = _FakeUsageLedger(
            {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "stage": "paper_approved",
                "paper_approved": 1,
                "live_approved": 0,
                "paper_execution_profile": 1,
                "research_only_profile": 0,
                "max_paper_notional_usd": 10.0,
                "max_open_trades": 3,
                "cooldown_minutes": 30,
            }
        )
        ledger._orders.append(
            {
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback",
                "broker_id": "alpaca_paper",
                "status": "filled",
                "side": "buy",
                "submitted_at": (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(),
            }
        )
        context = self._context(ledger)
        approval, rejection = support._build_paper_trade_approval(
            context=context,
            proposal=self._proposal(),
            tick_id="20260606-120000",
            config=context.config,
            market_gate={},
            position_symbols=set(),
            open_order_symbols=set(),
            broker_id="alpaca_paper",
        )

        self.assertIsNone(approval)
        self.assertEqual(rejection["reason"], "promotion_cooldown_active")

    def _promotion_reporter(self, ledger: _FakeUsageLedger):
        from app.framework.reporting.promotion_gate import PromotionGateReport

        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=False,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            parameters={},
        )
        return reporter

    def test_approve_paper_refuses_research_only(self) -> None:
        reporter = self._promotion_reporter(_FakeUsageLedger())
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "research_only",
            "recommendation": "hold_research_only",
            "blocker_reasons": [],
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_stage_research_only"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=60,
                confirmed=True,
            )

    def test_approve_paper_refuses_rejected(self) -> None:
        reporter = self._promotion_reporter(_FakeUsageLedger())
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "rejected",
            "recommendation": "manually_rejected",
            "blocker_reasons": ["manually_rejected"],
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_stage_rejected"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=60,
                confirmed=True,
            )

    def test_approve_paper_refuses_oversized_notional(self) -> None:
        reporter = self._promotion_reporter(_FakeUsageLedger())
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "paper_candidate",
            "recommendation": "manual_paper_review",
            "blocker_reasons": [],
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_notional_cap"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                max_paper_notional_usd=10.01,
                max_open_trades=1,
                cooldown_minutes=60,
                confirmed=True,
            )

    def test_approve_paper_refuses_open_trade_cap_above_one(self) -> None:
        reporter = self._promotion_reporter(_FakeUsageLedger())
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "paper_candidate",
            "recommendation": "manual_paper_review",
            "blocker_reasons": [],
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_open_trade_cap"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                max_paper_notional_usd=10.0,
                max_open_trades=2,
                cooldown_minutes=60,
                confirmed=True,
            )

    def test_approve_paper_refuses_cooldown_below_sixty(self) -> None:
        reporter = self._promotion_reporter(_FakeUsageLedger())
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "paper_candidate",
            "recommendation": "manual_paper_review",
            "blocker_reasons": [],
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_cooldown_too_low"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback",
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=59,
                confirmed=True,
            )

    def test_approve_paper_accepts_paper_candidate_with_safe_caps(self) -> None:
        ledger = _FakeUsageLedger()
        reporter = self._promotion_reporter(ledger)
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "paper_candidate",
            "recommendation": "manual_paper_review",
            "blocker_reasons": [],
        }

        record = reporter.approve_paper(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            max_paper_notional_usd=10.0,
            max_open_trades=1,
            cooldown_minutes=60,
            confirmed=True,
        )

        self.assertEqual(record["stage"], "paper_approved")
        self.assertEqual(len(ledger.approval_calls), 1)
        self.assertEqual(ledger.approval_calls[0]["max_paper_notional_usd"], 10.0)
        self.assertEqual(ledger.approval_calls[0]["max_open_trades"], 1)
        self.assertEqual(ledger.approval_calls[0]["cooldown_minutes"], 60)
        self.assertEqual(ledger.resolve_calls[0]["status"], "resolved")

    def test_approve_paper_does_not_affect_live_approval(self) -> None:
        ledger = _FakeUsageLedger()
        reporter = self._promotion_reporter(ledger)
        reporter.evaluate = lambda **_kwargs: {
            "current_stage": "paper_sim_active",
            "recommendation": "continue_paper_sim",
            "blocker_reasons": [],
        }

        record = reporter.approve_paper(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            max_paper_notional_usd=10.0,
            max_open_trades=1,
            cooldown_minutes=60,
            confirmed=True,
        )

        self.assertFalse(bool(record.get("live_approved")))

    def test_replay_qualified_candidate_can_become_paper_candidate_and_remains_manual(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        import app.framework.reporting.research_status as research_status_module
        import app.framework.reporting.proposal_pipeline_diagnostics as diagnostics_module

        ledger = _FakeUsageLedger(
            fitness_summary={
                "composite_fitness_score": 0.0,
                "avg_realized_return_pct": 0.0,
                "win_rate": 0.0,
                "evaluated_proposals": 0,
                "avg_max_adverse_excursion_pct": 0.0,
                "checkpoint_code": "",
                "captured_at": datetime.now().astimezone(),
            }
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=False,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            parameters={},
        )
        reporter._diagnostic_strategy = lambda **_kwargs: {"paper_execution_allowed": True}
        reporter._latest_research_entry = lambda **_kwargs: {
            "classification": "paper_sim_candidate",
            "promotion_recommendation": "paper_sim_candidate",
            "net_performance_pct": 0.22,
            "net_win_rate": 0.63,
            "proposal_count": 55,
            "replay_windows_with_data": 4,
            "replay_windows_required": 4,
            "paper_blocker_reasons": [],
            "paper_policy_notes": ["paper_allocation_excludes_backtest_evidence"],
            "live_blocker_reasons": ["live_allocation_excludes_backtest_evidence"],
            "allocation_includes_backtest_evidence": {"paper": False, "live": False},
        }
        original_research = research_status_module.ResearchStatusReport
        original_diag = diagnostics_module.ProposalPipelineDiagnosticsReport
        research_status_module.ResearchStatusReport = lambda **_kwargs: SimpleNamespace(build_report=lambda: {})
        diagnostics_module.ProposalPipelineDiagnosticsReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {"proposal_data_integrity": {"status": "pass", "failure_reasons": []}}
        )
        try:
            report = reporter.evaluate(strategy_id="mean_reversion.snapback", profile_id="snapback")
        finally:
            research_status_module.ResearchStatusReport = original_research
            diagnostics_module.ProposalPipelineDiagnosticsReport = original_diag

        self.assertEqual(report["current_stage"], "paper_candidate")
        self.assertTrue(report["paper_stage_eligible"])
        self.assertFalse(report["live_stage_eligible"])
        self.assertNotIn("live_allocation_excludes_backtest_evidence", report["paper_blocker_reasons"])
        self.assertIn("paper_allocation_excludes_backtest_evidence", report["paper_policy_notes"])
        self.assertEqual(len(ledger.approval_calls), 0)

    def test_generated_profile_promotion_evaluate_resolves_from_variant_definition(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        from app.framework.runtime.settings import load_runtime_config
        import app.framework.reporting.research_status as research_status_module
        import app.framework.reporting.proposal_pipeline_diagnostics as diagnostics_module

        ledger = _FakeUsageLedger(
            fitness_summary={
                "composite_fitness_score": 0.0,
                "avg_realized_return_pct": 0.0,
                "win_rate": 0.0,
                "evaluated_proposals": 0,
                "avg_max_adverse_excursion_pct": 0.0,
                "checkpoint_code": "",
                "captured_at": datetime.now().astimezone(),
            },
            variant_definitions=[
                {
                    "variant_id": "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:0572ec396b1a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": False,
                    "created_at": datetime.now().astimezone(),
                    "params_json": {
                        "holding_window_minutes": 240,
                        "max_movement_pct": -0.33,
                        "min_discovery_score": 4.4,
                        "min_trade_count": 80,
                        "stop_loss_pct": 0.01,
                        "target_multiple": 1.75,
                    },
                }
            ],
            variant_evaluations=[
                {
                    "variant_id": "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:0572ec396b1a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "sample_size": 2631,
                    "gross_return": 0.419368,
                    "net_return_after_costs": 0.419368,
                    "win_rate": 0.816040,
                    "drawdown": 0.525733,
                    "target_hit_count": 1400,
                    "stop_hit_count": 200,
                    "time_exit_count": 1031,
                    "beats_thresholds": True,
                    "evaluated_at": datetime.now().astimezone(),
                    "raw_json": {
                        "diagnostics": {
                            "replay_coverage": {"full_available_history_used": "yes"}
                        }
                    },
                }
            ],
        )
        reporter = PromotionGateReport(
            config=load_runtime_config(),
            usage_ledger=ledger,
        )
        reporter._diagnostic_strategy = lambda **_kwargs: {"paper_execution_allowed": False}
        original_research = research_status_module.ResearchStatusReport
        original_diag = diagnostics_module.ProposalPipelineDiagnosticsReport
        research_status_module.ResearchStatusReport = lambda **_kwargs: SimpleNamespace(build_report=lambda: {})
        diagnostics_module.ProposalPipelineDiagnosticsReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {"proposal_data_integrity": {"status": "pass", "failure_reasons": []}}
        )
        try:
            report = reporter.evaluate(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
            )
        finally:
            research_status_module.ResearchStatusReport = original_research
            diagnostics_module.ProposalPipelineDiagnosticsReport = original_diag

        self.assertEqual(report["strategy_id"], "mean_reversion.snapback")
        self.assertEqual(report["profile_id"], "snapback_generated_equity_6ac8a2d355")
        self.assertTrue(report["research_only_profile"])
        self.assertEqual(report["current_stage"], "promising_research")
        self.assertEqual(report["sample_size"], 2631)
        self.assertEqual(report["replay_evidence_summary"]["net_return_after_costs_pct"], 0.419368)
        self.assertIn("max_drawdown_too_high", report["blocker_reasons"])
        self.assertFalse(report["paper_stage_eligible"])
        self.assertEqual(len(ledger.approval_calls), 0)

    def test_generated_profile_can_be_rejected_via_promotion_gate(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        from app.framework.runtime.settings import load_runtime_config

        ledger = _FakeUsageLedger(
            promotion={
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "stage": "paper_approved",
                "paper_approved": 1,
                "rejected": 0,
            },
            variant_definitions=[
                {
                    "variant_id": "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": True,
                    "created_at": datetime.now().astimezone(),
                    "params_json": {
                        "holding_window_minutes": 240,
                        "max_movement_pct": -0.98,
                        "min_discovery_score": 4.4,
                        "min_trade_count": 80,
                        "target_multiple": 1.1,
                    },
                }
            ],
        )
        reporter = PromotionGateReport(config=load_runtime_config(), usage_ledger=ledger)
        record = reporter.reject(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            reason="operator_revoked",
        )
        self.assertEqual(record["paper_approved"], 0)
        self.assertEqual(record["stage"], "rejected")
        self.assertEqual(record["rejection_reason"], "operator_revoked")
        self.assertEqual(len(ledger.resolve_calls), 1)

    def test_generated_profile_only_paper_approval_still_refuses_broad_authority(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        from app.framework.runtime.settings import load_runtime_config

        ledger = _FakeUsageLedger(
            variant_definitions=[
                {
                    "variant_id": "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:0572ec396b1a",
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": False,
                    "params_json": {"holding_window_minutes": 240},
                }
            ],
        )
        reporter = PromotionGateReport(
            config=load_runtime_config(),
            usage_ledger=ledger,
        )

        with self.assertRaisesRegex(ValueError, "strategy_profile_not_found"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=60,
                confirmed=True,
            )
        self.assertEqual(ledger.approval_calls, [])

    def test_exact_generated_profile_paper_approval_accepts_ready_current_candidate(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        other_variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:other"
        ledger = _FakeUsageLedger(
            variant_definitions=[
                {
                    "variant_id": variant_id,
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": True,
                    "params_json": {
                        "stop_loss_pct": 0.01,
                        "target_multiple": 1.1,
                        "holding_window_minutes": 240,
                    },
                },
                {
                    "variant_id": other_variant_id,
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": True,
                    "params_json": {
                        "stop_loss_pct": 0.01,
                        "target_multiple": 1.1,
                        "holding_window_minutes": 240,
                    },
                }
            ],
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(live_execution_enabled=False, live_execution_kill_switch=True),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            parameters={"research_only": True},
        )
        reporter._paper_candidate_decision_report = lambda: {
            "strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback_generated_equity_6ac8a2d355",
            "timeframe": "1Hour",
            "current_paper_candidate": variant_id,
            "enabled_exact_variant_id": variant_id,
            "candidate_exit_contract_loaded": "yes",
            "paper_runtime_uses_candidate_contract": "yes",
            "paper_approval_readiness": "ready_for_manual_paper_approval",
            "live_trading_allowed": "no",
        }

        record = reporter.approve_paper(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
            variant_id=variant_id,
            max_paper_notional_usd=0.0,
            max_open_trades=0,
            cooldown_minutes=0,
            confirmed=True,
        )

        self.assertEqual(record["stage"], "paper_approved")
        self.assertEqual(len(ledger.approval_calls), 1)
        self.assertEqual(ledger.approval_calls[0]["max_paper_notional_usd"], 10.0)
        self.assertEqual(ledger.approval_calls[0]["max_open_trades"], 10)
        self.assertEqual(ledger.approval_calls[0]["exact_variant_approval"]["variant_id"], variant_id)
        self.assertEqual(ledger.enable_only_calls, [variant_id])
        definitions = ledger.list_strategy_variant_definitions(
            base_strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            timeframe="1Hour",
        )
        enabled = [row["variant_id"] for row in definitions if row.get("enabled")]
        self.assertEqual(enabled, [variant_id])
        self.assertFalse(bool(record.get("live_approved")))

    def test_exact_generated_profile_paper_approval_blocks_mismatched_contract(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        ledger = _FakeUsageLedger(
            variant_definitions=[
                {
                    "variant_id": variant_id,
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": True,
                    "params_json": {"holding_window_minutes": 240},
                }
            ],
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(live_execution_enabled=False, live_execution_kill_switch=True),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            parameters={"research_only": True},
        )

        with self.assertRaisesRegex(ValueError, "approval_refused_candidate_paper_readiness"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                timeframe="1Hour",
                variant_id=variant_id,
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=60,
                confirmed=True,
            )
        self.assertEqual(ledger.approval_calls, [])

    def test_exact_generated_profile_paper_approval_refuses_wrong_current_variant(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"
        wrong_variant_id = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:wrong"
        ledger = _FakeUsageLedger(
            variant_definitions=[
                {
                    "variant_id": variant_id,
                    "base_strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "enabled": True,
                    "params_json": {
                        "stop_loss_pct": 0.01,
                        "target_multiple": 1.1,
                        "holding_window_minutes": 240,
                    },
                }
            ],
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(live_execution_enabled=False, live_execution_kill_switch=True),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback_generated_equity_6ac8a2d355",
            parameters={"research_only": True},
        )
        reporter._paper_candidate_decision_report = lambda: {
            "strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback_generated_equity_6ac8a2d355",
            "timeframe": "1Hour",
            "current_paper_candidate": wrong_variant_id,
            "enabled_exact_variant_id": wrong_variant_id,
            "candidate_exit_contract_loaded": "yes",
            "paper_runtime_uses_candidate_contract": "yes",
            "paper_approval_readiness": "ready_for_manual_paper_approval",
            "live_trading_allowed": "no",
        }

        with self.assertRaisesRegex(ValueError, "approval_refused_current_paper_candidate_mismatch"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                timeframe="1Hour",
                variant_id=variant_id,
                max_paper_notional_usd=10.0,
                max_open_trades=10,
                cooldown_minutes=0,
                confirmed=True,
            )
        self.assertEqual(ledger.approval_calls, [])
        self.assertEqual(ledger.enable_only_calls, [])

    def test_exact_generated_profile_paper_approval_refuses_missing_timeframe(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport

        reporter = PromotionGateReport(
            config=SimpleNamespace(live_execution_enabled=False, live_execution_kill_switch=True),
            usage_ledger=_FakeUsageLedger(),
        )

        with self.assertRaisesRegex(ValueError, "approval_refused_exact_variant_identity_required"):
            reporter.approve_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                variant_id="mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655",
                max_paper_notional_usd=10.0,
                max_open_trades=10,
                cooldown_minutes=0,
                confirmed=True,
            )

    def test_replay_only_candidate_cannot_become_live_candidate(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        import app.framework.reporting.research_status as research_status_module
        import app.framework.reporting.proposal_pipeline_diagnostics as diagnostics_module

        ledger = _FakeUsageLedger(
            fitness_summary={
                "composite_fitness_score": 0.0,
                "avg_realized_return_pct": 0.0,
                "win_rate": 0.0,
                "evaluated_proposals": 0,
                "avg_max_adverse_excursion_pct": 0.0,
                "checkpoint_code": "",
                "captured_at": datetime.now().astimezone(),
            }
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=True,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            parameters={},
        )
        reporter._diagnostic_strategy = lambda **_kwargs: {"paper_execution_allowed": True}
        reporter._latest_research_entry = lambda **_kwargs: {
            "classification": "paper_sim_candidate",
            "promotion_recommendation": "paper_sim_candidate",
            "net_performance_pct": 0.22,
            "net_win_rate": 0.63,
            "proposal_count": 55,
            "replay_windows_with_data": 4,
            "replay_windows_required": 4,
            "paper_blocker_reasons": [],
            "live_blocker_reasons": ["live_allocation_excludes_backtest_evidence"],
            "allocation_includes_backtest_evidence": {"paper": True, "live": False},
        }
        original_research = research_status_module.ResearchStatusReport
        original_diag = diagnostics_module.ProposalPipelineDiagnosticsReport
        research_status_module.ResearchStatusReport = lambda **_kwargs: SimpleNamespace(build_report=lambda: {})
        diagnostics_module.ProposalPipelineDiagnosticsReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {"proposal_data_integrity": {"status": "pass", "failure_reasons": []}}
        )
        try:
            report = reporter.evaluate(strategy_id="mean_reversion.snapback", profile_id="snapback")
        finally:
            research_status_module.ResearchStatusReport = original_research
            diagnostics_module.ProposalPipelineDiagnosticsReport = original_diag

        self.assertEqual(report["current_stage"], "paper_candidate")
        self.assertNotEqual(report["current_stage"], "live_candidate")
        self.assertFalse(report["live_stage_eligible"])

    def test_live_allocation_exclusion_still_blocks_live_candidate(self) -> None:
        from app.framework.reporting.promotion_gate import PromotionGateReport
        import app.framework.reporting.research_status as research_status_module
        import app.framework.reporting.proposal_pipeline_diagnostics as diagnostics_module

        ledger = _FakeUsageLedger(
            fitness_summary={
                "composite_fitness_score": 0.0,
                "avg_realized_return_pct": 0.0,
                "win_rate": 0.0,
                "evaluated_proposals": 0,
                "avg_max_adverse_excursion_pct": 0.0,
                "checkpoint_code": "",
                "captured_at": datetime.now().astimezone(),
            }
        )
        reporter = PromotionGateReport(
            config=SimpleNamespace(
                include_backtest_evidence_in_paper_fitness=True,
                include_backtest_evidence_in_live_fitness=False,
                strategy_allocation_min_checkpoints=5,
                strategy_allocation_suppress_threshold=0.1,
            ),
            usage_ledger=ledger,
        )
        reporter._resolve_profile = lambda **_kwargs: SimpleNamespace(
            strategy_id="mean_reversion.snapback",
            profile_id="snapback",
            parameters={},
        )
        reporter._diagnostic_strategy = lambda **_kwargs: {"paper_execution_allowed": True}
        reporter._latest_research_entry = lambda **_kwargs: {
            "classification": "paper_sim_candidate",
            "promotion_recommendation": "paper_sim_candidate",
            "net_performance_pct": 0.22,
            "net_win_rate": 0.63,
            "proposal_count": 55,
            "replay_windows_with_data": 4,
            "replay_windows_required": 4,
            "paper_blocker_reasons": [],
            "live_blocker_reasons": ["live_allocation_excludes_backtest_evidence"],
            "allocation_includes_backtest_evidence": {"paper": True, "live": False},
        }
        original_research = research_status_module.ResearchStatusReport
        original_diag = diagnostics_module.ProposalPipelineDiagnosticsReport
        research_status_module.ResearchStatusReport = lambda **_kwargs: SimpleNamespace(build_report=lambda: {})
        diagnostics_module.ProposalPipelineDiagnosticsReport = lambda **_kwargs: SimpleNamespace(
            build_report=lambda: {"proposal_data_integrity": {"status": "pass", "failure_reasons": []}}
        )
        try:
            report = reporter.evaluate(strategy_id="mean_reversion.snapback", profile_id="snapback")
        finally:
            research_status_module.ResearchStatusReport = original_research
            diagnostics_module.ProposalPipelineDiagnosticsReport = original_diag

        self.assertIn("live_allocation_excludes_backtest_evidence", report["live_blocker_reasons"])
        self.assertFalse(report["live_stage_eligible"])


if __name__ == "__main__":
    unittest.main()
