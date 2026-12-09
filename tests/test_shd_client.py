"""tools/shd_client.py: records, the receiver's stream, and a whole GPS start against a fake shd."""

from __future__ import annotations

import importlib.util
import socket
import struct
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest
from pyubx2 import UBXReader

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: str) -> object:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


sc = _load("shd_client", "tools/shd_client.py")
me = _load("mga_eph", "tools/mga-eph.py")
NOW = datetime(2026, 12, 8, 9, 30, 15, 250000, tzinfo=UTC)


def test_hal_start_frames_are_valid_ubx() -> None:
    for name, h in sc.HAL_START:
        frame = bytes.fromhex(h)
        assert sc.ubx(frame[2], frame[3], frame[6:-2]) == frame, name
        UBXReader.parse(frame)


def test_pm2_cyclic_is_44_byte_v1() -> None:
    frame = sc.pm2_cyclic(5000, 10000)
    assert len(frame) == 8 + 44
    # the cyclic frame gps-track.py sends, built independently
    gt = _load("gps_track", "tools/gps-track.py")
    assert frame.hex() == gt.PM2["cyclic"]  # type: ignore[attr-defined]


def test_time_frame_matches_mga_eph() -> None:
    assert sc.mga_ini_time_utc(NOW) == me.mga_ini_time_utc(NOW)  # type: ignore[attr-defined]


def test_power_save_replaces_the_hal_pm2_and_rxm() -> None:
    names = [n for n, _ in sc.start_frames(True, NOW)]
    assert "CFG-PM2 hal" not in names and "CFG-RXM lpMode=0" not in names
    assert names[2:4] == ["CFG-PM2 cyclic 1 s", "CFG-RXM lpMode=1"]
    assert names[-1] == "MGA-INI-TIME-UTC"
    assert len(names) == len(sc.start_frames(False, NOW))


def test_stream_splits_across_chunks_and_drops_bad_frames() -> None:
    ack = sc.ubx(0x05, 0x01, bytes([0x06, 0x3B]))
    bad = bytearray(sc.ubx(0x01, 0x07, bytes(92)))
    bad[-1] ^= 1
    blob = b"$GNRMC,1,V*00\r\n" + ack + bytes(bad) + b"$GNGGA,2*00\r\n"
    s = sc.Stream()
    items = []
    for i in range(0, len(blob), 7):
        items += s.feed(blob[i : i + 7])
    assert items == [("nmea", "$GNRMC,1,V*00"), ("ubx", 0x05, 0x01, bytes([0x06, 0x3B])), ("nmea", "$GNGGA,2*00")]


def test_psm_state() -> None:
    pvt = bytearray(92)
    pvt[21] = 2 << 2 | 1
    assert sc.psm_state(bytes(pvt)) == 2
    assert sc.psm_state(b"short") is None


