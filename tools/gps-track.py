#!/usr/bin/env python3
"""All-day GPS recorder: FLP batches, optional receiver power save, one GPX file per day (root, on the watch).

    gps-track.py [--config FILE] [--period S] [--collect S] [--dir DIR] [--mode onoff|cyclic|none]
                 [--backend hal|shd] [--cap S] [--accuracy M] [--peek S]

Settings: /etc/gps-track.conf (or --config FILE), one `key = value` per line
for period, collect, mode, dir, backend, cap, accuracy, peek, `#` comments; flags override it, and without
the file the built-in defaults apply. A key or value it does not know is an
error (exit 2), so a typo never runs silently with the defaults.

Runs `flp-probe track PERIOD COLLECT`, which starts batching in the sensor hub
and wakes the watch every COLLECT seconds (default 1800) to hand over the
fixes. Between collections the application processor is free to sleep.

By default (mode none) the receiver runs at the HAL's settings: the ON/OFF
power save did not lower a worn day's drain by the pre-registered 1.5 mA
(README, 2026-12-06). With --mode onoff or cyclic, after the start and after
every collection this script sends the receiver's power-save configuration
through shd (CFG-PM2, then CFG-RXM lpMode=1): the HAL resets it at its own
start, and in FLP mode no ACK is visible, so it is simply sent again.

What the receiver does with the frames cannot be seen from here: in FLP mode
its ACKs reach no client (README, "All-day track"). What can be seen is that
shd took each frame: its acknowledgement starts 0x418, 0x25, 1, 4.

Each run's settings, every power-save send with shd's answer, every collection
and the stop go to DIR/YYYY-MM-DD.log (local date, same owner and mode as the
GPX, one line each, UTC time first), and to stderr for the journal. The
journal keeps only hours on the watch; this file stays with the day's track.

--backend shd drops the HAL: shd_client.py (next to this script) runs the
hub's batched location itself, one on/off cycle per PERIOD: on until the
first location (or, with --accuracy M, the first of M metres or better)
or CAP seconds (default 120, the HAL's), then the GPS off
in the hub and the watch asleep until the next due time, woken by one
CLOCK_BOOTTIME_ALARM timer. Each fix is written as it comes (COLLECT does
not apply), each cycle is a line in the day log (on time, records, fix,
accuracy). The fix's time is the hub's clock; when that is over an hour
from the system clock (shd-time has not set it), the system time is used
and the log says so. --mode must be none: there is no receiver
configuration in this path.

Fixes go to DIR/YYYY-MM-DD.gpx (default /home/ceres/gps-track; the fix's
local date), owner root, group ceres, mode 0640. Each run of the service is
one <trkseg>. The file is valid GPX after every append: the closing tags are
rewritten each time, so a crash or a power loss leaves a readable file.
A file that does not end with them is renamed *.broken-N and a new one begun.

Positions stay on the watch: nothing here sends them anywhere.
"""

from __future__ import annotations

import argparse
import grp
import importlib.util
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PROBE = "/home/ceres/.local/bin/flp-probe"
CONFIG = Path("/etc/gps-track.conf")
CONFIG_KEYS = ("period", "collect", "mode", "dir", "backend", "cap", "accuracy", "peek")
HUB_CLOCK_TOLERANCE_S = 3600
WAKE_UNLOCK = "/sys/power/wake_unlock"
PROBE_LOCK = "flp-track"  # flp-probe's 30 s timed wakelock at START and at each collection
# CFG-PM2 version 1 (44 bytes, protocol 18.00); see docs/shd-protocol.md
PM2 = {
    # ON/OFF: receiver off between fixes; one fix per 60 s, search 120 s
    "onoff": "b562063b2c00010000000014000060ea0000c0d4010000000000000000000000000000000000000000000000000000000000615d",
    # cyclic tracking: update 5 s, search 10 s
    "cyclic": "b562063b2c00010000000014020088130000102700000000000000000000000000000000000000000000000000000000000056d3",
}
RXM_PSM = "b5620611020000011a82"  # CFG-RXM lpMode=1
SHD_ACK = (0x418, 0x25, 1, 4)  # shd took a set-parameter record for the GPS handle (docs/shd-protocol.md)
HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<gpx version="1.1" creator="gps-track" xmlns="http://www.topografix.com/GPX/1/1">\n'
    "<trk><name>{name}</name>\n"
)
SEG = "<trkseg>\n"
TAIL = "</trkseg>\n</trk>\n</gpx>\n"
TRK_END = "</trk>\n</gpx>\n"


