from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.framework.reporting.paper_expectancy_guard import (
    PAPER_FIX_PHASE_AFTER_STOP_ANCHOR,
    PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR,
    PAPER_FIX_PHASE_PRE_RUNTIME,
    PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT,
    PAPER_STOP_ANCHOR_FIX_DEPLOYED_AT,
    PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT,
    PaperExpectancyGuardReport,
)
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import RealDictCursor, UsageLedger


class PaperExitReview:
    """Read-only post-mortem for paper exits versus stored shadow checkpoints."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)

    def build_review(
        self,
        *,
        strategy_id: str = "mean_reversion.snapback",
        recent_limit: int = 30,
    ) -> dict[str, Any]:
        entry_orders = self._load_entry_orders(strategy_id=strategy_id)
        if not entry_orders:
            return {
                "status": "insufficient_data",
                "strategy_id": strategy_id,
                "reason": "No filled paper entry orders exist for this strategy.",
            }

        latest_exit_by_proposal = self._load_latest_exit_by_proposal()
        checkpoints_by_proposal = self._load_checkpoints_by_proposal(
            strategy_id=strategy_id
        )
        rows = self._build_rows(
            entry_orders=entry_orders,
            latest_exit_by_proposal=latest_exit_by_proposal,
            checkpoints_by_proposal=checkpoints_by_proposal,
        )
        recent_rows = rows[: max(1, int(recent_limit))]

        return {
            "status": "ok",
            "mode": "read_only_post_mortem",
            "strategy_id": strategy_id,
            "recent_limit": max(1, int(recent_limit)),
            "recent_summary": self._summarize(recent_rows),
            "all_time_summary": self._summarize(rows),
            "recent_rows": [self._public_row(row) for row in recent_rows[:12]],
            "active_exact_candidate_post_fix_review": self._build_active_exact_candidate_review(),
            "reason": (
                "Compare actual paper exits to stored 15m/1h/1d/7d shadow outcomes; "
                "do not use this alone to change live paper exits."
            ),
        }

    def render(self, *, review: dict[str, Any] | None = None) -> str:
        review = review or self.build_review()
        if review.get("status") != "ok":
            return (
                "Paper Exit Review\n"
                f"Status: {review.get('status', 'unknown')}\n"
                f"Reason: {review.get('reason', '-')}"
            )

        recent = _as_dict(review.get("recent_summary"))
        all_time = _as_dict(review.get("all_time_summary"))
        lines = [
            "Paper Exit Review",
            (
                f"Strategy: {review.get('strategy_id', '-')}"
                f" | mode={review.get('mode', 'read_only_post_mortem')}"
                f" | recent_limit={review.get('recent_limit', 0)}"
            ),
            f"Reason: {review.get('reason', '-')}",
            "Recent sample:",
            f"- {_summary_text(recent)}",
            "All-time sample:",
            f"- {_summary_text(all_time)}",
            "Recent examples:",
        ]
        for row in review.get("recent_rows", []):
            item = _as_dict(row)
            lines.append(
                (
                    f"- {item.get('symbol', '-')}"
                    f" | entered={item.get('entry_submitted_at', '-')}"
                    f" | exit={item.get('exit_reason', '-')}/{item.get('exit_status', '-')}"
                    f" | paper={_fmt_pct(item.get('paper_return_pct'))}"
                    f" | 15m={_fmt_pct(item.get('shadow_15m'))}"
                    f" | 1h={_fmt_pct(item.get('shadow_1h'))}"
                    f" | 1d={_fmt_pct(item.get('shadow_1d'))}"
                    f" | 7d={_fmt_pct(item.get('shadow_7d'))}"
                    f" | target_hits={_target_hits_text(item.get('profit_target_hits'))}"
                    f" | best={item.get('best_shadow_window', '-')}"
                )
            )
        active_candidate = _as_dict(review.get("active_exact_candidate_post_fix_review"))
        lines.extend(self._render_active_exact_candidate_review(active_candidate))
        return "\n".join(lines)

    def _build_active_exact_candidate_review(self) -> dict[str, Any]:
        guard = PaperExpectancyGuardReport(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )
        identity = guard._resolve_identity(
            strategy_id="",
            profile_id="",
            timeframe="",
            variant_id="",
        )
        resolved_variant_id = str(identity.get("resolved_variant_id", "") or "").strip()
        if (
            not str(identity.get("strategy_id", "") or "").strip()
            or not str(identity.get("profile_id", "") or "").strip()
            or not str(identity.get("timeframe", "") or "").strip()
            or not resolved_variant_id
        ):
            return {
                "status": "unavailable",
                "reason": "No active exact paper candidate could be resolved.",
            }
        trades = guard._completed_managed_trades(
            identity=identity,
            recent_order_limit=2000,
        )
        shadow_outcomes = self._load_shadow_outcomes_for_proposals(
            proposal_ids=[
                str(item.get("proposal_id", "") or "").strip()
                for item in trades
            ]
        )
        phase_rows: dict[str, list[dict[str, Any]]] = {
            PAPER_FIX_PHASE_PRE_RUNTIME: [],
            PAPER_FIX_PHASE_AFTER_STOP_ANCHOR: [],
            PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR: [],
        }
        for trade in trades:
            fix_phase = guard._fix_phase_for_trade(trade)
            path_audit = self._trade_path_audit(
                trade=trade,
                replay_outcomes_by_checkpoint=shadow_outcomes.get(
                    str(trade.get("proposal_id", "") or "").strip(),
                    {},
                ),
            )
            public_trade = self._public_active_candidate_trade_row(
                trade,
                path_audit=path_audit,
                fix_phase=fix_phase,
            )
            phase_rows.setdefault(fix_phase, []).append(public_trade)
        pre_fix_rows = phase_rows.get(PAPER_FIX_PHASE_PRE_RUNTIME, [])
        after_stop_anchor_fix_rows = phase_rows.get(PAPER_FIX_PHASE_AFTER_STOP_ANCHOR, [])
        after_target_anchor_fix_rows = phase_rows.get(PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR, [])
        post_fix_rows = after_stop_anchor_fix_rows + after_target_anchor_fix_rows
        after_target_expectancy = self._expectancy_for_public_rows(after_target_anchor_fix_rows)
        return {
            "status": "ok",
            "strategy_id": str(identity.get("strategy_id", "") or "").strip(),
            "profile_id": str(identity.get("profile_id", "") or "").strip(),
            "timeframe": str(identity.get("timeframe", "") or "").strip(),
            "variant_id": resolved_variant_id,
            "guard_fix_deployed_at": PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT.isoformat(),
            "fix_phase_boundaries": {
                PAPER_FIX_PHASE_PRE_RUNTIME: {
                    "starts_at": "",
                    "ends_before": PAPER_STOP_ANCHOR_FIX_DEPLOYED_AT.isoformat(),
                },
                PAPER_FIX_PHASE_AFTER_STOP_ANCHOR: {
                    "starts_at": PAPER_STOP_ANCHOR_FIX_DEPLOYED_AT.isoformat(),
                    "ends_before": PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT.isoformat(),
                },
                PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR: {
                    "starts_at": PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT.isoformat(),
                    "ends_before": "",
                },
            },
            "pre_fix_trade_count": len(pre_fix_rows),
            "post_fix_trade_count": len(post_fix_rows),
            "post_fix_symbols": sorted(
                {
                    str(item.get("symbol", "") or "").strip().upper()
                    for item in post_fix_rows
                    if str(item.get("symbol", "") or "").strip()
                }
            ),
            "pre_fix_rows": pre_fix_rows,
            "post_fix_rows": post_fix_rows,
            "pre_runtime_fix_rows": pre_fix_rows,
            "after_stop_anchor_fix_rows": after_stop_anchor_fix_rows,
            "after_target_anchor_fix_rows": after_target_anchor_fix_rows,
            "pre_runtime_fix_trade_count": len(pre_fix_rows),
            "after_stop_anchor_fix_trade_count": len(after_stop_anchor_fix_rows),
            "after_target_anchor_fix_trade_count": len(after_target_anchor_fix_rows),
            "after_target_anchor_fix_expectancy": after_target_expectancy,
            "after_target_anchor_fix_any_profit_exit_below_planned_target": (
                "yes"
                if any(
                    bool(item.get("profit_exit_below_planned_target"))
                    for item in after_target_anchor_fix_rows
                )
                else "no"
            ),
            "after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct": (
                "yes"
                if any(
                    bool(item.get("stop_loss_exceeded_planned_stop_over_0_25pct"))
                    for item in after_target_anchor_fix_rows
                )
                else "no"
            ),
            "after_target_anchor_fix_all_followed_planned_metadata": (
                "yes"
                if (
                    after_target_anchor_fix_rows
                    and all(
                        item.get("followed_planned_metadata") == "yes"
                        for item in after_target_anchor_fix_rows
                    )
                )
                else "no"
            ),
            "post_fix_followed_planned_metadata_count": sum(
                1 for item in post_fix_rows if item.get("followed_planned_metadata") == "yes"
            ),
            "post_fix_not_followed_planned_metadata_count": sum(
                1 for item in post_fix_rows if item.get("followed_planned_metadata") == "no"
            ),
            "post_fix_unknown_planned_metadata_count": sum(
                1 for item in post_fix_rows if item.get("followed_planned_metadata") == "unknown"
            ),
            "post_fix_stop_loss_exceeded_planned_stop_over_0_25pct_count": sum(
                1
                for item in post_fix_rows
                if bool(item.get("stop_loss_exceeded_planned_stop_over_0_25pct"))
            ),
            "post_fix_profit_exit_below_planned_target_count": sum(
                1
                for item in post_fix_rows
                if bool(item.get("profit_exit_below_planned_target"))
            ),
            "any_post_fix_exit_not_followed_planned_metadata": (
                "yes"
                if any(item.get("followed_planned_metadata") == "no" for item in post_fix_rows)
                else "no"
            ),
            "any_post_fix_stop_loss_exceeded_planned_stop_over_0_25pct": (
                "yes"
                if any(
                    bool(item.get("stop_loss_exceeded_planned_stop_over_0_25pct"))
                    for item in post_fix_rows
                )
                else "no"
            ),
            "any_post_fix_profit_exit_below_planned_target": (
                "yes"
                if any(bool(item.get("profit_exit_below_planned_target")) for item in post_fix_rows)
                else "no"
            ),
        }

    def _public_active_candidate_trade_row(
        self,
        trade: dict[str, Any],
        *,
        path_audit: dict[str, Any],
        fix_phase: str,
    ) -> dict[str, Any]:
        stop_loss_exceeded = self._stop_loss_exceeded_planned_stop_over_0_25pct(trade)
        profit_exit_below_target = self._profit_exit_below_planned_target(trade)
        followed_planned_metadata = self._followed_planned_metadata_status(
            trade=trade,
            stop_loss_exceeded=stop_loss_exceeded,
            profit_exit_below_target=profit_exit_below_target,
        )
        return {
            "symbol": str(trade.get("symbol", "") or "").strip().upper(),
            "entry_time": _fmt_dt(trade.get("entry_time")),
            "exit_time": _fmt_dt(trade.get("exit_time")),
            "exit_reason": str(trade.get("exit_reason", "") or "").strip(),
            "entry_price": _to_float(trade.get("entry_price")),
            "planned_stop": _to_float(trade.get("planned_stop_price")),
            "planned_target": _to_float(trade.get("planned_target_price")),
            "exit_price": _to_float(trade.get("exit_price")),
            "pnl_pct": _to_float(trade.get("gross_pnl_pct")),
            "pnl_usd": _to_float(trade.get("gross_pnl_usd")),
            "fix_phase": fix_phase,
            "followed_planned_metadata": followed_planned_metadata,
            "stop_loss_exceeded_planned_stop_over_0_25pct": stop_loss_exceeded,
            "profit_exit_below_planned_target": profit_exit_below_target,
            "path_audit": path_audit,
        }

    def _stop_loss_exceeded_planned_stop_over_0_25pct(self, trade: dict[str, Any]) -> bool:
        if str(trade.get("exit_reason", "") or "").strip() != "stop_loss_hit":
            return False
        planned_stop = _to_float(trade.get("planned_stop_price"))
        entry_price = _to_float(trade.get("entry_price"))
        pnl_pct = _to_float(trade.get("gross_pnl_pct"))
        if planned_stop is None or entry_price is None or pnl_pct is None or entry_price <= 0.0:
            return False
        planned_stop_pct = ((planned_stop / entry_price) - 1.0) * 100.0
        overshoot_pct = abs(float(pnl_pct)) - abs(planned_stop_pct)
        return overshoot_pct > 0.25

    def _profit_exit_below_planned_target(self, trade: dict[str, Any]) -> bool:
        exit_reason = str(trade.get("exit_reason", "") or "").strip()
        if exit_reason not in {"profit_capture_hit", "take_profit_hit", "profit_after_one_hour"}:
            return False
        planned_target = _to_float(trade.get("planned_target_price"))
        exit_price = _to_float(trade.get("exit_price"))
        if planned_target is None or exit_price is None:
            return False
        return exit_price + 1e-9 < planned_target

    def _followed_planned_metadata_status(
        self,
        *,
        trade: dict[str, Any],
        stop_loss_exceeded: bool,
        profit_exit_below_target: bool,
    ) -> str:
        exit_reason = str(trade.get("exit_reason", "") or "").strip()
        if stop_loss_exceeded or profit_exit_below_target:
            return "no"
        if exit_reason == "stop_loss_hit":
            planned_stop = _to_float(trade.get("planned_stop_price"))
            entry_price = _to_float(trade.get("entry_price"))
            pnl_pct = _to_float(trade.get("gross_pnl_pct"))
            if planned_stop is None or entry_price is None or pnl_pct is None:
                return "unknown"
        if exit_reason in {"profit_capture_hit", "take_profit_hit", "profit_after_one_hour"}:
            planned_target = _to_float(trade.get("planned_target_price"))
            exit_price = _to_float(trade.get("exit_price"))
            if planned_target is None or exit_price is None:
                return "unknown"
        return "yes"

    def _render_active_exact_candidate_review(self, review: dict[str, Any]) -> list[str]:
        if not review:
            return []
        if review.get("status") != "ok":
            return [
                "Active exact paper candidate post-fix review:",
                f"- status={review.get('status', 'unavailable')} | reason={review.get('reason', '-')}",
            ]
        lines = [
            "Active exact paper candidate post-fix review:",
            (
                f"- strategy_id={review.get('strategy_id', '-')}"
                f" | profile_id={review.get('profile_id', '-')}"
                f" | timeframe={review.get('timeframe', '-')}"
                f" | variant_id={review.get('variant_id', '-')}"
                f" | fix_deployed_at={review.get('guard_fix_deployed_at', '-')}"
            ),
            (
                f"- pre_fix_trade_count={review.get('pre_fix_trade_count', 0)}"
                f" | post_fix_trade_count={review.get('post_fix_trade_count', 0)}"
                f" | post_fix_symbols={','.join(review.get('post_fix_symbols', []) or []) or '-'}"
            ),
            (
                f"- pre_runtime_fix_trade_count={review.get('pre_runtime_fix_trade_count', 0)}"
                f" | after_stop_anchor_fix_trade_count="
                f"{review.get('after_stop_anchor_fix_trade_count', 0)}"
                f" | after_target_anchor_fix_trade_count="
                f"{review.get('after_target_anchor_fix_trade_count', 0)}"
                f" | after_target_anchor_fix_expectancy="
                f"{_fmt_money(review.get('after_target_anchor_fix_expectancy'))}"
            ),
            (
                "- after_target_anchor_fix_any_profit_exit_below_planned_target="
                f"{review.get('after_target_anchor_fix_any_profit_exit_below_planned_target', 'no')}"
                f" | after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct="
                f"{review.get('after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct', 'no')}"
                f" | after_target_anchor_fix_all_followed_planned_metadata="
                f"{review.get('after_target_anchor_fix_all_followed_planned_metadata', 'no')}"
            ),
            (
                f"- any_post_fix_exit_not_followed_planned_metadata="
                f"{review.get('any_post_fix_exit_not_followed_planned_metadata', 'no')}"
                f" | any_post_fix_stop_loss_exceeded_planned_stop_over_0_25pct="
                f"{review.get('any_post_fix_stop_loss_exceeded_planned_stop_over_0_25pct', 'no')}"
                f" | any_post_fix_profit_exit_below_planned_target="
                f"{review.get('any_post_fix_profit_exit_below_planned_target', 'no')}"
            ),
            "Pre-fix exact candidate trades:",
        ]
        pre_fix_rows = list(review.get("pre_fix_rows", []) or [])
        if pre_fix_rows:
            for item in pre_fix_rows:
                row = _as_dict(item)
                lines.append(
                    (
                        f"- {row.get('symbol', '-')}"
                        f" | entry={row.get('entry_time', '-')}"
                        f" | exit={row.get('exit_time', '-')}"
                        f" | reason={row.get('exit_reason', '-')}"
                        f" | pnl={_fmt_pct(row.get('pnl_pct'))}"
                        f" | pnl_usd={_fmt_money(row.get('pnl_usd'))}"
                    )
                )
        else:
            lines.append("- none")
        lines.extend(
            self._render_exact_candidate_phase_rows(
                title="After stop-anchor fix exact candidate trades:",
                rows=list(review.get("after_stop_anchor_fix_rows", []) or []),
            )
        )
        lines.extend(
            self._render_exact_candidate_phase_rows(
                title="After target-anchor fix exact candidate trades:",
                rows=list(review.get("after_target_anchor_fix_rows", []) or []),
            )
        )
        return lines

    def _render_exact_candidate_phase_rows(
        self,
        *,
        title: str,
        rows: list[dict[str, Any]],
    ) -> list[str]:
        lines = [title]
        if not rows:
            lines.append("- none")
            return lines
        for item in rows:
            row = _as_dict(item)
            lines.append(
                (
                    f"- {row.get('symbol', '-')}"
                    f" | phase={row.get('fix_phase', '-')}"
                    f" | entry={row.get('entry_time', '-')}"
                    f" | exit={row.get('exit_time', '-')}"
                    f" | reason={row.get('exit_reason', '-')}"
                    f" | entry_price={_fmt_price(row.get('entry_price'))}"
                    f" | planned_stop={_fmt_price(row.get('planned_stop'))}"
                    f" | planned_target={_fmt_price(row.get('planned_target'))}"
                    f" | exit_price={_fmt_price(row.get('exit_price'))}"
                    f" | pnl={_fmt_pct(row.get('pnl_pct'))}"
                    f" | pnl_usd={_fmt_money(row.get('pnl_usd'))}"
                    f" | followed_planned_metadata={row.get('followed_planned_metadata', 'unknown')}"
                    f" | stop_loss_exceeded_planned_stop_over_0_25pct="
                    f"{'yes' if row.get('stop_loss_exceeded_planned_stop_over_0_25pct') else 'no'}"
                    f" | profit_exit_below_planned_target="
                    f"{'yes' if row.get('profit_exit_below_planned_target') else 'no'}"
                )
            )
            path_audit = _as_dict(row.get("path_audit"))
            lines.append(
                (
                    f"  path_audit: entry_time={path_audit.get('entry_time', '-')}"
                    f" | status={path_audit.get('status', '-')}"
                    f" | stop_hit_time={path_audit.get('stop_hit_time', '-')}"
                    f" | target_hit_time={path_audit.get('target_hit_time', '-')}"
                    f" | first={path_audit.get('which_happened_first', '-')}"
                    f" | mae_before_exit={_fmt_pct(path_audit.get('minimum_adverse_excursion_before_exit_pct'))}"
                    f" | mfe_before_exit={_fmt_pct(path_audit.get('maximum_favorable_excursion_before_exit_pct'))}"
                    f" | mfe_after_exit_15m={_fmt_pct(path_audit.get('maximum_favorable_excursion_after_exit_15m_pct'))}"
                    f" | mfe_after_exit_1h={_fmt_pct(path_audit.get('maximum_favorable_excursion_after_exit_1h_pct'))}"
                    f" | mfe_after_exit_4h={_fmt_pct(path_audit.get('maximum_favorable_excursion_after_exit_4h_pct'))}"
                    f" | stopped_out_before_later_hitting_target="
                    f"{path_audit.get('stopped_out_before_later_hitting_target', 'unknown')}"
                    f" | paper_path_source={path_audit.get('paper_path_source', '-')}"
                    f" | paper_path_timeframe={path_audit.get('paper_path_timeframe', '-')}"
                    f" | paper_path_pre_exit_bars={path_audit.get('paper_path_pre_exit_bars_count', '-')}"
                    f" | paper_runtime_evidence_used={path_audit.get('paper_runtime_evidence_used', 'no')}"
                    f" | paper_runtime_source={path_audit.get('paper_runtime_trigger_source', '-')}"
                    f" | paper_runtime_basis={path_audit.get('paper_runtime_decision_data_basis', '-')}"
                    f" | paper_runtime_timestamp={path_audit.get('paper_runtime_source_timestamp', '-')}"
                    f" | replay_checkpoint={path_audit.get('replay_checkpoint_code', '-')}"
                    f" | replay_assumed_different_stop_target_order="
                    f"{path_audit.get('replay_assumed_different_stop_target_order_than_paper_runtime', 'unknown')}"
                )
            )
            if path_audit.get("reason"):
                lines.append(f"  path_audit_reason: {path_audit.get('reason', '-')}")
        return lines

    def _expectancy_for_public_rows(self, rows: list[dict[str, Any]]) -> float | None:
        pnl_values = [
            float(row["pnl_usd"])
            for row in rows
            if row.get("pnl_usd") is not None
        ]
        if not pnl_values:
            return None
        return sum(pnl_values) / len(pnl_values)

    def _trade_path_audit(
        self,
        *,
        trade: dict[str, Any],
        replay_outcomes_by_checkpoint: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        entry_time = _to_datetime(trade.get("entry_time"))
        exit_time = _to_datetime(trade.get("exit_time"))
        entry_price = _to_float(trade.get("entry_price"))
        planned_stop = _to_float(trade.get("planned_stop_price"))
        planned_target = _to_float(trade.get("planned_target_price"))
        if entry_time is None or exit_time is None or entry_price is None or entry_price <= 0.0:
            return {
                "status": "unavailable",
                "reason": "Missing entry/exit time or entry price for path audit.",
                "entry_time": _fmt_dt(trade.get("entry_time")),
            }
        runtime_evidence = self._runtime_exit_trigger_evidence(trade=trade)
        audit_end = self._path_audit_end_time(
            trade=trade,
            entry_time=entry_time,
            exit_time=exit_time,
        )
        path_context = self._load_trade_path_bars_with_context(
            trade=trade,
            start_at=entry_time,
            end_at=audit_end,
        )
        bars = list(path_context.get("bars", []) or [])
        selected_timeframe = str(path_context.get("timeframe", "") or "").strip()
        selected_source = ",".join(path_context.get("sources", []) or [])
        if not bars:
            return {
                "status": "unavailable",
                "reason": "No stored historical bars were available for path audit.",
                "entry_time": _fmt_dt(entry_time),
                "paper_path_source": selected_source or "-",
                "paper_path_timeframe": selected_timeframe or "-",
                "paper_path_bars_loaded_count": 0,
                "paper_path_pre_exit_bars_count": 0,
            }
        pre_exit_bars = [
            dict(bar)
            for bar in bars
            if (_to_datetime(bar.get("bar_timestamp") or bar.get("captured_at")) or exit_time)
            <= exit_time
        ]
        paper_path_reason = ""
        if not pre_exit_bars:
            first_bar_at = _fmt_dt(bars[0].get("bar_timestamp") or bars[0].get("captured_at"))
            paper_path_reason = (
                "No stored pre-exit bars were available for the selected path audit window; "
                f"selected {selected_source or '-'} {selected_timeframe or '-'} first bar starts at {first_bar_at}."
            )
        stop_hit_time = self._first_touch_time(
            bars=pre_exit_bars,
            threshold=planned_stop,
            touch_side="stop",
        )
        target_hit_time = self._first_touch_time(
            bars=pre_exit_bars,
            threshold=planned_target,
            touch_side="target",
        )
        if runtime_evidence:
            stop_hit_time = runtime_evidence.get("stop_hit_time") or None
            target_hit_time = runtime_evidence.get("target_hit_time") or None
        replay_checkpoint = self._replay_checkpoint_for_trade(
            trade=trade,
            replay_outcomes_by_checkpoint=replay_outcomes_by_checkpoint,
        )
        replay_first = self._replay_first_touch_label(replay_checkpoint)
        first = (
            str(runtime_evidence.get("which_happened_first", "") or "").strip()
            if runtime_evidence
            else self._first_touch_label(
                stop_hit_time=stop_hit_time,
                target_hit_time=target_hit_time,
            )
        )
        if not first:
            first = self._first_touch_label(
                stop_hit_time=stop_hit_time,
                target_hit_time=target_hit_time,
            )
        if not pre_exit_bars:
            if runtime_evidence:
                return {
                    "status": "runtime_evidence_only",
                    "reason": (
                        "Persisted runtime trigger evidence was used because no stored "
                        "pre-exit path bars were available."
                    ),
                    "entry_time": _fmt_dt(entry_time),
                    "stop_hit_time": _fmt_dt(stop_hit_time),
                    "target_hit_time": _fmt_dt(target_hit_time),
                    "which_happened_first": first,
                    "minimum_adverse_excursion_before_exit_pct": None,
                    "maximum_favorable_excursion_before_exit_pct": None,
                    "maximum_favorable_excursion_after_exit_15m_pct": self._post_exit_mfe_pct(
                        bars=bars,
                        entry_price=entry_price,
                        exit_time=exit_time,
                        horizon_minutes=15,
                    ),
                    "maximum_favorable_excursion_after_exit_1h_pct": self._post_exit_mfe_pct(
                        bars=bars,
                        entry_price=entry_price,
                        exit_time=exit_time,
                        horizon_minutes=60,
                    ),
                    "maximum_favorable_excursion_after_exit_4h_pct": self._post_exit_mfe_pct(
                        bars=bars,
                        entry_price=entry_price,
                        exit_time=exit_time,
                        horizon_minutes=240,
                    ),
                    "stopped_out_before_later_hitting_target": self._yes_no_unknown(
                        self._first_touch_time(
                            bars=[
                                dict(bar)
                                for bar in bars
                                if (_to_datetime(bar.get("bar_timestamp") or bar.get("captured_at")) or entry_time)
                                > exit_time
                            ],
                            threshold=planned_target,
                            touch_side="target",
                        )
                        is not None
                    ) if str(trade.get("exit_reason", "") or "").strip() == "stop_loss_hit" else "no",
                    "replay_checkpoint_code": str(replay_checkpoint.get("checkpoint_code", "") or "").strip(),
                    "replay_first_touch": replay_first,
                    "replay_outcome_status": str(replay_checkpoint.get("outcome_status", "") or "").strip()
                    if replay_checkpoint
                    else "",
                    "replay_assumed_different_stop_target_order_than_paper_runtime": (
                        "unknown"
                        if first in {"none", "unknown"} or replay_first in {"none", "unknown"}
                        else self._yes_no_unknown(first != replay_first)
                    ),
                    "paper_path_source": selected_source or "-",
                    "paper_path_timeframe": selected_timeframe or "-",
                    "paper_path_bars_loaded_count": len(bars),
                    "paper_path_pre_exit_bars_count": 0,
                    "paper_runtime_evidence_used": "yes",
                    "paper_runtime_trigger_source": runtime_evidence.get("trigger_source", "-"),
                    "paper_runtime_decision_data_basis": runtime_evidence.get(
                        "decision_data_basis",
                        "-",
                    ),
                    "paper_runtime_source_timestamp": _fmt_dt(
                        runtime_evidence.get("source_timestamp_used")
                    ),
                    "paper_runtime_winning_condition": runtime_evidence.get(
                        "which_condition_won",
                        "-",
                    ),
                }
            return {
                "status": "path_data_unavailable",
                "reason": paper_path_reason,
                "entry_time": _fmt_dt(entry_time),
                "stop_hit_time": "-",
                "target_hit_time": "-",
                "which_happened_first": "path_unavailable",
                "minimum_adverse_excursion_before_exit_pct": None,
                "maximum_favorable_excursion_before_exit_pct": None,
                "maximum_favorable_excursion_after_exit_15m_pct": self._post_exit_mfe_pct(
                    bars=bars,
                    entry_price=entry_price,
                    exit_time=exit_time,
                    horizon_minutes=15,
                ),
                "maximum_favorable_excursion_after_exit_1h_pct": self._post_exit_mfe_pct(
                    bars=bars,
                    entry_price=entry_price,
                    exit_time=exit_time,
                    horizon_minutes=60,
                ),
                "maximum_favorable_excursion_after_exit_4h_pct": self._post_exit_mfe_pct(
                    bars=bars,
                    entry_price=entry_price,
                    exit_time=exit_time,
                    horizon_minutes=240,
                ),
                "stopped_out_before_later_hitting_target": self._yes_no_unknown(
                    self._first_touch_time(
                        bars=[
                            dict(bar)
                            for bar in bars
                            if (_to_datetime(bar.get("bar_timestamp") or bar.get("captured_at")) or entry_time)
                            > exit_time
                        ],
                        threshold=planned_target,
                        touch_side="target",
                    )
                    is not None
                ) if str(trade.get("exit_reason", "") or "").strip() == "stop_loss_hit" else "no",
                "replay_checkpoint_code": str(replay_checkpoint.get("checkpoint_code", "") or "").strip(),
                "replay_first_touch": replay_first,
                "replay_outcome_status": str(replay_checkpoint.get("outcome_status", "") or "").strip()
                if replay_checkpoint
                else "",
                "replay_assumed_different_stop_target_order_than_paper_runtime": "unknown",
                "paper_path_source": selected_source or "-",
                "paper_path_timeframe": selected_timeframe or "-",
                "paper_path_bars_loaded_count": len(bars),
                "paper_path_pre_exit_bars_count": 0,
                "paper_runtime_evidence_used": "no",
            }
        return {
            "status": "runtime_evidence_and_path" if runtime_evidence else "ok",
            "entry_time": _fmt_dt(entry_time),
            "stop_hit_time": _fmt_dt(stop_hit_time),
            "target_hit_time": _fmt_dt(target_hit_time),
            "which_happened_first": first,
            "minimum_adverse_excursion_before_exit_pct": self._excursion_pct(
                bars=pre_exit_bars,
                entry_price=entry_price,
                until_at=exit_time,
                mode="adverse",
            ),
            "maximum_favorable_excursion_before_exit_pct": self._excursion_pct(
                bars=pre_exit_bars,
                entry_price=entry_price,
                until_at=exit_time,
                mode="favorable",
            ),
            "maximum_favorable_excursion_after_exit_15m_pct": self._post_exit_mfe_pct(
                bars=bars,
                entry_price=entry_price,
                exit_time=exit_time,
                horizon_minutes=15,
            ),
            "maximum_favorable_excursion_after_exit_1h_pct": self._post_exit_mfe_pct(
                bars=bars,
                entry_price=entry_price,
                exit_time=exit_time,
                horizon_minutes=60,
            ),
            "maximum_favorable_excursion_after_exit_4h_pct": self._post_exit_mfe_pct(
                bars=bars,
                entry_price=entry_price,
                exit_time=exit_time,
                horizon_minutes=240,
            ),
            "stopped_out_before_later_hitting_target": self._yes_no_unknown(
                self._first_touch_time(
                    bars=[
                        dict(bar)
                        for bar in bars
                        if (_to_datetime(bar.get("bar_timestamp") or bar.get("captured_at")) or entry_time)
                        > exit_time
                    ],
                    threshold=planned_target,
                    touch_side="target",
                )
                is not None
            ) if str(trade.get("exit_reason", "") or "").strip() == "stop_loss_hit" else "no",
            "replay_checkpoint_code": str(replay_checkpoint.get("checkpoint_code", "") or "").strip(),
            "replay_first_touch": replay_first,
            "replay_outcome_status": str(replay_checkpoint.get("outcome_status", "") or "").strip()
            if replay_checkpoint
            else "",
            "replay_assumed_different_stop_target_order_than_paper_runtime": (
                "unknown"
                if first in {"none", "unknown"} or replay_first in {"none", "unknown"}
                else self._yes_no_unknown(first != replay_first)
            ),
            "paper_path_source": selected_source or "-",
            "paper_path_timeframe": selected_timeframe or "-",
            "paper_path_bars_loaded_count": len(bars),
            "paper_path_pre_exit_bars_count": len(pre_exit_bars),
            "paper_runtime_evidence_used": "yes" if runtime_evidence else "no",
            "paper_runtime_trigger_source": runtime_evidence.get("trigger_source", "-")
            if runtime_evidence
            else "-",
            "paper_runtime_decision_data_basis": runtime_evidence.get(
                "decision_data_basis",
                "-",
            )
            if runtime_evidence
            else "-",
            "paper_runtime_source_timestamp": _fmt_dt(runtime_evidence.get("source_timestamp_used"))
            if runtime_evidence
            else "-",
            "paper_runtime_winning_condition": runtime_evidence.get("which_condition_won", "-")
            if runtime_evidence
            else "-",
        }

    def _runtime_exit_trigger_evidence(
        self,
        *,
        trade: dict[str, Any],
    ) -> dict[str, Any]:
        evidence = _as_dict(trade.get("exit_trigger_evidence"))
        timestamp = _to_datetime(evidence.get("source_timestamp_used"))
        if not evidence or timestamp is None:
            return {}
        stop_hit_time = timestamp if bool(evidence.get("stop_condition_met")) else None
        target_hit_time = timestamp if bool(evidence.get("target_condition_met")) else None
        first = self._runtime_first_touch_label(
            stop_hit_time=stop_hit_time,
            target_hit_time=target_hit_time,
            which_condition_won=str(evidence.get("which_condition_won", "") or "").strip(),
        )
        return {
            **evidence,
            "stop_hit_time": stop_hit_time,
            "target_hit_time": target_hit_time,
            "which_happened_first": first,
        }

    def _runtime_first_touch_label(
        self,
        *,
        stop_hit_time: datetime | None,
        target_hit_time: datetime | None,
        which_condition_won: str,
    ) -> str:
        if stop_hit_time is None and target_hit_time is None:
            return "none"
        if stop_hit_time is not None and target_hit_time is not None:
            if which_condition_won == "stop_loss_hit":
                return "stop"
            if which_condition_won in {"take_profit_hit", "profit_capture_hit"}:
                return "target"
            return "same_bar"
        if stop_hit_time is not None:
            return "stop"
        return "target"

    def _path_audit_end_time(
        self,
        *,
        trade: dict[str, Any],
        entry_time: datetime,
        exit_time: datetime,
    ) -> datetime:
        audit_end = exit_time + timedelta(hours=4)
        holding_window_minutes = _to_float(
            trade.get("planned_max_hold_window_minutes")
            or trade.get("planned_holding_window_minutes")
        )
        if holding_window_minutes is not None and holding_window_minutes > 0:
            replay_end = entry_time + timedelta(minutes=float(holding_window_minutes))
            if replay_end > audit_end:
                audit_end = replay_end
        return audit_end

    def _trade_sources(self, trade: dict[str, Any]) -> list[str]:
        symbol = str(trade.get("symbol", "") or "").strip().upper()
        if "/" in symbol:
            return ["alpaca_crypto_data"]
        return ["alpaca_market_data"]

    def _trade_timeframes_for_path_audit(self, trade: dict[str, Any]) -> list[str]:
        timeframe = str(trade.get("timeframe", "") or "").strip()
        ordered = ["1Min", "5Min", "15Min", "1Hour", "4Hour", timeframe]
        seen: set[str] = set()
        result: list[str] = []
        for item in ordered:
            normalized = str(item or "").strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            result.append(normalized)
        return result

    def _load_trade_path_bars_with_context(
        self,
        *,
        trade: dict[str, Any],
        start_at: datetime,
        end_at: datetime,
    ) -> dict[str, Any]:
        symbol = str(trade.get("symbol", "") or "").strip().upper()
        if not symbol:
            return {"bars": [], "timeframe": "", "sources": []}
        lister = getattr(self.usage_ledger, "list_historical_bars", None)
        if not callable(lister):
            return {"bars": [], "timeframe": "", "sources": []}
        sources = self._trade_sources(trade)
        for timeframe in self._trade_timeframes_for_path_audit(trade):
            rows = list(
                lister(
                    timeframe=timeframe,
                    sources=sources,
                    start_at=start_at,
                    end_at=end_at,
                    symbols=[symbol],
                    limit=5000,
                )
                or []
            )
            if rows:
                return {
                    "bars": [dict(row) for row in rows],
                    "timeframe": timeframe,
                    "sources": list(sources),
                }
        return {"bars": [], "timeframe": "", "sources": list(sources)}

    def _first_touch_time(
        self,
        *,
        bars: list[dict[str, Any]],
        threshold: float | None,
        touch_side: str,
    ) -> datetime | None:
        if threshold is None:
            return None
        for bar in bars:
            observed_at = _to_datetime(bar.get("bar_timestamp") or bar.get("captured_at"))
            if observed_at is None:
                continue
            if touch_side == "stop":
                low_price = _to_float(bar.get("low_price"))
                if low_price is not None and low_price <= threshold:
                    return observed_at
            else:
                high_price = _to_float(bar.get("high_price"))
                if high_price is not None and high_price >= threshold:
                    return observed_at
        return None

    def _first_touch_label(
        self,
        *,
        stop_hit_time: datetime | None,
        target_hit_time: datetime | None,
    ) -> str:
        if stop_hit_time is None and target_hit_time is None:
            return "none"
        if stop_hit_time is None:
            return "target"
        if target_hit_time is None:
            return "stop"
        if stop_hit_time == target_hit_time:
            return "same_bar"
        if stop_hit_time < target_hit_time:
            return "stop"
        return "target"

    def _excursion_pct(
        self,
        *,
        bars: list[dict[str, Any]],
        entry_price: float,
        until_at: datetime,
        mode: str,
    ) -> float | None:
        selected: list[float] = []
        for bar in bars:
            observed_at = _to_datetime(bar.get("bar_timestamp") or bar.get("captured_at"))
            if observed_at is None or observed_at > until_at:
                continue
            value = _to_float(bar.get("low_price") if mode == "adverse" else bar.get("high_price"))
            if value is not None:
                selected.append(value)
        if not selected or entry_price <= 0.0:
            return None
        chosen = min(selected) if mode == "adverse" else max(selected)
        return round(((chosen / entry_price) - 1.0) * 100.0, 4)

    def _post_exit_mfe_pct(
        self,
        *,
        bars: list[dict[str, Any]],
        entry_price: float,
        exit_time: datetime,
        horizon_minutes: int,
    ) -> float | None:
        end_at = exit_time + timedelta(minutes=int(horizon_minutes))
        highs: list[float] = []
        for bar in bars:
            observed_at = _to_datetime(bar.get("bar_timestamp") or bar.get("captured_at"))
            if observed_at is None or observed_at <= exit_time or observed_at > end_at:
                continue
            high_price = _to_float(bar.get("high_price"))
            if high_price is not None:
                highs.append(high_price)
        if not highs or entry_price <= 0.0:
            return None
        return round(((max(highs) / entry_price) - 1.0) * 100.0, 4)

    def _load_shadow_outcomes_for_proposals(
        self,
        *,
        proposal_ids: list[str],
    ) -> dict[str, dict[str, dict[str, Any]]]:
        clean_ids = [str(item).strip() for item in proposal_ids if str(item).strip()]
        if not clean_ids:
            return {}
        if self.usage_ledger.backend == "postgres":
            with self.usage_ledger._connect_postgres(scope="core") as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        SELECT p.proposal_id, p.holding_window_code, p.holding_window_minutes,
                               o.checkpoint_code, o.outcome_status, o.evaluated_at, o.raw_json
                        FROM shadow_trade_proposals p
                        JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                        WHERE p.proposal_id = ANY(%s)
                          AND o.evaluated_at IS NOT NULL
                        ORDER BY p.proposal_id ASC, o.checkpoint_minutes ASC
                        """,
                        (clean_ids,),
                    )
                    rows = cursor.fetchall()
            ordered = [dict(row) for row in rows]
        else:
            placeholders = ",".join("?" for _ in clean_ids)
            with self.usage_ledger._connect_sqlite() as connection:
                rows = connection.execute(
                    f"""
                    SELECT p.proposal_id, p.holding_window_code, p.holding_window_minutes,
                           o.checkpoint_code, o.outcome_status, o.evaluated_at, o.raw_json
                    FROM shadow_trade_proposals p
                    JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                    WHERE p.proposal_id IN ({placeholders})
                      AND o.evaluated_at IS NOT NULL
                    ORDER BY p.proposal_id ASC, o.checkpoint_minutes ASC
                    """,
                    tuple(clean_ids),
                ).fetchall()
            ordered = [dict(row) for row in rows]
        grouped: dict[str, dict[str, dict[str, Any]]] = {}
        for row in ordered:
            proposal_id = str(row.get("proposal_id", "") or "").strip()
            checkpoint_code = str(row.get("checkpoint_code", "") or "").strip().lower()
            if not proposal_id or not checkpoint_code:
                continue
            payload = self._coerce_json(row.get("raw_json"))
            grouped.setdefault(proposal_id, {})[checkpoint_code] = {
                "proposal_id": proposal_id,
                "holding_window_code": str(row.get("holding_window_code", "") or "").strip(),
                "holding_window_minutes": _to_float(row.get("holding_window_minutes")),
                "checkpoint_code": checkpoint_code,
                "outcome_status": str(row.get("outcome_status", "") or "").strip(),
                "evaluated_at": _fmt_dt(row.get("evaluated_at")),
                "raw_json": payload,
            }
        return grouped

    def _replay_checkpoint_for_trade(
        self,
        *,
        trade: dict[str, Any],
        replay_outcomes_by_checkpoint: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        planned_code = str(trade.get("planned_holding_window_code", "") or "").strip().lower()
        if planned_code and planned_code in replay_outcomes_by_checkpoint:
            return replay_outcomes_by_checkpoint[planned_code]
        planned_minutes = _to_float(
            trade.get("planned_holding_window_minutes")
            or trade.get("planned_max_hold_window_minutes")
        )
        if planned_minutes is not None:
            normalized = self._holding_window_code_from_minutes(int(planned_minutes))
            if normalized and normalized in replay_outcomes_by_checkpoint:
                return replay_outcomes_by_checkpoint[normalized]
        for key in ("4h", "240m", "1d", "1h", "15m"):
            if key in replay_outcomes_by_checkpoint:
                return replay_outcomes_by_checkpoint[key]
        return {}

    def _holding_window_code_from_minutes(self, minutes: int) -> str:
        if minutes <= 0:
            return ""
        if minutes % (24 * 60) == 0:
            return f"{minutes // (24 * 60)}d"
        if minutes % 60 == 0:
            return f"{minutes // 60}h"
        return f"{minutes}m"

    def _replay_first_touch_label(self, replay_checkpoint: dict[str, Any]) -> str:
        if not replay_checkpoint:
            return "unknown"
        status = str(replay_checkpoint.get("outcome_status", "") or "").strip()
        if status in {"stop_hit", "break_even_stop"}:
            return "stop"
        if status == "target_hit":
            return "target"
        if status == "ambiguous_range":
            return "same_bar"
        if status == "time_exit":
            payload = _as_dict(replay_checkpoint.get("raw_json"))
            for item in _as_list(payload.get("profit_target_ladder")):
                ladder = _as_dict(item)
                if bool(ladder.get("stop_hit_before_target")):
                    return "stop"
                if bool(ladder.get("target_hit")):
                    return "target"
        return "none"

    def _yes_no_unknown(self, value: bool | None) -> str:
        if value is None:
            return "unknown"
        return "yes" if value else "no"

    def _load_entry_orders(self, *, strategy_id: str) -> list[dict[str, Any]]:
        if self.usage_ledger.backend == "postgres":
            with self.usage_ledger._connect_postgres() as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        SELECT proposal_id, strategy_id, symbol, submitted_at AS entry_submitted_at,
                               filled_avg_price AS entry_price
                        FROM paper_trade_orders
                        WHERE side = %s
                          AND status = %s
                          AND proposal_id <> %s
                          AND strategy_id = %s
                        ORDER BY submitted_at DESC, proposal_id DESC
                        """,
                        ("buy", "filled", "", strategy_id),
                    )
                    rows = cursor.fetchall()
            return [dict(row) for row in rows]

        with self.usage_ledger._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT proposal_id, strategy_id, symbol, submitted_at AS entry_submitted_at,
                       filled_avg_price AS entry_price
                FROM paper_trade_orders
                WHERE side = ?
                  AND status = ?
                  AND proposal_id <> ?
                  AND strategy_id = ?
                ORDER BY submitted_at DESC, proposal_id DESC
                """,
                ("buy", "filled", "", strategy_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def _load_latest_exit_by_proposal(self) -> dict[str, dict[str, Any]]:
        if self.usage_ledger.backend == "postgres":
            with self.usage_ledger._connect_postgres() as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        SELECT proposal_id, status AS exit_status, submitted_at AS exit_submitted_at,
                               filled_avg_price AS exit_price, raw_json
                        FROM paper_trade_orders
                        WHERE side = %s
                          AND proposal_id <> %s
                        ORDER BY proposal_id ASC, submitted_at DESC
                        """,
                        ("sell", ""),
                    )
                    rows = cursor.fetchall()
            ordered = [dict(row) for row in rows]
        else:
            with self.usage_ledger._connect_sqlite() as connection:
                rows = connection.execute(
                    """
                    SELECT proposal_id, status AS exit_status, submitted_at AS exit_submitted_at,
                           filled_avg_price AS exit_price, raw_json
                    FROM paper_trade_orders
                    WHERE side = ?
                      AND proposal_id <> ?
                    ORDER BY proposal_id ASC, submitted_at DESC
                    """,
                    ("sell", ""),
                ).fetchall()
            ordered = [dict(row) for row in rows]

        latest: dict[str, dict[str, Any]] = {}
        for row in ordered:
            proposal_id = str(row.get("proposal_id", "")).strip()
            if not proposal_id or proposal_id in latest:
                continue
            raw_json = row.get("raw_json")
            payload = self._coerce_json(raw_json)
            latest[proposal_id] = {
                **row,
                "exit_reason": str(payload.get("exit_reason", "") or "").strip(),
            }
        return latest

    def _load_checkpoints_by_proposal(
        self,
        *,
        strategy_id: str,
    ) -> dict[str, dict[str, Any]]:
        if self.usage_ledger.backend == "postgres":
            with self.usage_ledger._connect_postgres(scope="core") as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        SELECT p.proposal_id, o.checkpoint_code, o.realized_return_pct, o.raw_json
                        FROM shadow_trade_proposals p
                        JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                        WHERE p.strategy_id = %s
                          AND o.evaluated_at IS NOT NULL
                        ORDER BY p.proposal_id ASC, o.checkpoint_code ASC
                        """,
                        (strategy_id,),
                    )
                    rows = cursor.fetchall()
            ordered = [dict(row) for row in rows]
        else:
            with self.usage_ledger._connect_sqlite() as connection:
                rows = connection.execute(
                    """
                    SELECT p.proposal_id, o.checkpoint_code, o.realized_return_pct, o.raw_json
                    FROM shadow_trade_proposals p
                    JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                    WHERE p.strategy_id = ?
                      AND o.evaluated_at IS NOT NULL
                    ORDER BY p.proposal_id ASC, o.checkpoint_code ASC
                    """,
                    (strategy_id,),
                ).fetchall()
            ordered = [dict(row) for row in rows]

        grouped: dict[str, dict[str, Any]] = {}
        for row in ordered:
            proposal_id = str(row.get("proposal_id", "")).strip()
            checkpoint_code = str(row.get("checkpoint_code", "")).strip().lower()
            if not proposal_id or not checkpoint_code:
                continue
            proposal_group = grouped.setdefault(
                proposal_id,
                {"profit_target_hits": {}, "profit_target_statuses": {}},
            )
            proposal_group[checkpoint_code] = _to_float(row.get("realized_return_pct"))
            payload = self._coerce_json(row.get("raw_json"))
            for item in _as_list(payload.get("profit_target_ladder")):
                ladder_item = _as_dict(item)
                target_key = _target_key(ladder_item.get("target_pct"))
                if not target_key:
                    continue
                hit = bool(ladder_item.get("target_hit"))
                ambiguous = bool(ladder_item.get("ambiguous"))
                current_hit = bool(proposal_group["profit_target_hits"].get(target_key))
                proposal_group["profit_target_hits"][target_key] = current_hit or hit or ambiguous
                proposal_group["profit_target_statuses"].setdefault(
                    target_key,
                    str(ladder_item.get("status", "") or ""),
                )
        return grouped

    def _build_rows(
        self,
        *,
        entry_orders: list[dict[str, Any]],
        latest_exit_by_proposal: dict[str, dict[str, Any]],
        checkpoints_by_proposal: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in entry_orders:
            proposal_id = str(entry.get("proposal_id", "")).strip()
            if not proposal_id:
                continue
            exit_row = latest_exit_by_proposal.get(proposal_id, {})
            checkpoints = checkpoints_by_proposal.get(proposal_id, {})
            entry_price = _to_float(entry.get("entry_price"))
            exit_price = _to_float(exit_row.get("exit_price"))
            paper_return_pct = None
            if (
                entry_price is not None
                and exit_price is not None
                and abs(entry_price) > 0
            ):
                paper_return_pct = round(((exit_price - entry_price) / entry_price) * 100.0, 4)
            row = {
                "proposal_id": proposal_id,
                "symbol": str(entry.get("symbol", "")).upper(),
                "entry_submitted_at": _to_datetime(entry.get("entry_submitted_at")),
                "exit_submitted_at": _to_datetime(exit_row.get("exit_submitted_at")),
                "exit_status": str(exit_row.get("exit_status", "") or "").strip(),
                "exit_reason": str(exit_row.get("exit_reason", "") or "").strip(),
                "paper_return_pct": paper_return_pct,
                "shadow_15m": checkpoints.get("15m"),
                "shadow_1h": checkpoints.get("1h"),
                "shadow_1d": checkpoints.get("1d"),
                "shadow_7d": checkpoints.get("7d"),
                "profit_target_hits": checkpoints.get("profit_target_hits", {}),
                "profit_target_statuses": checkpoints.get("profit_target_statuses", {}),
            }
            row["best_shadow_window"] = self._best_shadow_window(row)
            rows.append(row)
        rows.sort(
            key=lambda item: item.get("entry_submitted_at") or datetime.min,
            reverse=True,
        )
        return rows

    def _summarize(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        comparable = [
            row
            for row in rows
            if row.get("shadow_1h") is not None and row.get("shadow_1d") is not None
        ]
        extended_comparable = [
            row
            for row in rows
            if row.get("shadow_1d") is not None and row.get("shadow_7d") is not None
        ]
        holding_rows = [
            row for row in comparable if row.get("exit_reason") == "holding_window_elapsed"
        ]
        paper_vs_shadow = [
            row
            for row in rows
            if row.get("paper_return_pct") is not None and row.get("shadow_1h") is not None
        ]
        return {
            "sample_rows": len(rows),
            "with_1h_and_1d": len(comparable),
            "holding_window_elapsed_rows": len(holding_rows),
            "one_day_beats_one_hour_count": sum(
                1 for row in comparable if float(row["shadow_1d"]) > float(row["shadow_1h"])
            ),
            "one_hour_beats_one_day_count": sum(
                1 for row in comparable if float(row["shadow_1h"]) > float(row["shadow_1d"])
            ),
            "avg_delta_1d_minus_1h": _avg(
                [float(row["shadow_1d"]) - float(row["shadow_1h"]) for row in comparable]
            ),
            "with_1d_and_7d": len(extended_comparable),
            "seven_day_beats_one_day_count": sum(
                1 for row in extended_comparable if float(row["shadow_7d"]) > float(row["shadow_1d"])
            ),
            "one_day_beats_seven_day_count": sum(
                1 for row in extended_comparable if float(row["shadow_1d"]) > float(row["shadow_7d"])
            ),
            "avg_delta_7d_minus_1d": _avg(
                [float(row["shadow_7d"]) - float(row["shadow_1d"]) for row in extended_comparable]
            ),
            "holding_elapsed_avg_delta_1d_minus_1h": _avg(
                [float(row["shadow_1d"]) - float(row["shadow_1h"]) for row in holding_rows]
            ),
            "paper_minus_shadow_1h_avg": _avg(
                [
                    float(row["paper_return_pct"]) - float(row["shadow_1h"])
                    for row in paper_vs_shadow
                ]
            ),
            "paper_minus_shadow_1h_count": len(paper_vs_shadow),
            "profit_target_hit_counts": self._profit_target_hit_counts(rows),
        }

    def _profit_target_hit_counts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in rows:
            hits = _as_dict(row.get("profit_target_hits"))
            for target_key, hit in hits.items():
                if hit:
                    counts[str(target_key)] = counts.get(str(target_key), 0) + 1
        return dict(sorted(counts.items(), key=lambda item: float(item[0])))

    def _best_shadow_window(self, row: dict[str, Any]) -> str:
        windows = {
            "15m": row.get("shadow_15m"),
            "1h": row.get("shadow_1h"),
            "1d": row.get("shadow_1d"),
            "7d": row.get("shadow_7d"),
        }
        values = {key: float(value) for key, value in windows.items() if value is not None}
        if not values:
            return ""
        return max(values, key=values.get)

    def _public_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "symbol": row.get("symbol", ""),
            "entry_submitted_at": _fmt_dt(row.get("entry_submitted_at")),
            "exit_status": row.get("exit_status", ""),
            "exit_reason": row.get("exit_reason", ""),
            "paper_return_pct": row.get("paper_return_pct"),
            "shadow_15m": row.get("shadow_15m"),
            "shadow_1h": row.get("shadow_1h"),
            "shadow_1d": row.get("shadow_1d"),
            "shadow_7d": row.get("shadow_7d"),
            "profit_target_hits": row.get("profit_target_hits", {}),
            "best_shadow_window": row.get("best_shadow_window", ""),
        }

    def _coerce_json(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if value in (None, ""):
            return {}
        try:
            parsed = json.loads(str(value))
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}


def _summary_text(summary: dict[str, Any]) -> str:
    return (
        f"rows={summary.get('sample_rows', 0)}"
        f" | 1d>1h={summary.get('one_day_beats_one_hour_count', 0)}"
        f" | 1h>1d={summary.get('one_hour_beats_one_day_count', 0)}"
        f" | avg(1d-1h)={_fmt_pct(summary.get('avg_delta_1d_minus_1h'))}"
        f" | 7d>1d={summary.get('seven_day_beats_one_day_count', 0)}"
        f" | 1d>7d={summary.get('one_day_beats_seven_day_count', 0)}"
        f" | avg(7d-1d)={_fmt_pct(summary.get('avg_delta_7d_minus_1d'))}"
        f" | holding_avg(1d-1h)={_fmt_pct(summary.get('holding_elapsed_avg_delta_1d_minus_1h'))}"
        f" | paper-shadow1h={_fmt_pct(summary.get('paper_minus_shadow_1h_avg'))}"
        f" | target_hits={_target_counts_text(summary.get('profit_target_hit_counts'))}"
        f" | comparable={summary.get('with_1h_and_1d', 0)}"
        f" | extended={summary.get('with_1d_and_7d', 0)}"
    )


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _fmt_pct(value: Any) -> str:
    number = _to_float(value)
    if number is None:
        return "-"
    return f"{number:+.2f}%"


def _fmt_money(value: Any) -> str:
    number = _to_float(value)
    if number is None:
        return "-"
    return f"{number:+.4f}"


def _fmt_price(value: Any) -> str:
    number = _to_float(value)
    if number is None:
        return "-"
    return f"{number:.4f}"


def _fmt_dt(value: Any) -> str:
    parsed = _to_datetime(value)
    if parsed is None:
        return "-"
    return parsed.isoformat(sep=" ", timespec="seconds")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _target_key(value: Any) -> str:
    number = _to_float(value)
    if number is None or number <= 0:
        return ""
    return f"{number:g}"


def _target_hits_text(value: Any) -> str:
    hits = _as_dict(value)
    if not hits:
        return "-"
    labels = [f"{key}%" for key, hit in sorted(hits.items(), key=lambda item: float(item[0])) if hit]
    return ",".join(labels) if labels else "none"


def _target_counts_text(value: Any) -> str:
    counts = _as_dict(value)
    if not counts:
        return "-"
    return ",".join(
        f"{key}%:{int(count)}"
        for key, count in sorted(counts.items(), key=lambda item: float(item[0]))
    )


def _to_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
