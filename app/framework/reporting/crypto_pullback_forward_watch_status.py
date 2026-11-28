from __future__ import annotations

from collections import Counter
from datetime import datetime
import hashlib
import json
from typing import Any, Callable

from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger


FORWARD_WATCH_VERDICT_RANK = {
    "confirming": 4,
    "degrading": 3,
    "too_early": 2,
    "failed_forward_validation": 1,
}


def summarize_forward_validation_watch(report: dict[str, Any]) -> dict[str, Any]:
    branches = [dict(item) for item in list(report.get("branches", []) or [])]
    verdicts = [str(item.get("forward_verdict", "too_early") or "too_early") for item in branches]
    freeze_values = [
        item.get("freeze_at")
        for item in branches
        if item.get("freeze_at") not in {None, ""}
    ]
    newest_freeze = max(freeze_values, default=report.get("freeze_at"))
    best_verdict = max(
        verdicts,
        key=lambda value: FORWARD_WATCH_VERDICT_RANK.get(value, 0),
        default="too_early",
    )
    return {
        "status": "ok",
        "base_strategy_id": str(report.get("base_strategy_id", "") or ""),
        "profile_id": str(report.get("profile_id", "") or ""),
        "timeframe": str(report.get("timeframe", "") or ""),
        "branch_count_under_forward_watch": len(branches),
        "newest_freeze_timestamp": newest_freeze,
        "new_forward_decisions_since_freeze": sum(
            int(item.get("new_forward_shadow_decisions_since_freeze", 0) or 0)
            for item in branches
        ),
        "best_forward_verdict": best_verdict,
        "any_branch_confirming": "yes" if "confirming" in verdicts else "no",
        "any_branch_degrading": "yes" if "degrading" in verdicts else "no",
        "any_branch_failed": "yes" if "failed_forward_validation" in verdicts else "no",
        "paper_approval_reminder": "no_branch_paper_approved; monitoring_only",
    }


