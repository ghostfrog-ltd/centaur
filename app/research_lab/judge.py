"""Strict judging for Research Lab rules.

Search stage (data the search can see):
    * at least MIN_SEARCH_TRADES trades and average net >= MIN_AVG_NET_PCT;
    * walk-forward: the search window is cut into FOLDS equal time slices; the
      average net must be positive in at least FOLDS_REQUIRED of them,
      including the most recent slice;
    * profitable in >= MIN_POSITIVE_SHARE of months and of symbols (symbols
      with >= MIN_SYMBOL_TRADES trades);
    * significance: the t-statistic of the *daily* net P&L series must beat a
      Bonferroni bar that rises with the number of rules tried recently, so
      testing more rules cannot manufacture a winner by luck.

Lockbox stage (held-back data the search never saw; each rule tested once):
    * >= MIN_LOCKBOX_TRADES trades, average net > 0, daily t >= 1.645
      (one-sided 5%) and profitable in >= half of months.

Forward stage (data that arrived after the lockbox test): evidence only.
None of these stages grants paper authority.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime
from statistics import NormalDist
from typing import Any

from .engine import Trade

MIN_SEARCH_TRADES = 150
MIN_AVG_NET_PCT = 0.05
FOLDS = 4
FOLDS_REQUIRED = 3
MIN_POSITIVE_SHARE = 0.55
MIN_SYMBOL_TRADES = 5
FAMILY_ALPHA = 0.05

MIN_LOCKBOX_TRADES = 40
LOCKBOX_T = 1.645

MIN_FORWARD_TRADES = 30


def required_t(trials: int) -> float:
    """Bonferroni-adjusted one-sided bar for `trials` rules tested."""

    trials = max(1, int(trials))
    return NormalDist().inv_cdf(1.0 - FAMILY_ALPHA / trials)


def metrics(trades: list[Trade], *, start_at: datetime | None = None, end_at: datetime | None = None) -> dict[str, Any]:
    if not trades:
        return {"trades": 0}
    ordered = sorted(trades, key=lambda trade: trade.exit_ts)
    nets = [trade.net_pct for trade in ordered]
    daily: dict[str, float] = defaultdict(float)
    monthly: dict[str, float] = defaultdict(float)
    by_symbol: dict[str, list[float]] = defaultdict(list)
    exits: dict[str, int] = defaultdict(int)
    equity = peak = drawdown = 0.0
    for trade in ordered:
        daily[trade.exit_day] += trade.net_pct
        monthly[trade.exit_day[:7]] += trade.net_pct
        by_symbol[trade.symbol].append(trade.net_pct)
        exits[trade.exit_reason] += 1
        equity += trade.net_pct
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    daily_values = list(daily.values())
    t_stat = 0.0
    if len(daily_values) >= 2:
        spread = statistics.stdev(daily_values)
        if spread > 0:
            t_stat = statistics.mean(daily_values) / (spread / math.sqrt(len(daily_values)))
    symbols_judged = {s: v for s, v in by_symbol.items() if len(v) >= MIN_SYMBOL_TRADES}
    result: dict[str, Any] = {
        "trades": len(nets),
        "avg_net_pct": round(statistics.mean(nets), 4),
        "avg_gross_pct": round(statistics.mean(t.gross_pct for t in ordered), 4),
        "median_net_pct": round(statistics.median(nets), 4),
        "win_rate": round(sum(1 for v in nets if v > 0) / len(nets), 4),
        "sum_net_pct": round(sum(nets), 2),
        "max_drawdown_sum_pct": round(drawdown, 2),
        "daily_t": round(t_stat, 3),
        "active_days": len(daily_values),
        "months": len(monthly),
        "positive_month_share": round(sum(1 for v in monthly.values() if v > 0) / len(monthly), 3),
        "symbols": len(symbols_judged),
        "positive_symbol_share": round(
            sum(1 for v in symbols_judged.values() if sum(v) > 0) / len(symbols_judged), 3
        ) if symbols_judged else 0.0,
        "exits": dict(sorted(exits.items())),
        "first_exit": ordered[0].exit_ts.isoformat(),
        "last_exit": ordered[-1].exit_ts.isoformat(),
    }
    if start_at is not None and end_at is not None:
        result["folds"] = _fold_averages(ordered, start_at, end_at)
    return result


def search_verdict(result: dict[str, Any], *, trials: int) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if result.get("trades", 0) < MIN_SEARCH_TRADES:
        reasons.append(f"trades {result.get('trades', 0)} < {MIN_SEARCH_TRADES}")
        return False, reasons
    if result["avg_net_pct"] < MIN_AVG_NET_PCT:
        reasons.append(f"avg net {result['avg_net_pct']:+.3f}% < {MIN_AVG_NET_PCT}%")
    folds = [value for value in result.get("folds", []) if value is not None]
    positive_folds = sum(1 for value in folds if value > 0)
    if positive_folds < FOLDS_REQUIRED or not folds or folds[-1] <= 0:
        reasons.append(f"walk-forward folds positive {positive_folds}/{len(folds)} (latest must be positive)")
    if result["positive_month_share"] < MIN_POSITIVE_SHARE:
        reasons.append(f"positive months {result['positive_month_share']:.0%} < {MIN_POSITIVE_SHARE:.0%}")
    if result["positive_symbol_share"] < MIN_POSITIVE_SHARE:
        reasons.append(f"positive symbols {result['positive_symbol_share']:.0%} < {MIN_POSITIVE_SHARE:.0%}")
    bar = required_t(trials)
    if result["daily_t"] < bar:
        reasons.append(f"daily t {result['daily_t']:.2f} < {bar:.2f} (after {trials} rules tried)")
    return not reasons, reasons


def lockbox_verdict(result: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if result.get("trades", 0) < MIN_LOCKBOX_TRADES:
        return False, [f"lockbox trades {result.get('trades', 0)} < {MIN_LOCKBOX_TRADES}"]
    if result["avg_net_pct"] <= 0:
        reasons.append(f"lockbox avg net {result['avg_net_pct']:+.3f}% not positive")
    if result["daily_t"] < LOCKBOX_T:
        reasons.append(f"lockbox daily t {result['daily_t']:.2f} < {LOCKBOX_T}")
    if result["positive_month_share"] < 0.5:
        reasons.append(f"lockbox positive months {result['positive_month_share']:.0%} < 50%")
    return not reasons, reasons


def forward_status(result: dict[str, Any]) -> str:
    trades = int(result.get("trades", 0) or 0)
    if trades < MIN_FORWARD_TRADES:
        return "shadow_candidate"
    if result["avg_net_pct"] > 0 and result["daily_t"] >= 1.0:
        return "ready_for_review"
    if result["avg_net_pct"] <= 0:
        return "forward_failed"
    return "shadow_candidate"


def score(result: dict[str, Any]) -> float:
    """Ranking score for the evolutionary search (higher is better)."""

    if result.get("trades", 0) < MIN_SEARCH_TRADES // 3:
        return -99.0
    return float(result["daily_t"])


def _fold_averages(trades: list[Trade], start_at: datetime, end_at: datetime) -> list[float | None]:
    span = (end_at - start_at) / FOLDS
    buckets: list[list[float]] = [[] for _ in range(FOLDS)]
    for trade in trades:
        position = int((trade.exit_ts - start_at) / span) if span.total_seconds() > 0 else 0
        buckets[min(max(position, 0), FOLDS - 1)].append(trade.net_pct)
    return [round(statistics.mean(bucket), 4) if bucket else None for bucket in buckets]
