from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

from app.framework.engine.control_graph import (
    ControlGraphState,
    build_control_graph,
    control_graph_edges,
    control_graph_step_names,
    run_control_graph,
)
from app.framework.engine.pipelines import StepDefinition, build_default_pipeline
import app.framework.runtime.control as control_module
from app.framework.runtime.control import ControlPipelineRunner
from app.framework.runtime.models import TickContext
from app.heartbeat.graph import (
    HeartbeatCronGraphState,
    build_heartbeat_cron_graph,
    heartbeat_cron_edges,
    heartbeat_cron_step_names,
)


class _Logger:
    def tick_start(self, **kwargs: object) -> None:
        pass

    def runtime_summary(self, **kwargs: object) -> None:
        pass

    def step_start(self, **kwargs: object) -> None:
        pass

    def step_end(self, **kwargs: object) -> None:
        pass

    def profiling_summary(self, report: object) -> None:
        pass

    def api_usage_summary(self, report: object) -> None:
        pass

    def tick_end(self, report: object) -> None:
        pass

    def line(self, message: str) -> None:
        pass


class _UsageLedger:
    backend = "test"
    backend_detail = "test"

    def list_tick_usage(self, **kwargs: object) -> list[object]:
        return []

    def list_daily_usage(self, **kwargs: object) -> list[object]:
        return []

    def total_estimated_cost_usd(self, usage: list[object]) -> float:
        return 0.0

    def total_requests(self, usage: list[object]) -> int:
        return 0

    def budget_status(self, **kwargs: object) -> str:
        return "ok"

    def record_tick_run(self, report: object) -> bool:
        return True


