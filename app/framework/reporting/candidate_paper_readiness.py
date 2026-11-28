from __future__ import annotations

from typing import Any

from app.framework.runtime.paper_execution_contract import (
    compare_replay_and_paper_contracts,
    find_variant_definition,
    paper_contract_from_replay_contract,
    replay_contract_from_variant_definition,
    yes_no,
)
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = (
    "Read-only candidate paper readiness report. No paper orders, live orders, "
    "approvals, enabled variants, or broker routes were changed."
)

StrategyVariantResearchService = None


class CandidatePaperReadinessReport:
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

    def build_report(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> dict[str, Any]:
        strategy_id = str(strategy_id or "").strip()
        profile_id = str(profile_id or "").strip()
        timeframe = str(timeframe or "").strip()
        variant_id = str(variant_id or "").strip()
        definition = find_variant_definition(
            self.usage_ledger,
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            variant_id=variant_id,
        )
        definition_missing = not bool(definition)
        if definition_missing:
            replay_contract = {
                "variant_id": variant_id,
                "strategy_id": strategy_id,
                "profile_id": profile_id,
                "timeframe": timeframe,
                "replay_contract_loaded": "no",
                "replay_stop_loss_pct": None,
                "replay_target_pct": None,
                "replay_target_multiple": None,
                "replay_holding_window_minutes": None,
                "replay_contract_blockers": ["exact_variant_definition_missing"],
            }
            paper_contract = paper_contract_from_replay_contract(replay_contract)
            comparison = compare_replay_and_paper_contracts(
                replay_contract=replay_contract,
                paper_contract=paper_contract,
            )
            contract = {**replay_contract, **paper_contract, **comparison}
        else:
            profile = self._profile_for_definition(definition=definition)
            replay_contract = replay_contract_from_variant_definition(
                definition,
                profile=profile,
            )
            paper_contract = paper_contract_from_replay_contract(replay_contract)
            comparison = compare_replay_and_paper_contracts(
                replay_contract=replay_contract,
                paper_contract=paper_contract,
            )
            contract = {**replay_contract, **paper_contract, **comparison}

        promotion = self._promotion(strategy_id=strategy_id, profile_id=profile_id)
        enabled_exact = bool(definition.get("enabled")) if definition else False
        manual_paper_approval = bool(promotion.get("paper_approved"))
        live_execution_enabled = bool(getattr(self.config, "live_execution_enabled", False))
        live_kill_switch = bool(getattr(self.config, "live_execution_kill_switch", True))
        wider_stability = self._best_wider_symbol_stability_evidence(
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        wider_variant_id = str(wider_stability.get("variant_id", "") or "")

        blockers = list(contract.get("paper_contract_match_blockers", []) or [])
        if definition_missing:
            blockers.append("exact_variant_definition_missing")
        if definition and bool((dict(definition.get("params_json", {}) or {})).get("research_only")):
            blockers.append("research_only_variant_not_paper_candidate")
        if not enabled_exact:
            blockers.append("enabled_exact_variant_missing")
        if live_execution_enabled:
            blockers.append("live_execution_enabled_must_remain_false")
        if not live_kill_switch:
            blockers.append("live_execution_kill_switch_must_remain_true")
        blockers = list(dict.fromkeys(blockers))

        exact_match = str(contract.get("replay_vs_paper_contract_match", "no")) == "yes"
        ready = exact_match and not blockers
        paper_trading_allowed = (
            ready
            and manual_paper_approval
            and enabled_exact
            and not live_execution_enabled
            and live_kill_switch
        )
        return {
            "title": "Candidate Paper Readiness Report",
            "candidate_variant_id": variant_id,
            "strategy_id": strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "variant_definition_loaded": yes_no(not definition_missing),
            "enabled_exact_variant_exists": yes_no(enabled_exact),
            "manual_paper_approval_exists": yes_no(manual_paper_approval),
            **contract,
            "replay_vs_paper_contract_match": contract.get("replay_vs_paper_contract_match", "no"),
            "paper_would_execute_exact_same_rules": contract.get(
                "paper_would_execute_exact_same_rules",
                "no",
            ),
            "paper_approval_readiness": (
                "ready_for_manual_paper_approval"
                if ready
                else "blocked_replay_runtime_contract_mismatch"
            ),
            "wider_symbol_stability_evidence_source": str(wider_stability.get("source", "") or ""),
            "wider_symbol_stability_variant_id": wider_variant_id,
            "wider_symbol_stability_sample_size": int(wider_stability.get("sample_size", 0) or 0),
            "wider_symbol_stability_net_return_after_costs": float(wider_stability.get("net_return_after_costs", 0.0) or 0.0),
            "wider_symbol_stability_win_rate": float(wider_stability.get("win_rate", 0.0) or 0.0),
            "wider_symbol_stability_drawdown": wider_stability.get("drawdown"),
            "wider_symbol_stability_verdict": str(wider_stability.get("verdict", "") or ""),
            "wider_symbol_stability_concentration_status": str(wider_stability.get("concentration_status", "") or ""),
            "exact_variant_matches_wider_symbol_stability": yes_no(bool(wider_variant_id) and wider_variant_id == variant_id),
            "blockers": blockers,
            "paper_trading_allowed": yes_no(paper_trading_allowed),
            "paper_orders_placed": 0,
            "live_orders_placed": 0,
            "live_trading_allowed": "no",
            "live_execution_enabled": yes_no(live_execution_enabled),
            "live_execution_kill_switch": yes_no(live_kill_switch),
            "default_notional_usd": self._float_config("paper_execution_default_notional_usd"),
            "max_open_positions": self._int_config("paper_execution_max_open_positions"),
            "max_orders_per_tick": self._int_config("paper_execution_max_orders_per_tick"),
            "no_live_route": yes_no(not live_execution_enabled and live_kill_switch),
            "slack_alerts_enabled": yes_no(bool(getattr(self.config, "slack_alerts_enabled", False))),
            "email_configured": yes_no(bool(getattr(self.config, "smtp_host", "") and getattr(self.config, "smtp_to", ()))),
            "manual_approval_command": self._manual_approval_command(
                strategy_id=strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                variant_id=variant_id,
            ),
            "safety_statement": SAFETY_STATEMENT,
        }

    def render(self, **kwargs: Any) -> str:
        report = self.build_report(**kwargs)
        lines = [
            str(report["title"]),
            (
                f"candidate_variant_id={report['candidate_variant_id']}"
                f" | strategy_id={report['strategy_id']}"
                f" | profile_id={report['profile_id']}"
                f" | timeframe={report['timeframe']}"
            ),
            (
                f"replay_contract_loaded={report['replay_contract_loaded']}"
                f" | paper_contract_loaded={report['paper_contract_loaded']}"
                f" | enabled_exact_variant_exists={report['enabled_exact_variant_exists']}"
                f" | manual_paper_approval_exists={report['manual_paper_approval_exists']}"
            ),
            (
                f"replay_stop_loss_pct={report['replay_stop_loss_pct']}"
                f" | paper_stop_loss_pct={report['paper_stop_loss_pct']}"
                f" | replay_target_pct={report['replay_target_pct']}"
                f" | paper_target_pct={report['paper_target_pct']}"
            ),
            (
                f"replay_target_multiple={report['replay_target_multiple']}"
                f" | paper_target_multiple={report['paper_target_multiple']}"
                f" | replay_holding_window_minutes={report['replay_holding_window_minutes']}"
                f" | paper_holding_window_minutes={report['paper_holding_window_minutes']}"
            ),
            (
                f"paper_profit_capture_pct={report['paper_profit_capture_pct']}"
                f" | paper_managed_exit_policy={report['paper_managed_exit_policy']}"
                f" | paper_max_hold_window_minutes={report['paper_max_hold_window_minutes']}"
            ),
            (
                f"replay_vs_paper_contract_match={report['replay_vs_paper_contract_match']}"
                f" | paper_would_execute_exact_same_rules={report['paper_would_execute_exact_same_rules']}"
                f" | paper_approval_readiness={report['paper_approval_readiness']}"
            ),
            (
                f"wider_symbol_stability_variant_id={report['wider_symbol_stability_variant_id']}"
                f" | wider_symbol_stability_sample_size={report['wider_symbol_stability_sample_size']}"
                f" | wider_symbol_stability_net_return_after_costs={report['wider_symbol_stability_net_return_after_costs']}"
                f" | wider_symbol_stability_win_rate={report['wider_symbol_stability_win_rate']}"
                f" | wider_symbol_stability_drawdown={report['wider_symbol_stability_drawdown']}"
                f" | wider_symbol_stability_verdict={report['wider_symbol_stability_verdict']}"
                f" | wider_symbol_stability_concentration_status={report['wider_symbol_stability_concentration_status']}"
                f" | exact_variant_matches_wider_symbol_stability={report['exact_variant_matches_wider_symbol_stability']}"
            ),
            f"blockers={','.join(str(item) for item in report['blockers']) or 'none'}",
            (
                f"default_notional_usd={report['default_notional_usd']}"
                f" | max_open_positions={report['max_open_positions']}"
                f" | max_orders_per_tick={report['max_orders_per_tick']}"
                f" | no_live_route={report['no_live_route']}"
            ),
            (
                f"paper_trading_allowed={report['paper_trading_allowed']}"
                f" | paper_orders_placed={report['paper_orders_placed']}"
                f" | live_orders_placed={report['live_orders_placed']}"
                f" | live_trading_allowed={report['live_trading_allowed']}"
            ),
            (
                f"live_execution_enabled={report['live_execution_enabled']}"
                f" | live_execution_kill_switch={report['live_execution_kill_switch']}"
                f" | slack_alerts_enabled={report['slack_alerts_enabled']}"
                f" | email_configured={report['email_configured']}"
            ),
            "Manual Paper Approval Command",
            str(report["manual_approval_command"]),
            str(report["safety_statement"]),
        ]
        return "\n".join(lines)

    def _promotion(self, *, strategy_id: str, profile_id: str) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "get_strategy_promotion", None)
        if not callable(getter):
            return {}
        record = getter(strategy_id=strategy_id, profile_id=profile_id)
        return dict(record or {})

    def _best_wider_symbol_stability_evidence(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        if not callable(getter):
            return {}
        # Same newest-300 window as before; `report_type` only filters inside the
        # store so large non-matching raw_json blobs are not loaded each tick.
        # The Python report_type check below stays as a guard.
        rows = getter(
            base_strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=300,
            report_type="symbol_subset_stability_all_symbols",
        )
        candidates: list[dict[str, Any]] = []
        for row in list(rows or []):
            raw = dict(row.get("raw_json", {}) or {})
            if str(raw.get("report_type", "") or "") != "symbol_subset_stability_all_symbols":
                continue
            if not bool(raw.get("wider_period")):
                continue
            aggregate = dict(raw.get("aggregate_summary", {}) or {})
            concentration = dict(raw.get("concentration_risk", {}) or {})
            candidates.append(
                {
                    "source": "strategy_variant_evaluations.symbol_subset_stability_all_symbols",
                    "variant_id": str(row.get("variant_id", "") or ""),
                    "sample_size": int(row.get("sample_size", aggregate.get("sample_size", 0)) or 0),
                    "net_return_after_costs": float(
                        row.get("net_return_after_costs", aggregate.get("net_return_after_costs", 0.0)) or 0.0
                    ),
                    "win_rate": float(row.get("win_rate", aggregate.get("win_rate", 0.0)) or 0.0),
                    "drawdown": row.get("drawdown", aggregate.get("drawdown")),
                    "verdict": str(raw.get("overall_verdict", "") or raw.get("stability_verdict", "") or ""),
                    "concentration_status": str(concentration.get("status", "") or ""),
                    "evaluated_at": row.get("evaluated_at"),
                }
            )
        if not candidates:
            return {}
        candidates.sort(
            key=lambda item: (
                1 if str(item.get("verdict", "") or "") == "stable_across_symbols" else 0,
                1 if str(item.get("concentration_status", "") or "") == "not_concentrated" else 0,
                int(item.get("sample_size", 0) or 0),
                float(item.get("net_return_after_costs", 0.0) or 0.0),
                float(item.get("win_rate", 0.0) or 0.0),
                str(item.get("evaluated_at", "") or ""),
            ),
            reverse=True,
        )
        return dict(candidates[0])

    def _profile_for_definition(self, *, definition: dict[str, Any]) -> Any | None:
        params = dict(definition.get("params_json", {}) or {})
        if all(
            params.get(key) not in (None, "")
            for key in ("stop_loss_pct", "target_multiple", "holding_window_minutes")
        ):
            return None
        try:
            service_cls = StrategyVariantResearchService
            if service_cls is None:
                from app.framework.reporting.strategy_variant_research import (
                    StrategyVariantResearchService as service_cls,
                )

            return service_cls(
                config=self.config,
                usage_ledger=self.usage_ledger,
            )._resolve_profile(  # noqa: SLF001
                base_strategy_id=str(definition.get("base_strategy_id", "") or ""),
                profile_id=str(definition.get("profile_id", "") or ""),
                timeframe=str(definition.get("timeframe", "") or ""),
            )
        except Exception:
            return None

    def _float_config(self, name: str) -> float | None:
        value = getattr(self.config, name, None)
        if value is None:
            return None
        return float(value)

    def _int_config(self, name: str) -> int | None:
        value = getattr(self.config, name, None)
        if value is None:
            return None
        return int(value)

    def _manual_approval_command(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> str:
        return (
            ".venv-mac/bin/python main.py --promotion-approve-paper "
            f"--strategy-id {strategy_id} "
            f"--profile-id {profile_id} "
            f"--timeframe {timeframe} "
            f"--variant-id {variant_id} "
            "--confirm-promotion-approval"
        )
