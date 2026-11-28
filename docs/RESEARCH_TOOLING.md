# Research Tooling Reference

All commands are `.venv-mac/bin/python main.py <flag>`. Everything here is **research-only**: it never approves paper/live, enables variants for broker trading, or changes broker routes. Exact report fields and wording are pinned by tests in `tests/test_<module>.py`; read those rather than restating them here.

## Research Engine
- `--research-cycle`: replay-only research; persists per-strategy/profile backtest evidence and promotion summaries.
- `--research-autopilot`: runs planner-chosen allowlisted research commands (incl. replay precompute). Parks same-run `deprioritise_until_new_data` candidates and replans; never re-emits a precompute that already ran with weak results.
- `--research-god-cycle [--max-steps N --max-runtime-minutes M --dry-run --no-notify --notify-test --idea-batch-size 5]`: top-level research loop over `ResearchAutopilotRunner`. Reports in `storage/reports/research_god_cycle/`; one final email/Slack summary when configured. Heartbeat handoff gated by `RESEARCH_GOD_CYCLE_ENABLED`.
  - When no viable candidate remains, generates a batch of ideas from templates (crypto research, `momentum.volatility_breakout`, `mean_reversion.snapback`, `liquidity_probe.steady_flow`), preflights them, and persists only executable ones to `strategy_variant_definitions`. Failures persist as `rejected_generated_idea` / `failed_replay_prep` with a reason.
  - Generated replay must use full configured universe and full available history; coverage goes in `raw_json.diagnostics.replay_coverage`. `needs_full_history_replay` is non-terminal.
  - Outcomes: `insufficient_sample` (below `research_min_proposals`), zero-signal, performance-failed, or `near_miss_research_candidate` (`sample_size>=1000`, `net_return_after_costs>=0.10`, `win_rate>=0.50`), which spawns win-rate follow-ons toward the 55% gate.
  - `paper_candidate_found=yes` only from existing paper eligibility gates, never from loop/thin/parked evidence.
  - Must report an orchestration/config blocker (not "no action required") when nothing is found, nothing is scheduled, and the pool isn't exhausted. Child commands inherit the remaining runtime budget.
- `--generated-candidate-replay-coverage-report`: coverage per generated candidate.

## Planner and Variants
- `--strategy-portfolio-research-planner`: picks the next research identity. Active paper experiments (approved + enabled exact variant) are excluded from new research. Near-misses with newer negative evidence become `stale_near_miss`. Parked candidates report `revisit_condition`; e.g. the crypto_pullback `pullback_severity_exclude_1_00_1_10` candidate stays `forward_watch_parked` until `forward_decisions>=20`.
- `--strategy-research-planner --base-strategy <s>`: per-strategy planner.
- `--run-strategy-variant-research --base-strategy <s> [--profile-id --timeframes a,b --days N]`: replay with feature parity and signal funnel. For `crypto_pullback.<regime>` the profile defaults to the regime suffix. Liquidation-wick replay that zeroes at `reclaim_condition` generates a reclaim-relaxation grid before judging the family.
- `--variant-research-cycle`: consumes persisted pending child variants before re-running baselines; reports `runtime_budget_exhausted` leftovers and a rerun hint.
- `--research-profile-branch [--base-variant-id <id> --set-param k=v --param-json ...]`: mutation branch for one strategy/profile/timeframe. Only consumed params may be mutated (others fail closed). For drawdown-only `crypto_pullback` failures, children are exit-policy only (tighter stop, lower target, shorter hold). `--research-profile-branch-param-report` / `--show-params-only` prints resolved params.
- `--persist-momentum-breakout-sweep-rejection --timeframe 15Min --days 365`: parks `momentum.volatility_breakout` 15Min after an all-negative sweep.
- When a variant cycle returns `move_to_another_strategy_profile_timeframe`, autonomous learning parks the identity and runs the next planner-chosen cycle.

