#!/bin/sh
# Run the 10x-chat review of PR #29 against issue #15, retrying while the
# global ChatGPT lock is held by another session.
#
# The review is a live ChatGPT conversation, and the project keeps global
# concurrency at 1: while another session is driving ChatGPT, the review
# fails with "busy" instead of waiting. So: run, and if it was busy, wait a
# little and run again.
#
# The exit code is what decides: a run that failed for any other reason is a
# failure of this script, not a review. Only a clean exit is "done".
#
# Usage: scripts/review-pr29.sh [output.md]
set -eu
cd "$(dirname "$0")/.."
OUT="${1:-build/diagnostics/review-iter4.md}"
LOG="${OUT%.md}.log"
mkdir -p "$(dirname "$OUT")"
for attempt in $(seq 1 40); do
  rm -f "$OUT"
  status=0
  10x-chat review --pr 29 --issue 15 --chatgpt-session session-issue-15 \
    --timeout 1800000 --out "$OUT" >"$LOG" 2>&1 || status=$?
  # Only the lock message means "busy". The log also carries the reviewed
  # diff, where the word "busy" appears on its own (BusyPolicy) — matching
  # that would throw away a review that already succeeded.
  if [ "$status" -ne 0 ] && grep -q "is using ChatGPT" "$LOG"; then
    echo "attempt $attempt: busy, waiting"
    sleep 60
    continue
  fi
  if [ "$status" -ne 0 ]; then
    echo "attempt $attempt: the review failed (exit $status)"
    tail -20 "$LOG"
    exit "$status"
  fi
  echo "attempt $attempt: done"
  exit 0
done
echo "gave up: ChatGPT stayed busy"
exit 1
