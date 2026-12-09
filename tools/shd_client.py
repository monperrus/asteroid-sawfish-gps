#!/usr/bin/env python3
"""A client of shd's sockets for the GPS receiver, with no vendor HAL and no libhybris (root, on the watch).

    shd_client.py gps [--seconds 20] [--power-save] [--nmea] [--json]
    shd_client.py flp-batch [--seconds 600] [--json]
    shd_client.py flp-cycle [--period 120] [--cycles 3] [--cap 120] [--peek 8] [--json]

`gps` starts the receiver as gps.default.so does (activate handle 0x25, then
the HAL's start configuration, each frame checked for ACK-ACK or ACK-NAK on
shdgpsdata), reads the stream for SECONDS and stops it (deactivate 0x25).
It prints which frames were acknowledged, the NMEA sentence counts, how many
RMC had a fix and the NAV-PVT power-save states; with --nmea the sentences
themselves (they hold the position: on the watch only). --power-save sends
CFG-PM2 v1 cyclic tracking (update 1 s, search 10 s) and CFG-RXM lpMode=1
in place of the HAL's CFG-PM2 and lpMode=0.

shd's sockets (docs/shd-protocol.md):
- /dev/socket/shdctl takes 1044-byte command records (handle at 4, command
  at 12, payload at 16, payload length at 144) and answers each with a
  1048-byte acknowledgement starting 0x418, handle, 1, command: the record
  was taken, not acted on;
- /dev/socket/shdgpsdata carries the receiver's output, UBX and NMEA, to
  every connected client, the answers to our frames included.

`flp-batch` runs the hub's batched location (handle 0x2d) for SECONDS as
flp.default.so does (set parameter `03 02`, set batch {1000 ms, 15},
activate), flushes, stops, and counts the records. `flp-cycle` is the
on/off cycle the HAL runs for periods of a minute and more, ours: switch
0x2d on, take the first location record or stop at CAP seconds, switch 0x2d
and 0x25 off, sleep until the next due time on a CLOCK_BOOTTIME_ALARM timer,
which wakes a suspended watch. While the watch sleeps the hub holds its
reports, so the cycle peeks: every PEEK seconds an alarm wakes it, a flush
brings what the hub holds, and the watch sleeps again (--peek 0 waits on
the socket instead, right only on USB). Between peeks and during the off
time nothing here holds the watch awake. Both print counts and times, never positions.
--accuracy M keeps the hub on until a location of M metres or better (or
CAP); the default 0 keeps the first one, as the HAL does.

/dev/socket/shdflpdata carries 32-byte records; byte 0 is the type: 0 a
location (sent only with a fix), 1 satellite view, 0x80 flush complete
(flp.default.so's FLPLocationIf::parseLocationData).

The start configuration is the HAL's, as captured on shdctl (2026-11-29),
MGA-INI-TIME-UTC built from the system clock. Nothing here sends a position
anywhere.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import select
import socket
import struct
import sys
import time
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

SHDCTL = "/dev/socket/shdctl"
SHDGPSDATA = "/dev/socket/shdgpsdata"
SHDFLPDATA = "/dev/socket/shdflpdata"
RECORD = 0x414
ACK_LEN = 0x418
PAYLOAD_LEN_OFFSET = 144
GPS = 0x25
FLP = 0x2D
ACTIVATE, DEACTIVATE, SET_PARAMETER, BATCH, FLUSH = 0, 1, 4, 10, 11
FLP_RECORD = 32
LOCATION, SV, FLUSH_DONE = 0x00, 0x01, 0x80
CLOCK_BOOTTIME_ALARM = 9  # linux/time.h; not in Python's time module
WAKE_LOCK, WAKE_UNLOCK = "/sys/power/wake_lock", "/sys/power/wake_unlock"

# gps.default.so's session start, in its order (shdctl capture, 2026-11-29),
# after it activates 0x25. MGA-INI-TIME-UTC follows, built from the clock.
HAL_START = (
    # 23-byte payload where CFG-PRT has 20: the receiver NAKs it (docs/shd-protocol.md)
    ("CFG-PRT ddc", "b56206001700000000390084000000000000000700030000000000e1d49991"),
    ("CFG-PMS", "b5620686080000010000000000009561"),
    ("CFG-RXM lpMode=0", "b5620611020008002191"),
    ("CFG-PM2 hal", "b562063b30000206000000104301e80300001027000000000000000000002c0100004fc1030086020000fe00000064400100000000005a2c"),
    ("CFG-PRT uart", "b5620600140001000000d0080000802500000000000000000000986b"),
    ("CFG-NAV5", "b56206242400ffff090300000000102700000f00fa00fa0064002c01000000120000000000000000000035f8"),
    ("CFG-MSG NAV-STATUS", "b562060103000103010f49"),
    ("CFG-MSG NAV-PVT", "b562060103000107011351"),
    ("CFG-MSG GGA", "b56206010300f00001fb10"),
    ("CFG-MSG GLL", "b56206010300f00101fc12"),
    ("CFG-MSG GSA", "b56206010300f00201fd14"),
    ("CFG-MSG GSV", "b56206010300f00301fe16"),
    ("CFG-MSG RMC", "b56206010300f00401ff18"),
    ("CFG-MSG VTG", "b56206010300f00501001a"),
    ("CFG-MSG GST", "b56206010300f00701021e"),
    ("CFG-MSG 0b33", "b562060103000b330149c7"),
    ("CFG-NAVX5 1", "b562062328000000004000000000000000000000000000000000000000000000000100000000000000000000000092c6"),
    ("CFG-NAVX5 2", "b56206232800000000040000000000000000000000000001000000000000000000000000000000000000000000005624"),
)
RXM_LPMODE_1 = "b5620611020000011a82"
LEAP_SECONDS = 18  # GPS - UTC since 2017


def ubx(cls: int, mid: int, payload: bytes) -> bytes:
    body = bytes([cls, mid]) + struct.pack("<H", len(payload)) + payload
    a = b = 0
    for x in body:
        a = (a + x) & 0xFF
        b = (b + a) & 0xFF
    return b"\xb5\x62" + body + bytes([a, b])


def pm2_cyclic(update_ms: int, search_ms: int) -> bytes:
    """CFG-PM2 version 1 (44 bytes, protocol 18.00): cyclic tracking."""
    payload = struct.pack("<BBBBIIIIHH", 1, 0, 0, 0, 0x00021400, update_ms, search_ms, 0, 0, 0) + bytes(20)
    return ubx(0x06, 0x3B, payload)


def mga_ini_time_utc(now: datetime, acc_s: int = 2) -> bytes:
    """MGA-INI-TIME-UTC from a UTC time, accuracy acc_s seconds (as tools/mga-eph.py)."""
    payload = struct.pack("<BBBbHBBBBBBIHHI", 0x10, 0, 0, LEAP_SECONDS, now.year, now.month, now.day,
                          now.hour, now.minute, now.second, 0, now.microsecond * 1000, acc_s, 0, 0)
    return ubx(0x13, 0x40, payload)


def start_frames(power_save: bool, now: datetime) -> list[tuple[str, bytes]]:
    frames = [(name, bytes.fromhex(h)) for name, h in HAL_START]
    if power_save:
        frames = [(n, f) for n, f in frames if n not in ("CFG-RXM lpMode=0", "CFG-PM2 hal")]
        frames.insert(2, ("CFG-PM2 cyclic 1 s", pm2_cyclic(1000, 10000)))
        frames.insert(3, ("CFG-RXM lpMode=1", bytes.fromhex(RXM_LPMODE_1)))
    return frames + [("MGA-INI-TIME-UTC", mga_ini_time_utc(now))]


def record(handle: int, command: int, payload: bytes = b"", length: int | None = None) -> bytes:
    """One 1044-byte shdctl record; `length` is the payload length field (offset 144)."""
    rec = bytearray(RECORD)
    struct.pack_into("<IIII", rec, 0, RECORD, handle, 0, command)
    rec[16 : 16 + len(payload)] = payload
    struct.pack_into("<I", rec, PAYLOAD_LEN_OFFSET, len(payload) if length is None else length)
    return bytes(rec)


def ack_ok(ack: bytes, handle: int, command: int) -> bool:
    return len(ack) >= 16 and struct.unpack_from("<IIII", ack) == (ACK_LEN, handle, 1, command)


class Ctl:
    """One connection to shdctl; every command waits for shd's acknowledgement."""

    def __init__(self, path: str = SHDCTL) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(5)
        self.s.connect(path)

    def command(self, handle: int, command: int, payload: bytes = b"", length: int | None = None) -> bool:
        self.s.sendall(record(handle, command, payload, length))
        ack = b""
        while len(ack) < ACK_LEN:
            chunk = self.s.recv(ACK_LEN - len(ack))
            if not chunk:
                break
            ack += chunk
        return ack_ok(ack, handle, command)

    def send_ubx(self, frame: bytes) -> bool:
        return self.command(GPS, SET_PARAMETER, b"\x01" + frame)

    def close(self) -> None:
        self.s.close()


