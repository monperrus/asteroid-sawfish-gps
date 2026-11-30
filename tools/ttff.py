#!/usr/bin/env python3
"""One time-to-first-fix measurement on the watch (root).

    ttff.py RESET [--strategy stock|0|1] [--aop on|off] [--timeout S] [--csv FILE]

RESET   hot | warm | cold   UBX-CFG-RST sent through shd once the receiver has
                            its first fix (warm clears ephemeris: the "hours
                            later" case; cold clears everything)
        none                no reset: time from HAL start (normally a hot start,
                            the receiver keeps its state between sessions)
--strategy  AGNSS_STRATEGY for the run (a copy of /system/etc/u-blox.conf is
            bind-mounted for its duration): stock (as shipped, 5), 0 (none),
            1 (AssistNow Autonomous). Default: stock.
--aop       set AssistNow Autonomous on or off with CFG-NAVX5 (version 2,
            protocol 18) once the receiver has a fix, before the reset;
            default: leave it as it is.
--inject    fetch public GPS broadcast ephemeris (brdc-fetch.py, before the
            HAL starts) and inject it with time and last position
            (mga-eph.py) at the first NMEA line at least 0.5 s after the reset
            (with `none`: after HAL start); the injection counts in the TTFF.

TTFF is the time from the reset (or HAL start) to the first $xxRMC with status
A after one with status V (so a solution held over from before the reset never
counts), on CLOCK_BOOTTIME. The run holds the kernel wakelock `ttff`
(/sys/power/wake_lock): with the screen off the watch otherwise suspends,
which freezes the HAL session and this script mid-run. Appends
`utc,reset,strategy,aop,result,ttff_s,used,hdop,inject` to the CSV
(default /home/ceres/ttff.csv); never records a position. result is `fix`,
`timeout` (no fix within --timeout after the reset, ttff_s = the timeout) or
`no-initial-fix` (no fix within --timeout + 60 s of HAL start, so the reset was
never sent: not a measurement; exit status 3). Stops
gps-nmea-daemon first: one HAL user at a time.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("shd_ubx", Path(__file__).with_name("shd-ubx.py"))
shd_ubx = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(shd_ubx)  # type: ignore[union-attr]

SMOKE = "/home/ceres/.local/bin/gps-smoketest"
CONF = "/system/etc/u-blox.conf"
RUN = Path("/run/ttff")
WAKE_LOCK, WAKE_UNLOCK = Path("/sys/power/wake_lock"), Path("/sys/power/wake_unlock")
# CFG-NAVX5 version 2, mask1 = aop only, aopCfg.useAOP = 1 / 0 (built and
# decoded back with pyubx2 1.4.1)
NAVX5_AOP = {
    "on": "b56206232800020000400000000000000000000000000000000000000000000000010000000000000000000000009416",
    "off": "b56206232800020000400000000000000000000000000000000000000000000000000000000000000000000000009309",
}


def now() -> float:
    """Seconds on CLOCK_BOOTTIME, which keeps counting through a suspend."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def bind_strategy(strategy: str) -> bool:
    if strategy == "stock":
        return False
    RUN.mkdir(exist_ok=True)
    text = Path(CONF).read_text()
    new, n = re.subn(r"^AGNSS_STRATEGY\s.*$", f"AGNSS_STRATEGY                  {strategy}", text, flags=re.M)
    if n != 1:
        sys.exit("ttff: AGNSS_STRATEGY line not found")
    (RUN / "u-blox.conf").write_text(new)
    subprocess.run(["mount", "--bind", str(RUN / "u-blox.conf"), CONF], check=True)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("reset", choices=["none", "hot", "warm", "cold"])
    ap.add_argument("--strategy", default="stock", choices=["stock", "0", "1"])
    ap.add_argument("--aop", choices=["on", "off"])
    ap.add_argument("--timeout", type=float, default=240)
    ap.add_argument("--csv", default="/home/ceres/ttff.csv")
    ap.add_argument("--inject", action="store_true")
    a = ap.parse_args()

    WAKE_LOCK.write_text("ttff")
    try:
        return run(a)
    finally:
        WAKE_UNLOCK.write_text("ttff")


def run(a: argparse.Namespace) -> int:
    subprocess.run(["systemctl", "stop", "gps-nmea-daemon"], check=False)
    frames: list[bytes] = []
    if a.inject:
        here = Path(__file__).resolve().parent
        cached = subprocess.run([sys.executable, str(here / "brdc-fetch.py")], check=True,
                                capture_output=True, text=True).stdout.strip()
        out = subprocess.run([sys.executable, str(here / "mga-eph.py"), cached], check=True,
                             capture_output=True, text=True).stdout
        frames = [bytes.fromhex(h) for h in out.split()]
    mounted = bind_strategy(a.strategy)
    proc = subprocess.Popen([SMOKE, str(int(a.timeout) + 120)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1)
    t0 = now()
    result, ttff, used, hdop = "timeout", "", "", ""
    try:
        reset_at = t0 if a.reset == "none" else None
        saw_void = a.reset == "none"  # with no reset, the first A counts
        fixed_at = None
        injected = not frames
        assert proc.stdout
        for line in proc.stdout:
            t = now()
            if t - t0 > a.timeout + 60 or (reset_at and t - reset_at > a.timeout):
                break
            if not line.startswith("NMEA "):
                continue
            if not injected and reset_at is not None and t - reset_at >= 0.5:
                for frame in frames:
                    shd_ubx.send(frame)
                injected = True
            f = line[5:].strip().split(",")
            if f[0].endswith("RMC") and len(f) > 2:
                if reset_at is None and f[2] == "A":
                    if a.aop:
                        shd_ubx.send(bytes.fromhex(NAVX5_AOP[a.aop]))
                        time.sleep(1)
                    shd_ubx.send(shd_ubx.ubx(0x06, 0x04, shd_ubx.struct.pack("<HBB", shd_ubx.RESET_MASKS[a.reset], 0x02, 0)))
                    reset_at = now()
                elif reset_at is not None and f[2] == "V":
                    saw_void = True
                elif reset_at is not None and saw_void and f[2] == "A" and fixed_at is None:
                    fixed_at = t
            elif fixed_at is not None and f[0].endswith("GGA") and len(f) > 8:
                result, ttff, used, hdop = "fix", f"{fixed_at - reset_at:.1f}", str(int(f[7] or 0)), f[8]
                break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        if mounted:
            subprocess.run(["umount", CONF], check=False)
        # the HAL reader leaves the receiver on in the hub when terminated
        with contextlib.suppress(OSError):
            shd_ubx.deactivate()
    if result == "timeout" and reset_at is None:
        # no fix before the reset: the reset was never sent, nothing was measured
        result, ttff = "no-initial-fix", ""
    elif result == "timeout":
        ttff = f"{a.timeout:.0f}"
    line = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ},{a.reset},{a.strategy},{a.aop or 'as-is'},{result},{ttff},{used},{hdop},{'yes' if a.inject else 'no'}"
    new = not os.path.exists(a.csv) or os.path.getsize(a.csv) == 0
    with open(a.csv, "a") as out:
        if new:
            out.write("utc,reset,strategy,aop,result,ttff_s,used,hdop,inject\n")
        out.write(line + "\n")
    print(line)
    return 3 if result == "no-initial-fix" else 0


if __name__ == "__main__":
    sys.exit(main())
