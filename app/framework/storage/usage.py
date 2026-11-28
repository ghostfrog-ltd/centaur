from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic
from time import sleep
from typing import Any

from app.framework.core.instruments import default_instrument_registry
from app.framework.runtime.models import ApiUsageSummary, TickReport
from app.framework.runtime.settings import (
    DEFAULT_ENV_PATH,
    PROJECT_ROOT,
    RuntimeConfig,
    SourcePricing,
)

try:
    import psycopg2
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor
except ImportError:  # pragma: no cover
    psycopg2 = None
    sql = None
    RealDictCursor = None


_BOOTSTRAP_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?P<table>(?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)"
    r"\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(?P<column>\"[^\"]+\"|[A-Za-z_][\w$]*)\s",
    re.IGNORECASE,
)
_BOOTSTRAP_CREATE_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(?P<index>\"[^\"]+\"|[A-Za-z_][\w$]*)"
    r"\s+ON\s+(?:ONLY\s+)?(?P<table>(?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)",
    re.IGNORECASE,
)


def _bootstrap_unquote_identifier(name: str) -> str:
    """Return the catalog spelling of a single SQL identifier."""
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('""', '"')
    return name.lower()


class _CatalogGuardedBootstrapCursor:
    """Bootstrap cursor that skips additive DDL the catalog shows is already applied.

    `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes ACCESS EXCLUSIVE and
    `CREATE INDEX IF NOT EXISTS` takes SHARE on the table even when they are
    no-ops, and bootstrap holds those locks until its transaction commits. With
    long research reads in flight that made bootstrap hit its lock timeout and
    stall heartbeat writes queued behind it (2026-11-28). This proxy checks the
    catalog first (no relation locks) and only sends a statement when the column
    or index is missing, preserving IF NOT EXISTS semantics:
    - column: present on the resolved table (`to_regclass`, current search_path)
    - index: a relation with that name in the target table's schema
    Anything else, or anything it cannot resolve, is executed unchanged.
    """

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor
        self.ddl_skipped = 0
        self.ddl_executed = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def execute(self, query: Any, vars: Any = None) -> Any:
        if vars is None and self._ddl_already_applied(query):
            self.ddl_skipped += 1
            return None
        return self._cursor.execute(query, vars)

    def _ddl_already_applied(self, query: Any) -> bool:
        try:
            text = query.as_string(self._cursor) if hasattr(query, "as_string") else str(query)
        except Exception:
            return False
        column_match = _BOOTSTRAP_ADD_COLUMN_RE.match(text)
        if column_match:
            self._cursor.execute(
                """
                SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass(%s)
                  AND attname = %s
                  AND attnum > 0
                  AND NOT attisdropped
                """,
                (
                    column_match.group("table"),
                    _bootstrap_unquote_identifier(column_match.group("column")),
                ),
            )
            found = self._cursor.fetchone() is not None
            if not found:
                self.ddl_executed += 1
            return found
        index_match = _BOOTSTRAP_CREATE_INDEX_RE.match(text)
        if index_match:
            self._cursor.execute(
                """
                SELECT 1 FROM pg_class idx
                WHERE idx.relname = %s
                  AND idx.relnamespace = (
                      SELECT tbl.relnamespace FROM pg_class tbl
                      WHERE tbl.oid = to_regclass(%s)
                  )
                """,
                (
                    _bootstrap_unquote_identifier(index_match.group("index")),
                    index_match.group("table"),
                ),
            )
            found = self._cursor.fetchone() is not None
            if not found:
                self.ddl_executed += 1
            return found
        return False


class RuntimeDatabaseReadBlockedError(RuntimeError):
    """Raised when runtime DB safety bounds are exceeded before a read can finish."""

    def __init__(
        self,
        message: str,
        *,
        runtime_phase: str,
        db_operation: str,
        retry_count: int,
        elapsed_seconds: float,
        research_cycle_id: str = "",
        details: str = "",
    ) -> None:
        super().__init__(message)
        self.runtime_phase = runtime_phase
        self.db_operation = db_operation
        self.retry_count = retry_count
        self.elapsed_seconds = elapsed_seconds
        self.research_cycle_id = research_cycle_id
        self.details = details


class UsageLedger:
    """Persistence gateway for live operations, reports, and audit trails.

    PostgreSQL is the production operations store. SQLite remains available for
    explicit local/dev use, but a configured or required Postgres store must fail
    closed instead of silently rerouting live monitoring or control ticks.
    """

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        read_only: bool = False,
        skip_schema_bootstrap: bool = False,
        query_timeout_ms: int | None = None,
        lock_timeout_ms: int | None = None,
    ) -> None:
        self.config = config
        self.db_path = config.usage_ledger_db_path
        self.instrument_registry = default_instrument_registry()
        self.backend = "sqlite"
        self.backend_detail = str(self.db_path)
        self.fallback_reason: str | None = None
        self.read_only = bool(read_only)
        self.skip_schema_bootstrap = bool(skip_schema_bootstrap)
        # True only when this ledger ran schema bootstrap to commit. A skipped
        # bootstrap or a lock-timeout fallback ("verified existing schema")
        # leaves it False so long-running callers know to retry bootstrap.
        self.schema_bootstrap_completed = False
        self.query_timeout_ms = query_timeout_ms
        self.lock_timeout_ms = lock_timeout_ms
        self.bootstrap_lock_timeout_ms = max(1, int(lock_timeout_ms or 5_000))
        self._latest_runtime_db_diagnostic_fields: dict[str, Any] = {}
        self._runtime_phase_invocations: dict[tuple[str, str], int] = {}
        self._forced_one_shot_runtime_started_at = monotonic()

        if self._should_try_postgres():
            try:
                if self.skip_schema_bootstrap:
                    self._verify_postgres_startup_without_bootstrap()
                else:
                    self._ensure_postgres_schema()
                self.backend = "postgres"
                self.backend_detail = (
                    f"postgres:{self.config.database_url_source or 'configured'}"
                    f"{self._postgres_schema_detail()}"
                )
                return
            except Exception as exc:  # pragma: no cover
                if self._postgres_required():
                    raise RuntimeError(
                        self._build_postgres_required_error(exc=exc)
                    ) from exc
                self.fallback_reason = f"{type(exc).__name__}: {exc}"
        elif self._postgres_required():
            raise RuntimeError(self._build_postgres_missing_config_error())

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_sqlite_schema()
        self.schema_bootstrap_completed = True
        if self.fallback_reason:
            self.backend_detail = f"{self.db_path} | fallback={self.fallback_reason}"

    def latest_runtime_db_diagnostic(self) -> dict[str, Any]:
        return dict(self._latest_runtime_db_diagnostic_fields)

    def record_api_call(
        self,
        *,
        tick_id: str,
        requested_at: datetime,
        source: str,
        endpoint: str,
        request_count: int = 1,
        success: bool = True,
        input_units: int = 0,
        output_units: int = 0,
        estimated_cost_usd: float | None = None,
        notes: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        usage_date = requested_at.date()
        cost = self._resolve_estimated_cost(
            source=source,
            request_count=request_count,
            input_units=input_units,
            output_units=output_units,
            estimated_cost_usd=estimated_cost_usd,
        )
        payload = {
            "usage_date": usage_date.isoformat(),
            "requested_at": requested_at.isoformat(),
            "tick_id": tick_id,
            "source": source,
            "endpoint": endpoint,
            "request_count": request_count,
            "success_count": request_count if success else 0,
            "error_count": 0 if success else request_count,
            "input_units": input_units,
            "output_units": output_units,
            "estimated_cost_usd": cost,
            "notes": notes,
            "metadata_json": self._to_json(metadata or {}),
        }

        if self.backend == "postgres":
            self._record_api_call_postgres(payload)
        else:
            self._record_api_call_sqlite(payload)

        return {
            "usage_date": usage_date.isoformat(),
            "source": source,
            "endpoint": endpoint,
            "request_count": request_count,
            "success": success,
            "input_units": input_units,
            "output_units": output_units,
            "estimated_cost_usd": cost,
            "notes": notes or "",
        }

    def record_tick_run(self, report: TickReport) -> bool:
        payload = {
            "tick_id": report.tick_id,
            "started_at": report.started_at.isoformat(),
            "ended_at": report.ended_at.isoformat(),
            "status": report.status,
            "duration_seconds": report.duration_seconds,
            "step_count": len(report.step_profiles),
            "error_count": len(
                [profile for profile in report.step_profiles if profile.status != "ok"]
            ),
            "tick_api_request_count": report.tick_api_request_count,
            "tick_estimated_cost_usd": report.tick_estimated_cost_usd,
            "daily_api_request_count": report.daily_api_request_count,
            "daily_estimated_cost_usd": report.daily_estimated_cost_usd,
            "budget_status": report.budget_status,
            "operations_backend": report.operations_backend,
            "last_error": self._last_error_message(report),
            "step_profiles_json": self._to_json(self._serialize_step_profiles(report)),
            "state_snapshot_json": self._to_json(report.state_snapshot),
        }

        if self.backend == "postgres":
            self._record_tick_run_postgres(payload)
        else:
            self._record_tick_run_sqlite(payload)
        return True

    def upsert_daily_protection_state(
        self,
        *,
        session_date: date,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None = None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str = "",
    ) -> dict[str, Any]:
        if self.backend == "postgres":
            row = self._upsert_daily_protection_state_postgres(
                session_date=session_date,
                market_open_at=market_open_at,
                tick_id=tick_id,
                checked_at=checked_at,
                baseline_equity=baseline_equity,
                current_equity=current_equity,
                max_daily_drawdown_usd=max_daily_drawdown_usd,
                system_status=system_status,
                notes=notes,
            )
        else:
            row = self._upsert_daily_protection_state_sqlite(
                session_date=session_date,
                market_open_at=market_open_at,
                tick_id=tick_id,
                checked_at=checked_at,
                baseline_equity=baseline_equity,
                current_equity=current_equity,
                max_daily_drawdown_usd=max_daily_drawdown_usd,
                system_status=system_status,
                notes=notes,
            )
        return self._normalize_daily_protection_row(row)

    def increment_daily_stale_order_count(
        self,
        *,
        session_date: date,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> int:
        if count <= 0:
            row = self.get_daily_protection_state(session_date=session_date)
            return int(row.get("stale_orders_reaped_count", 0) or 0) if row else 0
        if self.backend == "postgres":
            row = self._increment_daily_stale_order_count_postgres(
                session_date=session_date,
                tick_id=tick_id,
                checked_at=checked_at,
                count=count,
            )
        else:
            row = self._increment_daily_stale_order_count_sqlite(
                session_date=session_date,
                tick_id=tick_id,
                checked_at=checked_at,
                count=count,
            )
        normalized = self._normalize_daily_protection_row(row) if row else {}
        return int(normalized.get("stale_orders_reaped_count", 0) or 0)

    def get_daily_protection_state(self, *, session_date: date) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_daily_protection_state_postgres(session_date=session_date)
        else:
            row = self._get_daily_protection_state_sqlite(session_date=session_date)
        if row is None:
            return None
        return self._normalize_daily_protection_row(row)

    def upsert_broker_daily_protection_state(
        self,
        *,
        session_date: date,
        broker_id: str,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None = None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str = "",
    ) -> dict[str, Any]:
        """Create/update a broker-specific daily drawdown protection row.

        Live readiness uses this instead of the paper-only table so each broker
        can keep an independent session baseline, protection latch, stale-order
        count, and audit note trail.
        """
        if self.backend == "postgres":
            row = self._upsert_broker_daily_protection_state_postgres(
                session_date=session_date,
                broker_id=broker_id,
                market_open_at=market_open_at,
                tick_id=tick_id,
                checked_at=checked_at,
                baseline_equity=baseline_equity,
                current_equity=current_equity,
                max_daily_drawdown_usd=max_daily_drawdown_usd,
                system_status=system_status,
                notes=notes,
            )
        else:
            row = self._upsert_broker_daily_protection_state_sqlite(
                session_date=session_date,
                broker_id=broker_id,
                market_open_at=market_open_at,
                tick_id=tick_id,
                checked_at=checked_at,
                baseline_equity=baseline_equity,
                current_equity=current_equity,
                max_daily_drawdown_usd=max_daily_drawdown_usd,
                system_status=system_status,
                notes=notes,
            )
        return self._normalize_daily_protection_row(row)

    def get_broker_daily_protection_state(
        self,
        *,
        session_date: date,
        broker_id: str,
    ) -> dict[str, Any] | None:
        """Return the broker-specific session protection row if it exists."""
        if self.backend == "postgres":
            row = self._get_broker_daily_protection_state_postgres(
                session_date=session_date,
                broker_id=broker_id,
            )
        else:
            row = self._get_broker_daily_protection_state_sqlite(
                session_date=session_date,
                broker_id=broker_id,
            )
        if row is None:
            return None
        return self._normalize_daily_protection_row(row)

    def increment_broker_daily_stale_order_count(
        self,
        *,
        session_date: date,
        broker_id: str,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> int:
        """Record broker-specific stale-order cleanup in the protection audit."""
        if count <= 0:
            row = self.get_broker_daily_protection_state(
                session_date=session_date,
                broker_id=broker_id,
            )
            return int(row.get("stale_orders_reaped_count", 0) or 0) if row else 0
        if self.backend == "postgres":
            row = self._increment_broker_daily_stale_order_count_postgres(
                session_date=session_date,
                broker_id=broker_id,
                tick_id=tick_id,
                checked_at=checked_at,
                count=count,
            )
        else:
            row = self._increment_broker_daily_stale_order_count_sqlite(
                session_date=session_date,
                broker_id=broker_id,
                tick_id=tick_id,
                checked_at=checked_at,
                count=count,
            )
        normalized = self._normalize_daily_protection_row(row) if row else {}
        return int(normalized.get("stale_orders_reaped_count", 0) or 0)

    def backfill_api_costs(self) -> dict[str, Any]:
        if self.backend == "postgres":
            return self._backfill_api_costs_postgres()
        return self._backfill_api_costs_sqlite()

    def record_latest_bars(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        source: str,
        bars_by_symbol: dict[str, dict[str, Any]],
        quote_currency: str = "USD",
        usd_to_gbp: float | None = None,
    ) -> int:
        rows = []
        for symbol, bar in bars_by_symbol.items():
            open_price = self._to_float(bar.get("o"))
            high_price = self._to_float(bar.get("h"))
            low_price = self._to_float(bar.get("l"))
            close_price = self._to_float(bar.get("c"))
            asset_class = str(bar.get("asset_class") or "").strip().lower()
            row_quote_currency = str(
                bar.get("quote_currency") or quote_currency or "USD"
            ).strip().upper()
            if not asset_class:
                source_text = str(source or "").strip().lower()
                asset_class = "crypto" if "crypto" in source_text or "/" in symbol else "equity"
            instrument = self._instrument_metadata(
                item=bar,
                symbol=str(symbol),
                asset_class=asset_class,
                source=source,
            )

            rows.append(
                {
                    "tick_id": tick_id,
                    "captured_at": captured_at.isoformat(),
                    "source": source,
                    "symbol": symbol,
                    "asset_class": asset_class,
                    "canonical_instrument_id": instrument["canonical_instrument_id"],
                    "venue": instrument["venue"],
                    "venue_symbol": instrument["venue_symbol"],
                    "bar_timestamp": bar.get("t"),
                    "quote_currency": row_quote_currency,
                    "usd_to_gbp_rate": usd_to_gbp,
                    "open_price": open_price,
                    "high_price": high_price,
                    "low_price": low_price,
                    "close_price": close_price,
                    "open_price_gbp": self._convert_to_gbp(
                        open_price,
                        quote_currency=row_quote_currency,
                        usd_to_gbp=usd_to_gbp,
                    ),
                    "high_price_gbp": self._convert_to_gbp(
                        high_price,
                        quote_currency=row_quote_currency,
                        usd_to_gbp=usd_to_gbp,
                    ),
                    "low_price_gbp": self._convert_to_gbp(
                        low_price,
                        quote_currency=row_quote_currency,
                        usd_to_gbp=usd_to_gbp,
                    ),
                    "close_price_gbp": self._convert_to_gbp(
                        close_price,
                        quote_currency=row_quote_currency,
                        usd_to_gbp=usd_to_gbp,
                    ),
                    "volume": bar.get("v"),
                    "trade_count": bar.get("n"),
                    "vwap": self._to_float(bar.get("vw")),
                    "raw_json": self._to_json(bar),
                }
            )

        if not rows:
            return 0

        if self.backend == "postgres":
            self._record_latest_bars_postgres(rows)
        else:
            self._record_latest_bars_sqlite(rows)
        return len(rows)

    def record_historical_bars(
        self,
        *,
        batch_id: str,
        captured_at: datetime,
        source: str,
        asset_class: str,
        timeframe: str,
        bars_by_symbol: dict[str, list[dict[str, Any]]],
        quote_currency: str = "USD",
        usd_to_gbp: float | None = None,
    ) -> int:
        rows = []
        for symbol, bars in bars_by_symbol.items():
            for bar in bars:
                open_price = self._to_float(bar.get("o"))
                high_price = self._to_float(bar.get("h"))
                low_price = self._to_float(bar.get("l"))
                close_price = self._to_float(bar.get("c"))
                instrument = self._instrument_metadata(
                    item=bar,
                    symbol=str(symbol),
                    asset_class=asset_class,
                    source=source,
                )
                rows.append(
                    {
                        "batch_id": batch_id,
                        "captured_at": captured_at.isoformat(),
                        "source": source,
                        "asset_class": asset_class,
                        "canonical_instrument_id": instrument["canonical_instrument_id"],
                        "venue": instrument["venue"],
                        "venue_symbol": instrument["venue_symbol"],
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "bar_timestamp": bar.get("t"),
                        "quote_currency": quote_currency,
                        "usd_to_gbp_rate": usd_to_gbp,
                        "open_price": open_price,
                        "high_price": high_price,
                        "low_price": low_price,
                        "close_price": close_price,
                        "open_price_gbp": self._convert_to_gbp(
                            open_price,
                            quote_currency=quote_currency,
                            usd_to_gbp=usd_to_gbp,
                        ),
                        "high_price_gbp": self._convert_to_gbp(
                            high_price,
                            quote_currency=quote_currency,
                            usd_to_gbp=usd_to_gbp,
                        ),
                        "low_price_gbp": self._convert_to_gbp(
                            low_price,
                            quote_currency=quote_currency,
                            usd_to_gbp=usd_to_gbp,
                        ),
                        "close_price_gbp": self._convert_to_gbp(
                            close_price,
                            quote_currency=quote_currency,
                            usd_to_gbp=usd_to_gbp,
                        ),
                        "volume": bar.get("v"),
                        "trade_count": bar.get("n"),
                        "vwap": self._to_float(bar.get("vw")),
                        "raw_json": self._to_json(bar),
                    }
                )

        if not rows:
            return 0

        if self.backend == "postgres":
            self._record_historical_bars_postgres(rows)
        else:
            self._record_historical_bars_sqlite(rows)
        return len(rows)

    def record_fx_reference_rate(self, *, rate: dict[str, Any]) -> None:
        if self.backend == "postgres":
            self._record_fx_reference_rate_postgres(rate)
        else:
            self._record_fx_reference_rate_sqlite(rate)

    def record_discovery_candidates(
        self,
        *,
        tick_id: str,
        candidates: list[dict[str, Any]],
    ) -> None:
        if self.backend == "postgres":
            self._record_discovery_candidates_postgres(
                tick_id=tick_id,
                candidates=candidates,
            )
        else:
            self._record_discovery_candidates_sqlite(
                tick_id=tick_id,
                candidates=candidates,
            )

    def enqueue_slow_enrichment_jobs(
        self,
        *,
        jobs: list[dict[str, Any]],
        max_pending_items: int,
        queued_at: datetime | None = None,
    ) -> dict[str, int]:
        if self.backend == "postgres":
            return self._enqueue_slow_enrichment_jobs_postgres(
                jobs=jobs,
                max_pending_items=max_pending_items,
                queued_at=queued_at,
            )
        return self._enqueue_slow_enrichment_jobs_sqlite(
            jobs=jobs,
            max_pending_items=max_pending_items,
            queued_at=queued_at,
        )

    def count_slow_enrichment_jobs(self, *, statuses: tuple[str, ...]) -> int:
        if self.backend == "postgres":
            return self._count_slow_enrichment_jobs_postgres(statuses=statuses)
        return self._count_slow_enrichment_jobs_sqlite(statuses=statuses)

    def claim_slow_enrichment_jobs(
        self,
        *,
        limit: int,
        claimed_at: datetime,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            return self._claim_slow_enrichment_jobs_postgres(
                limit=limit,
                claimed_at=claimed_at,
            )
        return self._claim_slow_enrichment_jobs_sqlite(
            limit=limit,
            claimed_at=claimed_at,
        )

    def complete_slow_enrichment_jobs(
        self,
        *,
        processed: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        completed_at: datetime | None = None,
    ) -> None:
        if self.backend == "postgres":
            self._complete_slow_enrichment_jobs_postgres(
                processed=processed,
                errors=errors,
                completed_at=completed_at,
            )
        else:
            self._complete_slow_enrichment_jobs_sqlite(
                processed=processed,
                errors=errors,
                completed_at=completed_at,
            )

    def repair_slow_enrichment_jobs(self, *, repaired_at: datetime) -> dict[str, int]:
        if self.backend == "postgres":
            return self._repair_slow_enrichment_jobs_postgres(repaired_at=repaired_at)
        return self._repair_slow_enrichment_jobs_sqlite(repaired_at=repaired_at)

    def record_gemini_analyses(
        self,
        *,
        tick_id: str,
        analyses: list[dict[str, Any]],
    ) -> None:
        if self.backend == "postgres":
            self._record_gemini_analyses_postgres(
                tick_id=tick_id,
                analyses=analyses,
            )
        else:
            self._record_gemini_analyses_sqlite(
                tick_id=tick_id,
                analyses=analyses,
            )

    def record_strategy_candidate_signals(
        self,
        *,
        tick_id: str,
        signals: list[dict[str, Any]],
    ) -> None:
        signals = [self._with_instrument_metadata(item) for item in signals]
        if self.backend == "postgres":
            self._record_strategy_candidate_signals_postgres(
                tick_id=tick_id,
                signals=signals,
            )
        else:
            self._record_strategy_candidate_signals_sqlite(
                tick_id=tick_id,
                signals=signals,
            )

    def get_strategy_threshold_adaptive_state(self) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_strategy_threshold_adaptive_state_postgres()
        else:
            row = self._get_strategy_threshold_adaptive_state_sqlite()
        if row is None:
            return None
        normalized = dict(row)
        if "updated_at" in normalized:
            normalized["updated_at"] = self._normalize_db_datetime_value(
                normalized["updated_at"]
            )
        if "advice_json" in normalized:
            normalized["advice_json"] = self._from_json(
                normalized["advice_json"],
                default={},
            )
        return normalized

    def record_strategy_threshold_adaptive_state(
        self,
        *,
        effective_threshold: float,
        updated_at: datetime,
        source_tick_id: str,
        reason: str,
        advice: dict[str, Any],
    ) -> None:
        row = {
            "state_id": "current",
            "effective_threshold": float(effective_threshold),
            "updated_at": updated_at.isoformat(),
            "source_tick_id": str(source_tick_id),
            "reason": str(reason),
            "advice_json": self._to_json(advice),
        }
        if self.backend == "postgres":
            self._record_strategy_threshold_adaptive_state_postgres(row=row)
        else:
            self._record_strategy_threshold_adaptive_state_sqlite(row=row)

    def record_paper_trade_orders(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        orders: list[dict[str, Any]],
        broker_id: str | None = None,
    ) -> int:
        if not orders:
            return 0

        rows = [
            self._paper_order_row(
                tick_id=tick_id,
                captured_at=captured_at,
                order=order,
                broker_id=broker_id,
            )
            for order in orders
        ]
        rows = [row for row in rows if row["order_id"]]
        if not rows:
            return 0
        if self.backend == "postgres":
            self._record_paper_trade_orders_postgres(rows=rows)
        else:
            self._record_paper_trade_orders_sqlite(rows=rows)
        return len(rows)

    def record_paper_execution_decisions(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        decisions: list[dict[str, Any]],
    ) -> int:
        """Persist paper-only runtime decision rows for approved-candidate audits."""
        if not decisions:
            return 0
        rows = [
            self._paper_execution_decision_row(
                tick_id=tick_id,
                captured_at=captured_at,
                decision=decision,
            )
            for decision in decisions
        ]
        rows = self._dedupe_paper_execution_decision_rows(rows)
        if self.backend == "postgres":
            self._record_paper_execution_decisions_postgres(rows=rows)
        else:
            self._record_paper_execution_decisions_sqlite(rows=rows)
        return len(rows)

    def paper_order_client_id_exists(
        self,
        *,
        broker_id: str,
        client_order_id: str,
    ) -> bool:
        normalized_broker_id = str(broker_id or "").strip().lower()
        normalized_client_order_id = str(client_order_id or "").strip()
        if not normalized_broker_id or not normalized_client_order_id:
            return False
        if self.backend == "postgres":
            return self._paper_order_client_id_exists_postgres(
                broker_id=normalized_broker_id,
                client_order_id=normalized_client_order_id,
            )
        return self._paper_order_client_id_exists_sqlite(
            broker_id=normalized_broker_id,
            client_order_id=normalized_client_order_id,
        )

    def record_broker_account_snapshot(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        broker_id: str,
        summary: dict[str, Any],
        raw_account: dict[str, Any],
        positions: list[dict[str, Any]] | None = None,
    ) -> None:
        row = self._broker_account_snapshot_row(
            tick_id=tick_id,
            captured_at=captured_at,
            broker_id=broker_id,
            summary=summary,
            raw_account=raw_account,
            positions=positions or [],
        )
        if self.backend == "postgres":
            self._record_broker_account_snapshots_postgres(rows=[row])
        else:
            self._record_broker_account_snapshots_sqlite(rows=[row])

    def record_execution_router_intent(
        self,
        *,
        tick_id: str,
        recorded_at: datetime,
        environment: str,
        mode: str,
        lane: str,
        action: str,
        broker_id: str,
        status: str,
        strategy_id: str = "",
        intended_order: dict[str, Any] | None = None,
    ) -> None:
        """Persist dry-run/router intents for audit without mutating brokers."""
        order_payload = intended_order or {}
        symbol = str(order_payload.get("symbol") or "").strip().upper()
        order_id = str(order_payload.get("order_id") or "").strip()
        asset_class = str(order_payload.get("asset_class") or "").strip().lower()
        if not asset_class:
            asset_class = "crypto" if "/" in symbol else "equity"
        instrument = self._instrument_metadata(
            item=order_payload,
            symbol=symbol,
            asset_class=asset_class,
            broker_id=broker_id,
        )
        row = {
            "tick_id": str(tick_id),
            "recorded_at": recorded_at.isoformat(),
            "environment": str(environment or "").strip().lower() or "paper",
            "mode": str(mode or "").strip().lower() or "paper",
            "lane": str(lane or "").strip().lower(),
            "action": str(action or "").strip().lower(),
            "broker_id": str(broker_id or "").strip().lower(),
            "status": str(status or "").strip().lower(),
            "strategy_id": str(strategy_id or ""),
            "symbol": symbol,
            "order_id": order_id,
            "canonical_instrument_id": instrument["canonical_instrument_id"],
            "venue": instrument["venue"],
            "venue_symbol": instrument["venue_symbol"],
            "intended_order_json": self._to_json(order_payload),
        }
        if self.backend == "postgres":
            self._record_execution_router_intent_postgres(row=row)
        else:
            self._record_execution_router_intent_sqlite(row=row)

    def record_shadow_trade_proposals(
        self,
        *,
        proposals: list[dict[str, Any]],
    ) -> None:
        proposals = [self._with_instrument_metadata(item) for item in proposals]
        if self.backend == "postgres":
            self._record_shadow_trade_proposals_postgres(proposals=proposals)
        else:
            self._record_shadow_trade_proposals_sqlite(proposals=proposals)

    def record_shadow_trade_outcomes(
        self,
        *,
        outcomes: list[dict[str, Any]],
    ) -> int:
        if not outcomes:
            return 0

        outcomes = [self._with_instrument_metadata(item) for item in outcomes]
        if self.backend == "postgres":
            self._record_shadow_trade_outcomes_postgres(outcomes=outcomes)
        else:
            self._record_shadow_trade_outcomes_sqlite(outcomes=outcomes)
        return len(outcomes)

    def record_strategy_fitness_snapshots(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        summaries: list[dict[str, Any]],
        environment: str = "paper",
        mode: str = "paper",
        source_environment: str = "shadow",
        broker_id: str = "alpaca_paper",
        data_provider: str = "alpaca",
        execution_provider: str = "shadow",
    ) -> int:
        if not summaries:
            return 0

        rows = []
        for item in summaries:
            row = {
                "tick_id": tick_id,
                "captured_at": captured_at.isoformat(),
                "environment": str(item.get("environment") or environment or "paper"),
                "mode": str(item.get("mode") or mode or "paper"),
                "source_environment": str(
                    item.get("source_environment") or source_environment or "shadow"
                ),
                "broker_id": str(item.get("broker_id") or broker_id or ""),
                "data_provider": str(
                    item.get("data_provider") or data_provider or "alpaca"
                ),
                "execution_provider": str(
                    item.get("execution_provider") or execution_provider or "shadow"
                ),
                "strategy_id": str(item.get("strategy_id", "")),
                "strategy_family": str(item.get("strategy_family", "")),
                "profile_id": str(item.get("profile_id", "")),
                "asset_class": str(item.get("asset_class", "")),
                "checkpoint_code": str(item.get("checkpoint_code", "")),
                "lookback_days": int(item.get("lookback_days", 0) or 0),
                "fitness_rank": int(item.get("fitness_rank", 0) or 0),
                "evaluated_proposals": int(item.get("evaluated_proposals", 0) or 0),
                "checkpoints_evaluated": int(item.get("checkpoints_evaluated", 0) or 0),
                "win_count": int(item.get("win_count", 0) or 0),
                "loss_count": int(item.get("loss_count", 0) or 0),
                "target_hit_count": int(item.get("target_hit_count", 0) or 0),
                "stop_hit_count": int(item.get("stop_hit_count", 0) or 0),
                "time_exit_count": int(item.get("time_exit_count", 0) or 0),
                "ambiguous_count": int(item.get("ambiguous_count", 0) or 0),
                "win_rate": float(item.get("win_rate", 0) or 0),
                "loss_rate": float(item.get("loss_rate", 0) or 0),
                "target_hit_rate": float(item.get("target_hit_rate", 0) or 0),
                "stop_hit_rate": float(item.get("stop_hit_rate", 0) or 0),
                "time_exit_rate": float(item.get("time_exit_rate", 0) or 0),
                "ambiguous_rate": float(item.get("ambiguous_rate", 0) or 0),
                "avg_fitness_score": float(item.get("avg_fitness_score", 0) or 0),
                "avg_realized_return_pct": float(
                    item.get("avg_realized_return_pct", 0) or 0
                ),
                "avg_max_favorable_excursion_pct": float(
                    item.get("avg_max_favorable_excursion_pct", 0) or 0
                ),
                "avg_max_adverse_excursion_pct": float(
                    item.get("avg_max_adverse_excursion_pct", 0) or 0
                ),
                "avg_signal_score": float(item.get("avg_signal_score", 0) or 0),
                "avg_signal_confidence": float(
                    item.get("avg_signal_confidence", 0) or 0
                ),
                "avg_discovery_score": float(item.get("avg_discovery_score", 0) or 0),
                "sample_weight": float(item.get("sample_weight", 0) or 0),
                "composite_fitness_score": float(
                    item.get("composite_fitness_score", 0) or 0
                ),
                "first_proposed_at": item.get("first_proposed_at"),
                "last_evaluated_at": item.get("last_evaluated_at"),
                "raw_json": self._to_json(item),
            }
            rows.append(row)

        if self.backend == "postgres":
            self._record_strategy_fitness_snapshots_postgres(rows)
        else:
            self._record_strategy_fitness_snapshots_sqlite(rows)
        return len(rows)

    def list_recent_shadow_proposal_keys(
        self,
        *,
        since: datetime,
    ) -> set[tuple[str, str, str]]:
        if self.backend == "postgres":
            rows = self._list_recent_shadow_proposal_keys_postgres(since=since)
        else:
            rows = self._list_recent_shadow_proposal_keys_sqlite(since=since)
        return {
            (
                str(row["strategy_id"]),
                str(row["source"]),
                str(row["symbol"]).upper(),
            )
            for row in rows
            if row.get("strategy_id") and row.get("source") and row.get("symbol")
        }

    def list_due_shadow_trade_outcomes(
        self,
        *,
        as_of: datetime,
        limit: int = 250,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_due_shadow_trade_outcomes_postgres(
                as_of=as_of,
                limit=limit,
            )
        else:
            rows = self._list_due_shadow_trade_outcomes_sqlite(
                as_of=as_of,
                limit=limit,
            )

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("proposed_at", "due_at", "evaluated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_strategy_fitness_rows(
        self,
        *,
        as_of: datetime,
        lookback_days: int = 0,
        source_environments: tuple[str, ...] = tuple(),
        execution_providers: tuple[str, ...] = tuple(),
        strategy_ids: tuple[str, ...] = tuple(),
        profile_ids: tuple[str, ...] = tuple(),
        note_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """Return raw aggregate rows that feed strategy-fitness scoring.

        The SQL implementations below join watch-only shadow proposals to their
        evaluated outcomes and group by strategy, asset class, and checkpoint
        window. `app.framework.engine.fitness_engine` applies sample thresholds,
        composite scoring, ranking, and allocation decisions after this layer.
        """
        if self.backend == "postgres":
            rows = self._list_strategy_fitness_rows_postgres(
                as_of=as_of,
                lookback_days=lookback_days,
                source_environments=source_environments,
                execution_providers=execution_providers,
                strategy_ids=strategy_ids,
                profile_ids=profile_ids,
                note_prefix=note_prefix,
            )
        else:
            rows = self._list_strategy_fitness_rows_sqlite(
                as_of=as_of,
                lookback_days=lookback_days,
                source_environments=source_environments,
                execution_providers=execution_providers,
                strategy_ids=strategy_ids,
                profile_ids=profile_ids,
                note_prefix=note_prefix,
            )

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("first_proposed_at", "last_evaluated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            normalized_rows.append(normalized)
        return normalized_rows

    def list_strategy_fitness_evidence_mix(
        self,
        *,
        as_of: datetime,
        lookback_days: int = 0,
        source_environments: tuple[str, ...] = tuple(),
        execution_providers: tuple[str, ...] = tuple(),
        strategy_ids: tuple[str, ...] = tuple(),
        profile_ids: tuple[str, ...] = tuple(),
    ) -> dict[str, Any]:
        if self.backend == "postgres":
            rows = self._list_strategy_fitness_evidence_mix_postgres(
                as_of=as_of,
                lookback_days=lookback_days,
                source_environments=source_environments,
                execution_providers=execution_providers,
                strategy_ids=strategy_ids,
                profile_ids=profile_ids,
            )
        else:
            rows = self._list_strategy_fitness_evidence_mix_sqlite(
                as_of=as_of,
                lookback_days=lookback_days,
                source_environments=source_environments,
                execution_providers=execution_providers,
                strategy_ids=strategy_ids,
                profile_ids=profile_ids,
            )
        normalized_rows = [dict(row) for row in rows]
        environment_counts: dict[str, int] = {"live": 0, "paper": 0}
        source_environment_counts: dict[str, int] = {"backtest": 0}
        execution_provider_counts: dict[str, int] = {"simulator": 0}
        for row in normalized_rows:
            environment = str(row.get("environment", "") or "").strip().lower()
            source_environment = str(row.get("source_environment", "") or "").strip().lower()
            execution_provider = str(row.get("execution_provider", "") or "").strip().lower()
            count = int(row.get("evaluated_proposals", 0) or 0)
            if environment:
                environment_counts[environment] = environment_counts.get(environment, 0) + count
            if source_environment:
                source_environment_counts[source_environment] = (
                    source_environment_counts.get(source_environment, 0) + count
                )
            if execution_provider:
                execution_provider_counts[execution_provider] = (
                    execution_provider_counts.get(execution_provider, 0) + count
                )
        return {
            "rows": normalized_rows,
            "live_evidence_count": int(environment_counts.get("live", 0) or 0),
            "paper_evidence_count": int(environment_counts.get("paper", 0) or 0),
            "backtest_evidence_count": int(source_environment_counts.get("backtest", 0) or 0),
            "simulator_evidence_count": int(execution_provider_counts.get("simulator", 0) or 0),
        }

    def get_tick_run(self, *, tick_id: str) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_tick_run_postgres(tick_id=tick_id)
        else:
            row = self._get_tick_run_sqlite(tick_id=tick_id)
        if row is None:
            return None
        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        if "state_snapshot_json" in normalized:
            normalized["state_snapshot_json"] = self._from_json(
                normalized["state_snapshot_json"],
                default={},
            )
        if "step_profiles_json" in normalized:
            normalized["step_profiles_json"] = self._from_json(
                normalized["step_profiles_json"],
                default=[],
            )
        return normalized

    def list_shadow_trade_proposals_by_note_prefix(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_shadow_trade_proposals_by_note_prefix_postgres(note_prefix=note_prefix)
        else:
            rows = self._list_shadow_trade_proposals_by_note_prefix_sqlite(note_prefix=note_prefix)
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "proposed_at" in normalized:
                normalized["proposed_at"] = self._normalize_db_datetime_value(normalized["proposed_at"])
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_shadow_trade_outcomes_by_note_prefix(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_shadow_trade_outcomes_by_note_prefix_postgres(note_prefix=note_prefix)
        else:
            rows = self._list_shadow_trade_outcomes_by_note_prefix_sqlite(note_prefix=note_prefix)
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("proposed_at", "due_at", "evaluated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_shadow_trade_outcomes_for_strategy(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        since: datetime,
        holding_window_minutes: int | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit or 1000), 5000))
        if self.backend == "postgres":
            rows = self._list_shadow_trade_outcomes_for_strategy_postgres(
                strategy_id=strategy_id,
                profile_id=profile_id,
                since=since,
                holding_window_minutes=holding_window_minutes,
                limit=bounded_limit,
            )
        else:
            rows = self._list_shadow_trade_outcomes_for_strategy_sqlite(
                strategy_id=strategy_id,
                profile_id=profile_id,
                since=since,
                holding_window_minutes=holding_window_minutes,
                limit=bounded_limit,
            )
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("proposed_at", "due_at", "evaluated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            for key in ("raw_json", "proposal_raw_json"):
                if key in normalized:
                    normalized[key] = self._from_json(normalized[key], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_shadow_proposal_events(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_shadow_proposal_events_postgres(
                start_at=start_at,
                end_at=end_at,
            )
        else:
            rows = self._list_shadow_proposal_events_sqlite(
                start_at=start_at,
                end_at=end_at,
            )

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "proposed_at" in normalized:
                normalized["proposed_at"] = self._normalize_db_datetime_value(
                    normalized["proposed_at"]
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def get_market_bars_for_window(
        self,
        *,
        source: str,
        symbol: str,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for timeframe in self._preferred_historical_timeframes(
            start_at=start_at,
            end_at=end_at,
        ):
            if self.backend == "postgres":
                rows = self._get_historical_bars_for_window_postgres(
                    source=source,
                    symbol=symbol,
                    timeframe=timeframe,
                    start_at=start_at,
                    end_at=end_at,
                )
            else:
                rows = self._get_historical_bars_for_window_sqlite(
                    source=source,
                    symbol=symbol,
                    timeframe=timeframe,
                    start_at=start_at,
                    end_at=end_at,
                )
            if rows:
                break

        if not rows:
            if self.backend == "postgres":
                rows = self._get_market_bars_for_window_postgres(
                    source=source,
                    symbol=symbol,
                    start_at=start_at,
                    end_at=end_at,
                )
            else:
                rows = self._get_market_bars_for_window_sqlite(
                    source=source,
                    symbol=symbol,
                    start_at=start_at,
                    end_at=end_at,
                )

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("captured_at", "bar_timestamp"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            normalized_rows.append(normalized)
        return normalized_rows

    def get_latest_fx_reference(self, *, source: str) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_latest_fx_reference_postgres(source=source)
        else:
            row = self._get_latest_fx_reference_sqlite(source=source)

        if row is None:
            return None

        normalized = dict(row)
        provider_date = normalized.get("provider_date")
        if hasattr(provider_date, "isoformat"):
            normalized["provider_date"] = provider_date.isoformat()

        fetched_at = normalized.get("fetched_at")
        if isinstance(fetched_at, str):
            normalized["fetched_at"] = datetime.fromisoformat(fetched_at)
        return normalized

    def get_latest_bars_for_tick(
        self,
        *,
        tick_id: str,
        sources: list[str],
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            return self._get_latest_bars_for_tick_postgres(
                tick_id=tick_id,
                sources=sources,
            )
        return self._get_latest_bars_for_tick_sqlite(tick_id=tick_id, sources=sources)

    def list_historical_bars(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: list[str] | None = None,
        limit: int | None = None,
        per_symbol_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_historical_bars_postgres(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols or [],
                limit=limit,
                per_symbol_limit=per_symbol_limit,
            )
        else:
            rows = self._list_historical_bars_sqlite(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols or [],
                limit=limit,
                per_symbol_limit=per_symbol_limit,
            )

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "bar_timestamp" in normalized:
                normalized["bar_timestamp"] = self._normalize_db_datetime_value(
                    normalized["bar_timestamp"]
                )
            if "captured_at" in normalized:
                normalized["captured_at"] = self._normalize_db_datetime_value(
                    normalized["captured_at"]
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def summarize_historical_bars(
        self,
        *,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        if self.backend == "postgres":
            return self._summarize_historical_bars_postgres(
                as_of=as_of or datetime.now().astimezone()
            )
        return self._summarize_historical_bars_sqlite(
            as_of=as_of or datetime.now().astimezone()
        )

    def summarize_historical_bar_coverage(
        self,
        *,
        asset_class: str | None = None,
        symbols: list[str] | None = None,
        timeframes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._summarize_historical_bar_coverage_postgres(
                asset_class=asset_class,
                symbols=symbols or [],
                timeframes=timeframes or [],
            )
        else:
            rows = self._summarize_historical_bar_coverage_sqlite(
                asset_class=asset_class,
                symbols=symbols or [],
                timeframes=timeframes or [],
            )
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("earliest_bar_timestamp", "latest_bar_timestamp"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            normalized["sources"] = [str(item) for item in list(normalized.get("sources", []) or []) if str(item or "").strip()]
            normalized["venues"] = [str(item) for item in list(normalized.get("venues", []) or []) if str(item or "").strip()]
            normalized_rows.append(normalized)
        return normalized_rows

    def summarize_historical_bars_range(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: list[str] | None = None,
    ) -> dict[str, Any]:
        if self.backend == "postgres":
            row = self._summarize_historical_bars_range_postgres(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols or [],
            )
        else:
            row = self._summarize_historical_bars_range_sqlite(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols or [],
            )
        normalized = dict(row or {})
        for key in ("earliest_bar_timestamp", "latest_bar_timestamp"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        normalized.setdefault("matching_rows", 0)
        normalized.setdefault("distinct_timestamps", 0)
        return normalized

    def get_previous_bars(
        self,
        *,
        tick_id: str,
        symbol_keys: list[tuple[str, str]],
        current_rows: list[dict[str, Any]] | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        if self.backend == "postgres":
            return self._get_previous_bars_postgres(
                tick_id=tick_id,
                symbol_keys=symbol_keys,
                current_rows=current_rows or [],
            )
        return self._get_previous_bars_sqlite(
            tick_id=tick_id,
            symbol_keys=symbol_keys,
            current_rows=current_rows or [],
        )

    def list_daily_usage(self, *, usage_date: date) -> list[ApiUsageSummary]:
        if self.backend == "postgres":
            rows = self._list_daily_usage_postgres(usage_date=usage_date)
        else:
            rows = self._list_daily_usage_sqlite(usage_date=usage_date)
        return [self._row_to_summary(row) for row in rows]

    def list_tick_usage(self, *, tick_id: str, usage_date: date) -> list[ApiUsageSummary]:
        if self.backend == "postgres":
            rows = self._list_tick_usage_postgres(tick_id=tick_id, usage_date=usage_date)
        else:
            rows = self._list_tick_usage_sqlite(tick_id=tick_id, usage_date=usage_date)
        return [self._row_to_summary(row) for row in rows]

    def get_latest_tick_run(self) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_latest_tick_run_postgres()
        else:
            row = self._get_latest_tick_run_sqlite()
        if row is None:
            return None

        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        for key in ("step_profiles_json", "state_snapshot_json"):
            if key in normalized:
                normalized[key] = self._from_json(normalized[key], default={})
        return normalized

    def get_first_tick_run(self) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_first_tick_run_postgres()
        else:
            row = self._get_first_tick_run_sqlite()
        if row is None:
            return None

        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        for key in ("step_profiles_json", "state_snapshot_json"):
            if key in normalized:
                normalized[key] = self._from_json(normalized[key], default={})
        return normalized

    def get_first_account_tick_run(self) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_first_account_tick_run_postgres()
        else:
            row = self._get_first_account_tick_run_sqlite()
        if row is None:
            return None

        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        for key in ("step_profiles_json", "state_snapshot_json"):
            if key in normalized:
                normalized[key] = self._from_json(normalized[key], default={})
        return normalized

    def get_latest_tick_run_before(self, *, started_before: datetime) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_latest_tick_run_before_postgres(started_before=started_before)
        else:
            row = self._get_latest_tick_run_before_sqlite(started_before=started_before)
        if row is None:
            return None

        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        for key in ("step_profiles_json", "state_snapshot_json"):
            if key in normalized:
                normalized[key] = self._from_json(normalized[key], default={})
        return normalized

    def get_tick_run(self, *, tick_id: str) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_tick_run_postgres(tick_id=tick_id)
        else:
            row = self._get_tick_run_sqlite(tick_id=tick_id)
        if row is None:
            return None

        normalized = dict(row)
        for key in ("started_at", "ended_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        for key in ("step_profiles_json", "state_snapshot_json"):
            if key in normalized:
                normalized[key] = self._from_json(normalized[key], default={})
        return normalized

    def _normalize_daily_protection_row(self, row: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(row)
        session_date = normalized.get("session_date")
        if hasattr(session_date, "isoformat"):
            normalized["session_date"] = session_date.isoformat()
        for key in (
            "market_open_at",
            "first_checked_at",
            "last_checked_at",
            "protection_triggered_at",
        ):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        return normalized

    def list_recent_paper_trade_orders(self, *, limit: int = 5) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_paper_trade_orders_postgres(limit=limit)
        else:
            rows = self._list_recent_paper_trade_orders_sqlite(limit=limit)
        return self._normalize_trade_order_rows(rows)

    def list_recent_paper_execution_decisions(
        self,
        *,
        strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        exact_variant_id: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_paper_execution_decisions_postgres(
                strategy_id=strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                exact_variant_id=exact_variant_id,
                limit=limit,
            )
        else:
            rows = self._list_recent_paper_execution_decisions_sqlite(
                strategy_id=strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                exact_variant_id=exact_variant_id,
                limit=limit,
            )
        return self._normalize_paper_execution_decision_rows(rows)

    def list_recent_execution_lane_trade_orders(
        self,
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_execution_lane_trade_orders_postgres(limit=limit)
        else:
            rows = self._list_recent_paper_trade_orders_sqlite(limit=limit)
        return self._normalize_trade_order_rows(rows)

    def _normalize_trade_order_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("captured_at", "submitted_at", "updated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def _normalize_paper_execution_decision_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "decision_at" in normalized:
                normalized["decision_at"] = self._normalize_db_datetime_value(
                    normalized["decision_at"]
                )
            for key in ("signal_seen", "proposal_created"):
                if key in normalized:
                    normalized[key] = bool(normalized[key])
            if "metadata_json" in normalized:
                normalized["metadata_json"] = self._from_json(
                    normalized["metadata_json"],
                    default={},
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def get_latest_strategy_fitness_summary(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        normalized_strategy_id = str(strategy_id or "").strip()
        normalized_profile_id = str(profile_id or "").strip()
        if not normalized_strategy_id or not normalized_profile_id:
            return None
        if self.backend == "postgres":
            row = self._get_latest_strategy_fitness_summary_postgres(
                strategy_id=normalized_strategy_id,
                profile_id=normalized_profile_id,
            )
        else:
            row = self._get_latest_strategy_fitness_summary_sqlite(
                strategy_id=normalized_strategy_id,
                profile_id=normalized_profile_id,
            )
        if row is None:
            return None
        normalized = dict(row)
        for key in ("captured_at", "first_proposed_at", "last_evaluated_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        if "raw_json" in normalized:
            normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
        return normalized

    def list_strategy_promotions(self) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_strategy_promotions_postgres()
        else:
            rows = self._list_strategy_promotions_sqlite()
        return self._normalize_strategy_promotion_rows(rows)

    def get_strategy_promotion(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        normalized_strategy_id = str(strategy_id or "").strip()
        normalized_profile_id = str(profile_id or "").strip()
        if not normalized_strategy_id or not normalized_profile_id:
            return None
        if self.backend == "postgres":
            row = self._get_strategy_promotion_postgres(
                strategy_id=normalized_strategy_id,
                profile_id=normalized_profile_id,
            )
        else:
            row = self._get_strategy_promotion_sqlite(
                strategy_id=normalized_strategy_id,
                profile_id=normalized_profile_id,
            )
        if row is None:
            return None
        return self._normalize_strategy_promotion_rows([row])[0]

    def record_strategy_promotion_evaluation(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        stage: str,
        research_only_profile: bool,
        recommendation: str,
        blocker_reasons: list[str],
        replay_summary: dict[str, Any],
        paper_sim_summary: dict[str, Any],
        data_integrity: dict[str, Any],
    ) -> None:
        current = self.get_strategy_promotion(strategy_id=strategy_id, profile_id=profile_id) or {}
        row = {
            "strategy_id": str(strategy_id),
            "profile_id": str(profile_id),
            "stage": str(stage),
            "research_only_profile": 1 if research_only_profile else 0,
            "paper_execution_profile": 1 if bool(current.get("paper_execution_profile")) else 0,
            "paper_approved": 1 if bool(current.get("paper_approved")) else 0,
            "live_approved": 1 if bool(current.get("live_approved")) else 0,
            "rejected": 1 if str(stage) == "rejected" or bool(current.get("rejected")) else 0,
            "max_paper_notional_usd": float(current.get("max_paper_notional_usd", 0.0) or 0.0),
            "max_open_trades": int(current.get("max_open_trades", 0) or 0),
            "cooldown_minutes": int(current.get("cooldown_minutes", 0) or 0),
            "recommendation": str(recommendation),
            "rejection_reason": str(current.get("rejection_reason", "") or ""),
            "blocker_reasons_json": self._to_json(blocker_reasons),
            "replay_summary_json": self._to_json(replay_summary),
            "paper_sim_summary_json": self._to_json(paper_sim_summary),
            "data_integrity_json": self._to_json(data_integrity),
            "updated_at": datetime.now().astimezone().isoformat(),
            "approved_at": current.get("approved_at").isoformat()
            if isinstance(current.get("approved_at"), datetime)
            else current.get("approved_at"),
            "rejected_at": current.get("rejected_at").isoformat()
            if isinstance(current.get("rejected_at"), datetime)
            else current.get("rejected_at"),
        }
        self._upsert_strategy_promotion(row=row)

    def approve_strategy_for_paper(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        research_only_profile: bool,
        max_paper_notional_usd: float,
        max_open_trades: int,
        cooldown_minutes: int,
        recommendation: str,
        blocker_reasons: list[str],
        exact_variant_approval: dict[str, Any] | None = None,
    ) -> None:
        current = self.get_strategy_promotion(strategy_id=strategy_id, profile_id=profile_id) or {}
        data_integrity = dict(current.get("data_integrity_json", {}) or {})
        if exact_variant_approval:
            data_integrity["manual_promotion_approval"] = dict(exact_variant_approval)
        row = {
            "strategy_id": str(strategy_id),
            "profile_id": str(profile_id),
            "stage": "paper_approved",
            "research_only_profile": 1 if research_only_profile else 0,
            "paper_execution_profile": 1,
            "paper_approved": 1,
            "live_approved": 1 if bool(current.get("live_approved")) else 0,
            "rejected": 0,
            "max_paper_notional_usd": float(max_paper_notional_usd),
            "max_open_trades": int(max_open_trades),
            "cooldown_minutes": int(cooldown_minutes),
            "recommendation": str(recommendation),
            "rejection_reason": "",
            "blocker_reasons_json": self._to_json(blocker_reasons),
            "replay_summary_json": self._to_json(current.get("replay_summary_json", {})),
            "paper_sim_summary_json": self._to_json(current.get("paper_sim_summary_json", {})),
            "data_integrity_json": self._to_json(data_integrity),
            "updated_at": datetime.now().astimezone().isoformat(),
            "approved_at": datetime.now().astimezone().isoformat(),
            "rejected_at": None,
        }
        self._upsert_strategy_promotion(row=row)

    def reject_strategy_promotion(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        research_only_profile: bool,
        reason: str,
    ) -> None:
        current = self.get_strategy_promotion(strategy_id=strategy_id, profile_id=profile_id) or {}
        row = {
            "strategy_id": str(strategy_id),
            "profile_id": str(profile_id),
            "stage": "rejected",
            "research_only_profile": 1 if research_only_profile else 0,
            "paper_execution_profile": 1 if bool(current.get("paper_execution_profile")) else 0,
            "paper_approved": 0,
            "live_approved": 0,
            "rejected": 1,
            "max_paper_notional_usd": float(current.get("max_paper_notional_usd", 0.0) or 0.0),
            "max_open_trades": int(current.get("max_open_trades", 0) or 0),
            "cooldown_minutes": int(current.get("cooldown_minutes", 0) or 0),
            "recommendation": "manually_rejected",
            "rejection_reason": str(reason),
            "blocker_reasons_json": self._to_json([str(reason)]),
            "replay_summary_json": self._to_json(current.get("replay_summary_json", {})),
            "paper_sim_summary_json": self._to_json(current.get("paper_sim_summary_json", {})),
            "data_integrity_json": self._to_json(current.get("data_integrity_json", {})),
            "updated_at": datetime.now().astimezone().isoformat(),
            "approved_at": current.get("approved_at").isoformat()
            if isinstance(current.get("approved_at"), datetime)
            else current.get("approved_at"),
            "rejected_at": datetime.now().astimezone().isoformat(),
        }
        self._upsert_strategy_promotion(row=row)

    def _normalize_strategy_promotion_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("updated_at", "approved_at", "rejected_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            for key in (
                "replay_summary_json",
                "paper_sim_summary_json",
                "data_integrity_json",
            ):
                if key in normalized:
                    normalized[key] = self._from_json(normalized[key], default={})
            if "blocker_reasons_json" in normalized:
                normalized["blocker_reasons_json"] = self._from_json(
                    normalized["blocker_reasons_json"],
                    default=[],
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def _upsert_strategy_promotion(self, *, row: dict[str, Any]) -> None:
        if self.backend == "postgres":
            self._upsert_strategy_promotion_postgres(row=row)
        else:
            self._upsert_strategy_promotion_sqlite(row=row)

    def record_research_cycle_decisions(
        self,
        *,
        decisions: list[dict[str, Any]],
    ) -> int:
        if not decisions:
            return 0
        rows = [
            {
                "cycle_id": str(item.get("cycle_id", "")),
                "created_at": (
                    item.get("created_at").isoformat()
                    if isinstance(item.get("created_at"), datetime)
                    else str(item.get("created_at", ""))
                ),
                "strategy_id": str(item.get("strategy_id", "")),
                "profile_id": str(item.get("profile_id", "")),
                "asset_class": str(item.get("asset_class", "")),
                "symbol_universe_json": self._to_json(item.get("symbol_universe", [])),
                "timeframe": str(item.get("timeframe", "")),
                "replay_window_start": (
                    item.get("replay_window_start").isoformat()
                    if isinstance(item.get("replay_window_start"), datetime)
                    else str(item.get("replay_window_start", ""))
                ),
                "replay_window_end": (
                    item.get("replay_window_end").isoformat()
                    if isinstance(item.get("replay_window_end"), datetime)
                    else str(item.get("replay_window_end", ""))
                ),
                "windows_tested_count": int(item.get("windows_tested_count", 0) or 0),
                "candidates_evaluated": int(item.get("candidates_evaluated", 0) or 0),
                "signals_generated": int(item.get("signals_generated", 0) or 0),
                "proposals_created": int(item.get("proposals_created", 0) or 0),
                "outcomes_recorded": int(item.get("outcomes_recorded", 0) or 0),
                "gross_return_summary_json": self._to_json(
                    item.get("gross_return_summary", {})
                ),
                "estimated_cost_assumptions_json": self._to_json(
                    item.get("estimated_cost_assumptions", {})
                ),
                "net_return_summary_json": self._to_json(item.get("net_return_summary", {})),
                "win_rate_summary_json": self._to_json(item.get("win_rate_summary", {})),
                "sample_size_status": str(item.get("sample_size_status", "")),
                "data_integrity_status": str(item.get("data_integrity_status", "")),
                "recommendation": str(item.get("recommendation", "")),
                "blocker_reasons_json": self._to_json(item.get("blocker_reasons", [])),
                "source_environment": str(item.get("source_environment", "backtest")),
                "execution_provider": str(item.get("execution_provider", "simulator")),
                "windows_used_json": self._to_json(item.get("windows_used", [])),
                "timeframes_used_json": self._to_json(item.get("timeframes_used", [])),
                "timeframes_skipped_json": self._to_json(item.get("timeframes_skipped", [])),
                "paper_fitness_includes_backtest": 1
                if bool(item.get("paper_fitness_includes_backtest"))
                else 0,
                "live_fitness_includes_backtest": 1
                if bool(item.get("live_fitness_includes_backtest"))
                else 0,
                "raw_json": self._to_json(item),
            }
            for item in decisions
        ]
        if self.backend == "postgres":
            self._record_research_cycle_decisions_postgres(rows=rows)
        else:
            self._record_research_cycle_decisions_sqlite(rows=rows)
        return len(rows)

    def list_research_cycle_decisions(
        self,
        *,
        cycle_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_research_cycle_decisions_postgres(
                cycle_id=str(cycle_id or "").strip(),
                limit=limit,
            )
        else:
            rows = self._list_research_cycle_decisions_sqlite(
                cycle_id=str(cycle_id or "").strip(),
                limit=limit,
            )
        return self._normalize_research_cycle_decision_rows(rows)

    def list_latest_research_cycle_decisions(self) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_latest_research_cycle_decisions_postgres()
        else:
            rows = self._list_latest_research_cycle_decisions_sqlite()
        return self._normalize_research_cycle_decision_rows(rows)

    def ensure_strategy_variant_definition(
        self,
        *,
        variant_id: str,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        params: dict[str, Any],
        created_at: datetime,
        created_by: str,
        generation_reason: str,
        parent_variant_id: str = "",
        enabled: bool = False,
        evaluation_status: str = "pending",
        latest_evaluation_at: datetime | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        row = {
            "variant_id": str(variant_id or "").strip(),
            "base_strategy_id": str(base_strategy_id or "").strip(),
            "profile_id": str(profile_id or "").strip(),
            "timeframe": str(timeframe or "").strip(),
            "params_hash": self._stable_json_hash(params),
            "params_json": self._to_json(params),
            "created_at": created_at,
            "created_by": str(created_by or "").strip(),
            "generation_reason": str(generation_reason or "").strip(),
            "parent_variant_id": str(parent_variant_id or "").strip(),
            "enabled": 1 if enabled else 0,
            "evaluation_status": str(evaluation_status or "pending").strip(),
            "latest_evaluation_at": latest_evaluation_at,
            "notes": str(notes or ""),
        }
        if self.backend == "postgres":
            stored = self._ensure_strategy_variant_definition_postgres(row=row)
        else:
            stored = self._ensure_strategy_variant_definition_sqlite(row=row)
        return self._deserialize_strategy_variant_definition_row(stored)

    def update_strategy_variant_definition_status(
        self,
        *,
        variant_id: str,
        evaluation_status: str,
        latest_evaluation_at: datetime | None = None,
        notes: str | None = None,
    ) -> None:
        row = {
            "variant_id": str(variant_id or "").strip(),
            "evaluation_status": str(evaluation_status or "").strip() or "pending",
            "latest_evaluation_at": latest_evaluation_at,
            "notes": notes,
        }
        if not row["variant_id"]:
            return
        if self.backend == "postgres":
            self._update_strategy_variant_definition_status_postgres(row=row)
        else:
            self._update_strategy_variant_definition_status_sqlite(row=row)

    def set_strategy_variant_enabled(
        self,
        *,
        variant_id: str,
        enabled: bool,
    ) -> None:
        normalized_variant_id = str(variant_id or "").strip()
        if not normalized_variant_id:
            return
        if self.backend == "postgres":
            self._set_strategy_variant_enabled_postgres(
                variant_id=normalized_variant_id,
                enabled=enabled,
            )
        else:
            self._set_strategy_variant_enabled_sqlite(
                variant_id=normalized_variant_id,
                enabled=enabled,
            )

    def enable_only_strategy_variant(
        self,
        *,
        variant_id: str,
    ) -> None:
        normalized_variant_id = str(variant_id or "").strip()
        if not normalized_variant_id:
            return
        if self.backend == "postgres":
            self._enable_only_strategy_variant_postgres(variant_id=normalized_variant_id)
        else:
            self._enable_only_strategy_variant_sqlite(variant_id=normalized_variant_id)

    def list_strategy_variant_definitions(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_strategy_variant_definitions_postgres(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        else:
            rows = self._list_strategy_variant_definitions_sqlite(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        return [self._deserialize_strategy_variant_definition_row(dict(row)) for row in rows]

    def record_strategy_variant_evaluation(self, **kwargs: Any) -> dict[str, Any]:
        evaluated_at = kwargs.get("evaluated_at")
        row = {
            "evaluation_id": str(kwargs.get("evaluation_id", "") or "").strip(),
            "variant_id": str(kwargs.get("variant_id", "") or "").strip(),
            "base_strategy_id": str(kwargs.get("base_strategy_id", "") or "").strip(),
            "profile_id": str(kwargs.get("profile_id", "") or "").strip(),
            "timeframe": str(kwargs.get("timeframe", "") or "").strip(),
            "replay_id": str(kwargs.get("replay_id", "") or "").strip(),
            "cycle_id": str(kwargs.get("cycle_id", "") or "").strip(),
            "dataset_id": str(kwargs.get("dataset_id", "") or "").strip(),
            "asset_class": str(kwargs.get("asset_class", "") or "").strip(),
            "symbols_tested_json": self._to_json(kwargs.get("symbols_tested", [])),
            "sample_size": int(kwargs.get("sample_size", 0) or 0),
            "gross_return": float(kwargs.get("gross_return", 0.0) or 0.0),
            "net_return_after_costs": float(kwargs.get("net_return_after_costs", 0.0) or 0.0),
            "fees_cost": float(kwargs.get("fees_cost", 0.0) or 0.0),
            "spread_cost": float(kwargs.get("spread_cost", 0.0) or 0.0),
            "slippage_cost": float(kwargs.get("slippage_cost", 0.0) or 0.0),
            "win_rate": float(kwargs.get("win_rate", 0.0) or 0.0),
            "drawdown": kwargs.get("drawdown"),
            "baseline_variant_id": str(kwargs.get("baseline_variant_id", "") or "").strip(),
            "baseline_strategy_key": str(kwargs.get("baseline_strategy_key", "") or "").strip(),
            "baseline_net_return_after_costs": float(
                kwargs.get("baseline_net_return_after_costs", 0.0) or 0.0
            ),
            "baseline_win_rate": float(kwargs.get("baseline_win_rate", 0.0) or 0.0),
            "beats_baseline": 1 if kwargs.get("beats_baseline") else 0,
            "beats_thresholds": 1 if kwargs.get("beats_thresholds") else 0,
            "recommended_status": str(kwargs.get("recommended_status", "rejected") or "rejected"),
            "evaluated_at": evaluated_at,
            "notes": str(kwargs.get("notes", "") or ""),
            "raw_json": self._to_json(kwargs.get("raw", kwargs)),
        }
        if self.backend == "postgres":
            self._record_strategy_variant_evaluation_postgres(row=row)
        else:
            self._record_strategy_variant_evaluation_sqlite(row=row)
        self.update_strategy_variant_definition_status(
            variant_id=row["variant_id"],
            evaluation_status=row["recommended_status"],
            latest_evaluation_at=evaluated_at if isinstance(evaluated_at, datetime) else None,
        )
        return self._deserialize_strategy_variant_evaluation_row(dict(row))

    def list_strategy_variant_evaluations(
        self,
        *,
        base_strategy_id: str = "",
        profile_id: str = "",
        timeframe: str = "",
        variant_id: str = "",
        limit: int = 500,
        report_type: str = "",
    ) -> list[dict[str, Any]]:
        """List the newest `limit` evaluations, optionally keeping one report type.

        `report_type` is applied *after* the newest-`limit` window (same rows a
        caller would get by filtering `raw_json.report_type` in Python), so the
        result is identical; it only stops large non-matching `raw_json` blobs
        being transferred and parsed. It feeds paper-readiness evidence, so the
        window semantics must not change without a logged decision.
        """
        if self.backend == "postgres":
            rows = self._list_strategy_variant_evaluations_postgres(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                variant_id=variant_id,
                limit=limit,
                report_type=report_type,
            )
        else:
            rows = self._list_strategy_variant_evaluations_sqlite(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                variant_id=variant_id,
                limit=limit,
                report_type=report_type,
            )
        return [self._deserialize_strategy_variant_evaluation_row(dict(row)) for row in rows]

    def upsert_attention_alert(
        self,
        *,
        alert: dict[str, Any],
    ) -> None:
        row = {
            "event_id": str(alert.get("event_id", "")).strip(),
            "created_at": self._serialize_datetime(alert.get("created_at")),
            "updated_at": self._serialize_datetime(alert.get("updated_at")),
            "severity": str(alert.get("severity", "warning")).strip().lower(),
            "event_type": str(alert.get("event_type", "")).strip(),
            "strategy_id": str(alert.get("strategy_id", "")).strip(),
            "profile_id": str(alert.get("profile_id", "")).strip(),
            "title": str(alert.get("title", "")).strip(),
            "message": str(alert.get("message", "")).strip(),
            "evidence_summary_json": self._to_json(alert.get("evidence_summary", {})),
            "recommended_action": str(alert.get("recommended_action", "")).strip(),
            "approval_request_id": str(alert.get("approval_request_id", "")).strip(),
            "requires_attention": 1 if bool(alert.get("requires_attention")) else 0,
            "attention_status": str(alert.get("attention_status", "open")).strip().lower(),
            "first_slack_sent_at": self._serialize_datetime(alert.get("first_slack_sent_at")),
            "last_slack_sent_at": self._serialize_datetime(alert.get("last_slack_sent_at")),
            "next_slack_due_at": self._serialize_datetime(alert.get("next_slack_due_at")),
            "slack_send_count": int(alert.get("slack_send_count", 0) or 0),
            "slack_sent": 1 if bool(alert.get("slack_sent")) else 0,
            "slack_error": str(alert.get("slack_error", "")).strip(),
            "resolved_at": self._serialize_datetime(alert.get("resolved_at")),
            "resolved_reason": str(alert.get("resolved_reason", "")).strip(),
        }
        if self.backend == "postgres":
            self._upsert_attention_alert_postgres(row=row)
        else:
            self._upsert_attention_alert_sqlite(row=row)

    def list_due_attention_alerts(
        self,
        *,
        due_at: datetime,
    ) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_due_attention_alerts_postgres(due_at=due_at)
        else:
            rows = self._list_due_attention_alerts_sqlite(due_at=due_at)
        return self._normalize_attention_alert_rows(rows)

    def list_open_attention_alerts(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_open_attention_alerts_postgres(limit=limit)
        else:
            rows = self._list_open_attention_alerts_sqlite(limit=limit)
        return self._normalize_attention_alert_rows(rows)

    def get_attention_alert(self, *, event_id: str) -> dict[str, Any] | None:
        normalized_event_id = str(event_id or "").strip()
        if not normalized_event_id:
            return None
        if self.backend == "postgres":
            row = self._get_attention_alert_postgres(event_id=normalized_event_id)
        else:
            row = self._get_attention_alert_sqlite(event_id=normalized_event_id)
        if row is None:
            return None
        return self._normalize_attention_alert_rows([row])[0]

    def resolve_attention_alert(
        self,
        *,
        event_id: str,
        status: str,
        reason: str,
        resolved_at: datetime | None = None,
    ) -> None:
        normalized_event_id = str(event_id or "").strip()
        if not normalized_event_id:
            return
        if self.backend == "postgres":
            self._resolve_attention_alert_postgres(
                event_id=normalized_event_id,
                status=status,
                reason=reason,
                resolved_at=resolved_at or datetime.now().astimezone(),
            )
        else:
            self._resolve_attention_alert_sqlite(
                event_id=normalized_event_id,
                status=status,
                reason=reason,
                resolved_at=resolved_at or datetime.now().astimezone(),
            )

    def resolve_attention_alerts_for_approval_request(
        self,
        *,
        approval_request_id: str,
        status: str,
        reason: str,
    ) -> None:
        normalized = str(approval_request_id or "").strip()
        if not normalized:
            return
        if self.backend == "postgres":
            self._resolve_attention_alerts_for_approval_request_postgres(
                approval_request_id=normalized,
                status=status,
                reason=reason,
                resolved_at=datetime.now().astimezone(),
            )
        else:
            self._resolve_attention_alerts_for_approval_request_sqlite(
                approval_request_id=normalized,
                status=status,
                reason=reason,
                resolved_at=datetime.now().astimezone(),
            )

    def mark_attention_alert_sent(
        self,
        *,
        event_id: str,
        sent_at: datetime,
        next_due_at: datetime | None,
        slack_send_count: int,
        slack_error: str = "",
    ) -> None:
        if self.backend == "postgres":
            self._mark_attention_alert_sent_postgres(
                event_id=event_id,
                sent_at=sent_at,
                next_due_at=next_due_at,
                slack_send_count=slack_send_count,
                slack_error=slack_error,
            )
        else:
            self._mark_attention_alert_sent_sqlite(
                event_id=event_id,
                sent_at=sent_at,
                next_due_at=next_due_at,
                slack_send_count=slack_send_count,
                slack_error=slack_error,
            )

    def _normalize_research_cycle_decision_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("created_at", "replay_window_start", "replay_window_end"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            for key, default in (
                ("symbol_universe_json", []),
                ("gross_return_summary_json", {}),
                ("estimated_cost_assumptions_json", {}),
                ("net_return_summary_json", {}),
                ("win_rate_summary_json", {}),
                ("blocker_reasons_json", []),
                ("windows_used_json", []),
                ("timeframes_used_json", []),
                ("timeframes_skipped_json", []),
                ("raw_json", {}),
            ):
                if key in normalized:
                    normalized[key] = self._from_json(normalized[key], default=default)
            normalized_rows.append(normalized)
        return normalized_rows

    def _normalize_attention_alert_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in (
                "created_at",
                "updated_at",
                "first_slack_sent_at",
                "last_slack_sent_at",
                "next_slack_due_at",
                "resolved_at",
            ):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "evidence_summary_json" in normalized:
                normalized["evidence_summary_json"] = self._from_json(
                    normalized["evidence_summary_json"],
                    default={},
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def _serialize_datetime(self, value: Any) -> str | None:
        if isinstance(value, datetime):
            return value.isoformat()
        text = str(value or "").strip()
        return text or None

    def _deserialize_strategy_variant_definition_row(self, row: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(row)
        for key in ("created_at", "latest_evaluation_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        normalized["enabled"] = bool(normalized.get("enabled"))
        if "params_json" in normalized:
            normalized["params_json"] = self._from_json(normalized["params_json"], default={})
        return normalized

    def _deserialize_strategy_variant_evaluation_row(self, row: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(row)
        if "evaluated_at" in normalized:
            normalized["evaluated_at"] = self._normalize_db_datetime_value(normalized["evaluated_at"])
        if "symbols_tested_json" in normalized:
            normalized["symbols_tested"] = self._from_json(
                normalized["symbols_tested_json"],
                default=[],
            )
        if "raw_json" in normalized:
            normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
        return normalized

    def latest_real_heartbeat_research_cycle_summary(self) -> dict[str, Any]:
        preferred: dict[str, Any] | None = None
        fallback: dict[str, Any] | None = None
        for row in self.list_recent_tick_runs(limit=200):
            snapshot = row.get("state_snapshot_json", {}) if isinstance(row, dict) else {}
            run = snapshot.get("run", {}) if isinstance(snapshot, dict) else {}
            state = snapshot.get("research_cycle", {}) if isinstance(snapshot, dict) else {}
            if (
                str(run.get("pipeline", "") or "") == "research_cycle"
                and str(run.get("source", "") or "") == "real_heartbeat"
            ):
                built = {
                    "latest_real_heartbeat_tick_id": str(run.get("parent_tick_id", "") or ""),
                    "latest_real_research_cycle_id": str(run.get("research_cycle_id", "") or row.get("tick_id", "")),
                    "source": str(run.get("source", "") or ""),
                    "cycle_origin": str(run.get("cycle_origin", "") or ""),
                    "parent_process_mode": str(run.get("parent_process_mode", "") or ""),
                    "command_source": str(run.get("command_source", "") or ""),
                    "force_mode": bool(run.get("force_mode")),
                    "latest_real_research_cycle_started_at": self._serialize_datetime(
                        row.get("started_at")
                    )
                    or "",
                    "strategy_profiles_discovered": int(
                        state.get("strategy_profiles_discovered", 0) or 0
                    ),
                    "strategy_profiles_evaluated": int(
                        state.get("strategy_profiles_evaluated", 0) or 0
                    ),
                    "usable_decisions_count": int(
                        state.get("usable_decisions_count", 0) or 0
                    ),
                    "historical_windows_selected": int(
                        state.get("historical_windows_selected", 0) or 0
                    ),
                    "replay_windows_accepted_count": int(
                        state.get("replay_windows_accepted_count", 0) or 0
                    ),
                    "replay_windows_rejected_count": int(
                        state.get("replay_windows_rejected_count", 0) or 0
                    ),
                    "latest_valid_replay_window_end": str(
                        state.get("latest_valid_replay_window_end", "") or ""
                    ),
                    "paper_candidates_created": int(
                        state.get("paper_candidates_created", 0) or 0
                    ),
                    "paper_removal_candidates_created": int(
                        state.get("paper_removal_candidates_created", 0) or 0
                    ),
                    "blockers": list(state.get("blockers", []) or []),
                }
                if str(run.get("cycle_origin", "") or "") == "launchd_scheduled":
                    preferred = built
                    break
                if fallback is None:
                    fallback = built
        return preferred or fallback or {}

    def list_recent_broker_account_snapshots(self, *, limit: int = 20) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_broker_account_snapshots_postgres(limit=limit)
        else:
            rows = self._list_recent_broker_account_snapshots_sqlite(limit=limit)

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "captured_at" in normalized:
                normalized["captured_at"] = self._normalize_db_datetime_value(
                    normalized["captured_at"]
                )
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_recent_execution_router_intents(self, *, limit: int = 20) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_execution_router_intents_postgres(limit=limit)
        else:
            rows = self._list_recent_execution_router_intents_sqlite(limit=limit)

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "recorded_at" in normalized:
                normalized["recorded_at"] = self._normalize_db_datetime_value(
                    normalized["recorded_at"]
                )
            if "intended_order_json" in normalized:
                normalized["intended_order_json"] = self._from_json(
                    normalized["intended_order_json"],
                    default={},
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def notification_recently_sent(
        self,
        *,
        channel: str,
        event_key: str,
        since: datetime,
    ) -> bool:
        normalized_channel = str(channel or "").strip().lower()
        normalized_key = str(event_key or "").strip()
        if not normalized_channel or not normalized_key:
            return False
        if self.backend == "postgres":
            return self._notification_recently_sent_postgres(
                channel=normalized_channel,
                event_key=normalized_key,
                since=since,
            )
        return self._notification_recently_sent_sqlite(
            channel=normalized_channel,
            event_key=normalized_key,
            since=since,
        )

    def record_notification_event(
        self,
        *,
        tick_id: str,
        channel: str,
        event_key: str,
        level: str,
        summary: str,
        detail: str,
        status: str,
        error: str = "",
        metadata: dict[str, Any] | None = None,
        sent_at: datetime | None = None,
    ) -> None:
        row = {
            "tick_id": str(tick_id),
            "sent_at": (sent_at or datetime.now().astimezone()).isoformat(),
            "channel": str(channel or "").strip().lower(),
            "event_key": str(event_key or "").strip(),
            "level": str(level or "info").strip().lower(),
            "summary": str(summary or "").strip(),
            "detail": str(detail or "").strip(),
            "status": str(status or "unknown").strip().lower(),
            "error": str(error or "").strip(),
            "metadata_json": self._to_json(metadata or {}),
        }
        if self.backend == "postgres":
            self._record_notification_event_postgres(row=row)
        else:
            self._record_notification_event_sqlite(row=row)

    def get_broker_account_high_water(
        self,
        *,
        broker_id: str,
        since: datetime,
    ) -> dict[str, Any] | None:
        """Return the highest recorded equity for a broker since a session start.

        The trailing-drawdown observer uses this as read-only evidence. It does
        not mutate protection state or trading gates; the persisted tick snapshot
        records what a future high-water guard would have done.
        """
        normalized_broker_id = str(broker_id).strip().lower()
        if not normalized_broker_id:
            return None
        if self.backend == "postgres":
            row = self._get_broker_account_high_water_postgres(
                broker_id=normalized_broker_id,
                since=since,
            )
        else:
            row = self._get_broker_account_high_water_sqlite(
                broker_id=normalized_broker_id,
                since=since,
            )
        if row is None:
            return None
        normalized = dict(row)
        if "captured_at" in normalized:
            normalized["captured_at"] = self._normalize_db_datetime_value(
                normalized["captured_at"]
            )
        if "raw_json" in normalized:
            normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
        return normalized

    def get_first_paper_trade_order(self, *, broker_id: str | None = None) -> dict[str, Any] | None:
        if self.backend == "postgres":
            row = self._get_first_paper_trade_order_postgres(broker_id=broker_id)
        else:
            row = self._get_first_paper_trade_order_sqlite(broker_id=broker_id)
        if row is None:
            return None

        normalized = dict(row)
        for key in ("captured_at", "submitted_at", "updated_at"):
            if key in normalized:
                normalized[key] = self._normalize_db_datetime_value(normalized[key])
        if "raw_json" in normalized:
            normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
        return normalized

    def list_recent_shadow_trade_proposals(self, *, limit: int = 5) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_shadow_trade_proposals_postgres(limit=limit)
        else:
            rows = self._list_recent_shadow_trade_proposals_sqlite(limit=limit)

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            if "proposed_at" in normalized:
                normalized["proposed_at"] = self._normalize_db_datetime_value(
                    normalized["proposed_at"]
                )
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_daily_shadow_proposal_counts(
        self,
        *,
        days: int = 90,
    ) -> list[dict[str, Any]]:
        bounded_days = max(1, min(int(days), 366))
        since = datetime.now().astimezone() - timedelta(days=bounded_days)
        if self.backend == "postgres":
            return self._list_daily_shadow_proposal_counts_postgres(since=since)
        return self._list_daily_shadow_proposal_counts_sqlite(since=since)

    def list_daily_proposal_execution_counts(
        self,
        *,
        days: int = 90,
    ) -> list[dict[str, Any]]:
        bounded_days = max(1, min(int(days), 366))
        since = datetime.now().astimezone() - timedelta(days=bounded_days)
        if self.backend == "postgres":
            return self._list_daily_proposal_execution_counts_postgres(since=since)
        return self._list_daily_proposal_execution_counts_sqlite(since=since)

    def list_signal_score_impact_rows(
        self,
        *,
        days: int = 90,
        recent_limit: int = 12,
    ) -> dict[str, list[dict[str, Any]]]:
        bounded_days = max(1, min(int(days), 366))
        bounded_limit = max(1, min(int(recent_limit), 50))
        since = datetime.now().astimezone() - timedelta(days=bounded_days)
        if self.backend == "postgres":
            return self._list_signal_score_impact_rows_postgres(
                since=since,
                recent_limit=bounded_limit,
            )
        return self._list_signal_score_impact_rows_sqlite(
            since=since,
            recent_limit=bounded_limit,
        )

    def list_recent_daily_realized_pnl(
        self,
        *,
        strategy_id: str,
        lookback_days: int = 30,
    ) -> list[dict[str, Any]]:
        bounded_days = max(1, min(int(lookback_days), 366))
        cutoff = datetime.now().astimezone() - timedelta(days=bounded_days)
        if self.backend == "postgres":
            rows = self._list_recent_daily_realized_pnl_postgres(
                strategy_id=strategy_id,
                cutoff=cutoff,
            )
        else:
            rows = self._list_recent_daily_realized_pnl_sqlite(
                strategy_id=strategy_id,
                cutoff=cutoff,
            )
        return [dict(row) for row in rows]

    def get_shadow_trade_proposal(self, *, proposal_id: str) -> dict[str, Any] | None:
        normalized_proposal_id = str(proposal_id).strip()
        if not normalized_proposal_id:
            return None
        if self.backend == "postgres":
            row = self._get_shadow_trade_proposal_postgres(
                proposal_id=normalized_proposal_id
            )
        else:
            row = self._get_shadow_trade_proposal_sqlite(
                proposal_id=normalized_proposal_id
            )
        if row is None:
            return None

        normalized = dict(row)
        if "proposed_at" in normalized:
            normalized["proposed_at"] = self._normalize_db_datetime_value(
                normalized["proposed_at"]
            )
        if "raw_json" in normalized:
            normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
        return normalized

    def list_recent_tick_runs(self, *, limit: int = 24) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_recent_tick_runs_postgres(limit=limit)
        else:
            rows = self._list_recent_tick_runs_sqlite(limit=limit)

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("started_at", "ended_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "state_snapshot_json" in normalized:
                normalized["state_snapshot_json"] = self._from_json(
                    normalized["state_snapshot_json"],
                    default={},
                )
            normalized_rows.append(normalized)
        return normalized_rows

    def list_latest_strategy_fitness_snapshots(self, *, limit: int = 8) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_latest_strategy_fitness_snapshots_postgres(limit=limit)
        else:
            rows = self._list_latest_strategy_fitness_snapshots_sqlite(limit=limit)

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("captured_at", "first_proposed_at", "last_evaluated_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            if "raw_json" in normalized:
                normalized["raw_json"] = self._from_json(normalized["raw_json"], default={})
            normalized_rows.append(normalized)
        return normalized_rows

    def list_strategy_training_volume(self) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            rows = self._list_strategy_training_volume_postgres()
        else:
            rows = self._list_strategy_training_volume_sqlite()

        normalized_rows: list[dict[str, Any]] = []
        for row in rows:
            normalized = dict(row)
            for key in ("first_proposed_at", "last_proposed_at"):
                if key in normalized:
                    normalized[key] = self._normalize_db_datetime_value(normalized[key])
            normalized_rows.append(normalized)
        return normalized_rows

    def total_requests(self, summaries: list[ApiUsageSummary]) -> int:
        return sum(item.request_count for item in summaries)

    def total_estimated_cost_usd(self, summaries: list[ApiUsageSummary]) -> float:
        return sum(item.estimated_cost_usd for item in summaries)

    def budget_status(self, *, daily_estimated_cost_usd: float) -> str:
        if daily_estimated_cost_usd >= self.config.api_daily_cost_limit_usd:
            return "limit_exceeded"
        if daily_estimated_cost_usd >= self.config.api_daily_cost_warning_usd:
            return "warning"
        return "within_limit"

    def _should_try_postgres(self) -> bool:
        preference = self.config.operations_db_backend_preference
        if preference == "sqlite":
            return False
        if not self.config.postgres_configured or not self.config.database_url:
            return False
        if psycopg2 is None:
            return False
        return True

    def _postgres_required(self) -> bool:
        preference = self.config.operations_db_backend_preference
        if self.config.paper_execution_enabled or self.config.live_execution_enabled:
            return True
        if preference == "postgres":
            return True
        if preference == "sqlite":
            return False
        return bool(self.config.postgres_configured)

    def _build_postgres_missing_config_error(self) -> str:
        reasons = self._postgres_missing_configuration_reasons()
        detail = "; ".join(reasons) if reasons else "unknown configuration problem"
        return (
            "PostgreSQL operations store is required but not available; "
            f"{detail}. Refusing SQLite fallback for live operation/monitoring."
        )

    def _build_postgres_required_error(self, exc: Exception) -> str:
        detail = self._classify_postgres_connection_error(exc)
        return (
            "PostgreSQL operations store is required but unavailable; "
            f"{detail}. Refusing SQLite fallback for live operation/monitoring."
        )

    def _postgres_missing_configuration_reasons(self) -> list[str]:
        reasons: list[str] = []
        database_url = str(getattr(self.config, "database_url", "") or "").strip()
        if not database_url:
            reasons.append("DATABASE_URL not set")
            reasons.append("POSTGRES_HOST not set")
            reasons.append("POSTGRES_PORT not set")
            reasons.append("POSTGRES_DB not set")
            reasons.append("POSTGRES_USER not set")
            reasons.append("POSTGRES_PASSWORD not set")
        elif not str(os.getenv("POSTGRES_HOST", "") or "").strip():
            reasons.append("POSTGRES_HOST not set")
        if database_url and not str(os.getenv("POSTGRES_PORT", "") or "").strip():
            reasons.append("POSTGRES_PORT not set")
        if database_url and not str(os.getenv("POSTGRES_DB", "") or "").strip():
            reasons.append("POSTGRES_DB not set")
        if database_url and not str(os.getenv("POSTGRES_USER", "") or "").strip():
            reasons.append("POSTGRES_USER not set")
        if database_url and not str(os.getenv("POSTGRES_PASSWORD", "") or "").strip():
            reasons.append("POSTGRES_PASSWORD not set")
        if not DEFAULT_ENV_PATH.exists():
            reasons.append(f".env not found at {DEFAULT_ENV_PATH}")
        if Path.cwd() != PROJECT_ROOT:
            reasons.append(
                f"current working directory is {Path.cwd()} (expected {PROJECT_ROOT})"
            )
        if psycopg2 is None:
            reasons.append("psycopg2 not installed")
        return reasons

    def _classify_postgres_connection_error(self, exc: Exception) -> str:
        message = str(exc or "").strip()
        lowered = message.lower()
        host = str(os.getenv("POSTGRES_HOST", "") or "").strip() or "localhost"
        port = str(os.getenv("POSTGRES_PORT", "") or "").strip() or "5432"
        database = str(os.getenv("POSTGRES_DB", "") or "").strip()
        if not self.config.database_url:
            reasons = self._postgres_missing_configuration_reasons()
            return "; ".join(reasons) if reasons else "DATABASE_URL not set"
        if "password authentication failed" in lowered or "authentication failed" in lowered:
            return "user/password rejected"
        if "role" in lowered and "does not exist" in lowered:
            return "database user does not exist"
        if "database" in lowered and "does not exist" in lowered:
            return f"database does not exist ({database or 'unknown'})"
        if "connection refused" in lowered:
            return f"could not connect to {host}:{port}"
        if "could not translate host name" in lowered or "name or service not known" in lowered:
            return f"could not resolve host {host}"
        if "timeout expired" in lowered:
            return f"connection timed out to {host}:{port}"
        if "lock timeout" in lowered:
            return (
                "operations store bootstrap lock timed out; "
                "retry shortly or use the read-only report startup path"
            )
        if "permission denied" in lowered and "schema" in lowered:
            return "operations tables missing or schema permissions denied"
        if "permission denied" in lowered:
            return "permission denied while preparing operations store"
        if "relation" in lowered and "does not exist" in lowered:
            return "operations tables missing"
        if ".env" in lowered:
            return message
        return message or f"could not connect to {host}:{port}"

    def _resolve_estimated_cost(
        self,
        *,
        source: str,
        request_count: int,
        input_units: int,
        output_units: int,
        estimated_cost_usd: float | None,
    ) -> float:
        if estimated_cost_usd is not None:
            return round(float(estimated_cost_usd), 8)

        pricing = self.config.provider_pricing.get(source, SourcePricing(source=source))
        per_request_cost = request_count * pricing.cost_per_request_usd
        input_cost = (
            input_units / 1_000_000
        ) * pricing.input_cost_per_million_units_usd
        output_cost = (
            output_units / 1_000_000
        ) * pricing.output_cost_per_million_units_usd
        return round(per_request_cost + input_cost + output_cost, 8)

    def _build_repriced_api_event_updates(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[list[tuple[float, Any]], dict[str, Any]]:
        updates: list[tuple[float, Any]] = []
        events_scanned = 0
        events_cost_changed = 0
        zero_cost_events = 0
        gemini_events_scanned = 0
        gemini_events_with_tokens = 0
        gemini_events_nonzero_cost = 0

        for row in rows:
            events_scanned += 1
            source = str(row.get("source", "") or "")
            request_count = int(row.get("request_count", 0) or 0)
            input_units = int(row.get("input_units", 0) or 0)
            output_units = int(row.get("output_units", 0) or 0)
            existing_cost = round(float(row.get("estimated_cost_usd", 0) or 0), 8)
            repriced_cost = self._resolve_estimated_cost(
                source=source,
                request_count=request_count,
                input_units=input_units,
                output_units=output_units,
                estimated_cost_usd=None,
            )

            if abs(existing_cost - repriced_cost) > 1e-9:
                events_cost_changed += 1
            if repriced_cost <= 0:
                zero_cost_events += 1
            if source == "gemini_api":
                gemini_events_scanned += 1
                if input_units > 0 or output_units > 0:
                    gemini_events_with_tokens += 1
                if repriced_cost > 0:
                    gemini_events_nonzero_cost += 1

            updates.append((repriced_cost, row["id"]))

        return updates, {
            "events_scanned": events_scanned,
            "events_cost_changed": events_cost_changed,
            "zero_cost_events": zero_cost_events,
            "gemini_events_scanned": gemini_events_scanned,
            "gemini_events_with_tokens": gemini_events_with_tokens,
            "gemini_events_nonzero_cost": gemini_events_nonzero_cost,
        }

    def _build_daily_total_map(self, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        totals: dict[str, dict[str, Any]] = {}
        for row in rows:
            usage_date_key = self._normalize_usage_date_key(row.get("usage_date"))
            totals[usage_date_key] = {
                "request_count": int(row.get("request_count", 0) or 0),
                "estimated_cost_usd": round(
                    float(row.get("estimated_cost_usd", 0) or 0),
                    8,
                ),
            }
        return totals

    def _build_tick_total_map(self, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        totals: dict[str, dict[str, Any]] = {}
        for row in rows:
            tick_id = str(row.get("tick_id", "") or "")
            if not tick_id:
                continue
            totals[tick_id] = {
                "request_count": int(row.get("request_count", 0) or 0),
                "estimated_cost_usd": round(
                    float(row.get("estimated_cost_usd", 0) or 0),
                    8,
                ),
            }
        return totals

    def _build_tick_cost_rollup_updates(
        self,
        tick_rows: list[dict[str, Any]],
        *,
        tick_totals: dict[str, dict[str, Any]],
        daily_totals: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        updates: list[dict[str, Any]] = []
        for row in tick_rows:
            tick_id = str(row.get("tick_id", "") or "")
            if not tick_id:
                continue
            usage_date_key = self._normalize_usage_date_key(row.get("started_at"))
            tick_total = tick_totals.get(
                tick_id,
                {"request_count": 0, "estimated_cost_usd": 0.0},
            )
            daily_total = daily_totals.get(
                usage_date_key,
                {"request_count": 0, "estimated_cost_usd": 0.0},
            )
            daily_estimated_cost_usd = round(
                float(daily_total.get("estimated_cost_usd", 0) or 0),
                8,
            )
            updates.append(
                {
                    "tick_id": tick_id,
                    "tick_api_request_count": int(tick_total.get("request_count", 0) or 0),
                    "tick_estimated_cost_usd": round(
                        float(tick_total.get("estimated_cost_usd", 0) or 0),
                        8,
                    ),
                    "daily_api_request_count": int(
                        daily_total.get("request_count", 0) or 0
                    ),
                    "daily_estimated_cost_usd": daily_estimated_cost_usd,
                    "budget_status": self.budget_status(
                        daily_estimated_cost_usd=daily_estimated_cost_usd
                    ),
                }
            )
        return updates

    def _backfill_api_costs_sqlite(self) -> dict[str, Any]:
        repriced_at = datetime.now().astimezone().isoformat()
        with self._connect_sqlite() as connection:
            event_rows = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT id, source, request_count, input_units, output_units,
                           estimated_cost_usd
                    FROM api_request_events
                    ORDER BY id ASC
                    """
                ).fetchall()
            ]
            event_updates, stats = self._build_repriced_api_event_updates(event_rows)

            if event_updates:
                connection.executemany(
                    """
                    UPDATE api_request_events
                    SET estimated_cost_usd = ?
                    WHERE id = ?
                    """,
                    event_updates,
                )

            connection.execute("DELETE FROM api_daily_usage")
            connection.execute(
                """
                INSERT INTO api_daily_usage (
                    usage_date,
                    source,
                    request_count,
                    success_count,
                    error_count,
                    input_units,
                    output_units,
                    estimated_cost_usd,
                    updated_at
                )
                SELECT usage_date,
                       source,
                       COALESCE(SUM(request_count), 0),
                       COALESCE(SUM(success_count), 0),
                       COALESCE(SUM(error_count), 0),
                       COALESCE(SUM(input_units), 0),
                       COALESCE(SUM(output_units), 0),
                       COALESCE(SUM(estimated_cost_usd), 0),
                       ?
                FROM api_request_events
                GROUP BY usage_date, source
                """,
                (repriced_at,),
            )
            daily_rows_rebuilt = int(
                connection.execute(
                    "SELECT COUNT(*) AS row_count FROM api_daily_usage"
                ).fetchone()["row_count"]
            )

            tick_total_rows = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT tick_id,
                           COALESCE(SUM(request_count), 0) AS request_count,
                           COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                    FROM api_request_events
                    GROUP BY tick_id
                    """
                ).fetchall()
            ]
            daily_total_rows = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT usage_date,
                           COALESCE(SUM(request_count), 0) AS request_count,
                           COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                    FROM api_daily_usage
                    GROUP BY usage_date
                    """
                ).fetchall()
            ]
            tick_rows = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT tick_id, started_at
                    FROM control_tick_runs
                    ORDER BY started_at ASC
                    """
                ).fetchall()
            ]
            tick_rollup_updates = self._build_tick_cost_rollup_updates(
                tick_rows,
                tick_totals=self._build_tick_total_map(tick_total_rows),
                daily_totals=self._build_daily_total_map(daily_total_rows),
            )
            if tick_rollup_updates:
                connection.executemany(
                    """
                    UPDATE control_tick_runs
                    SET tick_api_request_count = ?,
                        tick_estimated_cost_usd = ?,
                        daily_api_request_count = ?,
                        daily_estimated_cost_usd = ?,
                        budget_status = ?
                    WHERE tick_id = ?
                    """,
                    [
                        (
                            row["tick_api_request_count"],
                            row["tick_estimated_cost_usd"],
                            row["daily_api_request_count"],
                            row["daily_estimated_cost_usd"],
                            row["budget_status"],
                            row["tick_id"],
                        )
                        for row in tick_rollup_updates
                    ],
                )

        daily_total_cost = round(
            sum(
                float(row.get("estimated_cost_usd", 0) or 0)
                for row in daily_total_rows
            ),
            8,
        )
        return {
            "backend": self.backend,
            "repriced_at": repriced_at,
            "events_scanned": stats["events_scanned"],
            "events_cost_changed": stats["events_cost_changed"],
            "zero_cost_events": stats["zero_cost_events"],
            "gemini_events_scanned": stats["gemini_events_scanned"],
            "gemini_events_with_tokens": stats["gemini_events_with_tokens"],
            "gemini_events_nonzero_cost": stats["gemini_events_nonzero_cost"],
            "daily_rows_rebuilt": daily_rows_rebuilt,
            "tick_runs_updated": len(tick_rollup_updates),
            "total_estimated_cost_usd": daily_total_cost,
        }

    def _backfill_api_costs_postgres(self) -> dict[str, Any]:
        repriced_at = datetime.now().astimezone()
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT id, source, request_count, input_units, output_units,
                           estimated_cost_usd
                    FROM api_request_events
                    ORDER BY id ASC
                    """
                )
                event_rows = [dict(row) for row in cursor.fetchall()]
                event_updates, stats = self._build_repriced_api_event_updates(event_rows)

                if event_updates:
                    cursor.executemany(
                        """
                        UPDATE api_request_events
                        SET estimated_cost_usd = %s
                        WHERE id = %s
                        """,
                        event_updates,
                    )

                cursor.execute("TRUNCATE TABLE api_daily_usage")
                cursor.execute(
                    """
                    INSERT INTO api_daily_usage (
                        usage_date,
                        source,
                        request_count,
                        success_count,
                        error_count,
                        input_units,
                        output_units,
                        estimated_cost_usd,
                        updated_at
                    )
                    SELECT usage_date,
                           source,
                           COALESCE(SUM(request_count), 0),
                           COALESCE(SUM(success_count), 0),
                           COALESCE(SUM(error_count), 0),
                           COALESCE(SUM(input_units), 0),
                           COALESCE(SUM(output_units), 0),
                           COALESCE(SUM(estimated_cost_usd), 0),
                           %s
                    FROM api_request_events
                    GROUP BY usage_date, source
                    """,
                    (repriced_at,),
                )
                cursor.execute("SELECT COUNT(*) AS row_count FROM api_daily_usage")
                daily_rows_rebuilt = int(cursor.fetchone()["row_count"])

                cursor.execute(
                    """
                    SELECT tick_id,
                           COALESCE(SUM(request_count), 0) AS request_count,
                           COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                    FROM api_request_events
                    GROUP BY tick_id
                    """
                )
                tick_total_rows = [dict(row) for row in cursor.fetchall()]
                cursor.execute(
                    """
                    SELECT usage_date,
                           COALESCE(SUM(request_count), 0) AS request_count,
                           COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                    FROM api_daily_usage
                    GROUP BY usage_date
                    """
                )
                daily_total_rows = [dict(row) for row in cursor.fetchall()]
                cursor.execute(
                    """
                    SELECT tick_id, started_at
                    FROM control_tick_runs
                    ORDER BY started_at ASC
                    """
                )
                tick_rows = [dict(row) for row in cursor.fetchall()]
                tick_rollup_updates = self._build_tick_cost_rollup_updates(
                    tick_rows,
                    tick_totals=self._build_tick_total_map(tick_total_rows),
                    daily_totals=self._build_daily_total_map(daily_total_rows),
                )
                if tick_rollup_updates:
                    cursor.executemany(
                        """
                        UPDATE control_tick_runs
                        SET tick_api_request_count = %s,
                            tick_estimated_cost_usd = %s,
                            daily_api_request_count = %s,
                            daily_estimated_cost_usd = %s,
                            budget_status = %s
                        WHERE tick_id = %s
                        """,
                        [
                            (
                                row["tick_api_request_count"],
                                row["tick_estimated_cost_usd"],
                                row["daily_api_request_count"],
                                row["daily_estimated_cost_usd"],
                                row["budget_status"],
                                row["tick_id"],
                            )
                            for row in tick_rollup_updates
                        ],
                    )

        daily_total_cost = round(
            sum(
                float(row.get("estimated_cost_usd", 0) or 0)
                for row in daily_total_rows
            ),
            8,
        )
        return {
            "backend": self.backend,
            "repriced_at": repriced_at.isoformat(),
            "events_scanned": stats["events_scanned"],
            "events_cost_changed": stats["events_cost_changed"],
            "zero_cost_events": stats["zero_cost_events"],
            "gemini_events_scanned": stats["gemini_events_scanned"],
            "gemini_events_with_tokens": stats["gemini_events_with_tokens"],
            "gemini_events_nonzero_cost": stats["gemini_events_nonzero_cost"],
            "daily_rows_rebuilt": daily_rows_rebuilt,
            "tick_runs_updated": len(tick_rollup_updates),
            "total_estimated_cost_usd": daily_total_cost,
        }

    def _ensure_sqlite_schema(self) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS api_request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    usage_date TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    tick_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 1,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    input_units INTEGER NOT NULL DEFAULT 0,
                    output_units INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    notes TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_api_request_events_tick_id
                ON api_request_events (tick_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_api_request_events_usage_date_source
                ON api_request_events (usage_date, source)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_api_request_events_tick_usage
                ON api_request_events (tick_id, usage_date, source)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS api_daily_usage (
                    usage_date TEXT NOT NULL,
                    source TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    input_units INTEGER NOT NULL DEFAULT 0,
                    output_units INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (usage_date, source)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS control_tick_runs (
                    tick_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_seconds REAL NOT NULL DEFAULT 0,
                    step_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    tick_api_request_count INTEGER NOT NULL DEFAULT 0,
                    tick_estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    daily_api_request_count INTEGER NOT NULL DEFAULT 0,
                    daily_estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    budget_status TEXT NOT NULL,
                    operations_backend TEXT NOT NULL,
                    last_error TEXT,
                    step_profiles_json TEXT NOT NULL DEFAULT '[]',
                    state_snapshot_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_tick_runs_started_at
                ON control_tick_runs (started_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_router_intents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tick_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    environment TEXT NOT NULL DEFAULT 'paper',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    lane TEXT NOT NULL,
                    action TEXT NOT NULL,
                    broker_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    strategy_id TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL DEFAULT '',
                    order_id TEXT NOT NULL DEFAULT '',
                    canonical_instrument_id TEXT NOT NULL DEFAULT '',
                    venue TEXT NOT NULL DEFAULT '',
                    venue_symbol TEXT NOT NULL DEFAULT '',
                    intended_order_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_execution_router_intents_recorded
                ON execution_router_intents (recorded_at DESC, id DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_execution_router_intents_mode_status
                ON execution_router_intents (mode, status, recorded_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_execution_router_intents_tick
                ON execution_router_intents (tick_id, recorded_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tick_id TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT 'info',
                    summary TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'unknown',
                    error TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_notification_events_key_sent
                ON notification_events (channel, event_key, status, sent_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_notification_events_sent
                ON notification_events (sent_at DESC, id DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_protection_state (
                    session_date TEXT PRIMARY KEY,
                    market_open_at TEXT NOT NULL,
                    baseline_tick_id TEXT NOT NULL,
                    baseline_equity REAL NOT NULL DEFAULT 0,
                    first_checked_at TEXT NOT NULL,
                    last_tick_id TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    latest_equity REAL NOT NULL DEFAULT 0,
                    equity_drawdown_usd REAL NOT NULL DEFAULT 0,
                    max_daily_drawdown_usd REAL NOT NULL DEFAULT 0,
                    system_status TEXT NOT NULL DEFAULT 'active',
                    protection_triggered_at TEXT,
                    stale_orders_reaped_count INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_daily_protection_state_status
                ON daily_protection_state (session_date, system_status)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS broker_daily_protection_state (
                    session_date TEXT NOT NULL,
                    broker_id TEXT NOT NULL,
                    market_open_at TEXT NOT NULL,
                    baseline_tick_id TEXT NOT NULL,
                    baseline_equity REAL NOT NULL DEFAULT 0,
                    first_checked_at TEXT NOT NULL,
                    last_tick_id TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    latest_equity REAL NOT NULL DEFAULT 0,
                    equity_drawdown_usd REAL NOT NULL DEFAULT 0,
                    max_daily_drawdown_usd REAL NOT NULL DEFAULT 0,
                    system_status TEXT NOT NULL DEFAULT 'active',
                    protection_triggered_at TEXT,
                    stale_orders_reaped_count INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (session_date, broker_id)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_broker_daily_protection_state_status
                ON broker_daily_protection_state (broker_id, session_date, system_status)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_threshold_adaptive_state (
                    state_id TEXT PRIMARY KEY,
                    effective_threshold REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    source_tick_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    advice_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS broker_account_snapshots (
                    tick_id TEXT NOT NULL,
                    broker_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    account_status TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'USD',
                    equity REAL,
                    cash REAL,
                    buying_power REAL,
                    portfolio_value REAL,
                    last_equity REAL,
                    position_market_value REAL,
                    open_position_unrealized_pl REAL,
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, broker_id)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_broker_captured
                ON broker_account_snapshots (broker_id, captured_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_captured
                ON broker_account_snapshots (captured_at DESC, broker_id ASC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_high_water
                ON broker_account_snapshots (broker_id, equity DESC, captured_at ASC)
                WHERE equity IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS market_data_latest_bars (
                    tick_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    bar_timestamp TEXT,
                    open_price REAL,
                    high_price REAL,
                    low_price REAL,
                    close_price REAL,
                    volume INTEGER,
                    trade_count INTEGER,
                    vwap REAL,
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, source, symbol)
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="market_data_latest_bars",
                columns={
                    "quote_currency": "TEXT NOT NULL DEFAULT 'USD'",
                    "asset_class": "TEXT NOT NULL DEFAULT ''",
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                    "usd_to_gbp_rate": "REAL",
                    "open_price_gbp": "REAL",
                    "high_price_gbp": "REAL",
                    "low_price_gbp": "REAL",
                    "close_price_gbp": "REAL",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_symbol_timestamp
                ON market_data_latest_bars (symbol, bar_timestamp)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_window
                ON market_data_latest_bars (source, symbol, captured_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_instrument
                ON market_data_latest_bars (canonical_instrument_id, source, captured_at)
                WHERE canonical_instrument_id <> ''
                """
            )
            # Mirrors the PostgreSQL index of the same name: serves the
            # `get_previous_bars` lookup used by `market.scan` ranking.
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_effective_ts
                ON market_data_latest_bars (
                    source, symbol, (COALESCE(bar_timestamp, captured_at)) DESC, captured_at DESC
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS market_data_historical_bars (
                    batch_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    canonical_instrument_id TEXT NOT NULL DEFAULT '',
                    venue TEXT NOT NULL DEFAULT '',
                    venue_symbol TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    bar_timestamp TEXT NOT NULL,
                    quote_currency TEXT NOT NULL DEFAULT 'USD',
                    usd_to_gbp_rate REAL,
                    open_price REAL,
                    high_price REAL,
                    low_price REAL,
                    close_price REAL,
                    open_price_gbp REAL,
                    high_price_gbp REAL,
                    low_price_gbp REAL,
                    close_price_gbp REAL,
                    volume INTEGER,
                    trade_count INTEGER,
                    vwap REAL,
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (source, symbol, timeframe, bar_timestamp)
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="market_data_historical_bars",
                columns={
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_historical_bars_symbol_timeframe_timestamp
                ON market_data_historical_bars (symbol, timeframe, bar_timestamp)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_data_historical_bars_instrument_timeframe
                ON market_data_historical_bars (canonical_instrument_id, timeframe, bar_timestamp)
                WHERE canonical_instrument_id <> ''
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS fx_reference_rates (
                    source TEXT NOT NULL,
                    provider_date TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    base_currency TEXT NOT NULL,
                    usd_per_eur REAL NOT NULL,
                    gbp_per_eur REAL NOT NULL,
                    usd_to_gbp REAL NOT NULL,
                    gbp_to_usd REAL NOT NULL,
                    mode TEXT NOT NULL,
                    raw_payload TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (source, provider_date)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_fx_reference_rates_fetched_at
                ON fx_reference_rates (fetched_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_fx_reference_rates_source_fetched
                ON fx_reference_rates (source, fetched_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_candidates (
                    tick_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    selected INTEGER NOT NULL DEFAULT 0,
                    discovery_score REAL NOT NULL DEFAULT 0,
                    close_price REAL,
                    close_price_gbp REAL,
                    previous_close_price REAL,
                    movement_pct REAL,
                    volume INTEGER,
                    trade_count INTEGER,
                    bar_timestamp TEXT,
                    note TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, source, symbol)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS slow_enrichment_jobs (
                    job_id TEXT PRIMARY KEY,
                    work_key TEXT NOT NULL DEFAULT '',
                    tick_id TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    expires_at TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    asset_class TEXT NOT NULL DEFAULT '',
                    rank INTEGER NOT NULL DEFAULT 0,
                    discovery_score REAL NOT NULL DEFAULT 0,
                    bar_timestamp TEXT,
                    claimed_at TEXT,
                    processed_at TEXT,
                    retry_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    candidate_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="slow_enrichment_jobs",
                columns={
                    "work_key": "TEXT NOT NULL DEFAULT ''",
                    "retry_at": "TEXT",
                    "attempt_count": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_status_queued
                ON slow_enrichment_jobs (status, queued_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_tick_symbol
                ON slow_enrichment_jobs (tick_id, source, symbol)
                """
            )
            connection.execute(
                """
                UPDATE slow_enrichment_jobs
                SET work_key = source || ':' || UPPER(symbol)
                WHERE work_key = ''
                """
            )
            connection.execute(
                """
                DELETE FROM slow_enrichment_jobs
                WHERE rowid NOT IN (
                    SELECT MAX(rowid)
                    FROM slow_enrichment_jobs
                    WHERE work_key <> ''
                    GROUP BY work_key
                )
                AND work_key <> ''
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_work_key_unique
                ON slow_enrichment_jobs (work_key)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS slow_enrichment_results (
                    job_id TEXT PRIMARY KEY,
                    tick_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    processed_at TEXT NOT NULL,
                    trade_authority TEXT NOT NULL DEFAULT 'none',
                    technical_context_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_slow_enrichment_results_tick_symbol
                ON slow_enrichment_results (tick_id, source, symbol)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS gemini_candidate_analyses (
                    tick_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    action_bias TEXT NOT NULL,
                    opportunity_score REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    thesis TEXT NOT NULL DEFAULT '',
                    risks_json TEXT NOT NULL DEFAULT '[]',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, symbol)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_candidate_signals (
                    tick_id TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    strategy_family TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    direction TEXT NOT NULL DEFAULT 'long',
                    signal_rank INTEGER NOT NULL DEFAULT 0,
                    signal_score REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    entry_price REAL NOT NULL,
                    entry_price_gbp REAL,
                    stop_loss_price REAL NOT NULL,
                    stop_loss_price_gbp REAL,
                    target_price REAL NOT NULL,
                    target_price_gbp REAL,
                    risk_pct REAL NOT NULL DEFAULT 0,
                    target_return_pct REAL NOT NULL DEFAULT 0,
                    holding_window_code TEXT NOT NULL,
                    holding_window_minutes INTEGER NOT NULL DEFAULT 0,
                    movement_pct REAL,
                    discovery_score REAL NOT NULL DEFAULT 0,
                    rationale TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, strategy_id, source, symbol)
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="strategy_candidate_signals",
                columns={
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_tick_id_score
                ON strategy_candidate_signals (tick_id, signal_score)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_tick_strategy
                ON strategy_candidate_signals (tick_id, strategy_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_instrument
                ON strategy_candidate_signals (canonical_instrument_id, strategy_id, tick_id)
                WHERE canonical_instrument_id <> ''
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_trade_orders (
                    order_id TEXT PRIMARY KEY,
                    tick_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    submitted_at TEXT,
                    updated_at TEXT,
                    environment TEXT NOT NULL DEFAULT 'paper',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    source_environment TEXT NOT NULL DEFAULT 'shadow',
                    broker_id TEXT NOT NULL DEFAULT 'alpaca_paper',
                    data_provider TEXT NOT NULL DEFAULT 'alpaca',
                    execution_provider TEXT NOT NULL DEFAULT 'alpaca_paper',
                    client_order_id TEXT NOT NULL DEFAULT '',
                    proposal_id TEXT NOT NULL DEFAULT '',
                    strategy_id TEXT NOT NULL DEFAULT '',
                    strategy_family TEXT NOT NULL DEFAULT '',
                    profile_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL,
                    asset_class TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL DEFAULT '',
                    order_type TEXT NOT NULL DEFAULT '',
                    time_in_force TEXT NOT NULL DEFAULT '',
                    order_class TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    is_open INTEGER NOT NULL DEFAULT 0,
                    qty REAL,
                    filled_qty REAL,
                    notional_usd REAL,
                    filled_avg_price REAL,
                    limit_price REAL,
                    stop_price REAL,
                    take_profit_price REAL,
                    stop_loss_price REAL,
                    raw_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="paper_trade_orders",
                columns={
                    "environment": "TEXT NOT NULL DEFAULT 'paper'",
                    "mode": "TEXT NOT NULL DEFAULT 'paper'",
                    "source_environment": "TEXT NOT NULL DEFAULT 'shadow'",
                    "broker_id": "TEXT NOT NULL DEFAULT 'alpaca_paper'",
                    "data_provider": "TEXT NOT NULL DEFAULT 'alpaca'",
                    "execution_provider": "TEXT NOT NULL DEFAULT 'alpaca_paper'",
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_captured_at
                ON paper_trade_orders (captured_at, status)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_symbol
                ON paper_trade_orders (symbol, submitted_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_activity
                ON paper_trade_orders (COALESCE(submitted_at, captured_at), order_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_broker_activity
                ON paper_trade_orders (broker_id, COALESCE(submitted_at, captured_at), order_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_env_broker_activity
                ON paper_trade_orders (environment, mode, broker_id, COALESCE(submitted_at, captured_at))
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_instrument_activity
                ON paper_trade_orders (canonical_instrument_id, venue, COALESCE(submitted_at, captured_at))
                WHERE canonical_instrument_id <> ''
                """
            )
            self._backfill_sqlite_instrument_metadata(
                connection,
                table_name="paper_trade_orders",
                timestamp_column="COALESCE(submitted_at, captured_at)",
                has_broker=True,
            )
            connection.execute(
                """
                UPDATE paper_trade_orders
                SET environment = 'live',
                    mode = 'live',
                    source_environment = CASE
                        WHEN proposal_id <> '' THEN 'paper'
                        ELSE 'live'
                    END,
                    execution_provider = broker_id
                WHERE broker_id LIKE '%_live'
                  AND (
                      COALESCE(environment, '') <> 'live'
                      OR COALESCE(mode, '') <> 'live'
                      OR COALESCE(source_environment, '') <> CASE
                          WHEN proposal_id <> '' THEN 'paper'
                          ELSE 'live'
                      END
                      OR COALESCE(execution_provider, '') <> COALESCE(broker_id, '')
                  )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_strategy_side_status
                ON paper_trade_orders (strategy_id, side, status, submitted_at)
                WHERE proposal_id <> ''
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_proposal_side_submitted
                ON paper_trade_orders (proposal_id, side, submitted_at)
                WHERE proposal_id <> ''
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_execution_decisions (
                    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_at TEXT NOT NULL,
                    tick_id TEXT NOT NULL DEFAULT '',
                    strategy_id TEXT NOT NULL DEFAULT '',
                    profile_id TEXT NOT NULL DEFAULT '',
                    timeframe TEXT NOT NULL DEFAULT '',
                    variant_id TEXT NOT NULL DEFAULT '',
                    exact_variant_id TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL DEFAULT '',
                    signal_seen INTEGER NOT NULL DEFAULT 0,
                    proposal_created INTEGER NOT NULL DEFAULT 0,
                    decision TEXT NOT NULL DEFAULT '',
                    block_reason TEXT NOT NULL DEFAULT '',
                    block_reason_detail TEXT NOT NULL DEFAULT '',
                    order_id TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_candidate_time
                ON paper_execution_decisions (
                    strategy_id, profile_id, timeframe, exact_variant_id, decision_at DESC
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_decision_reason
                ON paper_execution_decisions (decision, block_reason, decision_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_tick_symbol
                ON paper_execution_decisions (tick_id, symbol, decision_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS shadow_trade_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    tick_id TEXT NOT NULL,
                    proposed_at TEXT NOT NULL,
                    environment TEXT NOT NULL DEFAULT 'paper',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    source_environment TEXT NOT NULL DEFAULT 'shadow',
                    data_provider TEXT NOT NULL DEFAULT 'alpaca',
                    execution_provider TEXT NOT NULL DEFAULT 'shadow',
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    direction TEXT NOT NULL DEFAULT 'long',
                    status TEXT NOT NULL DEFAULT 'active',
                    action_bias TEXT NOT NULL DEFAULT 'watch',
                    opportunity_score REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    discovery_score REAL NOT NULL DEFAULT 0,
                    entry_price REAL NOT NULL,
                    entry_price_gbp REAL,
                    stop_loss_price REAL NOT NULL,
                    stop_loss_price_gbp REAL,
                    target_price REAL NOT NULL,
                    target_price_gbp REAL,
                    risk_pct REAL NOT NULL DEFAULT 0,
                    target_return_pct REAL NOT NULL DEFAULT 0,
                    holding_window_code TEXT NOT NULL,
                    holding_window_minutes INTEGER NOT NULL DEFAULT 0,
                    thesis TEXT NOT NULL DEFAULT '',
                    risks_json TEXT NOT NULL DEFAULT '[]',
                    note TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="shadow_trade_proposals",
                columns={
                    "strategy_id": "TEXT NOT NULL DEFAULT ''",
                    "strategy_family": "TEXT NOT NULL DEFAULT ''",
                    "profile_id": "TEXT NOT NULL DEFAULT ''",
                    "base_signal_score": "REAL NOT NULL DEFAULT 0",
                    "signal_score": "REAL NOT NULL DEFAULT 0",
                    "signal_confidence": "REAL NOT NULL DEFAULT 0",
                    "allocation_status": "TEXT NOT NULL DEFAULT ''",
                    "fitness_composite_score": "REAL",
                    "fitness_sample_weight": "REAL",
                    "fitness_checkpoints_evaluated": "INTEGER NOT NULL DEFAULT 0",
                    "suppress_threshold_used": "REAL",
                    "rationale": "TEXT NOT NULL DEFAULT ''",
                    "environment": "TEXT NOT NULL DEFAULT 'paper'",
                    "mode": "TEXT NOT NULL DEFAULT 'paper'",
                    "source_environment": "TEXT NOT NULL DEFAULT 'shadow'",
                    "data_provider": "TEXT NOT NULL DEFAULT 'alpaca'",
                    "execution_provider": "TEXT NOT NULL DEFAULT 'shadow'",
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_source_symbol_proposed_at
                ON shadow_trade_proposals (source, symbol, proposed_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_proposed_at
                ON shadow_trade_proposals (proposed_at DESC, proposal_id DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_score_window
                ON shadow_trade_proposals (proposed_at DESC, signal_score DESC, strategy_id, asset_class)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_base_score_window
                ON shadow_trade_proposals (proposed_at DESC, base_signal_score DESC, strategy_id, asset_class)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_strategy_training
                ON shadow_trade_proposals (strategy_id, proposed_at)
                WHERE strategy_id <> ''
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_env_source
                ON shadow_trade_proposals (environment, source_environment, mode, proposed_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_instrument
                ON shadow_trade_proposals (canonical_instrument_id, venue, proposed_at)
                WHERE canonical_instrument_id <> ''
                """
            )
            self._backfill_sqlite_instrument_metadata(
                connection,
                table_name="shadow_trade_proposals",
                timestamp_column="proposed_at",
                has_broker=False,
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS shadow_trade_outcomes (
                    proposal_id TEXT NOT NULL,
                    checkpoint_code TEXT NOT NULL,
                    environment TEXT NOT NULL DEFAULT 'paper',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    source_environment TEXT NOT NULL DEFAULT 'shadow',
                    data_provider TEXT NOT NULL DEFAULT 'alpaca',
                    execution_provider TEXT NOT NULL DEFAULT 'shadow',
                    checkpoint_minutes INTEGER NOT NULL DEFAULT 0,
                    due_at TEXT NOT NULL,
                    evaluated_at TEXT,
                    outcome_status TEXT NOT NULL DEFAULT 'pending',
                    exit_price REAL,
                    exit_price_gbp REAL,
                    realized_return_pct REAL,
                    max_favorable_excursion_pct REAL,
                    max_adverse_excursion_pct REAL,
                    fitness_score REAL,
                    bars_observed INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (proposal_id, checkpoint_code)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_due_pending
                ON shadow_trade_outcomes (due_at, evaluated_at, outcome_status)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_evaluated_proposal
                ON shadow_trade_outcomes (proposal_id, checkpoint_minutes)
                WHERE evaluated_at IS NOT NULL
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="shadow_trade_outcomes",
                columns={
                    "environment": "TEXT NOT NULL DEFAULT 'paper'",
                    "mode": "TEXT NOT NULL DEFAULT 'paper'",
                    "source_environment": "TEXT NOT NULL DEFAULT 'shadow'",
                    "data_provider": "TEXT NOT NULL DEFAULT 'alpaca'",
                    "execution_provider": "TEXT NOT NULL DEFAULT 'shadow'",
                    "canonical_instrument_id": "TEXT NOT NULL DEFAULT ''",
                    "venue": "TEXT NOT NULL DEFAULT ''",
                    "venue_symbol": "TEXT NOT NULL DEFAULT ''",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_instrument_due
                ON shadow_trade_outcomes (canonical_instrument_id, venue, due_at)
                WHERE canonical_instrument_id <> ''
                """
            )
            self._backfill_sqlite_shadow_outcome_instrument_metadata(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_fitness_snapshots (
                    tick_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    environment TEXT NOT NULL DEFAULT 'paper',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    source_environment TEXT NOT NULL DEFAULT 'shadow',
                    broker_id TEXT NOT NULL DEFAULT 'alpaca_paper',
                    data_provider TEXT NOT NULL DEFAULT 'alpaca',
                    execution_provider TEXT NOT NULL DEFAULT 'shadow',
                    strategy_id TEXT NOT NULL,
                    strategy_family TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    checkpoint_code TEXT NOT NULL,
                    lookback_days INTEGER NOT NULL DEFAULT 0,
                    fitness_rank INTEGER NOT NULL DEFAULT 0,
                    evaluated_proposals INTEGER NOT NULL DEFAULT 0,
                    checkpoints_evaluated INTEGER NOT NULL DEFAULT 0,
                    win_count INTEGER NOT NULL DEFAULT 0,
                    loss_count INTEGER NOT NULL DEFAULT 0,
                    target_hit_count INTEGER NOT NULL DEFAULT 0,
                    stop_hit_count INTEGER NOT NULL DEFAULT 0,
                    time_exit_count INTEGER NOT NULL DEFAULT 0,
                    ambiguous_count INTEGER NOT NULL DEFAULT 0,
                    win_rate REAL NOT NULL DEFAULT 0,
                    loss_rate REAL NOT NULL DEFAULT 0,
                    target_hit_rate REAL NOT NULL DEFAULT 0,
                    stop_hit_rate REAL NOT NULL DEFAULT 0,
                    time_exit_rate REAL NOT NULL DEFAULT 0,
                    ambiguous_rate REAL NOT NULL DEFAULT 0,
                    avg_fitness_score REAL NOT NULL DEFAULT 0,
                    avg_realized_return_pct REAL NOT NULL DEFAULT 0,
                    avg_max_favorable_excursion_pct REAL NOT NULL DEFAULT 0,
                    avg_max_adverse_excursion_pct REAL NOT NULL DEFAULT 0,
                    avg_signal_score REAL NOT NULL DEFAULT 0,
                    avg_signal_confidence REAL NOT NULL DEFAULT 0,
                    avg_discovery_score REAL NOT NULL DEFAULT 0,
                    sample_weight REAL NOT NULL DEFAULT 0,
                    composite_fitness_score REAL NOT NULL DEFAULT 0,
                    first_proposed_at TEXT,
                    last_evaluated_at TEXT,
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (tick_id, strategy_id, asset_class, checkpoint_code)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_fitness_snapshots_rank
                ON strategy_fitness_snapshots (captured_at, fitness_rank, composite_fitness_score)
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="strategy_fitness_snapshots",
                columns={
                    "environment": "TEXT NOT NULL DEFAULT 'paper'",
                    "mode": "TEXT NOT NULL DEFAULT 'paper'",
                    "source_environment": "TEXT NOT NULL DEFAULT 'shadow'",
                    "broker_id": "TEXT NOT NULL DEFAULT 'alpaca_paper'",
                    "data_provider": "TEXT NOT NULL DEFAULT 'alpaca'",
                    "execution_provider": "TEXT NOT NULL DEFAULT 'shadow'",
                },
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_fitness_snapshots_env_source
                ON strategy_fitness_snapshots (environment, source_environment, mode, captured_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_promotions (
                    strategy_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'research_only',
                    research_only_profile INTEGER NOT NULL DEFAULT 0,
                    paper_execution_profile INTEGER NOT NULL DEFAULT 0,
                    paper_approved INTEGER NOT NULL DEFAULT 0,
                    live_approved INTEGER NOT NULL DEFAULT 0,
                    rejected INTEGER NOT NULL DEFAULT 0,
                    max_paper_notional_usd REAL NOT NULL DEFAULT 0,
                    max_open_trades INTEGER NOT NULL DEFAULT 0,
                    cooldown_minutes INTEGER NOT NULL DEFAULT 0,
                    recommendation TEXT NOT NULL DEFAULT '',
                    rejection_reason TEXT NOT NULL DEFAULT '',
                    blocker_reasons_json TEXT NOT NULL DEFAULT '[]',
                    replay_summary_json TEXT NOT NULL DEFAULT '{}',
                    paper_sim_summary_json TEXT NOT NULL DEFAULT '{}',
                    data_integrity_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    approved_at TEXT,
                    rejected_at TEXT,
                    PRIMARY KEY (strategy_id, profile_id)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_promotions_stage
                ON strategy_promotions (stage, updated_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_promotions_approval
                ON strategy_promotions (paper_approved, live_approved, rejected, updated_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS research_cycle_decisions (
                    cycle_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    symbol_universe_json TEXT NOT NULL DEFAULT '[]',
                    timeframe TEXT NOT NULL,
                    replay_window_start TEXT NOT NULL,
                    replay_window_end TEXT NOT NULL,
                    windows_tested_count INTEGER NOT NULL DEFAULT 0,
                    candidates_evaluated INTEGER NOT NULL DEFAULT 0,
                    signals_generated INTEGER NOT NULL DEFAULT 0,
                    proposals_created INTEGER NOT NULL DEFAULT 0,
                    outcomes_recorded INTEGER NOT NULL DEFAULT 0,
                    gross_return_summary_json TEXT NOT NULL DEFAULT '{}',
                    estimated_cost_assumptions_json TEXT NOT NULL DEFAULT '{}',
                    net_return_summary_json TEXT NOT NULL DEFAULT '{}',
                    win_rate_summary_json TEXT NOT NULL DEFAULT '{}',
                    sample_size_status TEXT NOT NULL DEFAULT '',
                    data_integrity_status TEXT NOT NULL DEFAULT '',
                    recommendation TEXT NOT NULL DEFAULT '',
                    blocker_reasons_json TEXT NOT NULL DEFAULT '[]',
                    source_environment TEXT NOT NULL DEFAULT 'backtest',
                    execution_provider TEXT NOT NULL DEFAULT 'simulator',
                    windows_used_json TEXT NOT NULL DEFAULT '[]',
                    timeframes_used_json TEXT NOT NULL DEFAULT '[]',
                    timeframes_skipped_json TEXT NOT NULL DEFAULT '[]',
                    paper_fitness_includes_backtest INTEGER NOT NULL DEFAULT 0,
                    live_fitness_includes_backtest INTEGER NOT NULL DEFAULT 0,
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (cycle_id, strategy_id, profile_id, timeframe)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_research_cycle_decisions_cycle
                ON research_cycle_decisions (cycle_id, created_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_research_cycle_decisions_latest
                ON research_cycle_decisions (created_at, recommendation, strategy_id, profile_id)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_variant_definitions (
                    variant_id TEXT PRIMARY KEY,
                    base_strategy_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    params_hash TEXT NOT NULL,
                    params_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    created_by TEXT NOT NULL DEFAULT '',
                    generation_reason TEXT NOT NULL DEFAULT '',
                    parent_variant_id TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    evaluation_status TEXT NOT NULL DEFAULT 'pending',
                    latest_evaluation_at TEXT,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_variant_definitions_identity
                ON strategy_variant_definitions (base_strategy_id, profile_id, timeframe, params_hash)
                """
            )
            self._ensure_sqlite_columns(
                connection,
                table_name="strategy_variant_definitions",
                columns={"enabled": "INTEGER NOT NULL DEFAULT 0"},
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_variant_definitions_status
                ON strategy_variant_definitions (base_strategy_id, evaluation_status, latest_evaluation_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_variant_evaluations (
                    evaluation_id TEXT PRIMARY KEY,
                    variant_id TEXT NOT NULL,
                    base_strategy_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    replay_id TEXT NOT NULL DEFAULT '',
                    cycle_id TEXT NOT NULL DEFAULT '',
                    dataset_id TEXT NOT NULL DEFAULT '',
                    asset_class TEXT NOT NULL DEFAULT '',
                    symbols_tested_json TEXT NOT NULL DEFAULT '[]',
                    sample_size INTEGER NOT NULL DEFAULT 0,
                    gross_return REAL NOT NULL DEFAULT 0,
                    net_return_after_costs REAL NOT NULL DEFAULT 0,
                    fees_cost REAL NOT NULL DEFAULT 0,
                    spread_cost REAL NOT NULL DEFAULT 0,
                    slippage_cost REAL NOT NULL DEFAULT 0,
                    win_rate REAL NOT NULL DEFAULT 0,
                    drawdown REAL,
                    baseline_variant_id TEXT NOT NULL DEFAULT '',
                    baseline_strategy_key TEXT NOT NULL DEFAULT '',
                    baseline_net_return_after_costs REAL NOT NULL DEFAULT 0,
                    baseline_win_rate REAL NOT NULL DEFAULT 0,
                    beats_baseline INTEGER NOT NULL DEFAULT 0,
                    beats_thresholds INTEGER NOT NULL DEFAULT 0,
                    recommended_status TEXT NOT NULL DEFAULT 'rejected',
                    evaluated_at TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_variant_evaluations_variant
                ON strategy_variant_evaluations (variant_id, evaluated_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_strategy_variant_evaluations_strategy
                ON strategy_variant_evaluations (base_strategy_id, profile_id, timeframe, evaluated_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS replay_progress_cursors (
                    bucket TEXT PRIMARY KEY,
                    last_replayed_until TEXT NOT NULL,
                    last_selected_window_hash TEXT NOT NULL DEFAULT '',
                    last_research_cycle_id TEXT NOT NULL DEFAULT '',
                    last_updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_replay_progress_cursors_updated
                ON replay_progress_cursors (last_updated_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS attention_alerts (
                    event_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'warning',
                    event_type TEXT NOT NULL,
                    strategy_id TEXT NOT NULL DEFAULT '',
                    profile_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    evidence_summary_json TEXT NOT NULL DEFAULT '{}',
                    recommended_action TEXT NOT NULL DEFAULT '',
                    approval_request_id TEXT NOT NULL DEFAULT '',
                    requires_attention INTEGER NOT NULL DEFAULT 0,
                    attention_status TEXT NOT NULL DEFAULT 'open',
                    first_slack_sent_at TEXT,
                    last_slack_sent_at TEXT,
                    next_slack_due_at TEXT,
                    slack_send_count INTEGER NOT NULL DEFAULT 0,
                    slack_sent INTEGER NOT NULL DEFAULT 0,
                    slack_error TEXT NOT NULL DEFAULT '',
                    resolved_at TEXT,
                    resolved_reason TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_attention_alerts_due
                ON attention_alerts (requires_attention, attention_status, next_slack_due_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_attention_alerts_approval
                ON attention_alerts (approval_request_id, attention_status, updated_at)
                """
            )

    def _ensure_postgres_schema(self) -> None:
        max_attempts = 3
        backoff_seconds = 0.25
        for attempt in range(1, max_attempts + 1):
            self._log_startup_db_diagnostic(
                startup_phase="postgres_schema_bootstrap",
                db_operation="ensure_postgres_schema",
                transaction_boundary="attempt_start",
                retry_count=attempt - 1,
                lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
            )
            try:
                self._ensure_postgres_schema_once()
                self.schema_bootstrap_completed = True
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="ensure_postgres_schema",
                    transaction_boundary="attempt_commit",
                    retry_count=attempt - 1,
                    lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                )
                return
            except Exception as exc:
                if self._is_postgres_bootstrap_lock_timeout(exc):
                    self._verify_postgres_startup_without_bootstrap()
                    self._log_startup_db_diagnostic(
                        startup_phase="postgres_schema_bootstrap",
                        db_operation="ensure_postgres_schema",
                        transaction_boundary="lock_timeout_verified_existing_schema",
                        retry_count=attempt - 1,
                        lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    return
                if (
                    not self._is_postgres_deadlock_error(exc)
                    or attempt >= max_attempts
                ):
                    self._log_startup_db_diagnostic(
                        startup_phase="postgres_schema_bootstrap",
                        db_operation="ensure_postgres_schema",
                        transaction_boundary="attempt_failed",
                        retry_count=attempt - 1,
                        lock_wait_context=(
                            "pg_advisory_xact_lock(centaur_usage_schema)"
                        ),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    raise
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="ensure_postgres_schema",
                    transaction_boundary="deadlock_retry_scheduled",
                    retry_count=attempt,
                    lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                    error=f"{type(exc).__name__}: {exc}",
                )
                sleep(backoff_seconds * attempt)

    def _verify_postgres_read_only_startup(self) -> None:
        started_at = monotonic()
        self._log_startup_db_diagnostic(
            startup_phase="postgres_read_only_startup",
            db_operation="verify_postgres_read_only_startup",
            transaction_boundary="attempt_start",
            retry_count=0,
            lock_wait_context="-",
        )
        with self._connect_postgres(apply_schema=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_schema()")
                cursor.fetchone()
                self._verify_postgres_read_only_schema_access(cursor)
        self._log_startup_db_diagnostic(
            startup_phase="postgres_read_only_startup",
            db_operation="verify_postgres_read_only_startup",
            transaction_boundary="attempt_commit",
            retry_count=0,
            lock_wait_context=f"elapsed_ms={int((monotonic() - started_at) * 1000)}",
        )

    def _verify_postgres_write_enabled_startup(self) -> None:
        started_at = monotonic()
        self._log_startup_db_diagnostic(
            startup_phase="postgres_write_enabled_startup",
            db_operation="verify_postgres_write_enabled_startup",
            transaction_boundary="attempt_start",
            retry_count=0,
            lock_wait_context="-",
        )
        with self._connect_postgres(apply_schema=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_schema()")
                cursor.fetchone()
                self._verify_postgres_write_enabled_schema_access(cursor)
        self._log_startup_db_diagnostic(
            startup_phase="postgres_write_enabled_startup",
            db_operation="verify_postgres_write_enabled_startup",
            transaction_boundary="attempt_commit",
            retry_count=0,
            lock_wait_context=f"elapsed_ms={int((monotonic() - started_at) * 1000)}",
        )

    def _verify_postgres_startup_without_bootstrap(self) -> None:
        if self.read_only:
            self._verify_postgres_read_only_startup()
            return
        self._verify_postgres_write_enabled_startup()

    def _verify_postgres_read_only_schema_access(self, cursor) -> None:
        required_schemas = sorted(
            {
                self._postgres_core_schema_name(),
                self._postgres_execution_schema_name(),
            }
        )
        cursor.execute(
            """
            SELECT schema_name
            FROM information_schema.schemata
            WHERE schema_name = ANY(%s)
            """,
            (required_schemas,),
        )
        available = {
            str(row[0] or "")
            for row in cursor.fetchall()
        }
        missing = [schema_name for schema_name in required_schemas if schema_name not in available]
        if missing:
            detail = ", ".join(missing)
            raise RuntimeError(
                "Read-only PostgreSQL report startup requires existing operations schemas; "
                f"missing schema(s): {detail}. "
                "Run a write-capable Centaur command to bootstrap the schema before using read-only reports."
            )

    def _verify_postgres_write_enabled_schema_access(self, cursor) -> None:
        self._verify_postgres_read_only_schema_access(cursor)
        required_tables = (
            "strategy_variant_definitions",
            "strategy_variant_evaluations",
            "market_data_historical_bars",
        )
        search_path = self._postgres_search_path_schemas(scope="execution")
        cursor.execute(
            """
            SELECT table_schema, table_name
            FROM information_schema.tables
            WHERE table_schema = ANY(%s) AND table_name = ANY(%s)
            """,
            (search_path, list(required_tables)),
        )
        available = {
            (str(row[0] or ""), str(row[1] or ""))
            for row in cursor.fetchall()
        }
        missing = [
            table_name
            for table_name in required_tables
            if not any(found_table == table_name for _schema_name, found_table in available)
        ]
        if missing:
            detail = ", ".join(missing)
            raise RuntimeError(
                "Write-enabled PostgreSQL diagnosis startup requires existing research tables; "
                f"missing table(s): {detail}. "
                "Run a write-capable Centaur bootstrap command once, then retry the diagnosis."
            )

    def _ensure_postgres_schema_once(self) -> None:
        with self._connect_postgres(apply_schema=False) as connection:
            with connection.cursor() as cursor:
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="acquire_schema_bootstrap_lock",
                    transaction_boundary="transaction_open",
                    retry_count=0,
                    lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                )
                cursor.execute(
                    "SET LOCAL lock_timeout = %s",
                    (f"{int(self.bootstrap_lock_timeout_ms)}ms",),
                )
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('centaur_usage_schema'))"
                )
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="ensure_postgres_namespace",
                    transaction_boundary="lock_acquired",
                    retry_count=0,
                    lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                )
                self._ensure_postgres_namespace(cursor)
                # Skip no-op additive DDL so bootstrap takes no exclusive table
                # locks when the schema is already current (see class docstring).
                cursor = _CatalogGuardedBootstrapCursor(cursor)
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="schema_bootstrap_ddl",
                    transaction_boundary="ddl_begin",
                    retry_count=0,
                    lock_wait_context="pg_advisory_xact_lock(centaur_usage_schema)",
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS api_request_events (
                        id BIGSERIAL PRIMARY KEY,
                        usage_date DATE NOT NULL,
                        requested_at TIMESTAMPTZ NOT NULL,
                        tick_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        endpoint TEXT NOT NULL,
                        request_count INTEGER NOT NULL DEFAULT 1,
                        success_count INTEGER NOT NULL DEFAULT 0,
                        error_count INTEGER NOT NULL DEFAULT 0,
                        input_units INTEGER NOT NULL DEFAULT 0,
                        output_units INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        currency TEXT NOT NULL DEFAULT 'USD',
                        notes TEXT,
                        metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_api_request_events_tick_id
                    ON api_request_events (tick_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_api_request_events_usage_date_source
                    ON api_request_events (usage_date, source)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_api_request_events_tick_usage
                    ON api_request_events (tick_id, usage_date, source)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS api_daily_usage (
                        usage_date DATE NOT NULL,
                        source TEXT NOT NULL,
                        request_count INTEGER NOT NULL DEFAULT 0,
                        success_count INTEGER NOT NULL DEFAULT 0,
                        error_count INTEGER NOT NULL DEFAULT 0,
                        input_units INTEGER NOT NULL DEFAULT 0,
                        output_units INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        updated_at TIMESTAMPTZ NOT NULL,
                        PRIMARY KEY (usage_date, source)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS control_tick_runs (
                        tick_id TEXT PRIMARY KEY,
                        started_at TIMESTAMPTZ NOT NULL,
                        ended_at TIMESTAMPTZ NOT NULL,
                        status TEXT NOT NULL,
                        duration_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
                        step_count INTEGER NOT NULL DEFAULT 0,
                        error_count INTEGER NOT NULL DEFAULT 0,
                        tick_api_request_count INTEGER NOT NULL DEFAULT 0,
                        tick_estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        daily_api_request_count INTEGER NOT NULL DEFAULT 0,
                        daily_estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        budget_status TEXT NOT NULL,
                        operations_backend TEXT NOT NULL,
                        last_error TEXT,
                        step_profiles_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        state_snapshot_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_control_tick_runs_started_at
                    ON control_tick_runs (started_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_control_tick_runs_account_started_at
                    ON control_tick_runs (started_at ASC)
                    WHERE state_snapshot_json ? 'alpaca_account'
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_router_intents (
                        id BIGSERIAL PRIMARY KEY,
                        tick_id TEXT NOT NULL,
                        recorded_at TIMESTAMPTZ NOT NULL,
                        environment TEXT NOT NULL DEFAULT 'paper',
                        mode TEXT NOT NULL DEFAULT 'paper',
                        lane TEXT NOT NULL,
                        action TEXT NOT NULL,
                        broker_id TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT '',
                        strategy_id TEXT NOT NULL DEFAULT '',
                        symbol TEXT NOT NULL DEFAULT '',
                        order_id TEXT NOT NULL DEFAULT '',
                        canonical_instrument_id TEXT NOT NULL DEFAULT '',
                        venue TEXT NOT NULL DEFAULT '',
                        venue_symbol TEXT NOT NULL DEFAULT '',
                        intended_order_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_router_intents_recorded
                    ON execution_router_intents (recorded_at DESC, id DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_router_intents_mode_status
                    ON execution_router_intents (mode, status, recorded_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_router_intents_tick
                    ON execution_router_intents (tick_id, recorded_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS notification_events (
                        id BIGSERIAL PRIMARY KEY,
                        tick_id TEXT NOT NULL,
                        sent_at TIMESTAMPTZ NOT NULL,
                        channel TEXT NOT NULL,
                        event_key TEXT NOT NULL,
                        level TEXT NOT NULL DEFAULT 'info',
                        summary TEXT NOT NULL DEFAULT '',
                        detail TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'unknown',
                        error TEXT NOT NULL DEFAULT '',
                        metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_notification_events_key_sent
                    ON notification_events (channel, event_key, status, sent_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_notification_events_sent
                    ON notification_events (sent_at DESC, id DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_protection_state (
                        session_date DATE PRIMARY KEY,
                        market_open_at TIMESTAMPTZ NOT NULL,
                        baseline_tick_id TEXT NOT NULL,
                        baseline_equity DOUBLE PRECISION NOT NULL DEFAULT 0,
                        first_checked_at TIMESTAMPTZ NOT NULL,
                        last_tick_id TEXT NOT NULL,
                        last_checked_at TIMESTAMPTZ NOT NULL,
                        latest_equity DOUBLE PRECISION NOT NULL DEFAULT 0,
                        equity_drawdown_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        max_daily_drawdown_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        system_status TEXT NOT NULL DEFAULT 'active',
                        protection_triggered_at TIMESTAMPTZ,
                        stale_orders_reaped_count INTEGER NOT NULL DEFAULT 0,
                        notes TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_daily_protection_state_status
                    ON daily_protection_state (session_date, system_status)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS broker_daily_protection_state (
                        session_date DATE NOT NULL,
                        broker_id TEXT NOT NULL,
                        market_open_at TIMESTAMPTZ NOT NULL,
                        baseline_tick_id TEXT NOT NULL,
                        baseline_equity DOUBLE PRECISION NOT NULL DEFAULT 0,
                        first_checked_at TIMESTAMPTZ NOT NULL,
                        last_tick_id TEXT NOT NULL,
                        last_checked_at TIMESTAMPTZ NOT NULL,
                        latest_equity DOUBLE PRECISION NOT NULL DEFAULT 0,
                        equity_drawdown_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        max_daily_drawdown_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        system_status TEXT NOT NULL DEFAULT 'active',
                        protection_triggered_at TIMESTAMPTZ,
                        stale_orders_reaped_count INTEGER NOT NULL DEFAULT 0,
                        notes TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (session_date, broker_id)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_broker_daily_protection_state_status
                    ON broker_daily_protection_state (broker_id, session_date, system_status)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_threshold_adaptive_state (
                        state_id TEXT PRIMARY KEY,
                        effective_threshold DOUBLE PRECISION NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL,
                        source_tick_id TEXT NOT NULL DEFAULT '',
                        reason TEXT NOT NULL DEFAULT '',
                        advice_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS broker_account_snapshots (
                        tick_id TEXT NOT NULL,
                        broker_id TEXT NOT NULL,
                        captured_at TIMESTAMPTZ NOT NULL,
                        account_status TEXT NOT NULL DEFAULT '',
                        currency TEXT NOT NULL DEFAULT 'USD',
                        equity DOUBLE PRECISION,
                        cash DOUBLE PRECISION,
                        buying_power DOUBLE PRECISION,
                        portfolio_value DOUBLE PRECISION,
                        last_equity DOUBLE PRECISION,
                        position_market_value DOUBLE PRECISION,
                        open_position_unrealized_pl DOUBLE PRECISION,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, broker_id)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_broker_captured
                    ON broker_account_snapshots (broker_id, captured_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_captured
                    ON broker_account_snapshots (captured_at DESC, broker_id ASC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_broker_account_snapshots_high_water
                    ON broker_account_snapshots (broker_id, equity DESC, captured_at ASC)
                    WHERE equity IS NOT NULL
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS market_data_latest_bars (
                        tick_id TEXT NOT NULL,
                        captured_at TIMESTAMPTZ NOT NULL,
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        bar_timestamp TIMESTAMPTZ,
                        open_price DOUBLE PRECISION,
                        high_price DOUBLE PRECISION,
                        low_price DOUBLE PRECISION,
                        close_price DOUBLE PRECISION,
                        volume BIGINT,
                        trade_count BIGINT,
                        vwap DOUBLE PRECISION,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, source, symbol)
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS quote_currency TEXT NOT NULL DEFAULT 'USD'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS asset_class TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS usd_to_gbp_rate DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS open_price_gbp DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS high_price_gbp DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS low_price_gbp DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_latest_bars
                    ADD COLUMN IF NOT EXISTS close_price_gbp DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_symbol_timestamp
                    ON market_data_latest_bars (symbol, bar_timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_window
                    ON market_data_latest_bars (source, symbol, captured_at)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_instrument
                    ON market_data_latest_bars (canonical_instrument_id, source, captured_at DESC)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                # Serves `get_previous_bars` (heartbeat `market.scan` ranking), which
                # filters/orders on COALESCE(bar_timestamp, captured_at). Without it
                # each symbol lookup sorted that symbol's full bar history (~5 min/tick
                # at 3.4M rows on 2026-11-28). On an existing large table, build it first
                # with CREATE INDEX CONCURRENTLY: this bootstrap statement runs inside
                # the advisory-locked transaction and would block bar writes while it
                # builds. Read-path only; no rows are changed.
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_latest_bars_effective_ts
                    ON market_data_latest_bars (
                        source, symbol, (COALESCE(bar_timestamp, captured_at)) DESC, captured_at DESC
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS market_data_historical_bars (
                        batch_id TEXT NOT NULL,
                        captured_at TIMESTAMPTZ NOT NULL,
                        source TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        canonical_instrument_id TEXT NOT NULL DEFAULT '',
                        venue TEXT NOT NULL DEFAULT '',
                        venue_symbol TEXT NOT NULL DEFAULT '',
                        symbol TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        bar_timestamp TIMESTAMPTZ NOT NULL,
                        quote_currency TEXT NOT NULL DEFAULT 'USD',
                        usd_to_gbp_rate DOUBLE PRECISION,
                        open_price DOUBLE PRECISION,
                        high_price DOUBLE PRECISION,
                        low_price DOUBLE PRECISION,
                        close_price DOUBLE PRECISION,
                        open_price_gbp DOUBLE PRECISION,
                        high_price_gbp DOUBLE PRECISION,
                        low_price_gbp DOUBLE PRECISION,
                        close_price_gbp DOUBLE PRECISION,
                        volume BIGINT,
                        trade_count BIGINT,
                        vwap DOUBLE PRECISION,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (source, symbol, timeframe, bar_timestamp)
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_historical_bars
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_historical_bars
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE market_data_historical_bars
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_historical_bars_symbol_timeframe_timestamp
                    ON market_data_historical_bars (symbol, timeframe, bar_timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_market_data_historical_bars_instrument_timeframe
                    ON market_data_historical_bars (canonical_instrument_id, timeframe, bar_timestamp DESC)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fx_reference_rates (
                        source TEXT NOT NULL,
                        provider_date DATE NOT NULL,
                        fetched_at TIMESTAMPTZ NOT NULL,
                        base_currency TEXT NOT NULL,
                        usd_per_eur DOUBLE PRECISION NOT NULL,
                        gbp_per_eur DOUBLE PRECISION NOT NULL,
                        usd_to_gbp DOUBLE PRECISION NOT NULL,
                        gbp_to_usd DOUBLE PRECISION NOT NULL,
                        mode TEXT NOT NULL,
                        raw_payload TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (source, provider_date)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_fx_reference_rates_fetched_at
                    ON fx_reference_rates (fetched_at)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_fx_reference_rates_source_fetched
                    ON fx_reference_rates (source, fetched_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS discovery_candidates (
                        tick_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        rank INTEGER NOT NULL,
                        selected BOOLEAN NOT NULL DEFAULT FALSE,
                        discovery_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        close_price DOUBLE PRECISION,
                        close_price_gbp DOUBLE PRECISION,
                        previous_close_price DOUBLE PRECISION,
                        movement_pct DOUBLE PRECISION,
                        volume BIGINT,
                        trade_count BIGINT,
                        bar_timestamp TIMESTAMPTZ,
                        note TEXT NOT NULL DEFAULT '',
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, source, symbol)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS slow_enrichment_jobs (
                        job_id TEXT PRIMARY KEY,
                        work_key TEXT NOT NULL DEFAULT '',
                        tick_id TEXT NOT NULL,
                        queued_at TIMESTAMPTZ NOT NULL,
                        expires_at TIMESTAMPTZ,
                        status TEXT NOT NULL DEFAULT 'pending',
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        asset_class TEXT NOT NULL DEFAULT '',
                        rank INTEGER NOT NULL DEFAULT 0,
                        discovery_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        bar_timestamp TIMESTAMPTZ,
                        claimed_at TIMESTAMPTZ,
                        processed_at TIMESTAMPTZ,
                        retry_at TIMESTAMPTZ,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT '',
                        candidate_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE slow_enrichment_jobs
                    ADD COLUMN IF NOT EXISTS work_key TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE slow_enrichment_jobs
                    ADD COLUMN IF NOT EXISTS retry_at TIMESTAMPTZ
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE slow_enrichment_jobs
                    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_status_queued
                    ON slow_enrichment_jobs (status, queued_at)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_tick_symbol
                    ON slow_enrichment_jobs (tick_id, source, symbol)
                    """
                )
                cursor.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET work_key = source || ':' || UPPER(symbol)
                    WHERE work_key = ''
                    """
                )
                cursor.execute(
                    """
                    DELETE FROM slow_enrichment_jobs
                    WHERE ctid NOT IN (
                        SELECT ctid
                        FROM (
                            SELECT DISTINCT ON (work_key) ctid
                            FROM slow_enrichment_jobs
                            WHERE work_key <> ''
                            ORDER BY work_key, queued_at DESC, job_id DESC
                        ) deduped
                    )
                    AND work_key <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_slow_enrichment_jobs_work_key_unique
                    ON slow_enrichment_jobs (work_key)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS slow_enrichment_results (
                        job_id TEXT PRIMARY KEY,
                        tick_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        processed_at TIMESTAMPTZ NOT NULL,
                        trade_authority TEXT NOT NULL DEFAULT 'none',
                        technical_context_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        result_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_slow_enrichment_results_tick_symbol
                    ON slow_enrichment_results (tick_id, source, symbol)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS gemini_candidate_analyses (
                        tick_id TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        action_bias TEXT NOT NULL,
                        opportunity_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
                        thesis TEXT NOT NULL DEFAULT '',
                        risks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, symbol)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_candidate_signals (
                        tick_id TEXT NOT NULL,
                        strategy_id TEXT NOT NULL,
                        strategy_family TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        direction TEXT NOT NULL DEFAULT 'long',
                        signal_rank INTEGER NOT NULL DEFAULT 0,
                        signal_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
                        entry_price DOUBLE PRECISION NOT NULL,
                        entry_price_gbp DOUBLE PRECISION,
                        stop_loss_price DOUBLE PRECISION NOT NULL,
                        stop_loss_price_gbp DOUBLE PRECISION,
                        target_price DOUBLE PRECISION NOT NULL,
                        target_price_gbp DOUBLE PRECISION,
                        risk_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        target_return_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        holding_window_code TEXT NOT NULL,
                        holding_window_minutes INTEGER NOT NULL DEFAULT 0,
                        movement_pct DOUBLE PRECISION,
                        discovery_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        rationale TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT '',
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, strategy_id, source, symbol)
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_candidate_signals
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_candidate_signals
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_candidate_signals
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_tick_id_score
                    ON strategy_candidate_signals (tick_id, signal_score DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_tick_strategy
                    ON strategy_candidate_signals (tick_id, strategy_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_candidate_signals_instrument
                    ON strategy_candidate_signals (canonical_instrument_id, strategy_id, tick_id)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS paper_trade_orders (
                        order_id TEXT PRIMARY KEY,
                        tick_id TEXT NOT NULL,
                        captured_at TIMESTAMPTZ NOT NULL,
                        submitted_at TIMESTAMPTZ,
                        updated_at TIMESTAMPTZ,
                        environment TEXT NOT NULL DEFAULT 'paper',
                        mode TEXT NOT NULL DEFAULT 'paper',
                        source_environment TEXT NOT NULL DEFAULT 'shadow',
                        broker_id TEXT NOT NULL DEFAULT 'alpaca_paper',
                        data_provider TEXT NOT NULL DEFAULT 'alpaca',
                        execution_provider TEXT NOT NULL DEFAULT 'alpaca_paper',
                        client_order_id TEXT NOT NULL DEFAULT '',
                        proposal_id TEXT NOT NULL DEFAULT '',
                        strategy_id TEXT NOT NULL DEFAULT '',
                        strategy_family TEXT NOT NULL DEFAULT '',
                        profile_id TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT '',
                        symbol TEXT NOT NULL,
                        asset_class TEXT NOT NULL DEFAULT '',
                        side TEXT NOT NULL DEFAULT '',
                        order_type TEXT NOT NULL DEFAULT '',
                        time_in_force TEXT NOT NULL DEFAULT '',
                        order_class TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT '',
                        is_open BOOLEAN NOT NULL DEFAULT FALSE,
                        qty DOUBLE PRECISION,
                        filled_qty DOUBLE PRECISION,
                        notional_usd DOUBLE PRECISION,
                        filled_avg_price DOUBLE PRECISION,
                        limit_price DOUBLE PRECISION,
                        stop_price DOUBLE PRECISION,
                        take_profit_price DOUBLE PRECISION,
                        stop_loss_price DOUBLE PRECISION,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS environment TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS source_environment TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS broker_id TEXT NOT NULL DEFAULT 'alpaca_paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS data_provider TEXT NOT NULL DEFAULT 'alpaca'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS execution_provider TEXT NOT NULL DEFAULT 'alpaca_paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE paper_trade_orders
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_captured_at
                    ON paper_trade_orders (captured_at DESC, status)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_symbol
                    ON paper_trade_orders (symbol, submitted_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_activity
                    ON paper_trade_orders ((COALESCE(submitted_at, captured_at)), order_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_broker_activity
                    ON paper_trade_orders (broker_id, (COALESCE(submitted_at, captured_at)), order_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_env_broker_activity
                    ON paper_trade_orders (environment, mode, broker_id, (COALESCE(submitted_at, captured_at)) DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_instrument_activity
                    ON paper_trade_orders (canonical_instrument_id, venue, (COALESCE(submitted_at, captured_at)) DESC)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                self._backfill_postgres_instrument_metadata(
                    cursor,
                    table_name="paper_trade_orders",
                    has_broker=True,
                )
                cursor.execute(
                    """
                    UPDATE paper_trade_orders
                    SET environment = 'live',
                        mode = 'live',
                        source_environment = CASE
                            WHEN proposal_id <> '' THEN 'paper'
                            ELSE 'live'
                        END,
                        execution_provider = broker_id
                    WHERE broker_id LIKE '%_live'
                      AND (
                          COALESCE(environment, '') <> 'live'
                          OR COALESCE(mode, '') <> 'live'
                          OR COALESCE(source_environment, '') <> CASE
                              WHEN proposal_id <> '' THEN 'paper'
                              ELSE 'live'
                          END
                          OR COALESCE(execution_provider, '') <> COALESCE(broker_id, '')
                      )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_strategy_side_status
                    ON paper_trade_orders (strategy_id, side, status, submitted_at DESC)
                    WHERE proposal_id <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_trade_orders_proposal_side_submitted
                    ON paper_trade_orders (proposal_id, side, submitted_at DESC)
                    WHERE proposal_id <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS paper_execution_decisions (
                        decision_id BIGSERIAL PRIMARY KEY,
                        decision_at TIMESTAMPTZ NOT NULL,
                        tick_id TEXT NOT NULL DEFAULT '',
                        strategy_id TEXT NOT NULL DEFAULT '',
                        profile_id TEXT NOT NULL DEFAULT '',
                        timeframe TEXT NOT NULL DEFAULT '',
                        variant_id TEXT NOT NULL DEFAULT '',
                        exact_variant_id TEXT NOT NULL DEFAULT '',
                        symbol TEXT NOT NULL DEFAULT '',
                        signal_seen BOOLEAN NOT NULL DEFAULT FALSE,
                        proposal_created BOOLEAN NOT NULL DEFAULT FALSE,
                        decision TEXT NOT NULL DEFAULT '',
                        block_reason TEXT NOT NULL DEFAULT '',
                        block_reason_detail TEXT NOT NULL DEFAULT '',
                        order_id TEXT NOT NULL DEFAULT '',
                        metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_candidate_time
                    ON paper_execution_decisions (
                        strategy_id, profile_id, timeframe, exact_variant_id, decision_at DESC
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_decision_reason
                    ON paper_execution_decisions (decision, block_reason, decision_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_paper_execution_decisions_tick_symbol
                    ON paper_execution_decisions (tick_id, symbol, decision_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shadow_trade_proposals (
                        proposal_id TEXT PRIMARY KEY,
                        tick_id TEXT NOT NULL,
                        proposed_at TIMESTAMPTZ NOT NULL,
                        environment TEXT NOT NULL DEFAULT 'paper',
                        mode TEXT NOT NULL DEFAULT 'paper',
                        source_environment TEXT NOT NULL DEFAULT 'shadow',
                        data_provider TEXT NOT NULL DEFAULT 'alpaca',
                        execution_provider TEXT NOT NULL DEFAULT 'shadow',
                        source TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        direction TEXT NOT NULL DEFAULT 'long',
                        status TEXT NOT NULL DEFAULT 'active',
                        action_bias TEXT NOT NULL DEFAULT 'watch',
                        opportunity_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
                        discovery_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        entry_price DOUBLE PRECISION NOT NULL,
                        entry_price_gbp DOUBLE PRECISION,
                        stop_loss_price DOUBLE PRECISION NOT NULL,
                        stop_loss_price_gbp DOUBLE PRECISION,
                        target_price DOUBLE PRECISION NOT NULL,
                        target_price_gbp DOUBLE PRECISION,
                        risk_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        target_return_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        holding_window_code TEXT NOT NULL,
                        holding_window_minutes INTEGER NOT NULL DEFAULT 0,
                        thesis TEXT NOT NULL DEFAULT '',
                        risks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        note TEXT NOT NULL DEFAULT '',
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS environment TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS source_environment TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS data_provider TEXT NOT NULL DEFAULT 'alpaca'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS execution_provider TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS strategy_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS strategy_family TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS profile_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS base_signal_score DOUBLE PRECISION NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS signal_score DOUBLE PRECISION NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS signal_confidence DOUBLE PRECISION NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS allocation_status TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS fitness_composite_score DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS fitness_sample_weight DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS fitness_checkpoints_evaluated INTEGER NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS suppress_threshold_used DOUBLE PRECISION
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_proposals
                    ADD COLUMN IF NOT EXISTS rationale TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_source_symbol_proposed_at
                    ON shadow_trade_proposals (source, symbol, proposed_at)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_proposed_at
                    ON shadow_trade_proposals (proposed_at DESC, proposal_id DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_score_window
                    ON shadow_trade_proposals (proposed_at DESC, signal_score DESC, strategy_id, asset_class)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_base_score_window
                    ON shadow_trade_proposals (proposed_at DESC, base_signal_score DESC, strategy_id, asset_class)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_strategy_training
                    ON shadow_trade_proposals (strategy_id, proposed_at)
                    WHERE strategy_id <> ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_env_source
                    ON shadow_trade_proposals (environment, source_environment, mode, proposed_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_proposals_instrument
                    ON shadow_trade_proposals (canonical_instrument_id, venue, proposed_at DESC)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                self._backfill_postgres_instrument_metadata(
                    cursor,
                    table_name="shadow_trade_proposals",
                    has_broker=False,
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shadow_trade_outcomes (
                        proposal_id TEXT NOT NULL,
                        checkpoint_code TEXT NOT NULL,
                        environment TEXT NOT NULL DEFAULT 'paper',
                        mode TEXT NOT NULL DEFAULT 'paper',
                        source_environment TEXT NOT NULL DEFAULT 'shadow',
                        data_provider TEXT NOT NULL DEFAULT 'alpaca',
                        execution_provider TEXT NOT NULL DEFAULT 'shadow',
                        checkpoint_minutes INTEGER NOT NULL DEFAULT 0,
                        due_at TIMESTAMPTZ NOT NULL,
                        evaluated_at TIMESTAMPTZ,
                        outcome_status TEXT NOT NULL DEFAULT 'pending',
                        exit_price DOUBLE PRECISION,
                        exit_price_gbp DOUBLE PRECISION,
                        realized_return_pct DOUBLE PRECISION,
                        max_favorable_excursion_pct DOUBLE PRECISION,
                        max_adverse_excursion_pct DOUBLE PRECISION,
                        fitness_score DOUBLE PRECISION,
                        bars_observed INTEGER NOT NULL DEFAULT 0,
                        notes TEXT NOT NULL DEFAULT '',
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (proposal_id, checkpoint_code)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_due_pending
                    ON shadow_trade_outcomes (due_at, evaluated_at, outcome_status)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_evaluated_proposal
                    ON shadow_trade_outcomes (proposal_id, checkpoint_minutes)
                    WHERE evaluated_at IS NOT NULL
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS environment TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS source_environment TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS data_provider TEXT NOT NULL DEFAULT 'alpaca'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS execution_provider TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS canonical_instrument_id TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS venue TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE shadow_trade_outcomes
                    ADD COLUMN IF NOT EXISTS venue_symbol TEXT NOT NULL DEFAULT ''
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_shadow_trade_outcomes_instrument_due
                    ON shadow_trade_outcomes (canonical_instrument_id, venue, due_at)
                    WHERE canonical_instrument_id <> ''
                    """
                )
                self._backfill_postgres_shadow_outcome_instrument_metadata(cursor)
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_fitness_snapshots (
                        tick_id TEXT NOT NULL,
                        captured_at TIMESTAMPTZ NOT NULL,
                        environment TEXT NOT NULL DEFAULT 'paper',
                        mode TEXT NOT NULL DEFAULT 'paper',
                        source_environment TEXT NOT NULL DEFAULT 'shadow',
                        broker_id TEXT NOT NULL DEFAULT 'alpaca_paper',
                        data_provider TEXT NOT NULL DEFAULT 'alpaca',
                        execution_provider TEXT NOT NULL DEFAULT 'shadow',
                        strategy_id TEXT NOT NULL,
                        strategy_family TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        checkpoint_code TEXT NOT NULL,
                        lookback_days INTEGER NOT NULL DEFAULT 0,
                        fitness_rank INTEGER NOT NULL DEFAULT 0,
                        evaluated_proposals INTEGER NOT NULL DEFAULT 0,
                        checkpoints_evaluated INTEGER NOT NULL DEFAULT 0,
                        win_count INTEGER NOT NULL DEFAULT 0,
                        loss_count INTEGER NOT NULL DEFAULT 0,
                        target_hit_count INTEGER NOT NULL DEFAULT 0,
                        stop_hit_count INTEGER NOT NULL DEFAULT 0,
                        time_exit_count INTEGER NOT NULL DEFAULT 0,
                        ambiguous_count INTEGER NOT NULL DEFAULT 0,
                        win_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        loss_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        target_hit_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        stop_hit_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        time_exit_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        ambiguous_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_fitness_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_realized_return_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_max_favorable_excursion_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_max_adverse_excursion_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_signal_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_signal_confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
                        avg_discovery_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        sample_weight DOUBLE PRECISION NOT NULL DEFAULT 0,
                        composite_fitness_score DOUBLE PRECISION NOT NULL DEFAULT 0,
                        first_proposed_at TIMESTAMPTZ,
                        last_evaluated_at TIMESTAMPTZ,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (tick_id, strategy_id, asset_class, checkpoint_code)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_fitness_snapshots_rank
                    ON strategy_fitness_snapshots (captured_at DESC, fitness_rank, composite_fitness_score DESC)
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS environment TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS source_environment TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS broker_id TEXT NOT NULL DEFAULT 'alpaca_paper'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS data_provider TEXT NOT NULL DEFAULT 'alpaca'
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_fitness_snapshots
                    ADD COLUMN IF NOT EXISTS execution_provider TEXT NOT NULL DEFAULT 'shadow'
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_fitness_snapshots_env_source
                    ON strategy_fitness_snapshots (environment, source_environment, mode, captured_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_promotions (
                        strategy_id TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        stage TEXT NOT NULL DEFAULT 'research_only',
                        research_only_profile INTEGER NOT NULL DEFAULT 0,
                        paper_execution_profile INTEGER NOT NULL DEFAULT 0,
                        paper_approved INTEGER NOT NULL DEFAULT 0,
                        live_approved INTEGER NOT NULL DEFAULT 0,
                        rejected INTEGER NOT NULL DEFAULT 0,
                        max_paper_notional_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                        max_open_trades INTEGER NOT NULL DEFAULT 0,
                        cooldown_minutes INTEGER NOT NULL DEFAULT 0,
                        recommendation TEXT NOT NULL DEFAULT '',
                        rejection_reason TEXT NOT NULL DEFAULT '',
                        blocker_reasons_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        replay_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        paper_sim_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        data_integrity_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        updated_at TIMESTAMPTZ NOT NULL,
                        approved_at TIMESTAMPTZ,
                        rejected_at TIMESTAMPTZ,
                        PRIMARY KEY (strategy_id, profile_id)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_promotions_stage
                    ON strategy_promotions (stage, updated_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_promotions_approval
                    ON strategy_promotions (paper_approved, live_approved, rejected, updated_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS research_cycle_decisions (
                        cycle_id TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        strategy_id TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        symbol_universe_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        timeframe TEXT NOT NULL,
                        replay_window_start TIMESTAMPTZ NOT NULL,
                        replay_window_end TIMESTAMPTZ NOT NULL,
                        windows_tested_count INTEGER NOT NULL DEFAULT 0,
                        candidates_evaluated INTEGER NOT NULL DEFAULT 0,
                        signals_generated INTEGER NOT NULL DEFAULT 0,
                        proposals_created INTEGER NOT NULL DEFAULT 0,
                        outcomes_recorded INTEGER NOT NULL DEFAULT 0,
                        gross_return_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        estimated_cost_assumptions_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        net_return_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        win_rate_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        sample_size_status TEXT NOT NULL DEFAULT '',
                        data_integrity_status TEXT NOT NULL DEFAULT '',
                        recommendation TEXT NOT NULL DEFAULT '',
                        blocker_reasons_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        source_environment TEXT NOT NULL DEFAULT 'backtest',
                        execution_provider TEXT NOT NULL DEFAULT 'simulator',
                        windows_used_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        timeframes_used_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        timeframes_skipped_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        paper_fitness_includes_backtest INTEGER NOT NULL DEFAULT 0,
                        live_fitness_includes_backtest INTEGER NOT NULL DEFAULT 0,
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        PRIMARY KEY (cycle_id, strategy_id, profile_id, timeframe)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_research_cycle_decisions_cycle
                    ON research_cycle_decisions (cycle_id, created_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_research_cycle_decisions_latest
                    ON research_cycle_decisions (created_at DESC, recommendation, strategy_id, profile_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_variant_definitions (
                        variant_id TEXT PRIMARY KEY,
                        base_strategy_id TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        params_hash TEXT NOT NULL,
                        params_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL,
                        created_by TEXT NOT NULL DEFAULT '',
                        generation_reason TEXT NOT NULL DEFAULT '',
                        parent_variant_id TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 0,
                        evaluation_status TEXT NOT NULL DEFAULT 'pending',
                        latest_evaluation_at TIMESTAMPTZ,
                        notes TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_variant_definitions_identity
                    ON strategy_variant_definitions (base_strategy_id, profile_id, timeframe, params_hash)
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE strategy_variant_definitions
                    ADD COLUMN IF NOT EXISTS enabled INTEGER NOT NULL DEFAULT 0
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_variant_definitions_status
                    ON strategy_variant_definitions (base_strategy_id, evaluation_status, latest_evaluation_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_variant_evaluations (
                        evaluation_id TEXT PRIMARY KEY,
                        variant_id TEXT NOT NULL,
                        base_strategy_id TEXT NOT NULL,
                        profile_id TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        replay_id TEXT NOT NULL DEFAULT '',
                        cycle_id TEXT NOT NULL DEFAULT '',
                        dataset_id TEXT NOT NULL DEFAULT '',
                        asset_class TEXT NOT NULL DEFAULT '',
                        symbols_tested_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        sample_size INTEGER NOT NULL DEFAULT 0,
                        gross_return DOUBLE PRECISION NOT NULL DEFAULT 0,
                        net_return_after_costs DOUBLE PRECISION NOT NULL DEFAULT 0,
                        fees_cost DOUBLE PRECISION NOT NULL DEFAULT 0,
                        spread_cost DOUBLE PRECISION NOT NULL DEFAULT 0,
                        slippage_cost DOUBLE PRECISION NOT NULL DEFAULT 0,
                        win_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        drawdown DOUBLE PRECISION,
                        baseline_variant_id TEXT NOT NULL DEFAULT '',
                        baseline_strategy_key TEXT NOT NULL DEFAULT '',
                        baseline_net_return_after_costs DOUBLE PRECISION NOT NULL DEFAULT 0,
                        baseline_win_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
                        beats_baseline INTEGER NOT NULL DEFAULT 0,
                        beats_thresholds INTEGER NOT NULL DEFAULT 0,
                        recommended_status TEXT NOT NULL DEFAULT 'rejected',
                        evaluated_at TIMESTAMPTZ NOT NULL,
                        notes TEXT NOT NULL DEFAULT '',
                        raw_json JSONB NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_variant_evaluations_variant
                    ON strategy_variant_evaluations (variant_id, evaluated_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_strategy_variant_evaluations_strategy
                    ON strategy_variant_evaluations (base_strategy_id, profile_id, timeframe, evaluated_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS replay_progress_cursors (
                        bucket TEXT PRIMARY KEY,
                        last_replayed_until TIMESTAMPTZ NOT NULL,
                        last_selected_window_hash TEXT NOT NULL DEFAULT '',
                        last_research_cycle_id TEXT NOT NULL DEFAULT '',
                        last_updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_replay_progress_cursors_updated
                    ON replay_progress_cursors (last_updated_at DESC)
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS attention_alerts (
                        event_id TEXT PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL,
                        severity TEXT NOT NULL DEFAULT 'warning',
                        event_type TEXT NOT NULL,
                        strategy_id TEXT NOT NULL DEFAULT '',
                        profile_id TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL DEFAULT '',
                        evidence_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                        recommended_action TEXT NOT NULL DEFAULT '',
                        approval_request_id TEXT NOT NULL DEFAULT '',
                        requires_attention INTEGER NOT NULL DEFAULT 0,
                        attention_status TEXT NOT NULL DEFAULT 'open',
                        first_slack_sent_at TIMESTAMPTZ,
                        last_slack_sent_at TIMESTAMPTZ,
                        next_slack_due_at TIMESTAMPTZ,
                        slack_send_count INTEGER NOT NULL DEFAULT 0,
                        slack_sent INTEGER NOT NULL DEFAULT 0,
                        slack_error TEXT NOT NULL DEFAULT '',
                        resolved_at TIMESTAMPTZ,
                        resolved_reason TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_attention_alerts_due
                    ON attention_alerts (requires_attention, attention_status, next_slack_due_at)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_attention_alerts_approval
                    ON attention_alerts (approval_request_id, attention_status, updated_at DESC)
                    """
                )
                self._ensure_postgres_lane_layout(cursor)
                self._log_startup_db_diagnostic(
                    startup_phase="postgres_schema_bootstrap",
                    db_operation="schema_bootstrap_ddl",
                    transaction_boundary="ddl_end",
                    retry_count=0,
                    lock_wait_context=(
                        f"ddl_skipped_already_applied={cursor.ddl_skipped} "
                        f"ddl_executed_missing={cursor.ddl_executed}"
                    ),
                )

    def _ensure_postgres_lane_layout(self, cursor) -> None:
        if sql is None:  # pragma: no cover
            raise RuntimeError("psycopg2.sql is not available.")

        execution_schema = self._postgres_execution_schema_name()
        paper_schema = self._postgres_paper_schema_name()
        live_schema = self._postgres_live_schema_name()
        core_schema = self._postgres_core_schema_name()

        for schema_name in {paper_schema, live_schema, core_schema}:
            self._ensure_postgres_namespace(cursor, schema_name=schema_name)

        lane_table_pairs = (
            ("paper_trade_orders", paper_schema),
            ("paper_trade_orders", live_schema),
            ("broker_account_snapshots", paper_schema),
            ("broker_account_snapshots", live_schema),
        )
        for table_name, target_schema in lane_table_pairs:
            if target_schema == execution_schema:
                continue
            cursor.execute(
                sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {}.{} (LIKE {}.{} INCLUDING ALL)"
                ).format(
                    sql.Identifier(target_schema),
                    sql.Identifier(table_name),
                    sql.Identifier(execution_schema),
                    sql.Identifier(table_name),
                )
            )

        core_table_names = (
            "shadow_trade_proposals",
            "shadow_trade_outcomes",
            "strategy_fitness_snapshots",
        )
        for table_name in core_table_names:
            cursor.execute(
                sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {}.{} (LIKE {}.{} INCLUDING ALL)"
                ).format(
                    sql.Identifier(core_schema),
                    sql.Identifier(table_name),
                    sql.Identifier(execution_schema),
                    sql.Identifier(table_name),
                )
            )
        self._ensure_postgres_shadow_proposal_fitness_columns(
            cursor,
            schema_name=core_schema,
        )

    def _ensure_postgres_shadow_proposal_fitness_columns(
        self,
        cursor,
        *,
        schema_name: str,
    ) -> None:
        if sql is None:  # pragma: no cover
            raise RuntimeError("psycopg2.sql is not available.")
        table = sql.SQL("{}.{}").format(
            sql.Identifier(schema_name),
            sql.Identifier("shadow_trade_proposals"),
        )
        for column_name, column_type in (
            ("base_signal_score", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("allocation_status", "TEXT NOT NULL DEFAULT ''"),
            ("fitness_composite_score", "DOUBLE PRECISION"),
            ("fitness_sample_weight", "DOUBLE PRECISION"),
            ("fitness_checkpoints_evaluated", "INTEGER NOT NULL DEFAULT 0"),
            ("suppress_threshold_used", "DOUBLE PRECISION"),
        ):
            cursor.execute(
                sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} ").format(
                    table,
                    sql.Identifier(column_name),
                )
                + sql.SQL(column_type)
            )


    def _record_api_call_sqlite(self, payload: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO api_request_events (
                    usage_date,
                    requested_at,
                    tick_id,
                    source,
                    endpoint,
                    request_count,
                    success_count,
                    error_count,
                    input_units,
                    output_units,
                    estimated_cost_usd,
                    currency,
                    notes,
                    metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'USD', ?, ?)
                """,
                (
                    payload["usage_date"],
                    payload["requested_at"],
                    payload["tick_id"],
                    payload["source"],
                    payload["endpoint"],
                    payload["request_count"],
                    payload["success_count"],
                    payload["error_count"],
                    payload["input_units"],
                    payload["output_units"],
                    payload["estimated_cost_usd"],
                    payload["notes"],
                    payload["metadata_json"],
                ),
            )
            connection.execute(
                """
                INSERT INTO api_daily_usage (
                    usage_date,
                    source,
                    request_count,
                    success_count,
                    error_count,
                    input_units,
                    output_units,
                    estimated_cost_usd,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(usage_date, source) DO UPDATE SET
                    request_count = api_daily_usage.request_count + excluded.request_count,
                    success_count = api_daily_usage.success_count + excluded.success_count,
                    error_count = api_daily_usage.error_count + excluded.error_count,
                    input_units = api_daily_usage.input_units + excluded.input_units,
                    output_units = api_daily_usage.output_units + excluded.output_units,
                    estimated_cost_usd = api_daily_usage.estimated_cost_usd + excluded.estimated_cost_usd,
                    updated_at = excluded.updated_at
                """,
                (
                    payload["usage_date"],
                    payload["source"],
                    payload["request_count"],
                    payload["success_count"],
                    payload["error_count"],
                    payload["input_units"],
                    payload["output_units"],
                    payload["estimated_cost_usd"],
                    datetime.now().astimezone().isoformat(),
                ),
            )

    def _record_api_call_postgres(self, payload: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO api_request_events (
                        usage_date,
                        requested_at,
                        tick_id,
                        source,
                        endpoint,
                        request_count,
                        success_count,
                        error_count,
                        input_units,
                        output_units,
                        estimated_cost_usd,
                        currency,
                        notes,
                        metadata_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'USD', %s, %s::jsonb)
                    """,
                    (
                        payload["usage_date"],
                        payload["requested_at"],
                        payload["tick_id"],
                        payload["source"],
                        payload["endpoint"],
                        payload["request_count"],
                        payload["success_count"],
                        payload["error_count"],
                        payload["input_units"],
                        payload["output_units"],
                        payload["estimated_cost_usd"],
                        payload["notes"],
                        payload["metadata_json"],
                    ),
                )
                cursor.execute(
                    """
                    INSERT INTO api_daily_usage (
                        usage_date,
                        source,
                        request_count,
                        success_count,
                        error_count,
                        input_units,
                        output_units,
                        estimated_cost_usd,
                        updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(usage_date, source) DO UPDATE SET
                        request_count = api_daily_usage.request_count + EXCLUDED.request_count,
                        success_count = api_daily_usage.success_count + EXCLUDED.success_count,
                        error_count = api_daily_usage.error_count + EXCLUDED.error_count,
                        input_units = api_daily_usage.input_units + EXCLUDED.input_units,
                        output_units = api_daily_usage.output_units + EXCLUDED.output_units,
                        estimated_cost_usd = api_daily_usage.estimated_cost_usd + EXCLUDED.estimated_cost_usd,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        payload["usage_date"],
                        payload["source"],
                        payload["request_count"],
                        payload["success_count"],
                        payload["error_count"],
                        payload["input_units"],
                        payload["output_units"],
                        payload["estimated_cost_usd"],
                        datetime.now().astimezone(),
                    ),
                )

    def _record_tick_run_sqlite(self, payload: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO control_tick_runs (
                    tick_id,
                    started_at,
                    ended_at,
                    status,
                    duration_seconds,
                    step_count,
                    error_count,
                    tick_api_request_count,
                    tick_estimated_cost_usd,
                    daily_api_request_count,
                    daily_estimated_cost_usd,
                    budget_status,
                    operations_backend,
                    last_error,
                    step_profiles_json,
                    state_snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id) DO UPDATE SET
                    started_at = excluded.started_at,
                    ended_at = excluded.ended_at,
                    status = excluded.status,
                    duration_seconds = excluded.duration_seconds,
                    step_count = excluded.step_count,
                    error_count = excluded.error_count,
                    tick_api_request_count = excluded.tick_api_request_count,
                    tick_estimated_cost_usd = excluded.tick_estimated_cost_usd,
                    daily_api_request_count = excluded.daily_api_request_count,
                    daily_estimated_cost_usd = excluded.daily_estimated_cost_usd,
                    budget_status = excluded.budget_status,
                    operations_backend = excluded.operations_backend,
                    last_error = excluded.last_error,
                    step_profiles_json = excluded.step_profiles_json,
                    state_snapshot_json = excluded.state_snapshot_json
                """,
                (
                    payload["tick_id"],
                    payload["started_at"],
                    payload["ended_at"],
                    payload["status"],
                    payload["duration_seconds"],
                    payload["step_count"],
                    payload["error_count"],
                    payload["tick_api_request_count"],
                    payload["tick_estimated_cost_usd"],
                    payload["daily_api_request_count"],
                    payload["daily_estimated_cost_usd"],
                    payload["budget_status"],
                    payload["operations_backend"],
                    payload["last_error"],
                    payload["step_profiles_json"],
                    payload["state_snapshot_json"],
                ),
            )

    def _record_tick_run_postgres(self, payload: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO control_tick_runs (
                        tick_id,
                        started_at,
                        ended_at,
                        status,
                        duration_seconds,
                        step_count,
                        error_count,
                        tick_api_request_count,
                        tick_estimated_cost_usd,
                        daily_api_request_count,
                        daily_estimated_cost_usd,
                        budget_status,
                        operations_backend,
                        last_error,
                        step_profiles_json,
                        state_snapshot_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb
                    )
                    ON CONFLICT(tick_id) DO UPDATE SET
                        started_at = EXCLUDED.started_at,
                        ended_at = EXCLUDED.ended_at,
                        status = EXCLUDED.status,
                        duration_seconds = EXCLUDED.duration_seconds,
                        step_count = EXCLUDED.step_count,
                        error_count = EXCLUDED.error_count,
                        tick_api_request_count = EXCLUDED.tick_api_request_count,
                        tick_estimated_cost_usd = EXCLUDED.tick_estimated_cost_usd,
                        daily_api_request_count = EXCLUDED.daily_api_request_count,
                        daily_estimated_cost_usd = EXCLUDED.daily_estimated_cost_usd,
                        budget_status = EXCLUDED.budget_status,
                        operations_backend = EXCLUDED.operations_backend,
                        last_error = EXCLUDED.last_error,
                        step_profiles_json = EXCLUDED.step_profiles_json,
                        state_snapshot_json = EXCLUDED.state_snapshot_json
                    """,
                    (
                        payload["tick_id"],
                        payload["started_at"],
                        payload["ended_at"],
                        payload["status"],
                        payload["duration_seconds"],
                        payload["step_count"],
                        payload["error_count"],
                        payload["tick_api_request_count"],
                        payload["tick_estimated_cost_usd"],
                        payload["daily_api_request_count"],
                        payload["daily_estimated_cost_usd"],
                        payload["budget_status"],
                        payload["operations_backend"],
                        payload["last_error"],
                        payload["step_profiles_json"],
                        payload["state_snapshot_json"],
                    ),
                )

    def _record_execution_router_intent_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO execution_router_intents (
                    tick_id, recorded_at, environment, mode, lane, action,
                    broker_id, status, strategy_id, symbol, order_id,
                    canonical_instrument_id, venue, venue_symbol, intended_order_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["tick_id"],
                    row["recorded_at"],
                    row["environment"],
                    row["mode"],
                    row["lane"],
                    row["action"],
                    row["broker_id"],
                    row["status"],
                    row["strategy_id"],
                    row["symbol"],
                    row["order_id"],
                    row["canonical_instrument_id"],
                    row["venue"],
                    row["venue_symbol"],
                    row["intended_order_json"],
                ),
            )

    def _record_execution_router_intent_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO execution_router_intents (
                        tick_id, recorded_at, environment, mode, lane, action,
                        broker_id, status, strategy_id, symbol, order_id,
                        canonical_instrument_id, venue, venue_symbol, intended_order_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        row["tick_id"],
                        row["recorded_at"],
                        row["environment"],
                        row["mode"],
                        row["lane"],
                        row["action"],
                        row["broker_id"],
                        row["status"],
                        row["strategy_id"],
                        row["symbol"],
                        row["order_id"],
                        row["canonical_instrument_id"],
                        row["venue"],
                        row["venue_symbol"],
                        row["intended_order_json"],
                    ),
                )

    def _record_notification_event_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO notification_events (
                    tick_id, sent_at, channel, event_key, level, summary,
                    detail, status, error, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["tick_id"],
                    row["sent_at"],
                    row["channel"],
                    row["event_key"],
                    row["level"],
                    row["summary"],
                    row["detail"],
                    row["status"],
                    row["error"],
                    row["metadata_json"],
                ),
            )

    def _record_notification_event_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO notification_events (
                        tick_id, sent_at, channel, event_key, level, summary,
                        detail, status, error, metadata_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        row["tick_id"],
                        row["sent_at"],
                        row["channel"],
                        row["event_key"],
                        row["level"],
                        row["summary"],
                        row["detail"],
                        row["status"],
                        row["error"],
                        row["metadata_json"],
                    ),
                )

    def _record_latest_bars_sqlite(self, rows: list[dict[str, Any]]) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO market_data_latest_bars (
                    tick_id,
                    captured_at,
                    source,
                    symbol,
                    asset_class,
                    canonical_instrument_id,
                    venue,
                    venue_symbol,
                    bar_timestamp,
                    quote_currency,
                    usd_to_gbp_rate,
                    open_price,
                    high_price,
                    low_price,
                    close_price,
                    open_price_gbp,
                    high_price_gbp,
                    low_price_gbp,
                    close_price_gbp,
                    volume,
                    trade_count,
                    vwap,
                    raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, source, symbol) DO UPDATE SET
                    captured_at = excluded.captured_at,
                    asset_class = excluded.asset_class,
                    canonical_instrument_id = excluded.canonical_instrument_id,
                    venue = excluded.venue,
                    venue_symbol = excluded.venue_symbol,
                    bar_timestamp = excluded.bar_timestamp,
                    quote_currency = excluded.quote_currency,
                    usd_to_gbp_rate = excluded.usd_to_gbp_rate,
                    open_price = excluded.open_price,
                    high_price = excluded.high_price,
                    low_price = excluded.low_price,
                    close_price = excluded.close_price,
                    open_price_gbp = excluded.open_price_gbp,
                    high_price_gbp = excluded.high_price_gbp,
                    low_price_gbp = excluded.low_price_gbp,
                    close_price_gbp = excluded.close_price_gbp,
                    volume = excluded.volume,
                    trade_count = excluded.trade_count,
                    vwap = excluded.vwap,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        row["tick_id"],
                        row["captured_at"],
                        row["source"],
                        row["symbol"],
                        row["asset_class"],
                        row["canonical_instrument_id"],
                        row["venue"],
                        row["venue_symbol"],
                        row["bar_timestamp"],
                        row["quote_currency"],
                        row["usd_to_gbp_rate"],
                        row["open_price"],
                        row["high_price"],
                        row["low_price"],
                        row["close_price"],
                        row["open_price_gbp"],
                        row["high_price_gbp"],
                        row["low_price_gbp"],
                        row["close_price_gbp"],
                        row["volume"],
                        row["trade_count"],
                        row["vwap"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_latest_bars_postgres(self, rows: list[dict[str, Any]]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO market_data_latest_bars (
                        tick_id,
                        captured_at,
                        source,
                        symbol,
                        asset_class,
                        canonical_instrument_id,
                        venue,
                        venue_symbol,
                        bar_timestamp,
                        quote_currency,
                        usd_to_gbp_rate,
                        open_price,
                        high_price,
                        low_price,
                        close_price,
                        open_price_gbp,
                        high_price_gbp,
                        low_price_gbp,
                        close_price_gbp,
                        volume,
                        trade_count,
                        vwap,
                        raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(tick_id, source, symbol) DO UPDATE SET
                        captured_at = EXCLUDED.captured_at,
                        asset_class = EXCLUDED.asset_class,
                        canonical_instrument_id = EXCLUDED.canonical_instrument_id,
                        venue = EXCLUDED.venue,
                        venue_symbol = EXCLUDED.venue_symbol,
                        bar_timestamp = EXCLUDED.bar_timestamp,
                        quote_currency = EXCLUDED.quote_currency,
                        usd_to_gbp_rate = EXCLUDED.usd_to_gbp_rate,
                        open_price = EXCLUDED.open_price,
                        high_price = EXCLUDED.high_price,
                        low_price = EXCLUDED.low_price,
                        close_price = EXCLUDED.close_price,
                        open_price_gbp = EXCLUDED.open_price_gbp,
                        high_price_gbp = EXCLUDED.high_price_gbp,
                        low_price_gbp = EXCLUDED.low_price_gbp,
                        close_price_gbp = EXCLUDED.close_price_gbp,
                        volume = EXCLUDED.volume,
                        trade_count = EXCLUDED.trade_count,
                        vwap = EXCLUDED.vwap,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["tick_id"],
                            row["captured_at"],
                            row["source"],
                            row["symbol"],
                            row["asset_class"],
                            row["canonical_instrument_id"],
                            row["venue"],
                            row["venue_symbol"],
                            row["bar_timestamp"],
                            row["quote_currency"],
                            row["usd_to_gbp_rate"],
                            row["open_price"],
                            row["high_price"],
                            row["low_price"],
                            row["close_price"],
                            row["open_price_gbp"],
                            row["high_price_gbp"],
                            row["low_price_gbp"],
                            row["close_price_gbp"],
                            row["volume"],
                            row["trade_count"],
                            row["vwap"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _record_historical_bars_sqlite(self, rows: list[dict[str, Any]]) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO market_data_historical_bars (
                    batch_id,
                    captured_at,
                    source,
                    asset_class,
                    canonical_instrument_id,
                    venue,
                    venue_symbol,
                    symbol,
                    timeframe,
                    bar_timestamp,
                    quote_currency,
                    usd_to_gbp_rate,
                    open_price,
                    high_price,
                    low_price,
                    close_price,
                    open_price_gbp,
                    high_price_gbp,
                    low_price_gbp,
                    close_price_gbp,
                    volume,
                    trade_count,
                    vwap,
                    raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, symbol, timeframe, bar_timestamp) DO UPDATE SET
                    batch_id = excluded.batch_id,
                    captured_at = excluded.captured_at,
                    asset_class = excluded.asset_class,
                    canonical_instrument_id = excluded.canonical_instrument_id,
                    venue = excluded.venue,
                    venue_symbol = excluded.venue_symbol,
                    quote_currency = excluded.quote_currency,
                    usd_to_gbp_rate = excluded.usd_to_gbp_rate,
                    open_price = excluded.open_price,
                    high_price = excluded.high_price,
                    low_price = excluded.low_price,
                    close_price = excluded.close_price,
                    open_price_gbp = excluded.open_price_gbp,
                    high_price_gbp = excluded.high_price_gbp,
                    low_price_gbp = excluded.low_price_gbp,
                    close_price_gbp = excluded.close_price_gbp,
                    volume = excluded.volume,
                    trade_count = excluded.trade_count,
                    vwap = excluded.vwap,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        row["batch_id"],
                        row["captured_at"],
                        row["source"],
                        row["asset_class"],
                        row["canonical_instrument_id"],
                        row["venue"],
                        row["venue_symbol"],
                        row["symbol"],
                        row["timeframe"],
                        row["bar_timestamp"],
                        row["quote_currency"],
                        row["usd_to_gbp_rate"],
                        row["open_price"],
                        row["high_price"],
                        row["low_price"],
                        row["close_price"],
                        row["open_price_gbp"],
                        row["high_price_gbp"],
                        row["low_price_gbp"],
                        row["close_price_gbp"],
                        row["volume"],
                        row["trade_count"],
                        row["vwap"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_historical_bars_postgres(self, rows: list[dict[str, Any]]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO market_data_historical_bars (
                        batch_id,
                        captured_at,
                        source,
                        asset_class,
                        canonical_instrument_id,
                        venue,
                        venue_symbol,
                        symbol,
                        timeframe,
                        bar_timestamp,
                        quote_currency,
                        usd_to_gbp_rate,
                        open_price,
                        high_price,
                        low_price,
                        close_price,
                        open_price_gbp,
                        high_price_gbp,
                        low_price_gbp,
                        close_price_gbp,
                        volume,
                        trade_count,
                        vwap,
                        raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(source, symbol, timeframe, bar_timestamp) DO UPDATE SET
                        batch_id = EXCLUDED.batch_id,
                        captured_at = EXCLUDED.captured_at,
                        asset_class = EXCLUDED.asset_class,
                        canonical_instrument_id = EXCLUDED.canonical_instrument_id,
                        venue = EXCLUDED.venue,
                        venue_symbol = EXCLUDED.venue_symbol,
                        quote_currency = EXCLUDED.quote_currency,
                        usd_to_gbp_rate = EXCLUDED.usd_to_gbp_rate,
                        open_price = EXCLUDED.open_price,
                        high_price = EXCLUDED.high_price,
                        low_price = EXCLUDED.low_price,
                        close_price = EXCLUDED.close_price,
                        open_price_gbp = EXCLUDED.open_price_gbp,
                        high_price_gbp = EXCLUDED.high_price_gbp,
                        low_price_gbp = EXCLUDED.low_price_gbp,
                        close_price_gbp = EXCLUDED.close_price_gbp,
                        volume = EXCLUDED.volume,
                        trade_count = EXCLUDED.trade_count,
                        vwap = EXCLUDED.vwap,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["batch_id"],
                            row["captured_at"],
                            row["source"],
                            row["asset_class"],
                            row["canonical_instrument_id"],
                            row["venue"],
                            row["venue_symbol"],
                            row["symbol"],
                            row["timeframe"],
                            row["bar_timestamp"],
                            row["quote_currency"],
                            row["usd_to_gbp_rate"],
                            row["open_price"],
                            row["high_price"],
                            row["low_price"],
                            row["close_price"],
                            row["open_price_gbp"],
                            row["high_price_gbp"],
                            row["low_price_gbp"],
                            row["close_price_gbp"],
                            row["volume"],
                            row["trade_count"],
                            row["vwap"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _record_fx_reference_rate_sqlite(self, rate: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO fx_reference_rates (
                    source,
                    provider_date,
                    fetched_at,
                    base_currency,
                    usd_per_eur,
                    gbp_per_eur,
                    usd_to_gbp,
                    gbp_to_usd,
                    mode,
                    raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, provider_date) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    base_currency = excluded.base_currency,
                    usd_per_eur = excluded.usd_per_eur,
                    gbp_per_eur = excluded.gbp_per_eur,
                    usd_to_gbp = excluded.usd_to_gbp,
                    gbp_to_usd = excluded.gbp_to_usd,
                    mode = excluded.mode,
                    raw_payload = excluded.raw_payload
                """,
                (
                    rate["source"],
                    rate["provider_date"],
                    rate["fetched_at"],
                    rate["base_currency"],
                    rate["usd_per_eur"],
                    rate["gbp_per_eur"],
                    rate["usd_to_gbp"],
                    rate["gbp_to_usd"],
                    rate["mode"],
                    rate["raw_payload"],
                ),
            )

    def _record_fx_reference_rate_postgres(self, rate: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO fx_reference_rates (
                        source,
                        provider_date,
                        fetched_at,
                        base_currency,
                        usd_per_eur,
                        gbp_per_eur,
                        usd_to_gbp,
                        gbp_to_usd,
                        mode,
                        raw_payload
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(source, provider_date) DO UPDATE SET
                        fetched_at = EXCLUDED.fetched_at,
                        base_currency = EXCLUDED.base_currency,
                        usd_per_eur = EXCLUDED.usd_per_eur,
                        gbp_per_eur = EXCLUDED.gbp_per_eur,
                        usd_to_gbp = EXCLUDED.usd_to_gbp,
                        gbp_to_usd = EXCLUDED.gbp_to_usd,
                        mode = EXCLUDED.mode,
                        raw_payload = EXCLUDED.raw_payload
                    """,
                    (
                        rate["source"],
                        rate["provider_date"],
                        rate["fetched_at"],
                        rate["base_currency"],
                        rate["usd_per_eur"],
                        rate["gbp_per_eur"],
                        rate["usd_to_gbp"],
                        rate["gbp_to_usd"],
                        rate["mode"],
                        rate["raw_payload"],
                    ),
                )

    def _get_latest_fx_reference_sqlite(self, *, source: str) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT source, provider_date, fetched_at, base_currency,
                       usd_per_eur, gbp_per_eur, usd_to_gbp, gbp_to_usd,
                       mode, raw_payload
                FROM fx_reference_rates
                WHERE source = ?
                ORDER BY fetched_at DESC
                LIMIT 1
                """,
                (source,),
            ).fetchone()
        return dict(row) if row else None

    def _get_latest_fx_reference_postgres(self, *, source: str) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT source, provider_date, fetched_at, base_currency,
                           usd_per_eur, gbp_per_eur, usd_to_gbp, gbp_to_usd,
                           mode, raw_payload
                    FROM fx_reference_rates
                    WHERE source = %s
                    ORDER BY fetched_at DESC
                    LIMIT 1
                    """,
                    (source,),
                )
                row = cursor.fetchone()
        return dict(row) if row else None

    def _get_latest_bars_for_tick_sqlite(
        self,
        *,
        tick_id: str,
        sources: list[str],
    ) -> list[dict[str, Any]]:
        if not sources:
            return []

        placeholders = ",".join("?" for _ in sources)
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT tick_id, source, symbol, asset_class,
                       canonical_instrument_id, venue, venue_symbol,
                       bar_timestamp, quote_currency,
                       open_price, high_price, low_price, close_price,
                       open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                       volume, trade_count, vwap
                FROM market_data_latest_bars
                WHERE tick_id = ? AND source IN ({placeholders})
                ORDER BY source, symbol
                """,
                (tick_id, *sources),
            ).fetchall()
        return [dict(row) for row in rows]

    def _get_latest_bars_for_tick_postgres(
        self,
        *,
        tick_id: str,
        sources: list[str],
    ) -> list[dict[str, Any]]:
        if not sources:
            return []

        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT tick_id, source, symbol, asset_class,
                           canonical_instrument_id, venue, venue_symbol,
                           bar_timestamp, quote_currency,
                           open_price, high_price, low_price, close_price,
                           open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                           volume, trade_count, vwap
                    FROM market_data_latest_bars
                    WHERE tick_id = %s AND source = ANY(%s)
                    ORDER BY source, symbol
                    """,
                    (tick_id, sources),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_previous_bars_sqlite(
        self,
        *,
        tick_id: str,
        symbol_keys: list[tuple[str, str]],
        current_rows: list[dict[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        result: dict[tuple[str, str], dict[str, Any]] = {}
        if not symbol_keys:
            return result
        current_by_key = {
            (str(row.get("source", "")), str(row.get("symbol", ""))): row
            for row in current_rows
            if isinstance(row, dict)
        }

        with self._connect_sqlite() as connection:
            for source, symbol in symbol_keys:
                current_row = current_by_key.get((source, symbol), {})
                current_reference = self._normalize_db_datetime_value(
                    current_row.get("bar_timestamp") or current_row.get("captured_at")
                )
                if current_reference is not None:
                    row = connection.execute(
                        """
                        SELECT tick_id, source, symbol, bar_timestamp, quote_currency,
                               open_price, high_price, low_price, close_price,
                               open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                               volume, trade_count, vwap
                        FROM market_data_latest_bars
                        WHERE source = ? AND symbol = ? AND tick_id != ?
                          AND datetime(COALESCE(bar_timestamp, captured_at)) < datetime(?)
                        ORDER BY datetime(COALESCE(bar_timestamp, captured_at)) DESC,
                                 datetime(captured_at) DESC
                        LIMIT 1
                        """,
                        (source, symbol, tick_id, current_reference.isoformat()),
                    ).fetchone()
                else:
                    row = connection.execute(
                        """
                        SELECT tick_id, source, symbol, bar_timestamp, quote_currency,
                               open_price, high_price, low_price, close_price,
                               open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                               volume, trade_count, vwap
                        FROM market_data_latest_bars
                        WHERE source = ? AND symbol = ? AND tick_id != ?
                        ORDER BY datetime(captured_at) DESC
                        LIMIT 1
                        """,
                        (source, symbol, tick_id),
                    ).fetchone()
                if row is not None:
                    result[(source, symbol)] = dict(row)
        return result

    def _get_previous_bars_postgres(
        self,
        *,
        tick_id: str,
        symbol_keys: list[tuple[str, str]],
        current_rows: list[dict[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        result: dict[tuple[str, str], dict[str, Any]] = {}
        if not symbol_keys:
            return result
        current_by_key = {
            (str(row.get("source", "")), str(row.get("symbol", ""))): row
            for row in current_rows
            if isinstance(row, dict)
        }

        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                for source, symbol in symbol_keys:
                    current_row = current_by_key.get((source, symbol), {})
                    current_reference = self._normalize_db_datetime_value(
                        current_row.get("bar_timestamp") or current_row.get("captured_at")
                    )
                    if current_reference is not None:
                        cursor.execute(
                            """
                            SELECT tick_id, source, symbol, bar_timestamp, quote_currency,
                                   open_price, high_price, low_price, close_price,
                                   open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                                   volume, trade_count, vwap
                            FROM market_data_latest_bars
                            WHERE source = %s AND symbol = %s AND tick_id != %s
                              AND COALESCE(bar_timestamp, captured_at) < %s
                            ORDER BY COALESCE(bar_timestamp, captured_at) DESC, captured_at DESC
                            LIMIT 1
                            """,
                            (source, symbol, tick_id, current_reference),
                        )
                    else:
                        cursor.execute(
                            """
                            SELECT tick_id, source, symbol, bar_timestamp, quote_currency,
                                   open_price, high_price, low_price, close_price,
                                   open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                                   volume, trade_count, vwap
                            FROM market_data_latest_bars
                            WHERE source = %s AND symbol = %s AND tick_id != %s
                            ORDER BY captured_at DESC
                            LIMIT 1
                            """,
                            (source, symbol, tick_id),
                        )
                    row = cursor.fetchone()
                    if row is not None:
                        result[(source, symbol)] = dict(row)
        return result

    def _record_discovery_candidates_sqlite(
        self,
        *,
        tick_id: str,
        candidates: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO discovery_candidates (
                    tick_id, source, symbol, asset_class, rank, selected,
                    discovery_score, close_price, close_price_gbp, previous_close_price,
                    movement_pct, volume, trade_count, bar_timestamp, note, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, source, symbol) DO UPDATE SET
                    asset_class = excluded.asset_class,
                    rank = excluded.rank,
                    selected = excluded.selected,
                    discovery_score = excluded.discovery_score,
                    close_price = excluded.close_price,
                    close_price_gbp = excluded.close_price_gbp,
                    previous_close_price = excluded.previous_close_price,
                    movement_pct = excluded.movement_pct,
                    volume = excluded.volume,
                    trade_count = excluded.trade_count,
                    bar_timestamp = excluded.bar_timestamp,
                    note = excluded.note,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        tick_id,
                        item["source"],
                        item["symbol"],
                        item["asset_class"],
                        item["rank"],
                        1 if item["selected"] else 0,
                        item["discovery_score"],
                        item["close_price"],
                        item["close_price_gbp"],
                        item["previous_close_price"],
                        item["movement_pct"],
                        item["volume"],
                        item["trade_count"],
                        item["bar_timestamp"],
                        item["note"],
                        self._to_json(item),
                    )
                    for item in candidates
                ],
            )

    def _record_discovery_candidates_postgres(
        self,
        *,
        tick_id: str,
        candidates: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO discovery_candidates (
                        tick_id, source, symbol, asset_class, rank, selected,
                        discovery_score, close_price, close_price_gbp, previous_close_price,
                        movement_pct, volume, trade_count, bar_timestamp, note, raw_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT(tick_id, source, symbol) DO UPDATE SET
                        asset_class = EXCLUDED.asset_class,
                        rank = EXCLUDED.rank,
                        selected = EXCLUDED.selected,
                        discovery_score = EXCLUDED.discovery_score,
                        close_price = EXCLUDED.close_price,
                        close_price_gbp = EXCLUDED.close_price_gbp,
                        previous_close_price = EXCLUDED.previous_close_price,
                        movement_pct = EXCLUDED.movement_pct,
                        volume = EXCLUDED.volume,
                        trade_count = EXCLUDED.trade_count,
                        bar_timestamp = EXCLUDED.bar_timestamp,
                        note = EXCLUDED.note,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            tick_id,
                            item["source"],
                            item["symbol"],
                            item["asset_class"],
                            item["rank"],
                            item["selected"],
                            item["discovery_score"],
                            item["close_price"],
                            item["close_price_gbp"],
                            item["previous_close_price"],
                            item["movement_pct"],
                            item["volume"],
                            item["trade_count"],
                            item["bar_timestamp"],
                            item["note"],
                            self._to_json(item),
                        )
                        for item in candidates
                    ],
                )

    def _enqueue_slow_enrichment_jobs_sqlite(
        self,
        *,
        jobs: list[dict[str, Any]],
        max_pending_items: int,
        queued_at: datetime | None = None,
    ) -> dict[str, int]:
        effective_now = queued_at or datetime.now().astimezone()
        repair_counts = self._repair_slow_enrichment_jobs_sqlite(repaired_at=effective_now)
        pending_before = self._count_active_slow_enrichment_jobs_sqlite(
            counted_at=effective_now
        )
        available_slots = max(0, max_pending_items - pending_before)
        inserted = 0
        refreshed = 0
        skipped_invalid_work_key = 0
        skipped_pending_cap = 0
        refreshed_by_previous_status: dict[str, int] = {}
        with self._connect_sqlite() as connection:
            for item in jobs:
                work_key = self._slow_enrichment_work_key(item)
                if not work_key or work_key == ":":
                    skipped_invalid_work_key += 1
                    continue
                row = connection.execute(
                    """
                    SELECT status
                    FROM slow_enrichment_jobs
                    WHERE work_key = ?
                    """,
                    (work_key,),
                ).fetchone()
                if row is None and available_slots <= 0:
                    skipped_pending_cap += 1
                    continue
                cursor = connection.execute(
                    """
                    INSERT INTO slow_enrichment_jobs (
                        job_id, work_key, tick_id, queued_at, expires_at, status, source,
                        symbol, asset_class, rank, discovery_score, bar_timestamp,
                        candidate_json
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(work_key) DO UPDATE SET
                        job_id = excluded.job_id,
                        tick_id = excluded.tick_id,
                        queued_at = excluded.queued_at,
                        expires_at = excluded.expires_at,
                        source = excluded.source,
                        symbol = excluded.symbol,
                        asset_class = excluded.asset_class,
                        rank = excluded.rank,
                        discovery_score = excluded.discovery_score,
                        bar_timestamp = excluded.bar_timestamp,
                        candidate_json = excluded.candidate_json,
                        status = CASE
                            WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.status
                            ELSE 'pending'
                        END,
                        claimed_at = CASE
                            WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.claimed_at
                            ELSE NULL
                        END,
                        processed_at = CASE
                            WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.processed_at
                            ELSE NULL
                        END,
                        retry_at = NULL,
                        error = CASE
                            WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.error
                            ELSE ''
                        END
                    """,
                    (
                        item["job_id"],
                        work_key,
                        item["tick_id"],
                        item["queued_at"].isoformat(),
                        _isoformat_or_none(item.get("expires_at")),
                        item["source"],
                        item["symbol"],
                        item.get("asset_class", ""),
                        item.get("rank", 0),
                        item.get("discovery_score", 0),
                        _isoformat_or_none(item.get("bar_timestamp")),
                        self._to_json(item.get("candidate", {})),
                    ),
                )
                if row is None:
                    inserted += int(cursor.rowcount or 0)
                    available_slots = max(0, available_slots - int(cursor.rowcount or 0))
                else:
                    refreshed += int(cursor.rowcount or 0)
                    previous_status = str(row["status"] or "unknown")
                    refreshed_by_previous_status[previous_status] = (
                        refreshed_by_previous_status.get(previous_status, 0) + int(cursor.rowcount or 0)
                    )
        return {
            "pending_before": pending_before,
            "enqueued": inserted,
            "refreshed": refreshed,
            "skipped_invalid_work_key": skipped_invalid_work_key,
            "skipped_pending_cap": skipped_pending_cap,
            "repaired_expired": int(repair_counts.get("expired_reset", 0) or 0),
            "repaired_stale_processing": int(repair_counts.get("stale_processing_reset", 0) or 0),
            "pending_after_estimate": min(max_pending_items, pending_before + inserted),
            "refreshed_processed": int(refreshed_by_previous_status.get("processed", 0)),
            "refreshed_failed": int(refreshed_by_previous_status.get("failed", 0)),
            "refreshed_expired": int(refreshed_by_previous_status.get("expired", 0)),
            "refreshed_pending": int(refreshed_by_previous_status.get("pending", 0)),
            "refreshed_processing": int(refreshed_by_previous_status.get("processing", 0)),
        }

    def _enqueue_slow_enrichment_jobs_postgres(
        self,
        *,
        jobs: list[dict[str, Any]],
        max_pending_items: int,
        queued_at: datetime | None = None,
    ) -> dict[str, int]:
        effective_now = queued_at or datetime.now().astimezone()
        repair_counts = self._repair_slow_enrichment_jobs_postgres(repaired_at=effective_now)
        pending_before = self._count_active_slow_enrichment_jobs_postgres(
            counted_at=effective_now
        )
        available_slots = max(0, max_pending_items - pending_before)
        inserted = 0
        refreshed = 0
        skipped_invalid_work_key = 0
        skipped_pending_cap = 0
        refreshed_by_previous_status: dict[str, int] = {}
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                for item in jobs:
                    work_key = self._slow_enrichment_work_key(item)
                    if not work_key or work_key == ":":
                        skipped_invalid_work_key += 1
                        continue
                    cursor.execute(
                        """
                        SELECT status
                        FROM slow_enrichment_jobs
                        WHERE work_key = %s
                        LIMIT 1
                        """,
                        (work_key,),
                    )
                    existing_row = cursor.fetchone()
                    exists = existing_row is not None
                    if not exists and available_slots <= 0:
                        skipped_pending_cap += 1
                        continue
                    cursor.execute(
                        """
                        INSERT INTO slow_enrichment_jobs (
                            job_id, work_key, tick_id, queued_at, expires_at, status, source,
                            symbol, asset_class, rank, discovery_score, bar_timestamp,
                            candidate_json
                        ) VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s, %s::jsonb)
                        ON CONFLICT(work_key) DO UPDATE SET
                            job_id = EXCLUDED.job_id,
                            tick_id = EXCLUDED.tick_id,
                            queued_at = EXCLUDED.queued_at,
                            expires_at = EXCLUDED.expires_at,
                            source = EXCLUDED.source,
                            symbol = EXCLUDED.symbol,
                            asset_class = EXCLUDED.asset_class,
                            rank = EXCLUDED.rank,
                            discovery_score = EXCLUDED.discovery_score,
                            bar_timestamp = EXCLUDED.bar_timestamp,
                            candidate_json = EXCLUDED.candidate_json,
                            status = CASE
                                WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.status
                                ELSE 'pending'
                            END,
                            claimed_at = CASE
                                WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.claimed_at
                                ELSE NULL
                            END,
                            processed_at = CASE
                                WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.processed_at
                                ELSE NULL
                            END,
                            retry_at = NULL,
                            error = CASE
                                WHEN slow_enrichment_jobs.status = 'processing' THEN slow_enrichment_jobs.error
                                ELSE ''
                            END
                        RETURNING xmax = 0 AS inserted
                        """,
                        (
                            item["job_id"],
                            work_key,
                            item["tick_id"],
                            item["queued_at"],
                            item.get("expires_at"),
                            item["source"],
                            item["symbol"],
                            item.get("asset_class", ""),
                            item.get("rank", 0),
                            item.get("discovery_score", 0),
                            item.get("bar_timestamp"),
                            self._to_json(item.get("candidate", {})),
                        ),
                    )
                    row = cursor.fetchone()
                    if row and bool(row[0]):
                        inserted += 1
                        available_slots = max(0, available_slots - 1)
                    elif row:
                        refreshed += 1
                        previous_status = str(existing_row[0] or "unknown") if existing_row else "unknown"
                        refreshed_by_previous_status[previous_status] = (
                            refreshed_by_previous_status.get(previous_status, 0) + 1
                        )
        return {
            "pending_before": pending_before,
            "enqueued": inserted,
            "refreshed": refreshed,
            "skipped_invalid_work_key": skipped_invalid_work_key,
            "skipped_pending_cap": skipped_pending_cap,
            "repaired_expired": int(repair_counts.get("expired_reset", 0) or 0),
            "repaired_stale_processing": int(repair_counts.get("stale_processing_reset", 0) or 0),
            "pending_after_estimate": min(max_pending_items, pending_before + inserted),
            "refreshed_processed": int(refreshed_by_previous_status.get("processed", 0)),
            "refreshed_failed": int(refreshed_by_previous_status.get("failed", 0)),
            "refreshed_expired": int(refreshed_by_previous_status.get("expired", 0)),
            "refreshed_pending": int(refreshed_by_previous_status.get("pending", 0)),
            "refreshed_processing": int(refreshed_by_previous_status.get("processing", 0)),
        }

    def _count_active_slow_enrichment_jobs_sqlite(self, *, counted_at: datetime) -> int:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS count
                FROM slow_enrichment_jobs
                WHERE (
                    status = 'pending'
                    AND (expires_at IS NULL OR datetime(expires_at) > datetime(?))
                    AND (retry_at IS NULL OR datetime(retry_at) <= datetime(?))
                )
                OR status = 'processing'
                """,
                (counted_at.isoformat(), counted_at.isoformat()),
            ).fetchone()
        return int((row or {})["count"] if row else 0)

    def _count_active_slow_enrichment_jobs_postgres(self, *, counted_at: datetime) -> int:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM slow_enrichment_jobs
                    WHERE (
                        status = 'pending'
                        AND (expires_at IS NULL OR expires_at > %s)
                        AND (retry_at IS NULL OR retry_at <= %s)
                    )
                    OR status = 'processing'
                    """,
                    (counted_at, counted_at),
                )
                row = cursor.fetchone()
        return int((row or {}).get("count", 0))

    def _count_slow_enrichment_jobs_sqlite(self, *, statuses: tuple[str, ...]) -> int:
        if not statuses:
            return 0
        placeholders = ",".join("?" for _ in statuses)
        with self._connect_sqlite() as connection:
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS count
                FROM slow_enrichment_jobs
                WHERE status IN ({placeholders})
                """,
                statuses,
            ).fetchone()
        return int((row or {})["count"] if row else 0)

    def _count_slow_enrichment_jobs_postgres(self, *, statuses: tuple[str, ...]) -> int:
        if not statuses:
            return 0
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM slow_enrichment_jobs
                    WHERE status = ANY(%s)
                    """,
                    (list(statuses),),
                )
                row = cursor.fetchone()
        return int((row or {}).get("count", 0))

    def _claim_slow_enrichment_jobs_sqlite(
        self,
        *,
        limit: int,
        claimed_at: datetime,
    ) -> list[dict[str, Any]]:
        self._repair_slow_enrichment_jobs_sqlite(repaired_at=claimed_at)
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT job_id, tick_id, queued_at, source, symbol, candidate_json
                FROM slow_enrichment_jobs
                WHERE status = 'pending'
                  AND (expires_at IS NULL OR datetime(expires_at) > datetime(?))
                  AND (retry_at IS NULL OR datetime(retry_at) <= datetime(?))
                ORDER BY queued_at ASC, rank ASC, job_id ASC
                LIMIT ?
                """,
                (claimed_at.isoformat(), claimed_at.isoformat(), max(0, limit)),
            ).fetchall()
            job_ids = [str(row["job_id"]) for row in rows]
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                connection.execute(
                    f"""
                    UPDATE slow_enrichment_jobs
                    SET status = 'processing', claimed_at = ?, attempt_count = attempt_count + 1
                    WHERE job_id IN ({placeholders})
                    """,
                    (claimed_at.isoformat(), *job_ids),
                )
        return [self._normalize_slow_enrichment_job_row(dict(row)) for row in rows]

    def _claim_slow_enrichment_jobs_postgres(
        self,
        *,
        limit: int,
        claimed_at: datetime,
    ) -> list[dict[str, Any]]:
        self._repair_slow_enrichment_jobs_postgres(repaired_at=claimed_at)
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH claimed AS (
                        SELECT job_id
                        FROM slow_enrichment_jobs
                        WHERE status = 'pending'
                          AND (expires_at IS NULL OR expires_at > %s)
                          AND (retry_at IS NULL OR retry_at <= %s)
                        ORDER BY queued_at ASC, rank ASC, job_id ASC
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE slow_enrichment_jobs AS jobs
                    SET status = 'processing',
                        claimed_at = %s,
                        attempt_count = jobs.attempt_count + 1
                    FROM claimed
                    WHERE jobs.job_id = claimed.job_id
                    RETURNING jobs.job_id, jobs.tick_id, jobs.queued_at,
                              jobs.source, jobs.symbol, jobs.candidate_json
                    """,
                    (claimed_at, claimed_at, max(0, limit), claimed_at),
                )
                rows = cursor.fetchall()
        return [self._normalize_slow_enrichment_job_row(dict(row)) for row in rows]

    def _complete_slow_enrichment_jobs_sqlite(
        self,
        *,
        processed: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        completed_at: datetime | None = None,
    ) -> None:
        completed_at = completed_at or datetime.now().astimezone()
        max_retries = max(0, int(getattr(self.config, "slow_enrichment_queue_max_retries", 3)))
        backoff_seconds = max(
            0,
            int(getattr(self.config, "slow_enrichment_queue_retry_backoff_seconds", 120)),
        )
        with self._connect_sqlite() as connection:
            for item in processed:
                connection.execute(
                    """
                    INSERT INTO slow_enrichment_results (
                        job_id, tick_id, source, symbol, processed_at,
                        trade_authority, technical_context_json, result_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        tick_id = excluded.tick_id,
                        source = excluded.source,
                        symbol = excluded.symbol,
                        processed_at = excluded.processed_at,
                        trade_authority = excluded.trade_authority,
                        technical_context_json = excluded.technical_context_json,
                        result_json = excluded.result_json
                    """,
                    (
                        item["job_id"],
                        item["tick_id"],
                        item["source"],
                        item["symbol"],
                        item["processed_at"].isoformat(),
                        item.get("trade_authority", "none"),
                        self._to_json(item.get("technical_context", {})),
                        self._to_json(item),
                    ),
                )
                connection.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'processed', processed_at = ?, retry_at = NULL, error = ''
                    WHERE job_id = ?
                    """,
                    (item["processed_at"].isoformat(), item["job_id"]),
                )
            for item in errors:
                job_row = connection.execute(
                    """
                    SELECT attempt_count, expires_at
                    FROM slow_enrichment_jobs
                    WHERE job_id = ?
                    """,
                    (item["job_id"],),
                ).fetchone()
                job_payload = dict(job_row) if job_row is not None else {}
                attempt_count = int(job_payload.get("attempt_count", 0) or 0)
                expires_at = self._normalize_db_datetime_value(job_payload.get("expires_at"))
                exhausted = attempt_count >= max_retries
                expired = expires_at is not None and expires_at <= completed_at
                if exhausted or expired:
                    connection.execute(
                        """
                        UPDATE slow_enrichment_jobs
                        SET status = ?, processed_at = ?, retry_at = NULL, error = ?, claimed_at = NULL
                        WHERE job_id = ?
                        """,
                        (
                            "expired" if expired else "failed",
                            item["errored_at"].isoformat(),
                            str(item.get("error", ""))[:1000],
                            item["job_id"],
                        ),
                    )
                    continue
                retry_at = item["errored_at"] + timedelta(seconds=backoff_seconds * max(1, attempt_count))
                connection.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'pending',
                        processed_at = ?,
                        claimed_at = NULL,
                        retry_at = ?,
                        error = ?
                    WHERE job_id = ?
                    """,
                    (
                        item["errored_at"].isoformat(),
                        retry_at.isoformat(),
                        str(item.get("error", ""))[:1000],
                        item["job_id"],
                    ),
                )

    def _complete_slow_enrichment_jobs_postgres(
        self,
        *,
        processed: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        completed_at: datetime | None = None,
    ) -> None:
        completed_at = completed_at or datetime.now().astimezone()
        max_retries = max(0, int(getattr(self.config, "slow_enrichment_queue_max_retries", 3)))
        backoff_seconds = max(
            0,
            int(getattr(self.config, "slow_enrichment_queue_retry_backoff_seconds", 120)),
        )
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                for item in processed:
                    cursor.execute(
                        """
                        INSERT INTO slow_enrichment_results (
                            job_id, tick_id, source, symbol, processed_at,
                            trade_authority, technical_context_json, result_json
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                        ON CONFLICT(job_id) DO UPDATE SET
                            tick_id = EXCLUDED.tick_id,
                            source = EXCLUDED.source,
                            symbol = EXCLUDED.symbol,
                            processed_at = EXCLUDED.processed_at,
                            trade_authority = EXCLUDED.trade_authority,
                            technical_context_json = EXCLUDED.technical_context_json,
                            result_json = EXCLUDED.result_json
                        """,
                        (
                            item["job_id"],
                            item["tick_id"],
                            item["source"],
                            item["symbol"],
                            item["processed_at"],
                            item.get("trade_authority", "none"),
                            self._to_json(item.get("technical_context", {})),
                            self._to_json(item),
                        ),
                    )
                    cursor.execute(
                        """
                        UPDATE slow_enrichment_jobs
                        SET status = 'processed', processed_at = %s, retry_at = NULL, error = ''
                        WHERE job_id = %s
                        """,
                        (item["processed_at"], item["job_id"]),
                    )
                for item in errors:
                    cursor.execute(
                        """
                        SELECT attempt_count, expires_at
                        FROM slow_enrichment_jobs
                        WHERE job_id = %s
                        """,
                        (item["job_id"],),
                    )
                    job_row = cursor.fetchone()
                    attempt_count = int(job_row[0] or 0) if job_row else 0
                    expires_at = job_row[1] if job_row else None
                    exhausted = attempt_count >= max_retries
                    expired = expires_at is not None and expires_at <= completed_at
                    if exhausted or expired:
                        cursor.execute(
                            """
                            UPDATE slow_enrichment_jobs
                            SET status = %s, processed_at = %s, retry_at = NULL, error = %s, claimed_at = NULL
                            WHERE job_id = %s
                            """,
                            (
                                "expired" if expired else "failed",
                                item["errored_at"],
                                str(item.get("error", ""))[:1000],
                                item["job_id"],
                            ),
                        )
                        continue
                    retry_at = item["errored_at"] + timedelta(seconds=backoff_seconds * max(1, attempt_count))
                    cursor.execute(
                        """
                        UPDATE slow_enrichment_jobs
                        SET status = 'pending',
                            processed_at = %s,
                            claimed_at = NULL,
                            retry_at = %s,
                            error = %s
                        WHERE job_id = %s
                        """,
                        (
                            item["errored_at"],
                            retry_at,
                            str(item.get("error", ""))[:1000],
                            item["job_id"],
                        ),
                    )

    def _repair_slow_enrichment_jobs_sqlite(self, *, repaired_at: datetime) -> dict[str, int]:
        processing_timeout = max(
            60,
            int(getattr(self.config, "slow_enrichment_queue_processing_timeout_seconds", 900)),
        )
        stale_before = (repaired_at - timedelta(seconds=processing_timeout)).isoformat()
        with self._connect_sqlite() as connection:
            expired_reset = int(
                connection.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'expired', processed_at = ?, retry_at = NULL, claimed_at = NULL
                    WHERE status = 'pending'
                      AND expires_at IS NOT NULL
                      AND datetime(expires_at) <= datetime(?)
                    """,
                    (repaired_at.isoformat(), repaired_at.isoformat()),
                ).rowcount
                or 0
            )
            stale_processing_reset = int(
                connection.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'pending', claimed_at = NULL, retry_at = ?, error = 'processing_timeout_requeued'
                    WHERE status = 'processing'
                      AND claimed_at IS NOT NULL
                      AND datetime(claimed_at) <= datetime(?)
                    """,
                    (repaired_at.isoformat(), stale_before),
                ).rowcount
                or 0
            )
        return {
            "expired_reset": expired_reset,
            "stale_processing_reset": stale_processing_reset,
        }

    def _repair_slow_enrichment_jobs_postgres(self, *, repaired_at: datetime) -> dict[str, int]:
        processing_timeout = max(
            60,
            int(getattr(self.config, "slow_enrichment_queue_processing_timeout_seconds", 900)),
        )
        stale_before = repaired_at - timedelta(seconds=processing_timeout)
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'expired', processed_at = %s, retry_at = NULL, claimed_at = NULL
                    WHERE status = 'pending'
                      AND expires_at IS NOT NULL
                      AND expires_at <= %s
                    """,
                    (repaired_at, repaired_at),
                )
                expired_reset = int(cursor.rowcount or 0)
                cursor.execute(
                    """
                    UPDATE slow_enrichment_jobs
                    SET status = 'pending', claimed_at = NULL, retry_at = %s, error = 'processing_timeout_requeued'
                    WHERE status = 'processing'
                      AND claimed_at IS NOT NULL
                      AND claimed_at <= %s
                    """,
                    (repaired_at, stale_before),
                )
                stale_processing_reset = int(cursor.rowcount or 0)
        return {
            "expired_reset": expired_reset,
            "stale_processing_reset": stale_processing_reset,
        }

    def _normalize_slow_enrichment_job_row(self, row: dict[str, Any]) -> dict[str, Any]:
        candidate = self._from_json(row.get("candidate_json"), default={})
        row["candidate"] = candidate if isinstance(candidate, dict) else {}
        row.pop("candidate_json", None)
        for key in ("queued_at", "expires_at", "claimed_at", "processed_at", "retry_at"):
            if key in row:
                row[key] = self._normalize_db_datetime_value(row[key])
        return row

    def _slow_enrichment_work_key(self, item: dict[str, Any]) -> str:
        source = str(item.get("source", "")).strip()
        symbol = str(item.get("symbol", "")).strip().upper()
        return f"{source}:{symbol}"

    def _record_gemini_analyses_sqlite(
        self,
        *,
        tick_id: str,
        analyses: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO gemini_candidate_analyses (
                    tick_id, symbol, action_bias, opportunity_score,
                    confidence, thesis, risks_json, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, symbol) DO UPDATE SET
                    action_bias = excluded.action_bias,
                    opportunity_score = excluded.opportunity_score,
                    confidence = excluded.confidence,
                    thesis = excluded.thesis,
                    risks_json = excluded.risks_json,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        tick_id,
                        item["symbol"],
                        item.get("action_bias", "hold"),
                        item.get("opportunity_score", 0),
                        item.get("confidence", 0),
                        item.get("thesis", ""),
                        self._to_json(item.get("risks", [])),
                        self._to_json(item),
                    )
                    for item in analyses
                ],
            )

    def _record_gemini_analyses_postgres(
        self,
        *,
        tick_id: str,
        analyses: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO gemini_candidate_analyses (
                        tick_id, symbol, action_bias, opportunity_score,
                        confidence, thesis, risks_json, raw_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                    ON CONFLICT(tick_id, symbol) DO UPDATE SET
                        action_bias = EXCLUDED.action_bias,
                        opportunity_score = EXCLUDED.opportunity_score,
                        confidence = EXCLUDED.confidence,
                        thesis = EXCLUDED.thesis,
                        risks_json = EXCLUDED.risks_json,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            tick_id,
                            item["symbol"],
                            item.get("action_bias", "hold"),
                            item.get("opportunity_score", 0),
                            item.get("confidence", 0),
                            item.get("thesis", ""),
                            self._to_json(item.get("risks", [])),
                            self._to_json(item),
                        )
                        for item in analyses
                    ],
                )

    def _record_strategy_candidate_signals_sqlite(
        self,
        *,
        tick_id: str,
        signals: list[dict[str, Any]],
    ) -> None:
        if not signals:
            return

        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO strategy_candidate_signals (
                    tick_id, strategy_id, strategy_family, profile_id, source, symbol,
                    asset_class, canonical_instrument_id, venue, venue_symbol,
                    direction, signal_rank, signal_score, confidence,
                    entry_price, entry_price_gbp, stop_loss_price, stop_loss_price_gbp,
                    target_price, target_price_gbp, risk_pct, target_return_pct,
                    holding_window_code, holding_window_minutes, movement_pct,
                    discovery_score, rationale, note, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, strategy_id, source, symbol) DO UPDATE SET
                    strategy_family = excluded.strategy_family,
                    profile_id = excluded.profile_id,
                    asset_class = excluded.asset_class,
                    canonical_instrument_id = excluded.canonical_instrument_id,
                    venue = excluded.venue,
                    venue_symbol = excluded.venue_symbol,
                    direction = excluded.direction,
                    signal_rank = excluded.signal_rank,
                    signal_score = excluded.signal_score,
                    confidence = excluded.confidence,
                    entry_price = excluded.entry_price,
                    entry_price_gbp = excluded.entry_price_gbp,
                    stop_loss_price = excluded.stop_loss_price,
                    stop_loss_price_gbp = excluded.stop_loss_price_gbp,
                    target_price = excluded.target_price,
                    target_price_gbp = excluded.target_price_gbp,
                    risk_pct = excluded.risk_pct,
                    target_return_pct = excluded.target_return_pct,
                    holding_window_code = excluded.holding_window_code,
                    holding_window_minutes = excluded.holding_window_minutes,
                    movement_pct = excluded.movement_pct,
                    discovery_score = excluded.discovery_score,
                    rationale = excluded.rationale,
                    note = excluded.note,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        tick_id,
                        item["strategy_id"],
                        item["strategy_family"],
                        item["profile_id"],
                        item["source"],
                        item["symbol"],
                        item["asset_class"],
                        item.get("canonical_instrument_id", ""),
                        item.get("venue", ""),
                        item.get("venue_symbol", item.get("symbol", "")),
                        item.get("direction", "long"),
                        item.get("signal_rank", 0),
                        item.get("signal_score", 0),
                        item.get("confidence", 0),
                        item["entry_price"],
                        item.get("entry_price_gbp"),
                        item["stop_loss_price"],
                        item.get("stop_loss_price_gbp"),
                        item["target_price"],
                        item.get("target_price_gbp"),
                        item.get("risk_pct", 0),
                        item.get("target_return_pct", 0),
                        item["holding_window_code"],
                        item["holding_window_minutes"],
                        item.get("movement_pct"),
                        item.get("discovery_score", 0),
                        item.get("rationale", ""),
                        item.get("note", ""),
                        self._to_json(item),
                    )
                    for item in signals
                ],
            )

    def _record_strategy_candidate_signals_postgres(
        self,
        *,
        tick_id: str,
        signals: list[dict[str, Any]],
    ) -> None:
        if not signals:
            return

        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO strategy_candidate_signals (
                        tick_id, strategy_id, strategy_family, profile_id, source, symbol,
                        asset_class, canonical_instrument_id, venue, venue_symbol,
                        direction, signal_rank, signal_score, confidence,
                        entry_price, entry_price_gbp, stop_loss_price, stop_loss_price_gbp,
                        target_price, target_price_gbp, risk_pct, target_return_pct,
                        holding_window_code, holding_window_minutes, movement_pct,
                        discovery_score, rationale, note, raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(tick_id, strategy_id, source, symbol) DO UPDATE SET
                        strategy_family = EXCLUDED.strategy_family,
                        profile_id = EXCLUDED.profile_id,
                        asset_class = EXCLUDED.asset_class,
                        canonical_instrument_id = EXCLUDED.canonical_instrument_id,
                        venue = EXCLUDED.venue,
                        venue_symbol = EXCLUDED.venue_symbol,
                        direction = EXCLUDED.direction,
                        signal_rank = EXCLUDED.signal_rank,
                        signal_score = EXCLUDED.signal_score,
                        confidence = EXCLUDED.confidence,
                        entry_price = EXCLUDED.entry_price,
                        entry_price_gbp = EXCLUDED.entry_price_gbp,
                        stop_loss_price = EXCLUDED.stop_loss_price,
                        stop_loss_price_gbp = EXCLUDED.stop_loss_price_gbp,
                        target_price = EXCLUDED.target_price,
                        target_price_gbp = EXCLUDED.target_price_gbp,
                        risk_pct = EXCLUDED.risk_pct,
                        target_return_pct = EXCLUDED.target_return_pct,
                        holding_window_code = EXCLUDED.holding_window_code,
                        holding_window_minutes = EXCLUDED.holding_window_minutes,
                        movement_pct = EXCLUDED.movement_pct,
                        discovery_score = EXCLUDED.discovery_score,
                        rationale = EXCLUDED.rationale,
                        note = EXCLUDED.note,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            tick_id,
                            item["strategy_id"],
                            item["strategy_family"],
                            item["profile_id"],
                            item["source"],
                            item["symbol"],
                            item["asset_class"],
                            item.get("canonical_instrument_id", ""),
                            item.get("venue", ""),
                            item.get("venue_symbol", item.get("symbol", "")),
                            item.get("direction", "long"),
                            item.get("signal_rank", 0),
                            item.get("signal_score", 0),
                            item.get("confidence", 0),
                            item["entry_price"],
                            item.get("entry_price_gbp"),
                            item["stop_loss_price"],
                            item.get("stop_loss_price_gbp"),
                            item["target_price"],
                            item.get("target_price_gbp"),
                            item.get("risk_pct", 0),
                            item.get("target_return_pct", 0),
                            item["holding_window_code"],
                            item["holding_window_minutes"],
                            item.get("movement_pct"),
                            item.get("discovery_score", 0),
                            item.get("rationale", ""),
                            item.get("note", ""),
                            self._to_json(item),
                        )
                        for item in signals
                    ],
                )

    def _get_strategy_threshold_adaptive_state_sqlite(self) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT state_id, effective_threshold, updated_at, source_tick_id,
                       reason, advice_json
                FROM strategy_threshold_adaptive_state
                WHERE state_id = 'current'
                """
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_strategy_threshold_adaptive_state_postgres(self) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT state_id, effective_threshold, updated_at, source_tick_id,
                           reason, advice_json
                    FROM strategy_threshold_adaptive_state
                    WHERE state_id = 'current'
                    """
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _record_strategy_threshold_adaptive_state_sqlite(
        self,
        *,
        row: dict[str, Any],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO strategy_threshold_adaptive_state (
                    state_id, effective_threshold, updated_at, source_tick_id,
                    reason, advice_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(state_id) DO UPDATE SET
                    effective_threshold = excluded.effective_threshold,
                    updated_at = excluded.updated_at,
                    source_tick_id = excluded.source_tick_id,
                    reason = excluded.reason,
                    advice_json = excluded.advice_json
                """,
                (
                    row["state_id"],
                    row["effective_threshold"],
                    row["updated_at"],
                    row["source_tick_id"],
                    row["reason"],
                    row["advice_json"],
                ),
            )

    def _record_strategy_threshold_adaptive_state_postgres(
        self,
        *,
        row: dict[str, Any],
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO strategy_threshold_adaptive_state (
                        state_id, effective_threshold, updated_at, source_tick_id,
                        reason, advice_json
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT(state_id) DO UPDATE SET
                        effective_threshold = EXCLUDED.effective_threshold,
                        updated_at = EXCLUDED.updated_at,
                        source_tick_id = EXCLUDED.source_tick_id,
                        reason = EXCLUDED.reason,
                        advice_json = EXCLUDED.advice_json
                    """,
                    (
                        row["state_id"],
                        row["effective_threshold"],
                        row["updated_at"],
                        row["source_tick_id"],
                        row["reason"],
                        row["advice_json"],
                    ),
                )

    def _backfill_sqlite_instrument_metadata(
        self,
        connection: sqlite3.Connection,
        *,
        table_name: str,
        timestamp_column: str,
        has_broker: bool,
    ) -> None:
        del timestamp_column
        broker_expr = "broker_id" if has_broker else "''"
        connection.execute(
            f"""
            UPDATE {table_name}
            SET canonical_instrument_id = CASE
                    WHEN canonical_instrument_id <> '' THEN canonical_instrument_id
                    WHEN lower(asset_class) = 'crypto' AND instr(upper(symbol), '/') > 0
                        THEN replace(upper(symbol), '/', '-') || '-SPOT'
                    WHEN lower(asset_class) = 'crypto' AND upper(symbol) LIKE '%USDT'
                        THEN substr(upper(symbol), 1, length(upper(symbol)) - 4) || '-USD-SPOT'
                    WHEN lower(asset_class) = 'crypto' AND upper(symbol) LIKE '%USD'
                        THEN substr(upper(symbol), 1, length(upper(symbol)) - 3) || '-USD-SPOT'
                    WHEN lower(asset_class) IN ('equity', 'etf')
                        THEN upper(symbol) || '-US-EQUITY'
                    ELSE upper(symbol)
                END,
                venue = CASE
                    WHEN venue <> '' THEN venue
                    WHEN lower(COALESCE(source, '')) LIKE '%alpaca%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%alpaca%' THEN 'alpaca'
                    WHEN lower(COALESCE(source, '')) LIKE '%binance%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%binance%' THEN 'binance'
                    WHEN lower(COALESCE(source, '')) LIKE '%coinbase%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%coinbase%' THEN 'coinbase'
                    ELSE venue
                END,
                venue_symbol = CASE
                    WHEN venue_symbol <> '' THEN venue_symbol
                    ELSE upper(symbol)
                END
            WHERE symbol <> ''
              AND (
                  canonical_instrument_id = ''
                  OR venue_symbol = ''
                  OR (
                      venue = ''
                      AND (
                          lower(COALESCE(source, '')) LIKE '%alpaca%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%alpaca%'
                          OR lower(COALESCE(source, '')) LIKE '%binance%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%binance%'
                          OR lower(COALESCE(source, '')) LIKE '%coinbase%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%coinbase%'
                      )
                  )
              )
            """
        )

    def _backfill_postgres_instrument_metadata(
        self,
        cursor: Any,
        *,
        table_name: str,
        has_broker: bool,
    ) -> None:
        broker_expr = "broker_id" if has_broker else "''"
        cursor.execute(
            f"""
            UPDATE {table_name}
            SET canonical_instrument_id = CASE
                    WHEN canonical_instrument_id <> '' THEN canonical_instrument_id
                    WHEN lower(asset_class) = 'crypto' AND strpos(upper(symbol), '/') > 0
                        THEN replace(upper(symbol), '/', '-') || '-SPOT'
                    WHEN lower(asset_class) = 'crypto' AND upper(symbol) LIKE '%USDT'
                        THEN substring(upper(symbol) from 1 for length(upper(symbol)) - 4) || '-USD-SPOT'
                    WHEN lower(asset_class) = 'crypto' AND upper(symbol) LIKE '%USD'
                        THEN substring(upper(symbol) from 1 for length(upper(symbol)) - 3) || '-USD-SPOT'
                    WHEN lower(asset_class) IN ('equity', 'etf')
                        THEN upper(symbol) || '-US-EQUITY'
                    ELSE upper(symbol)
                END,
                venue = CASE
                    WHEN venue <> '' THEN venue
                    WHEN lower(COALESCE(source, '')) LIKE '%alpaca%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%alpaca%' THEN 'alpaca'
                    WHEN lower(COALESCE(source, '')) LIKE '%binance%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%binance%' THEN 'binance'
                    WHEN lower(COALESCE(source, '')) LIKE '%coinbase%'
                      OR lower(COALESCE({broker_expr}, '')) LIKE '%coinbase%' THEN 'coinbase'
                    ELSE venue
                END,
                venue_symbol = CASE
                    WHEN venue_symbol <> '' THEN venue_symbol
                    ELSE upper(symbol)
                END
            WHERE symbol <> ''
              AND (
                  canonical_instrument_id = ''
                  OR venue_symbol = ''
                  OR (
                      venue = ''
                      AND (
                          lower(COALESCE(source, '')) LIKE '%alpaca%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%alpaca%'
                          OR lower(COALESCE(source, '')) LIKE '%binance%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%binance%'
                          OR lower(COALESCE(source, '')) LIKE '%coinbase%'
                          OR lower(COALESCE({broker_expr}, '')) LIKE '%coinbase%'
                      )
                  )
              )
            """
        )

    def _backfill_sqlite_shadow_outcome_instrument_metadata(
        self,
        connection: sqlite3.Connection,
    ) -> None:
        connection.execute(
            """
            UPDATE shadow_trade_outcomes
            SET canonical_instrument_id = COALESCE(
                    (
                        SELECT NULLIF(p.canonical_instrument_id, '')
                        FROM shadow_trade_proposals p
                        WHERE p.proposal_id = shadow_trade_outcomes.proposal_id
                    ),
                    canonical_instrument_id
                ),
                venue = COALESCE(
                    (
                        SELECT NULLIF(p.venue, '')
                        FROM shadow_trade_proposals p
                        WHERE p.proposal_id = shadow_trade_outcomes.proposal_id
                    ),
                    venue
                ),
                venue_symbol = COALESCE(
                    (
                        SELECT NULLIF(p.venue_symbol, '')
                        FROM shadow_trade_proposals p
                        WHERE p.proposal_id = shadow_trade_outcomes.proposal_id
                    ),
                    venue_symbol
                )
            WHERE EXISTS (
                SELECT 1
                FROM shadow_trade_proposals p
                WHERE p.proposal_id = shadow_trade_outcomes.proposal_id
            )
              AND (canonical_instrument_id = '' OR venue = '' OR venue_symbol = '')
            """
        )

    def _backfill_postgres_shadow_outcome_instrument_metadata(self, cursor: Any) -> None:
        cursor.execute(
            """
            UPDATE shadow_trade_outcomes o
            SET canonical_instrument_id = COALESCE(NULLIF(p.canonical_instrument_id, ''), o.canonical_instrument_id),
                venue = COALESCE(NULLIF(p.venue, ''), o.venue),
                venue_symbol = COALESCE(NULLIF(p.venue_symbol, ''), o.venue_symbol)
            FROM shadow_trade_proposals p
            WHERE p.proposal_id = o.proposal_id
              AND (o.canonical_instrument_id = '' OR o.venue = '' OR o.venue_symbol = '')
            """
        )

    def _record_broker_account_snapshots_sqlite(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO broker_account_snapshots (
                    tick_id, broker_id, captured_at, account_status, currency,
                    equity, cash, buying_power, portfolio_value, last_equity,
                    position_market_value, open_position_unrealized_pl, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, broker_id) DO UPDATE SET
                    captured_at = excluded.captured_at,
                    account_status = excluded.account_status,
                    currency = excluded.currency,
                    equity = excluded.equity,
                    cash = excluded.cash,
                    buying_power = excluded.buying_power,
                    portfolio_value = excluded.portfolio_value,
                    last_equity = excluded.last_equity,
                    position_market_value = excluded.position_market_value,
                    open_position_unrealized_pl = excluded.open_position_unrealized_pl,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        row["tick_id"],
                        row["broker_id"],
                        row["captured_at"],
                        row["account_status"],
                        row["currency"],
                        row["equity"],
                        row["cash"],
                        row["buying_power"],
                        row["portfolio_value"],
                        row["last_equity"],
                        row["position_market_value"],
                        row["open_position_unrealized_pl"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_broker_account_snapshots_postgres(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres(scope="execution") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO broker_account_snapshots (
                        tick_id, broker_id, captured_at, account_status, currency,
                        equity, cash, buying_power, portfolio_value, last_equity,
                        position_market_value, open_position_unrealized_pl, raw_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT(tick_id, broker_id) DO UPDATE SET
                        captured_at = EXCLUDED.captured_at,
                        account_status = EXCLUDED.account_status,
                        currency = EXCLUDED.currency,
                        equity = EXCLUDED.equity,
                        cash = EXCLUDED.cash,
                        buying_power = EXCLUDED.buying_power,
                        portfolio_value = EXCLUDED.portfolio_value,
                        last_equity = EXCLUDED.last_equity,
                        position_market_value = EXCLUDED.position_market_value,
                        open_position_unrealized_pl = EXCLUDED.open_position_unrealized_pl,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["tick_id"],
                            row["broker_id"],
                            row["captured_at"],
                            row["account_status"],
                            row["currency"],
                            row["equity"],
                            row["cash"],
                            row["buying_power"],
                            row["portfolio_value"],
                            row["last_equity"],
                            row["position_market_value"],
                            row["open_position_unrealized_pl"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _record_paper_trade_orders_sqlite(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO paper_trade_orders (
                    order_id, tick_id, captured_at, submitted_at, updated_at,
                    environment, mode, source_environment, broker_id, data_provider,
                    execution_provider, canonical_instrument_id, venue, venue_symbol,
                    client_order_id, proposal_id, strategy_id, strategy_family,
                    profile_id, source, symbol, asset_class, side, order_type,
                    time_in_force, order_class, status, is_open, qty, filled_qty,
                    notional_usd, filled_avg_price, limit_price, stop_price,
                    take_profit_price, stop_loss_price, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    tick_id = excluded.tick_id,
                    captured_at = excluded.captured_at,
                    submitted_at = COALESCE(excluded.submitted_at, paper_trade_orders.submitted_at),
                    updated_at = COALESCE(excluded.updated_at, paper_trade_orders.updated_at),
                    environment = COALESCE(NULLIF(excluded.environment, ''), paper_trade_orders.environment),
                    mode = COALESCE(NULLIF(excluded.mode, ''), paper_trade_orders.mode),
                    source_environment = COALESCE(NULLIF(excluded.source_environment, ''), paper_trade_orders.source_environment),
                    broker_id = COALESCE(NULLIF(excluded.broker_id, ''), paper_trade_orders.broker_id),
                    data_provider = COALESCE(NULLIF(excluded.data_provider, ''), paper_trade_orders.data_provider),
                    execution_provider = COALESCE(NULLIF(excluded.execution_provider, ''), paper_trade_orders.execution_provider),
                    canonical_instrument_id = COALESCE(NULLIF(excluded.canonical_instrument_id, ''), paper_trade_orders.canonical_instrument_id),
                    venue = COALESCE(NULLIF(excluded.venue, ''), paper_trade_orders.venue),
                    venue_symbol = COALESCE(NULLIF(excluded.venue_symbol, ''), paper_trade_orders.venue_symbol),
                    client_order_id = CASE
                        WHEN excluded.client_order_id <> '' THEN excluded.client_order_id
                        ELSE paper_trade_orders.client_order_id
                    END,
                    proposal_id = CASE
                        WHEN excluded.proposal_id <> '' THEN excluded.proposal_id
                        ELSE paper_trade_orders.proposal_id
                    END,
                    strategy_id = CASE
                        WHEN excluded.strategy_id <> '' THEN excluded.strategy_id
                        ELSE paper_trade_orders.strategy_id
                    END,
                    strategy_family = CASE
                        WHEN excluded.strategy_family <> '' THEN excluded.strategy_family
                        ELSE paper_trade_orders.strategy_family
                    END,
                    profile_id = CASE
                        WHEN excluded.profile_id <> '' THEN excluded.profile_id
                        ELSE paper_trade_orders.profile_id
                    END,
                    source = CASE
                        WHEN excluded.source <> '' THEN excluded.source
                        ELSE paper_trade_orders.source
                    END,
                    symbol = excluded.symbol,
                    asset_class = CASE
                        WHEN excluded.asset_class <> '' THEN excluded.asset_class
                        ELSE paper_trade_orders.asset_class
                    END,
                    side = excluded.side,
                    order_type = excluded.order_type,
                    time_in_force = excluded.time_in_force,
                    order_class = excluded.order_class,
                    status = excluded.status,
                    is_open = excluded.is_open,
                    qty = COALESCE(excluded.qty, paper_trade_orders.qty),
                    filled_qty = COALESCE(excluded.filled_qty, paper_trade_orders.filled_qty),
                    notional_usd = COALESCE(excluded.notional_usd, paper_trade_orders.notional_usd),
                    filled_avg_price = COALESCE(excluded.filled_avg_price, paper_trade_orders.filled_avg_price),
                    limit_price = COALESCE(excluded.limit_price, paper_trade_orders.limit_price),
                    stop_price = COALESCE(excluded.stop_price, paper_trade_orders.stop_price),
                    take_profit_price = COALESCE(excluded.take_profit_price, paper_trade_orders.take_profit_price),
                    stop_loss_price = COALESCE(excluded.stop_loss_price, paper_trade_orders.stop_loss_price),
                    raw_json = CASE
                        WHEN json_valid(paper_trade_orders.raw_json) AND json_valid(excluded.raw_json)
                        THEN json_patch(paper_trade_orders.raw_json, excluded.raw_json)
                        ELSE excluded.raw_json
                    END
                """,
                [
                    (
                        row["order_id"],
                        row["tick_id"],
                        row["captured_at"],
                        row["submitted_at"],
                        row["updated_at"],
                        row["environment"],
                        row["mode"],
                        row["source_environment"],
                        row["broker_id"],
                        row["data_provider"],
                        row["execution_provider"],
                        row["canonical_instrument_id"],
                        row["venue"],
                        row["venue_symbol"],
                        row["client_order_id"],
                        row["proposal_id"],
                        row["strategy_id"],
                        row["strategy_family"],
                        row["profile_id"],
                        row["source"],
                        row["symbol"],
                        row["asset_class"],
                        row["side"],
                        row["order_type"],
                        row["time_in_force"],
                        row["order_class"],
                        row["status"],
                        row["is_open"],
                        row["qty"],
                        row["filled_qty"],
                        row["notional_usd"],
                        row["filled_avg_price"],
                        row["limit_price"],
                        row["stop_price"],
                        row["take_profit_price"],
                        row["stop_loss_price"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_paper_trade_orders_postgres(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres(scope="execution") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO paper_trade_orders (
                        order_id, tick_id, captured_at, submitted_at, updated_at,
                        environment, mode, source_environment, broker_id, data_provider,
                        execution_provider, canonical_instrument_id, venue, venue_symbol,
                        client_order_id, proposal_id, strategy_id, strategy_family,
                        profile_id, source, symbol, asset_class, side, order_type,
                        time_in_force, order_class, status, is_open, qty, filled_qty,
                        notional_usd, filled_avg_price, limit_price, stop_price,
                        take_profit_price, stop_loss_price, raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(order_id) DO UPDATE SET
                        tick_id = EXCLUDED.tick_id,
                        captured_at = EXCLUDED.captured_at,
                        submitted_at = COALESCE(EXCLUDED.submitted_at, paper_trade_orders.submitted_at),
                        updated_at = COALESCE(EXCLUDED.updated_at, paper_trade_orders.updated_at),
                        environment = COALESCE(NULLIF(EXCLUDED.environment, ''), paper_trade_orders.environment),
                        mode = COALESCE(NULLIF(EXCLUDED.mode, ''), paper_trade_orders.mode),
                        source_environment = COALESCE(NULLIF(EXCLUDED.source_environment, ''), paper_trade_orders.source_environment),
                        broker_id = COALESCE(NULLIF(EXCLUDED.broker_id, ''), paper_trade_orders.broker_id),
                        data_provider = COALESCE(NULLIF(EXCLUDED.data_provider, ''), paper_trade_orders.data_provider),
                        execution_provider = COALESCE(NULLIF(EXCLUDED.execution_provider, ''), paper_trade_orders.execution_provider),
                        canonical_instrument_id = COALESCE(NULLIF(EXCLUDED.canonical_instrument_id, ''), paper_trade_orders.canonical_instrument_id),
                        venue = COALESCE(NULLIF(EXCLUDED.venue, ''), paper_trade_orders.venue),
                        venue_symbol = COALESCE(NULLIF(EXCLUDED.venue_symbol, ''), paper_trade_orders.venue_symbol),
                        client_order_id = COALESCE(NULLIF(EXCLUDED.client_order_id, ''), paper_trade_orders.client_order_id),
                        proposal_id = COALESCE(NULLIF(EXCLUDED.proposal_id, ''), paper_trade_orders.proposal_id),
                        strategy_id = COALESCE(NULLIF(EXCLUDED.strategy_id, ''), paper_trade_orders.strategy_id),
                        strategy_family = COALESCE(NULLIF(EXCLUDED.strategy_family, ''), paper_trade_orders.strategy_family),
                        profile_id = COALESCE(NULLIF(EXCLUDED.profile_id, ''), paper_trade_orders.profile_id),
                        source = COALESCE(NULLIF(EXCLUDED.source, ''), paper_trade_orders.source),
                        symbol = EXCLUDED.symbol,
                        asset_class = COALESCE(NULLIF(EXCLUDED.asset_class, ''), paper_trade_orders.asset_class),
                        side = EXCLUDED.side,
                        order_type = EXCLUDED.order_type,
                        time_in_force = EXCLUDED.time_in_force,
                        order_class = EXCLUDED.order_class,
                        status = EXCLUDED.status,
                        is_open = EXCLUDED.is_open,
                        qty = COALESCE(EXCLUDED.qty, paper_trade_orders.qty),
                        filled_qty = COALESCE(EXCLUDED.filled_qty, paper_trade_orders.filled_qty),
                        notional_usd = COALESCE(EXCLUDED.notional_usd, paper_trade_orders.notional_usd),
                        filled_avg_price = COALESCE(EXCLUDED.filled_avg_price, paper_trade_orders.filled_avg_price),
                        limit_price = COALESCE(EXCLUDED.limit_price, paper_trade_orders.limit_price),
                        stop_price = COALESCE(EXCLUDED.stop_price, paper_trade_orders.stop_price),
                        take_profit_price = COALESCE(EXCLUDED.take_profit_price, paper_trade_orders.take_profit_price),
                        stop_loss_price = COALESCE(EXCLUDED.stop_loss_price, paper_trade_orders.stop_loss_price),
                        raw_json = COALESCE(paper_trade_orders.raw_json, '{}'::jsonb) || EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["order_id"],
                            row["tick_id"],
                            row["captured_at"],
                            row["submitted_at"],
                            row["updated_at"],
                            row["environment"],
                            row["mode"],
                            row["source_environment"],
                            row["broker_id"],
                            row["data_provider"],
                            row["execution_provider"],
                            row["canonical_instrument_id"],
                            row["venue"],
                            row["venue_symbol"],
                            row["client_order_id"],
                            row["proposal_id"],
                            row["strategy_id"],
                            row["strategy_family"],
                            row["profile_id"],
                            row["source"],
                            row["symbol"],
                            row["asset_class"],
                            row["side"],
                            row["order_type"],
                            row["time_in_force"],
                            row["order_class"],
                            row["status"],
                            row["is_open"],
                            row["qty"],
                            row["filled_qty"],
                            row["notional_usd"],
                            row["filled_avg_price"],
                            row["limit_price"],
                            row["stop_price"],
                            row["take_profit_price"],
                            row["stop_loss_price"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _record_paper_execution_decisions_sqlite(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                DELETE FROM paper_execution_decisions
                WHERE tick_id = ?
                  AND strategy_id = ?
                  AND profile_id = ?
                  AND timeframe = ?
                  AND exact_variant_id = ?
                  AND symbol = ?
                  AND decision = ?
                  AND block_reason = ?
                  AND order_id = ?
                """,
                [
                    (
                        row["tick_id"],
                        row["strategy_id"],
                        row["profile_id"],
                        row["timeframe"],
                        row["exact_variant_id"],
                        row["symbol"],
                        row["decision"],
                        row["block_reason"],
                        row["order_id"],
                    )
                    for row in rows
                ],
            )
            connection.executemany(
                """
                INSERT INTO paper_execution_decisions (
                    decision_at, tick_id, strategy_id, profile_id, timeframe,
                    variant_id, exact_variant_id, symbol, signal_seen,
                    proposal_created, decision, block_reason,
                    block_reason_detail, order_id, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["decision_at"],
                        row["tick_id"],
                        row["strategy_id"],
                        row["profile_id"],
                        row["timeframe"],
                        row["variant_id"],
                        row["exact_variant_id"],
                        row["symbol"],
                        1 if row["signal_seen"] else 0,
                        1 if row["proposal_created"] else 0,
                        row["decision"],
                        row["block_reason"],
                        row["block_reason_detail"],
                        row["order_id"],
                        row["metadata_json"],
                    )
                    for row in rows
                ],
            )

    def _record_paper_execution_decisions_postgres(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres(scope="execution") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    DELETE FROM paper_execution_decisions
                    WHERE tick_id = %s
                      AND strategy_id = %s
                      AND profile_id = %s
                      AND timeframe = %s
                      AND exact_variant_id = %s
                      AND symbol = %s
                      AND decision = %s
                      AND block_reason = %s
                      AND order_id = %s
                    """,
                    [
                        (
                            row["tick_id"],
                            row["strategy_id"],
                            row["profile_id"],
                            row["timeframe"],
                            row["exact_variant_id"],
                            row["symbol"],
                            row["decision"],
                            row["block_reason"],
                            row["order_id"],
                        )
                        for row in rows
                    ],
                )
                cursor.executemany(
                    """
                    INSERT INTO paper_execution_decisions (
                        decision_at, tick_id, strategy_id, profile_id, timeframe,
                        variant_id, exact_variant_id, symbol, signal_seen,
                        proposal_created, decision, block_reason,
                        block_reason_detail, order_id, metadata_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    """,
                    [
                        (
                            row["decision_at"],
                            row["tick_id"],
                            row["strategy_id"],
                            row["profile_id"],
                            row["timeframe"],
                            row["variant_id"],
                            row["exact_variant_id"],
                            row["symbol"],
                            row["signal_seen"],
                            row["proposal_created"],
                            row["decision"],
                            row["block_reason"],
                            row["block_reason_detail"],
                            row["order_id"],
                            row["metadata_json"],
                        )
                        for row in rows
                    ],
                )

    def _record_shadow_trade_proposals_sqlite(
        self,
        *,
        proposals: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO shadow_trade_proposals (
                    proposal_id, tick_id, proposed_at, strategy_id, strategy_family, profile_id,
                    environment, mode, source_environment, data_provider, execution_provider,
                    canonical_instrument_id, venue, venue_symbol,
                    source, symbol, asset_class, direction, status, action_bias, opportunity_score,
                    base_signal_score, signal_score, signal_confidence, confidence,
                    allocation_status, fitness_composite_score, fitness_sample_weight,
                    fitness_checkpoints_evaluated, suppress_threshold_used,
                    discovery_score, entry_price, entry_price_gbp, stop_loss_price,
                    stop_loss_price_gbp, target_price, target_price_gbp, risk_pct,
                    target_return_pct, holding_window_code, holding_window_minutes,
                    thesis, risks_json, rationale, note, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    environment = excluded.environment,
                    mode = excluded.mode,
                    source_environment = excluded.source_environment,
                    data_provider = excluded.data_provider,
                    execution_provider = excluded.execution_provider,
                    canonical_instrument_id = excluded.canonical_instrument_id,
                    venue = excluded.venue,
                    venue_symbol = excluded.venue_symbol,
                    strategy_id = excluded.strategy_id,
                    strategy_family = excluded.strategy_family,
                    profile_id = excluded.profile_id,
                    status = excluded.status,
                    action_bias = excluded.action_bias,
                    opportunity_score = excluded.opportunity_score,
                    base_signal_score = excluded.base_signal_score,
                    signal_score = excluded.signal_score,
                    signal_confidence = excluded.signal_confidence,
                    confidence = excluded.confidence,
                    allocation_status = excluded.allocation_status,
                    fitness_composite_score = excluded.fitness_composite_score,
                    fitness_sample_weight = excluded.fitness_sample_weight,
                    fitness_checkpoints_evaluated = excluded.fitness_checkpoints_evaluated,
                    suppress_threshold_used = excluded.suppress_threshold_used,
                    discovery_score = excluded.discovery_score,
                    entry_price = excluded.entry_price,
                    entry_price_gbp = excluded.entry_price_gbp,
                    stop_loss_price = excluded.stop_loss_price,
                    stop_loss_price_gbp = excluded.stop_loss_price_gbp,
                    target_price = excluded.target_price,
                    target_price_gbp = excluded.target_price_gbp,
                    risk_pct = excluded.risk_pct,
                    target_return_pct = excluded.target_return_pct,
                    holding_window_code = excluded.holding_window_code,
                    holding_window_minutes = excluded.holding_window_minutes,
                    thesis = excluded.thesis,
                    risks_json = excluded.risks_json,
                    rationale = excluded.rationale,
                    note = excluded.note,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        item["proposal_id"],
                        item["tick_id"],
                        item["proposed_at"],
                        item.get("strategy_id", ""),
                        item.get("strategy_family", ""),
                        item.get("profile_id", ""),
                        item.get("environment", "paper"),
                        item.get("mode", "paper"),
                        item.get("source_environment", "shadow"),
                        item.get("data_provider", item.get("source", "alpaca")),
                        item.get("execution_provider", "shadow"),
                        item.get("canonical_instrument_id", ""),
                        item.get("venue", ""),
                        item.get("venue_symbol", item.get("symbol", "")),
                        item["source"],
                        item["symbol"],
                        item["asset_class"],
                        item.get("direction", "long"),
                        item.get("status", "active"),
                        item.get("action_bias", "watch"),
                        item.get("opportunity_score", 0),
                        item.get("base_signal_score", item.get("opportunity_score", 0)),
                        item.get("signal_score", item.get("opportunity_score", 0)),
                        item.get("signal_confidence", item.get("confidence", 0)),
                        item.get("confidence", 0),
                        item.get("allocation_status", ""),
                        item.get("fitness_composite_score"),
                        item.get("fitness_sample_weight"),
                        item.get("fitness_checkpoints_evaluated", 0),
                        item.get("suppress_threshold_used"),
                        item.get("discovery_score", 0),
                        item["entry_price"],
                        item.get("entry_price_gbp"),
                        item["stop_loss_price"],
                        item.get("stop_loss_price_gbp"),
                        item["target_price"],
                        item.get("target_price_gbp"),
                        item.get("risk_pct", 0),
                        item.get("target_return_pct", 0),
                        item["holding_window_code"],
                        item["holding_window_minutes"],
                        item.get("thesis", ""),
                        self._to_json(item.get("risks", [])),
                        item.get("rationale", ""),
                        item.get("note", ""),
                        self._to_json(item),
                    )
                    for item in proposals
                ],
            )
            checkpoint_rows = []
            for item in proposals:
                for checkpoint in item.get("checkpoint_windows", []):
                    checkpoint_rows.append(
                        (
                            item["proposal_id"],
                            checkpoint["checkpoint_code"],
                            item.get("environment", "paper"),
                            item.get("mode", "paper"),
                            item.get("source_environment", "shadow"),
                            item.get("data_provider", item.get("source", "alpaca")),
                            item.get("execution_provider", "shadow"),
                            item.get("canonical_instrument_id", ""),
                            item.get("venue", ""),
                            item.get("venue_symbol", item.get("symbol", "")),
                            checkpoint["checkpoint_minutes"],
                            checkpoint["due_at"],
                            "pending",
                        )
                    )
            if checkpoint_rows:
                connection.executemany(
                    """
                    INSERT INTO shadow_trade_outcomes (
                        proposal_id, checkpoint_code, environment, mode,
                        source_environment, data_provider, execution_provider,
                        canonical_instrument_id, venue, venue_symbol,
                        checkpoint_minutes, due_at, outcome_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(proposal_id, checkpoint_code) DO NOTHING
                    """,
                    checkpoint_rows,
                )

    def _record_shadow_trade_proposals_postgres(
        self,
        *,
        proposals: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                INSERT INTO shadow_trade_proposals (
                        proposal_id, tick_id, proposed_at, strategy_id, strategy_family, profile_id,
                        environment, mode, source_environment, data_provider, execution_provider,
                        canonical_instrument_id, venue, venue_symbol,
                        source, symbol, asset_class, direction, status, action_bias, opportunity_score,
                        base_signal_score, signal_score, signal_confidence, confidence,
                        allocation_status, fitness_composite_score, fitness_sample_weight,
                        fitness_checkpoints_evaluated, suppress_threshold_used,
                        discovery_score, entry_price, entry_price_gbp, stop_loss_price,
                        stop_loss_price_gbp, target_price, target_price_gbp, risk_pct,
                        target_return_pct, holding_window_code, holding_window_minutes,
                        thesis, risks_json, rationale, note, raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        environment = EXCLUDED.environment,
                        mode = EXCLUDED.mode,
                        source_environment = EXCLUDED.source_environment,
                        data_provider = EXCLUDED.data_provider,
                        execution_provider = EXCLUDED.execution_provider,
                        canonical_instrument_id = EXCLUDED.canonical_instrument_id,
                        venue = EXCLUDED.venue,
                        venue_symbol = EXCLUDED.venue_symbol,
                        strategy_id = EXCLUDED.strategy_id,
                        strategy_family = EXCLUDED.strategy_family,
                        profile_id = EXCLUDED.profile_id,
                        status = EXCLUDED.status,
                        action_bias = EXCLUDED.action_bias,
                        opportunity_score = EXCLUDED.opportunity_score,
                        base_signal_score = EXCLUDED.base_signal_score,
                        signal_score = EXCLUDED.signal_score,
                        signal_confidence = EXCLUDED.signal_confidence,
                        confidence = EXCLUDED.confidence,
                        allocation_status = EXCLUDED.allocation_status,
                        fitness_composite_score = EXCLUDED.fitness_composite_score,
                        fitness_sample_weight = EXCLUDED.fitness_sample_weight,
                        fitness_checkpoints_evaluated = EXCLUDED.fitness_checkpoints_evaluated,
                        suppress_threshold_used = EXCLUDED.suppress_threshold_used,
                        discovery_score = EXCLUDED.discovery_score,
                        entry_price = EXCLUDED.entry_price,
                        entry_price_gbp = EXCLUDED.entry_price_gbp,
                        stop_loss_price = EXCLUDED.stop_loss_price,
                        stop_loss_price_gbp = EXCLUDED.stop_loss_price_gbp,
                        target_price = EXCLUDED.target_price,
                        target_price_gbp = EXCLUDED.target_price_gbp,
                        risk_pct = EXCLUDED.risk_pct,
                        target_return_pct = EXCLUDED.target_return_pct,
                        holding_window_code = EXCLUDED.holding_window_code,
                        holding_window_minutes = EXCLUDED.holding_window_minutes,
                        thesis = EXCLUDED.thesis,
                        risks_json = EXCLUDED.risks_json,
                        rationale = EXCLUDED.rationale,
                        note = EXCLUDED.note,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            item["proposal_id"],
                            item["tick_id"],
                            item["proposed_at"],
                            item.get("strategy_id", ""),
                            item.get("strategy_family", ""),
                            item.get("profile_id", ""),
                            item.get("environment", "paper"),
                            item.get("mode", "paper"),
                            item.get("source_environment", "shadow"),
                            item.get("data_provider", item.get("source", "alpaca")),
                            item.get("execution_provider", "shadow"),
                            item.get("canonical_instrument_id", ""),
                            item.get("venue", ""),
                            item.get("venue_symbol", item.get("symbol", "")),
                            item["source"],
                            item["symbol"],
                            item["asset_class"],
                            item.get("direction", "long"),
                            item.get("status", "active"),
                            item.get("action_bias", "watch"),
                            item.get("opportunity_score", 0),
                            item.get("base_signal_score", item.get("opportunity_score", 0)),
                            item.get("signal_score", item.get("opportunity_score", 0)),
                            item.get("signal_confidence", item.get("confidence", 0)),
                            item.get("confidence", 0),
                            item.get("allocation_status", ""),
                            item.get("fitness_composite_score"),
                            item.get("fitness_sample_weight"),
                            item.get("fitness_checkpoints_evaluated", 0),
                            item.get("suppress_threshold_used"),
                            item.get("discovery_score", 0),
                            item["entry_price"],
                            item.get("entry_price_gbp"),
                            item["stop_loss_price"],
                            item.get("stop_loss_price_gbp"),
                            item["target_price"],
                            item.get("target_price_gbp"),
                            item.get("risk_pct", 0),
                            item.get("target_return_pct", 0),
                            item["holding_window_code"],
                            item["holding_window_minutes"],
                            item.get("thesis", ""),
                            self._to_json(item.get("risks", [])),
                            item.get("rationale", ""),
                            item.get("note", ""),
                            self._to_json(item),
                        )
                        for item in proposals
                    ],
                )
                checkpoint_rows = []
                for item in proposals:
                    for checkpoint in item.get("checkpoint_windows", []):
                        checkpoint_rows.append(
                            (
                            item["proposal_id"],
                            checkpoint["checkpoint_code"],
                            item.get("environment", "paper"),
                            item.get("mode", "paper"),
                            item.get("source_environment", "shadow"),
                            item.get("data_provider", item.get("source", "alpaca")),
                            item.get("execution_provider", "shadow"),
                            item.get("canonical_instrument_id", ""),
                            item.get("venue", ""),
                            item.get("venue_symbol", item.get("symbol", "")),
                            checkpoint["checkpoint_minutes"],
                            checkpoint["due_at"],
                            "pending",
                            )
                        )
                if checkpoint_rows:
                    cursor.executemany(
                        """
                        INSERT INTO shadow_trade_outcomes (
                            proposal_id, checkpoint_code, environment, mode,
                            source_environment, data_provider, execution_provider,
                            canonical_instrument_id, venue, venue_symbol,
                            checkpoint_minutes, due_at, outcome_status
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT(proposal_id, checkpoint_code) DO NOTHING
                        """,
                        checkpoint_rows,
                    )

    def _record_shadow_trade_outcomes_sqlite(
        self,
        *,
        outcomes: list[dict[str, Any]],
    ) -> None:
        proposal_ids = sorted({str(item["proposal_id"]) for item in outcomes})
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO shadow_trade_outcomes (
                    proposal_id, checkpoint_code, checkpoint_minutes, due_at, evaluated_at,
                    environment, mode, source_environment, data_provider, execution_provider,
                    canonical_instrument_id, venue, venue_symbol,
                    outcome_status, exit_price, exit_price_gbp, realized_return_pct,
                    max_favorable_excursion_pct, max_adverse_excursion_pct, fitness_score,
                    bars_observed, notes, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id, checkpoint_code) DO UPDATE SET
                    checkpoint_minutes = excluded.checkpoint_minutes,
                    due_at = excluded.due_at,
                    evaluated_at = excluded.evaluated_at,
                    environment = excluded.environment,
                    mode = excluded.mode,
                    source_environment = excluded.source_environment,
                    data_provider = excluded.data_provider,
                    execution_provider = excluded.execution_provider,
                    canonical_instrument_id = excluded.canonical_instrument_id,
                    venue = excluded.venue,
                    venue_symbol = excluded.venue_symbol,
                    outcome_status = excluded.outcome_status,
                    exit_price = excluded.exit_price,
                    exit_price_gbp = excluded.exit_price_gbp,
                    realized_return_pct = excluded.realized_return_pct,
                    max_favorable_excursion_pct = excluded.max_favorable_excursion_pct,
                    max_adverse_excursion_pct = excluded.max_adverse_excursion_pct,
                    fitness_score = excluded.fitness_score,
                    bars_observed = excluded.bars_observed,
                    notes = excluded.notes,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        item["proposal_id"],
                        item["checkpoint_code"],
                        item.get("checkpoint_minutes", 0),
                        item["due_at"],
                        item.get("evaluated_at"),
                        item.get("environment", "paper"),
                        item.get("mode", "paper"),
                        item.get("source_environment", "shadow"),
                        item.get("data_provider", "alpaca"),
                        item.get("execution_provider", "shadow"),
                        item.get("canonical_instrument_id", ""),
                        item.get("venue", ""),
                        item.get("venue_symbol", item.get("symbol", "")),
                        item.get("outcome_status", "pending"),
                        item.get("exit_price"),
                        item.get("exit_price_gbp"),
                        item.get("realized_return_pct"),
                        item.get("max_favorable_excursion_pct"),
                        item.get("max_adverse_excursion_pct"),
                        item.get("fitness_score"),
                        item.get("bars_observed", 0),
                        item.get("notes", ""),
                        self._to_json(item),
                    )
                    for item in outcomes
                ],
            )
            if proposal_ids:
                placeholders = ",".join("?" for _ in proposal_ids)
                connection.execute(
                    f"""
                    UPDATE shadow_trade_proposals
                    SET status = 'completed'
                    WHERE proposal_id IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1
                          FROM shadow_trade_outcomes
                          WHERE shadow_trade_outcomes.proposal_id = shadow_trade_proposals.proposal_id
                            AND shadow_trade_outcomes.evaluated_at IS NULL
                      )
                    """,
                    tuple(proposal_ids),
                )

    def _record_shadow_trade_outcomes_postgres(
        self,
        *,
        outcomes: list[dict[str, Any]],
    ) -> None:
        proposal_ids = sorted({str(item["proposal_id"]) for item in outcomes})
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO shadow_trade_outcomes (
                        proposal_id, checkpoint_code, checkpoint_minutes, due_at, evaluated_at,
                        environment, mode, source_environment, data_provider, execution_provider,
                        canonical_instrument_id, venue, venue_symbol,
                        outcome_status, exit_price, exit_price_gbp, realized_return_pct,
                        max_favorable_excursion_pct, max_adverse_excursion_pct, fitness_score,
                        bars_observed, notes, raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(proposal_id, checkpoint_code) DO UPDATE SET
                        checkpoint_minutes = EXCLUDED.checkpoint_minutes,
                        due_at = EXCLUDED.due_at,
                        evaluated_at = EXCLUDED.evaluated_at,
                        environment = EXCLUDED.environment,
                        mode = EXCLUDED.mode,
                        source_environment = EXCLUDED.source_environment,
                        data_provider = EXCLUDED.data_provider,
                        execution_provider = EXCLUDED.execution_provider,
                        canonical_instrument_id = EXCLUDED.canonical_instrument_id,
                        venue = EXCLUDED.venue,
                        venue_symbol = EXCLUDED.venue_symbol,
                        outcome_status = EXCLUDED.outcome_status,
                        exit_price = EXCLUDED.exit_price,
                        exit_price_gbp = EXCLUDED.exit_price_gbp,
                        realized_return_pct = EXCLUDED.realized_return_pct,
                        max_favorable_excursion_pct = EXCLUDED.max_favorable_excursion_pct,
                        max_adverse_excursion_pct = EXCLUDED.max_adverse_excursion_pct,
                        fitness_score = EXCLUDED.fitness_score,
                        bars_observed = EXCLUDED.bars_observed,
                        notes = EXCLUDED.notes,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            item["proposal_id"],
                            item["checkpoint_code"],
                            item.get("checkpoint_minutes", 0),
                            item["due_at"],
                            item.get("evaluated_at"),
                            item.get("environment", "paper"),
                            item.get("mode", "paper"),
                            item.get("source_environment", "shadow"),
                            item.get("data_provider", "alpaca"),
                            item.get("execution_provider", "shadow"),
                            item.get("canonical_instrument_id", ""),
                            item.get("venue", ""),
                            item.get("venue_symbol", item.get("symbol", "")),
                            item.get("outcome_status", "pending"),
                            item.get("exit_price"),
                            item.get("exit_price_gbp"),
                            item.get("realized_return_pct"),
                            item.get("max_favorable_excursion_pct"),
                            item.get("max_adverse_excursion_pct"),
                            item.get("fitness_score"),
                            item.get("bars_observed", 0),
                            item.get("notes", ""),
                            self._to_json(item),
                        )
                        for item in outcomes
                    ],
                )
                if proposal_ids:
                    cursor.execute(
                        """
                        UPDATE shadow_trade_proposals
                        SET status = 'completed'
                        WHERE proposal_id = ANY(%s)
                          AND NOT EXISTS (
                              SELECT 1
                              FROM shadow_trade_outcomes
                              WHERE shadow_trade_outcomes.proposal_id = shadow_trade_proposals.proposal_id
                                AND shadow_trade_outcomes.evaluated_at IS NULL
                          )
                        """,
                        (proposal_ids,),
                    )

    def _record_strategy_fitness_snapshots_sqlite(
        self,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO strategy_fitness_snapshots (
                    tick_id, captured_at, environment, mode, source_environment,
                    broker_id, data_provider, execution_provider,
                    strategy_id, strategy_family, profile_id, asset_class,
                    checkpoint_code, lookback_days, fitness_rank,
                    evaluated_proposals, checkpoints_evaluated, win_count, loss_count,
                    target_hit_count, stop_hit_count, time_exit_count, ambiguous_count,
                    win_rate, loss_rate, target_hit_rate, stop_hit_rate, time_exit_rate,
                    ambiguous_rate, avg_fitness_score, avg_realized_return_pct,
                    avg_max_favorable_excursion_pct, avg_max_adverse_excursion_pct,
                    avg_signal_score, avg_signal_confidence, avg_discovery_score,
                    sample_weight, composite_fitness_score, first_proposed_at,
                    last_evaluated_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tick_id, strategy_id, asset_class, checkpoint_code) DO UPDATE SET
                    captured_at = excluded.captured_at,
                    environment = excluded.environment,
                    mode = excluded.mode,
                    source_environment = excluded.source_environment,
                    broker_id = excluded.broker_id,
                    data_provider = excluded.data_provider,
                    execution_provider = excluded.execution_provider,
                    strategy_family = excluded.strategy_family,
                    profile_id = excluded.profile_id,
                    lookback_days = excluded.lookback_days,
                    fitness_rank = excluded.fitness_rank,
                    evaluated_proposals = excluded.evaluated_proposals,
                    checkpoints_evaluated = excluded.checkpoints_evaluated,
                    win_count = excluded.win_count,
                    loss_count = excluded.loss_count,
                    target_hit_count = excluded.target_hit_count,
                    stop_hit_count = excluded.stop_hit_count,
                    time_exit_count = excluded.time_exit_count,
                    ambiguous_count = excluded.ambiguous_count,
                    win_rate = excluded.win_rate,
                    loss_rate = excluded.loss_rate,
                    target_hit_rate = excluded.target_hit_rate,
                    stop_hit_rate = excluded.stop_hit_rate,
                    time_exit_rate = excluded.time_exit_rate,
                    ambiguous_rate = excluded.ambiguous_rate,
                    avg_fitness_score = excluded.avg_fitness_score,
                    avg_realized_return_pct = excluded.avg_realized_return_pct,
                    avg_max_favorable_excursion_pct = excluded.avg_max_favorable_excursion_pct,
                    avg_max_adverse_excursion_pct = excluded.avg_max_adverse_excursion_pct,
                    avg_signal_score = excluded.avg_signal_score,
                    avg_signal_confidence = excluded.avg_signal_confidence,
                    avg_discovery_score = excluded.avg_discovery_score,
                    sample_weight = excluded.sample_weight,
                    composite_fitness_score = excluded.composite_fitness_score,
                    first_proposed_at = excluded.first_proposed_at,
                    last_evaluated_at = excluded.last_evaluated_at,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        row["tick_id"],
                        row["captured_at"],
                        row["environment"],
                        row["mode"],
                        row["source_environment"],
                        row["broker_id"],
                        row["data_provider"],
                        row["execution_provider"],
                        row["strategy_id"],
                        row["strategy_family"],
                        row["profile_id"],
                        row["asset_class"],
                        row["checkpoint_code"],
                        row["lookback_days"],
                        row["fitness_rank"],
                        row["evaluated_proposals"],
                        row["checkpoints_evaluated"],
                        row["win_count"],
                        row["loss_count"],
                        row["target_hit_count"],
                        row["stop_hit_count"],
                        row["time_exit_count"],
                        row["ambiguous_count"],
                        row["win_rate"],
                        row["loss_rate"],
                        row["target_hit_rate"],
                        row["stop_hit_rate"],
                        row["time_exit_rate"],
                        row["ambiguous_rate"],
                        row["avg_fitness_score"],
                        row["avg_realized_return_pct"],
                        row["avg_max_favorable_excursion_pct"],
                        row["avg_max_adverse_excursion_pct"],
                        row["avg_signal_score"],
                        row["avg_signal_confidence"],
                        row["avg_discovery_score"],
                        row["sample_weight"],
                        row["composite_fitness_score"],
                        row["first_proposed_at"],
                        row["last_evaluated_at"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_strategy_fitness_snapshots_postgres(
        self,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO strategy_fitness_snapshots (
                        tick_id, captured_at, environment, mode, source_environment,
                        broker_id, data_provider, execution_provider,
                        strategy_id, strategy_family, profile_id, asset_class,
                        checkpoint_code, lookback_days, fitness_rank,
                        evaluated_proposals, checkpoints_evaluated, win_count, loss_count,
                        target_hit_count, stop_hit_count, time_exit_count, ambiguous_count,
                        win_rate, loss_rate, target_hit_rate, stop_hit_rate, time_exit_rate,
                        ambiguous_rate, avg_fitness_score, avg_realized_return_pct,
                        avg_max_favorable_excursion_pct, avg_max_adverse_excursion_pct,
                        avg_signal_score, avg_signal_confidence, avg_discovery_score,
                        sample_weight, composite_fitness_score, first_proposed_at,
                        last_evaluated_at, raw_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(tick_id, strategy_id, asset_class, checkpoint_code) DO UPDATE SET
                        captured_at = EXCLUDED.captured_at,
                        environment = EXCLUDED.environment,
                        mode = EXCLUDED.mode,
                        source_environment = EXCLUDED.source_environment,
                        broker_id = EXCLUDED.broker_id,
                        data_provider = EXCLUDED.data_provider,
                        execution_provider = EXCLUDED.execution_provider,
                        strategy_family = EXCLUDED.strategy_family,
                        profile_id = EXCLUDED.profile_id,
                        lookback_days = EXCLUDED.lookback_days,
                        fitness_rank = EXCLUDED.fitness_rank,
                        evaluated_proposals = EXCLUDED.evaluated_proposals,
                        checkpoints_evaluated = EXCLUDED.checkpoints_evaluated,
                        win_count = EXCLUDED.win_count,
                        loss_count = EXCLUDED.loss_count,
                        target_hit_count = EXCLUDED.target_hit_count,
                        stop_hit_count = EXCLUDED.stop_hit_count,
                        time_exit_count = EXCLUDED.time_exit_count,
                        ambiguous_count = EXCLUDED.ambiguous_count,
                        win_rate = EXCLUDED.win_rate,
                        loss_rate = EXCLUDED.loss_rate,
                        target_hit_rate = EXCLUDED.target_hit_rate,
                        stop_hit_rate = EXCLUDED.stop_hit_rate,
                        time_exit_rate = EXCLUDED.time_exit_rate,
                        ambiguous_rate = EXCLUDED.ambiguous_rate,
                        avg_fitness_score = EXCLUDED.avg_fitness_score,
                        avg_realized_return_pct = EXCLUDED.avg_realized_return_pct,
                        avg_max_favorable_excursion_pct = EXCLUDED.avg_max_favorable_excursion_pct,
                        avg_max_adverse_excursion_pct = EXCLUDED.avg_max_adverse_excursion_pct,
                        avg_signal_score = EXCLUDED.avg_signal_score,
                        avg_signal_confidence = EXCLUDED.avg_signal_confidence,
                        avg_discovery_score = EXCLUDED.avg_discovery_score,
                        sample_weight = EXCLUDED.sample_weight,
                        composite_fitness_score = EXCLUDED.composite_fitness_score,
                        first_proposed_at = EXCLUDED.first_proposed_at,
                        last_evaluated_at = EXCLUDED.last_evaluated_at,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["tick_id"],
                            row["captured_at"],
                            row["environment"],
                            row["mode"],
                            row["source_environment"],
                            row["broker_id"],
                            row["data_provider"],
                            row["execution_provider"],
                            row["strategy_id"],
                            row["strategy_family"],
                            row["profile_id"],
                            row["asset_class"],
                            row["checkpoint_code"],
                            row["lookback_days"],
                            row["fitness_rank"],
                            row["evaluated_proposals"],
                            row["checkpoints_evaluated"],
                            row["win_count"],
                            row["loss_count"],
                            row["target_hit_count"],
                            row["stop_hit_count"],
                            row["time_exit_count"],
                            row["ambiguous_count"],
                            row["win_rate"],
                            row["loss_rate"],
                            row["target_hit_rate"],
                            row["stop_hit_rate"],
                            row["time_exit_rate"],
                            row["ambiguous_rate"],
                            row["avg_fitness_score"],
                            row["avg_realized_return_pct"],
                            row["avg_max_favorable_excursion_pct"],
                            row["avg_max_adverse_excursion_pct"],
                            row["avg_signal_score"],
                            row["avg_signal_confidence"],
                            row["avg_discovery_score"],
                            row["sample_weight"],
                            row["composite_fitness_score"],
                            row["first_proposed_at"],
                            row["last_evaluated_at"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _list_recent_shadow_proposal_keys_sqlite(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT strategy_id, source, symbol
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                """,
                (since.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_shadow_proposal_keys_postgres(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT DISTINCT strategy_id, source, symbol
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    """,
                    (since,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_daily_shadow_proposal_counts_sqlite(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT date(proposed_at) AS proposal_date,
                       COALESCE(NULLIF(source_environment, ''), 'shadow') AS lane,
                       COALESCE(NULLIF(environment, ''), 'unknown') AS environment,
                       COALESCE(NULLIF(mode, ''), 'unknown') AS mode,
                       COALESCE(NULLIF(allocation_status, ''), 'untracked') AS allocation_status,
                       COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                       COUNT(*) AS proposal_count,
                       AVG(CASE WHEN allocation_status <> '' THEN base_signal_score ELSE NULL END) AS avg_base_signal_score,
                       MIN(signal_score) AS min_signal_score,
                       MAX(signal_score) AS max_signal_score,
                       AVG(signal_score) AS avg_signal_score,
                       MIN(fitness_composite_score) AS min_fitness_composite_score,
                       MAX(fitness_composite_score) AS max_fitness_composite_score,
                       AVG(fitness_composite_score) AS avg_fitness_composite_score
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                GROUP BY 1, 2, 3, 4, 5, 6
                ORDER BY proposal_date DESC, lane ASC, environment ASC, allocation_status ASC, strategy_id ASC
                """,
                (since.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_daily_shadow_proposal_counts_postgres(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT proposed_at::date AS proposal_date,
                           COALESCE(NULLIF(source_environment, ''), 'shadow') AS lane,
                           COALESCE(NULLIF(environment, ''), 'unknown') AS environment,
                           COALESCE(NULLIF(mode, ''), 'unknown') AS mode,
                           COALESCE(NULLIF(allocation_status, ''), 'untracked') AS allocation_status,
                           COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                           COUNT(*) AS proposal_count,
                           AVG(CASE WHEN allocation_status <> '' THEN base_signal_score ELSE NULL END) AS avg_base_signal_score,
                           MIN(signal_score) AS min_signal_score,
                           MAX(signal_score) AS max_signal_score,
                           AVG(signal_score) AS avg_signal_score,
                           MIN(fitness_composite_score) AS min_fitness_composite_score,
                           MAX(fitness_composite_score) AS max_fitness_composite_score,
                           AVG(fitness_composite_score) AS avg_fitness_composite_score
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    GROUP BY 1, 2, 3, 4, 5, 6
                    ORDER BY proposal_date DESC, lane ASC, environment ASC, allocation_status ASC, strategy_id ASC
                    """,
                    (since,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_daily_proposal_execution_counts_sqlite(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT date(p.proposed_at) AS proposal_date,
                       COALESCE(NULLIF(o.broker_id, ''), 'unknown') AS lane,
                       COALESCE(NULLIF(o.environment, ''), 'unknown') AS environment,
                       COALESCE(NULLIF(o.mode, ''), 'unknown') AS mode,
                       COALESCE(NULLIF(p.allocation_status, ''), 'untracked') AS allocation_status,
                       COALESCE(NULLIF(p.strategy_id, ''), NULLIF(o.strategy_id, ''), 'unassigned') AS strategy_id,
                       COUNT(DISTINCT o.proposal_id) AS proposal_count,
                       COUNT(*) AS order_count,
                       AVG(CASE WHEN p.allocation_status <> '' THEN p.base_signal_score ELSE NULL END) AS avg_base_signal_score,
                       MIN(p.signal_score) AS min_signal_score,
                       MAX(p.signal_score) AS max_signal_score,
                       AVG(p.signal_score) AS avg_signal_score,
                       MIN(p.fitness_composite_score) AS min_fitness_composite_score,
                       MAX(p.fitness_composite_score) AS max_fitness_composite_score,
                       AVG(p.fitness_composite_score) AS avg_fitness_composite_score
                FROM paper_trade_orders o
                JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                WHERE o.proposal_id <> ''
                  AND p.proposed_at >= ?
                GROUP BY 1, 2, 3, 4, 5, 6
                ORDER BY proposal_date DESC, lane ASC, environment ASC, allocation_status ASC, strategy_id ASC
                """,
                (since.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_daily_proposal_execution_counts_postgres(
        self,
        *,
        since: datetime,
    ) -> list[dict[str, Any]]:
        core_schema = self._postgres_core_schema_name()
        lane_schemas = sorted(
            {
                self._postgres_paper_schema_name(),
                self._postgres_live_schema_name(),
                self._postgres_execution_schema_name(),
            }
        )
        rows: list[dict[str, Any]] = []
        with self._connect_postgres(apply_schema=False) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                for lane_schema in lane_schemas:
                    cursor.execute(
                        "SELECT to_regclass(%s)",
                        (f"{lane_schema}.paper_trade_orders",),
                    )
                    if cursor.fetchone()["to_regclass"] is None:
                        continue
                    cursor.execute(
                        sql.SQL(
                            """
                            SELECT p.proposed_at::date AS proposal_date,
                                   COALESCE(NULLIF(o.broker_id, ''), 'unknown') AS lane,
                                   COALESCE(NULLIF(o.environment, ''), 'unknown') AS environment,
                                   COALESCE(NULLIF(o.mode, ''), 'unknown') AS mode,
                                   COALESCE(NULLIF(p.allocation_status, ''), 'untracked') AS allocation_status,
                                   COALESCE(NULLIF(p.strategy_id, ''), NULLIF(o.strategy_id, ''), 'unassigned') AS strategy_id,
                                   COUNT(DISTINCT o.proposal_id) AS proposal_count,
                                   COUNT(*) AS order_count,
                                   AVG(CASE WHEN p.allocation_status <> '' THEN p.base_signal_score ELSE NULL END) AS avg_base_signal_score,
                                   MIN(p.signal_score) AS min_signal_score,
                                   MAX(p.signal_score) AS max_signal_score,
                                   AVG(p.signal_score) AS avg_signal_score,
                                   MIN(p.fitness_composite_score) AS min_fitness_composite_score,
                                   MAX(p.fitness_composite_score) AS max_fitness_composite_score,
                                   AVG(p.fitness_composite_score) AS avg_fitness_composite_score
                            FROM {}.paper_trade_orders o
                            JOIN {}.shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                            WHERE o.proposal_id <> ''
                              AND p.proposed_at >= %s
                            GROUP BY 1, 2, 3, 4, 5, 6
                            ORDER BY proposal_date DESC, lane ASC, environment ASC, allocation_status ASC, strategy_id ASC
                            """
                        ).format(
                            sql.Identifier(lane_schema),
                            sql.Identifier(core_schema),
                        ),
                        (since,),
                    )
                    rows.extend(dict(row) for row in cursor.fetchall())
        return rows

    def _list_due_shadow_trade_outcomes_sqlite(
        self,
        *,
        as_of: datetime,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT o.proposal_id, o.checkpoint_code, o.checkpoint_minutes, o.due_at,
                       o.evaluated_at, p.proposed_at, p.source, p.symbol, p.asset_class,
                       p.environment, p.mode, p.source_environment, p.data_provider,
                       p.execution_provider, p.canonical_instrument_id, p.venue,
                       p.venue_symbol,
                       p.entry_price, p.entry_price_gbp, p.stop_loss_price, p.target_price,
                       p.risk_pct, p.holding_window_code, p.holding_window_minutes,
                       p.raw_json
                FROM shadow_trade_outcomes o
                JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                WHERE o.evaluated_at IS NULL
                  AND o.due_at <= ?
                ORDER BY o.due_at ASC, o.proposal_id ASC
                LIMIT ?
                """,
                (as_of.isoformat(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_due_shadow_trade_outcomes_postgres(
        self,
        *,
        as_of: datetime,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT o.proposal_id, o.checkpoint_code, o.checkpoint_minutes, o.due_at,
                           o.evaluated_at, p.proposed_at, p.source, p.symbol, p.asset_class,
                           p.environment, p.mode, p.source_environment, p.data_provider,
                           p.execution_provider, p.canonical_instrument_id, p.venue,
                           p.venue_symbol,
                           p.entry_price, p.entry_price_gbp, p.stop_loss_price, p.target_price,
                           p.risk_pct, p.holding_window_code, p.holding_window_minutes,
                           p.raw_json
                    FROM shadow_trade_outcomes o
                    JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                    WHERE o.evaluated_at IS NULL
                      AND o.due_at <= %s
                    ORDER BY o.due_at ASC, o.proposal_id ASC
                    LIMIT %s
                    """,
                    (as_of, limit),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_signal_score_impact_rows_sqlite(
        self,
        *,
        since: datetime,
        recent_limit: int,
    ) -> dict[str, list[dict[str, Any]]]:
        with self._connect_sqlite() as connection:
            bucket_rows = connection.execute(
                """
                SELECT ROUND(signal_score, 1) AS score_bucket,
                       COUNT(*) AS proposal_count
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                GROUP BY 1
                ORDER BY score_bucket DESC
                """,
                (since.isoformat(),),
            ).fetchall()
            base_bucket_rows = connection.execute(
                """
                SELECT ROUND(base_signal_score, 1) AS score_bucket,
                       COUNT(*) AS proposal_count
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                  AND base_signal_score IS NOT NULL
                GROUP BY 1
                ORDER BY score_bucket DESC
                """,
                (since.isoformat(),),
            ).fetchall()
            strategy_rows = connection.execute(
                """
                SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                       COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                       COUNT(*) AS proposal_count,
                       AVG(base_signal_score) AS avg_base_signal_score,
                       AVG(signal_score) AS avg_signal_score,
                       MIN(signal_score) AS min_signal_score,
                       MAX(signal_score) AS max_signal_score,
                       SUM(CASE WHEN allocation_status = 'score_to_trade' THEN 1 ELSE 0 END) AS score_to_trade_count
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                GROUP BY 1, 2
                ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC
                """,
                (since.isoformat(),),
            ).fetchall()
            strategy_bucket_rows = connection.execute(
                """
                SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                       COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                       ROUND(signal_score, 1) AS score_bucket,
                       COUNT(*) AS proposal_count
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                GROUP BY 1, 2, 3
                ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC, score_bucket DESC
                """,
                (since.isoformat(),),
            ).fetchall()
            strategy_base_bucket_rows = connection.execute(
                """
                SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                       COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                       ROUND(base_signal_score, 1) AS score_bucket,
                       COUNT(*) AS proposal_count
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                  AND base_signal_score IS NOT NULL
                GROUP BY 1, 2, 3
                ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC, score_bucket DESC
                """,
                (since.isoformat(),),
            ).fetchall()
            allocation_rows = connection.execute(
                """
                SELECT COALESCE(NULLIF(allocation_status, ''), 'untracked') AS allocation_status,
                       COUNT(*) AS proposal_count,
                       AVG(signal_score) AS avg_signal_score,
                       MIN(signal_score) AS min_signal_score,
                       MAX(signal_score) AS max_signal_score
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                GROUP BY 1
                ORDER BY proposal_count DESC, allocation_status ASC
                """,
                (since.isoformat(),),
            ).fetchall()
            recent_rows = connection.execute(
                """
                SELECT proposed_at, environment, mode, source_environment,
                       COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                       symbol, asset_class, allocation_status,
                       base_signal_score, signal_score, fitness_composite_score,
                       target_return_pct
                FROM shadow_trade_proposals
                WHERE proposed_at >= ?
                ORDER BY signal_score DESC, proposed_at DESC
                LIMIT ?
                """,
                (since.isoformat(), recent_limit),
            ).fetchall()
        return {
            "buckets": [dict(row) for row in bucket_rows],
            "base_buckets": [dict(row) for row in base_bucket_rows],
            "strategies": [dict(row) for row in strategy_rows],
            "strategy_buckets": [dict(row) for row in strategy_bucket_rows],
            "strategy_base_buckets": [dict(row) for row in strategy_base_bucket_rows],
            "allocations": [dict(row) for row in allocation_rows],
            "recent": [dict(row) for row in recent_rows],
        }

    def _list_signal_score_impact_rows_postgres(
        self,
        *,
        since: datetime,
        recent_limit: int,
    ) -> dict[str, list[dict[str, Any]]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT ROUND(signal_score::numeric, 1)::double precision AS score_bucket,
                           COUNT(*) AS proposal_count
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    GROUP BY 1
                    ORDER BY score_bucket DESC
                    """,
                    (since,),
                )
                bucket_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT ROUND(base_signal_score::numeric, 1)::double precision AS score_bucket,
                           COUNT(*) AS proposal_count
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                      AND base_signal_score IS NOT NULL
                    GROUP BY 1
                    ORDER BY score_bucket DESC
                    """,
                    (since,),
                )
                base_bucket_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                           COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                           COUNT(*) AS proposal_count,
                           AVG(base_signal_score) AS avg_base_signal_score,
                           AVG(signal_score) AS avg_signal_score,
                           MIN(signal_score) AS min_signal_score,
                           MAX(signal_score) AS max_signal_score,
                           SUM(CASE WHEN allocation_status = 'score_to_trade' THEN 1 ELSE 0 END) AS score_to_trade_count
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    GROUP BY 1, 2
                    ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC
                    """,
                    (since,),
                )
                strategy_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                           COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                           ROUND(signal_score::numeric, 1)::double precision AS score_bucket,
                           COUNT(*) AS proposal_count
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    GROUP BY 1, 2, 3
                    ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC, score_bucket DESC
                    """,
                    (since,),
                )
                strategy_bucket_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                           COALESCE(NULLIF(asset_class, ''), 'unknown') AS asset_class,
                           ROUND(base_signal_score::numeric, 1)::double precision AS score_bucket,
                           COUNT(*) AS proposal_count
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                      AND base_signal_score IS NOT NULL
                    GROUP BY 1, 2, 3
                    ORDER BY proposal_count DESC, strategy_id ASC, asset_class ASC, score_bucket DESC
                    """,
                    (since,),
                )
                strategy_base_bucket_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT COALESCE(NULLIF(allocation_status, ''), 'untracked') AS allocation_status,
                           COUNT(*) AS proposal_count,
                           AVG(signal_score) AS avg_signal_score,
                           MIN(signal_score) AS min_signal_score,
                           MAX(signal_score) AS max_signal_score
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    GROUP BY 1
                    ORDER BY proposal_count DESC, allocation_status ASC
                    """,
                    (since,),
                )
                allocation_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT proposed_at, environment, mode, source_environment,
                           COALESCE(NULLIF(strategy_id, ''), 'unassigned') AS strategy_id,
                           symbol, asset_class, allocation_status,
                           base_signal_score, signal_score, fitness_composite_score,
                           target_return_pct
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s
                    ORDER BY signal_score DESC, proposed_at DESC
                    LIMIT %s
                    """,
                    (since, recent_limit),
                )
                recent_rows = cursor.fetchall()
        return {
            "buckets": [dict(row) for row in bucket_rows],
            "base_buckets": [dict(row) for row in base_bucket_rows],
            "strategies": [dict(row) for row in strategy_rows],
            "strategy_buckets": [dict(row) for row in strategy_bucket_rows],
            "strategy_base_buckets": [dict(row) for row in strategy_base_bucket_rows],
            "allocations": [dict(row) for row in allocation_rows],
            "recent": [dict(row) for row in recent_rows],
        }

    def _list_recent_daily_realized_pnl_sqlite(
        self,
        *,
        strategy_id: str,
        cutoff: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                WITH fills AS (
                    SELECT proposal_id, strategy_id, symbol, side, submitted_at,
                           COALESCE(filled_qty, 0) AS filled_qty,
                           COALESCE(filled_avg_price, 0) AS filled_avg_price
                    FROM paper_trade_orders
                    WHERE status = 'filled'
                      AND proposal_id <> ''
                      AND strategy_id = ?
                ),
                round_trips AS (
                    SELECT proposal_id, symbol,
                           MAX(submitted_at) FILTER (WHERE side = 'sell') AS exit_at,
                           SUM(filled_qty * filled_avg_price) FILTER (WHERE side = 'buy') AS buy_value,
                           SUM(filled_qty * filled_avg_price) FILTER (WHERE side = 'sell') AS sell_value
                    FROM fills
                    GROUP BY proposal_id, symbol
                    HAVING COUNT(*) FILTER (WHERE side = 'buy') > 0
                       AND COUNT(*) FILTER (WHERE side = 'sell') > 0
                )
                SELECT DATE(exit_at) AS exit_date,
                       SUM(sell_value - buy_value) AS realized_pnl_usd,
                       COUNT(*) AS closed_trades,
                       SUM(CASE WHEN sell_value - buy_value > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN sell_value - buy_value <= 0 THEN 1 ELSE 0 END) AS non_wins
                FROM round_trips
                WHERE exit_at >= ?
                GROUP BY DATE(exit_at)
                ORDER BY DATE(exit_at) DESC
                """,
                (strategy_id, cutoff.isoformat()),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_daily_realized_pnl_postgres(
        self,
        *,
        strategy_id: str,
        cutoff: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH fills AS (
                        SELECT proposal_id, strategy_id, symbol, side, submitted_at,
                               COALESCE(filled_qty, 0) AS filled_qty,
                               COALESCE(filled_avg_price, 0) AS filled_avg_price
                        FROM paper_trade_orders
                        WHERE status = 'filled'
                          AND proposal_id <> ''
                          AND strategy_id = %s
                    ),
                    round_trips AS (
                        SELECT proposal_id, symbol,
                               MAX(submitted_at) FILTER (WHERE side = 'sell') AS exit_at,
                               SUM(filled_qty * filled_avg_price) FILTER (WHERE side = 'buy') AS buy_value,
                               SUM(filled_qty * filled_avg_price) FILTER (WHERE side = 'sell') AS sell_value
                        FROM fills
                        GROUP BY proposal_id, symbol
                        HAVING COUNT(*) FILTER (WHERE side = 'buy') > 0
                           AND COUNT(*) FILTER (WHERE side = 'sell') > 0
                    )
                    SELECT DATE(exit_at) AS exit_date,
                           SUM(sell_value - buy_value) AS realized_pnl_usd,
                           COUNT(*) AS closed_trades,
                           SUM(CASE WHEN sell_value - buy_value > 0 THEN 1 ELSE 0 END) AS wins,
                           SUM(CASE WHEN sell_value - buy_value <= 0 THEN 1 ELSE 0 END) AS non_wins
                    FROM round_trips
                    WHERE exit_at >= %s
                    GROUP BY DATE(exit_at)
                    ORDER BY DATE(exit_at) DESC
                    """,
                    (strategy_id, cutoff),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_fitness_rows_sqlite(
        self,
        *,
        as_of: datetime,
        lookback_days: int,
        source_environments: tuple[str, ...],
        execution_providers: tuple[str, ...],
        strategy_ids: tuple[str, ...],
        profile_ids: tuple[str, ...],
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        cutoff = None
        if lookback_days > 0:
            cutoff = (as_of - timedelta(days=lookback_days)).isoformat()
        conditions = ["p.strategy_id != ''", "o.evaluated_at IS NOT NULL"]
        params_base: list[Any] = []
        if cutoff is not None:
            conditions.append("p.proposed_at >= ?")
            params_base.append(cutoff)
        if source_environments:
            conditions.append(
                f"p.source_environment IN ({','.join('?' for _ in source_environments)})"
            )
            params_base.extend(source_environments)
        if execution_providers:
            conditions.append(
                f"p.execution_provider IN ({','.join('?' for _ in execution_providers)})"
            )
            params_base.extend(execution_providers)
        if strategy_ids:
            conditions.append(f"p.strategy_id IN ({','.join('?' for _ in strategy_ids)})")
            params_base.extend(strategy_ids)
        if profile_ids:
            conditions.append(f"p.profile_id IN ({','.join('?' for _ in profile_ids)})")
            params_base.extend(profile_ids)
        if note_prefix:
            conditions.append("p.note LIKE ?")
            params_base.append(f"{note_prefix}%")
        where_clause = " AND ".join(conditions)

        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                    SELECT p.strategy_id, p.strategy_family, p.profile_id, p.asset_class,
                           o.checkpoint_code, 0 AS lookback_days,
                           COUNT(DISTINCT p.proposal_id) AS evaluated_proposals,
                           COUNT(o.proposal_id) AS checkpoints_evaluated,
                           SUM(CASE WHEN o.realized_return_pct > 0 THEN 1 ELSE 0 END) AS win_count,
                           SUM(CASE WHEN o.realized_return_pct < 0 THEN 1 ELSE 0 END) AS loss_count,
                           SUM(CASE WHEN o.outcome_status = 'target_hit' THEN 1 ELSE 0 END) AS target_hit_count,
                           SUM(CASE WHEN o.outcome_status = 'stop_hit' THEN 1 ELSE 0 END) AS stop_hit_count,
                           SUM(CASE WHEN o.outcome_status = 'time_exit' THEN 1 ELSE 0 END) AS time_exit_count,
                           SUM(CASE WHEN o.outcome_status = 'ambiguous_range' THEN 1 ELSE 0 END) AS ambiguous_count,
                           AVG(o.fitness_score) AS avg_fitness_score,
                           AVG(o.realized_return_pct) AS avg_realized_return_pct,
                           AVG(o.max_favorable_excursion_pct) AS avg_max_favorable_excursion_pct,
                           AVG(o.max_adverse_excursion_pct) AS avg_max_adverse_excursion_pct,
                           AVG(p.signal_score) AS avg_signal_score,
                           AVG(p.signal_confidence) AS avg_signal_confidence,
                           AVG(p.discovery_score) AS avg_discovery_score,
                           MIN(p.proposed_at) AS first_proposed_at,
                           MAX(o.evaluated_at) AS last_evaluated_at
                    FROM shadow_trade_proposals p
                    JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                    WHERE {where_clause}
                    GROUP BY p.strategy_id, p.strategy_family, p.profile_id, p.asset_class, o.checkpoint_code
                    ORDER BY avg_fitness_score DESC, checkpoints_evaluated DESC, p.strategy_id ASC
                """,
                tuple(params_base),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_fitness_rows_postgres(
        self,
        *,
        as_of: datetime,
        lookback_days: int,
        source_environments: tuple[str, ...],
        execution_providers: tuple[str, ...],
        strategy_ids: tuple[str, ...],
        profile_ids: tuple[str, ...],
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        cutoff = None
        if lookback_days > 0:
            cutoff = as_of - timedelta(days=lookback_days)
        conditions = ["p.strategy_id != ''", "o.evaluated_at IS NOT NULL"]
        params: list[Any] = []
        if cutoff is not None:
            conditions.append("p.proposed_at >= %s")
            params.append(cutoff)
        if source_environments:
            conditions.append("p.source_environment = ANY(%s)")
            params.append(list(source_environments))
        if execution_providers:
            conditions.append("p.execution_provider = ANY(%s)")
            params.append(list(execution_providers))
        if strategy_ids:
            conditions.append("p.strategy_id = ANY(%s)")
            params.append(list(strategy_ids))
        if profile_ids:
            conditions.append("p.profile_id = ANY(%s)")
            params.append(list(profile_ids))
        if note_prefix:
            conditions.append("p.note LIKE %s")
            params.append(f"{note_prefix}%")
        where_clause = " AND ".join(conditions)

        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                        SELECT p.strategy_id, p.strategy_family, p.profile_id, p.asset_class,
                               o.checkpoint_code, 0 AS lookback_days,
                               COUNT(DISTINCT p.proposal_id) AS evaluated_proposals,
                               COUNT(o.proposal_id) AS checkpoints_evaluated,
                               SUM(CASE WHEN o.realized_return_pct > 0 THEN 1 ELSE 0 END) AS win_count,
                               SUM(CASE WHEN o.realized_return_pct < 0 THEN 1 ELSE 0 END) AS loss_count,
                               SUM(CASE WHEN o.outcome_status = 'target_hit' THEN 1 ELSE 0 END) AS target_hit_count,
                               SUM(CASE WHEN o.outcome_status = 'stop_hit' THEN 1 ELSE 0 END) AS stop_hit_count,
                               SUM(CASE WHEN o.outcome_status = 'time_exit' THEN 1 ELSE 0 END) AS time_exit_count,
                               SUM(CASE WHEN o.outcome_status = 'ambiguous_range' THEN 1 ELSE 0 END) AS ambiguous_count,
                               AVG(o.fitness_score) AS avg_fitness_score,
                               AVG(o.realized_return_pct) AS avg_realized_return_pct,
                               AVG(o.max_favorable_excursion_pct) AS avg_max_favorable_excursion_pct,
                               AVG(o.max_adverse_excursion_pct) AS avg_max_adverse_excursion_pct,
                               AVG(p.signal_score) AS avg_signal_score,
                               AVG(p.signal_confidence) AS avg_signal_confidence,
                               AVG(p.discovery_score) AS avg_discovery_score,
                               MIN(p.proposed_at) AS first_proposed_at,
                               MAX(o.evaluated_at) AS last_evaluated_at
                        FROM shadow_trade_proposals p
                        JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                        WHERE {where_clause}
                        GROUP BY p.strategy_id, p.strategy_family, p.profile_id, p.asset_class, o.checkpoint_code
                        ORDER BY avg_fitness_score DESC, checkpoints_evaluated DESC, p.strategy_id ASC
                    """,
                    tuple(params),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_fitness_evidence_mix_sqlite(
        self,
        *,
        as_of: datetime,
        lookback_days: int,
        source_environments: tuple[str, ...],
        execution_providers: tuple[str, ...],
        strategy_ids: tuple[str, ...],
        profile_ids: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        cutoff = (as_of - timedelta(days=lookback_days)).isoformat() if lookback_days > 0 else None
        conditions = ["p.strategy_id != ''", "o.evaluated_at IS NOT NULL"]
        params: list[Any] = []
        if cutoff is not None:
            conditions.append("p.proposed_at >= ?")
            params.append(cutoff)
        if source_environments:
            conditions.append(f"p.source_environment IN ({','.join('?' for _ in source_environments)})")
            params.extend(source_environments)
        if execution_providers:
            conditions.append(f"p.execution_provider IN ({','.join('?' for _ in execution_providers)})")
            params.extend(execution_providers)
        if strategy_ids:
            conditions.append(f"p.strategy_id IN ({','.join('?' for _ in strategy_ids)})")
            params.extend(strategy_ids)
        if profile_ids:
            conditions.append(f"p.profile_id IN ({','.join('?' for _ in profile_ids)})")
            params.extend(profile_ids)
        where_clause = " AND ".join(conditions)
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT p.environment, p.source_environment, p.execution_provider,
                       COUNT(DISTINCT p.proposal_id) AS evaluated_proposals
                FROM shadow_trade_proposals p
                JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                WHERE {where_clause}
                GROUP BY p.environment, p.source_environment, p.execution_provider
                ORDER BY evaluated_proposals DESC, p.environment ASC
                """,
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_fitness_evidence_mix_postgres(
        self,
        *,
        as_of: datetime,
        lookback_days: int,
        source_environments: tuple[str, ...],
        execution_providers: tuple[str, ...],
        strategy_ids: tuple[str, ...],
        profile_ids: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        cutoff = as_of - timedelta(days=lookback_days) if lookback_days > 0 else None
        conditions = ["p.strategy_id != ''", "o.evaluated_at IS NOT NULL"]
        params: list[Any] = []
        if cutoff is not None:
            conditions.append("p.proposed_at >= %s")
            params.append(cutoff)
        if source_environments:
            conditions.append("p.source_environment = ANY(%s)")
            params.append(list(source_environments))
        if execution_providers:
            conditions.append("p.execution_provider = ANY(%s)")
            params.append(list(execution_providers))
        if strategy_ids:
            conditions.append("p.strategy_id = ANY(%s)")
            params.append(list(strategy_ids))
        if profile_ids:
            conditions.append("p.profile_id = ANY(%s)")
            params.append(list(profile_ids))
        where_clause = " AND ".join(conditions)
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT p.environment, p.source_environment, p.execution_provider,
                           COUNT(DISTINCT p.proposal_id) AS evaluated_proposals
                    FROM shadow_trade_proposals p
                    JOIN shadow_trade_outcomes o ON o.proposal_id = p.proposal_id
                    WHERE {where_clause}
                    GROUP BY p.environment, p.source_environment, p.execution_provider
                    ORDER BY evaluated_proposals DESC, p.environment ASC
                    """,
                    tuple(params),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_proposal_events_sqlite(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT proposed_at, strategy_id, source, symbol
                FROM shadow_trade_proposals
                WHERE proposed_at >= ? AND proposed_at <= ?
                ORDER BY proposed_at ASC, proposal_id ASC
                """,
                (start_at.isoformat(), end_at.isoformat()),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_proposal_events_postgres(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT proposed_at, strategy_id, source, symbol
                    FROM shadow_trade_proposals
                    WHERE proposed_at >= %s AND proposed_at <= %s
                    ORDER BY proposed_at ASC, proposal_id ASC
                    """,
                    (start_at, end_at),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_market_bars_for_window_sqlite(
        self,
        *,
        source: str,
        symbol: str,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT captured_at, bar_timestamp, open_price, high_price, low_price,
                       close_price, open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                       volume, trade_count
                FROM market_data_latest_bars
                WHERE source = ? AND symbol = ?
                  AND captured_at >= ? AND captured_at <= ?
                ORDER BY captured_at ASC
                """,
                (
                    source,
                    symbol,
                    start_at.isoformat(),
                    end_at.isoformat(),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_historical_bars_sqlite(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
        limit: int | None = None,
        per_symbol_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if not sources:
            return []

        conditions = ["timeframe = ?", f"source IN ({','.join('?' for _ in sources)})"]
        params: list[Any] = [timeframe, *sources]
        if start_at is not None:
            conditions.append("bar_timestamp >= ?")
            params.append(start_at.isoformat())
        if end_at is not None:
            conditions.append("bar_timestamp <= ?")
            params.append(end_at.isoformat())
        if symbols:
            conditions.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)

        where_clause = " AND ".join(conditions)
        limit_clause = f" LIMIT {int(limit or 0)}" if int(limit or 0) > 0 else ""
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT batch_id, captured_at, source, asset_class, symbol, timeframe,
                       canonical_instrument_id, venue, venue_symbol,
                       bar_timestamp, quote_currency, usd_to_gbp_rate,
                       open_price, high_price, low_price, close_price,
                       open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                       volume, trade_count, vwap
                FROM market_data_historical_bars
                WHERE {where_clause}
                ORDER BY bar_timestamp ASC, source ASC, symbol ASC
                {limit_clause}
                """,
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def _summarize_historical_bars_range_sqlite(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
    ) -> dict[str, Any]:
        if not sources:
            return {
                "matching_rows": 0,
                "distinct_timestamps": 0,
                "earliest_bar_timestamp": None,
                "latest_bar_timestamp": None,
            }

        conditions = ["timeframe = ?", f"source IN ({','.join('?' for _ in sources)})"]
        params: list[Any] = [timeframe, *sources]
        if start_at is not None:
            conditions.append("bar_timestamp >= ?")
            params.append(start_at.isoformat())
        if end_at is not None:
            conditions.append("bar_timestamp <= ?")
            params.append(end_at.isoformat())
        if symbols:
            conditions.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)
        where_clause = " AND ".join(conditions)
        with self._connect_sqlite() as connection:
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS matching_rows,
                       COUNT(DISTINCT bar_timestamp) AS distinct_timestamps,
                       MIN(bar_timestamp) AS earliest_bar_timestamp,
                       MAX(bar_timestamp) AS latest_bar_timestamp
                FROM market_data_historical_bars
                WHERE {where_clause}
                """,
                tuple(params),
            ).fetchone()
        return dict(row or {})

    def _get_historical_bars_for_window_sqlite(
        self,
        *,
        source: str,
        symbol: str,
        timeframe: str,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT bar_timestamp AS captured_at, bar_timestamp, open_price, high_price, low_price,
                       close_price, open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                       volume, trade_count
                FROM market_data_historical_bars
                WHERE source = ? AND symbol = ? AND timeframe = ?
                  AND bar_timestamp >= ? AND bar_timestamp <= ?
                ORDER BY bar_timestamp ASC
                """,
                (
                    source,
                    symbol,
                    timeframe,
                    start_at.isoformat(),
                    end_at.isoformat(),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def _get_market_bars_for_window_postgres(
        self,
        *,
        source: str,
        symbol: str,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT captured_at, bar_timestamp, open_price, high_price, low_price,
                           close_price, open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                           volume, trade_count
                    FROM market_data_latest_bars
                    WHERE source = %s AND symbol = %s
                      AND captured_at >= %s AND captured_at <= %s
                    ORDER BY captured_at ASC
                    """,
                    (
                        source,
                        symbol,
                        start_at,
                        end_at,
                    ),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_historical_bars_postgres(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
        limit: int | None,
        per_symbol_limit: int | None,
    ) -> list[dict[str, Any]]:
        return self._run_postgres_read_with_deadlock_retry(
            startup_phase="runtime_historical_bar_read",
            runtime_phase="historical_replay_diagnostics",
            db_operation="list_historical_bars",
            db_table="market_data_historical_bars",
            query_purpose="replay_window_selection_and_freshness_diagnostics",
            transaction_boundary="transaction_open",
            operation=lambda: self._list_historical_bars_postgres_once(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols,
                limit=limit,
                per_symbol_limit=per_symbol_limit,
            ),
        )

    def _list_historical_bars_postgres_once(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
        limit: int | None,
        per_symbol_limit: int | None,
    ) -> list[dict[str, Any]]:
        if not sources:
            return []

        conditions = ["timeframe = %s", "source = ANY(%s)"]
        params: list[Any] = [timeframe, sources]
        if start_at is not None:
            conditions.append("bar_timestamp >= %s")
            params.append(start_at)
        if end_at is not None:
            conditions.append("bar_timestamp <= %s")
            params.append(end_at)
        if symbols:
            conditions.append("symbol = ANY(%s)")
            params.append(symbols)

        where_clause = " AND ".join(conditions)
        capped_by_symbol = int(per_symbol_limit or 0) > 0
        limit_clause = ""
        limit_params: list[Any] = []
        if int(limit or 0) > 0:
            limit_clause = "LIMIT %s"
            limit_params.append(int(limit or 0))
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                if capped_by_symbol:
                    cursor.execute(
                        f"""
                        WITH ranked_bars AS (
                            SELECT batch_id, captured_at, source, asset_class, symbol, timeframe,
                                   canonical_instrument_id, venue, venue_symbol,
                                   bar_timestamp, quote_currency, usd_to_gbp_rate,
                                   open_price, high_price, low_price, close_price,
                                   open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                                   volume, trade_count, vwap,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY source, symbol, timeframe
                                       ORDER BY bar_timestamp DESC
                                   ) AS row_rank
                            FROM market_data_historical_bars
                            WHERE {where_clause}
                        )
                        SELECT batch_id, captured_at, source, asset_class, symbol, timeframe,
                               canonical_instrument_id, venue, venue_symbol,
                               bar_timestamp, quote_currency, usd_to_gbp_rate,
                               open_price, high_price, low_price, close_price,
                               open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                               volume, trade_count, vwap
                        FROM ranked_bars
                        WHERE row_rank <= %s
                        ORDER BY bar_timestamp ASC, source ASC, symbol ASC
                        {limit_clause}
                        """,
                        tuple(params + [int(per_symbol_limit or 0)] + limit_params),
                    )
                else:
                    cursor.execute(
                        f"""
                        SELECT batch_id, captured_at, source, asset_class, symbol, timeframe,
                               canonical_instrument_id, venue, venue_symbol,
                               bar_timestamp, quote_currency, usd_to_gbp_rate,
                               open_price, high_price, low_price, close_price,
                               open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                               volume, trade_count, vwap
                        FROM market_data_historical_bars
                        WHERE {where_clause}
                        ORDER BY bar_timestamp ASC, source ASC, symbol ASC
                        {limit_clause}
                        """,
                        tuple(params + limit_params),
                    )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_historical_bars_for_window_postgres(
        self,
        *,
        source: str,
        symbol: str,
        timeframe: str,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT bar_timestamp AS captured_at, bar_timestamp, open_price, high_price, low_price,
                           close_price, open_price_gbp, high_price_gbp, low_price_gbp, close_price_gbp,
                           volume, trade_count
                    FROM market_data_historical_bars
                    WHERE source = %s AND symbol = %s AND timeframe = %s
                      AND bar_timestamp >= %s AND bar_timestamp <= %s
                    ORDER BY bar_timestamp ASC
                    """,
                    (
                        source,
                        symbol,
                        timeframe,
                        start_at,
                        end_at,
                    ),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _summarize_historical_bars_sqlite(
        self,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        last_1_day_start = as_of - timedelta(days=1)
        last_5_day_start = as_of - timedelta(days=5)
        with self._connect_sqlite() as connection:
            total_rows = int(
                connection.execute(
                    "SELECT COUNT(*) FROM market_data_historical_bars"
                ).fetchone()[0]
            )
            distinct_symbols = int(
                connection.execute(
                    "SELECT COUNT(DISTINCT symbol) FROM market_data_historical_bars"
                ).fetchone()[0]
            )
            min_bar_timestamp, max_bar_timestamp = connection.execute(
                """
                SELECT MIN(bar_timestamp), MAX(bar_timestamp)
                FROM market_data_historical_bars
                """
            ).fetchone()
            rows_by_source = [
                {"source": row[0], "rows": int(row[1] or 0)}
                for row in connection.execute(
                    """
                    SELECT source, COUNT(*)
                    FROM market_data_historical_bars
                    GROUP BY source
                    ORDER BY COUNT(*) DESC, source ASC
                    """
                ).fetchall()
            ]
            rows_by_timeframe = [
                {"timeframe": row[0], "rows": int(row[1] or 0)}
                for row in connection.execute(
                    """
                    SELECT timeframe, COUNT(*)
                    FROM market_data_historical_bars
                    GROUP BY timeframe
                    ORDER BY COUNT(*) DESC, timeframe ASC
                    """
                ).fetchall()
            ]
            symbol_rows = [
                {
                    "symbol": row[0],
                    "rows": int(row[1] or 0),
                    "last_bar_timestamp": self._normalize_db_datetime_value(row[2]),
                }
                for row in connection.execute(
                    """
                    SELECT symbol, COUNT(*), MAX(bar_timestamp)
                    FROM market_data_historical_bars
                    GROUP BY symbol
                    ORDER BY COUNT(*) DESC, symbol ASC
                    LIMIT 20
                    """
                ).fetchall()
            ]
            last_1_day_rows = int(
                connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM market_data_historical_bars
                    WHERE bar_timestamp >= ?
                    """,
                    (last_1_day_start.isoformat(),),
                ).fetchone()[0]
            )
            last_5_day_rows = int(
                connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM market_data_historical_bars
                    WHERE bar_timestamp >= ?
                    """,
                    (last_5_day_start.isoformat(),),
                ).fetchone()[0]
            )
            latest_total_rows = int(
                connection.execute(
                    "SELECT COUNT(*) FROM market_data_latest_bars"
                ).fetchone()[0]
            )
            latest_min_timestamp, latest_max_timestamp = connection.execute(
                """
                SELECT MIN(bar_timestamp), MAX(bar_timestamp)
                FROM market_data_latest_bars
                """
            ).fetchone()
            latest_rows_by_source = [
                {"source": row[0], "rows": int(row[1] or 0)}
                for row in connection.execute(
                    """
                    SELECT source, COUNT(*)
                    FROM market_data_latest_bars
                    GROUP BY source
                    ORDER BY COUNT(*) DESC, source ASC
                    """
                ).fetchall()
            ]

        normalized_min = self._normalize_db_datetime_value(min_bar_timestamp)
        normalized_max = self._normalize_db_datetime_value(max_bar_timestamp)
        normalized_latest_min = self._normalize_db_datetime_value(latest_min_timestamp)
        normalized_latest_max = self._normalize_db_datetime_value(latest_max_timestamp)
        newest_bar_age_seconds = None
        if isinstance(normalized_max, datetime):
            newest_bar_age_seconds = max(
                0.0,
                (as_of - normalized_max).total_seconds(),
            )
        return {
            "backend": self.backend,
            "backend_detail": self.backend_detail,
            "as_of": as_of,
            "historical": {
                "total_rows": total_rows,
                "rows_by_source": rows_by_source,
                "rows_by_timeframe": rows_by_timeframe,
                "min_bar_timestamp": normalized_min,
                "max_bar_timestamp": normalized_max,
                "last_1_day_rows": last_1_day_rows,
                "last_5_day_rows": last_5_day_rows,
                "distinct_symbols": distinct_symbols,
                "symbol_rows": symbol_rows,
                "newest_bar_age_seconds": newest_bar_age_seconds,
            },
            "latest": {
                "total_rows": latest_total_rows,
                "rows_by_source": latest_rows_by_source,
                "min_bar_timestamp": normalized_latest_min,
                "max_bar_timestamp": normalized_latest_max,
            },
        }

    def _summarize_historical_bars_postgres(
        self,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        return self._run_postgres_read_with_deadlock_retry(
            startup_phase="runtime_historical_bar_read",
            runtime_phase="historical_bars_status",
            db_operation="summarize_historical_bars",
            db_table="market_data_latest_bars",
            query_purpose="historical_and_latest_bar_coverage_summary",
            transaction_boundary="transaction_open",
            operation=lambda: self._summarize_historical_bars_postgres_once(as_of=as_of),
        )

    def _summarize_historical_bars_range_postgres(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
    ) -> dict[str, Any]:
        return self._run_postgres_read_with_deadlock_retry(
            startup_phase="runtime_historical_bar_read",
            runtime_phase="historical_bars_status",
            db_operation="summarize_historical_bars_range",
            db_table="market_data_historical_bars",
            query_purpose="bounded_replay_range_summary",
            transaction_boundary="transaction_open",
            operation=lambda: self._summarize_historical_bars_range_postgres_once(
                timeframe=timeframe,
                sources=sources,
                start_at=start_at,
                end_at=end_at,
                symbols=symbols,
            ),
        )

    def _summarize_historical_bar_coverage_sqlite(
        self,
        *,
        asset_class: str | None,
        symbols: list[str],
        timeframes: list[str],
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if asset_class:
            conditions.append("asset_class = ?")
            params.append(str(asset_class))
        if symbols:
            conditions.append(
                f"symbol IN ({','.join('?' for _ in symbols)})"
            )
            params.extend(symbols)
        if timeframes:
            conditions.append(
                f"timeframe IN ({','.join('?' for _ in timeframes)})"
            )
            params.extend(timeframes)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT symbol,
                       timeframe,
                       COUNT(*) AS row_count,
                       MIN(bar_timestamp) AS earliest_bar_timestamp,
                       MAX(bar_timestamp) AS latest_bar_timestamp,
                       GROUP_CONCAT(DISTINCT source) AS sources_csv,
                       GROUP_CONCAT(DISTINCT venue) AS venues_csv,
                       COUNT(DISTINCT substr(bar_timestamp, 1, 10)) AS distinct_bar_days
                FROM market_data_historical_bars
                {where_clause}
                GROUP BY symbol, timeframe
                ORDER BY symbol ASC, timeframe ASC
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "symbol": str(row[0] or ""),
                "timeframe": str(row[1] or ""),
                "row_count": int(row[2] or 0),
                "earliest_bar_timestamp": row[3],
                "latest_bar_timestamp": row[4],
                "sources": [item for item in str(row[5] or "").split(",") if item],
                "venues": [item for item in str(row[6] or "").split(",") if item],
                "distinct_bar_days": int(row[7] or 0),
            }
            for row in rows
        ]

    def _summarize_historical_bar_coverage_postgres(
        self,
        *,
        asset_class: str | None,
        symbols: list[str],
        timeframes: list[str],
    ) -> list[dict[str, Any]]:
        return self._run_postgres_read_with_deadlock_retry(
            startup_phase="runtime_historical_bar_read",
            runtime_phase="historical_coverage_report",
            db_operation="summarize_historical_bar_coverage",
            db_table="market_data_historical_bars",
            query_purpose="equity_historical_timeframe_coverage_summary",
            transaction_boundary="transaction_open",
            operation=lambda: self._summarize_historical_bar_coverage_postgres_once(
                asset_class=asset_class,
                symbols=symbols,
                timeframes=timeframes,
            ),
        )

    def _summarize_historical_bar_coverage_postgres_once(
        self,
        *,
        asset_class: str | None,
        symbols: list[str],
        timeframes: list[str],
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if asset_class:
            conditions.append("asset_class = %s")
            params.append(str(asset_class))
        if symbols:
            conditions.append("symbol = ANY(%s)")
            params.append(symbols)
        if timeframes:
            conditions.append("timeframe = ANY(%s)")
            params.append(timeframes)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT symbol,
                           timeframe,
                           COUNT(*) AS row_count,
                           MIN(bar_timestamp) AS earliest_bar_timestamp,
                           MAX(bar_timestamp) AS latest_bar_timestamp,
                           ARRAY_REMOVE(ARRAY_AGG(DISTINCT source), NULL) AS sources,
                           ARRAY_REMOVE(ARRAY_AGG(DISTINCT venue), NULL) AS venues,
                           COUNT(DISTINCT DATE(bar_timestamp)) AS distinct_bar_days
                    FROM market_data_historical_bars
                    {where_clause}
                    GROUP BY symbol, timeframe
                    ORDER BY symbol ASC, timeframe ASC
                    """,
                    tuple(params),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _summarize_historical_bars_range_postgres_once(
        self,
        *,
        timeframe: str,
        sources: list[str],
        start_at: datetime | None,
        end_at: datetime | None,
        symbols: list[str],
    ) -> dict[str, Any]:
        if not sources:
            return {
                "matching_rows": 0,
                "distinct_timestamps": 0,
                "earliest_bar_timestamp": None,
                "latest_bar_timestamp": None,
            }
        conditions = ["timeframe = %s", "source = ANY(%s)"]
        params: list[Any] = [timeframe, sources]
        if start_at is not None:
            conditions.append("bar_timestamp >= %s")
            params.append(start_at)
        if end_at is not None:
            conditions.append("bar_timestamp <= %s")
            params.append(end_at)
        if symbols:
            conditions.append("symbol = ANY(%s)")
            params.append(symbols)
        where_clause = " AND ".join(conditions)
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT COUNT(*) AS matching_rows,
                           COUNT(DISTINCT bar_timestamp) AS distinct_timestamps,
                           MIN(bar_timestamp) AS earliest_bar_timestamp,
                           MAX(bar_timestamp) AS latest_bar_timestamp
                    FROM market_data_historical_bars
                    WHERE {where_clause}
                    """,
                    tuple(params),
                )
                row = cursor.fetchone() or {}
        return dict(row)

    def _summarize_historical_bars_postgres_once(
        self,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        last_1_day_start = as_of - timedelta(days=1)
        last_5_day_start = as_of - timedelta(days=5)
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT COUNT(*) AS count FROM market_data_historical_bars")
                total_rows = int(cursor.fetchone()["count"] or 0)
                cursor.execute(
                    "SELECT COUNT(DISTINCT symbol) AS count FROM market_data_historical_bars"
                )
                distinct_symbols = int(cursor.fetchone()["count"] or 0)
                cursor.execute(
                    """
                    SELECT MIN(bar_timestamp) AS min_bar_timestamp,
                           MAX(bar_timestamp) AS max_bar_timestamp
                    FROM market_data_historical_bars
                    """
                )
                minmax_row = cursor.fetchone() or {}
                cursor.execute(
                    """
                    SELECT source, COUNT(*) AS rows
                    FROM market_data_historical_bars
                    GROUP BY source
                    ORDER BY COUNT(*) DESC, source ASC
                    """
                )
                rows_by_source = [
                    {"source": str(row["source"] or ""), "rows": int(row["rows"] or 0)}
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT timeframe, COUNT(*) AS rows
                    FROM market_data_historical_bars
                    GROUP BY timeframe
                    ORDER BY COUNT(*) DESC, timeframe ASC
                    """
                )
                rows_by_timeframe = [
                    {
                        "timeframe": str(row["timeframe"] or ""),
                        "rows": int(row["rows"] or 0),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT symbol, COUNT(*) AS rows, MAX(bar_timestamp) AS last_bar_timestamp
                    FROM market_data_historical_bars
                    GROUP BY symbol
                    ORDER BY COUNT(*) DESC, symbol ASC
                    LIMIT 20
                    """
                )
                symbol_rows = [
                    {
                        "symbol": str(row["symbol"] or ""),
                        "rows": int(row["rows"] or 0),
                        "last_bar_timestamp": self._normalize_db_datetime_value(
                            row["last_bar_timestamp"]
                        ),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM market_data_historical_bars
                    WHERE bar_timestamp >= %s
                    """,
                    (last_1_day_start,),
                )
                last_1_day_rows = int(cursor.fetchone()["count"] or 0)
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM market_data_historical_bars
                    WHERE bar_timestamp >= %s
                    """,
                    (last_5_day_start,),
                )
                last_5_day_rows = int(cursor.fetchone()["count"] or 0)
                cursor.execute("SELECT COUNT(*) AS count FROM market_data_latest_bars")
                latest_total_rows = int(cursor.fetchone()["count"] or 0)
                cursor.execute(
                    """
                    SELECT MIN(bar_timestamp) AS min_bar_timestamp,
                           MAX(bar_timestamp) AS max_bar_timestamp
                    FROM market_data_latest_bars
                    """
                )
                latest_minmax_row = cursor.fetchone() or {}
                cursor.execute(
                    """
                    SELECT source, COUNT(*) AS rows
                    FROM market_data_latest_bars
                    GROUP BY source
                    ORDER BY COUNT(*) DESC, source ASC
                    """
                )
                latest_rows_by_source = [
                    {"source": str(row["source"] or ""), "rows": int(row["rows"] or 0)}
                    for row in cursor.fetchall()
                ]

        normalized_min = self._normalize_db_datetime_value(
            minmax_row.get("min_bar_timestamp")
        )
        normalized_max = self._normalize_db_datetime_value(
            minmax_row.get("max_bar_timestamp")
        )
        normalized_latest_min = self._normalize_db_datetime_value(
            latest_minmax_row.get("min_bar_timestamp")
        )
        normalized_latest_max = self._normalize_db_datetime_value(
            latest_minmax_row.get("max_bar_timestamp")
        )
        newest_bar_age_seconds = None
        if isinstance(normalized_max, datetime):
            newest_bar_age_seconds = max(
                0.0,
                (as_of - normalized_max).total_seconds(),
            )
        return {
            "backend": self.backend,
            "backend_detail": self.backend_detail,
            "as_of": as_of,
            "historical": {
                "total_rows": total_rows,
                "rows_by_source": rows_by_source,
                "rows_by_timeframe": rows_by_timeframe,
                "min_bar_timestamp": normalized_min,
                "max_bar_timestamp": normalized_max,
                "last_1_day_rows": last_1_day_rows,
                "last_5_day_rows": last_5_day_rows,
                "distinct_symbols": distinct_symbols,
                "symbol_rows": symbol_rows,
                "newest_bar_age_seconds": newest_bar_age_seconds,
            },
            "latest": {
                "total_rows": latest_total_rows,
                "rows_by_source": latest_rows_by_source,
                "min_bar_timestamp": normalized_latest_min,
                "max_bar_timestamp": normalized_latest_max,
            },
        }

    def _list_daily_usage_sqlite(self, *, usage_date: date) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT usage_date, source, request_count, success_count, error_count,
                       input_units, output_units, estimated_cost_usd
                FROM api_daily_usage
                WHERE usage_date = ?
                ORDER BY estimated_cost_usd DESC, request_count DESC, source ASC
                """,
                (usage_date.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_daily_usage_postgres(self, *, usage_date: date) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT usage_date, source, request_count, success_count, error_count,
                           input_units, output_units, estimated_cost_usd
                    FROM api_daily_usage
                    WHERE usage_date = %s
                    ORDER BY estimated_cost_usd DESC, request_count DESC, source ASC
                    """,
                    (usage_date,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_tick_usage_sqlite(self, *, tick_id: str, usage_date: date) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT usage_date, source,
                       SUM(request_count) AS request_count,
                       SUM(success_count) AS success_count,
                       SUM(error_count) AS error_count,
                       SUM(input_units) AS input_units,
                       SUM(output_units) AS output_units,
                       SUM(estimated_cost_usd) AS estimated_cost_usd
                FROM api_request_events
                WHERE tick_id = ? AND usage_date = ?
                GROUP BY usage_date, source
                ORDER BY estimated_cost_usd DESC, request_count DESC, source ASC
                """,
                (tick_id, usage_date.isoformat()),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_tick_usage_postgres(self, *, tick_id: str, usage_date: date) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT usage_date, source,
                           SUM(request_count) AS request_count,
                           SUM(success_count) AS success_count,
                           SUM(error_count) AS error_count,
                           SUM(input_units) AS input_units,
                           SUM(output_units) AS output_units,
                           SUM(estimated_cost_usd) AS estimated_cost_usd
                    FROM api_request_events
                    WHERE tick_id = %s AND usage_date = %s
                    GROUP BY usage_date, source
                    ORDER BY estimated_cost_usd DESC, request_count DESC, source ASC
                    """,
                    (tick_id, usage_date),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_latest_tick_run_sqlite(self) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                ORDER BY started_at DESC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_latest_tick_run_postgres(self) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    ORDER BY started_at DESC
                    LIMIT 1
                    """
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_tick_run_sqlite(self, *, tick_id: str) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                WHERE tick_id = ?
                LIMIT 1
                """,
                (tick_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_tick_run_postgres(self, *, tick_id: str) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    WHERE tick_id = %s
                    LIMIT 1
                    """,
                    (tick_id,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_first_tick_run_sqlite(self) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                ORDER BY started_at ASC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_first_tick_run_postgres(self) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    ORDER BY started_at ASC
                    LIMIT 1
                    """
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_first_account_tick_run_sqlite(self) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                WHERE state_snapshot_json LIKE '%"alpaca_account"%'
                ORDER BY started_at ASC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_first_account_tick_run_postgres(self) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    WHERE state_snapshot_json ? 'alpaca_account'
                    ORDER BY started_at ASC
                    LIMIT 1
                    """
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_latest_tick_run_before_sqlite(
        self,
        *,
        started_before: datetime,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                WHERE started_at <= ?
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (started_before.isoformat(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_latest_tick_run_before_postgres(
        self,
        *,
        started_before: datetime,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    WHERE started_at <= %s
                    ORDER BY started_at DESC
                    LIMIT 1
                    """,
                    (started_before,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_tick_run_sqlite(self, *, tick_id: str) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM control_tick_runs
                WHERE tick_id = ?
                LIMIT 1
                """,
                (tick_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_tick_run_postgres(self, *, tick_id: str) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM control_tick_runs
                    WHERE tick_id = %s
                    LIMIT 1
                    """,
                    (tick_id,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_daily_protection_state_sqlite(self, *, session_date: date) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM daily_protection_state
                WHERE session_date = ?
                LIMIT 1
                """,
                (session_date.isoformat(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_daily_protection_state_postgres(self, *, session_date: date) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM daily_protection_state
                    WHERE session_date = %s
                    LIMIT 1
                    """,
                    (session_date,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _upsert_daily_protection_state_sqlite(
        self,
        *,
        session_date: date,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str,
    ) -> dict[str, Any]:
        baseline_value = current_equity if baseline_equity is None or baseline_equity <= 0 else baseline_equity
        protection_triggered_at = checked_at.isoformat() if system_status == "protected" else None
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO daily_protection_state (
                    session_date, market_open_at, baseline_tick_id, baseline_equity,
                    first_checked_at, last_tick_id, last_checked_at, latest_equity,
                    equity_drawdown_usd, max_daily_drawdown_usd, system_status,
                    protection_triggered_at, stale_orders_reaped_count, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(session_date) DO UPDATE SET
                    last_tick_id = excluded.last_tick_id,
                    last_checked_at = excluded.last_checked_at,
                    baseline_equity = MAX(daily_protection_state.baseline_equity, excluded.baseline_equity),
                    latest_equity = excluded.latest_equity,
                    equity_drawdown_usd = ROUND(MAX(0, MAX(daily_protection_state.baseline_equity, excluded.baseline_equity) - excluded.latest_equity), 6),
                    max_daily_drawdown_usd = excluded.max_daily_drawdown_usd,
                    system_status = CASE
                        WHEN daily_protection_state.system_status = 'protected' OR excluded.system_status = 'protected'
                        THEN 'protected'
                        ELSE excluded.system_status
                    END,
                    protection_triggered_at = CASE
                        WHEN daily_protection_state.protection_triggered_at IS NOT NULL
                        THEN daily_protection_state.protection_triggered_at
                        WHEN excluded.system_status = 'protected'
                        THEN excluded.protection_triggered_at
                        ELSE NULL
                    END,
                    notes = CASE
                        WHEN excluded.notes <> '' THEN excluded.notes
                        ELSE daily_protection_state.notes
                    END
                """,
                (
                    session_date.isoformat(),
                    market_open_at.isoformat(),
                    tick_id,
                    baseline_value,
                    checked_at.isoformat(),
                    tick_id,
                    checked_at.isoformat(),
                    current_equity,
                    max(0.0, baseline_value - current_equity),
                    max_daily_drawdown_usd,
                    system_status,
                    protection_triggered_at,
                    notes,
                ),
            )
            connection.execute(
                """
                UPDATE daily_protection_state
                SET equity_drawdown_usd = ROUND(MAX(0, baseline_equity - latest_equity), 6)
                WHERE session_date = ?
                """,
                (session_date.isoformat(),),
            )
            row = connection.execute(
                """
                SELECT *
                FROM daily_protection_state
                WHERE session_date = ?
                LIMIT 1
                """,
                (session_date.isoformat(),),
            ).fetchone()
        return dict(row) if row is not None else {}

    def _upsert_daily_protection_state_postgres(
        self,
        *,
        session_date: date,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str,
    ) -> dict[str, Any]:
        baseline_value = current_equity if baseline_equity is None or baseline_equity <= 0 else baseline_equity
        protection_triggered_at = checked_at if system_status == "protected" else None
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    INSERT INTO daily_protection_state (
                        session_date, market_open_at, baseline_tick_id, baseline_equity,
                        first_checked_at, last_tick_id, last_checked_at, latest_equity,
                        equity_drawdown_usd, max_daily_drawdown_usd, system_status,
                        protection_triggered_at, stale_orders_reaped_count, notes
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, 0, %s
                    )
                    ON CONFLICT(session_date) DO UPDATE SET
                        last_tick_id = EXCLUDED.last_tick_id,
                        last_checked_at = EXCLUDED.last_checked_at,
                        baseline_equity = GREATEST(daily_protection_state.baseline_equity, EXCLUDED.baseline_equity),
                        latest_equity = EXCLUDED.latest_equity,
                        equity_drawdown_usd = GREATEST(0, GREATEST(daily_protection_state.baseline_equity, EXCLUDED.baseline_equity) - EXCLUDED.latest_equity),
                        max_daily_drawdown_usd = EXCLUDED.max_daily_drawdown_usd,
                        system_status = CASE
                            WHEN daily_protection_state.system_status = 'protected' OR EXCLUDED.system_status = 'protected'
                            THEN 'protected'
                            ELSE EXCLUDED.system_status
                        END,
                        protection_triggered_at = CASE
                            WHEN daily_protection_state.protection_triggered_at IS NOT NULL
                            THEN daily_protection_state.protection_triggered_at
                            WHEN EXCLUDED.system_status = 'protected'
                            THEN EXCLUDED.protection_triggered_at
                            ELSE NULL
                        END,
                        notes = CASE
                            WHEN EXCLUDED.notes <> '' THEN EXCLUDED.notes
                            ELSE daily_protection_state.notes
                        END
                    RETURNING *
                    """,
                    (
                        session_date,
                        market_open_at,
                        tick_id,
                        baseline_value,
                        checked_at,
                        tick_id,
                        checked_at,
                        current_equity,
                        max(0.0, baseline_value - current_equity),
                        max_daily_drawdown_usd,
                        system_status,
                        protection_triggered_at,
                        notes,
                    ),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else {}

    def _increment_daily_stale_order_count_sqlite(
        self,
        *,
        session_date: date,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE daily_protection_state
                SET last_tick_id = ?,
                    last_checked_at = ?,
                    stale_orders_reaped_count = stale_orders_reaped_count + ?,
                    notes = CASE
                        WHEN notes = '' THEN ?
                        ELSE notes || ' | ' || ?
                    END
                WHERE session_date = ?
                """,
                (
                    tick_id,
                    checked_at.isoformat(),
                    count,
                    f"stale_orders_reaped+={count}",
                    f"stale_orders_reaped+={count}",
                    session_date.isoformat(),
                ),
            )
            row = connection.execute(
                """
                SELECT *
                FROM daily_protection_state
                WHERE session_date = ?
                LIMIT 1
                """,
                (session_date.isoformat(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def _increment_daily_stale_order_count_postgres(
        self,
        *,
        session_date: date,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    UPDATE daily_protection_state
                    SET last_tick_id = %s,
                        last_checked_at = %s,
                        stale_orders_reaped_count = stale_orders_reaped_count + %s,
                        notes = CASE
                            WHEN notes = '' THEN %s
                            ELSE notes || ' | ' || %s
                        END
                    WHERE session_date = %s
                    RETURNING *
                    """,
                    (
                        tick_id,
                        checked_at,
                        count,
                        f"stale_orders_reaped+={count}",
                        f"stale_orders_reaped+={count}",
                        session_date,
                    ),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _get_broker_daily_protection_state_sqlite(
        self,
        *,
        session_date: date,
        broker_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM broker_daily_protection_state
                WHERE session_date = ? AND broker_id = ?
                LIMIT 1
                """,
                (session_date.isoformat(), str(broker_id).strip().lower()),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_broker_daily_protection_state_postgres(
        self,
        *,
        session_date: date,
        broker_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM broker_daily_protection_state
                    WHERE session_date = %s AND broker_id = %s
                    LIMIT 1
                    """,
                    (session_date, str(broker_id).strip().lower()),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _upsert_broker_daily_protection_state_sqlite(
        self,
        *,
        session_date: date,
        broker_id: str,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str,
    ) -> dict[str, Any]:
        normalized_broker_id = str(broker_id).strip().lower()
        baseline_value = current_equity if baseline_equity is None or baseline_equity <= 0 else baseline_equity
        protection_triggered_at = checked_at.isoformat() if system_status == "protected" else None
        with self._connect_sqlite() as connection:
            # Preserve the first baseline and latch `protected` once reached for
            # the session; later equity recovery must not silently re-enable entries.
            connection.execute(
                """
                INSERT INTO broker_daily_protection_state (
                    session_date, broker_id, market_open_at, baseline_tick_id, baseline_equity,
                    first_checked_at, last_tick_id, last_checked_at, latest_equity,
                    equity_drawdown_usd, max_daily_drawdown_usd, system_status,
                    protection_triggered_at, stale_orders_reaped_count, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(session_date, broker_id) DO UPDATE SET
                    last_tick_id = excluded.last_tick_id,
                    last_checked_at = excluded.last_checked_at,
                    baseline_equity = MAX(broker_daily_protection_state.baseline_equity, excluded.baseline_equity),
                    latest_equity = excluded.latest_equity,
                    equity_drawdown_usd = ROUND(MAX(0, MAX(broker_daily_protection_state.baseline_equity, excluded.baseline_equity) - excluded.latest_equity), 6),
                    max_daily_drawdown_usd = excluded.max_daily_drawdown_usd,
                    system_status = CASE
                        WHEN broker_daily_protection_state.system_status = 'protected' OR excluded.system_status = 'protected'
                        THEN 'protected'
                        ELSE excluded.system_status
                    END,
                    protection_triggered_at = CASE
                        WHEN broker_daily_protection_state.protection_triggered_at IS NOT NULL
                        THEN broker_daily_protection_state.protection_triggered_at
                        WHEN excluded.system_status = 'protected'
                        THEN excluded.protection_triggered_at
                        ELSE NULL
                    END,
                    notes = CASE
                        WHEN excluded.notes <> '' THEN excluded.notes
                        ELSE broker_daily_protection_state.notes
                    END
                """,
                (
                    session_date.isoformat(),
                    normalized_broker_id,
                    market_open_at.isoformat(),
                    tick_id,
                    baseline_value,
                    checked_at.isoformat(),
                    tick_id,
                    checked_at.isoformat(),
                    current_equity,
                    max(0.0, baseline_value - current_equity),
                    max_daily_drawdown_usd,
                    system_status,
                    protection_triggered_at,
                    notes,
                ),
            )
            row = connection.execute(
                """
                SELECT *
                FROM broker_daily_protection_state
                WHERE session_date = ? AND broker_id = ?
                LIMIT 1
                """,
                (session_date.isoformat(), normalized_broker_id),
            ).fetchone()
        return dict(row) if row is not None else {}

    def _upsert_broker_daily_protection_state_postgres(
        self,
        *,
        session_date: date,
        broker_id: str,
        market_open_at: datetime,
        tick_id: str,
        checked_at: datetime,
        baseline_equity: float | None,
        current_equity: float,
        max_daily_drawdown_usd: float,
        system_status: str,
        notes: str,
    ) -> dict[str, Any]:
        normalized_broker_id = str(broker_id).strip().lower()
        baseline_value = current_equity if baseline_equity is None or baseline_equity <= 0 else baseline_equity
        protection_triggered_at = checked_at if system_status == "protected" else None
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                # Match the SQLite behavior: first baseline wins and protected
                # status stays latched for the broker/session.
                cursor.execute(
                    """
                    INSERT INTO broker_daily_protection_state (
                        session_date, broker_id, market_open_at, baseline_tick_id, baseline_equity,
                        first_checked_at, last_tick_id, last_checked_at, latest_equity,
                        equity_drawdown_usd, max_daily_drawdown_usd, system_status,
                        protection_triggered_at, stale_orders_reaped_count, notes
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, 0, %s
                    )
                    ON CONFLICT(session_date, broker_id) DO UPDATE SET
                        last_tick_id = EXCLUDED.last_tick_id,
                        last_checked_at = EXCLUDED.last_checked_at,
                        baseline_equity = GREATEST(broker_daily_protection_state.baseline_equity, EXCLUDED.baseline_equity),
                        latest_equity = EXCLUDED.latest_equity,
                        equity_drawdown_usd = GREATEST(0, GREATEST(broker_daily_protection_state.baseline_equity, EXCLUDED.baseline_equity) - EXCLUDED.latest_equity),
                        max_daily_drawdown_usd = EXCLUDED.max_daily_drawdown_usd,
                        system_status = CASE
                            WHEN broker_daily_protection_state.system_status = 'protected' OR EXCLUDED.system_status = 'protected'
                            THEN 'protected'
                            ELSE EXCLUDED.system_status
                        END,
                        protection_triggered_at = CASE
                            WHEN broker_daily_protection_state.protection_triggered_at IS NOT NULL
                            THEN broker_daily_protection_state.protection_triggered_at
                            WHEN EXCLUDED.system_status = 'protected'
                            THEN EXCLUDED.protection_triggered_at
                            ELSE NULL
                        END,
                        notes = CASE
                            WHEN EXCLUDED.notes <> '' THEN EXCLUDED.notes
                            ELSE broker_daily_protection_state.notes
                        END
                    RETURNING *
                    """,
                    (
                        session_date,
                        normalized_broker_id,
                        market_open_at,
                        tick_id,
                        baseline_value,
                        checked_at,
                        tick_id,
                        checked_at,
                        current_equity,
                        max(0.0, baseline_value - current_equity),
                        max_daily_drawdown_usd,
                        system_status,
                        protection_triggered_at,
                        notes,
                    ),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else {}

    def _increment_broker_daily_stale_order_count_sqlite(
        self,
        *,
        session_date: date,
        broker_id: str,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> dict[str, Any] | None:
        normalized_broker_id = str(broker_id).strip().lower()
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE broker_daily_protection_state
                SET last_tick_id = ?,
                    last_checked_at = ?,
                    stale_orders_reaped_count = stale_orders_reaped_count + ?,
                    notes = CASE
                        WHEN notes = '' THEN ?
                        ELSE notes || ' | ' || ?
                    END
                WHERE session_date = ? AND broker_id = ?
                """,
                (
                    tick_id,
                    checked_at.isoformat(),
                    count,
                    f"live_stale_orders_reaped+={count}",
                    f"live_stale_orders_reaped+={count}",
                    session_date.isoformat(),
                    normalized_broker_id,
                ),
            )
            row = connection.execute(
                """
                SELECT *
                FROM broker_daily_protection_state
                WHERE session_date = ? AND broker_id = ?
                LIMIT 1
                """,
                (session_date.isoformat(), normalized_broker_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def _increment_broker_daily_stale_order_count_postgres(
        self,
        *,
        session_date: date,
        broker_id: str,
        tick_id: str,
        checked_at: datetime,
        count: int,
    ) -> dict[str, Any] | None:
        normalized_broker_id = str(broker_id).strip().lower()
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    UPDATE broker_daily_protection_state
                    SET last_tick_id = %s,
                        last_checked_at = %s,
                        stale_orders_reaped_count = stale_orders_reaped_count + %s,
                        notes = CASE
                            WHEN notes = '' THEN %s
                            ELSE notes || ' | ' || %s
                        END
                    WHERE session_date = %s AND broker_id = %s
                    RETURNING *
                    """,
                    (
                        tick_id,
                        checked_at,
                        count,
                        f"live_stale_orders_reaped+={count}",
                        f"live_stale_orders_reaped+={count}",
                        session_date,
                        normalized_broker_id,
                    ),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _list_recent_paper_trade_orders_sqlite(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM paper_trade_orders
                ORDER BY COALESCE(submitted_at, captured_at) DESC, order_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_paper_trade_orders_postgres(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM paper_trade_orders
                    ORDER BY COALESCE(submitted_at, captured_at) DESC, order_id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_recent_paper_execution_decisions_sqlite(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        exact_variant_id: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        values: list[Any] = []
        if strategy_id:
            conditions.append("strategy_id = ?")
            values.append(strategy_id)
        if profile_id:
            conditions.append("profile_id = ?")
            values.append(profile_id)
        if timeframe:
            conditions.append("timeframe = ?")
            values.append(timeframe)
        if exact_variant_id:
            conditions.append("(exact_variant_id = ? OR variant_id = ?)")
            values.extend([exact_variant_id, exact_variant_id])
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        values.append(max(1, int(limit)))
        try:
            with self._connect_sqlite() as connection:
                rows = connection.execute(
                    f"""
                    SELECT *
                    FROM paper_execution_decisions
                    {where_clause}
                    ORDER BY decision_at DESC, decision_id DESC
                    LIMIT ?
                    """,
                    values,
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "paper_execution_decisions" in str(exc):
                return []
            raise
        return [dict(row) for row in rows]

    def _list_recent_paper_execution_decisions_postgres(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        timeframe: str,
        exact_variant_id: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        values: list[Any] = []
        if strategy_id:
            conditions.append("strategy_id = %s")
            values.append(strategy_id)
        if profile_id:
            conditions.append("profile_id = %s")
            values.append(profile_id)
        if timeframe:
            conditions.append("timeframe = %s")
            values.append(timeframe)
        if exact_variant_id:
            conditions.append("(exact_variant_id = %s OR variant_id = %s)")
            values.extend([exact_variant_id, exact_variant_id])
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        values.append(max(1, int(limit)))
        try:
            with self._connect_postgres(scope="execution") as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        f"""
                        SELECT *
                        FROM paper_execution_decisions
                        {where_clause}
                        ORDER BY decision_at DESC, decision_id DESC
                        LIMIT %s
                        """,
                        values,
                    )
                    rows = cursor.fetchall()
        except Exception as exc:
            if "paper_execution_decisions" in str(exc):
                return []
            raise
        return [dict(row) for row in rows]

    def _list_recent_execution_lane_trade_orders_postgres(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="execution") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM paper_trade_orders
                    ORDER BY COALESCE(submitted_at, captured_at) DESC, order_id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_latest_strategy_fitness_summary_sqlite(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM strategy_fitness_snapshots
                WHERE strategy_id = ? AND profile_id = ?
                ORDER BY captured_at DESC, fitness_rank ASC, checkpoint_code ASC
                LIMIT 1
                """,
                (strategy_id, profile_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_latest_strategy_fitness_summary_postgres(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM strategy_fitness_snapshots
                    WHERE strategy_id = %s AND profile_id = %s
                    ORDER BY captured_at DESC, fitness_rank ASC, checkpoint_code ASC
                    LIMIT 1
                    """,
                    (strategy_id, profile_id),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _list_strategy_promotions_sqlite(self) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM strategy_promotions
                ORDER BY updated_at DESC, strategy_id ASC, profile_id ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_promotions_postgres(self) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM strategy_promotions
                    ORDER BY updated_at DESC, strategy_id ASC, profile_id ASC
                    """
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_strategy_promotion_sqlite(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM strategy_promotions
                WHERE strategy_id = ? AND profile_id = ?
                """,
                (strategy_id, profile_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_strategy_promotion_postgres(
        self,
        *,
        strategy_id: str,
        profile_id: str,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM strategy_promotions
                    WHERE strategy_id = %s AND profile_id = %s
                    """,
                    (strategy_id, profile_id),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _upsert_strategy_promotion_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO strategy_promotions (
                    strategy_id, profile_id, stage, research_only_profile,
                    paper_execution_profile, paper_approved, live_approved, rejected,
                    max_paper_notional_usd, max_open_trades, cooldown_minutes,
                    recommendation, rejection_reason, blocker_reasons_json,
                    replay_summary_json, paper_sim_summary_json, data_integrity_json,
                    updated_at, approved_at, rejected_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strategy_id, profile_id) DO UPDATE SET
                    stage = excluded.stage,
                    research_only_profile = excluded.research_only_profile,
                    paper_execution_profile = excluded.paper_execution_profile,
                    paper_approved = excluded.paper_approved,
                    live_approved = excluded.live_approved,
                    rejected = excluded.rejected,
                    max_paper_notional_usd = excluded.max_paper_notional_usd,
                    max_open_trades = excluded.max_open_trades,
                    cooldown_minutes = excluded.cooldown_minutes,
                    recommendation = excluded.recommendation,
                    rejection_reason = excluded.rejection_reason,
                    blocker_reasons_json = excluded.blocker_reasons_json,
                    replay_summary_json = excluded.replay_summary_json,
                    paper_sim_summary_json = excluded.paper_sim_summary_json,
                    data_integrity_json = excluded.data_integrity_json,
                    updated_at = excluded.updated_at,
                    approved_at = excluded.approved_at,
                    rejected_at = excluded.rejected_at
                """,
                (
                    row["strategy_id"],
                    row["profile_id"],
                    row["stage"],
                    row["research_only_profile"],
                    row["paper_execution_profile"],
                    row["paper_approved"],
                    row["live_approved"],
                    row["rejected"],
                    row["max_paper_notional_usd"],
                    row["max_open_trades"],
                    row["cooldown_minutes"],
                    row["recommendation"],
                    row["rejection_reason"],
                    row["blocker_reasons_json"],
                    row["replay_summary_json"],
                    row["paper_sim_summary_json"],
                    row["data_integrity_json"],
                    row["updated_at"],
                    row["approved_at"],
                    row["rejected_at"],
                ),
            )

    def _upsert_strategy_promotion_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO strategy_promotions (
                        strategy_id, profile_id, stage, research_only_profile,
                        paper_execution_profile, paper_approved, live_approved, rejected,
                        max_paper_notional_usd, max_open_trades, cooldown_minutes,
                        recommendation, rejection_reason, blocker_reasons_json,
                        replay_summary_json, paper_sim_summary_json, data_integrity_json,
                        updated_at, approved_at, rejected_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s
                    )
                    ON CONFLICT(strategy_id, profile_id) DO UPDATE SET
                        stage = EXCLUDED.stage,
                        research_only_profile = EXCLUDED.research_only_profile,
                        paper_execution_profile = EXCLUDED.paper_execution_profile,
                        paper_approved = EXCLUDED.paper_approved,
                        live_approved = EXCLUDED.live_approved,
                        rejected = EXCLUDED.rejected,
                        max_paper_notional_usd = EXCLUDED.max_paper_notional_usd,
                        max_open_trades = EXCLUDED.max_open_trades,
                        cooldown_minutes = EXCLUDED.cooldown_minutes,
                        recommendation = EXCLUDED.recommendation,
                        rejection_reason = EXCLUDED.rejection_reason,
                        blocker_reasons_json = EXCLUDED.blocker_reasons_json,
                        replay_summary_json = EXCLUDED.replay_summary_json,
                        paper_sim_summary_json = EXCLUDED.paper_sim_summary_json,
                        data_integrity_json = EXCLUDED.data_integrity_json,
                        updated_at = EXCLUDED.updated_at,
                        approved_at = EXCLUDED.approved_at,
                        rejected_at = EXCLUDED.rejected_at
                    """,
                    (
                        row["strategy_id"],
                        row["profile_id"],
                        row["stage"],
                        row["research_only_profile"],
                        row["paper_execution_profile"],
                        row["paper_approved"],
                        row["live_approved"],
                        row["rejected"],
                        row["max_paper_notional_usd"],
                        row["max_open_trades"],
                        row["cooldown_minutes"],
                        row["recommendation"],
                        row["rejection_reason"],
                        row["blocker_reasons_json"],
                        row["replay_summary_json"],
                        row["paper_sim_summary_json"],
                        row["data_integrity_json"],
                        row["updated_at"],
                        row["approved_at"],
                        row["rejected_at"],
                    ),
                )

    def _record_research_cycle_decisions_sqlite(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.executemany(
                """
                INSERT INTO research_cycle_decisions (
                    cycle_id, created_at, strategy_id, profile_id, asset_class,
                    symbol_universe_json, timeframe, replay_window_start, replay_window_end,
                    windows_tested_count, candidates_evaluated, signals_generated,
                    proposals_created, outcomes_recorded, gross_return_summary_json,
                    estimated_cost_assumptions_json, net_return_summary_json, win_rate_summary_json,
                    sample_size_status, data_integrity_status, recommendation, blocker_reasons_json,
                    source_environment, execution_provider, windows_used_json,
                    timeframes_used_json, timeframes_skipped_json,
                    paper_fitness_includes_backtest, live_fitness_includes_backtest, raw_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cycle_id, strategy_id, profile_id, timeframe) DO UPDATE SET
                    created_at = excluded.created_at,
                    asset_class = excluded.asset_class,
                    symbol_universe_json = excluded.symbol_universe_json,
                    replay_window_start = excluded.replay_window_start,
                    replay_window_end = excluded.replay_window_end,
                    windows_tested_count = excluded.windows_tested_count,
                    candidates_evaluated = excluded.candidates_evaluated,
                    signals_generated = excluded.signals_generated,
                    proposals_created = excluded.proposals_created,
                    outcomes_recorded = excluded.outcomes_recorded,
                    gross_return_summary_json = excluded.gross_return_summary_json,
                    estimated_cost_assumptions_json = excluded.estimated_cost_assumptions_json,
                    net_return_summary_json = excluded.net_return_summary_json,
                    win_rate_summary_json = excluded.win_rate_summary_json,
                    sample_size_status = excluded.sample_size_status,
                    data_integrity_status = excluded.data_integrity_status,
                    recommendation = excluded.recommendation,
                    blocker_reasons_json = excluded.blocker_reasons_json,
                    source_environment = excluded.source_environment,
                    execution_provider = excluded.execution_provider,
                    windows_used_json = excluded.windows_used_json,
                    timeframes_used_json = excluded.timeframes_used_json,
                    timeframes_skipped_json = excluded.timeframes_skipped_json,
                    paper_fitness_includes_backtest = excluded.paper_fitness_includes_backtest,
                    live_fitness_includes_backtest = excluded.live_fitness_includes_backtest,
                    raw_json = excluded.raw_json
                """,
                [
                    (
                        row["cycle_id"],
                        row["created_at"],
                        row["strategy_id"],
                        row["profile_id"],
                        row["asset_class"],
                        row["symbol_universe_json"],
                        row["timeframe"],
                        row["replay_window_start"],
                        row["replay_window_end"],
                        row["windows_tested_count"],
                        row["candidates_evaluated"],
                        row["signals_generated"],
                        row["proposals_created"],
                        row["outcomes_recorded"],
                        row["gross_return_summary_json"],
                        row["estimated_cost_assumptions_json"],
                        row["net_return_summary_json"],
                        row["win_rate_summary_json"],
                        row["sample_size_status"],
                        row["data_integrity_status"],
                        row["recommendation"],
                        row["blocker_reasons_json"],
                        row["source_environment"],
                        row["execution_provider"],
                        row["windows_used_json"],
                        row["timeframes_used_json"],
                        row["timeframes_skipped_json"],
                        row["paper_fitness_includes_backtest"],
                        row["live_fitness_includes_backtest"],
                        row["raw_json"],
                    )
                    for row in rows
                ],
            )

    def _record_research_cycle_decisions_postgres(
        self,
        *,
        rows: list[dict[str, Any]],
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO research_cycle_decisions (
                        cycle_id, created_at, strategy_id, profile_id, asset_class,
                        symbol_universe_json, timeframe, replay_window_start, replay_window_end,
                        windows_tested_count, candidates_evaluated, signals_generated,
                        proposals_created, outcomes_recorded, gross_return_summary_json,
                        estimated_cost_assumptions_json, net_return_summary_json, win_rate_summary_json,
                        sample_size_status, data_integrity_status, recommendation, blocker_reasons_json,
                        source_environment, execution_provider, windows_used_json,
                        timeframes_used_json, timeframes_skipped_json,
                        paper_fitness_includes_backtest, live_fitness_includes_backtest, raw_json
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                        %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s::jsonb
                    )
                    ON CONFLICT(cycle_id, strategy_id, profile_id, timeframe) DO UPDATE SET
                        created_at = EXCLUDED.created_at,
                        asset_class = EXCLUDED.asset_class,
                        symbol_universe_json = EXCLUDED.symbol_universe_json,
                        replay_window_start = EXCLUDED.replay_window_start,
                        replay_window_end = EXCLUDED.replay_window_end,
                        windows_tested_count = EXCLUDED.windows_tested_count,
                        candidates_evaluated = EXCLUDED.candidates_evaluated,
                        signals_generated = EXCLUDED.signals_generated,
                        proposals_created = EXCLUDED.proposals_created,
                        outcomes_recorded = EXCLUDED.outcomes_recorded,
                        gross_return_summary_json = EXCLUDED.gross_return_summary_json,
                        estimated_cost_assumptions_json = EXCLUDED.estimated_cost_assumptions_json,
                        net_return_summary_json = EXCLUDED.net_return_summary_json,
                        win_rate_summary_json = EXCLUDED.win_rate_summary_json,
                        sample_size_status = EXCLUDED.sample_size_status,
                        data_integrity_status = EXCLUDED.data_integrity_status,
                        recommendation = EXCLUDED.recommendation,
                        blocker_reasons_json = EXCLUDED.blocker_reasons_json,
                        source_environment = EXCLUDED.source_environment,
                        execution_provider = EXCLUDED.execution_provider,
                        windows_used_json = EXCLUDED.windows_used_json,
                        timeframes_used_json = EXCLUDED.timeframes_used_json,
                        timeframes_skipped_json = EXCLUDED.timeframes_skipped_json,
                        paper_fitness_includes_backtest = EXCLUDED.paper_fitness_includes_backtest,
                        live_fitness_includes_backtest = EXCLUDED.live_fitness_includes_backtest,
                        raw_json = EXCLUDED.raw_json
                    """,
                    [
                        (
                            row["cycle_id"],
                            row["created_at"],
                            row["strategy_id"],
                            row["profile_id"],
                            row["asset_class"],
                            row["symbol_universe_json"],
                            row["timeframe"],
                            row["replay_window_start"],
                            row["replay_window_end"],
                            row["windows_tested_count"],
                            row["candidates_evaluated"],
                            row["signals_generated"],
                            row["proposals_created"],
                            row["outcomes_recorded"],
                            row["gross_return_summary_json"],
                            row["estimated_cost_assumptions_json"],
                            row["net_return_summary_json"],
                            row["win_rate_summary_json"],
                            row["sample_size_status"],
                            row["data_integrity_status"],
                            row["recommendation"],
                            row["blocker_reasons_json"],
                            row["source_environment"],
                            row["execution_provider"],
                            row["windows_used_json"],
                            row["timeframes_used_json"],
                            row["timeframes_skipped_json"],
                            row["paper_fitness_includes_backtest"],
                            row["live_fitness_includes_backtest"],
                            row["raw_json"],
                        )
                        for row in rows
                    ],
                )

    def _list_research_cycle_decisions_sqlite(
        self,
        *,
        cycle_id: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            if cycle_id:
                rows = connection.execute(
                    """
                    SELECT *
                    FROM research_cycle_decisions
                    WHERE cycle_id = ?
                    ORDER BY created_at DESC, strategy_id ASC, profile_id ASC, timeframe ASC
                    LIMIT ?
                    """,
                    (cycle_id, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT *
                    FROM research_cycle_decisions
                    ORDER BY created_at DESC, strategy_id ASC, profile_id ASC, timeframe ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def _list_research_cycle_decisions_postgres(
        self,
        *,
        cycle_id: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                if cycle_id:
                    cursor.execute(
                        """
                        SELECT *
                        FROM research_cycle_decisions
                        WHERE cycle_id = %s
                        ORDER BY created_at DESC, strategy_id ASC, profile_id ASC, timeframe ASC
                        LIMIT %s
                        """,
                        (cycle_id, limit),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT *
                        FROM research_cycle_decisions
                        ORDER BY created_at DESC, strategy_id ASC, profile_id ASC, timeframe ASC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_latest_research_cycle_decisions_sqlite(self) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM research_cycle_decisions
                WHERE cycle_id = (
                    SELECT cycle_id
                    FROM research_cycle_decisions
                    ORDER BY created_at DESC
                    LIMIT 1
                )
                ORDER BY strategy_id ASC, profile_id ASC, timeframe ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_latest_research_cycle_decisions_postgres(self) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM research_cycle_decisions
                    WHERE cycle_id = (
                        SELECT cycle_id
                        FROM research_cycle_decisions
                        ORDER BY created_at DESC
                        LIMIT 1
                    )
                    ORDER BY strategy_id ASC, profile_id ASC, timeframe ASC
                    """
                )
                rows = cursor.fetchall()
                return [dict(row) for row in rows]

    def _ensure_strategy_variant_definition_sqlite(
        self,
        *,
        row: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect_sqlite() as connection:
            existing = connection.execute(
                """
                SELECT *
                FROM strategy_variant_definitions
                WHERE base_strategy_id = ? AND profile_id = ? AND timeframe = ? AND params_hash = ?
                LIMIT 1
                """,
                (
                    row["base_strategy_id"],
                    row["profile_id"],
                    row["timeframe"],
                    row["params_hash"],
                ),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            connection.execute(
                """
                INSERT INTO strategy_variant_definitions (
                    variant_id, base_strategy_id, profile_id, timeframe, params_hash, params_json,
                    created_at, created_by, generation_reason, parent_variant_id,
                    enabled, evaluation_status, latest_evaluation_at, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["variant_id"],
                    row["base_strategy_id"],
                    row["profile_id"],
                    row["timeframe"],
                    row["params_hash"],
                    row["params_json"],
                    self._serialize_datetime(row["created_at"]),
                    row["created_by"],
                    row["generation_reason"],
                    row["parent_variant_id"],
                    row["enabled"],
                    row["evaluation_status"],
                    self._serialize_datetime(row["latest_evaluation_at"]),
                    row["notes"],
                ),
            )
            stored = connection.execute(
                "SELECT * FROM strategy_variant_definitions WHERE variant_id = ? LIMIT 1",
                (row["variant_id"],),
            ).fetchone()
        return dict(stored) if stored is not None else dict(row)

    def _ensure_strategy_variant_definition_postgres(
        self,
        *,
        row: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM strategy_variant_definitions
                    WHERE base_strategy_id = %s AND profile_id = %s AND timeframe = %s AND params_hash = %s
                    LIMIT 1
                    """,
                    (
                        row["base_strategy_id"],
                        row["profile_id"],
                        row["timeframe"],
                        row["params_hash"],
                    ),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    return dict(existing)
                cursor.execute(
                    """
                    INSERT INTO strategy_variant_definitions (
                        variant_id, base_strategy_id, profile_id, timeframe, params_hash, params_json,
                        created_at, created_by, generation_reason, parent_variant_id,
                        enabled, evaluation_status, latest_evaluation_at, notes
                    )
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        row["variant_id"],
                        row["base_strategy_id"],
                        row["profile_id"],
                        row["timeframe"],
                        row["params_hash"],
                        row["params_json"],
                        row["created_at"],
                        row["created_by"],
                        row["generation_reason"],
                        row["parent_variant_id"],
                        row["enabled"],
                        row["evaluation_status"],
                        row["latest_evaluation_at"],
                        row["notes"],
                    ),
                )
                stored = cursor.fetchone()
        return dict(stored) if stored is not None else dict(row)

    def _update_strategy_variant_definition_status_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            if row.get("notes") is None:
                connection.execute(
                    """
                    UPDATE strategy_variant_definitions
                    SET evaluation_status = ?, latest_evaluation_at = ?
                    WHERE variant_id = ?
                    """,
                    (
                        row["evaluation_status"],
                        self._serialize_datetime(row["latest_evaluation_at"]),
                        row["variant_id"],
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE strategy_variant_definitions
                    SET evaluation_status = ?, latest_evaluation_at = ?, notes = ?
                    WHERE variant_id = ?
                    """,
                    (
                        row["evaluation_status"],
                        self._serialize_datetime(row["latest_evaluation_at"]),
                        row["notes"],
                        row["variant_id"],
                    ),
                )

    def _update_strategy_variant_definition_status_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                if row.get("notes") is None:
                    cursor.execute(
                        """
                        UPDATE strategy_variant_definitions
                        SET evaluation_status = %s, latest_evaluation_at = %s
                        WHERE variant_id = %s
                        """,
                        (
                            row["evaluation_status"],
                            row["latest_evaluation_at"],
                            row["variant_id"],
                        ),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE strategy_variant_definitions
                        SET evaluation_status = %s, latest_evaluation_at = %s, notes = %s
                        WHERE variant_id = %s
                        """,
                        (
                            row["evaluation_status"],
                            row["latest_evaluation_at"],
                            row["notes"],
                            row["variant_id"],
                        ),
                    )

    def _set_strategy_variant_enabled_sqlite(self, *, variant_id: str, enabled: bool) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE strategy_variant_definitions
                SET enabled = ?
                WHERE variant_id = ?
                """,
                (1 if enabled else 0, variant_id),
            )

    def _set_strategy_variant_enabled_postgres(self, *, variant_id: str, enabled: bool) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE strategy_variant_definitions
                    SET enabled = %s
                    WHERE variant_id = %s
                    """,
                    (1 if enabled else 0, variant_id),
                )

    def _enable_only_strategy_variant_sqlite(self, *, variant_id: str) -> None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT base_strategy_id, profile_id, timeframe
                FROM strategy_variant_definitions
                WHERE variant_id = ?
                LIMIT 1
                """,
                (variant_id,),
            ).fetchone()
            if row is None:
                return
            connection.execute(
                """
                UPDATE strategy_variant_definitions
                SET enabled = CASE WHEN variant_id = ? THEN 1 ELSE 0 END
                WHERE base_strategy_id = ? AND profile_id = ? AND timeframe = ?
                """,
                (variant_id, row["base_strategy_id"], row["profile_id"], row["timeframe"]),
            )

    def _enable_only_strategy_variant_postgres(self, *, variant_id: str) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT base_strategy_id, profile_id, timeframe
                    FROM strategy_variant_definitions
                    WHERE variant_id = %s
                    LIMIT 1
                    """,
                    (variant_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE strategy_variant_definitions
                    SET enabled = CASE WHEN variant_id = %s THEN 1 ELSE 0 END
                    WHERE base_strategy_id = %s AND profile_id = %s AND timeframe = %s
                    """,
                    (variant_id, row["base_strategy_id"], row["profile_id"], row["timeframe"]),
                )
    def _list_strategy_variant_definitions_sqlite(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if base_strategy_id:
            clauses.append("base_strategy_id = ?")
            values.append(base_strategy_id)
        if profile_id:
            clauses.append("profile_id = ?")
            values.append(profile_id)
        if timeframe:
            clauses.append("timeframe = ?")
            values.append(timeframe)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM strategy_variant_definitions
                {where}
                ORDER BY created_at ASC, variant_id ASC
                """,
                tuple(values),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_variant_definitions_postgres(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if base_strategy_id:
            clauses.append("base_strategy_id = %s")
            values.append(base_strategy_id)
        if profile_id:
            clauses.append("profile_id = %s")
            values.append(profile_id)
        if timeframe:
            clauses.append("timeframe = %s")
            values.append(timeframe)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT *
                    FROM strategy_variant_definitions
                    {where}
                    ORDER BY created_at ASC, variant_id ASC
                    """,
                    tuple(values),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _record_strategy_variant_evaluation_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO strategy_variant_evaluations (
                    evaluation_id, variant_id, base_strategy_id, profile_id, timeframe,
                    replay_id, cycle_id, dataset_id, asset_class, symbols_tested_json,
                    sample_size, gross_return, net_return_after_costs, fees_cost, spread_cost,
                    slippage_cost, win_rate, drawdown, baseline_variant_id, baseline_strategy_key,
                    baseline_net_return_after_costs, baseline_win_rate, beats_baseline,
                    beats_thresholds, recommended_status, evaluated_at, notes, raw_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["evaluation_id"],
                    row["variant_id"],
                    row["base_strategy_id"],
                    row["profile_id"],
                    row["timeframe"],
                    row["replay_id"],
                    row["cycle_id"],
                    row["dataset_id"],
                    row["asset_class"],
                    row["symbols_tested_json"],
                    row["sample_size"],
                    row["gross_return"],
                    row["net_return_after_costs"],
                    row["fees_cost"],
                    row["spread_cost"],
                    row["slippage_cost"],
                    row["win_rate"],
                    row["drawdown"],
                    row["baseline_variant_id"],
                    row["baseline_strategy_key"],
                    row["baseline_net_return_after_costs"],
                    row["baseline_win_rate"],
                    row["beats_baseline"],
                    row["beats_thresholds"],
                    row["recommended_status"],
                    self._serialize_datetime(row["evaluated_at"]),
                    row["notes"],
                    row["raw_json"],
                ),
            )

    def _record_strategy_variant_evaluation_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO strategy_variant_evaluations (
                        evaluation_id, variant_id, base_strategy_id, profile_id, timeframe,
                        replay_id, cycle_id, dataset_id, asset_class, symbols_tested_json,
                        sample_size, gross_return, net_return_after_costs, fees_cost, spread_cost,
                        slippage_cost, win_rate, drawdown, baseline_variant_id, baseline_strategy_key,
                        baseline_net_return_after_costs, baseline_win_rate, beats_baseline,
                        beats_thresholds, recommended_status, evaluated_at, notes, raw_json
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    """,
                    (
                        row["evaluation_id"],
                        row["variant_id"],
                        row["base_strategy_id"],
                        row["profile_id"],
                        row["timeframe"],
                        row["replay_id"],
                        row["cycle_id"],
                        row["dataset_id"],
                        row["asset_class"],
                        row["symbols_tested_json"],
                        row["sample_size"],
                        row["gross_return"],
                        row["net_return_after_costs"],
                        row["fees_cost"],
                        row["spread_cost"],
                        row["slippage_cost"],
                        row["win_rate"],
                        row["drawdown"],
                        row["baseline_variant_id"],
                        row["baseline_strategy_key"],
                        row["baseline_net_return_after_costs"],
                        row["baseline_win_rate"],
                        row["beats_baseline"],
                        row["beats_thresholds"],
                        row["recommended_status"],
                        row["evaluated_at"],
                        row["notes"],
                        row["raw_json"],
                    ),
                )

    def _list_strategy_variant_evaluations_sqlite(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
        limit: int,
        report_type: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if base_strategy_id:
            clauses.append("base_strategy_id = ?")
            values.append(base_strategy_id)
        if profile_id:
            clauses.append("profile_id = ?")
            values.append(profile_id)
        if timeframe:
            clauses.append("timeframe = ?")
            values.append(timeframe)
        if variant_id:
            clauses.append("variant_id = ?")
            values.append(variant_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        newest_window = f"""
            SELECT *
            FROM strategy_variant_evaluations
            {where}
            ORDER BY evaluated_at DESC, evaluation_id DESC
            LIMIT ?
        """
        params: list[Any] = [*values, limit]
        if report_type:
            # Filter after the newest-N window so results match the unfiltered call.
            query = f"""
                SELECT * FROM ({newest_window}) newest
                WHERE json_extract(newest.raw_json, '$.report_type') = ?
                ORDER BY evaluated_at DESC, evaluation_id DESC
            """
            params.append(report_type)
        else:
            query = newest_window
        with self._connect_sqlite() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_variant_evaluations_postgres(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        variant_id: str,
        limit: int,
        report_type: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if base_strategy_id:
            clauses.append("base_strategy_id = %s")
            values.append(base_strategy_id)
        if profile_id:
            clauses.append("profile_id = %s")
            values.append(profile_id)
        if timeframe:
            clauses.append("timeframe = %s")
            values.append(timeframe)
        if variant_id:
            clauses.append("variant_id = %s")
            values.append(variant_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        newest_window = f"""
            SELECT *
            FROM strategy_variant_evaluations
            {where}
            ORDER BY evaluated_at DESC, evaluation_id DESC
            LIMIT %s
        """
        params: list[Any] = [*values, limit]
        if report_type:
            # Filter after the newest-N window so results match the unfiltered
            # call; only matching raw_json blobs leave Postgres (2026-11-28: the
            # unfiltered paper-readiness read moved ~824 MB per heartbeat tick).
            query = f"""
                SELECT * FROM ({newest_window}) newest
                WHERE newest.raw_json->>'report_type' = %s
                ORDER BY evaluated_at DESC, evaluation_id DESC
            """
            params.append(report_type)
        else:
            query = newest_window
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(query, tuple(params))
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def list_replay_progress_cursors(self) -> list[dict[str, Any]]:
        if self.backend == "postgres":
            return self._list_replay_progress_cursors_postgres()
        return self._list_replay_progress_cursors_sqlite()

    def upsert_replay_progress_cursor(
        self,
        *,
        bucket: str,
        last_replayed_until: datetime,
        last_selected_window_hash: str,
        last_research_cycle_id: str,
        last_updated_at: datetime,
    ) -> None:
        row = {
            "bucket": str(bucket or "").strip(),
            "last_replayed_until": last_replayed_until,
            "last_selected_window_hash": str(last_selected_window_hash or ""),
            "last_research_cycle_id": str(last_research_cycle_id or ""),
            "last_updated_at": last_updated_at,
        }
        if not row["bucket"] or not isinstance(last_replayed_until, datetime):
            return
        if self.backend == "postgres":
            self._upsert_replay_progress_cursor_postgres(row=row)
        else:
            self._upsert_replay_progress_cursor_sqlite(row=row)

    def _list_replay_progress_cursors_sqlite(self) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT bucket, last_replayed_until, last_selected_window_hash,
                       last_research_cycle_id, last_updated_at
                FROM replay_progress_cursors
                ORDER BY bucket ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_replay_progress_cursors_postgres(self) -> list[dict[str, Any]]:
        return self._run_postgres_read_with_deadlock_retry(
            startup_phase="runtime_historical_bar_read",
            runtime_phase="historical_replay_diagnostics",
            db_operation="list_replay_progress_cursors",
            db_table="replay_progress_cursors",
            query_purpose="rolling_replay_cursor_lookup",
            transaction_boundary="transaction_open",
            operation=self._list_replay_progress_cursors_postgres_once,
        )

    def _list_replay_progress_cursors_postgres_once(self) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT bucket, last_replayed_until, last_selected_window_hash,
                           last_research_cycle_id, last_updated_at
                    FROM replay_progress_cursors
                    ORDER BY bucket ASC
                    """
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _upsert_replay_progress_cursor_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO replay_progress_cursors (
                    bucket, last_replayed_until, last_selected_window_hash,
                    last_research_cycle_id, last_updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(bucket) DO UPDATE SET
                    last_replayed_until = excluded.last_replayed_until,
                    last_selected_window_hash = excluded.last_selected_window_hash,
                    last_research_cycle_id = excluded.last_research_cycle_id,
                    last_updated_at = excluded.last_updated_at
                """,
                (
                    row["bucket"],
                    row["last_replayed_until"].isoformat(),
                    row["last_selected_window_hash"],
                    row["last_research_cycle_id"],
                    row["last_updated_at"].isoformat(),
                ),
            )

    def _upsert_replay_progress_cursor_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO replay_progress_cursors (
                        bucket, last_replayed_until, last_selected_window_hash,
                        last_research_cycle_id, last_updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT(bucket) DO UPDATE SET
                        last_replayed_until = EXCLUDED.last_replayed_until,
                        last_selected_window_hash = EXCLUDED.last_selected_window_hash,
                        last_research_cycle_id = EXCLUDED.last_research_cycle_id,
                        last_updated_at = EXCLUDED.last_updated_at
                    """,
                    (
                        row["bucket"],
                        row["last_replayed_until"],
                        row["last_selected_window_hash"],
                        row["last_research_cycle_id"],
                        row["last_updated_at"],
                    ),
                )

    def _upsert_attention_alert_sqlite(self, *, row: dict[str, Any]) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                INSERT INTO attention_alerts (
                    event_id, created_at, updated_at, severity, event_type,
                    strategy_id, profile_id, title, message, evidence_summary_json,
                    recommended_action, approval_request_id, requires_attention,
                    attention_status, first_slack_sent_at, last_slack_sent_at,
                    next_slack_due_at, slack_send_count, slack_sent, slack_error,
                    resolved_at, resolved_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    severity = excluded.severity,
                    event_type = excluded.event_type,
                    strategy_id = excluded.strategy_id,
                    profile_id = excluded.profile_id,
                    title = excluded.title,
                    message = excluded.message,
                    evidence_summary_json = excluded.evidence_summary_json,
                    recommended_action = excluded.recommended_action,
                    approval_request_id = excluded.approval_request_id,
                    requires_attention = excluded.requires_attention,
                    attention_status = CASE
                        WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                        THEN attention_alerts.attention_status
                        ELSE excluded.attention_status
                    END,
                    resolved_at = CASE
                        WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                        THEN attention_alerts.resolved_at
                        ELSE excluded.resolved_at
                    END,
                    resolved_reason = CASE
                        WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                        THEN attention_alerts.resolved_reason
                        ELSE excluded.resolved_reason
                    END
                """,
                (
                    row["event_id"],
                    row["created_at"],
                    row["updated_at"],
                    row["severity"],
                    row["event_type"],
                    row["strategy_id"],
                    row["profile_id"],
                    row["title"],
                    row["message"],
                    row["evidence_summary_json"],
                    row["recommended_action"],
                    row["approval_request_id"],
                    row["requires_attention"],
                    row["attention_status"],
                    row["first_slack_sent_at"],
                    row["last_slack_sent_at"],
                    row["next_slack_due_at"],
                    row["slack_send_count"],
                    row["slack_sent"],
                    row["slack_error"],
                    row["resolved_at"],
                    row["resolved_reason"],
                ),
            )

    def _upsert_attention_alert_postgres(self, *, row: dict[str, Any]) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO attention_alerts (
                        event_id, created_at, updated_at, severity, event_type,
                        strategy_id, profile_id, title, message, evidence_summary_json,
                        recommended_action, approval_request_id, requires_attention,
                        attention_status, first_slack_sent_at, last_slack_sent_at,
                        next_slack_due_at, slack_send_count, slack_sent, slack_error,
                        resolved_at, resolved_reason
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT(event_id) DO UPDATE SET
                        updated_at = EXCLUDED.updated_at,
                        severity = EXCLUDED.severity,
                        event_type = EXCLUDED.event_type,
                        strategy_id = EXCLUDED.strategy_id,
                        profile_id = EXCLUDED.profile_id,
                        title = EXCLUDED.title,
                        message = EXCLUDED.message,
                        evidence_summary_json = EXCLUDED.evidence_summary_json,
                        recommended_action = EXCLUDED.recommended_action,
                        approval_request_id = EXCLUDED.approval_request_id,
                        requires_attention = EXCLUDED.requires_attention,
                        attention_status = CASE
                            WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                            THEN attention_alerts.attention_status
                            ELSE EXCLUDED.attention_status
                        END,
                        resolved_at = CASE
                            WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                            THEN attention_alerts.resolved_at
                            ELSE EXCLUDED.resolved_at
                        END,
                        resolved_reason = CASE
                            WHEN attention_alerts.attention_status IN ('resolved', 'rejected', 'expired', 'acknowledged')
                            THEN attention_alerts.resolved_reason
                            ELSE EXCLUDED.resolved_reason
                        END
                    """,
                    (
                        row["event_id"],
                        row["created_at"],
                        row["updated_at"],
                        row["severity"],
                        row["event_type"],
                        row["strategy_id"],
                        row["profile_id"],
                        row["title"],
                        row["message"],
                        row["evidence_summary_json"],
                        row["recommended_action"],
                        row["approval_request_id"],
                        row["requires_attention"],
                        row["attention_status"],
                        row["first_slack_sent_at"],
                        row["last_slack_sent_at"],
                        row["next_slack_due_at"],
                        row["slack_send_count"],
                        row["slack_sent"],
                        row["slack_error"],
                        row["resolved_at"],
                        row["resolved_reason"],
                    ),
                )

    def _list_due_attention_alerts_sqlite(self, *, due_at: datetime) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM attention_alerts
                WHERE requires_attention = 1
                  AND attention_status = 'open'
                  AND next_slack_due_at IS NOT NULL
                  AND next_slack_due_at <= ?
                ORDER BY next_slack_due_at ASC, created_at ASC
                """,
                (due_at.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_due_attention_alerts_postgres(self, *, due_at: datetime) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM attention_alerts
                    WHERE requires_attention = 1
                      AND attention_status = 'open'
                      AND next_slack_due_at IS NOT NULL
                      AND next_slack_due_at <= %s
                    ORDER BY next_slack_due_at ASC, created_at ASC
                    """,
                    (due_at,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_open_attention_alerts_sqlite(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM attention_alerts
                WHERE attention_status = 'open'
                ORDER BY created_at DESC, event_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_open_attention_alerts_postgres(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM attention_alerts
                    WHERE attention_status = 'open'
                    ORDER BY created_at DESC, event_id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_attention_alert_sqlite(self, *, event_id: str) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                "SELECT * FROM attention_alerts WHERE event_id = ? LIMIT 1",
                (event_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_attention_alert_postgres(self, *, event_id: str) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT * FROM attention_alerts WHERE event_id = %s LIMIT 1",
                    (event_id,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _resolve_attention_alert_sqlite(
        self,
        *,
        event_id: str,
        status: str,
        reason: str,
        resolved_at: datetime,
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE attention_alerts
                SET attention_status = ?,
                    updated_at = ?,
                    resolved_at = ?,
                    resolved_reason = ?,
                    next_slack_due_at = NULL
                WHERE event_id = ?
                """,
                (status, resolved_at.isoformat(), resolved_at.isoformat(), reason, event_id),
            )

    def _resolve_attention_alert_postgres(
        self,
        *,
        event_id: str,
        status: str,
        reason: str,
        resolved_at: datetime,
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE attention_alerts
                    SET attention_status = %s,
                        updated_at = %s,
                        resolved_at = %s,
                        resolved_reason = %s,
                        next_slack_due_at = NULL
                    WHERE event_id = %s
                    """,
                    (status, resolved_at, resolved_at, reason, event_id),
                )

    def _resolve_attention_alerts_for_approval_request_sqlite(
        self,
        *,
        approval_request_id: str,
        status: str,
        reason: str,
        resolved_at: datetime,
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE attention_alerts
                SET attention_status = ?,
                    updated_at = ?,
                    resolved_at = ?,
                    resolved_reason = ?,
                    next_slack_due_at = NULL
                WHERE approval_request_id = ?
                  AND attention_status = 'open'
                """,
                (
                    status,
                    resolved_at.isoformat(),
                    resolved_at.isoformat(),
                    reason,
                    approval_request_id,
                ),
            )

    def _resolve_attention_alerts_for_approval_request_postgres(
        self,
        *,
        approval_request_id: str,
        status: str,
        reason: str,
        resolved_at: datetime,
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE attention_alerts
                    SET attention_status = %s,
                        updated_at = %s,
                        resolved_at = %s,
                        resolved_reason = %s,
                        next_slack_due_at = NULL
                    WHERE approval_request_id = %s
                      AND attention_status = 'open'
                    """,
                    (status, resolved_at, resolved_at, reason, approval_request_id),
                )

    def _mark_attention_alert_sent_sqlite(
        self,
        *,
        event_id: str,
        sent_at: datetime,
        next_due_at: datetime | None,
        slack_send_count: int,
        slack_error: str,
    ) -> None:
        with self._connect_sqlite() as connection:
            connection.execute(
                """
                UPDATE attention_alerts
                SET updated_at = ?,
                    first_slack_sent_at = COALESCE(first_slack_sent_at, ?),
                    last_slack_sent_at = ?,
                    next_slack_due_at = ?,
                    slack_send_count = ?,
                    slack_sent = 1,
                    slack_error = ?
                WHERE event_id = ?
                """,
                (
                    sent_at.isoformat(),
                    sent_at.isoformat(),
                    sent_at.isoformat(),
                    next_due_at.isoformat() if next_due_at is not None else None,
                    slack_send_count,
                    slack_error,
                    event_id,
                ),
            )

    def _mark_attention_alert_sent_postgres(
        self,
        *,
        event_id: str,
        sent_at: datetime,
        next_due_at: datetime | None,
        slack_send_count: int,
        slack_error: str,
    ) -> None:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE attention_alerts
                    SET updated_at = %s,
                        first_slack_sent_at = COALESCE(first_slack_sent_at, %s),
                        last_slack_sent_at = %s,
                        next_slack_due_at = %s,
                        slack_send_count = %s,
                        slack_sent = 1,
                        slack_error = %s
                    WHERE event_id = %s
                    """,
                    (
                        sent_at,
                        sent_at,
                        sent_at,
                        next_due_at,
                        slack_send_count,
                        slack_error,
                        event_id,
                    ),
                )

    def _paper_order_client_id_exists_sqlite(
        self,
        *,
        broker_id: str,
        client_order_id: str,
    ) -> bool:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM paper_trade_orders
                WHERE broker_id = ? AND client_order_id = ?
                LIMIT 1
                """,
                (broker_id, client_order_id),
            ).fetchone()
        return row is not None

    def _paper_order_client_id_exists_postgres(
        self,
        *,
        broker_id: str,
        client_order_id: str,
    ) -> bool:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT 1
                    FROM paper_trade_orders
                    WHERE broker_id = %s AND client_order_id = %s
                    LIMIT 1
                    """,
                    (broker_id, client_order_id),
                )
                row = cursor.fetchone()
        return row is not None

    def _get_first_paper_trade_order_sqlite(
        self,
        *,
        broker_id: str | None = None,
    ) -> dict[str, Any] | None:
        normalized_broker_id = str(broker_id or "").strip().lower()
        where_clause = "WHERE broker_id = ?" if normalized_broker_id else ""
        params = (normalized_broker_id,) if normalized_broker_id else tuple()
        with self._connect_sqlite() as connection:
            row = connection.execute(
                f"""
                SELECT *
                FROM paper_trade_orders
                {where_clause}
                ORDER BY COALESCE(submitted_at, captured_at) ASC, order_id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_first_paper_trade_order_postgres(
        self,
        *,
        broker_id: str | None = None,
    ) -> dict[str, Any] | None:
        normalized_broker_id = str(broker_id or "").strip().lower()
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                if normalized_broker_id:
                    cursor.execute(
                        """
                        SELECT *
                        FROM paper_trade_orders
                        WHERE broker_id = %s
                        ORDER BY COALESCE(submitted_at, captured_at) ASC, order_id ASC
                        LIMIT 1
                        """,
                        (normalized_broker_id,),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT *
                        FROM paper_trade_orders
                        ORDER BY COALESCE(submitted_at, captured_at) ASC, order_id ASC
                        LIMIT 1
                        """
                    )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _list_recent_broker_account_snapshots_sqlite(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM broker_account_snapshots
                ORDER BY captured_at DESC, broker_id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_broker_account_snapshots_postgres(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM broker_account_snapshots
                    ORDER BY captured_at DESC, broker_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_recent_execution_router_intents_sqlite(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM execution_router_intents
                ORDER BY recorded_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_execution_router_intents_postgres(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM execution_router_intents
                    ORDER BY recorded_at DESC, id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _notification_recently_sent_sqlite(
        self,
        *,
        channel: str,
        event_key: str,
        since: datetime,
    ) -> bool:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM notification_events
                WHERE channel = ?
                  AND event_key = ?
                  AND status = 'sent'
                  AND sent_at >= ?
                ORDER BY sent_at DESC
                LIMIT 1
                """,
                (channel, event_key, since.isoformat()),
            ).fetchone()
        return row is not None

    def _notification_recently_sent_postgres(
        self,
        *,
        channel: str,
        event_key: str,
        since: datetime,
    ) -> bool:
        with self._connect_postgres() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT 1
                    FROM notification_events
                    WHERE channel = %s
                      AND event_key = %s
                      AND status = 'sent'
                      AND sent_at >= %s
                    ORDER BY sent_at DESC
                    LIMIT 1
                    """,
                    (channel, event_key, since),
                )
                row = cursor.fetchone()
        return row is not None

    def _get_broker_account_high_water_sqlite(
        self,
        *,
        broker_id: str,
        since: datetime,
    ) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM broker_account_snapshots
                WHERE broker_id = ?
                  AND captured_at >= ?
                  AND equity IS NOT NULL
                ORDER BY equity DESC, captured_at ASC
                LIMIT 1
                """,
                (broker_id, since.isoformat()),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_broker_account_high_water_postgres(
        self,
        *,
        broker_id: str,
        since: datetime,
    ) -> dict[str, Any] | None:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM broker_account_snapshots
                    WHERE broker_id = %s
                      AND captured_at >= %s
                      AND equity IS NOT NULL
                    ORDER BY equity DESC, captured_at ASC
                    LIMIT 1
                    """,
                    (broker_id, since),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _list_recent_shadow_trade_proposals_sqlite(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM shadow_trade_proposals
                ORDER BY proposed_at DESC, proposal_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_shadow_trade_proposals_postgres(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM shadow_trade_proposals
                    ORDER BY proposed_at DESC, proposal_id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_proposals_by_note_prefix_sqlite(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM shadow_trade_proposals
                WHERE note LIKE ?
                ORDER BY proposed_at ASC, proposal_id ASC
                """,
                (f"{note_prefix}%",),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_proposals_by_note_prefix_postgres(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM shadow_trade_proposals
                    WHERE note LIKE %s
                    ORDER BY proposed_at ASC, proposal_id ASC
                    """,
                    (f"{note_prefix}%",),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_outcomes_by_note_prefix_sqlite(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT o.*, p.proposed_at, p.strategy_id, p.profile_id, p.symbol, p.note
                FROM shadow_trade_outcomes o
                JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                WHERE p.note LIKE ?
                ORDER BY p.proposed_at ASC, o.checkpoint_minutes ASC, o.proposal_id ASC
                """,
                (f"{note_prefix}%",),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_outcomes_for_strategy_sqlite(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        since: datetime,
        holding_window_minutes: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        conditions = [
            "p.proposed_at > ?",
            "p.strategy_id = ?",
            "p.profile_id = ?",
            "o.evaluated_at IS NOT NULL",
        ]
        params: list[Any] = [since.isoformat(), strategy_id, profile_id]
        if holding_window_minutes is not None and int(holding_window_minutes) > 0:
            conditions.append("p.holding_window_minutes = ?")
            params.append(int(holding_window_minutes))
        where_clause = " AND ".join(conditions)
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                f"""
                SELECT o.*, p.proposed_at, p.strategy_id, p.profile_id, p.strategy_family,
                       p.source, p.symbol, p.asset_class, p.holding_window_minutes,
                       p.note, p.raw_json AS proposal_raw_json
                FROM shadow_trade_outcomes o
                JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                WHERE {where_clause}
                ORDER BY p.proposed_at ASC, o.checkpoint_minutes ASC, o.proposal_id ASC
                LIMIT ?
                """,
                tuple(params + [int(limit)]),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_outcomes_by_note_prefix_postgres(
        self,
        *,
        note_prefix: str,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT o.*, p.proposed_at, p.strategy_id, p.profile_id, p.symbol, p.note
                    FROM shadow_trade_outcomes o
                    JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                    WHERE p.note LIKE %s
                    ORDER BY p.proposed_at ASC, o.checkpoint_minutes ASC, o.proposal_id ASC
                    """,
                    (f"{note_prefix}%",),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_shadow_trade_outcomes_for_strategy_postgres(
        self,
        *,
        strategy_id: str,
        profile_id: str,
        since: datetime,
        holding_window_minutes: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        conditions = [
            "p.proposed_at > %s",
            "p.strategy_id = %s",
            "p.profile_id = %s",
            "o.evaluated_at IS NOT NULL",
        ]
        params: list[Any] = [since, strategy_id, profile_id]
        if holding_window_minutes is not None and int(holding_window_minutes) > 0:
            conditions.append("p.holding_window_minutes = %s")
            params.append(int(holding_window_minutes))
        where_clause = " AND ".join(conditions)
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT o.*, p.proposed_at, p.strategy_id, p.profile_id, p.strategy_family,
                           p.source, p.symbol, p.asset_class, p.holding_window_minutes,
                           p.note, p.raw_json AS proposal_raw_json
                    FROM shadow_trade_outcomes o
                    JOIN shadow_trade_proposals p ON p.proposal_id = o.proposal_id
                    WHERE {where_clause}
                    ORDER BY p.proposed_at ASC, o.checkpoint_minutes ASC, o.proposal_id ASC
                    LIMIT %s
                    """,
                    tuple(params + [int(limit)]),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _get_shadow_trade_proposal_sqlite(self, *, proposal_id: str) -> dict[str, Any] | None:
        with self._connect_sqlite() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM shadow_trade_proposals
                WHERE proposal_id = ?
                LIMIT 1
                """,
                (proposal_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_shadow_trade_proposal_postgres(self, *, proposal_id: str) -> dict[str, Any] | None:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM shadow_trade_proposals
                    WHERE proposal_id = %s
                    LIMIT 1
                    """,
                    (proposal_id,),
                )
                row = cursor.fetchone()
        return dict(row) if row is not None else None

    def _list_recent_tick_runs_sqlite(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT tick_id, started_at, ended_at, status, duration_seconds,
                       tick_api_request_count, daily_api_request_count, budget_status,
                       last_error, state_snapshot_json
                FROM control_tick_runs
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_recent_tick_runs_postgres(self, *, limit: int) -> list[dict[str, Any]]:
        with self._connect_postgres() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT tick_id, started_at, ended_at, status, duration_seconds,
                           tick_api_request_count, daily_api_request_count, budget_status,
                           last_error, state_snapshot_json
                    FROM control_tick_runs
                    ORDER BY started_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_latest_strategy_fitness_snapshots_sqlite(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            latest_row = connection.execute(
                """
                SELECT captured_at
                FROM strategy_fitness_snapshots
                ORDER BY captured_at DESC
                LIMIT 1
                """
            ).fetchone()
            if latest_row is None:
                return []
            captured_at = latest_row["captured_at"]
            rows = connection.execute(
                """
                SELECT *
                FROM strategy_fitness_snapshots
                WHERE captured_at = ?
                ORDER BY fitness_rank ASC, composite_fitness_score DESC
                LIMIT ?
                """,
                (captured_at, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_latest_strategy_fitness_snapshots_postgres(
        self,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH latest_capture AS (
                        SELECT captured_at
                        FROM strategy_fitness_snapshots
                        ORDER BY captured_at DESC
                        LIMIT 1
                    )
                    SELECT s.*
                    FROM strategy_fitness_snapshots s
                    JOIN latest_capture lc ON s.captured_at = lc.captured_at
                    ORDER BY s.fitness_rank ASC, s.composite_fitness_score DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_training_volume_sqlite(self) -> list[dict[str, Any]]:
        with self._connect_sqlite() as connection:
            rows = connection.execute(
                """
                SELECT p.strategy_id,
                       COUNT(DISTINCT p.proposal_id) AS total_proposals,
                       MIN(p.proposed_at) AS first_proposed_at,
                       MAX(p.proposed_at) AS last_proposed_at,
                       COALESCE(SUM(CASE WHEN o.evaluated_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS evaluated_outcomes
                FROM shadow_trade_proposals p
                LEFT JOIN shadow_trade_outcomes o
                  ON o.proposal_id = p.proposal_id
                WHERE p.strategy_id <> ''
                GROUP BY p.strategy_id
                ORDER BY p.strategy_id ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_strategy_training_volume_postgres(self) -> list[dict[str, Any]]:
        with self._connect_postgres(scope="core") as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT p.strategy_id,
                           COUNT(DISTINCT p.proposal_id) AS total_proposals,
                           MIN(p.proposed_at) AS first_proposed_at,
                           MAX(p.proposed_at) AS last_proposed_at,
                           COALESCE(SUM(CASE WHEN o.evaluated_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS evaluated_outcomes
                    FROM shadow_trade_proposals p
                    LEFT JOIN shadow_trade_outcomes o
                      ON o.proposal_id = p.proposal_id
                    WHERE p.strategy_id <> ''
                    GROUP BY p.strategy_id
                    ORDER BY p.strategy_id ASC
                    """
                )
                rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def _paper_order_row(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        order: dict[str, Any],
        broker_id: str | None = None,
    ) -> dict[str, Any]:
        symbol = str(order.get("symbol", "")).upper()
        asset_class = str(order.get("asset_class", "")).strip().lower()
        if not asset_class:
            asset_class = "crypto" if "/" in symbol else "equity"
        resolved_broker_id = str(
            order.get("broker_id") or broker_id or "alpaca_paper"
        ).strip().lower() or "alpaca_paper"
        metadata = self._order_environment_metadata(
            order=order,
            broker_id=resolved_broker_id,
        )
        instrument = self._instrument_metadata(
            item=order,
            symbol=symbol,
            asset_class=asset_class,
            source=str(order.get("source", "")),
            broker_id=resolved_broker_id,
        )

        take_profit = order.get("take_profit")
        stop_loss = order.get("stop_loss")
        take_profit_price = (
            self._to_float(take_profit.get("limit_price"))
            if isinstance(take_profit, dict)
            else self._to_float(order.get("planned_take_profit_price"))
        )
        stop_loss_price = (
            self._to_float(stop_loss.get("stop_price"))
            if isinstance(stop_loss, dict)
            else self._to_float(order.get("planned_stop_loss_price"))
        )
        status = str(order.get("status", "")).strip().lower()
        submitted_at = order.get("submitted_at") or order.get("createdAt")
        updated_at = order.get("updated_at") or order.get("updatedAt")
        side = str(order.get("side", "")).strip().lower()
        if side == "buy":
            side = "buy"
        elif side == "sell":
            side = "sell"
        order_type = str(order.get("type") or "").strip().lower()
        time_in_force = str(
            order.get("time_in_force") or order.get("timeInForce") or ""
        ).strip().lower()
        return {
            "order_id": str(order.get("id", "")).strip(),
            "tick_id": tick_id,
            "captured_at": captured_at.isoformat(),
            "submitted_at": submitted_at,
            "updated_at": updated_at,
            "environment": metadata["environment"],
            "mode": metadata["mode"],
            "source_environment": metadata["source_environment"],
            "broker_id": resolved_broker_id,
            "data_provider": metadata["data_provider"],
            "execution_provider": metadata["execution_provider"],
            "canonical_instrument_id": instrument["canonical_instrument_id"],
            "venue": instrument["venue"],
            "venue_symbol": instrument["venue_symbol"],
            "client_order_id": str(order.get("client_order_id", "")).strip(),
            "proposal_id": str(order.get("proposal_id", "")).strip(),
            "strategy_id": str(order.get("strategy_id", "")).strip(),
            "strategy_family": str(order.get("strategy_family", "")).strip(),
            "profile_id": str(order.get("profile_id", "")).strip(),
            "source": str(order.get("source", "")).strip(),
            "symbol": symbol,
            "asset_class": asset_class,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "order_class": str(order.get("order_class", "")).strip().lower(),
            "status": status,
            "is_open": self._order_status_is_open(status),
            "qty": self._to_float(order.get("qty") or order.get("quantity")),
            "filled_qty": self._to_float(order.get("filled_qty") or order.get("filledQuantity")),
            "notional_usd": self._to_float(order.get("notional")),
            "filled_avg_price": self._to_float(order.get("filled_avg_price")),
            "limit_price": self._to_float(order.get("limit_price") or order.get("limitPrice")),
            "stop_price": self._to_float(order.get("stop_price")),
            "take_profit_price": take_profit_price,
            "stop_loss_price": stop_loss_price,
            "raw_json": self._to_json(order),
        }

    def _paper_execution_decision_row(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        decision: dict[str, Any],
    ) -> dict[str, Any]:
        decision_at = decision.get("timestamp") or decision.get("decision_at") or captured_at
        if hasattr(decision_at, "isoformat"):
            decision_at = decision_at.isoformat()
        metadata = dict(decision.get("metadata_json") or decision.get("metadata") or {})
        return {
            "decision_at": str(decision_at),
            "tick_id": str(decision.get("cycle_id") or decision.get("run_id") or tick_id),
            "strategy_id": str(decision.get("strategy_id", "") or "").strip(),
            "profile_id": str(decision.get("profile_id", "") or "").strip(),
            "timeframe": str(decision.get("timeframe", "") or "").strip(),
            "variant_id": str(decision.get("variant_id", "") or "").strip(),
            "exact_variant_id": str(
                decision.get("exact_variant_id") or decision.get("variant_id") or ""
            ).strip(),
            "symbol": str(decision.get("symbol", "") or "").strip().upper(),
            "signal_seen": bool(decision.get("signal_seen", False)),
            "proposal_created": bool(decision.get("proposal_created", False)),
            "decision": str(decision.get("decision", "") or "").strip().lower(),
            "block_reason": str(decision.get("block_reason", "") or "").strip().lower(),
            "block_reason_detail": str(decision.get("block_reason_detail", "") or "").strip(),
            "order_id": str(decision.get("order_id", "") or "").strip(),
            "metadata_json": self._to_json(metadata),
        }

    def _dedupe_paper_execution_decision_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, ...]] = set()
        for row in rows:
            key = (
                row["tick_id"],
                row["strategy_id"],
                row["profile_id"],
                row["timeframe"],
                row["exact_variant_id"],
                row["symbol"],
                row["decision"],
                row["block_reason"],
                row["order_id"],
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(row)
        return deduped

    def _instrument_metadata(
        self,
        *,
        item: dict[str, Any],
        symbol: str,
        asset_class: str,
        source: str = "",
        broker_id: str = "",
    ) -> dict[str, str]:
        venue = str(item.get("venue") or "").strip().lower()
        if not venue:
            source_text = str(source or item.get("source") or "").strip().lower()
            broker_text = str(broker_id or item.get("broker_id") or "").strip().lower()
            combined = f"{source_text} {broker_text}"
            if "alpaca" in combined:
                venue = "alpaca"
            elif "binance" in combined:
                venue = "binance"
            elif "coinbase" in combined:
                venue = "coinbase"
            elif "kraken" in combined:
                venue = "kraken"

        raw_venue_symbol = str(item.get("venue_symbol") or symbol or "").strip()
        venue_symbol = raw_venue_symbol.upper()
        instrument_ref = self.instrument_registry.reference_for(
            venue=venue,
            venue_symbol=venue_symbol,
            asset_class=asset_class,
            canonical_instrument_id=str(item.get("canonical_instrument_id") or ""),
        )
        canonical_id = instrument_ref.canonical_instrument_id
        venue = instrument_ref.venue
        venue_symbol = instrument_ref.venue_symbol
        if not canonical_id:
            canonical_id = self._fallback_canonical_instrument_id(
                symbol=venue_symbol,
                asset_class=asset_class,
            )
        return {
            "canonical_instrument_id": canonical_id,
            "venue": venue,
            "venue_symbol": venue_symbol,
        }

    def _with_instrument_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        symbol = str(item.get("symbol", "")).upper()
        asset_class = str(item.get("asset_class", "")).strip().lower()
        if not asset_class:
            asset_class = "crypto" if "/" in symbol else "equity"
        instrument = self._instrument_metadata(
            item=item,
            symbol=symbol,
            asset_class=asset_class,
            source=str(item.get("source", "")),
            broker_id=str(item.get("broker_id", "")),
        )
        return {
            **item,
            "canonical_instrument_id": instrument["canonical_instrument_id"],
            "venue": instrument["venue"],
            "venue_symbol": instrument["venue_symbol"],
        }

    def _fallback_canonical_instrument_id(
        self,
        *,
        symbol: str,
        asset_class: str,
    ) -> str:
        normalized_asset_class = str(asset_class or "").strip().lower()
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return ""
        if normalized_asset_class == "crypto":
            if "/" in normalized_symbol:
                base, quote = normalized_symbol.split("/", 1)
            elif normalized_symbol.endswith("USD"):
                base, quote = normalized_symbol[:-3], "USD"
            elif normalized_symbol.endswith("USDT"):
                base, quote = normalized_symbol[:-4], "USD"
            else:
                return f"{normalized_symbol}-SPOT"
            return f"{base}-{quote.replace('USDT', 'USD')}-SPOT"
        if normalized_asset_class in {"equity", "etf"}:
            return f"{normalized_symbol}-US-EQUITY"
        return normalized_symbol

    def _order_environment_metadata(
        self,
        *,
        order: dict[str, Any],
        broker_id: str,
    ) -> dict[str, str]:
        """Infer explicit paper/live provenance for a broker order row."""
        normalized_broker = str(broker_id or "").strip().lower()
        inferred_environment = "live" if normalized_broker.endswith("_live") else "paper"
        environment = str(
            order.get("environment") or inferred_environment
        ).strip().lower()
        if environment not in {"paper", "live"}:
            environment = inferred_environment

        inferred_mode = "live" if environment == "live" else "paper"
        mode = str(order.get("mode") or inferred_mode).strip().lower()
        if mode not in {"shadow", "paper", "live_dry", "live"}:
            mode = inferred_mode

        source_environment = str(order.get("source_environment") or "").strip().lower()
        if source_environment not in {"shadow", "paper", "live", "backtest"}:
            if environment == "live" and str(order.get("proposal_id") or "").strip():
                source_environment = "paper"
            elif str(order.get("proposal_id") or "").strip():
                source_environment = "shadow"
            else:
                source_environment = environment

        source = str(order.get("source") or "").strip().lower()
        data_provider = str(order.get("data_provider") or "").strip().lower()
        if not data_provider:
            data_provider = "alpaca" if "alpaca" in normalized_broker or "alpaca" in source else source
        if not data_provider:
            data_provider = "unknown"

        execution_provider = str(order.get("execution_provider") or "").strip().lower()
        if not execution_provider:
            execution_provider = normalized_broker or "unknown"

        return {
            "environment": environment,
            "mode": mode,
            "source_environment": source_environment,
            "data_provider": data_provider,
            "execution_provider": execution_provider,
        }

    def _broker_account_snapshot_row(
        self,
        *,
        tick_id: str,
        captured_at: datetime,
        broker_id: str,
        summary: dict[str, Any],
        raw_account: dict[str, Any],
        positions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        currency = str(summary.get("currency") or raw_account.get("currency") or "USD").upper()
        position_market_value = self._to_float(raw_account.get("long_market_value"))
        if position_market_value is None:
            position_market_value = self._to_float(raw_account.get("position_market_value"))
        if position_market_value is None:
            position_market_value = round(
                sum(
                    self._to_float(position.get("market_value")) or 0.0
                    for position in positions
                    if isinstance(position, dict)
                ),
                6,
            )
        open_position_unrealized_pl = round(
            sum(
                self._to_float(position.get("unrealized_pl")) or 0.0
                for position in positions
                if isinstance(position, dict)
            ),
            6,
        )
        return {
            "tick_id": tick_id,
            "broker_id": str(broker_id).strip().lower(),
            "captured_at": captured_at.isoformat(),
            "account_status": str(summary.get("status") or raw_account.get("status") or "unknown"),
            "currency": currency,
            "equity": self._to_float(summary.get("equity") or raw_account.get("equity")),
            "cash": self._to_float(summary.get("cash") or raw_account.get("cash")),
            "buying_power": self._to_float(
                summary.get("buying_power") or raw_account.get("buying_power")
            ),
            "portfolio_value": self._to_float(
                summary.get("portfolio_value") or raw_account.get("portfolio_value")
            ),
            "last_equity": self._to_float(raw_account.get("last_equity")),
            "position_market_value": position_market_value,
            "open_position_unrealized_pl": open_position_unrealized_pl,
            "raw_json": self._to_json(
                {
                    "summary": summary,
                    "account": raw_account,
                    "positions": positions,
                }
            ),
        }

    def _log_startup_db_diagnostic(
        self,
        *,
        startup_phase: str,
        db_operation: str,
        transaction_boundary: str,
        retry_count: int,
        lock_wait_context: str,
        error: str | None = None,
    ) -> None:
        fields = {
            "process_id": str(os.getpid()),
            "command_source": str(
                os.getenv("CENTAUR_COMMAND_SOURCE")
                or os.getenv("CENTAUR_HEARTBEAT_COMMAND_SOURCE")
                or "unknown"
            ),
            "startup_phase": startup_phase,
            "db_operation": db_operation,
            "transaction_boundary": transaction_boundary,
            "lock_wait_context": lock_wait_context,
            "retry_count": str(retry_count),
            "existing_heartbeat_process_detected": str(
                os.getenv("CENTAUR_EXISTING_HEARTBEAT_PROCESS_DETECTED", "unknown")
            ),
            "existing_research_cycle_process_detected": str(
                os.getenv("CENTAUR_EXISTING_RESEARCH_CYCLE_PROCESS_DETECTED", "unknown")
            ),
        }
        if error:
            fields["error"] = error.replace("\n", " ").strip()
        print(
            "startup_db_diagnostic "
            + " ".join(f"{key}={value}" for key, value in fields.items()),
            file=sys.stderr,
            flush=True,
        )

    def _log_runtime_db_diagnostic(
        self,
        *,
        startup_phase: str,
        runtime_phase: str,
        db_operation: str,
        db_table: str,
        query_purpose: str,
        transaction_boundary: str,
        retry_count: int,
        error: str | None = None,
        research_cycle_id_if_known: str = "",
    ) -> None:
        fields = {
            "process_id": str(os.getpid()),
            "command_source": str(
                os.getenv("CENTAUR_COMMAND_SOURCE")
                or os.getenv("CENTAUR_HEARTBEAT_COMMAND_SOURCE")
                or "unknown"
            ),
            "research_cycle_id_if_known": str(
                research_cycle_id_if_known
                or os.getenv("CENTAUR_RESEARCH_CYCLE_ID_IF_KNOWN", "")
                or "-"
            ),
            "startup_phase": startup_phase,
            "runtime_phase": runtime_phase,
            "db_operation": db_operation,
            "db_table": db_table,
            "query_purpose": query_purpose,
            "transaction_boundary": transaction_boundary,
            "retry_count": str(retry_count),
            "existing_heartbeat_process_detected": str(
                os.getenv("CENTAUR_EXISTING_HEARTBEAT_PROCESS_DETECTED", "unknown")
            ),
            "existing_research_cycle_process_detected": str(
                os.getenv("CENTAUR_EXISTING_RESEARCH_CYCLE_PROCESS_DETECTED", "unknown")
            ),
            "current_process_is_forced_one_shot": str(
                os.getenv("CENTAUR_CURRENT_PROCESS_IS_FORCED_ONE_SHOT", "unknown")
            ),
        }
        if error:
            fields["error"] = error.replace("\n", " ").strip()
        fields["logged_at"] = datetime.now().astimezone().isoformat()
        self._latest_runtime_db_diagnostic_fields = dict(fields)
        observer = getattr(self, "_runtime_db_diagnostic_observer", None)
        if callable(observer):
            try:
                observer(fields)
            except Exception:
                pass
        print(
            "runtime_db_diagnostic "
            + " ".join(f"{key}={value}" for key, value in fields.items()),
            file=sys.stderr,
            flush=True,
        )

    def _run_postgres_read_with_deadlock_retry(
        self,
        *,
        startup_phase: str,
        runtime_phase: str,
        db_operation: str,
        db_table: str,
        query_purpose: str,
        transaction_boundary: str,
        operation,
        research_cycle_id_if_known: str = "",
    ):
        config = getattr(self, "config", None)
        max_attempts = max(
            1,
            int(getattr(config, "postgres_read_retry_max_attempts", 3) or 3),
        )
        backoff_seconds = 0.25
        self._enforce_runtime_read_safety_bounds(
            runtime_phase=runtime_phase,
            db_operation=db_operation,
            research_cycle_id_if_known=research_cycle_id_if_known,
            retry_count=0,
        )
        for attempt in range(1, max_attempts + 1):
            self._log_runtime_db_diagnostic(
                startup_phase=startup_phase,
                runtime_phase=runtime_phase,
                db_operation=db_operation,
                db_table=db_table,
                query_purpose=query_purpose,
                transaction_boundary=transaction_boundary,
                retry_count=attempt - 1,
                research_cycle_id_if_known=research_cycle_id_if_known,
            )
            try:
                return operation()
            except Exception as exc:
                if (
                    not self._is_postgres_deadlock_error(exc)
                    or attempt >= max_attempts
                ):
                    self._log_runtime_db_diagnostic(
                        startup_phase=startup_phase,
                        runtime_phase=runtime_phase,
                        db_operation=db_operation,
                        db_table=db_table,
                        query_purpose=query_purpose,
                        transaction_boundary="attempt_failed",
                        retry_count=attempt - 1,
                        research_cycle_id_if_known=research_cycle_id_if_known,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    raise
                self._log_runtime_db_diagnostic(
                    startup_phase=startup_phase,
                    runtime_phase=runtime_phase,
                    db_operation=db_operation,
                    db_table=db_table,
                    query_purpose=query_purpose,
                    transaction_boundary="deadlock_retry_scheduled",
                    retry_count=attempt,
                    research_cycle_id_if_known=research_cycle_id_if_known,
                    error=f"{type(exc).__name__}: {exc}",
                )
                sleep(backoff_seconds * attempt)

    def _enforce_runtime_read_safety_bounds(
        self,
        *,
        runtime_phase: str,
        db_operation: str,
        research_cycle_id_if_known: str,
        retry_count: int,
    ) -> None:
        if os.getenv("CENTAUR_CURRENT_PROCESS_IS_FORCED_ONE_SHOT", "no") != "yes":
            return
        phase_counts = getattr(self, "_runtime_phase_invocations", None)
        if phase_counts is None:
            phase_counts = {}
            self._runtime_phase_invocations = phase_counts
        phase_key = (runtime_phase, db_operation)
        invocation_count = phase_counts.get(phase_key, 0) + 1
        phase_counts[phase_key] = invocation_count
        max_iterations = max(
            1,
            int(getattr(getattr(self, "config", None), "autonomous_runtime_phase_max_iterations", 24) or 24),
        )
        started_at = getattr(self, "_forced_one_shot_runtime_started_at", None)
        if started_at is None:
            started_at = monotonic()
            self._forced_one_shot_runtime_started_at = started_at
        elapsed_seconds = max(0.0, monotonic() - started_at)
        max_runtime_seconds = max(
            1,
            int(
                getattr(
                    getattr(self, "config", None),
                    "forced_one_shot_research_max_runtime_seconds",
                    120,
                )
                or 120
            ),
        )
        if invocation_count > max_iterations:
            raise RuntimeDatabaseReadBlockedError(
                "autonomous_forced_one_shot_runtime_phase_iteration_limit_exceeded",
                runtime_phase=runtime_phase,
                db_operation=db_operation,
                retry_count=retry_count,
                elapsed_seconds=elapsed_seconds,
                research_cycle_id=research_cycle_id_if_known,
                details=(
                    f"runtime phase {runtime_phase}/{db_operation} exceeded "
                    f"{max_iterations} invocations"
                ),
            )
        if elapsed_seconds > float(max_runtime_seconds):
            raise RuntimeDatabaseReadBlockedError(
                "autonomous_forced_one_shot_runtime_limit_exceeded",
                runtime_phase=runtime_phase,
                db_operation=db_operation,
                retry_count=retry_count,
                elapsed_seconds=elapsed_seconds,
                research_cycle_id=research_cycle_id_if_known,
                details=(
                    f"forced one-shot runtime exceeded {max_runtime_seconds}s"
                ),
            )

    def _log_connection_diagnostic(
        self,
        *,
        phase: str,
        status: str,
        scope: str,
        elapsed_ms: int | None = None,
        error: str | None = None,
    ) -> None:
        fields = {
            "process_id": str(os.getpid()),
            "command_source": str(
                os.getenv("CENTAUR_COMMAND_SOURCE")
                or os.getenv("CENTAUR_HEARTBEAT_COMMAND_SOURCE")
                or "unknown"
            ),
            "phase": phase,
            "status": status,
            "scope": scope,
            "read_only": "yes" if self.read_only else "no",
            "skip_schema_bootstrap": "yes" if self.skip_schema_bootstrap else "no",
        }
        if elapsed_ms is not None:
            fields["elapsed_ms"] = str(elapsed_ms)
        if self.query_timeout_ms is not None:
            fields["statement_timeout_ms"] = str(self.query_timeout_ms)
        if self.lock_timeout_ms is not None:
            fields["lock_timeout_ms"] = str(self.lock_timeout_ms)
        if error:
            fields["error"] = error.replace("\n", " ").strip()
        # Routine successful connects were ~99% of heartbeat/worker stderr
        # (~340 MB/day on 2026-11-28). Emit only failures and slow connects
        # unless CENTAUR_DB_CONNECTION_DIAGNOSTICS=verbose asks for every line.
        verbose = str(os.getenv("CENTAUR_DB_CONNECTION_DIAGNOSTICS", "")).strip().lower() in {
            "1",
            "true",
            "yes",
            "verbose",
        }
        slow = elapsed_ms is not None and elapsed_ms >= 1000
        if not (verbose or error or status == "failed" or slow):
            return
        print(
            "db_connection_diagnostic "
            + " ".join(f"{key}={value}" for key, value in fields.items()),
            file=sys.stderr,
            flush=True,
        )

    def _configure_postgres_session(self, cursor, *, scope: str) -> None:
        if self.query_timeout_ms is not None:
            cursor.execute(
                "SET statement_timeout = %s",
                (f"{int(self.query_timeout_ms)}ms",),
            )
        if self.lock_timeout_ms is not None:
            cursor.execute(
                "SET lock_timeout = %s",
                (f"{int(self.lock_timeout_ms)}ms",),
            )
        self._set_postgres_search_path(cursor, scope=scope)

    def _is_postgres_deadlock_error(self, exc: Exception) -> bool:
        errors_module = getattr(psycopg2, "errors", None)
        deadlock_error = getattr(errors_module, "DeadlockDetected", None)
        lock_not_available_error = getattr(errors_module, "LockNotAvailable", None)
        if bool(deadlock_error) and isinstance(exc, deadlock_error):
            return True
        if bool(lock_not_available_error) and isinstance(exc, lock_not_available_error):
            return True
        message = str(exc).lower()
        return "lock timeout" in message or "deadlock detected" in message

    def _is_postgres_bootstrap_lock_timeout(self, exc: Exception) -> bool:
        message = str(exc).lower()
        return "lock timeout" in message

    def _connect_sqlite(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _connect_postgres(
        self,
        *,
        apply_schema: bool = True,
        scope: str = "default",
    ):
        if psycopg2 is None:  # pragma: no cover
            raise RuntimeError("psycopg2 is not installed.")
        started_at = monotonic()
        self._log_connection_diagnostic(
            phase="postgres_connect",
            status="start",
            scope=scope,
        )
        try:
            connection = psycopg2.connect(self.config.database_url, connect_timeout=5)
            if self.read_only:
                connection.set_session(readonly=True)
            if apply_schema:
                with connection.cursor() as cursor:
                    self._configure_postgres_session(cursor, scope=scope)
            self._log_connection_diagnostic(
                phase="postgres_connect",
                status="ok",
                scope=scope,
                elapsed_ms=int((monotonic() - started_at) * 1000),
            )
            return connection
        except Exception as exc:
            self._log_connection_diagnostic(
                phase="postgres_connect",
                status="failed",
                scope=scope,
                elapsed_ms=int((monotonic() - started_at) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )
            raise

    def _ensure_postgres_namespace(self, cursor, schema_name: str | None = None) -> None:
        target_schema = schema_name or self._postgres_execution_schema_name()
        if not target_schema:
            return
        if sql is None:  # pragma: no cover
            raise RuntimeError("psycopg2.sql is not available.")
        cursor.execute(
            sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                sql.Identifier(target_schema)
            )
        )
        self._set_postgres_search_path(cursor, scope="execution")

    def _set_postgres_search_path(self, cursor, *, scope: str = "default") -> None:
        schema_names = self._postgres_search_path_schemas(scope=scope)
        if not schema_names:
            return
        if sql is None:  # pragma: no cover
            raise RuntimeError("psycopg2.sql is not available.")
        identifier_sql = sql.SQL(", ").join(
            [sql.Identifier(schema_name) for schema_name in schema_names]
            + [sql.SQL("public")]
        )
        cursor.execute(
            sql.SQL("SET search_path TO {}").format(identifier_sql)
        )

    def _postgres_schema_name(self) -> str:
        schema_name = str(getattr(self.config, "postgres_schema", "") or "").strip()
        if not schema_name:
            return ""
        self._validate_postgres_identifier(schema_name)
        return schema_name

    def _postgres_core_schema_name(self) -> str:
        schema_name = (
            str(getattr(self.config, "postgres_core_schema", "") or "").strip() or "core"
        )
        self._validate_postgres_identifier(schema_name)
        return schema_name

    def _postgres_paper_schema_name(self) -> str:
        schema_name = (
            str(getattr(self.config, "postgres_paper_schema", "") or "").strip()
            or "paper"
        )
        self._validate_postgres_identifier(schema_name)
        return schema_name

    def _postgres_live_schema_name(self) -> str:
        schema_name = (
            str(getattr(self.config, "postgres_live_schema", "") or "").strip() or "live"
        )
        self._validate_postgres_identifier(schema_name)
        return schema_name

    def _postgres_execution_schema_name(self) -> str:
        explicit_schema = self._postgres_schema_name()
        if explicit_schema:
            return explicit_schema
        runtime_environment = str(
            getattr(self.config, "centaur_environment", "") or ""
        ).strip().lower()
        if runtime_environment == "live":
            return self._postgres_live_schema_name()
        return self._postgres_paper_schema_name()

    def _postgres_search_path_schemas(self, *, scope: str) -> list[str]:
        if scope == "core":
            return [self._postgres_core_schema_name()]
        if scope == "execution":
            return [self._postgres_execution_schema_name()]
        return [self._postgres_execution_schema_name()]

    def _validate_postgres_identifier(self, schema_name: str) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema_name):
            raise RuntimeError(f"Invalid PostgreSQL schema name: {schema_name!r}")

    def _postgres_schema_detail(self) -> str:
        execution_schema = self._postgres_execution_schema_name()
        core_schema = self._postgres_core_schema_name()
        if execution_schema == core_schema:
            return f":schema={execution_schema}"
        return f":execution_schema={execution_schema}:core_schema={core_schema}"

    def _row_to_summary(self, row: dict[str, Any]) -> ApiUsageSummary:
        usage_date = row["usage_date"]
        if hasattr(usage_date, "isoformat"):
            usage_date = usage_date.isoformat()

        return ApiUsageSummary(
            usage_date=str(usage_date),
            source=row["source"],
            request_count=int(row["request_count"]),
            success_count=int(row["success_count"]),
            error_count=int(row["error_count"]),
            input_units=int(row["input_units"]),
            output_units=int(row["output_units"]),
            estimated_cost_usd=float(row["estimated_cost_usd"]),
        )

    def _last_error_message(self, report: TickReport) -> str | None:
        for profile in reversed(report.step_profiles):
            if profile.error:
                return profile.error
        return None

    def _serialize_step_profiles(self, report: TickReport) -> list[dict[str, Any]]:
        serialized: list[dict[str, Any]] = []
        for profile in report.step_profiles:
            serialized.append(
                {
                    "name": profile.name,
                    "status": profile.status,
                    "started_at": profile.started_at.isoformat(),
                    "ended_at": profile.ended_at.isoformat(),
                    "duration_seconds": profile.duration_seconds,
                    "details": profile.details,
                    "error": profile.error,
                }
            )
        return serialized

    def _to_json(self, value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=self._json_default)

    def _stable_json_hash(self, value: Any) -> str:
        return hashlib.sha256(self._to_json(value).encode("utf-8")).hexdigest()

    def _from_json(self, value: Any, *, default: Any) -> Any:
        if value in (None, ""):
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(str(value))
        except (TypeError, ValueError, json.JSONDecodeError):
            return default

    def _json_default(self, value: Any) -> Any:
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Path):
            return str(value)
        raise TypeError(f"Value of type {type(value).__name__} is not JSON serializable")

    def _to_float(self, value: Any) -> float | None:
        if value in (None, ""):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _convert_to_gbp(
        self,
        value: float | None,
        *,
        quote_currency: str,
        usd_to_gbp: float | None,
    ) -> float | None:
        if value is None:
            return None
        normalized_currency = quote_currency.upper()
        if normalized_currency == "GBP":
            return round(value, 8)
        if normalized_currency == "GBX":
            return round(value / 100.0, 8)
        if normalized_currency != "USD":
            return None
        if usd_to_gbp is None:
            return None
        return round(value * usd_to_gbp, 8)

    def _normalize_db_datetime_value(self, value: Any) -> datetime | None:
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(str(value))

    def _normalize_usage_date_key(self, value: Any) -> str:
        if value in (None, ""):
            return ""
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        raw = str(value)
        if "T" in raw or " " in raw:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
        return raw

    def _preferred_historical_timeframes(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> tuple[str, ...]:
        window_minutes = max(
            1,
            int((end_at - start_at).total_seconds() // 60),
        )
        if window_minutes <= 180:
            return ("1Min", "1Hour", "1Day")
        if window_minutes <= (60 * 24 * 7):
            return ("1Hour", "1Day", "1Min")
        return ("1Day", "1Hour", "1Min")

    def _order_status_is_open(self, status: str) -> bool:
        return status in {
            "new",
            "accepted",
            "pending_new",
            "accepted_for_bidding",
            "partially_filled",
            "held",
            "pending_replace",
            "pending_cancel",
        }

    def _ensure_sqlite_columns(
        self,
        connection: sqlite3.Connection,
        *,
        table_name: str,
        columns: dict[str, str],
    ) -> None:
        existing = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for column_name, definition in columns.items():
            if column_name not in existing:
                connection.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}"
                )


def _isoformat_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
