# asteroid-sawfish-gps

Everything known about GPS on the Huawei Watch 2 (`sawfish`, and its 4G
variant `sawshark`) running [AsteroidOS](https://asteroidos.org/): the
receiver, how Linux reaches it, assistance, time to first fix, and the tools
to drive it. Companion of the LTE and audio repositories (asteroid-sawfish-lte,
[asteroid-sawfish-audio](https://github.com/monperrus/asteroid-sawfish-audio)).

GPS works: outdoors the watch gets fixes at 1 Hz with GPS and GLONASS, a few
seconds after start when it was used recently, about 30 s or (under a weaker
sky) minutes after its orbit data expired or was cleared, and about 5 s in
that case too when the watch injects public broadcast ephemeris fetched over
its network.

## The receiver

A **u-blox M8**, polled with `UBX-MON-VER` (`tools/shd-ubx.py mon-ver`):

| | |
|---|---|
| software | `ROM CORE 3.01 (107888)`, firmware `SPG 3.01` |
| hardware | `00080000` |
| protocol | 18.00 |
| GNSS | GPS, GLONASS, Galileo, BeiDou; SBAS, IMES, QZSS |

The vendor HAL's `/system/etc/u-blox.conf` agrees (`RECEIVER_GENERATION 8`).
Frames sent to it must use the protocol 18.00 layouts. `CFG-PM2`, for
example, is NAKed when its version byte does not match its length (44 bytes
for version 1, 48 for version 2); see `docs/shd-protocol.md`, "Frames for a
protocol 18.00 receiver".
The receiver keeps ephemeris, almanac, time and position through HAL stops
and a sensor-hub power cycle, as if on a backup supply, so most sessions are
hot starts.

## How Linux reaches it

```
gps-smoketest / app (libhybris)  ──►  gps.default.so (u-blox HAL)
                                         │ unix sockets /dev/socket/shdctl, shdgpsdata
                                         ▼
                                       shd (/system/bin/shd)  ──SPI /dev/spidev0.0──►  sensor-hub MCU  ──►  u-blox M8
```

- The HAL must run as root. The working HAL bridge (a Qt plugin, the headless
  `gps-smoketest`, a root NMEA daemon on `127.0.0.1:10110`, the QML test app)
  is in the watch prototypes repository, `app-gps-test/`.
- No process but `shd` holds a device for the GNSS. `/dev/ttyHS0` is the
  Bluetooth UART, not the GNSS.
- GPS does not depend on the modem: fixes with the Q6 DSP off.
- Commands reach the receiver through `shd`'s control socket as 1044-byte
  records carrying one UBX frame: [docs/shd-protocol.md](docs/shd-protocol.md)
  (how it was found: [sawfish-shd](https://github.com/monperrus/sawfish-shd)).
  Any root process can send them, which is how this repository resets the
  receiver and polls it.
- Every NMEA sentence reaches the HAL's client 1.08 s after the time stamped
  in it (constant over 39 fixes, 2026-11-29): the path through the hub and
  `shd`. A hot start's first fix arrives 1.1 s after the HAL starts, so its
  stamp is within about 0.1 s of the start, consistent with the receiver
  keeping its solution running between HAL sessions.
- With the screen off the watch suspends within seconds, and a HAL session
  then delivers nothing until the next wake-up: anything that records
  positions must hold a wakelock (`/sys/power/wake_lock`).
- `gps-nmea-daemon` (watch repository, `app-gps-test/`) injects public
  broadcast ephemeris at each HAL start by default (see Assistance), and logs
  every start to `~/.local/share/gps-face/starts.csv`:
  `utc_start,idle_s,inject,ttff_s,used`, no positions.
- The vendor image also has a fused-location HAL, `flp.default.so`, which
  batches fixes in the sensor hub: see [Batched location](#batched-location-flp).
- The HAL's `delete_aiding_data` does nothing to the receiver; use
  `tools/shd-ubx.py reset cold` instead. The kernel's MCU GPIO driver
  (`/proc/mcu/gpio_senser_power`, `gpio_mcu_reset`, `gpio_mcu_boot0`; GPIOs
  98, 99, 41) has no GNSS-specific line.

## Assistance

| Service | Status on this watch |
|---|---|
| AssistNow Online/Offline (XTRA, MGA) | dead: the vendor token is expired, and u-blox issues no new tokens since 2025-06-03 (end of support 2026-05-31) |
| AssistNow Predictive Orbits | Gen9/Gen10 receivers only |
| SUPL | the HAL exposes no AGPS interface |
| **AssistNow Autonomous** | works: the receiver predicts orbits from ephemeris it received earlier, no network |
| **Public broadcast ephemeris, injected** | the watch fetches IGS broadcast ephemeris over its network (`tools/brdc-fetch.py`), encodes it as `MGA-GPS-EPH` with time and last position (`tools/mga-eph.py`) and sends it through `shd`: the receiver accepts every record (MGA-ACK code 0). **Works**: cold start median 6.0 s instead of 155 s (see below) |

Injected ephemeris survives a warm reset (`CFG-RST` navBbrMask 0x0001) and is
cleared by a cold one (0xFFFF): after an injection, plain warm runs fixed in
1.9 to 2.7 s instead of 21 to 32 s.

`AGNSS_STRATEGY` in `/system/etc/u-blox.conf` (from its comments): 0 none,
1 Autonomous, 2 Offline, 3 Online, 4 Autonomous and Online, 5 Offline and
Online. The image ships 5. Strategy 1 makes the HAL send `CFG-NAVX5` with the
AOP mask bit and `aopCfg=1`; the other strategies never touch that setting.
It can also be set directly with `tools/shd-ubx.py raw` and a `CFG-NAVX5`
frame.

## Time to first fix

`tools/ttff.py RESET [--strategy stock|0|1]` (root, on the watch) starts the
HAL, waits for a fix, resets the receiver through `shd` (`hot`, `warm` =
ephemeris cleared, the "hours later" case, `cold` = everything cleared, or
`none`), and appends `utc,reset,strategy,aop,result,ttff_s,used,hdop,inject` to a CSV,
never a position. TTFF counts from the reset to the first `$xxRMC` status `A`
after a `V`, on `CLOCK_BOOTTIME`.

The watch suspends a few seconds after the screen goes off, HAL session or not:
the HAL, `shd`'s clients and any script stop until the next wake-up, and the
network goes with them. `ttff.py` and `aop-series.sh` therefore hold a kernel
wakelock (`/sys/power/wake_lock`) for as long as they run.

Measured outdoors, 2026-11-29 morning (watch on the wrist,
tethered to a phone):

| Start | TTFF | Satellites at fix | Runs |
|---|---|---|---|
| hot (no reset, receiver used minutes before) | 0.25 to 3.0 s | 8 to 12 | 6 |
| cold (`CFG-RST`, everything cleared) | 32.2 s, 46.8 s | 5, 6 | 2 |
| first session of the day, after a night idle | about 53 s | | 1 |

These runs held no wakelock and timed on `CLOCK_MONOTONIC`, which stops
during a suspend. Whether the watch suspended during them is unknown (the
kernel log no longer covers them), so the cold values may be too short.

Hot starts through `gps-nmea-daemon`, 20 to 70 s after the previous session,
alternating with and without injection (2026-11-29 12:51-12:57, outdoors):
1.0 to 1.1 s in all 8, 12 satellites. Injection does not slow a hot start; the
fix usually comes before the injection's turn (2 s after the start), which is
then skipped.

### Does injecting public broadcast ephemeris shorten a start? Yes, by minutes

Pre-registered series ([prereg/2026-11-29-ephemeris-injection.md](prereg/2026-11-29-ephemeris-injection.md),
`tools/inject-series.sh`), 2026-11-29 12:14-12:34 CET, watch set down outdoors,
cold resets (everything cleared) alternating with and without injection; no
suspend during it (kernel log). The sky was weaker than in the morning (the
lead-in cold run, not counted, took 165.5 s; the morning's cold runs 28 to
35 s). Data: [data/2026-11-29-ephemeris-injection.csv](data/2026-11-29-ephemeris-injection.csv).

| Condition | TTFF median | min | max | runs (in order) |
|---|---|---|---|---|
| cold, ephemeris injected | 6.0 s | 4.4 s | 24.7 s | 4.4, 5.0, 6.0, 24.7, 20.5 |
| cold, nothing injected | 155.1 s | 82.1 s | 240 s (2 timeouts) | 155.1, 82.1, 149.0, 240, 240 |

- Injection faster in 5 of 5 pairs (sign test, one-sided p = 0.031).
- Decision rule (median with injection at least 10 s below without, no
  timeout with injection): met, so injection becomes the default of
  `gps-nmea-daemon`.
- Predictions: "with injection below 10 s" held (6.0 s); "without, 25 to
  40 s" failed (155.1 s): the weaker sky made plain starts far slower, which
  the injection mostly removed.
- The injection itself (fetch excluded, done before the HAL starts; 35 frames
  through `shd`) is part of the measured time.

### Does AssistNow Autonomous shorten a warm start? Not reliably

Pre-registered series ([prereg/2026-11-29-aop-warm-ttff.md](prereg/2026-11-29-aop-warm-ttff.md),
`tools/aop-series.sh`), 2026-11-29 11:33-11:41 CET, watch set down outdoors,
21 min warm-up with Autonomous on, then 5 rotations; no suspend during it
(kernel log), every run fixed. Data: [data/2026-11-29-aop-warm-ttff.csv](data/2026-11-29-aop-warm-ttff.csv).

| Condition | TTFF median | min | max | runs (in order) |
|---|---|---|---|---|
| warm, Autonomous on | 28.0 s | 1.5 s | 31.0 s | 1.5, 28.0, 2.0, 30.0, 31.0 |
| warm, Autonomous off | 27.1 s | 21.1 s | 32.0 s | 21.1, 27.1, 21.8, 32.0, 30.1 |
| cold (everything cleared) | 28.0 s | 27.9 s | 34.8 s | 27.9, 28.0, 34.8, 34.0, 27.9 |

- Pairs with on faster than off: 3 of 5 (sign test, one-sided p = 0.5).
- Decision rule (on at least 5 s below off, no timeout): not met, so the
  default stays as shipped (`AGNSS_STRATEGY 5`, Autonomous untouched).
- Predictions: "on at least 5 s below off" failed; "cold above both warm
  conditions" failed too (cold 28.0 s, equal to warm-on, 0.9 s above warm-off).
- Not pre-registered, to be tested: Autonomous on gave either a near-instant
  fix (1.5 s, 2.0 s) or no gain (28-31 s), never in between. With strong
  signals, a start without valid orbit data, warm or cold, costs about 30 s,
  the time to receive a satellite's ephemeris, so keeping almanac, time and
  position (warm) bought nothing over cold here.

Two earlier attempts produced no data (the watch suspended; then no fix
before the resets): see the pre-registration's deviations.

## Power

**A GPS session leaves the receiver on in the sensor hub.** The GPS HAL's
client (`gps-smoketest`) dies on SIGTERM without stopping its session, and
the hub then keeps the receiver on and streams to the application processor:
the `mcu_commu` wakeup source fires about 8 times a second and the watch
cannot sleep. Measured 2026-11-30: after the GPS work began the screen-off
drain stayed at about 80 mA, suspended about 40 % of the time, against 24 mA
and 99 % suspended the night before; four `gps-nmea-daemon` sessions in a row
each left 7 to 8 wakeups/s behind them, and the deactivate command (`shdctl`,
handle `0x25`, command 1; `tools/shd-ubx.py off`) brought it to 0. Since
then `gps-nmea-daemon` (watch repository), `ttff.py` and `flp-probe` send it
on exit.

**The numbers below are therefore not what they claim.** Every "awake, no
GPS" leg started right after `systemctl stop gps-nmea-daemon`, so the
receiver was still on in the hub; "GPS about 10 mA" is the HAL reader and
daemon on top of a running receiver, not the receiver. To be measured again
with `shd-ubx.py off` before each leg without GPS.


Measured 2026-11-29 12:00-13:22 UTC with `tools/gps-power.sh`: watch
outdoors, off USB, screen off, untouched, Bluetooth tethering up, a wakelock
held in every leg (as a recording must: without one the watch suspends and
the GPS delivers nothing). Data: [data/2026-11-29-gps-power.csv](data/2026-11-29-gps-power.csv).

| Leg, 20 min each | mean `current_now` | coulomb counter |
|---|---|---|
| awake, no GPS | 68 mA, 61 mA | 23, 21 mAh (69, 63 mA) |
| awake, `gps-nmea-daemon` tracking | 78 mA, 72 mA | 27, 23 mAh (81, 69 mA) |

- Difference between the legs about **10 mA**: the HAL reader and
  `gps-nmea-daemon`, the receiver being on in both (see above).
- An awake watch with the receiver on in the hub: about **65 mA**; a
  screen-off recording about 75 mA, some 5.5 h on the 417 mAh cell. The
  idle floor is about 3 mA with the modem off (watch repository
  `battery-tests.md`), 24 mA with it online (night of 2026-11-29).
- Earlier numbers, on a floor of about 60 mA since fixed (`battery-tests.md`,
  runs 5, 7 and 8): the always-on receiver and HAL reader 7 to 10 mA, in line
  with the above; a recorded run with GPS, heart rate and the screen on
  104 mA mean.

## Batched location (FLP)

`/system/lib/hw/flp.default.so` is u-blox's fused-location HAL ("u-blox
FusedLocation(GNSS) library"), module id `flp`, with the standard Android
interface (`init`, `get_batch_size`, `start_batching`,
`update_batching_options`, `stop_batching`, `get_batched_location`,
`flush_batched_locations`, `inject_location`). From its strings: GNSS is the
only source it accepts, the shortest period is 1 s, it batches through the
sensor hub (`CGpsSHD::setBatch`, `sensorhub_sensor_setbatch`) and sets wake
alarms itself (`wakealarm_event`). `gps.default.so` hands the receiver over to
it and back (`CUbxGpsState::startFlpProc` / `stopFlpProc`), so it must not
run alongside `gps-nmea-daemon`. `shd` has a `shdflpdata` socket for it.

Through libhybris the HAL opens and answers: module "u-blox FusedLocation(GNSS)
library / u-blox AE-POS", API 0.1, interface size 44 bytes as declared,
capabilities `0x1` (GNSS), batch size 150 fixes.

**A race in the HAL.** Its read thread opens the connection to `shd`
(`CGpsSHD::open`: `shdctl` and `shdflpdata`) only once it runs, after `init`
has returned. `start_batching` sends its set-batch (handle `0x2d`, mode 15,
1000) and activate commands through that connection; called right after
`init`, it finds it closed, both fail, and the HAL reports success anyway.
The first three runs (2026-11-30) therefore delivered 0 fixes, asleep, awake
and with the GPS HAL alongside, and a capture of `shdctl` showed only the two
flush commands (handle `0x2d`, command 11). `flp-probe` now waits 3 s after
`init`; any client of this HAL must do the same.

**Batching works, also while the watch sleeps** (2026-11-30, outdoors, GNSS
every 5 s):

| Run | Suspended | Fixes delivered | Accuracy |
|---|---|---|---|
| 180 s, wakelock held | 0 s | 36, every 5 s | 5 to 9 m |
| 600 s, no wakelock | 219 s (10 suspends) | 120, every 5 s, no gap over 6 s | 4 to 5 m |

While awake the HAL takes a wakelock at every fix; while asleep the watch
still woke about every 60 s for 5 to 15 s and slept only 37 % of the time.
Those runs, and a first set of power legs (81 to 87 mA, 39 to 41 %
suspended), ran with the receiver left on in the hub by an earlier GPS
session (see Power), whose stream woke the watch on its own.

From a clean hub (receiver switched off first, audio and modem off,
`tools/flp-power.sh 15`, 2026-11-30 11:08-11:54 CET, outdoors; data:
[data/2026-11-30-flp-power.csv](data/2026-11-30-flp-power.csv)):

| Leg, 15 min, no wakelock | Drain (coulomb counter) | Suspended | Fixes delivered |
|---|---|---|---|
| every 5 s | 60 mA | 81 % | 162 |
| every 5 s, `FLP_BATCH_WAKEUP_ON_FIFO_FULL` | 60 mA | 84 % | 176 |
| every 30 s | 64 mA | 83 % | 30 |

The application processor sleeps over 80 % of the time, but the drain stays
at about 60 mA whatever the period: the hub keeps the receiver running
between fixes rather than duty-cycling it, so batching moves the cost from
the application processor to the hub and receiver and does not divide it.
Against an awake GPS session (about 75 mA, not yet measured from a clean
hub) that is at most a modest gain. The split between receiver, hub and the
remaining awake time needs a clean idle floor and clean awake legs. Caveats:
1 mAh resolution (about ±4 mA per 15-min leg), battery from 27 % down to
19 %, and a status check over SSH at the start of the third leg. 162 and 176
fixes in 15 min at 5 s (180 due, buffer 150) are not explained yet.

### Receiver power save during a batch (two runs)

What `tools/flp-psm.sh` does:
- two 10-min legs at 5 s, outdoors, no wakelock except 75 s at the start of
  each leg;
- in the second leg, 10 s after `start_batching`, it sends `CFG-PM2`
  (44-byte v1, cyclic tracking, update 5 s, search 10 s) and
  `CFG-RXM lpMode=1` through `shd`'s GPS handle;
- `lpMode=0` at the end.

Runs 2026-11-30 21:56–22:18 CET and 2026-12-01 06:40–07:01 CET; data:
[data/2026-11-30-flp-psm.csv](data/2026-11-30-flp-psm.csv),
[data/2026-12-01-flp-psm.csv](data/2026-12-01-flp-psm.csv).

| Leg, 10 min | Drain (coulomb counter) | Suspended | Fixes delivered |
|---|---|---|---|
| 11-30, every 5 s | 36 mA (6 mAh) | 87 % | 143 |
| 11-30, every 5 s, receiver power save | 12 mA (2 mAh) | 89 % | 30 |
| 12-01, every 5 s | 48 mA (8 mAh) | 64 % | 115 |
| 12-01, every 5 s, receiver power save | 36 mA (6 mAh) | 65 % | 33 |

Reading:
- **Power save lowers the drain in both runs, by 24 and 12 mA, and cuts the
  fixes to about one per 20 s instead of one per 5 s.** The first run reached
  about the idle floor (11 mA, see the watch repo); the second did not, with
  the application processor suspended only 64–65 % of the time against 87–89 %
  (cause not known), which raises both legs alike.
- Fewer fixes alone don't explain the saving: the 30 s leg above (30 fixes
  in 15 min) still drew 64 mA. The receiver itself has to duty-cycle.
- No ACK was seen: with only FLP active, `shdgpsdata` carried 9 bytes in
  60 s. The drop in drain and fixes is the evidence that the frames reached
  the receiver.

Preliminary:
- one leg each per run, always in the same order (control first);
- 1 mAh resolution (±6 mA per 10-min leg);
- the control's 36 mA is well below the morning's 60 mA, unexplained;
- 143 fixes where 120 were due, the same excess as above.

The fixes are stamped with the sensor hub's clock, which starts at
2000-01-01 when the hub powers up and which nothing set on AsteroidOS: until
2026-11-30 the timestamps read about 2000-01-01 plus some hours (946736372 s
for a fix taken 2026-11-30 06:58 UTC). `tools/shd-time.py get|set` reads and sets
it through `shd` (commands `0x1a` and `9`, `docs/shd-protocol.md`, "The hub's
clock"); `systemd/shd-time.timer` sets it 30 s after every boot, after every change
of the system clock, and every 6 h; it has been installed and enabled on the
watch since 2026-12-01. Checked on the watch, 2026-12-01:
- before the first set the hub read 2000-01-01 02:32; after it, within 1 s of
  UTC;
- in the two legs above, every fix's age (delivery time minus timestamp) was
  between 1 and 614 s, i.e. within the 10-min batch plus its collection;
- after a reboot of the watch the hub still held the time (7 s slow; the hub
  is not power-cycled by a reboot), and the timer alone set it to +0 s 35 s
  after boot.

Check it on the watch:

```
systemctl is-enabled shd-time.timer      # enabled
systemctl list-timers shd-time.timer     # next run within 6 h
python3 /usr/local/bin/shd-time.py get   # within 1 s of the system clock
```

`tools/flp-probe.c` drives the HAL through libhybris:
`info` (capabilities, batch size) and `batch PERIOD_S SECONDS
[--wakeup-on-full]`, which starts batching, holds no wakelock, sleeps on
the alarm clock (`CLOCK_BOOTTIME_ALARM`), then collects the batch and prints each fix's own
timestamp, age and accuracy, never its coordinates. It waits 3 s after `init`
(see the race above).

## All-day track

`tools/gps-track.py` records fixes all day while the watch sleeps:
- the sensor hub batches one fix per 60 s (FLP);
- the receiver runs at the HAL's own settings (`mode none`): its ON/OFF
  power save did not pay on a worn day (2026-12-06, below);
- `flp-probe track` wakes the watch every 30 min with an alarm
  (`CLOCK_BOOTTIME_ALARM`), hands over the batch, and the script writes it to
  `/home/ceres/gps-track/YYYY-MM-DD.gpx` (root:ceres, 0640);
- `flp-probe` holds a 30 s timed wakelock (`flp-track`) at the start and at
  each collection, covering the flush and its 5 s wait; the script releases
  it as soon as the batch is written (and any power-save frames sent), so the watch
  suspends at once instead of staying up the remaining ~25 s (a 39 s awake
  stretch in the 2026-12-02 07:09 trace was this lock).

Each service run is one `<trkseg>`; the file is valid GPX after every
append. `--mode onoff` puts the receiver in ON/OFF power save, switched
off between fixes (`CFG-PM2` v1, update 60 s, search 120 s, then
`CFG-RXM lpMode=1`; the receiver ACKs both frames, checked 2026-12-01 in a
plain session); `--mode cyclic` uses the cyclic-tracking frame of the runs
above instead. Either is sent after the start and again after each
collection, since in FLP mode its effect is not visible.

Next to each GPX, `/home/ceres/gps-track/YYYY-MM-DD.log` keeps the run's
record, one UTC-stamped line per event: the settings at start (with the
config file used, or `built-in`), each power-save send with shd's answer,
each collection, the stop. `PSM CFG-PM2 taken, CFG-RXM taken` means shd
acknowledged both records (`0x418, 0x25, 1, 4`); `UNEXPECTED ack` or
`PSM NOT SENT` means the frames did not get through. The receiver's own ACK
is not visible in FLP mode (above), so shd's is the per-run evidence; the
receiver's acceptance was checked once, in a plain session (2026-12-01,
below). The journal keeps only hours on the watch; this file stays.

The list above is the built-in default. `/etc/gps-track.conf` changes it
without touching the unit: `key = value` lines for `period`, `collect`,
`mode`, `dir` (example: [systemd/gps-track.conf](systemd/gps-track.conf),
the settings of "A worn day"); then `systemctl restart gps-track`. Flags
override the file; an unknown key or value stops the service with exit 2.

Checked on the watch, 2026-12-01, indoors (no fix):
- the receiver ACKs the ON/OFF `CFG-PM2` and `CFG-RXM lpMode=1` in a plain
  HAL session, and NAV-PVT then reports psmState 2;
- on USB: start, a collection every COLLECT_S, a clean stop that collects
  once more and switches the GPS off in the hub;
- off USB for 928 s: collections every 306 s with a 300 s setting (the
  alarm woke the suspended watch at least once; the hub woke it more often,
  see below); 8 mAh, about 31 mA, with the receiver searching all the time.

**The hub wakes the watch about every 8 s** while the GPS is on in the hub:
`mcu_commu` took 341 messages and 122 wakeups in those 928 s, and none with
the GPS off. These are the hub's FLP reports: while handle `0x2d` is active
it produces a location and a satellite-view record every second, fix or
not, and pushes a 512-byte report (16 records, four SPI messages) every
8 s, whatever period the client asks for (`docs/shd-protocol.md`, "The hub's
batched location"). The HAL then drops most of them. Period, batch size and
mode do not slow the hub down; switching `0x2d` off between fixes does
(the HAL's own duty cycle does it at 40 s off per minute). This is the
likely reason for the 64–65 % suspended in the second power-save run above,
and the main open cost of the all-day track.

### ON/OFF against cyclic tracking (pre-registered series)

`tools/flp-onoff.sh`, 2026-12-01 18:38–20:31 CET, outdoors, off USB, legs
in the order O C C O (`prereg/2026-12-01-flp-onoff-60s.md`); data:
[data/2026-12-01-flp-onoff.csv](data/2026-12-01-flp-onoff.csv).
- O: one fix per 60 s, ON/OFF (update 60 s, search 120 s);
- C: one fix per 5 s, cyclic tracking (update 5 s, search 10 s).

| Leg | Wall time | Drain | Suspended | Fixes / due |
|---|---|---|---|---|
| 1 O | 20.6 min | 46.6 mA (16 mAh) | 72 % | 20 / 20 |
| 2 C | 20.6 min | 52.4 mA (18 mAh) | 66 % | 57 / 247 |
| 3 C | 51.4 min | 36.2 mA (31 mAh) | 81 % | 58 / 617 |
| 4 O | 20.3 min | 47.3 mA (16 mAh), invalid: plugged in | 64 % | 23 / 20 |

Verdict against the pre-registration:
- **O does not draw 8 mA less than C**: 46.6 mA (leg 1) against 44.3 mA (mean
  of legs 2 and 3); with the invalid leg 4, 47.0 mA. Decision rule: keep C;
  the receiver's own off time does not pay at this period.
- O delivers its due fixes (20 of 20; 23 in leg 4, the batch's double
  delivery). C delivers about one fix per 21 s, not one per 5 s, as in the
  power-save runs above.
- Deviation: leg 4 was not repeated (the script does not repeat invalid
  legs). To reach the 8 mA, a repeated O leg would have to draw 26 mA or less,
  20 mA below leg 1.

Reading:
- The drain follows the suspended share, not the receiver's mode: 81 %
  suspended gave 36 mA, 64–72 % gave 47–52 mA. The hub's wakes (above) cost
  more than the receiver; neither mode reaches the 20 mA all-day budget.
- Leg 3 ran 51 min instead of 20: `flp-probe batch` then slept on a plain
  `CLOCK_BOOTTIME` timer, which does not wake a suspended watch, and the leg
  ended at the next wake from another source, 31 min late. The fixes in it
  are at most 1268 s old, so they cover only its last 21 min (not
  explained). `flp-probe batch` now ends on the alarm clock, and
  `flp-onoff.sh` computes minutes, drain and due fixes from the measured wall
  time; the CSV holds wall times from the legs' start times and the end of
  the run.

### The HAL's duty cycle outdoors

At a client period of 60 s the HAL switches the hub's FLP off between fixes
(`docs/shd-protocol.md`, "The hub's batched location"). `tools/flp-timeline.sh
60 1200` recorded it outdoors, off USB, 2026-12-01 21:35–21:55 CET, from shd's
and the HAL's logs (`/system/bin/logcat`); data:
[data/2026-12-01-flp-hal-dutycycle.csv](data/2026-12-01-flp-hal-dutycycle.csv)
(on and off time per cycle, nothing else).

- 22 cycles in 20.3 min, 22 fixes: on 3.8 to 35.4 s (median 16.0 s), off
  40.0 to 41.5 s; the receiver on 29 % of the time.
- The HAL switches off at the first report that holds a location. Reports
  come every 8 s, so a fix waits up to 8 s for one.
- 15 mAh in 1221 s, **44 mA**; suspended 67 %. Hub: 298 messages
  (0.24 per second, against 0.4 with the FLP on all the time) and only 16
  wakeups of the suspended watch.
- Per mAh: 1.5 fixes, against 1.25 (ON/OFF leg 1) and 3.2 (cyclic leg 2).

Reading:
- The hub's wakes do not explain the 33 % awake. The rest came from outside:
  the relay's ssh keepalive over the Bluetooth tether woke the watch three
  times every 30 s, and the session that waited for the end of the run
  logged in over ssh once a minute (20 logins, journal). The same holds for
  the ON/OFF series above. Their drains include that. The HAL's own on/off
  timers do wake a suspended watch, through real-time-clock alarms ("A worn
  day" below).
- An own client that switches off at the first fix (batch 1, no 8 s wait)
  would shorten the on time, at most by the 8 s grid. With the tether quiet
  the wakes no longer dominate (2026-12-05: 2.6 % awake); the receiver's and
  the hub's on time does, so this saving is worth measuring now.

### A run with a silent tether (invalid for the duty cycle)

`flp-timeline.sh` outdoors, off USB, 2026-12-02 06:51–07:11 CET, after the
relay's keepalive was removed: tether up and silent, no login, the run's end
on an alarm, inside a 33-min kernel-log trace
(`battery-logger/wake-trace-run.sh` in the parent repository).
- **Invalid as a duty-cycle measurement**: it was started with period 60000,
  read as seconds, so the HAL armed a 59960 s "GPS close" timer after the
  first fix (40 s at period 60) and delivered one fix in 20 min.
  `flp-timeline.sh` now refuses a period over 3600 s.
- Valid as a floor with the GPS nearly idle: 8 wakes in 33 min, 92 s awake,
  **95 % suspended**, all from the fuel gauge (`bms`, every ~10 min) and our
  own alarms; no Bluetooth wake, no hub wakeup (`mcu_commu`: 25 messages,
  all while awake). 15 mAh in 1984 s, **27 mA**, the GPS on for about 40 s.
- Of three `CLOCK_BOOTTIME_ALARM` sleeps (360 s, 1202 s, 1680 s), two woke
  the watch on time; the 1680 s one woke it 5 min late, right after a fuel
  gauge wake (not explained, one occurrence).
- The script's end was late: its sampling loop slept with `sleep 10`, which
  stalls in suspend, so its wall time and drain covered 8 min of idle after
  the batch (1690 s, 13 mAh). Fixed: the end is taken when `flp-probe`
  exits.

### A worn day (2026-12-05)

`gps-track.service` with `--period 120 --collect 3600 --mode none` (HAL
defaults, no power-save frame), worn in a city, partly walking, partly in
vehicles; Bluetooth off, the wake-floor patches in (idle 2.4 mA). Off USB
12:34–22:02 UTC, 9.25 h; data per battery-logger interval:
[data/2026-12-05-gps-day.csv](data/2026-12-05-gps-day.csv) (no positions).
- **14.1 mA** (130 mAh in 9.25 h), 97.4 % suspended; intervals 12.2 to
  19.6 mA. Battery 100 % → 68 %; at that rate a full cell lasts 30 h.
- Fixes: 195 of 267 due (73 %), 22 per hour; gaps up to 44 min. Accuracy
  reported by the HAL: median 45 m, 90th percentile 67 m, 51 of 204 points
  ≤ 20 m. The GPX (204 points, two `<trkseg>`) passes `xmllint --noout`.
- Wakes, 12:35–21:28 UTC (`wake-trace.py` on the `wake-logger` log): 434,
  49 per hour, 525 s awake in all.
  - 392 real-time-clock alarms (`qpnp_rtc_alarm`), 44 per hour, median awake
    0.01 s: the HAL's on/off timers (about 1.5 per due fix), the hourly
    collection and dsme's 4 h cap. **The HAL's timers wake a suspended
    watch**: nothing else was waking it.
  - 27 power-key presses (seen as `mp2661_chg_stat_irq`, `wakes.md`
    "Charger and input"), 15.7 s awake each with the display on: 436 s,
    83 % of the awake time. Wearer use, not GPS cost.
  - 229 suspends aborted before sleeping: 132 by the HAL's `flp-probe-hal`
    lock, 65 by the hub (`mcu_commu`).
- Reading: awake 2.6 % of the time costs about 1.5 mA ((61 − 2.4) × 0.026,
  `wakes.md` in the parent repository); the other ~10 mA above the 2.4 mA
  floor is the receiver and the hub while suspended. Fewer
  wakes would not move the drain much; a longer period or motion gating
  (FLP off when still) would.

### ON/OFF power save on a worn day (2026-12-06, pre-registered)

Same as 2026-12-05 but `mode = onoff` in `/etc/gps-track.conf`
(`prereg/2026-12-06-worn-day-onoff.md`); worn, off USB from 03:45 UTC,
`gps-track` 10:07 UTC to 03:00 UTC the next day (stopped by a
`systemd-run` timer); data per battery-logger interval:
[data/2026-12-06-gps-day.csv](data/2026-12-06-gps-day.csv) (no positions).
- Deviation: Bluetooth was on until 12:25 UTC (`bluesleep` in the wakeup
  sources, 94 Bluetooth wakes): 17.0 mA, 91.9 % suspended over those 2.3 h.
  The comparison uses the stretch after it, 12:25–02:52 UTC, 14.45 h.
- Deviation: the journal kept only the run's last hour, and `gps-track`
  then logged neither its settings nor shd's answers to the frames, so
  that they were sent is not on record; the file held `onoff` (changed
  2026-12-05 22:24 UTC) before the service started. Since 2026-12-08 the
  day's `.log` next to the GPX records both.
- **12.2 mA** (176 mAh in 14.45 h), 98.2 % suspended; intervals 10.7 to
  13.3 mA when not in use. Battery 80 % → 38 %.
- 10 power-key wakes, 177 s awake: key-corrected **12.0 mA**, against
  13.3 mA on 2026-12-05: **1.3 mA lower**. Over the whole GPS stretch,
  Bluetooth included: 12.8 mA, key-corrected 12.5 mA, 0.8 mA lower.
- Fixes: 316 of 433 due (73 %), 22 per hour, as on 2026-12-05; median
  gap 162 s (the HAL delivers about one fix per 160 s at period 120),
  longest 21 min. Accuracy: median 40 m, 90th percentile 62 m, 6 of 316
  ≤ 20 m. The GPX (361 points, one `<trkseg>`) passes `xmllint --noout`.
- Wakes: 48 per hour, 45 of them RTC alarms (as on 2026-12-05, 44), 321 s
  awake in all; 395 aborted suspends.

Verdict against the pre-registration:
- **The drain is not 1.5 mA lower** (1.3 mA key-corrected, the Bluetooth-free
  stretch); 73 % of the due fixes (≥ 65 % holds). Decision rule: keep
  `mode = none` in [systemd/gps-track.conf](systemd/gps-track.conf); the
  receiver's ON/OFF power save does not pay under the HAL's own duty cycle
  at 120 s. One day against one day, different skies and use (2026-12-06
  includes evening hours at rest): not significant either way.
- The watch's `/etc/gps-track.conf` is back to `mode = none` (2026-12-08).

### Our on/off cycle on a worn day (2026-12-08, pre-registered)

`gps-track --backend shd` (`shd_client.py`'s cycle, no HAL, no `flp-probe`),
`period = 120`, `cap = 120`, `accuracy = 0`, `mode = none`
(`prereg/2026-12-08-worn-day-shd-cycle.md`); worn, Bluetooth off, no ssh
login, `shd-time.timer` active. Off USB 10:09–00:33 UTC, 14.4 h; data per
battery-logger interval:
[data/2026-12-08-gps-day.csv](data/2026-12-08-gps-day.csv) (no positions;
`hub_wakes` counts wakes by the hub's `spidev wake irq` alone).
- **18.8 mA** (271 mAh in 14.4 h), 98.5 % suspended. Battery 100 % → 27 %.
- 20 power-key wakes, 314 s awake: key-corrected **18.5 mA**, against
  13.3 mA (2026-12-05) and 12.0 mA (2026-12-06): **5.2 mA higher**.
- Fixes: 227 of 432 due (53 %), 16 per hour; median gap 240 s, longest
  8 min. Accuracy median 42 m, 90th percentile 61 m, 9 of 227 ≤ 20 m.
- On time per cycle (`CYCLE on=`): median **151 s**, 201 of 227 cycles
  ≥ 140 s; the hub's FLP on 61 % of the stretch. On USB (awake) the same
  cycle took 5 to 6 s.
- Wakes: 37 per hour, 539 in all, 451 s awake: 240 RTC alarms (17 per
  hour, one per cycle), 202 by the hub alone, about one per cycle, about
  150 s after the alarm. No `flp-probe-hal` lock, no `flp-probe` process.
- Step 4a, first 30 min off USB: 9 RTC-alarm wakes for 8 cycles (15 ± 5
  expected at period 120; the cycle ran every 240 s, below).

Why: while the watch is suspended, the hub's 8 s reports do not reach it.
The hub keeps them and wakes the watch once, about 150 s after `0x2d` is
switched on; the location record comes in that batch, so the cycle ends
there instead of at the first fix. The cap does not cut it: the read waits
on a timeout that stops in suspend. A cycle over 120 s makes the next due
time skip one period, so the cycle ran every 240 s with the receiver and the
hub on most of it. The HAL avoids this by holding `flp-probe-hal` awake
until its fix (132 aborted suspends on 2026-12-05), on 16 s median.

Verdict against the pre-registration:
- **Not 2 mA lower** (5.2 mA higher, key-corrected) and **53 % of due fixes**
  (under 65 %): both predictions fail. Decision rule: keep `hal`; the
  watch's `/etc/gps-track.conf` is back to `backend = hal` (2026-12-09).
  One day against two; the gap is far wider than the day-to-day spread
  (12.0–13.3 mA).
- The cycle's on time says where the drain is: our client must see the
  location while the watch sleeps, by holding a wake lock from `0x2d` on
  until the fix (as the HAL does) or by making the hub wake the watch on
  each report.

Install (root on the watch): `flp-probe` and `gps-track.py` in
`/home/ceres/.local/bin`, `systemd/gps-track.service` in
`/etc/systemd/system`, optionally `systemd/gps-track.conf` as
`/etc/gps-track.conf`; then `systemctl enable --now gps-track`. It stops
`gps-nmea-daemon` (`Conflicts=`).

### Peeks: seeing the fix while the watch sleeps (2026-12-09, 30 min off USB)

`shd_client.py flp-cycle --peek 8` (the default in `gps-track --backend
shd`): while the FLP is on, the cycle sleeps 8 s on its
`CLOCK_BOOTTIME_ALARM` timer, wakes, flushes the hub and reads to the
flush-complete under a wake lock, and repeats until a fix or the cap. A
wake lock through the whole on phase was rejected: about 60 mA awake for
about 8 s per 120 s, about 4 mA. Off USB, 15 cycles at period 120, cap 120,
on a desk at night, Bluetooth on:
- On time per cycle: median **18.1 s** (151 s without peeks); most fixes
  come at the second peek. 13 of 15 cycles with a fix, accuracy 32–86 m.
- Wakes: one alarm every 9 s while on, 2–4 per cycle; no hub-only wake
  about 150 s after a start.
- Two cycles ran to the cap (the cold start, and one with no fix); each
  made the next slot skip, as cap = period leaves the next due time
  already past.
- After the last peek of nearly every cycle, a Bluetooth host wake about
  2.5 s later (54 of the 81 s awake), cause not found.
- Drain about 17 mA (9 mAh in 32 min, indicative only).

## Tools

All run on the watch as root, except `decode-shd-capture.py` (host, needs
[pyubx2](https://github.com/semuconsulting/pyubx2)). Python 3 on the watch
needs `python3-core`.

| Tool | What |
|---|---|
| `tools/shd-ubx.py` | send one UBX frame to the receiver: `mon-ver`, `reset hot\|warm\|cold`, `raw HEX` |
| `tools/flp-timeline.sh PERIOD_S SECONDS OUT [GRACE_S]` | one HAL FLP session off USB, with the HAL's on/off events from logcat, hub messages, drain and suspended % |
| `tools/shd-flp.py run [--period-ms] [--batch] [--mode] [--seconds]` | drive the hub's FLP handle `0x2d` without the HAL and count its reports and `mcu_commu` messages (sizes only, never contents); `off` switches it off |
| `tools/shd_client.py gps [--seconds] [--power-save] [--nmea] [--json]` | start the receiver with no HAL and no libhybris (activate `0x25`, the HAL's start configuration, each frame checked for ACK/NAK), read it, stop it; prints the answers, sentence counts, fixed RMC and NAV-PVT power-save states; importable (`GpsSession`) |
| `tools/shd_client.py flp-batch [--seconds]`, `flp-cycle [--period] [--cycles] [--cap]` | the hub's batched location with no HAL: one continuous batch, or our on/off cycle (on until a location or the cap, off until the next due time on one `CLOCK_BOOTTIME_ALARM` timer); counts and times only. `gps-track.py --backend shd` records on the cycle |
| `tools/shd-time.py` | read (`get`) or set (`set`) the sensor hub's clock, which stamps the FLP fixes; `systemd/shd-time.{service,timer}` set it at boot (install as root: script in `/usr/local/bin`, units in `/etc/systemd/system`, then `systemctl enable --now shd-time.timer`) |
| `tools/gps-track.py` | all-day recorder: `flp-probe track` + receiver power save, one GPX per day (see "All-day track") |
| `tools/ttff.py` | one time-to-first-fix measurement, CSV line out; `--inject` injects broadcast ephemeris after the reset |
| `tools/brdc-fetch.py` | download today's public GPS broadcast ephemeris (BKG, IGS data), cache it, print its path |
| `tools/mga-eph.py` | RINEX broadcast ephemeris to `MGA-INI-TIME-UTC`, `MGA-INI-POS-LLH`, `MGA-GPS-EPH` frames, one hex line each |
| `tools/aop-series.sh` | the pre-registered AssistNow Autonomous series: warm-up, then 15 `ttff.py` runs |
| `tools/inject-series.sh` | the pre-registered injection series: one lead-in cold run, then 5 pairs of `cold --inject` / `cold` |
| `tools/gps-power.sh` | the power legs: awake, GPS, awake, GPS (20 min each by default), CSV per leg |
| `tools/flp-probe.c` | drive the vendor FLP HAL: `info`, `batch PERIOD_S SECONDS`, `track PERIOD_S COLLECT_S` (prints coordinates, for `gps-track.py`); build with `arm-linux-gnueabihf-gcc -O2 -march=armv7-a -mfpu=neon -mfloat-abi=hard -pthread -o flp-probe flp-probe.c -ldl` |
| `tools/flp-power.sh [MIN] [OUT]` | FLP power legs off USB: every 5 s, 5 s with wake-on-full, 30 s; CSV per leg (coulomb counter, suspended %, fixes) |
| `tools/flp-psm.sh [MIN] [OUT] [GRACE_S]` | outdoor FLP legs at 5 s, control then receiver power save; waits for the unplug, then GRACE_S to get outside; every scripted wait under a timed wakelock (`sleep` stops in suspend) |
| `tools/flp-onoff.sh [MIN] [OUT] [GRACE_S]` | the pre-registered ON/OFF series (`prereg/2026-12-01-flp-onoff-60s.md`): four outdoor FLP legs, O C C O; CSV per leg with due fixes, fix-age range in the status file |
| `tools/shd-proxy.py` | log the traffic on one of `shd`'s sockets for N seconds (moves the socket aside and restores it) |
| `tools/decode-shd-capture.py` | decode such a capture with pyubx2; positions are never printed |

Host tests (`tests/`, pytest) check the encoder against pyubx2's decoder on an
excerpt of public broadcast data:

```sh
uv venv .venv && uv pip install -p .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

NMEA and UBX captures contain the watch's position: keep them out of git
(`.gitignore` excludes `*.log`) and out of public reports.

## History

- 2026-09: HAL bridge through libhybris, first outdoor fixes (watch repository).
- 2026-11-29: the receiver located behind the sensor hub, `shd`'s command
  record decoded (the payload length field at offset 144), cold resets and
  version polls from outside the HAL, first cold-start TTFF.
- 2026-11-29: pre-registered AssistNow Autonomous series: no reliable gain
  on warm starts; the default stays as shipped.
- 2026-11-29: public broadcast ephemeris injected through `shd`; pre-registered
  series: cold start median 6.0 s instead of 155.1 s; `gps-nmea-daemon`
  injects by default and logs every start.
- 2026-11-29: the vendor FLP HAL found (`flp.default.so`), a probe written.
- 2026-11-29: power: GPS about 10 mA, staying awake about 65 mA.
- 2026-11-30: FLP batching works once the HAL's start-up race is avoided,
  also while the watch sleeps; its timestamps are on the hub's unset clock.
- 2026-12-05: worn day, one fix per 120 s, HAL defaults: 14.1 mA, 73 % of
  due fixes.
- 2026-12-06: pre-registered worn day with ON/OFF power save: 1.3 mA lower,
  under the 1.5 mA bar; `mode = none` stays.
- 2026-12-08: pre-registered worn day with our on/off cycle (no HAL):
  18.8 mA, 53 % of due fixes; the hub's reports wait for a wake while the
  watch sleeps, so each cycle stays on 151 s. `backend = hal` stays.
