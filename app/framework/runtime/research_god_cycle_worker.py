from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Sequence

from app.framework.reporting.research_god_cycle import ResearchGodCycleRunner
from app.framework.runtime.settings import load_runtime_config


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the automatic research-only God Cycle outside the heartbeat tick."
    )
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--max-runtime-minutes", type=int, default=30)
    parser.add_argument("--idea-batch-size", type=int, default=5)
    parser.add_argument("--max-generated-ideas", type=int, default=25)
    parser.add_argument("--lock-path", type=str, default="")
    parser.add_argument("--no-notify", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    lock_path = Path(args.lock_path) if args.lock_path else None
    try:
        config = load_runtime_config()
        runner = ResearchGodCycleRunner(config=config)
        report = runner.run(
            max_steps=max(1, int(args.max_steps)),
            max_runtime_minutes=max(1, int(args.max_runtime_minutes)),
            dry_run=False,
            no_notify=bool(args.no_notify),
            notify_test=False,
            automatic=True,
            persist_final_checkpoint=False,
            idea_batch_size=max(1, int(args.idea_batch_size)),
            max_generated_ideas=max(1, int(args.max_generated_ideas)),
        )
        print(
            json.dumps(
                {
                    "status": "completed",
                    "completed_at": datetime.now().astimezone().isoformat(),
                    "research_god_cycle_status": report.get("research_god_cycle_status", ""),
                    "final_verdict": report.get("final_verdict", ""),
                    "stop_reason": report.get("stop_reason", ""),
                    "report_artifact_path": report.get("report_artifact_path", ""),
                    "safety_statement": report.get("safety_statement", ""),
                },
                sort_keys=True,
                default=str,
            ),
            flush=True,
        )
        return 0
    except Exception as exc:  # pragma: no cover - process boundary
        print(
            json.dumps(
                {
                    "status": "error",
                    "errored_at": datetime.now().astimezone().isoformat(),
                    "error": f"{type(exc).__name__}: {exc}",
                    "safety_statement": (
                        "Research-only God Cycle worker failed; paper/live gates remain unchanged."
                    ),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        return 1
    finally:
        if lock_path is not None:
            lock_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
