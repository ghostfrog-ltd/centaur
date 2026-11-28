"""`list_strategy_variant_evaluations(report_type=...)` must match the unfiltered call.

Paper readiness reads the newest N evaluations and keeps one report type. The
store-side filter exists only to avoid loading large non-matching raw_json; it
must apply after the newest-N window so paper-readiness evidence is unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from app.framework.storage.usage import UsageLedger

WANTED = "symbol_subset_stability_all_symbols"


def _sqlite_config(path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        usage_ledger_db_path=path,
        operations_db_backend_preference="sqlite",
        postgres_configured=False,
        database_url="",
        database_url_source="",
        provider_pricing={},
        paper_execution_enabled=False,
        live_execution_enabled=False,
        centaur_environment="paper",
        postgres_schema="",
        postgres_core_schema="core",
        postgres_paper_schema="paper",
        postgres_live_schema="live",
    )


class VariantEvaluationReportTypeFilterTests(unittest.TestCase):
    def test_filter_applies_after_newest_window(self) -> None:
        with TemporaryDirectory() as tmpdir:
            ledger = UsageLedger(config=_sqlite_config(Path(tmpdir) / "usage.sqlite3"))
            base = datetime(2026, 11, 1, tzinfo=timezone.utc)
            # Oldest -> newest: wanted(old), noise, wanted(new), noise, noise
            report_types = [WANTED, "", WANTED, "research_autopilot_step_summary", ""]
            for index, report_type in enumerate(report_types):
                raw = {"report_type": report_type} if report_type else {"blob": "x" * 50}
                ledger.record_strategy_variant_evaluation(
                    evaluation_id=f"eval-{index}",
                    variant_id="mean_reversion.snapback:p:1Hour:v1",
                    base_strategy_id="mean_reversion.snapback",
                    profile_id="p",
                    timeframe="1Hour",
                    evaluated_at=base + timedelta(hours=index),
                    raw=raw,
                )
            scope = {"base_strategy_id": "mean_reversion.snapback", "profile_id": "p", "timeframe": "1Hour"}

            for limit in (1, 2, 3, 4, 5, 50):
                unfiltered = ledger.list_strategy_variant_evaluations(**scope, limit=limit)
                expected = [
                    row["evaluation_id"]
                    for row in unfiltered
                    if row["raw_json"].get("report_type") == WANTED
                ]
                filtered = ledger.list_strategy_variant_evaluations(
                    **scope, limit=limit, report_type=WANTED
                )
                self.assertEqual([row["evaluation_id"] for row in filtered], expected, f"limit={limit}")

            # Newest-3 window holds only eval-2 as wanted; eval-0 is outside it.
            filtered = ledger.list_strategy_variant_evaluations(**scope, limit=3, report_type=WANTED)
            self.assertEqual([row["evaluation_id"] for row in filtered], ["eval-2"])
            self.assertEqual(filtered[0]["raw_json"], {"report_type": WANTED})


if __name__ == "__main__":
    unittest.main()
