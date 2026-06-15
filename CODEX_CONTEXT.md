# Project Centaur — Codex Context

Purpose: compact read-first truth for safe work. Load history only when needed.

## Identity
- Centaur is an auditable trading research and micro paper/live execution system.
- Preserve capital first; optimise risk-adjusted, measurable growth.

## Prime Rules
1. Do not widen risk from the `$50/day` idea.
2. Keep decisions auditable, measurable, and data-attributable.
3. New evidence needs a report/status/query surface.
4. Safety-critical paths need comments/docstrings for gates and audit trails.

## Current Truth
- Architecture direction: LangGraph-first with Pydantic contracts; `ControlPipelineRunner` is migration scaffolding.
- Modes: `shadow`, `paper`, `live_dry`, `live`.
- PostgreSQL is the active operations store; fail closed rather than silently using SQLite when execution is enabled or Postgres is configured.
- `launchd` runs the supervised heartbeat via `.venv-mac`; ticks are sequential and reload `.env` and runtime storage each loop.
- Storage model: shared `core` evidence/fitness plus separate `paper` / `live` execution lanes.

## Execution Envelope
- Paper lanes: `alpaca_paper` and eligible `trading212_paper`.
- Live lane: independent Alpaca Live using `LIVE_*` dials exactly; still blocked unless live activation gates permit it.
- Long-only.
- Paper notional: `$10` unless explicitly approved; Trading 212 paper currently uses `£5`.
- Max orders per tick: `1`. Base slots: `10`.
- Paper daily equity protector: `$10.00`.
- Stale unfilled equity entries: reap after `5` minutes.
- Allowed execution strategies: `mean_reversion.snapback`, `crypto_momentum.trend`, `momentum.volatility_breakout`.
- Projected-gain floors: equities `1.5%`, crypto `2.0%`.
- Buffers: equities `5` bps `DAY`; crypto `25` bps `IOC`.
- Equity no-overnight carry: block final 15-minute entries; flatten in final 5 minutes.
- Live equity entries fail closed below the Alpaca PDT threshold.

