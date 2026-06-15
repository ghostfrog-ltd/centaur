<?php
declare(strict_types=1);

header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
header('Pragma: no-cache');

require __DIR__ . '/navigation.php';

function researchBuilderEscape(string $value): string
{
    return htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function researchBuilderFloatOrNull(mixed $value): ?float
{
    if ($value === null || $value === '') {
        return null;
    }
    if (!is_numeric($value)) {
        return null;
    }
    return (float) $value;
}

function researchBuilderLatestFitnessScores(): array
{
    $path = __DIR__ . '/cache/dashboard_snapshot.json';
    if (!is_readable($path)) {
        return [];
    }

    $payload = json_decode((string) file_get_contents($path), true);
    if (!is_array($payload)) {
        return [];
    }

    $summaries = $payload['latest_tick']['state_snapshot_json']['strategy_fitness']['summaries'] ?? [];
    if (!is_array($summaries)) {
        return [];
    }

    $scores = [];
    foreach ($summaries as $summary) {
        if (!is_array($summary)) {
            continue;
        }
        $strategy = (string) ($summary['strategy_id'] ?? '');
        $profile = (string) ($summary['profile_id'] ?? '');
        $asset = (string) ($summary['asset_class'] ?? '');
        $score = researchBuilderFloatOrNull($summary['composite_fitness_score'] ?? null);
        if ($strategy === '' || $profile === '' || $score === null) {
            continue;
        }

        $key = $strategy . '|' . $profile . '|' . $asset;
        if (!isset($scores[$key]) || $score > $scores[$key]['score']) {
            $sampleSize = (int) ($summary['evaluated_proposals'] ?? 0);
            $scores[$key] = [
                'score' => $score,
                'score_source' => $sampleSize > 0
                    ? 'latest fitness, n=' . $sampleSize
                    : 'latest fitness',
            ];
        }
    }

    return $scores;
}

function researchBuilderLatestBranchReport(): array
{
    $path = dirname(__DIR__) . '/storage/reports/research_profile_branch/latest.json';
    if (!is_readable($path)) {
        return [];
    }

    $payload = json_decode((string) file_get_contents($path), true);
    return is_array($payload) ? $payload : [];
}

function researchBuilderListText(mixed $value): string
{
    if (!is_array($value)) {
        return '';
    }
    $items = [];
    foreach ($value as $item) {
        $text = trim((string) $item);
        if ($text !== '') {
            $items[] = $text;
        }
    }
    return implode(',', $items);
}

function researchBuilderVariantDigest(string $variantId): string
{
    $parts = explode(':', $variantId);
    $digest = (string) end($parts);
    return preg_match('/^[a-f0-9]{8,}$/', $digest) === 1 ? $digest : '';
}

function researchBuilderGeneratedProfileDisplay(string $profile, string $asset, string $variantId): string
{
    $digest = researchBuilderVariantDigest($variantId);
    if ($digest === '') {
        return $profile;
    }

    $assetLabel = $asset !== '' ? $asset : 'research';
    return $profile . '_generated_' . $assetLabel . '_' . $digest;
}

function researchBuilderTruthy(mixed $value): bool
{
    if (is_bool($value)) {
        return $value;
    }
    if (is_int($value) || is_float($value)) {
        return (int) $value === 1;
    }
    $text = strtolower(trim((string) $value));
    return in_array($text, ['1', 'true', 'yes', 'y', 'enabled'], true);
}

function researchBuilderPassableOrEnabled(array $rankedRow): bool
{
    if (researchBuilderTruthy($rankedRow['enabled'] ?? false)) {
        return true;
    }
    if (researchBuilderTruthy($rankedRow['promotion_gate_passed'] ?? false)) {
        return true;
    }

    $nextAction = strtolower((string) ($rankedRow['next_action'] ?? ''));
    return str_contains($nextAction, 'paper_candidate')
        || str_contains($nextAction, 'manual_approval')
        || str_contains($nextAction, 'promotion');
}

function researchBuilderBranchVariantRows(array $report): array
{
    $branchRoot = (string) ($report['branch_root'] ?? '');
    $parts = explode('/', $branchRoot);
    if (count($parts) !== 3) {
        return [];
    }

    [$strategy, $profile, $timeframe] = $parts;
    $ranked = $report['ranked_table'] ?? [];
    if (!is_array($ranked)) {
        return [];
    }

    $scope = is_array($report['branch_replay_scope'] ?? null) ? $report['branch_replay_scope'] : [];
    $precompute = is_array($report['precompute_diagnostics'] ?? null) ? $report['precompute_diagnostics'] : [];
    $asset = (string) ($scope['asset_class'] ?? '');
    $supportedParams = researchBuilderListText($report['supported_mutation_params'] ?? []);
    $childrenGenerated = (int) ($report['children_generated'] ?? 0);
    $childrenReplayed = (int) ($report['children_replayed'] ?? 0);
    $rankedCount = count($ranked);
    $scopeStatus = (string) ($scope['scope_status'] ?? '-');
    $symbolCount = (int) ($scope['configured_universe_symbols_count'] ?? 0);
    $precomputeSymbols = (int) ($precompute['symbols_processed'] ?? 0);
    $precomputeRankEligible = (string) ($precompute['diagnostic_rank_eligible'] ?? '-');

    $rows = [];
    foreach (array_slice($ranked, 0, 16) as $rankedRow) {
        if (!is_array($rankedRow)) {
            continue;
        }
        $variantId = (string) ($rankedRow['variant_id'] ?? '');
        if ($variantId === '' || $variantId === 'research-autopilot') {
            continue;
        }

        $changedParams = [];
        $changedPayload = $rankedRow['changed_params'] ?? [];
        if (is_array($changedPayload)) {
            $changedParams = array_keys($changedPayload);
        }
        $failures = researchBuilderListText($rankedRow['failed_promotion_gate_reasons'] ?? []);
        $rank = (int) ($rankedRow['rank'] ?? 0);
        $sampleSize = (int) ($rankedRow['sample_size'] ?? 0);
        $parentVariantId = (string) ($rankedRow['parent_variant_id'] ?? '');
        $rowAsset = $asset !== '' ? $asset : (string) ($rankedRow['asset_class'] ?? 'crypto');
        $displayProfile = researchBuilderGeneratedProfileDisplay($profile, $rowAsset, $variantId);
        $protectedFromDelete = researchBuilderPassableOrEnabled($rankedRow);

        $rows[] = [
            'strategy' => $strategy,
            'profile' => $displayProfile,
            'command_profile' => $profile,
            'timeframe' => $timeframe,
            'asset' => $rowAsset,
            'variant_id' => $variantId,
            'can_delete' => !$protectedFromDelete,
            'protected_from_delete' => $protectedFromDelete,
            'score' => researchBuilderFloatOrNull($rankedRow['score'] ?? null),
            'score_source' => 'latest branch rank ' . ($rank ?: '-') . ', n=' . $sampleSize,
            'status' => $parentVariantId !== '' ? 'generated branch child' : 'branch parent/root',
            'focus' => $failures !== '' ? $failures : 'branch evidence',
            'params' => $changedParams ? implode(',', $changedParams) : $supportedParams,
            'notes' => 'parent=' . ($parentVariantId !== '' ? $parentVariantId : '-')
                . '; ranked_rows=' . $rankedCount
                . '; snapshot_children_generated=' . $childrenGenerated
                . '; snapshot_children_replayed=' . $childrenReplayed
                . '; cli_profile=' . $profile
                . ($protectedFromDelete ? '; delete_protected=passable_or_enabled' : '')
                . '; scope=' . $scopeStatus
                . '; symbols=' . ($symbolCount ?: '-')
                . '; precompute_symbols=' . $precomputeSymbols
                . '; precompute_rank_eligible=' . $precomputeRankEligible,
        ];
    }

    return $rows;
}

$strategyRows = [
    [
        'strategy' => 'mean_reversion.snapback',
        'profile' => 'snapback_generated_equity_6ac8a2d355',
        'timeframe' => '1Hour',
        'asset' => 'equity',
        'score' => 0.805894,
        'score_source' => 'latest branch score',
        'status' => 'generated near-miss branch',
        'focus' => 'max_drawdown_too_high',
        'params' => 'max_movement_pct,min_discovery_score,min_trade_count,min_expected_net_move_pct,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Drawdown-focused branch with best_score and best_drawdown_gap parent selection.',
    ],
    [
        'strategy' => 'mean_reversion.snapback',
        'profile' => 'snapback',
        'timeframe' => '1Hour',
        'asset' => 'equity',
        'status' => 'registry profile',
        'focus' => 'baseline snapback',
        'params' => 'max_movement_pct,min_discovery_score,min_trade_count,min_expected_net_move_pct,estimated_round_trip_cost_pct,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Static snapback profile; use profile branch only after persisted generated variants exist.',
    ],
    [
        'strategy' => 'momentum.volatility_breakout',
        'profile' => 'volatility_breakout',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'status' => 'registry profile',
        'focus' => 'breakout replay funnel',
        'params' => 'min_breakout_pct,min_volume_ratio,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Use the volatility breakout funnel and sensitivity commands before promotion review.',
    ],
    [
        'strategy' => 'momentum.volatility_breakout',
        'profile' => 'volatility_breakout_generated_equity',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'status' => 'generated template',
        'focus' => 'research expansion',
        'params' => 'min_breakout_pct,min_volume_ratio,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Replace with the exact generated profile id from planner output before running.',
    ],
    [
        'strategy' => 'liquidity_probe.steady_flow',
        'profile' => 'steady_flow',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'status' => 'registry profile',
        'focus' => 'liquidity probe',
        'params' => 'min_discovery_score,min_trade_count,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Research-only unless explicit generated evidence and manual approval exist.',
    ],
    [
        'strategy' => 'liquidity_probe.steady_flow',
        'profile' => 'steady_flow_generated_equity_c922b87049',
        'timeframe' => '15Min',
        'asset' => 'equity',
        'status' => 'generated candidate',
        'focus' => 'research expansion',
        'params' => 'min_discovery_score,min_trade_count,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Generated steady-flow candidate seen in research planner tests and queue diagnostics.',
    ],
    [
        'strategy' => 'crypto_momentum.trend',
        'profile' => 'trend',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'registry profile',
        'focus' => 'crypto continuation',
        'params' => 'min_movement_pct,max_movement_pct,min_discovery_score,min_trade_count,min_volume_gbp,max_spread_pct',
        'notes' => 'Active crypto execution profile uses separate crypto momentum risk dials.',
    ],
    [
        'strategy' => 'crypto_research.range_breakout',
        'profile' => 'range_breakout',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'research-only registry profile',
        'focus' => 'range breakout',
        'params' => 'breakout_threshold,min_volume_ratio,max_spread_pct',
        'notes' => 'Research-only family; no broker paper/live without explicit approval.',
    ],
    [
        'strategy' => 'crypto_research.dip_rebound',
        'profile' => 'dip_rebound',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'research-only registry profile',
        'focus' => 'dip rebound',
        'params' => 'min_pullback_pct,max_pullback_pct,min_discovery_score,min_trade_count,min_volume_gbp,max_spread_pct,stop_loss_pct,target_multiple,holding_window_minutes',
        'notes' => 'Research-only family for replay and expansion evidence; latest branch rows appear below after a branch run writes its report.',
    ],
    [
        'strategy' => 'crypto_research.liquidation_wick_reclaim',
        'profile' => 'liquidation_wick_reclaim',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'research-only registry profile',
        'focus' => 'liquidation wick reclaim',
        'params' => 'wick_threshold,reclaim_mode,body_threshold,max_spread_pct',
        'notes' => 'Use the reclaim relaxation grid when replay zeroes at reclaim_condition.',
    ],
    [
        'strategy' => 'crypto_pullback.downside_reversal_watch',
        'profile' => 'downside_reversal_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'watch-only profile',
        'focus' => 'pullback watch',
        'params' => 'pullback_min_pct,pullback_max_pct',
        'notes' => 'Non-executable pullback watch evidence; not a paper/live profile.',
    ],
    [
        'strategy' => 'crypto_pullback.downside_continuation_watch',
        'profile' => 'downside_continuation_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'watch-only profile',
        'focus' => 'continuation watch',
        'params' => 'pullback_min_pct,pullback_max_pct',
        'notes' => 'Research-only inverse pullback interpretation.',
    ],
    [
        'strategy' => 'crypto_pullback.extreme_drop_reversal_watch',
        'profile' => 'extreme_drop_reversal_watch',
        'timeframe' => '15Min',
        'asset' => 'crypto',
        'status' => 'watch-only profile',
        'focus' => 'extreme drop watch',
        'params' => 'drop_threshold,rebound_window',
        'notes' => 'Segmented replay/reporting profile for severe crypto pullbacks.',
    ],
];

foreach ($strategyRows as &$strategyRow) {
    $strategyRow['score'] = researchBuilderFloatOrNull($strategyRow['score'] ?? null);
    $strategyRow['score_source'] = (string) ($strategyRow['score_source'] ?? 'not scored yet');
    $strategyRow['can_delete'] = (bool) ($strategyRow['can_delete'] ?? false);
}
unset($strategyRow);

$latestFitnessScores = researchBuilderLatestFitnessScores();
foreach ($strategyRows as &$strategyRow) {
    if ($strategyRow['score'] !== null) {
        continue;
    }
    $scoreKey = $strategyRow['strategy'] . '|' . $strategyRow['profile'] . '|' . $strategyRow['asset'];
    if (isset($latestFitnessScores[$scoreKey])) {
        $strategyRow['score'] = $latestFitnessScores[$scoreKey]['score'];
        $strategyRow['score_source'] = $latestFitnessScores[$scoreKey]['score_source'];
    }
}
unset($strategyRow);

$latestBranchRows = researchBuilderBranchVariantRows(researchBuilderLatestBranchReport());
if ($latestBranchRows) {
    $strategyRows = array_merge($latestBranchRows, $strategyRows);
}

$strategyRowsJson = json_encode($strategyRows, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE) ?: '[]';
?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Centaur Research Branch Builder</title>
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
      --green: #258b57;
      --amber: #9a6a12;
      --blue: #3867d6;
      --red: #b64b48;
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
      padding: 24px 0 36px;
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

    .lede {
      max-width: 820px;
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
      color: white;
    }

    .button.small {
      min-height: 34px;
      padding: 0 10px;
      font-size: 13px;
    }

    .panel {
      min-width: 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.94);
      box-shadow: var(--shadow);
    }

    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 18px 18px 14px;
      border-bottom: 1px solid var(--line);
    }

    .panel-body {
      padding: 18px;
    }

    .controls {
      display: grid;
      grid-template-columns: repeat(12, 1fr);
      gap: 12px;
      margin-bottom: 14px;
    }

    .field {
      display: grid;
      gap: 6px;
    }

    .field.search {
      grid-column: span 5;
    }

    .field.filter {
      grid-column: span 2;
    }

    .field.command-mode {
      grid-column: span 3;
    }

    .field label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      text-transform: uppercase;
    }

    input,
    select,
    textarea {
      min-height: 40px;
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      color: var(--ink);
      padding: 9px 10px;
    }

    textarea {
      min-height: 104px;
      resize: vertical;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      line-height: 1.42;
    }

    .table-scroll {
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
    }

    table {
      width: 100%;
      min-width: 1120px;
      border-collapse: collapse;
      background: #fff;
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
      position: sticky;
      top: 0;
      z-index: 1;
      background: #eef5f1;
      color: #314447;
      font-size: 12px;
      font-weight: 850;
      text-transform: uppercase;
      white-space: nowrap;
    }

    th[data-sort] {
      cursor: pointer;
    }

    .sort-head {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }

    .sort-arrow {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 14px;
      color: #7a8a8d;
      font-size: 11px;
      line-height: 1;
    }

    th[data-active-sort="true"] .sort-arrow {
      color: var(--teal-dark);
    }

    tbody tr {
      cursor: pointer;
    }

    tbody tr:hover {
      background: #fbfdfc;
    }

    tbody tr.selected {
      background: #e7f5f4;
      outline: 2px solid rgba(15, 139, 141, 0.42);
      outline-offset: -2px;
    }

    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      font-size: 12px;
    }

    .score-cell {
      min-width: 118px;
      white-space: nowrap;
    }

    .score-wrap {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      align-items: start;
      gap: 8px;
    }

    .score-main {
      display: block;
      color: var(--ink);
      font-weight: 850;
    }

    .score-source {
      display: block;
      margin-top: 2px;
      color: var(--muted);
      font-size: 11px;
      font-weight: 650;
      text-transform: none;
      white-space: normal;
    }

    .row-delete {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 28px;
      height: 28px;
      border: 1px solid #e3c5c4;
      border-radius: 8px;
      background: #fff4f3;
      color: var(--red);
      cursor: pointer;
      font-size: 18px;
      font-weight: 850;
      line-height: 1;
    }

    .row-delete:hover,
    .row-delete:focus-visible {
      border-color: var(--red);
      outline: none;
    }

    .tag {
      display: inline-flex;
      align-items: center;
      min-height: 26px;
      border-radius: 999px;
      padding: 3px 9px;
      font-size: 12px;
      font-weight: 800;
      white-space: nowrap;
    }

    .tag.equity {
      background: #e8f5f3;
      color: var(--teal-dark);
    }

    .tag.crypto {
      background: #fff5e6;
      color: var(--amber);
    }

    .builder-grid {
      display: grid;
      grid-template-columns: repeat(12, 1fr);
      gap: 12px;
    }

    .builder-grid .field {
      grid-column: span 4;
    }

    .builder-grid .field.wide {
      grid-column: span 12;
    }

    .selected-line {
      margin: 0 0 12px;
      color: var(--muted);
      font-size: 14px;
      line-height: 1.5;
    }

    .selected-line strong {
      color: var(--ink);
    }

    .muted {
      color: var(--muted);
    }

    .command-output {
      display: grid;
      gap: 10px;
      margin-top: 12px;
    }

    .command-box {
      min-height: 72px;
      border: 1px solid #cad9d4;
      border-radius: 8px;
      background: #11191a;
      color: #eef9f6;
      padding: 14px;
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }

    .status-line {
      min-height: 24px;
      color: var(--muted);
      font-size: 13px;
    }

    .safety {
      margin-top: 18px;
      border-left: 4px solid var(--gold);
      border-radius: 8px;
      padding: 14px 16px;
      background: #fff8e7;
      color: #5f4b13;
      line-height: 1.52;
      font-size: 14px;
    }

    [hidden] {
      display: none !important;
    }

    @media (max-width: 980px) {
      .controls,
      .builder-grid {
        grid-template-columns: 1fr;
      }

      .field.search,
      .field.filter,
      .field.command-mode,
      .builder-grid .field,
      .builder-grid .field.wide {
        grid-column: auto;
      }

      .topbar {
        align-items: start;
        flex-direction: column;
      }
    }

    @media (max-width: 720px) {
      .shell {
        width: min(100%, calc(100% - 18px));
      }

      .panel-head,
      .panel-body {
        padding-left: 14px;
        padding-right: 14px;
      }
    }
  </style>
