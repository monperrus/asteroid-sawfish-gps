#!/bin/sh
# Outdoor FLP legs at 5 s, off USB, screen off: a control leg, then the same
# with receiver power save (CFG-PM2 44-byte cyclic tracking + CFG-RXM lpMode=1)
# sent through shd 10 s after start_batching. A 60 s reader on shdgpsdata
# during the power-save leg shows whether the receiver ACKs the frames.
# Per leg, the status file gets the range of the fixes' ages (delivery minus
# timestamp): between 0 and the leg length once the hub's clock is set.
#   flp-psm.sh [MINUTES_PER_LEG] [OUT] [GRACE_S]   (default 10, /home/ceres/flp-psm.csv, 120)
# Waits for the cable to be pulled, then GRACE s (default 120) to get outdoors.
# sleep counts CLOCK_MONOTONIC, which stops in suspend: every scripted wait is
# covered by a timed kernel wakelock (the same 75 s in both legs).
set -u
MIN=${1:-10}
OUT=${2:-/home/ceres/flp-psm.csv}
GRACE=${3:-120}
D=/home/ceres/.local/bin
B=/sys/class/power_supply
PM2=b562063b2c00010000000014020088130000102700000000000000000000000000000000000000000000000000000000000056d3
RXM1=b5620611020000011a82
RXM0=b5620611020000001981
# a 60 s timed wakelock per poll keeps the watch awake until the unplug is seen
while [ "$(cat $B/battery/status)" != Discharging ]; do
    echo "flp-psm 60000000000" > /sys/power/wake_lock
    sleep 20
done
echo "unplugged $(date -u +%FT%TZ); legs end about $(date -u -d @$(( $(date +%s) + GRACE + MIN * 120 + 60 )) +%H:%MZ)" > "$OUT.status"
echo "flp-psm $(( (GRACE + 20) * 1000000000 ))" > /sys/power/wake_lock
sleep "$GRACE"
systemctl stop gps-nmea-daemon
python3 $D/shd-ubx.py off > /dev/null
[ -s "$OUT" ] || echo "leg,start_utc,minutes,charge_mah_delta,mean_ma,suspended_pct,fixes,capacity_end,valid" > "$OUT"

leg() {
    name=$1 psm=$2
    echo "flp-psm 75000000000" > /sys/power/wake_lock
    start=$(date -u +%FT%TZ)
    c0=$(cat $B/bms/charge_now)
    $D/flp-probe batch 5 $((MIN * 60)) > /tmp/flp-$name.log 2>&1 &
    probe=$!
    if [ "$psm" = 1 ]; then
        python3 - > /tmp/psm-rx.bin <<'PY' &
import socket, sys, time
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect("/dev/socket/shdgpsdata")
s.settimeout(1.0)
end = time.monotonic() + 60
while time.monotonic() < end:
    try:
        b = s.recv(4096)
    except socket.timeout:
        continue
    if not b:
        break
    sys.stdout.buffer.write(b)
PY
        rx=$!
        sleep 10
        python3 $D/shd-ubx.py raw $PM2 >> "$OUT.status" 2>&1
        sleep 2
        python3 $D/shd-ubx.py raw $RXM1 >> "$OUT.status" 2>&1
        wait $rx
        python3 /tmp/ack-scan.py /tmp/psm-rx.bin | grep -v PVT >> "$OUT.status" 2>&1
        rm -f /tmp/psm-rx.bin
    fi
    wait $probe
    [ "$psm" = 1 ] && python3 $D/shd-ubx.py raw $RXM0 >> "$OUT.status" 2>&1
    c1=$(cat $B/bms/charge_now)
    # plugged in at the end, or charge went up: the delta measures the charger
    valid=yes
    [ "$(cat $B/battery/status)" = Discharging ] && [ "$c1" -le "$c0" ] || valid=no-cable
    log=/tmp/flp-$name.log
    susp=$(sed -n 's/.*slept_s=\([0-9.]*\) suspended_s=\([0-9.-]*\).*/\2 \1/p' $log | awk '{printf "%.0f", 100 * $1 / $2}')
    fixes=$(grep '^FIX' $log | awk '{print $2}' | sort -u | wc -l)
    mah=$((c0 - c1))
    ma=$(awk -v m="$mah" -v t="$MIN" 'BEGIN {printf "%.1f", m * 60 / t}')
    echo "$name,$start,$MIN,$mah,$ma,$susp,$fixes,$(cat $B/battery/capacity),$valid" >> "$OUT"
    # fix timestamps against delivery (the hub's clock, set by shd-time.py): age range in s
    echo "$name ages $(sed -n 's/^FIX .* age=\([0-9.e+-]*\) .*/\1/p' $log | sort -g | sed -n '1p;$p' | tr '\n' ' ')" >> "$OUT.status"
    rm -f $log
}
leg p5 0
leg p5-psm 1
python3 $D/shd-ubx.py off > /dev/null
echo "done" >> "$OUT.status"
