#!/bin/sh
# flp-timeline.sh PERIOD_S SECONDS OUT [GRACE_S]: one FLP session through the HAL,
# off USB, with the HAL's on/off events (logcat: shd, huawei-flp; no positions),
# hub messages sampled every 10 s of awake time, drain and suspended %.
# Waits for the cable to be pulled, then GRACE_S. Only a 75 s wakelock at start,
# and 30 s at the end: the end is taken when flp-probe exits (its alarm wakes
# the watch), not by a loop whose sleep stalls in suspend.
# Don't log in to the watch while it runs (an ssh session wakes it): wait for
# OUT.done with a timer, not by polling.
P=$1 T=$2 O=$3 GRACE=${4:-180}
# PERIOD is in seconds (flp-probe batch PERIOD_S); 60000 once meant a 16.7 h period.
[ "$P" -ge 1 ] && [ "$P" -le 3600 ] || { echo "flp-timeline: PERIOD $P: seconds, 1..3600" >&2; exit 2; }
B=/sys/class/power_supply
rm -f $O.done
while [ "$(cat $B/battery/status)" != Discharging ]; do
    echo "flp-timeline 60000000000" > /sys/power/wake_lock; sleep 20
done
echo "unplugged $(date -u +%FT%TZ)" > $O.status
echo "flp-timeline $(( (GRACE + 20) * 1000000000 ))" > /sys/power/wake_lock
sleep "$GRACE"
systemctl stop gps-nmea-daemon gps-track 2>/dev/null
python3 /home/ceres/.local/bin/shd-ubx.py off > /dev/null
/system/bin/logcat -c
/system/bin/logcat -v monotonic -s shd:D huawei-flp:V > $O.logcat 2>/dev/null &
lc=$!
echo "flp-timeline 75000000000" > /sys/power/wake_lock
c0=$(cat $B/bms/charge_now); t0=$(date +%s); a0=$(awk '/^mcu_commu/{print $2, $4}' /sys/kernel/debug/wakeup_sources)
/home/ceres/.local/bin/flp-probe batch $P $T > $O.probe 2>&1 &
fp=$!
: > $O.mcu
while :; do
  echo "$(cut -d' ' -f1 /proc/uptime) $(awk '/^mcu_commu/{print $2, $4}' /sys/kernel/debug/wakeup_sources)" >> $O.mcu
  sleep 10
done &
sm=$!
wait $fp
echo "flp-timeline 30000000000" > /sys/power/wake_lock
c1=$(cat $B/bms/charge_now); t1=$(date +%s); a1=$(awk '/^mcu_commu/{print $2, $4}' /sys/kernel/debug/wakeup_sources)
kill $sm
sleep 2; kill $lc
susp=$(sed -n 's/.*slept_s=\([0-9.]*\) suspended_s=\([0-9.-]*\).*/\2 \1/p' $O.probe | awk '{printf "%.0f", 100 * $1 / $2}')
fixes=$(grep '^FIX' $O.probe | awk '{print $2}' | sort -u | wc -l)
echo "end $(date -u +%FT%TZ) status=$(cat $B/battery/status) seconds=$((t1 - t0)) mah=$((c0 - c1)) mcu_start=$a0 mcu_end=$a1 suspended_pct=$susp fixes=$fixes" >> $O.status
grep -E "Active|Deactive|timer|location data|report .* locations|flush complete" $O.logcat | grep -v "SV data" > $O.events
grep -v '^FIX' $O.probe > $O.probe.nofix; rm -f $O.probe
echo "done" > $O.done
