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
    * Daily universes (`benchmark_hold=True`): net is *excess* over the
      symbol's average drift: net minus (mean per-bar return before the lockbox
      x bars held). A rule that is always long scores about zero minus costs,
      so it only passes if its entries pick better-than-average periods.
      (2026-11-28: replaced a same-window buy-and-hold comparison, which
      cancelled most market noise and inflated t-statistics.)

Context inputs (added 2026-11-28; every one is known at the signal bar's close):
    * session_slot: when the signal bar starts. Equity uses NY session hours
      (open = 09:30 bar, mid = 10:30-13:30, late = 14:30-15:30); crypto uses UTC
      blocks (asia 22-08, europe 08-14, us 14-22).
    * weekday: NY calendar day of the signal bar (mon / midweek / fri, plus
      weekend / weekday for crypto, which trades seven days).
    * market_trend: breadth across the universe at the signal timestamp: "up"
      when more than half of the symbols with a bar at that timestamp close above
      their own 200-bar average. Uses only bars at or before the signal.
    * daily_trend: signal close vs the average of the previous 20 *completed*
      session closes for that symbol (the current day is never in the average).
    trend_exit (daily universes): also exit at the next open after a close
    below the 200-bar average (classic slow trend-following).
    Defaults are "any"; a default context field is left out of the fingerprint
    so rules judged before these inputs existed keep their fingerprints (and
    their one-shot lockbox records).
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any

from .data import NEW_YORK, Bar

LOOKBACKS = (1, 3, 6, 24)
DAILY_LOOKBACKS = (1, 5, 20, 60, 120, 250)
RSI_PERIOD = 14
VOLUME_PERIOD = 20
TREND_PERIOD = 200
DAILY_TREND_DAYS = 20
WARMUP_BARS = TREND_PERIOD + 1

MOVE_BANDS = (
    (-20.0, -5.0), (-10.0, -3.0), (-5.0, -2.0), (-3.0, -1.0), (-1.5, -0.5),
    (0.5, 1.5), (1.0, 3.0), (2.0, 5.0), (3.0, 10.0), (5.0, 20.0),
)
TRENDS = ("any", "up", "down")
VOLUME_MINS = (0.0, 1.5, 2.5)
RSI_BANDS = ((0.0, 100.0), (0.0, 30.0), (0.0, 40.0), (60.0, 100.0), (70.0, 100.0))

SESSION_SLOTS = {
    "crypto_1h": ("any", "asia", "europe", "us"),
    "equity_1h": ("any", "open", "mid", "late"),
}
WEEKDAYS = {
    "crypto_1h": ("any", "weekday", "weekend", "mon", "midweek", "fri"),
    "equity_1h": ("any", "mon", "midweek", "fri"),
}
MARKET_TRENDS = ("any", "up", "down")
DAILY_TRENDS = ("any", "up", "down")
SESSION_SLOTS.update({"equity_1d": ("any",), "crypto_1d": ("any",)})
WEEKDAYS.update({"equity_1d": ("any", "mon", "midweek", "fri"), "crypto_1d": ("any", "weekday", "weekend")})
CONTEXT_DEFAULTS = {
    "session_slot": "any", "weekday": "any", "market_trend": "any", "daily_trend": "any", "trend_exit": False,
}
DAILY_MOVE_BANDS = (
    (-60.0, -20.0), (-30.0, -10.0), (-15.0, -5.0), (-6.0, -2.0), (-3.0, -1.0),
    (1.0, 3.0), (2.0, 6.0), (5.0, 15.0), (10.0, 30.0), (20.0, 60.0), (30.0, 300.0),
)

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
    # stop 99% / target 900% are effectively "none" (exit by hold or trend only).
    "equity_1d": {
        "stop_pct": (5.0, 10.0, 15.0, 25.0, 99.0),
        "target_pct": (5.0, 10.0, 20.0, 40.0, 900.0),
        "hold_bars": (5, 10, 20, 60, 120),
    },
    "crypto_1d": {
        "stop_pct": (10.0, 15.0, 25.0, 40.0, 99.0),
        "target_pct": (10.0, 20.0, 40.0, 80.0, 900.0),
        "hold_bars": (5, 10, 20, 60, 120),
    },
}


def is_daily(universe: str) -> bool:
    return universe.endswith("_1d")


def lookbacks_for(universe: str) -> tuple[int, ...]:
    return DAILY_LOOKBACKS if is_daily(universe) else LOOKBACKS


