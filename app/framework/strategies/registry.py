from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.framework.runtime.settings import RuntimeConfig
from app.framework.storage.usage import UsageLedger

from .base import (
    StrategyDefinition,
    StrategyEvaluationBatch,
    StrategyProfile,
    StrategySignal,
)
from .crypto_momentum import CryptoMomentumStrategy
from .crypto_pullback import CryptoPullbackStrategy
from .crypto_research import CryptoResearchStrategy
from .liquidity_probe import LiquidityProbeStrategy
from .mean_reversion import MeanReversionStrategy
from .momentum import MomentumStrategy
from .momentum_breakout import MomentumVolatilityBreakoutStrategy


_RESEARCH_METADATA_KEY = "__research_candidate_metadata__"


def evaluate_strategies(
    *,
    tick_id: str,
    candidates: list[dict[str, Any]],
    config: RuntimeConfig,
    market_context: dict[str, Any],
    usage_ledger: UsageLedger | None = None,
) -> StrategyEvaluationBatch:
    registry = build_strategy_registry()
    signals: list[StrategySignal] = []
    rejection_events: list[dict[str, Any]] = []
    profile_evaluations: list[dict[str, Any]] = []
    evaluation_context = {**market_context, "strategy_rejections": rejection_events}
    profile_count = 0
    for strategy in registry:
        profiles = strategy.build_profiles(config)
        profiles = _apply_enabled_variant_overrides(
            profiles=profiles,
            market_context=market_context,
            usage_ledger=usage_ledger,
        )
        profile_count += len(profiles)
        for profile in profiles:
            rejection_start = len(rejection_events)
            if _profile_should_report_no_fresh_market_data(
                profile=profile,
                market_context=evaluation_context,
            ):
                rejection_events.append(
                    {
                        "strategy_id": profile.strategy_id,
                        "strategy_family": profile.family,
                        "profile_id": profile.profile_id,
                        "reason": "strategy.skipped_no_fresh_market_data",
                        "symbol": "",
                        "asset_class": ",".join(profile.asset_classes),
                        "canonical_instrument_id": "",
                        "metrics": {
                            "required_asset_classes": list(profile.asset_classes),
                        },
                    }
                )
            profile_signals = strategy.evaluate_profile(
                profile=profile,
                candidates=candidates,
                market_context=evaluation_context,
            )
            signals.extend(profile_signals)
            profile_evaluations.append(
                _profile_evaluation_diagnostic(
                    profile=profile,
                    candidates=candidates,
                    candidates_evaluated=len(candidates),
                    signals_emitted=len(profile_signals),
                    rejection_events=rejection_events[rejection_start:],
                    market_context=evaluation_context,
                )
            )

    signals.sort(
        key=lambda item: (item.signal_score, item.confidence, item.strategy_id, item.symbol),
        reverse=True,
    )
    reranked = [item.with_rank(index) for index, item in enumerate(signals, start=1)]
    return StrategyEvaluationBatch(
        signals=reranked,
        family_count=len(registry),
        profile_count=profile_count,
        rejection_summary=_summarize_rejections(
            rejection_events,
            profile_evaluations=profile_evaluations,
        ),
    )


