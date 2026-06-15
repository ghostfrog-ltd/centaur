<?php
declare(strict_types=1);

header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
header('Pragma: no-cache');

require __DIR__ . '/navigation.php';

$workflowPath = dirname(__DIR__) . '/centaur_strategy_workflow.md';
$workflowMarkdown = is_readable($workflowPath) ? (string) file_get_contents($workflowPath) : '';
$workflowUpdatedAt = is_readable($workflowPath) ? (int) filemtime($workflowPath) : null;

if (($_GET['raw'] ?? '') === '1') {
    header('Content-Type: text/plain; charset=UTF-8');
    echo $workflowMarkdown;
    exit;
}

function workflowEscape(string $value): string
{
    return htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function workflowInlineMarkdown(string $value): string
{
    $parts = preg_split('/(`[^`]+`)/', $value, -1, PREG_SPLIT_DELIM_CAPTURE);
    if (!is_array($parts)) {
        return workflowEscape($value);
    }

    $html = '';
    foreach ($parts as $part) {
        if (strlen($part) >= 2 && $part[0] === '`' && substr($part, -1) === '`') {
            $html .= '<code>' . workflowEscape(substr($part, 1, -1)) . '</code>';
            continue;
        }
        $html .= workflowEscape($part);
    }
    return $html;
}

function workflowRenderMarkdown(string $markdown): string
{
    $lines = preg_split('/\R/', $markdown);
    if (!is_array($lines)) {
        return '';
    }

    $html = [];
    $paragraph = [];
    $inCode = false;
    $codeLines = [];
    $codeLanguage = '';

    $flushParagraph = static function () use (&$html, &$paragraph): void {
        if ($paragraph === []) {
            return;
        }
        $html[] = '<p>' . workflowInlineMarkdown(implode(' ', $paragraph)) . '</p>';
        $paragraph = [];
    };

    foreach ($lines as $line) {
        $trimmed = trim($line);

        if (str_starts_with($trimmed, '```')) {
            if ($inCode) {
                $languageLabel = $codeLanguage !== '' ? '<div class="code-label">' . workflowEscape($codeLanguage) . '</div>' : '';
                $html[] = '<div class="code-block">' . $languageLabel . '<pre><code>' . workflowEscape(implode("\n", $codeLines)) . '</code></pre></div>';
                $inCode = false;
                $codeLines = [];
                $codeLanguage = '';
                continue;
            }

            $flushParagraph();
            $inCode = true;
            $codeLanguage = trim(substr($trimmed, 3));
            $codeLines = [];
            continue;
        }

        if ($inCode) {
            $codeLines[] = $line;
            continue;
        }

        if ($trimmed === '') {
            $flushParagraph();
            continue;
        }

        if (preg_match('/^-{3,}$/', $trimmed) === 1) {
            $flushParagraph();
            $html[] = '<hr>';
            continue;
        }

        if (preg_match('/^(#{1,3})\s+(.+)$/', $trimmed, $matches) === 1) {
            $flushParagraph();
            $level = strlen((string) $matches[1]);
            $html[] = '<h' . $level . '>' . workflowInlineMarkdown((string) $matches[2]) . '</h' . $level . '>';
            continue;
        }

        $paragraph[] = $trimmed;
    }

    if ($inCode) {
        $languageLabel = $codeLanguage !== '' ? '<div class="code-label">' . workflowEscape($codeLanguage) . '</div>' : '';
        $html[] = '<div class="code-block">' . $languageLabel . '<pre><code>' . workflowEscape(implode("\n", $codeLines)) . '</code></pre></div>';
    }

    $flushParagraph();

    return implode("\n", $html);
}

$renderedWorkflow = $workflowMarkdown !== '' ? workflowRenderMarkdown($workflowMarkdown) : '';
$lineCount = $workflowMarkdown !== '' ? count(preg_split('/\R/', trim($workflowMarkdown)) ?: []) : 0;
?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Centaur Strategy Workflow</title>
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
      --gold: #c98f13;
      --blue: #3867d6;
      --rose: #c94b5f;
      --shadow: 0 16px 40px rgba(18, 31, 32, 0.08);
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      background:
        linear-gradient(180deg, rgba(15, 139, 141, 0.08), rgba(244, 247, 245, 0) 34rem),
        var(--bg);
      color: var(--ink);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }

    .shell {
      width: min(1120px, calc(100% - 32px));
      margin: 0 auto;
      padding: 24px 0 44px;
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
      font-size: clamp(30px, 4vw, 56px);
      line-height: 1;
      letter-spacing: 0;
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
      box-shadow: 0 6px 18px rgba(18, 31, 32, 0.05);
      text-decoration: none;
    }

    .button:hover,
    .button:focus-visible {
      border-color: rgba(15, 139, 141, 0.58);
      outline: none;
    }

    .summary {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 18px;
    }

    .summary-item {
      min-height: 86px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.88);
      box-shadow: 0 12px 32px rgba(18, 31, 32, 0.06);
      padding: 14px;
    }

    .summary-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 800;
      letter-spacing: 0.04em;
      text-transform: uppercase;
    }

    .summary-value {
      margin-top: 8px;
      color: var(--ink);
      font-size: 18px;
      font-weight: 850;
      overflow-wrap: anywhere;
    }

    .document {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.94);
      box-shadow: var(--shadow);
      padding: clamp(22px, 4vw, 48px);
    }

    .document h1,
    .document h2,
    .document h3 {
      letter-spacing: 0;
    }

    .document h1 {
      margin: 0 0 18px;
      font-size: clamp(28px, 4vw, 44px);
      line-height: 1.05;
    }

    .document h2 {
      margin: 34px 0 12px;
      color: var(--teal-dark);
      font-size: clamp(21px, 2.3vw, 30px);
      line-height: 1.12;
    }

    .document h3 {
      margin: 28px 0 10px;
      font-size: 20px;
      line-height: 1.18;
    }

    .document p {
      max-width: 76ch;
      margin: 0 0 15px;
      color: #273234;
      font-size: 16px;
      line-height: 1.68;
    }

    .document code {
      border: 1px solid rgba(15, 139, 141, 0.2);
      border-radius: 6px;
      background: #eef5f1;
      color: #0d4e52;
      padding: 0.08rem 0.32rem;
      font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
      font-size: 0.92em;
    }

    .code-block {
      max-width: 100%;
      margin: 16px 0 22px;
      border: 1px solid #d7e1dc;
      border-radius: 8px;
      background: #101819;
      overflow: hidden;
    }

    .code-label {
      border-bottom: 1px solid rgba(255, 255, 255, 0.1);
      padding: 9px 13px;
      color: #a9d7d2;
      font-size: 12px;
      font-weight: 850;
      letter-spacing: 0.06em;
      text-transform: uppercase;
    }

    .code-block pre {
      margin: 0;
      padding: 16px;
      overflow-x: auto;
    }

    .code-block code {
      border: 0;
      border-radius: 0;
      background: transparent;
      color: #eef7f3;
      padding: 0;
      font-size: 14px;
      line-height: 1.62;
      white-space: pre;
    }

    .document hr {
      height: 1px;
      margin: 30px 0;
      border: 0;
      background: var(--line);
    }

    .missing {
      border: 1px solid rgba(201, 75, 95, 0.32);
      border-radius: 8px;
      background: rgba(201, 75, 95, 0.08);
      color: #6e2330;
      padding: 18px;
      font-weight: 760;
    }

    @media (max-width: 820px) {
      .topbar {
        align-items: flex-start;
      }

      .summary {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <main class="shell">
    <div class="topbar">
      <div>
        <p class="eyebrow">Centaur operator workflow</p>
        <h1>Strategy Workflow</h1>
      </div>
      <div class="toolbar">
        <a class="button" href="/workflow.php?raw=1">Raw Markdown</a>
        <?php centaurRenderNavigation('/workflow.php'); ?>
      </div>
    </div>

    <section class="summary" aria-label="Workflow source summary">
      <div class="summary-item">
        <div class="summary-label">Source</div>
        <div class="summary-value">centaur_strategy_workflow.md</div>
      </div>
      <div class="summary-item">
        <div class="summary-label">Updated</div>
        <div class="summary-value"><?= $workflowUpdatedAt !== null ? workflowEscape(date('Y-m-d H:i:s T', $workflowUpdatedAt)) : 'Unavailable' ?></div>
      </div>
      <div class="summary-item">
        <div class="summary-label">Lines</div>
        <div class="summary-value"><?= workflowEscape((string) $lineCount) ?></div>
      </div>
    </section>

    <article class="document">
      <?php if ($renderedWorkflow !== ''): ?>
        <?= $renderedWorkflow ?>
      <?php else: ?>
        <div class="missing">The workflow markdown file could not be read.</div>
      <?php endif; ?>
    </article>
  </main>
</body>
</html>