def move_bands_for(universe: str) -> tuple[tuple[float, float], ...]:
    return DAILY_MOVE_BANDS if is_daily(universe) else MOVE_BANDS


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
    session_slot: str = "any"
    weekday: str = "any"
    market_trend: str = "any"
    daily_trend: str = "any"
    trend_exit: bool = False
    label: str = ""  # human-readable seed name; not part of the fingerprint

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def fingerprint(self) -> str:
        payload = {
            key: value
            for key, value in self.as_dict().items()
            if key != "label" and not (key in CONTEXT_DEFAULTS and value == CONTEXT_DEFAULTS[key])
        }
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
        if self.session_slot != "any":
            parts.append(f"signal bar in {self.session_slot} session")
        if self.weekday != "any":
            parts.append(f"day {self.weekday}")
        if self.market_trend != "any":
            parts.append(f"market breadth {self.market_trend}")
        if self.daily_trend != "any":
            parts.append(f"daily trend {self.daily_trend} (vs {DAILY_TREND_DAYS}-day avg)")
        if self.trend_exit:
            parts.append(f"exit when close < {TREND_PERIOD}-bar avg")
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
    session_slot: list[str] | None = None
    weekday: list[tuple[str, ...]] | None = None
    daily_up: list[bool | None] | None = None
    market_up: list[bool | None] | None = None
    drift_pct: float = 0.0  # mean per-bar return before `drift_end` (benchmark only)


def build_features(
    series: dict[str, list[Bar]],
    universe: str,
    *,
    min_bars: int = 250,
    drift_end: datetime | None = None,
) -> dict[str, SymbolFeatures]:
    """Per-symbol features plus the universe-wide breadth context.

    `drift_end` should be the lockbox start so the benchmark drift never uses
    held-back data.
    """

    features = {
        symbol: compute_features(bars, universe=universe)
        for symbol, bars in series.items()
        if len(bars) > min_bars
    }
    attach_market_breadth(features)
    for feats in features.values():
        feats.drift_pct = mean_bar_return_pct(feats.bars, end_at=drift_end)
    return features


def mean_bar_return_pct(bars: list[Bar], *, end_at: datetime | None = None) -> float:
    changes = [
        (bars[i].close / bars[i - 1].close - 1.0) * 100.0
        for i in range(1, len(bars))
        if bars[i - 1].close > 0 and (end_at is None or bars[i].ts < end_at)
    ]
    return sum(changes) / len(changes) if changes else 0.0


def attach_market_breadth(features: dict[str, SymbolFeatures]) -> None:
    """market_up[i] = more than half the symbols with a bar at that ts are above their 200-bar avg."""

    above: dict[datetime, list[int]] = {}
    for feats in features.values():
        for bar, up in zip(feats.bars, feats.trend_up):
            if up is None:
                continue
            counts = above.setdefault(bar.ts, [0, 0])
            counts[0] += 1 if up else 0
            counts[1] += 1
    for feats in features.values():
        output: list[bool | None] = []
        for bar in feats.bars:
            counts = above.get(bar.ts)
            output.append(None if not counts or counts[1] < 3 else counts[0] * 2 > counts[1])
        feats.market_up = output


def _slot(bar: Bar, universe: str) -> str:
    if universe.startswith("equity"):
        local = bar.ts.astimezone(NEW_YORK)
        minutes = local.hour * 60 + local.minute - (9 * 60 + 30)
        if minutes < 60:
            return "open"
        return "mid" if minutes < 5 * 60 else "late"
    hour = bar.ts.astimezone(timezone.utc).hour
    if 8 <= hour < 14:
        return "europe"
    if 14 <= hour < 22:
        return "us"
    return "asia"


def _weekday_tags(bar: Bar) -> tuple[str, ...]:
    day = bar.ts.astimezone(NEW_YORK).weekday()
    tags = ["weekend" if day >= 5 else "weekday"]
    if day == 0:
        tags.append("mon")
    elif day in (1, 2, 3):
        tags.append("midweek")
    elif day == 4:
        tags.append("fri")
    return tuple(tags)


def _daily_up(bars: list[Bar]) -> list[bool | None]:
    """Close vs mean of the previous DAILY_TREND_DAYS completed session closes."""

    output: list[bool | None] = [None] * len(bars)
    completed: list[float] = []
    running = 0.0
    for index, bar in enumerate(bars):
        if index > 0 and bar.session_day != bars[index - 1].session_day:
            completed.append(bars[index - 1].close)
            running += bars[index - 1].close
            if len(completed) > DAILY_TREND_DAYS:
                running -= completed[-DAILY_TREND_DAYS - 1]
        if len(completed) >= DAILY_TREND_DAYS:
            output[index] = bar.close > running / DAILY_TREND_DAYS
    return output