def _apply_enabled_variant_overrides(
    *,
    profiles: list[StrategyProfile],
    market_context: dict[str, Any],
    usage_ledger: UsageLedger | None,
) -> list[StrategyProfile]:
    if not profiles or usage_ledger is None:
        return profiles
    if str(market_context.get("execution_lane", "") or "").strip().lower() != "paper":
        return profiles
    if not hasattr(usage_ledger, "list_strategy_variant_definitions"):
        return profiles
    definitions = list(usage_ledger.list_strategy_variant_definitions())
    enabled_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in definitions:
        if not bool(row.get("enabled")):
            continue
        strategy_id = str(row.get("base_strategy_id", "") or "").strip()
        profile_id = str(row.get("profile_id", "") or "").strip()
        if not strategy_id or not profile_id:
            continue
        enabled_by_key[(strategy_id, profile_id)] = row
    overridden: list[StrategyProfile] = []
    seen_keys: set[tuple[str, str]] = set()
    for profile in profiles:
        seen_keys.add((profile.strategy_id, profile.profile_id))
        variant = enabled_by_key.get((profile.strategy_id, profile.profile_id))
        if variant is None:
            overridden.append(profile)
            continue
        params = dict(variant.get("params_json", {}) or {})
        overridden.append(
            replace(
                profile,
                variant_id=str(variant.get("variant_id", "") or ""),
                holding_window_minutes=int(
                    params.get("holding_window_minutes", profile.holding_window_minutes)
                    or profile.holding_window_minutes
                ),
                stop_loss_pct=float(
                    params.get("stop_loss_pct", profile.stop_loss_pct) or profile.stop_loss_pct
                ),
                target_multiple=float(
                    params.get("target_multiple", profile.target_multiple) or profile.target_multiple
                ),
                min_signal_score=float(
                    params.get("min_signal_score", profile.min_signal_score) or profile.min_signal_score
                ),
                parameters=params or dict(profile.parameters),
            )
        )
    for key, variant in enabled_by_key.items():
        if key in seen_keys:
            continue
        generated = _generated_paper_profile_from_enabled_variant(
            variant,
            profiles=profiles,
            definitions=definitions,
        )
        if generated is not None:
            overridden.append(generated)
    return overridden


def _generated_paper_profile_from_enabled_variant(
    row: dict[str, Any],
    *,
    profiles: list[StrategyProfile],
    definitions: list[dict[str, Any]],
) -> StrategyProfile | None:
    strategy_id = str(row.get("base_strategy_id", "") or "").strip()
    profile_id = str(row.get("profile_id", "") or "").strip()
    variant_id = str(row.get("variant_id", "") or "").strip()
    params = dict(row.get("params_json", {}) or {})
    if not variant_id:
        return None
    if not (
        strategy_id == "mean_reversion.snapback"
        and profile_id.startswith("snapback_generated_equity")
    ):
        return None
    source_profile, source_metadata = _generated_source_profile(
        row=row,
        profiles=profiles,
        definitions=definitions,
    )
    if source_profile is None:
        return None
    try:
        stop_loss_pct = float(
            params.get(
                "stop_loss_pct",
                getattr(source_profile, "stop_loss_pct", None),
            )
        )
        target_multiple = float(
            params.get(
                "target_multiple",
                getattr(source_profile, "target_multiple", None),
            )
        )
        holding_window_minutes = int(
            params.get(
                "holding_window_minutes",
                getattr(source_profile, "holding_window_minutes", None),
            )
        )
    except (TypeError, ValueError):
        return None
    if stop_loss_pct <= 0 or target_multiple <= 0 or holding_window_minutes <= 0:
        return None
    min_signal_score = float(
        params.get(
            "min_signal_score",
            getattr(source_profile, "min_signal_score", 52.0),
        )
        or 52.0
    )
    return StrategyProfile(
        strategy_id=strategy_id,
        family="mean_reversion",
        profile_id=profile_id,
        label=str(source_metadata.get("label", "") or f"Generated Paper {profile_id}"),
        asset_classes=("equity",),
        holding_window_code=f"{holding_window_minutes}m",
        holding_window_minutes=holding_window_minutes,
        stop_loss_pct=stop_loss_pct,
        target_multiple=target_multiple,
        max_signals_per_tick=int(params.get("max_signals_per_tick", 2) or 2),
        min_signal_score=min_signal_score,
        variant_id=variant_id,
        parameters={
            **(dict(getattr(source_profile, "parameters", {}) or {}) if source_profile else {}),
            **params,
            "generated_research_profile": True,
            "paper_execution_exact_variant_only": True,
            "source_profile_id": str(source_metadata.get("source_profile_id", "") or ""),
        },
    )


