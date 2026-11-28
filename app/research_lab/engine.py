"""Rules, features and the bar-by-bar backtester for the Research Lab.

Fill model (deliberately conservative, no lookahead):
    * A rule is evaluated on the *close* of signal bar i using only bars <= i.
    * Entry fills at the *open* of bar i+1. Equity entries must be in the same
      regular session as the signal (no overnight signal carry).
    * From the entry bar onward each bar is checked in order: a gap open
      through the stop exits at the open; a bar touching the stop exits at the
      stop; otherwise a bar touching the target exits at the target. When one
      bar touches both, the stop wins (we cannot see intrabar order).
    * Max hold exits at the close of the last held bar. Equity positions are
      always flattened at the close of the session's last bar (constraint:
      no overnight equity carry).
    * One position per symbol at a time. A trade that has not finished by the
      end of the evaluated window is dropped rather than marked to market.
    * Net return = gross return minus the universe's round-trip cost.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any

from .data import Bar

LOOKBACKS = (1, 3, 6, 24)
RSI_PERIOD = 14
VOLUME_PERIOD = 20
TREND_PERIOD = 200
WARMUP_BARS = TREND_PERIOD + 1

MOVE_BANDS = (
    (-20.0, -5.0), (-10.0, -3.0), (-5.0, -2.0), (-3.0, -1.0), (-1.5, -0.5),
    (0.5, 1.5), (1.0, 3.0), (2.0, 5.0), (3.0, 10.0), (5.0, 20.0),
)
TRENDS = ("any", "up", "down")
VOLUME_MINS = (0.0, 1.5, 2.5)
RSI_BANDS = ((0.0, 100.0), (0.0, 30.0), (0.0, 40.0), (60.0, 100.0), (70.0, 100.0))

EXIT_GRID = {
    "crypto_1h": {
        "stop_pct": (1.0, 2.0, 3.0, 5.0),
        "target_pct": (1.0, 2.0, 3.0, 5.0, 8.0),
        "hold_bars": (4, 12, 24, 48, 72),
    },
    "equity_1h": {
        "stop_pct": (0.5, 1.0, 1.5, 2.0, 3.0),
        "target_pct": (0.5, 1.0, 1.5, 2.0, 3.0),
        "hold_bars": (1, 2, 3, 4, 7),
    },
}


@dataclass(frozen=True)
class Rule:
    universe: str
    lookback: int
    move_min: float
    move_max: float
    trend: str = "any"
    volume_min: float = 0.0
    rsi_min: float = 0.0
    rsi_max: float = 100.0
    stop_pct: float = 2.0
    target_pct: float = 2.0
    hold_bars: int = 12
    label: str = ""  # human-readable seed name; not part of the fingerprint

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def fingerprint(self) -> str:
        payload = {key: value for key, value in self.as_dict().items() if key != "label"}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]

    def describe(self) -> str:
        parts = [
            f"{self.universe}: {self.lookback}-bar move {self.move_min:+g}%..{self.move_max:+g}%",
        ]
        if self.trend != "any":
            parts.append(f"trend {self.trend} (vs {TREND_PERIOD}-bar avg)")
        if self.volume_min > 0:
            parts.append(f"volume >= {self.volume_min:g}x {VOLUME_PERIOD}-bar avg")
        if (self.rsi_min, self.rsi_max) != (0.0, 100.0):
            parts.append(f"RSI {self.rsi_min:g}-{self.rsi_max:g}")
        parts.append(f"stop {self.stop_pct:g}% target {self.target_pct:g}% hold {self.hold_bars} bars")
        return "; ".join(parts)


@dataclass(frozen=True)
class Trade:
    symbol: str
    signal_ts: datetime
    entry_ts: datetime
    exit_ts: datetime
    exit_day: str
    gross_pct: float
    net_pct: float
    exit_reason: str


@dataclass
class SymbolFeatures:
    bars: list[Bar]
    returns: dict[int, list[float | None]]
    trend_up: list[bool | None]
    volume_ratio: list[float | None]
    rsi: list[float | None]


def compute_features(bars: list[Bar]) -> SymbolFeatures:
    closes = [bar.close for bar in bars]
    count = len(bars)
    returns: dict[int, list[float | None]] = {}
    for lookback in LOOKBACKS:
        series: list[float | None] = [None] * count
        for index in range(lookback, count):
            previous = closes[index - lookback]
            if previous > 0:
                series[index] = (closes[index] / previous - 1.0) * 100.0
        returns[lookback] = series
    trend_up: list[bool | None] = [None] * count
    running = 0.0
    for index, close in enumerate(closes):
        running += close
        if index >= TREND_PERIOD:
            running -= closes[index - TREND_PERIOD]
        if index >= TREND_PERIOD - 1:
            trend_up[index] = close > running / TREND_PERIOD
    volume_ratio: list[float | None] = [None] * count
    volume_sum = 0.0
    for index, bar in enumerate(bars):
        if index >= VOLUME_PERIOD:
            average = volume_sum / VOLUME_PERIOD
            volume_ratio[index] = (bar.volume / average) if average > 0 else None
            volume_sum -= bars[index - VOLUME_PERIOD].volume
        volume_sum += bar.volume
    return SymbolFeatures(bars=bars, returns=returns, trend_up=trend_up, volume_ratio=volume_ratio, rsi=_rsi(closes))


def _rsi(closes: list[float]) -> list[float | None]:
    output: list[float | None] = [None] * len(closes)
    if len(closes) <= RSI_PERIOD:
        return output
    gains = losses = 0.0
    for index in range(1, RSI_PERIOD + 1):
        change = closes[index] - closes[index - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / RSI_PERIOD, losses / RSI_PERIOD
    output[RSI_PERIOD] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for index in range(RSI_PERIOD + 1, len(closes)):
        change = closes[index] - closes[index - 1]
        avg_gain = (avg_gain * (RSI_PERIOD - 1) + max(change, 0.0)) / RSI_PERIOD
        avg_loss = (avg_loss * (RSI_PERIOD - 1) + max(-change, 0.0)) / RSI_PERIOD
        output[index] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return output


def backtest(
    rule: Rule,
    features: dict[str, SymbolFeatures],
    *,
    start_at: datetime,
    end_at: datetime,
    cost_pct: float,
    equity_session_rules: bool,
) -> list[Trade]:
    """Simulate `rule`; keep trades whose entry and exit both fall in [start_at, end_at)."""

    trades: list[Trade] = []
    stop_mult = 1.0 - rule.stop_pct / 100.0
    target_mult = 1.0 + rule.target_pct / 100.0
    for symbol, feats in features.items():
        bars = feats.bars
        moves = feats.returns[rule.lookback]
        count = len(bars)
        next_free = 0
        for index in range(WARMUP_BARS, count - 1):
            if index < next_free:
                continue
            move = moves[index]
            if move is None or not (rule.move_min <= move <= rule.move_max):
                continue
            entry_bar = bars[index + 1]
            if entry_bar.ts < start_at:
                continue
            if entry_bar.ts >= end_at:
                break
            if rule.trend != "any":
                up = feats.trend_up[index]
                if up is None or up != (rule.trend == "up"):
                    continue
            if rule.volume_min > 0:
                ratio = feats.volume_ratio[index]
                if ratio is None or ratio < rule.volume_min:
                    continue
            if (rule.rsi_min, rule.rsi_max) != (0.0, 100.0):
                rsi = feats.rsi[index]
                if rsi is None or not (rule.rsi_min <= rsi <= rule.rsi_max):
                    continue
            if equity_session_rules and entry_bar.session_day != bars[index].session_day:
                continue
            entry = entry_bar.open
            if entry <= 0:
                continue
            stop, target = entry * stop_mult, entry * target_mult
            exit_price = None
            exit_reason = ""
            last = min(index + rule.hold_bars, count - 1)
            exit_index = index + 1
            for k in range(index + 1, last + 1):
                bar = bars[k]
                exit_index = k
                if k > index + 1 and bar.open <= stop:
                    exit_price, exit_reason = bar.open, "stop_gap"
                elif bar.low <= stop:
                    exit_price, exit_reason = stop, "stop"
                elif bar.high >= target:
                    exit_price, exit_reason = target, "target"
                elif equity_session_rules and bar.last_of_session:
                    exit_price, exit_reason = bar.close, "session_close"
                elif k == index + rule.hold_bars:
                    exit_price, exit_reason = bar.close, "max_hold"
                if exit_price is not None:
                    break
            if exit_price is None:
                break  # ran out of data before the trade finished
            exit_bar = bars[exit_index]
            if exit_bar.ts >= end_at:
                break
            gross = (exit_price / entry - 1.0) * 100.0
            trades.append(
                Trade(
                    symbol=symbol,
                    signal_ts=bars[index].ts,
                    entry_ts=entry_bar.ts,
                    exit_ts=exit_bar.ts,
                    exit_day=exit_bar.session_day,
                    gross_pct=gross,
                    net_pct=gross - cost_pct,
                    exit_reason=exit_reason,
                )
            )
            next_free = exit_index + 1
    return trades


def random_rule(universe: str, rng: random.Random) -> Rule:
    move_min, move_max = rng.choice(MOVE_BANDS)
    rsi_min, rsi_max = rng.choice(RSI_BANDS)
    grid = EXIT_GRID[universe]
    return Rule(
        universe=universe,
        lookback=rng.choice(LOOKBACKS),
        move_min=move_min,
        move_max=move_max,
        trend=rng.choice(TRENDS),
        volume_min=rng.choice(VOLUME_MINS),
        rsi_min=rsi_min,
        rsi_max=rsi_max,
        stop_pct=rng.choice(grid["stop_pct"]),
        target_pct=rng.choice(grid["target_pct"]),
        hold_bars=rng.choice(grid["hold_bars"]),
    )


def mutate_rule(rule: Rule, rng: random.Random) -> Rule:
    """Change one ingredient to a neighbouring/alternative value."""

    grid = EXIT_GRID[rule.universe]
    field = rng.choice(("lookback", "move", "trend", "volume", "rsi", "stop", "target", "hold"))
    if field == "lookback":
        return replace(rule, lookback=rng.choice(LOOKBACKS), label="")
    if field == "move":
        low, high = rng.choice(MOVE_BANDS)
        return replace(rule, move_min=low, move_max=high, label="")
    if field == "trend":
        return replace(rule, trend=rng.choice(TRENDS), label="")
    if field == "volume":
        return replace(rule, volume_min=rng.choice(VOLUME_MINS), label="")
    if field == "rsi":
        low, high = rng.choice(RSI_BANDS)
        return replace(rule, rsi_min=low, rsi_max=high, label="")
    if field == "stop":
        return replace(rule, stop_pct=rng.choice(grid["stop_pct"]), label="")
    if field == "target":
        return replace(rule, target_pct=rng.choice(grid["target_pct"]), label="")
    return replace(rule, hold_bars=rng.choice(grid["hold_bars"]), label="")


def seed_rules() -> list[Rule]:
    """Analogues of the strategies Centaur already tried, so they are judged too."""

    return [
        Rule("crypto_1h", 1, -10.0, -1.0, stop_pct=1.0, target_pct=2.0, hold_bars=4,
             label="seed: crypto extreme-drop reversal (crypto_pullback)"),
        Rule("crypto_1h", 6, 2.0, 10.0, trend="up", volume_min=1.5, stop_pct=2.0, target_pct=5.0,
             hold_bars=24, label="seed: crypto momentum trend"),
        Rule("crypto_1h", 24, -20.0, -5.0, rsi_max=30.0, stop_pct=5.0, target_pct=8.0, hold_bars=72,
             label="seed: crypto multi-day oversold bounce"),
        Rule("equity_1h", 1, -3.0, -1.0, stop_pct=1.0, target_pct=1.0, hold_bars=4,
             label="seed: equity snapback (mean_reversion.snapback)"),
        Rule("equity_1h", 3, 1.0, 3.0, trend="up", volume_min=1.5, stop_pct=1.0, target_pct=2.0,
             hold_bars=4, label="seed: equity volatility breakout (momentum)"),
        Rule("equity_1h", 6, -5.0, -2.0, trend="up", rsi_max=30.0, stop_pct=2.0, target_pct=2.0,
             hold_bars=7, label="seed: equity oversold in uptrend"),
    ]
