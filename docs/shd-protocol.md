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

## What the HAL sends at session start

Decoded with pyubx2 (`tools/decode-shd-capture.py`): `CFG-PRT`, `CFG-PMS`,
`CFG-RXM lpMode=0`, `CFG-PM2`, `CFG-NAV5 dynModel=9 (wrist) minElev=15`,
`CFG-MSG` (NAV-STATUS, NAV-PVT and the NMEA sentences at rate 1 on the DDC port), `CFG-NAVX5`
(AssistNow Autonomous, depending on `AGNSS_STRATEGY`, see the README),
`MGA-INI-TIME-UTC` (the system time), and a `CFG-GNSS` poll. Its
`delete_aiding_data` sends nothing; it never sends `CFG-RST`.
The receiver ACKs every one of them except the second `CFG-PRT`, which it NAKs.

## Frames for a protocol 18.00 receiver

The receiver speaks UBX protocol 18.00 (`MON-VER`, README). Where a message
has one layout per protocol version, use the one for 18.00, or the receiver
answers ACK-NAK:

- `CFG-PM2` is version `0x01`, 44 bytes (u-blox M8 Receiver Description
  UBX-13003221, §32.11.21.1: protocols 15 to 23.01). The 48-byte layout
  (version `0x02`, with `extintInactivityMs`) is NAKed. The HAL's own
  `CFG-PM2` is 44 bytes. pyubx2 1.4.1 knows only the 48-byte layout and
  builds it even with `version=1`; `requirements-dev.txt` therefore pins the
  fork `monperrus/pyubx2` (branch `cfg-pm2-v1`), which selects the 44-byte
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
