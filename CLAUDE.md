# Project Centaur

Centaur is an auditable trading research and micro paper/live execution system. Build, harden, test, and explain it without bypassing capital-preservation rules.

## Read Order
1. This file
2. Relevant source files
3. `CONSTRAINTS.md` only for execution, risk, live, broker routing, scheduler, storage, or persistence
4. `docs/RESEARCH_TOOLING.md` when working on research, replay, variant, God Cycle, or paper-candidate reports
5. `docs/DECISION_LOG.md` only for conflicts or historical reasons

Do not load full historical logs for ordinary edits. Stop for human override if a request conflicts with constraints or logged decisions.

## Prime Directives
1. Preserve capital first.
2. Optimise risk-adjusted return, not raw profit.
3. Keep decisions auditable, measurable, and data-attributable.
4. Never use the `$50/day` target to widen risk. It is prioritisation only: increase throughput/expectancy before size.
5. New evidence needs a review/report/status/query surface.
6. Safety-critical paths need comments/docstrings explaining gates and audit trails.

## Current State (paused)
- Runtime paused since 2026-07-30: `.runtime/control_heartbeat.disabled` exists, so cron/launchd wrappers and direct heartbeat CLI starts exit before heartbeat loops, research, broker sync, paper, or live execution.
- `scripts/run_test_monitor.py` also exits early while the pause file exists; local `.env` has Slack/test-monitor alerts disabled.
- Slack webhook delivery is disabled in `SlackWebhookClient.post_message` by commenting out the `request.urlopen(...)` block; restore it when operator Slack messages are approved again.
- `RESEARCH_GOD_CYCLE_ENABLED` and `RESEARCH_GOD_CYCLE_NOTIFY_ENABLED` are false locally. Manual `main.py --research-god-cycle` still works.

## Architecture
- LangGraph-first with Pydantic contracts; `ControlPipelineRunner` / ordered pipeline is migration scaffolding.
- Gemini API only for LLM work, behind adapters.
- PostgreSQL is the active operations store; fail closed rather than silently using SQLite when execution is enabled or Postgres is configured.
- Adapter-first: Alpaca and Trading 212 are lanes, not the product. Core owns strategy, fitness, risk, slots, exits, reports, instruments, evidence, and order intents. Vendors own market data, execution formatting, broker/account state, capabilities, and symbol mapping.
- Modes: `shadow`, `paper`, `live_dry`, `live`.
- `launchd` runs the supervised heartbeat via `.venv-mac`; ticks are sequential and reload `.env` and runtime storage each loop.
- Storage: shared `core` evidence/fitness plus separate `paper` / `live` execution lanes. Keep paper/live config, persistence, evidence, logs, permissions, and runtime state separated.
- `ExecutionRouter` plus the final live guard are required before any live broker mutation.

## Brokers
- Paper lanes: `alpaca_paper` and eligible `trading212_paper` (paper equity only).
- Live lane: independent Alpaca Live using `LIVE_*` dials exactly (not a copy of paper); blocked unless live activation gates permit it.
- `trading212_live` resolves but is mutation-disabled. IG is scaffold/shadow only. Future brokers/providers fail closed until implemented, tested, reported, and explicitly approved.

## Execution Envelope
- Long-only.
- Paper notional: `$10` unless explicitly approved; Trading 212 paper uses `£5`.
- Max orders per tick: `1`. Base slots: `10`.
- Paper daily equity protector: `$10.00`.
- Stale unfilled equity entries: reap after `5` minutes.
- Allowed execution strategies: `mean_reversion.snapback`, `crypto_momentum.trend`, `momentum.volatility_breakout`.
- Projected-gain floors: equities `1.5%`, crypto `2.0%`.
- Buffers: equities `5` bps `DAY`; crypto `25` bps `IOC`.
- Equity no-overnight carry: block final 15-minute entries; flatten in final 5 minutes.
- Live equity entries fail closed below the Alpaca PDT threshold.

