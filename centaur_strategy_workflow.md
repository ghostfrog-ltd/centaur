# Centaur Strategy Workflow — Command-Aware Version

---

# Required first step when opening a new GPT chat window

Before asking GPT/ChatGPT for Centaur advice in a new chat window, generate and paste/upload the current Centaur AI context report.

## Command exists

Run this from the Centaur project root:

```bash
centaur --centaur-ai-context
```

This produces the latest AI context files, normally under:

```text
storage/reports/ai_context/centaur-ai-context-latest.md
storage/reports/ai_context/centaur-ai-context-latest.json
```

## Why this is required

GPT should not guess what Centaur currently knows, what candidate is enabled, what paper/live settings are active, or what the latest blocker is.

The context report is the source of truth for a new chat window. It should include things like:

```text
current paper candidate
exact enabled variant
paper/live state
manual approval state
runtime config
promotion gates
current blockers
latest reports
available commands
trade rule diagnostics
paper/runtime contract state
```

## Rule for new chats

```text
No Centaur AI context = low confidence advice.
Centaur AI context first = grounded advice.
```

When starting a new GPT window, paste or upload the latest `centaur-ai-context-latest.md` or `centaur-ai-context-latest.json` before asking for decisions, Codex prompts, paper/live approval advice, or research direction.

---

This document describes the practical Centaur workflow for taking a strategy/profile from research through mutation, replay, slot-profit testing, runtime validation, manual paper approval, and monitoring.

It intentionally separates:

- **Commands that exist now**
- **Steps that are operator rules only**
- **Steps where no dedicated command exists yet**

Do not invent commands. If a step has no command, this document says so.

---

## Current milestone candidate

The first exact generated paper candidate is:

```text
strategy_id = mean_reversion.snapback
profile_id = snapback_generated_equity_6ac8a2d355
timeframe = 1Hour
variant_id = mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655
```

Current confirmed state from the decision report:

```text
paper_candidate_status=approved
paper_trading_allowed=yes
enabled_exact_variant_id=mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655
paper_runtime_uses_candidate_contract=yes
live_trading_allowed=no
next_required_operator_action=monitor_exact_paper_candidate
```

---

## Short workflow

```text
Pick profile
→ research profile
→ identify near miss
→ branch/mutate supported params
→ pass promotion gates
→ operationally freeze exact variant
→ replay wider history
→ slot-profit replay
→ runtime-faithful replay
→ readiness report
→ exact manual paper approval
→ monitor paper
```

---

# 1. Check current state

## Command exists

Use this to see the current paper candidate / exact variant state:

```bash
centaur --paper-candidate-decision-report
```

Use this to see all promotion rows:

```bash
centaur --promotion-status
```

Use this to see broader current system state:

```bash
centaur --status
```

## What to look for

```text
paper_trading_allowed=yes/no
current_paper_candidate=
enabled_exact_variant_id=
paper_runtime_uses_candidate_contract=yes/no
live_trading_allowed=no
paper_orders_placed=
live_orders_placed=0
```

---

# 2. Pick a starting strategy/profile

## Dedicated command?

No dedicated “pick profile” command exists. This is an operator decision.

You choose:

```text
strategy_id
profile_id
timeframe
```

Example starting profile:

```text
strategy_id = mean_reversion.snapback
profile_id = snapback
timeframe = 1Hour
```

This is only the starting idea. It is not a candidate yet.

## Helpful command

To inspect the portfolio/research planner:

```bash
centaur --strategy-portfolio-research-planner
```

---

# 3. Run normal variant research

## Command exists

```bash
centaur --variant-research-cycle \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback \
  --timeframe 1Hour
```

## Purpose

This researches a strategy/profile/timeframe and evaluates variants.

It should output evidence such as:

```text
sample_size
net_return_after_costs
win_rate
max_drawdown
promotion_gate_passed
failed_promotion_gate_reasons
next_variants_selected_or_created
```

## Important

At this stage, no paper/live approval should happen automatically.

---

# 4. Identify a near miss

## Dedicated command?

No dedicated “make near miss” command is normally run by the operator.

Near-miss classification happens inside the research/planner flow.

## Helpful commands

Check the research status:

```bash
centaur --research-status
```

Check portfolio planner output:

```bash
centaur --strategy-portfolio-research-planner
```

Check decision report:

```bash
centaur --paper-candidate-decision-report
```

## What near miss means

A near miss is:

```text
not good enough to paper trade
but good enough to research further
```

Example:

```text
passes sample size
passes net return
fails win rate or drawdown
```

---

# 5. Inspect supported params before mutating

## Command exists

```bash
centaur --research-profile-branch-param-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour
```

Alternative supported mode:

```bash
centaur --research-profile-branch \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --show-params-only
```

## Purpose

