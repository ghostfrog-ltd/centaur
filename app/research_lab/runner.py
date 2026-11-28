"""Research Lab run loop: search -> strict judge -> one-shot lockbox -> forward watch.

Runs offline (CLI / nightly script), never inside the trading heartbeat.
Research-only: see the package docstring for the safety boundary.
"""

from __future__ import annotations

import random
import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.framework.runtime.settings import RuntimeConfig, load_runtime_config

from . import judge
from .data import UNIVERSES, Bar, coverage_by_month, load_universe
from .engine import Rule, SymbolFeatures, backtest, build_features, mutate_rule, random_rule, seed_rules
from .storage import ResearchLabStore

LOCKBOX_DAYS = 182
TRIAL_WINDOW_DAYS = 90
LOCKBOX_TESTS_PER_30_DAYS = 10
LOCKBOX_TESTS_PER_RUN = 3
NEAR_MISSES_KEPT_PER_RUN = 5
TOP_POOL = 12
MUTATE_SHARE = 0.6
GAP_MONTH_SHARE = 0.5  # a month with < 50% of the median month's bars is a data gap


# Lab cost model (2026-11-28, docs/DECISION_LOG.md "Research Lab Uses Measured Costs").
# Real broker fees replace the shadow/replay `$0.03` fixed drag, which is a
# deliberate pessimism pad rather than a fee (0.30 points at $10 notional):
#   crypto: Alpaca tier-1 taker fee 25 bps per side (IOC marketable limits are
#           taker); measured paper crypto fills cost ~20 bps round trip vs the
#           reference price, covered by the configured spread + slippage.
#   equity: commission-free; 2 bps pad for SEC/FINRA sell-side fees; measured
#           paper equity fills were no worse than the reference price, so the
#           configured spread + slippage (8 bps) stays as a conservative pad.
# The heartbeat's shadow/replay scoring is unchanged.
CRYPTO_TAKER_FEE_BPS = 25.0
EQUITY_REGULATORY_FEE_BPS = 2.0


def universe_cost_pct(config: RuntimeConfig, universe: str) -> float:
    """Round-trip cost in percent for the lab (see the cost model note above)."""

    if universe.startswith("crypto"):
        bps = 2 * CRYPTO_TAKER_FEE_BPS + config.simulated_crypto_spread_bps + 2 * config.simulated_crypto_slippage_bps
    else:
        bps = (
            config.shadow_execution_spread_bps
            + config.shadow_entry_slippage_bps
            + config.shadow_exit_slippage_bps
            + EQUITY_REGULATORY_FEE_BPS
        )
    return round(float(bps) / 100.0, 4)


