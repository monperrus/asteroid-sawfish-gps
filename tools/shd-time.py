#!/usr/bin/env python3
"""Read or set the sensor hub's clock through shd (root, on the watch).

    shd-time.py get [--json]           print the hub's time (UTC seconds) and zone
    shd-time.py set [--wait S] [--json]
                                       set the hub's clock from the system clock
                                       (zone 0); --wait S waits up to S seconds
                                       for shd's socket (for a boot unit)

The hub keeps its own clock, and the fused-location fixes (FLP) are stamped
with it. It starts at 2000-01-01 00:00 UTC whenever the hub powers up, and on
AsteroidOS nothing set it, so FLP timestamps read as the year 2000.

shd re-sends the time itself after the hub reboots while shd runs (from the
system clock, with the last zone it was given), but only after someone set it
once: hence `set` at every boot, from a systemd timer (see
docs/shd-protocol.md, "The hub's clock").

Records on /dev/socket/shdctl (1044 bytes, docs/shd-protocol.md):

    offset   4  u32  sensor handle: any valid one; 0x25 (GPS) is used
    offset  12  u32  command: 9 set date-time, 0x1a get date-time
    offset  16  u32  set: UTC seconds since 1970
    offset  20  s16  set: zone (encoding unknown; 0 is sent)

shd answers with a 1048-byte record: command at 12, result at 16 (0 = done,
-1 = the hub did not answer); for get, seconds at 20 and zone at 24. The
seconds in a get answer are the hub's time at the previous get, so `get`
asks twice and prints the second answer.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import time

SOCKET = "/dev/socket/shdctl"
RECORD = 0x414
HANDLE = 0x25
CMD_SET_DATETIME = 9
CMD_GET_DATETIME = 0x1A
PAYLOAD_LEN_OFFSET = 144


def record(command: int, payload: bytes = b"") -> bytes:
    rec = bytearray(RECORD)
    struct.pack_into("<IIII", rec, 0, RECORD, HANDLE, 0, command)
    rec[16 : 16 + len(payload)] = payload
    struct.pack_into("<I", rec, PAYLOAD_LEN_OFFSET, len(payload))
    return bytes(rec)


def set_record(seconds: int, zone: int = 0) -> bytes:
    return record(CMD_SET_DATETIME, struct.pack("<Ih", seconds, zone))


def parse_answer(ans: bytes, command: int) -> dict[str, int]:
    """Decode shd's answer; raises ValueError if it is not the answer to `command`."""
    if len(ans) < 26:
        raise ValueError(f"short answer from shd ({len(ans)} bytes)")
    cmd, result = struct.unpack_from("<Ii", ans, 12)
    if cmd != command:
        raise ValueError(f"answer is for command {cmd:#x}, not {command:#x}")
    out = {"result": result}
    if command == CMD_GET_DATETIME:
        out["seconds"], out["zone"] = struct.unpack_from("<IH", ans, 20)
    return out


def exchange(rec: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(SOCKET)
        s.sendall(rec)
        ans = b""
        while len(ans) < 0x418:
            chunk = s.recv(0x418 - len(ans))
            if not chunk:
                break
            ans += chunk
        return ans


def wait_for_socket(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not os.path.exists(SOCKET):
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
    return True


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if args[0] == "get" and len(args) == 1:
        # shd answers a get with the hub's reply to the previous get: ask twice.
        exchange(record(CMD_GET_DATETIME))
        ans = parse_answer(exchange(record(CMD_GET_DATETIME)), CMD_GET_DATETIME)
        if ans["result"] != 0:
            print("shd: the hub did not answer the get-time command", file=sys.stderr)
            return 1
        offset = ans["seconds"] - int(time.time())
        if as_json:
            print(json.dumps({**ans, "system_seconds": int(time.time()), "offset_s": offset}))
        else:
            utc = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ans["seconds"]))
            print(f"hub {utc} UTC (zone {ans['zone']:#06x}), {offset:+d} s from the system clock")
        return 0
    if args[0] == "set" and len(args) in (1, 3):
        if len(args) == 3:
            if args[1] != "--wait" or not wait_for_socket(float(args[2])):
                print(f"shd-time: {SOCKET} did not appear", file=sys.stderr)
                return 1
        now = int(time.time())
        ans = parse_answer(exchange(set_record(now)), CMD_SET_DATETIME)
        if ans["result"] != 0:
            print("shd: the hub did not accept the time", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({"set_seconds": now}))
        return 0
    print(__doc__.strip().splitlines()[2], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
