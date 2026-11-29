# Pre-registration: does injecting public broadcast ephemeris shorten a start without orbit data?

Written 2026-11-29 (see the commit date), before any run of this series.

## Question

On the watch's u-blox M8 (SPG 3.01, protocol 18), after a cold reset (all
receiver data cleared), does injecting current GPS broadcast ephemeris from
public IGS data, with the system time and the last known position, shorten
the time to first fix?

## Setup

- Watch outdoors, kept still at one spot with open sky, set down; same spot
  for the whole series. HAL as shipped (`AGNSS_STRATEGY 5`), AssistNow
  Autonomous left as it is.
- Ephemeris: BKG's merged broadcast file (`tools/brdc-fetch.py`, cached up to
  60 min), encoded by `tools/mga-eph.py` as MGA-INI-TIME-UTC, MGA-INI-POS-LLH
  (when the coords file holds a fix) and one MGA-GPS-EPH per healthy GPS
  satellite. The receiver accepted all 32 such records in a check before the
  series (MGA-ACK infoCode 0).
- Each run: `tools/ttff.py cold [--inject] --timeout 240`: start the HAL,
  wait for a fix, send `CFG-RST` (navBbrMask 0xFFFF), with `--inject` send
  the frames at the first NMEA line at least 0.5 s after the reset, time the
  next fix. Injection time counts in the TTFF. Before the series, one plain
  `cold` run (not counted) so that the coords file and the receiver state are
  the same for the first pair as for the others.
- Why cold and not warm: in a check before the series, injected ephemeris
  survived a warm reset (navBbrMask 0x0001): plain warm runs after an
  injection fixed in 1.9 to 2.7 s, where the morning's warm runs took 21 to
  32 s. A cold reset cleared it (no fix in the following 120 s cold and 90 s
  warm runs).

## Conditions and order

Two conditions, alternating, 5 pairs (10 runs): `cold --inject`, `cold`.
A run recorded `no-initial-fix` is repeated (up to 3 attempts), as in
`tools/aop-series.sh`.

## Measure

TTFF in seconds: from the reset to the first `$xxRMC` with status `A` after
one with status `V`. A run without a fix within 240 s counts as 240 and is
flagged. Also recorded: satellites used and HDOP at the fix. No positions.

## Predictions

- cold with injection: median below 10 s.
- cold without injection: median 25 to 40 s (the morning: 27.9 to 34.8 s).

## Analysis and decision rule

Medians, minimum and maximum per condition; per pair, "inject < plain",
sign test (5 of 5: p = 0.031 one-sided).

- If the median with injection is at least 10 s below the median without, and
  no run with injection times out: injection becomes the default of
  `gps-nmea-daemon` (fetch and inject at session start when the cached
  ephemeris is fresh enough).
- Otherwise: no change; the result is reported as is.

## Known limits

N = 5 per condition; sky and multipath change during the series (the
alternation spreads that across conditions); GPS only (GLONASS satellites are
tracked but not assisted); a cold reset also clears the almanac, which a real
start hours later would still have, so both arms are slower than a real start.
