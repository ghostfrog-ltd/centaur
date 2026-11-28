"""Routine successful DB connects must not be logged (they were ~99% of stderr)."""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest.mock import patch

from app.framework.storage.usage import UsageLedger


def _emit(**kwargs) -> str:
    ledger = UsageLedger.__new__(UsageLedger)
    ledger.read_only = False
    ledger.skip_schema_bootstrap = True
    ledger.query_timeout_ms = None
    ledger.lock_timeout_ms = None
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        ledger._log_connection_diagnostic(phase="postgres_connect", scope="default", **kwargs)
    return stderr.getvalue()


class DbConnectionDiagnosticQuietTests(unittest.TestCase):
    def test_routine_success_is_silent(self) -> None:
        with patch.dict(os.environ, {"CENTAUR_DB_CONNECTION_DIAGNOSTICS": ""}):
            self.assertEqual(_emit(status="start"), "")
            self.assertEqual(_emit(status="ok", elapsed_ms=12), "")

    def test_failures_and_slow_connects_are_logged(self) -> None:
        with patch.dict(os.environ, {"CENTAUR_DB_CONNECTION_DIAGNOSTICS": ""}):
            self.assertIn("status=failed", _emit(status="failed", elapsed_ms=5, error="boom"))
            self.assertIn("elapsed_ms=1500", _emit(status="ok", elapsed_ms=1500))

    def test_verbose_env_restores_every_line(self) -> None:
        with patch.dict(os.environ, {"CENTAUR_DB_CONNECTION_DIAGNOSTICS": "verbose"}):
            self.assertIn("status=ok", _emit(status="ok", elapsed_ms=3))


if __name__ == "__main__":
    unittest.main()
