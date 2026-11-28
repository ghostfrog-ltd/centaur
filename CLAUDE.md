# Project Centaur

Auditable trading research and micro paper/live execution system. Capital preservation beats everything.

## Context Rules
- Read only what the task needs: targeted source slices, `rg`, and report output over whole files. Some modules are huge (e.g. `strategy_variant_research.py`).
- `CONSTRAINTS.md`: read before touching execution, risk, live, broker routing, scheduler, storage, or persistence. It is the authority for the execution envelope, brokers, and paper/live gates.
- `docs/RESEARCH_TOOLING.md`: read for research, replay, variant, God Cycle, or paper-candidate report work.
- `docs/DECISION_LOG.md`: only for conflicts or historical intent. Add an entry for any durable decision.
- Keep this file short: edit existing lines rather than appending. Detail belongs in the docs above.

## Prime Directives
1. Preserve capital; optimise risk-adjusted return, not raw profit.
2. Decisions must be auditable, measurable, and data-attributable.
3. The `$50/day` target never widens risk.
4. New evidence needs a report/status/query surface.
5. Safety-critical paths get comments/docstrings explaining gates and audit trails.
6. No silent broker/risk/live behaviour changes; no new paper strategy execution without explicit approval. Stop for human override on any conflict with constraints or logged decisions.

## Current State: paper resumed (2026-11-28)
- Heartbeat running; Alpaca Paper is the only paper lane. No strategy is paper-approved: `snapback_generated_equity_6ac8a2d355/1Hour` was revoked 2026-11-28 after the replay lookahead fix showed no edge (pre-fix replay evidence is optimistic).
- To pause: create `.runtime/control_heartbeat.disabled` (stops launchd/cron ticks, heartbeat starts, `scripts/run_test_monitor.py`).
- Research: God Cycle paused (`RESEARCH_CYCLE_ENABLED=false`); the Research Lab (`--research-lab-run`/`--research-lab-report`, nightly script) is the self-running, lockbox-judged replacement.
- Slack send is still commented out in `SlackWebhookClient.post_message`; `RESEARCH_GOD_CYCLE_ENABLED` / `_NOTIFY_ENABLED` are false locally.

## Architecture
- Python 3.12 in `.venv-mac`; PostgreSQL active store (no silent SQLite fallback); Gemini-only LLM behind adapters.
- Heartbeat: launchd → `main.py --heartbeat-service`, LangGraph graph in `app/heartbeat/` (one folder per step). New orchestration uses typed LangGraph/Pydantic; after node/edge changes run `.venv-mac/bin/python scripts/update_mermaid_visuals.py`.
- Modes `shadow`, `paper`, `live_dry`, `live`. Adapter-first: Alpaca Paper/Live are the only broker lanes; core owns strategy, fitness, risk, exits, evidence, order intents.
- Paper authority = exact enabled row in `strategy_variant_definitions` **and** manual `strategy_promotions.paper_approved`. Research never auto-approves paper or live.
- Web dashboard: PHP in `web/`.

## Working Rules
- Inspect the exact code path before changing behaviour; prefer deterministic logic for risk, execution, fitness, replay.
- Evidence: store mode/env/broker/provider/thresholds; label paper/live/shadow/observe-only and recent/all-time separately; bounded, indexed queries.
- Weak performance: check exits before entries, then fills, then thresholds/allowlists.
- Commit directly to `master`; no Claude attribution in commits.

## Commands
- Tests: `.venv-mac/bin/python -m unittest discover tests` (or `-m unittest tests.test_<name>`)
- `.venv-mac/bin/python main.py --help` lists all CLI flags. Common: `--status`, `--centaur-ai-context`, `--historical-bars-status`, `--paper-candidate-decision-report`, `--paper-execution-decision-report`, `--promotion-status`, `--research-cycle-status`.
