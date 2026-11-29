#!/usr/bin/env python3
"""Decode a shd-proxy.py capture with pyubx2: which UBX messages went each way.

    decode-shd-capture.py LOG [--show]          (host; pip install pyubx2)

shdctl captures (client>shd): 1044-byte records, a 17-byte header then one UBX
message. shdgpsdata captures (shd>client): the receiver's raw UBX/NMEA stream.
Prints message identities and counts; --show also prints the first two of
each, except position-bearing ones (NAV-PVT, NAV-POSLLH, ...).
"""

from __future__ import annotations

import collections
import sys

from pyubx2 import SET, UBXReader
from pyubx2.exceptions import UBXMessageError, UBXParseError

SHDCTL_HEADER = 17
PRIVATE = ("NAV-PVT", "NAV-POSLLH", "NAV-POSECEF", "NAV-HPPOSLLH", "NAV-HPPOSECEF")


def ubx_frames(blob: bytes):
    i = 0
    while (i := blob.find(b"\xb5\x62", i)) >= 0 and i + 6 <= len(blob):
        n = blob[i + 4] | blob[i + 5] << 8
        yield blob[i : i + 8 + n]
        i += 8 + n


def main() -> int:
    log, show = sys.argv[1], "--show" in sys.argv
    counts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for line in open(log):
        f = line.split()
        if len(f) < 4:
            continue
        direction, blob = f[1], bytes.fromhex(f[3])
        to_shd = direction.endswith(">shd")
        if to_shd and blob[:4] == (1044).to_bytes(4, "little"):
            blob = blob[SHDCTL_HEADER:]
        for frame in ubx_frames(blob):
            try:
                msg = UBXReader.parse(frame, msgmode=SET if to_shd else 0, validate=3)
            except (UBXParseError, UBXMessageError) as e:
                counts[direction][f"unparsed {frame[2:4].hex()}: {e}"] += 1
                continue
            counts[direction][msg.identity] += 1
            if show and counts[direction][msg.identity] <= 2 and msg.identity not in PRIVATE:
                print(f"{direction} {msg}")
            if to_shd:
                break  # one UBX message per shdctl record, padding after it
    for direction, c in counts.items():
        print(f"{direction}: " + ", ".join(f"{k} x{v}" for k, v in sorted(c.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
