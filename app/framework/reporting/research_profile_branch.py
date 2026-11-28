from __future__ import annotations

from datetime import datetime
import json
from hashlib import sha1
from pathlib import Path
from time import monotonic
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.framework.reporting.strategy_variant_research import StrategyVariantResearchService
from app.framework.runtime.settings import PROJECT_ROOT, RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


_NEAR_MISS_MIN_SAMPLE_SIZE = 1000
_NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS = 0.10
_NEAR_MISS_MIN_WIN_RATE = 0.50
_RESEARCH_METADATA_KEY = "__research_candidate_metadata__"
DEFAULT_BRANCH_REPORT_DIR = PROJECT_ROOT / "storage" / "reports" / "research_profile_branch"


class ResearchProfileBranchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_strategy_id: str = Field(min_length=1)
    profile_id: str = Field(min_length=1)
    timeframe: str = Field(min_length=1)
    base_variant_id: str = ""
    max_generations: int = Field(default=50, ge=1)
    children_per_generation: int = Field(default=10, ge=0)
    patience_generations: int = Field(default=3, ge=1)
    min_improvement_score: float = Field(default=0.01, ge=0.0)
    min_net_return_improvement: float = Field(default=0.0, ge=0.0)
    min_win_rate_improvement: float = Field(default=0.0, ge=0.0)
    max_runtime_minutes: int = Field(default=240, ge=1)
    max_symbols: int | None = Field(default=None, ge=1)
    param_overrides: dict[str, Any] = Field(default_factory=dict)


BRANCH_CLI_ARGS: tuple[dict[str, str], ...] = (
    {
        "arg": "--research-profile-branch",
        "required": "yes",
        "default": "false",
        "type": "flag",
        "description": "Run the focused research-only branch runner.",
        "consumed_by": "main.py command dispatch",
    },
    {
        "arg": "--research-profile-branch-param-report",
        "required": "yes for report mode",
        "default": "false",
        "type": "flag",
        "description": "Print branch CLI and supported-param inspection without running replay.",
        "consumed_by": "main.py command dispatch",
    },
    {
        "arg": "--show-params-only",
        "required": "no",
        "default": "false",
        "type": "flag",
        "description": "With --research-profile-branch, print the param inspection report only.",
        "consumed_by": "main.py -> ResearchProfileBranchRunner.build_param_report",
    },
    {
        "arg": "--base-strategy",
        "required": "no",
        "default": "''; falls back to --strategy-id default mean_reversion.snapback",
        "type": "str",
        "description": "Strategy family/id for the branch root.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.base_strategy_id",
    },
    {
        "arg": "--strategy-id",
        "required": "no",
        "default": "mean_reversion.snapback",
        "type": "str",
        "description": "Fallback strategy id when --base-strategy is omitted.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.base_strategy_id",
    },
    {
        "arg": "--profile-id",
        "required": "no",
        "default": "snapback",
        "type": "str",
        "description": "Profile id for the branch root.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.profile_id",
    },
    {
        "arg": "--timeframe",
        "required": "no",
        "default": "15Min",
        "type": "str",
        "description": "Replay timeframe for the branch root.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.timeframe",
    },
    {
        "arg": "--base-variant-id",
        "required": "no",
        "default": "''",
        "type": "str",
        "description": "Optional exact variant id or digest suffix to anchor the research-only branch parent.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.base_variant_id",
    },
    {
        "arg": "--max-generations",
        "required": "no",
        "default": "50",
        "type": "int",
        "description": "Safety cap on branch generations.",
        "consumed_by": "ResearchProfileBranchOptions.max_generations",
    },
    {
        "arg": "--children-per-generation",
        "required": "no",
        "default": "10",
        "type": "int",
        "description": "Maximum child mutations to create/evaluate per generation.",
        "consumed_by": "ResearchProfileBranchOptions.children_per_generation",
    },
    {
        "arg": "--patience-generations",
        "required": "no",
        "default": "3",
        "type": "int",
        "description": "Stop after this many generations without enough improvement.",
        "consumed_by": "ResearchProfileBranchOptions.patience_generations",
    },
    {
        "arg": "--min-improvement-score",
        "required": "no",
        "default": "0.01",
        "type": "float",
        "description": "Minimum score delta required to continue from a child.",
        "consumed_by": "ResearchProfileBranchOptions.min_improvement_score",
    },
    {
        "arg": "--min-net-return-improvement",
        "required": "no",
        "default": "0.0",
        "type": "float",
        "description": "Optional net-return delta required to continue from a child.",
        "consumed_by": "ResearchProfileBranchOptions.min_net_return_improvement",
    },
    {
        "arg": "--min-win-rate-improvement",
        "required": "no",
        "default": "0.0",
        "type": "float",
        "description": "Optional win-rate delta required to continue from a child.",
        "consumed_by": "ResearchProfileBranchOptions.min_win_rate_improvement",
    },
    {
        "arg": "--max-runtime-minutes",
        "required": "no",
        "default": "240 for branch; parser default None",
        "type": "int",
        "description": "Wall-clock branch runtime cap.",
        "consumed_by": "ResearchProfileBranchOptions.max_runtime_minutes",
    },
    {
        "arg": "--max-symbols",
        "required": "no",
        "default": "0 -> branch full configured universe/default",
        "type": "int",
        "description": "Optional branch replay symbol cap.",
        "consumed_by": "ResearchProfileBranchOptions.max_symbols",
    },
    {
        "arg": "--set-param",
        "required": "no",
        "default": "[]",
        "type": "repeatable key=value",
        "description": "Research-only explicit param override persisted as a variant after validation.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.param_overrides",
    },
    {
        "arg": "--param-json",
        "required": "no",
        "default": "{}",
        "type": "JSON object",
        "description": "Research-only explicit param overrides persisted as a variant after validation.",
        "consumed_by": "main.py -> ResearchProfileBranchOptions.param_overrides",
    },
    {
        "arg": "--json",
        "required": "no",
        "default": "false",
        "type": "flag",
        "description": "Render JSON.",
        "consumed_by": "main.py output formatter",
    },
    {
        "arg": "--verbose",
        "required": "no",
        "default": "false",
        "type": "flag",
        "description": "Show suppressed database diagnostics.",
        "consumed_by": "main.py diagnostic redirection",
    },
)


