from __future__ import annotations

from datetime import datetime
from hashlib import sha1
from html import escape
import json
from pathlib import Path
import shlex
from time import monotonic
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from app.framework.reporting.research_autopilot import ResearchAutopilotRunner
from app.framework.reporting.research_expansion_planner import ResearchExpansionPlannerReport
from app.framework.reporting.strategy_portfolio_research_planner import (
    StrategyPortfolioResearchPlannerReport,
)
from app.framework.runtime.email import SmtpEmailClient
from app.framework.runtime.settings import PROJECT_ROOT, RuntimeConfig, load_runtime_config
from app.framework.runtime.slack import SlackWebhookClient
from app.framework.storage.usage import UsageLedger


SAFETY_STATEMENT = (
    "Research-only God Cycle. Paper/live gates, broker routes, thresholds, "
    "approvals, and live trading remain unchanged; this report does not grant "
    "new paper/live approvals or alter future approval gates."
)
DEFAULT_REPORT_DIR = PROJECT_ROOT / "storage" / "reports" / "research_god_cycle"
PAPER_ELIGIBLE_REPORT_STATUSES = {"eligible", "approved"}
PAPER_ELIGIBLE_RESEARCH_STATUSES = {"paper_candidate_requires_manual_approval"}
NON_PAPER_RESEARCH_STATUSES = {
    "active_research",
    "audit_required",
    "blocked",
    "data_gap",
    "deprioritise",
    "deprioritise_until_new_data",
    "exhausted",
    "insufficient_data",
    "insufficient_data_after_precompute",
    "insufficient_history_after_variant_research",
    "needs_full_history_replay",
    "near_miss_research_candidate",
    "no_viable_signal_after_precompute",
    "no_viable_signal_after_variant_research",
    "parked_until_new_data",
    "promising_but_failed_audit",
    "rejected_generated_idea",
    "retire_candidate",
    "runtime_blocked",
    "stopped_until_new_data",
    "untested_strategy",
    "unexecutable",
    "coverage_unproven",
}
NON_VIABLE_BEST_STATUSES = {
    "blocked",
    "data_gap",
    "deprioritise",
    "deprioritise_until_new_data",
    "exhausted",
    "insufficient_data",
    "insufficient_data_after_precompute",
    "insufficient_history_after_variant_research",
    "needs_full_history_replay",
    "no_viable_signal_after_precompute",
    "no_viable_signal_after_variant_research",
    "parked_until_new_data",
    "promising_but_failed_audit",
    "rejected_generated_idea",
    "retire_candidate",
    "runtime_blocked",
    "stopped_until_new_data",
    "untested_strategy",
    "unexecutable",
    "coverage_unproven",
}
BLOCKED_STOP_REASONS = {
    "command_not_allowlisted",
    "loop_detected",
    "selected_candidate_not_actionable",
    "stopped_because_generated_queue_not_advanced",
    "stopped_because_command_failure",
    "stopped_because_data_runtime_action_required",
    "manual_runtime_action_required",
}
CONTINUABLE_RESEARCH_FLAGS = {
    "--diagnose-next-best-strategy",
    "--signal-generation-diagnosis",
    "--strategy-variant-research-report",
    "--strategy-research-planner",
    "--run-strategy-variant-research",
    "--variant-research-cycle",
    "--symbol-subset-stability-report",
    "--collect-symbol-replay-evidence",
}
GENERATED_PENDING_STATUSES = {
    "pending",
    "queued_for_research",
    "needs_full_history_replay",
    "coverage_unproven",
    "near_miss_research_candidate",
}
NEAR_MISS_MIN_SAMPLE_SIZE = 1000
NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS = 0.10
NEAR_MISS_MIN_WIN_RATE = 0.50
GENERATED_HISTORICAL_EVALUATED_STATUSES = {
    "evaluated",
    "evaluated_no_samples",
    "failed_replay_prep",
    "rejected_generated_idea",
    "unexecutable",
    "insufficient_sample",
    "insufficient_data",
    "no_viable_signal_after_variant_research",
    "insufficient_history_after_variant_research",
    "deprioritise",
    "deprioritise_until_new_data",
    "retire_candidate",
}
VARIANT_PENDING_STATUSES = {
    "pending",
    "queued_for_research",
    "needs_full_history_replay",
    "coverage_unproven",
}
VARIANT_EVALUATED_STATUSES = {
    "evaluated",
    "evaluated_no_samples",
}
VARIANT_REJECTED_STATUSES = {
    "failed_replay_prep",
    "insufficient_data",
    "insufficient_history_after_variant_research",
    "insufficient_sample",
    "no_viable_signal_after_variant_research",
    "rejected",
    "rejected_generated_idea",
    "retire_candidate",
    "unexecutable",
}


class ResearchGodCycleOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = Field(default=50, ge=1)
    max_runtime_minutes: int = Field(default=60, ge=1)
    dry_run: bool = False
    notify: bool = True
    notify_test: bool = False
    automatic: bool = False
    persist_final_checkpoint: bool = True
    idea_batch_size: int = Field(default=5, ge=1)
    max_generated_ideas: int = Field(default=25, ge=1)