This prevents vibe coding. It tells us which params actually exist and are consumed.

For the first snapback candidate, supported consumed params included:

```text
estimated_round_trip_cost_pct
holding_window_minutes
max_movement_pct
min_discovery_score
min_expected_net_move_pct
min_trade_count
stop_loss_pct
target_multiple
```

## Rule

```text
Only mutate supported params.
Unknown params must be skipped or rejected.
```

---

# 6. Run focused branch research

## Command exists

```bash
centaur --research-profile-branch \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --max-generations 10 \
  --children-per-generation 10 \
  --patience-generations 3 \
  --min-improvement-score 0.005 \
  --max-runtime-minutes 180
```

## Purpose

This starts from a near-miss or promising profile and keeps generating child variants.

It should:

```text
use the best current variant as parent
generate child mutations
replay children
rank children best-first
continue while improvement happens
stop when promotion passes or improvement stalls
```

## Useful options

```text
--max-generations
--children-per-generation
--patience-generations
--min-improvement-score
--min-net-return-improvement
--min-win-rate-improvement
--max-runtime-minutes
--max-symbols
--set-param key=value
--param-json '{"key": value}'
```

Use explicit param overrides only for research-only testing.

---

# 7. Pass promotion gates

## Dedicated command?

Promotion gate checks happen inside research commands and promotion reports.

There is no separate “pass gates” command that forces a candidate to pass.

## Helpful command

```bash
centaur --promotion-evaluate \
  --strategy-id mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355
```

## Typical gates

```text
minimum sample size
minimum net return after costs
minimum win rate
drawdown <= absolute net return
symbol diversity
not too many stop exits
not too many time exits
no missing-history/data coverage blocker
```

## Result

If gates pass, the strategy/profile can move to:

```text
paper_candidate
manual_paper_review
```

---

# 8. Freeze the exact candidate

## Dedicated command?

No dedicated freeze command exists yet.

This is currently an operator/process rule, not a Centaur command.

## What “freeze” means today

Freeze means:

```text
Stop mutating this exact variant.
Stop branch searching it.
Use exact variant_id in all replay/approval commands.
Do not approve broad profile-level paper.
```

For our candidate:

```text
mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655
```

## Existing commands that enforce exactness

The paper decision report shows exact variant state:

```bash
centaur --paper-candidate-decision-report
```

The exact paper approval command requires exact variant id:

```bash
centaur --promotion-approve-paper \
  --strategy-id mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --confirm-promotion-approval
```

## Possible future command

This does **not** currently exist, but would be useful:

```bash
centaur --freeze-candidate ...
```

Do not use that unless Codex implements it.

---

# 9. Replay exact candidate over wider history

## Command exists

Use the candidate slot replay report.

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10
```

## Purpose

This does two things:

```text
1. Replay exact frozen candidate over wider history.
2. Simulate Gary’s 10-slot / $10 account model.
```

## Important

```text
No mutation.
No branch search.
No approval.
No live.
```

---

# 10. Run Gary’s fixed 10-slot model

## Command exists

Same command as step 9:

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10
```

## Report should include

```text
starting_bankroll_usd
ending_bankroll_usd
net_profit_usd
net_profit_pct
trades_taken
signals_skipped_no_free_slot
max_open_slots_used
max_drawdown_usd
monthly_pnl_table
symbol_pnl_table
paper_trading_allowed=no unless already approved separately
live_trading_allowed=no
```

---

# 11. Run compounding slot model

## Command exists if implemented in candidate slot replay report

Use:

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10 \
  --compound-slots \
  --max-compound-slots 100
```

## Purpose

This models Gary’s idea:

```text
start with 10 slots
each extra realised $10 profit unlocks one extra slot
cap at 100 slots
```

## Important

For the first candidate, baseline max open slots used was low, so compounding may not improve much unless the strategy actually needs more slots.

---

# 12. Run slot-count sweep

## Command exists if implemented in candidate slot replay report

Use:

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10 \
  --slot-count-sweep 1,3,5,10,20,50,100
```

## Purpose

This tells us whether more slots would have helped.

Useful output:

```text
slot_count
trades_taken
signals_skipped_no_free_slot
ending_bankroll
net_profit
max_drawdown
slot_utilisation
```

---

# 13. Test report-only stop/profit overrides

## Command exists

Use candidate slot replay report with overrides.

Example:

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10 \
  --stop-loss-pct 0.01 \
  --profit-target-pct 0.0165
```

## Purpose

This is research-only.

It tests what happens if different stop/profit settings are used.

## Rule

```text
Overrides must not persist as approved variant settings.
They are report-only unless a separate research/approval flow explicitly promotes them.
```

---

# 14. Compare candidate replay vs paper runtime

## Command exists

Use candidate slot replay report.

```bash
centaur --candidate-slot-replay-report \
  --base-strategy mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --lookback-years 3 \
  --starting-bankroll 100 \
  --slot-size 10 \
  --max-slots 10
