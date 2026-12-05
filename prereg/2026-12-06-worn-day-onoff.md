# Pre-registration: does ON/OFF power save lower the drain of a worn GPS day at one fix per 120 s?

Written 2026-12-05 (see the commit date), before the run.

## Question

The worn day of 2026-12-05 (README "A worn day") drew 14.1 mA off USB with `gps-track` at period
120 s, hourly collection, `mode none` (no power-save frame, the receiver at the HAL's defaults). The
AP was awake 2.6 % of the time; about 10 mA above the 2.4 mA idle floor is the receiver and the hub.
Does sending the ON/OFF power-save frames (`mode onoff`) lower it on a comparable worn day?

## Setup

- 2026-12-06, worn, off USB for at least 6 h; Bluetooth off; the wake-floor patches in; no ssh login
  while off USB.
- `/etc/gps-track.conf`: `period = 120`, `collect = 3600`, `mode = onoff` (CFG-PM2 v1 ON/OFF, update 60 s,
  search 120 s, then CFG-RXM lpMode=1, after the start and after every collection; the frame
  is the one in `tools/gps-track.py`). Nothing else changed from 2026-12-05.
- The control is the 2026-12-05 day: 14.1 mA, 97.4 % suspended, 195 of 267 due fixes (73 %);
  27 power-key wakes, 436 s awake, so key-corrected 14.1 − 436 × 58.6 / 33300 = 13.3 mA.

## Measure

From `battery-logger` and the `wake-logger` kernel log, over the longest off-USB stretch:
- mean drain in mA from the coulomb counter (primary);
- drain without the power-key wakes: mean mA minus (seconds awake in `mp2661_chg_stat_irq` wakes ×
  58.6 mA / stretch length), since the wearer's looks at the watch differ between days;
- fixes delivered against due (stretch / 120 s), from the GPX;
- RTC-alarm wakes per hour, suspended %.

## Prediction

- The key-corrected drain is at least 1.5 mA below 2026-12-05's key-corrected drain.
- At least 65 % of the due fixes are delivered.

## Decision rule

- Both hold: `mode = onoff` becomes the setting in `systemd/gps-track.conf`.
- Lower drain but under 65 % of fixes: keep `none`, record the trade.
- Not 1.5 mA lower: keep `none`, and record that the receiver's power save does not pay under the
  HAL's own duty cycle at 120 s.
- One day against one day: worn days differ in sky, movement and use, so the result is reported with
  both days' numbers, not as significant.