def _generated_source_profile(
    *,
    row: dict[str, Any],
    profiles: list[StrategyProfile],
    definitions: list[dict[str, Any]],
) -> tuple[StrategyProfile | None, dict[str, Any]]:
    metadata = _generated_metadata_for_row(row=row, definitions=definitions)
    source_profile_id = str(
        metadata.get("source_profile_id")
        or metadata.get("implemented_profile_id")
        or ""
    ).strip()
    if not source_profile_id:
        return None, metadata
    strategy_id = str(row.get("base_strategy_id", "") or "").strip()
    for profile in profiles:
        if profile.profile_id != source_profile_id:
            continue
        if (
            profile.strategy_id == strategy_id
            or str(profile.family or "") == strategy_id
            or profile.strategy_id.startswith(f"{strategy_id}.")
        ):
            return profile, metadata
    return None, metadata


def _generated_metadata_for_row(
    *,
    row: dict[str, Any],
    definitions: list[dict[str, Any]],
) -> dict[str, Any]:
    by_variant = {
        str(item.get("variant_id", "") or ""): dict(item)
        for item in definitions
        if str(item.get("variant_id", "") or "")
    }
    current = dict(row)
    seen: set[str] = set()
    while current:
        variant_id = str(current.get("variant_id", "") or "")
        if variant_id in seen:
            return {}
        seen.add(variant_id)
        params = dict(current.get("params_json", {}) or {})
        metadata = dict(params.get(_RESEARCH_METADATA_KEY, {}) or {})
        if metadata:
            return metadata
        parent_variant_id = str(current.get("parent_variant_id", "") or "")
        if not parent_variant_id:
            return {}
        current = by_variant.get(parent_variant_id, {})
    return {}


def build_strategy_registry() -> list[StrategyDefinition]:
    return [
        MomentumStrategy(),
        MomentumVolatilityBreakoutStrategy(),
        MeanReversionStrategy(),
        CryptoMomentumStrategy(),
        CryptoPullbackStrategy(),
        CryptoResearchStrategy(),
        LiquidityProbeStrategy(),
    ]


def _profile_should_report_no_fresh_market_data(
    *,
    profile: StrategyProfile,
    market_context: dict[str, Any],
) -> bool:
    fresh_sources = market_context.get("market_data_source_used_for_strategy", {})
    if not isinstance(fresh_sources, dict):
        fresh_sources = {}
    stale_exclusions = market_context.get("candidates_excluded_due_to_stale_source_by_asset_class", {})
    if not isinstance(stale_exclusions, dict):
        stale_exclusions = {}
    any_required_asset_is_fresh = any(
        str(fresh_sources.get(asset_class, "")).strip()
        for asset_class in profile.asset_classes
    )
    if any_required_asset_is_fresh:
        return False
    return any(int(stale_exclusions.get(asset_class, 0) or 0) > 0 for asset_class in profile.asset_classes)


