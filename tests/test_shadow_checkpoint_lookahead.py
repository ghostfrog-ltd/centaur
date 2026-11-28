"""Regression tests: shadow/replay outcomes must not use the entry bar's range.

Bars are keyed by start time and replay entries fill at the entry bar's close,
so the entry bar's high/low happened before the fill. Counting them inflated
backtest win rates (e.g. snapback 1Hour variant 7bb2d5e1c655: ~85% replay vs
~30% paper). See docs/DECISION_LOG.md 2026-11-28.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from app.framework.engine.shadow import evaluate_shadow_checkpoint

T0 = datetime(2026, 6, 16, 14, 0, tzinfo=timezone.utc)


def _bar(start: datetime, high: float, low: float, close: float) -> dict:
    return {"captured_at": start, "high_price": high, "low_price": low, "close_price": close}


def _checkpoint(**extra) -> dict:
    return {
        "proposal_id": "p1",
        "checkpoint_code": "240m",
        "checkpoint_minutes": 240,
        "proposed_at": T0,
        "due_at": T0 + timedelta(minutes=240),
        "source": "alpaca",
        "symbol": "TEST",
        "asset_class": "equity",
        "entry_price": 100.0,
        "stop_loss_price": 99.0,
        "target_price": 101.1,
        "holding_window_code": "240m",
        "holding_window_minutes": 240,
        **extra,
    }


def _evaluate(bars: list[dict], **extra) -> dict:
    outcome = evaluate_shadow_checkpoint(
        checkpoint=_checkpoint(**extra),
        bars=bars,
        as_of=T0 + timedelta(minutes=300),
    )
    assert outcome is not None
    return outcome


class ShadowCheckpointLookaheadTests(unittest.TestCase):
    def test_signal_bar_high_does_not_count_as_target_hit(self) -> None:
        # Signal bar opened at 102 and fell to close at 100 (the entry). Its
        # high already exceeds the target, but that was before the fill.
        bars = [
            _bar(T0, high=102.0, low=99.8, close=100.0),
            _bar(T0 + timedelta(hours=1), high=100.5, low=99.5, close=100.2),
            _bar(T0 + timedelta(hours=2), high=100.6, low=99.6, close=100.1),
            _bar(T0 + timedelta(hours=3), high=100.4, low=99.7, close=100.0),
            _bar(T0 + timedelta(hours=4), high=100.3, low=99.8, close=100.1),
        ]
        outcome = _evaluate(bars)
        self.assertNotEqual(outcome["outcome_status"], "target_hit")

    def test_signal_bar_low_does_not_count_as_stop_hit(self) -> None:
        bars = [
            _bar(T0, high=100.2, low=98.0, close=100.0),
            _bar(T0 + timedelta(hours=1), high=101.5, low=99.5, close=101.2),
        ]
        outcome = _evaluate(bars)
        self.assertEqual(outcome["outcome_status"], "target_hit")

    def test_post_entry_bar_still_hits_target(self) -> None:
        bars = [
            _bar(T0, high=100.1, low=99.9, close=100.0),
            _bar(T0 + timedelta(hours=1), high=101.2, low=99.9, close=101.0),
        ]
        self.assertEqual(_evaluate(bars)["outcome_status"], "target_hit")

    def test_explicit_entry_bar_is_excluded_for_next_bar_entries(self) -> None:
        # next_bar_reclaim style: entry at the close of the bar after the signal.
        bars = [
            _bar(T0, high=100.1, low=99.9, close=100.0),
            _bar(T0 + timedelta(hours=1), high=102.0, low=99.95, close=100.0),
            _bar(T0 + timedelta(hours=2), high=100.4, low=98.5, close=99.0),
        ]
        outcome = _evaluate(bars, entry_bar_at=T0 + timedelta(hours=1))
        self.assertEqual(outcome["outcome_status"], "stop_hit")

    def test_entry_bar_read_from_raw_json(self) -> None:
        bars = [
            _bar(T0, high=100.1, low=99.9, close=100.0),
            _bar(T0 + timedelta(hours=1), high=102.0, low=99.95, close=100.0),
            _bar(T0 + timedelta(hours=2), high=100.4, low=98.5, close=99.0),
        ]
        outcome = _evaluate(bars, raw_json={"entry_bar_at": (T0 + timedelta(hours=1)).isoformat()})
        self.assertEqual(outcome["outcome_status"], "stop_hit")


if __name__ == "__main__":
    unittest.main()
