#!/bin/sh
# The daily jobs, for cron on Linux. It works from any folder. Setup: docs/DAILY_JOBS.md
# To add a job, add its command name to JOBS, for example:
#   JOBS="run_subscriptions send_overdue_reminders confirm_completed_jobs archive_tickets"
JOBS="run_subscriptions"

cd "$(dirname "$0")/.." || exit 1
PYTHON="${PYTHON:-.venv/bin/python}"          # another virtual environment: PYTHON=/path/to/python daily_jobs.sh
mkdir -p logs
LOG="logs/daily_jobs.log"
failed=0
for job in $JOBS; do
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') $job" >> "$LOG"
  if "$PYTHON" manage.py "$job" >> "$LOG" 2>&1; then echo "--- $job finished" >> "$LOG"
  else echo "--- $job FAILED" >> "$LOG"; failed=1; fi
done
exit $failed
