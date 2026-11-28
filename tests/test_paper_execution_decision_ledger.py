from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import main as main_module
from app.framework.reporting.paper_execution_decision_report import (
    PaperExecutionDecisionReport,
)
from app.framework.storage.usage import UsageLedger

_ = main_module
paper_execution_module = __import__(
    "app.heartbeat.steps.30_execution_paper.implementation.main",
    fromlist=["_record_paper_runtime_decisions"],
)

VARIANT_ID = "mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655"


class _StubCandidateReporter:
    def build_report(self):
        return {
            "strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback_generated_equity_6ac8a2d355",
            "timeframe": "1Hour",
            "current_paper_candidate": VARIANT_ID,
            "enabled_exact_variant_id": VARIANT_ID,
            "paper_candidate_status": "approved",
            "paper_trading_allowed": "yes",
        }


class _RuntimeLedger:
    def __init__(self):
        self.rows = []

    def record_paper_execution_decisions(self, **kwargs):
        self.rows.extend(kwargs["decisions"])
        return len(kwargs["decisions"])


class PaperExecutionDecisionLedgerTests(unittest.TestCase):
    def test_ledger_writer_persists_and_filters_exact_candidate_rows(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            count = ledger.record_paper_execution_decisions(
                tick_id="tick-1",
                captured_at=captured_at,
                decisions=[
                    _decision("AAPL", "no_signal", "no_signal"),
                    _decision("MSFT", "blocked", "risk_gate_blocked"),
                    {
                        **_decision("TSLA", "placed", ""),
                        "order_id": "paper-order-1",
                    },
                    {
                        **_decision("AAPL", "no_signal", "no_signal"),
                        "exact_variant_id": "other-variant",
                        "variant_id": "other-variant",
                    },
                ],
            )

            rows = ledger.list_recent_paper_execution_decisions(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                timeframe="1Hour",
                exact_variant_id=VARIANT_ID,
            )

        self.assertEqual(count, 4)
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["symbol"] for row in rows}, {"AAPL", "MSFT", "TSLA"})
        self.assertTrue(all(row["exact_variant_id"] == VARIANT_ID for row in rows))
        self.assertIsInstance(rows[0]["metadata_json"], dict)

    def test_report_renders_runtime_funnel_counts_and_recent_table(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            ledger.record_paper_execution_decisions(
                tick_id="tick-1",
                captured_at=captured_at,
                decisions=[
                    _decision("AAPL", "no_signal", "no_signal"),
                    {
                        **_decision("MSFT", "blocked", "max_slots_reached"),
                        "signal_seen": True,
                        "proposal_created": True,
                        "block_reason_detail": "max_open_positions_reached",
                    },
                    {
                        **_decision("TSLA", "order_error", "broker_order_error"),
                        "signal_seen": True,
                        "proposal_created": True,
                        "block_reason_detail": "broker rejected limit order",
                    },
                    {
                        **_decision("NVDA", "placed", ""),
                        "signal_seen": True,
                        "proposal_created": True,
                        "order_id": "paper-order-1",
                    },
                ],
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )
            report.candidate_reporter = _StubCandidateReporter()

            rendered = report.render()

        self.assertIn("runtime_decisions_recorded=yes", rendered)
        self.assertIn("paper_candidate_status=approved", rendered)
        self.assertIn("signals_seen=3", rendered)
        self.assertIn("proposals_created=3", rendered)
        self.assertIn("orders_placed=1", rendered)
        self.assertIn("blocked_proposals=1", rendered)
        self.assertIn("order_errors=1", rendered)
        self.assertIn("- max_slots_reached: 1", rendered)
        self.assertIn("timestamp | symbol | signal_seen | proposal_created | decision | block_reason | detail", rendered)
        self.assertIn("TSLA | yes | yes | order_error | broker_order_error | broker rejected limit order", rendered)

    def test_report_completes_when_candidate_reporter_fails(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            ledger.record_paper_execution_decisions(
                tick_id="tick-1",
                captured_at=captured_at,
                decisions=[_decision("AAPL", "no_signal", "no_signal")],
            )
            ledger.approve_strategy_for_paper(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                research_only_profile=False,
                max_paper_notional_usd=10.0,
                max_open_trades=1,
                cooldown_minutes=0,
                recommendation="manual_exact_variant_paper_approval",
                blocker_reasons=[],
            )
            ledger.ensure_strategy_variant_definition(
                variant_id=VARIANT_ID,
                base_strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                timeframe="1Hour",
                params={"stop_loss_pct": 0.01, "target_multiple": 1.1, "holding_window_minutes": 240},
                created_at=captured_at,
                created_by="test",
                generation_reason="manual_approval",
                enabled=True,
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )

            class _ExplodingReporter:
                def build_report(self):
                    raise RuntimeError("candidate reporter failed")

            report.candidate_reporter = _ExplodingReporter()
            built = report.build_report()

        self.assertIn(
            built["paper_candidate_status"],
            {"approved_fallback", "candidate_context_unavailable"},
        )
        self.assertIn(built["candidate_context_error"], {"", "candidate reporter failed"})

    def test_runtime_observer_records_no_signal_blocked_error_and_placed(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        paper_decision = _paper_decision()

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )
        self.assertEqual(ledger.rows[-1]["decision"], "no_signal")
        self.assertEqual(ledger.rows[-1]["block_reason"], "no_signal")

        context.state["strategy_signals"]["allocation"]["raw_signals"] = [
            _signal("MSFT")
        ]
        context.state["shadow_trade_proposals"]["proposals"] = [_proposal("MSFT")]
        context.state["risk_cfo"]["rejected_candidates"] = [
            {
                "symbol": "MSFT",
                "strategy_id": "mean_reversion.snapback",
                "profile_id": "snapback_generated_equity_6ac8a2d355",
                "timeframe": "1Hour",
                "variant_id": VARIANT_ID,
                "reason": "max_open_positions_reached",
            }
        ]
        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )
        self.assertEqual(ledger.rows[-1]["decision"], "blocked")
        self.assertEqual(ledger.rows[-1]["block_reason"], "max_slots_reached")

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[],
            submission_errors=[
                {
                    "symbol": "MSFT",
                    "strategy_id": "mean_reversion.snapback",
                    "broker_id": "alpaca_paper",
                    "error": "broker timeout",
                }
            ],
            execution_result={"execution_status": "partial_error", "orders_submitted": 0},
        )
        self.assertEqual(ledger.rows[-1]["decision"], "order_error")
        self.assertEqual(ledger.rows[-1]["block_reason"], "broker_order_error")

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=paper_decision,
            submitted_orders=[
                {
                    "id": "paper-order-1",
                    "symbol": "MSFT",
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "variant_id": VARIANT_ID,
                    "broker_id": "alpaca_paper",
                    "proposal_id": "proposal-1",
                    "status": "accepted",
                }
            ],
            submission_errors=[],
            execution_result={"execution_status": "submitted", "orders_submitted": 1},
        )
        self.assertEqual(ledger.rows[-1]["decision"], "placed")
        self.assertEqual(ledger.rows[-1]["order_id"], "paper-order-1")

    def test_runtime_observer_classifies_allocation_suppression_before_proposal(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        suppressed = {
            **_signal("MSFT"),
            "allocation_status": "suppressed",
            "fitness_composite_score": -12.5,
            "suppress_threshold_used": -7.1,
            "allocation_note": "Suppressed by shadow fitness: composite -12.500 vs threshold -7.100 over 151 checkpoints.",
        }
        context.state["strategy_signals"]["allocation"]["raw_signals"] = [suppressed]
        context.state["strategy_signals"]["allocation"]["suppressed_signals"] = [suppressed]

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=_paper_decision(),
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )

        self.assertEqual(len(ledger.rows), 1)
        self.assertEqual(ledger.rows[0]["decision"], "skipped")
        self.assertEqual(ledger.rows[0]["block_reason"], "allocation_suppressed")
        self.assertIn("fitness_composite_score=-12.5", ledger.rows[0]["block_reason_detail"])

    def test_runtime_observer_does_not_treat_non_exact_suppression_as_candidate_signal(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        non_exact = {
            "symbol": "MSFT",
            "strategy_id": "mean_reversion.snapback",
            "holding_window_code": "1h",
            "allocation_status": "suppressed",
            "fitness_composite_score": -12.5,
            "suppress_threshold_used": -7.1,
            "allocation_identity_check": {
                "mismatch_reason": "variant_id_mismatch_or_missing",
            },
        }
        context.state["strategy_signals"]["allocation"]["raw_signals"] = [non_exact]
        context.state["strategy_signals"]["allocation"]["suppressed_signals"] = [non_exact]

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=_paper_decision(),
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )

        self.assertEqual(len(ledger.rows), 1)
        self.assertFalse(ledger.rows[0]["signal_seen"])
        self.assertEqual(
            ledger.rows[0]["block_reason"],
            "non_paper_candidate_signal_suppressed",
        )
        self.assertIn("signal_variant_id=-", ledger.rows[0]["block_reason_detail"])

    def test_runtime_observer_records_exact_candidate_evaluated_no_signal(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        context.state["strategy_signals"].update(
            {
                "strategy_evaluation_lane": "paper",
                "profiles_tested": 11,
                "candidates_evaluated": 6,
                "rejection_summary": {
                    "profile_evaluations": [
                        {
                            "strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback_generated_equity_6ac8a2d355",
                            "timeframe": "1Hour",
                            "variant_id": VARIANT_ID,
                            "profile_source": "enabled_generated_variant",
                            "candidates_evaluated": 6,
                            "signals_emitted": 0,
                            "top_rejection_reasons": [
                                {"reason": "movement_above_snapback_max", "count": 6}
                            ],
                        }
                    ]
                },
            }
        )

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=_paper_decision(),
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )

        self.assertEqual(len(ledger.rows), 1)
        self.assertFalse(ledger.rows[0]["signal_seen"])
        self.assertEqual(
            ledger.rows[0]["block_reason"],
            "exact_candidate_evaluated_no_signal",
        )
        self.assertIn(
            "exact paper candidate evaluated but emitted no signal",
            ledger.rows[0]["block_reason_detail"],
        )
        self.assertEqual(
            ledger.rows[0]["metadata_json"]["exact_candidate_evaluation"]["profile_source"],
            "enabled_generated_variant",
        )

    def test_runtime_observer_records_market_window_asset_mismatch(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        context.state["market_gate"] = {
            "reason": "crypto_only_window",
            "equity_scan_ready": False,
            "crypto_scan_ready": True,
        }
        context.state["strategy_signals"].update(
            {
                "strategy_evaluation_lane": "paper",
                "profiles_tested": 11,
                "candidates_evaluated": 6,
                "rejection_summary": {
                    "profile_evaluations": [
                        {
                            "strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback_generated_equity_6ac8a2d355",
                            "timeframe": "1Hour",
                            "variant_id": VARIANT_ID,
                            "profile_source": "enabled_generated_variant",
                            "asset_classes": ["equity"],
                            "runtime_candidate_asset_classes": {"crypto": 6},
                            "market_window": {
                                "reason": "crypto_only_window",
                                "equity_ready": False,
                                "crypto_ready": True,
                            },
                            "candidates_evaluated": 6,
                            "signals_emitted": 0,
                            "top_rejection_reasons": [
                                {"reason": "asset_class_not_allowed", "count": 6},
                                {
                                    "reason": "strategy.skipped_no_fresh_market_data",
                                    "count": 1,
                                },
                            ],
                        }
                    ]
                },
            }
        )

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=_paper_decision(),
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )

        self.assertEqual(len(ledger.rows), 1)
        self.assertEqual(
            ledger.rows[0]["block_reason"],
            "exact_candidate_market_window_incompatible",
        )
        self.assertIn("paper candidate asset_class=equity", ledger.rows[0]["block_reason_detail"])
        self.assertIn(
            "available runtime candidates asset_class=crypto:6",
            ledger.rows[0]["block_reason_detail"],
        )
        self.assertIn("equity_ready=false", ledger.rows[0]["block_reason_detail"])

    def test_runtime_observer_records_non_exact_suppression_and_exact_no_signal(self) -> None:
        ledger = _RuntimeLedger()
        context = _runtime_context(ledger=ledger)
        non_exact = {
            "symbol": "INTC",
            "strategy_id": "mean_reversion.snapback",
            "profile_id": "snapback",
            "holding_window_code": "1h",
            "allocation_status": "suppressed",
            "fitness_composite_score": -12.5,
            "suppress_threshold_used": -7.1,
            "allocation_identity_check": {
                "mismatch_reason": "variant_id_mismatch_or_missing",
            },
        }
        context.state["strategy_signals"]["allocation"]["raw_signals"] = [non_exact]
        context.state["strategy_signals"]["allocation"]["suppressed_signals"] = [non_exact]
        context.state["strategy_signals"].update(
            {
                "strategy_evaluation_lane": "paper",
                "profiles_tested": 11,
                "candidates_evaluated": 6,
                "rejection_summary": {
                    "profile_evaluations": [
                        {
                            "strategy_id": "mean_reversion.snapback",
                            "profile_id": "snapback_generated_equity_6ac8a2d355",
                            "timeframe": "1Hour",
                            "variant_id": VARIANT_ID,
                            "profile_source": "enabled_generated_variant",
                            "candidates_evaluated": 6,
                            "signals_emitted": 0,
                            "top_rejection_reasons": [
                                {"reason": "movement_above_snapback_max", "count": 6}
                            ],
                        }
                    ]
                },
            }
        )

        paper_execution_module._record_paper_runtime_decisions(
            context=context,
            paper_decision=_paper_decision(),
            submitted_orders=[],
            submission_errors=[],
            execution_result={"execution_status": "idle", "orders_submitted": 0},
        )

        self.assertEqual(
            {row["block_reason"] for row in ledger.rows},
            {
                "non_paper_candidate_signal_suppressed",
                "exact_candidate_evaluated_no_signal",
            },
        )

    def test_ledger_writer_dedupes_same_tick_symbol_decision_rows(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            count = ledger.record_paper_execution_decisions(
                tick_id="tick-dup",
                captured_at=captured_at,
                decisions=[
                    _decision("AAPL", "skipped", "allocation_suppressed"),
                    _decision("AAPL", "skipped", "allocation_suppressed"),
                ],
            )
            ledger.record_paper_execution_decisions(
                tick_id="tick-dup",
                captured_at=captured_at,
                decisions=[_decision("AAPL", "skipped", "allocation_suppressed")],
            )
            rows = ledger.list_recent_paper_execution_decisions(
                strategy_id="mean_reversion.snapback",
                profile_id="snapback_generated_equity_6ac8a2d355",
                timeframe="1Hour",
                exact_variant_id=VARIANT_ID,
            )

        self.assertEqual(count, 1)
        self.assertEqual(len(rows), 1)

    def test_report_calls_out_approved_candidate_suppressed_at_runtime(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            decision = _decision("AAPL", "skipped", "allocation_suppressed")
            decision["block_reason_detail"] = "signal_without_proposal: allocation_status=suppressed"
            decision["metadata_json"] = {
                "signal": {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "snapback_generated_equity_6ac8a2d355",
                    "timeframe": "1Hour",
                    "variant_id": VARIANT_ID,
                    "fitness_composite_score": -12.5,
                    "suppress_threshold_used": -7.1,
                    "allocation_note": "Suppressed by shadow fitness.",
                }
            }
            ledger.record_paper_execution_decisions(
                tick_id="tick-suppressed",
                captured_at=captured_at,
                decisions=[decision],
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )
            report.candidate_reporter = _StubCandidateReporter()

            rendered = report.render()

        self.assertIn("paper_trading_allowed=yes", rendered)
        self.assertIn("runtime_allocation_suppression=yes", rendered)
        self.assertIn(
            "paper candidate approved, but runtime allocation suppression is currently preventing proposals",
            rendered,
        )
        self.assertIn("- allocation_suppressed: 1", rendered)
        self.assertIn("score=-12.5 threshold=-7.1", rendered)

    def test_report_separates_non_exact_same_strategy_suppression(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            decision = _decision("AAPL", "skipped", "allocation_suppressed")
            decision["block_reason_detail"] = "signal_without_proposal: allocation_status=suppressed"
            decision["metadata_json"] = {
                "signal": {
                    "strategy_id": "mean_reversion.snapback",
                    "profile_id": "",
                    "timeframe": "",
                    "variant_id": "",
                    "allocation_status": "suppressed",
                    "allocation_identity_check": {
                        "mismatch_reason": "variant_id_mismatch_or_missing",
                    },
                }
            }
            ledger.record_paper_execution_decisions(
                tick_id="tick-non-exact",
                captured_at=captured_at,
                decisions=[decision],
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )
            report.candidate_reporter = _StubCandidateReporter()

            rendered = report.render()

        self.assertIn("runtime_allocation_suppression=no", rendered)
        self.assertIn("allocation_suppressed_signals=0", rendered)
        self.assertIn("non_exact_same_strategy_suppressed_signals=1", rendered)
        self.assertIn("- non_paper_candidate_signal_suppressed: 1", rendered)
        self.assertIn("signal_seen |", rendered)
        self.assertIn("AAPL | non_exact | no | skipped", rendered)

    def test_report_renders_exact_candidate_evaluated_no_signal_state(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
            decision = _decision("AAPL", "no_signal", "exact_candidate_evaluated_no_signal")
            decision["symbol"] = ""
            decision["block_reason_detail"] = (
                "exact paper candidate evaluated but emitted no signal"
                " | strategy_evaluation_lane=paper"
                " | candidates_evaluated=6"
                " | signals_emitted=0"
                " | top_rejection_reasons=movement_above_snapback_max:6"
            )
            decision["metadata_json"] = {
                "exact_candidate_evaluation": {
                    "state": "exact_candidate_evaluated_but_no_signal",
                    "strategy_evaluation_lane": "paper",
                    "profile_source": "enabled_generated_variant",
                    "candidates_evaluated": 6,
                    "signals_emitted": 0,
                    "top_rejection_reasons": [
                        {"reason": "movement_above_snapback_max", "count": 6}
                    ],
                }
            }
            ledger.record_paper_execution_decisions(
                tick_id="tick-evaluated-no-signal",
                captured_at=captured_at,
                decisions=[decision],
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )
            report.candidate_reporter = _StubCandidateReporter()

            rendered = report.render()

        self.assertIn(
            "candidate_runtime_state=exact_candidate_evaluated_but_no_signal",
            rendered,
        )
        self.assertIn("strategy_evaluation_lane=paper", rendered)
        self.assertIn("market_candidates_evaluated=6", rendered)
        self.assertIn("exact_candidate_candidates_evaluated=6", rendered)
        self.assertIn("exact_candidate_profile_source=enabled_generated_variant", rendered)
        self.assertIn("exact_candidate_top_rejection_reasons=movement_above_snapback_max:6", rendered)

    def test_report_renders_market_window_asset_mismatch_state(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            captured_at = datetime(2026, 6, 15, 20, 20, tzinfo=timezone.utc)
            decision = _decision(
                "",
                "no_signal",
                "exact_candidate_market_window_incompatible",
            )
            decision["block_reason_detail"] = (
                "exact paper candidate evaluated against runtime candidates with no eligible asset class"
                " | paper candidate asset_class=equity, available runtime candidates asset_class=crypto:6,"
                " equity_ready=false, crypto_ready=true, market_reason=crypto_only_window"
                " | top_rejection_reasons=asset_class_not_allowed:6,strategy.skipped_no_fresh_market_data:1"
            )
            decision["metadata_json"] = {
                "exact_candidate_evaluation": {
                    "state": "exact_candidate_evaluated_but_no_signal",
                    "strategy_evaluation_lane": "paper",
                    "profile_source": "enabled_generated_variant",
                    "asset_classes": ["equity"],
                    "runtime_candidate_asset_classes": {"crypto": 6},
                    "market_window": {
                        "reason": "crypto_only_window",
                        "equity_ready": False,
                        "crypto_ready": True,
                    },
                    "candidates_evaluated": 6,
                    "signals_emitted": 0,
                    "top_rejection_reasons": [
                        {"reason": "asset_class_not_allowed", "count": 6},
                        {"reason": "strategy.skipped_no_fresh_market_data", "count": 1},
                    ],
                }
            }
            ledger.record_paper_execution_decisions(
                tick_id="tick-market-window-mismatch",
                captured_at=captured_at,
                decisions=[decision],
            )
            report = PaperExecutionDecisionReport(
                config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"),
                usage_ledger=ledger,
            )
            report.candidate_reporter = _StubCandidateReporter()

            rendered = report.render()

        self.assertIn(
            "candidate_runtime_state=paper_candidate_market_window_incompatible",
            rendered,
        )
        self.assertIn("exact_candidate_asset_classes=equity", rendered)
        self.assertIn("runtime_candidate_asset_classes=crypto:6", rendered)
        self.assertIn(
            "market_window_detail=paper candidate asset_class=equity, available runtime candidates asset_class=crypto:6, equity_ready=false, crypto_ready=true, market_reason=crypto_only_window",
            rendered,
        )
        self.assertIn(
            "exact_candidate_top_rejection_reasons=asset_class_not_allowed:6,strategy.skipped_no_fresh_market_data:1",
            rendered,
        )


def _sqlite_config(path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        usage_ledger_db_path=path,
        operations_db_backend_preference="sqlite",
        postgres_configured=False,
        database_url="",
        database_url_source="",
        provider_pricing={},
        paper_execution_enabled=False,
        live_execution_enabled=False,
        centaur_environment="paper",
        postgres_schema="",
        postgres_core_schema="core",
        postgres_paper_schema="paper",
        postgres_live_schema="live",
    )


def _decision(symbol: str, decision: str, block_reason: str) -> dict[str, object]:
    return {
        "strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "variant_id": VARIANT_ID,
        "exact_variant_id": VARIANT_ID,
        "symbol": symbol,
        "signal_seen": False,
        "proposal_created": False,
        "decision": decision,
        "block_reason": block_reason,
        "block_reason_detail": block_reason,
        "metadata_json": {"test": True},
    }


def _runtime_context(*, ledger: _RuntimeLedger) -> SimpleNamespace:
    return SimpleNamespace(
        tick_id="tick-runtime",
        started_at=datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc),
        usage_ledger=ledger,
        config=SimpleNamespace(),
        state={
            "strategy_signals": {
                "signals": [],
                "allocation": {"raw_signals": [], "suppressed_signals": []},
            },
            "shadow_trade_proposals": {"proposals": []},
            "risk_cfo": {
                "approved_order_requests": [],
                "rejected_candidates": [],
                "reason": "",
                "approved_trades": 0,
                "rejected_trades": 0,
            },
            "market_gate": {"reason": "regular"},
        },
    )


def _paper_decision() -> dict[str, str]:
    return {
        "strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "current_paper_candidate": VARIANT_ID,
        "enabled_exact_variant_id": VARIANT_ID,
        "paper_trading_allowed": "yes",
    }


def _signal(symbol: str) -> dict[str, str]:
    return {
        "symbol": symbol,
        "strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "variant_id": VARIANT_ID,
        "allocation_status": "weighted",
    }


def _proposal(symbol: str) -> dict[str, str]:
    return {
        "proposal_id": "proposal-1",
        "symbol": symbol,
        "strategy_id": "mean_reversion.snapback",
        "profile_id": "snapback_generated_equity_6ac8a2d355",
        "timeframe": "1Hour",
        "variant_id": VARIANT_ID,
    }


if __name__ == "__main__":
    unittest.main()