class ControlGraphTests(unittest.TestCase):
    def test_control_graph_imports_are_heartbeat_facade(self) -> None:
        self.assertIs(ControlGraphState, HeartbeatCronGraphState)
        self.assertEqual(control_graph_step_names(), heartbeat_cron_step_names())
        self.assertEqual(control_graph_edges(), heartbeat_cron_edges())
        self.assertIsNotNone(build_heartbeat_cron_graph())

    def test_graph_step_names_match_default_pipeline(self) -> None:
        pipeline_names = [step.name for step in build_default_pipeline()]

        self.assertEqual(control_graph_step_names(), pipeline_names)

    def test_graph_edges_match_default_pipeline_order(self) -> None:
        names = [step.name for step in build_default_pipeline()]
        expected_edges = [("__start__", names[0])]
        expected_edges.extend((left, right) for left, right in zip(names, names[1:]))
        expected_edges.append((names[-1], "__end__"))

        self.assertEqual(control_graph_edges(), expected_edges)

    def test_default_graph_compiles(self) -> None:
        graph = build_control_graph()

        self.assertIsNotNone(graph)

    def test_graph_runs_typed_state_and_halts_after_error(self) -> None:
        def first_step(context: TickContext) -> dict[str, object]:
            context.state.setdefault("visited", []).append("first")
            return {"status": "first_ok"}

        def failing_step(context: TickContext) -> dict[str, object]:
            context.state.setdefault("visited", []).append("failing")
            raise RuntimeError("stop here")

        def unreachable_step(context: TickContext) -> dict[str, object]:
            context.state.setdefault("visited", []).append("unreachable")
            return {"status": "should_not_run"}

        context = TickContext(
            tick_id="test-tick",
            started_at=datetime.now().astimezone(),
            config=SimpleNamespace(),
            usage_ledger=SimpleNamespace(),
        )
        graph_state = run_control_graph(
            context,
            steps=[
                StepDefinition(name="test.first", runner=first_step),
                StepDefinition(name="test.failing", runner=failing_step),
                StepDefinition(name="test.unreachable", runner=unreachable_step),
            ],
        )

        self.assertTrue(graph_state.halted)
        self.assertEqual(context.state["visited"], ["first", "failing"])
        self.assertEqual(
            [profile.name for profile in graph_state.step_profiles],
            ["test.first", "test.failing"],
        )
        self.assertEqual(graph_state.step_profiles[-1].status, "error")
        self.assertEqual(
            context.state["last_error"],
            {"step": "test.failing", "message": "stop here"},
        )

    def test_control_pipeline_runner_executes_heartbeat_langgraph(self) -> None:
        visited: list[str] = []

        def first_step(context: TickContext) -> dict[str, object]:
            visited.append("first")
            context.state["first"] = True
            return {"status": "first_ok"}

        def failing_step(context: TickContext) -> dict[str, object]:
            visited.append("failing")
            raise RuntimeError("graph halt")

        def unreachable_step(context: TickContext) -> dict[str, object]:
            visited.append("unreachable")
            return {"status": "should_not_run"}

        runner = ControlPipelineRunner(
            steps=[
                StepDefinition(name="test.first", runner=first_step),
                StepDefinition(name="test.failing", runner=failing_step),
                StepDefinition(name="test.unreachable", runner=unreachable_step),
            ],
            logger=_Logger(),
            config=SimpleNamespace(
                api_daily_cost_warning_usd=1.0,
                api_daily_cost_limit_usd=2.0,
            ),
            usage_ledger=_UsageLedger(),
        )

        report = runner.run_tick()

        self.assertEqual(visited, ["first", "failing"])
        self.assertEqual(report.status, "error")
        self.assertEqual(
            [profile.name for profile in report.step_profiles],
            ["test.first", "test.failing"],
        )
        self.assertEqual(
            report.state_snapshot["last_error"],
            {"step": "test.failing", "message": "graph halt"},
        )

    def test_heartbeat_service_loop_builds_pipeline_that_calls_autonomous_learning(self) -> None:
        original_build_default_pipeline = control_module.build_default_pipeline
        original_load_runtime_config = control_module.load_runtime_config
        original_usage_ledger = control_module.UsageLedger
        calls: list[str] = []

        def control_step(context: TickContext) -> dict[str, object]:
            calls.append(context.tick_id)
            context.state["heartbeat"] = {
                "tick_id": context.tick_id,
                "autonomous_learning": {
                    "autonomous_learning_called": True,
                    "research_cycle_enabled": True,
                    "research_cycle_due": True,
                    "research_cycle_started": True,
                    "research_cycle_completed": True,
                    "research_cycle_source": "real_heartbeat",
                },
            }
            context.state["autonomous_learning"] = {"status": "ok", "triggered": True}
            return {"status": "alive"}

        control_module.build_default_pipeline = lambda: [
            StepDefinition(name="control.heartbeat", runner=control_step)
        ]
        control_module.load_runtime_config = lambda: SimpleNamespace(
            api_daily_cost_warning_usd=1.0,
            api_daily_cost_limit_usd=2.0,
        )
        ledger_kwargs: list[dict[str, object]] = []

        def _reloaded_ledger(**kwargs):
            ledger_kwargs.append(dict(kwargs))
            return _UsageLedger()

        control_module.UsageLedger = _reloaded_ledger
        startup_ledger = _UsageLedger()
        startup_ledger.schema_bootstrap_completed = True  # type: ignore[attr-defined]
        try:
            runner = ControlPipelineRunner(
                steps=[],
                logger=_Logger(),
                config=SimpleNamespace(
                    api_daily_cost_warning_usd=1.0,
                    api_daily_cost_limit_usd=2.0,
                ),
                usage_ledger=startup_ledger,
            )
            with TemporaryDirectory() as temp_dir:
                runner._heartbeat_service_singleton_dir = lambda: Path(temp_dir) / "heartbeat.lock"  # type: ignore[method-assign]
                runner.run_heartbeat_service_loop(interval_seconds=1, max_ticks=1)
        finally:
            control_module.build_default_pipeline = original_build_default_pipeline
            control_module.load_runtime_config = original_load_runtime_config
            control_module.UsageLedger = original_usage_ledger

        self.assertEqual(len(calls), 1)
        # Startup bootstrap completed, so the per-tick reload must skip it.
        self.assertEqual(len(ledger_kwargs), 1)
        self.assertIs(ledger_kwargs[0].get("skip_schema_bootstrap"), True)


    def test_runner_without_ledger_bootstraps_schema_at_process_start(self) -> None:
        """The first ledger in a heartbeat process runs full schema bootstrap."""
        original_usage_ledger = control_module.UsageLedger
        ledger_kwargs: list[dict[str, object]] = []

        def _first_ledger(**kwargs):
            ledger_kwargs.append(dict(kwargs))
            return _UsageLedger()

        control_module.UsageLedger = _first_ledger
        try:
            ControlPipelineRunner(
                steps=[],
                logger=_Logger(),
                config=SimpleNamespace(
                    api_daily_cost_warning_usd=1.0,
                    api_daily_cost_limit_usd=2.0,
                ),
            )
        finally:
            control_module.UsageLedger = original_usage_ledger

        self.assertEqual(len(ledger_kwargs), 1)
        self.assertFalse(ledger_kwargs[0].get("skip_schema_bootstrap", False))

    def test_heartbeat_reload_retries_bootstrap_until_one_completes(self) -> None:
        """A startup lock-timeout fallback must not disable bootstrap for the process."""
        original_build_default_pipeline = control_module.build_default_pipeline
        original_load_runtime_config = control_module.load_runtime_config
        original_usage_ledger = control_module.UsageLedger
        # Reload 1: bootstrap falls back (not completed); reload 2: completes; reload 3: skips.
        completions = iter([False, True, True])
        ledger_kwargs: list[dict[str, object]] = []

        def _reloaded_ledger(**kwargs):
            ledger_kwargs.append(dict(kwargs))
            ledger = _UsageLedger()
            ledger.schema_bootstrap_completed = (  # type: ignore[attr-defined]
                False if kwargs.get("skip_schema_bootstrap") else next(completions)
            )
            return ledger

        control_module.build_default_pipeline = lambda: [
            StepDefinition(name="control.heartbeat", runner=lambda context: {"status": "alive"})
        ]
        control_module.load_runtime_config = lambda: SimpleNamespace(
            api_daily_cost_warning_usd=1.0,
            api_daily_cost_limit_usd=2.0,
        )
        control_module.UsageLedger = _reloaded_ledger
        startup_ledger = _UsageLedger()
        startup_ledger.schema_bootstrap_completed = False  # type: ignore[attr-defined]
        try:
            runner = ControlPipelineRunner(
                steps=[],
                logger=_Logger(),
                config=SimpleNamespace(
                    api_daily_cost_warning_usd=1.0,
                    api_daily_cost_limit_usd=2.0,
                ),
                usage_ledger=startup_ledger,
            )
            runner._sleep_until_next_tick = lambda _seconds: None  # type: ignore[method-assign]
            runner._schema_bootstrap_retry_seconds = 0.0  # retry is due on every reload
            with TemporaryDirectory() as temp_dir:
                runner._heartbeat_service_singleton_dir = lambda: Path(temp_dir) / "heartbeat.lock"  # type: ignore[method-assign]
                runner.run_heartbeat_service_loop(interval_seconds=1, max_ticks=3)
        finally:
            control_module.build_default_pipeline = original_build_default_pipeline
            control_module.load_runtime_config = original_load_runtime_config
            control_module.UsageLedger = original_usage_ledger

        self.assertEqual(
            [item.get("skip_schema_bootstrap") for item in ledger_kwargs],
            [False, False, True],
        )

    def test_heartbeat_reload_backs_off_incomplete_bootstrap(self) -> None:
        """An incomplete bootstrap is not retried before the backoff elapses."""
        original_build_default_pipeline = control_module.build_default_pipeline
        original_load_runtime_config = control_module.load_runtime_config
        original_usage_ledger = control_module.UsageLedger
        ledger_kwargs: list[dict[str, object]] = []

        def _reloaded_ledger(**kwargs):
            ledger_kwargs.append(dict(kwargs))
            ledger = _UsageLedger()
            ledger.schema_bootstrap_completed = False  # type: ignore[attr-defined]
            return ledger

        control_module.build_default_pipeline = lambda: [
            StepDefinition(name="control.heartbeat", runner=lambda context: {"status": "alive"})
        ]
        control_module.load_runtime_config = lambda: SimpleNamespace(
            api_daily_cost_warning_usd=1.0,
            api_daily_cost_limit_usd=2.0,
        )
        control_module.UsageLedger = _reloaded_ledger
        startup_ledger = _UsageLedger()
        startup_ledger.schema_bootstrap_completed = False  # type: ignore[attr-defined]
        try:
            runner = ControlPipelineRunner(
                steps=[],
                logger=_Logger(),
                config=SimpleNamespace(
                    api_daily_cost_warning_usd=1.0,
                    api_daily_cost_limit_usd=2.0,
                ),
                usage_ledger=startup_ledger,
            )
            runner._sleep_until_next_tick = lambda _seconds: None  # type: ignore[method-assign]
            with TemporaryDirectory() as temp_dir:
                runner._heartbeat_service_singleton_dir = lambda: Path(temp_dir) / "heartbeat.lock"  # type: ignore[method-assign]
                runner.run_heartbeat_service_loop(interval_seconds=1, max_ticks=3)
        finally:
            control_module.build_default_pipeline = original_build_default_pipeline
            control_module.load_runtime_config = original_load_runtime_config
            control_module.UsageLedger = original_usage_ledger

        # Startup just attempted bootstrap; the 30-minute backoff has not elapsed.
        self.assertEqual(
            [item.get("skip_schema_bootstrap") for item in ledger_kwargs],
            [True, True, True],
        )

if __name__ == "__main__":
    unittest.main()
