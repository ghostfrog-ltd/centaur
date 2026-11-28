from __future__ import annotations

from typing import Any


EXACT_REPLAY_CONTRACT_POLICY = "exact_variant_replay_contract"


def float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def yes_no(value: bool) -> str:
    return "yes" if bool(value) else "no"


def find_variant_definition(
    usage_ledger: Any,
    *,
    strategy_id: str,
    profile_id: str,
    timeframe: str,
    variant_id: str,
) -> dict[str, Any]:
    lister = getattr(usage_ledger, "list_strategy_variant_definitions", None)
    if not callable(lister):
        return {}
    normalized_variant_id = str(variant_id or "").strip()
    rows = lister(
        base_strategy_id=str(strategy_id or "").strip(),
        profile_id=str(profile_id or "").strip(),
        timeframe=str(timeframe or "").strip(),
    )
    for row in list(rows or []):
        row_variant_id = str(row.get("variant_id", "") or "").strip()
        if row_variant_id == normalized_variant_id:
            return dict(row)
    if normalized_variant_id:
        suffix_matches = [
            dict(row)
            for row in list(rows or [])
            if str(row.get("variant_id", "") or "").strip().split(":")[-1]
            == normalized_variant_id
        ]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
    return {}


def replay_contract_from_variant_definition(
    definition: dict[str, Any],
    *,
    profile: Any | None = None,
) -> dict[str, Any]:
    params = dict(definition.get("params_json", {}) or {})
    variant_id = str(definition.get("variant_id", "") or "").strip()
    strategy_id = str(definition.get("base_strategy_id", "") or "").strip()
    profile_id = str(definition.get("profile_id", "") or "").strip()
    timeframe = str(definition.get("timeframe", "") or "").strip()
    stop_loss_pct = float_or_none(params.get("stop_loss_pct"))
    stop_source = "variant_params" if stop_loss_pct is not None else ""
    if stop_loss_pct is None and profile is not None:
        stop_loss_pct = float_or_none(getattr(profile, "stop_loss_pct", None))
        stop_source = "resolved_strategy_profile" if stop_loss_pct is not None else ""
    target_multiple = float_or_none(params.get("target_multiple"))
    target_multiple_source = "variant_params" if target_multiple is not None else ""
    if target_multiple is None and profile is not None:
        target_multiple = float_or_none(getattr(profile, "target_multiple", None))
        target_multiple_source = "resolved_strategy_profile" if target_multiple is not None else ""
    target_pct = float_or_none(params.get("target_pct"))
    target_pct_source = "variant_params" if target_pct is not None else ""
    if target_pct is None:
        target_pct = float_or_none(params.get("profit_target_pct"))
        target_pct_source = "variant_params" if target_pct is not None else ""
    if target_pct is None and stop_loss_pct is not None and target_multiple is not None:
        target_pct = round(stop_loss_pct * target_multiple, 10)
        target_pct_source = "derived_stop_times_multiple"
    if target_multiple is None and stop_loss_pct is not None and target_pct is not None and stop_loss_pct > 0:
        target_multiple = round(target_pct / stop_loss_pct, 10)
        target_multiple_source = "derived_target_div_stop"
    holding_window_minutes = int_or_none(params.get("holding_window_minutes"))
    holding_source = "variant_params" if holding_window_minutes is not None else ""
    if holding_window_minutes is None and profile is not None:
        holding_window_minutes = int_or_none(getattr(profile, "holding_window_minutes", None))
        holding_source = "resolved_strategy_profile" if holding_window_minutes is not None else ""

    blockers: list[str] = []
    if not variant_id:
        blockers.append("variant_id_missing")
    if not strategy_id:
        blockers.append("strategy_id_missing")
    if not profile_id:
        blockers.append("profile_id_missing")
    if not timeframe:
        blockers.append("timeframe_missing")
    if stop_loss_pct is None or stop_loss_pct <= 0:
        blockers.append("replay_stop_loss_pct_unresolved")
    if target_multiple is None or target_multiple <= 0:
        blockers.append("replay_target_multiple_unresolved")
    if target_pct is None or target_pct <= 0:
        blockers.append("replay_target_pct_unresolved")
    if holding_window_minutes is None or holding_window_minutes <= 0:
        blockers.append("replay_holding_window_minutes_unresolved")

    return {
        "variant_id": variant_id,
        "strategy_id": strategy_id,
        "profile_id": profile_id,
        "timeframe": timeframe,
        "replay_contract_loaded": yes_no(not blockers),
        "replay_stop_loss_pct": stop_loss_pct,
        "replay_target_pct": target_pct,
        "replay_target_multiple": target_multiple,
        "replay_holding_window_minutes": holding_window_minutes,
        "replay_stop_loss_pct_source": stop_source,
        "replay_target_pct_source": target_pct_source,
        "replay_target_multiple_source": target_multiple_source,
        "replay_holding_window_minutes_source": holding_source,
        "replay_contract_blockers": blockers,
    }