class FakeShd:
    """shdctl acknowledges every record; each UBX frame sent gets its answer on shdgpsdata."""

    def __init__(self, tmp: Path, nak: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.ctl_path, self.data_path = str(tmp / "ctl"), str(tmp / "data")
        self.nak = nak
        self.records: list[tuple[int, int, bytes]] = []
        self.ctl_srv = socket.socket(socket.AF_UNIX)
        self.ctl_srv.bind(self.ctl_path)
        self.ctl_srv.listen()
        self.data_srv = socket.socket(socket.AF_UNIX)
        self.data_srv.bind(self.data_path)
        self.data_srv.listen()
        self.data_conn: socket.socket | None = None
        threading.Thread(target=self._accept_data, daemon=True).start()
        threading.Thread(target=self._serve_ctl, daemon=True).start()

    def _accept_data(self) -> None:
        self.data_conn, _ = self.data_srv.accept()

    def _serve_ctl(self) -> None:
        conn, _ = self.ctl_srv.accept()
        while True:
            rec = b""
            while len(rec) < sc.RECORD:
                chunk = conn.recv(sc.RECORD - len(rec))
                if not chunk:
                    return
                rec += chunk
            handle, _, command = struct.unpack_from("<III", rec, 4)
            n = struct.unpack_from("<I", rec, 144)[0]
            payload = rec[16 : 16 + n]
            self.records.append((handle, command, payload))
            conn.sendall(struct.pack("<IIII", sc.ACK_LEN, handle, 1, command) + bytes(sc.ACK_LEN - 16))
            if command == sc.SET_PARAMETER and self.data_conn:
                frame = payload[1:]
                self.data_conn.sendall(b"$GNRMC,x,V*00\r\n" + self._answer(frame))

    def _answer(self, frame: bytes) -> bytes:
        if frame[2] == 0x13:
            return sc.ubx(0x13, 0x60, bytes([1, 0, 0, frame[3]]) + bytes(4))
        name = next((n for n, h in sc.HAL_START if bytes.fromhex(h) == frame), "")
        return sc.ubx(0x05, 0x00 if name in self.nak else 0x01, frame[2:4])


def test_gps_start_reads_every_answer_and_keeps_the_nmea(tmp_path: Path) -> None:
    shd = FakeShd(tmp_path, nak={"CFG-NAV5"})
    s = sc.GpsSession(shd.ctl_path, shd.data_path)
    answers = s.start(ack_timeout=2.0, settle=0.1)
    assert answers.pop("activate") == "0 unrequested ACKs"
    assert answers["CFG-NAV5"] == "NAK"
    assert answers["MGA-INI-TIME-UTC"] == "ACK"
    assert {v for k, v in answers.items() if k != "CFG-NAV5"} == {"ACK"}
    nmea = [i for i in s.read(0.5) if i[0] == "nmea"]
    assert len(nmea) == len(answers)  # none lost while waiting for the ACKs
    assert s.stop()
    assert shd.records[0][:2] == (sc.GPS, sc.ACTIVATE)
    assert shd.records[-1][:2] == (sc.GPS, sc.DEACTIVATE)


def test_activate_refused_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shd = FakeShd(tmp_path)
    s = sc.GpsSession(shd.ctl_path, shd.data_path)
    monkeypatch.setattr(s.ctl, "command", lambda *a, **k: False)
    with pytest.raises(OSError, match="activate"):
        s.start()


def test_a_stale_ack_is_not_taken_for_an_answer(tmp_path: Path) -> None:
    shd = FakeShd(tmp_path, nak={"CFG-PRT ddc"})
    s = sc.GpsSession(shd.ctl_path, shd.data_path)
    # an ACK for CFG-PRT already in the stream, e.g. from the activation
    s.pending.append(("ubx", 0x05, 0x01, bytes([0x06, 0x00])))
    s.ctl.command(sc.GPS, sc.ACTIVATE)
    s._drop_acks()
    frame = bytes.fromhex(sc.HAL_START[0][1])
    s.pending.append(("ubx", 0x05, 0x01, bytes([0x06, 0x00])))
    s._drop_acks()
    assert s.ctl.send_ubx(frame)
    assert s._await_ack(frame, 2.0) == "NAK"
    s.stop()


def _loc(t: int, acc: float = 12.5) -> bytes:
    return bytes([sc.LOCATION, 0, 0, 0]) + struct.pack("<ffffIff", 1.5, -2.25, 3.0, acc, t, 40.0, 90.0)


def test_parse_flp_location_layout() -> None:
    rec = _loc(1796700000)
    sv = bytes([sc.SV]) + bytes(31)
    done = bytes([sc.FLUSH_DONE]) + bytes(31)
    out = sc.parse_flp(rec + sv + done)
    assert out[0] == sc.FlpFix(1796700000, 1.5, -2.25, 40.0, 12.5, 3.0, 90.0)
    assert out[1:] == [sc.SV, sc.FLUSH_DONE]
    assert sc.parse_flp(rec[:31]) == []


class _FakeFlp:
    """A session whose reads come from a script; boottime advances by each read's timeout."""

    clock: ClassVar[list[float]] = [1000.0]

    def __init__(self, script: list[list[object]], log: list[str]) -> None:
        self.script, self.log = script, log

    def start(self) -> bool:
        self.log.append("start")
        return True

    def read(self, timeout: float) -> list[object]:
        if self.script:
            return self.script.pop(0)  # type: ignore[return-value]
        _FakeFlp.clock[0] += timeout
        return []

    def off(self) -> bool:
        self.log.append("off")
        return True

    def close(self) -> None:
        self.log.append("close")


class _FakeTimer:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 1))
        _FakeFlp.clock[0] += max(seconds, 0)

    def close(self) -> None:
        self.sleeps.append(-1)


def test_flp_cycles_stop_at_the_first_fix_or_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeFlp.clock = [1000.0]
    monkeypatch.setattr(sc, "boottime", lambda: _FakeFlp.clock[0])
    fix = sc.FlpFix(1, 0.0, 0.0, 0.0, 9.0, 0.0, 0.0)
    scripts = [[[sc.SV], [sc.SV, fix, sc.SV]], []]  # cycle 1: a fix; cycle 2: none until the cap
    log: list[str] = []
    timer = _FakeTimer()
    gen = sc.flp_cycles(120, cap=30, session_factory=lambda: _FakeFlp(scripts.pop(0), log), timer=timer, lock=False, peek=0)
    c1 = next(gen)
    assert c1.fix == fix and c1.records == 3  # up to and including the fix
    c2 = next(gen)
    assert c2.fix is None and c2.on_s == 30 and c2.started == 1120.0
    gen.close()
    assert log == ["start", "off", "close"] * 2  # the hub is off before each cycle is handed over
    assert timer.sleeps == [120.0, -1]