## Strategy / Fitness
- Prefer deterministic, auditable logic over opaque AI.
- Shadow learning can be broad; paper/live are money-facing.
- Fast-path candidate split: only selected candidates go through same-tick enrichment and trade evaluation.
- Slow queue is advisory evidence only with `trade_authority=none`.
- Fast tick uses cached adaptive threshold state; heavy GA advice stays off the hot path.
- Crypto suppress threshold is fixed; equity threshold can adapt within paper-only rails.
- Paper/live admission is fitness-only on the fast execution path. Raw score remains ranking/reporting/shadow evidence only.
- Paper execution authority is the persisted exact variant row in `strategy_variant_definitions`: `enabled=1` allows that exact `strategy/profile/timeframe/variant`; `enabled=0` blocks it. No canary or middle stage remains on the active runtime path.
- Broker paper execution still requires a persisted manual promotion record at `paper_approved`; replay/paper-sim evidence may recommend but must not auto-enable broker paper or live trading.
- Runtime paper entry approval now enforces both gates directly: the exact variant must be enabled and the persisted `strategy_promotions.paper_approved` record must exist for that `strategy_id/profile_id`.
- Exact generated paper candidates must pass `main.py --candidate-paper-readiness` before manual approval. For the frozen snapback 1Hour candidate `7bb2d5e1c655`, paper runtime uses the resolved replay contract (`stop_loss_pct=0.01`, `target_multiple=1.1`, `target_pct=0.011`, `holding_window_minutes=240`) and disables the generic `PAPER_EXECUTION_PROFIT_CAPTURE_PCT` / `profit_after_1h_else_1d` override for that exact contract. Any unresolved stop/target/hold or replay-vs-paper mismatch blocks approval.
- `main.py --candidate-slot-replay-report` separates pure strategy quality from runtime configuration by reporting `candidate_contract_replay`, `current_paper_runtime_replay`, and `candidate_contract_through_paper_runtime_replay`. Top-level paper readiness is based on the through-runtime candidate-contract replay passing with broker calls disabled and live disabled; current generic runtime drag remains visible separately.
- `main.py --paper-candidate-decision-report` is exact-variant aware: `paper_trading_allowed=yes` requires the exact enabled variant id plus matching candidate paper contract and manual profile approval. A stale near-miss/planner follow-on must not hide an exact variant already in paper approval flow.
- `main.py --strategy-portfolio-research-planner` treats a strategy/profile/timeframe with manual paper approval and an enabled exact paper variant as an active paper experiment. Active paper experiments remain enabled for paper trading but are excluded from the default next-new-research target, with explicit `active_paper_candidate_excluded_from_research`, `active_paper_candidate`, `next_new_research_candidate`, and `next_new_research_reason` report fields.
- `main.py --research-cycle` now runs replay-only research, persists per-strategy/profile backtest evidence decisions, and updates promotion summaries without approving broker paper or live trading.
- `main.py --run-strategy-variant-research` reports replay feature parity and a signal funnel for strategy/profile/timeframe runs. Missing required replay features are classified separately from `strategy_filters_too_strict`; liquidation-wick replay derives VWAP from stored provider VWAP or deterministic session typical-price/volume VWAP and keeps OHLC wick/reclaim columns through candidate ranking.
- When liquidation-wick replay zeroes at `reclaim_condition`, variant research generates a research-only reclaim-relaxation grid (body threshold, close-price, partial, wick-midpoint, and next-bar reclaim modes), reports the initial-wick distribution, and must not mark the family bad until the follow-on grid has full-history coverage. If those variants still produce zero/thin samples, the template health is `template_too_sparse_or_reclaim_definition_invalid`.
- `main.py --research-autopilot` now parks same-run `deprioritise_until_new_data` candidates, passes those run-scoped parked keys back into the portfolio planner so the same candidate is excluded for the rest of the run, replans for alternatives, and can execute allowlisted research-only runtime-prep commands such as replay dataset precompute steps when the planner surfaces or infers an exact safe command. If a candidate already completed precompute but still has weak post-precompute evidence, autopilot must park that candidate for the run and replan instead of re-emitting the same precompute action; operator-facing summaries now include explicit precompute-command mapping diagnostics.
- `main.py --research-god-cycle` is the reusable top-level safe research engine. It delegates planner-command execution to `ResearchAutopilotRunner`, supports `--max-steps`, `--max-runtime-minutes`, `--dry-run`, `--no-notify`, and `--notify-test`, writes timestamped human reports under `storage/reports/research_god_cycle/`, and sends one final email/Slack summary when configured. It remains research-only and never approves paper/live or changes broker routes.
- God Cycle reports classify `paper_candidate_found=yes` only from existing paper eligibility gates (`PaperCandidateDecisionReport` eligible/current paper candidate identity, or exact `paper_candidate_requires_manual_approval` research status). Loop detection, thin/negative/deprioritised evidence, parked/exhausted identities, and stale audit hints remain no-paper-candidate outcomes.
- When the God Cycle reaches no viable existing paper/research candidate after the current queue is processed, it can trigger the research-only expansion planner, preflight a configurable generated-idea batch (`--idea-batch-size`, default `5`), persist only executable mapped ideas in `strategy_variant_definitions`, and continue into queued generated ideas through the normal allowlisted research-autopilot path. Generated-candidate replay must request full configured-universe/full available-history coverage where safe and persist `raw_json.diagnostics.replay_coverage` with available/tested dates, symbols, rows, windows, outcomes, `full_available_history_used`, and exact no/zero-outcome reasons. `needs_full_history_replay` / `coverage_unproven` is non-terminal and must not exhaust/reject template space, and stale narrow/zero-sample evidence must not make a pending full-history generated candidate ineligible. Nonzero generated replay samples below `research_min_proposals` are persisted as terminal `insufficient_sample` / thin evidence, while zero-signal and performance-failed generated candidates are also classified and persisted; none of those outcomes should stop the God Cycle while executable generated candidates remain and budget is available. Strong full-history generated near-misses (`sample_size>=1000`, `net_return_after_costs>=0.10`, `win_rate>=0.50`) are `near_miss_research_candidate`, not `performance_bad`, stay research-only/paper-off, and should generate win-rate-improvement follow-ons toward the final 55% promotion gate. Active generated templates include crypto research templates plus equity `momentum.volatility_breakout`, `mean_reversion.snapback`, and `liquidity_probe.steady_flow`, all still research-only and preflight-gated. Generated ideas that fail structural preflight or replay prep are persisted as `rejected_generated_idea` / `failed_replay_prep` evidence with an exact failure category/reason and are skipped by later planner selection. Final God Cycle checkpoints now persist email/Slack requested/sent/failed fields and generated-candidate funnel counts.
- Generated-candidate generation caps apply to candidates created in the current run plus currently unresolved eligible generated candidates, not all historical generated definitions. Existing generated definitions that lack full-history coverage are requeued as `needs_full_history_replay`; `near_miss_research_candidate` definitions are eligible generated research inputs that route into `--variant-research-cycle` follow-ons, even when older same-identity history says `rejected_generated_idea`. God Cycle reports include explicit generated-candidate queue buckets for eligible pending, processed this run, deferred this run, blocked this run, already evaluated historical candidates, and duplicate/superseded definitions so counts reconcile to the before-run definition total. Pending generated candidates blocked by planner rank/status reasons such as `research_status_deprioritise` are reported as `pending_but_deferred_due_to_<reason>`, not cleanly eligible, and deferred/deprioritised generated leftovers do not consume generation capacity or pause unrelated new generation. A processed generated candidate marked `failed_replay_prep` or `generated_candidate_still_needs_full_history_replay_after_replay` must not be counted as full-history replayed even if older coverage rows exist; conversely, if a later processed step only carries a display key or baseline variant id, the report must resolve the generated definition id and accept exact `full_available_history_used=yes` coverage rows keyed by `base_strategy_id/profile_id/timeframe`. Reports must keep stop reasons aligned with counters, must not claim performance rejection without current bad-performance rejects, and must flag an orchestration/config blocker instead of "No Gary action required" when no candidate is found, no next-cycle generation is scheduled, capacity is zero, and the strategy pool is not exhausted. Generated template selection rotates across eligible crypto/equity templates, and autopilot child commands inherit the remaining God Cycle runtime budget so timeouts stop as `stopped_because_max_runtime` instead of command failures.
- God Cycle reports now include a Variant Universe Summary for all `strategy_variant_definitions`, separate from the generated-candidate queue. The summary reports total definitions, pending by `created_by`, `needs_full_history_replay`, `queued_for_research`, evaluated/rejected/enabled counts, and a `pending but outside God Cycle scope` bucket. Non-generated pending variants from `strategy_variant_research`, `strategy_portfolio_research_planner`, and `variant_failure_follow_on` must not make the generated queue look runnable; they are labelled with their owning variant-research/replay-repair path, and "no runnable candidates remain" must be qualified as "no runnable generated candidates remain" when outside-scope variants still exist.
- God Cycle template registry reporting is side-effect-free and remains visible even when candidate generation is not triggered or generation errors. A successful generated-candidate replay/full-history attempt counts as progress; if the planner cannot advance afterward, the report must use an explicit generated-queue orchestration stop/deferred reason rather than `stopped_because_no_progress` or "No Gary action required."
- `main.py --research-profile-branch` is the focused research-only mutation branch runner for one `base_strategy/profile/timeframe`. Its ranked output includes accepted CLI args, strategy-aware supported mutation params, skipped unsupported params, active failure focus, mutation strategy, replay scope, precompute diagnostics, drawdown gate gap, best-by-score and closest-to-drawdown-pass candidates, parent/child params, changed params, evaluator-consumption diagnostics, params/decision-set hashes, and signal/proposal/decision counts so identical metrics can be attributed to identical signals rather than replay-cache reuse. `crypto_research.dip_rebound` now reports and mutates the real dip evaluator/profile params (`min_pullback_pct`, `max_pullback_pct`, `min_discovery_score`, `min_trade_count`, `min_volume_gbp`, `max_spread_pct`, stop/target/holding) and excludes `replay_dataset_preparation` precompute pseudo-rows from best-variant ranking. When `max_drawdown_too_high` is the only remaining failure reason, branch mutation can keep both the best-score parent and the closest drawdown-gap parent; global score ranking and promotion gates are unchanged. `main.py --research-profile-branch-param-report` / `--show-params-only` prints the accepted branch CLI args plus actual resolved params, consumers, effects, and safe ranges. Branch mutations and explicit `--set-param` / `--param-json` overrides validate against consumed supported params only; unsupported params fail closed or are reported as skipped. It does not approve paper/live or enable variants.
- The real heartbeat/autonomous-learning path now detaches the whole due research/autonomous-learning job before historical replay starts. When research is due, heartbeat records `autonomous_learning_async=yes`, starts `.runtime/autonomous_learning_worker/` with pid/log/status files, and returns without running `ResearchCycleRunner` inline; if a worker is alive it records `autonomous_learning_worker_status=already_running`, and stale pid locks are marked/recovered. Worker status reporting separates `worker_process_status`, `worker_job_status`, `research_cycle_status`, and normalized `research_god_cycle_status`; missing report paths use `-` with explicit reasons, and blocked research before God Cycle is surfaced as `blocked_before_god_cycle`. The background worker remains research-only, may run historical replay/variant research/God Cycle, and must not approve paper/live or change broker routes.
- When the heartbeat variant research cycle returns `move_to_another_strategy_profile_timeframe`, autonomous learning now persists the exhausted identity plus its failed-promotion evidence, parks it until newer evidence arrives, asks the existing portfolio research planner for the next safe identity, and automatically runs the next bounded replay-only variant cycle instead of waiting for a manual operator command.
- `momentum.volatility_breakout` / `volatility_breakout` / `15Min` can persist a completed all-negative sensitivity sweep via `main.py --persist-momentum-breakout-sweep-rejection`; the persisted sweep marks the identity rejected/parked as research-only evidence so the portfolio planner moves on until newer evidence arrives.
- When `RESEARCH_CYCLE_ENABLED=true`, the supervised heartbeat can trigger the same safe research-cycle autonomously from the control step; this remains replay-only and must not place broker paper or live orders.
- Shadow-only research profiles must stay out of paper/live allowlists unless explicitly approved.
- `crypto_pullback.downside_reversal_watch` is a paper-research/watch-only crypto pullback profile. It emits non-executable `pullback_watch` proposals for diagnostics/evidence and must not be live-approved.
- `crypto_pullback.downside_continuation_watch` is a replay/reporting-only inverse interpretation of moderate downside pullbacks from `-0.15%` to `-1.00%`. It is research-only, stores no broker orders, and must not be promoted to paper/live without explicit approval.
- `crypto_pullback.extreme_drop_reversal_watch` is a replay/reporting-only segmentation for pullbacks worse than `-1.00%` where short-term reversal behavior is reviewed separately. It is research-only and non-executable.
- Replay summaries compare these two crypto pullback regimes explicitly, including low-sample warnings, symbol rankings, and checkpoint recommendations; this surface remains report-only.