</head>
<body>
  <main class="shell">
    <div class="topbar">
      <div>
        <p class="eyebrow">Project Centaur</p>
        <h1>Research Branch Builder</h1>
        <p class="lede">A profile-id workbench for going deeper on replay evidence, branching generated candidates, and producing exact CLI commands for research-only parameter mutations.</p>
      </div>
      <div class="toolbar centaur-menu-toolbar">
        <?php centaurRenderNavigation('/research-branch-builder.php'); ?>
      </div>
    </div>

      <section class="panel" aria-label="Strategy table and command builder">
        <div class="panel-head">
          <h2>Strategy Table</h2>
          <button type="button" class="button small" id="resetFilters">Reset</button>
        </div>
        <div class="panel-body">
          <div class="controls" aria-label="Table controls">
            <div class="field search">
              <label for="searchBox">Filter</label>
              <input id="searchBox" type="search" placeholder="strategy, profile, focus, param">
            </div>
            <div class="field filter">
              <label for="assetFilter">Asset</label>
              <select id="assetFilter">
                <option value="">All</option>
                <option value="equity">Equity</option>
                <option value="crypto">Crypto</option>
              </select>
            </div>
            <div class="field filter">
              <label for="timeframeFilter">Timeframe</label>
              <select id="timeframeFilter">
                <option value="">All</option>
                <option value="1Hour">1Hour</option>
                <option value="15Min">15Min</option>
              </select>
            </div>
            <div class="field command-mode">
              <label for="commandMode">Command</label>
              <select id="commandMode">
                <option value="branch">Research branch</option>
                <option value="params">Param report</option>
                <option value="override">Branch with param override</option>
                <option value="variant">Variant research cycle</option>
                <option value="promotion">Promotion evaluate</option>
              </select>
            </div>
          </div>

          <div class="table-scroll">
            <table id="strategyTable">
              <thead>
                <tr>
                  <th data-sort="score"><span class="sort-head"><span>Score</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="strategy"><span class="sort-head"><span>Strategy</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="profile"><span class="sort-head"><span>Profile</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="variant_id"><span class="sort-head"><span>Variant</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="timeframe"><span class="sort-head"><span>Timeframe</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="asset"><span class="sort-head"><span>Asset</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="status"><span class="sort-head"><span>Status</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th data-sort="focus"><span class="sort-head"><span>Focus</span><span class="sort-arrow" aria-hidden="true">↕</span></span></th>
                  <th>Mutable Params</th>
                  <th>Notes</th>
                </tr>
              </thead>
              <tbody id="strategyBody"></tbody>
            </table>
          </div>

          <div class="safety" id="emptyState" hidden>No matching strategies.</div>
        </div>
      </section>

    <section class="panel" aria-label="Command builder" style="margin-top:18px;">
      <div class="panel-head">
        <h2>Command Builder</h2>
        <button type="button" class="button primary" id="buildCommand">Build Command</button>
      </div>
      <div class="panel-body">
        <p class="selected-line" id="selectedLine">Selected row: <strong>mean_reversion.snapback / snapback_generated_equity_6ac8a2d355 / 1Hour</strong></p>
        <div class="builder-grid">
          <div class="field">
            <label for="maxGenerations">Generations</label>
            <input id="maxGenerations" type="number" min="1" max="50" value="1">
          </div>
          <div class="field">
            <label for="children">Children</label>
            <input id="children" type="number" min="0" max="50" value="4">
          </div>
          <div class="field">
            <label for="runtime">Runtime Minutes</label>
            <input id="runtime" type="number" min="1" max="240" value="60">
          </div>
          <div class="field">
            <label for="maxSymbols">Max Symbols</label>
            <input id="maxSymbols" type="number" min="0" max="1000" value="0">
          </div>
          <div class="field">
            <label for="paramName">Param</label>
            <select id="paramName"></select>
          </div>
          <div class="field">
            <label for="paramValue">Value</label>
            <input id="paramValue" type="text" value="0.006">
          </div>
          <div class="field wide">
            <label for="commandText">CLI</label>
            <textarea id="commandText" readonly></textarea>
          </div>
        </div>
        <div class="command-output">
          <div class="command-box mono" id="commandPreview"></div>
          <div class="toolbar">
            <button type="button" class="button" id="copyCommand">Copy</button>
            <button type="button" class="button" id="branchButton">Branch</button>
            <button type="button" class="button" id="paramsButton">Params</button>
            <button type="button" class="button" id="overrideButton">Override</button>
            <button type="button" class="button" id="promotionButton">Promotion</button>
          </div>
          <div class="status-line" id="copyStatus" aria-live="polite"></div>
        </div>
      </div>
    </section>
  </main>

  <script>
    const strategies = <?= $strategyRowsJson ?>;
    const deletedRowsStorageKey = "centaur.researchBranchBuilder.deletedRows.v1";
    const deletedRows = new Set(JSON.parse(window.localStorage.getItem(deletedRowsStorageKey) || "[]"));
    const state = {
      selectedIndex: 0,
      sortKey: "score",
      sortDir: "desc"
    };

    const body = document.getElementById("strategyBody");
    const searchBox = document.getElementById("searchBox");
    const assetFilter = document.getElementById("assetFilter");
    const timeframeFilter = document.getElementById("timeframeFilter");
    const commandMode = document.getElementById("commandMode");
    const selectedLine = document.getElementById("selectedLine");
    const paramName = document.getElementById("paramName");
    const paramValue = document.getElementById("paramValue");
    const commandText = document.getElementById("commandText");
    const commandPreview = document.getElementById("commandPreview");
    const copyStatus = document.getElementById("copyStatus");
    const emptyState = document.getElementById("emptyState");

    function shell(value) {
      const text = String(value || "");
      if (/^[A-Za-z0-9._:/=-]+$/.test(text)) {
        return text;
      }
      return "'" + text.replace(/'/g, "'\\''") + "'";
    }

    function rowKey(row) {
      return [
        row.strategy || "",
        row.profile || "",
        row.command_profile || "",
        row.timeframe || "",
        row.variant_id || "",
        row.status || "",
        row.params || ""
      ].join("|");
    }

    function persistDeletedRows() {
      window.localStorage.setItem(deletedRowsStorageKey, JSON.stringify([...deletedRows]));
    }

    function currentRows() {
      const query = searchBox.value.trim().toLowerCase();
      const asset = assetFilter.value;
      const timeframe = timeframeFilter.value;
      return strategies
        .map((row, index) => ({ ...row, index }))
        .filter(row => {
          if (row.can_delete && deletedRows.has(rowKey(row))) {
            return false;
          }
          const haystack = [
            row.strategy,
            row.profile,
            row.command_profile,
            row.variant_id,
            row.timeframe,
            row.asset,
            row.status,
            row.focus,
            row.params,
            row.notes,
            row.score_source,
            row.score === null ? "" : row.score
          ].join(" ").toLowerCase();
          return (!query || haystack.includes(query))
            && (!asset || row.asset === asset)
            && (!timeframe || row.timeframe === timeframe);
        })
        .sort((a, b) => {
          if (state.sortKey === "score") {
            const leftMissing = a.score === null || a.score === undefined || a.score === "";
            const rightMissing = b.score === null || b.score === undefined || b.score === "";
            if (leftMissing !== rightMissing) {
              return leftMissing ? 1 : -1;
            }
            if (!leftMissing && !rightMissing) {
              const result = Number(a.score) - Number(b.score);
              if (result !== 0) {
                return state.sortDir === "asc" ? result : -result;
              }
            }
          }
          const left = String(a[state.sortKey] || "");
          const right = String(b[state.sortKey] || "");
          const result = left.localeCompare(right, undefined, { numeric: true, sensitivity: "base" });
          return state.sortDir === "asc" ? result : -result;
        });
    }

    function tag(asset) {
      return `<span class="tag ${asset}">${asset}</span>`;
    }

    function formatScore(score) {
      if (score === null || score === undefined || score === "") {
        return "n/a";
      }
      return Number(score).toLocaleString(undefined, {
        minimumFractionDigits: 3,
        maximumFractionDigits: 6
      });
    }

    function renderTable() {
      const rows = currentRows();
      updateSortHeaders();
      body.innerHTML = rows.map(row => `
        <tr data-index="${row.index}" class="${row.index === state.selectedIndex ? "selected" : ""}">
          <td class="score-cell">
            <div class="score-wrap">
              <span><span class="score-main">${escapeHtml(formatScore(row.score))}</span><span class="score-source">${escapeHtml(row.score_source || "not scored yet")}</span></span>
              ${row.can_delete ? `<button type="button" class="row-delete" data-delete-index="${row.index}" title="Remove row from this table" aria-label="Remove row from this table">&times;</button>` : ""}
            </div>
          </td>
          <td class="mono">${escapeHtml(row.strategy)}</td>
          <td class="mono">${escapeHtml(row.profile)}</td>
          <td class="mono">${escapeHtml(row.variant_id || "-")}</td>
          <td>${escapeHtml(row.timeframe)}</td>
          <td>${tag(row.asset)}</td>
          <td>${escapeHtml(row.status)}</td>
          <td>${escapeHtml(row.focus)}</td>
          <td class="mono">${escapeHtml(row.params)}</td>
          <td>${escapeHtml(row.notes)}</td>
        </tr>
      `).join("");
      emptyState.hidden = rows.length !== 0;
      if (rows.length && !rows.some(row => row.index === state.selectedIndex)) {
        state.selectedIndex = rows[0].index;
        renderTable();
        return;
      }
      updateSelection();
    }

    function updateSortHeaders() {
      document.querySelectorAll("th[data-sort]").forEach(header => {
        const active = header.dataset.sort === state.sortKey;
        header.dataset.activeSort = active ? "true" : "false";
        header.setAttribute("aria-sort", active ? (state.sortDir === "asc" ? "ascending" : "descending") : "none");
        const arrow = header.querySelector(".sort-arrow");
        if (arrow) {
          arrow.textContent = active ? (state.sortDir === "asc" ? "▲" : "▼") : "↕";
        }
      });
    }

    function escapeHtml(value) {
      return String(value || "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }

    function selectedRow() {
      return strategies[state.selectedIndex] || strategies[0];
    }

    function commandProfile(row) {
      return row.command_profile || row.profile;
    }

    function updateSelection() {
      const row = selectedRow();
      const variantText = row.variant_id ? ` / ${escapeHtml(row.variant_id)}` : "";
      const commandProfileText = row.command_profile && row.command_profile !== row.profile
        ? ` <span class="muted">(CLI profile: ${escapeHtml(row.command_profile)})</span>`
        : "";
      selectedLine.innerHTML = `Selected row: <strong>${escapeHtml(row.strategy)} / ${escapeHtml(row.profile)} / ${escapeHtml(row.timeframe)}${variantText}</strong>${commandProfileText}`;
      const params = String(row.params || "").split(",").map(item => item.trim()).filter(Boolean);
      paramName.innerHTML = params.map(name => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("");
      if (params.includes("stop_loss_pct")) {
        paramName.value = "stop_loss_pct";
      }
      buildCommand();
    }

    function baseParts(row) {
      return [
        ".venv-mac/bin/python",
        "main.py",
        "--base-strategy",
        shell(row.strategy),
        "--profile-id",
        shell(commandProfile(row)),
        "--timeframe",
        shell(row.timeframe)
      ];
    }

    function buildCommand() {
      const row = selectedRow();
      const mode = commandMode.value;
      let parts = [".venv-mac/bin/python", "main.py"];

      if (mode === "params") {
        parts.push("--research-profile-branch-param-report", "--base-strategy", shell(row.strategy), "--profile-id", shell(commandProfile(row)), "--timeframe", shell(row.timeframe));
      } else if (mode === "variant") {
        parts.push("--variant-research-cycle", "--base-strategy", shell(row.strategy), "--profile-id", shell(commandProfile(row)), "--timeframe", shell(row.timeframe), "--max-variants", shell(document.getElementById("children").value || "4"));
        const maxSymbols = Number(document.getElementById("maxSymbols").value || 0);
        if (maxSymbols > 0) {
          parts.push("--max-symbols", shell(maxSymbols));
        }
      } else if (mode === "promotion") {
        parts.push("--promotion-evaluate", "--strategy-id", shell(row.strategy), "--profile-id", shell(commandProfile(row)));
      } else {
        parts.push("--research-profile-branch", "--base-strategy", shell(row.strategy), "--profile-id", shell(commandProfile(row)), "--timeframe", shell(row.timeframe));
        parts.push("--max-generations", shell(document.getElementById("maxGenerations").value || "1"));
        parts.push("--children-per-generation", shell(document.getElementById("children").value || "4"));
        parts.push("--patience-generations", "1");
        parts.push("--max-runtime-minutes", shell(document.getElementById("runtime").value || "60"));
        const maxSymbols = Number(document.getElementById("maxSymbols").value || 0);
        if (maxSymbols > 0) {
          parts.push("--max-symbols", shell(maxSymbols));
        }
        if (mode === "override") {
          parts.push("--set-param", shell(`${paramName.value}=${paramValue.value}`));
        }
      }

      const command = parts.join(" ");
      commandText.value = command;
      commandPreview.textContent = command;
      return command;
    }

    body.addEventListener("click", event => {
      const deleteButton = event.target.closest("[data-delete-index]");
      if (deleteButton) {
        const index = Number(deleteButton.dataset.deleteIndex);
        const rowToDelete = strategies[index];
        if (rowToDelete && rowToDelete.can_delete) {
          deletedRows.add(rowKey(rowToDelete));
          persistDeletedRows();
          const remainingRows = currentRows();
          if (state.selectedIndex === index && remainingRows.length) {
            state.selectedIndex = remainingRows[0].index;
          }
          renderTable();
          copyStatus.textContent = "Row removed from this table.";
        }
        return;
      }
      const row = event.target.closest("tr[data-index]");
      if (!row) {
        return;
      }
      state.selectedIndex = Number(row.dataset.index);
      renderTable();
    });

    document.querySelectorAll("th[data-sort]").forEach(header => {
      header.addEventListener("click", () => {
        const key = header.dataset.sort;
        if (state.sortKey === key) {
          state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        } else {
          state.sortKey = key;
          state.sortDir = key === "score" ? "desc" : "asc";
        }
        renderTable();
      });
    });

    [searchBox, assetFilter, timeframeFilter].forEach(control => {
      control.addEventListener("input", renderTable);
      control.addEventListener("change", renderTable);
    });

    [commandMode, paramName, paramValue].forEach(control => {
      control.addEventListener("input", buildCommand);
      control.addEventListener("change", buildCommand);
    });

    ["maxGenerations", "children", "runtime", "maxSymbols"].forEach(id => {
      document.getElementById(id).addEventListener("input", buildCommand);
    });

    document.getElementById("buildCommand").addEventListener("click", buildCommand);
    document.getElementById("resetFilters").addEventListener("click", () => {
      searchBox.value = "";
      assetFilter.value = "";
      timeframeFilter.value = "";
      state.sortKey = "score";
      state.sortDir = "desc";
      deletedRows.clear();
      persistDeletedRows();
      renderTable();
      copyStatus.textContent = "Filters reset and removed rows restored.";
    });

    document.getElementById("copyCommand").addEventListener("click", async () => {
      const command = buildCommand();
      try {
        await navigator.clipboard.writeText(command);
        copyStatus.textContent = "Command copied.";
      } catch (_error) {
        commandText.focus();
        commandText.select();
        copyStatus.textContent = "Command selected.";
      }
    });

    document.getElementById("branchButton").addEventListener("click", () => {
      commandMode.value = "branch";
      buildCommand();
    });
    document.getElementById("paramsButton").addEventListener("click", () => {
      commandMode.value = "params";
      buildCommand();
    });
    document.getElementById("overrideButton").addEventListener("click", () => {
      commandMode.value = "override";
      buildCommand();
    });
    document.getElementById("promotionButton").addEventListener("click", () => {
      commandMode.value = "promotion";
      buildCommand();
    });

    renderTable();
  </script>
</body>
</html>