Item = tuple  # ("nmea", str) or ("ubx", cls, id, payload)


class Stream:
    """Split the receiver's byte stream into NMEA sentences and checked UBX frames."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[Item]:
        self.buf.extend(data)
        out: list[Item] = []
        b = self.buf
        i = 0
        while i < len(b):
            if b[i] == 0x24:  # '$'
                end = b.find(b"\n", i)
                if end < 0:
                    break
                out.append(("nmea", b[i:end].decode("ascii", "replace").strip()))
                i = end + 1
            elif b[i] == 0xB5 and i + 1 < len(b) and b[i + 1] == 0x62:
                if i + 6 > len(b):
                    break
                n = b[i + 4] | b[i + 5] << 8
                if i + 8 + n > len(b):
                    break
                frame = bytes(b[i : i + 8 + n])
                if ubx(frame[2], frame[3], frame[6:-2]) == frame:
                    out.append(("ubx", frame[2], frame[3], frame[6:-2]))
                    i += 8 + n
                else:
                    i += 1
            else:
                i += 1
        del b[:i]
        return out


def psm_state(nav_pvt: bytes) -> int | None:
    """NAV-PVT flags (byte 21) bits 2-4: 0 n/a, 1 enabled, 2 acquisition, 3 tracking, 4 power optimised, 5 inactive."""
    return (nav_pvt[21] >> 2) & 7 if len(nav_pvt) >= 92 else None


class GpsSession:
    """The receiver, started and read through shd, no HAL."""

    def __init__(self, ctl_path: str = SHDCTL, data_path: str = SHDGPSDATA) -> None:
        self.data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.data.connect(data_path)
        self.ctl = Ctl(ctl_path)
        self.stream = Stream()
        self.pending: collections.deque[Item] = collections.deque()

    def fileno(self) -> int:
        return self.data.fileno()

    def _pump(self, timeout: float) -> bool:
        """Read what arrived within timeout into pending; False when shd closed the socket."""
        r, _, _ = select.select([self.data], [], [], timeout)
        if not r:
            return True
        chunk = self.data.recv(4096)
        if not chunk:
            return False
        self.pending.extend(self.stream.feed(chunk))
        return True

    def _await_ack(self, frame: bytes, timeout: float) -> str:
        """ACK or NAK for this frame, or `none`; other items stay pending.

        CFG frames are answered by ACK-ACK/ACK-NAK (class 05) naming class and
        id; MGA frames by MGA-ACK (13 60): byte 0 is 1 when accepted, byte 3
        the message id.
        """
        want = frame[2:4]
        end = time.monotonic() + timeout
        while True:
            for item in self.pending:
                if item[0] != "ubx":
                    continue
                if item[1] == 0x05 and item[3][:2] == want:
                    self.pending.remove(item)
                    return "ACK" if item[2] == 0x01 else "NAK"
                if want[0] == 0x13 and (item[1], item[2]) == (0x13, 0x60) and item[3][3:4] == want[1:2]:
                    self.pending.remove(item)
                    return "ACK" if item[3][0] == 1 else "NAK"
            left = end - time.monotonic()
            if left <= 0 or not self._pump(min(left, 0.2)):
                return "none"

    def _drop_acks(self) -> int:
        acks = [i for i in self.pending if i[0] == "ubx" and (i[1] == 0x05 or (i[1], i[2]) == (0x13, 0x60))]
        for i in acks:
            self.pending.remove(i)
        return len(acks)

    def start(self, power_save: bool = False, ack_timeout: float = 1.0, settle: float = 1.0) -> dict[str, str]:
        """Activate 0x25 and configure the receiver; each frame's answer (ACK, NAK, none, or not taken by shd).

        Activation itself brings ACKs nobody here asked for (2 seen on
        2026-12-08, with no frame sent): they are counted under `activate`
        after SETTLE seconds and dropped, and any ACK still pending is
        dropped before each frame, so an answer is never a stale one.
        """
        if not self.ctl.command(GPS, ACTIVATE):
            raise OSError("shd did not take activate 0x25")
        end = time.monotonic() + settle
        while (left := end - time.monotonic()) > 0 and self._pump(left):
            pass
        answers: dict[str, str] = {"activate": f"{self._drop_acks()} unrequested ACKs"}
        for name, frame in start_frames(power_save, datetime.now(UTC)):
            self._drop_acks()
            answers[name] = self._await_ack(frame, ack_timeout) if self.ctl.send_ubx(frame) else "not taken"
        return answers

    def read(self, timeout: float) -> list[Item]:
        """What is pending, else what arrives within timeout; raises EOFError when shd closed the stream."""
        if not self.pending and not self._pump(timeout):
            raise EOFError("shdgpsdata closed")
        items = list(self.pending)
        self.pending.clear()
        return items

    def items(self, seconds: float) -> Iterator[Item]:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            yield from self.read(min(left, 0.5))

    def stop(self) -> bool:
        try:
            return self.ctl.command(GPS, DEACTIVATE)
        finally:
            self.ctl.close()
            self.data.close()


@dataclass(frozen=True)
class FlpFix:
    """One location record. Time: the hub's clock, UTC once shd-time has set it; whole seconds."""

    utc_s: int
    lat: float
    lon: float
    alt: float
    acc: float
    speed: float
    bearing: float


