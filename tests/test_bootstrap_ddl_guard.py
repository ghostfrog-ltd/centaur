"""Schema bootstrap must skip additive DDL the catalog shows is already applied.

No-op `ADD COLUMN IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` still take
ACCESS EXCLUSIVE / SHARE table locks for the whole bootstrap transaction, which
blocked heartbeat writes behind long research reads. The guard checks the
catalog first and only sends statements whose column or index is missing.
"""

from __future__ import annotations

import unittest

from app.framework.storage.usage import _CatalogGuardedBootstrapCursor


class _FakeCursor:
    """Records statements; answers catalog probes from a fixed set of objects."""

    def __init__(self, *, columns: set[tuple[str, str]], indexes: set[tuple[str, str]]) -> None:
        self.columns = columns
        self.indexes = indexes
        self.executed: list[str] = []
        self._result: tuple[int] | None = None

    def execute(self, query, vars=None):
        text = str(query)
        if "FROM pg_attribute" in text:
            table, column = vars
            self._result = (1,) if (table, column) in self.columns else None
            return None
        if "FROM pg_class idx" in text:
            index, table = vars
            self._result = (1,) if (index, table) in self.indexes else None
            return None
        self.executed.append(" ".join(text.split()))
        return None

    def fetchone(self):
        return self._result


class _Composed:
    """Stands in for psycopg2 `sql.Composed` (exposes `as_string`)."""

    def __init__(self, text: str) -> None:
        self.text = text

    def as_string(self, _context) -> str:
        return self.text


class BootstrapDdlGuardTests(unittest.TestCase):
    def _guard(self) -> tuple[_CatalogGuardedBootstrapCursor, _FakeCursor]:
        raw = _FakeCursor(
            columns={("paper_trade_orders", "canonical_instrument_id"), ('"core"."shadow_trade_proposals"', "base_signal_score")},
            indexes={("idx_market_data_latest_bars_window", "market_data_latest_bars")},
        )
        return _CatalogGuardedBootstrapCursor(raw), raw

    def test_existing_column_is_skipped_and_missing_column_runs(self) -> None:
        guard, raw = self._guard()
        guard.execute(
            """
            ALTER TABLE paper_trade_orders
            ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
            """
        )
        guard.execute("ALTER TABLE paper_trade_orders ADD COLUMN IF NOT EXISTS new_col TEXT")
        self.assertEqual(raw.executed, ["ALTER TABLE paper_trade_orders ADD COLUMN IF NOT EXISTS new_col TEXT"])
        self.assertEqual((guard.ddl_skipped, guard.ddl_executed), (1, 1))

    def test_existing_index_is_skipped_and_missing_index_runs(self) -> None:
        guard, raw = self._guard()
        guard.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_window
            ON market_data_latest_bars (source, symbol, captured_at)
            """
        )
        guard.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_new ON market_data_latest_bars (tick_id)")
        self.assertEqual(raw.executed, ["CREATE UNIQUE INDEX IF NOT EXISTS idx_new ON market_data_latest_bars (tick_id)"])
        self.assertEqual((guard.ddl_skipped, guard.ddl_executed), (1, 1))

    def test_composed_quoted_identifiers_are_resolved(self) -> None:
        guard, raw = self._guard()
        guard.execute(
            _Composed(
                'ALTER TABLE "core"."shadow_trade_proposals" ADD COLUMN IF NOT EXISTS '
                '"base_signal_score" DOUBLE PRECISION NOT NULL DEFAULT 0'
            )
        )
        self.assertEqual(raw.executed, [])
        self.assertEqual(guard.ddl_skipped, 1)

    def test_other_statements_pass_through_unchanged(self) -> None:
        guard, raw = self._guard()
        guard.execute("CREATE TABLE IF NOT EXISTS t (a INT)")
        guard.execute("UPDATE paper_trade_orders SET venue = 'alpaca' WHERE venue = ''")
        guard.execute("SET LOCAL lock_timeout = %s", ("5000ms",))
        # A matching DDL shape with bind parameters is not guarded.
        guard.execute("ALTER TABLE paper_trade_orders ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT", ())
        self.assertEqual(len(raw.executed), 4)
        self.assertEqual(guard.ddl_skipped, 0)


if __name__ == "__main__":
    unittest.main()
