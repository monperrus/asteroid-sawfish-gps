# Pre-registration: does our own on/off cycle (no HAL) draw less than the vendor HAL's on a worn day at one fix per 120 s?

Written 2026-12-08 (see the commit date), before the run.

## Question

On a worn day at one fix per 120 s, the vendor FLP HAL drew 14.1 mA (2026-12-05,
key-corrected 13.3 mA; receiver at its defaults) and 12.2 mA (2026-12-06,
key-corrected 12.0 mA, ON/OFF power save). `gps-track --backend shd` replaces the
HAL with `shd_client.py`'s cycle: the hub's batched location (0x2d) on until the
first location record or 120 s, then 0x2d and 0x25 off and the watch asleep
until the next due time, woken by one `CLOCK_BOOTTIME_ALARM` timer. On the watch
(2026-12-08, indoors, on USB) the hub was on 5 to 6 s per cycle. Does it draw
less on a comparable worn day, with as many fixes?

## Setup

- A worn day, off USB for at least 6 h; Bluetooth off; the wake-floor patches
  in; no ssh login while off USB.
- `/etc/gps-track.conf`: `period = 120`, `backend = shd`, `cap = 120`,
  `accuracy = 0` (the first location, as the HAL keeps), `mode = none`.
  `collect` does not apply. `shd-time.timer` active (the hub's clock).
- Controls: the 2026-12-05 and 2026-12-06 days above (README "A worn day",
  "ON/OFF power save on a worn day").

## Measure

As for 2026-12-06, over the longest off-USB stretch with Bluetooth off:
- mean drain in mA from the coulomb counter (primary);
- key-corrected drain: mean mA minus (seconds awake in `mp2661_chg_stat_irq`
  wakes × 58.6 mA / stretch length);
- fixes delivered against due (stretch / 120 s), from the GPX;
- RTC-alarm wakes per hour, suspended %; on time per cycle (median, from the
  day log's `CYCLE on=` lines); accuracy median.

Step 4a checks (plan-gps-hal-free-client.md), over the first 30 min off USB:
RTC-alarm wakes about one per cycle (15 ± 5), no `flp-probe-hal` aborts, no
`flp-probe` process.

## Prediction

- The key-corrected drain is at least 2 mA below 2026-12-05's (≤ 11.3 mA).
- At least 65 % of the due fixes are delivered.

## Decision rule

- Both hold: `backend = shd` becomes the setting in `systemd/gps-track.conf`
  and the plan goes on to step 5 (the default switched).
- Lower drain but under 65 % of fixes: keep `hal`, record the trade, and look at
  the cap and the missed cycles.
- Not 2 mA lower: keep `hal` for now, record it; the cycle's on time and wakes
  per cycle say where the drain is.
- One day against two: worn days differ in sky, movement and use, so the result
  is reported with every day's numbers, not as significant.