def paper_contract_from_replay_contract(replay_contract: dict[str, Any]) -> dict[str, Any]:
    blockers = list(replay_contract.get("replay_contract_blockers", []) or [])
    stop_loss_pct = float_or_none(replay_contract.get("replay_stop_loss_pct"))
    target_pct = float_or_none(replay_contract.get("replay_target_pct"))
    target_multiple = float_or_none(replay_contract.get("replay_target_multiple"))
    holding_window_minutes = int_or_none(replay_contract.get("replay_holding_window_minutes"))
    if blockers:
        paper_blockers = ["paper_contract_requires_resolved_replay_contract", *blockers]
    else:
        paper_blockers = []
    if stop_loss_pct is None or stop_loss_pct <= 0:
        paper_blockers.append("paper_stop_loss_pct_unresolved")
    if target_pct is None or target_pct <= 0:
        paper_blockers.append("paper_target_pct_unresolved")
    if target_multiple is None or target_multiple <= 0:
        paper_blockers.append("paper_target_multiple_unresolved")
    if holding_window_minutes is None or holding_window_minutes <= 0:
        paper_blockers.append("paper_holding_window_minutes_unresolved")
    paper_blockers = list(dict.fromkeys(paper_blockers))

    return {
        "execution_contract_policy": EXACT_REPLAY_CONTRACT_POLICY,
        "paper_contract_loaded": yes_no(not paper_blockers),
        "paper_stop_loss_pct": stop_loss_pct,
        "paper_target_pct": target_pct,
        "paper_target_multiple": target_multiple,
        "paper_holding_window_minutes": holding_window_minutes,
        "paper_profit_capture_pct": None,
        "paper_managed_exit_policy": "time_exit",
        "paper_profit_exit_window_minutes": 0,
        "paper_max_hold_window_minutes": holding_window_minutes,
        "paper_contract_blockers": paper_blockers,
    }


def compare_replay_and_paper_contracts(
    replay_contract: dict[str, Any],
    paper_contract: dict[str, Any],
) -> dict[str, Any]:
    blockers: list[str] = []
    if str(replay_contract.get("replay_contract_loaded", "no")) != "yes":
        blockers.extend(list(replay_contract.get("replay_contract_blockers", []) or []))
    if str(paper_contract.get("paper_contract_loaded", "no")) != "yes":
        blockers.extend(list(paper_contract.get("paper_contract_blockers", []) or []))

    comparisons = (
        ("stop_loss_pct", "replay_stop_loss_pct", "paper_stop_loss_pct"),
        ("target_pct", "replay_target_pct", "paper_target_pct"),
        ("target_multiple", "replay_target_multiple", "paper_target_multiple"),
        ("holding_window_minutes", "replay_holding_window_minutes", "paper_holding_window_minutes"),
    )
    for name, replay_key, paper_key in comparisons:
        replay_value = replay_contract.get(replay_key)
        paper_value = paper_contract.get(paper_key)
        if replay_value is None or paper_value is None:
            blockers.append(f"{name}_unresolved")
            continue
        if abs(float(replay_value) - float(paper_value)) > 0.000001:
            blockers.append(f"{name}_mismatch")
    if str(paper_contract.get("paper_managed_exit_policy", "")) != "time_exit":
        blockers.append("paper_managed_exit_policy_not_replay_time_exit")
    if paper_contract.get("paper_profit_capture_pct") not in (None, "", 0, 0.0):
        blockers.append("paper_profit_capture_pct_overrides_replay_target")
    blockers = list(dict.fromkeys(blockers))
    return {
        "replay_vs_paper_contract_match": yes_no(not blockers),
        "paper_would_execute_exact_same_rules": yes_no(not blockers),
        "paper_contract_match_blockers": blockers,
    }


def execution_contract_from_variant_definition(
    definition: dict[str, Any],
    *,
    profile: Any | None = None,
) -> dict[str, Any]:
    replay_contract = replay_contract_from_variant_definition(
        definition,
        profile=profile,
    )
    paper_contract = paper_contract_from_replay_contract(replay_contract)
    comparison = compare_replay_and_paper_contracts(
        replay_contract=replay_contract,
        paper_contract=paper_contract,
    )
    return {
        **replay_contract,
        **paper_contract,
        **comparison,
    }


def contract_stop_price(*, entry_price: float, contract: dict[str, Any]) -> float | None:
    stop_loss_pct = float_or_none(contract.get("paper_stop_loss_pct"))
    if stop_loss_pct is None or stop_loss_pct <= 0 or entry_price <= 0:
        return None
    return round(entry_price * (1.0 - stop_loss_pct), 8)


def contract_target_price(*, entry_price: float, contract: dict[str, Any]) -> float | None:
    target_pct = float_or_none(contract.get("paper_target_pct"))
    if target_pct is None or target_pct <= 0 or entry_price <= 0:
        return None
    return round(entry_price * (1.0 + target_pct), 8)