def parse_flp(data: bytes) -> list[FlpFix | int]:
    """32-byte records -> a FlpFix per location record, the type byte for any other record.

    Location layout, from FLPLocationIf::parseLocationData (flp.default.so):
    f32 latitude at 4, longitude at 8, speed at 0xc, accuracy at 0x10,
    u32 seconds at 0x14, f32 altitude at 0x18, bearing at 0x1c.
    """
    out: list[FlpFix | int] = []
    for i in range(0, len(data) - FLP_RECORD + 1, FLP_RECORD):
        r = data[i : i + FLP_RECORD]
        if r[0] == LOCATION:
            lat, lon, speed, acc, t, alt, bearing = struct.unpack_from("<ffffIff", r, 4)
            out.append(FlpFix(t, lat, lon, alt, acc, speed, bearing))
        else:
            out.append(r[0])
    return out


def boottime() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def wake_lock(name: str, seconds: float) -> None:
    """A timed kernel wake lock: it lapses by itself if we die holding it."""
    with open(WAKE_LOCK, "w") as f:
        f.write(f"{name} {int(seconds * 1e9)}")


def wake_unlock(name: str) -> None:
    with open(WAKE_UNLOCK, "w") as f:
        f.write(name)


class FlpSession:
    """The hub's batched location (0x2d) through shd, no HAL."""

    def __init__(self, ctl_path: str = SHDCTL, data_path: str = SHDFLPDATA) -> None:
        self.data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.data.connect(data_path)
        self.ctl = Ctl(ctl_path)
        self.buf = b""

    def fileno(self) -> int:
        return self.data.fileno()

    def start(self, mode: int = 2, period_ms: int = 1000, batch: int = 15) -> bool:
        """The HAL's start: set parameter `03 <mode>`, set batch, activate; True if shd took all three."""
        return (self.ctl.command(FLP, SET_PARAMETER, bytes([3, mode]))
                and self.ctl.command(FLP, BATCH, struct.pack("<II", period_ms, batch), length=0)
                and self.ctl.command(FLP, ACTIVATE))

    def read(self, timeout: float) -> list[FlpFix | int]:
        """Records that arrive within timeout ([] if none); raises EOFError when shd closed the stream."""
        r, _, _ = select.select([self.data], [], [], max(timeout, 0))
        if not r:
            return []
        chunk = self.data.recv(4096)
        if not chunk:
            raise EOFError("shdflpdata closed")
        self.buf += chunk
        whole = len(self.buf) - len(self.buf) % FLP_RECORD
        records, self.buf = self.buf[:whole], self.buf[whole:]
        return parse_flp(records)

    def flush(self) -> bool:
        return self.ctl.command(FLP, FLUSH, length=0)

    def off(self) -> bool:
        """Deactivate 0x2d and 0x25, as the HAL does."""
        return self.ctl.command(FLP, DEACTIVATE) & self.ctl.command(GPS, DEACTIVATE)

    def close(self) -> None:
        self.ctl.close()
        self.data.close()