class ResearchLabRunner:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        connection: Any | None = None,
        now: datetime | None = None,
        seed: int | None = None,
        log: Callable[[str], None] | None = None,
        loader: Callable[[Any, str], dict[str, list[Bar]]] | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        if connection is None:
            import psycopg2

            connection = psycopg2.connect(self.config.database_url, connect_timeout=5)
        self.store = ResearchLabStore(connection)
        self.connection = connection
        self.now = now or datetime.now(timezone.utc)
        self.rng = random.Random(seed if seed is not None else int(self.now.timestamp()))
        self.log = log or (lambda message: print(message, flush=True))
        self.loader = loader or (lambda conn, universe: load_universe(conn, universe))

    def run(self, *, max_runtime_minutes: float = 30.0, universes: tuple[str, ...] = UNIVERSES) -> dict[str, Any]:
        run_id = "lab-" + self.now.strftime("%Y%m%dT%H%M%SZ")
        self.store.ensure_schema()
        self.store.mark_stale_runs(older_than=self.now - timedelta(hours=6))
        self.store.start_run(run_id, self.now)
        deadline = time.monotonic() + max(1.0, max_runtime_minutes * 60.0)
        summary: dict[str, Any] = {"run_id": run_id, "universes": {}, "safety": "research_only_no_orders_no_approvals"}
        totals = {"trials": 0, "survivors": 0, "lockbox_tested": 0}
        status = "ok"
        try:
            for position, universe in enumerate(universes):
                remaining = deadline - time.monotonic()
                share = remaining / max(1, len(universes) - position)
                result = self._run_universe(run_id, universe, time.monotonic() + share)
                summary["universes"][universe] = result
                for key in totals:
                    totals[key] += int(result.get(key, 0) or 0)
            self.store.prune_near_misses()
        except Exception as exc:  # recorded on the run row, then re-raised
            status = "failed"
            summary["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.store.finish_run(
                run_id,
                finished_at=datetime.now(timezone.utc),
                status=status,
                summary=summary,
                **totals,
            )
        return summary

    # -- one universe ------------------------------------------------------

    def _run_universe(self, run_id: str, universe: str, deadline: float) -> dict[str, Any]:
        series = self.loader(self.connection, universe)
        if not series:
            return {"status": "no_data"}
        data_start = min(bars[0].ts for bars in series.values())
        data_end = max(bars[-1].ts for bars in series.values())
        lockbox_start = data_end - timedelta(days=LOCKBOX_DAYS)
        features = build_features(series, universe, drift_end=lockbox_start)
        lockbox_end = data_end + timedelta(hours=1)
        cost = universe_cost_pct(self.config, universe)
        daily = universe.endswith("_1d")
        # Hourly equity flattens at the session close; daily equity is research-only
        # (overnight holds conflict with CONSTRAINTS.md) and is judged vs buy-and-hold.
        equity_rules = universe.startswith("equity") and not daily
        gaps = self._coverage_gaps(series, lockbox_start)
        self.log(
            f"[research_lab] {universe}: {len(features)} symbols, data {data_start:%Y-%m-%d}..{data_end:%Y-%m-%d}, "
            f"lockbox from {lockbox_start:%Y-%m-%d}, cost {cost:.2f}%/trade"
            + (f", lockbox data gaps {gaps}" if gaps else "")
        )

        def evaluate(rule: Rule, start: datetime, end: datetime, folds: bool = True) -> dict[str, Any]:
            trades = backtest(rule, features, start_at=start, end_at=end, cost_pct=cost,
                              equity_session_rules=equity_rules, benchmark_hold=daily)
            return judge.metrics(trades, start_at=start if folds else None, end_at=end if folds else None)

        tested: dict[str, tuple[Rule, dict[str, Any]]] = {}
        seeds = [rule for rule in seed_rules() if rule.universe == universe]
        queue: list[Rule] = list(seeds)
        while queue or time.monotonic() < deadline:
            if queue:
                rule = queue.pop(0)
            elif tested and len(tested) >= 20 and self.rng.random() < MUTATE_SHARE:
                pool = sorted(tested.values(), key=lambda item: judge.score(item[1]), reverse=True)[:TOP_POOL]
                rule = mutate_rule(self.rng.choice(pool)[0], self.rng)
            else:
                rule = random_rule(universe, self.rng)
            if rule.fingerprint in tested:
                if len(tested) > 50_000:
                    break
                continue
            tested[rule.fingerprint] = (rule, evaluate(rule, data_start, lockbox_start))

        trials = len(tested)
        trials_bar = self.store.recent_trials(universe, since=self.now - timedelta(days=TRIAL_WINDOW_DAYS)) + trials
        self.store.record_trials(run_id, universe, trials, self.now)
        verdicts = {
            fingerprint: judge.search_verdict(result, trials=trials_bar)
            for fingerprint, (_rule, result) in tested.items()
        }
        ranked = sorted(tested.items(), key=lambda item: judge.score(item[1][1]), reverse=True)
        survivors = [(fp, rule, result) for fp, (rule, result) in ranked if verdicts[fp][0]]

        lockbox_allowance = 0 if gaps else max(
            0,
            min(
                LOCKBOX_TESTS_PER_RUN,
                LOCKBOX_TESTS_PER_30_DAYS - self.store.lockbox_tests_since(universe, since=self.now - timedelta(days=30)),
            ),
        )
        lockbox_results: list[dict[str, Any]] = []
        kept = 0
        for fingerprint, rule, result in survivors:
            existing = self.store.get_candidate(fingerprint)
            if existing and existing.get("lockbox_tested_at") is not None:
                continue  # never re-test a rule on the lockbox
            row = self._candidate_row(run_id, rule, result, trials_bar, status="search_survivor", reasons=[])
            if lockbox_allowance > 0:
                lockbox_allowance -= 1
                lockbox = evaluate(rule, lockbox_start, lockbox_end, folds=False)
                passed, reasons = judge.lockbox_verdict(lockbox)
                row.update(
                    status="shadow_candidate" if passed else "lockbox_failed",
                    status_reasons_json=reasons,
                    lockbox_start=lockbox_start,
                    lockbox_end=lockbox_end,
                    lockbox_tested_at=self.now,
                    lockbox_metrics_json=lockbox,
                )
                lockbox_results.append({"fingerprint": fingerprint, "rule": rule.describe(), "passed": passed,
                                        "reasons": reasons, "lockbox": _brief(lockbox)})
            self.store.upsert_candidate(row)
            kept += 1

        seed_results = []
        for rule in seeds:
            result = tested[rule.fingerprint][1]
            passed, reasons = verdicts[rule.fingerprint]
            seed_results.append({"label": rule.label, "rule": rule.describe(), "passed_search": passed,
                                 "reasons": reasons, "search": _brief(result)})
            if not passed:
                self._upsert_unless_lockboxed(run_id, rule, result, trials_bar, "seed_rejected", reasons)

        near = [(fp, rule, result) for fp, (rule, result) in ranked if not verdicts[fp][0] and not rule.label]
        for fingerprint, rule, result in near[:NEAR_MISSES_KEPT_PER_RUN]:
            self._upsert_unless_lockboxed(run_id, rule, result, trials_bar, "near_miss", verdicts[fingerprint][1])

        forward = self._update_forward(universe, evaluate, data_end)
        best_fp, (best_rule, best_result) = ranked[0]
        return {
            "status": "ok",
            "symbols": len(features),
            "data_start": data_start.isoformat(),
            "data_end": data_end.isoformat(),
            "search_window": [data_start.isoformat(), lockbox_start.isoformat()],
            "lockbox_window": [lockbox_start.isoformat(), lockbox_end.isoformat()],
            "lockbox_data_gaps": gaps,
            "cost_pct_round_trip": cost,
            "trials": trials,
            "trials_counted_for_bar": trials_bar,
            "required_daily_t": round(judge.required_t(trials_bar), 3),
            "survivors": len(survivors),
            "kept": kept,
            "lockbox_tested": len(lockbox_results),
            "lockbox_results": lockbox_results,
            "best_rule": {"fingerprint": best_fp, "rule": best_rule.describe(), "search": _brief(best_result),
                          "reasons": verdicts[best_fp][1]},
            "seeds": seed_results,
            "forward_updates": forward,
            "positive_after_cost_share": round(
                sum(1 for _r, res in tested.values() if res.get("trades", 0) and res["avg_net_pct"] > 0) / max(1, trials), 4
            ),
        }

    def _update_forward(self, universe: str, evaluate: Callable[..., dict[str, Any]], data_end: datetime) -> list[dict[str, Any]]:
        updates = []
        for row in self.store.lockbox_candidates():
            if row["universe"] != universe or row["status"] == "lockbox_failed" or row.get("lockbox_end") is None:
                continue
            rule = Rule(**dict(row["rule_json"]))
            forward = evaluate(rule, row["lockbox_end"], data_end + timedelta(hours=1), folds=False)
            status = judge.forward_status(forward)
            self.store.update_forward(row["fingerprint"], status=status, forward_metrics=forward, updated_at=self.now)
            updates.append({"fingerprint": row["fingerprint"], "status": status, "forward": _brief(forward)})
        return updates

    def _upsert_unless_lockboxed(self, run_id: str, rule: Rule, result: dict[str, Any], trials_bar: int,
                                 status: str, reasons: list[str]) -> None:
        existing = self.store.get_candidate(rule.fingerprint)
        if existing and existing.get("lockbox_tested_at") is not None:
            return
        self.store.upsert_candidate(self._candidate_row(run_id, rule, result, trials_bar, status=status, reasons=reasons))

    def _candidate_row(self, run_id: str, rule: Rule, result: dict[str, Any], trials_bar: int, *,
                       status: str, reasons: list[str]) -> dict[str, Any]:
        return {
            "fingerprint": rule.fingerprint,
            "universe": rule.universe,
            "rule_json": rule.as_dict(),
            "description": (f"{rule.label} | " if rule.label else "") + rule.describe(),
            "status": status,
            "status_reasons_json": reasons,
            "run_id": run_id,
            "search_metrics_json": result,
            "search_trials_bar": trials_bar,
            "lockbox_start": None,
            "lockbox_end": None,
            "lockbox_tested_at": None,
            "lockbox_metrics_json": {},
            "forward_metrics_json": {},
            "updated_at": self.now,
        }

    @staticmethod
    def _coverage_gaps(series: dict[str, list[Bar]], lockbox_start: datetime) -> list[str]:
        months = coverage_by_month(series)
        full_months = list(months.values())[1:-1] or list(months.values())
        if not full_months:
            return []
        median = statistics.median(full_months)
        first = lockbox_start.strftime("%Y-%m")
        ordered = list(months.items())
        gaps = [month for month, count in ordered[1:-1] if month >= first and count < median * GAP_MONTH_SHARE]
        # Months entirely missing inside the lockbox window are gaps too.
        cursor = datetime(lockbox_start.year, lockbox_start.month, 1, tzinfo=timezone.utc)
        last_month = ordered[-1][0]
        while cursor.strftime("%Y-%m") < last_month:
            if cursor.strftime("%Y-%m") not in months:
                gaps.append(cursor.strftime("%Y-%m"))
            cursor = (cursor + timedelta(days=32)).replace(day=1)
        return sorted(set(gaps))


def _brief(result: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "avg_net_pct", "avg_gross_pct", "win_rate", "daily_t", "positive_month_share",
            "positive_symbol_share", "folds", "max_drawdown_sum_pct")
    return {key: result.get(key) for key in keys if key in result}