```

## The report should compare three modes

```text
1. candidate_contract_replay
   What the strategy wants to do.

2. current_paper_runtime_replay
   What Centaur generic paper settings would do today.

3. candidate_contract_through_paper_runtime_replay
   Candidate contract through Centaur paper safety path.
```

## Approval rule

Only mode 3 is acceptable approval evidence.

---

# 15. Check readiness before paper approval

## Command exists

```bash
centaur --paper-candidate-decision-report
```

## Required before approval

```text
paper_candidate_status=eligible
enabled_exact_variant_id=<exact variant>
current_paper_candidate=<exact variant>
candidate_exit_contract_loaded=yes
paper_runtime_uses_candidate_contract=yes
paper_approval_readiness=ready_for_manual_paper_approval
paper_trading_allowed=no
live_trading_allowed=no
```

Do not approve if the report is vague, profile-only, or has contract mismatch.

---

# 16. Manually approve exact paper candidate

## Command exists

Use exact variant approval.

```bash
centaur --promotion-approve-paper \
  --strategy-id mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355 \
  --timeframe 1Hour \
  --variant-id mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655 \
  --confirm-promotion-approval
```

## What it should do

```text
approve paper for exact variant only
enable exact variant only
max_paper_notional_usd=10
max_open_trades=10
live_approved=no
no paper orders placed during approval
no live orders placed
```

---

# 17. Confirm paper approval

## Command exists

```bash
centaur --paper-candidate-decision-report
```

Expected:

```text
paper_candidate_status=approved
paper_trading_allowed=yes
enabled_exact_variant_id=<exact variant>
current_paper_candidate=<exact variant>
candidate_exit_contract_loaded=yes
paper_runtime_uses_candidate_contract=yes
live_trading_allowed=no
paper_orders_placed=0 initially
live_orders_placed=0
next_required_operator_action=monitor_exact_paper_candidate
```

Also useful:

```bash
centaur --promotion-status
```

---

# 18. Monitor paper candidate

## Dedicated monitor command?

No dedicated `--monitor-exact-paper-candidate` command exists yet.

Current monitoring is done with reports/status commands.

## Commands that exist

```bash
centaur --paper-candidate-decision-report
```

```bash
centaur --status
```

```bash
centaur --promotion-status
```

If exits happen later, this may also be useful:

```bash
centaur --paper-exit-review
```

## What to monitor

```text
paper orders created
variant_id exactly matches approved variant
notional = $10
max open trades respected
candidate exit contract still used
live_orders_placed=0
P&L
entry reasons
exit reasons
forced exits
```

---

# 19. Do not retune approved paper candidate

## Dedicated command?

No command exists.

This is an operator rule.

Once paper is on:

```text
Do not mutate this exact candidate.
Do not run branch research on it unless intentionally starting a new research line.
Do not change exits.
Do not approve more variants blindly.
```

Use monitoring first.

---

# 20. Reject or rotate candidate

## Commands exist

Reject promotion:

```bash
centaur --promotion-reject \
  --strategy-id mean_reversion.snapback \
  --profile-id snapback_generated_equity_6ac8a2d355
```

Paper/live status:

```bash
centaur --promotion-status
```

Decision report:

```bash
centaur --paper-candidate-decision-report
```

## Note

If exact variant support is required for rejection/rotation, confirm command syntax before running.

---

# 21. Broad research cycle / God cycle

## Command exists

Use when we are done with this candidate and want broader research again.

```bash
centaur --research-god-cycle \
  --max-steps 100 \
  --max-runtime-minutes 120
```

Use no-notify if wanted:

```bash
centaur --research-god-cycle \
  --max-steps 100 \
  --max-runtime-minutes 120 \
  --no-notify
```

## Important

Do not use broad research to keep mutating an already-approved paper candidate unless intentionally starting a new branch.

---

# Current known command list used in this workflow

```text
--status
--promotion-status
--promotion-evaluate
--promotion-approve-paper
--promotion-reject
--paper-candidate-decision-report
--paper-exit-review
--strategy-portfolio-research-planner
--research-status
--variant-research-cycle
--research-profile-branch
--research-profile-branch-param-report
--candidate-slot-replay-report
--research-god-cycle
```

---

# Commands mentioned as not currently existing

These are useful ideas, but should not be run unless implemented later:

```text
--freeze-candidate
--monitor-exact-paper-candidate
```

---

# Final rule

```text
Do not approve broad profiles.
Do not trust replay unless runtime-faithful validation exists.
Do not let generic paper defaults override candidate exit contract.
Do not enable live.
Do approve only exact variants after readiness proves the contract matches.
```
