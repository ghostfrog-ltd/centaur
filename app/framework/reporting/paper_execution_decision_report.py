from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = (
    "Read-only paper execution decision report. No paper trades, approvals, "
    "risk gates, or live settings were changed."
)


class PaperExecutionDecisionReport:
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
        from app.framework.reporting.paper_candidate_decision_report import (
            PaperCandidateDecisionReport,
        )

        self.candidate_reporter = PaperCandidateDecisionReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def build_report(self) -> dict[str, Any]:
        candidate, candidate_error = self._candidate_context()
        strategy_id = str(candidate.get("strategy_id", "") or "")
        profile_id = str(candidate.get("profile_id", "") or "")
        timeframe = str(candidate.get("timeframe", "") or "")
        exact_variant_id = str(
            candidate.get("current_paper_candidate")
            or candidate.get("enabled_exact_variant_id")
            or ""
        )
        rows = self.usage_ledger.list_recent_paper_execution_decisions(
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            exact_variant_id=exact_variant_id,
            limit=500,
        )
        rows = self._dedupe_rows(list(rows or []))
        identity = {
            "strategy_id": strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "variant_id": exact_variant_id,
            "exact_variant_id": exact_variant_id,
        }
        non_exact_suppressed = [
            row for row in rows if self._row_is_non_exact_suppressed(row, identity)
        ]
        allocation_suppressed = [
            row
            for row in rows
            if self._row_is_exact_allocation_suppressed(row, identity)
        ]
        exact_rows = [row for row in rows if row not in non_exact_suppressed]
        reason_counts = Counter(
            self._display_block_reason(row, identity)
            for row in rows
            if self._display_block_reason(row, identity)
        )
        symbols = {
            str(row.get("symbol", "") or "").strip().upper()
            for row in exact_rows
            if str(row.get("symbol", "") or "").strip()
        }
        latest = {
            "last_signal_at": self._latest_time(
                exact_rows,
                lambda row: bool(row.get("signal_seen")),
            ),
            "last_proposal_at": self._latest_time(
                exact_rows,
                lambda row: bool(row.get("proposal_created")),
            ),
            "last_blocked_at": self._latest_time(
                exact_rows,
                lambda row: str(row.get("decision", "") or "") == "blocked",
            ),
            "last_order_placed_at": self._latest_time(
                exact_rows,
                lambda row: str(row.get("decision", "") or "") == "placed",
            ),
            "last_order_error_at": self._latest_time(
                exact_rows,
                lambda row: str(row.get("decision", "") or "") == "order_error",
            ),
        }
        runtime_state = self._candidate_runtime_state(
            identity=identity,
            exact_rows=exact_rows,
        )
        return {
            "title": "Paper Execution Decision Report",
            "current_paper_candidate": exact_variant_id,
            "paper_trading_allowed": str(candidate.get("paper_trading_allowed", "no") or "no"),
            "paper_candidate_status": str(candidate.get("paper_candidate_status", "") or ""),
            "candidate_context_error": candidate_error,
            "paper_orders_placed": sum(
                1 for row in exact_rows if str(row.get("decision", "") or "") == "placed"
            ),
            "runtime_decisions_recorded": "yes" if rows else "no",
            "runtime_decision_symbols": len(symbols),
            "symbols_evaluated": len(symbols),
            "signals_seen": sum(1 for row in exact_rows if bool(row.get("signal_seen"))),
            "proposals_created": sum(1 for row in exact_rows if bool(row.get("proposal_created"))),
            "orders_placed": sum(
                1 for row in exact_rows if str(row.get("decision", "") or "") == "placed"
            ),
            "blocked_proposals": sum(
                1 for row in exact_rows if str(row.get("decision", "") or "") == "blocked"
            ),
            "order_errors": sum(
                1 for row in exact_rows if str(row.get("decision", "") or "") == "order_error"
            ),
            "allocation_suppressed_signals": len(allocation_suppressed),
            "non_exact_same_strategy_suppressed_signals": len(non_exact_suppressed),
            "runtime_allocation_suppression": (
                "yes" if allocation_suppressed else "no"
            ),
            "runtime_allocation_suppression_note": self._allocation_suppression_note(
                candidate=candidate,
                rows=allocation_suppressed,
            ),
            "allocation_suppression_examples": [
                self._allocation_suppression_example(row)
                for row in allocation_suppressed[:5]
            ],
            "non_exact_suppression_examples": [
                self._allocation_suppression_example(row)
                for row in non_exact_suppressed[:5]
            ],
            "top_block_reasons": [
                {"reason": reason, "count": count}
                for reason, count in reason_counts.most_common(10)
            ],
            **latest,
            **runtime_state,
            "recent_decisions": rows[:20],
            "approved_candidate_identity": identity,
            "safety_statement": SAFETY_STATEMENT,
        }

    def _candidate_context(self) -> tuple[dict[str, Any], str]:
        direct = self._fallback_candidate_context()
        if str(direct.get("enabled_exact_variant_id", "") or "").strip():
            return direct, ""
        try:
            return dict(self.candidate_reporter.build_report() or {}), ""
        except Exception as exc:  # pragma: no cover - defensive fallback
            return direct, str(exc)

    def _fallback_candidate_context(self) -> dict[str, Any]:
        promotions = list(
            getattr(self.usage_ledger, "list_strategy_promotions", lambda: [])() or []
        )
        approved_promotions = [
            dict(item) for item in promotions if bool(item.get("paper_approved"))
        ]
        approved_promotions.sort(
            key=lambda item: self._sort_time_key(item.get("updated_at")),
            reverse=True,
        )
        for promotion in approved_promotions:
            strategy_id = str(promotion.get("strategy_id", "") or "").strip()
            profile_id = str(promotion.get("profile_id", "") or "").strip()
            definitions = list(
                getattr(
                    self.usage_ledger,
                    "list_strategy_variant_definitions",
                    lambda **_: [],
                )(
                    base_strategy_id=strategy_id,
                    profile_id=profile_id,
                )
                or []
            )
            enabled = [dict(item) for item in definitions if bool(item.get("enabled"))]
            enabled.sort(
                key=lambda item: self._sort_time_key(item.get("created_at")),
                reverse=True,
            )
            if not enabled:
                continue
            selected = enabled[0]
            variant_id = str(selected.get("variant_id", "") or "").strip()
            timeframe = str(selected.get("timeframe", "") or "").strip()
            return {
                "strategy_id": strategy_id,
                "profile_id": profile_id,
                "timeframe": timeframe,
                "current_paper_candidate": variant_id,
                "enabled_exact_variant_id": variant_id,
                "paper_candidate_status": "approved_fallback",
                "paper_trading_allowed": "unknown",
            }
        return {
            "strategy_id": "",
            "profile_id": "",
            "timeframe": "",
            "current_paper_candidate": "",
            "enabled_exact_variant_id": "",
            "paper_candidate_status": "candidate_context_unavailable",
            "paper_trading_allowed": "unknown",
        }

    def _sort_time_key(self, value: Any) -> tuple[int, str]:
        if isinstance(value, datetime):
            return (1, value.isoformat())
        if value in (None, ""):
            return (0, "")
        try:
            return (1, datetime.fromisoformat(str(value).replace("Z", "+00:00")).isoformat())
        except ValueError:
            return (0, str(value))

    def render(self) -> str:
        report = self.build_report()
        lines = [
            str(report.get("title", "Paper Execution Decision Report")),
            f"current_paper_candidate={report.get('current_paper_candidate', '') or ''}",
            f"paper_candidate_status={report.get('paper_candidate_status', '') or ''}",
            f"paper_trading_allowed={report.get('paper_trading_allowed', '') or 'no'}",
            f"runtime_allocation_suppression={report.get('runtime_allocation_suppression', 'no')}",
            f"allocation_suppressed_signals={report.get('allocation_suppressed_signals', 0)}",
            f"non_exact_same_strategy_suppressed_signals={report.get('non_exact_same_strategy_suppressed_signals', 0)}",
            f"paper_orders_placed={report.get('paper_orders_placed', 0)}",
            f"runtime_decisions_recorded={report.get('runtime_decisions_recorded', 'no')}",
            f"symbols_evaluated={report.get('symbols_evaluated', 0)}",
            f"runtime_decision_symbols={report.get('runtime_decision_symbols', 0)}",
            f"candidate_runtime_state={report.get('candidate_runtime_state', 'unknown')}",
            f"candidate_runtime_detail={report.get('candidate_runtime_detail', '-')}",
            f"strategy_evaluation_lane={report.get('strategy_evaluation_lane', '-')}",
            f"market_candidates_evaluated={report.get('market_candidates_evaluated', 0)}",
            f"exact_candidate_candidates_evaluated={report.get('exact_candidate_candidates_evaluated', 0)}",
            f"exact_candidate_profile_source={report.get('exact_candidate_profile_source', '-')}",
            f"exact_candidate_asset_classes={report.get('exact_candidate_asset_classes', '-')}",
            f"runtime_candidate_asset_classes={report.get('runtime_candidate_asset_classes', '-')}",
            f"market_window_detail={report.get('market_window_detail', '-')}",
            f"exact_candidate_top_rejection_reasons={report.get('exact_candidate_top_rejection_reasons', '-')}",
            f"signals_seen={report.get('signals_seen', 0)}",
            f"proposals_created={report.get('proposals_created', 0)}",
            f"orders_placed={report.get('orders_placed', 0)}",
            f"blocked_proposals={report.get('blocked_proposals', 0)}",
            f"order_errors={report.get('order_errors', 0)}",
            "top_block_reasons:",
        ]
        reasons = list(report.get("top_block_reasons", []) or [])
        if reasons:
            lines.extend(
                f"- {item.get('reason', '')}: {item.get('count', 0)}"
                for item in reasons
            )
        else:
            lines.append("- none: 0")
        note = str(report.get("runtime_allocation_suppression_note", "") or "")
        if note:
            lines.append(f"runtime_allocation_suppression_note={note}")
        examples = list(report.get("allocation_suppression_examples", []) or [])
        if examples:
            lines.append("allocation_suppression_examples:")
            lines.extend(
                (
                    f"- {item.get('symbol', '-')}: score={item.get('fitness_composite_score', '-')}"
                    f" threshold={item.get('suppress_threshold_used', '-')}"
                    f" signal_variant={item.get('signal_variant_id', '-')}"
                    f" reason={item.get('allocation_note', '-')}"
                )
                for item in examples
            )
        non_exact_examples = list(report.get("non_exact_suppression_examples", []) or [])
        if non_exact_examples:
            lines.append("non_exact_suppression_examples:")
            lines.extend(
                (
                    f"- {item.get('symbol', '-')}: signal_strategy={item.get('signal_strategy_id', '-')}"
                    f" signal_profile={item.get('signal_profile_id', '-')}"
                    f" signal_timeframe={item.get('signal_timeframe', '-')}"
                    f" signal_variant={item.get('signal_variant_id', '-')}"
                    f" mismatch={item.get('mismatch_reason', '-')}"
                )
                for item in non_exact_examples
            )
        lines.extend(
            [
                f"last_signal_at={self._format_time(report.get('last_signal_at'))}",
                f"last_proposal_at={self._format_time(report.get('last_proposal_at'))}",
                f"last_blocked_at={self._format_time(report.get('last_blocked_at'))}",
                f"last_order_placed_at={self._format_time(report.get('last_order_placed_at'))}",
                f"last_order_error_at={self._format_time(report.get('last_order_error_at'))}",
                "",
                "Recent Decisions",
                "timestamp | symbol | signal_seen | proposal_created | decision | block_reason | detail",
            ]
        )
        recent = list(report.get("recent_decisions", []) or [])
        if recent:
            for row in recent:
                lines.append(
                    " | ".join(
                        [
                            self._format_time(row.get("decision_at")),
                            str(row.get("symbol", "") or "-"),
                            self._display_signal_seen(row, report),
                            "yes" if bool(row.get("proposal_created")) else "no",
                            str(row.get("decision", "") or "-"),
                            self._display_block_reason(
                                row,
                                report.get("approved_candidate_identity", {}),
                            ),
                            self._compact_detail(row),
                        ]
                    )
                )
        else:
            lines.append("- | - | no | no | - | - | no paper runtime decision rows found")
        lines.append(str(report.get("safety_statement", SAFETY_STATEMENT)))
        return "\n".join(lines)

    def _candidate_runtime_state(
        self,
        *,
        identity: dict[str, Any],
        exact_rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        row_state = self._candidate_runtime_state_from_rows(exact_rows)
        tick_state = self._candidate_runtime_state_from_tick_snapshots(identity)
        if self._is_market_window_mismatch_state(tick_state):
            return tick_state
        if row_state:
            if self._is_market_window_mismatch_state(row_state):
                return row_state
            if self._row_state_has_asset_mismatch(row_state):
                return self._market_window_runtime_state_from(row_state)
            return row_state
        if tick_state:
            return tick_state
        return {
            "candidate_runtime_state": "unknown",
            "candidate_runtime_detail": "no runtime decision or strategy evaluation diagnostics found",
            "strategy_evaluation_lane": "",
            "market_candidates_evaluated": 0,
            "exact_candidate_candidates_evaluated": 0,
            "exact_candidate_profile_source": "",
            "exact_candidate_asset_classes": "",
            "runtime_candidate_asset_classes": "",
            "market_window_detail": "",
            "exact_candidate_top_rejection_reasons": "",
        }

    def _candidate_runtime_state_from_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for row in rows:
            if bool(row.get("proposal_created")):
                decision = str(row.get("decision", "") or "")
                if decision == "blocked":
                    state = "proposal_created_but_cfo_blocked"
                elif decision == "placed":
                    state = "proposal_created_and_order_placed"
                elif decision == "order_error":
                    state = "proposal_created_but_broker_error"
                else:
                    state = "proposal_created_but_not_placed"
                return self._row_runtime_state(row, state)
            if bool(row.get("signal_seen")):
                return self._row_runtime_state(
                    row,
                    "exact_candidate_signal_created_but_no_proposal",
                )
            block_reason = str(row.get("block_reason", "") or "")
            if block_reason == "exact_candidate_not_evaluated":
                return self._row_runtime_state(row, "exact_candidate_not_evaluated")
            if block_reason == "exact_candidate_evaluated_no_signal":
                return self._row_runtime_state(
                    row,
                    "exact_candidate_evaluated_but_no_signal",
                )
            if block_reason == "exact_candidate_market_window_incompatible":
                return self._row_runtime_state(
                    row,
                    "paper_candidate_market_window_incompatible",
                )
        return {}

    def _row_runtime_state(self, row: dict[str, Any], state: str) -> dict[str, Any]:
        metadata = row.get("metadata_json", {})
        evaluation = {}
        if isinstance(metadata, dict):
            candidate_evaluation = metadata.get("exact_candidate_evaluation", {})
            if isinstance(candidate_evaluation, dict):
                evaluation = candidate_evaluation
        state_payload = {
            "candidate_runtime_state": state,
            "candidate_runtime_detail": str(row.get("block_reason_detail", "") or state),
            "strategy_evaluation_lane": str(
                evaluation.get("strategy_evaluation_lane", "") or ""
            ),
            "market_candidates_evaluated": int(
                evaluation.get("candidates_evaluated", 0) or 0
            ),
            "exact_candidate_candidates_evaluated": int(
                evaluation.get("candidates_evaluated", 0) or 0
            )
            if state
            in {
                "exact_candidate_evaluated_but_no_signal",
                "paper_candidate_market_window_incompatible",
            }
            else 0,
            "exact_candidate_profile_source": str(
                evaluation.get("profile_source", "") or ""
            ),
            "exact_candidate_asset_classes": self._format_list(
                evaluation.get("asset_classes", [])
            ),
            "runtime_candidate_asset_classes": self._format_asset_counts(
                evaluation.get("runtime_candidate_asset_classes", {})
            ),
            "market_window_detail": self._market_window_detail(evaluation),
            "exact_candidate_top_rejection_reasons": self._format_rejection_reasons(
                evaluation.get("top_rejection_reasons", [])
            ),
        }
        if self._row_state_has_asset_mismatch(state_payload):
            return self._market_window_runtime_state_from(state_payload)
        return state_payload

    def _candidate_runtime_state_from_tick_snapshots(
        self,
        identity: dict[str, Any],
    ) -> dict[str, Any]:
        lister = getattr(self.usage_ledger, "list_recent_tick_runs", None)
        if not callable(lister):
            return {}
        try:
            rows = list(lister(limit=24) or [])
        except Exception:
            return {}
        latest_unknown: dict[str, Any] = {}
        for row in rows:
            snapshot = row.get("state_snapshot_json", {})
            if not isinstance(snapshot, dict):
                continue
            strategy_state = snapshot.get("strategy_signals", {})
            if not isinstance(strategy_state, dict):
                continue
            diagnostic = self._exact_candidate_evaluation_from_strategy_state(
                strategy_state=strategy_state,
                identity=identity,
                snapshot=snapshot,
            )
            if not diagnostic:
                continue
            state = str(diagnostic.get("state", "") or "")
            if state != "evaluation_diagnostics_unavailable":
                return self._strategy_diagnostic_runtime_state(diagnostic)
            if not latest_unknown:
                latest_unknown = self._strategy_diagnostic_runtime_state(diagnostic)
        return latest_unknown

    def _exact_candidate_evaluation_from_strategy_state(
        self,
        *,
        strategy_state: dict[str, Any],
        identity: dict[str, Any],
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rejection_summary = strategy_state.get("rejection_summary", {})
        if not isinstance(rejection_summary, dict):
            rejection_summary = {}
        profile_evaluations = rejection_summary.get("profile_evaluations")
        if not isinstance(profile_evaluations, list):
            profile_evaluations = strategy_state.get("profile_evaluations")
        base = {
            "strategy_evaluation_lane": str(
                strategy_state.get("strategy_evaluation_lane", "") or ""
            ),
            "profiles_tested": int(strategy_state.get("profiles_tested", 0) or 0),
            "candidates_evaluated": int(
                strategy_state.get("candidates_evaluated", 0) or 0
            ),
            **self._snapshot_market_candidate_context(snapshot or {}),
        }
        if not isinstance(profile_evaluations, list):
            return {
                **base,
                "state": "evaluation_diagnostics_unavailable",
            }
        exact = [
            item
            for item in profile_evaluations
            if isinstance(item, dict) and self._item_matches_identity(item, identity)
        ]
        if not exact:
            return {
                **base,
                "state": "exact_candidate_not_evaluated",
                "profile_evaluations_recorded": len(profile_evaluations),
            }
        diagnostic = dict(exact[-1])
        signals_emitted = int(diagnostic.get("signals_emitted", 0) or 0)
        return {
            **base,
            **diagnostic,
            "state": (
                "exact_candidate_signal_created"
                if signals_emitted > 0
                else "exact_candidate_evaluated_but_no_signal"
            ),
        }

    def _strategy_diagnostic_runtime_state(
        self,
        diagnostic: dict[str, Any],
    ) -> dict[str, Any]:
        state = str(diagnostic.get("state", "") or "unknown")
        if state == "exact_candidate_signal_created":
            runtime_state = "exact_candidate_signal_created_before_proposal_check"
        elif self._diagnostic_market_window_incompatible(diagnostic):
            runtime_state = "paper_candidate_market_window_incompatible"
        else:
            runtime_state = state
        return {
            "candidate_runtime_state": runtime_state,
            "candidate_runtime_detail": self._strategy_diagnostic_detail(diagnostic),
            "strategy_evaluation_lane": str(
                diagnostic.get("strategy_evaluation_lane", "") or ""
            ),
            "market_candidates_evaluated": int(
                diagnostic.get("candidates_evaluated", 0) or 0
            ),
            "exact_candidate_candidates_evaluated": (
                int(diagnostic.get("candidates_evaluated", 0) or 0)
                if state
                in {
                    "exact_candidate_evaluated_but_no_signal",
                    "exact_candidate_signal_created",
                }
                else 0
            ),
            "exact_candidate_profile_source": str(
                diagnostic.get("profile_source", "") or ""
            ),
            "exact_candidate_asset_classes": self._format_list(
                diagnostic.get("asset_classes", [])
            ),
            "runtime_candidate_asset_classes": self._format_asset_counts(
                diagnostic.get("runtime_candidate_asset_classes", {})
            ),
            "market_window_detail": self._market_window_detail(diagnostic),
            "exact_candidate_top_rejection_reasons": self._format_rejection_reasons(
                diagnostic.get("top_rejection_reasons", [])
            ),
        }

    def _strategy_diagnostic_detail(self, diagnostic: dict[str, Any]) -> str:
        state = str(diagnostic.get("state", "") or "unknown")
        lane = str(diagnostic.get("strategy_evaluation_lane", "") or "-")
        if state == "exact_candidate_not_evaluated":
            return (
                "exact paper candidate profile was not tested in strategy evaluation"
                f" | strategy_evaluation_lane={lane}"
                f" | profiles_tested={diagnostic.get('profiles_tested', 0)}"
                f" | candidates_evaluated={diagnostic.get('candidates_evaluated', 0)}"
            )
        if state == "exact_candidate_evaluated_but_no_signal":
            if self._diagnostic_market_window_incompatible(diagnostic):
                return (
                    "exact paper candidate evaluated against runtime candidates with no eligible asset class"
                    f" | strategy_evaluation_lane={lane}"
                    f" | candidates_evaluated={diagnostic.get('candidates_evaluated', 0)}"
                    f" | {self._market_window_detail(diagnostic)}"
                    f" | top_rejection_reasons={self._format_rejection_reasons(diagnostic.get('top_rejection_reasons', [])) or '-'}"
                )
            return (
                "exact paper candidate evaluated but emitted no signal"
                f" | strategy_evaluation_lane={lane}"
                f" | candidates_evaluated={diagnostic.get('candidates_evaluated', 0)}"
                f" | signals_emitted={diagnostic.get('signals_emitted', 0)}"
                f" | top_rejection_reasons={self._format_rejection_reasons(diagnostic.get('top_rejection_reasons', [])) or '-'}"
            )
        return state

    def _item_matches_identity(
        self,
        item: dict[str, Any],
        identity: dict[str, Any],
    ) -> bool:
        strategy_id = str(
            item.get("strategy_id", "") or item.get("base_strategy_id", "") or ""
        ).strip()
        if strategy_id != str(identity.get("strategy_id", "") or "").strip():
            return False
        profile_id = str(item.get("profile_id", "") or "").strip()
        if profile_id != str(identity.get("profile_id", "") or "").strip():
            return False
        variant_id = str(
            item.get("variant_id", "")
            or item.get("exact_variant_id", "")
            or ""
        ).strip()
        if variant_id != str(
            identity.get("exact_variant_id", "") or identity.get("variant_id", "") or ""
        ).strip():
            return False
        timeframe = str(item.get("timeframe", "") or "").strip()
        identity_timeframe = str(identity.get("timeframe", "") or "").strip()
        if timeframe and identity_timeframe and timeframe != identity_timeframe:
            return False
        return True

    def _snapshot_market_candidate_context(
        self,
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        context_enrichment = snapshot.get("context_enrichment", {})
        if not isinstance(context_enrichment, dict):
            context_enrichment = {}
        candidates = context_enrichment.get("candidates", [])
        if not isinstance(candidates, list) or not candidates:
            market_scan = snapshot.get("market_scan", {})
            if isinstance(market_scan, dict):
                candidates = market_scan.get("selected_candidates", [])
        market_gate = snapshot.get("market_gate", {})
        if not isinstance(market_gate, dict):
            market_gate = {}
        return {
            "runtime_candidate_asset_classes": self._asset_class_counts(candidates),
            "market_window": {
                "reason": str(market_gate.get("reason", "") or ""),
                "equity_ready": bool(market_gate.get("equity_scan_ready")),
                "crypto_ready": bool(market_gate.get("crypto_scan_ready")),
                "equity_reason": str(market_gate.get("equity_reason", "") or ""),
                "crypto_reason": str(market_gate.get("crypto_reason", "") or ""),
            },
        }

    def _diagnostic_market_window_incompatible(
        self,
        diagnostic: dict[str, Any],
    ) -> bool:
        if str(diagnostic.get("state", "") or "") != "exact_candidate_evaluated_but_no_signal":
            return False
        if int(diagnostic.get("signals_emitted", 0) or 0) > 0:
            return False
        candidates_evaluated = int(diagnostic.get("candidates_evaluated", 0) or 0)
        if candidates_evaluated <= 0:
            return False
        profile_assets = {
            str(item).strip().lower()
            for item in diagnostic.get("asset_classes", []) or []
            if str(item).strip()
        }
        runtime_assets = self._positive_asset_classes(
            diagnostic.get("runtime_candidate_asset_classes", {})
        )
        if profile_assets and runtime_assets and profile_assets.isdisjoint(runtime_assets):
            return True
        reason_counts = self._rejection_reason_counts(
            diagnostic.get("top_rejection_reasons", [])
        )
        return int(reason_counts.get("asset_class_not_allowed", 0) or 0) >= candidates_evaluated

    def _is_market_window_mismatch_state(self, state: dict[str, Any]) -> bool:
        return (
            str(state.get("candidate_runtime_state", "") or "")
            == "paper_candidate_market_window_incompatible"
        )

    def _row_state_has_asset_mismatch(self, state: dict[str, Any]) -> bool:
        if str(state.get("candidate_runtime_state", "") or "") not in {
            "exact_candidate_evaluated_but_no_signal",
            "paper_candidate_market_window_incompatible",
        }:
            return False
        candidates_evaluated = int(
            state.get("exact_candidate_candidates_evaluated")
            or state.get("market_candidates_evaluated")
            or 0
        )
        if candidates_evaluated <= 0:
            return False
        reason_counts = self._rejection_reason_counts_from_text(
            str(state.get("exact_candidate_top_rejection_reasons", "") or "")
        )
        if int(reason_counts.get("asset_class_not_allowed", 0) or 0) >= candidates_evaluated:
            return True
        profile_assets = self._asset_classes_from_text(
            str(state.get("exact_candidate_asset_classes", "") or "")
        )
        runtime_assets = self._asset_classes_from_counts_text(
            str(state.get("runtime_candidate_asset_classes", "") or "")
        )
        return bool(profile_assets and runtime_assets and profile_assets.isdisjoint(runtime_assets))

    def _market_window_runtime_state_from(self, state: dict[str, Any]) -> dict[str, Any]:
        detail = str(state.get("market_window_detail", "") or "")
        reasons = str(state.get("exact_candidate_top_rejection_reasons", "") or "")
        if not detail or detail == "-":
            detail = "paper candidate asset_class=unknown, available runtime candidates asset_class=unknown"
        return {
            **state,
            "candidate_runtime_state": "paper_candidate_market_window_incompatible",
            "candidate_runtime_detail": (
                "exact paper candidate evaluated against runtime candidates with no eligible asset class"
                f" | {detail}"
                f" | top_rejection_reasons={reasons or '-'}"
            ),
        }

    def _asset_class_counts(self, candidates: Any) -> dict[str, int]:
        if not isinstance(candidates, list):
            return {}
        counts: dict[str, int] = {}
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            asset_class = str(candidate.get("asset_class", "") or "").strip().lower()
            if not asset_class:
                asset_class = "unknown"
            counts[asset_class] = counts.get(asset_class, 0) + 1
        return counts

    def _positive_asset_classes(self, value: Any) -> set[str]:
        if not isinstance(value, dict):
            return set()
        return {
            str(asset_class).strip().lower()
            for asset_class, count in value.items()
            if str(asset_class).strip() and int(count or 0) > 0
        }

    def _format_asset_counts(self, value: Any) -> str:
        if not isinstance(value, dict) or not value:
            return ""
        parts = [
            f"{str(asset_class).strip().lower()}:{int(count or 0)}"
            for asset_class, count in sorted(value.items())
            if str(asset_class).strip() and int(count or 0) > 0
        ]
        return ",".join(parts)

    def _format_list(self, value: Any) -> str:
        if not isinstance(value, list):
            return ""
        return ",".join(str(item).strip().lower() for item in value if str(item).strip())

    def _market_window_detail(self, diagnostic: dict[str, Any]) -> str:
        profile_assets = self._format_list(diagnostic.get("asset_classes", [])) or "unknown"
        runtime_assets = (
            self._format_asset_counts(diagnostic.get("runtime_candidate_asset_classes", {}))
            or "unknown"
        )
        market_window = diagnostic.get("market_window", {})
        if not isinstance(market_window, dict):
            market_window = {}
        return (
            f"paper candidate asset_class={profile_assets}, "
            f"available runtime candidates asset_class={runtime_assets}, "
            f"equity_ready={str(bool(market_window.get('equity_ready'))).lower()}, "
            f"crypto_ready={str(bool(market_window.get('crypto_ready'))).lower()}, "
            f"market_reason={market_window.get('reason', '-') or '-'}"
        )

    def _rejection_reason_counts(self, reasons: Any) -> dict[str, int]:
        counts: dict[str, int] = {}
        if not isinstance(reasons, list):
            return counts
        for item in reasons:
            if not isinstance(item, dict):
                continue
            reason = str(item.get("reason", "") or "").strip()
            if not reason:
                continue
            counts[reason] = int(item.get("count", 0) or 0)
        return counts

    def _rejection_reason_counts_from_text(self, text: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for part in str(text or "").split(","):
            if ":" not in part:
                continue
            reason, count = part.rsplit(":", 1)
            try:
                counts[reason.strip()] = int(count.strip())
            except ValueError:
                continue
        return counts

    def _asset_classes_from_text(self, text: str) -> set[str]:
        return {
            item.strip().lower()
            for item in str(text or "").split(",")
            if item.strip()
        }

    def _asset_classes_from_counts_text(self, text: str) -> set[str]:
        classes: set[str] = set()
        for part in str(text or "").split(","):
            if ":" not in part:
                continue
            asset_class, count = part.rsplit(":", 1)
            try:
                if int(count.strip()) > 0:
                    classes.add(asset_class.strip().lower())
            except ValueError:
                continue
        return classes

    def _format_rejection_reasons(self, reasons: Any) -> str:
        if not isinstance(reasons, list):
            return ""
        parts = []
        for item in reasons[:3]:
            if not isinstance(item, dict):
                continue
            reason = str(item.get("reason", "") or "")
            if not reason:
                continue
            parts.append(f"{reason}:{item.get('count', 0)}")
        return ",".join(parts)

    def _latest_time(
        self,
        rows: list[dict[str, Any]],
        predicate: Any,
    ) -> datetime | None:
        for row in rows:
            if predicate(row):
                value = row.get("decision_at")
                return value if isinstance(value, datetime) else None
        return None

    def _format_time(self, value: Any) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if value in (None, ""):
            return "-"
        return str(value)

    def _compact_detail(self, row: dict[str, Any]) -> str:
        detail = str(row.get("block_reason_detail", "") or "").strip()
        metadata = row.get("metadata_json", {})
        if isinstance(metadata, dict):
            signal = metadata.get("signal", {})
            if isinstance(signal, dict):
                check = signal.get("allocation_identity_check", {})
                if isinstance(check, dict):
                    mismatch = str(check.get("mismatch_reason", "") or "")
                    if mismatch and len(detail) < 72:
                        detail = f"{detail} | mismatch={mismatch}".strip()
        if not detail:
            if isinstance(metadata, dict):
                detail = str(
                    metadata.get("raw_reason")
                    or metadata.get("execution_status")
                    or metadata.get("cfo_reason")
                    or ""
                ).strip()
        if len(detail) > 96:
            return f"{detail[:93]}..."
        return detail or "-"

    def _dedupe_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, ...]] = set()
        for row in rows:
            key = (
                str(row.get("tick_id", "") or ""),
                str(row.get("strategy_id", "") or ""),
                str(row.get("profile_id", "") or ""),
                str(row.get("timeframe", "") or ""),
                str(row.get("exact_variant_id", "") or row.get("variant_id", "") or ""),
                str(row.get("symbol", "") or "").upper(),
                str(row.get("decision", "") or ""),
                str(row.get("block_reason", "") or ""),
                str(row.get("order_id", "") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(row)
        return deduped

    def _allocation_suppression_note(
        self,
        *,
        candidate: dict[str, Any],
        rows: list[dict[str, Any]],
    ) -> str:
        if not rows:
            return ""
        if str(candidate.get("paper_trading_allowed", "no") or "no") == "yes":
            return (
                "paper candidate approved, but runtime allocation suppression is currently "
                "preventing proposals"
            )
        return "candidate signal suppressed by runtime allocation before proposal creation"

    def _allocation_suppression_example(self, row: dict[str, Any]) -> dict[str, Any]:
        metadata = row.get("metadata_json", {})
        signal = metadata.get("signal", {}) if isinstance(metadata, dict) else {}
        if not isinstance(signal, dict):
            signal = {}
        check = signal.get("allocation_identity_check", {})
        if not isinstance(check, dict):
            check = {}
        return {
            "symbol": str(row.get("symbol", "") or "-"),
            "signal_strategy_id": signal.get("strategy_id", "-"),
            "signal_profile_id": signal.get("profile_id", "-"),
            "signal_timeframe": signal.get("timeframe", "-"),
            "signal_variant_id": signal.get("variant_id")
            or signal.get("exact_variant_id")
            or "-",
            "mismatch_reason": check.get("mismatch_reason", "-"),
            "fitness_composite_score": signal.get("fitness_composite_score", "-"),
            "suppress_threshold_used": signal.get("suppress_threshold_used", "-"),
            "allocation_note": signal.get("allocation_note")
            or row.get("block_reason_detail")
            or "-",
        }

    def _row_is_exact_allocation_suppressed(
        self,
        row: dict[str, Any],
        identity: dict[str, Any],
    ) -> bool:
        if not self._row_is_allocation_suppressed(row):
            return False
        return self._row_signal_matches_identity(row, identity)

    def _row_is_non_exact_suppressed(
        self,
        row: dict[str, Any],
        identity: dict[str, Any],
    ) -> bool:
        if str(row.get("block_reason", "") or "") == "non_paper_candidate_signal_suppressed":
            return True
        if not self._row_is_allocation_suppressed(row):
            return False
        metadata = row.get("metadata_json", {})
        signal = metadata.get("signal", {}) if isinstance(metadata, dict) else {}
        if not isinstance(signal, dict) or not signal:
            return False
        return not self._row_signal_matches_identity(row, identity)

    def _row_is_allocation_suppressed(self, row: dict[str, Any]) -> bool:
        return (
            str(row.get("block_reason", "") or "") == "allocation_suppressed"
            or "allocation_status=suppressed"
            in str(row.get("block_reason_detail", "") or "")
        )

    def _row_signal_matches_identity(
        self,
        row: dict[str, Any],
        identity: dict[str, Any],
    ) -> bool:
        metadata = row.get("metadata_json", {})
        signal = metadata.get("signal", {}) if isinstance(metadata, dict) else {}
        if not isinstance(signal, dict) or not signal:
            return True
        strategy_id = str(signal.get("strategy_id", "") or "").strip()
        profile_id = str(signal.get("profile_id", "") or "").strip()
        variant_id = str(
            signal.get("variant_id")
            or signal.get("exact_variant_id")
            or ""
        ).strip()
        if strategy_id != str(identity.get("strategy_id", "") or "").strip():
            return False
        if profile_id != str(identity.get("profile_id", "") or "").strip():
            return False
        if variant_id != str(identity.get("exact_variant_id", "") or identity.get("variant_id", "") or "").strip():
            return False
        signal_timeframe = str(signal.get("timeframe", "") or "").strip()
        identity_timeframe = str(identity.get("timeframe", "") or "").strip()
        if signal_timeframe and identity_timeframe and signal_timeframe != identity_timeframe:
            return False
        return True

    def _display_block_reason(
        self,
        row: dict[str, Any],
        identity: dict[str, Any],
    ) -> str:
        if self._row_is_non_exact_suppressed(row, identity):
            return "non_paper_candidate_signal_suppressed"
        return str(row.get("block_reason", "") or "").strip() or "none"

    def _display_signal_seen(
        self,
        row: dict[str, Any],
        report: dict[str, Any],
    ) -> str:
        identity = report.get("approved_candidate_identity", {})
        if isinstance(identity, dict) and self._row_is_non_exact_suppressed(row, identity):
            return "non_exact"
        return "yes" if bool(row.get("signal_seen")) else "no"
