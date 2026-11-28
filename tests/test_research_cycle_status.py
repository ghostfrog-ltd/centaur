from __future__ import annotations

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from app.framework.reporting.research_cycle_status import ResearchCycleStatusReport


class _StatusLedger:
    def __init__(self, *, tick_runs: list[dict[str, object]], latest_real_cycle: dict[str, object] | None = None) -> None:
        self._tick_runs = tick_runs
        self._latest_real_cycle = dict(latest_real_cycle or {})

    def latest_real_heartbeat_research_cycle_summary(self) -> dict[str, object]:
        return dict(self._latest_real_cycle)

    def list_recent_tick_runs(self, *, limit: int = 24) -> list[dict[str, object]]:
        _ = limit
        return list(self._tick_runs)


class ResearchCycleStatusReportTests(unittest.TestCase):
    def test_god_cycle_disabled_config_is_reported(self) -> None:
        report = ResearchCycleStatusReport(
            config=SimpleNamespace(
                research_god_cycle_enabled=False,
                database_url="postgres://centaur",
                operations_db_backend_preference="postgres",
            ),
            usage_ledger=_StatusLedger(tick_runs=[]),
        )

        self.assertEqual(report._autonomous_god_cycle_enabled(), "no")
        self.assertEqual(
            report._autonomous_god_cycle_enabled_reason(),
            "research_god_cycle_disabled_by_config",
        )

    def test_render_explains_research_disabled_when_no_real_cycle_exists(self) -> None:
        report = ResearchCycleStatusReport(
            config=object(),
            usage_ledger=_StatusLedger(
                tick_runs=[
                    {
                        "tick_id": "heartbeat-1",
                        "started_at": datetime.now().astimezone(),
                        "state_snapshot_json": {
                            "heartbeat": {
                                "tick_id": "heartbeat-1",
                                "autonomous_learning": {
                                    "autonomous_learning_called": True,
                                    "research_cycle_enabled": False,
                                    "research_cycle_due": False,
                                    "research_cycle_started": False,
                                    "research_cycle_completed": False,
                                    "research_cycle_skipped_reason": "research_disabled",
                                    "research_cycle_source": "real_heartbeat",
                                    "research_cycle_id": "",
                                    "research_decisions_written": 0,
                                    "usable_decisions_count": 0,
                                    "paper_candidates_created": 0,
                                    "paper_removal_candidates_created": 0,
                                    "attention_alerts_resolved": 0,
                                    "attention_alerts_created": 0,
                                },
                            }
                        },
                    }
                ]
            ),
        )

        rendered = report.render()

        self.assertIn("status=not_found", rendered)
        self.assertIn("reason=research_disabled", rendered)
        self.assertIn("autonomous_learning_called=yes", rendered)
        self.assertIn("launchd_program_arguments=", rendered)
        self.assertIn("launchd_heartbeat_command=", rendered)
        self.assertIn("autonomous_learning_worker_command_template=", rendered)
        self.assertIn("safe_autonomous_mode=", rendered)

    def test_render_explains_storage_write_failure_when_cycle_did_not_persist(self) -> None:
        report = ResearchCycleStatusReport(
            config=object(),
            usage_ledger=_StatusLedger(
                tick_runs=[
                    {
                        "tick_id": "heartbeat-2",
                        "started_at": datetime.now().astimezone(),
                        "state_snapshot_json": {
                            "heartbeat": {
                                "tick_id": "heartbeat-2",
                                "autonomous_learning": {
                                    "autonomous_learning_called": True,
                                    "research_cycle_enabled": True,
                                    "research_cycle_due": True,
                                    "research_cycle_started": True,
                                    "research_cycle_completed": True,
                                    "research_cycle_skipped_reason": "storage_write_failed",
                                    "research_cycle_source": "real_heartbeat",
                                    "research_cycle_id": "researchcycle-2",
                                    "research_decisions_written": 3,
                                    "usable_decisions_count": 3,
                                    "paper_candidates_created": 1,
                                    "paper_removal_candidates_created": 0,
                                    "attention_alerts_resolved": 0,
                                    "attention_alerts_created": 0,
                                    "research_cycle_persistence_error": "RuntimeError: insert failed",
                                },
                            }
                        },
                    }
                ]
            ),
        )

        rendered = report.render()

        self.assertIn("reason=storage_write_failed", rendered)
        self.assertIn("research_cycle_persistence_error=RuntimeError: insert failed", rendered)

    def test_render_explains_not_due_yet_when_recent_real_cycle_exists(self) -> None:
        report = ResearchCycleStatusReport(
            config=object(),
            usage_ledger=_StatusLedger(
                tick_runs=[
                    {
                        "tick_id": "heartbeat-4",
                        "started_at": datetime.now().astimezone(),
                        "state_snapshot_json": {
                            "heartbeat": {
                                "tick_id": "heartbeat-4",
                                "autonomous_learning": {
                                    "autonomous_learning_called": True,
                                    "research_cycle_enabled": True,
                                    "research_cycle_enabled_raw_value": "true",
                                    "research_cycle_enabled_env_file_value": "true",
                                    "research_cycle_enabled_value_source": ".env",
                                    "research_cycle_env_path": "/tmp/test.env",
                                    "research_cycle_due": False,
                                    "research_cycle_last_started_at": "2026-06-06T10:39:30+00:00",
                                    "research_cycle_min_interval_minutes": 60,
                                    "research_cycle_started": False,
                                    "research_cycle_completed": False,
                                    "research_cycle_skipped_reason": "not_due_yet",
                                    "research_cycle_source": "real_heartbeat",
                                    "research_cycle_id": "",
                                    "research_decisions_written": 0,
                                    "usable_decisions_count": 0,
                                    "paper_candidates_created": 0,
                                    "paper_removal_candidates_created": 0,
                                    "attention_alerts_resolved": 0,
                                    "attention_alerts_created": 0,
                                },
                            }
                        },
                    }
                ]
            ),
        )

        rendered = report.render()

        self.assertIn("reason=not_due_yet", rendered)
        self.assertIn("research_cycle_due=no", rendered)
        self.assertIn("research_cycle_enabled_value_source=.env", rendered)

    def test_render_shows_async_autonomous_worker_status(self) -> None:
        with TemporaryDirectory() as temp_dir:
            status_path = Path(temp_dir) / "latest_status.json"
            status_path.write_text(
                (
                    '{"worker_status": "completed", "pid": "43210", '
                    '"started_at": "2026-06-14T20:18:56+01:00", '
                    '"completed_at": "2026-06-14T20:27:30+01:00", '
                    '"log_path": "/tmp/autonomous-worker.log", '
                    '"latest_report_path": "/tmp/research-god-cycle.md"}'
                ),
                encoding="utf-8",
            )
            (Path(temp_dir) / "worker.lock.json").write_text(
                '{"command": ["python", "-m", "app.framework.runtime.autonomous_learning_worker"]}',
                encoding="utf-8",
            )
            report = ResearchCycleStatusReport(
                config=SimpleNamespace(autonomous_learning_worker_status_path=str(status_path)),
                usage_ledger=_StatusLedger(
                    tick_runs=[
                        {
                            "tick_id": "heartbeat-god",
                            "started_at": datetime.now().astimezone(),
                            "state_snapshot_json": {
                                "heartbeat": {
                                    "tick_id": "heartbeat-god",
                                    "autonomous_learning": {
                                        "autonomous_learning_called": True,
                                        "research_cycle_enabled": True,
                                        "research_cycle_due": True,
                                        "research_cycle_started": False,
                                        "research_cycle_completed": False,
                                        "research_cycle_skipped_reason": "spawned_as_async_worker",
                                        "research_cycle_source": "real_heartbeat",
                                        "research_cycle_id": "",
                                        "autonomous_learning_async": "yes",
                                        "autonomous_learning_worker_status": "started",
                                        "autonomous_learning_worker_started": True,
                                        "autonomous_learning_worker_pid": "43210",
                                        "autonomous_learning_worker_started_at": "2026-06-14T20:18:56+01:00",
                                        "autonomous_learning_worker_log_path": "/tmp/autonomous-worker.log",
                                        "autonomous_learning_worker_latest_report_path": "",
                                        "autonomous_learning_worker_stale_recovered": "no",
                                        "research_decisions_written": 0,
                                        "usable_decisions_count": 0,
                                        "paper_candidates_created": 0,
                                        "paper_removal_candidates_created": 0,
                                        "attention_alerts_resolved": 0,
                                        "attention_alerts_created": 0,
                                    },
                                },
                            }
                        }
                    ]
                ),
            )

            rendered = report.render()

        self.assertIn("autonomous_learning_async=yes", rendered)
        self.assertIn("autonomous_learning_worker_status=started", rendered)
        self.assertIn("autonomous_learning_worker_started=yes", rendered)
        self.assertIn("autonomous_learning_worker_pid=43210", rendered)
        self.assertIn("autonomous_learning_worker_started_at=2026-06-14T20:18:56+01:00", rendered)
        self.assertIn("latest_async_worker_status=completed", rendered)
        self.assertIn("latest_async_worker_process_status=completed", rendered)
        self.assertIn("latest_async_worker_job_status=completed", rendered)
        self.assertIn("latest_async_worker_report_path=/tmp/research-god-cycle.md", rendered)
        self.assertIn("latest_async_worker_current_step=completed", rendered)
        self.assertIn("latest_async_worker_current_phase=completed", rendered)
        self.assertIn("latest_async_worker_elapsed_seconds=", rendered)
        self.assertIn("latest_async_worker_current_phase_elapsed_seconds=", rendered)
        self.assertIn(
            "latest_async_worker_current_command=python -m app.framework.runtime.autonomous_learning_worker",
            rendered,
        )
        self.assertIn("latest_async_worker_current_action=-", rendered)
        self.assertIn("latest_async_worker_last_progress_at=", rendered)
        self.assertIn("latest_async_worker_last_log_timestamp=-", rendered)
        self.assertIn("latest_async_worker_rows_processed=0", rendered)
        self.assertIn("latest_async_worker_variants_processed=0", rendered)
        self.assertIn("latest_async_worker_profiles_processed=0", rendered)
        self.assertIn("latest_async_worker_whole_worker_runtime_cap=none", rendered)
        self.assertIn("latest_async_worker_basic_research_cycle_budget=none", rendered)
        self.assertIn("latest_async_worker_variant_research_budget=none", rendered)
        self.assertIn("latest_async_worker_god_cycle_budget=", rendered)
        self.assertIn("latest_async_worker_scheduled_research_action_type=", rendered)
        self.assertIn("latest_async_worker_research_god_cycle_max_runtime_minutes=", rendered)

    def test_render_normalizes_blocked_async_worker_before_god_cycle(self) -> None:
        with TemporaryDirectory() as temp_dir:
            status_path = Path(temp_dir) / "latest_status.json"
            status_path.write_text(
                (
                    '{"worker_status": "completed", "status": "blocked", '
                    '"pid": "43210", '
                    '"started_at": "2026-06-14T20:18:56+01:00", '
                    '"completed_at": "2026-06-14T20:27:30+01:00", '
                    '"log_path": "/tmp/autonomous-worker.log", '
                    '"research_cycle_id": "researchcycle-20260614-203759-960813", '
                    '"research_cycle_status": "blocked", '
                    '"research_god_cycle_status": "", '
                    '"latest_report_path": ""}'
                ),
                encoding="utf-8",
            )
            report = ResearchCycleStatusReport(
                config=SimpleNamespace(autonomous_learning_worker_status_path=str(status_path)),
                usage_ledger=_StatusLedger(tick_runs=[]),
            )

            rendered = report.render()

        self.assertIn("latest_async_worker_process_status=completed", rendered)
        self.assertIn("latest_async_worker_job_status=blocked", rendered)
        self.assertIn("latest_async_worker_research_cycle_status=blocked", rendered)
        self.assertIn("latest_async_worker_research_god_cycle_status=not_run", rendered)
        self.assertIn(
            "latest_async_worker_research_god_cycle_not_run_reason=blocked_before_god_cycle",
            rendered,
        )
        self.assertIn("latest_async_worker_report_path=-", rendered)
        self.assertIn("latest_async_worker_report_path_reason=blocked_before_god_cycle", rendered)
        self.assertIn("latest_async_worker_top_blocker=blocked_before_god_cycle", rendered)
        self.assertIn("latest_async_worker_blockers=blocked_before_god_cycle", rendered)

    def test_render_backfills_variant_overlap_and_god_cycle_runtime(self) -> None:
        with TemporaryDirectory() as temp_dir:
            status_path = Path(temp_dir) / "latest_status.json"
            status_path.write_text(
                (
                    '{"worker_status": "completed", "status": "skipped", '
                    '"pid": "43210", '
                    '"started_at": "2026-06-21T23:14:48+01:00", '
                    '"completed_at": "2026-06-21T23:17:48+01:00", '
                    '"log_path": "/tmp/autonomous-worker.log", '
                    '"research_cycle_status": "completed", '
                    '"research_cycle_status_reason": "-", '
                    '"research_cycle_skipped_reason": "variant_research_cycle_already_running", '
                    '"research_god_cycle_status": "not_run", '
                    '"research_god_cycle_max_runtime_minutes": 0, '
                    '"latest_report_path": ""}'
                ),
                encoding="utf-8",
            )
            report = ResearchCycleStatusReport(
                config=SimpleNamespace(
                    autonomous_learning_worker_status_path=str(status_path),
                    research_god_cycle_max_runtime_minutes=0,
                    forced_one_shot_research_max_runtime_seconds=900,
                    database_url="postgres://centaur",
                    operations_db_backend_preference="postgres",
                ),
                usage_ledger=_StatusLedger(tick_runs=[]),
            )

            rendered = report.render()

        self.assertIn(
            "latest_async_worker_scheduled_research_action_type=research_cycle_then_variant_research_overlap_skip",
            rendered,
        )
        self.assertIn("latest_async_worker_scheduled_research_variant_cycle=skipped_overlap", rendered)
        self.assertIn("latest_async_worker_skip_reason=variant_research_cycle_already_running", rendered)
        self.assertIn("latest_async_worker_research_god_cycle_status=not_run", rendered)
        self.assertIn(
            "latest_async_worker_research_god_cycle_not_run_reason=variant_research_cycle_overlap_before_god_cycle",
            rendered,
        )
        self.assertIn("latest_async_worker_research_god_cycle_max_runtime_minutes=15", rendered)
        self.assertIn("latest_async_worker_research_god_cycle_enabled_for_autonomous=yes", rendered)
        self.assertIn(
            "latest_async_worker_research_god_cycle_enabled_reason=enabled_with_default_runtime",
            rendered,
        )

    def test_render_shows_latest_real_cycle_when_present(self) -> None:
        report = ResearchCycleStatusReport(
            config=object(),
            usage_ledger=_StatusLedger(
                tick_runs=[],
                latest_real_cycle={
                    "latest_real_heartbeat_tick_id": "heartbeat-3",
                    "latest_real_research_cycle_id": "researchcycle-3",
                    "source": "real_heartbeat",
                    "latest_real_research_cycle_started_at": "2026-06-06T10:00:00+00:00",
                    "strategy_profiles_evaluated": 5,
                    "historical_windows_selected": 4,
                    "replay_windows_accepted_count": 4,
                    "replay_windows_rejected_count": 2,
                    "latest_valid_replay_window_end": "2026-05-29T09:45:00+00:00",
                    "usable_decisions_count": 2,
                    "paper_candidates_created": 1,
                    "paper_removal_candidates_created": 0,
                    "blockers": ["needs_more_replay_evidence_first"],
                },
            ),
        )

        rendered = report.render()

        self.assertIn("status=ok", rendered)
        self.assertIn("latest_real_cycle_id=researchcycle-3", rendered)
        self.assertIn("latest_real_raw_decisions_count=0", rendered)
        self.assertIn("latest_real_evidence_decisions_count=0", rendered)
        self.assertIn("latest_real_rejected_for_promotion_count=0", rendered)
        self.assertIn("latest_real_promotion_eligible_count=0", rendered)
        self.assertIn("latest_real_paper_candidates_created=1", rendered)
        self.assertIn("research_cycle_source=real_heartbeat", rendered)
        self.assertIn("historical_windows_selected_count=4", rendered)
        self.assertIn("latest_valid_replay_window_end=2026-05-29T09:45:00+00:00", rendered)

    def test_render_labels_real_cycle_decision_counts_by_stage(self) -> None:
        report = ResearchCycleStatusReport(
            config=object(),
            usage_ledger=_StatusLedger(
                tick_runs=[
                    {
                        "tick_id": "researchcycle-4",
                        "started_at": datetime.now().astimezone(),
                        "state_snapshot_json": {
                            "run": {
                                "pipeline": "research_cycle",
                                "source": "real_heartbeat",
                            },
                            "research_cycle": {
                                "historical_windows_selected": 4,
                                "usable_decisions_count": 2,
                                "paper_candidates_created": 1,
                                "paper_removal_candidates_created": 0,
                                "decisions": [
                                    {
                                        "strategy_id": "s1",
                                        "profile_id": "p1",
                                        "recommendation": "paper_sim_candidate",
                                        "proposals_created": 4,
                                        "outcomes_recorded": 3,
                                        "blocker_reasons": [],
                                    },
                                    {
                                        "strategy_id": "s2",
                                        "profile_id": "p2",
                                        "recommendation": "research_only",
                                        "proposals_created": 2,
                                        "outcomes_recorded": 0,
                                        "blocker_reasons": ["insufficient_sample_size"],
                                    },
                                ],
                            },
                        },
                    }
                ],
                latest_real_cycle={
                    "latest_real_heartbeat_tick_id": "heartbeat-4",
                    "latest_real_research_cycle_id": "researchcycle-4",
                    "source": "real_heartbeat",
                    "latest_real_research_cycle_started_at": "2026-06-06T11:00:00+00:00",
                    "strategy_profiles_evaluated": 2,
                    "historical_windows_selected": 4,
                    "replay_windows_accepted_count": 4,
                    "replay_windows_rejected_count": 0,
                    "latest_valid_replay_window_end": "2026-06-05T11:00:00+00:00",
                    "usable_decisions_count": 2,
                    "paper_candidates_created": 1,
                    "paper_removal_candidates_created": 0,
                    "blockers": ["insufficient_sample_size"],
                },
            ),
        )

        rendered = report.render()

        self.assertIn("latest_real_raw_decisions_count=2", rendered)
        self.assertIn("latest_real_evidence_decisions_count=2", rendered)
        self.assertIn("latest_real_rejected_for_promotion_count=1", rendered)
        self.assertIn("latest_real_promotion_eligible_count=1", rendered)
        self.assertIn("latest_real_paper_candidates_created=1", rendered)


if __name__ == "__main__":
    unittest.main()