def flp_batch(seconds: float, session: FlpSession | None = None) -> dict:
    """One continuous batch: every record for SECONDS, then a flush."""
    s = session or FlpSession()
    kinds: collections.Counter[str] = collections.Counter()
    fixes: list[FlpFix] = []
    t0 = boottime()
    try:
        out: dict = {"start": s.start()}
        flushed_at = None
        while True:
            now = boottime()
            if flushed_at is None and now - t0 >= seconds:
                out["flush"] = s.flush()
                flushed_at = now
            if flushed_at is not None and (kinds["flush_done"] or now - flushed_at >= 5):
                break
            for r in s.read(1.0):
                if isinstance(r, FlpFix):
                    fixes.append(r)
                    kinds["location"] += 1
                else:
                    kinds[{SV: "sv", FLUSH_DONE: "flush_done"}.get(r, f"type_{r:#x}")] += 1
    finally:
        out["off"] = s.off()
        s.close()
    out.update(elapsed_s=round(boottime() - t0, 1), records=dict(kinds))
    out.update(fix_summary(fixes))
    return out


def fix_summary(fixes: list[FlpFix]) -> dict:
    """Counts, accuracy and time span of fixes; no positions."""
    if not fixes:
        return {"fixes": 0}
    acc = sorted(f.acc for f in fixes)
    return {"fixes": len(fixes), "acc_median_m": acc[len(acc) // 2],
            "first_utc": fixes[0].utc_s, "last_utc": fixes[-1].utc_s,
            "hub_minus_system_s": round(fixes[-1].utc_s - time.time())}


class AlarmTimer:
    """One CLOCK_BOOTTIME_ALARM timerfd (root): its expiry wakes a suspended watch."""

    def __init__(self) -> None:
        self.fd = os.timerfd_create(CLOCK_BOOTTIME_ALARM, flags=os.TFD_CLOEXEC)

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        os.timerfd_settime(self.fd, initial=seconds)
        os.read(self.fd, 8)

    def close(self) -> None:
        os.close(self.fd)


@dataclass
class Cycle:
    """One on/off cycle: when it began (boottime), how long 0x2d was on, the fix if any."""

    started: float
    on_s: float
    fix: FlpFix | None
    records: int


LOCK = "shd-flp-cycle"


FLUSH_WAIT_S = 3.0  # awake after a peek's flush, for the held records and the flush-complete record


def take(records: list[FlpFix | int], fix: FlpFix | None, accuracy: float) -> tuple[FlpFix | None, int, bool, bool]:
    """Scan records in order: (best fix, records up to the stop, a fix good enough, flush complete seen)."""
    n = 0
    for r in records:
        n += 1
        if isinstance(r, FlpFix):
            if fix is None or r.acc < fix.acc:
                fix = r
            if accuracy <= 0 or r.acc <= accuracy:
                return fix, n, True, False
        elif r == FLUSH_DONE:
            return fix, n, False, True
    return fix, n, False, False


def flp_cycles(period: float, cap: float = 120.0, session_factory=FlpSession,
               timer: AlarmTimer | None = None, lock: bool = True,
               accuracy: float = 0.0, peek: float = 8.0) -> Generator[Cycle, None, None]:
    """Endless on/off cycles at PERIOD seconds: 0x2d on until a location or CAP, then off until the next due time.

    While the watch sleeps the hub holds its reports (the kernel's `hwmcusleep`
    drives the `ap_status` GPIO low at suspend) and wakes the watch only about
    150 s after `0x2d` goes on (worn day 2026-12-08). So with PEEK > 0 the
    cycle does not wait on the data socket: it sleeps PEEK seconds on the
    alarm timer, wakes, flushes (the hub sends what it holds), reads until the
    flush-complete record under a wake lock, and peeks again until a location
    or CAP. CAP and the peeks run on CLOCK_BOOTTIME, suspend included. PEEK 0
    waits on the socket, which is right only while the watch stays awake.

    ACCURACY 0 keeps the first location, as the HAL does; above 0 the hub
    stays on until a location reports that accuracy (m) or better, or CAP,
    and the cycle keeps the best one seen. The first location after a start
    is the roughest (60-70 m indoors 2026-12-08, against 12 m once running).

    A timed wake lock covers the start, each peek's flush and read, and the
    steps between the fix and the timer being armed (the caller writes the fix
    meanwhile); nothing is held between peeks or while off.
    """
    timer = timer or AlarmTimer()
    due = boottime()
    try:
        while True:
            if lock:
                wake_lock(LOCK, 10)
            started = boottime()
            s = session_factory()
            fix: FlpFix | None = None
            records = 0
            try:
                if not s.start():
                    raise OSError("shd did not take the FLP start")
                if lock:
                    wake_unlock(LOCK)
                done = False
                while not done and (left := started + cap - boottime()) > 0:
                    if peek <= 0:
                        fix, n, done, _ = take(s.read(min(left, 10.0)), fix, accuracy)
                        records += n
                        continue
                    timer.sleep(min(peek, left))
                    if lock:
                        wake_lock(LOCK, 10)
                    s.flush()
                    flushed = False
                    deadline = boottime() + FLUSH_WAIT_S
                    while not (done or flushed) and (wait := deadline - boottime()) > 0:
                        fix, n, done, flushed = take(s.read(wait), fix, accuracy)
                        records += n
                    if lock and not done:
                        wake_unlock(LOCK)
                if lock:
                    wake_lock(LOCK, 10)
            finally:
                s.off()
                s.close()
            yield Cycle(started, round(boottime() - started, 1), fix, records)
            due += period
            while due < boottime():  # a cycle longer than the period: skip what is past
                due += period
            if lock:
                wake_unlock(LOCK)
            timer.sleep(due - boottime())
    finally:
        timer.close()
        if lock:
            with contextlib.suppress(OSError):
                wake_unlock(LOCK)


def gps_summary(seconds: float, power_save: bool, print_nmea: bool) -> dict:
    s = GpsSession()
    try:
        out: dict = {"answers": s.start(power_save)}
        kinds: collections.Counter[str] = collections.Counter()
        psm: collections.Counter[str] = collections.Counter()
        fixed = 0
        for item in s.items(seconds):
            if item[0] == "nmea":
                text = item[1]
                kinds[text[3:6]] += 1
                fixed += text[3:6] == "RMC" and text.split(",")[2:3] == ["A"]
                if print_nmea:
                    print(text, flush=True)
            else:
                kinds[f"UBX {item[1]:02x}{item[2]:02x}"] += 1
                if (item[1], item[2]) == (0x01, 0x07):
                    psm[str(psm_state(item[3]))] += 1
        out.update(seconds=seconds, counts=dict(kinds), rmc_fixed=fixed, psm_states=dict(psm))
    finally:
        out["deactivate"] = s.stop()
    return out


def cycle_summary(period: float, cycles: int, cap: float, accuracy: float = 0.0, peek: float = 8.0) -> dict:
    out: list[dict] = []
    t0 = boottime()
    gen = flp_cycles(period, cap, accuracy=accuracy, peek=peek)
    try:
        for c in gen:
            out.append({"at_s": round(c.started - t0, 1), "on_s": c.on_s, "records": c.records,
                        "fix": c.fix is not None, "acc_m": c.fix.acc if c.fix else None})
            if len(out) == cycles:
                break
    finally:
        gen.close()
    return {"period": period, "cap": cap, "accuracy": accuracy, "peek": peek, "cycles": out, "elapsed_s": round(boottime() - t0, 1)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gps", help="start the receiver without the HAL, read it, stop it")
    g.add_argument("--seconds", type=float, default=20)
    g.add_argument("--power-save", action="store_true")
    g.add_argument("--nmea", action="store_true", help="print the sentences (positions: on the watch only)")
    g.add_argument("--json", action="store_true")
    b = sub.add_parser("flp-batch", help="one continuous hub batch, then a flush; counts only")
    b.add_argument("--seconds", type=float, default=600)
    b.add_argument("--json", action="store_true")
    c = sub.add_parser("flp-cycle", help="on/off cycles at PERIOD s, asleep between them; counts and times only")
    c.add_argument("--period", type=float, default=120)
    c.add_argument("--cycles", type=int, default=3)
    c.add_argument("--cap", type=float, default=120, help="longest on time without a fix, s (the HAL's: 120)")
    c.add_argument("--accuracy", type=float, default=0, help="stay on for a fix this good, m (0: the first, as the HAL)")
    c.add_argument("--peek", type=float, default=8,
                   help="wake and flush every PEEK s while on (the hub holds reports while the watch sleeps); 0: wait")
    c.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "gps":
        res = gps_summary(a.seconds, a.power_save, a.nmea)
    elif a.cmd == "flp-batch":
        res = flp_batch(a.seconds)
    else:
        res = cycle_summary(a.period, a.cycles, a.cap, a.accuracy, a.peek)
    if a.json:
        print(json.dumps(res))
    else:
        for k, v in res.items():
            print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
