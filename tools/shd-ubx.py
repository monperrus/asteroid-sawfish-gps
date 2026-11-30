#!/usr/bin/env python3
"""Send one UBX message to the watch's u-blox receiver through shd (root, on the watch).

    shd-ubx.py mon-ver                 poll the receiver's version (harmless)
    shd-ubx.py reset hot|warm|cold     UBX-CFG-RST, controlled GNSS-only software reset
    shd-ubx.py raw HEX                 any complete UBX frame (b562...)
    shd-ubx.py off                     deactivate the GPS in the sensor hub (handle 0x25)

`off` matters: a GPS HAL client that dies without stopping its session (a
killed gps-smoketest, `ttff.py`, `gps-nmea-daemon` before 2026-11-30) leaves
the receiver on in the hub, which then wakes the application processor about
8 times a second (`mcu_commu`) and keeps the watch from sleeping.

shd's control socket /dev/socket/shdctl takes fixed 1044-byte records
(see docs/shd-protocol.md):

    offset   0  u32  record length, 0x414
    offset   4  u32  sensor handle: 0x25 = GPS
    offset   8  u32  0
    offset  12  u32  command: 0 activate, 1 deactivate, 4 set parameter
    offset  16  ...  payload: for GPS set-parameter, 0x01 then one UBX frame
    offset 144  u32  payload length (1 + UBX frame length)

shd answers each record with a 1048-byte acknowledgement; the receiver's
answer, if any, goes to the clients of /dev/socket/shdgpsdata (the GPS HAL),
not to this connection. The payload length at offset 144 is what an earlier
attempt left at 0: shd then copies nothing and still acknowledges.
"""

from __future__ import annotations

import socket
import struct
import sys

RECORD = 0x414
GPS_HANDLE = 0x25
CMD_SET_PARAMETER = 4
PAYLOAD_LEN_OFFSET = 144
RESET_MASKS = {"hot": 0x0000, "warm": 0x0001, "cold": 0xFFFF}


def ubx(cls: int, mid: int, payload: bytes = b"") -> bytes:
    body = bytes([cls, mid]) + struct.pack("<H", len(payload)) + payload
    a = b = 0
    for byte in body:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return b"\xb5\x62" + body + bytes([a, b])


def record(frame: bytes) -> bytes:
    payload = b"\x01" + frame
    if 16 + len(payload) > PAYLOAD_LEN_OFFSET:
        raise ValueError(f"UBX frame too long for one record ({len(frame)} bytes)")
    rec = bytearray(RECORD)
    struct.pack_into("<IIII", rec, 0, RECORD, GPS_HANDLE, 0, CMD_SET_PARAMETER)
    rec[16 : 16 + len(payload)] = payload
    struct.pack_into("<I", rec, PAYLOAD_LEN_OFFSET, len(payload))
    return bytes(rec)


def deactivate(handle: int = GPS_HANDLE) -> bytes:
    """Send shd the deactivate command (1) for a sensor handle; returns the acknowledgement."""
    rec = bytearray(RECORD)
    struct.pack_into("<IIII", rec, 0, RECORD, handle, 0, 1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect("/dev/socket/shdctl")
        s.sendall(bytes(rec))
        s.settimeout(3)
        return s.recv(2048)


def send(frame: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect("/dev/socket/shdctl")
        s.sendall(record(frame))
        s.settimeout(3)
        return s.recv(2048)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    if argv[0] == "off":
        ack = deactivate()
        print(f"deactivated handle {GPS_HANDLE:#x}; shd acknowledged {len(ack)} bytes")
        return 0
    if argv[0] == "mon-ver":
        frame = ubx(0x0A, 0x04)
    elif argv[0] == "reset" and len(argv) == 2 and argv[1] in RESET_MASKS:
        frame = ubx(0x06, 0x04, struct.pack("<HBB", RESET_MASKS[argv[1]], 0x02, 0))
    elif argv[0] == "raw" and len(argv) == 2:
        frame = bytes.fromhex(argv[1])
    else:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    ack = send(frame)
    print(f"sent {frame.hex()}; shd acknowledged {len(ack)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
