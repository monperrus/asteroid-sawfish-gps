#!/usr/bin/env python3
"""GPS broadcast ephemeris (RINEX 3 navigation file) to UBX-MGA frames.

    mga-eph.py RINEX[.gz] [--now ISO] [--coords FILE] [--max-age-h H]

Prints one UBX frame per line, in hex, ready for `shd-ubx.py raw`:
MGA-INI-TIME-UTC (the system clock, or --now), MGA-INI-POS-LLH when the
coords file holds a fix (`1 LAT LON` on its first line, as gps-nmea-daemon
writes it), then one MGA-GPS-EPH per healthy GPS satellite: the record whose
time of ephemeris is closest to now, skipped if more than --max-age-h hours
away (default 4). Standard library only, so it runs on the watch; the host
tests check every frame against pyubx2's decoder.
"""

from __future__ import annotations

import argparse
import gzip
import math
import struct
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

GPS_EPOCH = datetime(1980, 1, 6, tzinfo=UTC)
LEAP_SECONDS = 18  # GPS - UTC since 2017-01-01
# URA index: the smallest i with accuracy <= URA_M[i] (IS-GPS-200 20.3.3.3.1.3)
URA_M = (2.4, 3.4, 4.85, 6.85, 9.65, 13.65, 24.0, 48.0, 96.0, 192.0, 384.0,
         768.0, 1536.0, 3072.0, 6144.0)
DEFAULT_COORDS = "/home/ceres/.local/share/gps-face/coords"


def ubx(cls: int, mid: int, payload: bytes) -> bytes:
    body = bytes([cls, mid]) + struct.pack("<H", len(payload)) + payload
    a = b = 0
    for byte in body:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return b"\xb5\x62" + body + bytes([a, b])


def _num(text: str) -> float:
    text = text.strip().replace("D", "E").replace("d", "E")
    return float(text) if text else 0.0


def _fields(line: str, first: int) -> list[float]:
    """The four 19-character numbers of a RINEX 3 navigation line from column `first`."""
    return [_num(line[first + 19 * i:first + 19 * (i + 1)]) for i in range(4)]


