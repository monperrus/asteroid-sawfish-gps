#!/usr/bin/env python3
"""A client of shd's sockets for the GPS receiver, with no vendor HAL and no libhybris (root, on the watch).

    shd_client.py gps [--seconds 20] [--power-save] [--nmea] [--json]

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

The start configuration is the HAL's, as captured on shdctl (2026-11-29),
MGA-INI-TIME-UTC built from the system clock. Nothing here sends a position
anywhere.
"""

from __future__ import annotations

import argparse
import collections
import json
import select
import socket
import struct
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime

SHDCTL = "/dev/socket/shdctl"
SHDGPSDATA = "/dev/socket/shdgpsdata"
RECORD = 0x414
ACK_LEN = 0x418
PAYLOAD_LEN_OFFSET = 144
GPS = 0x25
ACTIVATE, DEACTIVATE, SET_PARAMETER = 0, 1, 4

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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gps", help="start the receiver without the HAL, read it, stop it")
    g.add_argument("--seconds", type=float, default=20)
    g.add_argument("--power-save", action="store_true")
    g.add_argument("--nmea", action="store_true", help="print the sentences (positions: on the watch only)")
    g.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = gps_summary(a.seconds, a.power_save, a.nmea)
    if a.json:
        print(json.dumps(res))
    else:
        for k, v in res.items():
            print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
