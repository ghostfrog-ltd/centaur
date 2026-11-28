#!/bin/bash
# Nightly Research Lab run (research-only: no orders, no approvals, no heartbeat changes).
#
# 1. Incrementally top up stored bars (each backfill resumes from the latest
#    stored bar per symbol; upserts only, never deletes).
# 2. Run the lab: search -> strict judge -> one-shot lockbox -> forward watch.
# 3. Print the report.
#
# Pause by creating .runtime/research_lab.disabled. Overlapping runs are skipped.
# Scheduled from the user crontab (see docs/RESEARCH_TOOLING.md, "Research Lab").
set -uo pipefail

PROJECT_ROOT="${CENTAUR_PROJECT_ROOT:-/Volumes/Bob/www/ghostfrog-centaur}"
RUNTIME_MINUTES="${CENTAUR_RESEARCH_LAB_MINUTES:-45}"
LOCK_DIR="/tmp/ghostfrog-centaur-research-lab.lock"
PY="$PROJECT_ROOT/.venv-mac/bin/python"

cd "$PROJECT_ROOT" || exit 1
if [ -f "$PROJECT_ROOT/.runtime/research_lab.disabled" ]; then
  echo "[$(date)] research_lab: disabled by .runtime/research_lab.disabled; skipping"
  exit 0
fi
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "[$(date)] research_lab: previous run still active; skipping"
  exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

quiet() { grep -v -E "_db_diagnostic" | tail -5; }

echo "[$(date)] research_lab: topping up crypto 1Hour bars"
"$PY" main.py --backfill-crypto-historical-bars --timeframes 1Hour --years 3 2>&1 | quiet
echo "[$(date)] research_lab: topping up equity 15Min bars"
"$PY" main.py --backfill-alpaca-equity-bars --timeframes 15Min,1Day --years 1 2>&1 | quiet
echo "[$(date)] research_lab: running lab for up to ${RUNTIME_MINUTES} minutes"
"$PY" main.py --research-lab-run --max-runtime-minutes "$RUNTIME_MINUTES" 2>&1 | grep -v -E "_db_diagnostic"
echo "[$(date)] research_lab: done"
