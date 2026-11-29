#!/usr/bin/env python3
"""Fetch the current GPS broadcast ephemeris (public IGS data) and cache it.

    brdc-fetch.py [--cache DIR] [--max-age-min M]

Downloads today's merged broadcast navigation file from BKG's IGS data centre
(BRDC00WRD_S_<year><doy>0000_01D_MN.rnx.gz, RINEX 3, all systems, rewritten
through the day; public, no login), unless the cached copy is younger than
--max-age-min (default 60). Prints the path of the cached file, which
`mga-eph.py` reads. Shortly after midnight UTC, when today's file holds few
records yet, yesterday's is used if today's is missing. Standard library only.
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

BASE = "https://igs.bkg.bund.de/root_ftp/IGS/BRDC"


def url_for(day: datetime) -> str:
    doy = day.timetuple().tm_yday
    return f"{BASE}/{day:%Y}/{doy:03d}/BRDC00WRD_S_{day:%Y}{doy:03d}0000_01D_MN.rnx.gz"


def fetch(url: str, dest: Path) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
    except (urllib.error.URLError, TimeoutError) as err:
        print(f"brdc-fetch: {url}: {err}", file=sys.stderr)
        return False
    if data[:2] != b"\x1f\x8b":
        print(f"brdc-fetch: {url}: not a gzip file", file=sys.stderr)
        return False
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--cache", default="/home/ceres/.cache/brdc")
    ap.add_argument("--max-age-min", type=float, default=60)
    a = ap.parse_args()
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / "brdc.rnx.gz"
    if dest.exists() and time.time() - dest.stat().st_mtime < a.max_age_min * 60:
        print(dest)
        return 0
    now = datetime.now(UTC)
    if fetch(url_for(now), dest) or fetch(url_for(now - timedelta(days=1)), dest):
        print(dest)
        return 0
    if dest.exists():
        print(f"brdc-fetch: using the cached copy from {time.ctime(dest.stat().st_mtime)}",
              file=sys.stderr)
        print(dest)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
