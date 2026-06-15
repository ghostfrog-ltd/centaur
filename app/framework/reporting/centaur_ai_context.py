from __future__ import annotations

import ast
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.framework.runtime.paper_execution_contract import (
    EXACT_REPLAY_CONTRACT_POLICY,
    execution_contract_from_variant_definition,
)
from app.framework.runtime.settings import PROJECT_ROOT, RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger
from app.framework.strategies.registry import build_strategy_registry


REPORT_DIR = PROJECT_ROOT / "storage" / "reports" / "ai_context"
MARKDOWN_REPORT_PATH = REPORT_DIR / "centaur-ai-context-latest.md"
JSON_REPORT_PATH = REPORT_DIR / "centaur-ai-context-latest.json"
UNKNOWN = "unknown"
UNKNOWN_SOURCE = "unknown: source not found"
AVAILABLE_LANES = ("current", "paper", "live", "both")


class CentaurAIContextReport:
    """Build the pasteable AI context report from code and read-only state."""

    REQUIRED_SECTION_TITLES = (
        "Fresh Chat Summary",
        "Current Candidate Trade Rules",
        "Prime Directive / Product Goal",
        "Current Operating Model Summary",
        "Current CLI Commands",
        "Heartbeat Tick Flow",
        "Research Flow",
        "Strategy/Candidate/Proposal Flow",
        "Paper Execution Flow",
        "Live Execution Flow",
        "Position Exit Flow",
        "Market Close / Overnight Behaviour",
        "Runtime Env / Config Snapshot",
        "Authoritative State Stores",
        "Current Effective State",
        "Known Unknowns",
        "Do Not Guess Instructions",
        "Current System Architecture",
        "Key Terms",
        "Proposal Lifecycle / Execution Gate Map",
        "Trade Rules / Entry and Exit Contract",
        "Current Promotion Gates",
        "Current Strategy / Template Inventory",
        "Current Research State From Database",
        "Latest Evidence Summary",
        "Safety Model",
        "Suggested Next Action",
    )

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: Any | None = None,
        ledger_factory: Callable[[], Any] | None = None,
        project_root: Path | None = None,
        report_dir: Path | None = None,
        lane: str = "current",
    ) -> None:
        self.config = config or load_runtime_config()
        self._usage_ledger = usage_ledger
        self._ledger_factory = ledger_factory
        self.project_root = project_root or PROJECT_ROOT
        self.report_dir = report_dir or (self.project_root / "storage" / "reports" / "ai_context")
        self.selected_lane = self._normalize_lane(lane)
        self.lane_metadata = self._lane_metadata()

    def write_latest(self) -> dict[str, Any]:
        report = self.build_report()
        markdown = self.render_markdown(report)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        markdown_path = self.report_dir / "centaur-ai-context-latest.md"
        json_path = self.report_dir / "centaur-ai-context-latest.json"
        markdown_path.write_text(markdown, encoding="utf-8")
        json_path.write_text(
            json.dumps(report, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        return {
            "status": "ok",
            "markdown_path": str(markdown_path),
            "json_path": str(json_path),
            "generated_at": report["generated_at"],
            "selected_lane": report["selected_lane"],
            "primary_explained_lane": report["primary_explained_lane"],
        }

    def build_report(self) -> dict[str, Any]:
        generated_at = datetime.now().astimezone().isoformat()
        ledger_result = self._build_ledger()
        ledger = ledger_result.get("ledger")
        db_available = bool(ledger)
        db_error = str(ledger_result.get("error", "") or "")
        db_snapshot = self._bounded_db_snapshot(
            ledger=ledger,
            db_available=db_available,
            db_error=db_error,
        )
        db_summary = self._current_db_state(
            snapshot=db_snapshot,
        )
        evidence = self._latest_evidence_summary(
            snapshot=db_snapshot,
            db_summary=db_summary,
        )
        safety = self._safety_model(
            snapshot=db_snapshot,
            db_summary=db_summary,
        )
        proposal_lifecycle = self._proposal_lifecycle_execution_gate_map_section(
            snapshot=db_snapshot,
            db_summary=db_summary,
        )
        trade_rules = self._trade_rules_entry_exit_contract_section(
            snapshot=db_snapshot,
            ledger=ledger,
        )
        operating_summary = self._current_operating_model_summary_section(
            snapshot=db_snapshot,
            db_summary=db_summary,
            proposal_lifecycle=proposal_lifecycle,
            trade_rules=trade_rules,
        )
        heartbeat_flow = self._heartbeat_tick_flow_section(snapshot=db_snapshot)
        research_flow = self._research_flow_section(snapshot=db_snapshot)
        strategy_flow = self._strategy_candidate_proposal_flow_section(
            snapshot=db_snapshot,
            proposal_lifecycle=proposal_lifecycle,
        )
        paper_execution_flow = self._paper_execution_flow_section(
            snapshot=db_snapshot,
            proposal_lifecycle=proposal_lifecycle,
        )
        live_execution_flow = self._live_execution_flow_section(
            snapshot=db_snapshot,
            proposal_lifecycle=proposal_lifecycle,
        )
        position_exit_flow = self._position_exit_flow_section(
            snapshot=db_snapshot,
            trade_rules=trade_rules,
        )
        market_close_behaviour = self._market_close_overnight_behaviour_section(
            trade_rules=trade_rules,
        )
        runtime_config = self._runtime_env_config_snapshot_section()
        state_stores = self._authoritative_state_stores_section(snapshot=db_snapshot)
        current_effective_state = self._current_effective_state_section(
            snapshot=db_snapshot,
            db_summary=db_summary,
            proposal_lifecycle=proposal_lifecycle,
            trade_rules=trade_rules,
        )
        known_unknowns = self._known_unknowns_section(
            snapshot=db_snapshot,
            proposal_lifecycle=proposal_lifecycle,
            trade_rules=trade_rules,
        )
        fresh_chat_summary = self._fresh_chat_summary_section(
            snapshot=db_snapshot,
            db_summary=db_summary,
            proposal_lifecycle=proposal_lifecycle,
            trade_rules=trade_rules,
        )

        return {
            "title": "Centaur AI Context",
            "generated_at": generated_at,
            "selected_lane": self.lane_metadata["selected_lane"],
            "primary_explained_lane": self.lane_metadata["primary_explained_lane"],
            "available_lanes": self.lane_metadata["available_lanes"],
            "lane_selection_reason": self.lane_metadata["lane_selection_reason"],
            "fresh_chat_summary": fresh_chat_summary,
            "report_paths": {
                "markdown": str(self.report_dir / "centaur-ai-context-latest.md"),
                "json": str(self.report_dir / "centaur-ai-context-latest.json"),
            },
            "sections": {
                "fresh_chat_summary": fresh_chat_summary,
                "current_candidate_trade_rules": trade_rules.get("current_candidate_trade_rules", {}),
                "prime_directive_product_goal": self._prime_directive_section(),
                "current_operating_model_summary": operating_summary,
                "current_cli_commands": self._cli_commands_section(),
                "heartbeat_tick_flow": heartbeat_flow,
                "research_flow": research_flow,
                "strategy_candidate_proposal_flow": strategy_flow,
                "paper_execution_flow": paper_execution_flow,
                "live_execution_flow": live_execution_flow,
                "position_exit_flow": position_exit_flow,
                "market_close_overnight_behaviour": market_close_behaviour,
                "runtime_env_config_snapshot": runtime_config,
                "authoritative_state_stores": state_stores,
                "current_effective_state": current_effective_state,
                "known_unknowns": known_unknowns,
                "do_not_guess": self._do_not_guess_section(),
                "current_system_architecture": self._architecture_section(),
                "key_terms": self._key_terms_section(),
                "proposal_lifecycle_execution_gate_map": proposal_lifecycle,
                "trade_rules_entry_exit_contract": trade_rules,
                "current_promotion_gates": self._promotion_gates_section(),
                "current_strategy_template_inventory": self._strategy_inventory_section(
                    snapshot=db_snapshot,
                ),
                "current_research_state_from_database": db_summary,
                "latest_evidence_summary": evidence,
                "safety_model": safety,
                "suggested_next_action": self._suggested_next_action(
                    db_summary=db_summary,
                ),
            },
        }

    def render_markdown(self, report: dict[str, Any]) -> str:
        sections = dict(report.get("sections", {}) or {})
        lines: list[str] = [
            "# Centaur AI Context",
            "",
            f"generated_at: {report.get('generated_at', UNKNOWN)}",
            f"markdown_report_path: {report.get('report_paths', {}).get('markdown', UNKNOWN)}",
            f"json_report_path: {report.get('report_paths', {}).get('json', UNKNOWN)}",
            f"selected_lane: {report.get('selected_lane', UNKNOWN)}",
            f"primary_explained_lane: {report.get('primary_explained_lane', UNKNOWN)}",
            f"available_lanes: {self._render_value(report.get('available_lanes', []))}",
            f"lane_selection_reason: {report.get('lane_selection_reason', UNKNOWN)}",
            f"centaur_mode: {str(getattr(self.config, 'centaur_mode', '') or UNKNOWN)}",
            f"centaur_environment: {str(getattr(self.config, 'centaur_environment', '') or UNKNOWN)}",
            "lane_note: CENTAUR_MODE/CENTAUR_ENVIRONMENT are runtime environment fields; report lane is only paper/live reporting focus; shadow/replay are research/watch-only layers.",
            "live_mode_warning: CENTAUR_MODE=live does not mean live trading is allowed. Live requires independent live approval, live_execution_enabled=true, kill switch off, and live guard pass.",
            "",
        ]
        lines.extend(self._render_fresh_chat_summary(sections["fresh_chat_summary"]))
        lines.extend(self._render_current_candidate_trade_rules(sections["current_candidate_trade_rules"]))
        lines.extend(self._render_prime(sections["prime_directive_product_goal"]))
        lines.extend(self._render_operating_model_summary(sections["current_operating_model_summary"]))
        lines.extend(self._render_cli(sections["current_cli_commands"]))
        lines.extend(self._render_operating_flow("Heartbeat Tick Flow", sections["heartbeat_tick_flow"]))
        lines.extend(self._render_operating_flow("Research Flow", sections["research_flow"]))
        lines.extend(self._render_operating_flow("Strategy/Candidate/Proposal Flow", sections["strategy_candidate_proposal_flow"]))
        lines.extend(self._render_operating_flow("Paper Execution Flow", sections["paper_execution_flow"], lane="paper"))
        lines.extend(self._render_operating_flow("Live Execution Flow", sections["live_execution_flow"], lane="live"))
        lines.extend(self._render_operating_flow("Position Exit Flow", sections["position_exit_flow"], lane="exit"))
        lines.extend(self._render_operating_flow("Market Close / Overnight Behaviour", sections["market_close_overnight_behaviour"], lane="market_close"))
        lines.extend(self._render_runtime_config(sections["runtime_env_config_snapshot"]))
        lines.extend(self._render_authoritative_state_stores(sections["authoritative_state_stores"]))
        lines.extend(self._render_current_effective_state(sections["current_effective_state"]))
        lines.extend(self._render_known_unknowns(sections["known_unknowns"]))
        lines.extend(self._render_do_not_guess(sections["do_not_guess"]))
        lines.extend(self._render_architecture(sections["current_system_architecture"]))
        lines.extend(self._render_key_terms(sections["key_terms"]))
        lines.extend(self._render_proposal_lifecycle(sections["proposal_lifecycle_execution_gate_map"]))
        lines.extend(self._render_trade_rules(sections["trade_rules_entry_exit_contract"]))
        lines.extend(self._render_gates(sections["current_promotion_gates"]))
        lines.extend(self._render_inventory(sections["current_strategy_template_inventory"]))
        lines.extend(self._render_db_state(sections["current_research_state_from_database"]))
        lines.extend(self._render_evidence(sections["latest_evidence_summary"]))
        lines.extend(self._render_safety(sections["safety_model"]))
        lines.extend(self._render_suggested_next_action(sections["suggested_next_action"]))
        return "\n".join(lines).rstrip() + "\n"

    def _normalize_lane(self, lane: str) -> str:
        normalized = str(lane or "current").strip().lower()
        if normalized not in AVAILABLE_LANES:
            return "current"
        return normalized

    def _lane_metadata(self) -> dict[str, Any]:
        selected = self.selected_lane
        paper_enabled = bool(getattr(self.config, "paper_execution_enabled", False))
        paper_kill = bool(getattr(self.config, "paper_execution_kill_switch", True))
        live_enabled = bool(getattr(self.config, "live_execution_enabled", False))
        live_kill = bool(getattr(self.config, "live_execution_kill_switch", True))
        if selected == "paper":
            primary = "paper"
            reason = "selected_lane=paper"
        elif selected == "live":
            primary = "live"
            reason = "selected_lane=live; live is separately gated and does not inherit paper approval"
        elif selected == "both":
            primary = "both"
            reason = "selected_lane=both"
        elif paper_enabled and (not live_enabled or live_kill):
            primary = "paper"
            reason = (
                "paper_execution_enabled=true and "
                f"live_execution_enabled={str(live_enabled).lower()}/"
                f"live_execution_kill_switch={str(live_kill).lower()}"
            )
        elif live_enabled and not live_kill and not paper_enabled:
            primary = "live"
            reason = "live_execution_enabled=true/live_execution_kill_switch=false and paper_execution_enabled=false"
        elif paper_enabled and live_enabled and not live_kill:
            primary = "both"
            reason = "paper_execution_enabled=true and live_execution_enabled=true/live_execution_kill_switch=false"
        else:
            primary = "current"
            reason = "no execution lane is fully active from config"
        return {
            "selected_lane": selected,
            "primary_explained_lane": primary,
            "available_lanes": list(AVAILABLE_LANES),
            "lane_selection_reason": reason,
        }

    def _lane_has_detail(self, lane: str) -> bool:
        selected = self.lane_metadata["selected_lane"]
        primary = self.lane_metadata["primary_explained_lane"]
        if selected == "both" or primary == "both":
            return lane in {"paper", "live"}
        if selected in {"paper", "live"}:
            return lane == selected
        return primary == lane

    def _lane_summary(self, lane: str) -> dict[str, Any]:
        if lane == "paper":
            return {
                "lane": "paper",
                "detail_level": "summary_only",
                "paper_execution_enabled": bool(getattr(self.config, "paper_execution_enabled", False)),
                "paper_execution_kill_switch": bool(getattr(self.config, "paper_execution_kill_switch", True)),
                "broker_route": {
                    "equity": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
                    "crypto": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
                },
            }
        return {
            "lane": "live",
            "detail_level": "summary_only",
            "live_execution_enabled": bool(getattr(self.config, "live_execution_enabled", False)),
            "live_execution_kill_switch": bool(getattr(self.config, "live_execution_kill_switch", True)),
            "live_execution_activation_ack": str(getattr(self.config, "live_execution_activation_ack", "") or ""),
            "live_does_not_inherit_paper_approval": "yes",
            "broker_route": {
                "equity": str(getattr(self.config, "live_execution_equity_broker_id", "") or UNKNOWN),
                "crypto": str(getattr(self.config, "live_execution_crypto_broker_id", "") or UNKNOWN),
            },
        }

    def _build_ledger(self) -> dict[str, Any]:
        if self._usage_ledger is not None:
            return {"ledger": self._usage_ledger, "error": ""}
        try:
            if self._ledger_factory is not None:
                return {"ledger": self._ledger_factory(), "error": ""}
            return {
                "ledger": UsageLedger(
                    config=self.config,
                    read_only=True,
                    skip_schema_bootstrap=True,
                    query_timeout_ms=15_000,
                    lock_timeout_ms=None,
                ),
                "error": "",
            }
        except Exception as exc:  # pragma: no cover - exercised through injected failure
            return {"ledger": None, "error": f"{type(exc).__name__}: {exc}"}

    def _bounded_db_snapshot(
        self,
        *,
        ledger: Any | None,
        db_available: bool,
        db_error: str,
    ) -> dict[str, Any]:
        if not db_available or ledger is None:
            return {
                "db_available": "no",
                "db_error": db_error or "database_unavailable",
                "promotions": [],
                "definitions": [],
                "evaluations": [],
                "recent_orders": [],
                "recent_proposals": [],
                "recent_proposals_source": UNKNOWN_SOURCE,
                "recent_router_intents": [],
                "recent_router_intents_source": UNKNOWN_SOURCE,
                "recent_tick_runs": [],
                "latest_research_cycle": {},
                "latest_research_decisions": [],
            }
        recent_tick_runs = self._safe_list(
            ledger,
            lambda: ledger.list_recent_tick_runs(limit=200),
            default=[],
        )
        latest_research_cycle = self._latest_research_cycle_from_rows(recent_tick_runs)
        cycle_id = str(latest_research_cycle.get("tick_id", "") or "")
        latest_research_decisions = self._safe_list(
            ledger,
            lambda: ledger.list_research_cycle_decisions(cycle_id=cycle_id, limit=500)
            if cycle_id
            else ledger.list_latest_research_cycle_decisions(),
            default=[],
        )
        if not latest_research_decisions:
            latest_research_decisions = self._safe_list(
                ledger,
                lambda: ledger.list_latest_research_cycle_decisions(),
                default=[],
            )
        definitions = self._safe_list(
            ledger,
            lambda: ledger.list_strategy_variant_definitions(),
            default=[],
        )
        evaluations = self._safe_list(
            ledger,
            lambda: ledger.list_strategy_variant_evaluations(limit=1000),
            default=[],
        )
        promotions = self._safe_list(
            ledger,
            lambda: ledger.list_strategy_promotions(),
            default=[],
        )
        recent_orders = self._safe_list(
            ledger,
            lambda: ledger.list_recent_execution_lane_trade_orders(limit=1000),
            default=[],
        )
        recent_proposal_reader = getattr(ledger, "list_recent_shadow_trade_proposals", None)
        recent_proposals = self._safe_list(
            ledger,
            lambda: recent_proposal_reader(limit=1000),
            default=[],
            enabled=callable(recent_proposal_reader),
        )
        recent_router_intent_reader = getattr(ledger, "list_recent_execution_router_intents", None)
        recent_router_intents = self._safe_list(
            ledger,
            lambda: recent_router_intent_reader(limit=1000),
            default=[],
            enabled=callable(recent_router_intent_reader),
        )
        best_evaluation = self._best_evaluation(evaluations)
        return {
            "db_available": "yes",
            "db_error": "",
            "db_backend": str(getattr(ledger, "backend_detail", getattr(ledger, "backend", UNKNOWN)) or UNKNOWN),
            "promotions": promotions,
            "definitions": definitions,
            "evaluations": evaluations,
            "recent_orders": recent_orders,
            "recent_proposals": recent_proposals,
            "recent_proposals_source": (
                "UsageLedger.list_recent_shadow_trade_proposals(limit=1000)"
                if callable(recent_proposal_reader)
                else UNKNOWN_SOURCE
            ),
            "recent_router_intents": recent_router_intents,
            "recent_router_intents_source": (
                "UsageLedger.list_recent_execution_router_intents(limit=1000)"
                if callable(recent_router_intent_reader)
                else UNKNOWN_SOURCE
            ),
            "recent_tick_runs": recent_tick_runs,
            "latest_research_cycle": latest_research_cycle,
            "latest_research_decisions": latest_research_decisions,
            "best_evaluation": best_evaluation,
            "best_candidate": self._identity_from_evaluation(best_evaluation),
            "best_evaluation_failure_reasons": self._failure_reasons_for_evaluation(best_evaluation),
        }

    def _latest_research_cycle_from_rows(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        for row in rows:
            snapshot = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            run = snapshot.get("run", {}) if isinstance(snapshot, dict) else {}
            if str(run.get("pipeline", "") or "") == "research_cycle":
                return dict(row)
        return {}

    def _best_evaluation(self, evaluations: list[dict[str, Any]]) -> dict[str, Any]:
        rows = [dict(row) for row in evaluations if str(row.get("variant_id", "") or "").strip()]
        if not rows:
            return {}

        def key(row: dict[str, Any]) -> tuple[Any, ...]:
            recommended = str(row.get("recommended_status", "") or "")
            return (
                1 if recommended == "paper_candidate_requires_manual_approval" else 0,
                1 if bool(row.get("beats_thresholds")) else 0,
                float(row.get("net_return_after_costs", 0.0) or 0.0),
                float(row.get("win_rate", 0.0) or 0.0),
                int(row.get("sample_size", 0) or 0),
                str(row.get("evaluated_at", "") or ""),
            )

        return max(rows, key=key)

    def _identity_from_evaluation(self, evaluation: dict[str, Any]) -> str:
        if not evaluation:
            return UNKNOWN
        return (
            f"{str(evaluation.get('base_strategy_id', '') or '')}/"
            f"{str(evaluation.get('profile_id', '') or '')}/"
            f"{str(evaluation.get('timeframe', '') or '')}/"
            f"{str(evaluation.get('variant_id', '') or '')}"
        )

    def _failure_reasons_for_evaluation(self, evaluation: dict[str, Any]) -> list[str]:
        if not evaluation:
            return ["missing_evaluation"]
        reasons: list[str] = []
        min_proposals = int(getattr(self.config, "research_min_proposals", 1) or 1)
        min_net_return = float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0)
        min_win_rate = float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0)
        sample_size = int(evaluation.get("sample_size", 0) or 0)
        net_return = float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
        win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
        drawdown = evaluation.get("drawdown")
        target_hits = int(evaluation.get("target_hit_count", 0) or 0)
        stop_hits = int(evaluation.get("stop_hit_count", 0) or 0)
        time_exits = int(evaluation.get("time_exit_count", 0) or 0)
        raw_payload = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        diagnostics = dict(raw_payload.get("diagnostics", {}) or {})
        data_adequacy = dict(diagnostics.get("data_adequacy", {}) or {})
        symbols_with_decisions = list(
            diagnostics.get("symbols_with_decisions", []) or evaluation.get("symbols_tested", []) or []
        )
        zero_decision_reason = str(data_adequacy.get("zero_decision_reason", "") or "")
        candidates_evaluated = int(evaluation.get("candidates_evaluated", 0) or 0)
        proposals_created = int(evaluation.get("proposals_created", 0) or 0)
        if sample_size <= 0:
            if zero_decision_reason in {
                "insufficient_crypto_history",
                "insufficient_history",
                "insufficient_market_history",
                "no_bars_for_timeframe",
                "no_symbols_available",
            }:
                reasons.append("insufficient_data_coverage")
            elif candidates_evaluated <= 0:
                reasons.append("no_candidates_evaluated")
            elif proposals_created <= 0:
                reasons.append("no_trades_generated")
            else:
                reasons.append("no_usable_replay_decisions")
        if 0 < sample_size < min_proposals:
            reasons.append("sample_size_too_small")
        if net_return < min_net_return:
            reasons.append("net_return_below_threshold")
        if win_rate < min_win_rate:
            reasons.append("win_rate_below_threshold")
        if drawdown is not None and float(drawdown or 0.0) > max(0.0, abs(net_return)):
            reasons.append("max_drawdown_too_high")
        if stop_hits > target_hits and stop_hits >= max(2, time_exits):
            reasons.append("too_many_stop_hits")
        if time_exits > max(target_hits, stop_hits) and time_exits >= 2:
            reasons.append("too_many_time_exits")
        if sample_size > 0 and len(symbols_with_decisions) <= 1:
            reasons.append("concentration_fragility")
        if not bool(evaluation.get("beats_thresholds")):
            reasons.append("score_below_threshold")
        return reasons or ["passes_variant_thresholds"]

    def _prime_directive_section(self) -> dict[str, Any]:
        return {
            "summary": (
                "Centaur is Gary's autonomous trading research, replay, paper-promotion, "
                "and later live-trading control system. Its purpose is to find strategies "
                "that can make money after costs, using evidence before paper or live trading."
            ),
            "capital_preservation": "Preserve capital first; optimise risk-adjusted, measurable growth.",
            "sources": [
                "CODEX_CONTEXT.md: Identity / Prime Rules",
                "CONSTRAINTS.md: Hard Nos",
            ],
        }

    def _architecture_section(self) -> dict[str, Any]:
        return {
            "flow": [
                "market data",
                "strategy idea / template",
                "candidate / profile / timeframe",
                "replay against historical bars",
                "outcome scoring",
                "promotion gates",
                "paper candidate only if gates pass",
                "manual paper/live approval only",
            ],
            "notes": [
                "LangGraph-first and Pydantic-backed architecture is the direction; ControlPipelineRunner remains migration scaffolding.",
                "PostgreSQL is the active operations store when configured; execution should fail closed instead of silently falling back.",
                "Research and replay evidence can recommend, but broker paper/live execution requires runtime gates and manual approval records.",
            ],
            "sources": [
                "CODEX_CONTEXT.md: Current Truth / Strategy / Fitness",
                "CONSTRAINTS.md: Architecture Contracts / Evidence / Storage",
                "app/framework/engine/research_cycle.py",
                "app/framework/reporting/strategy_variant_research.py: StrategyVariantResearchService",
                "app/framework/reporting/promotion_blocker_report.py: PromotionBlockerReport",
            ],
        }

    def _key_terms_section(self) -> dict[str, Any]:
        return {
            "terms": [
                self._term("Strategy", "A rule-based trading logic family/profile that emits auditable long-only StrategySignal objects.", "app/framework/strategies/base.py: StrategyDefinition/StrategySignal"),
                self._term("Template", "A reusable strategy family or generated research idea shape used to produce variants for replay.", "app/framework/reporting/research_expansion_planner.py / strategy registry"),
                self._term("Variant", "A specific strategy/profile/timeframe parameter row in strategy_variant_definitions; enabled=1 is the exact paper runtime authority.", "app/framework/storage/usage.py: list_strategy_variant_definitions; CODEX_CONTEXT.md"),
                self._term("Candidate", "A strategy/profile/timeframe/variant under research review or promotion consideration.", "app/framework/reporting/strategy_portfolio_research_planner.py"),
                self._term("Profile", "A StrategyProfile with strategy_id, profile_id, asset classes, holding window, stop, target, score floor, and params.", "app/framework/strategies/base.py: StrategyProfile"),
                self._term("Proposal", "A shadow/replay/paper trade intent derived from a strategy signal and later filtered by gates.", "app/framework/engine/shadow.py; app/framework/engine/execution_planner.py"),
                self._term("Replay", "Historical-bar evaluation that records outcomes without placing broker orders.", "app/framework/engine/replay.py; app/framework/reporting/strategy_variant_research.py"),
                self._term("Outcome", "A recorded replay/paper-sim result with realized return, costs, exits, and diagnostics used for scoring.", "app/framework/reporting/strategy_loss_diagnosis.py; app/framework/reporting/strategy_variant_research.py"),
                self._term("Promotion gate", "A deterministic hard check for sample size, net return after costs, win rate, drawdown, fragility, and manual runtime requirements.", "app/framework/reporting/promotion_blocker_report.py; app/framework/reporting/variant_research_cycle.py"),
                self._term("Paper candidate", "A candidate that passed research gates and requires manual approval before broker paper execution.", "app/framework/reporting/paper_candidate_decision_report.py"),
                self._term("Paper approved", "A persisted strategy_promotions row with paper_approved=true plus exact enabled variant still required at runtime.", "app/framework/storage/usage.py: approve_strategy_for_paper; app/heartbeat/steps/30_execution_paper/implementation/main.py"),
                self._term("Live approved", "A persisted live_approved state plus independent live lane gates; live does not inherit paper dials.", "CONSTRAINTS.md: Live Lane; app/heartbeat/steps/32_execution_live/implementation/main.py"),
                self._term("God Cycle", "Top-level safe research loop that runs bounded replay-only/autopilot research and writes operator reports without approving paper/live.", "app/framework/reporting/research_god_cycle.py: ResearchGodCycleRunner"),
                self._term("Autopilot", "Bounded research-only executor for allowlisted next research commands; it parks/replans rather than changing paper/live approval.", "app/framework/reporting/research_autopilot.py: ResearchAutopilotRunner"),
                self._term("Canary", "Obsolete on the active runtime path; exact enabled variant plus manual promotion replaced any canary/middle stage.", "CODEX_CONTEXT.md: 'No canary or middle stage remains on the active runtime path.'"),
            ]
        }

    def _cli_commands_section(self) -> dict[str, Any]:
        commands = self._parse_cli_commands_from_main()
        important = {
            "--research-status",
            "--research-god-cycle",
            "--strategy-portfolio-research-planner",
            "--centaur-ai-context",
            "--paper-candidate-decision-report",
            "--promotion-status",
            "--promotion-evaluate",
            "--promotion-approve-paper",
            "--promotion-reject",
            "--variant-research-cycle",
            "--run-strategy-variant-research",
            "--replay",
            "--optimise-or-precompute-replay-dataset",
            "--precompute-bounded-dip-rebound-15min-outcomes",
            "--precompute-specific-replay-cache",
            "--status",
            "--heartbeat-service",
            "--heartbeat-autonomous-learning-once",
            "--trading212-seed-prices",
            "--confirm-trading212-paper-seed",
        }
        selected = [item for item in commands if item["command"] in important]
        selected_names = {item["command"] for item in selected}
        selected.extend(
            item
            for item in commands
            if item["command"] not in selected_names
            and any(token in item["command"] for token in ("paper", "live", "replay", "research", "promotion"))
        )
        selected.sort(key=lambda item: item["command"])
        return {
            "source": "main.py: parse_args/main",
            "commands": selected,
            "inspection_note": "Commands are parsed from parser.add_argument calls in main.py.",
        }

    def _current_operating_model_summary_section(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        proposal_diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        trade_diagnostics = dict(trade_rules.get("current_diagnostics", {}) or {})
        ai_advice_readiness = str(trade_rules.get("ai_advice_readiness") or UNKNOWN)
        return {
            "what_is_centaur": (
                "Centaur is an auditable trading research and micro execution system. "
                "The active loop researches strategies, creates watch-only proposals, and can route paper/live "
                "orders only after lane-specific capital-preservation gates pass."
            ),
            "primary_runtime": (
                "launchd/supervised heartbeat runs ControlPipelineRunner through the ordered "
                "app.heartbeat LangGraph/Pydantic step contracts."
            ),
            "operating_modes": ["shadow", "paper", "live_dry", "live"],
            "current_mode": str(getattr(self.config, "centaur_mode", "") or UNKNOWN),
            "current_environment": str(getattr(self.config, "centaur_environment", "") or UNKNOWN),
            "selected_lane": self.lane_metadata["selected_lane"],
            "primary_explained_lane": self.lane_metadata["primary_explained_lane"],
            "lane_selection_reason": self.lane_metadata["lane_selection_reason"],
            "research_only_boundary": (
                "Replay, God Cycle, Autopilot, generated-candidate expansion, and profile branching may persist "
                "evidence/reports but must not approve paper, enable variants, loosen execution gates, or place broker orders."
            ),
            "money_facing_boundary": (
                "Paper and live entries are downstream of proposals and require separate CFO/router gates. "
                "Live is independently gated and does not inherit paper approval."
            ),
            "live_mode_warning": (
                "CENTAUR_MODE=live does not mean live trading is allowed. Live requires independent live approval, "
                "live_execution_enabled=true, kill switch off, and live guard pass."
            ),
            "current_paper_state": {
                "paper_execution_enabled": bool(getattr(self.config, "paper_execution_enabled", False)),
                "paper_execution_kill_switch": bool(getattr(self.config, "paper_execution_kill_switch", True)),
                "paper_runtime_allowed": str(db_summary.get("paper_runtime_allowed") or db_summary.get("paper_trading_allowed") or UNKNOWN),
                "paper_trading_allowed_legacy_name": str(db_summary.get("paper_trading_allowed") or UNKNOWN),
                "current_paper_candidate": str(db_summary.get("current_paper_candidate") or UNKNOWN),
                "ai_advice_readiness": ai_advice_readiness,
                "candidate_trade_rule_readiness": ai_advice_readiness,
            },
            "current_live_state": {
                "live_execution_enabled": bool(getattr(self.config, "live_execution_enabled", False)),
                "live_execution_kill_switch": bool(getattr(self.config, "live_execution_kill_switch", True)),
                "live_trading_allowed": str(db_summary.get("live_trading_allowed") or UNKNOWN),
                "live_reason": str(db_summary.get("live_trading_allowed_reason") or UNKNOWN),
            },
            "recent_activity": {
                "recent_proposals_count": proposal_diagnostics.get("recent_proposals_count", UNKNOWN),
                "recent_paper_order_attempts": proposal_diagnostics.get("recent_paper_order_attempts", UNKNOWN),
                "recent_broker_paper_orders": proposal_diagnostics.get("recent_broker_paper_orders", UNKNOWN),
                "recent_broker_live_orders": proposal_diagnostics.get("recent_broker_live_orders", UNKNOWN),
                "recent_paper_exits": trade_diagnostics.get("recent_paper_exits", UNKNOWN),
                "recent_live_exits": trade_diagnostics.get("recent_live_exits", UNKNOWN),
            },
            "source": "CODEX_CONTEXT.md; CONSTRAINTS.md; main.py; app/framework/runtime/control.py; app/heartbeat/pipeline.py",
            "database_evidence": [
                "UsageLedger.list_recent_tick_runs(limit=200)",
                "UsageLedger.list_strategy_variant_definitions()",
                "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                "UsageLedger.list_strategy_promotions()",
                "UsageLedger.list_recent_execution_lane_trade_orders(limit=1000)",
                "UsageLedger.list_recent_shadow_trade_proposals(limit=1000) when available",
            ],
        }

    def _fresh_chat_summary_section(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        current_candidate = str(db_summary.get("current_paper_candidate") or UNKNOWN)
        ai_advice_readiness = str(trade_rules.get("ai_advice_readiness") or UNKNOWN)
        paper_runtime_allowed = str(
            db_summary.get("paper_runtime_allowed")
            or db_summary.get("paper_trading_allowed")
            or UNKNOWN
        )
        recent_broker_paper_orders = diagnostics.get("recent_broker_paper_orders", UNKNOWN)
        if snapshot.get("db_available") != "yes":
            broker_paper_orders_created_recently = "unknown_db_unavailable"
        else:
            try:
                recent_broker_paper_order_count = int(recent_broker_paper_orders or 0)
            except (TypeError, ValueError):
                recent_broker_paper_order_count = 0
            broker_paper_orders_created_recently = (
                "yes" if recent_broker_paper_order_count > 0 else "no"
            )
        return {
            "runtime_environment": str(getattr(self.config, "centaur_environment", "") or UNKNOWN),
            "runtime_mode": str(getattr(self.config, "centaur_mode", "") or UNKNOWN),
            "selected_lane": self.lane_metadata["selected_lane"],
            "explained_lane": self.lane_metadata["primary_explained_lane"],
            "paper_runtime_allowed": paper_runtime_allowed,
            "live_runtime_allowed": str(
                db_summary.get("live_runtime_allowed")
                or db_summary.get("live_trading_allowed")
                or UNKNOWN
            ),
            "broker_paper_orders_created_recently": broker_paper_orders_created_recently,
            "recent_broker_paper_orders": recent_broker_paper_orders,
            "current_candidate": current_candidate,
            "current_candidate_trade_rule_readiness": ai_advice_readiness,
            "ai_advice_readiness": ai_advice_readiness,
            "ai_advice_readiness_reasons": trade_rules.get("ai_advice_readiness_reasons", []),
            "next_safest_commands_if_trade_rules_unknown": [
                ".venv-mac/bin/python main.py --candidate-paper-readiness",
                ".venv-mac/bin/python main.py --paper-candidate-decision-report",
                ".venv-mac/bin/python main.py --research-status",
            ],
            "live_mode_warning": (
                "CENTAUR_MODE=live does not mean live trading is allowed. Live requires independent live approval, "
                "live_execution_enabled=true, kill switch off, and live guard pass."
            ),
            "reporting_note": (
                "paper_runtime_allowed describes actual paper runtime gates. "
                "ai_advice_readiness describes whether this report resolved enough trade-rule detail for GPT/Codex advice."
            ),
        }

    def _heartbeat_tick_flow_section(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        steps = self._heartbeat_step_contracts()
        return {
            "summary": (
                "Each heartbeat tick creates a TickContext, executes the ordered heartbeat graph, records a tick_run "
                "snapshot, and reloads config/storage each loop in --heartbeat-service mode."
            ),
            "when_it_runs": "main.py --heartbeat-service loop, main.py default one-shot control pipeline, or tests/diagnostics that instantiate ControlPipelineRunner.",
            "source": "main.py --heartbeat-service; app/framework/runtime/control.py: ControlPipelineRunner; app/heartbeat/pipeline.py",
            "latest_heartbeat_tick": self._latest_tick_summary(
                snapshot=snapshot,
                pipeline="heartbeat",
            ),
            "step_count": len(steps),
            "steps": steps,
            "behaviours": [
                self._operating_behaviour(
                    name="tick_context_creation",
                    what_happens="ControlPipelineRunner builds TickContext with tick_id, config, UsageLedger, shared state, and command metadata.",
                    when_it_happens="At the start of every tick.",
                    source="app/framework/runtime/control.py: ControlPipelineRunner._run_tick_with_state",
                    input_state=["RuntimeConfig", "UsageLedger", "optional initial_state"],
                    output_state=["TickContext", "tick_run persisted after graph completes"],
                    blocker_reason_codes=["graph_halted", "tick_run_persistence_error"],
                    database_evidence=["tick_runs.state_snapshot_json", "tick_runs.status"],
                ),
                self._operating_behaviour(
                    name="ordered_heartbeat_graph",
                    what_happens="The app.heartbeat StateGraph executes folder-owned steps in pipeline order and halts on step errors.",
                    when_it_happens="Inside every heartbeat tick after context creation.",
                    source="app/heartbeat/graph.py: run_heartbeat_cron_graph; app/heartbeat/pipeline.py: build_heartbeat_cron_pipeline",
                    input_state=["TickContext.state from previous step"],
                    output_state=["step writes documented state keys", "step_profiles"],
                    blocker_reason_codes=["halted_step_error"],
                    database_evidence=["tick_runs.step_profiles", "tick_runs.state_snapshot_json"],
                ),
            ],
        }

    def _research_flow_section(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        latest_cycle = dict(snapshot.get("latest_research_cycle", {}) or {})
        latest_decisions = list(snapshot.get("latest_research_decisions", []) or [])
        return {
            "summary": (
                "Research is replay/report/evidence-first. It can generate and evaluate candidates, queue safe "
                "follow-on research, and recommend manual review, but it does not grant broker authority."
            ),
            "latest_research_cycle": self._latest_tick_summary(row=latest_cycle),
            "latest_research_decision_count": len(latest_decisions),
            "behaviours": [
                self._operating_behaviour(
                    name="manual_research_cycle",
                    what_happens="Runs replay-only research, persists decisions/evidence, and updates research status.",
                    when_it_happens="When Gary/Codex runs main.py --research-cycle.",
                    source="main.py; app/framework/engine/research_cycle.py: ResearchCycleRunner",
                    input_state=["historical bars", "strategy registry", "existing definitions/evaluations"],
                    output_state=["research_cycle_decisions", "strategy_variant_evaluations", "tick_runs research_cycle snapshot"],
                    blocker_reason_codes=["insufficient_data_coverage", "no_candidates_evaluated", "no_trades_generated", "score_below_threshold"],
                    database_evidence=["tick_runs where run.pipeline=research_cycle", "research_cycle_decisions", "strategy_variant_evaluations"],
                ),
                self._operating_behaviour(
                    name="research_god_cycle",
                    what_happens="Runs bounded allowlisted research/autopilot steps, expansion planning, replay, reporting, and optional notifications.",
                    when_it_happens="Manual --research-god-cycle or autonomous heartbeat handoff when due.",
                    source="app/framework/reporting/research_god_cycle.py: ResearchGodCycleRunner; app/framework/reporting/research_autopilot.py: ResearchAutopilotRunner",
                    input_state=["current research status", "strategy_variant_definitions", "historical bars", "planner output"],
                    output_state=["storage/reports/research_god_cycle/*.md", "research decisions/evaluations", "generated candidate definitions"],
                    blocker_reason_codes=["stopped_because_max_runtime", "no_runnable_generated_candidates", "coverage_unproven", "failed_replay_prep"],
                    database_evidence=["tick_runs research_cycle snapshots", "strategy_variant_definitions", "strategy_variant_evaluations"],
                ),
                self._operating_behaviour(
                    name="variant_and_profile_research",
                    what_happens="Evaluates one strategy/profile/timeframe/variant or mutation branch and records promotion-gate evidence.",
                    when_it_happens="Manual --variant-research-cycle, --run-strategy-variant-research, or --research-profile-branch.",
                    source="app/framework/reporting/variant_research_cycle.py; app/framework/reporting/strategy_variant_research.py; app/framework/reporting/research_profile_branch.py",
                    input_state=["strategy_variant_definitions", "strategy registry", "historical bars", "runtime research thresholds"],
                    output_state=["strategy_variant_evaluations", "research reports", "follow-on candidate definitions"],
                    blocker_reason_codes=["sample_size_too_small", "net_return_below_threshold", "win_rate_below_threshold", "max_drawdown_too_high", "too_many_stop_hits", "too_many_time_exits"],
                    database_evidence=["strategy_variant_evaluations", "research_cycle_decisions", "storage/reports/*"],
                ),
                self._operating_behaviour(
                    name="research_only_guardrail",
                    what_happens="Research flows may recommend paper candidates but must not approve paper, enable exact variants, change live config, or submit broker orders.",
                    when_it_happens="All research-only commands and heartbeat autonomous research handoff.",
                    source="CODEX_CONTEXT.md: Strategy / Fitness; CONSTRAINTS.md: Active Paper Envelope; app/framework/reporting/research_god_cycle.py",
                    input_state=["research evidence"],
                    output_state=["reports and evidence only"],
                    blocker_reason_codes=["manual_paper_approval_missing", "enabled_exact_variant_missing"],
                    database_evidence=["strategy_promotions unchanged unless explicit approval command", "paper_trade_orders should not be created by research-only commands"],
                ),
            ],
        }

    def _strategy_candidate_proposal_flow_section(
        self,
        *,
        snapshot: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        return {
            "summary": (
                "Strategies create StrategySignal objects from current candidates. Fitness allocation can suppress or annotate signals. "
                "Shadow proposals are watch-only until paper/live CFO gates convert them into order requests."
            ),
            "recent_proposals_count": diagnostics.get("recent_proposals_count", UNKNOWN),
            "recent_blocker_reason_codes": diagnostics.get("recent_blocker_reason_codes", []),
            "behaviours": [
                self._operating_behaviour(
                    name="candidate_scan_and_enrichment",
                    what_happens="Market scan and context enrichment produce current candidates with fresh data and metrics.",
                    when_it_happens="Heartbeat steps 23 to 25, before strategy evaluation.",
                    source="app/heartbeat/steps/23_market_scan/implementation/main.py; app/heartbeat/steps/25_context_enrichment/implementation/main.py",
                    input_state=["latest bars", "market gate", "broker/provider state"],
                    output_state=["market_scan", "context_enrichment.candidates"],
                    blocker_reason_codes=["strategy.skipped_no_fresh_market_data", "no_candidates"],
                    database_evidence=["tick_runs.state_snapshot_json.market_scan/context_enrichment"],
                ),
                self._operating_behaviour(
                    name="strategy_signal_generation",
                    what_happens="Registered deterministic strategies evaluate candidates and emit StrategySignal dictionaries with entry, stop, target, score, confidence, and identity fields.",
                    when_it_happens="Heartbeat step 26 after context enrichment.",
                    source="app/heartbeat/steps/26_strategy_signals/implementation/main.py; app/framework/strategies/registry.py: evaluate_strategies",
                    input_state=["context_enrichment.candidates", "strategy registry", "strategy_fitness summaries", "market_context"],
                    output_state=["strategy_signals.signals", "strategy_candidate_signals"],
                    blocker_reason_codes=["strategy.skipped_no_fresh_market_data", "signals_suppressed"],
                    database_evidence=["UsageLedger.record_strategy_candidate_signals", "tick_runs.state_snapshot_json.strategy_signals"],
                ),
                self._operating_behaviour(
                    name="shadow_proposal_creation",
                    what_happens="Signals above the shadow threshold and outside cooldown become watch-only proposals with checkpoint windows.",
                    when_it_happens="Heartbeat step 28 when shadow is enabled and signals exist.",
                    source="app/heartbeat/steps/28_shadow_proposals/implementation/main.py; app/framework/engine/shadow.py: build_shadow_proposals",
                    input_state=["strategy_signals.signals", "recent shadow proposal keys", "shadow thresholds/cooldown/windows"],
                    output_state=["shadow_trade_proposals table", "context.state.shadow_trade_proposals.proposals"],
                    blocker_reason_codes=["shadow_disabled", "no_strategy_signals", "cooldown_duplicate", "signal_score_below_threshold", "invalid_entry_price"],
                    database_evidence=["shadow_trade_proposals", "UsageLedger.list_recent_shadow_trade_proposals"],
                ),
                self._operating_behaviour(
                    name="proposal_to_order_request_boundary",
                    what_happens="Paper and live CFO steps inspect proposals and create lane-specific order requests only if all runtime gates pass.",
                    when_it_happens="Heartbeat steps 29 and 31 after proposals are created.",
                    source="app/heartbeat/steps/29_risk_cfo/implementation/main.py; app/heartbeat/steps/31_risk_live_cfo/implementation/main.py; app/heartbeat/support.py: _build_paper_trade_approval/_build_live_trade_approval",
                    input_state=["shadow_trade_proposals.proposals", "broker state", "market gate", "risk protection", "runtime config", "strategy_promotions/variant definitions"],
                    output_state=["risk_cfo.approved_order_requests", "live_risk_cfo.approved_order_requests", "rejected_candidates"],
                    blocker_reason_codes=["paper_promotion_required", "paper_variant_not_enabled", "paper_execution_disabled", "strategy_not_allowed", "live_execution_disabled", "strategy_not_allowed_live"],
                    database_evidence=["tick_runs.state_snapshot_json.risk_cfo/live_risk_cfo", "execution_router_intents when available"],
                ),
            ],
        }

    def _paper_execution_flow_section(
        self,
        *,
        snapshot: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        return {
            "summary": (
                "Paper entries are a two-step lane: risk.cfo creates at most the configured approvals, then execution.paper "
                "submits exactly those approvals if PaperCandidateDecisionReport says paper_trading_allowed=yes."
            ),
            "current_gate_state": {
                "paper_execution_enabled": bool(getattr(self.config, "paper_execution_enabled", False)),
                "paper_execution_kill_switch": bool(getattr(self.config, "paper_execution_kill_switch", True)),
                "paper_trading_allowed": diagnostics.get("paper_trading_allowed", UNKNOWN),
                "enabled_variants": diagnostics.get("current_enabled_variants", []),
                "manual_approval_state": diagnostics.get("current_manual_approval_state", {}),
            },
            "paper_blocker_reason_codes": diagnostics.get("recent_blocker_reason_codes", []),
            "paper_order_position_diagnostics": {
                "recent_paper_order_attempts": diagnostics.get("recent_paper_order_attempts", UNKNOWN),
                "recent_broker_paper_orders": diagnostics.get("recent_broker_paper_orders", UNKNOWN),
                "recent_open_paper_positions": self._trade_rule_diagnostics(snapshot=snapshot).get("recent_open_paper_positions", []),
                "recent_paper_exits": self._trade_rule_diagnostics(snapshot=snapshot).get("recent_paper_exits", UNKNOWN),
                "recent_exit_reason_counts": self._trade_rule_diagnostics(snapshot=snapshot).get("recent_exit_reason_counts", {}),
            },
            "behaviours": [
                self._operating_behaviour(
                    name="paper_cfo_approval",
                    what_happens="Checks kill switch, enablement, daily protection, market/account readiness, proposals, slots, duplicates, broker constraints, exact enabled variant, and manual promotion.",
                    when_it_happens="Heartbeat step 29 after shadow proposals.",
                    source="app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _build_paper_trade_approval",
                    input_state=["market_gate", "daily_protection", "shadow_trade_proposals", "broker positions/orders", "strategy_promotions", "strategy_variant_definitions"],
                    output_state=["risk_cfo.approved_order_requests", "risk_cfo.rejected_candidates"],
                    blocker_reason_codes=["paper_kill_switch_on", "paper_execution_disabled", "daily_drawdown_limit_reached", "no_shadow_proposals", "max_open_positions_reached", "paper_promotion_required", "paper_variant_not_enabled", "projected_gain_too_thin"],
                    database_evidence=["tick_runs.state_snapshot_json.risk_cfo", "strategy_promotions", "strategy_variant_definitions"],
                ),
                self._operating_behaviour(
                    name="paper_execution_submission",
                    what_happens="Submits only CFO-approved paper order requests through ExecutionRouter and persists broker responses with managed-exit metadata.",
                    when_it_happens="Heartbeat step 30 after risk.cfo.",
                    source="app/heartbeat/steps/30_execution_paper/implementation/main.py: run_implementation; app/framework/runtime/execution_router.py: ExecutionRouter.route_entry_approval",
                    input_state=["risk_cfo.approved_order_requests", "PaperCandidateDecisionReport", "broker adapter"],
                    output_state=["execution.orders", "paper_trade_orders"],
                    blocker_reason_codes=["paper_trading_not_allowed", "missing_broker_id", "missing_order_request", "adapter error"],
                    database_evidence=["paper_trade_orders via UsageLedger.record_paper_trade_orders", "tick_runs.state_snapshot_json.execution"],
                ),
            ],
            "gate_map": proposal_lifecycle.get("paper_execution_gate_map", []),
        }

    def _live_execution_flow_section(
        self,
        *,
        snapshot: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        return {
            "summary": (
                "Live entries use the same proposal stream but a separate LIVE_* lane. Live does not inherit paper approval; "
                "the live CFO and final LiveRiskGuard must pass before real-money mutation."
            ),
            "current_gate_state": {
                "live_execution_enabled": bool(getattr(self.config, "live_execution_enabled", False)),
                "live_execution_kill_switch": bool(getattr(self.config, "live_execution_kill_switch", True)),
                "live_execution_activation_ack": str(getattr(self.config, "live_execution_activation_ack", "") or ""),
                "live_trading_allowed": diagnostics.get("live_trading_allowed", UNKNOWN),
                "manual_approval_state": diagnostics.get("current_manual_approval_state", {}),
            },
            "live_blocker_reason_codes": diagnostics.get("recent_blocker_reason_codes", []),
            "live_order_position_diagnostics": {
                "recent_broker_live_orders": diagnostics.get("recent_broker_live_orders", UNKNOWN),
                "recent_live_exits": self._trade_rule_diagnostics(snapshot=snapshot).get("recent_live_exits", UNKNOWN),
                "live_trading_allowed": diagnostics.get("live_trading_allowed", UNKNOWN),
            },
            "behaviours": [
                self._operating_behaviour(
                    name="live_cfo_approval",
                    what_happens="Applies live runtime mode, enablement, kill switch, credentials, activation ack, daily protection, market/account readiness, live allowlist, unmanaged-position guard, slots, and per-proposal validation.",
                    when_it_happens="Heartbeat step 31 after paper execution.",
                    source="app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _build_live_trade_approval",
                    input_state=["shadow_trade_proposals", "alpaca_live_account/positions/orders", "live_daily_protection", "market_gate", "LIVE_* config"],
                    output_state=["live_risk_cfo.approved_order_requests", "live_risk_cfo.rejected_candidates"],
                    blocker_reason_codes=["runtime_mode_not_live", "live_execution_disabled", "live_kill_switch_on", "alpaca_live_credentials_missing", "activation_ack_missing", "unmanaged_live_positions_present", "strategy_not_allowed_live"],
                    database_evidence=["tick_runs.state_snapshot_json.live_risk_cfo", "paper_trade_orders live broker rows for managed plans"],
                ),
                self._operating_behaviour(
                    name="live_execution_submission",
                    what_happens="Routes approved live orders through ExecutionRouter; live_dry records intent-like state without mutation when runtime mode disallows order mutation.",
                    when_it_happens="Heartbeat step 32 after live CFO.",
                    source="app/heartbeat/steps/32_execution_live/implementation/main.py: run_implementation; app/framework/runtime/live_guard.py: LiveRiskGuard",
                    input_state=["live_risk_cfo.approved_order_requests", "runtime mode", "live broker adapter", "LiveRiskGuard"],
                    output_state=["execution_live.orders", "paper_trade_orders rows with broker_id=alpaca_live"],
                    blocker_reason_codes=["runtime_mode_not_live_order_mutation", "broker_not_live_enabled", "live_sync_missing", "latest_bar_unavailable", "live_notional_above_limit"],
                    database_evidence=["tick_runs.state_snapshot_json.execution_live", "paper_trade_orders where broker_id=alpaca_live"],
                ),
            ],
            "gate_map": proposal_lifecycle.get("live_execution_gate_map", []),
        }

    def _position_exit_flow_section(
        self,
        *,
        snapshot: dict[str, Any],
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(trade_rules.get("current_diagnostics", {}) or {})
        return {
            "summary": (
                "Open paper/live positions are managed before new signal/proposal creation each tick. Exits use persisted entry plans, "
                "current runtime profit capture, stop loss, holding windows, no-overnight flattening, duplicate-order guards, and router submission."
            ),
            "current_diagnostics": diagnostics,
            "behaviours": [
                self._operating_behaviour(
                    name="paper_position_exit_management",
                    what_happens="Inspects paper broker positions, matches them to persisted managed entry orders, builds sell/flatten requests, refreshes stale/non-marketable exits, routes paper exits, and persists results.",
                    when_it_happens="Heartbeat step 19, before shadow outcome evaluation and before new entries.",
                    source="app/heartbeat/steps/19_execution_paper_exits/implementation/main.py: run_implementation; app/heartbeat/support.py: _build_exit_order_request",
                    input_state=["paper broker positions/orders", "paper_trade_orders entry plans", "latest bars", "market_gate", "runtime config"],
                    output_state=["execution_paper_exits", "paper_trade_orders sell rows"],
                    blocker_reason_codes=["no_managed_entry_order", "exit_order_already_open", "exit_limit_not_marketable", "exit_limit_stale", "broker_order_build_failed", "unmanaged_flatten_failed"],
                    database_evidence=["paper_trade_orders.raw_json.exit_reason", "tick_runs.state_snapshot_json.execution_paper_exits"],
                    applies_to=["paper"],
                ),
                self._operating_behaviour(
                    name="live_position_exit_management",
                    what_happens="Uses the same exit-request builder for live positions with live buffers/guards and persists Alpaca Live sell responses.",
                    when_it_happens="Heartbeat step 20, after paper exits and before shadow outcomes.",
                    source="app/heartbeat/steps/20_execution_live_exits/implementation/main.py: run_implementation; app/heartbeat/support.py: _build_exit_order_request",
                    input_state=["alpaca_live_positions/orders", "paper_trade_orders live entry plans", "latest bars", "market_gate", "LIVE_* config"],
                    output_state=["execution_live_exits", "paper_trade_orders sell rows with broker_id=alpaca_live"],
                    blocker_reason_codes=["runtime_mode_not_live_order_mutation", "no_managed_entry_order", "exit_order_already_open", "broker_order_build_failed", "router error"],
                    database_evidence=["paper_trade_orders.raw_json.exit_reason", "tick_runs.state_snapshot_json.execution_live_exits"],
                    applies_to=["live"],
                ),
                self._operating_behaviour(
                    name="exit_rule_resolution",
                    what_happens="Exit builder checks stop loss, profit capture/legacy target, no-overnight equity flatten, holding-window policy, and hard max hold.",
                    when_it_happens="Whenever paper/live exit steps inspect an open position with a managed plan.",
                    source="app/heartbeat/support.py: _build_exit_order_request",
                    input_state=["entry order managed-exit fields", "latest bar", "runtime profit_capture_pct", "market session"],
                    output_state=["sell order_request with exit_reason"],
                    blocker_reason_codes=["no_exit_condition_met", "missing_latest_price", "invalid_exit_quantity"],
                    database_evidence=["paper_trade_orders.raw_json.exit_reason", "recent_exit_reason_counts"],
                    applies_to=["paper", "live"],
                ),
            ],
            "trade_rule_map": trade_rules.get("rules", []),
        }

    def _market_close_overnight_behaviour_section(
        self,
        *,
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        overnight = dict(trade_rules.get("market_close_overnight_risk", {}) or {})
        return {
            "summary": (
                "Equity no-overnight behaviour is runtime-configured. When enabled, entries are blocked near close and open "
                "equity positions are flattened near close; crypto is not market-close flattened because it trades 24/7."
            ),
            "policy": overnight,
            "behaviours": [
                self._operating_behaviour(
                    name="equity_entry_cutoff",
                    what_happens="Blocks new equity entries near the configured session close while no-overnight carry is enabled.",
                    when_it_happens="During paper/live proposal approval before an entry order request is created.",
                    source="app/heartbeat/support.py: _equity_entry_cutoff_active / _market_session_minutes",
                    input_state=["market_gate.next_close", "market_timezone", "paper/live entry cutoff minutes", "asset_class=equity"],
                    output_state=["rejection reason on proposal approval"],
                    blocker_reason_codes=["equity_entry_cutoff_no_overnight_carry", "equity_entry_cutoff_no_overnight_carry_live"],
                    database_evidence=["tick_runs.state_snapshot_json.risk_cfo/live_risk_cfo.rejected_candidates"],
                    applies_to=["paper", "live"],
                ),
                self._operating_behaviour(
                    name="equity_force_flatten",
                    what_happens="Builds a managed or unmanaged flatten order for equity positions in the final configured minutes before close.",
                    when_it_happens="During paper/live exit management before new entries.",
                    source="app/heartbeat/support.py: _equity_flatten_due; app/heartbeat/support.py: _build_unmanaged_equity_flatten_entry_order",
                    input_state=["broker positions", "market_gate.next_close", "latest bars or broker position price", "no-overnight config"],
                    output_state=["sell order_request with exit_reason=equity_no_overnight_carry"],
                    blocker_reason_codes=["unmanaged_flatten_failed", "broker_order_build_failed", "router error"],
                    database_evidence=["paper_trade_orders.raw_json.exit_reason=equity_no_overnight_carry", "execution_paper_exits/live_exits tick state"],
                    applies_to=["paper", "live"],
                ),
                self._operating_behaviour(
                    name="crypto_overnight_policy",
                    what_happens="Crypto positions are not market-close flattened; exits rely on stop/target/profit capture/time and hard max-hold backstop.",
                    when_it_happens="For crypto paper/live managed positions.",
                    source="CONSTRAINTS.md: Active Paper Envelope; app/heartbeat/support.py: _paper_max_hold_window_minutes",
                    input_state=["asset_class=crypto", "managed entry plan", "latest crypto bars"],
                    output_state=["no market-close flatten; possible max_holding_window_elapsed exit"],
                    blocker_reason_codes=["no_exit_condition_met", "max_holding_window_elapsed"],
                    database_evidence=["paper_trade_orders.raw_json.exit_reason"],
                    applies_to=["paper", "live"],
                ),
            ],
        }

    def _runtime_env_config_snapshot_section(self) -> dict[str, Any]:
        section: dict[str, Any] = {
            "source": "app/framework/runtime/settings.py: RuntimeConfig/load_runtime_config plus current process environment",
            "lane_selection": dict(self.lane_metadata),
            "mode": {
                "CENTAUR_MODE": str(getattr(self.config, "centaur_mode", "") or UNKNOWN),
                "CENTAUR_ENVIRONMENT": str(getattr(self.config, "centaur_environment", "") or UNKNOWN),
                "MARKET_TIMEZONE": str(getattr(self.config, "market_timezone", "") or UNKNOWN),
                "note": "These are runtime environment fields and are not the report lane selector.",
            },
            "research": {
                "RESEARCH_CYCLE_ENABLED": bool(getattr(self.config, "research_cycle_enabled", False)),
                "RESEARCH_CYCLE_ENABLED_raw_value": str(getattr(self.config, "research_cycle_enabled_raw_value", "") or ""),
                "RESEARCH_CYCLE_ENABLED_env_file_value": str(getattr(self.config, "research_cycle_enabled_env_file_value", "") or ""),
                "RESEARCH_CYCLE_ENABLED_value_source": str(getattr(self.config, "research_cycle_enabled_value_source", "") or UNKNOWN),
                "RESEARCH_CYCLE_MIN_INTERVAL_MINUTES": int(getattr(self.config, "research_cycle_min_interval_minutes", 0) or 0),
                "RESEARCH_ALLOWED_STRATEGIES": self._config_tuple("research_allowed_strategies"),
                "RESEARCH_MIN_PROPOSALS": int(getattr(self.config, "research_min_proposals", 0) or 0),
                "RESEARCH_MIN_NET_RETURN_PCT": float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0),
                "RESEARCH_MIN_NET_WIN_RATE": float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0),
            },
            "shadow_replay_env": self._shadow_replay_env_snapshot(),
            "strategy_allocation": self._strategy_allocation_config_snapshot(),
            "secrets": self._redacted_secret_status(),
        }
        if self._lane_has_detail("paper"):
            section["paper_execution_env"] = self._paper_execution_env_snapshot()
            section["paper_strategy_env"] = self._paper_strategy_env_snapshot()
            section["paper_broker_route"] = self._paper_broker_route_snapshot()
            section["trading212_paper"] = self._trading212_paper_snapshot()
        else:
            section["paper_safety_summary"] = self._lane_summary("paper")
        if self._lane_has_detail("live"):
            section["live_execution_env"] = self._live_execution_env_snapshot()
            section["live_strategy_env"] = self._live_strategy_env_snapshot()
            section["live_broker_route"] = self._live_broker_route_snapshot()
            section["trading212_live"] = self._trading212_live_snapshot()
        else:
            section["live_safety_summary"] = self._lane_summary("live")
        return section

    def _authoritative_state_stores_section(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        return {
            "summary": "PostgreSQL/UsageLedger is the active operations store when configured. Report reads are bounded and read-only.",
            "db_available": str(snapshot.get("db_available") or "no"),
            "db_backend": str(snapshot.get("db_backend") or UNKNOWN),
            "stores": [
                self._state_store("tick_runs", "latest heartbeat/research snapshots, step outputs, errors, and current state evidence", "UsageLedger.record_tick_run", "UsageLedger.list_recent_tick_runs", len(snapshot.get("recent_tick_runs", []) or [])),
                self._state_store("strategy_variant_definitions", "exact strategy/profile/timeframe/variant rows; enabled=1 is paper runtime authority", "variant research / expansion planners", "UsageLedger.list_strategy_variant_definitions", len(snapshot.get("definitions", []) or [])),
                self._state_store("strategy_variant_evaluations", "replay outcomes, promotion metrics, current best/paper-candidate evidence", "variant/research runners", "UsageLedger.list_strategy_variant_evaluations", len(snapshot.get("evaluations", []) or [])),
                self._state_store("strategy_promotions", "manual paper/live approval records and per-profile caps/cooldowns", "UsageLedger.approve_strategy_for_paper / promotion commands", "UsageLedger.list_strategy_promotions / get_strategy_promotion", len(snapshot.get("promotions", []) or [])),
                self._state_store("shadow_trade_proposals", "watch-only proposals created from StrategySignal rows", "UsageLedger.record_shadow_trade_proposals", "UsageLedger.list_recent_shadow_trade_proposals", len(snapshot.get("recent_proposals", []) or [])),
                self._state_store("shadow_trade_outcomes", "checkpoint outcomes and fitness evidence for prior watch-only proposals", "UsageLedger.record_shadow_trade_outcomes", "UsageLedger.list_due_shadow_trade_outcomes / fitness readers", UNKNOWN),
                self._state_store("paper_trade_orders", "paper and live broker order audit trail, including managed entry/exit metadata", "UsageLedger.record_paper_trade_orders", "UsageLedger.list_recent_execution_lane_trade_orders", len(snapshot.get("recent_orders", []) or [])),
                self._state_store("execution_router_intents", "router intent/status diagnostics when available", "ExecutionRouter", "UsageLedger.list_recent_execution_router_intents", len(snapshot.get("recent_router_intents", []) or [])),
                self._state_store("historical market bars", "replay inputs and shadow outcome checkpoint evaluation", "backfill/import jobs", "UsageLedger.get_market_bars_for_window and replay readers", UNKNOWN),
            ],
        }

    def _current_effective_state_section(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        proposal_diagnostics = dict(proposal_lifecycle.get("current_proposal_order_diagnostics", {}) or {})
        trade_diagnostics = dict(trade_rules.get("current_diagnostics", {}) or {})
        return {
            "db_summary": db_summary,
            "latest_heartbeat_tick": self._latest_tick_summary(
                snapshot=snapshot,
                pipeline="heartbeat",
            ),
            "current_execution_config": self._current_lane_execution_config_state(),
            "current_enabled_variants": proposal_diagnostics.get("current_enabled_variants", []),
            "current_manual_approval_state": proposal_diagnostics.get("current_manual_approval_state", {}),
            "current_candidate_trade_rules": trade_rules.get("current_candidate_trade_rules", {}),
            "current_paper_candidate_trade_values": trade_rules.get("current_paper_candidate_trade_values", {}),
            "recent_proposal_order_diagnostics": self._lane_proposal_order_diagnostics(proposal_diagnostics),
            "recent_trade_rule_diagnostics": trade_diagnostics,
            "paper_approval_status": {
                "paper_runtime_allowed": str(db_summary.get("paper_runtime_allowed") or db_summary.get("paper_trading_allowed") or UNKNOWN),
                "paper_trading_allowed": str(db_summary.get("paper_trading_allowed") or UNKNOWN),
                "ai_advice_readiness": str(trade_rules.get("ai_advice_readiness") or UNKNOWN),
                "ai_advice_readiness_reasons": trade_rules.get("ai_advice_readiness_reasons", []),
                "paper_approval_readiness": str(trade_rules.get("paper_approval_readiness") or UNKNOWN),
                "paper_approval_readiness_reasons": trade_rules.get("paper_approval_readiness_reasons", []),
            },
            "source": "bounded UsageLedger snapshot plus RuntimeConfig",
        }

    def _known_unknowns_section(
        self,
        *,
        snapshot: dict[str, Any],
        proposal_lifecycle: dict[str, Any],
        trade_rules: dict[str, Any],
    ) -> dict[str, Any]:
        unknowns: list[dict[str, Any]] = []
        if snapshot.get("db_available") != "yes":
            unknowns.append(
                self._unknown_item(
                    "database_state",
                    "UsageLedger snapshot unavailable, so current proposals/orders/promotions/variants are unknown.",
                    str(snapshot.get("db_error") or "database_unavailable"),
                )
            )
        for gate in [
            *list(proposal_lifecycle.get("paper_execution_gate_map", []) or []),
            *list(proposal_lifecycle.get("live_execution_gate_map", []) or []),
        ]:
            if str(gate.get("source", "") or "") == UNKNOWN_SOURCE or str(gate.get("effect", "") or "") == "unknown":
                unknowns.append(
                    self._unknown_item(
                        str(gate.get("gate_name", UNKNOWN)),
                        str(gate.get("condition_checked", UNKNOWN)),
                        str(gate.get("source", UNKNOWN_SOURCE)),
                    )
                )
        current_values = dict(trade_rules.get("current_paper_candidate_values", {}) or {})
        for key, value in current_values.items():
            if key == "target" and current_values.get("target_pct") != UNKNOWN:
                continue
            if key == "stop_loss_price" and current_values.get("stop_loss_pct") != UNKNOWN:
                continue
            if value == UNKNOWN:
                unknowns.append(
                    self._unknown_item(
                        f"current_candidate_{key}",
                        f"Current paper candidate value for {key} could not be resolved from definition/profile/proposal state.",
                        "current_paper_candidate_values",
                    )
                )
        if str(trade_rules.get("paper_approval_readiness") or "") == "not_ready_trade_rules_unknown":
            unknowns.append(
                self._unknown_item(
                    "paper_approval_readiness",
                    "One or more critical trade-rule values are unknown for the current candidate.",
                    trade_rules.get("paper_approval_readiness_reasons", []),
                )
            )
        same_bar = dict(trade_rules.get("same_bar_target_stop_ambiguity", {}) or {})
        if same_bar.get("tested") == UNKNOWN:
            unknowns.append(
                self._unknown_item(
                    "same_bar_target_stop_test_coverage",
                    "Report found the same-bar implementation but not a reliable test marker.",
                    same_bar.get("source", UNKNOWN_SOURCE),
                )
            )
        if not unknowns:
            unknowns.append(
                self._unknown_item(
                    "none_rendered",
                    "No unknowns were discovered by this bounded report pass.",
                    "centaur_ai_context",
                )
            )
        return {
            "instructions": "Treat unknowns as blockers for advice that depends on the missing fact. Do not guess.",
            "unknowns": unknowns,
        }

    def _proposal_lifecycle_execution_gate_map_section(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "source_policy": (
                "Read-only introspection from code paths plus bounded UsageLedger reads. "
                f"Undiscovered DB/source surfaces render as {UNKNOWN_SOURCE}."
            ),
            "proposal_creation_path": self._proposal_creation_path(),
            "proposal_filtering_gate_path": self._proposal_filtering_gate_path(),
            "paper_execution_gate_map": self._paper_execution_gate_map(),
            "live_execution_gate_map": self._live_execution_gate_map(),
            "current_proposal_order_diagnostics": self._proposal_order_diagnostics(
                snapshot=snapshot,
                db_summary=db_summary,
            ),
        }

    def _proposal_creation_path(self) -> list[dict[str, Any]]:
        return [
            {
                "step": "strategy_signal_contract",
                "source": "app/framework/strategies/base.py: StrategySignal / StrategySignal.as_dict",
                "required_data": [
                    "strategy_id/profile_id/variant_id/source",
                    "symbol/asset_class/direction",
                    "entry_price/stop_loss_price/target_price",
                    "risk_pct/target_return_pct",
                    "holding_window_code/holding_window_minutes",
                    "signal_score/confidence/rationale",
                    "instrument identity fields when available",
                ],
                "storage_logging": (
                    "StrategySignal rows are handed through heartbeat state; the proposal table stores the "
                    "proposal built from those fields."
                ),
            },
            {
                "step": "strategy_signal_generation",
                "source": "app/framework/strategies/registry.py: evaluate_strategies / StrategyDefinition.evaluate_profile",
                "required_data": [
                    "candidate rows from the current tick",
                    "market_context",
                    "strategy profiles",
                    "optional UsageLedger enabled-variant rows when market_context.execution_lane == paper",
                ],
                "storage_logging": (
                    "Signals are returned in StrategyEvaluationBatch and then stored/logged only after "
                    "downstream proposal or diagnostic steps run."
                ),
            },
            {
                "step": "shadow_proposal_build",
                "source": "app/framework/engine/shadow.py: build_shadow_proposals",
                "required_data": [
                    "tick_id",
                    "proposed_at",
                    "strategy_signals",
                    "recent_strategy_keys",
                    "proposal_limit",
                    "min_signal_score",
                    "checkpoint_windows",
                    "positive entry_price",
                ],
                "storage_logging": (
                    "Creates watch-only proposal dictionaries with proposal_id, entry/exit plan, checkpoint "
                    "windows, and action_bias=watch."
                ),
            },
            {
                "step": "heartbeat_proposal_persistence",
                "source": "app/heartbeat/steps/28_shadow_proposals/implementation/main.py: run_implementation",
                "required_data": [
                    "context.state['strategy_signals']['signals']",
                    "shadow_enabled",
                    "shadow_proposal_cooldown_minutes",
                    "shadow_proposal_limit",
                    "shadow_min_opportunity_score",
                    "shadow_checkpoint_windows",
                ],
                "storage_logging": (
                    "Calls UsageLedger.record_shadow_trade_proposals(proposals=...) and writes "
                    "context.state['shadow_trade_proposals']."
                ),
            },
            {
                "step": "proposal_storage",
                "source": "app/framework/storage/usage.py: record_shadow_trade_proposals / shadow_trade_proposals",
                "required_data": [
                    "proposal_id/tick_id/proposed_at",
                    "strategy/profile/source/symbol/asset_class/direction",
                    "signal score/confidence",
                    "entry/stop/target/risk/holding window",
                    "environment/mode/source_environment/data_provider/execution_provider",
                ],
                "storage_logging": (
                    "Stored in shadow_trade_proposals when the ledger is available; recent rows are read by "
                    "UsageLedger.list_recent_shadow_trade_proposals."
                ),
            },
        ]

    def _proposal_filtering_gate_path(self) -> list[dict[str, Any]]:
        return [
            self._proposal_gate(
                "paper_cfo_global_enablement",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation",
                "paper_execution_kill_switch is off, paper_execution_enabled is true, daily protection is active, account trade gate is ready, and proposals exist",
                "CFO may inspect proposal candidates for paper entry approval",
                "paper_kill_switch_on / paper_execution_disabled / daily_drawdown_limit_reached / no_shadow_proposals / market gate reason",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "paper_lane_capacity",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _earned_slot_policy",
                "open positions plus open orders must leave at least one effective slot for the broker lane",
                "Proposal can be checked against per-proposal paper gates for that broker",
                "max_open_positions_reached",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "paper_per_proposal_validation",
                "app/heartbeat/support.py: _build_paper_trade_approval",
                "symbol, supported asset, market/session, long-only, duplicate symbol/order, valid entry/stop/target, projected-gain floor, manual promotion, exact enabled variant, notional, cooldown, broker validation, and order-build gates all pass",
                "Proposal becomes an approved paper order request",
                "missing_symbol / unsupported_asset_class / market_closed / direction_not_supported / position_already_open / order_already_open / invalid_entry_price / invalid_stop_loss / invalid_target_price / projected_gain_too_thin / paper_promotion_required / paper_variant_not_enabled / promotion_notional_cap_exceeded / promotion_cooldown_active / promotion_max_open_trades_reached / broker_unavailable / broker_order_build_failed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "paper_strategy_allowlist",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation",
                "approved proposal strategy_id must be in paper_execution_allowed_strategies when the allowlist is non-empty",
                "Approved request remains eligible for paper submission",
                "strategy_not_allowed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "paper_execution_report_gate",
                "app/heartbeat/steps/30_execution_paper/implementation/main.py: run_implementation; app/framework/reporting/paper_candidate_decision_report.py: build_report",
                "PaperCandidateDecisionReport must return paper_trading_allowed=yes before any CFO approval is routed",
                "ExecutionRouter may submit CFO-approved paper entries",
                "paper_trading_not_allowed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "paper_router_submission",
                "app/framework/runtime/execution_router.py: ExecutionRouter.route_entry_approval / route_order_request",
                "broker_id and order_request are present, lane is paper, adapter lookup succeeds, and adapter.submit_order accepts the request",
                "Broker paper order is submitted and then persisted",
                "missing_broker_id / missing_order_request / unsupported_execution_lane:<lane> / adapter ExecutionAdapterError",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_cfo_global_enablement",
                "app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation",
                "live runtime may read broker state, live_execution_enabled is true, live kill switch is off, live credentials and activation ack are present, live daily protection is active, live account/global market gates are ready, live allowed strategies exist, unmanaged live positions are absent, proposals exist, and slots remain",
                "Live CFO may inspect proposal candidates for live entry approval",
                "runtime_mode_not_live / live_execution_disabled / live_kill_switch_on / alpaca_live_credentials_missing / activation_ack_missing / live_daily_protection_blocked / live_<account_reason> / no_live_strategies_allowed / unmanaged_live_positions_present / no_live_proposals / max_live_positions_reached",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_per_proposal_validation",
                "app/heartbeat/support.py: _build_live_trade_approval",
                "Live proposal must pass LIVE_* asset, broker, market, PDT, no-overnight, crypto, long-only, duplicate, price, projected-gain, notional, adapter validation, and order-build gates",
                "Proposal becomes an approved live order request",
                "missing_symbol / unsupported_asset_class / non_equity_blocked_live / market_closed / pdt_equity_status_unknown_live / pdt_equity_entry_blocked_live / equity_entry_cutoff_no_overnight_carry_live / crypto_unavailable / direction_not_supported / position_already_open_live / order_already_open_live / invalid_entry_price / invalid_stop_loss / invalid_target_price / projected_gain_too_thin_live / qty_too_small / broker_unavailable / broker_order_build_failed",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_router_final_guard",
                "app/framework/runtime/execution_router.py: ExecutionRouter.route_entry_approval; app/framework/runtime/live_guard.py: LiveRiskGuard.assert_order_action_allowed",
                "Runtime can mutate live broker, live config/activation still pass, broker and strategy are live-enabled, instrument is executable, broker sync/latest bar/capacity/notional checks pass",
                "Live adapter can submit the real-money order",
                "runtime_mode_not_live / live_execution_disabled / live_kill_switch_on / activation_ack_missing / broker_not_live_enabled / trading212_live_not_approved / strategy_not_allowed_live / instrument_not_executable_live / live_sync_missing / latest_bar_unavailable / max_live_positions_reached / invalid_live_notional / live_notional_above_limit",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "replay_shadow_diagnostics",
                "app/framework/engine/shadow.py: evaluate_shadow_checkpoint; app/framework/engine/fitness_engine.py",
                "Stored proposal checkpoints become due and are evaluated against later bars with cost/slippage assumptions",
                "Outcome contributes to fitness evidence only",
                "checkpoint_not_due / insufficient bars or invalid checkpoint fields are diagnostic outcomes, not broker blockers",
                "replay, shadow",
                "records_diagnostics_only",
            ),
        ]

    def _paper_execution_gate_map(self) -> list[dict[str, Any]]:
        return [
            self._proposal_gate(
                "paper_execution_config_enabled",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation",
                "paper_execution_enabled=true and paper_execution_kill_switch=false",
                "Paper CFO gate may continue",
                "paper_execution_disabled / paper_kill_switch_on",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "exact_enabled_variant_required",
                "app/heartbeat/support.py: _enabled_paper_variant / _build_paper_trade_approval; app/framework/strategies/registry.py: _apply_enabled_variant_overrides",
                "strategy_variant_definitions.enabled=true for the exact strategy_id/profile_id/timeframe/variant_id; if proposal carries variant_id it must match",
                "The exact persisted variant is the runtime paper authority",
                "paper_variant_not_enabled",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "manual_paper_approval_required",
                "app/heartbeat/support.py: _build_paper_trade_approval; app/framework/storage/usage.py: get_strategy_promotion / approve_strategy_for_paper",
                "strategy_promotions.paper_approved=true for proposal strategy_id/profile_id",
                "Manual approval permits the proposal to continue through remaining paper gates",
                "paper_promotion_required",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "candidate_profile_timeframe_variant_match",
                "app/heartbeat/support.py: _enabled_paper_variant; app/framework/reporting/paper_candidate_decision_report.py: _paper_trading_allowed",
                "Proposal strategy/profile/variant must match an enabled strategy_variant_definitions row; report-level candidate/timeframe matching also checks definitions by base_strategy_id/profile_id/timeframe",
                "Candidate identity is the same one approved for paper runtime",
                "paper_variant_not_enabled / paper_trading_not_allowed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "broker_provider_availability",
                "app/heartbeat/support.py: _active_paper_broker_ids / _build_paper_trade_approval; app/framework/adapters/execution",
                "Paper broker id resolves to an execution adapter and adapter.validate_entry_constraints returns no veto",
                "Order request can be built for the selected paper broker",
                "broker_unavailable / unsupported_asset_class / broker-specific veto reason",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "market_session_constraints",
                "app/heartbeat/support.py: _broker_equity_market_open / _equity_entry_cutoff_active / _build_paper_trade_approval",
                "Equity market is open when required, equity entry cutoff is not active, and crypto scan is ready for crypto",
                "Market/session state allows a fresh entry",
                "market_closed / equity_entry_cutoff_no_overnight_carry / crypto_unavailable",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "cash_or_buying_power_precheck",
                UNKNOWN_SOURCE,
                "Explicit pre-submit cash or buying-power check before order creation was not found in the inspected paper entry path",
                UNKNOWN,
                UNKNOWN,
                "paper",
                "unknown",
            ),
            self._proposal_gate(
                "slot_and_notional_limits",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _earned_slot_policy / _notional_usd_for_broker / _build_paper_trade_approval",
                "Effective slots remain, configured broker notional is positive, and manual promotion notional cap is not exceeded",
                "Paper entry size and capacity stay within configured/manual limits",
                "max_open_positions_reached / qty_too_small / promotion_notional_cap_exceeded",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "max_open_positions",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _earned_slot_policy",
                "open_positions + open_orders < effective_max_open_positions",
                "At least one paper slot remains",
                "max_open_positions_reached",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "duplicate_idempotency_checks",
                "app/heartbeat/support.py: _build_paper_trade_approval / _build_client_order_id",
                "Symbol is not already in positions or open orders; strategy/profile/broker cooldown and max active orders from promotion record are respected; client_order_id is deterministic for tick/symbol/strategy/lane",
                "Proposal is not a duplicate active exposure or cooldown violation",
                "position_already_open / order_already_open / promotion_cooldown_active / promotion_max_open_trades_reached",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "strategy_and_symbol_allowlist",
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/framework/adapters/brokers/trading212.py: Trading212BrokerAdapter.validate_entry_constraints",
                "strategy_id must be in paper_execution_allowed_strategies when configured; Trading 212 paper symbols must be in trading212_paper_equity_symbols when configured",
                "Strategy and broker-symbol route are explicitly allowed",
                "strategy_not_allowed / trading212_symbol_not_allowed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "symbol_blocklist",
                UNKNOWN_SOURCE,
                "A separate paper symbol blocklist gate was not found in the inspected entry path",
                UNKNOWN,
                UNKNOWN,
                "paper",
                "unknown",
            ),
            self._proposal_gate(
                "risk_controls",
                "app/heartbeat/steps/08_risk_daily_protection/implementation/main.py; app/heartbeat/steps/15_risk_trading212_paper_daily_protection/implementation/main.py; app/heartbeat/steps/29_risk_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _build_paper_trade_approval",
                "Daily drawdown protection is active, long-only direction, supported asset, valid stop/target, projected gain floor, equity no-overnight entry cutoff, and allowed strategy all pass",
                "Risk controls permit creating a paper order request",
                "daily_drawdown_limit_reached / direction_not_supported / unsupported_asset_class / invalid_stop_loss / invalid_target_price / projected_gain_too_thin / equity_entry_cutoff_no_overnight_carry / strategy_not_allowed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "price_discovery_requirements",
                "app/heartbeat/support.py: _build_paper_trade_approval; app/framework/adapters/brokers/trading212.py: Trading212BrokerAdapter.validate_entry_constraints / build_entry_order_request; app/framework/adapters/brokers/alpaca.py: AlpacaBrokerAdapter.build_entry_order_request",
                "entry_price > 0, stop_loss_price > 0, target_price > entry, broker-specific order request can derive a limit/quantity; Trading 212 additionally requires Trading212-sourced market data, mapped ticker, FX reference for GBP, and native price conversion",
                "Broker order request can be priced deterministically",
                "invalid_entry_price / invalid_stop_loss / invalid_target_price / trading212_market_data_required / trading212_ticker_unmapped / fx_reference_unavailable / broker_order_build_failed",
                "paper",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "lane_specific_blockers",
                "app/framework/adapters/brokers/trading212.py: Trading212BrokerAdapter.validate_entry_constraints; app/framework/adapters/brokers/base.py: BrokerAdapter.validate_entry_constraints",
                "Broker supports the asset class and lane-specific requirements pass; Trading 212 paper is equity-only, configured, sourced from Trading 212 market data, allowlisted, mapped, and has FX when needed",
                "Lane-specific broker constraints allow the entry",
                "unsupported_asset_class / trading212_paper_not_configured / trading212_market_data_required / trading212_symbol_not_allowed / trading212_ticker_unmapped / fx_reference_unavailable",
                "paper",
                "blocks_order_creation",
            ),
        ]

    def _live_execution_gate_map(self) -> list[dict[str, Any]]:
        return [
            self._proposal_gate(
                "live_is_separately_gated",
                "CONSTRAINTS.md: Live Lane; app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation; app/framework/runtime/live_guard.py: LiveRiskGuard",
                "Live uses LIVE_* dials, live activation, live allowed strategies, live broker state, and final live guard; paper_approved does not grant live order authority",
                "Live proposal continues only through independent live gates",
                "live_execution_disabled / live_kill_switch_on / activation_ack_missing / no_live_strategies_allowed / strategy_not_allowed_live",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_manual_approval_state",
                "app/framework/storage/usage.py: list_strategy_promotions / strategy_promotions.live_approved; direct live CFO order-gate source=" + UNKNOWN_SOURCE,
                "live_approved is reported separately from paper_approved; inspected live CFO/router code gates live orders through LIVE_* config and activation rather than inheriting paper approval",
                "Live approval must be reviewed independently before live config/activation is considered safe",
                "live_manual_approval_missing / activation_ack_missing",
                "live",
                "records_diagnostics_only",
            ),
            self._proposal_gate(
                "live_runtime_mode_and_activation",
                "app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation; app/heartbeat/steps/32_execution_live/implementation/main.py: run_implementation; app/framework/runtime/mode_context.py; app/framework/runtime/live_guard.py: LiveRiskGuard.assert_order_action_allowed",
                "Runtime may read/mutate live broker, live_execution_enabled=true, live_execution_kill_switch=false, credentials configured, and live_execution_activation_ack == LIVE_TRADING_APPROVED",
                "Live CFO and router may continue toward real broker mutation",
                "runtime_mode_not_live / runtime_mode_not_live_order_mutation / live_execution_disabled / live_kill_switch_on / alpaca_live_credentials_missing / activation_ack_missing",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_broker_provider_availability",
                "app/heartbeat/support.py: _live_execution_broker_id_for_asset_class / _build_live_trade_approval; app/framework/runtime/live_guard.py: LiveRiskGuard.assert_order_action_allowed",
                "Asset class maps to a configured live broker, adapter is available, broker is live-enabled, and Trading 212 live remains disabled/not approved",
                "Live order request can be built only for an approved live broker route",
                "broker_unavailable / broker_not_live_enabled / trading212_live_disabled / trading212_live_not_approved",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_market_session_constraints",
                "app/heartbeat/support.py: _build_live_trade_approval",
                "Equity market open when required, PDT guard passes for Alpaca Live equities, equity no-overnight entry cutoff is inactive, crypto scan is ready",
                "Live market/session state permits a fresh entry",
                "market_closed / pdt_equity_status_unknown_live / pdt_equity_entry_blocked_live / equity_entry_cutoff_no_overnight_carry_live / crypto_unavailable",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_cash_or_buying_power_precheck",
                UNKNOWN_SOURCE,
                "Explicit live pre-submit cash or buying-power check before order creation was not found in the inspected live entry path",
                UNKNOWN,
                UNKNOWN,
                "live",
                "unknown",
            ),
            self._proposal_gate(
                "live_slot_notional_and_max_positions",
                "app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation; app/heartbeat/support.py: _earned_slot_policy / _build_live_trade_approval; app/framework/runtime/live_guard.py: LiveRiskGuard._assert_entry_capacity",
                "open_positions + open_orders leave a live slot; live notional is positive and not above live_execution_default_notional_usd at the final guard",
                "Live capacity and notional stay inside LIVE_* limits",
                "max_live_positions_reached / qty_too_small / invalid_live_notional / live_notional_above_limit",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_duplicate_idempotency_checks",
                "app/heartbeat/support.py: _build_live_trade_approval / _build_client_order_id",
                "Symbol is not already in live positions or live open orders; client_order_id is deterministic for tick/symbol/strategy/live lane",
                "Proposal is not duplicate live exposure",
                "position_already_open_live / order_already_open_live",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_strategy_and_instrument_allowlist",
                "app/heartbeat/steps/31_risk_live_cfo/implementation/main.py: run_implementation; app/framework/runtime/live_guard.py: LiveRiskGuard._assert_instrument_allowed",
                "strategy_id is in live_execution_allowed_strategies and instrument registry permits execution on the live broker venue",
                "Live strategy and instrument are allowed",
                "strategy_not_allowed_live / instrument_not_executable_live / instrument_venue_mismatch_live",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_symbol_blocklist",
                UNKNOWN_SOURCE,
                "A separate live symbol blocklist gate was not found in the inspected entry path",
                UNKNOWN,
                UNKNOWN,
                "live",
                "unknown",
            ),
            self._proposal_gate(
                "live_risk_controls",
                "app/heartbeat/steps/09_risk_live_daily_protection/implementation/main.py; app/heartbeat/steps/31_risk_live_cfo/implementation/main.py; app/heartbeat/support.py: _build_live_trade_approval; app/framework/runtime/live_guard.py: LiveRiskGuard",
                "Live daily protection is active, account is trade-ready, unmanaged live positions are absent, long-only direction, supported asset, valid stop/target, projected gain floor, live strategy allowlist, final guard sync/latest-bar/capacity checks all pass",
                "Real-money risk controls permit broker mutation",
                "live_daily_protection_blocked / live_account_not_active / unmanaged_live_positions_present / direction_not_supported / unsupported_asset_class / invalid_stop_loss / invalid_target_price / projected_gain_too_thin_live / live_sync_missing / latest_bar_unavailable",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_price_discovery_requirements",
                "app/heartbeat/support.py: _build_live_trade_approval; app/framework/runtime/live_guard.py: LiveRiskGuard._assert_latest_bar_available",
                "entry_price > 0, stop_loss_price > 0, target_price > entry, adapter can build an order request, and final guard can find a latest bar for the symbol",
                "Live order can be priced and audited immediately before submission",
                "invalid_entry_price / invalid_stop_loss / invalid_target_price / broker_order_build_failed / latest_bar_unavailable / latest_bar_timestamp_missing",
                "live",
                "blocks_order_creation",
            ),
            self._proposal_gate(
                "live_lane_specific_blockers",
                "app/framework/runtime/live_guard.py: LiveRiskGuard; app/framework/adapters/brokers/alpaca.py: AlpacaLiveBrokerAdapter.validate_entry_constraints",
                "Alpaca Live credentials/activation/kill switch and live broker constraints pass; Trading 212 Live is rejected unless separately enabled and approved",
                "Lane-specific live adapter constraints allow submission",
                "alpaca_live_credentials_missing / live_execution_disabled / live_kill_switch_on / activation_ack_missing / trading212_live_not_approved",
                "live",
                "blocks_order_creation",
            ),
        ]

    def _proposal_order_diagnostics(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
    ) -> dict[str, Any]:
        db_available = snapshot.get("db_available") == "yes"
        recent_proposals = list(snapshot.get("recent_proposals", []) or [])
        recent_orders = list(snapshot.get("recent_orders", []) or [])
        recent_router_intents = list(snapshot.get("recent_router_intents", []) or [])
        tick_counts = self._proposal_counts_from_recent_ticks(
            list(snapshot.get("recent_tick_runs", []) or [])
        )
        proposal_source = str(snapshot.get("recent_proposals_source") or UNKNOWN_SOURCE)
        router_source = str(snapshot.get("recent_router_intents_source") or UNKNOWN_SOURCE)
        paper_orders = [row for row in recent_orders if self._order_is_paper(row)]
        live_orders = [row for row in recent_orders if self._order_is_live(row)]
        return {
            "db_available": str(snapshot.get("db_available") or "no"),
            "db_error": str(snapshot.get("db_error") or ""),
            "recent_proposals_count": (
                len(recent_proposals)
                if db_available and proposal_source != UNKNOWN_SOURCE
                else ("unknown_db_unavailable" if not db_available else UNKNOWN_SOURCE)
            ),
            "recent_proposals_source": proposal_source,
            "recent_proposals_accepted_if_stored": (
                tick_counts["paper_approved_requests"] + tick_counts["live_approved_requests"]
                if db_available
                else "unknown_db_unavailable"
            ),
            "recent_proposals_rejected_if_stored": (
                tick_counts["paper_rejected_candidates"] + tick_counts["live_rejected_candidates"]
                if db_available
                else "unknown_db_unavailable"
            ),
            "recent_proposal_accept_reject_source": tick_counts["source"] if db_available else "unknown_db_unavailable",
            "recent_paper_order_attempts": (
                tick_counts["paper_order_attempts"]
                if db_available
                else "unknown_db_unavailable"
            ),
            "recent_paper_order_attempts_source": tick_counts["source"] if db_available else "unknown_db_unavailable",
            "recent_execution_router_intents": (
                len(recent_router_intents)
                if db_available and router_source != UNKNOWN_SOURCE
                else ("unknown_db_unavailable" if not db_available else UNKNOWN_SOURCE)
            ),
            "recent_execution_router_intents_source": router_source,
            "recent_broker_paper_orders": len(paper_orders) if db_available else "unknown_db_unavailable",
            "recent_broker_live_orders": len(live_orders) if db_available else "unknown_db_unavailable",
            "recent_broker_order_source": "UsageLedger.list_recent_execution_lane_trade_orders(limit=1000)",
            "recent_blocker_reason_codes": self._recent_blocker_reason_codes(snapshot=snapshot),
            "current_active_paper_live_config_state": self._current_execution_config_state(),
            "current_enabled_variants": self._current_enabled_variants(snapshot=snapshot),
            "current_enabled_variants_source": (
                "UsageLedger.list_strategy_variant_definitions(enabled rows)"
                if db_available
                else "unknown_db_unavailable"
            ),
            "current_manual_approval_state": self._current_manual_approval_state(snapshot=snapshot),
            "current_manual_approval_source": (
                "UsageLedger.list_strategy_promotions()"
                if db_available
                else "unknown_db_unavailable"
            ),
            "paper_runtime_allowed": str(db_summary.get("paper_runtime_allowed") or db_summary.get("paper_trading_allowed") or UNKNOWN),
            "paper_trading_allowed": str(db_summary.get("paper_trading_allowed") or UNKNOWN),
            "live_runtime_allowed": str(db_summary.get("live_runtime_allowed") or db_summary.get("live_trading_allowed") or UNKNOWN),
            "live_trading_allowed": str(db_summary.get("live_trading_allowed") or UNKNOWN),
        }

    def _proposal_counts_from_recent_ticks(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        counts = {
            "paper_approved_requests": 0,
            "paper_rejected_candidates": 0,
            "paper_order_attempts": 0,
            "live_approved_requests": 0,
            "live_rejected_candidates": 0,
            "live_order_attempts": 0,
            "source": "tick_runs.state_snapshot_json risk_cfo/live_risk_cfo/execution/execution_live",
        }
        for row in rows:
            snapshot = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            if not isinstance(snapshot, dict):
                continue
            state = snapshot.get("state", snapshot)
            if not isinstance(state, dict):
                continue
            risk_cfo = state.get("risk_cfo", {})
            live_cfo = state.get("live_risk_cfo", {})
            execution = state.get("execution", {})
            live_execution = state.get("execution_live", {})
            if isinstance(risk_cfo, dict):
                approved = risk_cfo.get("approved_order_requests")
                rejected = risk_cfo.get("rejected_candidates")
                counts["paper_approved_requests"] += int(
                    risk_cfo.get("approved_trades", 0)
                    or (len(approved) if isinstance(approved, list) else 0)
                    or 0
                )
                counts["paper_rejected_candidates"] += int(
                    risk_cfo.get("rejected_trades", 0)
                    or (len(rejected) if isinstance(rejected, list) else 0)
                    or 0
                )
            if isinstance(live_cfo, dict):
                approved = live_cfo.get("approved_order_requests")
                rejected = live_cfo.get("rejected_candidates")
                counts["live_approved_requests"] += int(
                    live_cfo.get("approved_trades", 0)
                    or (len(approved) if isinstance(approved, list) else 0)
                    or 0
                )
                counts["live_rejected_candidates"] += int(
                    live_cfo.get("rejected_trades", 0)
                    or (len(rejected) if isinstance(rejected, list) else 0)
                    or 0
                )
            if isinstance(execution, dict):
                counts["paper_order_attempts"] += int(execution.get("orders_submitted", 0) or 0)
            if isinstance(live_execution, dict):
                counts["live_order_attempts"] += int(live_execution.get("orders_submitted", 0) or 0)
        if not rows:
            counts["source"] = "tick_runs.state_snapshot_json unavailable_or_no_recent_rows"
        return counts

    def _current_lane_execution_config_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            "selected_lane": self.lane_metadata["selected_lane"],
            "primary_explained_lane": self.lane_metadata["primary_explained_lane"],
            "centaur_mode": str(getattr(self.config, "centaur_mode", "") or UNKNOWN),
            "centaur_environment": str(getattr(self.config, "centaur_environment", "") or UNKNOWN),
        }
        if self._lane_has_detail("paper"):
            state["paper"] = self._paper_execution_env_snapshot()
            state["paper_broker_route"] = self._paper_broker_route_snapshot()
        else:
            state["paper"] = self._lane_summary("paper")
        if self._lane_has_detail("live"):
            state["live"] = self._live_execution_env_snapshot()
            state["live_broker_route"] = self._live_broker_route_snapshot()
        else:
            state["live"] = self._lane_summary("live")
        return state

    def _lane_proposal_order_diagnostics(self, diagnostics: dict[str, Any]) -> dict[str, Any]:
        filtered = dict(diagnostics)
        filtered.pop("current_active_paper_live_config_state", None)
        filtered["current_active_lane_config_state"] = self._current_lane_execution_config_state()
        return filtered

    def _current_execution_config_state(self) -> dict[str, Any]:
        return {
            "centaur_mode": str(getattr(self.config, "centaur_mode", "") or UNKNOWN),
            "centaur_environment": str(getattr(self.config, "centaur_environment", "") or UNKNOWN),
            "paper_execution_enabled": bool(getattr(self.config, "paper_execution_enabled", False)),
            "paper_execution_kill_switch": bool(getattr(self.config, "paper_execution_kill_switch", True)),
            "paper_execution_equity_broker_id": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
            "paper_execution_crypto_broker_id": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
            "paper_execution_allowed_strategies": self._config_tuple("paper_execution_allowed_strategies"),
            "paper_execution_default_notional_usd": float(getattr(self.config, "paper_execution_default_notional_usd", 0.0) or 0.0),
            "paper_execution_max_open_positions": int(getattr(self.config, "paper_execution_max_open_positions", 0) or 0),
            "paper_execution_max_orders_per_tick": int(getattr(self.config, "paper_execution_max_orders_per_tick", 0) or 0),
            "trading212_paper_execution_enabled": bool(getattr(self.config, "trading212_paper_execution_enabled", False)),
            "trading212_paper_api_configured": bool(getattr(self.config, "trading212_paper_api_configured", False)),
            "trading212_paper_equity_symbols": self._config_tuple("trading212_paper_equity_symbols"),
            "live_execution_enabled": bool(getattr(self.config, "live_execution_enabled", False)),
            "live_execution_kill_switch": bool(getattr(self.config, "live_execution_kill_switch", True)),
            "live_execution_activation_ack": str(getattr(self.config, "live_execution_activation_ack", "") or ""),
            "live_execution_equity_broker_id": str(getattr(self.config, "live_execution_equity_broker_id", "") or UNKNOWN),
            "live_execution_crypto_broker_id": str(getattr(self.config, "live_execution_crypto_broker_id", "") or UNKNOWN),
            "live_execution_allowed_strategies": self._config_tuple("live_execution_allowed_strategies"),
            "live_execution_default_notional_usd": float(getattr(self.config, "live_execution_default_notional_usd", 0.0) or 0.0),
            "live_execution_max_open_positions": int(getattr(self.config, "live_execution_max_open_positions", 0) or 0),
            "live_execution_max_orders_per_tick": int(getattr(self.config, "live_execution_max_orders_per_tick", 0) or 0),
        }

    def _current_enabled_variants(self, *, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        if snapshot.get("db_available") != "yes":
            return []
        enabled_rows: list[dict[str, Any]] = []
        for row in snapshot.get("definitions", []) or []:
            if not bool(row.get("enabled")):
                continue
            enabled_rows.append(
                {
                    "strategy_id": str(row.get("base_strategy_id", "") or ""),
                    "profile_id": str(row.get("profile_id", "") or ""),
                    "timeframe": str(row.get("timeframe", "") or ""),
                    "variant_id": str(row.get("variant_id", "") or ""),
                    "source": "strategy_variant_definitions.enabled",
                }
            )
        enabled_rows.sort(
            key=lambda item: (
                item["strategy_id"],
                item["profile_id"],
                item["timeframe"],
                item["variant_id"],
            )
        )
        return enabled_rows[:50]

    def _current_manual_approval_state(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        if snapshot.get("db_available") != "yes":
            return {
                "paper_approved_count": UNKNOWN,
                "live_approved_count": UNKNOWN,
                "approvals": [],
            }
        promotions = list(snapshot.get("promotions", []) or [])
        approvals = [
            {
                "strategy_id": str(row.get("strategy_id", "") or ""),
                "profile_id": str(row.get("profile_id", "") or ""),
                "paper_approved": bool(row.get("paper_approved")),
                "live_approved": bool(row.get("live_approved")),
                "max_paper_notional_usd": row.get("max_paper_notional_usd", UNKNOWN),
                "max_open_trades": row.get("max_open_trades", UNKNOWN),
                "cooldown_minutes": row.get("cooldown_minutes", UNKNOWN),
            }
            for row in promotions
            if bool(row.get("paper_approved")) or bool(row.get("live_approved"))
        ]
        approvals.sort(
            key=lambda item: (
                item["strategy_id"],
                item["profile_id"],
            )
        )
        return {
            "paper_approved_count": sum(1 for row in promotions if bool(row.get("paper_approved"))),
            "live_approved_count": sum(1 for row in promotions if bool(row.get("live_approved"))),
            "approvals": approvals[:50],
        }

    def _recent_blocker_reason_codes(self, *, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for reason in snapshot.get("best_evaluation_failure_reasons", []) or []:
            self._add_reason_count(counts, reason)
        for decision in snapshot.get("latest_research_decisions", []) or []:
            if not isinstance(decision, dict):
                continue
            for key in (
                "blocker_reasons_json",
                "failure_reasons",
                "failure_reason",
                "status_reason",
                "research_status",
                "recommended_status",
            ):
                self._collect_reason_counts(counts, decision.get(key))
            raw = decision.get("raw_json") or decision.get("raw")
            if isinstance(raw, dict):
                self._collect_reason_counts(counts, raw.get("blocker_reasons"))
                self._collect_reason_counts(counts, raw.get("failure_reasons"))
        for row in snapshot.get("recent_tick_runs", []) or []:
            state = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            if not isinstance(state, dict):
                continue
            state = state.get("state", state)
            if not isinstance(state, dict):
                continue
            for state_key in ("risk_cfo", "live_risk_cfo", "execution", "execution_live"):
                payload = state.get(state_key, {})
                if not isinstance(payload, dict):
                    continue
                for key in ("reason", "rejection_reason", "paper_block_reason", "failed_audit_reason", "execution_status"):
                    self._collect_reason_counts(counts, payload.get(key))
                for item_key in ("rejected_candidates", "errors"):
                    items = payload.get(item_key)
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if isinstance(item, dict):
                            self._collect_reason_counts(counts, item.get("reason") or item.get("error"))
        for intent in snapshot.get("recent_router_intents", []) or []:
            if not isinstance(intent, dict):
                continue
            self._collect_reason_counts(counts, intent.get("status"))
        for order in snapshot.get("recent_orders", []) or []:
            if not isinstance(order, dict):
                continue
            self._collect_reason_counts(counts, order.get("status"))
            raw = order.get("raw_json")
            if isinstance(raw, dict):
                self._collect_reason_counts(counts, raw.get("reason") or raw.get("error"))
        if not counts:
            return [{"reason": "none_recent_or_not_stored", "count": 0}]
        return [
            {"reason": reason, "count": count}
            for reason, count in sorted(
                counts.items(),
                key=lambda item: (-int(item[1]), str(item[0])),
            )[:25]
        ]

    def _collect_reason_counts(self, counts: dict[str, int], value: Any) -> None:
        if value in (None, "", [], {}):
            return
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                self._add_reason_count(counts, stripped)
                return
            self._collect_reason_counts(counts, parsed)
            return
        if isinstance(value, dict):
            for key in ("reason", "code", "name", "status"):
                if key in value:
                    self._collect_reason_counts(counts, value.get(key))
            for key in ("reasons", "failure_reasons", "blocker_reasons"):
                if key in value:
                    self._collect_reason_counts(counts, value.get(key))
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                self._collect_reason_counts(counts, item)
            return
        self._add_reason_count(counts, str(value))

    def _add_reason_count(self, counts: dict[str, int], reason: Any) -> None:
        normalized = str(reason or "").strip()
        if not normalized or normalized == UNKNOWN:
            return
        counts[normalized] = int(counts.get(normalized, 0) or 0) + 1

    def _order_is_live(self, row: dict[str, Any]) -> bool:
        text = " ".join(
            str(row.get(key, "") or "").strip().lower()
            for key in ("broker_id", "environment", "mode", "execution_mode")
        )
        return "live" in text

    def _order_is_paper(self, row: dict[str, Any]) -> bool:
        if self._order_is_live(row):
            return False
        text = " ".join(
            str(row.get(key, "") or "").strip().lower()
            for key in ("broker_id", "environment", "mode", "execution_mode")
        )
        return "paper" in text or not text.strip()

    def _config_tuple(self, name: str) -> list[str]:
        value = getattr(self.config, name, tuple())
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    def _proposal_gate(
        self,
        gate_name: str,
        source: str,
        condition_checked: str,
        pass_meaning: str,
        fail_block_reason_code: str,
        applies_to: str,
        effect: str,
    ) -> dict[str, str]:
        return {
            "gate_name": gate_name,
            "source": source,
            "condition_checked": condition_checked,
            "pass_meaning": pass_meaning,
            "fail_block_reason_code": fail_block_reason_code,
            "applies_to": applies_to,
            "effect": effect,
        }

    def _trade_rules_entry_exit_contract_section(
        self,
        *,
        snapshot: dict[str, Any],
        ledger: Any | None,
    ) -> dict[str, Any]:
        current_values = self._current_trade_candidate_values(
            snapshot=snapshot,
            ledger=ledger,
        )
        current_candidate_trade_rules = self._current_candidate_trade_rules(
            snapshot=snapshot,
            current_values=current_values,
        )
        rules = self._trade_rule_rows(current_values=current_values)
        consistency = self._replay_vs_runtime_consistency()
        overnight = self._market_close_overnight_risk()
        same_bar = self._same_bar_target_stop_ambiguity()
        diagnostics = self._trade_rule_diagnostics(snapshot=snapshot)
        readiness = self._trade_rule_paper_readiness(
            current_values=current_values,
            candidate_trade_rules=current_candidate_trade_rules,
            rules=rules,
            consistency=consistency,
            overnight=overnight,
        )
        return {
            "source_policy": (
                "Read-only code and bounded DB/state introspection only; this section does not approve "
                "paper, enable variants, place orders, loosen gates, or change strategy behaviour."
            ),
            "current_candidate_trade_rules": current_candidate_trade_rules,
            "current_paper_candidate_values": current_values,
            "current_paper_candidate_trade_values": self._current_paper_candidate_trade_contracts(current_values),
            "rules": rules,
            "replay_vs_paper_live_consistency": consistency,
            "market_close_overnight_risk": overnight,
            "same_bar_target_stop_ambiguity": same_bar,
            "current_diagnostics": diagnostics,
            "ai_advice_readiness": readiness["paper_approval_readiness"],
            "ai_advice_readiness_reasons": readiness["reasons"],
            "paper_approval_readiness": readiness["paper_approval_readiness"],
            "paper_approval_readiness_reasons": readiness["reasons"],
        }

    def _current_trade_candidate_values(
        self,
        *,
        snapshot: dict[str, Any],
        ledger: Any | None,
    ) -> dict[str, Any]:
        evaluation = dict(snapshot.get("best_evaluation", {}) or {})
        if str(evaluation.get("recommended_status", "") or "") != "paper_candidate_requires_manual_approval":
            evaluation = {}
        definitions = list(snapshot.get("definitions", []) or [])
        proposals = list(snapshot.get("recent_proposals", []) or [])
        strategy_id = str(evaluation.get("base_strategy_id", "") or "")
        profile_id = str(evaluation.get("profile_id", "") or "")
        timeframe = str(evaluation.get("timeframe", "") or "")
        variant_id = str(evaluation.get("variant_id", "") or "")
        definition = self._matching_variant_definition(
            definitions=definitions,
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            variant_id=variant_id,
        )
        params = self._variant_params(definition)
        profile_resolution = self._profile_for_candidate_definition(
            definition=definition,
            ledger=ledger,
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        profile = profile_resolution.get("profile")
        proposal = self._matching_recent_proposal(
            proposals=proposals,
            strategy_id=strategy_id,
            profile_id=profile_id,
            variant_id=variant_id,
        )
        execution_contract = (
            execution_contract_from_variant_definition(definition, profile=profile)
            if definition
            else {}
        )
        stop_loss_pct = self._first_numeric(
            execution_contract.get("paper_stop_loss_pct"),
            params.get("stop_loss_pct"),
            getattr(profile, "stop_loss_pct", None),
        )
        target_multiple = self._first_numeric(
            execution_contract.get("paper_target_multiple"),
            params.get("target_multiple"),
            getattr(profile, "target_multiple", None),
        )
        holding_window_minutes = self._first_numeric(
            execution_contract.get("paper_holding_window_minutes"),
            params.get("holding_window_minutes"),
            getattr(profile, "holding_window_minutes", None),
            proposal.get("holding_window_minutes") if proposal else None,
        )
        asset_class = self._first_known(
            params.get("asset_class"),
            definition.get("asset_class"),
            ",".join(getattr(profile, "asset_classes", tuple()) or tuple()),
            proposal.get("asset_class") if proposal else None,
            UNKNOWN,
        )
        target_pct: Any = self._first_numeric(
            execution_contract.get("paper_target_pct"),
            proposal.get("target_return_pct") if proposal else None,
        )
        if target_pct == UNKNOWN and stop_loss_pct != UNKNOWN and target_multiple != UNKNOWN:
            if strategy_id == "momentum.volatility_breakout":
                target_pct = UNKNOWN
            else:
                target_pct = round(float(stop_loss_pct) * float(target_multiple), 10)
        target_value = self._first_known(
            proposal.get("target_price") if proposal else None,
            UNKNOWN,
        )
        stop_value = self._first_known(
            proposal.get("stop_loss_price") if proposal else None,
            UNKNOWN,
        )
        market_close_exit_enabled = self._market_close_exit_enabled_for_asset(asset_class)
        overnight_allowed = self._overnight_allowed_for_asset(asset_class)
        return {
            "strategy_id": strategy_id or UNKNOWN,
            "profile_id": profile_id or UNKNOWN,
            "timeframe": timeframe or UNKNOWN,
            "variant_id": variant_id or UNKNOWN,
            "target": target_value,
            "target_multiple": target_multiple,
            "target_pct": target_pct,
            "stop_loss_pct": stop_loss_pct,
            "stop_loss_price": stop_value,
            "holding_window_minutes": (
                int(holding_window_minutes)
                if holding_window_minutes != UNKNOWN
                else UNKNOWN
            ),
            "asset_class": asset_class,
            "variant_definition_loaded": "yes" if definition else "no",
            "profile_loaded": "yes" if profile is not None else "no",
            "profile_source": profile_resolution.get("source", UNKNOWN),
            "execution_contract_policy": execution_contract.get("execution_contract_policy", UNKNOWN),
            "paper_profit_capture_pct": execution_contract.get("paper_profit_capture_pct", UNKNOWN),
            "paper_managed_exit_policy": execution_contract.get("paper_managed_exit_policy", UNKNOWN),
            "paper_max_hold_window_minutes": execution_contract.get("paper_max_hold_window_minutes", UNKNOWN),
            "paper_contract_loaded": execution_contract.get("paper_contract_loaded", UNKNOWN),
            "replay_vs_paper_contract_match": execution_contract.get("replay_vs_paper_contract_match", UNKNOWN),
            "execution_contract": execution_contract,
            "market_close_exit_enabled": market_close_exit_enabled,
            "overnight_allowed": overnight_allowed,
            "paper_exit_method": (
                "managed sell limit via _build_exit_order_request and ExecutionRouter.route_order_request(lane=paper)"
            ),
            "live_exit_method": (
                "same _build_exit_order_request plan, live limit buffers, and ExecutionRouter.route_order_request(lane=live) with LiveRiskGuard"
            ),
            "value_sources": [
                "UsageLedger.list_strategy_variant_evaluations(best paper_candidate_requires_manual_approval)",
                "UsageLedger.list_strategy_variant_definitions(params_json)",
                "app/framework/strategies/registry.py: build_strategy_registry",
                "UsageLedger.list_recent_shadow_trade_proposals when matching proposal exists",
            ],
        }

    def _current_candidate_trade_rules(
        self,
        *,
        snapshot: dict[str, Any],
        current_values: dict[str, Any],
    ) -> dict[str, Any]:
        contract = dict(current_values.get("execution_contract", {}) or {})
        strategy_id = str(current_values.get("strategy_id", "") or UNKNOWN)
        profile_id = str(current_values.get("profile_id", "") or UNKNOWN)
        timeframe = str(current_values.get("timeframe", "") or UNKNOWN)
        variant_id = str(current_values.get("variant_id", "") or UNKNOWN)
        asset_class = current_values.get("asset_class", UNKNOWN)
        broker_route = self._paper_broker_route_for_asset(asset_class)
        same_bar = self._same_bar_target_stop_ambiguity()
        no_overnight_enabled = bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False))
        entry_cutoff = int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0)
        flatten_minutes = int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0)
        generic_profit_capture = float(getattr(self.config, "paper_execution_profit_capture_pct", 0.0) or 0.0)
        exact_policy = str(contract.get("execution_contract_policy", "") or "") == EXACT_REPLAY_CONTRACT_POLICY
        paper_profit_capture = contract.get("paper_profit_capture_pct")
        paper_profit_capture_value: Any = (
            "none_exact_replay_target_is_authoritative"
            if exact_policy and paper_profit_capture in (None, "", 0, 0.0)
            else self._first_known(paper_profit_capture, generic_profit_capture, UNKNOWN)
        )

        fields = {
            "strategy_id": self._candidate_rule_value(
                strategy_id,
                source_type="variant definition",
                source="strategy_variant_evaluations best paper candidate + strategy_variant_definitions exact variant identity",
                checked=[
                    "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                    "UsageLedger.list_strategy_variant_definitions()",
                ],
                unknown_reason="No paper_candidate_requires_manual_approval evaluation or exact variant identity was found.",
            ),
            "profile_id": self._candidate_rule_value(
                profile_id,
                source_type="variant definition",
                source="strategy_variant_evaluations best paper candidate + strategy_variant_definitions exact variant identity",
                checked=[
                    "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                    "UsageLedger.list_strategy_variant_definitions()",
                ],
                unknown_reason="No current candidate profile_id was found in evaluations/definitions.",
            ),
            "timeframe": self._candidate_rule_value(
                timeframe,
                source_type="variant definition",
                source="strategy_variant_evaluations.timeframe + strategy_variant_definitions.timeframe",
                checked=[
                    "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                    "UsageLedger.list_strategy_variant_definitions()",
                ],
                unknown_reason="No current candidate timeframe was found in evaluations/definitions.",
            ),
            "variant_id": self._candidate_rule_value(
                variant_id,
                source_type="variant definition",
                source="strategy_variant_evaluations.variant_id + strategy_variant_definitions.variant_id",
                checked=[
                    "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                    "UsageLedger.list_strategy_variant_definitions()",
                ],
                unknown_reason="No current candidate variant_id was found in evaluations/definitions.",
            ),
            "asset_class": self._candidate_rule_value(
                asset_class,
                source_type=self._asset_class_source_type(current_values),
                source=(
                    "strategy_variant_definitions.params_json.asset_class / strategy_variant_definitions.asset_class / "
                    f"{current_values.get('profile_source', 'resolved StrategyProfile')}.asset_classes / recent shadow proposal asset_class"
                ),
                checked=[
                    "strategy_variant_definitions.params_json.asset_class",
                    "strategy_variant_definitions.asset_class",
                    "resolved StrategyProfile.asset_classes",
                    "UsageLedger.list_recent_shadow_trade_proposals(limit=1000)",
                ],
                unknown_reason=(
                    "Checked variant params, definition asset_class, resolved profile asset_classes, and recent matching proposals; "
                    "none supplied an asset class."
                ),
            ),
            "broker_lane_route": self._candidate_rule_value(
                broker_route,
                source_type="env/runtime config",
                source="RuntimeConfig PAPER_EXECUTION_EQUITY_BROKER_ID / PAPER_EXECUTION_CRYPTO_BROKER_ID",
                checked=[
                    "RuntimeConfig.paper_execution_equity_broker_id",
                    "RuntimeConfig.paper_execution_crypto_broker_id",
                ],
                unknown_reason="Asset class was unknown, so the paper broker route could not be selected.",
            ),
            "entry_rule_summary": self._candidate_rule_value(
                (
                    "Long-only StrategySignal/proposal may become a paper entry only after same-tick strategy evaluation, "
                    "manual paper promotion, exact enabled variant, market/account, daily protection, slot/notional, duplicate, "
                    "strategy allowlist, projected-gain, and broker validation gates pass."
                ),
                source_type="hardcoded policy",
                source="app/heartbeat/steps/29_risk_cfo/implementation/main.py; app/heartbeat/support.py: _build_paper_trade_approval",
                checked=[
                    "paper CFO gate implementation",
                    "app/heartbeat/support.py _build_paper_trade_approval",
                ],
                unknown_reason="Paper entry rule code path could not be inspected.",
            ),
            "stop_loss_pct": self._candidate_rule_value(
                contract.get("paper_stop_loss_pct", current_values.get("stop_loss_pct", UNKNOWN)),
                source_type=self._contract_source_type(contract.get("replay_stop_loss_pct_source")),
                source=self._contract_source_detail(
                    contract.get("replay_stop_loss_pct_source"),
                    field="stop_loss_pct",
                ),
                checked=[
                    "strategy_variant_definitions.params_json.stop_loss_pct",
                    "resolved StrategyProfile.stop_loss_pct",
                    "paper_execution_contract.replay_contract_from_variant_definition",
                ],
                unknown_reason=(
                    "Checked exact variant params_json.stop_loss_pct and resolved StrategyProfile.stop_loss_pct; "
                    "neither produced a positive stop loss."
                ),
            ),
            "stop_loss_price_rule": self._candidate_rule_value(
                self._stop_loss_price_rule(contract=contract),
                source_type="hardcoded policy",
                source="app/framework/strategies/common.py: build_signal; app/framework/runtime/paper_execution_contract.py: contract_stop_price",
                checked=[
                    "paper_stop_loss_pct",
                    "entry_price at runtime/proposal creation",
                ],
                unknown_reason="paper_stop_loss_pct was unresolved, so stop_loss_price cannot be expressed.",
            ),
            "target_multiple": self._candidate_rule_value(
                contract.get("paper_target_multiple", current_values.get("target_multiple", UNKNOWN)),
                source_type=self._contract_source_type(contract.get("replay_target_multiple_source")),
                source=self._contract_source_detail(
                    contract.get("replay_target_multiple_source"),
                    field="target_multiple",
                ),
                checked=[
                    "strategy_variant_definitions.params_json.target_multiple",
                    "resolved StrategyProfile.target_multiple",
                    "paper_execution_contract.replay_contract_from_variant_definition",
                ],
                unknown_reason=(
                    "Checked exact variant params_json.target_multiple and resolved StrategyProfile.target_multiple; "
                    "neither produced a positive target multiple."
                ),
            ),
            "target_pct_or_effective_target_rule": self._candidate_rule_value(
                self._target_pct_or_rule(contract=contract),
                source_type=self._contract_source_type(contract.get("replay_target_pct_source")),
                source=self._contract_source_detail(
                    contract.get("replay_target_pct_source"),
                    field="target_pct",
                ),
                checked=[
                    "strategy_variant_definitions.params_json.target_pct",
                    "strategy_variant_definitions.params_json.profit_target_pct",
                    "paper_stop_loss_pct * paper_target_multiple",
                    "paper_execution_contract.replay_contract_from_variant_definition",
                ],
                unknown_reason=(
                    "Checked exact variant target_pct/profit_target_pct and attempted to derive target_pct from stop_loss_pct * target_multiple; "
                    "one or more required inputs was unresolved."
                ),
            ),
            "paper_profit_capture_pct": self._candidate_rule_value(
                paper_profit_capture_value,
                source_type="hardcoded policy" if exact_policy else "env/runtime config",
                source=(
                    "paper_execution_contract.paper_contract_from_replay_contract; exact_variant_replay_contract means stored replay target is authoritative "
                    f"and PAPER_EXECUTION_PROFIT_CAPTURE_PCT={generic_profit_capture} is not applied"
                    if exact_policy
                    else "RuntimeConfig.paper_execution_profit_capture_pct"
                ),
                checked=[
                    "paper_execution_contract.paper_contract_from_replay_contract",
                    "RuntimeConfig.paper_execution_profit_capture_pct",
                    "CONSTRAINTS.md managed exits exact replay-contract exception",
                ],
                unknown_reason="Neither exact paper contract nor RuntimeConfig.paper_execution_profit_capture_pct resolved profit capture behavior.",
            ),
            "holding_window_minutes": self._candidate_rule_value(
                contract.get("paper_holding_window_minutes", current_values.get("holding_window_minutes", UNKNOWN)),
                source_type=self._contract_source_type(contract.get("replay_holding_window_minutes_source")),
                source=self._contract_source_detail(
                    contract.get("replay_holding_window_minutes_source"),
                    field="holding_window_minutes",
                ),
                checked=[
                    "strategy_variant_definitions.params_json.holding_window_minutes",
                    "resolved StrategyProfile.holding_window_minutes",
                    "paper_execution_contract.replay_contract_from_variant_definition",
                ],
                unknown_reason=(
                    "Checked exact variant params_json.holding_window_minutes and resolved StrategyProfile.holding_window_minutes; "
                    "neither produced a positive holding window."
                ),
            ),
            "max_hold_minutes": self._candidate_rule_value(
                contract.get("paper_max_hold_window_minutes", current_values.get("paper_max_hold_window_minutes", UNKNOWN)),
                source_type="hardcoded policy",
                source="paper_execution_contract.paper_contract_from_replay_contract uses exact replay holding_window_minutes as max hold for exact contracts",
                checked=[
                    "paper_contract.paper_max_hold_window_minutes",
                    "app/heartbeat/support.py _paper_max_hold_window_minutes fallback",
                ],
                unknown_reason="paper_max_hold_window_minutes was unresolved in the exact paper contract and fallback policy.",
            ),
            "time_exit_policy": self._candidate_rule_value(
                contract.get("paper_managed_exit_policy", current_values.get("paper_managed_exit_policy", UNKNOWN)),
                source_type="hardcoded policy",
                source="paper_execution_contract.paper_contract_from_replay_contract exact contract policy; app/heartbeat/support.py fallback only when exact contract does not match",
                checked=[
                    "paper_contract.paper_managed_exit_policy",
                    "app/heartbeat/support.py _paper_managed_exit_policy fallback",
                ],
                unknown_reason="paper_managed_exit_policy was unresolved in exact contract and fallback policy.",
            ),
            "equity_no_overnight_enabled": self._candidate_rule_value(
                "yes" if no_overnight_enabled else "no",
                source_type="env/runtime config",
                source="RuntimeConfig.paper_execution_equity_no_weekend_carry_enabled",
                checked=["PAPER_EXECUTION_EQUITY_NO_WEEKEND_CARRY_ENABLED"],
                unknown_reason="RuntimeConfig.paper_execution_equity_no_weekend_carry_enabled was unavailable.",
            ),
            "entry_cutoff_minutes_before_close": self._candidate_rule_value(
                entry_cutoff,
                source_type="env/runtime config",
                source="RuntimeConfig.paper_execution_equity_friday_entry_cutoff_minutes_before_close",
                checked=["PAPER_EXECUTION_EQUITY_FRIDAY_ENTRY_CUTOFF_MINUTES_BEFORE_CLOSE"],
                unknown_reason="RuntimeConfig.paper_execution_equity_friday_entry_cutoff_minutes_before_close was unavailable.",
            ),
            "force_flatten_minutes_before_close": self._candidate_rule_value(
                flatten_minutes,
                source_type="env/runtime config",
                source="RuntimeConfig.paper_execution_equity_friday_flatten_minutes_before_close",
                checked=["PAPER_EXECUTION_EQUITY_FRIDAY_FLATTEN_MINUTES_BEFORE_CLOSE"],
                unknown_reason="RuntimeConfig.paper_execution_equity_friday_flatten_minutes_before_close was unavailable.",
            ),
            "same_bar_stop_target_behaviour": self._candidate_rule_value(
                same_bar.get("if_bar_touches_both_target_and_stop", UNKNOWN),
                source_type="hardcoded policy",
                source=str(same_bar.get("source", UNKNOWN)),
                checked=[
                    "app/framework/engine/shadow.py evaluate_shadow_checkpoint",
                    "app/heartbeat/support.py _build_exit_order_request",
                ],
                unknown_reason="Same-bar replay/runtime behavior source could not be inspected.",
            ),
            "runtime_stop_vs_target_priority": self._candidate_rule_value(
                same_bar.get("runtime_resolution", UNKNOWN),
                source_type="hardcoded policy",
                source="app/heartbeat/support.py: _build_exit_order_request checks stop_loss_hit before profit_capture_hit/take_profit_hit",
                checked=["app/heartbeat/support.py _build_exit_order_request"],
                unknown_reason="Runtime stop/target priority source could not be inspected.",
            ),
        }
        unknowns = [
            key
            for key in (
                "strategy_id",
                "profile_id",
                "timeframe",
                "variant_id",
                "asset_class",
                "broker_lane_route",
                "stop_loss_pct",
                "stop_loss_price_rule",
                "target_multiple",
                "target_pct_or_effective_target_rule",
                "holding_window_minutes",
                "max_hold_minutes",
                "time_exit_policy",
                "same_bar_stop_target_behaviour",
                "runtime_stop_vs_target_priority",
            )
            if self._candidate_rule_field_is_unknown(fields.get(key, {}))
        ]
        readiness = (
            "trade_rules_known_review_still_required"
            if not unknowns
            else "not_ready_trade_rules_unknown"
        )
        return {
            "readiness": readiness,
            "readiness_reasons": (
                [
                    "Exact active paper candidate trade rules resolved; this does not approve paper/live or bypass runtime gates."
                ]
                if not unknowns
                else [f"{key}: {fields[key].get('unknown_reason', 'unknown')}" for key in unknowns]
            ),
            "execution_contract_policy": contract.get("execution_contract_policy", UNKNOWN),
            "paper_contract_loaded": contract.get("paper_contract_loaded", UNKNOWN),
            "replay_vs_paper_contract_match": contract.get("replay_vs_paper_contract_match", UNKNOWN),
            "paper_would_execute_exact_same_rules": contract.get("paper_would_execute_exact_same_rules", UNKNOWN),
            "fields": fields,
            "sources_checked": [
                "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                "UsageLedger.list_strategy_variant_definitions()",
                "StrategyVariantResearchService._resolve_profile for generated candidate profiles",
                "app/framework/runtime/paper_execution_contract.py",
                "RuntimeConfig PAPER_* fields",
                "app/heartbeat/support.py exit/priority/no-overnight policies",
            ],
            "safety_statement": "Reporting only: no gates, approvals, broker routes, orders, or runtime behavior were changed.",
        }

    def _candidate_rule_value(
        self,
        value: Any,
        *,
        source_type: str,
        source: str,
        checked: list[str],
        unknown_reason: str,
    ) -> dict[str, Any]:
        unknown = self._value_is_unknown(value)
        return {
            "value": UNKNOWN if unknown else value,
            "source_type": source_type if not unknown else "unknown",
            "source": source,
            "checked": checked,
            "unknown_reason": unknown_reason if unknown else "",
        }

    def _candidate_rule_field_is_unknown(self, field: dict[str, Any]) -> bool:
        return self._value_is_unknown(field.get("value", UNKNOWN))

    def _value_is_unknown(self, value: Any) -> bool:
        if value is None:
            return True
        if value == "":
            return True
        return str(value).strip().lower() == UNKNOWN

    def _contract_source_type(self, source: Any) -> str:
        source_text = str(source or "").strip()
        if source_text == "variant_params":
            return "variant definition"
        if source_text == "resolved_strategy_profile":
            return "strategy default"
        if source_text.startswith("derived_"):
            return "hardcoded policy"
        return "unknown"

    def _contract_source_detail(self, source: Any, *, field: str) -> str:
        source_text = str(source or "").strip()
        if source_text == "variant_params":
            return f"strategy_variant_definitions.params_json.{field}"
        if source_text == "resolved_strategy_profile":
            return f"resolved StrategyProfile.{field} via build_strategy_registry or StrategyVariantResearchService._resolve_profile"
        if source_text == "derived_stop_times_multiple":
            return "paper_execution_contract.replay_contract_from_variant_definition derives target_pct = stop_loss_pct * target_multiple"
        if source_text == "derived_target_div_stop":
            return "paper_execution_contract.replay_contract_from_variant_definition derives target_multiple = target_pct / stop_loss_pct"
        return (
            f"unknown: checked strategy_variant_definitions.params_json.{field}, resolved StrategyProfile.{field}, "
            "and paper_execution_contract.replay_contract_from_variant_definition"
        )

    def _asset_class_source_type(self, current_values: dict[str, Any]) -> str:
        asset_class = current_values.get("asset_class", UNKNOWN)
        if self._value_is_unknown(asset_class):
            return "unknown"
        profile_source = str(current_values.get("profile_source", "") or "")
        if profile_source and profile_source != UNKNOWN:
            return "strategy default"
        return "variant definition"

    def _paper_broker_route_for_asset(self, asset_class: Any) -> Any:
        normalized = str(asset_class or "").strip().lower()
        if not normalized or normalized == UNKNOWN:
            return UNKNOWN
        if "crypto" in normalized and "equity" not in normalized:
            return {
                "lane": "paper",
                "broker_id": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
                "route_source": "PAPER_EXECUTION_CRYPTO_BROKER_ID",
            }
        if "equity" in normalized or normalized in {"us_equity", "etf"}:
            return {
                "lane": "paper",
                "broker_id": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
                "route_source": "PAPER_EXECUTION_EQUITY_BROKER_ID",
                "trading212_paper_equity_lane": (
                    "eligible_when_configured_and_symbol_allowed"
                    if bool(getattr(self.config, "trading212_paper_execution_enabled", False))
                    else "disabled_or_not_selected"
                ),
            }
        return UNKNOWN

    def _stop_loss_price_rule(self, *, contract: dict[str, Any]) -> Any:
        stop_loss_pct = contract.get("paper_stop_loss_pct")
        if self._value_is_unknown(stop_loss_pct):
            return UNKNOWN
        return f"entry_price * (1 - {float(stop_loss_pct):.10g})"

    def _target_pct_or_rule(self, *, contract: dict[str, Any]) -> Any:
        target_pct = contract.get("paper_target_pct")
        if self._value_is_unknown(target_pct):
            return UNKNOWN
        return {
            "target_pct": target_pct,
            "target_price_rule": f"entry_price * (1 + {float(target_pct):.10g})",
        }

    def _current_paper_candidate_trade_contracts(self, current_values: dict[str, Any]) -> dict[str, Any]:
        contracts: dict[str, Any] = {
            "candidate_replay_trade_contract": {
                "layer": "replay/shadow candidate contract",
                "strategy_id": current_values.get("strategy_id", UNKNOWN),
                "profile_id": current_values.get("profile_id", UNKNOWN),
                "timeframe": current_values.get("timeframe", UNKNOWN),
                "variant_id": current_values.get("variant_id", UNKNOWN),
                "target": current_values.get("target", UNKNOWN),
                "target_multiple": current_values.get("target_multiple", UNKNOWN),
                "target_pct": current_values.get("target_pct", UNKNOWN),
                "stop_loss_pct": current_values.get("stop_loss_pct", UNKNOWN),
                "stop_loss_price": current_values.get("stop_loss_price", UNKNOWN),
                "holding_window_minutes": current_values.get("holding_window_minutes", UNKNOWN),
                "asset_class": current_values.get("asset_class", UNKNOWN),
                "source": current_values.get("value_sources", []),
            },
            "paper_runtime_execution_contract": {
                "lane": "paper",
                "paper_exit_method": current_values.get("paper_exit_method", UNKNOWN),
                "execution_contract_policy": current_values.get("execution_contract_policy", UNKNOWN),
                "paper_contract_loaded": current_values.get("paper_contract_loaded", UNKNOWN),
                "replay_vs_paper_contract_match": current_values.get("replay_vs_paper_contract_match", UNKNOWN),
                "effective_paper_profit_capture_pct": current_values.get("paper_profit_capture_pct", UNKNOWN),
                "effective_paper_managed_exit_policy": current_values.get("paper_managed_exit_policy", UNKNOWN),
                "effective_paper_max_hold_window_minutes": current_values.get("paper_max_hold_window_minutes", UNKNOWN),
                "PAPER_EXECUTION_PROFIT_CAPTURE_PCT": float(getattr(self.config, "paper_execution_profit_capture_pct", 0.0) or 0.0),
                "PAPER_EXECUTION_EQUITY_NO_WEEKEND_CARRY_ENABLED": bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)),
                "PAPER_EXECUTION_EQUITY_FRIDAY_ENTRY_CUTOFF_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
                "PAPER_EXECUTION_EQUITY_FRIDAY_FLATTEN_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
                "PAPER_EXECUTION_EQUITY_BROKER_ID": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
                "PAPER_EXECUTION_CRYPTO_BROKER_ID": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
                "PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT": float(getattr(self.config, "paper_crypto_momentum_stop_loss_pct", 0.0) or 0.0),
                "PAPER_CRYPTO_MOMENTUM_TARGET_MULTIPLE": float(getattr(self.config, "paper_crypto_momentum_target_multiple", 0.0) or 0.0),
                "market_close_exit_enabled_for_candidate": current_values.get("market_close_exit_enabled", UNKNOWN),
                "overnight_allowed_for_candidate": current_values.get("overnight_allowed", UNKNOWN),
                "source": "app/heartbeat/steps/19_execution_paper_exits; app/heartbeat/support.py; RuntimeConfig PAPER_* fields",
            },
        }
        if self.selected_lane in {"live", "both"}:
            contracts["live_runtime_execution_contract"] = {
                "lane": "live",
                "live_exit_method": current_values.get("live_exit_method", UNKNOWN),
                "LIVE_EXECUTION_PROFIT_CAPTURE_PCT": float(getattr(self.config, "live_execution_profit_capture_pct", 0.0) or 0.0),
                "LIVE_EXECUTION_EQUITY_NO_WEEKEND_CARRY_ENABLED": bool(getattr(self.config, "live_execution_equity_no_weekend_carry_enabled", False)),
                "LIVE_EXECUTION_EQUITY_FRIDAY_ENTRY_CUTOFF_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "live_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
                "LIVE_EXECUTION_EQUITY_FRIDAY_FLATTEN_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "live_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
                "LIVE_EXECUTION_EQUITY_BROKER_ID": str(getattr(self.config, "live_execution_equity_broker_id", "") or UNKNOWN),
                "LIVE_EXECUTION_CRYPTO_BROKER_ID": str(getattr(self.config, "live_execution_crypto_broker_id", "") or UNKNOWN),
                "LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT": float(getattr(self.config, "live_crypto_momentum_stop_loss_pct", 0.0) or 0.0),
                "LIVE_CRYPTO_MOMENTUM_TARGET_MULTIPLE": float(getattr(self.config, "live_crypto_momentum_target_multiple", 0.0) or 0.0),
                "market_close_exit_enabled_for_candidate": current_values.get("market_close_exit_enabled", UNKNOWN),
                "overnight_allowed_for_candidate": current_values.get("overnight_allowed", UNKNOWN),
                "live_does_not_inherit_paper_approval": "yes",
                "source": "app/heartbeat/steps/20_execution_live_exits; app/heartbeat/support.py; RuntimeConfig LIVE_* fields",
            }
        return contracts

    def _trade_rule_rows(self, *, current_values: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._trade_rule(
                "entry_signal_rule",
                "all",
                "Strategy classes emit long-only StrategySignal objects only after their candidate gates pass; signal carries entry, stop, target, risk, target_return_pct, holding window, and identity fields.",
                {
                    "strategy_id": current_values.get("strategy_id", UNKNOWN),
                    "profile_id": current_values.get("profile_id", UNKNOWN),
                    "asset_class": current_values.get("asset_class", UNKNOWN),
                },
                "app/framework/strategies/base.py: StrategySignal; app/framework/strategies/common.py: build_signal; strategy-specific evaluate_candidate methods",
            ),
            self._trade_rule(
                "proposal_creation_rule",
                "shadow, replay, paper, live",
                "build_shadow_proposals requires ranked signals, cooldown keys, score threshold, proposal limit, checkpoint windows, symbol, and positive entry price; proposals are watch-only until later gates approve execution.",
                {"proposal_source": "shadow_trade_proposals"},
                "app/framework/engine/shadow.py: build_shadow_proposals; app/heartbeat/steps/28_shadow_proposals/implementation/main.py: run_implementation",
            ),
            self._trade_rule(
                "entry_decision_rule",
                "paper, live",
                "Paper CFO and live CFO convert proposals into order requests only after lane enablement, account/market/daily protection, slots, duplicate checks, strategy allowlists, manual/exact-variant gates for paper, and broker validation pass.",
                {
                    "paper_method": "29_risk_cfo -> 30_execution_paper",
                    "live_method": "31_risk_live_cfo -> 32_execution_live",
                },
                "app/heartbeat/steps/29_risk_cfo/implementation/main.py; app/heartbeat/support.py: _build_paper_trade_approval; app/heartbeat/steps/31_risk_live_cfo/implementation/main.py; app/heartbeat/support.py: _build_live_trade_approval",
            ),
            self._trade_rule(
                "open_position_rule",
                "paper, live",
                "Exit steps inspect broker positions, ignore Trading 212 price-seed positions, and match each real position to the most protective persisted managed entry order by symbol/broker.",
                {"position_source": "broker sync state plus paper_trade_orders"},
                "app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py; app/heartbeat/support.py: _find_most_protective_managed_entry_order",
            ),
            self._trade_rule(
                "profit_target_rule",
                "replay, shadow, paper, live",
                "Percent-based signals set target_price = entry_price * (1 + stop_loss_pct * target_multiple); volatility breakout sets target from ATR. Runtime exits first use current profit_capture_pct when configured, otherwise legacy planned target_price. Exact replay-contract paper variants use the stored replay target and must not be overridden by the generic paper profit-capture knob.",
                {
                    "target": current_values.get("target", UNKNOWN),
                    "target_multiple": current_values.get("target_multiple", UNKNOWN),
                    "target_pct": current_values.get("target_pct", UNKNOWN),
                    "paper_profit_capture_pct": current_values.get(
                        "paper_profit_capture_pct",
                        getattr(self.config, "paper_execution_profit_capture_pct", UNKNOWN),
                    ),
                    "execution_contract_policy": current_values.get("execution_contract_policy", UNKNOWN),
                    "live_profit_capture_pct": getattr(self.config, "live_execution_profit_capture_pct", UNKNOWN),
                },
                "app/framework/strategies/common.py: build_signal; app/framework/strategies/momentum_breakout.py: MomentumVolatilityBreakoutStrategy.evaluate_candidate; app/heartbeat/support.py: _build_exit_order_request / _current_profit_capture_pct",
            ),
            self._trade_rule(
                "stop_loss_rule",
                "replay, shadow, paper, live",
                "Percent-based signals set stop_loss_price = entry_price * (1 - stop_loss_pct); volatility breakout sets stop from ATR. Runtime exits sell when latest low <= effective stop, with break-even-next-bar support when armed.",
                {
                    "stop_loss_pct": current_values.get("stop_loss_pct", UNKNOWN),
                    "stop_loss_price": current_values.get("stop_loss_price", UNKNOWN),
                },
                "app/framework/strategies/common.py: build_signal; app/framework/strategies/momentum_breakout.py: MomentumVolatilityBreakoutStrategy.evaluate_candidate; app/heartbeat/support.py: _build_exit_order_request / _break_even_active_before_bar",
            ),
            self._trade_rule(
                "holding_window_time_exit_rule",
                "replay, shadow, paper, live",
                "Replay exits at the checkpoint due bar when no stop/target occurs. Runtime exits when holding_window_minutes elapses; mean_reversion.snapback uses profit_after_1h_else_1d and crypto_momentum.trend uses profit_capture_else_1d, both with 1440 minute max hold.",
                {"holding_window_minutes": current_values.get("holding_window_minutes", UNKNOWN)},
                "app/framework/engine/shadow.py: evaluate_shadow_checkpoint; app/heartbeat/support.py: _build_exit_order_request / _paper_managed_exit_policy / _paper_exit_policy_holding_window_minutes / _paper_max_hold_window_minutes",
            ),
            self._trade_rule(
                "market_close_force_exit_rule",
                "paper, live, equity",
                "If equity no-overnight carry is enabled and the configured market session is within flatten_minutes before close, exit reason becomes equity_no_overnight_carry before time-exit rules.",
                {
                    "market_close_exit_enabled": current_values.get("market_close_exit_enabled", UNKNOWN),
                    "flatten_minutes_before_close": int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
                    "market_timezone": str(getattr(self.config, "market_timezone", UNKNOWN) or UNKNOWN),
                },
                "app/heartbeat/support.py: _equity_flatten_due / _market_session_minutes; app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py",
            ),
            self._trade_rule(
                "overnight_position_policy",
                "paper, live, equity, crypto",
                "Equity entries are blocked near close and open equity positions are flattened near close when no-overnight carry is enabled. Crypto is not market-close flattened and relies on hard max-hold exits.",
                {"overnight_allowed": current_values.get("overnight_allowed", UNKNOWN)},
                "app/heartbeat/support.py: _equity_entry_cutoff_active / _equity_flatten_due / _paper_max_hold_window_minutes; CONSTRAINTS.md: Active Paper Envelope",
            ),
            self._trade_rule(
                "same_bar_target_stop_resolution",
                "replay, shadow, paper, live",
                "Replay marks a bar that touches both stop and target as ambiguous_range and exits at close with neutral fitness. Runtime checks stop before profit capture/target on the latest bar.",
                {"same_bar_behavior": "replay=ambiguous_close_neutral_fitness; runtime=stop_checked_first"},
                "app/framework/engine/shadow.py: evaluate_shadow_checkpoint / _compute_fitness_score; app/heartbeat/support.py: _build_exit_order_request",
            ),
            self._trade_rule(
                "paper_exit_execution_rule",
                "paper",
                "Paper exit requests are routed as paper sell/flatten orders, then persisted with planned stop/target/window/policy, exit_reason, linked entry order, and exit quality audit.",
                {"paper_exit_method": current_values.get("paper_exit_method", UNKNOWN)},
                "app/heartbeat/steps/19_execution_paper_exits/implementation/main.py: run_implementation; app/framework/runtime/execution_router.py: ExecutionRouter.route_order_request; app/framework/storage/usage.py: record_paper_trade_orders",
            ),
            self._trade_rule(
                "live_exit_execution_rule",
                "live",
                "Live exits reuse the same persisted plan fields as paper, use live limit buffers, route through the live lane, may record live_dry intents when mutation is disabled, and persist Alpaca Live responses under broker_id=alpaca_live.",
                {"live_exit_method": current_values.get("live_exit_method", UNKNOWN)},
                "app/heartbeat/steps/20_execution_live_exits/implementation/main.py: run_implementation; app/framework/runtime/execution_router.py: ExecutionRouter.route_order_request; app/framework/runtime/live_guard.py: LiveRiskGuard",
            ),
            self._trade_rule(
                "failed_exit_order_handling",
                "paper, live",
                "If an exit request cannot be built or routed, the step records skipped/errors in state. Successfully canceled refreshed orders are persisted; failed refreshes skip that position for the tick.",
                {"failure_state": "paper_exit_management/live_exit_management errors, skipped, refresh_errors"},
                "app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py",
            ),
            self._trade_rule(
                "duplicate_exit_order_guard",
                "paper, live",
                "If an open sell limit already exists for the symbol and is not stale/non-marketable, the position is skipped with exit_order_already_open; stale or non-marketable exits are canceled/refreshed before replacement.",
                {"duplicate_guard": "exit_order_already_open / exit_limit_not_marketable / exit_limit_stale"},
                "app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py; app/heartbeat/support.py: _open_exit_order_refresh_reason",
            ),
            self._trade_rule(
                "position_reconciliation_rule",
                "paper, live",
                "Positions are reconciled from broker sync state to persisted entry orders. Missing managed entry plans normally skip exits, except equity close flattening can synthesize an unmanaged no-overnight flatten plan.",
                {"reconciliation": "broker positions + recent execution lane trade orders"},
                "app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py; app/heartbeat/support.py: _build_unmanaged_equity_flatten_entry_order / _order_has_managed_exit_plan",
            ),
        ]

    def _replay_vs_runtime_consistency(self) -> dict[str, Any]:
        return {
            "does_replay_use_same_target_stop_time_exit_rules_as_paper": "partially",
            "replay_vs_paper_details": (
                "Replay uses proposal stop_loss_price, target_price, checkpoint due time, break-even-next-bar, "
                "cost/slippage assumptions, and time_exit. Paper uses the persisted entry plan plus current "
                "runtime profit_capture_pct, no-overnight flatten, broker latest bars, and broker order routing."
            ),
            "does_paper_use_same_exit_rules_as_live": "mostly_yes",
            "paper_vs_live_details": (
                "Paper and live both call _build_exit_order_request. Live differs by using live limit buffers, "
                "live profit_capture_pct, live runtime mode/live guard routing, and live_dry intents when live "
                "mutation is not allowed."
            ),
            "known_differences": [
                "Replay same-bar stop+target becomes ambiguous_range at close and neutral fitness; runtime checks stop before profit target.",
                "Replay does not place broker orders and models friction; paper/live use actual adapter order requests and fills.",
                "Runtime can replace legacy target with current PAPER/LIVE_EXECUTION_PROFIT_CAPTURE_PCT.",
                "Runtime equity no-overnight flatten has no direct replay equivalent in evaluate_shadow_checkpoint.",
                "Live has LiveRiskGuard and live_dry mode; paper does not.",
            ],
            "differences_intentional": "yes",
            "source": "app/framework/engine/shadow.py: evaluate_shadow_checkpoint; app/heartbeat/support.py: _build_exit_order_request; app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py; app/framework/runtime/live_guard.py",
        }

    def _market_close_overnight_risk(self) -> dict[str, Any]:
        enabled = bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False))
        entry_cutoff = int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0)
        flatten_minutes = int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0)
        return {
            "are_equity_positions_force_closed_before_market_close": "yes" if enabled else "no",
            "minutes_before_close_entry_block": entry_cutoff,
            "minutes_before_close_force_exit": flatten_minutes,
            "timezone_or_session_calendar": str(getattr(self.config, "market_timezone", UNKNOWN) or UNKNOWN),
            "session_close_source": "market_gate.next_close when same-day available, otherwise default 16:00 in market_timezone",
            "what_happens_if_close_attempt_fails": (
                "The position remains open; the tick records skipped/errors such as unmanaged_flatten_failed, "
                "exit_order_refresh_failed, broker_order_build_failed, or router error in paper_exit_management/live_exit_management."
            ),
            "can_positions_be_carried_overnight": "equity_policy_no_when_flatten_succeeds; yes_if_close_attempt_fails_or_policy_disabled; crypto_yes_until_max_hold",
            "are_crypto_trades_exempt_because_crypto_trades_24_7": "yes",
            "where_logged": "paper_trade_orders.raw_json.exit_reason=equity_no_overnight_carry plus paper_exit_management/live_exit_management state",
            "source": "app/heartbeat/support.py: _equity_entry_cutoff_active / _equity_flatten_due / _market_session_minutes; app/heartbeat/steps/19_execution_paper_exits/implementation/main.py; app/heartbeat/steps/20_execution_live_exits/implementation/main.py",
        }

    def _same_bar_target_stop_ambiguity(self) -> dict[str, Any]:
        return {
            "bar_based_replay_resolution": "ambiguous_range_exit_at_bar_close",
            "if_bar_touches_both_target_and_stop": "outcome_status=ambiguous_range; notes=stop_and_target_touched_same_bar; exit_price=bar close or entry fallback",
            "conservative_or_optimistic": "neither_purely; ambiguous outcome is scored neutral by _compute_fitness_score",
            "runtime_resolution": "stop_loss_hit is checked before profit_capture_hit/take_profit_hit in _build_exit_order_request",
            "documented": "yes",
            "tested": "unknown",
            "source": "app/framework/engine/shadow.py: evaluate_shadow_checkpoint / _compute_fitness_score; app/heartbeat/support.py: _build_exit_order_request",
        }

    def _trade_rule_diagnostics(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        recent_orders = list(snapshot.get("recent_orders", []) or [])
        recent_ticks = list(snapshot.get("recent_tick_runs", []) or [])
        paper_orders = [row for row in recent_orders if self._order_is_paper(row)]
        live_orders = [row for row in recent_orders if self._order_is_live(row)]
        paper_exits = [row for row in paper_orders if self._order_side(row) == "sell"]
        live_exits = [row for row in live_orders if self._order_side(row) == "sell"]
        exit_reason_counts = self._exit_reason_counts([*paper_exits, *live_exits])
        evaluation_counts = self._evaluation_exit_counts(list(snapshot.get("evaluations", []) or []))
        failed_attempts = self._recent_failed_exit_attempts(recent_ticks)
        return {
            "recent_open_paper_positions": self._recent_open_paper_position_summary(paper_orders),
            "recent_paper_exits": len(paper_exits),
            "recent_live_exits": len(live_exits),
            "recent_exit_reason_counts": exit_reason_counts,
            "recent_failed_close_attempts": failed_attempts,
            "recent_target_hit_count": int(exit_reason_counts.get("take_profit_hit", 0) or 0) + int(exit_reason_counts.get("profit_capture_hit", 0) or 0) + evaluation_counts["target_hit_count"],
            "recent_stop_hit_count": int(exit_reason_counts.get("stop_loss_hit", 0) or 0) + evaluation_counts["stop_hit_count"],
            "recent_time_exit_count": int(exit_reason_counts.get("holding_window_elapsed", 0) or 0) + int(exit_reason_counts.get("max_holding_window_elapsed", 0) or 0) + evaluation_counts["time_exit_count"],
            "recent_market_close_exit_count": int(exit_reason_counts.get("equity_no_overnight_carry", 0) or 0),
            "current_paper_live_execution_config_state": self._current_execution_config_state(),
            "sources": [
                "UsageLedger.list_recent_execution_lane_trade_orders(limit=1000)",
                "UsageLedger.list_strategy_variant_evaluations(limit=1000)",
                "tick_runs.state_snapshot_json paper_exit_management/live_exit_management when available",
            ],
        }

    def _trade_rule_paper_readiness(
        self,
        *,
        current_values: dict[str, Any],
        candidate_trade_rules: dict[str, Any],
        rules: list[dict[str, Any]],
        consistency: dict[str, Any],
        overnight: dict[str, Any],
    ) -> dict[str, Any]:
        critical_unknowns: list[str] = []
        if str(candidate_trade_rules.get("readiness", "") or "") == "trade_rules_known_review_still_required":
            return {
                "paper_approval_readiness": "trade_rules_known_review_still_required",
                "reasons": [
                    "Exact active paper candidate trade rules resolved; this does not approve paper or bypass manual/exact-variant gates."
                ],
            }
        for reason in list(candidate_trade_rules.get("readiness_reasons", []) or []):
            critical_unknowns.append(str(reason))
        rule_sources = {str(row.get("rule_name", "")): str(row.get("source_evidence", "")) for row in rules}
        if rule_sources.get("profit_target_rule") in ("", UNKNOWN, UNKNOWN_SOURCE):
            critical_unknowns.append("profit_target_rule")
        if current_values.get("target_pct") == UNKNOWN and current_values.get("target") == UNKNOWN:
            critical_unknowns.append("profit_target_rule_current_candidate_value")
        if rule_sources.get("stop_loss_rule") in ("", UNKNOWN, UNKNOWN_SOURCE):
            critical_unknowns.append("stop_loss_rule")
        if current_values.get("stop_loss_pct") == UNKNOWN and current_values.get("stop_loss_price") == UNKNOWN:
            critical_unknowns.append("stop_loss_rule_current_candidate_value")
        if rule_sources.get("holding_window_time_exit_rule") in ("", UNKNOWN, UNKNOWN_SOURCE):
            critical_unknowns.append("time_exit_rule")
        if current_values.get("holding_window_minutes") == UNKNOWN:
            critical_unknowns.append("time_exit_rule_current_candidate_value")
        if overnight.get("are_equity_positions_force_closed_before_market_close") in ("", UNKNOWN):
            critical_unknowns.append("market_close_overnight_rule")
        if current_values.get("market_close_exit_enabled") == UNKNOWN or current_values.get("overnight_allowed") == UNKNOWN:
            critical_unknowns.append("market_close_overnight_current_candidate_value")
        if consistency.get("does_replay_use_same_target_stop_time_exit_rules_as_paper") in ("", UNKNOWN):
            critical_unknowns.append("replay_vs_paper_consistency")
        if critical_unknowns:
            return {
                "paper_approval_readiness": "not_ready_trade_rules_unknown",
                "reasons": sorted(set(critical_unknowns)),
            }
        return {
            "paper_approval_readiness": "trade_rules_known_review_still_required",
            "reasons": [
                "Trade rules are renderable from code evidence; this does not approve paper or bypass manual/exact-variant gates."
            ],
        }

    def _trade_rule(
        self,
        rule_name: str,
        applies_to: str,
        condition_checked: str,
        current_candidate_value: dict[str, Any],
        source_evidence: str,
    ) -> dict[str, Any]:
        return {
            "rule_name": rule_name,
            "applies_to": applies_to,
            "condition_checked": condition_checked,
            "current_candidate_value": current_candidate_value,
            "source_evidence": source_evidence,
        }

    def _matching_variant_definition(
        self,
        *,
        definitions: list[dict[str, Any]],
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> dict[str, Any]:
        for row in definitions:
            if (
                str(row.get("base_strategy_id", "") or "") == strategy_id
                and str(row.get("profile_id", "") or "") == profile_id
                and str(row.get("timeframe", "") or "") == timeframe
                and str(row.get("variant_id", "") or "") == variant_id
            ):
                return dict(row)
        return {}

    def _variant_params(self, definition: dict[str, Any]) -> dict[str, Any]:
        for key in ("params_json", "params", "parameters"):
            value = definition.get(key)
            if isinstance(value, dict):
                return dict(value)
            if isinstance(value, str) and value.strip():
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
        raw = definition.get("raw_json")
        if isinstance(raw, dict):
            params = raw.get("params") or raw.get("params_json")
            if isinstance(params, dict):
                return dict(params)
        return {}

    def _registry_profile(self, *, strategy_id: str, profile_id: str) -> Any | None:
        if not strategy_id or not profile_id:
            return None
        for strategy in build_strategy_registry():
            for profile in strategy.build_profiles(self.config):
                if profile.strategy_id == strategy_id and profile.profile_id == profile_id:
                    return profile
        return None

    def _profile_for_candidate_definition(
        self,
        *,
        definition: dict[str, Any],
        ledger: Any | None,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        direct = self._registry_profile(strategy_id=strategy_id, profile_id=profile_id)
        if direct is not None:
            return {
                "profile": direct,
                "source": "strategy default: build_strategy_registry direct profile",
            }
        if not definition or ledger is None:
            return {
                "profile": None,
                "source": "unknown",
                "unknown_reason": (
                    "Checked build_strategy_registry; exact generated profile fallback requires "
                    "strategy_variant_definitions plus a UsageLedger, but one was unavailable."
                ),
            }
        try:
            from app.framework.reporting.strategy_variant_research import (
                StrategyVariantResearchService,
            )

            profile = StrategyVariantResearchService(
                config=self.config,
                usage_ledger=ledger,
            )._resolve_profile(  # noqa: SLF001 - read-only report mirrors candidate readiness.
                base_strategy_id=strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
            return {
                "profile": profile,
                "source": "strategy default: StrategyVariantResearchService._resolve_profile generated profile",
            }
        except Exception:
            return {
                "profile": None,
                "source": "unknown",
                "unknown_reason": (
                    "Checked build_strategy_registry and StrategyVariantResearchService._resolve_profile; "
                    "no direct or generated profile resolved."
                ),
            }

    def _matching_recent_proposal(
        self,
        *,
        proposals: list[dict[str, Any]],
        strategy_id: str,
        profile_id: str,
        variant_id: str,
    ) -> dict[str, Any]:
        for row in proposals:
            if not strategy_id or str(row.get("strategy_id", "") or "") != strategy_id:
                continue
            if profile_id and str(row.get("profile_id", "") or "") != profile_id:
                continue
            proposal_variant = str(row.get("variant_id", "") or "")
            if variant_id and proposal_variant and proposal_variant != variant_id:
                continue
            return dict(row)
        return {}

    def _market_close_exit_enabled_for_asset(self, asset_class: Any) -> Any:
        normalized = str(asset_class or "").strip().lower()
        if not normalized or normalized == UNKNOWN:
            return UNKNOWN
        if "crypto" in normalized and "equity" not in normalized:
            return "no"
        if "equity" in normalized or normalized in {"us_equity", "etf"}:
            return "yes" if bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)) else "no"
        return UNKNOWN

    def _overnight_allowed_for_asset(self, asset_class: Any) -> Any:
        normalized = str(asset_class or "").strip().lower()
        if not normalized or normalized == UNKNOWN:
            return UNKNOWN
        if "crypto" in normalized and "equity" not in normalized:
            return "yes"
        if "equity" in normalized or normalized in {"us_equity", "etf"}:
            return "no" if bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)) else "yes"
        return UNKNOWN

    def _first_numeric(self, *values: Any) -> Any:
        for value in values:
            if value in (None, "", UNKNOWN):
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return UNKNOWN

    def _order_side(self, row: dict[str, Any]) -> str:
        return str(row.get("side", "") or row.get("order_side", "") or "").strip().lower()

    def _order_status(self, row: dict[str, Any]) -> str:
        return str(row.get("status", "") or "").strip().lower()

    def _order_exit_reason(self, row: dict[str, Any]) -> str:
        raw = row.get("raw_json")
        if not isinstance(raw, dict):
            raw = {}
        return str(row.get("exit_reason") or raw.get("exit_reason") or "").strip()

    def _exit_reason_counts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in rows:
            reason = self._order_exit_reason(row) or "unknown"
            counts[reason] = int(counts.get(reason, 0) or 0) + 1
        return counts

    def _evaluation_exit_counts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        counts = {
            "target_hit_count": 0,
            "stop_hit_count": 0,
            "time_exit_count": 0,
            "ambiguous_count": 0,
        }
        for row in rows:
            counts["target_hit_count"] += int(row.get("target_hit_count", 0) or 0)
            counts["stop_hit_count"] += int(row.get("stop_hit_count", 0) or 0)
            counts["time_exit_count"] += int(row.get("time_exit_count", 0) or 0)
            counts["ambiguous_count"] += int(row.get("ambiguous_count", 0) or 0)
        return counts

    def _recent_open_paper_position_summary(self, paper_orders: list[dict[str, Any]]) -> Any:
        open_like: dict[str, dict[str, Any]] = {}
        closed_symbols: set[str] = set()
        for row in paper_orders:
            symbol = str(row.get("symbol", "") or "").upper()
            if not symbol:
                continue
            side = self._order_side(row)
            status = self._order_status(row)
            if side == "sell" and status not in {"rejected", "canceled", "cancelled"}:
                closed_symbols.add(symbol)
                continue
            if side == "buy" and status not in {"rejected", "canceled", "cancelled"}:
                open_like.setdefault(
                    symbol,
                    {
                        "symbol": symbol,
                        "broker_id": str(row.get("broker_id", "") or ""),
                        "strategy_id": str(row.get("strategy_id", "") or ""),
                        "status": status or UNKNOWN,
                    },
                )
        for symbol in closed_symbols:
            open_like.pop(symbol, None)
        if not open_like:
            return []
        return list(open_like.values())[:25]

    def _recent_failed_exit_attempts(self, tick_rows: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in tick_rows:
            snapshot = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            if not isinstance(snapshot, dict):
                continue
            state = snapshot.get("state", snapshot)
            if not isinstance(state, dict):
                continue
            for key in ("paper_exit_management", "live_exit_management"):
                payload = state.get(key, {})
                if not isinstance(payload, dict):
                    continue
                for error in payload.get("errors", []) or []:
                    if isinstance(error, dict):
                        reason = str(error.get("error") or error.get("reason") or "exit_error").strip()
                        counts[reason] = int(counts.get(reason, 0) or 0) + 1
                for error in payload.get("refresh_errors", []) or []:
                    if isinstance(error, dict):
                        reason = str(error.get("error") or error.get("reason") or "exit_refresh_error").strip()
                        counts[reason] = int(counts.get(reason, 0) or 0) + 1
        return counts

    def _promotion_gates_section(self) -> dict[str, Any]:
        min_proposals = int(getattr(self.config, "research_min_proposals", 0) or 0)
        min_windows = int(getattr(self.config, "research_min_windows", 0) or 0)
        min_net = float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0)
        min_win = float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0)
        gates = [
            self._gate("replay_windows", min_windows, "pass when windows_tested_count >= threshold", "app/framework/reporting/promotion_blocker_report.py: PromotionBlockerReport._build_candidate_row"),
            self._gate("minimum_sample_size", min_proposals, "pass when sample_size/latest_sample_size >= threshold", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons; app/framework/reporting/promotion_blocker_report.py: _build_candidate_row"),
            self._gate("minimum_net_return_after_costs", min_net, "pass when net_return_after_costs >= threshold", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("minimum_win_rate", min_win, "pass when win_rate >= threshold", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("replay_window_requirements", "sample_size positive or no coverage failure; zero-decision reason must not be insufficient history or missing bars", "coverage failures block promotion", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_thresholds/_promotion_gate_failure_reasons"),
            self._gate("drawdown_vs_return", "drawdown <= abs(net_return_after_costs)", "drawdown above absolute net return fails as max_drawdown_too_high", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("concentration_symbol_diversity", "> 1 symbol with decisions when sample_size > 0", "single-symbol decision set fails as concentration_fragility", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("paper_candidate_audit_sample_size", f">= {min_proposals} hard gate; < 150 is a fragility flag", "too little audit evidence blocks or marks fragility", "app/framework/reporting/paper_candidate_audit.py: _fragility_flags/_audit_verdict"),
            self._gate("paper_candidate_audit_concentration", "< 50% profit from one symbol and < 75% from one month", "dominant symbol/month rejects due to concentration", "app/framework/reporting/paper_candidate_audit.py: _fragility_flags/_audit_verdict"),
            self._gate("paper_candidate_audit_drawdown", "< 0.9 audit drawdown fragility threshold", "high_drawdown_despite_positive_return rejects due to drawdown", "app/framework/reporting/paper_candidate_audit.py: _fragility_flags/_audit_verdict"),
            self._gate("cost_drag", "gross-positive/net-negative count < max(10, sample_size // 10)", "too many gross winners erased by costs is fragile", "app/framework/reporting/paper_candidate_audit.py: _fragility_flags"),
            self._gate("stop_hit_fragility", "stop_hit_count must not exceed target_hit_count while stop hits dominate exits", "too_many_stop_hits fails promotion", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("time_exit_fragility", "time_exit_count must not exceed target/stop exits and be >= 2", "too_many_time_exits fails promotion", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("zero_decision_guards", "zero samples require a non-data-coverage reason; otherwise fail closed", "insufficient coverage/no candidates/no trades/no usable decisions block promotion", "app/framework/reporting/variant_research_cycle.py: _promotion_gate_failure_reasons"),
            self._gate("manual_paper_approval", "strategy_promotions.paper_approved=true", "broker paper approval cannot pass without persisted manual approval", "app/framework/reporting/promotion_blocker_report.py: _build_candidate_row; app/framework/storage/usage.py: approve_strategy_for_paper"),
            self._gate("enabled_exact_variant", "strategy_variant_definitions.enabled=true for exact strategy/profile/timeframe/variant", "runtime paper authority requires the exact enabled variant row", "app/framework/reporting/promotion_blocker_report.py: _build_candidate_row; app/framework/strategies/registry.py: _apply_enabled_variant_overrides"),
            self._gate("live_manual_approval", "strategy_promotions.live_approved=true plus live lane final guards", "live stays blocked unless independent live gates and manual approval pass", "CONSTRAINTS.md: Live Lane; app/heartbeat/steps/32_execution_live/implementation/main.py"),
        ]
        return {
            "threshold_source": "app/framework/runtime/settings.py: load_runtime_config / RuntimeConfig",
            "gates": gates,
        }

    def _strategy_inventory_section(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        profiles = []
        for strategy in build_strategy_registry():
            for profile in strategy.build_profiles(self.config):
                profiles.append(
                    {
                        "strategy_id": profile.strategy_id,
                        "template_id": profile.family,
                        "profile_id": profile.profile_id,
                        "label": profile.label,
                        "asset_classes": list(profile.asset_classes),
                        "equity_crypto": self._equity_crypto(profile.asset_classes),
                        "timeframes": [self._holding_window_to_timeframe(profile.holding_window_code)],
                        "holding_window_minutes": profile.holding_window_minutes,
                        "status": "research_only" if profile.parameters.get("research_only") else "registered",
                        "source": f"{strategy.__class__.__module__.replace('.', '/')}.py:{strategy.__class__.__name__}",
                    }
                )
        db_definitions = list(snapshot.get("definitions", []) or [])
        for row in self._summarize_variant_definitions(db_definitions):
            profiles.append(
                {
                    "strategy_id": str(row.get("base_strategy_id", "") or ""),
                    "template_id": str(row.get("created_by", "") or row.get("generation_reason", "") or "variant_definition"),
                    "profile_id": str(row.get("profile_id", "") or ""),
                    "label": str(row.get("label", "") or ""),
                    "asset_classes": [str(row.get("asset_class", "") or UNKNOWN)] if row.get("asset_class") else [],
                    "equity_crypto": str(row.get("asset_class", "") or UNKNOWN),
                    "timeframes": [str(row.get("timeframe", "") or UNKNOWN)],
                    "holding_window_minutes": UNKNOWN,
                    "status": self._variant_status(row),
                    "source": "table: strategy_variant_definitions via UsageLedger.list_strategy_variant_definitions",
                }
            )
        return {
            "registry_source": "app/framework/strategies/registry.py: build_strategy_registry",
            "database_source": "strategy_variant_definitions" if snapshot.get("db_available") == "yes" else "unavailable",
            "items": profiles,
            "db_definition_count_included": len(db_definitions),
        }

    def _current_db_state(self, *, snapshot: dict[str, Any]) -> dict[str, Any]:
        if snapshot.get("db_available") != "yes":
            return {
                "db_available": "no",
                "db_error": str(snapshot.get("db_error") or "database_unavailable"),
                "paper_runtime_allowed": UNKNOWN,
                "paper_trading_allowed": UNKNOWN,
                "live_runtime_allowed": UNKNOWN,
                "live_trading_allowed": UNKNOWN,
                "source": "UsageLedger(read_only=True, skip_schema_bootstrap=True)",
            }
        promotions = list(snapshot.get("promotions", []) or [])
        definitions = list(snapshot.get("definitions", []) or [])
        evaluations = list(snapshot.get("evaluations", []) or [])
        generated_definitions = [
            row for row in definitions if self._is_generated_definition(row)
        ]
        passing_evaluations = [
            row for row in evaluations if str(row.get("recommended_status", "") or "") == "paper_candidate_requires_manual_approval"
        ]
        latest_reports = self._latest_report_paths()
        best_evaluation = dict(snapshot.get("best_evaluation", {}) or {})
        best_identity = str(snapshot.get("best_candidate") or UNKNOWN)
        current_blockers = list(snapshot.get("best_evaluation_failure_reasons", []) or [])
        paper_candidate = best_evaluation if str(best_evaluation.get("recommended_status", "") or "") == "paper_candidate_requires_manual_approval" else {}
        paper_approved = self._promotion_is_approved(
            promotions=promotions,
            strategy_id=str(best_evaluation.get("base_strategy_id", "") or ""),
            profile_id=str(best_evaluation.get("profile_id", "") or ""),
            field="paper_approved",
        )
        enabled_exact_variant = self._has_enabled_exact_variant(
            definitions=definitions,
            evaluation=best_evaluation,
        )
        if paper_candidate and not paper_approved:
            current_blockers = ["manual_paper_approval_missing", *current_blockers]
        if paper_candidate and not enabled_exact_variant:
            current_blockers = ["enabled_exact_variant_missing", *current_blockers]
        if len(current_blockers) > 1:
            current_blockers = [
                reason for reason in current_blockers
                if reason != "passes_variant_thresholds"
            ]
        elif current_blockers == ["passes_variant_thresholds"]:
            current_blockers = ["research_gates_passed"]
        paper_allowed = "yes" if paper_candidate and paper_approved and enabled_exact_variant else "no"
        live_approved_count = sum(1 for row in promotions if bool(row.get("live_approved")))
        paper_runtime_allowed = (
            paper_allowed == "yes"
            and bool(getattr(self.config, "paper_execution_enabled", False))
            and not bool(getattr(self.config, "paper_execution_kill_switch", True))
        )
        live_gate_allowed = bool(getattr(self.config, "live_execution_enabled", False)) and live_approved_count > 0
        live_runtime_allowed = (
            live_gate_allowed
            and not bool(getattr(self.config, "live_execution_kill_switch", True))
        )
        latest_cycle = dict(snapshot.get("latest_research_cycle", {}) or {})
        return {
            "db_available": "yes",
            "db_backend": str(snapshot.get("db_backend") or UNKNOWN),
            "current_known_best_candidate": best_identity,
            "current_paper_candidate": self._identity_from_evaluation(paper_candidate) if paper_candidate else "none",
            "paper_candidate_status": "eligible_requires_manual_approval" if paper_candidate else "none",
            "paper_runtime_allowed": "yes" if paper_runtime_allowed else "no",
            "paper_runtime_allowed_reason": (
                "paper_execution_enabled_and_kill_switch_off_and_manual_approval_and_exact_variant_enabled"
                if paper_runtime_allowed
                else "requires_paper_execution_enabled_kill_switch_off_manual_approval_and_exact_variant"
            ),
            "paper_trading_allowed": paper_allowed,
            "live_runtime_allowed": "yes" if live_runtime_allowed else "no",
            "live_runtime_allowed_reason": (
                "live_execution_enabled_live_approved_kill_switch_off"
                if live_runtime_allowed
                else "requires_independent_live_approval_live_execution_enabled_kill_switch_off_and_live_guard_pass"
            ),
            "live_trading_allowed": "yes" if live_gate_allowed else "no",
            "live_trading_allowed_reason": (
                "live_execution_enabled_and_live_approved_record_present"
                if live_gate_allowed
                else "not_both_live_execution_enabled_and_live_approved"
            ),
            "latest_research_cycle_id": str(latest_cycle.get("tick_id") or UNKNOWN),
            "latest_research_cycle_report_path": latest_reports.get("research_status", UNKNOWN),
            "latest_god_cycle_report_path": latest_reports.get("research_god_cycle", UNKNOWN),
            "generated_candidates": len(generated_definitions),
            "generated_candidates_replayed": len(
                [
                    row for row in evaluations
                    if self._is_generated_evaluation(row)
                    and int(row.get("sample_size", 0) or 0) > 0
                ]
            ),
            "generated_candidates_passing_gates": len([row for row in passing_evaluations if self._is_generated_evaluation(row)]),
            "number_replayed": len([row for row in evaluations if int(row.get("sample_size", 0) or 0) > 0]),
            "number_passing_gates": len(passing_evaluations),
            "current_blockers": current_blockers or ["none"],
            "waiting_for": self._waiting_for_from_blockers(current_blockers),
            "next_operator_action": self._next_command_from_blockers(current_blockers),
            "sources": [
                "bounded UsageLedger reads from centaur_ai_context",
                "UsageLedger.list_strategy_promotions/list_strategy_variant_definitions/list_strategy_variant_evaluations",
            ],
        }

    def _latest_evidence_summary(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
    ) -> dict[str, Any]:
        best = dict(snapshot.get("best_evaluation", {}) or {})
        decisions = list(snapshot.get("latest_research_decisions", []) or [])
        first_decision = decisions[0] if decisions else {}
        tested_symbols = first_decision.get("tested_symbols") or []
        raw = dict(best.get("raw_json", {}) or best.get("raw", {}) or {})
        diagnostics = dict(raw.get("diagnostics", {}) or {})
        coverage = dict(diagnostics.get("replay_coverage", {}) or {})
        return {
            "best_candidate": db_summary.get("current_known_best_candidate", UNKNOWN),
            "net_return_after_costs_pct": self._first_known(best.get("net_return_after_costs"), UNKNOWN),
            "win_rate": self._first_known(best.get("win_rate"), UNKNOWN),
            "sample_size_or_outcomes_recorded": self._first_known(best.get("sample_size"), first_decision.get("outcomes_recorded"), UNKNOWN),
            "max_drawdown": self._first_known(best.get("drawdown"), UNKNOWN),
            "replay_windows_used": self._first_known(
                first_decision.get("tested_replay_windows"),
                first_decision.get("windows_tested_count"),
                UNKNOWN,
            ),
            "full_available_history_used": self._first_known(
                coverage.get("full_available_history_used"),
                first_decision.get("small_subset_test_reason") == "full_available_history_tested"
                if first_decision
                else UNKNOWN,
                UNKNOWN,
            ),
            "symbols_tested": self._first_known(best.get("symbols_tested"), tested_symbols, UNKNOWN),
            "main_blocker_reasons": db_summary.get("current_blockers", [UNKNOWN]),
            "source": "UsageLedger.list_strategy_variant_evaluations plus latest research_cycle_decisions",
        }

    def _safety_model(
        self,
        *,
        snapshot: dict[str, Any],
        db_summary: dict[str, Any],
    ) -> dict[str, Any]:
        recent_orders = list(snapshot.get("recent_orders", []) or [])
        paper_orders = [
            row for row in recent_orders
            if str(row.get("environment", "") or row.get("mode", "") or "").lower() != "live"
        ]
        live_orders = [
            row for row in recent_orders
            if str(row.get("environment", "") or row.get("mode", "") or "").lower() == "live"
        ]
        return {
            "automatic_allowed": [
                "shadow/replay research",
                "bounded allowlisted research autopilot commands",
                "status/report generation",
                "paper/live exits only through configured execution gates when lanes are active",
            ],
            "requires_gary_approval": [
                "manual paper approval via strategy_promotions.paper_approved",
                "live approval and live activation acknowledgement",
                "risk, notional, strategy allowlist, or broker-route expansion",
            ],
            "blocked_by_design": [
                "using $50/day to widen risk",
                "new paper strategy execution without explicit approval",
                "unsupported broker/provider mutation",
                "silent SQLite fallback when execution is enabled or Postgres is configured",
                "live-money mutation outside approved Alpaca Live lane",
            ],
            "paper_execution_config_enabled": "yes" if bool(getattr(self.config, "paper_execution_enabled", False)) else "no",
            "live_execution_config_enabled": "yes" if bool(getattr(self.config, "live_execution_enabled", False)) else "no",
            "paper_runtime_allowed": str(db_summary.get("paper_runtime_allowed") or db_summary.get("paper_trading_allowed") or UNKNOWN),
            "live_runtime_allowed": str(db_summary.get("live_runtime_allowed") or db_summary.get("live_trading_allowed") or UNKNOWN),
            "paper_trading_allowed": str(db_summary.get("paper_trading_allowed") or UNKNOWN),
            "live_trading_allowed": str(db_summary.get("live_trading_allowed") or UNKNOWN),
            "broker_orders_have_been_created": "yes_recent_rows_found" if paper_orders else ("unknown_db_unavailable" if snapshot.get("db_available") != "yes" else "no_recent_rows_found"),
            "live_orders_have_been_created": "yes_recent_rows_found" if live_orders else ("unknown_db_unavailable" if snapshot.get("db_available") != "yes" else "no_recent_rows_found"),
            "order_evidence_query": "UsageLedger.list_recent_execution_lane_trade_orders(limit=1000)",
            "current_paper_live_status": {
                "paper": str(db_summary.get("paper_candidate_status") or UNKNOWN),
                "live": str(db_summary.get("live_trading_allowed_reason") or UNKNOWN),
            },
            "sources": [
                "CONSTRAINTS.md: Hard Nos / Active Paper Envelope / Live Lane",
                "CODEX_CONTEXT.md: Execution Envelope",
                "app/framework/storage/usage.py: list_recent_execution_lane_trade_orders",
            ],
        }

    def _do_not_guess_section(self) -> dict[str, Any]:
        return {
            "instructions": [
                "Read this report before giving Gary advice about Centaur.",
                "Use current code/report state over memory.",
                "Do not assume paper trading is enabled.",
                "Do not assume a strategy is profitable unless the latest replay says so.",
                "Do not invent gates.",
                "Do not suggest loosening gates unless Gary explicitly asks.",
                "Do not confuse generated candidates with paper-approved strategies.",
                "If something is unknown, ask for the latest --centaur-ai-context output or --research-status.",
            ],
        }

    def _suggested_next_action(self, *, db_summary: dict[str, Any]) -> dict[str, Any]:
        if db_summary.get("db_available") != "yes":
            action = ".venv-mac/bin/python main.py --research-status"
            reason = "DB state is unavailable in this context report; confirm current persisted state first."
        elif str(db_summary.get("paper_trading_allowed") or "").lower() == "yes":
            action = ".venv-mac/bin/python main.py --paper-candidate-decision-report"
            reason = "A paper-allowed state is reported; review the latest decision/audit before any operator approval changes."
        else:
            action = str(db_summary.get("next_operator_action") or ".venv-mac/bin/python main.py --research-status")
            reason = str(db_summary.get("waiting_for") or "Continue bounded research/status review; no paper/live approval is implied.")
        return {
            "action": action,
            "reason": reason,
            "source": "bounded UsageLedger reads / current blockers",
        }

    def _heartbeat_step_contracts(self) -> list[dict[str, Any]]:
        try:
            from app.heartbeat.pipeline import build_heartbeat_cron_pipeline

            steps = build_heartbeat_cron_pipeline()
        except Exception as exc:
            return [
                {
                    "order": UNKNOWN,
                    "name": UNKNOWN,
                    "what_happens": f"Unable to inspect heartbeat pipeline: {type(exc).__name__}: {exc}",
                    "when_it_happens": "unknown",
                    "source": "app/heartbeat/pipeline.py",
                    "input_state": [],
                    "output_state": [],
                    "blocker_reason_codes": [UNKNOWN],
                    "database_evidence": [UNKNOWN],
                }
            ]
        rows: list[dict[str, Any]] = []
        for index, step in enumerate(steps, start=1):
            name = str(getattr(step, "name", "") or UNKNOWN)
            rows.append(
                {
                    "order": index,
                    "name": name,
                    "what_happens": self._heartbeat_step_description(name),
                    "when_it_happens": "Every heartbeat tick in the ordered graph; the step may return idle/skipped/blocked when its gates do not apply.",
                    "source": str(getattr(step, "implementation_ref", "") or getattr(step, "runner_ref", "") or UNKNOWN),
                    "input_state": list(getattr(step, "reads_state", tuple()) or tuple()) or ["TickContext/config/ledger and prior state"],
                    "output_state": list(getattr(step, "writes_state", tuple()) or tuple()),
                    "blocker_reason_codes": self._heartbeat_step_blockers(name),
                    "database_evidence": ["tick_runs.state_snapshot_json", f"state key(s): {','.join(getattr(step, 'writes_state', tuple()) or tuple()) or UNKNOWN}"],
                    "safety_notes": str(getattr(step, "safety_notes", "") or ""),
                }
            )
        return rows

    def _heartbeat_step_description(self, name: str) -> str:
        descriptions = {
            "control.heartbeat": "Records heartbeat/autonomous learning control state and may trigger due research-only autonomous learning.",
            "alpaca.account": "Syncs Alpaca paper account summary.",
            "alpaca.clock": "Syncs Alpaca market clock/session data.",
            "alpaca.positions": "Syncs Alpaca paper positions.",
            "alpaca.orders": "Syncs Alpaca paper open/recent orders.",
            "alpaca_live.sync": "Syncs Alpaca Live account, positions, and orders when live reads are allowed.",
            "trading212_paper.sync": "Syncs Trading 212 Paper account/positions/orders where configured.",
            "risk.daily_protection": "Updates paper daily drawdown protection state.",
            "risk.live_daily_protection": "Updates live daily drawdown protection state.",
            "risk.trailing_drawdown_observer": "Records drawdown observations without widening execution authority.",
            "maintenance.stale_orders": "Cancels stale unfilled paper entry orders.",
            "maintenance.live_stale_orders": "Cancels stale unfilled live entry orders when live mutation is allowed.",
            "market.gate": "Builds market/account readiness gate for downstream entry decisions.",
            "fx.gbp_reference": "Loads GBP/USD reference for Trading 212 paper sizing/conversion.",
            "risk.trading212_paper_daily_protection": "Applies Trading 212 paper-specific daily protection.",
            "market.latest_bars": "Loads latest equity market bars.",
            "trading212.latest_bars": "Loads Trading 212 paper latest-price bars.",
            "crypto.latest_bars": "Loads latest crypto bars.",
            "execution.paper_exits": "Manages paper position exits before new entries.",
            "execution.live_exits": "Manages live position exits before new entries.",
            "shadow.outcomes": "Evaluates due watch-only proposal checkpoints into shadow outcomes.",
            "strategy.fitness": "Summarizes strategy fitness from outcome evidence.",
            "market.scan": "Scans current market universe for candidate opportunities.",
            "slow.enrichment_queue": "Launches or observes advisory slow enrichment work without blocking the fast path.",
            "context.enrichment": "Builds enriched candidate context for strategy evaluation.",
            "strategy.signals": "Runs deterministic strategy profiles and fitness allocation.",
            "analysis.gemini": "Adds Gemini-backed analysis where configured; it does not bypass deterministic gates.",
            "shadow.proposals": "Creates and stores watch-only proposals from strategy signals.",
            "risk.cfo": "Applies paper capital gates and may approve paper order requests.",
            "execution.paper": "Routes CFO-approved paper entries and persists broker responses.",
            "risk.live_cfo": "Applies independent LIVE_* capital gates and may approve live order requests.",
            "execution.live": "Routes live-approved entries or records live_dry/idle state.",
            "evaluation.post_trade": "Records post-trade/evaluation diagnostics.",
            "notifications.slack": "Sends notification-only Slack summaries.",
        }
        return descriptions.get(name, "Folder-owned heartbeat step; inspect implementation_ref for exact behaviour.")

    def _heartbeat_step_blockers(self, name: str) -> list[str]:
        blockers = {
            "control.heartbeat": ["research_cycle_disabled", "research_cycle_not_due", "autonomous_learning_skipped"],
            "risk.daily_protection": ["daily_drawdown_limit_reached"],
            "risk.live_daily_protection": ["live_daily_protection_blocked"],
            "maintenance.stale_orders": ["stale_order_cancel_failed"],
            "maintenance.live_stale_orders": ["runtime_mode_not_live_order_mutation", "stale_order_cancel_failed"],
            "market.gate": ["market_closed", "account_not_trade_ready"],
            "execution.paper_exits": ["exit_order_already_open", "broker_order_build_failed", "unmanaged_flatten_failed"],
            "execution.live_exits": ["runtime_mode_not_live_order_mutation", "exit_order_already_open", "broker_order_build_failed"],
            "shadow.outcomes": ["shadow_disabled", "checkpoint_not_due", "insufficient_bars"],
            "strategy.signals": ["strategy.skipped_no_fresh_market_data", "signals_suppressed"],
            "shadow.proposals": ["shadow_disabled", "no_strategy_signals", "cooldown_duplicate", "signal_score_below_threshold"],
            "risk.cfo": ["paper_kill_switch_on", "paper_execution_disabled", "paper_promotion_required", "paper_variant_not_enabled", "max_open_positions_reached"],
            "execution.paper": ["paper_trading_not_allowed", "missing_order_request", "adapter_error"],
            "risk.live_cfo": ["runtime_mode_not_live", "live_execution_disabled", "live_kill_switch_on", "activation_ack_missing", "strategy_not_allowed_live"],
            "execution.live": ["runtime_mode_not_live_order_mutation", "live_guard_blocked", "adapter_error"],
        }
        return blockers.get(name, [])

    def _operating_behaviour(
        self,
        *,
        name: str,
        what_happens: str,
        when_it_happens: str,
        source: str,
        input_state: list[str],
        output_state: list[str],
        blocker_reason_codes: list[str],
        database_evidence: list[str],
        applies_to: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "applies_to": applies_to or ["all"],
            "what_happens": what_happens,
            "when_it_happens": when_it_happens,
            "source": source,
            "input_state": input_state,
            "output_state": output_state,
            "blocker_reason_codes": blocker_reason_codes,
            "database_report_evidence": database_evidence,
        }

    def _latest_tick_summary(
        self,
        *,
        snapshot: dict[str, Any] | None = None,
        row: dict[str, Any] | None = None,
        pipeline: str | None = None,
    ) -> dict[str, Any]:
        latest = dict(row or {})
        if not latest and snapshot is not None:
            rows = list(snapshot.get("recent_tick_runs", []) or [])
            if pipeline:
                latest = dict(
                    next(
                        (
                            candidate
                            for candidate in rows
                            if self._tick_pipeline(candidate) == pipeline
                        ),
                        {},
                    )
                )
            else:
                latest = dict(rows[0] if rows else {})
        if not latest:
            return {
                "tick_id": UNKNOWN,
                "status": UNKNOWN,
                "started_at": UNKNOWN,
                "pipeline": pipeline or UNKNOWN,
                "process_mode": UNKNOWN,
                "command_source": UNKNOWN,
                "source": (
                    f"no {pipeline} rows in bounded tick_runs snapshot"
                    if pipeline
                    else "tick_runs unavailable"
                ),
            }
        state = latest.get("state_snapshot_json", {}) if isinstance(latest, dict) else {}
        if not isinstance(state, dict):
            state = {}
        run = state.get("run", {}) if isinstance(state.get("run", {}), dict) else {}
        metadata = state.get("metadata", {}) if isinstance(state.get("metadata", {}), dict) else {}
        heartbeat = state.get("heartbeat", {}) if isinstance(state.get("heartbeat", {}), dict) else {}
        return {
            "tick_id": str(latest.get("tick_id") or run.get("tick_id") or heartbeat.get("tick_id") or UNKNOWN),
            "status": str(latest.get("status") or run.get("status") or UNKNOWN),
            "started_at": str(latest.get("started_at") or run.get("started_at") or UNKNOWN),
            "pipeline": self._tick_pipeline(latest),
            "process_mode": str(metadata.get("process_mode") or run.get("parent_process_mode") or UNKNOWN),
            "command_source": str(metadata.get("command_source") or run.get("command_source") or UNKNOWN),
            "persisted_source": "tick_runs.state_snapshot_json",
        }

    def _tick_pipeline(self, row: dict[str, Any]) -> str:
        state = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
        if not isinstance(state, dict):
            state = {}
        run = state.get("run", {}) if isinstance(state.get("run", {}), dict) else {}
        heartbeat = state.get("heartbeat", {}) if isinstance(state.get("heartbeat", {}), dict) else {}
        return str(run.get("pipeline") or ("heartbeat" if heartbeat else UNKNOWN))

    def _shadow_replay_env_snapshot(self) -> dict[str, Any]:
        return {
            "layer": "shadow/replay research-watch-only",
            "SHADOW_ENABLED": bool(getattr(self.config, "shadow_enabled", False)),
            "SHADOW_STOP_LOSS_PCT": float(getattr(self.config, "shadow_stop_loss_pct", 0.0) or 0.0),
            "SHADOW_TARGET_MULTIPLE": float(getattr(self.config, "shadow_target_multiple", 0.0) or 0.0),
            "SHADOW_PROPOSAL_LIMIT": int(getattr(self.config, "shadow_proposal_limit", 0) or 0),
            "SHADOW_PROPOSAL_COOLDOWN_MINUTES": int(getattr(self.config, "shadow_proposal_cooldown_minutes", 0) or 0),
            "SHADOW_MIN_OPPORTUNITY_SCORE": float(getattr(self.config, "shadow_min_opportunity_score", 0.0) or 0.0),
            "SHADOW_CHECKPOINT_WINDOWS": self._config_tuple("shadow_checkpoint_windows"),
            "SHADOW_PROFIT_TARGET_LADDER_PCT": self._config_tuple("shadow_profit_target_ladder_pct"),
            "SHADOW_EXECUTION_SPREAD_BPS": float(getattr(self.config, "shadow_execution_spread_bps", 0.0) or 0.0),
            "SHADOW_ENTRY_SLIPPAGE_BPS": float(getattr(self.config, "shadow_entry_slippage_bps", 0.0) or 0.0),
            "SHADOW_EXIT_SLIPPAGE_BPS": float(getattr(self.config, "shadow_exit_slippage_bps", 0.0) or 0.0),
            "SHADOW_FIXED_ROUND_TRIP_COST_USD": float(getattr(self.config, "shadow_fixed_round_trip_cost_usd", 0.0) or 0.0),
        }

    def _paper_execution_env_snapshot(self) -> dict[str, Any]:
        return {
            "PAPER_EXECUTION_ENABLED": bool(getattr(self.config, "paper_execution_enabled", False)),
            "PAPER_EXECUTION_KILL_SWITCH": bool(getattr(self.config, "paper_execution_kill_switch", True)),
            "PAPER_EXECUTION_REQUIRE_MARKET_OPEN": bool(getattr(self.config, "paper_execution_require_market_open", True)),
            "PAPER_EXECUTION_EQUITY_ONLY": bool(getattr(self.config, "paper_execution_equity_only", False)),
            "PAPER_EXECUTION_MAX_ORDERS_PER_TICK": int(getattr(self.config, "paper_execution_max_orders_per_tick", 0) or 0),
            "PAPER_EXECUTION_MAX_OPEN_POSITIONS": int(getattr(self.config, "paper_execution_max_open_positions", 0) or 0),
            "PAPER_EXECUTION_DEFAULT_NOTIONAL_USD": float(getattr(self.config, "paper_execution_default_notional_usd", 0.0) or 0.0),
            "PAPER_EXECUTION_MAX_DAILY_DRAWDOWN_USD": float(getattr(self.config, "paper_execution_max_daily_drawdown_usd", 0.0) or 0.0),
            "PAPER_EXECUTION_STALE_ORDER_MINUTES": int(getattr(self.config, "paper_execution_stale_order_minutes", 0) or 0),
            "PAPER_EXECUTION_MIN_PROJECTED_GAIN_PCT": float(getattr(self.config, "paper_execution_min_projected_gain_pct", 0.0) or 0.0),
            "PAPER_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT": float(getattr(self.config, "paper_execution_crypto_min_projected_gain_pct", 0.0) or 0.0),
            "PAPER_EXECUTION_PROFIT_CAPTURE_PCT": float(getattr(self.config, "paper_execution_profit_capture_pct", 0.0) or 0.0),
            "PAPER_EXECUTION_LIMIT_BUFFER_BPS": float(getattr(self.config, "paper_execution_limit_buffer_bps", 0.0) or 0.0),
            "PAPER_EXECUTION_CRYPTO_LIMIT_BUFFER_BPS": float(getattr(self.config, "paper_execution_crypto_limit_buffer_bps", 0.0) or 0.0),
            "PAPER_EXECUTION_EQUITY_NO_WEEKEND_CARRY_ENABLED": bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)),
            "PAPER_EXECUTION_EQUITY_FRIDAY_ENTRY_CUTOFF_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
            "PAPER_EXECUTION_EQUITY_FRIDAY_FLATTEN_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
            "PAPER_EXECUTION_ALLOWED_STRATEGIES": self._config_tuple("paper_execution_allowed_strategies"),
        }

    def _paper_strategy_env_snapshot(self) -> dict[str, Any]:
        return {
            "PAPER_CRYPTO_MOMENTUM_STOP_LOSS_PCT": float(getattr(self.config, "paper_crypto_momentum_stop_loss_pct", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_TARGET_MULTIPLE": float(getattr(self.config, "paper_crypto_momentum_target_multiple", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MIN_SIGNAL_SCORE": float(getattr(self.config, "paper_crypto_momentum_min_signal_score", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MIN_MOVEMENT_PCT": float(getattr(self.config, "paper_crypto_momentum_min_movement_pct", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MAX_MOVEMENT_PCT": float(getattr(self.config, "paper_crypto_momentum_max_movement_pct", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MIN_DISCOVERY_SCORE": float(getattr(self.config, "paper_crypto_momentum_min_discovery_score", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MIN_TRADE_COUNT": int(getattr(self.config, "paper_crypto_momentum_min_trade_count", 0) or 0),
            "PAPER_CRYPTO_MOMENTUM_MIN_VOLUME_GBP": float(getattr(self.config, "paper_crypto_momentum_min_volume_gbp", 0.0) or 0.0),
            "PAPER_CRYPTO_MOMENTUM_MAX_SPREAD_PCT": float(getattr(self.config, "paper_crypto_momentum_max_spread_pct", 0.0) or 0.0),
        }

    def _live_execution_env_snapshot(self) -> dict[str, Any]:
        return {
            "LIVE_EXECUTION_ENABLED": bool(getattr(self.config, "live_execution_enabled", False)),
            "LIVE_EXECUTION_KILL_SWITCH": bool(getattr(self.config, "live_execution_kill_switch", True)),
            "LIVE_EXECUTION_REQUIRE_MARKET_OPEN": bool(getattr(self.config, "live_execution_require_market_open", True)),
            "LIVE_EXECUTION_EQUITY_ONLY": bool(getattr(self.config, "live_execution_equity_only", False)),
            "LIVE_EXECUTION_MAX_ORDERS_PER_TICK": int(getattr(self.config, "live_execution_max_orders_per_tick", 0) or 0),
            "LIVE_EXECUTION_MAX_OPEN_POSITIONS": int(getattr(self.config, "live_execution_max_open_positions", 0) or 0),
            "LIVE_EXECUTION_DEFAULT_NOTIONAL_USD": float(getattr(self.config, "live_execution_default_notional_usd", 0.0) or 0.0),
            "LIVE_EXECUTION_MAX_DAILY_DRAWDOWN_USD": float(getattr(self.config, "live_execution_max_daily_drawdown_usd", 0.0) or 0.0),
            "LIVE_EXECUTION_STALE_ORDER_MINUTES": int(getattr(self.config, "live_execution_stale_order_minutes", 0) or 0),
            "LIVE_EXECUTION_MIN_PROJECTED_GAIN_PCT": float(getattr(self.config, "live_execution_min_projected_gain_pct", 0.0) or 0.0),
            "LIVE_EXECUTION_CRYPTO_MIN_PROJECTED_GAIN_PCT": float(getattr(self.config, "live_execution_crypto_min_projected_gain_pct", 0.0) or 0.0),
            "LIVE_EXECUTION_PROFIT_CAPTURE_PCT": float(getattr(self.config, "live_execution_profit_capture_pct", 0.0) or 0.0),
            "LIVE_EXECUTION_LIMIT_BUFFER_BPS": float(getattr(self.config, "live_execution_limit_buffer_bps", 0.0) or 0.0),
            "LIVE_EXECUTION_CRYPTO_LIMIT_BUFFER_BPS": float(getattr(self.config, "live_execution_crypto_limit_buffer_bps", 0.0) or 0.0),
            "LIVE_EXECUTION_EQUITY_NO_WEEKEND_CARRY_ENABLED": bool(getattr(self.config, "live_execution_equity_no_weekend_carry_enabled", False)),
            "LIVE_EXECUTION_EQUITY_FRIDAY_ENTRY_CUTOFF_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "live_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
            "LIVE_EXECUTION_EQUITY_FRIDAY_FLATTEN_MINUTES_BEFORE_CLOSE": int(getattr(self.config, "live_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
            "LIVE_EXECUTION_ALLOWED_STRATEGIES": self._config_tuple("live_execution_allowed_strategies"),
            "LIVE_EXECUTION_ACTIVATION_ACK": str(getattr(self.config, "live_execution_activation_ack", "") or ""),
            "LIVE_EXECUTION_ALLOWED_PAPER_DIFFERENCES": self._config_tuple("live_execution_allowed_paper_differences"),
        }

    def _live_strategy_env_snapshot(self) -> dict[str, Any]:
        return {
            "LIVE_CRYPTO_MOMENTUM_STOP_LOSS_PCT": float(getattr(self.config, "live_crypto_momentum_stop_loss_pct", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_TARGET_MULTIPLE": float(getattr(self.config, "live_crypto_momentum_target_multiple", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MIN_SIGNAL_SCORE": float(getattr(self.config, "live_crypto_momentum_min_signal_score", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MIN_MOVEMENT_PCT": float(getattr(self.config, "live_crypto_momentum_min_movement_pct", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MAX_MOVEMENT_PCT": float(getattr(self.config, "live_crypto_momentum_max_movement_pct", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MIN_DISCOVERY_SCORE": float(getattr(self.config, "live_crypto_momentum_min_discovery_score", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MIN_TRADE_COUNT": int(getattr(self.config, "live_crypto_momentum_min_trade_count", 0) or 0),
            "LIVE_CRYPTO_MOMENTUM_MIN_VOLUME_GBP": float(getattr(self.config, "live_crypto_momentum_min_volume_gbp", 0.0) or 0.0),
            "LIVE_CRYPTO_MOMENTUM_MAX_SPREAD_PCT": float(getattr(self.config, "live_crypto_momentum_max_spread_pct", 0.0) or 0.0),
        }

    def _paper_broker_route_snapshot(self) -> dict[str, Any]:
        return {
            "equity_broker_env": "PAPER_EXECUTION_EQUITY_BROKER_ID",
            "equity_broker_id": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
            "crypto_broker_env": "PAPER_EXECUTION_CRYPTO_BROKER_ID",
            "crypto_broker_id": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
            "active_routes": ["alpaca_paper", "trading212_paper equities when enabled/eligible"],
        }

    def _live_broker_route_snapshot(self) -> dict[str, Any]:
        return {
            "equity_broker_env": "LIVE_EXECUTION_EQUITY_BROKER_ID",
            "equity_broker_id": str(getattr(self.config, "live_execution_equity_broker_id", "") or UNKNOWN),
            "crypto_broker_env": "LIVE_EXECUTION_CRYPTO_BROKER_ID",
            "crypto_broker_id": str(getattr(self.config, "live_execution_crypto_broker_id", "") or UNKNOWN),
            "active_routes": ["alpaca_live when LIVE_* gates and LiveRiskGuard pass"],
            "does_not_inherit_paper_approval": "yes",
        }

    def _trading212_paper_snapshot(self) -> dict[str, Any]:
        return {
            "TRADING212_PAPER_EXECUTION_ENABLED": bool(getattr(self.config, "trading212_paper_execution_enabled", False)),
            "TRADING212_PAPER_API_CONFIGURED": bool(getattr(self.config, "trading212_paper_api_configured", False)),
            "TRADING212_PAPER_MARKET_DATA_PROVIDER": str(getattr(self.config, "trading212_paper_market_data_provider", "") or UNKNOWN),
            "TRADING212_PAPER_PRIMARY_CURRENCY": str(getattr(self.config, "trading212_paper_primary_currency", "") or UNKNOWN),
            "TRADING212_PAPER_DEFAULT_NOTIONAL_NATIVE": float(getattr(self.config, "trading212_paper_default_notional_native", 0.0) or 0.0),
            "TRADING212_PAPER_EQUITY_SYMBOLS": self._config_tuple("trading212_paper_equity_symbols"),
        }

    def _trading212_live_snapshot(self) -> dict[str, Any]:
        return {
            "TRADING212_LIVE_EXECUTION_ENABLED": bool(getattr(self.config, "trading212_live_execution_enabled", False)),
            "TRADING212_LIVE_API_CONFIGURED": bool(getattr(self.config, "trading212_live_api_configured", False)),
            "TRADING212_LIVE_DEFAULT_NOTIONAL_NATIVE": float(getattr(self.config, "trading212_live_default_notional_native", 0.0) or 0.0),
            "approval_state": "not approved for real-money mutation unless separately approved",
        }

    def _strategy_allocation_config_snapshot(self) -> dict[str, Any]:
        return {
            "STRATEGY_ALLOCATION_MIN_CHECKPOINTS": int(getattr(self.config, "strategy_allocation_min_checkpoints", 0) or 0),
            "STRATEGY_ALLOCATION_FAVOR_THRESHOLD": float(getattr(self.config, "strategy_allocation_favor_threshold", 0.0) or 0.0),
            "STRATEGY_ALLOCATION_SUPPRESS_THRESHOLD": float(getattr(self.config, "strategy_allocation_suppress_threshold", 0.0) or 0.0),
            "STRATEGY_THRESHOLD_ADAPTIVE_ENABLED": bool(getattr(self.config, "strategy_threshold_adaptive_enabled", False)),
            "PAPER_MIN_SIGNAL_SCORE_TO_TRADE": float(getattr(self.config, "paper_min_signal_score_to_trade", 0.0) or 0.0),
            "LIVE_MIN_SIGNAL_SCORE_TO_TRADE": float(getattr(self.config, "live_min_signal_score_to_trade", 0.0) or 0.0),
        }

    def _redacted_secret_status(self) -> dict[str, Any]:
        return {
            "policy": "secret-like config values are never printed; only configured/missing status is shown",
            "ALPACA_API_KEY": self._secret_status("alpaca_api_key"),
            "ALPACA_LIVE_API_KEY": self._secret_status("alpaca_live_api_key"),
            "GEMINI_API_KEY": self._secret_status("gemini_api_key"),
            "IG_API_KEY": self._secret_status("ig_api_key"),
            "TRADING212_PAPER_API_KEY": self._secret_status("trading212_paper_api_key"),
            "TRADING212_PAPER_API_SECRET": self._secret_status("trading212_paper_api_secret"),
            "TRADING212_LIVE_API_KEY": self._secret_status("trading212_live_api_key"),
            "TRADING212_LIVE_API_SECRET": self._secret_status("trading212_live_api_secret"),
        }

    def _secret_status(self, config_attr: str) -> str:
        value = str(getattr(self.config, config_attr, "") or "")
        return "redacted_configured" if value else "redacted_missing"

    def _paper_runtime_config_snapshot(self) -> dict[str, Any]:
        return {
            "paper_execution_enabled": bool(getattr(self.config, "paper_execution_enabled", False)),
            "paper_execution_kill_switch": bool(getattr(self.config, "paper_execution_kill_switch", True)),
            "paper_execution_require_market_open": bool(getattr(self.config, "paper_execution_require_market_open", True)),
            "paper_execution_max_orders_per_tick": int(getattr(self.config, "paper_execution_max_orders_per_tick", 0) or 0),
            "paper_execution_max_open_positions": int(getattr(self.config, "paper_execution_max_open_positions", 0) or 0),
            "paper_execution_default_notional_usd": float(getattr(self.config, "paper_execution_default_notional_usd", 0.0) or 0.0),
            "paper_execution_max_daily_drawdown_usd": float(getattr(self.config, "paper_execution_max_daily_drawdown_usd", 0.0) or 0.0),
            "paper_execution_stale_order_minutes": int(getattr(self.config, "paper_execution_stale_order_minutes", 0) or 0),
            "paper_execution_min_projected_gain_pct": float(getattr(self.config, "paper_execution_min_projected_gain_pct", 0.0) or 0.0),
            "paper_execution_crypto_min_projected_gain_pct": float(getattr(self.config, "paper_execution_crypto_min_projected_gain_pct", 0.0) or 0.0),
            "paper_execution_profit_capture_pct": float(getattr(self.config, "paper_execution_profit_capture_pct", 0.0) or 0.0),
            "paper_execution_limit_buffer_bps": float(getattr(self.config, "paper_execution_limit_buffer_bps", 0.0) or 0.0),
            "paper_execution_crypto_limit_buffer_bps": float(getattr(self.config, "paper_execution_crypto_limit_buffer_bps", 0.0) or 0.0),
            "paper_execution_equity_no_weekend_carry_enabled": bool(getattr(self.config, "paper_execution_equity_no_weekend_carry_enabled", False)),
            "paper_execution_equity_friday_entry_cutoff_minutes_before_close": int(getattr(self.config, "paper_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
            "paper_execution_equity_friday_flatten_minutes_before_close": int(getattr(self.config, "paper_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
            "paper_execution_equity_broker_id": str(getattr(self.config, "paper_execution_equity_broker_id", "") or UNKNOWN),
            "paper_execution_crypto_broker_id": str(getattr(self.config, "paper_execution_crypto_broker_id", "") or UNKNOWN),
            "paper_execution_allowed_strategies": self._config_tuple("paper_execution_allowed_strategies"),
        }

    def _live_runtime_config_snapshot(self) -> dict[str, Any]:
        return {
            "live_execution_enabled": bool(getattr(self.config, "live_execution_enabled", False)),
            "live_execution_kill_switch": bool(getattr(self.config, "live_execution_kill_switch", True)),
            "live_execution_require_market_open": bool(getattr(self.config, "live_execution_require_market_open", True)),
            "live_execution_max_orders_per_tick": int(getattr(self.config, "live_execution_max_orders_per_tick", 0) or 0),
            "live_execution_max_open_positions": int(getattr(self.config, "live_execution_max_open_positions", 0) or 0),
            "live_execution_default_notional_usd": float(getattr(self.config, "live_execution_default_notional_usd", 0.0) or 0.0),
            "live_execution_max_daily_drawdown_usd": float(getattr(self.config, "live_execution_max_daily_drawdown_usd", 0.0) or 0.0),
            "live_execution_stale_order_minutes": int(getattr(self.config, "live_execution_stale_order_minutes", 0) or 0),
            "live_execution_min_projected_gain_pct": float(getattr(self.config, "live_execution_min_projected_gain_pct", 0.0) or 0.0),
            "live_execution_crypto_min_projected_gain_pct": float(getattr(self.config, "live_execution_crypto_min_projected_gain_pct", 0.0) or 0.0),
            "live_execution_profit_capture_pct": float(getattr(self.config, "live_execution_profit_capture_pct", 0.0) or 0.0),
            "live_execution_limit_buffer_bps": float(getattr(self.config, "live_execution_limit_buffer_bps", 0.0) or 0.0),
            "live_execution_crypto_limit_buffer_bps": float(getattr(self.config, "live_execution_crypto_limit_buffer_bps", 0.0) or 0.0),
            "live_execution_equity_no_weekend_carry_enabled": bool(getattr(self.config, "live_execution_equity_no_weekend_carry_enabled", False)),
            "live_execution_equity_friday_entry_cutoff_minutes_before_close": int(getattr(self.config, "live_execution_equity_friday_entry_cutoff_minutes_before_close", 0) or 0),
            "live_execution_equity_friday_flatten_minutes_before_close": int(getattr(self.config, "live_execution_equity_friday_flatten_minutes_before_close", 0) or 0),
            "live_execution_equity_broker_id": str(getattr(self.config, "live_execution_equity_broker_id", "") or UNKNOWN),
            "live_execution_crypto_broker_id": str(getattr(self.config, "live_execution_crypto_broker_id", "") or UNKNOWN),
            "live_execution_allowed_strategies": self._config_tuple("live_execution_allowed_strategies"),
            "live_execution_activation_ack": str(getattr(self.config, "live_execution_activation_ack", "") or ""),
            "live_execution_allowed_paper_differences": self._config_tuple("live_execution_allowed_paper_differences"),
        }

    def _state_store(
        self,
        table_or_store: str,
        authoritative_for: str,
        write_path: str,
        read_path: str,
        recent_rows_in_snapshot: Any,
    ) -> dict[str, Any]:
        return {
            "table_or_store": table_or_store,
            "authoritative_for": authoritative_for,
            "write_path": write_path,
            "read_path": read_path,
            "recent_rows_in_snapshot": recent_rows_in_snapshot,
        }

    def _unknown_item(self, name: str, what_is_unknown: str, source: Any) -> dict[str, Any]:
        return {
            "name": name,
            "what_is_unknown": what_is_unknown,
            "source": source,
        }

    def _parse_cli_commands_from_main(self) -> list[dict[str, Any]]:
        main_path = self.project_root / "main.py"
        try:
            tree = ast.parse(main_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return [
                {
                    "command": UNKNOWN,
                    "purpose": f"Unable to inspect main.py: {type(exc).__name__}: {exc}",
                    "category": UNKNOWN,
                    "source": "main.py",
                }
            ]
        commands: list[dict[str, Any]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not isinstance(node.func, ast.Attribute) or node.func.attr != "add_argument":
                continue
            option = self._first_option_arg(node)
            if not option:
                continue
            help_text = self._keyword_constant(node, "help")
            action = self._keyword_constant(node, "action")
            if action != "store_true":
                continue
            commands.append(
                {
                    "command": option,
                    "purpose": help_text or UNKNOWN,
                    "category": self._command_category(option, help_text),
                    "source": self._command_source(option),
                }
            )
        return commands

    def _first_option_arg(self, node: ast.Call) -> str:
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--"):
                return arg.value
        return ""

    def _keyword_constant(self, node: ast.Call, keyword: str) -> str:
        for item in node.keywords:
            if item.arg == keyword and isinstance(item.value, ast.Constant):
                return str(item.value.value)
        return ""

    def _command_category(self, command: str, help_text: str) -> str:
        text = f"{command} {help_text}".lower()
        if command in {"--promotion-approve-paper", "--trading212-seed-prices", "--confirm-trading212-paper-seed"}:
            return "dangerous/paper-related"
        explicit_research_only = {
            "--research-autopilot",
            "--research-cycle",
            "--research-god-cycle",
            "--research-profile-branch",
        }
        if command in explicit_research_only or "research-only" in text:
            return "research-only"
        if "paper" in text or "promotion" in text:
            return "paper-related"
        if "research" in text or "replay" in text or "precompute" in text:
            return "research-only"
        if "live" in text:
            return "live-related"
        if "read-only" in text or "status" in text or "report" in text or "summary" in text:
            return "reporting-only"
        if "backfill" in text or "import" in text or "repair" in text or "process" in text:
            return "maintenance"
        return "operational"

    def _command_source(self, command: str) -> str:
        sources = {
            "--research-status": "main.py -> ResearchStatusReport (app/framework/reporting/research_status.py)",
            "--research-god-cycle": "main.py -> ResearchGodCycleRunner (app/framework/reporting/research_god_cycle.py)",
            "--strategy-portfolio-research-planner": "main.py -> StrategyPortfolioResearchPlannerReport",
            "--paper-candidate-decision-report": "main.py -> PaperCandidateDecisionReport",
            "--promotion-blocker-report": "main.py -> PromotionBlockerReport",
            "--centaur-ai-context": "main.py -> CentaurAIContextReport",
            "--promotion-approve-paper": "main.py -> PromotionGateReport.approve_paper",
            "--promotion-evaluate": "main.py -> PromotionGateReport.evaluate",
            "--promotion-status": "main.py -> PromotionGateReport.render_status",
            "--replay": "main.py -> HistoricalReplayRunner",
            "--precompute-specific-replay-cache": "main.py -> SpecificReplayCachePrecomputeReport",
        }
        return sources.get(command, "main.py: parse_args/main dispatch")

    def _latest_report_paths(self) -> dict[str, str]:
        reports_root = self.project_root / "storage" / "reports"
        return {
            "research_god_cycle": self._latest_matching_file(reports_root / "research_god_cycle", "*.md"),
            "research_status": "database: tick_runs/research_cycle via ResearchStatusReport",
        }

    def _latest_matching_file(self, directory: Path, pattern: str) -> str:
        try:
            matches = [path for path in directory.glob(pattern) if path.is_file()]
        except Exception:
            return UNKNOWN
        if not matches:
            return UNKNOWN
        return str(max(matches, key=lambda path: path.stat().st_mtime))

    def _safe_list(
        self,
        ledger: Any | None,
        build: Callable[[], list[dict[str, Any]]],
        *,
        default: list[dict[str, Any]],
        enabled: bool = True,
    ) -> list[dict[str, Any]]:
        if not enabled or ledger is None:
            return list(default)
        try:
            rows = build()
            return list(rows or [])
        except Exception:
            return list(default)

    def _term(self, term: str, definition: str, source: str) -> dict[str, str]:
        return {"term": term, "definition": definition, "source": source}

    def _gate(self, name: str, threshold: Any, meaning: str, source: str) -> dict[str, Any]:
        return {
            "gate_name": name,
            "threshold": threshold,
            "pass_fail_meaning": meaning,
            "source": source,
        }

    def _equity_crypto(self, asset_classes: tuple[str, ...]) -> str:
        values = set(asset_classes)
        if values == {"equity"}:
            return "equity"
        if values == {"crypto"}:
            return "crypto"
        if {"equity", "crypto"}.issubset(values):
            return "both"
        return ",".join(sorted(values)) or UNKNOWN

    def _holding_window_to_timeframe(self, code: str) -> str:
        mapping = {"1h": "1Hour", "15m": "15Min", "1d": "1Day"}
        return mapping.get(str(code or "").lower(), str(code or "") or UNKNOWN)

    def _variant_status(self, row: dict[str, Any]) -> str:
        if bool(row.get("enabled")):
            return "enabled_exact_variant"
        return str(row.get("evaluation_status", "") or row.get("recommended_status", "") or "defined_not_enabled")

    def _summarize_variant_definitions(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        for row in rows:
            key = (
                str(row.get("base_strategy_id", "") or ""),
                str(row.get("profile_id", "") or ""),
                str(row.get("timeframe", "") or ""),
                str(row.get("created_by", "") or row.get("generation_reason", "") or "variant_definition"),
                str(row.get("asset_class", "") or ""),
            )
            item = grouped.setdefault(
                key,
                {
                    "base_strategy_id": key[0],
                    "profile_id": key[1],
                    "timeframe": key[2],
                    "created_by": key[3],
                    "asset_class": key[4],
                    "definition_count": 0,
                    "enabled_count": 0,
                    "statuses": {},
                },
            )
            item["definition_count"] = int(item["definition_count"]) + 1
            if bool(row.get("enabled")):
                item["enabled_count"] = int(item["enabled_count"]) + 1
            status = self._variant_status(row)
            statuses = dict(item.get("statuses", {}) or {})
            statuses[status] = int(statuses.get(status, 0) or 0) + 1
            item["statuses"] = statuses
        summaries: list[dict[str, Any]] = []
        for item in grouped.values():
            statuses = dict(item.get("statuses", {}) or {})
            if int(item.get("enabled_count", 0) or 0) > 0:
                status = f"enabled_exact_variant_count={int(item.get('enabled_count', 0) or 0)}"
            else:
                status = ",".join(f"{key}:{value}" for key, value in sorted(statuses.items())) or "defined_not_enabled"
            summaries.append(
                {
                    **item,
                    "label": f"definitions={int(item.get('definition_count', 0) or 0)}",
                    "evaluation_status": status,
                }
            )
        summaries.sort(
            key=lambda item: (
                str(item.get("base_strategy_id", "")),
                str(item.get("profile_id", "")),
                str(item.get("timeframe", "")),
                str(item.get("created_by", "")),
            )
        )
        return summaries

    def _promotion_is_approved(
        self,
        *,
        promotions: list[dict[str, Any]],
        strategy_id: str,
        profile_id: str,
        field: str,
    ) -> bool:
        for row in promotions:
            if (
                str(row.get("strategy_id", "") or "") == strategy_id
                and str(row.get("profile_id", "") or "") == profile_id
            ):
                return bool(row.get(field))
        return False

    def _has_enabled_exact_variant(
        self,
        *,
        definitions: list[dict[str, Any]],
        evaluation: dict[str, Any],
    ) -> bool:
        if not evaluation:
            return False
        for row in definitions:
            if not bool(row.get("enabled")):
                continue
            if (
                str(row.get("base_strategy_id", "") or "") == str(evaluation.get("base_strategy_id", "") or "")
                and str(row.get("profile_id", "") or "") == str(evaluation.get("profile_id", "") or "")
                and str(row.get("timeframe", "") or "") == str(evaluation.get("timeframe", "") or "")
                and str(row.get("variant_id", "") or "") == str(evaluation.get("variant_id", "") or "")
            ):
                return True
        return False

    def _waiting_for_from_blockers(self, blockers: list[str]) -> str:
        if "manual_paper_approval_missing" in blockers:
            return "manual_paper_review"
        if "enabled_exact_variant_missing" in blockers:
            return "enable_exact_variant_after_manual_review"
        if any(reason in blockers for reason in ("sample_size_too_small", "insufficient_data_coverage")):
            return "more_replay_evidence"
        if blockers and blockers != ["research_gates_passed"]:
            return "inspect_latest_blockers"
        return "research_status_review"

    def _next_command_from_blockers(self, blockers: list[str]) -> str:
        if "manual_paper_approval_missing" in blockers:
            return ".venv-mac/bin/python main.py --promotion-status"
        if any(reason in blockers for reason in ("sample_size_too_small", "insufficient_data_coverage")):
            return ".venv-mac/bin/python main.py --research-god-cycle --max-steps 50 --max-runtime-minutes 60"
        if blockers and blockers != ["research_gates_passed"]:
            return ".venv-mac/bin/python main.py --promotion-blocker-report"
        return ".venv-mac/bin/python main.py --research-status"

    def _is_generated_definition(self, row: dict[str, Any]) -> bool:
        text = " ".join(
            str(row.get(key, "") or "")
            for key in ("created_by", "generation_reason", "profile_id", "variant_id")
        ).lower()
        return "generated" in text or "research_expansion" in text

    def _is_generated_evaluation(self, row: dict[str, Any]) -> bool:
        raw = dict(row.get("raw_json", {}) or row.get("raw", {}) or {})
        text = " ".join(
            [
                str(row.get("profile_id", "") or ""),
                str(row.get("variant_id", "") or ""),
                json.dumps(raw.get("diagnostics", {}), sort_keys=True, default=str),
            ]
        ).lower()
        return "generated" in text or "candidate_id" in text

    def _first_known(self, *values: Any) -> Any:
        for value in values:
            if value is None:
                continue
            if value == "":
                continue
            if value == UNKNOWN:
                continue
            return value
        return UNKNOWN

    def _render_value(self, value: Any) -> str:
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, sort_keys=True, default=str)
        return str(value)

    def _render_fresh_chat_summary(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Fresh Chat Summary",
            f"- runtime_environment: {section.get('runtime_environment', UNKNOWN)}",
            f"- runtime_mode: {section.get('runtime_mode', UNKNOWN)}",
            f"- explained_lane: {section.get('explained_lane', UNKNOWN)}",
            f"- paper_runtime_allowed: {section.get('paper_runtime_allowed', UNKNOWN)}",
            f"- live_runtime_allowed: {section.get('live_runtime_allowed', UNKNOWN)}",
            f"- broker_paper_orders_created_recently: {section.get('broker_paper_orders_created_recently', UNKNOWN)}",
            f"- recent_broker_paper_orders: {section.get('recent_broker_paper_orders', UNKNOWN)}",
            f"- current_candidate: {section.get('current_candidate', UNKNOWN)}",
            f"- current_candidate_trade_rule_readiness: {section.get('current_candidate_trade_rule_readiness', UNKNOWN)}",
            f"- ai_advice_readiness: {section.get('ai_advice_readiness', UNKNOWN)}",
            f"- ai_advice_readiness_reasons: {self._render_value(section.get('ai_advice_readiness_reasons', []))}",
            f"- warning: {section.get('live_mode_warning', UNKNOWN)}",
            f"- reporting_note: {section.get('reporting_note', UNKNOWN)}",
            "- next_safest_commands_if_trade_rules_unknown:",
        ]
        for command in section.get("next_safest_commands_if_trade_rules_unknown", []):
            lines.append(f"  - {command}")
        lines.append("")
        return lines

    def _render_current_candidate_trade_rules(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Current Candidate Trade Rules",
            f"readiness: {section.get('readiness', UNKNOWN)}",
            f"readiness_reasons: {self._render_value(section.get('readiness_reasons', []))}",
            f"execution_contract_policy: {section.get('execution_contract_policy', UNKNOWN)}",
            f"paper_contract_loaded: {section.get('paper_contract_loaded', UNKNOWN)}",
            f"replay_vs_paper_contract_match: {section.get('replay_vs_paper_contract_match', UNKNOWN)}",
            f"paper_would_execute_exact_same_rules: {section.get('paper_would_execute_exact_same_rules', UNKNOWN)}",
            "",
        ]
        fields = dict(section.get("fields", {}) or {})
        for key in (
            "strategy_id",
            "profile_id",
            "timeframe",
            "variant_id",
            "asset_class",
            "broker_lane_route",
            "entry_rule_summary",
            "stop_loss_pct",
            "stop_loss_price_rule",
            "target_multiple",
            "target_pct_or_effective_target_rule",
            "paper_profit_capture_pct",
            "holding_window_minutes",
            "max_hold_minutes",
            "time_exit_policy",
            "equity_no_overnight_enabled",
            "entry_cutoff_minutes_before_close",
            "force_flatten_minutes_before_close",
            "same_bar_stop_target_behaviour",
            "runtime_stop_vs_target_priority",
        ):
            field = dict(fields.get(key, {}) or {})
            if not field:
                lines.append(f"- {key}: {UNKNOWN} | source_type=unknown | unknown_reason=field_missing_from_report")
                continue
            line = (
                f"- {key}: {self._render_value(field.get('value', UNKNOWN))}"
                f" | source_type={field.get('source_type', UNKNOWN)}"
                f" | source={field.get('source', UNKNOWN)}"
            )
            if field.get("unknown_reason"):
                line += (
                    f" | checked={self._render_value(field.get('checked', []))}"
                    f" | unknown_reason={field.get('unknown_reason')}"
                )
            lines.append(line)
        lines.append(f"- sources_checked: {self._render_value(section.get('sources_checked', []))}")
        lines.append(f"- safety_statement: {section.get('safety_statement', UNKNOWN)}")
        lines.append("")
        return lines

    def _render_prime(self, section: dict[str, Any]) -> list[str]:
        return [
            "## Prime Directive / Product Goal",
            section["summary"],
            "",
            f"- capital_preservation: {section['capital_preservation']}",
            f"- sources: {', '.join(section['sources'])}",
            "",
        ]

    def _render_operating_model_summary(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Current Operating Model Summary"]
        for key in (
            "what_is_centaur",
            "primary_runtime",
            "operating_modes",
            "current_mode",
            "current_environment",
            "selected_lane",
            "primary_explained_lane",
            "lane_selection_reason",
            "research_only_boundary",
            "money_facing_boundary",
            "live_mode_warning",
            "current_paper_state",
            "current_live_state",
            "recent_activity",
            "source",
            "database_evidence",
        ):
            lines.append(f"- {key}: {self._render_value(section.get(key, UNKNOWN))}")
        lines.append("")
        return lines

    def _render_operating_flow(
        self,
        title: str,
        section: dict[str, Any],
        *,
        lane: str | None = None,
    ) -> list[str]:
        lines = [f"## {title}"]
        detail_lane = lane if lane in {"paper", "live"} else None
        summary_only = bool(detail_lane and not self._lane_has_detail(detail_lane))
        if summary_only:
            lines.append("- lane_detail_level: summary_only")
            lines.append(f"- lane_safety_summary: {self._render_value(self._lane_summary(detail_lane or 'paper'))}")
        for key in (
            "summary",
            "when_it_runs",
            "source",
            "latest_heartbeat_tick",
            "latest_tick",
            "step_count",
            "recent_proposals_count",
            "recent_blocker_reason_codes",
            "current_gate_state",
            "paper_blocker_reason_codes",
            "paper_order_position_diagnostics",
            "live_blocker_reason_codes",
            "live_order_position_diagnostics",
            "current_diagnostics",
            "policy",
        ):
            if key in section:
                lines.append(f"- {key}: {self._render_value(section.get(key))}")
        behaviours = self._filter_operating_behaviours(list(section.get("behaviours", []) or []), lane=lane)
        if behaviours:
            lines.append("")
            lines.append("### Major Behaviours")
            for row in behaviours:
                lines.append(self._render_operating_behaviour(row))
        steps = list(section.get("steps", []) or [])
        if steps:
            lines.append("")
            lines.append("### Ordered Heartbeat Steps")
            for step in steps:
                lines.append(
                    f"- order={step.get('order', UNKNOWN)} | name={step.get('name', UNKNOWN)} | "
                    f"what={step.get('what_happens', UNKNOWN)} | "
                    f"source={step.get('source', UNKNOWN)} | "
                    f"input_state={self._render_value(step.get('input_state', []))} | "
                    f"output_state={self._render_value(step.get('output_state', []))} | "
                    f"blockers={self._render_value(step.get('blocker_reason_codes', []))} | "
                    f"evidence={self._render_value(step.get('database_evidence', []))}"
                )
        gate_map = [] if summary_only else list(section.get("gate_map", []) or [])
        if gate_map:
            lines.append("")
            lines.append("### Gate Map")
            for gate in gate_map:
                lines.append(self._render_proposal_gate_line(gate))
        trade_rule_map = self._filter_trade_rules_for_lane(
            list(section.get("trade_rule_map", []) or []),
            lane=lane,
        )
        if trade_rule_map:
            lines.append("")
            lines.append("### Exit Rule Map")
            for rule in trade_rule_map:
                lines.append(
                    f"- rule={rule.get('rule_name', UNKNOWN)} | applies_to={rule.get('applies_to', UNKNOWN)} | "
                    f"condition={rule.get('condition_checked', UNKNOWN)} | "
                    f"current_candidate_value={self._render_value(rule.get('current_candidate_value', {}))} | "
                    f"source={rule.get('source_evidence', UNKNOWN)}"
                )
        lines.append("")
        return lines

    def _render_operating_behaviour(self, row: dict[str, Any]) -> str:
        return (
            f"- behaviour={row.get('name', UNKNOWN)} | "
            f"applies_to={self._render_value(row.get('applies_to', ['all']))} | "
            f"what={row.get('what_happens', UNKNOWN)} | "
            f"when={row.get('when_it_happens', UNKNOWN)} | "
            f"source={row.get('source', UNKNOWN)} | "
            f"input_state={self._render_value(row.get('input_state', []))} | "
            f"output_state={self._render_value(row.get('output_state', []))} | "
            f"blockers={self._render_value(row.get('blocker_reason_codes', []))} | "
            f"evidence={self._render_value(row.get('database_report_evidence', []))}"
        )

    def _filter_operating_behaviours(
        self,
        behaviours: list[dict[str, Any]],
        *,
        lane: str | None,
    ) -> list[dict[str, Any]]:
        if lane in {"paper", "live"} and not self._lane_has_detail(lane):
            return []
        if lane not in {"exit", "market_close"}:
            return behaviours
        detailed_lanes = self._detailed_lanes()
        filtered: list[dict[str, Any]] = []
        for row in behaviours:
            applies = {str(item) for item in row.get("applies_to", ["all"]) or ["all"]}
            if "all" in applies or applies.intersection(detailed_lanes):
                filtered.append(row)
        return filtered

    def _filter_trade_rules_for_lane(
        self,
        rules: list[dict[str, Any]],
        *,
        lane: str | None,
    ) -> list[dict[str, Any]]:
        if lane != "exit":
            return rules
        detailed_lanes = self._detailed_lanes()
        if detailed_lanes == {"paper", "live"}:
            return rules
        filtered: list[dict[str, Any]] = []
        for rule in rules:
            applies = str(rule.get("applies_to", "") or "").lower()
            rule_name = str(rule.get("rule_name", "") or "")
            if rule_name == "live_exit_execution_rule" and "live" not in detailed_lanes:
                continue
            if rule_name == "paper_exit_execution_rule" and "paper" not in detailed_lanes:
                continue
            if "paper" in applies and "paper" not in detailed_lanes and "live" not in applies:
                continue
            if "live" in applies and "live" not in detailed_lanes and "paper" not in applies:
                continue
            filtered.append(rule)
        return filtered

    def _detailed_lanes(self) -> set[str]:
        lanes: set[str] = set()
        for lane in ("paper", "live"):
            if self._lane_has_detail(lane):
                lanes.add(lane)
        return lanes or {"paper", "live"}

    def _render_runtime_config(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Runtime Env / Config Snapshot", f"source: {section.get('source', UNKNOWN)}"]
        for key in (
            "lane_selection",
            "mode",
            "research",
            "shadow_replay_env",
            "paper_execution_env",
            "paper_strategy_env",
            "paper_broker_route",
            "paper_safety_summary",
            "live_execution_env",
            "live_strategy_env",
            "live_broker_route",
            "live_safety_summary",
            "strategy_allocation",
            "trading212_paper",
            "trading212_live",
            "trading212",
            "secrets",
        ):
            if key in section:
                lines.append(f"- {key}: {self._render_value(section.get(key, {}))}")
        lines.append("")
        return lines

    def _render_authoritative_state_stores(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Authoritative State Stores",
            f"summary: {section.get('summary', UNKNOWN)}",
            f"db_available: {section.get('db_available', UNKNOWN)}",
            f"db_backend: {section.get('db_backend', UNKNOWN)}",
        ]
        for row in section.get("stores", []) or []:
            lines.append(
                f"- store={row.get('table_or_store', UNKNOWN)} | "
                f"authoritative_for={row.get('authoritative_for', UNKNOWN)} | "
                f"write_path={row.get('write_path', UNKNOWN)} | "
                f"read_path={row.get('read_path', UNKNOWN)} | "
                f"recent_rows_in_snapshot={self._render_value(row.get('recent_rows_in_snapshot', UNKNOWN))}"
            )
        lines.append("")
        return lines

    def _render_current_effective_state(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Current Effective State"]
        for key in (
            "db_summary",
            "latest_heartbeat_tick",
            "current_execution_config",
            "current_enabled_variants",
            "current_manual_approval_state",
            "current_paper_candidate_trade_values",
            "recent_proposal_order_diagnostics",
            "recent_trade_rule_diagnostics",
            "paper_approval_status",
            "source",
        ):
            lines.append(f"- {key}: {self._render_value(section.get(key, UNKNOWN))}")
        lines.append("")
        return lines

    def _render_known_unknowns(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Known Unknowns",
            f"instructions: {section.get('instructions', UNKNOWN)}",
        ]
        for row in section.get("unknowns", []) or []:
            lines.append(
                f"- unknown={row.get('name', UNKNOWN)} | "
                f"what={row.get('what_is_unknown', UNKNOWN)} | "
                f"source={self._render_value(row.get('source', UNKNOWN))}"
            )
        lines.append("")
        return lines

    def _render_architecture(self, section: dict[str, Any]) -> list[str]:
        return [
            "## Current System Architecture",
            " -> ".join(section["flow"]),
            "",
            *[f"- {note}" for note in section["notes"]],
            f"- sources: {', '.join(section['sources'])}",
            "",
        ]

    def _render_key_terms(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Key Terms"]
        for item in section["terms"]:
            lines.append(f"- {item['term']}: {item['definition']} Source: {item['source']}")
        lines.append("")
        return lines

    def _render_cli(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Current CLI Commands", f"source: {section['source']}"]
        for item in section["commands"]:
            lines.append(
                f"- {item['command']} | category={item['category']} | purpose={item['purpose']} | source={item['source']}"
            )
        lines.append("")
        return lines

    def _render_proposal_lifecycle(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Proposal Lifecycle / Execution Gate Map",
            f"source_policy: {section.get('source_policy', UNKNOWN)}",
            "",
            "### Proposal Creation Path",
        ]
        for item in section.get("proposal_creation_path", []):
            lines.append(
                f"- step={item.get('step', UNKNOWN)} | source={item.get('source', UNKNOWN)} | "
                f"required_data={'; '.join(item.get('required_data', []))} | "
                f"storage_logging={item.get('storage_logging', UNKNOWN)}"
            )
        lines.extend(["", "### Proposal Filtering / Gate Path"])
        for gate in self._filter_gates_for_selected_lane(section.get("proposal_filtering_gate_path", [])):
            lines.append(self._render_proposal_gate_line(gate))
        lines.extend(["", "### Paper Execution Gate Map"])
        if self._lane_has_detail("paper"):
            for gate in section.get("paper_execution_gate_map", []):
                lines.append(self._render_proposal_gate_line(gate))
        else:
            lines.append(f"- lane_detail_level: summary_only | summary={self._render_value(self._lane_summary('paper'))}")
        lines.extend(["", "### Live Execution Gate Map"])
        if self._lane_has_detail("live"):
            for gate in section.get("live_execution_gate_map", []):
                lines.append(self._render_proposal_gate_line(gate))
        else:
            lines.append(f"- lane_detail_level: summary_only | summary={self._render_value(self._lane_summary('live'))}")
        lines.extend(["", "### Current Proposal / Order Diagnostics"])
        diagnostics = dict(section.get("current_proposal_order_diagnostics", {}) or {})
        for key in (
            "db_available",
            "db_error",
            "recent_proposals_count",
            "recent_proposals_source",
            "recent_proposals_accepted_if_stored",
            "recent_proposals_rejected_if_stored",
            "recent_proposal_accept_reject_source",
            "recent_paper_order_attempts",
            "recent_paper_order_attempts_source",
            "recent_execution_router_intents",
            "recent_execution_router_intents_source",
            "recent_broker_paper_orders",
            "recent_broker_live_orders",
            "recent_broker_order_source",
            "recent_blocker_reason_codes",
            "current_enabled_variants",
            "current_enabled_variants_source",
            "current_manual_approval_state",
            "current_manual_approval_source",
            "paper_runtime_allowed",
            "paper_trading_allowed",
            "live_runtime_allowed",
            "live_trading_allowed",
        ):
            if key in diagnostics:
                lines.append(f"- {key}: {self._render_value(diagnostics[key])}")
        lines.append(f"- current_active_lane_config_state: {self._render_value(self._current_lane_execution_config_state())}")
        lines.append("")
        return lines

    def _render_proposal_gate_line(self, gate: dict[str, Any]) -> str:
        return (
            f"- gate={gate.get('gate_name', UNKNOWN)} | source={gate.get('source', UNKNOWN)} | "
            f"condition={gate.get('condition_checked', UNKNOWN)} | "
            f"pass={gate.get('pass_meaning', UNKNOWN)} | "
            f"fail_code={gate.get('fail_block_reason_code', UNKNOWN)} | "
            f"applies_to={gate.get('applies_to', UNKNOWN)} | "
            f"effect={gate.get('effect', UNKNOWN)}"
        )

    def _filter_gates_for_selected_lane(self, gates: Any) -> list[dict[str, Any]]:
        detailed_lanes = self._detailed_lanes()
        rows: list[dict[str, Any]] = []
        for gate in list(gates or []):
            if not isinstance(gate, dict):
                continue
            applies = str(gate.get("applies_to", "") or "").lower()
            if any(lane in applies for lane in detailed_lanes):
                rows.append(gate)
                continue
            if any(shared in applies for shared in ("all", "replay", "shadow")):
                rows.append(gate)
        return rows

    def _render_trade_rules(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Trade Rules / Entry and Exit Contract",
            f"source_policy: {section.get('source_policy', UNKNOWN)}",
            f"ai_advice_readiness: {section.get('ai_advice_readiness', UNKNOWN)}",
            f"ai_advice_readiness_reasons: {self._render_value(section.get('ai_advice_readiness_reasons', []))}",
            f"paper_approval_readiness: {section.get('paper_approval_readiness', UNKNOWN)}",
            f"paper_approval_readiness_reasons: {self._render_value(section.get('paper_approval_readiness_reasons', []))}",
            "readiness_note: ai_advice_readiness is report completeness for GPT/Codex advice; paper_runtime_allowed is the actual runtime permission signal.",
            "",
            "### Current Paper Candidate Trade Values",
        ]
        trade_contracts = dict(section.get("current_paper_candidate_trade_values", {}) or {})
        for key in (
            "candidate_replay_trade_contract",
            "paper_runtime_execution_contract",
            "live_runtime_execution_contract",
        ):
            if key in trade_contracts:
                lines.append(f"- {key}: {self._render_value(trade_contracts[key])}")
        lines.extend(["", "### Rule Map"])
        for rule in self._filter_trade_rules_for_lane(list(section.get("rules", []) or []), lane="exit"):
            lines.append(
                f"- rule={rule.get('rule_name', UNKNOWN)} | applies_to={rule.get('applies_to', UNKNOWN)} | "
                f"condition={rule.get('condition_checked', UNKNOWN)} | "
                f"current_candidate_value={self._render_value(rule.get('current_candidate_value', {}))} | "
                f"source={rule.get('source_evidence', UNKNOWN)}"
            )
        lines.extend(["", "### Replay vs Paper/Live Consistency"])
        consistency = dict(section.get("replay_vs_paper_live_consistency", {}) or {})
        for key, value in consistency.items():
            lines.append(f"- {key}: {self._render_value(value)}")
        lines.extend(["", "### Market Close / Overnight Risk"])
        overnight = dict(section.get("market_close_overnight_risk", {}) or {})
        for key, value in overnight.items():
            lines.append(f"- {key}: {self._render_value(value)}")
        lines.extend(["", "### Same-Bar Target/Stop Ambiguity"])
        same_bar = dict(section.get("same_bar_target_stop_ambiguity", {}) or {})
        for key, value in same_bar.items():
            lines.append(f"- {key}: {self._render_value(value)}")
        lines.extend(["", "### Current Trade Rule Diagnostics"])
        diagnostics = dict(section.get("current_diagnostics", {}) or {})
        for key, value in diagnostics.items():
            lines.append(f"- {key}: {self._render_value(value)}")
        lines.append("")
        return lines

    def _render_gates(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Current Promotion Gates", f"threshold_source: {section['threshold_source']}"]
        for gate in section["gates"]:
            lines.append(
                f"- gate={gate['gate_name']} | threshold={gate['threshold']} | meaning={gate['pass_fail_meaning']} | source={gate['source']}"
            )
        lines.append("")
        return lines

    def _render_inventory(self, section: dict[str, Any]) -> list[str]:
        lines = [
            "## Current Strategy / Template Inventory",
            f"registry_source: {section['registry_source']}",
            f"database_source: {section['database_source']}",
        ]
        for item in section["items"][:200]:
            lines.append(
                f"- strategy={item['strategy_id']} | template={item['template_id']} | profile={item['profile_id']} | asset={item['equity_crypto']} | timeframes={','.join(item['timeframes'])} | status={item['status']} | source={item['source']}"
            )
        if len(section["items"]) > 200:
            lines.append(f"- omitted_items={len(section['items']) - 200}")
        lines.append("")
        return lines

    def _render_db_state(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Current Research State From Database"]
        for key in (
            "db_available",
            "db_backend",
            "current_known_best_candidate",
            "current_paper_candidate",
            "paper_candidate_status",
            "paper_runtime_allowed",
            "paper_runtime_allowed_reason",
            "paper_trading_allowed",
            "live_runtime_allowed",
            "live_runtime_allowed_reason",
            "live_trading_allowed",
            "latest_research_cycle_id",
            "latest_research_cycle_report_path",
            "latest_god_cycle_report_path",
            "generated_candidates",
            "generated_candidates_replayed",
            "generated_candidates_passing_gates",
            "number_replayed",
            "number_passing_gates",
            "current_blockers",
            "waiting_for",
            "next_operator_action",
            "db_error",
        ):
            if key in section:
                lines.append(f"- {key}: {section[key]}")
        lines.append("")
        return lines

    def _render_evidence(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Latest Evidence Summary"]
        for key, value in section.items():
            lines.append(f"- {key}: {value}")
        lines.append("")
        return lines

    def _render_safety(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Safety Model"]
        for key in (
            "paper_execution_config_enabled",
            "live_execution_config_enabled",
            "paper_runtime_allowed",
            "live_runtime_allowed",
            "paper_trading_allowed",
            "live_trading_allowed",
            "broker_orders_have_been_created",
            "live_orders_have_been_created",
            "order_evidence_query",
        ):
            lines.append(f"- {key}: {section.get(key, UNKNOWN)}")
        lines.append("- automatic_allowed: " + "; ".join(section["automatic_allowed"]))
        lines.append("- requires_gary_approval: " + "; ".join(section["requires_gary_approval"]))
        lines.append("- blocked_by_design: " + "; ".join(section["blocked_by_design"]))
        lines.append(f"- sources: {', '.join(section['sources'])}")
        lines.append("")
        return lines

    def _render_do_not_guess(self, section: dict[str, Any]) -> list[str]:
        lines = ["## Do Not Guess Instructions"]
        lines.extend(f"- {item}" for item in section["instructions"])
        lines.append("")
        return lines

    def _render_suggested_next_action(self, section: dict[str, Any]) -> list[str]:
        return [
            "## Suggested Next Action",
            f"- action: {section['action']}",
            f"- reason: {section['reason']}",
            f"- source: {section['source']}",
            "",
        ]
