#!/bin/sh
# FLP batching legs, off USB, screen off, no wakelock (root, on the watch;
# start it detached: systemd-run --unit=flp-power flp-power.sh).
#
#   flp-power.sh [MINUTES_PER_LEG] [OUT]      (default 20, /home/ceres/flp-power.csv)
#
# Legs: every 5 s; every 5 s with FLP_BATCH_WAKEUP_ON_FIFO_FULL; every 30 s.
# Per leg: charge_now delta (coulomb counter, mAh), time suspended (from
# flp-probe: BOOTTIME minus MONOTONIC), suspend entries (dmesg), fixes
# delivered. Nothing here samples during a leg, so nothing wakes the watch.
# CSV: leg,start_utc,minutes,charge_mah_delta,mean_ma,suspended_pct,suspends,fixes,capacity_end
set -u
MIN=${1:-20}
OUT=${2:-/home/ceres/flp-power.csv}
B=/sys/class/power_supply
P=$(dirname "$0")/flp-probe
systemctl stop gps-nmea-daemon
# start from a clean hub: an earlier GPS session can leave the receiver on (README, Power)
python3 "$(dirname "$0")/shd-ubx.py" off > /dev/null
[ -s "$OUT" ] || echo "leg,start_utc,minutes,charge_mah_delta,mean_ma,suspended_pct,suspends,fixes,capacity_end" > "$OUT"
[ "$(cat $B/battery/status)" = Discharging ] || { echo "flp-power: not discharging (on a charger?)" >&2; exit 1; }

leg() {
    name=$1 period=$2 flag=$3
    start=$(date -u +%FT%TZ)
    c0=$(cat $B/bms/charge_now)
    s0=$(dmesg | grep -c 'PM: suspend entry')
    # shellcheck disable=SC2086  # flag is empty or one option
    log=$("$P" batch "$period" $((MIN * 60)) $flag 2>&1)
    c1=$(cat $B/bms/charge_now)
    s1=$(dmesg | grep -c 'PM: suspend entry')
    susp=$(echo "$log" | sed -n 's/.*slept_s=\([0-9.]*\) suspended_s=\([0-9.-]*\).*/\2 \1/p' | awk '{printf "%.0f", 100 * $1 / $2}')
    fixes=$(echo "$log" | grep '^FIX' | awk '{print $2}' | sort -u | wc -l)
    mah=$((c0 - c1))
    ma=$(awk -v m="$mah" -v t="$MIN" 'BEGIN {printf "%.1f", m * 60 / t}')
    echo "$name,$start,$MIN,$mah,$ma,$susp,$((s1 - s0)),$fixes,$(cat $B/battery/capacity)" >> "$OUT"
}

leg p5 5 ""
leg p5-fifo 5 --wakeup-on-full
leg p30 30 ""
echo "done" >> "$OUT.status"
