#!/bin/bash
# Cap Centaur log files so long-running services cannot fill the disk.
#
# Copy-truncate rotation: when a log exceeds MAX_MB, its contents are gzipped to
# <log>.1.gz (older archives shift to .2/.3, the oldest beyond KEEP is removed)
# and the live file is truncated in place. Every writer here appends (shell
# `>>` or Python open(..., "a")), so they continue at the new end without a
# restart; lines written during the brief copy window may be lost.
#
# Logs are operator diagnostics only; trading evidence lives in PostgreSQL.
# Scheduled hourly from the user crontab (see docs/DECISION_LOG.md, 2026-11-28).
set -uo pipefail

MAX_MB="${CENTAUR_LOG_MAX_MB:-50}"
KEEP="${CENTAUR_LOG_KEEP:-3}"
PROJECT_ROOT="${CENTAUR_PROJECT_ROOT:-/Volumes/Bob/www/ghostfrog-centaur}"
LOCK_DIR="/tmp/ghostfrog-centaur-rotate-logs.lock"

LOGS=(
  "$HOME/centaur_control_wrapper.log"
  "$HOME/.centaur/runtime/control_tick.log"
  "$HOME/.centaur/runtime/dashboard_api.log"
  "$PROJECT_ROOT/logs/test_monitor.log"
  "$PROJECT_ROOT/logs/research_lab.log"
  "$PROJECT_ROOT/.runtime/autonomous_learning_worker/worker.log"
  "$PROJECT_ROOT/.runtime/threshold_advisor_worker/worker.log"
  "$PROJECT_ROOT/.runtime/slow_enrichment_queue/worker.log"
  "$PROJECT_ROOT/.runtime/research_god_cycle_worker/worker.log"
  "/tmp/centaur_test_monitor_cron.log"
  "/tmp/centaur_launchctl_kick.log"
)

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "[$(date)] rotate_logs: another rotation is running; skipping"
  exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

max_bytes=$((MAX_MB * 1024 * 1024))
for log in "${LOGS[@]}"; do
  [ -f "$log" ] || continue
  size=$(stat -f %z "$log" 2>/dev/null || echo 0)
  [ "$size" -gt "$max_bytes" ] || continue

  rm -f "$log.$KEEP.gz"
  for ((i = KEEP - 1; i >= 1; i--)); do
    [ -f "$log.$i.gz" ] && mv "$log.$i.gz" "$log.$((i + 1)).gz"
  done
  if gzip -c "$log" > "$log.1.gz.tmp"; then
    mv "$log.1.gz.tmp" "$log.1.gz"
    : > "$log"
    echo "[$(date)] rotate_logs: rotated $log ($((size / 1024 / 1024)) MB) -> $log.1.gz"
  else
    rm -f "$log.1.gz.tmp"
    echo "[$(date)] rotate_logs: ERROR compressing $log; left in place"
  fi
done