@dataclass(frozen=True)
class Fix:
    utc_ms: int
    lat: float
    lon: float
    alt: float
    acc: float

    def trkpt(self) -> str:
        t = datetime.fromtimestamp(self.utc_ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (
            f'<trkpt lat="{self.lat:.7f}" lon="{self.lon:.7f}"><ele>{self.alt:.1f}</ele>'
            f"<time>{t}</time><extensions><acc>{self.acc:.1f}</acc></extensions></trkpt>\n"
        )


def parse_loc(line: str) -> Fix | None:
    """`LOC <utc_ms> <lat> <lon> <alt> <acc> <flags>` from flp-probe track; None for other lines."""
    f = line.split()
    if len(f) < 6 or f[0] != "LOC":
        return None
    try:
        return Fix(int(f[1]), float(f[2]), float(f[3]), float(f[4]), float(f[5]))
    except ValueError:
        return None


def _ends_with(path: Path, text: str) -> bool:
    size = path.stat().st_size
    if size < len(text):
        return False
    with path.open("rb") as fh:
        fh.seek(size - len(text))
        return fh.read() == text.encode()


def _truncate_tail(path: Path, n: int) -> None:
    with path.open("r+b") as fh:
        fh.truncate(path.stat().st_size - n)


def _write(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def open_segment(path: Path) -> None:
    """Start a new <trkseg> in the day's file, creating or repairing it as needed."""
    if path.exists() and path.stat().st_size and not _ends_with(path, TAIL):
        n = 1
        while path.with_name(f"{path.name}.broken-{n}").exists():
            n += 1
        path.rename(path.with_name(f"{path.name}.broken-{n}"))
    if not path.exists() or not path.stat().st_size:
        _write(path, HEAD.format(name=path.stem) + SEG + TAIL)
        return
    _truncate_tail(path, len(TRK_END))
    _write(path, SEG + TAIL)


def append_fixes(path: Path, fixes: list[Fix]) -> None:
    if not fixes:
        return
    _truncate_tail(path, len(TAIL))
    _write(path, "".join(f.trkpt() for f in fixes) + TAIL)


def local_day(utc_ms: int) -> str:
    return datetime.fromtimestamp(utc_ms / 1000).strftime("%Y-%m-%d")


class Recorder:
    """Routes fixes to the day's file, one segment per run and file, never the same fix twice."""

    def __init__(self, directory: Path, group: int | None = None) -> None:
        self.dir = directory
        self.group = group
        self.opened: set[str] = set()
        self.last_ms = 0

    def add(self, fixes: list[Fix]) -> int:
        by_day: dict[str, list[Fix]] = {}
        for f in sorted(set(fixes), key=lambda f: f.utc_ms):
            if f.utc_ms <= self.last_ms:
                continue
            self.last_ms = f.utc_ms
            by_day.setdefault(local_day(f.utc_ms), []).append(f)
        for day, day_fixes in by_day.items():
            path = self.dir / f"{day}.gpx"
            if day not in self.opened:
                new = not path.exists()
                open_segment(path)
                self.opened.add(day)
                if new:
                    os.chmod(path, 0o640)
                    if self.group is not None:
                        os.chown(path, -1, self.group)
            append_fixes(path, day_fixes)
        return sum(len(v) for v in by_day.values())


def shd_send(frame_hex: str) -> bytes:
    """One UBX frame to the receiver through shd (same record as shd-ubx.py raw); shd's acknowledgement."""
    frame = bytes.fromhex(frame_hex)
    payload = b"\x01" + frame
    rec = bytearray(0x414)
    struct.pack_into("<IIII", rec, 0, 0x414, 0x25, 0, 4)
    rec[16 : 16 + len(payload)] = payload
    struct.pack_into("<I", rec, 144, len(payload))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect("/dev/socket/shdctl")
        s.sendall(bytes(rec))
        return s.recv(2048)


def ack_text(ack: bytes) -> str:
    """`taken` if shd's acknowledgement says it took the record, else what came back."""
    if len(ack) >= 16 and struct.unpack_from("<IIII", ack) == SHD_ACK:
        return "taken"
    head = ",".join(f"{v:#x}" for v in struct.unpack_from("<IIII", ack)) if len(ack) >= 16 else ack.hex()
    return f"UNEXPECTED ack {len(ack)} bytes [{head}]"


def send_power_save(pm2: str, first: bool) -> str:
    """Send CFG-PM2 then CFG-RXM; one line saying what shd answered to each."""
    # at the start the HAL is still sending its own configuration: wait for it
    # (flp-probe holds a 30 s wakelock after START and after each collection;
    # release_probe_lock() ends it once this is done)
    time.sleep(10 if first else 1)
    try:
        pm2_ack = ack_text(shd_send(pm2))
        time.sleep(2)
        rxm_ack = ack_text(shd_send(RXM_PSM))
    except OSError as e:
        return f"PSM NOT SENT: {e}"
    return f"PSM CFG-PM2 {pm2_ack}, CFG-RXM {rxm_ack}"


def release_probe_lock() -> None:
    """End flp-probe's 30 s wakelock as soon as the collection is handled.

    flp-probe takes it at START and at each collection, covering the flush and
    its 5 s wait, and lets it expire after 30 s, which kept the watch awake
    ~25 s longer than needed per collection. The reader releases it once the
    fixes are written (and the frames sent), so the watch suspends at once; the
    timeout stays the safety net.
    """
    try:
        with open(WAKE_UNLOCK, "w") as f:
            f.write(PROBE_LOCK)
    except OSError as e:
        log(f"{PROBE_LOCK} not released ({e}); it expires on its own")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class RunLog:
    """DIR/YYYY-MM-DD.log: one UTC-stamped line per event, kept next to the day's GPX."""

    def __init__(self, directory: Path, group: int | None = None) -> None:
        self.dir, self.group = directory, group

    def __call__(self, msg: str) -> None:
        log(msg)
        now = datetime.now(UTC)
        path = self.dir / f"{now.astimezone():%Y-%m-%d}.log"
        try:
            new = not path.exists()
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{now:%Y-%m-%dT%H:%M:%SZ} {msg}\n")
            if new:
                path.chmod(0o640)
                if self.group is not None:
                    os.chown(path, -1, self.group)
        except OSError as e:
            log(f"{path} not written: {e}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Flags, with defaults taken from the config file (`key = value` lines) when it exists."""
    ap = argparse.ArgumentParser(description="All-day GPS recorder (FLP + receiver power save, GPX per day)")
    ap.add_argument("--config", type=Path, default=CONFIG,
                    help=f"defaults for the options below, `key = value` per line (default {CONFIG}; absent: built-in)")
    ap.add_argument("--period", type=float, default=60, help="FLP batch period, s (default 60)")
    ap.add_argument("--collect", type=float, default=1800, help="collection interval, s (default 1800)")
    ap.add_argument("--dir", type=Path, default=Path("/home/ceres/gps-track"))
    ap.add_argument("--mode", choices=sorted(PM2) + ["none"], default="none",
                    help="receiver power save (default none: send no frame, the HAL's defaults)")
    ap.add_argument("--backend", choices=("hal", "shd"), default="hal",
                    help="hal: flp-probe and the vendor FLP HAL (default); shd: shd_client.py's on/off cycle, no HAL")
    ap.add_argument("--cap", type=float, default=120,
                    help="--backend shd: longest on time without a fix, s (default 120, the HAL's)")
    ap.add_argument("--accuracy", type=float, default=0,
                    help="--backend shd: stay on for a fix this good, m (default 0: the first fix, as the HAL)")
    ap.add_argument("--peek", type=float, default=8,
                    help="--backend shd: while on, wake and flush the hub every PEEK s (default 8; 0: wait on the socket)")
    ap.add_argument("--probe", default=PROBE)
    first, _ = ap.parse_known_args(argv)
    if first.config.exists():
        actions = {a.dest: a for a in ap._actions if a.dest in CONFIG_KEYS}
        defaults: dict[str, object] = {}
        for n, raw in enumerate(first.config.read_text().splitlines(), 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            key, eq, value = (s.strip() for s in line.partition("="))
            where = f"{first.config}:{n}"
            if not eq or key not in actions:
                ap.error(f"{where}: expected `key = value` with key one of {', '.join(CONFIG_KEYS)}")
            act = actions[key]
            try:
                v = act.type(value) if act.type else value  # type: ignore[operator]
            except ValueError:
                ap.error(f"{where}: {key}: not a valid value: {value!r}")
            if act.choices and v not in act.choices:
                ap.error(f"{where}: {key}: {value!r} is not one of {', '.join(act.choices)}")
            defaults[key] = v
        ap.set_defaults(**defaults)
    a = ap.parse_args(argv)
    if a.backend == "shd" and a.mode != "none":
        ap.error("--backend shd sends no receiver configuration: --mode must be none")
    return a


def load_shd_client(directory: Path):
    path = directory / "shd_client.py"
    spec = importlib.util.spec_from_file_location("shd_client", path)
    if spec is None or spec.loader is None:
        raise OSError(f"{path}: not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["shd_client"] = module  # its dataclasses look themselves up here
    spec.loader.exec_module(module)
    return module


def fix_from_flp(f, now: float) -> tuple[Fix, str]:  # f: shd_client.FlpFix
    """A GPX fix from a hub location record; the second item says when the hub clock was not used."""
    t, note = float(f.utc_s), ""
    if abs(t - now) > HUB_CLOCK_TOLERANCE_S:
        t, note = now, f" hub_clock_off_by={f.utc_s - now:.0f}s"
    return Fix(int(t * 1000), f.lat, f.lon, f.alt, f.acc), note


def run_shd(a: argparse.Namespace, rec: Recorder, run_log: RunLog, config: str, client=None) -> int:
    sc = client or load_shd_client(Path(__file__).resolve().parent)
    run_log(f"START backend=shd period={a.period:g} cap={a.cap:g} accuracy={a.accuracy:g} peek={a.peek:g} config={config}")

    def on_term(*_: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    cycles = sc.flp_cycles(a.period, a.cap, accuracy=a.accuracy, peek=a.peek)
    try:
        for c in cycles:
            if c.fix is None:
                run_log(f"CYCLE on={c.on_s:g}s records={c.records} fix=0")
                continue
            fix, note = fix_from_flp(c.fix, time.time())
            written = rec.add([fix])
            run_log(f"CYCLE on={c.on_s:g}s records={c.records} fix=1 acc={c.fix.acc:.0f} written={written}{note}")
    finally:
        cycles.close()
        run_log("STOP backend=shd")
    return 0


def main(argv: list[str]) -> int:
    a = parse_args(argv)
    a.dir.mkdir(parents=True, exist_ok=True)
    try:
        group: int | None = grp.getgrnam("ceres").gr_gid
    except KeyError:
        group = None
    rec = Recorder(a.dir, group)
    run_log = RunLog(a.dir, group)
    config = str(a.config) if a.config.exists() else "built-in"
    if a.backend == "shd":
        return run_shd(a, rec, run_log, config)
    child = subprocess.Popen(
        [a.probe, "track", str(a.period), str(a.collect)], stdout=subprocess.PIPE, text=True, bufsize=1
    )
    stopping = False

    def on_term(*_: object) -> None:
        nonlocal stopping
        stopping = True
        child.send_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, on_term)
    pending: list[Fix] = []
    assert child.stdout is not None
    for line in child.stdout:
        fix = parse_loc(line)
        if fix:
            pending.append(fix)
        elif line.startswith("START"):
            run_log(f"{line.strip()} period={a.period:g} collect={a.collect:g} mode={a.mode} config={config}")
            if a.mode != "none":
                run_log(send_power_save(PM2[a.mode], first=True))
            release_probe_lock()
        elif line.startswith("COLLECTED"):
            written = rec.add(pending)
            run_log(f"{line.strip()} written={written}")
            pending.clear()
            if not stopping and a.mode != "none":
                run_log(send_power_save(PM2[a.mode], first=False))
            release_probe_lock()
        elif line.startswith(("STOP", "hub ")):
            run_log(line.strip())
    rec.add(pending)
    return child.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
