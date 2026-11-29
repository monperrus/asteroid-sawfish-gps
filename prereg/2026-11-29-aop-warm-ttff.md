# Pre-registration: does AssistNow Autonomous shorten a warm start?

Written 2026-11-29 at 09:17 CET (see the commit date), before any run of this series.

## Question

On the watch's u-blox M8 (SPG 3.01, protocol 18), with no network assistance
available, does AssistNow Autonomous (AOP) shorten the time to first fix after
a **warm** start, i.e. with the ephemeris gone but almanac, time and position
kept, the situation a few hours after the last use?

## Setup

- Watch outdoors, kept still at one spot with open sky, on the wrist or set
  down; the operator notes which.
- HAL as shipped (`AGNSS_STRATEGY 5`, which never touches AOP); AOP set per
  run with `CFG-NAVX5` (version 2, mask aop, `aopCfg.useAOP` 1 or 0), which
  the receiver acknowledged (ACK-ACK 06 23) in a check before the series.
- Warm-up: one HAL session of 21 min with AOP on, started 09:16, so that the
  receiver computes AOP orbit data for the satellites it tracks (the cold
  resets earlier that morning cleared it).
- Each run: `tools/ttff.py RESET --aop on|off --timeout 240`: start the HAL,
  wait for a fix, set AOP, send `CFG-RST` (`warm`: navBbrMask 0x0001,
  ephemeris only, AOP data kept; `cold`: 0xFFFF), time the next fix.

## Conditions and order

Three conditions, in this fixed order, repeated 5 times (15 runs):

1. `warm --aop on`
2. `warm --aop off`
3. `cold --aop on`

## Measure

TTFF in seconds: from the reset to the first `$xxRMC` with status `A` after
one with status `V`. A run without a fix within 240 s counts as 240 and is
flagged. Also recorded: satellites used and HDOP at the fix. No positions.

## Predictions

- warm with AOP on: median at least 5 s below warm with AOP off.
- cold: median above both warm conditions (cold is 32 to 47 s so far).

## Analysis and decision rule

Medians, minimum and maximum per condition. Pairing each cycle's two warm
runs, a sign test on "on < off" (5 of 5 pairs: p = 0.031 one-sided).

- If the median of warm-on is at least 5 s below warm-off, and warm-on has no
  timeout: AOP becomes the default (the GPS daemon sends `CFG-NAVX5` with
  `useAOP=1` at start, or runs with `AGNSS_STRATEGY 1`).
- Otherwise: no change to the default; the result is reported as is.

## Known limits

N = 5 per condition; sky and multipath change during the 30 to 40 min of the
series (the fixed rotation spreads that across conditions); AOP data covers
only the satellites tracked during the warm-up; a warm reset keeps the last
position and time, as a real "hours later" start would, but the real case
also has an older position.

## Deviations

- 2026-11-29 10:30, before any run of the series had produced data: the
  first attempt froze in its warm-up, because the watch suspends with the
  screen off and nothing held it awake. It was stopped, and no series run
  was recorded. The series is restarted with `tools/aop-series.sh`. It holds
  a wakelock throughout, runs the warm-up itself, starting at the restart
  rather than at 09:16, and times on `CLOCK_BOOTTIME`. Conditions, order,
  measure and decision rule are unchanged.
- 2026-11-29 11:20: the second attempt (warm-up 10:28-10:50, runs from
  10:50) produced 3 rows, `timeout 240` each, that measured nothing: no
  session reached the initial fix within 300 s, so the reset was never sent
  (the receiver saw 26 satellites at up to 41 dB-Hz at 11:06, then fixed
  hot in 0.9 s with 11 satellites a few minutes later; the cause of the bad
  spell is unknown). These rows are excluded, kept in
  `ttff-series-attempt2.csv` on the watch. `ttff.py` now records such a run
  as `no-initial-fix` (exit 3) instead of `timeout`, and `aop-series.sh`
  repeats it, up to 3 attempts. The series restarts from the warm-up;
  conditions, order, measure and decision rule are unchanged.
