#!/bin/sh
# What a GPS session costs, off USB, screen off, watch untouched (root, on the
# watch; start it detached: systemd-run --unit=gps-power gps-power.sh).
#
#   gps-power.sh [MINUTES_PER_LEG] [OUT]      (default 20, /home/ceres/gps-power.csv)
#
# Legs, in this order: awake (wakelock, no GPS), gps (wakelock, gps-nmea-daemon
# tracking), awake, gps. "awake" prices keeping the watch out of suspend, as a
# recording app must; gps minus awake prices the receiver and the HAL reader.
# The idle floor (no wakelock, the watch suspends) is not a leg: at ~3 mA it is
# below what 20 minutes of the coulomb counter resolve (battery-tests.md).
# Per leg: charge_now delta (mAh) and the mean of current_now sampled every 10 s
# (sampling is free here: the wakelock keeps the watch awake anyway).
# One CSV line per leg: leg,start_utc,minutes,charge_mah_delta,mean_ma,min_ma,max_ma,capacity_end
set -u
MIN=${1:-20}
OUT=${2:-/home/ceres/gps-power.csv}
B=/sys/class/power_supply/bms
LOCK=gps-power
echo "$LOCK" > /sys/power/wake_lock
trap 'systemctl stop gps-nmea-daemon; echo "$LOCK" > /sys/power/wake_unlock' EXIT
trap 'exit 1' INT TERM HUP
[ -s "$OUT" ] || echo "leg,start_utc,minutes,charge_mah_delta,mean_ma,min_ma,max_ma,capacity_end" > "$OUT"

leg() {
    name=$1
    if [ "$name" = gps ]; then
        systemctl start gps-nmea-daemon
    else
        systemctl stop gps-nmea-daemon
        # a stopped session can leave the receiver on in the hub (README, Power)
        python3 "$(dirname "$0")/shd-ubx.py" off > /dev/null
    fi
    sleep 30   # let the switch settle before counting
    start=$(date -u +%FT%TZ)
    c0=$(cat $B/charge_now)
    n=0 sum=0 lo=999999 hi=0
    end=$(( $(date +%s) + MIN * 60 ))
    while [ "$(date +%s)" -lt "$end" ]; do
        ma=$(( -$(cat $B/current_now) / 1000 ))
        sum=$((sum + ma)); n=$((n + 1))
        [ "$ma" -lt "$lo" ] && lo=$ma
        [ "$ma" -gt "$hi" ] && hi=$ma
        sleep 10
    done
    c1=$(cat $B/charge_now)
    echo "$name,$start,$MIN,$((c0 - c1)),$((sum / n)),$lo,$hi,$(cat /sys/class/power_supply/battery/capacity)" >> "$OUT"
}

[ "$(cat /sys/class/power_supply/battery/status)" = Discharging ] || { echo "gps-power: not discharging (on a charger?)" >&2; exit 1; }
leg awake
leg gps
leg awake
leg gps
echo "done" >> "$OUT.status"