## crypto_pullback Analysis (base `crypto_pullback.extreme_drop_reversal_watch`, 1Hour)
- `--strategy-variant-loss-attribution`: losses by symbol, time, pullback size, volume, spread, ATR, exit reason.
- `--strategy-variant-drawdown-regime-attribution --variant-id <id>`: max-drawdown contribution by period, BTC/basket regime, severity, loss clusters; labels exclusions `likely_overfit` or `plausible_regime_filter`.
- `--strategy-variant-pullback-severity-regime-filter-branch --variant-id <id>`: tests post-replay severity filters.
- `--persist-pullback-severity-filtered-research-candidate --profile-id extreme_drop_reversal_watch --variant-id 14996a7d95f1`: persists the disabled research candidate `...:pullback_severity_exclude_1_00_1_10`.
- `--strategy-variant-loss-filter-sweep`, `--strategy-variant-robustness-validation` (time splits, walk-forward, leave-one-out, random baseline).
- `--strategy-variant-forward-validation-watch`: frozen branches vs post-freeze shadow outcomes only; `too_early` until enough decisions.
- Outcome evaluation (`evaluate_shadow_checkpoint`) never uses the entry bar's high/low: only bars starting after `entry_bar_at` (default `proposed_at`) count. Evidence persisted before 2026-11-28 included the signal bar and is optimistic.
- Regimes `downside_reversal_watch`, `downside_continuation_watch` (-0.15% to -1.00%), `extreme_drop_reversal_watch` (< -1.00%) are watch/replay-only and non-executable.

## Paper Candidate Reports
- `--candidate-paper-readiness --strategy-id --profile-id --timeframe --variant-id`: required before manual approval. Frozen snapback 1Hour candidate `7bb2d5e1c655` uses its replay contract (stop 1%, target 1.1%, hold 240m) instead of generic profit capture.
- `--candidate-slot-replay-report`: separates `candidate_contract_replay`, `current_paper_runtime_replay`, and `candidate_contract_through_paper_runtime_replay` (readiness uses the last).
- `--paper-candidate-decision-report`: `paper_trading_allowed=yes` needs exact enabled variant + matching contract + manual approval.
- `--paper-execution-decision-report`: when `paper_orders_placed=0`, shows `no_signal` / skipped / CFO `blocked` / `order_error` / `placed`.
- Exact replay-contract paper exits anchor stop/target sells to planned prices; fills below target are reported as not following plan.

## Autonomous Learning Worker
- Heartbeat detaches due research into `.runtime/autonomous_learning_worker/` (pid/log/status); `already_running` if alive, stale locks recovered. Gated by `RESEARCH_CYCLE_ENABLED`.
- `--research-cycle-status`: worker phase, progress, elapsed time, last log timestamp. `research_god_cycle_max_runtime_minutes=0` in old snapshots means God Cycle wasn't reached.
- `--heartbeat-autonomous-learning-once --force-research-cycle`: run one cycle manually.

## Research Lab (self-running research; replaces the God Cycle, 2026-11-28)
- `--research-lab-run [--max-runtime-minutes 30]`: searches simple long-only rules on `crypto_1h` (merged `BTC/USD` + `BTCUSD` 1Hour bars) and `equity_1h` (regular-session hours resampled from 15Min), judges them, tests survivors once on the held-back lockbox (latest 182 days), and updates forward evidence for lockbox passes. `--research-lab-report [--json]` shows the latest run, seeds (analogues of past strategies), shadow candidates and rules ready for human review.
- Nightly: `scripts/run_research_lab_nightly.sh` tops up bars incrementally then runs the lab (pause with `.runtime/research_lab.disabled`; log `logs/research_lab.log`, covered by `scripts/rotate_logs.sh`).
- Universes: `crypto_1h`, `equity_1h`, plus slow `equity_1d` / `crypto_1d` (judged as excess over buy-and-hold of the same symbol; `equity_1d` is research-only because overnight equity holds conflict with CONSTRAINTS.md). Pick with `--research-lab-universes`.
- Rule ingredients: move over 1/3/6/24 bars, trend vs 200-bar average, volume ratio, RSI band, stop/target/hold, plus context inputs (session slot, weekday, market breadth, daily trend; see the `engine.py` docstring).
- Judge, lockbox and fill rules live in the docstrings of `app/research_lab/judge.py` and `engine.py`; tests in `tests/test_research_lab.py`.
- Statuses: `near_miss`, `seed_rejected`, `search_survivor` (lockbox budget used up), `lockbox_failed`, `shadow_candidate`, `forward_failed`, `ready_for_review`. None grants paper authority.
