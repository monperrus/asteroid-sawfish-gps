#!/bin/sh
# The pre-registered series (prereg/2026-11-29-ephemeris-injection.md), root,
# on the watch: one plain cold run (not counted), then 5 pairs of
# cold --inject, cold, appended to CSV. Holds the wakelock `inject-series`
# throughout. Progress in /run/inject-series.status.
#   inject-series.sh [CSV]        (default /home/ceres/inject-series.csv)
set -u
BIN=$(dirname "$0")
CSV=${1:-/home/ceres/inject-series.csv}
STATUS=/run/inject-series.status
echo inject-series > /sys/power/wake_lock
trap 'echo inject-series > /sys/power/wake_unlock' EXIT
trap 'exit 1' INT TERM HUP

echo "lead-in start $(date -u +%FT%TZ)" > "$STATUS"
python3 "$BIN/ttff.py" cold --timeout 240 --csv /home/ceres/inject-leadin.csv >> "$STATUS" 2>&1
echo "series start $(date -u +%FT%TZ)" >> "$STATUS"
i=1
while [ "$i" -le 5 ]; do
    for run in "cold --inject" "cold"; do
        # a run without a fix before its reset measured nothing (exit 3):
        # repeat it, up to 3 attempts; the CSV keeps every line
        n=1
        while :; do
            # shellcheck disable=SC2086  # run holds the reset and the option
            python3 "$BIN/ttff.py" $run --timeout 240 --csv "$CSV" >> "$STATUS" 2>&1
            rc=$?
            if [ "$rc" -ne 3 ] || [ "$n" -ge 3 ]; then break; fi
            n=$((n + 1))
        done
    done
    i=$((i + 1))
done
echo "series end $(date -u +%FT%TZ)" >> "$STATUS"
