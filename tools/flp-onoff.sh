#!/bin/sh
# The pre-registered ON/OFF series (prereg/2026-12-01-flp-onoff-60s.md):
# four FLP legs of MIN minutes, outdoors, off USB, in the order O C C O.
#   O: FLP period 60 s, CFG-PM2 ON/OFF (update 60 s, search 120 s)
#   C: FLP period 5 s,  CFG-PM2 cyclic tracking (update 5 s, search 10 s)
# then CFG-RXM lpMode=1, both 10 s after start_batching; lpMode=0 at the end.
#   flp-onoff.sh [MIN] [OUT] [GRACE_S]   (default 20, /home/ceres/flp-onoff.csv, 120)
# Waits for the cable to be pulled, then GRACE_S to get outdoors. sleep counts
# CLOCK_MONOTONIC, which stops in suspend: every scripted wait is covered by a
# timed kernel wakelock, the same 75 s at the start of every leg. Per leg, the
# CSV gets drain, suspended %, fixes, due fixes; the status file the range of
# the fixes' ages. minutes, mean_ma and due come from the leg's measured wall
# time, not from MIN. Logs with fixes are deleted (flp-probe batch prints no
# coordinates, but nothing positional is kept either way).
set -u
MIN=${1:-20}
OUT=${2:-/home/ceres/flp-onoff.csv}
GRACE=${3:-120}
D=/home/ceres/.local/bin
B=/sys/class/power_supply
PM2_O=b562063b2c00010000000014000060ea0000c0d4010000000000000000000000000000000000000000000000000000000000615d
PM2_C=b562063b2c00010000000014020088130000102700000000000000000000000000000000000000000000000000000000000056d3
RXM1=b5620611020000011a82
RXM0=b5620611020000001981
while [ "$(cat $B/battery/status)" != Discharging ]; do
    echo "flp-onoff 60000000000" > /sys/power/wake_lock
    sleep 20
done
echo "unplugged $(date -u +%FT%TZ); legs end about $(date -u -d @$(( $(date +%s) + GRACE + MIN * 240 + 120 )) +%H:%MZ)" > "$OUT.status"
echo "flp-onoff $(( (GRACE + 20) * 1000000000 ))" > /sys/power/wake_lock
sleep "$GRACE"
systemctl stop gps-nmea-daemon gps-track 2>/dev/null
[ -s "$OUT" ] || echo "leg,condition,start_utc,minutes,charge_mah_delta,mean_ma,suspended_pct,fixes,due,capacity_end,valid" > "$OUT"

leg() {
    n=$1 cond=$2
    if [ "$cond" = O ]; then period=60; pm2=$PM2_O; else period=5; pm2=$PM2_C; fi
    python3 $D/shd-ubx.py off > /dev/null
    echo "flp-onoff 75000000000" > /sys/power/wake_lock
    start=$(date -u +%FT%TZ)
    c0=$(cat $B/bms/charge_now)
    t0=$(date +%s)
    log=/tmp/flp-onoff-$n.log
    $D/flp-probe batch $period $((MIN * 60)) > $log 2>&1 &
    probe=$!
    sleep 10
    python3 $D/shd-ubx.py raw $pm2 >> "$OUT.status" 2>&1
    sleep 2
    python3 $D/shd-ubx.py raw $RXM1 >> "$OUT.status" 2>&1
    wait $probe
    python3 $D/shd-ubx.py raw $RXM0 > /dev/null 2>&1
    c1=$(cat $B/bms/charge_now)
    t1=$(date +%s)
    valid=yes
    [ "$(cat $B/battery/status)" = Discharging ] && [ "$c1" -le "$c0" ] || valid=no-cable
    susp=$(sed -n 's/.*slept_s=\([0-9.]*\) suspended_s=\([0-9.-]*\).*/\2 \1/p' $log | awk '{printf "%.0f", 100 * $1 / $2}')
    fixes=$(grep '^FIX' $log | awk '{print $2}' | sort -u | wc -l)
    mah=$((c0 - c1))
    min=$(awk -v s=$((t1 - t0)) 'BEGIN {printf "%.1f", s / 60}')
    ma=$(awk -v m="$mah" -v s=$((t1 - t0)) 'BEGIN {printf "%.1f", m * 3600 / s}')
    echo "$n,$cond,$start,$min,$mah,$ma,$susp,$fixes,$(((t1 - t0) / period)),$(cat $B/battery/capacity),$valid" >> "$OUT"
    echo "$n $cond ages $(sed -n 's/^FIX .* age=\([0-9.e+-]*\) .*/\1/p' $log | sort -g | sed -n '1p;$p' | tr '\n' ' ')" >> "$OUT.status"
    rm -f $log
}
leg 1 O
leg 2 C
leg 3 C
leg 4 O
python3 $D/shd-ubx.py off > /dev/null
echo "done" >> "$OUT.status"
