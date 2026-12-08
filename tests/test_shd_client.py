"""tools/shd_client.py: records, the receiver's stream, and a whole GPS start against a fake shd."""

from __future__ import annotations

import importlib.util
import socket
import struct
import threading
from datetime import UTC, datetime
from pathlib import Path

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