def _profile_evaluation_diagnostic(
    *,
    profile: StrategyProfile,
    candidates: list[dict[str, Any]],
    candidates_evaluated: int,
    signals_emitted: int,
    rejection_events: list[dict[str, Any]],
    market_context: dict[str, Any],
) -> dict[str, Any]:
    reason_counts: dict[str, int] = {}
    for event in rejection_events:
        reason = str(event.get("reason", "") or "")
        if not reason:
            continue
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
    top_rejection_reasons = [
        {"reason": reason, "count": count}
        for reason, count in sorted(
            reason_counts.items(),
            key=lambda item: (item[1], item[0]),
            reverse=True,
        )[:5]
    ]
    source = "static_profile"
    if profile.variant_id:
        source = "enabled_variant"
    if bool(profile.parameters.get("generated_research_profile")):
        source = "enabled_generated_variant"
    market_gate = market_context.get("market_gate", {})
    if not isinstance(market_gate, dict):
        market_gate = {}
    stale_exclusions = market_context.get(
        "candidates_excluded_due_to_stale_source_by_asset_class",
        {},
    )
    if not isinstance(stale_exclusions, dict):
        stale_exclusions = {}
    return {
        "strategy_id": profile.strategy_id,
        "strategy_family": profile.family,
        "profile_id": profile.profile_id,
        "timeframe": _timeframe_from_variant_id(profile.variant_id),
        "variant_id": profile.variant_id,
        "profile_source": source,
        "source_profile_id": str(profile.parameters.get("source_profile_id", "") or ""),
        "asset_classes": list(profile.asset_classes),
        "runtime_candidate_asset_classes": _asset_class_counts(candidates),
        "market_window": {
            "reason": str(market_gate.get("reason", "") or ""),
            "equity_ready": bool(market_gate.get("equity_scan_ready")),
            "crypto_ready": bool(market_gate.get("crypto_scan_ready")),
            "equity_reason": str(market_gate.get("equity_reason", "") or ""),
            "crypto_reason": str(market_gate.get("crypto_reason", "") or ""),
        },
        "stale_source_exclusions_by_asset_class": {
            str(asset_class): int(count or 0)
            for asset_class, count in stale_exclusions.items()
        },
        "candidates_evaluated": int(candidates_evaluated),
        "signals_emitted": int(signals_emitted),
        "rejections": len(rejection_events),
        "top_rejection_reasons": top_rejection_reasons,
    }


def _asset_class_counts(candidates: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for candidate in candidates:
        asset_class = str(candidate.get("asset_class", "") or "").strip().lower()
        if not asset_class:
            asset_class = "unknown"
        counts[asset_class] = counts.get(asset_class, 0) + 1
    return counts


def _timeframe_from_variant_id(variant_id: str) -> str:
    parts = str(variant_id or "").split(":")
    if len(parts) >= 4 and parts[2]:
        return parts[2]
    return ""


def _summarize_rejections(
    events: list[dict[str, Any]],
    *,
    profile_evaluations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not events:
        return {
            "total_rejections": 0,
            "by_strategy_reason": [],
            "samples": [],
            "profile_evaluations": list(profile_evaluations or []),
        }

    counts: dict[tuple[str, str], int] = {}
    samples: list[dict[str, Any]] = []
    for event in events:
        strategy_id = str(event.get("strategy_id") or "")
        reason = str(event.get("reason") or "")
        key = (strategy_id, reason)
        counts[key] = counts.get(key, 0) + 1
        if len(samples) < 12:
            samples.append(
                {
                    "strategy_id": strategy_id,
                    "profile_id": event.get("profile_id", ""),
                    "reason": reason,
                    "symbol": event.get("symbol", ""),
                    "asset_class": event.get("asset_class", ""),
                    "canonical_instrument_id": event.get("canonical_instrument_id", ""),
                    "metrics": event.get("metrics", {}),
                }
            )

    by_strategy_reason = [
        {
            "strategy_id": strategy_id,
            "reason": reason,
            "count": count,
        }
        for (strategy_id, reason), count in counts.items()
    ]
    by_strategy_reason.sort(
        key=lambda item: (int(item["count"]), item["strategy_id"], item["reason"]),
        reverse=True,
    )
    return {
        "total_rejections": len(events),
        "by_strategy_reason": by_strategy_reason[:25],
        "samples": samples,
        "profile_evaluations": list(profile_evaluations or []),
    }


__all__ = [
    "CryptoMomentumStrategy",
    "CryptoPullbackStrategy",
    "CryptoResearchStrategy",
    "LiquidityProbeStrategy",
    "MeanReversionStrategy",
    "MomentumStrategy",
    "MomentumVolatilityBreakoutStrategy",
    "StrategyDefinition",
    "StrategyEvaluationBatch",
    "StrategyProfile",
    "StrategySignal",
    "build_strategy_registry",
    "evaluate_strategies",
]
