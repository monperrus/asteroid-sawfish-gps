#!/usr/bin/env python3
"""Drive the sensor hub's batched location (FLP, handle 0x2d) through shd, without the HAL (root, on the watch).

    shd-flp.py run [--period-ms 1000] [--batch 15] [--mode 2] [--seconds 120] [--json]
    shd-flp.py off

`run` sends what flp.default.so sends at session start, with our values:
set parameter (command 4, payload `03 <mode>`), set batch (command 10,
payload u32 period_ms, u32 batch), activate (command 0); then reads
/dev/socket/shdflpdata for SECONDS and counts the reports and the hub's
messages (`mcu_commu` in /sys/kernel/debug/wakeup_sources), flushes once
(command 11), and deactivates handles 0x2d and 0x25. The HAL always sends
period 1000 and batch 15 (3 in its "real mode"), whatever period its client
asks for. Report contents are not printed (they hold positions), only sizes.

`off` deactivates 0x2d and 0x25 (a run that was killed leaves them on).
"""

from __future__ import annotations

import argparse
import json
import select
import socket
import struct
import sys
import time

RECORD = 0x414
FLP = 0x2D
GPS = 0x25
CMD_ACTIVATE, CMD_DEACTIVATE, CMD_SET_PARAMETER, CMD_BATCH, CMD_FLUSH = 0, 1, 4, 10, 11
PAYLOAD_LEN_OFFSET = 144
WAKEUP_SOURCES = "/sys/kernel/debug/wakeup_sources"


def record(handle: int, command: int, payload: bytes = b"", length: int | None = None) -> bytes:
    """One 1044-byte shdctl record; `length` is the payload length field (offset 144)."""
    rec = bytearray(RECORD)
    struct.pack_into("<IIII", rec, 0, RECORD, handle, 0, command)
    rec[16 : 16 + len(payload)] = payload
    struct.pack_into("<I", rec, PAYLOAD_LEN_OFFSET, len(payload) if length is None else length)
    return bytes(rec)


def batch_payload(period_ms: int, batch: int) -> bytes:
    return struct.pack("<II", period_ms, batch)


def ack_ok(ack: bytes, handle: int, command: int) -> bool:
    if len(ack) < 16:
        return False
    length, h, _one, cmd = struct.unpack_from("<IIII", ack)
    return length == 0x418 and h == handle and cmd == command


def mcu_commu() -> tuple[int, int]:
    """(active_count, wakeup_count) of the hub's wakeup source."""
    with open(WAKEUP_SOURCES) as f:
        for line in f:
            p = line.split()
            if p and p[0] == "mcu_commu":
                return int(p[1]), int(p[3])
    raise RuntimeError("mcu_commu not in " + WAKEUP_SOURCES)


class Ctl:
    def __init__(self) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect("/dev/socket/shdctl")
        self.s.settimeout(3)

    def send(self, handle: int, command: int, payload: bytes = b"", length: int | None = None) -> bool:
        self.s.sendall(record(handle, command, payload, length))
        ack = b""
        while len(ack) < 0x418:
            chunk = self.s.recv(0x418 - len(ack))
            if not chunk:
                break
            ack += chunk
        return ack_ok(ack, handle, command)

    def close(self) -> None:
        self.s.close()


def off() -> dict:
    ctl = Ctl()
    try:
        return {"deactivate_flp": ctl.send(FLP, CMD_DEACTIVATE), "deactivate_gps": ctl.send(GPS, CMD_DEACTIVATE)}
    finally:
        ctl.close()


def run(period_ms: int, batch: int, mode: int, seconds: float) -> dict:
    data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    data.connect("/dev/socket/shdflpdata")
    ctl = Ctl()
    out: dict = {"period_ms": period_ms, "batch": batch, "mode": mode, "seconds": seconds}
    sizes: list[int] = []
    arrivals: list[float] = []
    try:
        a0, w0 = mcu_commu()
        t0 = time.monotonic()
        out["set_mode"] = ctl.send(FLP, CMD_SET_PARAMETER, bytes([3, mode]))
        out["set_batch"] = ctl.send(FLP, CMD_BATCH, batch_payload(period_ms, batch), length=0)
        out["activate"] = ctl.send(FLP, CMD_ACTIVATE)
        flushed = False
        while True:
            now = time.monotonic()
            if not flushed and now - t0 >= seconds:
                out["flush"] = ctl.send(FLP, CMD_FLUSH, length=0)
                flushed, t_flush = True, now
            if flushed and now - t_flush >= 3:
                break
            r, _, _ = select.select([data], [], [], 0.5)
            if r:
                chunk = data.recv(4096)
                if not chunk:
                    break
                sizes.append(len(chunk))
                arrivals.append(round(time.monotonic() - t0, 1))
        a1, w1 = mcu_commu()
    finally:
        out.update(off())
        ctl.close()
        data.close()
    out.update(
        elapsed_s=round(time.monotonic() - t0, 1),
        reports=len(sizes),
        report_bytes=sum(sizes),
        report_sizes=sorted(set(sizes)),
        first_arrivals_s=arrivals[:8],
        mcu_commu_messages=a1 - a0,
        mcu_commu_wakeups=w1 - w0,
    )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="one hub FLP session with our batch values")
    r.add_argument("--period-ms", type=int, default=1000)
    r.add_argument("--batch", type=int, default=15)
    r.add_argument("--mode", type=int, default=2)
    r.add_argument("--seconds", type=float, default=120)
    r.add_argument("--json", action="store_true")
    o = sub.add_parser("off", help="deactivate handles 0x2d and 0x25")
    o.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = run(a.period_ms, a.batch, a.mode, a.seconds) if a.cmd == "run" else off()
    if a.json:
        print(json.dumps(res))
    else:
        for k, v in res.items():
            print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