## Strategy / Fitness
- Prefer deterministic, auditable logic over opaque AI. Shadow learning can be broad; paper/live are money-facing.
- Fast-path candidate split: only selected candidates get same-tick enrichment and trade evaluation. The slow queue is advisory evidence only (`trade_authority=none`). Heavy GA advice stays off the hot path.
- Crypto suppress threshold is fixed; equity threshold can adapt within paper-only rails.
- Paper/live admission is fitness-only on the fast path. Raw score is ranking/reporting/shadow evidence only.
- Paper execution authority is the exact persisted variant row in `strategy_variant_definitions` (`enabled=1` allows that exact `strategy/profile/timeframe/variant`) **and** a persisted `strategy_promotions.paper_approved` record. No canary/middle stage. Replay/paper-sim evidence may recommend but must never auto-enable broker paper or live.
- Narrow paper-only exception: the exact paper-approved candidate bypasses generic allocation suppression so its signals reach paper proposal creation even when process mode is `live`; all downstream paper gates still apply. Live CFO rejects these as `paper_only_allocation_bypass_not_live_authority`.
- Shadow-only research profiles stay out of paper/live allowlists unless explicitly approved.

## Working Rules
- Inspect the exact code path before changing behaviour. No silent broker/risk/live changes. No new paper strategy execution without explicit approval.
- Before changing paper execution, inspect `risk_cfo_gate()` and `_build_paper_trade_approval()`. Preserve notional, long-only, floors, routing, daily protector, stale reaper, allowlist, no-weekend carry, max-hold red rules, and separate equity/crypto buffers unless explicitly approved.
- New orchestration adds typed LangGraph/Pydantic structure or documents temporary migration bridging. If nodes/edges change, run `.venv-mac/bin/python scripts/update_mermaid_visuals.py`; visuals show node ownership and group by `app/` domain.
- New evidence: define the question; store mode/env/broker/providers/thresholds/execution impact; expose a report; label observe-only/counterfactual data; use bounded, indexed queries.
- Dashboards/status stay honest: label recent, all-time, paper, live, shadow, and observe-only data separately.
- Persistence: consider indexes, retention, bounded queries, and control-loop load.
- Weak performance triage: check exits before entries; compare actual exits with `15m`/`1h`/`1d`/`7d` shadow outcomes; inspect stale/non-marketable exits and fills; only then consider thresholds, discovery knobs, or allowlists.
- When runtime behaviour changes, update this file and canonical docs.

## Useful Commands
- `.venv-mac/bin/python -m unittest discover tests`
- `.venv-mac/bin/python main.py --status`
- `.venv-mac/bin/python main.py --centaur-ai-context` (writes `storage/reports/ai_context/centaur-ai-context-latest.md`)
- `.venv-mac/bin/python main.py --heartbeat-autonomous-learning-once --force-research-cycle`
- `.venv-mac/bin/python main.py --research-god-cycle --max-steps 50 --max-runtime-minutes 60`
- `.venv-mac/bin/python main.py --research-cycle-status`
- `.venv-mac/bin/python main.py --evidence-report`
- `.venv-mac/bin/python main.py --paper-candidate-decision-report`
- `.venv-mac/bin/python main.py --paper-execution-decision-report`
- `.venv-mac/bin/python main.py --candidate-paper-readiness --strategy-id <s> --profile-id <p> --timeframe <tf> --variant-id <v>`
- `.venv-mac/bin/python main.py --promotion-status`
- `.venv-mac/bin/python main.py --promotion-approve-paper --strategy-id <s> --profile-id <p> --timeframe <tf> --variant-id <v> --confirm-promotion-approval`
- `.venv-mac/bin/python main.py --promotion-reject --strategy-id <s> --profile-id <p> --reason <text>`
- `.venv-mac/bin/python main.py --historical-bars-status`
- `.venv-mac/bin/python main.py --backfill-crypto-historical-bars --timeframes 1Hour,15Min --years 3`
- `.venv-mac/bin/python main.py --strategy-health --strategy-id <s>`
- `.venv-mac/bin/python main.py --paper-exit-review --strategy-id <s>`
- `.venv-mac/bin/python main.py --crypto-health`
- `.venv-mac/bin/python main.py --adapter-inventory`
- `.venv-mac/bin/python main.py --storage-separation-report`
