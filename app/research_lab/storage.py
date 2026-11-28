"""Research Lab persistence in PostgreSQL schema `research_lab` (research-only).

Tables are small and bounded: one row per run, one row per *kept* rule
(survivors, lockbox results and the top near-misses of each run, keyed by
rule fingerprint), and one trial-count row per run/universe used for the
multiple-testing bar. Individual trial results are not stored.

The schema is created by the lab itself (never by the heartbeat bootstrap), so
lab DDL can never take locks on trading tables.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

SCHEMA_SQL = (
    "CREATE SCHEMA IF NOT EXISTS research_lab",
    """
    CREATE TABLE IF NOT EXISTS research_lab.runs (
        run_id TEXT PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL,
        finished_at TIMESTAMPTZ,
        status TEXT NOT NULL DEFAULT 'running',
        trials INTEGER NOT NULL DEFAULT 0,
        survivors INTEGER NOT NULL DEFAULT 0,
        lockbox_tested INTEGER NOT NULL DEFAULT 0,
        summary_json JSONB NOT NULL DEFAULT '{}'::jsonb
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_research_lab_runs_started ON research_lab.runs (started_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS research_lab.candidates (
        fingerprint TEXT PRIMARY KEY,
        universe TEXT NOT NULL,
        rule_json JSONB NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        status_reasons_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        first_run_id TEXT NOT NULL,
        last_run_id TEXT NOT NULL,
        search_metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        search_trials_bar INTEGER NOT NULL DEFAULT 0,
        lockbox_start TIMESTAMPTZ,
        lockbox_end TIMESTAMPTZ,
        lockbox_tested_at TIMESTAMPTZ,
        lockbox_metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        forward_metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_research_lab_candidates_status ON research_lab.candidates (status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_research_lab_candidates_lockbox ON research_lab.candidates (universe, lockbox_tested_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS research_lab.trials (
        run_id TEXT NOT NULL,
        universe TEXT NOT NULL,
        trials INTEGER NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (run_id, universe)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_research_lab_trials_universe ON research_lab.trials (universe, recorded_at DESC)",
)

NEAR_MISS_STATUS = "near_miss"
# Statuses that record a lockbox test; such rules are never re-tested.
LOCKBOX_STATUSES = ("lockbox_failed", "shadow_candidate", "forward_failed", "ready_for_review")


class ResearchLabStore:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def ensure_schema(self) -> None:
        with self.connection.cursor() as cursor:
            for statement in SCHEMA_SQL:
                cursor.execute(statement)
        self.connection.commit()

    def start_run(self, run_id: str, started_at: datetime) -> None:
        self._execute(
            "INSERT INTO research_lab.runs (run_id, started_at, status) VALUES (%s, %s, 'running')",
            (run_id, started_at),
        )

    def finish_run(self, run_id: str, *, finished_at: datetime, status: str, trials: int,
                   survivors: int, lockbox_tested: int, summary: dict[str, Any]) -> None:
        self._execute(
            """UPDATE research_lab.runs SET finished_at=%s, status=%s, trials=%s, survivors=%s,
               lockbox_tested=%s, summary_json=%s WHERE run_id=%s""",
            (finished_at, status, trials, survivors, lockbox_tested, json.dumps(summary, default=str), run_id),
        )

    def record_trials(self, run_id: str, universe: str, trials: int, recorded_at: datetime) -> None:
        self._execute(
            """INSERT INTO research_lab.trials (run_id, universe, trials, recorded_at) VALUES (%s,%s,%s,%s)
               ON CONFLICT (run_id, universe) DO UPDATE SET trials=EXCLUDED.trials, recorded_at=EXCLUDED.recorded_at""",
            (run_id, universe, trials, recorded_at),
        )

    def recent_trials(self, universe: str, *, since: datetime) -> int:
        row = self._fetchone(
            "SELECT COALESCE(SUM(trials), 0) FROM research_lab.trials WHERE universe=%s AND recorded_at >= %s",
            (universe, since),
        )
        return int(row[0] if row else 0)

    def lockbox_tests_since(self, universe: str, *, since: datetime) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) FROM research_lab.candidates WHERE universe=%s AND lockbox_tested_at >= %s",
            (universe, since),
        )
        return int(row[0] if row else 0)

    def get_candidate(self, fingerprint: str) -> dict[str, Any] | None:
        rows = self._fetchall("SELECT * FROM research_lab.candidates WHERE fingerprint=%s", (fingerprint,))
        return rows[0] if rows else None

    def upsert_candidate(self, row: dict[str, Any]) -> None:
        """Insert or update a kept rule. Lockbox fields are never overwritten once set."""

        self._execute(
            """
            INSERT INTO research_lab.candidates (
                fingerprint, universe, rule_json, description, status, status_reasons_json,
                first_run_id, last_run_id, search_metrics_json, search_trials_bar,
                lockbox_start, lockbox_end, lockbox_tested_at, lockbox_metrics_json,
                forward_metrics_json, updated_at)
            VALUES (%(fingerprint)s, %(universe)s, %(rule_json)s, %(description)s, %(status)s,
                    %(status_reasons_json)s, %(run_id)s, %(run_id)s, %(search_metrics_json)s,
                    %(search_trials_bar)s, %(lockbox_start)s, %(lockbox_end)s, %(lockbox_tested_at)s,
                    %(lockbox_metrics_json)s, %(forward_metrics_json)s, %(updated_at)s)
            ON CONFLICT (fingerprint) DO UPDATE SET
                status = EXCLUDED.status,
                status_reasons_json = EXCLUDED.status_reasons_json,
                last_run_id = EXCLUDED.last_run_id,
                search_metrics_json = EXCLUDED.search_metrics_json,
                search_trials_bar = EXCLUDED.search_trials_bar,
                lockbox_start = COALESCE(research_lab.candidates.lockbox_start, EXCLUDED.lockbox_start),
                lockbox_end = COALESCE(research_lab.candidates.lockbox_end, EXCLUDED.lockbox_end),
                lockbox_tested_at = COALESCE(research_lab.candidates.lockbox_tested_at, EXCLUDED.lockbox_tested_at),
                lockbox_metrics_json = CASE WHEN research_lab.candidates.lockbox_tested_at IS NULL
                    THEN EXCLUDED.lockbox_metrics_json ELSE research_lab.candidates.lockbox_metrics_json END,
                forward_metrics_json = EXCLUDED.forward_metrics_json,
                updated_at = EXCLUDED.updated_at
            """,
            {
                **row,
                "rule_json": json.dumps(row["rule_json"]),
                "status_reasons_json": json.dumps(row.get("status_reasons_json", [])),
                "search_metrics_json": json.dumps(row.get("search_metrics_json", {}), default=str),
                "lockbox_metrics_json": json.dumps(row.get("lockbox_metrics_json", {}), default=str),
                "forward_metrics_json": json.dumps(row.get("forward_metrics_json", {}), default=str),
                "lockbox_start": row.get("lockbox_start"),
                "lockbox_end": row.get("lockbox_end"),
                "lockbox_tested_at": row.get("lockbox_tested_at"),
            },
        )

    def prune_near_misses(self, keep_per_universe: int = 20) -> None:
        """Bound the table: keep only the newest near-misses per universe."""

        self._execute(
            """
            DELETE FROM research_lab.candidates c USING (
                SELECT fingerprint, ROW_NUMBER() OVER (PARTITION BY universe ORDER BY updated_at DESC) AS rn
                FROM research_lab.candidates WHERE status = %s
            ) ranked
            WHERE c.fingerprint = ranked.fingerprint AND ranked.rn > %s
            """,
            (NEAR_MISS_STATUS, keep_per_universe),
        )

    def lockbox_candidates(self) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM research_lab.candidates WHERE status = ANY(%s) ORDER BY lockbox_tested_at DESC LIMIT 200",
            (list(LOCKBOX_STATUSES),),
        )

    def update_forward(self, fingerprint: str, *, status: str, forward_metrics: dict[str, Any], updated_at: datetime) -> None:
        self._execute(
            "UPDATE research_lab.candidates SET status=%s, forward_metrics_json=%s, updated_at=%s WHERE fingerprint=%s",
            (status, json.dumps(forward_metrics, default=str), updated_at, fingerprint),
        )

    def latest_run(self) -> dict[str, Any] | None:
        rows = self._fetchall("SELECT * FROM research_lab.runs ORDER BY started_at DESC LIMIT 1", ())
        return rows[0] if rows else None

    def candidates_by_status(self, statuses: list[str], limit: int = 50) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM research_lab.candidates WHERE status = ANY(%s) ORDER BY updated_at DESC LIMIT %s",
            (statuses, limit),
        )

    def mark_stale_runs(self, *, older_than: datetime) -> None:
        self._execute(
            "UPDATE research_lab.runs SET status='abandoned' WHERE status='running' AND started_at < %s",
            (older_than,),
        )

    # -- helpers -----------------------------------------------------------

    def _execute(self, query: str, params: Any) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(query, params)
        self.connection.commit()

    def _fetchone(self, query: str, params: Any):
        with self.connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()

    def _fetchall(self, query: str, params: Any) -> list[dict[str, Any]]:
        with self.connection.cursor() as cursor:
            cursor.execute(query, params)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]


def trailing_window_start(now: datetime, days: int) -> datetime:
    return now - timedelta(days=days)