class ResearchProfileBranchRunner:
    """Research one strategy/profile/timeframe branch without changing paper/live gates."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        research_service: StrategyVariantResearchService | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)
        self.research_service = research_service or StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def run(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        started_at = datetime.now().astimezone()
        deadline = monotonic() + (int(options.max_runtime_minutes) * 60)
        root_key = self._branch_key(options)
        root_status = self._root_status(options)
        if not root_status["accepted"]:
            return self._empty_report(
                options=options,
                started_at=started_at,
                stop_reason=str(root_status["reason"] or "branch_root_not_found"),
                root_status=root_status,
            )

        param_report = self.build_param_report(options)
        applied_param_overrides = []
        skipped_unsupported_params: list[dict[str, Any]] = []
        if options.param_overrides:
            override_row = self._persist_param_override_variant(
                options=options,
                param_report=param_report,
            )
            applied_param_overrides.append(
                {
                    "variant_id": str(override_row.get("variant_id", "") or ""),
                    "params": dict(options.param_overrides),
                }
            )

        before_ranked = self._ranked_rows(options)
        selected_base_before = self._selected_base_ranked_row(options=options, ranked=before_ranked)
        current_best_before = selected_base_before or (before_ranked[0] if before_ranked else {})
        current_best = dict(current_best_before)
        replay_scope = self._branch_replay_scope(options)
        precompute_diagnostics = self._precompute_diagnostics(options)
        generation = self._next_generation_number(options)
        generations_attempted = 0
        children_generated = 0
        children_replayed = 0
        variants_evaluated = 0
        improvement_happened = False
        stale_generations = 0
        promoted_variant = ""
        stop_reason = ""
        parent_branches_used: list[dict[str, Any]] = []

        while generations_attempted < options.max_generations:
            if monotonic() >= deadline:
                stop_reason = "max_runtime_minutes_reached"
                break
            ranked_before_generation = self._ranked_rows(options)
            selected_base_before_generation = self._selected_base_ranked_row(
                options=options,
                ranked=ranked_before_generation,
            )
            if selected_base_before_generation and generations_attempted == 0:
                current_best = selected_base_before_generation
            elif ranked_before_generation:
                current_best = ranked_before_generation[0]
            gate_passed = bool(current_best.get("promotion_gate_passed"))
            if gate_passed:
                promoted_variant = str(current_best.get("variant_id", "") or "")
                stop_reason = "promotion_gate_passed"
                break

            pending = self._pending_definitions(options)
            if options.base_variant_id and generations_attempted == 0:
                selected_base_definition = self._definition_for_base_variant(options=options)
                selected_base_variant_id = str(selected_base_definition.get("variant_id", "") or "")
                pending = [
                    row for row in pending
                    if str(row.get("parent_variant_id", "") or "") == selected_base_variant_id
                ]
            created_this_generation: list[dict[str, Any]] = []
            if pending:
                selected = pending[: max(1, options.children_per_generation or len(pending))]
            else:
                if options.children_per_generation <= 0:
                    stop_reason = "no_eligible_mutations_remain"
                    break
                if options.base_variant_id and generations_attempted == 0 and current_best:
                    parent_branches = [{"role": "selected_base_variant", "row": current_best}]
                else:
                    parent_branches = self._parent_branches_for_generation(
                        ranked_before_generation,
                        active_row=current_best,
                    )
                if not parent_branches:
                    parent_branches = [{"role": "best_score", "row": current_best}]
                remaining_children = options.children_per_generation
                for index, branch in enumerate(parent_branches):
                    if remaining_children <= 0:
                        break
                    row = dict(branch.get("row", {}) or {})
                    parent_definition = self._definition_for_variant(
                        options=options,
                        variant_id=str(row.get("variant_id", "") or ""),
                    )
                    if not parent_definition:
                        continue
                    parents_left = len(parent_branches) - index
                    allocation = max(1, remaining_children - max(0, parents_left - 1))
                    failure_reasons = list(row.get("failed_promotion_gate_reasons", []) or [])
                    creation = self._create_supported_follow_on_variants(
                        options=options,
                        parent_definition=parent_definition,
                        failure_reasons=failure_reasons or ["win_rate_below_threshold"],
                        max_new_variants=allocation,
                        param_report=param_report,
                    )
                    created_refs = list(creation.get("created", []) or [])
                    skipped_unsupported_params.extend(list(creation.get("skipped", []) or []))
                    remaining_children -= len(created_refs)
                    parent_branches_used.append(
                        {
                            "role": str(branch.get("role", "best_score") or "best_score"),
                            "variant_id": str(row.get("variant_id", "") or ""),
                            "score": row.get("score"),
                            "drawdown_gate_gap": row.get("drawdown_gate_gap"),
                            "created_children": len(created_refs),
                        }
                    )
                    for item in created_refs:
                        variant_id = str(item.get("variant_id", "") or "")
                        if not variant_id:
                            continue
                        definition = self._definition_for_variant(options=options, variant_id=variant_id)
                        if definition:
                            created_this_generation.append(definition)
                created_this_generation = [row for row in created_this_generation if row]
                children_generated += len(created_this_generation)
                selected = created_this_generation
                if not selected:
                    stop_reason = "no_eligible_mutations_remain"
                    break

            generations_attempted += 1
            evaluated = self._evaluate_definitions(
                options=options,
                definitions=selected,
                generation_number=generation,
                deadline=deadline,
            )
            generation += 1
            children_replayed += len(evaluated)
            variants_evaluated += len(evaluated)
            if len(evaluated) < len(selected):
                stop_reason = "replay_runtime_blocker_prevented_useful_continuation"
                break

            ranked_after_generation = self._ranked_rows(options)
            best_after = ranked_after_generation[0] if ranked_after_generation else {}
            if best_after and self._improved(
                parent=current_best,
                child=best_after,
                options=options,
            ):
                current_best = best_after
                improvement_happened = True
                stale_generations = 0
            else:
                stale_generations += 1
            if bool(current_best.get("promotion_gate_passed")):
                promoted_variant = str(current_best.get("variant_id", "") or "")
                stop_reason = "promotion_gate_passed"
                break
            if stale_generations >= options.patience_generations:
                stop_reason = "patience_generations_without_improvement"
                break

        if not stop_reason:
            stop_reason = "max_generations_reached"
        ranked_after = self._ranked_rows(options)
        current_best_after = ranked_after[0] if ranked_after else {}
        current_best_by_score = self._best_score_row(ranked_after)
        closest_drawdown_pass = self._closest_to_drawdown_pass_row(ranked_after)
        report = {
            "title": "Research Profile Branch",
            "started_at": started_at.isoformat(),
            "branch_root": root_key,
            "accepted_cli_args_summary": self.accepted_cli_args_summary(),
            "supported_mutation_params": list(param_report.get("supported_mutation_params", []) or []),
            "supported_branch_params": list(param_report.get("supported_branch_params", []) or []),
            "skipped_unsupported_params": skipped_unsupported_params,
            "applied_param_overrides": applied_param_overrides,
            "branch_replay_scope": replay_scope,
            "precompute_diagnostics": precompute_diagnostics,
            "active_failure_focus": self._active_failure_focus(current_best_after),
            "mutation_strategy_used": self._mutation_strategy_used(current_best_after),
            "root_status": root_status,
            "current_best_before_run": current_best_before,
            "current_best_after_run": current_best_after,
            "current_best_by_score": current_best_by_score,
            "closest_to_drawdown_pass": closest_drawdown_pass,
            "parent_branches_used": parent_branches_used,
            "best_child_compared_against_parent": self._best_child_comparison(
                parent=current_best_before,
                child=current_best_after,
                options=options,
            ),
            "generations_attempted": generations_attempted,
            "children_generated": children_generated,
            "children_replayed": children_replayed,
            "variants_evaluated": variants_evaluated,
            "improvement_happened": "yes" if improvement_happened else "no",
            "promotion_gate_passed": "yes" if bool(current_best_after.get("promotion_gate_passed")) else "no",
            "promoted_variant": promoted_variant,
            "paper_execution_has_enabled_exact_variant_available": self._paper_execution_available(options),
            "paper_trading_allowed": "no",
            "drawdown_reduction_conclusion": self._drawdown_reduction_conclusion(ranked_after),
            "stop_reason": stop_reason,
            "next_recommended_command": self._next_recommended_command(options=options, stop_reason=stop_reason),
            "ranked_table": ranked_after,
            "safety_statement": "Research-only branch run. No paper/live approval, threshold, or exact variant enablement changed.",
        }
        self._persist_latest_report(report)
        return report

    def render(self, report: dict[str, Any]) -> str:
        before = dict(report.get("current_best_before_run", {}) or {})
        after = dict(report.get("current_best_after_run", {}) or {})
        comparison = dict(report.get("best_child_compared_against_parent", {}) or {})
        lines = [
            str(report.get("title", "Research Profile Branch")),
            f"branch_root={report.get('branch_root', '-') or '-'}",
            f"accepted_cli_args_summary={json.dumps(report.get('accepted_cli_args_summary', []) or [], sort_keys=True, default=str)}",
            f"supported_mutation_params={json.dumps(report.get('supported_mutation_params', []) or [], sort_keys=True, default=str)}",
            f"branch_replay_scope={json.dumps(report.get('branch_replay_scope', {}) or {}, sort_keys=True, default=str)}",
            f"precompute_diagnostics={json.dumps(report.get('precompute_diagnostics', {}) or {}, sort_keys=True, default=str)}",
            f"skipped_unsupported_params={json.dumps(report.get('skipped_unsupported_params', []) or [], sort_keys=True, default=str)}",
            f"applied_param_overrides={json.dumps(report.get('applied_param_overrides', []) or [], sort_keys=True, default=str)}",
            f"active_failure_focus={report.get('active_failure_focus', '-') or '-'}",
            f"mutation_strategy_used={report.get('mutation_strategy_used', '-') or '-'}",
            f"current_best_before_run={self._brief_variant(before)}",
            f"current_best_after_run={self._brief_variant(after)}",
            f"current_best_by_score={self._brief_variant(dict(report.get('current_best_by_score', {}) or {}))}",
            f"closest_to_drawdown_pass={self._brief_variant(dict(report.get('closest_to_drawdown_pass', {}) or {}))}",
            f"parent_branches_used={json.dumps(report.get('parent_branches_used', []) or [], sort_keys=True, default=str)}",
            f"best_child_compared_against_parent={json.dumps(comparison, sort_keys=True, default=str)}",
            f"generations_attempted={int(report.get('generations_attempted', 0) or 0)}",
            f"children_generated={int(report.get('children_generated', 0) or 0)}",
            f"children_replayed={int(report.get('children_replayed', 0) or 0)}",
            f"variants_evaluated={int(report.get('variants_evaluated', 0) or 0)}",
            f"improvement_happened={report.get('improvement_happened', 'no') or 'no'}",
            f"promotion_gate_passed={report.get('promotion_gate_passed', 'no') or 'no'}",
            f"promoted_variant={report.get('promoted_variant', '-') or '-'}",
            "paper_execution_has_enabled_exact_variant_available="
            f"{report.get('paper_execution_has_enabled_exact_variant_available', 'no') or 'no'}",
            f"paper_trading_allowed={report.get('paper_trading_allowed', 'no') or 'no'}",
            f"drawdown_reduction_conclusion={json.dumps(report.get('drawdown_reduction_conclusion', {}) or {}, sort_keys=True, default=str)}",
            f"stop_reason={report.get('stop_reason', '-') or '-'}",
            f"next_recommended_command={report.get('next_recommended_command', '-') or '-'}",
            "",
            "rank | generation | variant_id | parent_variant_id | sample_size | net_return_after_costs | win_rate | max_drawdown | drawdown_to_abs_net_return | symbols_profitable_count | concentration_status | stable_across_symbols | drawdown_policy_pass | per_symbol_degradation | drawdown_gate_gap | score | gate_passed | failure_reasons | next_action",
        ]
        for row in list(report.get("ranked_table", []) or []):
            lines.append(
                " | ".join(
                    [
                        str(row.get("rank", "")),
                        str(row.get("generation_number", "")),
                        str(row.get("variant_id", "")),
                        str(row.get("parent_variant_id", "")),
                        str(row.get("sample_size", 0)),
                        f"{float(row.get('net_return_after_costs', 0.0) or 0.0):.6f}",
                        f"{float(row.get('win_rate', 0.0) or 0.0):.6f}",
                        "-" if row.get("max_drawdown") is None else f"{float(row.get('max_drawdown', 0.0) or 0.0):.6f}",
                        "-" if row.get("drawdown_to_abs_net_return") is None else f"{float(row.get('drawdown_to_abs_net_return', 0.0) or 0.0):.6f}",
                        "-" if row.get("symbols_profitable_count") is None else str(row.get("symbols_profitable_count")),
                        str(row.get("concentration_status", "") or "-"),
                        str(row.get("stable_across_symbols", "") or "-"),
                        str(row.get("drawdown_policy_pass", "") or "-"),
                        json.dumps(row.get("per_symbol_degradation", []) or [], sort_keys=True, default=str),
                        "-" if row.get("drawdown_gate_gap") is None else f"{float(row.get('drawdown_gate_gap', 0.0) or 0.0):.6f}",
                        f"{float(row.get('score', 0.0) or 0.0):.6f}",
                        "yes" if bool(row.get("promotion_gate_passed")) else "no",
                        ",".join(str(item) for item in list(row.get("failed_promotion_gate_reasons", []) or [])) or "-",
                        str(row.get("next_action", "") or "-"),
                    ]
                )
            )
        lines.append("")
        lines.append("parameter diagnostics")
        for row in list(report.get("ranked_table", []) or []):
            lines.append(
                "param_diagnostic "
                f"rank={row.get('rank', '')} "
                f"variant_id={row.get('variant_id', '')} "
                f"params_hash={row.get('params_hash', '') or '-'} "
                f"decision_set_hash={row.get('decision_set_hash', '') or '-'} "
                f"generated_signal_count={int(row.get('generated_signal_count', 0) or 0)} "
                f"generated_proposal_count={int(row.get('generated_proposal_count', 0) or 0)} "
                f"usable_decision_count={int(row.get('usable_decision_count', 0) or 0)} "
                f"parent_params={json.dumps(row.get('parent_params_json', {}) or {}, sort_keys=True, default=str)} "
                f"child_params={json.dumps(row.get('params_json', {}) or {}, sort_keys=True, default=str)} "
                f"changed_params={json.dumps(row.get('changed_params', {}) or {}, sort_keys=True, default=str)} "
                "changed_params_consumed_by_evaluator="
                f"{json.dumps(row.get('changed_params_consumed_by_evaluator', {}) or {}, sort_keys=True, default=str)}"
            )
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)

    def build_param_report(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        profile = self.research_service._resolve_profile(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
        )
        parent_definition = self._current_parent_definition(options)
        executable_profile = (
            self.research_service._profile_from_variant(profile=profile, variant=parent_definition)
            if parent_definition
            else profile
        )
        parent_params = (
            self._public_params(dict(parent_definition.get("params_json", {}) or {}))
            if parent_definition
            else self._params_from_profile_with_runtime_fields(executable_profile)
        )
        supported_rows = self._supported_param_rows(
            options=options,
            profile=profile,
            executable_profile=executable_profile,
            parent_params=parent_params,
        )
        supported_names = [
            str(row["param"])
            for row in supported_rows
            if str(row.get("mutable_now", "no")) == "yes"
            and self._param_consumed(str(row["param"]), options.base_strategy_id)
        ]
        return {
            "title": "Research Profile Branch Param Report",
            "branch_root": self._branch_key(options),
            "accepted_cli_args": self.accepted_cli_args_summary(),
            "resolved_root_profile": {
                "strategy_id": profile.strategy_id,
                "family": profile.family,
                "profile_id": profile.profile_id,
                "timeframe": options.timeframe,
                "asset_classes": list(profile.asset_classes),
            },
            "current_parent_variant_id": str(parent_definition.get("variant_id", "") or ""),
            "resolved_root_profile_params": self._params_from_profile_with_runtime_fields(executable_profile),
            "supported_branch_params": supported_rows,
            "supported_snapback_branch_params": supported_rows,
            "supported_mutation_params": supported_names,
            "ignored_or_not_consumed_params": [
                row for row in supported_rows if not self._param_consumed(str(row["param"]), options.base_strategy_id)
            ],
            "current_mutation_ranges": {
                str(row["param"]): row.get("safe_range", "")
                for row in supported_rows
                if str(row.get("mutable_now", "no")) == "yes"
            },
            "skipped_unsupported_params": [],
            "paper_trading_allowed": "no",
            "safety_statement": "Research-only param inspection. No paper/live approval, threshold, or exact variant enablement changed.",
        }

    def render_param_report(self, report: dict[str, Any]) -> str:
        lines = [
            str(report.get("title", "Research Profile Branch Param Report")),
            f"branch_root={report.get('branch_root', '-') or '-'}",
            f"current_parent_variant_id={report.get('current_parent_variant_id', '-') or '-'}",
            "",
            "Accepted CLI args for --research-profile-branch:",
            "arg | required | default | type | description | consumed_by",
        ]
        for row in list(report.get("accepted_cli_args", []) or []):
            lines.append(
                " | ".join(
                    [
                        str(row.get("arg", "")),
                        str(row.get("required", "")),
                        str(row.get("default", "")),
                        str(row.get("type", "")),
                        str(row.get("description", "")),
                        str(row.get("consumed_by", "")),
                    ]
                )
            )
        lines.extend(
            [
                "",
                "Supported branch params:",
                "param | current_value | source/default | consumed_by | affects_entry | affects_exit | affects_cost | mutable_now | safe_range | notes",
            ]
        )
        for row in list(report.get("supported_branch_params", report.get("supported_snapback_branch_params", [])) or []):
            lines.append(
                " | ".join(
                    [
                        str(row.get("param", "")),
                        json.dumps(row.get("current_value"), sort_keys=True, default=str),
                        str(row.get("source_default", "")),
                        str(row.get("consumed_by", "")),
                        str(row.get("affects_entry", "")),
                        str(row.get("affects_exit", "")),
                        str(row.get("affects_cost", "")),
                        str(row.get("mutable_now", "")),
                        str(row.get("safe_range", "")),
                        str(row.get("notes", "")),
                    ]
                )
            )
        lines.extend(
            [
                "",
                f"resolved_root_profile_params={json.dumps(report.get('resolved_root_profile_params', {}) or {}, sort_keys=True, default=str)}",
                f"supported_branch_params={json.dumps(report.get('supported_branch_params', []) or [], sort_keys=True, default=str)}",
                f"supported_mutation_params={json.dumps(report.get('supported_mutation_params', []) or [], sort_keys=True, default=str)}",
                f"ignored_or_not_consumed_params={json.dumps(report.get('ignored_or_not_consumed_params', []) or [], sort_keys=True, default=str)}",
                f"current_mutation_ranges={json.dumps(report.get('current_mutation_ranges', {}) or {}, sort_keys=True, default=str)}",
                f"skipped_unsupported_params={json.dumps(report.get('skipped_unsupported_params', []) or [], sort_keys=True, default=str)}",
                f"paper_trading_allowed={report.get('paper_trading_allowed', 'no') or 'no'}",
                str(report.get("safety_statement", "")),
            ]
        )
        return "\n".join(lines)

    def accepted_cli_args_summary(self) -> list[dict[str, str]]:
        return [dict(row) for row in BRANCH_CLI_ARGS]

    def _supported_param_rows(
        self,
        *,
        options: ResearchProfileBranchOptions,
        profile: Any,
        executable_profile: Any,
        parent_params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        current_values = self._params_from_profile_with_runtime_fields(executable_profile)
        safe_rows = self.research_service.safe_variable_params(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
        )
        safe_by_name = {
            str(row.get("name", "") or ""): dict(row)
            for row in safe_rows
            if str(row.get("name", "") or "")
        }
        names = sorted(
            set(safe_by_name)
            | set(current_values)
            | set(parent_params)
            | {"stop_loss_pct", "target_multiple", "holding_window_minutes"}
        )
        rows: list[dict[str, Any]] = []
        for name in names:
            consumed = self._changed_params_consumed_by_evaluator(
                base_strategy_id=profile.strategy_id,
                changed_param_names=[name],
            ).get(name, {})
            consumed_bool = bool(consumed.get("consumed"))
            safe_row = dict(safe_by_name.get(name, {}) or {})
            rows.append(
                {
                    "param": name,
                    "current_value": parent_params.get(name, current_values.get(name, safe_row.get("current"))),
                    "source_default": self._param_source_default(name=name, profile=profile),
                    "consumed_by": str(consumed.get("consumer", "")),
                    "affects_entry": "yes" if name in {
                        "max_movement_pct",
                        "min_pullback_pct",
                        "max_pullback_pct",
                        "min_discovery_score",
                        "min_trade_count",
                        "preferred_min_trade_count",
                        "min_volume_gbp",
                        "max_spread_pct",
                        "min_expected_net_move_pct",
                        "estimated_round_trip_cost_pct",
                    } else "no",
                    "affects_exit": "yes" if name in {
                        "stop_loss_pct",
                        "target_multiple",
                        "holding_window_minutes",
                    } else "no",
                    "affects_cost": "yes" if name == "estimated_round_trip_cost_pct" else "no",
                    "mutable_now": "yes" if name in safe_by_name and consumed_bool else "no",
                    "safe_range": self._safe_range_for_param(name=name, current_value=parent_params.get(name, current_values.get(name))),
                    "notes": str(safe_row.get("reason", "") or self._param_notes(name)),
                    "persisted_in_variant_params": "yes" if name in parent_params else "no",
                    "consumed_by_evaluate_candidate": "yes" if name in {
                        "max_movement_pct",
                        "min_pullback_pct",
                        "max_pullback_pct",
                        "min_discovery_score",
                        "min_trade_count",
                        "preferred_min_trade_count",
                        "min_volume_gbp",
                        "max_spread_pct",
                        "min_expected_net_move_pct",
                        "estimated_round_trip_cost_pct",
                    } else "no",
                    "consumed_by_profile_from_variant": "yes" if name in {
                        "stop_loss_pct",
                        "target_multiple",
                        "holding_window_minutes",
                    } or name in getattr(profile, "parameters", {}) else "no",
                }
            )
        return rows

    def _params_from_profile_with_runtime_fields(self, profile: Any) -> dict[str, Any]:
        params = dict(getattr(profile, "parameters", {}) or {})
        params["stop_loss_pct"] = float(getattr(profile, "stop_loss_pct", 0.0) or 0.0)
        params["target_multiple"] = float(getattr(profile, "target_multiple", 0.0) or 0.0)
        params["holding_window_minutes"] = int(getattr(profile, "holding_window_minutes", 0) or 0)
        return self._public_params(params)

    def _param_source_default(self, *, name: str, profile: Any) -> str:
        if name in {"stop_loss_pct", "target_multiple", "holding_window_minutes"}:
            return f"StrategyProfile field from {profile.strategy_id} registry profile or generated variant override"
        if name in dict(getattr(profile, "parameters", {}) or {}):
            return f"StrategyProfile.parameters from {profile.strategy_id} registry profile or generated variant metadata"
        return "persisted variant params only"

    def _param_notes(self, name: str) -> str:
        notes = {
            "max_movement_pct": "Percent-point pullback threshold; lower/more negative is stricter for snapback.",
            "min_pullback_pct": "Minimum absolute crypto pullback percent-point threshold for dip_rebound.",
            "max_pullback_pct": "Maximum absolute crypto pullback percent-point threshold for dip_rebound.",
            "min_discovery_score": "Entry-quality gate; higher is stricter.",
            "min_trade_count": "Liquidity gate; higher is stricter.",
            "preferred_min_trade_count": "Liquidity preference used by crypto pullback-style research profiles.",
            "min_volume_gbp": "Minimum derived notional volume in GBP for crypto research candidates.",
            "max_spread_pct": "Maximum observed spread percent-point value allowed by crypto research gates.",
            "min_expected_net_move_pct": "Cost-aware expected target-return floor in percent points.",
            "estimated_round_trip_cost_pct": "Cost stress input in percent points; used by expected-move gate.",
            "stop_loss_pct": "Decimal ratio stop distance used for simulated exit outcomes.",
            "target_multiple": "Reward multiple applied to stop distance for simulated target.",
            "holding_window_minutes": "Replay checkpoint/holding window.",
        }
        return notes.get(name, "")

    def _safe_range_for_param(self, *, name: str, current_value: Any) -> str:
        try:
            current = float(current_value)
        except Exception:
            current = 0.0
        ranges = {
            "max_movement_pct": "-2.00..-0.05 percent points",
            "min_pullback_pct": "0.01..5.00 percent points",
            "max_pullback_pct": "0.05..10.00 percent points",
            "min_discovery_score": f"{max(0.1, current - 2.0):.3f}..{current + 3.0:.3f}",
            "min_trade_count": "1..500",
            "preferred_min_trade_count": "1..500",
            "min_volume_gbp": "0..10000000",
            "max_spread_pct": "0.01..5.00 percent points",
            "min_expected_net_move_pct": "0.00..3.00 percent points",
            "estimated_round_trip_cost_pct": "0.00..2.00 percent points",
            "stop_loss_pct": "0.003..0.050 decimal ratio",
            "target_multiple": "0.75..5.00",
            "holding_window_minutes": "15..10080",
        }
        return ranges.get(name, "")

    def _current_parent_definition(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        selected_base = self._definition_for_base_variant(options=options)
        if selected_base:
            return selected_base
        ranked = self._ranked_rows(options)
        if ranked:
            variant_id = str(ranked[0].get("variant_id", "") or "")
            found = self._definition_for_variant(options=options, variant_id=variant_id)
            if found:
                return found
        definitions = self._definitions(options)
        baseline = next((row for row in definitions if str(row.get("generation_reason", "") or "") == "baseline_profile"), None)
        return dict(baseline or (definitions[0] if definitions else {}))

    def _param_consumed(self, name: str, base_strategy_id: str) -> bool:
        consumed = self._changed_params_consumed_by_evaluator(
            base_strategy_id=base_strategy_id,
            changed_param_names=[name],
        ).get(name, {})
        return bool(consumed.get("consumed"))

    def _persist_param_override_variant(
        self,
        *,
        options: ResearchProfileBranchOptions,
        param_report: dict[str, Any],
    ) -> dict[str, Any]:
        validated = self._validate_param_overrides(
            options=options,
            param_report=param_report,
        )
        parent = self._current_parent_definition(options)
        profile = self.research_service._resolve_profile(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
        )
        parent_params = (
            self._public_params(dict(parent.get("params_json", {}) or {}))
            if parent
            else self._params_from_profile_with_runtime_fields(profile)
        )
        params = {**parent_params, **validated}
        now = datetime.now().astimezone()
        return self.usage_ledger.ensure_strategy_variant_definition(
            variant_id=self.research_service._build_variant_id(
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
                params=params,
            ),
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
            params=params,
            created_at=now,
            created_by="research_profile_branch_override",
            generation_reason="explicit_param_override",
            parent_variant_id=str(parent.get("variant_id", "") or ""),
            evaluation_status="pending",
            notes=json.dumps(
                {
                    "profile_branch": {
                        "branch_root": self._branch_key(options),
                        "applied_param_overrides": validated,
                        "paper_trading_allowed": "no",
                        "promotion_policy_state": "unchanged",
                    }
                },
                sort_keys=True,
            ),
        )

    def _validate_param_overrides(
        self,
        *,
        options: ResearchProfileBranchOptions,
        param_report: dict[str, Any],
    ) -> dict[str, Any]:
        rows = {
            str(row.get("param", "")): row
            for row in list(
                param_report.get(
                    "supported_branch_params",
                    param_report.get("supported_snapback_branch_params", []),
                )
                or []
            )
        }
        validated: dict[str, Any] = {}
        for name, raw_value in dict(options.param_overrides).items():
            if name not in rows:
                raise ValueError(f"Unsupported branch param override: {name}")
            if str(rows[name].get("mutable_now", "no")) != "yes" or not self._param_consumed(name, options.base_strategy_id):
                raise ValueError(f"Branch param override is not consumed by this strategy: {name}")
            value = self._coerce_param_value(name=name, value=raw_value)
            self._validate_param_range(name=name, value=value)
            validated[name] = value
        return validated

    def _coerce_param_value(self, *, name: str, value: Any) -> Any:
        if name in {"min_trade_count", "preferred_min_trade_count", "holding_window_minutes"}:
            return int(value)
        return float(value)

    def _validate_param_range(self, *, name: str, value: Any) -> None:
        numeric = float(value)
        bounds = {
            "max_movement_pct": (-2.0, -0.05),
            "min_pullback_pct": (0.01, 5.0),
            "max_pullback_pct": (0.05, 10.0),
            "min_discovery_score": (0.1, 20.0),
            "min_trade_count": (1.0, 500.0),
            "preferred_min_trade_count": (1.0, 500.0),
            "min_volume_gbp": (0.0, 10_000_000.0),
            "max_spread_pct": (0.01, 5.0),
            "min_expected_net_move_pct": (0.0, 3.0),
            "estimated_round_trip_cost_pct": (0.0, 2.0),
            "stop_loss_pct": (0.003, 0.050),
            "target_multiple": (0.75, 5.0),
            "holding_window_minutes": (15.0, 10080.0),
        }
        lower, upper = bounds[name]
        if numeric < lower or numeric > upper:
            raise ValueError(f"Branch param override outside safe range: {name}={value} not in {lower}..{upper}")

    def _create_supported_follow_on_variants(
        self,
        *,
        options: ResearchProfileBranchOptions,
        parent_definition: dict[str, Any],
        failure_reasons: list[str],
        max_new_variants: int,
        param_report: dict[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        if max_new_variants <= 0:
            return {"created": [], "skipped": []}
        profile = self.research_service._resolve_profile(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
        )
        parent_params = {
            **self._params_from_profile_with_runtime_fields(profile),
            **{
                key: value
                for key, value in dict(parent_definition.get("params_json", {}) or {}).items()
                if key != _RESEARCH_METADATA_KEY
            },
        }
        if self._is_crypto_pullback_drawdown_policy_branch(
            options=options,
            failure_reasons=failure_reasons,
        ):
            specs = self._crypto_pullback_drawdown_policy_specs(parent_params=parent_params)
        else:
            specs = self.research_service._follow_on_variant_specs(
                profile=profile,
                parent_params=parent_params,
                failure_reasons=failure_reasons,
            )
        specs = self._prioritize_specs_for_failure_focus(specs=specs, failure_reasons=failure_reasons)
        supported = set(str(name) for name in list(param_report.get("supported_mutation_params", []) or []))
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        seen_hashes = {
            self.research_service._params_hash(dict(row.get("params_json", {}) or {}))
            for row in self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
            )
        }
        now = datetime.now().astimezone()
        for reason, overrides in specs:
            unsupported = [
                name for name in sorted(overrides)
                if name not in supported or not self._param_consumed(name, options.base_strategy_id)
            ]
            if unsupported:
                for name in unsupported:
                    skipped.append(
                        {
                            "generation_reason": reason,
                            "param": name,
                            "reason": "unsupported_or_not_consumed",
                        }
                    )
                continue
            if len(created) >= max_new_variants:
                break
            params = {**parent_params, **overrides}
            try:
                for key, value in overrides.items():
                    self._validate_param_range(name=key, value=value)
            except ValueError as exc:
                skipped.append(
                    {
                        "generation_reason": reason,
                        "param": ",".join(sorted(overrides)),
                        "reason": str(exc),
                    }
                )
                continue
            params_hash = self.research_service._params_hash(params)
            if params_hash in seen_hashes:
                continue
            seen_hashes.add(params_hash)
            row = self.usage_ledger.ensure_strategy_variant_definition(
                variant_id=self.research_service._build_variant_id(
                    base_strategy_id=options.base_strategy_id,
                    profile_id=options.profile_id,
                    timeframe=options.timeframe,
                    params=params,
                ),
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
                params=params,
                created_at=now,
                created_by="research_profile_branch",
                generation_reason=reason,
                parent_variant_id=str(parent_definition.get("variant_id", "") or ""),
                evaluation_status="pending",
            )
            created.append(
                {
                    "variant_id": str(row.get("variant_id", "") or ""),
                    "generation_reason": str(row.get("generation_reason", "") or ""),
                    "enabled": bool(row.get("enabled")),
                    "params_json": dict(row.get("params_json", {}) or {}),
                    "created": True,
                    "selection_reason": "supported_branch_follow_on_variant",
                }
            )
        return {"created": created, "skipped": skipped}

    def _is_crypto_pullback_drawdown_policy_branch(
        self,
        *,
        options: ResearchProfileBranchOptions,
        failure_reasons: list[str],
    ) -> bool:
        return (
            str(options.base_strategy_id or "").startswith("crypto_pullback.")
            and [str(item) for item in failure_reasons if str(item)] == ["max_drawdown_too_high"]
        )

    def _crypto_pullback_drawdown_policy_specs(
        self,
        *,
        parent_params: dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        stop_loss_pct = float(parent_params.get("stop_loss_pct", 0.01) or 0.01)
        target_multiple = float(parent_params.get("target_multiple", 2.0) or 2.0)
        holding_window_minutes = int(parent_params.get("holding_window_minutes", 60) or 60)
        tighter_stop_90 = round(max(0.003, stop_loss_pct * 0.90), 6)
        tighter_stop_80 = round(max(0.003, stop_loss_pct * 0.80), 6)
        lower_target_90 = round(max(0.75, target_multiple * 0.90), 6)
        lower_target_80 = round(max(0.75, target_multiple * 0.80), 6)
        shorter_hold_50 = max(15, holding_window_minutes // 2)
        shorter_hold_25 = max(15, holding_window_minutes // 4)
        specs: list[tuple[str, dict[str, Any]]] = [
            ("drawdown_policy_tighter_stop_090", {"stop_loss_pct": tighter_stop_90}),
            ("drawdown_policy_tighter_stop_080", {"stop_loss_pct": tighter_stop_80}),
            ("drawdown_policy_lower_target_090", {"target_multiple": lower_target_90}),
            ("drawdown_policy_lower_target_080", {"target_multiple": lower_target_80}),
        ]
        if shorter_hold_50 < holding_window_minutes:
            specs.append(("drawdown_policy_shorter_hold_050", {"holding_window_minutes": shorter_hold_50}))
        if shorter_hold_25 < shorter_hold_50:
            specs.append(("drawdown_policy_shorter_hold_025", {"holding_window_minutes": shorter_hold_25}))
        specs.extend(
            [
                (
                    "drawdown_policy_tighter_stop_lower_target",
                    {"stop_loss_pct": round(max(0.003, stop_loss_pct * 0.85), 6), "target_multiple": lower_target_90},
                ),
                (
                    "drawdown_policy_tighter_stop_shorter_hold",
                    {"stop_loss_pct": round(max(0.003, stop_loss_pct * 0.85), 6), "holding_window_minutes": shorter_hold_50},
                ),
                (
                    "drawdown_policy_lower_target_shorter_hold",
                    {"target_multiple": lower_target_90, "holding_window_minutes": shorter_hold_50},
                ),
            ]
        )
        return [
            (reason, overrides)
            for reason, overrides in specs
            if any(parent_params.get(name) != value for name, value in overrides.items())
        ]

    def _prioritize_specs_for_failure_focus(
        self,
        *,
        specs: list[tuple[str, dict[str, Any]]],
        failure_reasons: list[str],
    ) -> list[tuple[str, dict[str, Any]]]:
        if set(failure_reasons) == {"max_drawdown_too_high"}:
            return sorted(
                specs,
                key=lambda item: (
                    0 if str(item[0]).startswith("drawdown_") else 1,
                    str(item[0]),
                ),
            )
        return specs

    def _evaluate_definitions(
        self,
        *,
        options: ResearchProfileBranchOptions,
        definitions: list[dict[str, Any]],
        generation_number: int,
        deadline: float,
    ) -> list[dict[str, Any]]:
        profile = self.research_service._resolve_profile(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
        )
        scope = self.research_service._generated_candidate_full_replay_scope(
            profile=profile,
            timeframe=options.timeframe,
        )
        start_at = scope.get("start_at") if scope.get("full_replay_possible") else None
        end_at = scope.get("end_at") if scope.get("full_replay_possible") else None
        scope_symbols = list(scope.get("configured_universe_symbols", []) or [])
        max_symbols = options.max_symbols or (len(scope_symbols) if scope_symbols else None)
        baseline = self._baseline_for_finalize(options=options, definitions=definitions)
        history_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        evaluated: list[dict[str, Any]] = []
        for definition in definitions:
            if monotonic() >= deadline:
                break
            variant_id = str(definition.get("variant_id", "") or "")
            if not variant_id:
                continue
            replay_id = f"profile-branch-{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
            metrics = self.research_service._evaluate_variant(
                profile=self.research_service._profile_from_variant(profile=profile, variant=definition),
                variant=definition,
                persisted_base_strategy_id=options.base_strategy_id,
                timeframe=options.timeframe,
                replay_id=replay_id,
                start_at=start_at,
                end_at=end_at,
                runtime_deadline=deadline,
                history_cache=history_cache,
                max_symbols=max_symbols,
                skip_coverage_scan=True,
                force_full_history_replay=True,
                max_replay_timestamps=0,
                generated_replay_context={
                    "candidate_id": self._generated_candidate_id(options),
                    "full_replay_requested": "yes",
                    "full_replay_scope": scope,
                    "branch_root": self._branch_key(options),
                },
            )
            finalized = self.research_service._finalize_evaluation(
                evaluation=metrics,
                variant=definition,
                baseline=baseline,
            )
            raw = dict(finalized.get("raw", {}) or {})
            diagnostics = dict(raw.get("diagnostics", {}) or {})
            diagnostics["profile_branch"] = {
                "branch_root": self._branch_key(options),
                "generation_number": generation_number,
                "parent_variant_id": str(definition.get("parent_variant_id", "") or ""),
                "paper_trading_allowed": "no",
                "promotion_policy_state": "unchanged",
            }
            raw["diagnostics"] = diagnostics
            finalized["raw"] = raw
            persisted = self.research_service._persist_evaluation(evaluation=finalized)
            evaluated.append(persisted)
            self._merge_definition_notes(
                variant_id=variant_id,
                notes={
                    "profile_branch": {
                        "branch_root": self._branch_key(options),
                        "generation_number": generation_number,
                        "parent_variant_id": str(definition.get("parent_variant_id", "") or ""),
                        "evaluated_at": str(persisted.get("evaluated_at", "") or ""),
                        "paper_trading_allowed": "no",
                    }
                },
            )
        return evaluated

    def _baseline_for_finalize(
        self,
        *,
        options: ResearchProfileBranchOptions,
        definitions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        ranked = self._ranked_rows(options)
        if ranked:
            best = dict(ranked[0])
            return {
                "variant_id": str(best.get("variant_id", "") or ""),
                "net_return_after_costs": float(best.get("net_return_after_costs", 0.0) or 0.0),
                "win_rate": float(best.get("win_rate", 0.0) or 0.0),
            }
        first = definitions[0] if definitions else {}
        return {
            "variant_id": str(first.get("variant_id", "") or "branch-root"),
            "net_return_after_costs": 0.0,
            "win_rate": 0.0,
        }

    def _pending_definitions(self, options: ResearchProfileBranchOptions) -> list[dict[str, Any]]:
        evaluations = self._latest_by_variant(options)
        rows = []
        for row in self._definitions(options):
            variant_id = str(row.get("variant_id", "") or "")
            if not variant_id:
                continue
            latest = evaluations.get(variant_id)
            if latest and not self._needs_replay(latest):
                continue
            rows.append(row)
        return sorted(
            rows,
            key=lambda item: (
                self._generation_number(item),
                str(item.get("created_at", "") or ""),
                str(item.get("variant_id", "") or ""),
            ),
        )

    def _ranked_rows(self, options: ResearchProfileBranchOptions) -> list[dict[str, Any]]:
        definitions = {str(row.get("variant_id", "") or ""): row for row in self._definitions(options)}
        stability_by_variant = self._latest_all_symbol_stability_by_variant(options)
        ranked: list[dict[str, Any]] = []
        for variant_id, evaluation in self._latest_by_variant(options).items():
            definition = definitions.get(variant_id, {})
            if self._is_diagnostic_evaluation(evaluation=evaluation, definition=definition):
                continue
            row = self._rank_row(
                definition=definition,
                evaluation=evaluation,
                definitions_by_variant=definitions,
                stability_evaluation=stability_by_variant.get(variant_id, {}),
            )
            ranked.append(row)
        ranked.sort(key=self._ranking_key)
        for index, row in enumerate(ranked, start=1):
            row["rank"] = index
        return ranked

    def _rank_row(
        self,
        *,
        definition: dict[str, Any],
        evaluation: dict[str, Any],
        definitions_by_variant: dict[str, dict[str, Any]],
        stability_evaluation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sample_size = int(evaluation.get("sample_size", 0) or 0)
        net_return = float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
        win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
        drawdown = evaluation.get("drawdown")
        drawdown_gate_gap = self._drawdown_gate_gap(drawdown=drawdown, net_return=net_return)
        drawdown_to_abs_net_return = self._drawdown_to_abs_net_return(
            drawdown=drawdown,
            net_return=net_return,
        )
        target_hits = int(evaluation.get("target_hit_count", 0) or 0)
        stop_hits = int(evaluation.get("stop_hit_count", 0) or 0)
        time_exits = int(evaluation.get("time_exit_count", 0) or 0)
        diagnostics = self._evaluation_diagnostics(evaluation)
        raw = self._evaluation_raw(evaluation)
        stability_raw = self._evaluation_raw(stability_evaluation or {})
        if not stability_raw:
            stability_raw = raw
        stability = self._all_symbol_stability_fields(
            evaluation=stability_evaluation or evaluation,
            raw=stability_raw,
            drawdown_gate_gap=drawdown_gate_gap,
        )
        symbols = self._symbols_with_decisions(evaluation)
        failure_reasons = self.research_service.explain_variant_failure(evaluation)
        gate_passed = not failure_reasons or failure_reasons == ["failed_unknown_reason"] and bool(evaluation.get("beats_thresholds"))
        if failure_reasons == ["failed_unknown_reason"] and gate_passed:
            failure_reasons = []
        total_exits = max(1, target_hits + stop_hits + time_exits)
        stop_hit_rate = stop_hits / total_exits
        time_exit_rate = time_exits / total_exits
        target_hit_rate = target_hits / total_exits
        profit_factor = self._profit_factor(evaluation)
        concentration = (max(0, sample_size - len(symbols)) / max(1, sample_size)) if sample_size else 1.0
        score = self._score(
            sample_size=sample_size,
            net_return=net_return,
            win_rate=win_rate,
            drawdown=drawdown,
            gate_passed=gate_passed,
            stop_hit_rate=stop_hit_rate,
            time_exit_rate=time_exit_rate,
            concentration=concentration,
        )
        next_action = "paper_candidate_requires_manual_approval" if gate_passed else "generate_child_mutations"
        if self._needs_replay(evaluation):
            next_action = "replay_full_available_history"
        param_diagnostics = self._param_diagnostics(
            definition=definition,
            definitions_by_variant=definitions_by_variant,
        )
        return {
            "variant_id": str(evaluation.get("variant_id", "") or definition.get("variant_id", "") or ""),
            "parent_variant_id": str(definition.get("parent_variant_id", "") or ""),
            "enabled": bool(definition.get("enabled")),
            "generation_number": self._generation_number(definition, evaluation=evaluation),
            "base_strategy_id": str(evaluation.get("base_strategy_id", "") or definition.get("base_strategy_id", "") or ""),
            "profile_id": str(evaluation.get("profile_id", "") or definition.get("profile_id", "") or ""),
            "timeframe": str(evaluation.get("timeframe", "") or definition.get("timeframe", "") or ""),
            "sample_size": sample_size,
            "net_return_after_costs": net_return,
            "win_rate": win_rate,
            "max_drawdown": drawdown,
            "drawdown_gate_gap": drawdown_gate_gap,
            "drawdown_to_abs_net_return": drawdown_to_abs_net_return,
            "score": score,
            "promotion_gate_passed": gate_passed,
            "failed_promotion_gate_reasons": failure_reasons,
            "symbols_with_decisions": symbols,
            **stability,
            "target_hit_rate": target_hit_rate,
            "stop_hit_rate": stop_hit_rate,
            "time_exit_rate": time_exit_rate,
            "profit_factor": profit_factor,
            "params_hash": str(diagnostics.get("params_hash", "") or ""),
            "decision_set_hash": str(diagnostics.get("decision_set_hash", "") or ""),
            "generated_signal_count": int(diagnostics.get("generated_signal_count", 0) or 0),
            "generated_proposal_count": int(diagnostics.get("generated_proposal_count", 0) or 0),
            "usable_decision_count": int(diagnostics.get("usable_decision_count", 0) or 0),
            **param_diagnostics,
            "created_at": definition.get("created_at"),
            "evaluated_at": evaluation.get("evaluated_at"),
            "next_action": next_action,
        }

    def _ranking_key(self, row: dict[str, Any]) -> tuple[Any, ...]:
        win_rate = float(row.get("win_rate", 0.0) or 0.0)
        drawdown = row.get("max_drawdown")
        net_return = float(row.get("net_return_after_costs", 0.0) or 0.0)
        acceptable_drawdown = drawdown is None or float(drawdown or 0.0) <= max(0.0, abs(net_return))
        return (
            0 if bool(row.get("promotion_gate_passed")) else 1,
            0 if net_return >= 0.10 else 1,
            abs(max(0.55, win_rate) - win_rate),
            0 if acceptable_drawdown else 1,
            -float(row.get("score", 0.0) or 0.0),
            -int(row.get("sample_size", 0) or 0),
            float(row.get("stop_hit_rate", 1.0) or 1.0) + float(row.get("time_exit_rate", 1.0) or 1.0),
            -len(list(row.get("symbols_with_decisions", []) or [])),
            str(row.get("variant_id", "") or ""),
        )

    def _parent_branches_for_generation(
        self,
        ranked: list[dict[str, Any]],
        *,
        active_row: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        best_score = self._best_score_row(ranked)
        if not best_score:
            return []
        branches: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_branch(role: str, row: dict[str, Any]) -> None:
            variant_id = str(row.get("variant_id", "") or "")
            if not variant_id or variant_id in seen:
                return
            seen.add(variant_id)
            branches.append({"role": role, "row": row})

        add_branch("best_score", best_score)
        active = dict(active_row or best_score)
        if self._has_only_drawdown_failure(active):
            closest = self._closest_to_drawdown_pass_row(ranked)
            best_gap = best_score.get("drawdown_gate_gap")
            closest_gap = closest.get("drawdown_gate_gap") if closest else None
            if closest and closest_gap is not None and best_gap is not None and float(closest_gap) < float(best_gap):
                add_branch("best_drawdown_gap", closest)
        for row in ranked:
            add_branch("next_ranked_candidate", row)
        return branches

    def _best_score_row(self, ranked: list[dict[str, Any]]) -> dict[str, Any]:
        if not ranked:
            return {}
        return dict(
            min(
                ranked,
                key=lambda row: (
                    -float(row.get("score", 0.0) or 0.0),
                    -int(row.get("sample_size", 0) or 0),
                    str(row.get("variant_id", "") or ""),
                ),
            )
        )

    def _closest_to_drawdown_pass_row(self, ranked: list[dict[str, Any]]) -> dict[str, Any]:
        candidates = [
            row for row in ranked
            if self._has_only_drawdown_failure(row) and row.get("drawdown_gate_gap") is not None
        ]
        if not candidates:
            return {}
        return dict(
            min(
                candidates,
                key=lambda row: (
                    float(row.get("drawdown_gate_gap", 0.0) or 0.0),
                    -float(row.get("score", 0.0) or 0.0),
                    str(row.get("variant_id", "") or ""),
                ),
            )
        )

    def _has_only_drawdown_failure(self, row: dict[str, Any]) -> bool:
        return [str(item) for item in list(row.get("failed_promotion_gate_reasons", []) or []) if str(item)] == [
            "max_drawdown_too_high"
        ]

    def _drawdown_gate_gap(self, *, drawdown: Any, net_return: float) -> float | None:
        if drawdown is None:
            return None
        return round(float(drawdown or 0.0) - abs(float(net_return or 0.0)), 6)

    def _drawdown_to_abs_net_return(self, *, drawdown: Any, net_return: float) -> float | None:
        if drawdown is None or abs(float(net_return or 0.0)) <= 0.0:
            return None
        return round(float(drawdown or 0.0) / abs(float(net_return or 0.0)), 6)

    def _all_symbol_stability_fields(
        self,
        *,
        evaluation: dict[str, Any],
        raw: dict[str, Any],
        drawdown_gate_gap: float | None,
    ) -> dict[str, Any]:
        aggregate = dict(raw.get("aggregate_summary", {}) or {})
        per_symbol_rows = list(raw.get("per_symbol_rows", []) or [])
        symbols_profitable = list(raw.get("symbols_profitable", []) or [])
        symbols_tested = list(raw.get("symbols_tested", []) or evaluation.get("symbols_tested", []) or [])
        if not symbols_profitable and per_symbol_rows:
            symbols_profitable = [
                str(row.get("symbol", "") or "")
                for row in per_symbol_rows
                if float(row.get("net_return_after_costs", 0.0) or 0.0) > 0.0
            ]
        concentration = dict(raw.get("concentration_risk", {}) or {})
        verdict = str(raw.get("overall_verdict", "") or raw.get("stability_verdict", "") or "")
        drawdown_policy_pass = drawdown_gate_gap is not None and float(drawdown_gate_gap) <= 0.0
        return {
            "aggregate_sample_size": int(aggregate.get("sample_size", evaluation.get("sample_size", 0)) or 0),
            "aggregate_net_return_after_costs": float(
                aggregate.get("net_return_after_costs", evaluation.get("net_return_after_costs", 0.0)) or 0.0
            ),
            "aggregate_win_rate": float(aggregate.get("win_rate", evaluation.get("win_rate", 0.0)) or 0.0),
            "aggregate_drawdown": aggregate.get("drawdown", evaluation.get("drawdown")),
            "symbols_profitable_count": len(symbols_profitable) if (symbols_profitable or per_symbol_rows) else None,
            "symbols_tested_count": len(symbols_tested) if symbols_tested else None,
            "concentration_status": str(concentration.get("status", "") or ""),
            "stable_across_symbols": "yes" if verdict == "stable_across_symbols" else ("no" if verdict else "unknown"),
            "overall_verdict": verdict,
            "drawdown_policy_pass": "yes" if drawdown_policy_pass else "no",
            "per_symbol_degradation": self._per_symbol_degradation(per_symbol_rows),
        }

    def _per_symbol_degradation(self, per_symbol_rows: list[Any]) -> list[dict[str, Any]]:
        degraded: list[dict[str, Any]] = []
        for raw_row in per_symbol_rows:
            row = dict(raw_row or {})
            symbol = str(row.get("symbol", "") or "")
            verdict = str(row.get("stability_verdict", "") or "")
            net = float(row.get("net_return_after_costs", 0.0) or 0.0)
            comparison = dict(row.get("narrow_vs_wide_comparison", {}) or {})
            degraded_flag = (
                net <= 0.0
                or verdict in {"symbol_unstable", "symbol_not_promising", "no_usable_subset_data"}
                or str(comparison.get("net_return_degraded", "") or "") == "yes"
            )
            if not symbol or not degraded_flag:
                continue
            degraded.append(
                {
                    "symbol": symbol,
                    "sample_size": int(row.get("sample_size", 0) or 0),
                    "net_return_after_costs": round(net, 6),
                    "stability_verdict": verdict or "unknown",
                }
            )
        return degraded

    def _score(
        self,
        *,
        sample_size: int,
        net_return: float,
        win_rate: float,
        drawdown: Any,
        gate_passed: bool,
        stop_hit_rate: float,
        time_exit_rate: float,
        concentration: float,
    ) -> float:
        drawdown_penalty = float(drawdown or 0.0) * 0.25 if drawdown is not None else 0.0
        sample_bonus = min(0.25, sample_size / 10_000.0)
        return round(
            (1.0 if gate_passed else 0.0)
            + float(net_return)
            + (float(win_rate) - 0.50)
            + sample_bonus
            - drawdown_penalty
            - (float(stop_hit_rate) * 0.10)
            - (float(time_exit_rate) * 0.05)
            - (float(concentration) * 0.05),
            6,
        )

    def _param_diagnostics(
        self,
        *,
        definition: dict[str, Any],
        definitions_by_variant: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        params = self._public_params(dict(definition.get("params_json", {}) or {}))
        parent_variant_id = str(definition.get("parent_variant_id", "") or "")
        parent_definition = definitions_by_variant.get(parent_variant_id, {})
        parent_params = self._public_params(dict(parent_definition.get("params_json", {}) or {}))
        changed_params = self._changed_params(parent_params=parent_params, params=params)
        consumed = self._changed_params_consumed_by_evaluator(
            base_strategy_id=str(definition.get("base_strategy_id", "") or ""),
            changed_param_names=sorted(changed_params),
        )
        return {
            "params_json": params,
            "parent_params_json": parent_params,
            "changed_params": changed_params,
            "changed_params_consumed_by_evaluator": consumed,
        }

    def _public_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in params.items()
            if key != _RESEARCH_METADATA_KEY
        }

    def _changed_params(
        self,
        *,
        parent_params: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        if not parent_params:
            return {}
        changed: dict[str, dict[str, Any]] = {}
        for key in sorted(set(parent_params) | set(params)):
            before = parent_params.get(key)
            after = params.get(key)
            if before == after:
                continue
            changed[key] = {"parent": before, "child": after}
        return changed

    def _changed_params_consumed_by_evaluator(
        self,
        *,
        base_strategy_id: str,
        changed_param_names: list[str],
    ) -> dict[str, dict[str, Any]]:
        consumers = self._evaluator_param_consumers(base_strategy_id)
        fallback = f"not_consumed_by_{base_strategy_id}_branch_evaluator"
        return {
            name: {
                "consumed": name in consumers,
                "consumer": consumers.get(name, fallback),
            }
            for name in changed_param_names
        }

    def _evaluator_param_consumers(self, base_strategy_id: str) -> dict[str, str]:
        if base_strategy_id == "mean_reversion.snapback":
            return {
                "max_movement_pct": "MeanReversionStrategy.evaluate_candidate movement gate",
                "min_discovery_score": "MeanReversionStrategy.evaluate_candidate discovery gate",
                "min_trade_count": "MeanReversionStrategy.evaluate_candidate liquidity gate",
                "min_expected_net_move_pct": "MeanReversionStrategy.evaluate_candidate expected-move gate",
                "estimated_round_trip_cost_pct": "MeanReversionStrategy.evaluate_candidate expected-move gate",
                "stop_loss_pct": "StrategyVariantResearchService._profile_from_variant -> build_signal stop and replay exits",
                "target_multiple": "StrategyVariantResearchService._profile_from_variant -> build_signal target and replay exits",
                "holding_window_minutes": "StrategyVariantResearchService._profile_from_variant -> replay checkpoint window",
                "min_signal_score": "StrategyProfile.min_signal_score signal-score gate when carried by a generated profile",
            }
        if base_strategy_id == "crypto_research.dip_rebound":
            return {
                "min_pullback_pct": "CryptoResearchStrategy._evaluate_dip_rebound pullback_below_min gate",
                "max_pullback_pct": "CryptoResearchStrategy._evaluate_dip_rebound pullback_above_max gate",
                "min_discovery_score": "CryptoResearchStrategy._crypto_common_inputs discovery gate",
                "min_trade_count": "CryptoResearchStrategy._crypto_common_inputs trade-count gate",
                "min_volume_gbp": "CryptoResearchStrategy._crypto_common_inputs volume GBP gate",
                "max_spread_pct": "CryptoResearchStrategy._crypto_common_inputs spread gate",
                "stop_loss_pct": "StrategyVariantResearchService._profile_from_variant -> build_signal stop and replay exits",
                "target_multiple": "StrategyVariantResearchService._profile_from_variant -> build_signal target and replay exits",
                "holding_window_minutes": "StrategyVariantResearchService._profile_from_variant -> replay checkpoint window",
                "min_signal_score": "StrategyProfile.min_signal_score signal-score gate when carried by a generated profile",
            }
        if str(base_strategy_id or "").startswith("crypto_pullback."):
            return {
                "min_pullback_pct": "CryptoPullbackStrategy.evaluate_candidate pullback_below_min gate",
                "max_pullback_pct": "CryptoPullbackStrategy.evaluate_candidate pullback_above_max gate",
                "min_discovery_score": "CryptoPullbackStrategy.evaluate_candidate discovery gate",
                "preferred_min_trade_count": "CryptoPullbackStrategy.evaluate_candidate signal-score trade-count bonus",
                "preferred_min_volume_gbp": "CryptoPullbackStrategy.evaluate_candidate signal-score volume bonus",
                "max_spread_pct": "CryptoPullbackStrategy.evaluate_candidate signal-score spread bonus",
                "stop_loss_pct": "StrategyVariantResearchService._profile_from_variant -> build_signal stop and replay exits",
                "target_multiple": "StrategyVariantResearchService._profile_from_variant -> build_signal target and replay exits",
                "holding_window_minutes": "StrategyVariantResearchService._profile_from_variant -> replay checkpoint window",
                "min_signal_score": "StrategyProfile.min_signal_score signal-score gate when carried by a generated profile",
            }
        return {}

    def _improved(
        self,
        *,
        parent: dict[str, Any],
        child: dict[str, Any],
        options: ResearchProfileBranchOptions,
    ) -> bool:
        if not parent:
            return True
        return (
            float(child.get("score", 0.0) or 0.0) >= float(parent.get("score", 0.0) or 0.0) + options.min_improvement_score
            and float(child.get("net_return_after_costs", 0.0) or 0.0)
            >= float(parent.get("net_return_after_costs", 0.0) or 0.0) + options.min_net_return_improvement
            and float(child.get("win_rate", 0.0) or 0.0)
            >= float(parent.get("win_rate", 0.0) or 0.0) + options.min_win_rate_improvement
        )

    def _root_status(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        definitions = self._definitions(options)
        if definitions:
            if options.base_variant_id and not self._definition_for_base_variant(options=options):
                return {
                    "accepted": False,
                    "reason": f"base_variant_not_found:{options.base_variant_id}",
                    "definition_count": len(definitions),
                }
            latest = list(self._latest_by_variant(options).values())
            near_miss = any(self._evaluation_is_near_miss(row) for row in latest)
            return {
                "accepted": True,
                "reason": "near_miss_research_candidate" if near_miss else "persisted_branch_root",
                "definition_count": len(definitions),
            }
        try:
            self.research_service._resolve_profile(
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
            )
        except Exception as exc:
            return {
                "accepted": False,
                "reason": f"unsupported_branch_root:{type(exc).__name__}",
                "definition_count": 0,
            }
        return {"accepted": True, "reason": "registry_profile_root", "definition_count": 0}

    def _evaluation_is_near_miss(self, row: dict[str, Any]) -> bool:
        return (
            int(row.get("sample_size", 0) or 0) >= _NEAR_MISS_MIN_SAMPLE_SIZE
            and float(row.get("net_return_after_costs", 0.0) or 0.0) >= _NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS
            and float(row.get("win_rate", 0.0) or 0.0) >= _NEAR_MISS_MIN_WIN_RATE
            and str(self._coverage(row).get("full_available_history_used", "") or "") == "yes"
        )

    def _needs_replay(self, row: dict[str, Any]) -> bool:
        coverage = self._coverage(row)
        if not coverage:
            return True
        if str(coverage.get("full_available_history_used", "") or "") != "yes":
            return True
        return False

    def _coverage(self, row: dict[str, Any]) -> dict[str, Any]:
        raw = dict(row.get("raw_json", {}) or row.get("raw", {}) or {})
        diagnostics = dict(raw.get("diagnostics", {}) or {})
        return dict(diagnostics.get("replay_coverage", {}) or {})

    def _definitions(self, options: ResearchProfileBranchOptions) -> list[dict[str, Any]]:
        return list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
            )
        )

    def _latest_by_variant(self, options: ResearchProfileBranchOptions) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        rows = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
            limit=1000,
        )
        for row in rows:
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id and variant_id not in latest:
                latest[variant_id] = row
        return latest

    def _latest_all_symbol_stability_by_variant(self, options: ResearchProfileBranchOptions) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        rows = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
            limit=1000,
        )
        for row in rows:
            variant_id = str(row.get("variant_id", "") or "")
            raw = self._evaluation_raw(row)
            if (
                variant_id
                and variant_id not in latest
                and str(raw.get("report_type", "") or "") == "symbol_subset_stability_all_symbols"
                and bool(raw.get("wider_period", False))
            ):
                latest[variant_id] = row
        return latest

    def _is_diagnostic_evaluation(
        self,
        *,
        evaluation: dict[str, Any],
        definition: dict[str, Any],
    ) -> bool:
        raw = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        variant_id = str(evaluation.get("variant_id", "") or "")
        dataset_id = str(evaluation.get("dataset_id", "") or "")
        report_type = str(raw.get("report_type", "") or "")
        return (
            variant_id.startswith("precompute-")
            or dataset_id == "replay_dataset_preparation_summary"
            or report_type == "replay_dataset_preparation"
            or str(raw.get("prep_action", "") or "") == "precompute_bounded_dip_rebound_15Min_outcomes"
        )

    def _diagnostic_evaluations(self, options: ResearchProfileBranchOptions) -> list[dict[str, Any]]:
        definitions = {str(row.get("variant_id", "") or ""): row for row in self._definitions(options)}
        rows = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=options.base_strategy_id,
            profile_id=options.profile_id,
            timeframe=options.timeframe,
            limit=1000,
        )
        return [
            row for row in rows
            if self._is_diagnostic_evaluation(
                evaluation=row,
                definition=definitions.get(str(row.get("variant_id", "") or ""), {}),
            )
        ]

    def _definition_for_variant(self, *, options: ResearchProfileBranchOptions, variant_id: str) -> dict[str, Any]:
        for row in self._definitions(options):
            if str(row.get("variant_id", "") or "") == variant_id:
                return row
        return {}

    def _definition_for_base_variant(self, *, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        requested = str(options.base_variant_id or "").strip()
        if not requested:
            return {}
        for row in self._definitions(options):
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id == requested or variant_id.endswith(requested):
                return row
        return {}

    def _selected_base_ranked_row(
        self,
        *,
        options: ResearchProfileBranchOptions,
        ranked: list[dict[str, Any]],
    ) -> dict[str, Any]:
        requested = str(options.base_variant_id or "").strip()
        if not requested:
            return {}
        for row in ranked:
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id == requested or variant_id.endswith(requested):
                return dict(row)
        return {}

    def _generated_candidate_id(self, options: ResearchProfileBranchOptions) -> str:
        for row in self._definitions(options):
            metadata = dict(dict(row.get("params_json", {}) or {}).get(_RESEARCH_METADATA_KEY, {}) or {})
            if metadata:
                return str(metadata.get("candidate_id", "") or row.get("variant_id", "") or "")
        return ""

    def _generation_number(self, definition: dict[str, Any], *, evaluation: dict[str, Any] | None = None) -> int:
        notes = self._notes_payload(definition.get("notes"))
        branch = dict(notes.get("profile_branch", {}) or {})
        if "generation_number" in branch:
            return int(branch.get("generation_number", 0) or 0)
        raw = dict((evaluation or {}).get("raw_json", {}) or (evaluation or {}).get("raw", {}) or {})
        diagnostics = dict(raw.get("diagnostics", {}) or {})
        branch = dict(diagnostics.get("profile_branch", {}) or {})
        if "generation_number" in branch:
            return int(branch.get("generation_number", 0) or 0)
        return 0 if str(definition.get("generation_reason", "") or "") == "baseline_profile" else 1

    def _next_generation_number(self, options: ResearchProfileBranchOptions) -> int:
        existing = [self._generation_number(row) for row in self._definitions(options)]
        return max(existing or [0]) + 1

    def _merge_definition_notes(self, *, variant_id: str, notes: dict[str, Any]) -> None:
        row = next((item for item in self.usage_ledger.list_strategy_variant_definitions() if str(item.get("variant_id", "") or "") == variant_id), {})
        existing = self._notes_payload(row.get("notes"))
        merged = {**existing, **notes}
        self.usage_ledger.update_strategy_variant_definition_status(
            variant_id=variant_id,
            evaluation_status=str(row.get("evaluation_status", "") or "evaluated"),
            latest_evaluation_at=row.get("latest_evaluation_at") if isinstance(row.get("latest_evaluation_at"), datetime) else None,
            notes=json.dumps(merged, sort_keys=True, default=str),
        )

    def _notes_payload(self, raw_notes: Any) -> dict[str, Any]:
        try:
            payload = json.loads(str(raw_notes or ""))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _symbols_with_decisions(self, evaluation: dict[str, Any]) -> list[str]:
        diagnostics = self._evaluation_diagnostics(evaluation)
        return list(diagnostics.get("symbols_with_decisions", []) or evaluation.get("symbols_tested", []) or [])

    def _evaluation_diagnostics(self, evaluation: dict[str, Any]) -> dict[str, Any]:
        raw = self._evaluation_raw(evaluation)
        return dict(raw.get("diagnostics", {}) or {})

    def _evaluation_raw(self, evaluation: dict[str, Any]) -> dict[str, Any]:
        raw = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        return raw

    def _profit_factor(self, evaluation: dict[str, Any]) -> float | None:
        raw = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        average_winner = float(evaluation.get("average_winner", raw.get("average_winner", 0.0)) or 0.0)
        average_loser = abs(float(evaluation.get("average_loser", raw.get("average_loser", 0.0)) or 0.0))
        win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
        if average_loser <= 0:
            return None
        return round((average_winner * win_rate) / (average_loser * max(0.000001, 1.0 - win_rate)), 6)

    def _paper_execution_available(self, options: ResearchProfileBranchOptions) -> str:
        return "yes" if any(bool(row.get("enabled")) for row in self._definitions(options)) else "no"

    def _drawdown_reduction_conclusion(self, ranked: list[dict[str, Any]]) -> dict[str, Any]:
        candidates = []
        for row in ranked:
            stable = str(row.get("stable_across_symbols", "") or "") == "yes"
            drawdown_pass = str(row.get("drawdown_policy_pass", "") or "") == "yes"
            concentration_ok = str(row.get("concentration_status", "") or "") in {
                "not_concentrated",
                "no",
                "",
            }
            sample_ok = int(row.get("sample_size", 0) or 0) >= int(getattr(self.config, "research_min_proposals", 1000) or 1000)
            net_ok = float(row.get("net_return_after_costs", 0.0) or 0.0) >= float(
                getattr(self.config, "research_min_net_return_pct", 0.10) or 0.10
            )
            win_ok = float(row.get("win_rate", 0.0) or 0.0) >= float(
                getattr(self.config, "research_min_net_win_rate", 0.55) or 0.55
            )
            if stable and drawdown_pass and concentration_ok and sample_ok and net_ok and win_ok:
                candidates.append(row)
        if candidates:
            best = self._best_score_row(candidates)
            return {
                "realistic_paper_candidate": "yes",
                "variant_id": str(best.get("variant_id", "") or ""),
                "reason": "all_symbol_stability_and_drawdown_policy_passed_research_only_manual_review_required",
                "paper_trading_allowed": "no",
            }
        best_gap = self._closest_to_drawdown_pass_row(ranked)
        if best_gap:
            return {
                "realistic_paper_candidate": "no",
                "variant_id": str(best_gap.get("variant_id", "") or ""),
                "reason": "closest_variant_still_fails_drawdown_policy",
                "drawdown_gate_gap": best_gap.get("drawdown_gate_gap"),
                "paper_trading_allowed": "no",
            }
        return {
            "realistic_paper_candidate": "no",
            "reason": "no_variant_passed_all_symbol_stability_and_drawdown_policy",
            "paper_trading_allowed": "no",
        }

    def _best_child_comparison(
        self,
        *,
        parent: dict[str, Any],
        child: dict[str, Any],
        options: ResearchProfileBranchOptions,
    ) -> dict[str, Any]:
        return {
            "parent_variant_id": str(parent.get("variant_id", "") or ""),
            "best_child_variant_id": str(child.get("variant_id", "") or ""),
            "score_delta": round(float(child.get("score", 0.0) or 0.0) - float(parent.get("score", 0.0) or 0.0), 6) if parent and child else 0.0,
            "net_return_delta": round(float(child.get("net_return_after_costs", 0.0) or 0.0) - float(parent.get("net_return_after_costs", 0.0) or 0.0), 6) if parent and child else 0.0,
            "win_rate_delta": round(float(child.get("win_rate", 0.0) or 0.0) - float(parent.get("win_rate", 0.0) or 0.0), 6) if parent and child else 0.0,
            "improved_enough": self._improved(parent=parent, child=child, options=options) if parent and child else False,
        }

    def _active_failure_focus(self, row: dict[str, Any]) -> str:
        reasons = [str(item) for item in list(row.get("failed_promotion_gate_reasons", []) or []) if str(item)]
        if reasons == ["max_drawdown_too_high"]:
            return "max_drawdown_too_high"
        return ",".join(reasons) or "-"

    def _mutation_strategy_used(self, row: dict[str, Any]) -> str:
        if self._active_failure_focus(row) == "max_drawdown_too_high":
            return "drawdown_focused_existing_params_only"
        if row:
            return "failure_reason_focused_existing_params_only"
        return "-"

    def _branch_replay_scope(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        try:
            profile = self.research_service._resolve_profile(
                base_strategy_id=options.base_strategy_id,
                profile_id=options.profile_id,
                timeframe=options.timeframe,
            )
            scope = self.research_service._generated_candidate_full_replay_scope(
                profile=profile,
                timeframe=options.timeframe,
            )
        except Exception as exc:
            return {
                "scope_status": "unavailable",
                "reason": f"scope_resolution_failed:{type(exc).__name__}",
            }
        configured_symbols = list(scope.get("configured_universe_symbols", []) or [])
        requested_max_symbols = (
            int(options.max_symbols)
            if options.max_symbols is not None
            else (len(configured_symbols) if configured_symbols else None)
        )
        full_possible = bool(scope.get("full_replay_possible"))
        capped = (
            requested_max_symbols is not None
            and configured_symbols
            and requested_max_symbols < len(configured_symbols)
        )
        if not full_possible:
            scope_status = "coverage_unproven"
            reason = str(scope.get("reason", "") or "full_replay_scope_not_available")
        elif capped:
            scope_status = "symbol_cap_applied"
            reason = "operator_max_symbols_cap_is_smaller_than_configured_universe"
        else:
            scope_status = "full_configured_universe"
            reason = str(scope.get("reason", "") or "full_configured_universe_available")
        return {
            "scope_status": scope_status,
            "reason": reason,
            "asset_class": str(scope.get("asset_class", "") or ""),
            "timeframe": options.timeframe,
            "configured_universe_symbols_count": len(configured_symbols),
            "configured_universe_symbols": configured_symbols,
            "max_symbols_requested": requested_max_symbols,
            "full_replay_possible": "yes" if full_possible else "no",
            "available_coverage": dict(scope.get("available_coverage", {}) or {}),
            "start_at": scope.get("start_at").isoformat() if isinstance(scope.get("start_at"), datetime) else "",
            "end_at": scope.get("end_at").isoformat() if isinstance(scope.get("end_at"), datetime) else "",
        }

    def _precompute_diagnostics(self, options: ResearchProfileBranchOptions) -> dict[str, Any]:
        diagnostics = self._diagnostic_evaluations(options)
        if not diagnostics:
            return {
                "latest_precompute_found": "no",
                "diagnostic_rank_eligible": "no",
                "reason": "no_precompute_diagnostic_rows_for_branch_root",
            }
        latest = dict(diagnostics[0])
        raw = dict(latest.get("raw_json", {}) or latest.get("raw", {}) or {})
        usable_symbols = list(raw.get("usable_symbols", []) or latest.get("symbols_tested", []) or [])
        symbols_processed = int(raw.get("symbols_processed", len(usable_symbols)) or 0)
        return {
            "latest_precompute_found": "yes",
            "variant_id": str(latest.get("variant_id", "") or ""),
            "dataset_id": str(latest.get("dataset_id", "") or ""),
            "evaluated_at": str(latest.get("evaluated_at", "") or ""),
            "symbols_processed": symbols_processed,
            "usable_symbols": usable_symbols,
            "bars_read": int(raw.get("bars_read", 0) or 0),
            "outcomes_generated": int(raw.get("outcomes_generated", latest.get("sample_size", 0)) or 0),
            "runtime_status": str(raw.get("runtime_status", "") or ""),
            "cache_status": str(raw.get("cache_status", "") or ""),
            "diagnostic_rank_eligible": "no",
            "reason": (
                "precompute rows are replay_dataset_preparation diagnostics; they are excluded from "
                "current_best ranking and promotion-style best-variant selection"
            ),
        }

    def _persist_latest_report(self, report: dict[str, Any]) -> None:
        if str(getattr(self.usage_ledger, "backend", "") or "") != "postgres":
            return
        try:
            DEFAULT_BRANCH_REPORT_DIR.mkdir(parents=True, exist_ok=True)
            branch_root = str(report.get("branch_root", "") or "")
            digest = sha1(branch_root.encode("utf-8")).hexdigest()[:12] if branch_root else "unknown"
            payload = json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
            latest_path = DEFAULT_BRANCH_REPORT_DIR / "latest.json"
            branch_path = DEFAULT_BRANCH_REPORT_DIR / f"latest-{digest}.json"
            for path in (latest_path, branch_path):
                tmp_path = Path(str(path) + ".tmp")
                tmp_path.write_text(payload, encoding="utf-8")
                tmp_path.replace(path)
        except Exception:
            return

    def _next_recommended_command(self, *, options: ResearchProfileBranchOptions, stop_reason: str) -> str:
        if stop_reason == "promotion_gate_passed":
            return (
                ".venv-mac/bin/python main.py --promotion-evaluate "
                f"--strategy-id {options.base_strategy_id} --profile-id {options.profile_id}"
            )
        if stop_reason in {"max_runtime_minutes_reached", "patience_generations_without_improvement", "max_generations_reached"}:
            return (
                ".venv-mac/bin/python main.py --research-profile-branch "
                f"--base-strategy {options.base_strategy_id} --profile-id {options.profile_id} "
                f"--timeframe {options.timeframe}"
            )
        return ".venv-mac/bin/python main.py --strategy-portfolio-research-planner"

    def _empty_report(
        self,
        *,
        options: ResearchProfileBranchOptions,
        started_at: datetime,
        stop_reason: str,
        root_status: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "title": "Research Profile Branch",
            "started_at": started_at.isoformat(),
            "branch_root": self._branch_key(options),
            "accepted_cli_args_summary": self.accepted_cli_args_summary(),
            "supported_mutation_params": [],
            "supported_branch_params": [],
            "skipped_unsupported_params": [],
            "applied_param_overrides": [],
            "branch_replay_scope": {},
            "precompute_diagnostics": {},
            "active_failure_focus": "-",
            "mutation_strategy_used": "-",
            "root_status": root_status,
            "current_best_before_run": {},
            "current_best_after_run": {},
            "current_best_by_score": {},
            "closest_to_drawdown_pass": {},
            "parent_branches_used": [],
            "best_child_compared_against_parent": {},
            "generations_attempted": 0,
            "children_generated": 0,
            "children_replayed": 0,
            "variants_evaluated": 0,
            "improvement_happened": "no",
            "promotion_gate_passed": "no",
            "promoted_variant": "",
            "paper_execution_has_enabled_exact_variant_available": "no",
            "paper_trading_allowed": "no",
            "drawdown_reduction_conclusion": {
                "realistic_paper_candidate": "no",
                "reason": "branch_root_not_accepted",
            },
            "stop_reason": stop_reason,
            "next_recommended_command": ".venv-mac/bin/python main.py --strategy-portfolio-research-planner",
            "ranked_table": [],
            "safety_statement": "Research-only branch run. No paper/live approval, threshold, or exact variant enablement changed.",
        }

    def _brief_variant(self, row: dict[str, Any]) -> str:
        if not row:
            return "-"
        return (
            f"{row.get('variant_id', '-')}"
            f" score={float(row.get('score', 0.0) or 0.0):.6f}"
            f" drawdown_gate_gap={self._brief_gap(row)}"
            f" sample_size={int(row.get('sample_size', 0) or 0)}"
            f" win_rate={float(row.get('win_rate', 0.0) or 0.0):.6f}"
        )

    def _brief_gap(self, row: dict[str, Any]) -> str:
        if row.get("drawdown_gate_gap") is None:
            return "-"
        return f"{float(row.get('drawdown_gate_gap', 0.0) or 0.0):.6f}"

    def _branch_key(self, options: ResearchProfileBranchOptions) -> str:
        return f"{options.base_strategy_id}/{options.profile_id}/{options.timeframe}"