def compute_features(bars: list[Bar], *, universe: str = "crypto_1h") -> SymbolFeatures:
    closes = [bar.close for bar in bars]
    count = len(bars)
    returns: dict[int, list[float | None]] = {}
    for lookback in sorted(set(LOOKBACKS) | set(DAILY_LOOKBACKS)):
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
    return SymbolFeatures(
        bars=bars,
        returns=returns,
        trend_up=trend_up,
        volume_ratio=volume_ratio,
        rsi=_rsi(closes),
        session_slot=[_slot(bar, universe) for bar in bars],
        weekday=[_weekday_tags(bar) for bar in bars],
        daily_up=_daily_up(bars),
    )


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
    benchmark_hold: bool = False,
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
            if rule.session_slot != "any" and (feats.session_slot is None or feats.session_slot[index] != rule.session_slot):
                continue
            if rule.weekday != "any" and (feats.weekday is None or rule.weekday not in feats.weekday[index]):
                continue
            if rule.market_trend != "any":
                market = feats.market_up[index] if feats.market_up is not None else None
                if market is None or market != (rule.market_trend == "up"):
                    continue
            if rule.daily_trend != "any":
                daily = feats.daily_up[index] if feats.daily_up is not None else None
                if daily is None or daily != (rule.daily_trend == "up"):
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
                if rule.trend_exit and k > index + 1 and feats.trend_up[k - 1] is False:
                    exit_price, exit_reason = bar.open, "trend_exit"
                elif k > index + 1 and bar.open <= stop:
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
            net = gross - cost_pct
            if benchmark_hold:
                at_open = exit_reason in ("stop_gap", "trend_exit")
                bars_held = exit_index - index - (1 if at_open else 0)
                net -= feats.drift_pct * max(bars_held, 0)
            trades.append(
                Trade(
                    symbol=symbol,
                    signal_ts=bars[index].ts,
                    entry_ts=entry_bar.ts,
                    exit_ts=exit_bar.ts,
                    exit_day=exit_bar.session_day,
                    gross_pct=gross,
                    net_pct=net,
                    exit_reason=exit_reason,
                )
            )
            next_free = exit_index + 1
    return trades


def random_rule(universe: str, rng: random.Random) -> Rule:
    move_min, move_max = rng.choice(move_bands_for(universe))
    rsi_min, rsi_max = rng.choice(RSI_BANDS)
    grid = EXIT_GRID[universe]
    return Rule(
        universe=universe,
        lookback=rng.choice(lookbacks_for(universe)),
        move_min=move_min,
        move_max=move_max,
        trend=rng.choice(TRENDS),
        volume_min=rng.choice(VOLUME_MINS),
        rsi_min=rsi_min,
        rsi_max=rsi_max,
        stop_pct=rng.choice(grid["stop_pct"]),
        target_pct=rng.choice(grid["target_pct"]),
        hold_bars=rng.choice(grid["hold_bars"]),
        # Context filters default to "any" half the time so most rules still trade often.
        session_slot=_maybe(rng, SESSION_SLOTS[universe]),
        weekday=_maybe(rng, WEEKDAYS[universe]),
        market_trend=_maybe(rng, MARKET_TRENDS),
        daily_trend=_maybe(rng, DAILY_TRENDS) if not is_daily(universe) else "any",
        trend_exit=is_daily(universe) and rng.random() < 0.4,
    )


def _maybe(rng: random.Random, choices: tuple[str, ...]) -> str:
    if len(choices) < 2 or rng.random() < 0.5:
        return "any"
    return rng.choice(choices[1:])


def mutate_rule(rule: Rule, rng: random.Random) -> Rule:
    """Change one ingredient to a neighbouring/alternative value."""

    grid = EXIT_GRID[rule.universe]
    field = rng.choice((
        "lookback", "move", "trend", "volume", "rsi", "stop", "target", "hold",
        "slot", "weekday", "market", "daily", "trend_exit",
    ))
    if field == "trend_exit":
        return replace(rule, trend_exit=not rule.trend_exit, label="")
    if field == "slot":
        return replace(rule, session_slot=rng.choice(SESSION_SLOTS[rule.universe]), label="")
    if field == "weekday":
        return replace(rule, weekday=rng.choice(WEEKDAYS[rule.universe]), label="")
    if field == "market":
        return replace(rule, market_trend=rng.choice(MARKET_TRENDS), label="")
    if field == "daily":
        return replace(rule, daily_trend=rng.choice(DAILY_TRENDS), label="")
    if field == "lookback":
        return replace(rule, lookback=rng.choice(lookbacks_for(rule.universe)), label="")
    if field == "move":
        low, high = rng.choice(move_bands_for(rule.universe))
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
        # Published slow ideas (daily bars; net is excess over holding the same symbol).
        Rule("equity_1d", 250, 10.0, 300.0, trend="up", stop_pct=99.0, target_pct=900.0, hold_bars=20,
             label="seed: 12-month momentum, monthly rebalance"),
        Rule("equity_1d", 1, -60.0, 300.0, trend="up", stop_pct=99.0, target_pct=900.0, hold_bars=120,
             trend_exit=True, label="seed: 200-day trend filter (hold while above)"),
        Rule("equity_1d", 5, -30.0, -5.0, trend="up", stop_pct=99.0, target_pct=900.0, hold_bars=5,
             label="seed: weekly dip in uptrend"),
        Rule("crypto_1d", 1, -60.0, 300.0, trend="up", stop_pct=99.0, target_pct=900.0, hold_bars=120,
             trend_exit=True, label="seed: crypto 200-day trend filter"),
        Rule("crypto_1d", 20, 10.0, 300.0, trend="up", stop_pct=25.0, target_pct=900.0, hold_bars=20,
             label="seed: crypto 1-month momentum"),
    ]