class _HoldingHub(_FakeFlp):
    """The hub while the watch sleeps: it holds every record until a flush (2026-12-08, `ap_status` low)."""

    def __init__(self, fix_at: float | None, log: list[str]) -> None:
        super().__init__([], log)
        self.t0, self.fix_at, self.flushed = _FakeFlp.clock[0], fix_at, False

    def flush(self) -> bool:
        self.log.append(f"flush@{_FakeFlp.clock[0] - self.t0:g}")
        self.flushed = True
        return True

    def read(self, timeout: float) -> list[object]:
        if not self.flushed:
            _FakeFlp.clock[0] += timeout
            return []
        self.flushed = False
        held: list[object] = [sc.SV]
        if self.fix_at is not None and _FakeFlp.clock[0] - self.t0 >= self.fix_at:
            held.append(sc.FlpFix(1, 0.0, 0.0, 0.0, 9.0, 0.0, 0.0))
        return [*held, sc.FLUSH_DONE]


def test_flp_cycles_peek_flushes_what_the_hub_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeFlp.clock = [1000.0]
    monkeypatch.setattr(sc, "boottime", lambda: _FakeFlp.clock[0])
    hubs = [(10.0,), (None,)]  # cycle 1: a location from 10 s on; cycle 2: none
    log: list[str] = []
    timer = _FakeTimer()
    gen = sc.flp_cycles(120, cap=30, session_factory=lambda: _HoldingHub(*hubs.pop(0), log), timer=timer,
                        lock=False, peek=8)
    c1 = next(gen)
    assert c1.fix is not None and c1.on_s == 16  # the second peek, not the hub's own wake at ~150 s
    c2 = next(gen)
    assert c2.fix is None and c2.on_s == 30  # the cap counts suspended time
    gen.close()
    assert log == ["start", "flush@8", "flush@16", "off", "close",
                   "start", "flush@8", "flush@16", "flush@24", "flush@30", "off", "close"]
    assert timer.sleeps == [8.0, 8.0, 104.0, 8.0, 8.0, 8.0, 6.0, -1]  # closed before the second off time


def test_flp_session_against_a_fake_shd(tmp_path: Path) -> None:
    shd = FakeShd(tmp_path)
    data_srv = socket.socket(socket.AF_UNIX)
    data_srv.bind(str(tmp_path / "flp"))
    data_srv.listen()
    s = sc.FlpSession(shd.ctl_path, str(tmp_path / "flp"))
    conn, _ = data_srv.accept()
    assert s.start()
    conn.sendall(_loc(7)[:20])
    assert s.read(1.0) == []  # half a record waits for the rest
    conn.sendall(_loc(7)[20:] + bytes([sc.SV]) + bytes(31))
    got = s.read(1.0)
    assert [type(r).__name__ for r in got] == ["FlpFix", "int"] and got[0].utc_s == 7  # type: ignore[union-attr]
    assert s.off()
    s.close()
    cmds = [(h, c) for h, c, _ in shd.records]
    assert cmds == [(sc.FLP, sc.SET_PARAMETER), (sc.FLP, sc.BATCH), (sc.FLP, sc.ACTIVATE),
                    (sc.FLP, sc.DEACTIVATE), (sc.GPS, sc.DEACTIVATE)]
    assert shd.records[1][2] == b""  # set batch: length field 0, as the HAL sends it


def test_flp_cycles_accuracy_target_keeps_the_best_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeFlp.clock = [1000.0]
    monkeypatch.setattr(sc, "boottime", lambda: _FakeFlp.clock[0])
    rough, better, good = (sc.FlpFix(i, 0.0, 0.0, 0.0, acc, 0.0, 0.0) for i, acc in ((1, 65.0), (2, 30.0), (3, 12.0)))
    scripts = [[[rough], [better], [good]], [[rough, better]]]
    log: list[str] = []
    gen = sc.flp_cycles(120, cap=30, session_factory=lambda: _FakeFlp(scripts.pop(0), log),
                        timer=_FakeTimer(), lock=False, accuracy=15, peek=0)
    assert next(gen).fix == good
    assert next(gen).fix == better  # the target never came: the best one by the cap
    gen.close()
