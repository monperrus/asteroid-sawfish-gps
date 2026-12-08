# How the GPS HAL reaches the receiver: shd's sockets

On the Huawei Watch 2 the u-blox receiver is not a Linux device. It hangs off
the sensor-hub MCU, which the vendor daemon `shd` (`/system/bin/shd`, started
by AsteroidOS's `init.rc`) drives over `/dev/spidev0.0`. The GPS HAL
(`/system/lib/hw/gps.default.so`, u-blox's Android driver) talks only to
`shd`, over unix stream sockets in `/dev/socket/` (root only):

| Socket | Direction | Content |
|---|---|---|
| `shdctl` | client → shd | commands, fixed 1044-byte records; shd answers each with a 1048-byte acknowledgement |
| `shdgpsdata` | shd → client | the receiver's output: UBX (NAV-PVT, NAV-STATUS, ACK/NAK, poll answers) and NMEA |
| `shddata`, `shdflpdata` | | the other sensors; the hub's batched location (FLP) |

Everything below was observed on a sawfish running AsteroidOS 2.2-nightly
(2026-11-29) with a logging proxy (`tools/shd-proxy.py`) and the decompiled
`shd` (Ghidra 12.2 through REA; method and more findings in
[sawfish-shd](https://github.com/monperrus/sawfish-shd)); the description is ours.

## Command records (`shdctl`)

| Offset | Size | Field |
|---|---|---|
| 0 | u32 | record length: `0x414` (1044) |
| 4 | u32 | sensor handle; `0x25` is the GPS (shd maps it through a 46-entry table to its own index) |
| 8 | u32 | 0 |
| 12 | u32 | command |
| 16 | bytes | payload |
| 144 | u32 | payload length |

Commands seen for the GPS handle: `0` activate (the HAL sends one at session
start), `1` deactivate, `4` set parameter. Deactivate takes no payload (length
0) and works from any client: it switches the receiver off in the hub. A HAL
client that dies without ending its session never sends it, and the receiver
then stays on (see the README, "Power"). For set parameter the payload is
the byte `0x01` followed by one complete UBX frame, and the length at offset
144 is `1 + frame length`. A record whose length field is 0 is acknowledged
but nothing is forwarded: shd copies exactly that many payload bytes.

How shd handles a record, as we understand it:

```
reader thread (one per client):
    buf = alloc(4 + 1044)
    read exactly 1044 bytes from the client socket into buf[4..]
    buf.word[0] = client socket          # remembered for the reply
    push buf on the command queue

dispatcher:
    rec = pop command queue
    sensor = lookup(rec.handle)          # 46-entry handle table
    switch rec.command:
        0: activate sensor               # ProcessSensorActive
        1: deactivate sensor             # ProcessSensorDeactive
        4: payload = rec.payload[0 : rec.payload_length]
           pass payload to the MCU for that sensor          # ProcessSensorSetParameter
        ... (43 cases: calibration, MCU logs, low-power mode, AP device status, ...)
    send a 1048-byte acknowledgement to rec.client socket
```

The acknowledgement starts `0x418, 0x25, 1, <command>`; it says the record
was taken, not that the receiver acted on it. The receiver's answer (for a
poll, an ACK/NAK for a configuration) arrives on `shdgpsdata`, to whichever
client is reading it, normally the HAL. Any client may send: shd does not
check who sent a record, only that its payload length is right.

`tools/shd-ubx.py` builds such records: `mon-ver`, `reset hot|warm|cold`,
`raw HEX`.

The HAL is not needed for the receiver to stream. Checked on the watch
2026-12-08, indoors, no HAL process running, the receiver off: a client
connected to `shdgpsdata` and sent activate (command 0) on `0x25`, and
within 8 s the stream ran at 1 Hz. 14439 bytes came in over 20 s: RMC, VTG,
GGA, GLL, GSA and GSV sentences, which are the receiver's own default
output. A `MON-VER` poll sent then was answered (`0a04`) to that client, and
two `ACK-ACK` came in. Deactivate (command 1) stopped it. That client sees
the receiver's ACKs; while the HAL runs, the HAL is that client.

## What the HAL sends at session start

Decoded with pyubx2 (`tools/decode-shd-capture.py`): `CFG-PRT`, `CFG-PMS`,
`CFG-RXM lpMode=0`, `CFG-PM2`, `CFG-NAV5 dynModel=9 (wrist) minElev=15`,
`CFG-MSG` (NAV-STATUS, NAV-PVT and the NMEA sentences at rate 1 on the DDC port), `CFG-NAVX5`
(AssistNow Autonomous, depending on `AGNSS_STRATEGY`, see the README),
`MGA-INI-TIME-UTC` (the system time), and a `CFG-GNSS` poll. Its
`delete_aiding_data` sends nothing; it never sends `CFG-RST`.
The receiver ACKs every one of them except the `CFG-PRT` for the DDC port,
which it NAKs: the HAL sends it with a 23-byte payload, where `CFG-PRT` has
20 (it sends it once before activating `0x25`, once after). Activating
`0x25` brings two `ACK-ACK` before any frame is sent (2026-12-08): a client
that matches answers by class and id must drop them first
(`tools/shd_client.py`).

## Frames for a protocol 18.00 receiver

The receiver speaks UBX protocol 18.00 (`MON-VER`, README). Where a message
has one layout per protocol version, use the one for 18.00, or the receiver
answers ACK-NAK:

- `CFG-PM2`: the version byte must match the length. Version `0x01` at
  44 bytes (u-blox M8 Receiver Description UBX-13003221, §32.11.21.1) and
  version `0x02` at 48 bytes (with `extintInactivityMs`) are both ACKed;
  version 1 at 48 bytes and version 2 at 44 are NAKed (checked 2026-12-08).
  The HAL's own `CFG-PM2` is version 2, 48 bytes. pyubx2 1.4.1 knows only
  the 48-byte layout and builds it even with `version=1`, which is what was
  NAKed on 2026-11-30; `requirements-dev.txt` therefore pins the fork
  `monperrus/pyubx2` (branch `cfg-pm2-v1`), which selects the 44-byte
  layout for `version=1` or a 44-byte payload.
- Power save is accepted. Tested 2026-11-30 indoors, with no fix:
  - 44-byte `CFG-PM2` (cyclic tracking, update 5 s, search 10 s) → ACK;
  - `CFG-RXM lpMode=1` → ACK, and `NAV-PVT` then reports psmState 2
    (acquisition);
  - `lpMode=0` → ACK.

  The HAL sends `lpMode=0` and its own `CFG-PM2` at every session start, so
  the change lasts until the next session.

## The hub's clock

The sensor hub keeps its own clock, and it stamps the fused-location (FLP)
fixes with it. It starts at 2000-01-01 00:00 UTC whenever the hub powers up.
Two dispatcher cases read and set it (from shd's code, checked on the watch
2026-12-01):

| Command | Name in shd's log | Payload | Answer (offset: field) |
|---|---|---|---|
| `9` | `ProcessDateTimeConifg` | u32 UTC seconds since 1970 at 16, s16 zone at 20 | 16: s32 result (0 done, -1 the hub did not answer) |
| `0x1a` | `ProcessGetDateTime` | none | 16: result; 20: u32 seconds; 24: u16 zone |

A get answer carries the hub's time at the *previous* get (seen on the watch:
each answer equals the system time of the request before), so read it twice.
After a set, the hub's clock keeps UTC to within 1 s. Any valid sensor handle
passes the handle check; `tools/shd-time.py` uses
`0x25`. The meaning of the zone is not known; 0 is sent. To the hub, shd
passes the seconds and the zone big-endian, as two tagged fields (tag 1,
4 bytes; tag 2, 2 bytes).

shd keeps the zone it was last given, and when the hub reboots while shd
runs, it sends the hub the system time with that zone again. Nothing sets
the clock on a fresh boot, though: on AsteroidOS no client sends command 9,
so the FLP fixes read as the year 2000. `systemd/shd-time.timer` runs
`shd-time.py set` 30 s after boot, after every change of the system clock,
and every 6 h.

## The hub's batched location (handle `0x2d`)

`flp.default.so` drives the hub's fused location on handle `0x2d` (captured
on `shdctl` with `tools/shd-proxy.py`, 2026-12-01):

| Command | Payload | Length field (144) | Meaning |
|---|---|---|---|
| `4` set parameter | `03 <mode>` | 2 | `type 3, mode` in shd's log; the HAL sends mode 2 |
| `10` set batch | u32 period in ms, u32 batch | 0 (shd reads the 8 bytes anyway) | `ProcessSensorBatch` |
| `0` activate | none | 0 | the receiver starts in the hub |
| `11` flush | none | 0 | the hub sends what it holds, then a flush-complete record |
| `1` deactivate | none | 0 | the receiver stops; the HAL also deactivates `0x25` |

The HAL always sends set batch `{1000, 15}` (`{1000, 3}` in its "real
mode"), whatever period its client asks for. The client's period only
drives the HAL's own duty cycle (below).

`shdflpdata` carries 32-byte records; the first byte is the type: `0` a
location, `1` satellite view (SV), `0x80` flush complete. The HAL treats a
location record as a fix (indoors, with no fix, none came in 120 s). Its
layout, as `FLPLocationIf::parseLocationData` reads it (not yet checked
against a capture outdoors):

| Offset | Type | Field |
|---|---|---|
| 0 | u8 | type, 0 |
| 4 | f32 | latitude, degrees |
| 8 | f32 | longitude, degrees |
| 0xc | f32 | speed, m/s |
| 0x10 | f32 | accuracy, m |
| 0x14 | u32 | time, seconds on the hub's clock (UTC once set, below) |
| 0x18 | f32 | altitude, m (0: none) |
| 0x1c | f32 | bearing, degrees (0: none) |

For a client period of 60 s and more the HAL switches the GPS off at the
first location record (its "GPS close" timer); below that it keeps it on
and skips records to the period. While `0x2d`
is active the hub produces about two records a second (one location, one
SV, with or without a fix) and pushes them in reports of up to 512 bytes
(16 records). Each 512-byte report takes four messages over SPI, each one
an interrupt (`spidev wake irq`, GPIO 50, wakeup source `mcu_commu`) that
wakes a suspended watch.

Measured with `tools/shd-flp.py run` (no HAL), indoors, no fix, 2026-12-01:

| Set batch | Mode | Reports | `mcu_commu` messages |
|---|---|---|---|
| `{1000, 15}` (the HAL's) | 2 | one 512-byte report every 8.0 s | 64 in 123 s |
| `{60000, 15}` | 2 | every 8.0 s | 76 in 123 s |
| `{1000, 255}` and `{60000, 255}` | 2 | every 8.0 s | 66, 71 in 123 s |
| `{60000, 1}` | 2 | one 32- or 64-byte report every second | 127 in 123 s |
| `{60000, 15}` | 0, 1, 3, 4, 5, 2 | every 8.0 s | 35 to 41 in 63 s |

shd passes the period on unchanged (its log: `period:60000`); the hub does
not honour it for its output, at least without a fix. Batch sets how many
records it holds before a report, up to its 512 bytes. The mode byte changes
nothing visible. With `0x2d` deactivated the hub sends nothing.

The HAL's duty cycle (its code, and its log through `/system/bin/logcat`):
after activating, it waits for a location for up to 120 s (60 s when it had
one before); on a location, or when that wait ends with a flush that brings
none, it deactivates `0x2d` for the period minus 20 s (minus 40 s above
2 h), then activates again. Seen indoors at period 60 s: on 120 s, off
40 s, and no hub message while off. Outdoors the wait ends with the first
report that holds a location, so with batch 15 the receiver stays on for at
least one 8 s report per cycle.
