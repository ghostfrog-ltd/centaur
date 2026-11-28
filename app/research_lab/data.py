"""Bar loading for the Research Lab (read-only on `market_data_historical_bars`).

Universes:
    crypto_1h  Alpaca crypto 1Hour bars. The store holds two spellings of the
               same pair (``BTC/USD`` one year, ``BTCUSD`` 2023+); both are
               canonicalised to ``BTCUSD`` and merged per timestamp, preferring
               the slash-free row when both exist.
    equity_1h  Regular-session (09:30-16:00 America/New_York) hourly bars built
               from stored 15Min bars, anchored at 09:30 (the last bucket,
               15:30-16:00, is a half hour). Extended-hours bars are dropped
               because equity paper never holds overnight or trades pre-market.
    equity_1d  Stored Alpaca 1Day equity bars (slow research: holds of days to
               months). RESEARCH ONLY: holding equities overnight conflicts with
               the CONSTRAINTS.md no-overnight-carry rule, so a daily equity
               result can never be traded without an explicit human change to
               that constraint.
    crypto_1d  UTC-day bars built from merged 1Hour crypto bars (days with < 20
               hourly bars are dropped as incomplete).
Daily universes are judged against buy-and-hold of the same symbol over the
same holding window (see engine.backtest `benchmark_hold`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)

UNIVERSES = ("crypto_1h", "equity_1h", "equity_1d", "crypto_1d")
DAILY_UNIVERSES = ("equity_1d", "crypto_1d")


@dataclass(frozen=True)
class Bar:
    ts: datetime  # bar start, timezone-aware
    open: float
    high: float
    low: float
    close: float
    volume: float
    session_day: str = ""  # New York calendar date (equity: trading date)
    last_of_session: bool = False  # equity: final bar of the regular session


def canonical_crypto_symbol(symbol: str) -> str:
    return str(symbol or "").replace("/", "").strip().upper()


def merge_crypto_rows(rows: Iterable[dict[str, Any]]) -> dict[str, list[Bar]]:
    """Merge slash and slash-free crypto rows into one series per canonical symbol."""

    chosen: dict[tuple[str, datetime], tuple[bool, dict[str, Any]]] = {}
    for row in rows:
        raw_symbol = str(row["symbol"])
        key = (canonical_crypto_symbol(raw_symbol), row["bar_timestamp"])
        preferred = "/" not in raw_symbol
        current = chosen.get(key)
        if current is None or (preferred and not current[0]):
            chosen[key] = (preferred, row)
    series: dict[str, list[Bar]] = {}
    for (symbol, ts), (_preferred, row) in chosen.items():
        bar = _bar_from_row(row, session_day=ts.astimezone(NEW_YORK).date().isoformat())
        if bar is not None:
            series.setdefault(symbol, []).append(bar)
    for bars in series.values():
        bars.sort(key=lambda item: item.ts)
    return series


def resample_equity_session_hours(rows: Iterable[dict[str, Any]]) -> dict[str, list[Bar]]:
    """Build regular-session hourly bars (anchored 09:30 NY) from 15Min rows."""

    buckets: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for row in rows:
        local = row["bar_timestamp"].astimezone(NEW_YORK)
        if not (SESSION_OPEN <= local.time() < SESSION_CLOSE):
            continue
        minutes_from_open = (local.hour * 60 + local.minute) - (9 * 60 + 30)
        bucket = minutes_from_open // 60
        buckets.setdefault((str(row["symbol"]), local.date().isoformat(), bucket), []).append(row)
    series: dict[str, list[Bar]] = {}
    for (symbol, day, bucket), parts in buckets.items():
        parts.sort(key=lambda item: item["bar_timestamp"])
        opens = [p for p in parts if p.get("open_price") is not None]
        closes = [p for p in parts if p.get("close_price") is not None]
        highs = [float(p["high_price"]) for p in parts if p.get("high_price") is not None]
        lows = [float(p["low_price"]) for p in parts if p.get("low_price") is not None]
        if not opens or not closes or not highs or not lows:
            continue
        start_local = datetime.combine(
            datetime.fromisoformat(day).date(), SESSION_OPEN, tzinfo=NEW_YORK
        ) + timedelta(hours=bucket)
        series.setdefault(symbol, []).append(
            Bar(
                ts=start_local,
                open=float(opens[0]["open_price"]),
                high=max(highs),
                low=min(lows),
                close=float(closes[-1]["close_price"]),
                volume=float(sum(float(p.get("volume") or 0) for p in parts)),
                session_day=day,
            )
        )
    for symbol, bars in series.items():
        bars.sort(key=lambda item: item.ts)
        marked: list[Bar] = []
        for index, bar in enumerate(bars):
            is_last = index + 1 >= len(bars) or bars[index + 1].session_day != bar.session_day
            marked.append(_with_last(bar, is_last))
        series[symbol] = marked
    return series


def resample_daily_utc(series: dict[str, list[Bar]], *, min_hours: int = 20) -> dict[str, list[Bar]]:
    """Aggregate hourly bars into UTC calendar days; incomplete days are dropped."""

    output: dict[str, list[Bar]] = {}
    for symbol, bars in series.items():
        days: dict[str, list[Bar]] = {}
        for bar in bars:
            days.setdefault(bar.ts.astimezone(timezone.utc).date().isoformat(), []).append(bar)
        daily: list[Bar] = []
        for day, parts in sorted(days.items()):
            if len(parts) < min_hours:
                continue
            parts.sort(key=lambda item: item.ts)
            daily.append(Bar(
                ts=datetime.fromisoformat(day).replace(tzinfo=timezone.utc),
                open=parts[0].open,
                high=max(part.high for part in parts),
                low=min(part.low for part in parts),
                close=parts[-1].close,
                volume=sum(part.volume for part in parts),
                session_day=day,
            ))
        output[symbol] = daily
    return output


def load_universe(connection: Any, universe: str, *, start_at: datetime | None = None) -> dict[str, list[Bar]]:
    """Load one universe with a bounded, index-backed query (symbol/timeframe/timestamp)."""

    if universe == "crypto_1h":
        rows = _fetch(connection, source="alpaca_crypto_data", timeframe="1Hour", start_at=start_at)
        return merge_crypto_rows(rows)
    if universe == "equity_1h":
        rows = _fetch(connection, source="alpaca_market_data", timeframe="15Min", start_at=start_at)
        return resample_equity_session_hours(rows)
    if universe == "crypto_1d":
        # The crypto backfill has no 1Day timeframe; build UTC days from merged 1Hour bars.
        rows = _fetch(connection, source="alpaca_crypto_data", timeframe="1Hour", start_at=start_at)
        return resample_daily_utc(merge_crypto_rows(rows))
    if universe == "equity_1d":
        rows = _fetch(connection, source="alpaca_market_data", timeframe="1Day", start_at=start_at)
        series: dict[str, list[Bar]] = {}
        for row in rows:
            bar = _bar_from_row(row, session_day=row["bar_timestamp"].astimezone(NEW_YORK).date().isoformat())
            if bar is not None:
                series.setdefault(str(row["symbol"]), []).append(bar)
        for bars in series.values():
            bars.sort(key=lambda item: item.ts)
        return series
    raise ValueError(f"unknown research lab universe: {universe}")


def coverage_by_month(series: dict[str, list[Bar]]) -> dict[str, int]:
    """Bars per calendar month across all symbols (used to flag data gaps)."""

    counts: dict[str, int] = {}
    for bars in series.values():
        for bar in bars:
            month = bar.ts.strftime("%Y-%m")
            counts[month] = counts.get(month, 0) + 1
    return dict(sorted(counts.items()))


def _fetch(connection: Any, *, source: str, timeframe: str, start_at: datetime | None) -> list[dict[str, Any]]:
    query = (
        "SELECT symbol, bar_timestamp, open_price, high_price, low_price, close_price, volume "
        "FROM live.market_data_historical_bars WHERE source = %s AND timeframe = %s"
    )
    params: list[Any] = [source, timeframe]
    if start_at is not None:
        query += " AND bar_timestamp >= %s"
        params.append(start_at)
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def _bar_from_row(row: dict[str, Any], *, session_day: str) -> Bar | None:
    values = [row.get(name) for name in ("open_price", "high_price", "low_price", "close_price")]
    if any(value is None for value in values) or float(values[3]) <= 0:
        return None
    return Bar(
        ts=row["bar_timestamp"],
        open=float(values[0]),
        high=float(values[1]),
        low=float(values[2]),
        close=float(values[3]),
        volume=float(row.get("volume") or 0),
        session_day=session_day,
    )


def _with_last(bar: Bar, last: bool) -> Bar:
    return Bar(bar.ts, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.session_day, last)