## Broker Notes
- Execution adapter lookup resolves `alpaca_paper`, `alpaca_live`, `trading212_paper`, and disabled `trading212_live`.
- IG is scaffold/shadow only.
- Trading 212 Paper is paper equity only; Trading 212 Live remains mutation-disabled.

## Evidence / Reports
- Persist provenance for environment, mode, broker, providers, thresholds, and execution impact.
- Keep queries bounded and indexed.
- Label paper, live, shadow, observe-only, recent, and all-time evidence separately.

## Useful Commands
- Before asking ChatGPT/Codex for Centaur advice, run `.venv-mac/bin/python main.py --centaur-ai-context` and paste `storage/reports/ai_context/centaur-ai-context-latest.md` into the chat.
- `.venv-mac/bin/python -m unittest discover tests`
- `.venv-mac/bin/python main.py --status`
- `.venv-mac/bin/python main.py --heartbeat-autonomous-learning-once --force-research-cycle`
- `.venv-mac/bin/python main.py --research-god-cycle --max-steps 50 --max-runtime-minutes 60`
- `.venv-mac/bin/python main.py --generated-candidate-replay-coverage-report`
- `.venv-mac/bin/python main.py --real-learning-proof --run-fresh`
- `.venv-mac/bin/python main.py --evidence-report`
- `.venv-mac/bin/python main.py --strategy-health --strategy-id <strategy>`
- `.venv-mac/bin/python main.py --strategy-research-planner --base-strategy <strategy>`
- `.venv-mac/bin/python main.py --paper-candidate-decision-report`
- `.venv-mac/bin/python main.py --candidate-paper-readiness --strategy-id <strategy> --profile-id <profile> --timeframe <tf> --variant-id <variant>`
- `.venv-mac/bin/python main.py --variant-research-cycle`
- `.venv-mac/bin/python main.py --proposal-pipeline-diagnostics`
- `.venv-mac/bin/python main.py --persist-momentum-breakout-sweep-rejection --timeframe 15Min --days 365`
- `.venv-mac/bin/python main.py --promotion-status`
- `.venv-mac/bin/python main.py --promotion-evaluate --strategy-id <strategy> --profile-id <profile>`
- `.venv-mac/bin/python main.py --promotion-approve-paper --strategy-id <strategy> --profile-id <profile> --timeframe <tf> --variant-id <exact_variant> --confirm-promotion-approval`
- `.venv-mac/bin/python main.py --promotion-reject --strategy-id <strategy> --profile-id <profile> --reason <text>`
- `.venv-mac/bin/python main.py --historical-bars-status`
- `.venv-mac/bin/python main.py --slow-enrichment-queue-process`
- `.venv-mac/bin/python main.py --slow-enrichment-queue-repair`
- `.venv-mac/bin/python main.py --paper-exit-review --strategy-id <strategy>`
- `.venv-mac/bin/python main.py --holding-window-advice`
- `.venv-mac/bin/python main.py --crypto-health`
- `.venv-mac/bin/python main.py --adapter-inventory`
- `.venv-mac/bin/python main.py --storage-separation-report`

## Work Rules
- Inspect the exact code path before changing behaviour.
- Read `CONSTRAINTS.md` for execution, risk, live, broker, storage, or persistence work.
- If orchestration nodes/edges change, run `.venv-mac/bin/python scripts/update_mermaid_visuals.py`.
- Update compact docs when runtime behaviour changes.