def parse_gps(text: str) -> list[dict]:
    """GPS ephemeris records (8 lines each) of a RINEX 3 navigation file."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if "END OF HEADER" in line) + 1
    except StopIteration:
        sys.exit("mga-eph: no RINEX header")
    out = []
    i = start
    while i < len(lines):
        line = lines[i]
        if not line[:1].isalpha():
            i += 1
            continue
        system = line[0]
        rows = {"G": 8, "E": 8, "C": 8, "J": 8, "I": 8, "R": 4, "S": 4}.get(system, 1)
        if system == "G" and i + 7 < len(lines):
            y, mo, d, h, mi, s = (int(line[4:8]), int(line[9:11]), int(line[12:14]),
                                  int(line[15:17]), int(line[18:20]), int(line[21:23]))
            af0, af1, af2 = _fields(line, 23)[:3]
            r = [_fields(lines[i + k], 4) for k in range(1, 8)]
            out.append({
                "sv": int(line[1:3]),
                "toc": datetime(y, mo, d, h, mi, s, tzinfo=UTC),  # GPS time
                "af0": af0, "af1": af1, "af2": af2,
                "iode": r[0][0], "crs": r[0][1], "deltaN": r[0][2], "m0": r[0][3],
                "cuc": r[1][0], "e": r[1][1], "cus": r[1][2], "sqrtA": r[1][3],
                "toe": r[2][0], "cic": r[2][1], "omega0": r[2][2], "cis": r[2][3],
                "i0": r[3][0], "crc": r[3][1], "omega": r[3][2], "omegaDot": r[3][3],
                "idot": r[4][0], "week": r[4][2],
                "accuracy": r[5][0], "health": r[5][1], "tgd": r[5][2], "iodc": r[5][3],
                "fit": r[6][1],
            })
        i += rows
    return out


def gps_time(when: datetime) -> datetime:
    return when + timedelta(seconds=LEAP_SECONDS)


def toe_datetime(e: dict) -> datetime:
    return GPS_EPOCH + timedelta(weeks=int(e["week"]), seconds=e["toe"])


def select(ephs: list[dict], now: datetime, max_age_h: float) -> list[dict]:
    """Per healthy satellite, the record whose toe is closest to now (GPS time)."""
    t = gps_time(now)
    best: dict[int, dict] = {}
    for e in ephs:
        if e["health"] != 0:
            continue
        gap = abs((toe_datetime(e) - t).total_seconds())
        if gap > max_age_h * 3600:
            continue
        if e["sv"] not in best or gap < abs((toe_datetime(best[e["sv"]]) - t).total_seconds()):
            best[e["sv"]] = e
    return [best[sv] for sv in sorted(best)]


def _q(value: float, scale_exp: int) -> int:
    """value in units of 2**scale_exp, rounded."""
    return round(value / 2.0 ** scale_exp)


def _sc(radians: float, scale_exp: int) -> int:
    """radians to semicircles, in units of 2**scale_exp."""
    return _q(radians / math.pi, scale_exp)


def ura_index(accuracy_m: float) -> int:
    return next((i for i, limit in enumerate(URA_M) if accuracy_m <= limit), 15)


def mga_gps_eph(e: dict) -> bytes:
    toc_sow = (e["toc"] - GPS_EPOCH).total_seconds() % (7 * 86400)
    payload = struct.pack(
        "<BBBBBBBbHHBbhihhihhIIHhihhiiih2s",
        1, 0, e["sv"], 0,
        0 if e["fit"] in (0, 4) else 1,  # fit interval flag: 0 = 4 hours
        ura_index(e["accuracy"]), int(e["health"]),
        _q(e["tgd"], -31), int(e["iodc"]), round(toc_sow / 16), 0,
        _q(e["af2"], -55), _q(e["af1"], -43), _q(e["af0"], -31),
        _q(e["crs"], -5), _sc(e["deltaN"], -43), _sc(e["m0"], -31),
        _q(e["cuc"], -29), _q(e["cus"], -29),
        _q(e["e"], -33), _q(e["sqrtA"], -19), round(e["toe"] / 16),
        _q(e["cic"], -29), _sc(e["omega0"], -31), _q(e["cis"], -29),
        _q(e["crc"], -5), _sc(e["i0"], -31), _sc(e["omega"], -31),
        _sc(e["omegaDot"], -43), _sc(e["idot"], -43), b"\0\0",
    )
    assert len(payload) == 68
    return ubx(0x13, 0x00, payload)


def mga_ini_time_utc(now: datetime, acc_s: int = 2) -> bytes:
    payload = struct.pack("<BBBbHBBBBBBIHHI", 0x10, 0, 0, LEAP_SECONDS, now.year, now.month,
                          now.day, now.hour, now.minute, now.second, 0,
                          now.microsecond * 1000, acc_s, 0, 0)
    return ubx(0x13, 0x40, payload)


def mga_ini_pos_llh(lat: float, lon: float, acc_m: float = 10_000) -> bytes:
    payload = struct.pack("<BBHiiiI", 0x01, 0, 0, round(lat * 1e7), round(lon * 1e7), 0,
                          int(acc_m * 100))
    return ubx(0x13, 0x40, payload)


def read_fix(path: str) -> tuple[float, float] | None:
    try:
        first = Path(path).read_text().splitlines()[0].split()
    except (OSError, IndexError):
        return None
    if len(first) == 3 and first[0] == "1":
        return float(first[1]), float(first[2])
    return None


def frames(text: str, now: datetime, coords: str | None, max_age_h: float) -> list[bytes]:
    out = [mga_ini_time_utc(now)]
    fix = read_fix(coords) if coords else None
    if fix:
        out.append(mga_ini_pos_llh(*fix))
    out += [mga_gps_eph(e) for e in select(parse_gps(text), now, max_age_h)]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("rinex")
    ap.add_argument("--now", help="ISO time, UTC (default: the system clock)")
    ap.add_argument("--coords", default=DEFAULT_COORDS)
    ap.add_argument("--max-age-h", type=float, default=4)
    a = ap.parse_args()
    raw = Path(a.rinex).read_bytes()
    text = (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("ascii", "replace")
    now = (datetime.fromisoformat(a.now).replace(tzinfo=UTC) if a.now
           else datetime.now(UTC))
    out = frames(text, now, a.coords, a.max_age_h)
    if not any(f[2:4] == b"\x13\x00" for f in out):  # no MGA-GPS-EPH
        print("mga-eph: no usable GPS ephemeris for this time", file=sys.stderr)
        return 1
    for f in out:
        print(f.hex())
    return 0


if __name__ == "__main__":
    sys.exit(main())