class ResearchGodCycleRunner:
    """Reusable safe research loop and operator reporting surface.

    The runner delegates planner-command execution to `ResearchAutopilotRunner`
    so manual and heartbeat/autopilot invocations share the same allowlist,
    parking, persistence, and replan semantics. This wrapper adds bounded
    runtime options, final human reports, local artifacts, and one-way
    operator notifications without changing any paper/live gate.
    """

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        autopilot_runner: ResearchAutopilotRunner | None = None,
        planner_factory: Callable[[], StrategyPortfolioResearchPlannerReport] | None = None,
        expansion_factory: Callable[[], ResearchExpansionPlannerReport] | None = None,
        email_client: Any | None = None,
        slack_client: Any | None = None,
        report_dir: Path | str | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            read_only=False,
            skip_schema_bootstrap=True,
            query_timeout_ms=15_000,
            lock_timeout_ms=5_000,
        )
        self.autopilot_runner = autopilot_runner or ResearchAutopilotRunner(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )
        self.planner_factory = planner_factory or (
            lambda: StrategyPortfolioResearchPlannerReport(
                config=self.config,
                usage_ledger=self.usage_ledger,
                operator_mode=True,
            )
        )
        self.expansion_factory = expansion_factory or (
            lambda: ResearchExpansionPlannerReport(
                config=self.config,
                usage_ledger=self.usage_ledger,
            )
        )
        self.email_client = email_client
        self.slack_client = slack_client
        self.report_dir = Path(report_dir) if report_dir is not None else DEFAULT_REPORT_DIR
        self.now_provider = now_provider or (lambda: datetime.now().astimezone())

    def run(
        self,
        *,
        max_steps: int = 50,
        max_runtime_minutes: int = 60,
        dry_run: bool = False,
        no_notify: bool = False,
        notify_test: bool = False,
        automatic: bool = False,
        persist_final_checkpoint: bool = True,
        idea_batch_size: int = 5,
        max_generated_ideas: int = 25,
    ) -> dict[str, Any]:
        options = ResearchGodCycleOptions(
            max_steps=max_steps,
            max_runtime_minutes=max_runtime_minutes,
            dry_run=dry_run,
            notify=not no_notify,
            notify_test=notify_test,
            automatic=automatic,
            persist_final_checkpoint=persist_final_checkpoint,
            idea_batch_size=idea_batch_size,
            max_generated_ideas=max_generated_ideas,
        )
        started = self.now_provider()
        started_monotonic = monotonic()
        initial_generated_inventory = self._generated_candidate_inventory()
        template_registry = self._build_template_registry_report(
            max_generated_ideas=options.max_generated_ideas,
        )
        autopilot_report, final_planner, strategy_idea_generation = self._run_autopilot_with_strategy_generation(
            options=options,
            started_monotonic=started_monotonic,
        )
        report = self._build_report(
            options=options,
            started=started,
            elapsed_seconds=round(monotonic() - started_monotonic, 3),
            autopilot_report=autopilot_report,
            final_planner=final_planner,
            strategy_idea_generation=strategy_idea_generation,
            initial_generated_inventory=initial_generated_inventory,
            template_registry=template_registry,
        )
        rendered_text = self.render(report=report)
        rendered_html = self.render_html(report=report)
        artifact_path = self._write_report_artifact(
            report=report,
            rendered_text=rendered_text,
            started=started,
        )
        report["report_artifact_path"] = str(artifact_path)
        rendered_text = self.render(report=report)
        rendered_html = self.render_html(report=report)
        notification_result = self._notify_if_needed(
            report=report,
            rendered_text=rendered_text,
            rendered_html=rendered_html,
            options=options,
        )
        self._apply_notification_result(report=report, notification_result=notification_result)
        rendered_text = self.render(report=report)
        rendered_html = self.render_html(report=report)
        artifact_path.write_text(rendered_text, encoding="utf-8")
        if options.persist_final_checkpoint:
            self._persist_final_checkpoint(report=report, started=started)
        else:
            report["final_checkpoint_status"] = "skipped"
        return report

    def render(self, *, report: dict[str, Any]) -> str:
        best = dict(report.get("best_candidate", {}) or {})
        steps = list(report.get("strategies_tested", []) or [])
        rejected = list(report.get("rejected_or_exhausted_candidates", []) or [])
        under_tested = list(report.get("under_tested_candidates", []) or [])
        ideas = dict(report.get("new_strategy_ideas", {}) or {})
        safety = dict(report.get("safety_status", {}) or {})
        loop = dict(report.get("loop_diagnostics", {}) or {})
        paper_state = dict(report.get("paper_execution_state", {}) or {})
        lines = [
            "Centaur God Cycle Report",
            "",
            "Executive Summary",
            f"- Final verdict: {report.get('final_verdict', '')}",
            f"- Paper candidate found: {report.get('paper_candidate_found', 'no')}",
            f"- Manual approval needed: {report.get('manual_approval_needed', 'no')}",
            f"- Exact candidate already paper approved: {paper_state.get('exact_candidate_already_paper_approved', 'no')}",
            f"- Paper runtime allowed: {paper_state.get('paper_runtime_allowed', 'no')}",
            f"- Paper orders placed: {paper_state.get('paper_orders_placed', '')}",
            f"- Live trading allowed: {paper_state.get('live_trading_allowed', 'no')}",
            f"- No viable existing candidate found: {report.get('no_viable_existing_candidate_found', 'no')}",
            f"- Strategy pool exhausted: {report.get('strategy_pool_exhausted', 'no')}",
            f"- Blocker/error: {report.get('blocker_or_error', 'no')}",
            f"- Steps run: {report.get('steps_run', 0)}",
            f"- Stop reason: {report.get('stop_reason', '')}",
            f"- Report artifact: {report.get('report_artifact_path', '')}",
            "",
            "Best Candidate",
            f"- Strategy: {best.get('strategy', '') or ('none' if best.get('status') == 'none' else '-')}",
            f"- Profile: {best.get('profile', '') or '-'}",
            f"- Timeframe: {best.get('timeframe', '') or '-'}",
            f"- Asset class: {best.get('asset_class', '') or ('-' if best.get('status') == 'none' else 'mixed/unknown')}",
            f"- Sample size: {best.get('sample_size', 0)}",
            f"- Net return after realistic costs: {best.get('net_return_after_costs', 0.0)}",
            f"- Win rate: {best.get('win_rate', 0.0)}",
            f"- Drawdown: {best.get('drawdown', '') if best.get('drawdown', '') is not None else ''}",
            f"- Status: {best.get('status', '') or '-'}",
            f"- Reason: {best.get('reason', '') or '-'}",
            "",
            "Paper Execution State",
            f"- candidate_found={paper_state.get('candidate_found', report.get('paper_candidate_found', 'no'))}",
            f"- current_paper_candidate={paper_state.get('current_paper_candidate', '') or '-'}",
            f"- enabled_exact_variant_id={paper_state.get('enabled_exact_variant_id', '') or '-'}",
            f"- paper_candidate_status={paper_state.get('paper_candidate_status', report.get('paper_candidate_status', '')) or '-'}",
            f"- paper_approval_readiness={paper_state.get('paper_approval_readiness', '') or '-'}",
            f"- exact_candidate_already_paper_approved={paper_state.get('exact_candidate_already_paper_approved', 'no')}",
            f"- exact_variant_enabled={paper_state.get('exact_variant_enabled', 'no')}",
            f"- paper_runtime_allowed={paper_state.get('paper_runtime_allowed', 'no')}",
            f"- paper_trading_allowed={paper_state.get('paper_trading_allowed', report.get('paper_trading_allowed', 'no'))}",
            f"- paper_orders_placed={paper_state.get('paper_orders_placed', '')}",
            f"- live_trading_allowed={paper_state.get('live_trading_allowed', 'no')}",
            f"- manual_approval_required={paper_state.get('manual_approval_required', report.get('manual_approval_needed', 'no'))}",
            f"- next_required_operator_action={paper_state.get('next_required_operator_action', '') or '-'}",
            f"- next_operator_action={paper_state.get('next_operator_action', '') or '-'}",
            "",
            "Strategies Tested",
        ]
        optional_paper_state_lines: list[str] = []
        if "recent_paper_order_attempts" in paper_state and str(
            paper_state.get("recent_paper_order_attempts", "") or ""
        ).strip():
            optional_paper_state_lines.append(
                f"- recent_paper_order_attempts={paper_state.get('recent_paper_order_attempts', '')}",
            )
        if str(paper_state.get("paper_order_waiting_status", "") or "").strip():
            optional_paper_state_lines.append(
                f"- paper_order_waiting_status={paper_state.get('paper_order_waiting_status', '')}",
            )
        if str(paper_state.get("live_trading_status", "") or "").strip():
            optional_paper_state_lines.append(
                f"- live_trading_status={paper_state.get('live_trading_status', '')}",
            )
        if optional_paper_state_lines:
            insert_at = lines.index("Strategies Tested") - 1
            lines[insert_at:insert_at] = optional_paper_state_lines
        if steps:
            for item in steps:
                lines.append(
                    "- "
                    f"{item.get('candidate', '') or 'portfolio'} | "
                    f"action={item.get('action', '') or '-'} | "
                    f"result={item.get('result', '') or '-'} | "
                    f"evidence={item.get('evidence_id', '') or '-'} | "
                    f"status_after={item.get('status_after', '') or '-'}"
                )
        else:
            lines.append("- No research command executed in this cycle.")
        lines.extend(["", "Rejected / Exhausted Candidates"])
        if rejected:
            for item in rejected:
                lines.append(
                    "- "
                    f"{item.get('candidate', '') or '-'} | "
                    f"reason={item.get('reason', '') or '-'} | "
                    f"parked_until={item.get('parked_until', '') or '-'}"
                )
        else:
            lines.append("- None reported.")
        lines.extend(["", "Under-Tested / Still Running Candidates"])
        if under_tested:
            for item in under_tested:
                lines.append(
                    "- "
                    f"{item.get('candidate', '') or '-'} | "
                    f"missing={item.get('missing_evidence', '') or '-'} | "
                    f"next={item.get('next_action', '') or '-'}"
                )
        else:
            lines.append("- None reported.")
        if loop:
            previous = dict(loop.get("previous_matching_step", {}) or {})
            current = dict(loop.get("current_step", {}) or {})
            planner_snapshot = dict(loop.get("planner_output_before_repeated_action", {}) or {})
            lines.extend(
                [
                    "",
                    "Loop Diagnostics",
                    f"- Repeated action key: {loop.get('repeated_action_key', '') or '-'}",
                    (
                        "- Previous matching step: "
                        f"{previous.get('step_number', '-')}: "
                        f"{previous.get('candidate', '') or '-'} | "
                        f"{previous.get('primary_flag', '') or '-'} | "
                        f"advanced={previous.get('step_advanced', '') or '-'}"
                    ),
                    (
                        "- Current step: "
                        f"{current.get('step_number', '-')}: "
                        f"{current.get('candidate', '') or '-'} | "
                        f"{current.get('primary_flag', '') or '-'}"
                    ),
                    f"- Planner candidate before repeat: {planner_snapshot.get('next_actionable_research_candidate', '') or '-'}",
                    f"- Planner command before repeat: {planner_snapshot.get('next_actionable_research_command', '') or planner_snapshot.get('next_safe_operator_command', '') or '-'}",
                    f"- Why selected: {loop.get('why_repeated_action_was_selected', '') or '-'}",
                    (
                        "- Park/deprioritise skip diagnostic: "
                        f"{dict(loop.get('why_parked_deprioritised_candidates_were_not_skipped', {}) or {}).get('reason', '') or '-'}"
                    ),
                ]
            )
            under_diag = list(loop.get("why_under_tested_next_actions_were_not_selected", []) or [])
            if under_diag:
                lines.append("- Under-tested selection diagnostics:")
                for item in under_diag[:8]:
                    lines.append(
                        "  - "
                        f"{item.get('candidate_key', '') or '-'} | "
                        f"selected={item.get('selected', False)} | "
                        f"reason={item.get('rejection_reason', '') or '-'}"
                    )
        lines.extend(
            [
                "",
                "New Strategy Ideas",
                f"- Triggered: {ideas.get('triggered', 'no')}",
                f"- Batch size: {ideas.get('idea_batch_size', report.get('idea_batch_size', 5))}",
                f"- Max generated ideas: {ideas.get('max_generated_ideas', report.get('max_generated_ideas', 25))}",
                f"- Templates available: {ideas.get('templates_available_count', 0)} ({', '.join(ideas.get('templates_available', []) or []) or '-'})",
                f"- Templates used: {ideas.get('templates_used_count', 0)} ({', '.join(ideas.get('templates_used', []) or []) or '-'})",
                f"- Ideas generated: {ideas.get('ideas_generated_count', 0)}",
                f"- Ideas queued: {ideas.get('ideas_queued_count', 0)}",
                f"- Ideas processed: {ideas.get('ideas_processed_count', 0)}",
                f"- Generated candidates available before run: {ideas.get('generated_candidates_available_before_run', 0)}",
                f"- Generated candidates created: {ideas.get('generated_candidates_created_count', 0)}",
                f"- Generated candidates preflight passed: {ideas.get('generated_candidates_preflight_passed_count', 0)}",
                f"- Generated candidates rejected before replay: {ideas.get('generated_candidates_rejected_before_replay_count', 0)}",
                f"- Generated candidates replayed: {ideas.get('generated_candidates_replayed_count', 0)}",
                f"- Generated candidates full-history replayed: {ideas.get('generated_candidates_full_history_replayed_count', 0)}",
                f"- Fully evaluated generated candidates: {ideas.get('fully_evaluated_generated_candidates_count', 0)}",
                f"- Coverage-unproven generated candidates: {ideas.get('coverage_unproven_generated_candidates_count', 0)}",
                f"- Zero-signal generated candidates: {ideas.get('zero_signal_generated_candidates_count', 0)}",
                f"- Thin-sample generated candidates: {ideas.get('thin_sample_generated_candidates_count', 0)}",
                f"- Performance-failed generated candidates: {ideas.get('performance_failed_generated_candidates_count', 0)}",
                f"- Unexecutable generated candidates: {ideas.get('unexecutable_generated_candidates_count', 0)}",
                f"- Rejected for bad performance: {ideas.get('rejected_for_bad_performance_count', 0)}",
                f"- Rejected for too little sample: {ideas.get('rejected_for_too_little_sample_count', 0)}",
                f"- Ideas rejected as unexecutable: {ideas.get('ideas_rejected_as_unexecutable_count', 0)}",
                f"- Rejected as unexecutable: {ideas.get('rejected_as_unexecutable_count', 0)}",
                f"- Remaining generation capacity: {ideas.get('remaining_generation_capacity', 0)}",
                f"- Remaining generation capacity reason: {ideas.get('remaining_generation_capacity_reason', '') or '-'}",
                f"- Unresolved eligible generated candidates consuming capacity: {ideas.get('generation_capacity_consumed_by_unresolved_count', 0)}",
                f"- Generated queue drain required before new ideas: {ideas.get('generated_queue_drain_required_before_new_generation', 'no')}",
                f"- Generation pause reason: {ideas.get('generation_pause_reason', '') or '-'}",
                f"- Research can continue next cycle: {ideas.get('research_can_continue_next_cycle', '') or '-'}",
                f"- Next generated candidate to try: {ideas.get('next_generated_candidate_to_try', '') or '-'}",
                f"- Next deferred generated candidate: {ideas.get('next_deferred_generated_candidate', '') or '-'}",
                f"- Current generation capacity used: {ideas.get('current_generation_capacity_used', 0)}",
                f"- Current generation capacity remaining: {ideas.get('current_generation_capacity_remaining', ideas.get('remaining_generation_capacity', 0))}",
                f"- Template space remaining after historical candidates: {ideas.get('template_space_remaining_after_historical', 0)}",
                f"- Template space exhausted: {ideas.get('template_space_exhausted', 'no')}",
                f"- Exhausted templates: {', '.join(ideas.get('exhausted_templates', []) or []) or '-'}",
                f"- Equity templates active executable: {ideas.get('equity_templates_active_executable', 'no')}",
                f"- Equity template block reasons: {json.dumps(ideas.get('equity_template_block_reasons', {}) or {}, sort_keys=True)}",
                "- Candidate generation funnel: "
                f"generated={ideas.get('generated_candidates_created_count', 0)} -> "
                f"preflight_passed={ideas.get('generated_candidates_preflight_passed_count', 0)} -> "
                f"full_history_replayed={ideas.get('generated_candidates_full_history_replayed_count', 0)} -> "
                f"zero_signal={ideas.get('zero_signal_generated_candidates_count', 0)} / "
                f"thin={ideas.get('thin_sample_generated_candidates_count', 0)} / "
                f"performance={ideas.get('rejected_for_bad_performance_count', 0)} / "
                f"unexecutable={ideas.get('rejected_as_unexecutable_count', 0)}",
                f"- Created/selected: {ideas.get('created_or_selected', '') or '-'}",
                f"- Queued for research: {ideas.get('queued_for_research', 'no')}",
                f"- Generation action: {ideas.get('next_research_expansion_action', '') or '-'}",
                f"- More ideas will be generated next cycle: {ideas.get('more_ideas_will_be_generated_next_cycle', 'no')}",
            ]
        )
        for idea in list(ideas.get("ideas", []) or []):
            lines.append(
                "- Idea: "
                f"{idea.get('candidate', '') or '-'} | "
                f"status={idea.get('status', '') or '-'} | "
                f"asset_class={idea.get('asset_class', '') or '-'} | "
                f"timeframe={idea.get('timeframe', '') or '-'} | "
                f"template={idea.get('template_id', '') or '-'}"
            )
            params = dict(idea.get("parameter_set", {}) or {})
            if params:
                lines.append(f"  params={json.dumps(params, sort_keys=True)}")
            hypothesis = str(idea.get("hypothesis", "") or "").strip()
            if hypothesis:
                lines.append(f"  hypothesis={hypothesis[:260]}")
            next_command = str(idea.get("next_recommended_command", "") or "").strip()
            if next_command:
                lines.append(f"  next={next_command}")
        for idea in list(ideas.get("processed_ideas", []) or []):
            lines.append(
                "- Processed generated idea: "
                f"{idea.get('candidate', '') or '-'} | "
                f"status={idea.get('status', '') or '-'} | "
                f"reason={idea.get('failure_reason', '') or '-'} | "
                f"category={idea.get('failure_category', '') or '-'}"
            )
        for key, label in (
            ("fully_evaluated_generated_candidates", "Fully evaluated"),
            ("coverage_unproven_generated_candidates", "Coverage-unproven"),
            ("zero_signal_generated_candidates", "Zero-signal"),
            ("thin_sample_generated_candidates", "Thin-sample"),
            ("performance_failed_generated_candidates", "Performance-failed"),
            ("unexecutable_generated_candidates", "Unexecutable"),
        ):
            grouped = list(ideas.get(key, []) or [])
            lines.append(f"- {label} generated candidates: {len(grouped)}")
            for idea in grouped[:12]:
                lines.append(
                    "  - "
                    f"{idea.get('candidate', '') or '-'} | "
                    f"status={idea.get('status', '') or '-'} | "
                    f"reason={idea.get('failure_reason', '') or '-'}"
                )
        for idea in list(ideas.get("rejected_unexecutable_ideas", []) or []):
            lines.append(
                "- Rejected generated idea: "
                f"{idea.get('candidate', '') or '-'} | "
                f"reason={idea.get('failure_reason', '') or '-'} | "
                f"category={idea.get('failure_category', '') or '-'}"
            )
        variant_universe = dict(report.get("variant_universe_summary") or ideas.get("variant_universe_summary") or {})
        lines.extend(
            [
                "",
                "Variant Universe Summary",
                f"- Total strategy_variant_definitions: {variant_universe.get('total_strategy_variant_definitions', 0)}",
                f"- Pending variants by created_by: {json.dumps(variant_universe.get('pending_variants_by_created_by', {}) or {}, sort_keys=True)}",
                f"- Needs full-history replay variants: {variant_universe.get('needs_full_history_replay_variants_count', 0)}",
                f"- Queued for research variants: {variant_universe.get('queued_for_research_variants_count', 0)}",
                f"- Evaluated variants: {variant_universe.get('evaluated_variants_count', 0)}",
                f"- Rejected variants: {variant_universe.get('rejected_variants_count', 0)}",
                f"- Enabled variants: {variant_universe.get('enabled_variants_count', 0)}",
                f"- Pending but outside God Cycle scope: {variant_universe.get('pending_but_outside_god_cycle_scope_count', 0)}",
            ]
        )
        scope_reasons = dict(variant_universe.get("pending_but_outside_god_cycle_scope_reason_counts", {}) or {})
        if scope_reasons:
            lines.append(f"- Outside-scope reasons: {json.dumps(scope_reasons, sort_keys=True)}")
        for item in list(variant_universe.get("pending_but_outside_god_cycle_scope", []) or [])[:12]:
            lines.append(
                "  - "
                f"{item.get('candidate', '') or item.get('variant_id', '') or '-'} | "
                f"created_by={item.get('created_by', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('scope_reason', '') or '-'}"
            )
        replay_repair = list(variant_universe.get("needs_full_history_replay_variants", []) or [])
        if replay_repair:
            lines.append("- Needs full-history replay detail:")
            for item in replay_repair[:12]:
                lines.append(
                    "  - "
                    f"{item.get('candidate', '') or item.get('variant_id', '') or '-'} | "
                    f"created_by={item.get('created_by', '') or '-'} | "
                    f"path={item.get('replay_owner', '') or '-'} | "
                    f"next={item.get('recommended_repair_command', '') or '-'}"
                )
        queue = dict(ideas.get("generated_candidate_queue", {}) or {})
        lines.extend(
            [
                "",
                "Generated Candidate Queue",
                f"- Eligible pending generated candidates: {queue.get('eligible_pending_generated_candidates_count', 0)}",
            ]
        )
        for item in list(queue.get("eligible_pending_generated_candidates", []) or []):
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('selection_reason', item.get('reason', '')) or '-'}"
            )
        lines.append(f"- Processed this run: {queue.get('processed_this_run_count', 0)}")
        for item in list(queue.get("processed_this_run", []) or []):
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('selection_reason', item.get('failure_reason', '')) or '-'}"
            )
        lines.append(f"- Deferred this run: {queue.get('deferred_this_run_count', 0)}")
        for item in list(queue.get("deferred_this_run", []) or []):
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('selection_reason', item.get('reason', '')) or '-'}"
            )
        lines.append(f"- Blocked this run: {queue.get('blocked_this_run_count', 0)}")
        for item in list(queue.get("blocked_this_run", []) or []):
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('selection_reason', item.get('reason', item.get('failure_reason', ''))) or '-'}"
            )
        lines.append(
            f"- Already evaluated historical candidates: {queue.get('already_evaluated_historical_candidates_count', 0)}"
        )
        for item in list(queue.get("already_evaluated_historical_candidates", []) or []):
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('reason', item.get('selection_reason', '')) or '-'}"
            )
        lines.append(
            f"- Duplicate/superseded generated definitions: {queue.get('duplicate_or_superseded_generated_definitions_count', 0)}"
        )
        for item in list(queue.get("duplicate_or_superseded_generated_definitions", []) or [])[:12]:
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('reason', item.get('selection_reason', '')) or '-'}"
            )
        lines.append(f"- Unclassified generated definitions: {queue.get('unclassified_generated_definitions_count', 0)}")
        for item in list(queue.get("unclassified_generated_definitions", []) or [])[:12]:
            lines.append(
                "  - "
                f"{item.get('candidate', '') or '-'} | "
                f"status={item.get('status', '') or '-'} | "
                f"reason={item.get('reason', item.get('selection_reason', '')) or '-'}"
            )
        reconciliation = dict(queue.get("definition_reconciliation", {}) or {})
        lines.append(
            "- Generated definition reconciliation: "
            f"available_before_run={reconciliation.get('available_before_run', 0)} | "
            f"visible_unique_buckets={reconciliation.get('visible_unique_bucket_count', 0)} | "
            f"duplicates_or_superseded={reconciliation.get('duplicate_or_superseded_count', 0)} | "
            f"unclassified={reconciliation.get('unclassified_count', 0)} | "
            f"reconciled_total={reconciliation.get('reconciled_total', 0)} | "
            f"delta={reconciliation.get('delta', 0)}"
        )
        notification = dict(report.get("notification_status", {}) or {})
        lines.extend(
            [
                "",
                "Notification Status",
                f"- Email requested: {notification.get('email_requested', 'no')}",
                f"- Email sent: {notification.get('email_sent', 'no')}",
                f"- Email failed reason: {notification.get('email_failed_reason', '') or '-'}",
                f"- Slack requested: {notification.get('slack_requested', 'no')}",
                f"- Slack sent: {notification.get('slack_sent', 'no')}",
                f"- Slack failed reason: {notification.get('slack_failed_reason', '') or '-'}",
                "",
                "Safety Status",
                f"- Paper/live gates loosened: {safety.get('paper_live_gates_loosened', 'no')}",
                f"- Broker routes enabled: {safety.get('broker_routes_enabled', 'no')}",
                f"- Live trades placed: {safety.get('live_trades_placed', 0)}",
                f"- New paper/live approvals granted by God Cycle: {safety.get('new_paper_live_approvals_granted', 'no')}",
                f"- Future unapproved promotions keep manual gates: {safety.get('future_unapproved_promotions_keep_manual_gates', 'yes')}",
                f"- Safety statement: {report.get('safety_statement', SAFETY_STATEMENT)}",
                "",
                "Next Action",
                str(report.get("next_action_sentence", "")),
            ]
        )
        return "\n".join(lines)

    def render_html(self, *, report: dict[str, Any]) -> str:
        text = self.render(report=report)
        escaped_lines = [escape(line) for line in text.splitlines()]
        body = "\n".join(
            f"<h2>{line}</h2>" if line in {
                "Executive Summary",
                "Best Candidate",
                "Paper Execution State",
                "Strategies Tested",
                "Rejected / Exhausted Candidates",
                "Under-Tested / Still Running Candidates",
                "Loop Diagnostics",
                "New Strategy Ideas",
                "Variant Universe Summary",
                "Generated Candidate Queue",
                "Notification Status",
                "Safety Status",
                "Next Action",
            } else f"<p>{line}</p>"
            for line in escaped_lines
        )
        return f"<html><body>{body}</body></html>"

    def render_slack(self, *, report: dict[str, Any]) -> str:
        return "\n".join(
            [
                f"*Centaur God Cycle:* {report.get('final_verdict', '')}",
                f"*Best candidate:* {self._candidate_display(report.get('best_candidate')) or '-'}",
                f"*Paper trading allowed:* {report.get('paper_trading_allowed', 'no')}",
                f"*Strategies/candidates tested:* {report.get('strategies_tested_count', 0)}",
                "*Rejected/exhausted/parked:* "
                f"{report.get('rejected_or_exhausted_count', 0)}/"
                f"{report.get('parked_count', 0)}",
                f"*Next action:* {report.get('next_action_sentence', '')}",
                f"*Full report:* {report.get('report_artifact_path', '') or '-'}",
            ]
        )

    def email_subject(self, *, report: dict[str, Any]) -> str:
        verdict = str(report.get("final_verdict", "") or "")
        if report.get("paper_candidate_found") == "yes":
            suffix = "Paper Candidate Found"
        elif report.get("strategy_pool_exhausted") == "yes":
            suffix = "Strategy Pool Exhausted"
        elif report.get("blocker_or_error") == "yes":
            suffix = "Blocked/Error"
        elif verdict:
            suffix = verdict.replace("_", " ").title()
        else:
            suffix = "No Candidate Found"
        return f"Centaur God Cycle Report - {suffix}"

    def _build_report(
        self,
        *,
        options: ResearchGodCycleOptions,
        started: datetime,
        elapsed_seconds: float,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
        strategy_idea_generation: dict[str, Any] | None = None,
        initial_generated_inventory: dict[str, Any] | None = None,
        template_registry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        steps = list(autopilot_report.get("step_log", []) or [])
        steps_run_count = max(len(steps), int(autopilot_report.get("steps_run", 0) or 0))
        idea_generation = dict(strategy_idea_generation or {})
        stop_reason = str(autopilot_report.get("stop_reason", "") or "")
        paper_trading_allowed = str(autopilot_report.get("paper_trading_allowed", "") or "no")
        paper_candidate_found = self._paper_candidate_found(
            autopilot_report=autopilot_report,
            final_planner=final_planner,
        )
        paper_execution_state = self._paper_execution_state(
            autopilot_report=autopilot_report,
            paper_candidate_found=paper_candidate_found,
        )
        paper_trading_allowed = str(
            paper_execution_state.get("paper_trading_allowed", paper_trading_allowed) or "no"
        )
        strategy_pool_exhausted = (
            stop_reason == "stopped_because_strategy_universe_exhausted"
            or str(autopilot_report.get("research_universe_status", "") or "")
            == "exhausted_current_strategy_set"
            or str(final_planner.get("research_universe_status", "") or "")
            == "exhausted_current_strategy_set"
        )
        blocked_or_error = (
            stop_reason in BLOCKED_STOP_REASONS
            or str(autopilot_report.get("research_autopilot_status", "") or "") in {"refused", "error"}
            or bool(autopilot_report.get("error"))
        )
        dry_run = bool(options.dry_run)
        best_candidate = self._best_candidate(
            autopilot_report=autopilot_report,
            final_planner=final_planner,
        )
        no_viable_existing_candidate = not paper_candidate_found and str(best_candidate.get("status", "") or "") == "none"
        strategies_tested = self._strategies_tested(steps)
        rejected = self._rejected_or_exhausted(
            steps=steps,
            final_planner=final_planner,
        )
        under_tested = self._under_tested(final_planner=final_planner)
        new_ideas = self._new_strategy_ideas(
            steps=steps,
            autopilot_report=autopilot_report,
            final_planner=final_planner,
            strategy_idea_generation=idea_generation,
            initial_generated_inventory=dict(initial_generated_inventory or {}),
            template_registry=dict(template_registry or {}),
        )
        variant_universe = self._variant_universe_summary()
        new_ideas["variant_universe_summary"] = variant_universe
        if (
            stop_reason == "stopped_because_generated_idea_paths_exhausted"
            and int(
                dict(new_ideas.get("generated_candidate_queue", {}) or {}).get("deferred_this_run_count", 0)
                or 0
            ) > 0
        ):
            stop_reason = "generated_candidates_deferred_after_processing"
            autopilot_report = {
                **autopilot_report,
                "stop_reason": stop_reason,
                "no_advance_reason": "generated candidates remain deferred/pending after this run",
            }
        orchestration_config_blocker = self._orchestration_config_blocker(
            paper_candidate_found=paper_candidate_found,
            no_viable_existing_candidate=no_viable_existing_candidate,
            new_strategy_ideas=new_ideas,
            strategy_pool_exhausted=strategy_pool_exhausted,
        )
        blocked_or_error = blocked_or_error or orchestration_config_blocker
        final_verdict = self._final_verdict(
            dry_run=dry_run,
            paper_candidate_found=paper_candidate_found,
            strategy_pool_exhausted=strategy_pool_exhausted,
            blocked_or_error=blocked_or_error,
            steps_run=steps_run_count,
            stop_reason=stop_reason,
        )
        next_action = self._next_action_sentence(
            paper_candidate_found=paper_candidate_found,
            new_strategy_ideas=new_ideas,
            strategy_pool_exhausted=strategy_pool_exhausted,
            blocked_or_error=blocked_or_error,
            dry_run=dry_run,
            stop_reason=stop_reason,
            autopilot_report=autopilot_report,
            paper_execution_state=paper_execution_state,
        )
        return {
            "title": "Centaur God Cycle Report",
            "research_god_cycle_status": "dry_run" if dry_run else "completed",
            "run_started_at": started.isoformat(),
            "elapsed_seconds": elapsed_seconds,
            "automatic": "yes" if options.automatic else "no",
            "dry_run": "yes" if dry_run else "no",
            "max_steps": options.max_steps,
            "max_runtime_minutes": options.max_runtime_minutes,
            "idea_batch_size": options.idea_batch_size,
            "max_generated_ideas": options.max_generated_ideas,
            "final_verdict": final_verdict,
            "paper_candidate_found": "yes" if paper_candidate_found else "no",
            "manual_approval_needed": str(
                paper_execution_state.get("manual_approval_required", "no") or "no"
            ),
            "no_viable_existing_candidate_found": "yes" if no_viable_existing_candidate else "no",
            "strategy_pool_exhausted": "yes" if strategy_pool_exhausted else "no",
            "blocker_or_error": "yes" if blocked_or_error else "no",
            "orchestration_config_blocker": "yes" if orchestration_config_blocker else "no",
            "steps_run": steps_run_count,
            "stop_reason": stop_reason,
            "autopilot_status": str(autopilot_report.get("research_autopilot_status", "") or ""),
            "last_result_status": str(autopilot_report.get("last_result_status", "") or ""),
            "paper_trading_allowed": paper_trading_allowed,
            "paper_candidate_status": str(
                paper_execution_state.get("paper_candidate_status", "")
                or autopilot_report.get("paper_candidate_status", "")
                or ""
            ),
            "paper_execution_state": paper_execution_state,
            "loop_diagnostics": dict(autopilot_report.get("loop_diagnostics", {}) or {}),
            "best_candidate": best_candidate,
            "strategies_tested": strategies_tested,
            "strategies_tested_count": len(strategies_tested),
            "rejected_or_exhausted_candidates": rejected,
            "rejected_or_exhausted_count": len(rejected),
            "under_tested_candidates": under_tested,
            "new_strategy_ideas": new_ideas,
            "variant_universe_summary": variant_universe,
            "strategy_idea_generation_report": idea_generation,
            "parked_count": len(list(autopilot_report.get("parked_candidates_this_run", []) or [])),
            "next_action_sentence": next_action,
            "safety_status": {
                "paper_live_gates_loosened": "no",
                "broker_routes_enabled": "no",
                "live_trades_placed": 0,
                "paper_orders_created_by_god_cycle": 0,
                "auto_paper_approved": 0,
                "auto_live_approved": 0,
                "manual_approval_still_required": str(
                    paper_execution_state.get("manual_approval_required", "no") or "no"
                ),
                "new_paper_live_approvals_granted": "no",
                "future_unapproved_promotions_keep_manual_gates": "yes",
            },
            "autopilot_report": autopilot_report,
            "final_planner_report": final_planner,
            "safety_statement": SAFETY_STATEMENT,
        }

    def _build_final_planner_report(self) -> dict[str, Any]:
        try:
            return self.planner_factory().build_report()
        except Exception as exc:
            return {
                "title": "Strategy Portfolio Research Planner",
                "planner_error": f"{type(exc).__name__}: {exc}",
                "ranked_strategies": [],
            }

    def _run_autopilot_with_strategy_generation(
        self,
        *,
        options: ResearchGodCycleOptions,
        started_monotonic: float,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        autopilot_reports: list[dict[str, Any]] = []
        generation_reports: list[dict[str, Any]] = []
        remaining_steps = int(options.max_steps)
        final_planner: dict[str, Any] = {}
        max_generation_rounds = max(1, min(10, int(options.max_steps)))
        generation_rounds = 0
        while remaining_steps > 0:
            remaining_runtime = self._remaining_runtime_seconds(
                options=options,
                started_monotonic=started_monotonic,
            )
            if remaining_runtime <= 0:
                if autopilot_reports:
                    break
                autopilot_reports.append(
                    {
                        "research_autopilot_status": "stopped_without_execution",
                        "steps_run": 0,
                        "stop_reason": "stopped_because_max_runtime",
                        "last_result_status": "not_run",
                        "step_log": [],
                        "paper_trading_allowed": "no",
                        "paper_candidate_status": "blocked",
                    }
                )
                break
            autopilot_report = self._run_autopilot_once(
                options=options,
                max_steps=remaining_steps,
                max_runtime_seconds=remaining_runtime,
            )
            autopilot_reports.append(autopilot_report)
            steps_used = self._autopilot_steps_used(autopilot_report)
            remaining_steps -= max(0, steps_used)
            final_planner = self._build_final_planner_report()
            replay_prep_failure = self._persist_generated_replay_prep_stop(
                autopilot_report=autopilot_report,
                final_planner=final_planner,
            )
            if replay_prep_failure:
                autopilot_report.setdefault("generated_idea_failures", []).append(replay_prep_failure)
                final_planner = self._build_final_planner_report()
            if (
                options.dry_run
                or self._paper_candidate_found(autopilot_report=autopilot_report, final_planner=final_planner)
                or remaining_steps <= 0
                or generation_rounds >= max_generation_rounds
            ):
                break
            if self._planner_has_executable_research_action(final_planner):
                if steps_used <= 0:
                    break
                continue
            if not self._should_trigger_strategy_idea_generation(
                autopilot_report=autopilot_report,
                final_planner=final_planner,
            ):
                break
            generation_report = self._build_strategy_idea_generation_report(options=options)
            if generation_report:
                generation_reports.append(generation_report)
                generation_rounds += 1
            final_planner = self._build_final_planner_report()
            if not self._planner_has_executable_research_action(final_planner):
                break
        if not final_planner:
            final_planner = self._build_final_planner_report()
        merged_autopilot = self._merge_autopilot_reports(autopilot_reports)
        merged_generation = self._merge_strategy_idea_generation_reports(generation_reports)
        if (
            generation_reports
            and str(merged_autopilot.get("stop_reason", "") or "") == "stopped_because_replay_prep_did_not_unlock_candidate"
        ):
            merged_autopilot["stop_reason"] = "stopped_because_generated_idea_paths_exhausted"
            merged_autopilot["no_advance_reason"] = (
                "generated ideas were attempted or queued, but no remaining executable generated path was available"
            )
        if (
            str(merged_autopilot.get("stop_reason", "") or "") == "stopped_because_no_progress"
            and self._processed_generated_ideas(list(merged_autopilot.get("step_log", []) or []))
        ):
            merged_autopilot["stop_reason"] = "stopped_because_generated_queue_not_advanced"
            merged_autopilot["no_advance_reason"] = (
                "a generated candidate replay/full-history evaluation ran, but the planner did not advance to the next "
                "eligible generated candidate"
            )
        generated_stop_reason = self._generated_idea_stop_reason(
            generation=merged_generation,
            final_planner=final_planner,
        )
        if generation_reports and generated_stop_reason:
            merged_autopilot["stop_reason"] = generated_stop_reason
            merged_autopilot["no_advance_reason"] = self._generated_idea_no_advance_reason(
                generation=merged_generation,
                stop_reason=generated_stop_reason,
            )
        return merged_autopilot, final_planner, merged_generation

    def _persist_generated_replay_prep_stop(
        self,
        *,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> dict[str, Any]:
        if str(autopilot_report.get("stop_reason", "") or "") != "stopped_because_replay_prep_did_not_unlock_candidate":
            return {}
        candidate = self._generated_candidate_blocking_replay_prep(final_planner)
        if not candidate:
            return {}
        if self._generated_candidate_coverage_unproven(candidate):
            return {}
        candidate_id = self._generated_candidate_definition_id(candidate)
        if not candidate_id:
            return {}
        failure_step = self._generated_replay_prep_failure_step(
            autopilot_report=autopilot_report,
            candidate=candidate,
            candidate_id=candidate_id,
        )
        if not failure_step:
            return {}
        updater = getattr(self.usage_ledger, "update_strategy_variant_definition_status", None)
        if not callable(updater):
            return {}
        now = self.now_provider()
        failure_status = str(failure_step.get("generated_candidate_failure_status", "") or "failed_replay_prep")
        failure_category = str(failure_step.get("generated_candidate_failure_category", "") or "unlock_gate_failed")
        failure_reason = str(
            failure_step.get("generated_candidate_failure_reason", "")
            or failure_step.get("classification_reason", "")
            or "stopped_because_replay_prep_did_not_unlock_candidate"
        )
        failure = {
            "candidate": self._candidate_display(candidate),
            "candidate_id": candidate_id,
            "status": failure_status,
            "failure_status": failure_status,
            "failure_category": failure_category,
            "failure_reason": failure_reason,
            "exact_gate_failed": str(failure_step.get("exact_gate_failed", "") or failure_category),
            "replay_command": str(failure_step.get("command", "") or ""),
            "replay_command_ran": "yes",
            "evidence_id": str(failure_step.get("evidence_id", "") or ""),
            "lifecycle_status": "rejected_generated_idea",
            "research_status": "rejected_generated_idea",
            "generated_candidate_evidence_at": now.isoformat(),
            "autopilot_stop_reason": str(autopilot_report.get("stop_reason", "") or ""),
            "research_only": True,
            "paper_trading_allowed": "no",
            "paper_candidate_status": "blocked",
        }
        try:
            updater(
                variant_id=candidate_id,
                evaluation_status="rejected_generated_idea",
                latest_evaluation_at=now,
                notes=json.dumps(failure, sort_keys=True),
            )
        except Exception as exc:
            failure["persistence_status"] = "failed"
            failure["persistence_error"] = f"{type(exc).__name__}: {exc}"
        else:
            failure["persistence_status"] = "recorded"
        return failure

    def _generated_replay_prep_failure_step(
        self,
        *,
        autopilot_report: dict[str, Any],
        candidate: dict[str, Any],
        candidate_id: str,
    ) -> dict[str, Any]:
        candidate_display = self._candidate_display(candidate)
        for raw_step in reversed(list(autopilot_report.get("step_log", []) or [])):
            step = dict(raw_step)
            step_candidate = str(step.get("candidate", "") or step.get("before_candidate", "") or "")
            step_candidate_id = str(step.get("generated_candidate_id", "") or "")
            if candidate_id and step_candidate_id and step_candidate_id != candidate_id:
                continue
            if not step_candidate_id and candidate_display and step_candidate != candidate_display:
                continue
            command = str(step.get("command", "") or "")
            primary_flag = str(step.get("primary_flag", "") or "")
            has_failure_evidence = bool(
                str(step.get("generated_candidate_failure_status", "") or "")
                or str(step.get("generated_candidate_failure_category", "") or "")
                or str(step.get("generated_candidate_failure_reason", "") or "")
            )
            replay_attempted = primary_flag == "--run-strategy-variant-research" or "--run-strategy-variant-research" in command
            if replay_attempted or has_failure_evidence:
                return step
        return {}

    def _generated_candidate_blocking_replay_prep(self, final_planner: dict[str, Any]) -> dict[str, Any]:
        candidates: list[dict[str, Any]] = []
        selected = dict(final_planner.get("next_actionable_research_candidate") or {})
        if selected:
            candidates.append(selected)
        for key in ("data_gap_strategies", "untested_strategies", "ranked_strategies"):
            candidates.extend(dict(item) for item in list(final_planner.get(key, []) or []))
        for candidate in candidates:
            if not self._candidate_display(candidate):
                continue
            if dict(candidate.get("generated_candidate_metadata") or {}):
                return candidate
            lifecycle = str(
                candidate.get("generated_candidate_lifecycle_status")
                or candidate.get("lifecycle_status")
                or ""
            )
            if lifecycle:
                return candidate
            if self._looks_like_generated_candidate(self._candidate_display(candidate)):
                return candidate
        return {}

    def _generated_candidate_definition_id(self, candidate: dict[str, Any]) -> str:
        metadata = dict(candidate.get("generated_candidate_metadata") or {})
        if str(metadata.get("candidate_id", "") or "").strip():
            return str(metadata.get("candidate_id", "") or "").strip()
        if not hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            return ""
        try:
            rows = self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=str(candidate.get("base_strategy_id", "") or ""),
                profile_id=str(candidate.get("profile_id", "") or ""),
                timeframe=str(candidate.get("timeframe", "") or ""),
            )
        except Exception:
            return ""
        for row in reversed(list(rows or [])):
            params = dict(row.get("params_json", {}) or {})
            row_metadata = dict(params.get("__research_candidate_metadata__", {}) or {})
            if row_metadata:
                return str(row.get("variant_id", "") or row_metadata.get("candidate_id", "") or "")
            if str(row.get("generation_reason", "") or "") == "research_expansion_candidate":
                return str(row.get("variant_id", "") or "")
        return ""

    def _generated_candidate_coverage_unproven(self, candidate: dict[str, Any]) -> bool:
        if not candidate:
            return False
        metadata = dict(candidate.get("generated_candidate_metadata") or {})
        runtime_summary = dict(candidate.get("generated_candidate_runtime_summary") or {})
        lifecycle = str(candidate.get("generated_candidate_lifecycle_status") or candidate.get("lifecycle_status") or "")
        values = {
            lifecycle,
            str(candidate.get("research_status", "") or ""),
            str(metadata.get("evaluation_status", "") or ""),
            str(metadata.get("lifecycle_status", "") or ""),
            str(metadata.get("research_status", "") or ""),
            str(runtime_summary.get("coverage_status", "") or ""),
            str(metadata.get("coverage_status", "") or ""),
        }
        if values & {"needs_full_history_replay", "coverage_unproven"}:
            return True
        return str(
            runtime_summary.get("full_available_history_used")
            or metadata.get("full_available_history_used")
            or ""
        ) == "no"

    def _run_autopilot_once(
        self,
        *,
        options: ResearchGodCycleOptions,
        max_steps: int,
        max_runtime_seconds: int,
    ) -> dict[str, Any]:
        self._refresh_autopilot_planner()
        try:
            return self.autopilot_runner.run(
                max_steps=max_steps,
                dry_run=options.dry_run,
                max_runtime_seconds=max_runtime_seconds,
            )
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            return self.autopilot_runner.run(max_steps=max_steps)
        except Exception as exc:
            return {
                "research_autopilot_status": "error",
                "steps_run": 0,
                "stop_reason": "runner_error",
                "last_result_status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "step_log": [],
                "paper_trading_allowed": "no",
                "paper_candidate_status": "blocked",
            }

    def _refresh_autopilot_planner(self) -> None:
        if not isinstance(self.autopilot_runner, ResearchAutopilotRunner):
            return
        self.autopilot_runner.planner = StrategyPortfolioResearchPlannerReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
            operator_mode=True,
        )

    def _remaining_runtime_seconds(
        self,
        *,
        options: ResearchGodCycleOptions,
        started_monotonic: float,
    ) -> int:
        budget = int(options.max_runtime_minutes * 60)
        elapsed = monotonic() - started_monotonic
        return max(0, int(budget - elapsed))

    def _autopilot_steps_used(self, report: dict[str, Any]) -> int:
        logged = len(list(report.get("step_log", []) or []))
        reported = int(report.get("steps_run", 0) or 0)
        return max(logged, reported)

    def _planner_has_executable_research_action(self, planner: dict[str, Any]) -> bool:
        command = str(
            planner.get("next_actionable_research_command", "")
            or planner.get("next_safe_operator_command", "")
            or ""
        ).strip()
        if not command:
            return False
        validator = getattr(self.autopilot_runner, "validate_command", None)
        if callable(validator):
            try:
                allowed = validator(command_text=command, planner_report=planner)
            except ValueError:
                return False
            return str(getattr(allowed, "primary_flag", "") or "") in CONTINUABLE_RESEARCH_FLAGS
        try:
            argv = shlex.split(command)
        except ValueError:
            return False
        return any(flag in argv for flag in CONTINUABLE_RESEARCH_FLAGS)

    def _queued_ideas_count(self, generation_report: dict[str, Any]) -> int:
        return len(
            [
                item for item in list(generation_report.get("generated_candidate_specs", []) or [])
                if str(item.get("status", "") or "") in GENERATED_PENDING_STATUSES
            ]
        )

    def _variant_universe_summary(self) -> dict[str, Any]:
        lister = getattr(self.usage_ledger, "list_strategy_variant_definitions", None)
        if not callable(lister):
            return {
                "total_strategy_variant_definitions": 0,
                "pending_variants_by_created_by": {},
                "needs_full_history_replay_variants_count": 0,
                "queued_for_research_variants_count": 0,
                "evaluated_variants_count": 0,
                "rejected_variants_count": 0,
                "enabled_variants_count": 0,
                "pending_but_outside_god_cycle_scope": [],
                "pending_but_outside_god_cycle_scope_count": 0,
                "pending_but_outside_god_cycle_scope_reason_counts": {},
                "status_counts": {},
                "created_by_counts": {},
            }
        try:
            rows = [dict(row) for row in list(lister() or [])]
        except Exception as exc:
            return {
                "total_strategy_variant_definitions": 0,
                "pending_variants_by_created_by": {},
                "needs_full_history_replay_variants_count": 0,
                "queued_for_research_variants_count": 0,
                "evaluated_variants_count": 0,
                "rejected_variants_count": 0,
                "enabled_variants_count": 0,
                "pending_but_outside_god_cycle_scope": [],
                "pending_but_outside_god_cycle_scope_count": 0,
                "pending_but_outside_god_cycle_scope_reason_counts": {},
                "status_counts": {},
                "created_by_counts": {},
                "inventory_error": f"{type(exc).__name__}: {exc}",
            }
        status_counts: dict[str, int] = {}
        created_by_counts: dict[str, int] = {}
        pending_by_created_by: dict[str, int] = {}
        needs_full_history: list[dict[str, Any]] = []
        queued_for_research: list[dict[str, Any]] = []
        outside_scope: list[dict[str, Any]] = []
        outside_scope_reasons: dict[str, int] = {}
        evaluated_count = 0
        rejected_count = 0
        enabled_count = 0
        for row in rows:
            status = str(row.get("evaluation_status") or "").strip() or "unknown"
            created_by = str(row.get("created_by") or "").strip() or "unknown"
            status_counts[status] = status_counts.get(status, 0) + 1
            created_by_counts[created_by] = created_by_counts.get(created_by, 0) + 1
            if int(row.get("enabled") or 0) == 1:
                enabled_count += 1
            if status == "pending":
                pending_by_created_by[created_by] = pending_by_created_by.get(created_by, 0) + 1
            if status == "needs_full_history_replay":
                needs_full_history.append(self._variant_definition_summary(row))
            if status == "queued_for_research":
                queued_for_research.append(self._variant_definition_summary(row))
            if status in VARIANT_EVALUATED_STATUSES:
                evaluated_count += 1
            if status in VARIANT_REJECTED_STATUSES or status.startswith("rejected"):
                rejected_count += 1
            if status in VARIANT_PENDING_STATUSES and not self._definition_is_generated_candidate(row):
                summary = self._variant_definition_summary(row)
                reason = self._outside_god_cycle_scope_reason(row)
                summary["scope_reason"] = reason
                outside_scope.append(summary)
                outside_scope_reasons[reason] = outside_scope_reasons.get(reason, 0) + 1
        return {
            "total_strategy_variant_definitions": len(rows),
            "status_counts": status_counts,
            "created_by_counts": created_by_counts,
            "pending_variants_by_created_by": pending_by_created_by,
            "needs_full_history_replay_variants": needs_full_history,
            "needs_full_history_replay_variants_count": len(needs_full_history),
            "queued_for_research_variants": queued_for_research,
            "queued_for_research_variants_count": len(queued_for_research),
            "evaluated_variants_count": evaluated_count,
            "rejected_variants_count": rejected_count,
            "enabled_variants_count": enabled_count,
            "pending_but_outside_god_cycle_scope": outside_scope,
            "pending_but_outside_god_cycle_scope_count": len(outside_scope),
            "pending_but_outside_god_cycle_scope_reason_counts": outside_scope_reasons,
        }

    def _variant_definition_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        candidate = self._candidate_display(row)
        status = str(row.get("evaluation_status") or "").strip() or "unknown"
        created_by = str(row.get("created_by") or "").strip()
        replay_owner = self._variant_replay_owner(row)
        return {
            "candidate": candidate,
            "variant_id": str(row.get("variant_id", "") or ""),
            "base_strategy_id": str(row.get("base_strategy_id", "") or ""),
            "profile_id": str(row.get("profile_id", "") or ""),
            "timeframe": str(row.get("timeframe", "") or ""),
            "created_by": created_by,
            "generation_reason": str(row.get("generation_reason", "") or ""),
            "status": status,
            "enabled": int(row.get("enabled") or 0),
            "latest_evaluation_at": str(row.get("latest_evaluation_at", "") or ""),
            "replay_owner": replay_owner,
            "recommended_repair_command": self._variant_repair_command(row, replay_owner=replay_owner),
        }

    def _variant_replay_owner(self, row: dict[str, Any]) -> str:
        if self._definition_is_generated_candidate(row):
            return "god_cycle_generated_candidate_replay"
        created_by = str(row.get("created_by") or "")
        if created_by in {
            "strategy_variant_research",
            "strategy_portfolio_research_planner",
            "variant_failure_follow_on",
        }:
            return "strategy_variant_research_replay_repair"
        return "manual_or_legacy_variant_replay_repair"

    def _variant_repair_command(self, row: dict[str, Any], *, replay_owner: str) -> str:
        base = str(row.get("base_strategy_id", "") or "")
        profile = str(row.get("profile_id", "") or "")
        timeframe = str(row.get("timeframe", "") or "")
        if not all((base, profile, timeframe)):
            return "inspect strategy_variant_definitions row; missing strategy/profile/timeframe"
        if replay_owner == "god_cycle_generated_candidate_replay":
            return (
                ".venv-mac/bin/python main.py --research-god-cycle "
                "--max-steps 50 --max-runtime-minutes 60 --no-notify"
            )
        return (
            ".venv-mac/bin/python main.py --run-strategy-variant-research "
            f"--base-strategy {base} --profile-id {profile} --timeframe {timeframe}"
        )

    def _outside_god_cycle_scope_reason(self, row: dict[str, Any]) -> str:
        status = str(row.get("evaluation_status") or "").strip() or "unknown"
        created_by = str(row.get("created_by") or "").strip()
        generation_reason = str(row.get("generation_reason") or "").strip()
        params = self._json_dict(row.get("params_json"))
        notes = self._json_dict(row.get("notes"))
        reason_text = " ".join(
            str(value or "").lower()
            for value in (
                status,
                generation_reason,
                notes.get("research_status"),
                notes.get("lifecycle_status"),
                notes.get("failure_reason"),
                notes.get("selection_reason"),
                notes.get("reason"),
            )
        )
        if "superseded" in reason_text or "duplicate" in reason_text:
            return "already_superseded"
        if "parked" in reason_text or "deprioritise" in reason_text:
            return "parked_strategy"
        if "exhausted" in reason_text:
            return "exhausted_strategy"
        if status in {"needs_full_history_replay", "coverage_unproven"}:
            if created_by in {
                "strategy_variant_research",
                "strategy_portfolio_research_planner",
                "variant_failure_follow_on",
            }:
                return "wrong_replay_path:strategy_variant_research_replay_repair"
            return "missing_full_history_data"
        if created_by == "variant_failure_follow_on":
            return "not_generated_candidate:diagnosis_follow_on_variant"
        if created_by == "strategy_portfolio_research_planner":
            return "not_generated_candidate:portfolio_planner_variant_research"
        if created_by == "strategy_variant_research":
            return "not_generated_candidate:strategy_variant_research_parameter_sweep"
        if params.get("manual_only") or notes.get("manual_only") or "manual" in reason_text:
            return "manual_only_candidate"
        if status not in VARIANT_PENDING_STATUSES:
            return f"invalid_or_legacy_status:{status}"
        return "not_generated_candidate"

    def _generated_candidate_inventory(self) -> dict[str, Any]:
        lister = getattr(self.usage_ledger, "list_strategy_variant_definitions", None)
        if not callable(lister):
            return {
                "total": 0,
                "by_status": {},
                "equity_total": 0,
                "crypto_total": 0,
                "eligible_pending": [],
                "historical_evaluated": [],
                "blocked": [],
                "candidates": [],
            }
        try:
            rows = list(lister())
        except Exception:
            return {
                "total": 0,
                "by_status": {},
                "equity_total": 0,
                "crypto_total": 0,
                "eligible_pending": [],
                "historical_evaluated": [],
                "blocked": [],
                "candidates": [],
            }
        by_status: dict[str, int] = {}
        total = 0
        equity_total = 0
        crypto_total = 0
        candidates: list[dict[str, Any]] = []
        eligible_pending: list[dict[str, Any]] = []
        historical_evaluated: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for row in rows:
            if not self._definition_is_generated_candidate(row):
                continue
            total += 1
            summary = self._generated_definition_summary(row)
            candidates.append(summary)
            status = str(summary.get("status", "") or "unknown")
            by_status[status] = by_status.get(status, 0) + 1
            asset_class = str(summary.get("asset_class", "") or "")
            if asset_class == "equity":
                equity_total += 1
            elif asset_class == "crypto":
                crypto_total += 1
            if status in GENERATED_PENDING_STATUSES:
                eligible_pending.append({**summary, "reason": f"pending_status:{status}"})
            elif status in GENERATED_HISTORICAL_EVALUATED_STATUSES:
                historical_evaluated.append({**summary, "reason": f"historical_status:{status}"})
            else:
                blocked.append({**summary, "reason": f"non_pending_status:{status or 'unknown'}"})
        return {
            "total": total,
            "by_status": by_status,
            "equity_total": equity_total,
            "crypto_total": crypto_total,
            "eligible_pending": eligible_pending,
            "historical_evaluated": historical_evaluated,
            "blocked": blocked,
            "candidates": candidates,
        }

    def _generated_definition_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        params = self._json_dict(row.get("params_json"))
        notes = self._json_dict(row.get("notes"))
        metadata = self._json_dict(params.get("__research_candidate_metadata__"))
        status_values = [
            notes.get("status"),
            notes.get("lifecycle_status"),
            notes.get("research_status"),
            metadata.get("status"),
            metadata.get("lifecycle_status"),
            metadata.get("research_status"),
            metadata.get("evaluation_status"),
            row.get("evaluation_status"),
        ]
        if any(str(value or "") == "near_miss_research_candidate" for value in status_values):
            status = "near_miss_research_candidate"
        else:
            status = str(next((value for value in reversed(status_values) if value), "unknown"))
        near_miss_evidence = self._generated_definition_near_miss_evidence(row=row, metadata=metadata)
        if near_miss_evidence:
            status = "near_miss_research_candidate"
        return {
            "candidate": self._candidate_display(row),
            "candidate_id": str(row.get("variant_id", "") or metadata.get("candidate_id", "") or ""),
            "base_strategy_id": str(row.get("base_strategy_id", "") or ""),
            "profile_id": str(row.get("profile_id", "") or ""),
            "timeframe": str(row.get("timeframe", "") or ""),
            "asset_class": self._definition_generated_asset_class(row),
            "template_id": str(notes.get("template_id") or metadata.get("template_id") or ""),
            "status": status,
            "created_at": str(row.get("created_at", "") or metadata.get("generated_at", "") or ""),
            "latest_evaluation_at": str(row.get("latest_evaluation_at", "") or ""),
            **near_miss_evidence,
        }

    def _generated_definition_near_miss_evidence(
        self,
        *,
        row: dict[str, Any],
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        if not callable(getter):
            return {}
        base = str(row.get("base_strategy_id", "") or "")
        profile = str(row.get("profile_id", "") or "")
        timeframe = str(row.get("timeframe", "") or "")
        candidate_id = str(row.get("variant_id", "") or metadata.get("candidate_id", "") or "")
        if not all((base, profile, timeframe)):
            return {}
        try:
            evaluations = list(
                getter(
                    base_strategy_id=base,
                    profile_id=profile,
                    timeframe=timeframe,
                    limit=500,
                )
            )
        except Exception:
            return {}
        matches: list[dict[str, Any]] = []
        for evaluation in evaluations:
            raw = dict(evaluation.get("raw_json", {}) or {})
            if str(evaluation.get("variant_id", "") or "") == "research-autopilot":
                continue
            if str(evaluation.get("dataset_id", "") or "") == "research_autopilot_step_summary":
                continue
            if str(raw.get("report_type", "") or "") == "research_autopilot_step_summary":
                continue
            diagnostics = dict(raw.get("diagnostics", {}) or {})
            coverage = dict(diagnostics.get("replay_coverage", {}) or {})
            if str(coverage.get("full_available_history_used", "") or "") != "yes":
                continue
            coverage_candidate_id = str(coverage.get("generated_candidate_id", "") or "")
            if candidate_id and coverage_candidate_id and coverage_candidate_id != candidate_id:
                continue
            sample_size = int(evaluation.get("sample_size", coverage.get("outcomes_recorded", 0)) or 0)
            net_return = float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
            win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
            if (
                sample_size >= NEAR_MISS_MIN_SAMPLE_SIZE
                and net_return >= NEAR_MISS_MIN_NET_RETURN_AFTER_COSTS
                and win_rate >= NEAR_MISS_MIN_WIN_RATE
            ):
                matches.append(
                    {
                        "sample_size": sample_size,
                        "net_return_after_costs": net_return,
                        "win_rate": win_rate,
                        "generated_candidate_evidence_at": str(evaluation.get("evaluated_at", "") or ""),
                        "near_miss_evidence_id": str(evaluation.get("evaluation_id", "") or ""),
                    }
                )
        if not matches:
            return {}
        best = max(
            matches,
            key=lambda item: (
                float(item["net_return_after_costs"]),
                float(item["win_rate"]),
                int(item["sample_size"]),
                str(item.get("generated_candidate_evidence_at", "") or ""),
            ),
        )
        return {
            "sample_size": int(best["sample_size"]),
            "net_return_after_costs": float(best["net_return_after_costs"]),
            "win_rate": float(best["win_rate"]),
            "near_miss_evidence_id": str(best.get("near_miss_evidence_id", "") or ""),
            "generated_candidate_evidence_at": str(best.get("generated_candidate_evidence_at", "") or ""),
            "selection_reason": "near_miss_research_candidate_from_full_history_replay",
        }

    def _definition_is_generated_candidate(self, row: dict[str, Any]) -> bool:
        if str(row.get("generation_reason", "") or "") == "research_expansion_candidate":
            return True
        params = self._json_dict(row.get("params_json"))
        notes = self._json_dict(row.get("notes"))
        metadata = self._json_dict(params.get("__research_candidate_metadata__"))
        return bool(metadata or notes.get("template_id") or str(row.get("variant_id", "") or "").startswith("generated."))

    def _definition_generated_asset_class(self, row: dict[str, Any]) -> str:
        params = self._json_dict(row.get("params_json"))
        notes = self._json_dict(row.get("notes"))
        metadata = self._json_dict(params.get("__research_candidate_metadata__"))
        asset = str(metadata.get("asset_class") or notes.get("asset_class") or "").strip().lower()
        if asset:
            return asset
        base = str(row.get("base_strategy_id", "") or "")
        if base.startswith("crypto_") or base.startswith("crypto."):
            return "crypto"
        if base in {
            "momentum.volatility_breakout",
            "mean_reversion.snapback",
            "liquidity_probe.steady_flow",
        }:
            return "equity"
        return ""

    def _json_dict(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        if not isinstance(value, str) or not value.strip():
            return {}
        try:
            decoded = json.loads(value)
        except Exception:
            return {}
        return dict(decoded) if isinstance(decoded, dict) else {}

    def _merge_autopilot_reports(self, reports: list[dict[str, Any]]) -> dict[str, Any]:
        if not reports:
            return {
                "research_autopilot_status": "stopped_without_execution",
                "steps_run": 0,
                "stop_reason": "no_alternative_candidate",
                "last_result_status": "not_run",
                "step_log": [],
                "paper_trading_allowed": "no",
                "paper_candidate_status": "blocked",
            }
        merged = dict(reports[-1])
        steps: list[dict[str, Any]] = []
        seen_steps: set[tuple[str, str, str, str]] = set()
        for report in reports:
            for raw_step in list(report.get("step_log", []) or []):
                step = dict(raw_step)
                step_key = (
                    str(step.get("evidence_id", "") or ""),
                    str(step.get("candidate", "") or step.get("before_candidate", "") or ""),
                    str(step.get("command", "") or ""),
                    str(step.get("primary_flag", "") or ""),
                )
                if step_key in seen_steps:
                    continue
                seen_steps.add(step_key)
                step["step_number"] = len(steps) + 1
                steps.append(step)
        merged["step_log"] = steps
        reported_steps = sum(int(report.get("steps_run", 0) or 0) for report in reports)
        merged["steps_run"] = len(steps) if steps else reported_steps
        generated_failures: list[dict[str, Any]] = []
        for report in reports:
            generated_failures.extend(dict(item) for item in list(report.get("generated_idea_failures", []) or []))
        merged["generated_idea_failures"] = self._dedupe_idea_summaries(generated_failures)
        merged["autopilot_rounds"] = len(reports)
        merged["autopilot_round_reports"] = reports
        if steps:
            merged["last_candidate"] = str(steps[-1].get("candidate", "") or merged.get("last_candidate", "") or "")
            merged["last_command"] = str(steps[-1].get("command", "") or merged.get("last_command", "") or "")
            merged["last_result_status"] = str(steps[-1].get("result_status", "") or merged.get("last_result_status", "") or "")
        return merged

    def _merge_strategy_idea_generation_reports(self, reports: list[dict[str, Any]]) -> dict[str, Any]:
        if not reports:
            return {}
        merged = dict(reports[-1])
        generated: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for report in reports:
            generated.extend(dict(item) for item in list(report.get("generated_candidate_specs", []) or []))
            rejected.extend(dict(item) for item in list(report.get("rejected_generated_candidate_specs", []) or []))
        merged["generated_candidate_specs"] = self._dedupe_ideas(generated)
        merged["rejected_generated_candidate_specs"] = self._dedupe_ideas(rejected)
        merged["generation_rounds"] = len(reports)
        merged["ideas_generated_count"] = len(merged["generated_candidate_specs"]) + len(
            merged["rejected_generated_candidate_specs"]
        )
        merged["ideas_queued_count"] = len(
            [
                item for item in merged["generated_candidate_specs"]
                if str(item.get("status", "") or "") in GENERATED_PENDING_STATUSES
            ]
        )
        merged["ideas_rejected_count"] = len(merged["rejected_generated_candidate_specs"])
        templates_available: list[str] = []
        templates_used: list[str] = []
        exhausted_templates: list[str] = []
        failure_counts: dict[str, int] = {}
        skip_counts: dict[str, int] = {}
        for report in reports:
            for key, target in (
                ("templates_available", templates_available),
                ("templates_used", templates_used),
                ("exhausted_templates", exhausted_templates),
            ):
                for item in list(report.get(key, []) or []):
                    text = str(item or "")
                    if text and text not in target:
                        target.append(text)
            for key, target in (
                ("generation_failure_category_counts", failure_counts),
                ("generation_skip_reason_counts", skip_counts),
            ):
                for name, value in dict(report.get(key, {}) or {}).items():
                    target[str(name)] = target.get(str(name), 0) + int(value or 0)
        merged["templates_available"] = templates_available
        merged["templates_available_count"] = len(templates_available)
        merged["templates_used"] = templates_used
        merged["templates_used_count"] = len(templates_used)
        merged["template_space_total"] = max(int(report.get("template_space_total", 0) or 0) for report in reports)
        merged["template_space_consumed"] = sum(int(report.get("template_space_consumed", 0) or 0) for report in reports)
        merged["template_space_rejected_preflight"] = sum(
            int(report.get("template_space_rejected_preflight", 0) or 0) for report in reports
        )
        merged["remaining_generation_capacity"] = int(reports[-1].get("remaining_generation_capacity", 0) or 0)
        merged["current_generation_capacity_used"] = sum(
            int(report.get("current_generation_capacity_used", 0) or 0) for report in reports
        )
        merged["current_generation_capacity_remaining"] = int(
            reports[-1].get("current_generation_capacity_remaining", merged["remaining_generation_capacity"]) or 0
        )
        merged["template_space_remaining_after_historical"] = int(
            reports[-1].get("template_space_remaining_after_historical", 0) or 0
        )
        merged["template_space_exhausted"] = str(reports[-1].get("template_space_exhausted", "no") or "no")
        merged["exhausted_templates"] = exhausted_templates
        merged["generation_failure_category_counts"] = failure_counts
        merged["generation_skip_reason_counts"] = skip_counts
        decisions: list[dict[str, Any]] = []
        for report in reports:
            decisions.extend(dict(item) for item in list(report.get("template_candidate_decisions", []) or []))
        merged["template_candidate_decisions"] = self._dedupe_idea_summaries(decisions)
        return merged

    def _generated_idea_stop_reason(
        self,
        *,
        generation: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> str:
        if not generation:
            return ""
        if self._planner_has_executable_research_action(final_planner):
            return ""
        if self._has_coverage_unproven_generated_path(generation=generation, final_planner=final_planner):
            return "generated_candidates_need_full_history_replay"
        if str(generation.get("template_space_exhausted", "") or "") == "yes":
            return "generated_template_space_exhausted"
        current_rejections = list(generation.get("rejected_generated_candidate_specs", []) or [])
        categories = dict(generation.get("generation_failure_category_counts", {}) or {})
        skips = dict(generation.get("generation_skip_reason_counts", {}) or {})
        category_names = {str(key) for key, value in categories.items() if int(value or 0) > 0}
        skip_names = {str(key) for key, value in skips.items() if int(value or 0) > 0}
        performance_rejections = [
            item for item in current_rejections
            if "performance_bad" in str(item.get("failure_category", "") or item.get("failure_reason", "") or "")
        ]
        if performance_rejections:
            return "generated_ideas_rejected_for_performance"
        if category_names & {"missing_data", "insufficient_signals", "unsupported_timeframe"}:
            return "generated_ideas_insufficient_data"
        if category_names & {
            "missing_strategy_implementation",
            "planner_cannot_map_generated_profile",
            "replay_command_failed",
            "invalid_parameter_set",
            "unsupported_asset_class",
        }:
            return "generated_ideas_unexecutable"
        return ""

    def _has_coverage_unproven_generated_path(
        self,
        *,
        generation: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> bool:
        skip_names = {
            str(key)
            for key, value in dict(generation.get("generation_skip_reason_counts", {}) or {}).items()
            if int(value or 0) > 0
        }
        if any("coverage_unproven" in item or "needs_full_history" in item for item in skip_names):
            return True
        # Generation specs are captured before replay and keep their initial
        # queued/needs_full_history status after the cycle processes them.
        # The post-run planner/runtime summaries below are the authoritative
        # source for whether coverage remains unproven.
        for item in list(final_planner.get("ranked_strategies", []) or []):
            metadata = dict(item.get("generated_candidate_metadata") or {})
            lifecycle = str(item.get("generated_candidate_lifecycle_status", "") or "")
            status = str(item.get("research_status", "") or "")
            evaluation_status = str(metadata.get("evaluation_status", "") or "")
            if {lifecycle, status, evaluation_status} & {"needs_full_history_replay", "coverage_unproven"}:
                return True
            runtime_summary = dict(item.get("generated_candidate_runtime_summary") or {})
            if str(runtime_summary.get("full_available_history_used", "") or "") == "no":
                return True
        return False

    def _generated_idea_no_advance_reason(
        self,
        *,
        generation: dict[str, Any],
        stop_reason: str,
    ) -> str:
        exhausted = ", ".join(list(generation.get("exhausted_templates", []) or []))
        if stop_reason == "generated_template_space_exhausted":
            return (
                "all executable generated-template parameter combinations are already consumed"
                + (f": {exhausted}" if exhausted else "")
            )
        if stop_reason == "generated_candidates_need_full_history_replay":
            return "generated candidates remain coverage-unproven and must be replayed against full available history"
        return f"generated idea generation stopped with {stop_reason}"

    def _dedupe_ideas(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        deduped: dict[str, dict[str, Any]] = {}
        for item in items:
            candidate = self._candidate_display(item) or str(item.get("candidate_id", "") or "")
            if not candidate:
                continue
            deduped[candidate] = item
        return list(deduped.values())

    def _should_trigger_strategy_idea_generation(
        self,
        *,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> bool:
        if self._paper_candidate_found(autopilot_report=autopilot_report, final_planner=final_planner):
            return False
        if str(self._best_candidate(autopilot_report=autopilot_report, final_planner=final_planner).get("status", "") or "") != "none":
            return False
        steps = list(autopilot_report.get("step_log", []) or [])
        if any(str(step.get("primary_flag", "") or "") == "--research-expansion-planner" for step in steps):
            return False
        if dict(final_planner.get("next_actionable_research_candidate") or {}):
            return False
        under_tested = self._under_tested(final_planner=final_planner)
        stop_reason = str(autopilot_report.get("stop_reason", "") or "")
        generated_replay_prep_blocker = (
            stop_reason == "stopped_because_replay_prep_did_not_unlock_candidate"
            and bool(under_tested)
            and all(self._looks_like_generated_candidate(str(item.get("candidate", "") or "")) for item in under_tested)
        )
        if under_tested and not generated_replay_prep_blocker:
            return False
        if list(final_planner.get("generated_candidate_specs", []) or []):
            return False
        if stop_reason in {
            "stopped_because_strategy_universe_exhausted",
            "stopped_because_replay_prep_did_not_unlock_candidate",
            "no_alternative_candidate",
        }:
            return True
        return str(final_planner.get("portfolio_research_status", "") or "") == "no_actionable_candidate"

    def _build_strategy_idea_generation_report(self, *, options: ResearchGodCycleOptions) -> dict[str, Any]:
        try:
            try:
                return self.expansion_factory().build_report(
                    idea_batch_size=options.idea_batch_size,
                    max_generated_ideas=options.max_generated_ideas,
                )
            except TypeError as exc:
                if "unexpected keyword" not in str(exc):
                    raise
                return self.expansion_factory().build_report()
        except Exception as exc:
            return {
                "title": "Research Expansion Planner",
                "strategy_idea_generation_status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "generated_candidate_specs": [],
                "paper_trading_allowed": "no",
                "live_state": "unchanged",
                "threshold_state": "unchanged",
                "promotion_policy_state": "unchanged",
            }

    def _build_template_registry_report(self, *, max_generated_ideas: int) -> dict[str, Any]:
        try:
            expander = self.expansion_factory()
            reporter = getattr(expander, "template_registry_report", None)
            if not callable(reporter):
                return {}
            try:
                return dict(reporter(max_generated_ideas=max_generated_ideas))
            except TypeError as exc:
                if "unexpected keyword" not in str(exc):
                    raise
                return dict(reporter())
        except Exception as exc:
            return {
                "template_registry_snapshot_status": "error",
                "template_registry_snapshot_error": f"{type(exc).__name__}: {exc}",
                "templates_available": [],
                "templates_available_count": 0,
                "crypto_templates_available": [],
                "crypto_templates_available_count": 0,
                "equity_templates_available": [],
                "equity_templates_available_count": 0,
            }

    def _apply_notification_result(
        self,
        *,
        report: dict[str, Any],
        notification_result: dict[str, Any],
    ) -> None:
        result = dict(notification_result or {})
        status = {
            "email_requested": "yes" if result.get("email_requested") else "no",
            "email_sent": "yes" if result.get("email_sent") else "no",
            "email_failed_reason": str(result.get("email_failed_reason", "") or result.get("email_error", "") or ""),
            "slack_requested": "yes" if result.get("slack_requested") else "no",
            "slack_sent": "yes" if result.get("slack_sent") else "no",
            "slack_failed_reason": str(result.get("slack_failed_reason", "") or result.get("slack_error", "") or ""),
        }
        report["notification_result"] = result
        report["notification_status"] = status
        report["email_requested"] = status["email_requested"]
        report["email_sent"] = status["email_sent"]
        report["email_failed_reason"] = status["email_failed_reason"]
        report["slack_requested"] = status["slack_requested"]
        report["slack_sent"] = status["slack_sent"]
        report["slack_failed_reason"] = status["slack_failed_reason"]

    def _write_report_artifact(
        self,
        *,
        report: dict[str, Any],
        rendered_text: str,
        started: datetime,
    ) -> Path:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = started.strftime("%Y%m%d-%H%M%S")
        digest = sha1(
            json.dumps(
                {
                    "started": started.isoformat(),
                    "verdict": report.get("final_verdict", ""),
                    "steps": report.get("strategies_tested", []),
                    "stop_reason": report.get("stop_reason", ""),
                },
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:10]
        path = self.report_dir / f"research-god-cycle-{stamp}-{digest}.md"
        path.write_text(rendered_text, encoding="utf-8")
        return path

    def _persist_final_checkpoint(self, *, report: dict[str, Any], started: datetime) -> None:
        recorder = getattr(self.usage_ledger, "record_strategy_variant_evaluation", None)
        if not callable(recorder):
            return
        stable_payload = {
            "run_started_at": report.get("run_started_at", ""),
            "final_verdict": report.get("final_verdict", ""),
            "stop_reason": report.get("stop_reason", ""),
            "steps": report.get("strategies_tested", []),
            "paper_candidate_found": report.get("paper_candidate_found", "no"),
            "strategy_pool_exhausted": report.get("strategy_pool_exhausted", "no"),
            "new_strategy_ideas": report.get("new_strategy_ideas", {}),
            "report_artifact_path": report.get("report_artifact_path", ""),
        }
        digest = sha1(json.dumps(stable_payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
        try:
            recorder(
                evaluation_id=f"research-god-cycle:{digest}",
                variant_id="research-god-cycle",
                base_strategy_id="portfolio",
                profile_id="god_cycle",
                timeframe="research",
                replay_id=f"research-god-cycle-{started.strftime('%Y%m%d-%H%M%S')}",
                dataset_id="research_god_cycle_final_report",
                asset_class="mixed",
                symbols_tested=[],
                sample_size=0,
                gross_return=0.0,
                net_return_after_costs=0.0,
                fees_cost=0.0,
                spread_cost=0.0,
                slippage_cost=0.0,
                win_rate=0.0,
                drawdown=None,
                baseline_variant_id="",
                baseline_strategy_key="portfolio/god_cycle/research",
                baseline_net_return_after_costs=0.0,
                baseline_win_rate=0.0,
                beats_baseline=False,
                beats_thresholds=False,
                recommended_status="evaluated",
                evaluated_at=started,
                notes=SAFETY_STATEMENT,
                raw={
                    "report_type": "research_god_cycle_final_report",
                    **report,
                    "idempotency_digest": digest,
                },
            )
        except Exception as exc:
            message = str(exc).lower()
            if "unique" in message or "duplicate" in message or "primary key" in message:
                report["final_checkpoint_status"] = "already_recorded"
                return
            report["final_checkpoint_status"] = "failed"
            report["final_checkpoint_error"] = f"{type(exc).__name__}: {exc}"
        else:
            report["final_checkpoint_status"] = "recorded"

    def _notify_if_needed(
        self,
        *,
        report: dict[str, Any],
        rendered_text: str,
        rendered_html: str,
        options: ResearchGodCycleOptions,
    ) -> dict[str, Any]:
        result = {
            "requested": bool(options.notify),
            "email_requested": False,
            "email_sent": False,
            "email_failed_reason": "",
            "slack_requested": False,
            "slack_sent": False,
            "slack_failed_reason": "",
            "email_error": "",
            "slack_error": "",
            "skipped_reason": "",
        }
        if not options.notify:
            result["skipped_reason"] = "no_notify_requested"
            return result
        if options.automatic and not options.notify_test and not self._meaningful_for_auto_notify(report):
            result["skipped_reason"] = "automatic_cycle_not_meaningful"
            return result
        email_client = self.email_client or self._default_email_client()
        if email_client is not None:
            result["email_requested"] = True
            try:
                email_client.send_message(
                    subject=self.email_subject(report=report),
                    body=rendered_text,
                    html_body=rendered_html,
                    from_address=str(getattr(self.config, "smtp_from", "") or ""),
                    to_addresses=tuple(getattr(self.config, "smtp_to", ()) or ()),
                )
            except TypeError:
                try:
                    email_client.send_message(
                        subject=self.email_subject(report=report),
                        body=rendered_text,
                        from_address=str(getattr(self.config, "smtp_from", "") or ""),
                        to_addresses=tuple(getattr(self.config, "smtp_to", ()) or ()),
                    )
                    result["email_sent"] = True
                except Exception as exc:
                    result["email_error"] = f"{type(exc).__name__}: {exc}"
                    result["email_failed_reason"] = result["email_error"]
            except Exception as exc:
                result["email_error"] = f"{type(exc).__name__}: {exc}"
                result["email_failed_reason"] = result["email_error"]
            else:
                result["email_sent"] = True
        slack_client = self.slack_client or self._default_slack_client()
        if slack_client is not None:
            result["slack_requested"] = True
            try:
                slack_client.post_message(self.render_slack(report=report))
            except Exception as exc:
                result["slack_error"] = f"{type(exc).__name__}: {exc}"
                result["slack_failed_reason"] = result["slack_error"]
            else:
                result["slack_sent"] = True
        if email_client is None and slack_client is None:
            result["skipped_reason"] = "notification_channels_not_configured"
        return result

    def _default_email_client(self) -> SmtpEmailClient | None:
        if not str(getattr(self.config, "smtp_host", "") or "").strip():
            return None
        if not str(getattr(self.config, "smtp_from", "") or "").strip():
            return None
        if not tuple(getattr(self.config, "smtp_to", ()) or ()):
            return None
        return SmtpEmailClient(
            host=str(getattr(self.config, "smtp_host", "") or ""),
            port=int(getattr(self.config, "smtp_port", 465) or 465),
            username=str(getattr(self.config, "smtp_user", "") or ""),
            password=str(getattr(self.config, "smtp_pass", "") or ""),
            use_ssl=bool(getattr(self.config, "smtp_use_ssl", True)),
            timeout_seconds=int(getattr(self.config, "smtp_timeout_seconds", 10) or 10),
        )

    def _default_slack_client(self) -> SlackWebhookClient | None:
        webhook = str(getattr(self.config, "slack_webhook_url", "") or "").strip()
        if not webhook:
            return None
        return SlackWebhookClient(
            webhook_url=webhook,
            timeout_seconds=int(getattr(self.config, "slack_request_timeout_seconds", 5) or 5),
        )

    def _meaningful_for_auto_notify(self, report: dict[str, Any]) -> bool:
        return (
            int(report.get("steps_run", 0) or 0) > 0
            or report.get("paper_candidate_found") == "yes"
            or report.get("strategy_pool_exhausted") == "yes"
            or report.get("blocker_or_error") == "yes"
        )

    def _paper_candidate_found(
        self,
        *,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> bool:
        current_paper_candidate = self._summary_has_identity(autopilot_report.get("current_paper_candidate"))
        if str(autopilot_report.get("paper_candidate_status", "") or "") in PAPER_ELIGIBLE_REPORT_STATUSES:
            return True
        if current_paper_candidate and str(autopilot_report.get("paper_trading_allowed", "") or "") == "yes":
            return True
        for key in ("current_known_best_candidate", "next_paper_candidate"):
            candidate = dict(final_planner.get(key) or {})
            if self._candidate_paper_eligible(candidate=candidate, final_planner=final_planner):
                return True
        return False

    def _paper_execution_state(
        self,
        *,
        autopilot_report: dict[str, Any],
        paper_candidate_found: bool,
    ) -> dict[str, Any]:
        current_paper_candidate = str(autopilot_report.get("current_paper_candidate", "") or "").strip()
        enabled_exact_variant_id = str(
            autopilot_report.get("enabled_exact_variant_id", "")
            or autopilot_report.get("enabled_variant_id", "")
            or ""
        ).strip()
        paper_candidate_status = str(autopilot_report.get("paper_candidate_status", "") or "").strip()
        paper_approval_readiness = str(
            autopilot_report.get("paper_approval_readiness", "") or ""
        ).strip()
        paper_trading_allowed = "yes" if str(
            autopilot_report.get("paper_trading_allowed", "") or ""
        ) == "yes" else "no"
        paper_runtime_allowed = str(
            autopilot_report.get("paper_runtime_allowed", "") or paper_trading_allowed
        ).strip() or "no"
        live_trading_allowed = "yes" if str(
            autopilot_report.get("live_trading_allowed", "") or ""
        ) == "yes" else "no"
        exact_variant_enabled = "yes" if (
            enabled_exact_variant_id
            or str(autopilot_report.get("enabled_exact_variant_exists", "") or "") == "yes"
        ) else "no"
        paper_orders_count = self._optional_int(autopilot_report.get("paper_orders_placed", ""))
        paper_orders_placed: Any = (
            paper_orders_count
            if paper_orders_count is not None
            else str(autopilot_report.get("paper_orders_placed", "") or "")
        )
        exact_candidate_already_paper_approved = (
            paper_candidate_found
            and paper_candidate_status == "approved"
            and paper_approval_readiness == "approved"
            and paper_trading_allowed == "yes"
            and exact_variant_enabled == "yes"
        )
        manual_approval_required = (
            paper_candidate_found
            and not exact_candidate_already_paper_approved
        )
        raw_operator_action = str(
            autopilot_report.get("next_required_operator_action", "") or ""
        ).strip()
        if exact_candidate_already_paper_approved:
            if paper_orders_count == 0:
                next_operator_action = (
                    "Monitor exact paper candidate; paper is approved/armed but no paper orders "
                    "have been placed yet."
                )
            else:
                next_operator_action = "Monitor exact paper candidate; paper is approved/armed."
            if not raw_operator_action:
                raw_operator_action = "monitor_exact_paper_candidate"
        elif manual_approval_required:
            next_operator_action = "Gary manual approval required before paper trading."
            if not raw_operator_action:
                raw_operator_action = "manual_paper_approval_required"
        else:
            next_operator_action = raw_operator_action

        state: dict[str, Any] = {
            "candidate_found": "yes" if paper_candidate_found else "no",
            "current_paper_candidate": current_paper_candidate,
            "enabled_exact_variant_id": enabled_exact_variant_id,
            "paper_candidate_status": paper_candidate_status,
            "paper_approval_readiness": paper_approval_readiness,
            "paper_trading_allowed": paper_trading_allowed,
            "paper_runtime_allowed": paper_runtime_allowed,
            "paper_orders_placed": paper_orders_placed,
            "live_trading_allowed": live_trading_allowed,
            "exact_variant_enabled": exact_variant_enabled,
            "exact_candidate_already_paper_approved": (
                "yes" if exact_candidate_already_paper_approved else "no"
            ),
            "exact_variant_enabled_and_paper_allowed": (
                "yes"
                if exact_candidate_already_paper_approved
                else "no"
            ),
            "manual_approval_required": "yes" if manual_approval_required else "no",
            "next_required_operator_action": raw_operator_action,
            "next_operator_action": next_operator_action,
        }
        recent_attempts = autopilot_report.get("recent_paper_order_attempts", "")
        if str(recent_attempts or "").strip():
            state["recent_paper_order_attempts"] = recent_attempts
        if exact_candidate_already_paper_approved and paper_orders_count == 0:
            state["paper_order_waiting_status"] = (
                "Paper is armed, waiting for a matching live proposal and runtime CFO/execution gates."
            )
        if live_trading_allowed != "yes":
            state["live_trading_status"] = "Live remains disabled/not approved."
        return state

    def _optional_int(self, value: Any) -> int | None:
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _final_verdict(
        self,
        *,
        dry_run: bool,
        paper_candidate_found: bool,
        strategy_pool_exhausted: bool,
        blocked_or_error: bool,
        steps_run: int,
        stop_reason: str,
    ) -> str:
        if dry_run:
            return "Dry Run - Planned Safe Research Action"
        if paper_candidate_found:
            return "Paper Candidate Found"
        if stop_reason == "loop_detected":
            return "No Paper Candidate Found - stopped due to loop_detected"
        if blocked_or_error:
            return "No Paper Candidate Found - blocked/error"
        if strategy_pool_exhausted:
            return "Strategy Pool Exhausted"
        if steps_run > 0:
            return "No Candidate Found"
        return "No Safe Action"

    def _best_candidate(
        self,
        *,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> dict[str, Any]:
        candidate = (
            dict(final_planner.get("current_known_best_candidate") or {})
            or dict(final_planner.get("next_actionable_research_candidate") or {})
            or dict(final_planner.get("next_paper_candidate") or {})
            or self._candidate_from_key(str(autopilot_report.get("current_known_best_candidate", "") or ""))
        )
        ranked_match = self._matching_ranked_candidate(candidate, final_planner)
        merged = {**candidate, **ranked_match}
        if not self._viable_best_candidate(merged):
            return {
                "strategy": "",
                "profile": "",
                "timeframe": "",
                "asset_class": "",
                "sample_size": 0,
                "net_return_after_costs": 0.0,
                "win_rate": 0.0,
                "drawdown": None,
                "status": "none",
                "reason": "No viable candidate found.",
            }
        return {
            "strategy": str(merged.get("base_strategy_id", "") or ""),
            "profile": str(merged.get("profile_id", "") or ""),
            "timeframe": str(merged.get("timeframe", "") or ""),
            "asset_class": self._asset_class(merged),
            "sample_size": int(merged.get("latest_sample_size", merged.get("sample_size", 0)) or 0),
            "net_return_after_costs": float(
                merged.get("latest_net_return_after_costs", merged.get("net_return_after_costs", 0.0)) or 0.0
            ),
            "win_rate": float(merged.get("win_rate", 0.0) or 0.0),
            "drawdown": merged.get("drawdown"),
            "status": str(merged.get("research_status", merged.get("status", "")) or ""),
            "reason": str(
                merged.get("planner_reason", "")
                or final_planner.get("next_actionable_research_reason", "")
                or final_planner.get("why_not_selected_for_paper", "")
                or ""
            ),
        }

    def _matching_ranked_candidate(
        self,
        candidate: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> dict[str, Any]:
        if not candidate:
            return {}
        for item in list(final_planner.get("ranked_strategies", []) or []):
            if all(
                str(item.get(key, "") or "") == str(candidate.get(key, "") or "")
                for key in ("base_strategy_id", "profile_id", "timeframe")
            ):
                return dict(item)
        return {}

    def _viable_best_candidate(self, candidate: dict[str, Any]) -> bool:
        if not candidate:
            return False
        status = str(candidate.get("research_status", candidate.get("status", "")) or "")
        if status in NON_VIABLE_BEST_STATUSES:
            return False
        sample_size = int(candidate.get("latest_sample_size", candidate.get("sample_size", 0)) or 0)
        net_return = float(
            candidate.get("latest_net_return_after_costs", candidate.get("net_return_after_costs", 0.0))
            or 0.0
        )
        if sample_size < 30:
            return False
        if net_return <= 0.0:
            return False
        return True

    def _strategies_tested(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for step in steps:
            candidate = str(step.get("candidate", "") or step.get("before_candidate", "") or "portfolio")
            rows.append(
                {
                    "candidate": candidate,
                    "strategy_family": str(step.get("before_candidate", "") or "").split("/", 1)[0],
                    "profile": self._identity_part(step, 1),
                    "timeframe": self._identity_part(step, 2),
                    "asset_class": self._asset_class(self._candidate_from_key(candidate)),
                    "action": str(step.get("primary_flag", "") or step.get("before_action", "") or ""),
                    "result": str(step.get("result_status", "") or ""),
                    "evidence_id": str(step.get("evidence_id", "") or ""),
                    "status_after": str(step.get("paper_candidate_status_after", "") or step.get("after_action", "") or ""),
                }
            )
        return rows

    def _rejected_or_exhausted(
        self,
        *,
        steps: list[dict[str, Any]],
        final_planner: dict[str, Any],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for step in steps:
            classification = str(step.get("classification_applied", "") or "")
            if classification:
                candidate = str(step.get("candidate", "") or step.get("before_candidate", "") or "")
                if not candidate:
                    continue
                rows.append(
                    {
                        "candidate": candidate,
                        "reason": str(step.get("classification_reason", "") or classification),
                        "parked_until": "new_data",
                    }
                )
        for key in ("bad_strategies", "deprioritised_strategies", "stopped_failed_branches"):
            for item in list(final_planner.get(key, []) or []):
                candidate = self._candidate_display(item)
                if not candidate:
                    continue
                rows.append(
                    {
                        "candidate": candidate,
                        "reason": str(item.get("research_status", "") or item.get("stability_verdict", "") or key),
                        "parked_until": str(item.get("parked_until", "") or ""),
                    }
                )
        deduped: dict[str, dict[str, Any]] = {}
        for row in rows:
            candidate = str(row.get("candidate", "") or "")
            if not candidate:
                continue
            deduped.setdefault(candidate, row)
        return list(deduped.values())

    def _under_tested(self, *, final_planner: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key, missing in (
            ("untested_strategies", "initial replay evidence"),
            ("data_gap_strategies", "historical bars or replay-ready cache"),
            ("promising_but_failed_audit", "wider paper-candidate audit evidence"),
        ):
            for item in list(final_planner.get(key, []) or []):
                rows.append(
                    {
                        "candidate": self._candidate_display(item),
                        "missing_evidence": missing,
                        "next_action": self._candidate_specific_next_action(item),
                    }
                )
        return [row for row in rows if row.get("candidate")]

    def _new_strategy_ideas(
        self,
        *,
        steps: list[dict[str, Any]],
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
        strategy_idea_generation: dict[str, Any] | None = None,
        initial_generated_inventory: dict[str, Any] | None = None,
        template_registry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        expansion_step = any(str(step.get("primary_flag", "") or "") == "--research-expansion-planner" for step in steps)
        expansion = dict(final_planner.get("research_expansion", {}) or {})
        generation = dict(strategy_idea_generation or {})
        registry = dict(template_registry or {})
        template_source = (
            generation
            if int(generation.get("templates_available_count", 0) or 0) > 0
            else registry
        )
        generated = list(generation.get("generated_candidate_specs", []) or final_planner.get("generated_candidate_specs", []) or [])
        rejected_generated = list(generation.get("rejected_generated_candidate_specs", []) or [])
        ideas = [self._strategy_idea_summary(item) for item in generated]
        ideas = [item for item in ideas if item.get("candidate")]
        rejected_ideas = [self._strategy_idea_failure_summary(item) for item in rejected_generated]
        rejected_ideas = [item for item in rejected_ideas if item.get("candidate")]
        processed_ideas = self._dedupe_idea_summaries(
            [
                *self._processed_generated_ideas(steps),
                *[
                    self._strategy_idea_failure_summary(item)
                    for item in list(autopilot_report.get("generated_idea_failures", []) or [])
                ],
            ]
        )
        processed_rejections = [
            item for item in processed_ideas
            if str(item.get("status", "") or "") in {
                "failed_replay_prep",
                "rejected_generated_idea",
                "unexecutable",
            }
        ]
        all_rejected = self._dedupe_idea_summaries([*rejected_ideas, *processed_rejections])
        bad_performance = [
            item for item in [*all_rejected, *processed_ideas]
            if "performance_bad" in str(item.get("failure_category", "") or item.get("failure_reason", "") or "")
        ]
        too_little_sample = [
            item for item in [*all_rejected, *processed_ideas]
            if any(
                token in str(item.get("failure_category", "") or item.get("failure_reason", "") or "")
                for token in (
                    "insufficient_sample",
                    "insufficient_signals",
                    "insufficient_data",
                    "zero_sample",
                    "sample_size=0",
                )
            )
        ]
        unexecutable = [
            item for item in all_rejected
            if str(item.get("failure_category", "") or "") in {
                "missing_strategy_implementation",
                "planner_cannot_map_generated_profile",
                "replay_command_failed",
                "invalid_parameter_set",
                "unsupported_asset_class",
                "unsupported_timeframe",
                "missing_data",
            }
        ]
        category_groups = self._generated_idea_category_groups(
            processed_ideas=processed_ideas,
            all_rejected=all_rejected,
        )
        initial_inventory = dict(initial_generated_inventory or {})
        full_history_processed = self._full_history_replayed_generated_ideas(processed_ideas)
        preflight_passed = [
            item for item in generated
            if str(item.get("preflight_status", "") or "") in {"passed", ""}
            and str(item.get("failure_category", "") or "") == ""
        ]
        created_this_run = [
            item for item in [*generated, *rejected_generated]
            if str(item.get("created_this_run", "yes") or "yes") != "no"
        ]
        selected_existing = [
            item for item in [*generated, *rejected_generated]
            if str(item.get("created_this_run", "yes") or "yes") == "no"
        ]
        created = ", ".join(item["candidate"] for item in ideas)
        generation_triggered = bool(generation) or expansion_step or bool(generated)
        queued = any(str(item.get("status", "") or "") in GENERATED_PENDING_STATUSES for item in ideas)
        template_space_exhausted = str(generation.get("template_space_exhausted", "no") or "no")
        queue_section = self._generated_candidate_queue_section(
            initial_inventory=initial_inventory,
            generated=generated,
            rejected_generated=rejected_generated,
            processed_ideas=processed_ideas,
            final_planner=final_planner,
            autopilot_report=autopilot_report,
        )
        unresolved_eligible_count = int(
            queue_section.get("eligible_pending_generated_candidates_count", 0) or 0
        )
        deferred_only_count = int(queue_section.get("deferred_this_run_count", 0) or 0)
        max_generated_ideas = int(
            generation.get("max_generated_ideas", registry.get("max_generated_ideas", 25)) or 25
        )
        if generation:
            remaining_generation_capacity = int(generation.get("remaining_generation_capacity", 0) or 0)
            capacity_reason = "generation_reported_capacity"
        else:
            remaining_generation_capacity = max(0, max_generated_ideas - unresolved_eligible_count)
            capacity_reason = (
                "unresolved_eligible_generated_candidates_consume_capacity"
                if unresolved_eligible_count
                else "generation_not_triggered_capacity_available"
            )
        more_next_cycle = (
            "yes"
            if generation_triggered
            and not queued
            and unresolved_eligible_count == 0
            and not dict(final_planner.get("next_actionable_research_candidate") or {})
            and remaining_generation_capacity > 0
            and template_space_exhausted != "yes"
            else "no"
        )
        next_eligible = next(iter(list(queue_section.get("eligible_pending_generated_candidates", []) or [])), {})
        next_deferred = next(iter(list(queue_section.get("deferred_this_run", []) or [])), {})
        generated_queue_drain_required = "yes" if unresolved_eligible_count > 0 else "no"
        template_space_remaining_after_historical = int(
            generation.get("template_space_remaining_after_historical", 0) or 0
        )
        if next_eligible:
            research_next_cycle = "yes_generated_candidate_pending"
            generation_pause_reason = "drain_unresolved_generated_candidates_before_new_generation"
        elif more_next_cycle == "yes":
            research_next_cycle = "yes_new_generation_scheduled"
            generation_pause_reason = ""
        elif remaining_generation_capacity > 0 and int(template_source.get("templates_available_count", 0) or 0) > 0:
            research_next_cycle = "yes_generation_capacity_available"
            generation_pause_reason = "" if deferred_only_count else "generation_not_triggered_this_cycle"
        elif template_space_exhausted == "yes" or template_space_remaining_after_historical == 0:
            research_next_cycle = "blocked_template_space_unavailable"
            generation_pause_reason = "template_space_unavailable_after_historical_candidates"
        else:
            research_next_cycle = "blocked_no_pending_candidate_or_generation_path"
            generation_pause_reason = "no_pending_generated_candidate_and_no_new_generation_scheduled"
        return {
            "triggered": "yes" if generation_triggered else "no",
            "created_or_selected": created,
            "queued_for_research": "yes" if queued or expansion_step else "no",
            "ideas_generated_count": int(generation.get("ideas_generated_count", len(generated) + len(rejected_generated)) or 0),
            "ideas_queued_count": int(generation.get("ideas_queued_count", len(ideas)) or 0),
            "ideas_processed_count": len(processed_ideas),
            "ideas_rejected_as_unexecutable_count": len(all_rejected),
            "generated_candidates_available_before_run": int(initial_inventory.get("total", 0) or 0),
            "generated_candidate_statuses_before_run": dict(initial_inventory.get("by_status", {}) or {}),
            "idea_batch_size": int(generation.get("idea_batch_size", 5) or 5),
            "max_generated_ideas": max_generated_ideas,
            "templates_available": list(template_source.get("templates_available", []) or []),
            "templates_available_count": int(template_source.get("templates_available_count", 0) or 0),
            "crypto_templates_available": list(template_source.get("crypto_templates_available", []) or []),
            "crypto_templates_available_count": int(template_source.get("crypto_templates_available_count", 0) or 0),
            "equity_templates_available": list(template_source.get("equity_templates_available", []) or []),
            "equity_templates_available_count": int(template_source.get("equity_templates_available_count", 0) or 0),
            "equity_generated_templates_intentional_status": str(
                template_source.get("equity_generated_templates_intentional_status", "") or ""
            ),
            "equity_templates_active_executable": (
                "yes" if list(template_source.get("equity_templates_available", []) or []) else "no"
            ),
            "equity_template_block_reasons": self._equity_template_block_reasons(
                generated=generated,
                rejected_generated=rejected_generated,
                generation=template_source,
            ),
            "templates_used": list(generation.get("templates_used", []) or []),
            "templates_used_count": int(generation.get("templates_used_count", 0) or 0),
            "generated_candidates_created_count": len(created_this_run),
            "generated_candidates_selected_existing_count": len(selected_existing),
            "generated_candidates_preflight_passed_count": len(preflight_passed),
            "generated_candidates_rejected_before_replay_count": len(rejected_generated),
            "generated_candidates_replayed_count": len(processed_ideas),
            "generated_candidates_full_history_replayed_count": len(full_history_processed),
            "fully_evaluated_generated_candidates": category_groups["fully_evaluated"],
            "coverage_unproven_generated_candidates": category_groups["coverage_unproven"],
            "zero_signal_generated_candidates": category_groups["zero_signal"],
            "thin_sample_generated_candidates": category_groups["thin_sample"],
            "performance_failed_generated_candidates": category_groups["performance_failed"],
            "unexecutable_generated_candidates": category_groups["unexecutable"],
            "fully_evaluated_generated_candidates_count": len(category_groups["fully_evaluated"]),
            "coverage_unproven_generated_candidates_count": len(category_groups["coverage_unproven"]),
            "zero_signal_generated_candidates_count": len(category_groups["zero_signal"]),
            "thin_sample_generated_candidates_count": len(category_groups["thin_sample"]),
            "performance_failed_generated_candidates_count": len(category_groups["performance_failed"]),
            "unexecutable_generated_candidates_count": len(category_groups["unexecutable"]),
            "rejected_for_bad_performance_count": len(self._dedupe_idea_summaries(bad_performance)),
            "rejected_for_too_little_sample_count": len(self._dedupe_idea_summaries(too_little_sample)),
            "rejected_as_unexecutable_count": len(self._dedupe_idea_summaries(unexecutable)),
            "remaining_generation_capacity": remaining_generation_capacity,
            "remaining_generation_capacity_reason": capacity_reason,
            "unresolved_eligible_generated_candidates_count": unresolved_eligible_count,
            "generation_capacity_consumed_by_unresolved_count": unresolved_eligible_count,
            "generated_queue_drain_required_before_new_generation": generated_queue_drain_required,
            "generation_pause_reason": generation_pause_reason,
            "research_can_continue_next_cycle": research_next_cycle,
            "next_generated_candidate_to_try": str(next_eligible.get("candidate", "") or ""),
            "next_deferred_generated_candidate": str(next_deferred.get("candidate", "") or ""),
            "current_generation_capacity_used": int(generation.get("current_generation_capacity_used", 0) or 0),
            "current_generation_capacity_remaining": int(
                generation.get("current_generation_capacity_remaining", remaining_generation_capacity) or 0
            ),
            "template_space_total": int(generation.get("template_space_total", 0) or 0),
            "template_space_consumed": int(generation.get("template_space_consumed", 0) or 0),
            "template_space_rejected_preflight": int(generation.get("template_space_rejected_preflight", 0) or 0),
            "template_space_remaining_after_historical": template_space_remaining_after_historical,
            "template_space_exhausted": template_space_exhausted,
            "exhausted_templates": list(generation.get("exhausted_templates", []) or []),
            "more_ideas_will_be_generated_next_cycle": more_next_cycle,
            "next_research_expansion_action": str(
                generation.get("next_research_expansion_action", "")
                or expansion.get("next_research_expansion_action", "")
                or ""
            ),
            "ideas": ideas,
            "processed_ideas": processed_ideas,
            "full_history_replayed_ideas": full_history_processed,
            "rejected_unexecutable_ideas": all_rejected,
            "generated_candidate_queue": queue_section,
            "generation_funnel": {
                "available_before_run": int(initial_inventory.get("total", 0) or 0),
                "newly_generated": len(created_this_run),
                "selected_existing": len(selected_existing),
                "preflight_passed": len(preflight_passed),
                "rejected_before_replay": len(rejected_generated),
                "replayed_full_history": len(full_history_processed),
                "rejected_for_thin_sample": len(self._dedupe_idea_summaries(too_little_sample)),
                "rejected_for_performance": len(self._dedupe_idea_summaries(bad_performance)),
                "unexecutable": len(self._dedupe_idea_summaries(unexecutable)),
            },
            "generation_status": str(generation.get("strategy_idea_generation_status", "") or ""),
            "generation_error": str(generation.get("error", "") or ""),
        }

    def _strategy_idea_summary(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "candidate": self._candidate_display(item),
            "candidate_id": str(item.get("candidate_id", "") or item.get("persisted_variant_id", "") or ""),
            "strategy_family": str(item.get("strategy_family", "") or item.get("base_strategy_id", "") or ""),
            "strategy_name": str(item.get("strategy_name", "") or item.get("label", "") or item.get("profile_id", "") or ""),
            "hypothesis": str(item.get("hypothesis", "") or ""),
            "asset_class": str(item.get("asset_class", "") or ""),
            "timeframe": str(item.get("timeframe", "") or ""),
            "symbols_universe": item.get("symbols_universe", ""),
            "entry_logic_summary": str(item.get("entry_logic_summary", "") or ""),
            "exit_logic_summary": str(item.get("exit_logic_summary", "") or ""),
            "risk_assumptions": list(item.get("risk_assumptions", []) or []),
            "expected_failure_modes": list(item.get("expected_failure_modes", []) or []),
            "created_at": str(item.get("created_at", "") or ""),
            "status": str(item.get("status", "") or ""),
            "next_recommended_command": str(item.get("next_recommended_command", "") or ""),
            "template_id": str(item.get("template_id", "") or ""),
            "implemented_profile_id": str(item.get("implemented_profile_id", "") or item.get("source_profile_id", "") or ""),
            "parameter_set": dict(item.get("parameter_set", {}) or {}),
            "required_data_type": str(item.get("required_data_type", "") or ""),
        }

    def _full_history_replayed_generated_ideas(self, processed_ideas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        replayed: list[dict[str, Any]] = []
        for item in processed_ideas:
            if self._generated_processed_idea_failed_replay_prep(item):
                continue
            evaluation = self._latest_generated_evaluation_for_idea(item)
            coverage = dict((dict(evaluation.get("raw_json", {}) or {}).get("diagnostics", {}) or {}).get("replay_coverage", {}) or {})
            if str(coverage.get("full_available_history_used", "") or "") != "yes":
                continue
            replayed.append(
                {
                    **item,
                    "full_available_history_used": "yes",
                    "available_rows": int(coverage.get("available_rows", 0) or 0),
                    "replay_rows_used": int(coverage.get("replay_rows_used", 0) or 0),
                    "replay_windows_tested": int(coverage.get("replay_windows_tested", 0) or 0),
                    "outcomes_recorded": int(coverage.get("outcomes_recorded", evaluation.get("sample_size", 0)) or 0),
                }
            )
        return replayed

    def _generated_processed_idea_failed_replay_prep(self, item: dict[str, Any]) -> bool:
        status = str(item.get("status", "") or "").lower()
        failure_category = str(item.get("failure_category", "") or "").lower()
        failure_reason = str(item.get("failure_reason", "") or "").lower()
        text = f"{status} {failure_category} {failure_reason}"
        return (
            status == "failed_replay_prep"
            or "failed_replay_prep" in text
            or "generated_candidate_still_needs_full_history_replay_after_replay" in text
        )

    def _latest_generated_evaluation_for_idea(self, item: dict[str, Any]) -> dict[str, Any]:
        getter = getattr(self.usage_ledger, "list_strategy_variant_evaluations", None)
        if not callable(getter):
            return {}
        candidate_id = str(item.get("candidate_id", "") or "")
        if candidate_id:
            rows = list(getter(variant_id=candidate_id, limit=25))
            matched = self._first_matching_generated_replay_coverage(rows=rows, candidate_id=candidate_id)
            if matched:
                return matched
        base = str(item.get("base_strategy_id", "") or "")
        profile = str(item.get("profile_id", "") or "")
        timeframe = str(item.get("timeframe", "") or "")
        if not all((base, profile, timeframe)):
            parsed = self._candidate_from_key(str(item.get("candidate", "") or ""))
            base = str(parsed.get("base_strategy_id", "") or "")
            profile = str(parsed.get("profile_id", "") or "")
            timeframe = str(parsed.get("timeframe", "") or "")
        if not all((base, profile, timeframe)):
            return {}
        candidate_id = self._generated_candidate_definition_id(
            {
                "base_strategy_id": base,
                "profile_id": profile,
                "timeframe": timeframe,
            }
        )
        if candidate_id:
            rows = list(getter(variant_id=candidate_id, limit=25))
            matched = self._first_matching_generated_replay_coverage(
                rows=rows,
                candidate_id=candidate_id,
                base_strategy_id=base,
                profile_id=profile,
                timeframe=timeframe,
            )
            if matched:
                return matched
        rows = list(
            getter(
                base_strategy_id=base,
                profile_id=profile,
                timeframe=timeframe,
                limit=100,
            )
        )
        matched = self._first_matching_generated_replay_coverage(
            rows=rows,
            candidate_id=candidate_id,
            base_strategy_id=base,
            profile_id=profile,
            timeframe=timeframe,
        )
        if matched:
            return matched
        for row in rows:
            raw = dict(row.get("raw_json", {}) or {})
            if str(row.get("variant_id", "") or "") in {"research-autopilot", "research-god-cycle"}:
                continue
            if str(row.get("dataset_id", "") or "") == "research_autopilot_step_summary":
                continue
            if str(raw.get("report_type", "") or "") == "research_autopilot_step_summary":
                continue
            return dict(row)
        return {}

    def _first_matching_generated_replay_coverage(
        self,
        *,
        rows: list[dict[str, Any]],
        candidate_id: str = "",
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
    ) -> dict[str, Any]:
        for row in rows:
            raw = dict(row.get("raw_json", {}) or {})
            coverage = dict((raw.get("diagnostics", {}) or {}).get("replay_coverage", {}) or {})
            if not coverage:
                continue
            if str(coverage.get("full_available_history_used", "") or "") != "yes":
                continue
            coverage_candidate_id = str(coverage.get("generated_candidate_id", "") or "")
            if candidate_id and coverage_candidate_id and coverage_candidate_id != candidate_id:
                continue
            row_strategy_id = str(row.get("strategy_id", "") or row.get("base_strategy_id", "") or "")
            if base_strategy_id and row_strategy_id != base_strategy_id:
                continue
            if profile_id and str(row.get("profile_id", "") or "") != profile_id:
                continue
            if timeframe and str(row.get("timeframe", "") or "") != timeframe:
                continue
            return dict(row)
        return {}

    def _equity_template_block_reasons(
        self,
        *,
        generated: list[dict[str, Any]],
        rejected_generated: list[dict[str, Any]],
        generation: dict[str, Any],
    ) -> dict[str, str]:
        equity_templates = list(generation.get("equity_templates_available", []) or [])
        if not equity_templates:
            return {"equity_templates": "not_available_in_generation_registry"}
        reasons: dict[str, str] = {}
        by_template: dict[str, list[dict[str, Any]]] = {}
        for item in [*generated, *rejected_generated]:
            template_id = str(item.get("template_id", "") or "")
            if template_id:
                by_template.setdefault(template_id, []).append(item)
        decisions_by_template: dict[str, list[dict[str, Any]]] = {}
        for decision in list(generation.get("template_candidate_decisions", []) or []):
            template_id = str(decision.get("template_id", "") or "")
            if template_id:
                decisions_by_template.setdefault(template_id, []).append(dict(decision))
        used_templates = set(str(item) for item in list(generation.get("templates_used", []) or []))
        for template_id in equity_templates:
            items = by_template.get(template_id, [])
            if template_id in used_templates:
                reasons[template_id] = "preflight_passed_and_queued_or_replayed"
                continue
            if items:
                first = items[0]
                reasons[template_id] = str(
                    first.get("failure_reason")
                    or first.get("preflight_failure_reason")
                    or first.get("exclusion_reason")
                    or first.get("status")
                    or "not_selected"
                )
                continue
            decisions = decisions_by_template.get(template_id, [])
            if decisions:
                first = decisions[0]
                reasons[template_id] = (
                    f"{first.get('decision', 'not_selected')}:"
                    f"{first.get('reason', '') or 'no_candidate_selected'}"
                )
                continue
            reasons[template_id] = "not_selected_this_generation_round_before_batch_or_generation_cap"
        return reasons

    def _strategy_idea_failure_summary(self, item: dict[str, Any]) -> dict[str, Any]:
        summary = self._strategy_idea_summary(item)
        if not summary.get("candidate"):
            summary["candidate"] = str(item.get("candidate", "") or "")
        summary["status"] = str(item.get("status", "") or item.get("lifecycle_status", "") or "rejected_generated_idea")
        summary["failure_category"] = str(item.get("failure_category", "") or "other_exact_reason")
        summary["failure_reason"] = str(
            item.get("failure_reason", "")
            or item.get("preflight_failure_reason", "")
            or item.get("exclusion_reason", "")
            or ""
        )
        return summary

    def _generated_idea_category_groups(
        self,
        *,
        processed_ideas: list[dict[str, Any]],
        all_rejected: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]]:
        groups = {
            "fully_evaluated": [],
            "coverage_unproven": [],
            "zero_signal": [],
            "thin_sample": [],
            "performance_failed": [],
            "unexecutable": [],
        }
        for item in self._dedupe_idea_summaries([*processed_ideas, *all_rejected]):
            category = self._generated_idea_category(item)
            groups[category].append(item)
        return groups

    def _generated_idea_category(self, item: dict[str, Any]) -> str:
        status = str(item.get("status", "") or "")
        failure_category = str(item.get("failure_category", "") or "")
        failure_reason = str(item.get("failure_reason", "") or "")
        text = f"{status} {failure_category} {failure_reason}".lower()
        structural_categories = {
            "missing_strategy_implementation",
            "planner_cannot_map_generated_profile",
            "replay_command_failed",
            "invalid_parameter_set",
            "unsupported_asset_class",
            "unsupported_timeframe",
            "missing_data",
            "no_data",
        }
        if status in {"unexecutable", "failed_replay_prep"} or failure_category in structural_categories:
            return "unexecutable"
        if (
            status in {"needs_full_history_replay", "coverage_unproven"}
            or failure_category == "coverage_unproven"
            or "coverage_unproven" in text
            or "needs_full_history" in text
        ):
            return "coverage_unproven"
        if "insufficient_sample" in text or "too_thin" in text or "thin_sample" in text:
            return "thin_sample"
        if "performance_bad" in text or "nonzero_replay_result_rejected" in text:
            return "performance_failed"
        if any(token in text for token in ("zero_sample", "sample_size=0", "no_signals", "filters_too_strict", "insufficient_signals")):
            return "zero_signal"
        return "fully_evaluated"

    def _processed_generated_ideas(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for step in steps:
            candidate = str(step.get("candidate", "") or step.get("before_candidate", "") or "")
            generated_id = str(step.get("generated_candidate_id", "") or "")
            failure_status = str(step.get("generated_candidate_failure_status", "") or "")
            if not generated_id and not failure_status and not self._looks_like_generated_candidate(candidate):
                continue
            rows.append(
                {
                    "candidate": candidate,
                    "candidate_id": generated_id,
                    "status": (
                        failure_status
                        or str(step.get("generated_candidate_lifecycle_status_after", "") or "")
                        or str(step.get("classification_applied", "") or "processed")
                    ),
                    "failure_category": str(step.get("generated_candidate_failure_category", "") or ""),
                    "failure_reason": str(
                        step.get("generated_candidate_failure_reason", "")
                        or step.get("classification_reason", "")
                        or ""
                    ),
                    "base_strategy_id": self._candidate_from_key(candidate).get("base_strategy_id", ""),
                    "profile_id": self._candidate_from_key(candidate).get("profile_id", ""),
                    "timeframe": self._candidate_from_key(candidate).get("timeframe", ""),
                    "action": str(step.get("primary_flag", "") or ""),
                    "evidence_id": str(step.get("evidence_id", "") or ""),
                }
            )
        return self._dedupe_idea_summaries(rows)

    def _generated_candidate_queue_section(
        self,
        *,
        initial_inventory: dict[str, Any],
        generated: list[dict[str, Any]],
        rejected_generated: list[dict[str, Any]],
        processed_ideas: list[dict[str, Any]],
        final_planner: dict[str, Any],
        autopilot_report: dict[str, Any],
    ) -> dict[str, Any]:
        processed_keys = {
            str(item.get("candidate", "") or item.get("candidate_id", "") or "")
            for item in processed_ideas
            if str(item.get("candidate", "") or item.get("candidate_id", "") or "")
        }
        processed_candidates = self._dedupe_idea_summaries(
            [
                {
                    **dict(item),
                    "selection_reason": str(item.get("failure_reason", "") or "processed_by_autopilot_this_run"),
                }
                for item in processed_ideas
            ]
        )
        initial_pending = list(initial_inventory.get("eligible_pending", []) or [])
        final_pending = self._final_generated_pending_candidates(final_planner)
        rank_reasons = self._ranked_generated_rejection_reasons(autopilot_report=autopilot_report, final_planner=final_planner)
        pending_candidates = [
            item for item in self._dedupe_idea_summaries([*initial_pending, *final_pending])
            if str(item.get("candidate", "") or item.get("candidate_id", "") or "") not in processed_keys
        ]
        eligible_pending_by_key: dict[str, dict[str, Any]] = {}
        deferred_by_key: dict[str, dict[str, Any]] = {}
        for item in pending_candidates:
            summary = self._strategy_idea_summary(item)
            if not summary.get("candidate"):
                summary = dict(item)
            key = str(summary.get("candidate", "") or summary.get("candidate_id", "") or "")
            if not key:
                continue
            rank_reason = str(rank_reasons.get(key, "") or "")
            status = str(summary.get("status", "") or item.get("status", "") or "pending")
            if rank_reason:
                summary["status"] = self._deferred_generated_pending_status(rank_reason)
                summary["selection_reason"] = rank_reason
                summary["reason"] = rank_reason
                deferred_by_key[key] = summary
                continue
            summary["status"] = status
            summary["selection_reason"] = str(
                item.get("generation_queue_reason")
                or item.get("selection_reason")
                or item.get("reason")
                or "eligible_pending_generated_candidate"
            )
            eligible_pending_by_key[key] = summary
        for item in generated:
            summary = self._strategy_idea_summary(item)
            if not summary.get("candidate"):
                summary = dict(item)
            key = str(summary.get("candidate", "") or summary.get("candidate_id", "") or "")
            if not key or key in processed_keys:
                continue
            if key in deferred_by_key:
                continue
            status = str(summary.get("status", "") or item.get("status", "") or "")
            if status and status not in GENERATED_PENDING_STATUSES and status not in {"generated_not_evaluated", "variant_research_pending"}:
                continue
            summary["status"] = status or str(item.get("status", "") or "pending")
            summary["selection_reason"] = str(
                rank_reasons.get(key)
                or item.get("generation_queue_reason")
                or item.get("selection_reason")
                or "generated_this_run_deferred_until_next_cycle_or_remaining_runtime"
            )
            if summary["status"] == "near_miss_research_candidate" and not rank_reasons.get(key):
                summary["selection_reason"] = str(
                    item.get("generation_queue_reason")
                    or item.get("selection_reason")
                    or "near_miss_research_candidate_follow_on_required"
                )
                eligible_pending_by_key[key] = summary
                deferred_by_key.pop(key, None)
                continue
            if key in eligible_pending_by_key:
                eligible_pending_by_key.pop(key, None)
            deferred_by_key[key] = summary
        eligible_pending = self._dedupe_idea_summaries(list(eligible_pending_by_key.values()))
        deferred = self._dedupe_idea_summaries(list(deferred_by_key.values()))
        blocked = self._dedupe_idea_summaries(
            [
                *[
                    {
                        **self._strategy_idea_failure_summary(item),
                        "selection_reason": str(
                            item.get("failure_reason")
                            or item.get("preflight_failure_reason")
                            or item.get("failure_category")
                            or "blocked_before_replay"
                        ),
                    }
                    for item in rejected_generated
                ],
                *list(initial_inventory.get("blocked", []) or []),
            ]
        )
        historical = self._dedupe_idea_summaries(
            [
                item for item in list(initial_inventory.get("historical_evaluated", []) or [])
                if str(item.get("candidate", "") or item.get("candidate_id", "") or "") not in processed_keys
            ]
        )
        reconciliation = self._generated_candidate_definition_reconciliation(
            initial_inventory=initial_inventory,
            processed=processed_candidates,
            eligible_pending=eligible_pending,
            deferred=deferred,
            blocked=blocked,
            historical=historical,
        )
        return {
            "eligible_pending_generated_candidates": eligible_pending,
            "eligible_pending_generated_candidates_count": len(eligible_pending),
            "processed_this_run": processed_candidates,
            "processed_this_run_count": len(processed_candidates),
            "deferred_this_run": deferred,
            "deferred_this_run_count": len(deferred),
            "blocked_this_run": blocked,
            "blocked_this_run_count": len(blocked),
            "already_evaluated_historical_candidates": historical,
            "already_evaluated_historical_candidates_count": len(historical),
            "duplicate_or_superseded_generated_definitions": reconciliation["duplicate_or_superseded"],
            "duplicate_or_superseded_generated_definitions_count": len(reconciliation["duplicate_or_superseded"]),
            "unclassified_generated_definitions": reconciliation["unclassified"],
            "unclassified_generated_definitions_count": len(reconciliation["unclassified"]),
            "definition_reconciliation": reconciliation["summary"],
            "ranked_rejection_reasons": rank_reasons,
        }

    def _deferred_generated_pending_status(self, reason: str) -> str:
        normalized = "".join(ch if ch.isalnum() else "_" for ch in str(reason or "").lower()).strip("_")
        while "__" in normalized:
            normalized = normalized.replace("__", "_")
        return f"pending_but_deferred_due_to_{normalized or 'unknown_reason'}"

    def _generated_candidate_definition_reconciliation(
        self,
        *,
        initial_inventory: dict[str, Any],
        processed: list[dict[str, Any]],
        eligible_pending: list[dict[str, Any]],
        deferred: list[dict[str, Any]],
        blocked: list[dict[str, Any]],
        historical: list[dict[str, Any]],
    ) -> dict[str, Any]:
        visible_items = [*processed, *eligible_pending, *deferred, *blocked, *historical]
        initial_candidates = list(initial_inventory.get("candidates", []) or [])
        initial_keys = {
            str(item.get("candidate", "") or item.get("candidate_id", "") or "")
            for item in initial_candidates
            if str(item.get("candidate", "") or item.get("candidate_id", "") or "")
        }
        visible_keys = {
            str(item.get("candidate", "") or item.get("candidate_id", "") or "")
            for item in visible_items
            if str(item.get("candidate", "") or item.get("candidate_id", "") or "") in initial_keys
        }
        seen: set[str] = set()
        duplicate_or_superseded: list[dict[str, Any]] = []
        unclassified: list[dict[str, Any]] = []
        for item in initial_candidates:
            summary = dict(item)
            key = str(summary.get("candidate", "") or summary.get("candidate_id", "") or "")
            if not key:
                summary["reason"] = "missing_candidate_identity_not_shown_in_unique_queue_buckets"
                unclassified.append(summary)
                continue
            if key in seen:
                summary["reason"] = "duplicate_or_superseded_generated_definition_for_candidate_key"
                duplicate_or_superseded.append(summary)
                continue
            seen.add(key)
            if key not in visible_keys:
                status = str(summary.get("status", "") or "unknown")
                summary["reason"] = f"not_in_visible_queue_bucket_status:{status}"
                unclassified.append(summary)
        available_before_run = int(initial_inventory.get("total", len(initial_candidates)) or 0)
        visible_unique_bucket_count = len(visible_keys)
        reconciled_total = visible_unique_bucket_count + len(duplicate_or_superseded) + len(unclassified)
        return {
            "duplicate_or_superseded": duplicate_or_superseded,
            "unclassified": unclassified,
            "summary": {
                "available_before_run": available_before_run,
                "visible_unique_bucket_count": visible_unique_bucket_count,
                "duplicate_or_superseded_count": len(duplicate_or_superseded),
                "unclassified_count": len(unclassified),
                "reconciled_total": reconciled_total,
                "delta": available_before_run - reconciled_total,
            },
        }

    def _final_generated_pending_candidates(self, final_planner: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in list(final_planner.get("ranked_strategies", []) or []):
            metadata = dict(item.get("generated_candidate_metadata") or {})
            if not metadata:
                continue
            lifecycle = str(item.get("generated_candidate_lifecycle_status", "") or "")
            evaluation_status = str(metadata.get("evaluation_status", "") or "")
            status = lifecycle or evaluation_status
            if status not in GENERATED_PENDING_STATUSES and status not in {
                "generated_not_evaluated",
                "variant_research_pending",
            }:
                continue
            rows.append(
                {
                    "candidate": self._candidate_display(item),
                    "candidate_id": str(metadata.get("candidate_id", "") or ""),
                    "status": status,
                    "asset_class": self._asset_class(item),
                    "template_id": str(metadata.get("template_id", "") or ""),
                    "selection_reason": f"final_planner_pending_status:{status}",
                }
            )
        return self._dedupe_idea_summaries(rows)

    def _ranked_generated_rejection_reasons(
        self,
        *,
        autopilot_report: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> dict[str, str]:
        reasons: dict[str, str] = {}
        diagnostics_sources = [
            (autopilot_report.get("ranked_alternatives_considered", []) or []),
            ((final_planner.get("next_actionable_research_candidate_diagnostics", {}) or {}).get(
                "ranked_alternatives_considered",
                [],
            )
            or []),
        ]
        for diagnostics in diagnostics_sources:
            for item in list(diagnostics or []):
                candidate = str(item.get("candidate_key", "") or "")
                reason = str(item.get("rejection_reason", "") or "")
                if candidate and reason:
                    reasons[candidate] = reason
        return reasons

    def _looks_like_generated_candidate(self, candidate: str) -> bool:
        parts = str(candidate or "").split("/")
        if len(parts) < 2:
            return False
        base_strategy_id, profile_id = parts[0], parts[1]
        return (
            base_strategy_id.startswith(("crypto_research.", "crypto_momentum."))
            and profile_id.startswith(
                (
                    "range_breakout_",
                    "liquidation_wick_reclaim_",
                    "dip_rebound_",
                    "trend_",
                )
            )
        ) or (
            base_strategy_id in {
                "momentum.volatility_breakout",
                "mean_reversion.snapback",
                "liquidity_probe.steady_flow",
            }
            and profile_id.startswith(
                (
                    "volatility_breakout_",
                    "snapback_",
                    "steady_flow_",
                )
            )
        )

    def _dedupe_idea_summaries(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        deduped: dict[str, dict[str, Any]] = {}
        for item in items:
            key = str(item.get("candidate", "") or item.get("candidate_id", "") or "")
            if not key:
                continue
            deduped[key] = item
        return list(deduped.values())

    def _orchestration_config_blocker(
        self,
        *,
        paper_candidate_found: bool,
        no_viable_existing_candidate: bool,
        new_strategy_ideas: dict[str, Any],
        strategy_pool_exhausted: bool,
    ) -> bool:
        if paper_candidate_found or strategy_pool_exhausted or not no_viable_existing_candidate:
            return False
        if str(new_strategy_ideas.get("more_ideas_will_be_generated_next_cycle", "") or "") != "no":
            return False
        if int(new_strategy_ideas.get("remaining_generation_capacity", 0) or 0) != 0:
            return False
        return True

    def _next_action_sentence(
        self,
        *,
        paper_candidate_found: bool,
        new_strategy_ideas: dict[str, Any],
        strategy_pool_exhausted: bool,
        blocked_or_error: bool,
        dry_run: bool,
        stop_reason: str,
        autopilot_report: dict[str, Any],
        paper_execution_state: dict[str, Any] | None = None,
    ) -> str:
        if dry_run:
            return "No Gary action required; this dry run only showed the next safe research action."
        if paper_candidate_found:
            paper_state = dict(paper_execution_state or {})
            if (
                paper_state.get("exact_candidate_already_paper_approved") == "yes"
                and paper_state.get("paper_trading_allowed") == "yes"
            ):
                sentences = [
                    str(
                        paper_state.get("next_operator_action", "")
                        or "Monitor exact paper candidate; paper is approved/armed."
                    )
                ]
                waiting = str(paper_state.get("paper_order_waiting_status", "") or "")
                if waiting:
                    sentences.append(waiting)
                live_status = str(paper_state.get("live_trading_status", "") or "")
                if live_status:
                    sentences.append(live_status)
                return " ".join(sentence for sentence in sentences if sentence)
            if paper_state.get("manual_approval_required") == "yes":
                return "Gary manual approval required before paper trading."
            return str(
                paper_state.get("next_operator_action", "")
                or paper_state.get("next_required_operator_action", "")
                or "Review exact paper candidate state."
            )
        if str(new_strategy_ideas.get("queued_for_research", "") or "") == "yes":
            return "No viable existing candidate found; research-only generated ideas were queued or processed without changing paper/live state."
        if stop_reason == "generated_candidates_need_full_history_replay":
            return "Generated candidates remain coverage-unproven; rerun generated-candidate replay against full available history before treating template space as exhausted."
        if stop_reason == "generated_template_space_exhausted":
            exhausted = ", ".join(list(new_strategy_ideas.get("exhausted_templates", []) or []))
            suffix = f": {exhausted}" if exhausted else "."
            return f"Generated template space exhausted{suffix} Wait for new market data or add executable research templates."
        if stop_reason == "loop_detected":
            return "Blocked due to loop detection; no paper candidate found."
        if stop_reason == "generated_candidates_deferred_after_processing":
            return "Generated candidates remain pending/deferred with explicit queue reasons; rerun the God Cycle to continue eligible generated-candidate replay."
        if stop_reason == "stopped_because_generated_queue_not_advanced":
            return (
                "Orchestration/config blocker: a generated candidate was replayed, but the planner did not advance "
                "to the next eligible generated candidate."
            )
        queue = dict(new_strategy_ideas.get("generated_candidate_queue", {}) or {})
        variant_universe = dict(new_strategy_ideas.get("variant_universe_summary", {}) or {})
        outside_scope_pending = int(variant_universe.get("pending_but_outside_god_cycle_scope_count", 0) or 0)
        if int(queue.get("deferred_this_run_count", 0) or 0) > 0:
            return "Generated candidates remain pending/deferred with explicit queue reasons; the next God Cycle can continue eligible generated-candidate replay."
        if (
            outside_scope_pending > 0
            and int(queue.get("eligible_pending_generated_candidates_count", 0) or 0) == 0
            and int(queue.get("processed_this_run_count", 0) or 0) == 0
        ):
            return (
                "No runnable generated candidates remain in God Cycle scope; "
                f"{outside_scope_pending} non-generated pending variants exist outside God Cycle scope and require their "
                "owning variant-research/replay-repair path."
            )
        if (
            str(new_strategy_ideas.get("more_ideas_will_be_generated_next_cycle", "") or "") == "no"
            and int(new_strategy_ideas.get("remaining_generation_capacity", 0) or 0) == 0
            and not strategy_pool_exhausted
            and not paper_candidate_found
        ):
            return (
                "Orchestration/config blocker: no candidate was found, current generation capacity is exhausted, "
                "no next-cycle generation is scheduled, and the strategy pool is not marked exhausted."
            )
        if int(new_strategy_ideas.get("ideas_rejected_as_unexecutable_count", 0) or 0) > 0:
            return "Generated ideas that failed preflight or replay prep were rejected as research-only evidence; Centaur will continue with fresh ideas when no queued path remains."
        if blocked_or_error:
            reason = str(autopilot_report.get("error", "") or stop_reason or "unknown")
            return f"Blocked due to error: {reason}."
        if strategy_pool_exhausted:
            return "Research pool exhausted; new strategy generation required."
        return "No Gary action required. Centaur will continue research on the next cycle."

    def _candidate_from_key(self, value: str) -> dict[str, Any]:
        parts = str(value or "").split("/")
        if len(parts) < 3:
            return {}
        return {
            "base_strategy_id": parts[0],
            "profile_id": parts[1],
            "timeframe": parts[2],
        }

    def _candidate_display(self, value: Any) -> str:
        if isinstance(value, str):
            return value
        if not isinstance(value, dict) or not value:
            return ""
        return (
            f"{str(value.get('base_strategy_id', '') or '')}/"
            f"{str(value.get('profile_id', '') or '')}/"
            f"{str(value.get('timeframe', '') or '')}"
        ).strip("/")

    def _identity_part(self, step: dict[str, Any], index: int) -> str:
        parts = str(step.get("before_candidate", "") or step.get("candidate", "") or "").split("/")
        return parts[index] if len(parts) > index else ""

    def _summary_has_identity(self, value: Any) -> bool:
        if isinstance(value, str):
            return bool(self._candidate_from_key(value))
        if isinstance(value, dict):
            return bool(self._candidate_display(value))
        return False

    def _candidate_paper_eligible(
        self,
        *,
        candidate: dict[str, Any],
        final_planner: dict[str, Any],
    ) -> bool:
        if not candidate:
            return False
        ranked_match = self._matching_ranked_candidate(candidate, final_planner)
        merged = {**candidate, **ranked_match}
        status = str(merged.get("research_status", merged.get("status", "")) or "")
        if status in NON_PAPER_RESEARCH_STATUSES:
            return False
        return status in PAPER_ELIGIBLE_RESEARCH_STATUSES

    def _asset_class(self, item: dict[str, Any]) -> str:
        direct = item.get("asset_class")
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        asset_classes = item.get("asset_classes")
        if isinstance(asset_classes, str) and asset_classes.strip():
            return asset_classes.strip()
        if isinstance(asset_classes, (list, tuple, set)):
            values = [str(value).strip() for value in asset_classes if str(value).strip()]
            if len(values) == 1:
                return values[0]
            if values:
                return ",".join(sorted(set(values)))
        base_strategy_id = str(item.get("base_strategy_id", "") or "")
        profile_id = str(item.get("profile_id", "") or "")
        symbol = str(item.get("symbol", "") or item.get("selected_symbol", "") or "")
        identity_text = f"{base_strategy_id} {profile_id} {symbol}".lower()
        if (
            base_strategy_id.startswith("crypto_")
            or base_strategy_id.startswith("crypto.")
            or base_strategy_id.startswith("crypto_research.")
            or "crypto" in identity_text
            or "/" in symbol
        ):
            return "crypto"
        if base_strategy_id.startswith(("momentum.", "mean_reversion.")):
            return "equity"
        return "mixed/unknown"

    def _candidate_specific_next_action(self, item: dict[str, Any]) -> str:
        command_sources = [
            item.get("next_actionable_research_command"),
            item.get("latest_planner_command"),
            item.get("strategy_planner_command"),
            item.get("next_recommended_command"),
            item.get("recommended_next_command"),
            item.get("proposed_next_command"),
            (item.get("generated_candidate_metadata") or {}).get("next_recommended_command")
            if isinstance(item.get("generated_candidate_metadata"), dict)
            else "",
        ]
        data_gap_action = item.get("data_gap_action")
        if isinstance(data_gap_action, dict):
            command_sources.append(data_gap_action.get("next_recommended_command"))
            command_sources.append(data_gap_action.get("command"))
        for command in command_sources:
            command_text = str(command or "").strip()
            if command_text and self._command_matches_candidate(command_text, item):
                return command_text
        return "-"

    def _command_matches_candidate(self, command_text: str, item: dict[str, Any]) -> bool:
        try:
            argv = shlex.split(str(command_text or ""))
        except ValueError:
            return False
        matched_identity_flag = False
        for flag, key in (
            ("--base-strategy", "base_strategy_id"),
            ("--profile-id", "profile_id"),
            ("--timeframe", "timeframe"),
        ):
            expected = str(item.get(key, "") or "")
            if not expected:
                continue
            if flag in argv:
                matched_identity_flag = True
                index = argv.index(flag)
                if index + 1 >= len(argv) or str(argv[index + 1]) != expected:
                    return False
        return matched_identity_flag
