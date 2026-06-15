<?php
declare(strict_types=1);

header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
header('Pragma: no-cache');

require __DIR__ . '/navigation.php';

function replayGuideEscape(string $value): string
{
    return htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

$strategyRows = [
    [
        'strategy' => 'mean_reversion.snapback',
        'profile' => 'snapback',
        'timeframe' => '1Hour',
        'asset' => 'equity',
        'holding' => '60m',
        'status' => 'registry profile',
        'best_for' => 'snapback variant research, exact candidate slot replay',
        'notes' => 'First stop for equity pullback/snapback replay work.',
    ],
    [
        'strategy' => 'mean_reversion.snapback',
        'profile' => 'snapback_generated_equity_6ac8a2d355',
        'timeframe' => '1Hour',
        'asset' => 'equity',
        'holding' => 'variant-defined',
        'status' => 'generated near-miss',
        'best_for' => '3-year exact-variant slot profitability',
        'notes' => 'Frozen candidate: mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655.',
        'variant_id' => 'mean_reversion.snapback:snapback_generated_equity_6ac8a2d355:1Hour:7bb2d5e1c655',
    ],
    [
        'strategy' => 'momentum.volatility_breakout',
        'profile' => 'volatility_breakout',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'holding' => '60m',
        'status' => 'registry profile',
        'best_for' => 'breakout replay funnel, bounded variant research',
        'notes' => 'ATR-scaled stops/targets; use explicit max-symbol and max-variant bounds.',
    ],
    [
        'strategy' => 'liquidity_probe.steady_flow',
        'profile' => 'steady_flow',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'holding' => '15m',
        'status' => 'research-only profile',
        'best_for' => 'flow-quality experiments',
        'notes' => 'Research surface only unless explicit evidence and approval later exist.',
    ],
    [
        'strategy' => 'momentum.balanced',
        'profile' => 'balanced',
        'timeframe' => '1Hour',
        'asset' => 'equity, crypto',
        'holding' => '60m',
        'status' => 'shadow profile',
        'best_for' => 'generic positive-momentum historical replay',
        'notes' => 'Good for broad observation; not a current paper approval shortcut.',
    ],
    [
        'strategy' => 'momentum.strong',
        'profile' => 'strong',
        'timeframe' => '1Day',
        'asset' => 'equity',
        'holding' => '1d',
        'status' => 'shadow profile',
        'best_for' => 'slower equity momentum replay',
        'notes' => 'Use historical replay and summary surfaces before any variant work.',
    ],
    [
        'strategy' => 'crypto_momentum.trend',
        'profile' => 'trend',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => '60m',
        'status' => 'registry profile',
        'best_for' => 'crypto continuation research',
        'notes' => 'Uses crypto-specific movement, volume, spread, stop, and target dials.',
    ],
    [
        'strategy' => 'crypto_research.dip_rebound',
        'profile' => 'dip_rebound',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => '60m',
        'status' => 'research-only profile',
        'best_for' => 'crypto pullback rebound replay',
        'notes' => 'Use bounded generated-candidate and dataset-prep commands.',
    ],
    [
        'strategy' => 'crypto_research.range_breakout',
        'profile' => 'range_breakout',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => '60m',
        'status' => 'research-only profile',
        'best_for' => 'crypto range-breakout variant research',
        'notes' => 'Start with smoke/existing-data-only bounds on exploratory runs.',
    ],
    [
        'strategy' => 'crypto_research.liquidation_wick_reclaim',
        'profile' => 'liquidation_wick_reclaim',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => '120m',
        'status' => 'research-only profile',
        'best_for' => 'wick reclaim replay and relaxation grids',
        'notes' => 'If replay zeroes at reclaim_condition, use the follow-on grid path.',
    ],
    [
        'strategy' => 'crypto_pullback.downside_reversal_watch',
        'profile' => 'downside_reversal_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => '60m',
        'status' => 'watch-only profile',
        'best_for' => 'non-executable pullback diagnostics',
        'notes' => 'Emits observe/watch evidence; it is not a broker-paper profile.',
    ],
    [
        'strategy' => 'crypto_pullback.downside_continuation_watch',
        'profile' => 'downside_continuation_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => 'reporting',
        'status' => 'replay/reporting regime',
        'best_for' => 'inverse pullback regime comparison',
        'notes' => 'Use replay summary/comparison reports rather than paper approval flows.',
    ],
    [
        'strategy' => 'crypto_pullback.extreme_drop_reversal_watch',
        'profile' => 'extreme_drop_reversal_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'holding' => 'reporting',
        'status' => 'replay/reporting regime',
        'best_for' => 'severe drop segment review',
        'notes' => 'Segmented research surface for extreme downside pullbacks.',
    ],
];

$strategyRowsJson = json_encode($strategyRows, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE) ?: '[]';

$modeRows = [
    [
        'mode' => 'Exact candidate slot replay',
        'command' => '--candidate-slot-replay-report',
        'writes' => 'no',
        'use_when' => 'You have a specific variant_id and want 3-year replay, fixed-slot profitability, and runtime-faithful comparison.',
        'guardrail' => 'Requires exact variant_id; prints candidate_contract_replay, current_paper_runtime_replay, and candidate_contract_through_paper_runtime_replay.',
    ],
    [
        'mode' => 'Historical replay dry run',
        'command' => '--replay --dry-run',
        'writes' => 'no',
        'use_when' => 'You want to check timestamps, coverage, blockers, or future-data gaps before writing evidence.',
        'guardrail' => 'No replay proposals, outcomes, fitness snapshots, or replay tick record are persisted.',
    ],
    [
        'mode' => 'Historical replay',
        'command' => '--replay',
        'writes' => 'yes, replay evidence',
        'use_when' => 'You want stored historical bars processed into replay evidence.',
        'guardrail' => 'Still does not approve paper/live; backtest evidence only affects allocation fitness when explicit INCLUDE_BACKTEST_EVIDENCE switches are enabled.',
    ],
    [
        'mode' => 'Variant research cycle',
        'command' => '--variant-research-cycle',
        'writes' => 'yes, research evidence',
        'use_when' => 'You want bounded strategy/profile/timeframe mutation and replay scoring.',
        'guardrail' => 'Use max-symbols, max-variants, max-replay-days, and max-runtime-seconds on exploratory runs.',
    ],
    [
        'mode' => 'Research profile branch',
        'command' => '--research-profile-branch',
        'writes' => 'yes, research evidence',
        'use_when' => 'You want deeper parameter mutations around a known strategy/profile/timeframe.',
        'guardrail' => 'Only supported consumed params are accepted; unsupported params fail closed or are reported skipped.',
    ],
    [
        'mode' => 'Dataset prep',
        'command' => '--prepare-replay-dataset',
        'writes' => 'bounded prep evidence/cache',
        'use_when' => 'A planner says a strategy/profile/timeframe needs replay data prep before the replay can be trusted.',
        'guardrail' => 'Data-prep only; no paper/live orders or promotion changes.',
    ],
];

$parameterGroups = [
    [
        'title' => 'Identity',
        'rows' => [
            ['flag' => '--base-strategy', 'default' => 'from selected row', 'where' => 'candidate, variant, branch, prep', 'meaning' => 'Strategy id or family-specific base strategy to replay.'],
            ['flag' => '--profile-id', 'default' => 'from selected row', 'where' => 'candidate, variant, branch, prep', 'meaning' => 'Profile id under the strategy. Generated profiles must use the exact id from planner output.'],
            ['flag' => '--timeframe', 'default' => 'strategy default', 'where' => 'all replay paths', 'meaning' => 'Stored-bar timeframe such as 15Min, 1Hour, 1Day, or 1Min for generic historical replay.'],
            ['flag' => '--variant-id', 'default' => 'required for candidate slot replay', 'where' => 'candidate slot replay, symbol evidence', 'meaning' => 'Exact variant definition id. Do not guess it; copy it from variant research/planner output.'],
            ['flag' => '--symbol / --symbols', 'default' => 'blank', 'where' => 'symbol-scoped diagnostics/prep', 'meaning' => 'Limit supported diagnostics or prep to one symbol or comma-separated symbols.'],
        ],
    ],
    [
        'title' => 'Replay Window',
        'rows' => [
            ['flag' => '--lookback-years', 'default' => '3', 'where' => 'candidate slot replay', 'meaning' => 'How far back to test the exact candidate slot replay.'],
            ['flag' => '--days', 'default' => 'config default', 'where' => 'historical replay/backfill/status', 'meaning' => 'Simple relative lookback in days.'],
            ['flag' => '--replay-start-at', 'default' => 'blank', 'where' => 'historical replay', 'meaning' => 'ISO/date start for a fixed replay window.'],
            ['flag' => '--replay-end-at', 'default' => 'blank', 'where' => 'historical replay', 'meaning' => 'ISO/date end for a fixed replay window.'],
            ['flag' => '--max-replay-days', 'default' => '0', 'where' => 'variant research', 'meaning' => 'Bound replay-backed research to at most this many days; 0 means configured default.'],
            ['flag' => '--max-replay-timestamps', 'default' => '0', 'where' => 'historical replay', 'meaning' => 'Cap processed timestamps; 0 means all eligible timestamps.'],
        ],
    ],
    [
        'title' => 'Slot Profitability',
        'rows' => [
            ['flag' => '--starting-bankroll', 'default' => '100', 'where' => 'candidate slot replay', 'meaning' => 'Starting bankroll in USD for fixed-slot profitability.'],
            ['flag' => '--slot-size', 'default' => '10', 'where' => 'candidate slot replay', 'meaning' => 'Fixed USD notional per simulated trade slot.'],
            ['flag' => '--max-slots', 'default' => '10', 'where' => 'candidate slot replay', 'meaning' => 'Maximum concurrent fixed slots.'],
            ['flag' => '--slot-count-sweep', 'default' => 'blank', 'where' => 'candidate slot replay', 'meaning' => 'Comma-separated what-if slot counts, for example 3,5,10.'],
            ['flag' => '--compound-slots', 'default' => 'off', 'where' => 'candidate slot replay', 'meaning' => 'Report-only mode that unlocks one extra slot per realised slot-size profit.'],
            ['flag' => '--max-compound-slots', 'default' => '100', 'where' => 'candidate slot replay', 'meaning' => 'Upper cap for report-only compounded slots.'],
        ],
    ],
    [
        'title' => 'Replay Exit Contract',
        'rows' => [
            ['flag' => '--stop-loss-pct', 'default' => 'variant/profile', 'where' => 'candidate slot replay', 'meaning' => 'Report-only decimal stop override, for example 0.01 for 1%.'],
            ['flag' => '--profit-target-pct', 'default' => 'derived from stop x target multiple', 'where' => 'candidate slot replay', 'meaning' => 'Report-only decimal target override.'],
            ['flag' => '--target-multiple', 'default' => 'variant/profile', 'where' => 'candidate slot replay', 'meaning' => 'Target R multiple used when target pct is not supplied.'],
            ['flag' => '--holding-window-minutes', 'default' => 'variant/profile', 'where' => 'candidate slot replay', 'meaning' => 'Report-only holding window override.'],
            ['flag' => 'candidate_contract_replay', 'default' => 'always printed', 'where' => 'candidate slot replay', 'meaning' => 'Uses the frozen candidate stop, target, target multiple, holding window, costs, and slippage with no generic paper runtime override.'],
            ['flag' => 'current_paper_runtime_replay', 'default' => 'always printed', 'where' => 'candidate slot replay', 'meaning' => 'Uses today\'s generic paper runtime settings, including profit capture, managed exits, max hold, max positions, max orders per tick, daily drawdown, and market-close rules.'],
            ['flag' => 'candidate_contract_through_paper_runtime_replay', 'default' => 'always printed', 'where' => 'candidate slot replay', 'meaning' => 'Uses the paper runtime replay path while injecting the exact candidate stop, target, and hold; non-negotiable safety controls still apply.'],
            ['flag' => 'Candidate Execution Contract block', 'default' => 'always printed', 'where' => 'candidate slot replay', 'meaning' => 'Shows replay stop/target/hold, current paper runtime values, runtime drag, and readiness. Paper readiness only clears when the candidate-through-runtime replay is modelled and passes.'],
        ],
    ],
    [
        'title' => 'Research Bounds',
        'rows' => [
            ['flag' => '--max-symbols', 'default' => '0', 'where' => 'variant research and prep', 'meaning' => 'Limit supported research-only commands to at most this many symbols.'],
            ['flag' => '--max-variants', 'default' => '0', 'where' => 'variant research', 'meaning' => 'Limit total variants including baseline.'],
            ['flag' => '--max-runtime-seconds', 'default' => '0', 'where' => 'variant research and prep', 'meaning' => 'Stop supported research-only commands after a bounded runtime.'],
            ['flag' => '--smoke-mode', 'default' => 'off', 'where' => 'variant research', 'meaning' => 'Aggressive quick-pass preset for supported research commands.'],
            ['flag' => '--existing-data-only', 'default' => 'off', 'where' => 'variant research and prep', 'meaning' => 'Use already-stored historical data only.'],
            ['flag' => '--skip-coverage-scan', 'default' => 'off', 'where' => 'variant research', 'meaning' => 'Skip coverage ranking and use the bounded configured symbol list.'],
        ],
    ],
    [
        'title' => 'Branch Mutations',
        'rows' => [
            ['flag' => '--max-generations', 'default' => '50', 'where' => 'research profile branch', 'meaning' => 'Maximum research-only branch generations.'],
            ['flag' => '--children-per-generation', 'default' => '10', 'where' => 'research profile branch', 'meaning' => 'Child mutations generated per branch generation.'],
            ['flag' => '--patience-generations', 'default' => '3', 'where' => 'research profile branch', 'meaning' => 'Stop after this many generations without enough improvement.'],
            ['flag' => '--min-improvement-score', 'default' => '0.01', 'where' => 'research profile branch', 'meaning' => 'Minimum score improvement required to keep branching.'],
            ['flag' => '--min-net-return-improvement', 'default' => '0.0', 'where' => 'research profile branch', 'meaning' => 'Optional minimum net-return improvement.'],
            ['flag' => '--min-win-rate-improvement', 'default' => '0.0', 'where' => 'research profile branch', 'meaning' => 'Optional minimum win-rate improvement.'],
            ['flag' => '--set-param key=value', 'default' => 'repeatable', 'where' => 'research profile branch', 'meaning' => 'Explicit override for one consumed supported parameter.'],
            ['flag' => '--param-json', 'default' => 'blank', 'where' => 'research profile branch', 'meaning' => 'JSON object of supported parameter overrides.'],
            ['flag' => '--show-params-only', 'default' => 'off', 'where' => 'research profile branch', 'meaning' => 'Print accepted args and consumed params without running branch replay.'],
        ],
    ],
];
?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Centaur Replay Guide</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f4f7f5;
      --surface: #ffffff;
      --surface-2: #eef5f1;
      --ink: #172022;
      --muted: #657174;
      --line: #d7e1dc;
      --teal: #0f8b8d;
      --teal-dark: #096669;
      --gold: #b78313;
      --blue: #3867d6;
      --rose: #b64b62;
      --green: #258b57;
      --shadow: 0 16px 40px rgba(18, 31, 32, 0.08);
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      background:
        linear-gradient(180deg, rgba(15, 139, 141, 0.08), rgba(244, 247, 245, 0) 28rem),
        var(--bg);
      color: var(--ink);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }

    button,
    input,
    select,
    textarea {
      font: inherit;
    }

    .shell {
      width: min(1480px, calc(100% - 32px));
      margin: 0 auto;
      padding: 24px 0 38px;
    }

    .topbar {
      display: flex;
      align-items: end;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 18px;
    }

    .eyebrow {
      margin: 0 0 7px;
      color: var(--teal-dark);
      font-size: 12px;
      font-weight: 800;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }

    h1 {
      margin: 0;
      font-size: clamp(28px, 3vw, 42px);
      line-height: 1.04;
      letter-spacing: 0;
    }

    h2 {
      margin: 0;
      font-size: 18px;
      letter-spacing: 0;
    }

    h3 {
      margin: 0 0 10px;
      font-size: 15px;
      letter-spacing: 0;
    }

    .lede {
      max-width: 900px;
      margin: 10px 0 0;
      color: var(--muted);
      font-size: 16px;
      line-height: 1.58;
    }

    .toolbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 10px;
    }

    .button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 40px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
      color: var(--ink);
      cursor: pointer;
      font-weight: 750;
      padding: 0 14px;
      text-decoration: none;
      box-shadow: 0 6px 18px rgba(18, 31, 32, 0.05);
    }

    .button:hover,
    .button:focus-visible {
      border-color: rgba(15, 139, 141, 0.58);
      outline: none;
    }

    .button.primary {
      border-color: var(--teal);
      background: var(--teal);
      color: #ffffff;
    }

    .layout {
      display: grid;
      grid-template-columns: minmax(310px, 0.9fr) minmax(0, 1.35fr);
      gap: 18px;
      align-items: start;
    }

    .panel {
      min-width: 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.94);
      box-shadow: var(--shadow);
      overflow: hidden;
    }

    .panel + .panel,
    .section {
      margin-top: 18px;
    }

    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 18px 18px 14px;
      border-bottom: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.72);
    }

    .panel-body {
      padding: 18px;
    }

    .status-strip {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 18px;
    }

    .metric {
      min-width: 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
      padding: 13px 14px;
      box-shadow: 0 8px 24px rgba(18, 31, 32, 0.06);
    }

    .metric-label {
      display: block;
      color: var(--muted);
      font-size: 11px;
      font-weight: 850;
      text-transform: uppercase;
    }

    .metric-value {
      display: block;
      margin-top: 4px;
      font-size: 17px;
      font-weight: 850;
      overflow-wrap: anywhere;
    }

    .controls {
      min-width: 0;
      display: grid;
      grid-template-columns: repeat(12, 1fr);
      gap: 12px;
    }

    .field {
      min-width: 0;
      display: grid;
      grid-column: span 6;
      gap: 6px;
    }

    .field.full {
      grid-column: 1 / -1;
    }

    .field.third {
      grid-column: span 4;
    }

    .field.quarter {
      grid-column: span 3;
    }

    label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      text-transform: uppercase;
    }

    input,
    select,
    textarea {
      min-width: 0;
      min-height: 40px;
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #ffffff;
      color: var(--ink);
      padding: 9px 10px;
    }

    input[type="checkbox"] {
      width: 16px;
      min-height: 16px;
      accent-color: var(--teal);
    }

    textarea {
      min-height: 104px;
      resize: vertical;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      line-height: 1.42;
    }

    .check-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }

    .check {
      display: flex;
      align-items: center;
      gap: 8px;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #ffffff;
      padding: 8px 10px;
      color: var(--ink);
      font-size: 13px;
      font-weight: 750;
      text-transform: none;
    }

    .command-box {
      display: grid;
      gap: 10px;
    }

    .command-output {
      min-height: 98px;
      margin: 0;
      border: 1px solid #c8d7d0;
      border-radius: 8px;
      background: #111a1c;
      color: #eaf6f3;
      padding: 14px;
      overflow-x: auto;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      font-size: 12px;
      line-height: 1.5;
    }

    .table-scroll {
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
    }

    table {
      width: 100%;
      min-width: 960px;
      border-collapse: collapse;
      background: #ffffff;
    }

    th,
    td {
      padding: 11px 12px;
      border-bottom: 1px solid #e4ece8;
      text-align: left;
      vertical-align: top;
      font-size: 13px;
    }

    th {
      background: #eef5f1;
      color: #314447;
      font-size: 12px;
      font-weight: 850;
      text-transform: uppercase;
      white-space: nowrap;
    }

    tbody tr:last-child td {
      border-bottom: 0;
    }

    .mono,
    code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      font-size: 12px;
    }

    .tag {
      display: inline-flex;
      align-items: center;
      min-height: 26px;
      border-radius: 999px;
      padding: 3px 9px;
      background: var(--surface-2);
      color: var(--teal-dark);
      font-size: 12px;
      font-weight: 850;
      white-space: nowrap;
    }

    .tag.write {
      background: #f9efd8;
      color: #7a5310;
    }

    .tag.block {
      background: #f8e9ec;
      color: #89394b;
    }

    .callout {
      border-left: 4px solid var(--rose);
      border-radius: 8px;
      background: #fff7f8;
      padding: 13px 14px;
      color: #543239;
      line-height: 1.5;
      font-size: 14px;
    }

    .steps {
      display: grid;
      gap: 12px;
    }

    .step {
      display: grid;
      grid-template-columns: 36px minmax(0, 1fr);
      gap: 11px;
      align-items: start;
    }

    .step-number {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 32px;
      height: 32px;
      border-radius: 8px;
      background: var(--teal);
      color: #ffffff;
      font-weight: 850;
    }

    .step strong {
      display: block;
      margin-bottom: 3px;
    }

    .step span {
      color: var(--muted);
      line-height: 1.45;
    }

    .note {
      margin: 0;
      color: var(--muted);
      line-height: 1.55;
      font-size: 14px;
    }

    .param-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }

    .param-group {
      min-width: 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #ffffff;
      padding: 14px;
    }

    .param-list {
      display: grid;
      gap: 9px;
      margin: 0;
    }

    .param-row {
      display: grid;
      grid-template-columns: minmax(130px, 0.56fr) minmax(0, 1fr);
      gap: 10px;
      align-items: start;
      padding-bottom: 9px;
      border-bottom: 1px solid #e7efeb;
    }

    .param-row:last-child {
      padding-bottom: 0;
      border-bottom: 0;
    }

    .param-meta {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.4;
    }

    @media (max-width: 1060px) {
      .layout,
      .status-strip,
      .param-grid {
        grid-template-columns: minmax(0, 1fr);
      }
    }

    @media (max-width: 760px) {
      .shell {
        width: min(calc(100% - 22px), 1480px);
        padding-top: 18px;
      }

      .topbar {
        align-items: stretch;
        flex-direction: column;
      }

      .toolbar {
        justify-content: flex-start;
      }

      .field,
      .field.third,
      .field.quarter {
        grid-column: 1 / -1;
      }

      .check-grid {
        grid-template-columns: 1fr;
      }

      .param-row {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <main class="shell">
    <header class="topbar">
      <div>
        <p class="eyebrow">Replay Operator Surface</p>
        <h1>Replay Guide</h1>
        <p class="lede">Pick a replay path, choose the strategy/profile/timeframe, set the bounds, and copy a command that stays inside Centaur's research lanes unless the command explicitly says it writes replay or research evidence.</p>
      </div>
      <div class="toolbar">
        <a class="button" href="/research-branch-builder.php">Research Builder</a>
        <a class="button" href="/commands.php">All Commands</a>
        <?php centaurRenderNavigation('/replay-guide.php'); ?>
      </div>
    </header>

    <section class="status-strip" aria-label="Replay safety summary">
      <div class="metric">
        <span class="metric-label">Default Bias</span>
        <span class="metric-value">research-only</span>
      </div>
      <div class="metric">
        <span class="metric-label">Paper/Live</span>
        <span class="metric-value">not approved here</span>
      </div>
      <div class="metric">
        <span class="metric-label">Exact Candidate</span>
        <span class="metric-value">variant_id required</span>
      </div>
      <div class="metric">
        <span class="metric-label">Replay Modes</span>
        <span class="metric-value">3 compared</span>
      </div>
    </section>

    <section class="layout">
      <div class="panel">
        <div class="panel-head">
          <h2>Command Builder</h2>
          <span class="tag">local CLI</span>
        </div>
        <div class="panel-body">
          <div class="controls" aria-label="Replay command builder">
            <div class="field full">
              <label for="mode">Replay Path</label>
              <select id="mode">
                <option value="candidate">Exact candidate slot replay</option>
                <option value="historical-dry">Historical replay dry run</option>
                <option value="historical-persist">Historical replay and persist evidence</option>
                <option value="variant">Variant research cycle</option>
                <option value="branch">Research profile branch</option>
                <option value="prep">Prepare replay dataset</option>
              </select>
            </div>
            <div class="field full">
              <label for="strategyRow">Strategy / Profile</label>
              <select id="strategyRow"></select>
            </div>
            <div class="field third">
              <label for="timeframe">Timeframe</label>
              <input id="timeframe" type="text" value="1Hour">
            </div>
            <div class="field third">
              <label for="variantId">Variant ID</label>
              <input id="variantId" type="text" placeholder="exact-variant-id">
            </div>
            <div class="field third">
              <label for="days">Days</label>
              <input id="days" type="number" min="1" step="1" value="5">
            </div>
            <div class="field quarter">
              <label for="lookbackYears">Lookback Years</label>
              <input id="lookbackYears" type="number" min="1" step="1" value="3">
            </div>
            <div class="field quarter">
              <label for="startingBankroll">Starting Bankroll</label>
              <input id="startingBankroll" type="number" min="1" step="1" value="100">
            </div>
            <div class="field quarter">
              <label for="slotSize">Slot Size</label>
              <input id="slotSize" type="number" min="1" step="1" value="10">
            </div>
            <div class="field quarter">
              <label for="maxSlots">Max Slots</label>
              <input id="maxSlots" type="number" min="1" step="1" value="10">
            </div>
            <div class="field quarter">
              <label for="maxCompoundSlots">Max Compound Slots</label>
              <input id="maxCompoundSlots" type="number" min="1" step="1" value="100">
            </div>
            <div class="field third">
              <label for="stopLossPct">Stop Loss Pct</label>
              <input id="stopLossPct" type="text" placeholder="0.01">
            </div>
            <div class="field third">
              <label for="targetMultiple">Target Multiple</label>
              <input id="targetMultiple" type="text" placeholder="1.5">
            </div>
            <div class="field third">
              <label for="profitTargetPct">Profit Target Pct</label>
              <input id="profitTargetPct" type="text" placeholder="0.015">
            </div>
            <div class="field third">
              <label for="holdingWindow">Holding Window Minutes</label>
              <input id="holdingWindow" type="number" min="1" step="1" placeholder="240">
            </div>
            <div class="field third">
              <label for="slotSweep">Slot Count Sweep</label>
              <input id="slotSweep" type="text" placeholder="3,5,10">
            </div>
            <div class="field third">
              <label for="maxReplayTimestamps">Max Replay Timestamps</label>
              <input id="maxReplayTimestamps" type="number" min="0" step="1" value="500">
            </div>
            <div class="field quarter">
              <label for="maxSymbols">Max Symbols</label>
              <input id="maxSymbols" type="number" min="0" step="1" value="12">
            </div>
            <div class="field quarter">
              <label for="maxVariants">Max Variants</label>
              <input id="maxVariants" type="number" min="0" step="1" value="6">
            </div>
            <div class="field quarter">
              <label for="maxReplayDays">Max Replay Days</label>
              <input id="maxReplayDays" type="number" min="0" step="1" value="90">
            </div>
            <div class="field quarter">
              <label for="maxRuntimeSeconds">Max Runtime Seconds</label>
              <input id="maxRuntimeSeconds" type="number" min="0" step="1" value="600">
            </div>
            <div class="field third">
              <label for="maxGenerations">Max Generations</label>
              <input id="maxGenerations" type="number" min="1" step="1" value="50">
            </div>
            <div class="field third">
              <label for="childrenPerGeneration">Children Per Generation</label>
              <input id="childrenPerGeneration" type="number" min="1" step="1" value="10">
            </div>
            <div class="field third">
              <label for="patienceGenerations">Patience Generations</label>
              <input id="patienceGenerations" type="number" min="1" step="1" value="3">
            </div>
            <div class="field full">
              <label for="setParam">Set Param</label>
              <input id="setParam" type="text" placeholder="stop_loss_pct=0.01">
            </div>
            <div class="field full">
              <label for="paramJson">Param JSON</label>
              <textarea id="paramJson" placeholder='{"holding_window_minutes":240}'></textarea>
            </div>
            <div class="field full">
              <label>Flags</label>
              <div class="check-grid">
                <label class="check"><input id="compoundSlots" type="checkbox"> compound slots</label>
                <label class="check"><input id="jsonOutput" type="checkbox"> JSON output</label>
                <label class="check"><input id="smokeMode" type="checkbox"> smoke mode</label>
                <label class="check"><input id="existingDataOnly" type="checkbox"> existing data only</label>
                <label class="check"><input id="skipCoverageScan" type="checkbox"> skip coverage scan</label>
                <label class="check"><input id="showParamsOnly" type="checkbox"> show params only</label>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div>
        <div class="panel">
          <div class="panel-head">
            <h2>Generated Command</h2>
            <button class="button primary" type="button" id="copyCommand">Copy</button>
          </div>
          <div class="panel-body command-box">
            <pre class="command-output" id="commandOutput"></pre>
            <div class="callout">
              Exact candidate slot replay compares candidate_contract_replay, current_paper_runtime_replay, and candidate_contract_through_paper_runtime_replay. Paper readiness only clears when the through-runtime mode uses the exact candidate stop/target/hold, broker calls stay disabled in replay, live stays disabled, and the model passes.
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            <h2>Recommended Flow</h2>
            <span class="tag">safe order</span>
          </div>
          <div class="panel-body">
            <div class="steps">
              <div class="step">
                <span class="step-number">1</span>
                <div><strong>Check data coverage</strong><span>Use historical coverage or replay dry run before trusting a replay window.</span></div>
              </div>
              <div class="step">
                <span class="step-number">2</span>
                <div><strong>Run bounded research</strong><span>Use smoke, existing-data-only, max-symbols, max-variants, and runtime caps when exploring.</span></div>
              </div>
              <div class="step">
                <span class="step-number">3</span>
                <div><strong>Replay exact candidates</strong><span>Use the exact variant_id with the candidate slot replay report for slot profitability.</span></div>
              </div>
              <div class="step">
                <span class="step-number">4</span>
                <div><strong>Review runtime drag</strong><span>Compare pure candidate quality, today's generic runtime behavior, and candidate-contract-through-runtime behavior before any manual paper approval.</span></div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section class="panel section">
      <div class="panel-head">
        <h2>Replay Paths</h2>
        <span class="tag">what writes?</span>
      </div>
      <div class="panel-body">
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Mode</th>
                <th>Command</th>
                <th>Writes</th>
                <th>Use When</th>
                <th>Guardrail</th>
              </tr>
            </thead>
            <tbody>
              <?php foreach ($modeRows as $row): ?>
                <tr>
                  <td><?= replayGuideEscape((string) $row['mode']) ?></td>
                  <td><code><?= replayGuideEscape((string) $row['command']) ?></code></td>
                  <td><span class="tag <?= $row['writes'] === 'no' ? '' : 'write' ?>"><?= replayGuideEscape((string) $row['writes']) ?></span></td>
                  <td><?= replayGuideEscape((string) $row['use_when']) ?></td>
                  <td><?= replayGuideEscape((string) $row['guardrail']) ?></td>
                </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="panel section">
      <div class="panel-head">
        <h2>Strategies To Replay</h2>
        <span class="tag">registered ids</span>
      </div>
      <div class="panel-body">
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Strategy</th>
                <th>Profile</th>
                <th>Timeframe</th>
                <th>Asset</th>
                <th>Holding</th>
                <th>Status</th>
                <th>Best For</th>
                <th>Notes</th>
              </tr>
            </thead>
            <tbody>
              <?php foreach ($strategyRows as $row): ?>
                <tr>
                  <td class="mono"><?= replayGuideEscape((string) $row['strategy']) ?></td>
                  <td class="mono"><?= replayGuideEscape((string) $row['profile']) ?></td>
                  <td><?= replayGuideEscape((string) $row['timeframe']) ?></td>
                  <td><?= replayGuideEscape((string) $row['asset']) ?></td>
                  <td><?= replayGuideEscape((string) $row['holding']) ?></td>
                  <td><span class="tag"><?= replayGuideEscape((string) $row['status']) ?></span></td>
                  <td><?= replayGuideEscape((string) $row['best_for']) ?></td>
                  <td><?= replayGuideEscape((string) $row['notes']) ?></td>
                </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="panel section">
      <div class="panel-head">
        <h2>Parameter Reference</h2>
        <span class="tag">CLI flags</span>
      </div>
      <div class="panel-body">
        <div class="param-grid">
          <?php foreach ($parameterGroups as $group): ?>
            <div class="param-group">
              <h3><?= replayGuideEscape((string) $group['title']) ?></h3>
              <dl class="param-list">
                <?php foreach ($group['rows'] as $row): ?>
                  <div class="param-row">
                    <dt><code><?= replayGuideEscape((string) $row['flag']) ?></code></dt>
                    <dd>
                      <div><?= replayGuideEscape((string) $row['meaning']) ?></div>
                      <div class="param-meta">Default: <?= replayGuideEscape((string) $row['default']) ?> | Applies to: <?= replayGuideEscape((string) $row['where']) ?></div>
                    </dd>
                  </div>
                <?php endforeach; ?>
              </dl>
            </div>
          <?php endforeach; ?>
        </div>
      </div>
    </section>
  </main>

  <script>
    const strategies = <?= $strategyRowsJson ?>;
    const fields = {};
    [
      "mode", "strategyRow", "timeframe", "variantId", "days", "lookbackYears",
      "startingBankroll", "slotSize", "maxSlots", "stopLossPct", "targetMultiple",
      "profitTargetPct", "holdingWindow", "slotSweep", "maxReplayTimestamps",
      "maxCompoundSlots", "maxSymbols", "maxVariants", "maxReplayDays", "maxRuntimeSeconds",
      "maxGenerations", "childrenPerGeneration", "patienceGenerations", "setParam",
      "paramJson", "compoundSlots", "jsonOutput", "smokeMode", "existingDataOnly",
      "skipCoverageScan", "showParamsOnly"
    ].forEach((id) => {
      fields[id] = document.getElementById(id);
    });

    const output = document.getElementById("commandOutput");
    const shell = (value) => {
      const text = String(value ?? "").trim();
      if (text === "") return "''";
      return /^[A-Za-z0-9_./:=,@+-]+$/.test(text)
        ? text
        : "'" + text.replaceAll("'", "'\\''") + "'";
    };
    const pushFlag = (parts, flag, value) => {
      const text = String(value ?? "").trim();
      if (text !== "") parts.push(flag, shell(text));
    };
    const pushNumber = (parts, flag, value, includeZero = false) => {
      const text = String(value ?? "").trim();
      if (text === "") return;
      const numeric = Number(text);
      if (!Number.isFinite(numeric)) return;
      if (!includeZero && numeric === 0) return;
      parts.push(flag, shell(text));
    };

    function selectedStrategy() {
      return strategies[Number(fields.strategyRow.value || 0)] || strategies[0];
    }

    function fillStrategies() {
      fields.strategyRow.innerHTML = strategies.map((row, index) => {
        const label = `${row.strategy} / ${row.profile} / ${row.timeframe}`;
        return `<option value="${index}">${escapeHtml(label)}</option>`;
      }).join("");
      const defaultIndex = strategies.findIndex((row) => row.variant_id);
      fields.strategyRow.value = String(defaultIndex >= 0 ? defaultIndex : 0);
      fields.timeframe.value = selectedStrategy().timeframe || "1Hour";
      fields.variantId.value = selectedStrategy().variant_id || "";
    }

    function escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
    }

    function identityParts(parts, strategy) {
      parts.push("--base-strategy", shell(strategy.strategy));
      parts.push("--profile-id", shell(strategy.profile));
      parts.push("--timeframe", shell(fields.timeframe.value || strategy.timeframe));
    }

    function buildCommand() {
      const strategy = selectedStrategy();
      const mode = fields.mode.value;
      const parts = [".venv-mac/bin/python", "main.py"];

      if (mode === "candidate") {
        parts.push("--candidate-slot-replay-report");
        identityParts(parts, strategy);
        parts.push("--variant-id", shell(fields.variantId.value || "<exact-variant-id>"));
        pushNumber(parts, "--lookback-years", fields.lookbackYears.value);
        pushNumber(parts, "--starting-bankroll", fields.startingBankroll.value);
        pushNumber(parts, "--slot-size", fields.slotSize.value);
        pushNumber(parts, "--max-slots", fields.maxSlots.value);
        pushFlag(parts, "--slot-count-sweep", fields.slotSweep.value);
        pushFlag(parts, "--stop-loss-pct", fields.stopLossPct.value);
        pushFlag(parts, "--profit-target-pct", fields.profitTargetPct.value);
        pushFlag(parts, "--target-multiple", fields.targetMultiple.value);
        pushNumber(parts, "--holding-window-minutes", fields.holdingWindow.value);
        if (fields.compoundSlots.checked) {
          parts.push("--compound-slots");
          pushNumber(parts, "--max-compound-slots", fields.maxCompoundSlots.value);
        }
      }

      if (mode === "historical-dry" || mode === "historical-persist") {
        parts.push("--replay");
        pushNumber(parts, "--days", fields.days.value);
        parts.push("--timeframe", shell(fields.timeframe.value || strategy.timeframe));
        pushNumber(parts, "--max-replay-timestamps", fields.maxReplayTimestamps.value, true);
        if (mode === "historical-dry") parts.push("--dry-run");
      }

      if (mode === "variant") {
        parts.push("--variant-research-cycle");
        identityParts(parts, strategy);
        pushNumber(parts, "--max-symbols", fields.maxSymbols.value, true);
        pushNumber(parts, "--max-variants", fields.maxVariants.value, true);
        pushNumber(parts, "--max-replay-days", fields.maxReplayDays.value, true);
        pushNumber(parts, "--max-runtime-seconds", fields.maxRuntimeSeconds.value, true);
        if (fields.smokeMode.checked) parts.push("--smoke-mode");
        if (fields.existingDataOnly.checked) parts.push("--existing-data-only");
        if (fields.skipCoverageScan.checked) parts.push("--skip-coverage-scan");
      }

      if (mode === "branch") {
        parts.push("--research-profile-branch");
        identityParts(parts, strategy);
        pushNumber(parts, "--max-generations", fields.maxGenerations.value);
        pushNumber(parts, "--children-per-generation", fields.childrenPerGeneration.value);
        pushNumber(parts, "--patience-generations", fields.patienceGenerations.value);
        pushFlag(parts, "--set-param", fields.setParam.value);
        pushFlag(parts, "--param-json", fields.paramJson.value);
        if (fields.showParamsOnly.checked) parts.push("--show-params-only");
      }

      if (mode === "prep") {
        parts.push("--prepare-replay-dataset");
        identityParts(parts, strategy);
        pushNumber(parts, "--max-symbols", fields.maxSymbols.value, true);
        pushNumber(parts, "--max-runtime-seconds", fields.maxRuntimeSeconds.value, true);
        if (fields.existingDataOnly.checked) parts.push("--existing-data-only");
      }

      if (fields.jsonOutput.checked && mode !== "historical-dry" && mode !== "historical-persist") {
        parts.push("--json");
      }

      output.textContent = parts.join(" ");
    }

    fillStrategies();
    buildCommand();

    Object.values(fields).forEach((field) => {
      field.addEventListener("input", buildCommand);
      field.addEventListener("change", () => {
        if (field === fields.strategyRow) {
          fields.timeframe.value = selectedStrategy().timeframe || "1Hour";
          fields.variantId.value = selectedStrategy().variant_id || "";
        }
        buildCommand();
      });
    });

    document.getElementById("copyCommand").addEventListener("click", async () => {
      const text = output.textContent;
      try {
        await navigator.clipboard.writeText(text);
      } catch (error) {
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(output);
        selection.removeAllRanges();
        selection.addRange(range);
      }
    });
  </script>
</body>
</html>