class CryptoPullbackForwardWatchStatus:
    """Read-only compact status for frozen crypto-pullback forward validation."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)

    def build_report(
        self,
        *,
        base_strategy_id: str = "crypto_pullback.extreme_drop_reversal_watch",
        profile_id: str = "extreme_drop_reversal_watch",
        timeframe: str = "1Hour",
    ) -> dict[str, Any]:
        definitions = self.usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        evaluations = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=500,
        )
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for evaluation in evaluations:
            variant_id = str(evaluation.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = dict(evaluation)
        parent = self._context_for_generation_reason(
            definitions=definitions,
            latest_by_variant=latest_by_variant,
            generation_reason="local_min_pullback_tighter_110",
        )
        parent_definition = dict(parent.get("definition", {}) or {})
        parent_evaluation = dict(parent.get("evaluation", {}) or {})
        parent_raw = dict(parent_evaluation.get("raw_json", {}) or {})
        parent_diagnostics = dict(parent_raw.get("diagnostics", {}) or {})
        parent_params = dict(parent_definition.get("params_json", {}) or {})
        parent_params_hash = str(
            parent_diagnostics.get("params_hash")
            or self._params_hash(parent_params)
            or ""
        )
        freeze_at = self._parse_datetime(parent_evaluation.get("evaluated_at"))
        target_minutes = self._timeframe_to_minutes(timeframe)
        forward_rows = (
            self._forward_shadow_records(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                since=freeze_at,
                holding_window_minutes=target_minutes,
            )
            if freeze_at is not None
            else []
        )
        original_net = self._first_float(parent_evaluation.get("net_return_after_costs")) or 0.0
        original_win = self._first_float(parent_evaluation.get("win_rate")) or 0.0
        branches = [
            self._branch(
                display_name="local_min_pullback_tighter_110",
                params_hash=parent_params_hash,
                parent_params=parent_params,
                freeze_at=freeze_at,
                forward_rows=forward_rows,
                original_net_return=original_net,
                original_win_rate=original_win,
                extra_predicate=lambda _record: True,
            ),
            self._branch(
                display_name="local_min_pullback_tighter_110 + exclude_entry_time_16_19",
                params_hash=self._params_hash({"parent_params_hash": parent_params_hash, "filter": "exclude_entry_time_16_19"}),
                parent_params=parent_params,
                freeze_at=freeze_at,
                forward_rows=forward_rows,
                original_net_return=original_net,
                original_win_rate=original_win,
                extra_predicate=lambda record: self._time_of_day_bucket(record) != "16:00-19:59",
            ),
            self._branch(
                display_name="local_min_pullback_tighter_110 + exclude_volume_ratio_ge_400",
                params_hash=self._params_hash({"parent_params_hash": parent_params_hash, "filter": "exclude_volume_ratio_ge_400"}),
                parent_params=parent_params,
                freeze_at=freeze_at,
                forward_rows=forward_rows,
                original_net_return=original_net,
                original_win_rate=original_win,
                extra_predicate=lambda record: self._volume_ratio_bucket(record) != ">=4.00x",
            ),
            self._branch(
                display_name="local_min_pullback_tighter_110 + exclude_lossy_volume_ratio_combo",
                params_hash=self._params_hash({"parent_params_hash": parent_params_hash, "filter": "exclude_lossy_volume_ratio_combo"}),
                parent_params=parent_params,
                freeze_at=freeze_at,
                forward_rows=forward_rows,
                original_net_return=original_net,
                original_win_rate=original_win,
                extra_predicate=lambda record: self._volume_ratio_bucket(record)
                not in {"0.80-1.20x", "1.20-2.00x", ">=4.00x"},
            ),
        ]
        return {
            "title": "Crypto Pullback Forward Validation Watch Status",
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "freeze_at": freeze_at,
            "forward_source": "shadow_trade_outcomes_after_freeze",
            "historical_source": "strategy_variant_evaluations_backtest_before_freeze",
            "parent_variant_id": parent.get("variant_id", ""),
            "branches": branches,
            "safety_statement": "Research-only monitoring. No branch is paper-approved by this report.",
        }

    def build_summary(self) -> dict[str, Any]:
        return summarize_forward_validation_watch(self.build_report())

    def _context_for_generation_reason(
        self,
        *,
        definitions: list[dict[str, Any]],
        latest_by_variant: dict[str, dict[str, Any]],
        generation_reason: str,
    ) -> dict[str, Any]:
        for definition in definitions:
            if str(definition.get("generation_reason", "") or "") != generation_reason:
                continue
            variant_id = str(definition.get("variant_id", "") or "")
            return {
                "variant_id": variant_id,
                "definition": dict(definition),
                "evaluation": dict(latest_by_variant.get(variant_id, {}) or {}),
            }
        return {}

    def _forward_shadow_records(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        since: datetime,
        holding_window_minutes: int,
    ) -> list[dict[str, Any]]:
        rows = self.usage_ledger.list_shadow_trade_outcomes_for_strategy(
            strategy_id=base_strategy_id,
            profile_id=profile_id,
            since=since,
            holding_window_minutes=holding_window_minutes if holding_window_minutes > 0 else None,
            limit=5000,
        )
        by_proposal: dict[str, dict[str, Any]] = {}
        target_minutes = max(1, int(holding_window_minutes or 0))
        for row in rows:
            proposal_id = str(row.get("proposal_id", "") or "")
            if not proposal_id:
                continue
            current = by_proposal.get(proposal_id)
            if current is None or self._checkpoint_rank(row, target_minutes) < self._checkpoint_rank(current, target_minutes):
                by_proposal[proposal_id] = dict(row)
        return sorted(
            (self._normalize_forward_row(row) for row in by_proposal.values()),
            key=lambda record: (
                self._parse_datetime(record.get("proposed_at")) or datetime.min,
                str(record.get("proposal_id", "") or ""),
            ),
        )

    def _normalize_forward_row(self, row: dict[str, Any]) -> dict[str, Any]:
        proposal_raw = dict(row.get("proposal_raw_json", {}) or {})
        outcome_raw = dict(row.get("raw_json", {}) or {})
        movement_pct = self._first_float(
            proposal_raw.get("movement_pct"),
            row.get("movement_pct"),
            outcome_raw.get("movement_pct"),
        )
        volume_ratio = self._first_float(
            proposal_raw.get("volume_ratio"),
            proposal_raw.get("volume_ratio_20"),
            row.get("volume_ratio"),
            outcome_raw.get("volume_ratio"),
            outcome_raw.get("volume_ratio_20"),
        )
        realized = self._first_float(row.get("realized_return_pct"), outcome_raw.get("realized_return_pct"))
        proposed_at = self._parse_datetime(row.get("proposed_at"))
        return {
            "proposal_id": str(row.get("proposal_id", "") or ""),
            "symbol": str(row.get("symbol", "") or proposal_raw.get("symbol", "") or "unknown"),
            "proposed_at": proposed_at.isoformat() if proposed_at is not None else row.get("proposed_at"),
            "outcome_status": str(row.get("outcome_status", "") or "unknown"),
            "net_return_after_costs": realized if realized is not None else 0.0,
            "movement_pct": movement_pct,
            "volume_ratio_20": volume_ratio,
        }

    def _branch(
        self,
        *,
        display_name: str,
        params_hash: str,
        parent_params: dict[str, Any],
        freeze_at: datetime | None,
        forward_rows: list[dict[str, Any]],
        original_net_return: float,
        original_win_rate: float,
        extra_predicate: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        min_pullback = self._first_float(parent_params.get("min_pullback_pct"))
        missing_feature_count = 0
        eligible_rows: list[dict[str, Any]] = []
        for row in forward_rows:
            movement_pct = self._first_float(row.get("movement_pct"))
            if min_pullback is not None and movement_pct is None:
                missing_feature_count += 1
                continue
            if min_pullback is not None and abs(float(movement_pct or 0.0)) < min_pullback:
                continue
            volume_required = "volume_ratio" in display_name
            if volume_required and self._first_float(row.get("volume_ratio_20")) is None:
                missing_feature_count += 1
                continue
            if extra_predicate(row):
                eligible_rows.append(row)
        metrics = self._metrics(eligible_rows)
        verdict = self._forward_watch_verdict(
            decisions=int(metrics.get("decisions", 0) or 0),
            forward_net_return=float(metrics.get("net_return_after_costs", 0.0) or 0.0),
            forward_win_rate=float(metrics.get("win_rate", 0.0) or 0.0),
            original_net_return=original_net_return,
            original_win_rate=original_win_rate,
            missing_feature_count=missing_feature_count,
        )
        return {
            "frozen_branch_name": display_name,
            "frozen_params_hash": params_hash,
            "freeze_at": freeze_at,
            "forward_shadow_rows_seen_since_freeze": len(forward_rows),
            "forward_rows_missing_required_features": missing_feature_count,
            "new_forward_shadow_decisions_since_freeze": int(metrics.get("decisions", 0) or 0),
            "forward_net_return": float(metrics.get("net_return_after_costs", 0.0) or 0.0),
            "forward_win_rate": float(metrics.get("win_rate", 0.0) or 0.0),
            "forward_stop_hit_rate": float(metrics.get("stop_hit_rate", 0.0) or 0.0),
            "forward_target_hit_rate": float(metrics.get("target_hit_rate", 0.0) or 0.0),
            "forward_time_exit_rate": float(metrics.get("time_exit_rate", 0.0) or 0.0),
            "forward_verdict": verdict,
        }

    def _metrics(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        decisions = len(records)
        returns = [float(record.get("net_return_after_costs", 0.0) or 0.0) for record in records]
        exit_counts = Counter(str(record.get("outcome_status", "") or "unknown") for record in records)
        return {
            "decisions": decisions,
            "net_return_after_costs": round((sum(returns) / decisions) if decisions else 0.0, 6),
            "win_rate": round((sum(1 for value in returns if value > 0.0) / decisions) if decisions else 0.0, 6),
            "stop_hit_rate": round((exit_counts.get("stop_hit", 0) / decisions) if decisions else 0.0, 6),
            "target_hit_rate": round((exit_counts.get("target_hit", 0) / decisions) if decisions else 0.0, 6),
            "time_exit_rate": round((exit_counts.get("time_exit", 0) / decisions) if decisions else 0.0, 6),
        }

    def _forward_watch_verdict(
        self,
        *,
        decisions: int,
        forward_net_return: float,
        forward_win_rate: float,
        original_net_return: float,
        original_win_rate: float,
        missing_feature_count: int,
    ) -> str:
        if decisions < 10:
            return "too_early"
        if forward_net_return <= 0.0 or forward_win_rate < 0.45:
            return "failed_forward_validation"
        if missing_feature_count > decisions:
            return "too_early"
        if (
            forward_net_return >= (float(original_net_return or 0.0) * 0.5)
            and forward_win_rate >= max(0.50, float(original_win_rate or 0.0) - 0.10)
        ):
            return "confirming"
        return "degrading"

    def _checkpoint_rank(self, row: dict[str, Any], target_minutes: int) -> tuple[int, int, str]:
        checkpoint_minutes = int(row.get("checkpoint_minutes", 0) or 0)
        return (
            abs(checkpoint_minutes - target_minutes),
            0 if checkpoint_minutes >= target_minutes else 1,
            str(row.get("checkpoint_code", "") or ""),
        )

    def _time_of_day_bucket(self, record: dict[str, Any]) -> str:
        parsed = self._parse_datetime(record.get("proposed_at"))
        if parsed is None:
            return "missing"
        start_hour = (parsed.hour // 4) * 4
        return f"{start_hour:02d}:00-{start_hour + 3:02d}:59"

    def _volume_ratio_bucket(self, record: dict[str, Any]) -> str:
        value = self._first_float(record.get("volume_ratio_20"))
        if value is None:
            return "missing"
        if value < 0.80:
            return "<0.80x"
        if value < 1.20:
            return "0.80-1.20x"
        if value < 2.00:
            return "1.20-2.00x"
        if value < 4.00:
            return "2.00-4.00x"
        return ">=4.00x"

    def _parse_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _first_float(self, *values: Any) -> float | None:
        for value in values:
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return None

    def _params_hash(self, params: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(params, sort_keys=True).encode("utf-8")).hexdigest()

    def _timeframe_to_minutes(self, timeframe: str) -> int:
        normalized = str(timeframe or "").strip().lower()
        if normalized.endswith("min"):
            return max(1, int(float(normalized[:-3] or 1)))
        if normalized.endswith("hour"):
            return max(1, int(float(normalized[:-4] or 1) * 60))
        if normalized.endswith("day"):
            return max(1, int(float(normalized[:-3] or 1) * 1440))
        return 60
