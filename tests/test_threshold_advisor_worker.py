from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.framework.engine.threshold_advisor_worker import (
    ThresholdAdvisorWorkerPaths,
    process_threshold_advisor_once,
    request_threshold_advisor_update,
)


class ThresholdAdvisorWorkerTests(unittest.TestCase):
    def test_disabled_worker_does_not_spawn(self) -> None:
        with TemporaryDirectory() as temp_dir:
            paths = ThresholdAdvisorWorkerPaths(root=Path(temp_dir))
            result = request_threshold_advisor_update(
                tick_id="tick-1",
                requested_at=datetime(2026, 6, 4, 12, 0, tzinfo=timezone.utc),
                current_signal_preview=[],
                paths=paths,
                enabled=False,
            )

            self.assertEqual(result["worker_status"], "disabled")
            self.assertFalse(result["worker_started"])
            self.assertEqual(result["trade_authority"], "none")
            self.assertFalse(paths.request_path.exists())

    def test_enabled_worker_writes_request_and_spawns_once(self) -> None:
        with TemporaryDirectory() as temp_dir:
            paths = ThresholdAdvisorWorkerPaths(root=Path(temp_dir))
            fake_process = SimpleNamespace(pid=4242)

            with (
                patch(
                    "app.framework.engine.threshold_advisor_worker.subprocess.Popen",
                    return_value=fake_process,
                ) as popen,
                patch(
                    "app.framework.engine.threshold_advisor_worker._pid_is_running",
                    return_value=True,
                ),
            ):
                first = request_threshold_advisor_update(
                    tick_id="tick-1",
                    requested_at=datetime(2026, 6, 4, 12, 0, tzinfo=timezone.utc),
                    current_signal_preview=[{"symbol": "AAPL"}],
                    paths=paths,
                    enabled=True,
                )
                second = request_threshold_advisor_update(
                    tick_id="tick-2",
                    requested_at=datetime(2026, 6, 4, 12, 0, 30, tzinfo=timezone.utc),
                    current_signal_preview=[{"symbol": "MSFT"}],
                    paths=paths,
                    enabled=True,
                )

            self.assertEqual(first["worker_status"], "started")
            self.assertEqual(first["worker_pid"], 4242)
            self.assertEqual(second["worker_status"], "already_running")
            self.assertEqual(second["worker_pid"], 4242)
            self.assertEqual(popen.call_count, 1)
            self.assertTrue(paths.request_path.exists())
            self.assertTrue(paths.worker_lock_path.exists())


    def test_worker_process_skips_schema_bootstrap(self) -> None:
        """The heartbeat bootstrapped the schema; the per-tick advisor must not redo it."""
        ledger_calls: list[dict[str, object]] = []

        def _ledger(**kwargs):
            ledger_calls.append(dict(kwargs))
            return SimpleNamespace()

        class _Advisor:
            def __init__(self, **_kwargs):
                pass

            def effective_threshold(self, **_kwargs):
                return {"applied": False, "effective_threshold": -7.0, "action": "hold"}

        with TemporaryDirectory() as temp_dir:
            paths = ThresholdAdvisorWorkerPaths(root=Path(temp_dir))
            with (
                patch("app.framework.engine.threshold_advisor_worker.UsageLedger", side_effect=_ledger),
                patch("app.framework.engine.threshold_advisor_worker.ThresholdAdvisor", _Advisor),
                patch(
                    "app.framework.engine.threshold_advisor_worker.load_runtime_config",
                    return_value=SimpleNamespace(),
                ),
            ):
                result = process_threshold_advisor_once(
                    paths=paths,
                    now=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
                )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["trade_authority"], "none")
        self.assertEqual(len(ledger_calls), 1)
        self.assertIs(ledger_calls[0].get("skip_schema_bootstrap"), True)

if __name__ == "__main__":
    unittest.main()
