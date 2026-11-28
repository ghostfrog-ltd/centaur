from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from statistics import mean
from typing import Any

from app.framework.runtime.paper_execution_contract import (
    EXACT_REPLAY_CONTRACT_POLICY,
)
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import RealDictCursor, UsageLedger


SAFETY_STATEMENT = (
    "Read-only paper expectancy guard report. No paper orders, live orders, "
    "approvals, enabled variants, or exit rules were changed."
)
PAPER_RUNTIME_SAFETY_FIX_VERSION = "paper_runtime_safety_fix_v1"
PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT = datetime(
    2026, 6, 16, 19, 30, tzinfo=timezone.utc
)
PAPER_STOP_ANCHOR_FIX_DEPLOYED_AT = PAPER_RUNTIME_SAFETY_FIX_DEPLOYED_AT
PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT = datetime(
    2026, 6, 18, 13, 35, 38, tzinfo=timezone.utc
)
PAPER_FIX_PHASE_PRE_RUNTIME = "pre_runtime_fix"
PAPER_FIX_PHASE_AFTER_STOP_ANCHOR = "after_stop_anchor_fix"
PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR = "after_target_anchor_fix"


class PaperExpectancyGuardReport:
    """Read-only expectancy and exit-quality guard for one exact paper candidate."""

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
            query_timeout_ms=30_000,
            lock_timeout_ms=None,
        )

    def build_report(
        self,
        *,
        strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        variant_id: str = "",
        min_completed_trades: int = 30,
        recent_order_limit: int = 2000,
    ) -> dict[str, Any]:
        identity = self._resolve_identity(
            strategy_id=strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            variant_id=variant_id,
        )
        trades = self._completed_managed_trades(
            identity=identity,
            recent_order_limit=recent_order_limit,
        )
        all_time = self._summarize_trade_subset(trades)
        phase_by_trade = {
            id(item): self._fix_phase_for_trade(item)
            for item in trades
        }
        pre_fix_trades = [
            item for item in trades
            if phase_by_trade.get(id(item)) == PAPER_FIX_PHASE_PRE_RUNTIME
        ]
        after_stop_anchor_fix_trades = [
            item for item in trades
            if phase_by_trade.get(id(item)) == PAPER_FIX_PHASE_AFTER_STOP_ANCHOR
        ]
        after_target_anchor_fix_trades = [
            item for item in trades
            if phase_by_trade.get(id(item)) == PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR
        ]
        post_fix_trades = after_stop_anchor_fix_trades + after_target_anchor_fix_trades
        pre_fix = self._summarize_trade_subset(pre_fix_trades)
        after_stop_anchor_fix = self._summarize_trade_subset(after_stop_anchor_fix_trades)
        after_target_anchor_fix = self._summarize_trade_subset(after_target_anchor_fix_trades)
        post_fix = self._summarize_trade_subset(post_fix_trades)
        min_completed_trades = max(1, int(min_completed_trades))
        post_fix_negative_expectancy = bool(
            post_fix["completed_trade_count"] >= min_completed_trades
            and post_fix["realised_expectancy_usd"] is not None
            and float(post_fix["realised_expectancy_usd"]) < 0.0
        )
        post_fix_avg_loss_gt_avg_win = bool(post_fix["avg_loss_gt_avg_win"])
        post_fix_win_rate_below_breakeven = bool(post_fix["win_rate_below_breakeven"])
        pre_fix_expectancy_negative = bool(
            pre_fix["realised_expectancy_usd"] is not None
            and float(pre_fix["realised_expectancy_usd"]) < 0.0
        )
        post_fix_sample_pending = post_fix["completed_trade_count"] < min_completed_trades
        guard_reasons: list[str] = []
        warning_reasons: list[str] = []
        if pre_fix_expectancy_negative:
            warning_reasons.append("pre_fix_expectancy_negative")
        if pre_fix["profit_after_one_hour_dragging_expectancy_negative"]:
            warning_reasons.append(
                "pre_fix_profit_after_one_hour_below_target_and_dragging_expectancy_negative"
            )
        if post_fix_avg_loss_gt_avg_win and post_fix_win_rate_below_breakeven:
            warning_reasons.append(
                "post_fix_avg_loss_gt_avg_win_and_win_rate_below_breakeven"
            )
        if post_fix["profit_after_one_hour_dragging_expectancy_negative"]:
            warning_reasons.append(
                "post_fix_profit_after_one_hour_below_target_and_dragging_expectancy_negative"
            )
        if post_fix_negative_expectancy:
            guard_reasons.append("post_fix_negative_expectancy_after_min_sample")
        guard_blocked = bool(guard_reasons)
        guard_mode = "blocking_post_fix" if guard_blocked else "report_only"
        status = (
            "blocked_post_fix_negative_expectancy"
            if guard_blocked
            else (
                "post_fix_sample_pending"
                if post_fix_sample_pending
                else "report_only_monitoring"
            )
        )

        stop_loss_slippage = self._stop_loss_slippage_summary(trades)
        after_target_anchor_fix_planned_metadata = self._planned_metadata_summary(
            after_target_anchor_fix_trades
        )
        trades_with_fix_phase = [
            {
                **item,
                "fix_phase": phase_by_trade.get(id(item), PAPER_FIX_PHASE_PRE_RUNTIME),
            }
            for item in trades
        ]

        return {
            "title": "Paper Expectancy Guard Report",
            "strategy_id": identity["strategy_id"],
            "profile_id": identity["profile_id"],
            "timeframe": identity["timeframe"],
            "variant_id": identity["variant_id"],
            "resolved_variant_id": identity["resolved_variant_id"],
            "guard_version": PAPER_RUNTIME_SAFETY_FIX_VERSION,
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
            "minimum_completed_trades": min_completed_trades,
            "completed_trade_count": all_time["completed_trade_count"],
            "win_rate": all_time["win_rate"],
            "average_winner_usd": all_time["average_winner_usd"],
            "average_loser_usd": all_time["average_loser_usd"],
            "average_winner_pct": all_time["average_winner_pct"],
            "average_loser_pct": all_time["average_loser_pct"],
            "breakeven_win_rate": all_time["breakeven_win_rate"],
            "realised_expectancy_usd": all_time["realised_expectancy_usd"],
            "realised_expectancy_pct": all_time["realised_expectancy_pct"],
            "total_realised_pnl_usd": all_time["total_realised_pnl_usd"],
            "count_by_exit_reason": all_time["count_by_exit_reason"],
            "average_pnl_by_exit_reason_usd": all_time["average_pnl_by_exit_reason_usd"],
            "negative_expectancy": "yes" if all_time["negative_expectancy"] else "no",
            "avg_loss_gt_avg_win": "yes" if all_time["avg_loss_gt_avg_win"] else "no",
            "win_rate_below_breakeven": "yes" if all_time["win_rate_below_breakeven"] else "no",
            "profit_after_one_hour_exit_count": all_time["profit_after_one_hour_exit_count"],
            "profit_after_one_hour_below_target_count": all_time["profit_after_one_hour_below_target_count"],
            "profit_after_one_hour_below_target_rate": all_time["profit_after_one_hour_below_target_rate"],
            "profit_after_one_hour_dragging_expectancy_negative": (
                "yes" if all_time["profit_after_one_hour_dragging_expectancy_negative"] else "no"
            ),
            "paper_expectancy_guard_mode": guard_mode,
            "guard_status": status,
            "guard_blocked": "yes" if guard_blocked else "no",
            "guard_reasons": guard_reasons,
            "warning_reasons": warning_reasons,
            "pre_fix_completed_trade_count": pre_fix["completed_trade_count"],
            "pre_fix_realised_expectancy_usd": pre_fix["realised_expectancy_usd"],
            "pre_fix_realised_expectancy_pct": pre_fix["realised_expectancy_pct"],
            "pre_fix_total_realised_pnl_usd": pre_fix["total_realised_pnl_usd"],
            "pre_fix_expectancy_negative": "yes" if pre_fix_expectancy_negative else "no",
            "pre_fix_count_by_exit_reason": pre_fix["count_by_exit_reason"],
            "pre_fix_average_pnl_by_exit_reason_usd": pre_fix["average_pnl_by_exit_reason_usd"],
            "completed_trade_count_by_fix_phase": {
                PAPER_FIX_PHASE_PRE_RUNTIME: pre_fix["completed_trade_count"],
                PAPER_FIX_PHASE_AFTER_STOP_ANCHOR: after_stop_anchor_fix["completed_trade_count"],
                PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR: after_target_anchor_fix["completed_trade_count"],
            },
            "pre_runtime_fix_completed_trade_count": pre_fix["completed_trade_count"],
            "pre_runtime_fix_realised_expectancy_usd": pre_fix["realised_expectancy_usd"],
            "pre_runtime_fix_realised_expectancy_pct": pre_fix["realised_expectancy_pct"],
            "after_stop_anchor_fix_completed_trade_count": after_stop_anchor_fix["completed_trade_count"],
            "after_stop_anchor_fix_realised_expectancy_usd": after_stop_anchor_fix["realised_expectancy_usd"],
            "after_stop_anchor_fix_realised_expectancy_pct": after_stop_anchor_fix["realised_expectancy_pct"],
            "after_target_anchor_fix_trade_count": after_target_anchor_fix["completed_trade_count"],
            "after_target_anchor_fix_expectancy": after_target_anchor_fix["realised_expectancy_usd"],
            "after_target_anchor_fix_realised_expectancy_usd": after_target_anchor_fix["realised_expectancy_usd"],
            "after_target_anchor_fix_realised_expectancy_pct": after_target_anchor_fix["realised_expectancy_pct"],
            "after_target_anchor_fix_any_profit_exit_below_planned_target": (
                "yes"
                if after_target_anchor_fix_planned_metadata["profit_exit_below_planned_target_count"] > 0
                else "no"
            ),
            "after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct": (
                "yes"
                if after_target_anchor_fix_planned_metadata[
                    "stop_loss_exceeded_planned_stop_over_0_25pct_count"
                ] > 0
                else "no"
            ),
            "after_target_anchor_fix_all_followed_planned_metadata": (
                "yes"
                if (
                    after_target_anchor_fix["completed_trade_count"] > 0
                    and after_target_anchor_fix_planned_metadata[
                        "not_followed_planned_metadata_count"
                    ] == 0
                    and after_target_anchor_fix_planned_metadata[
                        "unknown_planned_metadata_count"
                    ] == 0
                )
                else "no"
            ),
            "post_fix_completed_trade_count": post_fix["completed_trade_count"],
            "post_fix_realised_expectancy_usd": post_fix["realised_expectancy_usd"],
            "post_fix_realised_expectancy_pct": post_fix["realised_expectancy_pct"],
            "post_fix_total_realised_pnl_usd": post_fix["total_realised_pnl_usd"],
            "post_fix_expectancy_negative": "yes" if post_fix_negative_expectancy else "no",
            "post_fix_sample_pending": "yes" if post_fix_sample_pending else "no",
            "post_fix_count_by_exit_reason": post_fix["count_by_exit_reason"],
            "post_fix_average_pnl_by_exit_reason_usd": post_fix["average_pnl_by_exit_reason_usd"],
            "current_candidate_new_entries_allowed": "no" if guard_blocked else "yes",
            "stop_loss_slippage_summary": stop_loss_slippage,
            "recent_completed_trades": trades_with_fix_phase[:12],
            "safety_statement": SAFETY_STATEMENT,
        }

    def render(self, **kwargs: Any) -> str:
        report = self.build_report(**kwargs)
        lines = [
            str(report.get("title", "Paper Expectancy Guard Report")),
            (
                f"strategy_id={report.get('strategy_id', '') or ''}"
                f" | profile_id={report.get('profile_id', '') or ''}"
                f" | timeframe={report.get('timeframe', '') or ''}"
                f" | variant_id={report.get('resolved_variant_id', '') or report.get('variant_id', '') or ''}"
            ),
            (
                f"completed_trade_count={report.get('completed_trade_count', 0)}"
                f" | minimum_completed_trades={report.get('minimum_completed_trades', 0)}"
                f" | paper_expectancy_guard_mode={report.get('paper_expectancy_guard_mode', 'report_only') or 'report_only'}"
                f" | guard_status={report.get('guard_status', '') or ''}"
                f" | guard_blocked={report.get('guard_blocked', 'no') or 'no'}"
            ),
            (
                f"win_rate={_fmt_pct(report.get('win_rate'))}"
                f" | breakeven_win_rate={_fmt_pct(report.get('breakeven_win_rate'))}"
                f" | avg_winner_usd={_fmt_money(report.get('average_winner_usd'))}"
                f" | avg_loser_usd={_fmt_money(report.get('average_loser_usd'))}"
            ),
            (
                f"realised_expectancy_usd={_fmt_money(report.get('realised_expectancy_usd'))}"
                f" | realised_expectancy_pct={_fmt_pct(report.get('realised_expectancy_pct'))}"
                f" | total_realised_pnl_usd={_fmt_money(report.get('total_realised_pnl_usd'))}"
            ),
            (
                f"negative_expectancy={report.get('negative_expectancy', 'no') or 'no'}"
                f" | pre_fix_expectancy_negative={report.get('pre_fix_expectancy_negative', 'no') or 'no'}"
                f" | avg_loss_gt_avg_win={report.get('avg_loss_gt_avg_win', 'no') or 'no'}"
                f" | win_rate_below_breakeven={report.get('win_rate_below_breakeven', 'no') or 'no'}"
            ),
            (
                f"profit_after_one_hour_exit_count={report.get('profit_after_one_hour_exit_count', 0)}"
                f" | below_target_count={report.get('profit_after_one_hour_below_target_count', 0)}"
                f" | below_target_rate={_fmt_pct(report.get('profit_after_one_hour_below_target_rate'))}"
                f" | dragging_expectancy_negative={report.get('profit_after_one_hour_dragging_expectancy_negative', 'no') or 'no'}"
            ),
            (
                f"pre_fix_completed_trade_count={report.get('pre_fix_completed_trade_count', 0)}"
                f" | pre_fix_expectancy={_fmt_money(report.get('pre_fix_realised_expectancy_usd'))}"
                f" | post_fix_completed_trade_count={report.get('post_fix_completed_trade_count', 0)}"
                f" | post_fix_expectancy={_fmt_money(report.get('post_fix_realised_expectancy_usd'))}"
            ),
            (
                f"pre_runtime_fix_trade_count={report.get('pre_runtime_fix_completed_trade_count', 0)}"
                f" | after_stop_anchor_fix_trade_count="
                f"{report.get('after_stop_anchor_fix_completed_trade_count', 0)}"
                f" | after_target_anchor_fix_trade_count="
                f"{report.get('after_target_anchor_fix_trade_count', 0)}"
                f" | after_target_anchor_fix_expectancy="
                f"{_fmt_money(report.get('after_target_anchor_fix_expectancy'))}"
            ),
            (
                "after_target_anchor_fix_any_profit_exit_below_planned_target="
                f"{report.get('after_target_anchor_fix_any_profit_exit_below_planned_target', 'no') or 'no'}"
                " | after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct="
                f"{report.get('after_target_anchor_fix_any_stop_loss_exceeded_planned_stop_over_0_25pct', 'no') or 'no'}"
                " | after_target_anchor_fix_all_followed_planned_metadata="
                f"{report.get('after_target_anchor_fix_all_followed_planned_metadata', 'no') or 'no'}"
            ),
            (
                f"post_fix_sample_pending={report.get('post_fix_sample_pending', 'yes') or 'yes'}"
                f" | current_candidate_new_entries_allowed={report.get('current_candidate_new_entries_allowed', 'yes') or 'yes'}"
                f" | guard_version={report.get('guard_version', '') or ''}"
            ),
            f"guard_reasons={','.join(str(item) for item in report.get('guard_reasons', []) or []) or 'none'}",
            f"warning_reasons={','.join(str(item) for item in report.get('warning_reasons', []) or []) or 'none'}",
            "count_by_exit_reason:",
        ]
        counts = dict(report.get("count_by_exit_reason", {}) or {})
        if counts:
            for key in sorted(counts):
                avg = dict(report.get("average_pnl_by_exit_reason_usd", {}) or {}).get(key)
                lines.append(f"- {key}: count={counts[key]} avg_pnl_usd={_fmt_money(avg)}")
        else:
            lines.append("- none: count=0 avg_pnl_usd=-")
        slippage = dict(report.get("stop_loss_slippage_summary", {}) or {})
        lines.extend(
            [
                (
                    "stop_loss_slippage_summary:"
                    f" stop_loss_hit_count={slippage.get('stop_loss_hit_count', 0)}"
                    f" overshoot_over_0_25pct_count={slippage.get('overshoot_over_0_25pct_count', 0)}"
                    f" avg_overshoot_pct={_fmt_pct(slippage.get('avg_overshoot_pct'))}"
                ),
                str(report.get("safety_statement", "")),
            ]
        )
        return "\n".join(lines)

    def _resolve_identity(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> dict[str, str]:
        strategy_id = str(strategy_id or "").strip()
        profile_id = str(profile_id or "").strip()
        timeframe = str(timeframe or "").strip()
        variant_id = str(variant_id or "").strip()
        if strategy_id and profile_id and timeframe and variant_id:
            return {
                "strategy_id": strategy_id,
                "profile_id": profile_id,
                "timeframe": timeframe,
                "variant_id": variant_id,
                "resolved_variant_id": self._resolve_variant_id(
                    strategy_id=strategy_id,
                    profile_id=profile_id,
                    timeframe=timeframe,
                    variant_id=variant_id,
                ),
            }

        promotions = [
            dict(item)
            for item in list(getattr(self.usage_ledger, "list_strategy_promotions", lambda: [])() or [])
            if bool(item.get("paper_approved"))
        ]
        promotions.sort(
            key=lambda item: _sort_key_datetime(item.get("updated_at")),
            reverse=True,
        )
        for promotion in promotions:
            promo_strategy = str(promotion.get("strategy_id", "") or "").strip()
            promo_profile = str(promotion.get("profile_id", "") or "").strip()
            definitions = list(
                getattr(self.usage_ledger, "list_strategy_variant_definitions", lambda **_: [])(
                    base_strategy_id=promo_strategy,
                    profile_id=promo_profile,
                )
                or []
            )
            enabled = [dict(item) for item in definitions if bool(item.get("enabled"))]
            enabled.sort(
                key=lambda item: _sort_key_datetime(item.get("created_at")),
                reverse=True,
            )
            if not enabled:
                continue
            selected = enabled[0]
            return {
                "strategy_id": promo_strategy,
                "profile_id": promo_profile,
                "timeframe": str(selected.get("timeframe", "") or "").strip(),
                "variant_id": str(selected.get("variant_id", "") or "").strip(),
                "resolved_variant_id": str(selected.get("variant_id", "") or "").strip(),
            }

        return {
            "strategy_id": strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "variant_id": variant_id,
            "resolved_variant_id": variant_id,
        }

    def _resolve_variant_id(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
    ) -> str:
        rows = list(
            getattr(self.usage_ledger, "list_strategy_variant_definitions", lambda **_: [])(
                base_strategy_id=strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
            or []
        )
        normalized = str(variant_id or "").strip()
        if not normalized:
            return ""
        exact = [
            str(item.get("variant_id", "") or "").strip()
            for item in rows
            if str(item.get("variant_id", "") or "").strip() == normalized
        ]
        if exact:
            return exact[0]
        suffix_matches = [
            str(item.get("variant_id", "") or "").strip()
            for item in rows
            if str(item.get("variant_id", "") or "").strip().split(":")[-1] == normalized
        ]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
        return normalized

    def _completed_managed_trades(
        self,
        *,
        identity: dict[str, str],
        recent_order_limit: int,
    ) -> list[dict[str, Any]]:
        orders = list(
            self._load_recent_strategy_orders(
                identity=identity,
                recent_order_limit=recent_order_limit,
            )
            or []
        )
        entries_by_order_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        sells: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for order in orders:
            normalized = dict(order)
            raw = dict(normalized.get("raw_json", {}) or {})
            side = str(normalized.get("side", "") or "").strip().lower()
            status = str(normalized.get("status", "") or "").strip().lower()
            if status != "filled":
                continue
            if side == "buy":
                entries_by_order_id[str(normalized.get("order_id", "") or "").strip()] = (
                    normalized,
                    raw,
                )
            elif side == "sell":
                sells.append((normalized, raw))

        trades: list[dict[str, Any]] = []
        resolved_variant_id = str(identity.get("resolved_variant_id", "") or "").strip()
        for exit_order, exit_raw in sells:
            if bool(exit_raw.get("price_seed_only")) or bool(exit_raw.get("unmanaged_flatten")):
                continue
            exit_reason = str(exit_raw.get("exit_reason", "") or "").strip()
            linked_order_id = str(exit_raw.get("linked_order_id", "") or "").strip()
            if not exit_reason or not linked_order_id:
                continue
            matched_entry = entries_by_order_id.get(linked_order_id)
            if matched_entry is None:
                continue
            entry_order, entry_raw = matched_entry
            if not self._matches_identity(
                identity=identity,
                entry_order=entry_order,
                entry_raw=entry_raw,
                resolved_variant_id=resolved_variant_id,
            ):
                continue
            trade = self._build_trade_row(
                entry_order=entry_order,
                entry_raw=entry_raw,
                exit_order=exit_order,
                exit_raw=exit_raw,
            )
            trades.append(trade)
        trades.sort(
            key=lambda item: _sort_key_datetime(item.get("exit_time")),
            reverse=True,
        )
        return trades

    def _summarize_trade_subset(
        self,
        trades: list[dict[str, Any]],
    ) -> dict[str, Any]:
        completed_trade_count = len(trades)
        winners = [item for item in trades if (item.get("gross_pnl_usd") or 0.0) > 0.0]
        losers = [item for item in trades if (item.get("gross_pnl_usd") or 0.0) < 0.0]
        win_rate = (
            (len(winners) / completed_trade_count) * 100.0
            if completed_trade_count > 0
            else None
        )
        average_winner_usd = (
            mean(float(item["gross_pnl_usd"]) for item in winners)
            if winners
            else None
        )
        average_loser_usd = (
            mean(float(item["gross_pnl_usd"]) for item in losers)
            if losers
            else None
        )
        average_winner_pct = (
            mean(float(item["gross_pnl_pct"]) for item in winners if item.get("gross_pnl_pct") is not None)
            if winners
            else None
        )
        average_loser_pct = (
            mean(float(item["gross_pnl_pct"]) for item in losers if item.get("gross_pnl_pct") is not None)
            if losers
            else None
        )
        breakeven_win_rate = self._breakeven_win_rate(
            average_winner=average_winner_usd,
            average_loser=average_loser_usd,
        )
        expectancy_usd = (
            mean(float(item["gross_pnl_usd"]) for item in trades if item.get("gross_pnl_usd") is not None)
            if trades
            else None
        )
        expectancy_pct = (
            mean(float(item["gross_pnl_pct"]) for item in trades if item.get("gross_pnl_pct") is not None)
            if trades
            else None
        )
        total_realised_pnl_usd = sum(
            float(item["gross_pnl_usd"]) for item in trades if item.get("gross_pnl_usd") is not None
        )
        by_reason_count = Counter(str(item.get("exit_reason", "") or "") for item in trades)
        by_reason_pnl: defaultdict[str, list[float]] = defaultdict(list)
        for item in trades:
            if item.get("gross_pnl_usd") is not None:
                by_reason_pnl[str(item.get("exit_reason", "") or "")].append(
                    float(item["gross_pnl_usd"])
                )
        average_pnl_by_exit_reason = {
            key: mean(values) for key, values in by_reason_pnl.items() if values
        }
        profit_after_one_hour = [
            item for item in trades if str(item.get("exit_reason", "") or "") == "profit_after_one_hour"
        ]
        below_target_profit_after_one_hour = [
            item
            for item in profit_after_one_hour
            if item.get("gross_pnl_pct") is not None
            and item.get("planned_target_pct") is not None
            and float(item["gross_pnl_pct"]) < float(item["planned_target_pct"])
        ]
        below_target_rate = (
            (len(below_target_profit_after_one_hour) / len(profit_after_one_hour)) * 100.0
            if profit_after_one_hour
            else None
        )
        dragging_expectancy_negative = bool(
            profit_after_one_hour
            and expectancy_usd is not None
            and expectancy_usd < 0.0
            and len(profit_after_one_hour) >= 10
            and below_target_rate is not None
            and below_target_rate >= 75.0
        )
        avg_loss_gt_avg_win = bool(
            average_winner_usd is not None
            and average_loser_usd is not None
            and abs(float(average_loser_usd)) > float(average_winner_usd)
        )
        win_rate_below_breakeven = bool(
            win_rate is not None
            and breakeven_win_rate is not None
            and float(win_rate) < float(breakeven_win_rate)
        )
        negative_expectancy = bool(expectancy_usd is not None and expectancy_usd < 0.0)
        return {
            "completed_trade_count": completed_trade_count,
            "win_rate": win_rate,
            "average_winner_usd": average_winner_usd,
            "average_loser_usd": average_loser_usd,
            "average_winner_pct": average_winner_pct,
            "average_loser_pct": average_loser_pct,
            "breakeven_win_rate": breakeven_win_rate,
            "realised_expectancy_usd": expectancy_usd,
            "realised_expectancy_pct": expectancy_pct,
            "total_realised_pnl_usd": total_realised_pnl_usd,
            "count_by_exit_reason": dict(by_reason_count),
            "average_pnl_by_exit_reason_usd": average_pnl_by_exit_reason,
            "negative_expectancy": negative_expectancy,
            "avg_loss_gt_avg_win": avg_loss_gt_avg_win,
            "win_rate_below_breakeven": win_rate_below_breakeven,
            "profit_after_one_hour_exit_count": len(profit_after_one_hour),
            "profit_after_one_hour_below_target_count": len(below_target_profit_after_one_hour),
            "profit_after_one_hour_below_target_rate": below_target_rate,
            "profit_after_one_hour_dragging_expectancy_negative": dragging_expectancy_negative,
        }

    def _is_post_fix_trade(self, trade: dict[str, Any]) -> bool:
        return self._fix_phase_for_trade(trade) in {
            PAPER_FIX_PHASE_AFTER_STOP_ANCHOR,
            PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR,
        }

    def _fix_phase_for_trade(self, trade: dict[str, Any]) -> str:
        exit_time = _coerce_datetime(trade.get("exit_time"))
        if exit_time is None:
            return PAPER_FIX_PHASE_PRE_RUNTIME
        if exit_time.tzinfo is None:
            exit_time = exit_time.replace(tzinfo=timezone.utc)
        if exit_time < PAPER_STOP_ANCHOR_FIX_DEPLOYED_AT:
            return PAPER_FIX_PHASE_PRE_RUNTIME
        if exit_time < PAPER_TARGET_ANCHOR_FIX_DEPLOYED_AT:
            return PAPER_FIX_PHASE_AFTER_STOP_ANCHOR
        return PAPER_FIX_PHASE_AFTER_TARGET_ANCHOR

    def _load_recent_strategy_orders(
        self,
        *,
        identity: dict[str, str],
        recent_order_limit: int,
    ) -> list[dict[str, Any]]:
        strategy_id = str(identity.get("strategy_id", "") or "").strip()
        profile_id = str(identity.get("profile_id", "") or "").strip()
        limit = max(50, int(recent_order_limit))
        list_recent_orders = getattr(
            self.usage_ledger,
            "list_recent_execution_lane_trade_orders",
            lambda **_: [],
        )
        if not strategy_id or not profile_id:
            return list(
                list_recent_orders(limit=limit)
                or []
            )
        if (
            getattr(self.usage_ledger, "backend", "") == "postgres"
            and hasattr(self.usage_ledger, "_connect_postgres")
        ):
            with self.usage_ledger._connect_postgres(scope="execution") as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        SELECT *
                        FROM paper_trade_orders
                        WHERE strategy_id = %s
                          AND profile_id = %s
                          AND status = %s
                          AND side IN (%s, %s)
                        ORDER BY COALESCE(submitted_at, captured_at) DESC, order_id DESC
                        LIMIT %s
                        """,
                        (strategy_id, profile_id, "filled", "buy", "sell", limit),
                    )
                    return [dict(row) for row in cursor.fetchall()]
        if hasattr(self.usage_ledger, "_connect_sqlite"):
            with self.usage_ledger._connect_sqlite() as connection:
                rows = connection.execute(
                    """
                    SELECT *
                    FROM paper_trade_orders
                    WHERE strategy_id = ?
                      AND profile_id = ?
                      AND status = ?
                      AND side IN (?, ?)
                    ORDER BY COALESCE(submitted_at, captured_at) DESC, order_id DESC
                    LIMIT ?
                    """,
                    (strategy_id, profile_id, "filled", "buy", "sell", limit),
                ).fetchall()
            return [dict(row) for row in rows]
        rows = list(list_recent_orders(limit=limit) or [])
        return [
            dict(row)
            for row in rows
            if str(row.get("strategy_id", "") or "").strip() == strategy_id
            and str(row.get("profile_id", "") or "").strip() == profile_id
            and str(row.get("status", "") or "").strip().lower() == "filled"
            and str(row.get("side", "") or "").strip().lower() in {"buy", "sell"}
        ]

    def _matches_identity(
        self,
        *,
        identity: dict[str, str],
        entry_order: dict[str, Any],
        entry_raw: dict[str, Any],
        resolved_variant_id: str,
    ) -> bool:
        strategy_id = str(identity.get("strategy_id", "") or "").strip()
        profile_id = str(identity.get("profile_id", "") or "").strip()
        timeframe = str(identity.get("timeframe", "") or "").strip()
        if strategy_id and str(entry_order.get("strategy_id", "") or "").strip() != strategy_id:
            return False
        if profile_id and str(entry_order.get("profile_id", "") or "").strip() != profile_id:
            return False
        if timeframe and str(entry_raw.get("timeframe", "") or "").strip() != timeframe:
            return False
        row_variant_id = str(
            entry_raw.get("variant_id")
            or entry_order.get("variant_id")
            or ""
        ).strip()
        if resolved_variant_id:
            if row_variant_id == resolved_variant_id:
                return True
            return row_variant_id.split(":")[-1] == resolved_variant_id.split(":")[-1]
        return True

    def _build_trade_row(
        self,
        *,
        entry_order: dict[str, Any],
        entry_raw: dict[str, Any],
        exit_order: dict[str, Any],
        exit_raw: dict[str, Any],
    ) -> dict[str, Any]:
        entry_price = _float_or_none(entry_order.get("filled_avg_price"))
        exit_price = _float_or_none(exit_order.get("filled_avg_price"))
        quantity = (
            _float_or_none(exit_order.get("filled_qty"))
            or _float_or_none(entry_order.get("filled_qty"))
            or _float_or_none(exit_order.get("qty"))
            or _float_or_none(entry_order.get("qty"))
        )
        planned_stop_price = (
            _float_or_none(entry_raw.get("planned_stop_loss_price"))
            or _float_or_none(exit_raw.get("planned_stop_loss_price"))
            or _float_or_none(entry_order.get("stop_loss_price"))
        )
        planned_target_price = (
            _float_or_none(entry_raw.get("planned_take_profit_price"))
            or _float_or_none(exit_raw.get("planned_take_profit_price"))
            or _float_or_none(entry_order.get("take_profit_price"))
        )
        notional_usd = _float_or_none(entry_order.get("notional_usd"))
        if notional_usd is None and entry_price is not None and quantity is not None:
            notional_usd = entry_price * quantity
        gross_pnl_usd = None
        gross_pnl_pct = None
        if entry_price is not None and exit_price is not None and quantity is not None:
            gross_pnl_usd = (exit_price - entry_price) * quantity
            if entry_price > 0:
                gross_pnl_pct = ((exit_price / entry_price) - 1.0) * 100.0
        entry_time = _coerce_datetime(
            entry_order.get("submitted_at") or entry_order.get("captured_at")
        )
        exit_time = _coerce_datetime(
            exit_order.get("submitted_at") or exit_order.get("captured_at")
        )
        hold_minutes = None
        if entry_time is not None and exit_time is not None:
            hold_minutes = (exit_time - entry_time).total_seconds() / 60.0
        realised_r_multiple = None
        if (
            gross_pnl_usd is not None
            and planned_stop_price is not None
            and entry_price is not None
            and quantity is not None
            and entry_price > planned_stop_price
        ):
            total_risk = (entry_price - planned_stop_price) * quantity
            if total_risk > 0:
                realised_r_multiple = gross_pnl_usd / total_risk
        planned_target_pct = None
        if (
            planned_target_price is not None
            and entry_price is not None
            and entry_price > 0
        ):
            planned_target_pct = ((planned_target_price / entry_price) - 1.0) * 100.0
        return {
            "symbol": str(exit_order.get("symbol", "") or "").strip().upper(),
            "broker_id": str(exit_order.get("broker_id", "") or "").strip(),
            "proposal_id": str(exit_order.get("proposal_id", "") or "").strip(),
            "strategy_id": str(entry_order.get("strategy_id", "") or "").strip(),
            "profile_id": str(entry_order.get("profile_id", "") or "").strip(),
            "variant_id": str(entry_raw.get("variant_id", "") or "").strip(),
            "timeframe": str(entry_raw.get("timeframe", "") or "").strip(),
            "entry_time": entry_time.isoformat() if entry_time else None,
            "exit_time": exit_time.isoformat() if exit_time else None,
            "hold_minutes": hold_minutes,
            "notional_usd": notional_usd,
            "entry_price": entry_price,
            "planned_stop_price": planned_stop_price,
            "planned_target_price": planned_target_price,
            "planned_target_pct": planned_target_pct,
            "exit_price": exit_price,
            "exit_reason": str(exit_raw.get("exit_reason", "") or "").strip(),
            "quantity": quantity,
            "gross_pnl_usd": gross_pnl_usd,
            "gross_pnl_pct": gross_pnl_pct,
            "net_pnl_usd": None,
            "net_pnl_pct": None,
            "realised_R_multiple": realised_r_multiple,
            "planned_holding_window_minutes": _float_or_none(
                entry_raw.get("planned_holding_window_minutes")
                or exit_raw.get("planned_holding_window_minutes")
            ),
            "planned_holding_window_code": str(
                entry_raw.get("planned_holding_window_code")
                or exit_raw.get("planned_holding_window_code")
                or ""
            ).strip(),
            "planned_max_hold_window_minutes": _float_or_none(
                entry_raw.get("planned_max_hold_window_minutes")
                or exit_raw.get("planned_max_hold_window_minutes")
            ),
            "planned_profit_exit_window_minutes": _float_or_none(
                entry_raw.get("planned_profit_exit_window_minutes")
                or exit_raw.get("planned_profit_exit_window_minutes")
            ),
            "planned_managed_exit_policy": str(
                entry_raw.get("planned_managed_exit_policy")
                or exit_raw.get("planned_managed_exit_policy")
                or ""
            ).strip(),
            "planned_execution_contract_policy": str(
                entry_raw.get("planned_execution_contract_policy", "") or ""
            ).strip(),
            "exit_quality_audit": dict(exit_raw.get("exit_quality_audit", {}) or {}),
            "exit_trigger_evidence": dict(exit_raw.get("exit_trigger_evidence", {}) or {}),
        }

    def _breakeven_win_rate(
        self,
        *,
        average_winner: float | None,
        average_loser: float | None,
    ) -> float | None:
        if average_winner is None or average_loser is None:
            return None
        winner = float(average_winner)
        loser = abs(float(average_loser))
        if winner <= 0 or loser <= 0:
            return None
        return (loser / (winner + loser)) * 100.0

    def _stop_loss_slippage_summary(
        self,
        trades: list[dict[str, Any]],
    ) -> dict[str, Any]:
        stop_trades = [
            item for item in trades if str(item.get("exit_reason", "") or "") == "stop_loss_hit"
        ]
        overshoots: list[float] = []
        reference_below_stop = 0
        delayed_refresh = 0
        exact_contract_stop_trades = 0
        for item in stop_trades:
            planned_stop_pct = None
            if (
                item.get("planned_stop_price") is not None
                and item.get("entry_price") is not None
                and float(item["entry_price"]) > 0.0
            ):
                planned_stop_pct = (
                    (float(item["planned_stop_price"]) / float(item["entry_price"])) - 1.0
                ) * 100.0
            actual_pct = _float_or_none(item.get("gross_pnl_pct"))
            if planned_stop_pct is not None and actual_pct is not None:
                overshoot = abs(actual_pct) - abs(planned_stop_pct)
                if overshoot > 0.0:
                    overshoots.append(overshoot)
            audit = dict(item.get("exit_quality_audit", {}) or {})
            latest_close = _float_or_none(audit.get("latest_bar_close"))
            planned_stop_price = _float_or_none(item.get("planned_stop_price"))
            if (
                latest_close is not None
                and planned_stop_price is not None
                and latest_close < planned_stop_price
            ):
                reference_below_stop += 1
            if audit.get("faded_before_exit"):
                delayed_refresh += 1
            if str(item.get("planned_execution_contract_policy", "") or "") == EXACT_REPLAY_CONTRACT_POLICY:
                exact_contract_stop_trades += 1
        overshoot_over_quarter = [value for value in overshoots if value > 0.25]
        return {
            "stop_loss_hit_count": len(stop_trades),
            "overshoot_over_0_25pct_count": len(overshoot_over_quarter),
            "avg_overshoot_pct": mean(overshoots) if overshoots else None,
            "latest_close_below_planned_stop_count": reference_below_stop,
            "faded_before_exit_count": delayed_refresh,
            "exact_replay_contract_stop_loss_hit_count": exact_contract_stop_trades,
        }

    def _planned_metadata_summary(
        self,
        trades: list[dict[str, Any]],
    ) -> dict[str, int]:
        profit_exit_below = 0
        stop_loss_exceeded = 0
        not_followed = 0
        unknown = 0
        for trade in trades:
            trade_profit_below = self._profit_exit_below_planned_target(trade)
            trade_stop_exceeded = self._stop_loss_exceeded_planned_stop_over_0_25pct(trade)
            followed = self._followed_planned_metadata_status(
                trade=trade,
                stop_loss_exceeded=trade_stop_exceeded,
                profit_exit_below_target=trade_profit_below,
            )
            if trade_profit_below:
                profit_exit_below += 1
            if trade_stop_exceeded:
                stop_loss_exceeded += 1
            if followed == "no":
                not_followed += 1
            elif followed == "unknown":
                unknown += 1
        return {
            "profit_exit_below_planned_target_count": profit_exit_below,
            "stop_loss_exceeded_planned_stop_over_0_25pct_count": stop_loss_exceeded,
            "not_followed_planned_metadata_count": not_followed,
            "unknown_planned_metadata_count": unknown,
        }

    def _profit_exit_below_planned_target(self, trade: dict[str, Any]) -> bool:
        exit_reason = str(trade.get("exit_reason", "") or "").strip()
        if exit_reason not in {"profit_capture_hit", "take_profit_hit", "profit_after_one_hour"}:
            return False
        planned_target = _float_or_none(trade.get("planned_target_price"))
        exit_price = _float_or_none(trade.get("exit_price"))
        if planned_target is None or exit_price is None:
            return False
        return exit_price + 1e-9 < planned_target

    def _stop_loss_exceeded_planned_stop_over_0_25pct(self, trade: dict[str, Any]) -> bool:
        if str(trade.get("exit_reason", "") or "").strip() != "stop_loss_hit":
            return False
        planned_stop = _float_or_none(trade.get("planned_stop_price"))
        entry_price = _float_or_none(trade.get("entry_price"))
        pnl_pct = _float_or_none(trade.get("gross_pnl_pct"))
        if planned_stop is None or entry_price is None or pnl_pct is None or entry_price <= 0.0:
            return False
        planned_stop_pct = ((planned_stop / entry_price) - 1.0) * 100.0
        overshoot_pct = abs(float(pnl_pct)) - abs(planned_stop_pct)
        return overshoot_pct > 0.25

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
            planned_stop = _float_or_none(trade.get("planned_stop_price"))
            entry_price = _float_or_none(trade.get("entry_price"))
            pnl_pct = _float_or_none(trade.get("gross_pnl_pct"))
            if planned_stop is None or entry_price is None or pnl_pct is None:
                return "unknown"
        if exit_reason in {"profit_capture_hit", "take_profit_hit", "profit_after_one_hour"}:
            planned_target = _float_or_none(trade.get("planned_target_price"))
            exit_price = _float_or_none(trade.get("exit_price"))
            if planned_target is None or exit_price is None:
                return "unknown"
        return "yes"


def _float_or_none(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _sort_key_datetime(value: Any) -> tuple[int, str]:
    dt = _coerce_datetime(value)
    if dt is None:
        return (0, str(value or ""))
    return (1, dt.isoformat())


def _fmt_money(value: Any) -> str:
    number = _float_or_none(value)
    if number is None:
        return "-"
    return f"{number:+.4f}"


def _fmt_pct(value: Any) -> str:
    number = _float_or_none(value)
    if number is None:
        return "-"
    return f"{number:.2f}%"
