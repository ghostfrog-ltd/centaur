"""Research Lab: fill model, data merging, judging and the one-shot lockbox."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.research_lab import judge
from app.research_lab.data import Bar, merge_crypto_rows, resample_equity_session_hours
from app.research_lab.engine import Rule, attach_market_breadth, backtest, compute_features
from app.research_lab.runner import ResearchLabRunner, universe_cost_pct

UTC = timezone.utc


def _bar(ts, o, h, l, c, day="", last=False, v=100.0):
    return Bar(ts=ts, open=o, high=h, low=l, close=c, volume=v, session_day=day or ts.date().isoformat(), last_of_session=last)


def _flat(count, start, price=100.0):
    return [_bar(start + timedelta(hours=i), price, price * 1.0005, price * 0.9995, price) for i in range(count)]


class FillModelTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2025, 1, 1, tzinfo=UTC)

    def _run(self, bars, rule, equity=False, cost=0.0):
        return backtest(rule, {"X": compute_features(bars)}, start_at=self.start, end_at=self.start + timedelta(days=400),
                        cost_pct=cost, equity_session_rules=equity)

    def test_entry_at_next_open_and_stop_wins_when_bar_touches_both(self):
        bars = _flat(260, self.start)
        bars[250] = _bar(bars[250].ts, 100, 100, 96, 97)  # -3% signal bar
        bars[251] = _bar(bars[251].ts, 97, 110, 90, 100)  # touches target and stop
        rule = Rule("crypto_1h", 1, -5.0, -1.0, stop_pct=2.0, target_pct=2.0, hold_bars=3)
        trades = self._run(bars, rule, cost=0.5)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].entry_ts, bars[251].ts)
        self.assertEqual(trades[0].exit_reason, "stop")
        self.assertAlmostEqual(trades[0].gross_pct, -2.0, places=6)
        self.assertAlmostEqual(trades[0].net_pct, -2.5, places=6)

    def test_signal_bar_range_is_never_used_for_exits(self):
        bars = _flat(260, self.start)
        bars[250] = _bar(bars[250].ts, 103, 110, 96, 97)  # signal bar spikes far above any target
        bars[251] = _bar(bars[251].ts, 97, 97.2, 96.9, 97.1)
        rule = Rule("crypto_1h", 1, -5.0, -1.0, stop_pct=2.0, target_pct=2.0, hold_bars=1)
        trades = self._run(bars, rule)
        self.assertEqual([t.exit_reason for t in trades], ["max_hold"])

    def test_gap_through_stop_exits_at_open(self):
        bars = _flat(260, self.start)
        bars[250] = _bar(bars[250].ts, 100, 100, 96, 97)
        bars[251] = _bar(bars[251].ts, 97, 97.5, 96.5, 97)
        bars[252] = _bar(bars[252].ts, 90, 91, 89, 90)
        rule = Rule("crypto_1h", 1, -5.0, -1.0, stop_pct=2.0, target_pct=5.0, hold_bars=5)
        trades = self._run(bars, rule)
        self.assertEqual(trades[0].exit_reason, "stop_gap")
        self.assertAlmostEqual(trades[0].gross_pct, (90 / 97 - 1) * 100, places=6)

    def test_equity_flattens_at_session_close_and_never_carries_signal_overnight(self):
        bars = []
        for i in range(260):
            day = f"2025-01-{1 + i // 7:02d}" if i // 7 < 31 else f"2025-02-{1 + i // 7 - 31:02d}"
            bars.append(_bar(self.start + timedelta(hours=i), 100, 100.05, 99.95, 100, day=day, last=(i % 7 == 6)))
        # Signal on a session's last bar (index 251 has i % 7 == 6): must not enter next day.
        bars[251] = _bar(bars[251].ts, 100, 100, 96, 97, day=bars[251].session_day, last=True)
        # Signal mid-session at 253; position must be flattened at that session's last bar (258).
        bars[253] = _bar(bars[253].ts, 100, 100, 96, 97, day=bars[253].session_day)
        rule = Rule("equity_1h", 1, -5.0, -1.0, stop_pct=5.0, target_pct=5.0, hold_bars=50)
        trades = self._run(bars, rule, equity=True)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].entry_ts, bars[254].ts)
        self.assertEqual(trades[0].exit_reason, "session_close")
        self.assertEqual(trades[0].exit_ts, bars[258].ts)

    def test_unfinished_trade_at_window_end_is_dropped(self):
        bars = _flat(260, self.start)
        bars[257] = _bar(bars[257].ts, 100, 100, 96, 97)
        rule = Rule("crypto_1h", 1, -5.0, -1.0, stop_pct=5.0, target_pct=5.0, hold_bars=10)
        self.assertEqual(self._run(bars, rule), [])


class DataTests(unittest.TestCase):
    def test_crypto_spellings_merge_preferring_slash_free(self):
        ts1, ts2 = datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, 1, tzinfo=UTC)
        row = lambda sym, ts, c: {"symbol": sym, "bar_timestamp": ts, "open_price": c, "high_price": c, "low_price": c, "close_price": c, "volume": 1}
        series = merge_crypto_rows([row("BTC/USD", ts1, 1.0), row("BTCUSD", ts1, 2.0), row("BTC/USD", ts2, 3.0)])
        self.assertEqual(list(series), ["BTCUSD"])
        self.assertEqual([b.close for b in series["BTCUSD"]], [2.0, 3.0])

    def test_equity_resample_keeps_regular_session_anchored_at_0930(self):
        # 2025-01-02 14:15Z = 09:15 NY (pre-market, dropped); 14:30Z..15:15Z = first hour.
        def row(minute, price):
            ts = datetime(2025, 1, 2, 14, 15, tzinfo=UTC) + timedelta(minutes=minute)
            return {"symbol": "AAPL", "bar_timestamp": ts, "open_price": price, "high_price": price + 1,
                    "low_price": price - 1, "close_price": price, "volume": 10}
        rows = [row(0, 50.0)] + [row(15 * k, 100.0 + k) for k in range(1, 5)] + [row(15 * 5, 200.0)]
        bars = resample_equity_session_hours(rows)["AAPL"]
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0].open, 101.0)
        self.assertEqual(bars[0].close, 104.0)
        self.assertEqual(bars[0].volume, 40.0)
        self.assertFalse(bars[0].last_of_session)
        self.assertTrue(bars[1].last_of_session)


class ContextInputTests(unittest.TestCase):
    def test_default_context_keeps_pre_existing_fingerprints(self):
        # Fingerprint of this rule before context inputs existed (lockbox records key on it).
        rule = Rule("equity_1h", 1, -3.0, -1.0, stop_pct=1.0, target_pct=1.0, hold_bars=4)
        import hashlib, json
        legacy = {k: v for k, v in rule.as_dict().items()
                  if k not in ("label", "session_slot", "weekday", "market_trend", "daily_trend", "trend_exit")}
        expected = hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()[:16]
        self.assertEqual(rule.fingerprint, expected)
        self.assertNotEqual(Rule("equity_1h", 1, -3.0, -1.0, stop_pct=1.0, target_pct=1.0, hold_bars=4,
                                 weekday="fri").fingerprint, expected)

    def test_daily_trend_ignores_the_current_day(self):
        start = datetime(2025, 1, 1, tzinfo=UTC)
        bars = []
        for day in range(25):
            for hour in range(4):
                ts = start + timedelta(days=day, hours=hour)
                price = 100.0 if day < 24 else (100.0 if hour < 3 else 150.0)
                bars.append(_bar(ts, price, price, price, price))
        feats = compute_features(bars)
        # Day 24 hour 3 jumps: only that bar's own close can make it "up"; earlier bars on day 24 are flat.
        self.assertFalse(feats.daily_up[24 * 4])
        self.assertTrue(feats.daily_up[24 * 4 + 3])
        self.assertIsNone(feats.daily_up[10])

    def test_session_slot_and_weekday_filter_signals(self):
        start = datetime(2025, 1, 6, tzinfo=UTC)  # a Monday
        bars = _flat(300, start)
        bars[250] = _bar(bars[250].ts, 100, 100, 96, 97)
        bars[251] = _bar(bars[251].ts, 97, 97.2, 96.9, 97.1)
        signal = bars[250].ts
        feats = {"X": compute_features(bars)}
        base = Rule("crypto_1h", 1, -5.0, -1.0, stop_pct=2.0, target_pct=5.0, hold_bars=1)
        run = lambda rule: backtest(rule, feats, start_at=start, end_at=start + timedelta(days=400), cost_pct=0.0,
                                    equity_session_rules=False)
        self.assertEqual(len(run(base)), 1)
        from app.research_lab.engine import _slot, _weekday_tags
        slot = _slot(bars[250], "crypto_1h")
        other = next(s for s in ("asia", "europe", "us") if s != slot)
        self.assertEqual(len(run(Rule(**{**base.as_dict(), "session_slot": slot}))), 1)
        self.assertEqual(len(run(Rule(**{**base.as_dict(), "session_slot": other}))), 0)
        tag = _weekday_tags(bars[250])[0]
        flipped = "weekday" if tag == "weekend" else "weekend"
        self.assertEqual(len(run(Rule(**{**base.as_dict(), "weekday": tag}))), 1)
        self.assertEqual(len(run(Rule(**{**base.as_dict(), "weekday": flipped}))), 0)
        self.assertIsNotNone(signal)

    def test_market_breadth_is_majority_above_trend_at_same_timestamp(self):
        start = datetime(2025, 1, 1, tzinfo=UTC)
        rising = [_bar(start + timedelta(hours=i), 100 + i, 100 + i, 100 + i, 100 + i) for i in range(260)]
        falling = [_bar(start + timedelta(hours=i), 400 - i, 400 - i, 400 - i, 400 - i) for i in range(260)]
        feats = {"A": compute_features(rising), "B": compute_features(rising), "C": compute_features(falling)}
        attach_market_breadth(feats)
        self.assertTrue(feats["C"].market_up[255])
        self.assertIsNone(feats["C"].market_up[10])  # trend not yet defined anywhere


class DailyUniverseTests(unittest.TestCase):
    def _bars(self, closes):
        start = datetime(2020, 1, 1, tzinfo=UTC)
        return [_bar(start + timedelta(days=i), c, c, c, c) for i, c in enumerate(closes)]

    def test_always_long_rule_scores_about_minus_cost_against_drift(self):
        from app.research_lab.engine import build_features
        closes = [100.0 * (1.001 ** i) for i in range(400)]  # constant +0.1%/bar drift: timing adds nothing
        start = datetime(2020, 1, 1, tzinfo=UTC)
        # Each bar opens at the previous close, like real daily bars.
        bars = [_bar(start + timedelta(days=i), closes[max(i - 1, 0)], c, closes[max(i - 1, 0)], c) for i, c in enumerate(closes)]
        feats = build_features({"X": bars}, "equity_1d", drift_end=bars[300].ts)
        self.assertAlmostEqual(feats["X"].drift_pct, 0.1, places=6)
        rule = Rule("equity_1d", 1, -5.0, 5.0, stop_pct=99.0, target_pct=900.0, hold_bars=10)
        trades = backtest(rule, feats, start_at=bars[0].ts, end_at=bars[-1].ts + timedelta(days=1),
                          cost_pct=0.1, equity_session_rules=False, benchmark_hold=True)
        self.assertTrue(trades)
        for trade in trades:
            self.assertGreater(trade.gross_pct, 0.9)
            self.assertAlmostEqual(trade.net_pct, -0.1, delta=0.02)

    def test_drift_ignores_lockbox_data(self):
        from app.research_lab.engine import mean_bar_return_pct
        bars = self._bars([100.0] * 50 + [100.0 * 1.1 ** i for i in range(50)])
        self.assertEqual(mean_bar_return_pct(bars, end_at=bars[50].ts), 0.0)

    def test_trend_exit_leaves_at_next_open_after_close_below_average(self):
        closes = [100.0] * 260 + [101.0] * 5 + [50.0] + [50.0] * 30
        bars = self._bars(closes)
        rule = Rule("equity_1d", 1, 0.5, 5.0, stop_pct=99.0, target_pct=900.0, hold_bars=60, trend_exit=True)
        trades = backtest(rule, {"X": compute_features(bars)}, start_at=bars[0].ts, end_at=bars[-1].ts + timedelta(days=1),
                          cost_pct=0.0, equity_session_rules=False)
        self.assertEqual(trades[0].exit_reason, "trend_exit")
        self.assertEqual(trades[0].exit_ts, bars[266].ts)  # close below avg on bar 265 -> exit at the open of 266

    def test_daily_crypto_uses_crypto_costs(self):
        config = SimpleNamespace(simulated_crypto_spread_bps=12.0, simulated_crypto_slippage_bps=4.0,
                                 shadow_execution_spread_bps=4.0, shadow_entry_slippage_bps=2.0, shadow_exit_slippage_bps=2.0)
        self.assertEqual(universe_cost_pct(config, "crypto_1d"), universe_cost_pct(config, "crypto_1h"))
        self.assertEqual(universe_cost_pct(config, "equity_1d"), universe_cost_pct(config, "equity_1h"))


class JudgeTests(unittest.TestCase):
    def test_required_t_rises_with_trials(self):
        self.assertAlmostEqual(judge.required_t(1), 1.645, places=2)
        self.assertGreater(judge.required_t(5000), judge.required_t(100))

    def test_search_verdict_rejects_thin_or_unstable_rules(self):
        ok = {"trades": 500, "avg_net_pct": 0.2, "folds": [0.1, 0.2, -0.1, 0.3], "positive_month_share": 0.7,
              "positive_symbol_share": 0.7, "daily_t": 5.0}
        self.assertTrue(judge.search_verdict(ok, trials=100)[0])
        self.assertFalse(judge.search_verdict({**ok, "folds": [0.1, 0.2, 0.3, -0.1]}, trials=100)[0])
        self.assertFalse(judge.search_verdict({**ok, "daily_t": 3.0}, trials=100_000)[0])
        self.assertFalse(judge.search_verdict({**ok, "trades": 20}, trials=1)[0])


class _FakeStore:
    def __init__(self):
        self.candidates = {}
        self.trials = []
        self.runs = {}

    def ensure_schema(self): pass
    def mark_stale_runs(self, **_): pass
    def start_run(self, run_id, started_at): self.runs[run_id] = {"status": "running"}
    def finish_run(self, run_id, **kwargs): self.runs[run_id] = kwargs
    def record_trials(self, run_id, universe, trials, recorded_at): self.trials.append((universe, trials))
    def recent_trials(self, universe, *, since): return sum(t for u, t in self.trials if u == universe)
    def lockbox_tests_since(self, universe, *, since):
        return sum(1 for c in self.candidates.values() if c["universe"] == universe and c.get("lockbox_tested_at"))
    def get_candidate(self, fp): return self.candidates.get(fp)
    def upsert_candidate(self, row):
        existing = self.candidates.get(row["fingerprint"])
        if existing and existing.get("lockbox_tested_at"):
            row = {**row, **{k: existing[k] for k in ("lockbox_start", "lockbox_end", "lockbox_tested_at", "lockbox_metrics_json")}}
        self.candidates[row["fingerprint"]] = dict(row)
    def prune_near_misses(self, keep_per_universe=20): pass
    def lockbox_candidates(self):
        return [c for c in self.candidates.values() if c.get("lockbox_tested_at")]
    def update_forward(self, fp, *, status, forward_metrics, updated_at):
        self.candidates[fp].update(status=status, forward_metrics_json=forward_metrics)


def _planted_edge_series(symbols=6, bars=12_000):
    """Every 23 bars a -3% drop; 4 of 5 times the next bar rallies past +2%, else it falls 3%."""

    start = datetime(2024, 1, 1, tzinfo=UTC)
    out = {}
    for s in range(symbols):
        series = []
        event = 0
        for i in range(bars):
            ts = start + timedelta(hours=i)
            series.append(_bar(ts, 100, 100.05, 99.95, 100))
            if i > 300 and (i + s * 3) % 23 == 0 and i + 1 < bars:
                series[-1] = _bar(ts, 100, 100, 96.9, 97)
        for i in range(1, bars):
            prev = series[i - 1]
            if prev.close == 97 and (i + s * 3 - 1) % 23 == 0:
                event += 1
                if event % 5:
                    series[i] = _bar(series[i].ts, 97, 99.5, 96.95, 99.5)
                else:
                    series[i] = _bar(series[i].ts, 97, 97.05, 94, 94.2)
        out[f"SYM{s}USD"] = series
    return out


class RunnerTests(unittest.TestCase):
    def _runner(self, store, now):
        config = SimpleNamespace(
            paper_execution_default_notional_usd=10.0, shadow_fixed_round_trip_cost_usd=0.03,
            simulated_crypto_fee_bps=10.0, simulated_crypto_spread_bps=12.0, simulated_crypto_slippage_bps=8.0,
            shadow_execution_spread_bps=4.0, shadow_entry_slippage_bps=2.0, shadow_exit_slippage_bps=2.0,
        )
        series = _planted_edge_series()
        runner = ResearchLabRunner(config=config, connection=object(), now=now, seed=7, log=lambda _m: None,
                                   loader=lambda _conn, _universe: series)
        runner.store = store
        return runner

    def test_costs_come_from_config(self):
        config = self._runner(_FakeStore(), datetime(2025, 6, 1, tzinfo=UTC)).config
        self.assertAlmostEqual(universe_cost_pct(config, "crypto_1h"), 0.78)
        self.assertAlmostEqual(universe_cost_pct(config, "equity_1h"), 0.10)

    def test_planted_edge_survives_lockbox_and_is_never_retested(self):
        store = _FakeStore()
        now = datetime(2025, 5, 20, tzinfo=UTC)
        summary = self._runner(store, now).run(max_runtime_minutes=0.02, universes=("crypto_1h",))
        crypto = summary["universes"]["crypto_1h"]
        self.assertGreaterEqual(crypto["lockbox_tested"], 1)
        passed = [c for c in store.candidates.values() if c["status"] in ("shadow_candidate", "ready_for_review", "forward_failed")]
        self.assertTrue(passed, crypto)
        first = {fp: c["lockbox_tested_at"] for fp, c in store.candidates.items() if c.get("lockbox_tested_at")}

        later = now + timedelta(days=1)
        self._runner(store, later).run(max_runtime_minutes=0.02, universes=("crypto_1h",))
        for fp, tested_at in first.items():
            self.assertEqual(store.candidates[fp]["lockbox_tested_at"], tested_at)

    def test_run_never_touches_paper_authority(self):
        store = _FakeStore()
        runner = self._runner(store, datetime(2025, 5, 20, tzinfo=UTC))
        summary = runner.run(max_runtime_minutes=0.01, universes=("crypto_1h",))
        self.assertEqual(summary["safety"], "research_only_no_orders_no_approvals")
        self.assertFalse(hasattr(runner, "usage_ledger"))


if __name__ == "__main__":
    unittest.main()
