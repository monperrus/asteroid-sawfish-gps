#!/bin/sh
# The pre-registered series (prereg/2026-11-29-aop-warm-ttff.md), root, on the
# watch: a 21 min warm-up session with AssistNow Autonomous on, then 5
# rotations of warm/AOP on, warm/AOP off, cold/AOP on, appended to CSV.
# Holds the wakelock `aop-series` throughout: with the screen off the watch
# suspends, which froze the first attempt (2026-11-29) in its warm-up.
# Progress in /run/aop-series.status.
#   aop-series.sh [CSV]        (default /home/ceres/ttff-series.csv)
set -u
BIN=$(dirname "$0")
CSV=${1:-/home/ceres/ttff-series.csv}
STATUS=/run/aop-series.status
echo aop-series > /sys/power/wake_lock
trap 'echo aop-series > /sys/power/wake_unlock' EXIT
trap 'exit 1' INT TERM HUP

echo "warm-up start $(date -u +%FT%TZ)" > "$STATUS"
python3 "$BIN/ttff.py" none --aop on --timeout 240 --csv /home/ceres/ttff-warmup.csv >> "$STATUS" 2>&1
"$BIN/gps-smoketest" 1260 > /dev/null 2>&1
echo "series start $(date -u +%FT%TZ)" >> "$STATUS"
i=1
while [ "$i" -le 5 ]; do
    for run in "warm --aop on" "warm --aop off" "cold --aop on"; do
        # a run without a fix before its reset measured nothing (exit 3):
        # repeat it, up to 3 attempts; the CSV keeps every line
        n=1
        while :; do
            # shellcheck disable=SC2086  # run holds the reset and the --aop option
            python3 "$BIN/ttff.py" $run --timeout 240 --csv "$CSV" >> "$STATUS" 2>&1
            rc=$?
            if [ "$rc" -ne 3 ] || [ "$n" -ge 3 ]; then break; fi
            n=$((n + 1))
        done
    done
    i=$((i + 1))
done
echo "series end $(date -u +%FT%TZ)" >> "$STATUS"
