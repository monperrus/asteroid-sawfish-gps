"""tools/gps-track.py: GPX writing (valid after every append, segments, repair), on synthetic points."""

from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gps_track", ROOT / "tools/gps-track.py")
gt = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(gt)  # type: ignore[union-attr]

NS = {"g": "http://www.topografix.com/GPX/1/1"}
T0 = 1796112000000  # 2026-12-01 09:20 UTC; synthetic points near 0,0


def fix(i: int, acc: float = 5.0) -> object:
    return gt.Fix(T0 + i * 60000, 0.001 * i, 0.002 * i, 10.0, acc)


def segments(path: Path) -> list[int]:
    root = ET.parse(path).getroot()
    return [len(s.findall("g:trkpt", NS)) for s in root.iterfind("g:trk/g:trkseg", NS)]


def test_parse_loc() -> None:
    f = gt.parse_loc("LOC 1796112000000 1.2345678 -2.5000000 12.0 4.5 0x1f\n")
    assert f == gt.Fix(1796112000000, 1.2345678, -2.5, 12.0, 4.5)
    assert gt.parse_loc("COLLECTED n=3") is None
    assert gt.parse_loc("LOC x y") is None


def test_valid_after_each_append_and_one_segment_per_run(tmp_path: Path) -> None:
    rec = gt.Recorder(tmp_path)
    rec.add([fix(0), fix(1)])
    path = tmp_path / f"{gt.local_day(T0)}.gpx"
    assert segments(path) == [2]
    rec.add([fix(2)])
    assert segments(path) == [3]
    gt.Recorder(tmp_path).add([fix(3)])  # a new run of the service
    assert segments(path) == [3, 1]
    assert oct(path.stat().st_mode & 0o777) == "0o640"


def test_duplicates_and_old_fixes_dropped(tmp_path: Path) -> None:
    rec = gt.Recorder(tmp_path)
    assert rec.add([fix(1), fix(0), fix(1)]) == 2
    assert rec.add([fix(1), fix(2)]) == 1
    path = tmp_path / f"{gt.local_day(T0)}.gpx"
    times = [t.text or "" for t in ET.parse(path).getroot().iterfind(".//g:time", NS)]
    assert times == sorted(times) and len(times) == 3


def test_truncated_file_set_aside(tmp_path: Path) -> None:
    path = tmp_path / f"{gt.local_day(T0)}.gpx"
    path.write_text('<?xml version="1.0"?>\n<gpx><trk><trkseg><trkpt lat="0" lo')
    gt.Recorder(tmp_path).add([fix(0)])
    assert segments(path) == [1]
    assert (tmp_path / f"{path.name}.broken-1").exists()


def test_empty_batch_writes_nothing(tmp_path: Path) -> None:
    assert gt.Recorder(tmp_path).add([]) == 0
    assert list(tmp_path.iterdir()) == []


def _fake_probe(tmp_path: Path, t_ms: int) -> Path:
    probe = tmp_path / "probe"
    probe.write_text(
        "#!/bin/sh\n"
        "echo 'START real=0 start_batching = 0'\n"
        f"echo 'LOC {t_ms} 0.0010000 0.0020000 10.0 5.0 0x1f'\n"
        "echo 'COLLECTED n=1 real=0'\n"
        "echo 'STOP stop_batching = 0'\n"
    )
    probe.chmod(0o755)
    return probe


def test_mode_none_sends_no_frame(tmp_path: Path, monkeypatch: object) -> None:
    import time

    sent: list[str] = []
    monkeypatch.setattr(gt, "send_power_save", lambda pm2, first: sent.append(pm2) or "PSM")  # type: ignore[attr-defined]
    t_ms = int(time.time() * 1000)
    probe = _fake_probe(tmp_path, t_ms)
    out = tmp_path / "gpx"
    assert gt.main(["--mode", "none", "--dir", str(out), "--probe", str(probe)]) == 0
    assert sent == []
    assert segments(out / f"{gt.local_day(t_ms)}.gpx") == [1]


def test_mode_cyclic_sends_frames(tmp_path: Path, monkeypatch: object) -> None:
    import time

    sent: list[str] = []
    monkeypatch.setattr(gt, "send_power_save", lambda pm2, first: sent.append(pm2) or "PSM")  # type: ignore[attr-defined]
    probe = _fake_probe(tmp_path, int(time.time() * 1000))
    assert gt.main(["--mode", "cyclic", "--dir", str(tmp_path / "gpx"), "--probe", str(probe)]) == 0
    assert sent == [gt.PM2["cyclic"], gt.PM2["cyclic"]]



@pytest.fixture(autouse=True)
def _no_real_wake_unlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gt, "WAKE_UNLOCK", str(tmp_path / "wake_unlock"))


def test_probe_lock_released_after_start_and_each_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    calls: list[int] = []
    monkeypatch.setattr(gt, "release_probe_lock", lambda: calls.append(1))
    t_ms = int(time.time() * 1000)
    assert gt.main(["--mode", "none", "--dir", str(tmp_path / "gpx"), "--probe", str(_fake_probe(tmp_path, t_ms))]) == 0
    assert len(calls) == 2  # START, COLLECTED


def test_release_probe_lock_writes_its_name(tmp_path: Path) -> None:
    gt.release_probe_lock()
    assert (tmp_path / "wake_unlock").read_text() == "flp-track"


def test_release_probe_lock_failure_is_logged_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gt, "WAKE_UNLOCK", str(tmp_path / "no" / "such" / "file"))
    gt.release_probe_lock()
    assert "flp-track not released" in capsys.readouterr().err


def test_config_sets_defaults_and_flags_override(tmp_path: Path) -> None:
    c = tmp_path / "gps-track.conf"
    c.write_text("# measured 2026-12-05\nperiod = 120\ncollect=3600\n\nmode = none\n")
    a = gt.parse_args(["--config", str(c)])
    assert (a.period, a.collect, a.mode) == (120.0, 3600.0, "none")
    a = gt.parse_args(["--config", str(c), "--period", "300"])
    assert (a.period, a.collect) == (300.0, 3600.0)


def test_missing_config_keeps_builtin_defaults(tmp_path: Path) -> None:
    a = gt.parse_args(["--config", str(tmp_path / "absent.conf")])
    assert (a.period, a.collect, a.mode) == (60.0, 1800.0, "none")


@pytest.mark.parametrize("text", ["perod = 120\n", "mode = fast\n", "period = soon\n", "period 120\n"])
def test_bad_config_is_refused(tmp_path: Path, text: str) -> None:
    c = tmp_path / "gps-track.conf"
    c.write_text(text)
    with pytest.raises(SystemExit) as e:
        gt.parse_args(["--config", str(c)])
    assert e.value.code == 2


def _ack(*head: int) -> bytes:
    import struct

    return struct.pack("<IIII", *head) + bytes(1048 - 16)


def test_ack_text() -> None:
    assert gt.ack_text(_ack(0x418, 0x25, 1, 4)) == "taken"
    assert gt.ack_text(_ack(0x418, 0x25, 0, 4)) == "UNEXPECTED ack 1048 bytes [0x418,0x25,0x0,0x4]"
    assert gt.ack_text(b"") == "UNEXPECTED ack 0 bytes []"


def test_run_log_records_settings_and_shd_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    sent: list[str] = []
    monkeypatch.setattr(gt.time, "sleep", lambda s: None)
    monkeypatch.setattr(gt, "shd_send", lambda h: sent.append(h) or _ack(0x418, 0x25, 1, 4))
    out = tmp_path / "gpx"
    probe = _fake_probe(tmp_path, int(time.time() * 1000))
    cfg = tmp_path / "none.conf"
    assert gt.main(["--config", str(cfg), "--mode", "onoff", "--period", "120", "--dir", str(out), "--probe", str(probe)]) == 0
    assert sent == [gt.PM2["onoff"], gt.RXM_PSM] * 2
    (path,) = out.glob("*.log")
    lines = [ln.split(" ", 1)[1] for ln in path.read_text().splitlines()]
    assert lines == [
        "START real=0 start_batching = 0 period=120 collect=1800 mode=onoff config=built-in",
        "PSM CFG-PM2 taken, CFG-RXM taken",
        "COLLECTED n=1 real=0 written=1",
        "PSM CFG-PM2 taken, CFG-RXM taken",
        "STOP stop_batching = 0",
    ]
    assert oct(path.stat().st_mode & 0o777) == "0o640"


def test_power_save_failure_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(h: str) -> bytes:
        raise ConnectionRefusedError("shdctl")

    monkeypatch.setattr(gt.time, "sleep", lambda s: None)
    monkeypatch.setattr(gt, "shd_send", refuse)
    assert gt.send_power_save(gt.PM2["onoff"], first=True) == "PSM NOT SENT: shdctl"


def test_mode_none_logs_no_psm_line(tmp_path: Path) -> None:
    import time

    out = tmp_path / "gpx"
    probe = _fake_probe(tmp_path, int(time.time() * 1000))
    assert gt.main(["--mode", "none", "--dir", str(out), "--probe", str(probe)]) == 0
    (path,) = out.glob("*.log")
    text = path.read_text()
    assert "mode=none" in text and "PSM" not in text


def test_shd_backend_refuses_a_power_save_mode(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        gt.parse_args(["--config", str(tmp_path / "absent"), "--backend", "shd", "--mode", "onoff"])
    a = gt.parse_args(["--config", str(tmp_path / "absent"), "--backend", "shd"])
    assert (a.backend, a.cap, a.mode) == ("shd", 120.0, "none")


def test_fix_from_flp_uses_the_hub_clock_unless_it_is_unset() -> None:
    from types import SimpleNamespace

    now = 1796700000.0
    f = SimpleNamespace(utc_s=1796699990, lat=1.0, lon=2.0, alt=3.0, acc=4.0)
    assert gt.fix_from_flp(f, now) == (gt.Fix(1796699990000, 1.0, 2.0, 3.0, 4.0), "")
    f.utc_s = 946684800 + 50  # 2000-01-01: the hub's clock after a power-up
    fix, note = gt.fix_from_flp(f, now)
    assert fix.utc_ms == int(now * 1000) and "hub_clock_off_by=" in note


def test_run_shd_writes_each_fix_and_logs_each_cycle(tmp_path: Path) -> None:
    import time
    from types import SimpleNamespace

    t = int(time.time())
    fixes = [SimpleNamespace(utc_s=t, lat=0.001, lon=0.002, alt=10.0, acc=8.0), None]
    closed: list[bool] = []

    def cycles(period: float, cap: float, accuracy: float, peek: float):  # type: ignore[no-untyped-def]
        try:
            for f in fixes:
                yield SimpleNamespace(on_s=12.5 if f else cap, records=3, fix=f)
        finally:
            closed.append(True)

    client = SimpleNamespace(flp_cycles=cycles)
    a = gt.parse_args(["--config", str(tmp_path / "absent"), "--backend", "shd", "--dir", str(tmp_path)])
    assert gt.run_shd(a, gt.Recorder(tmp_path), gt.RunLog(tmp_path), "built-in", client=client) == 0
    assert closed == [True]
    assert segments(tmp_path / f"{gt.local_day(t * 1000)}.gpx") == [1]
    (log,) = tmp_path.glob("*.log")
    lines = [ln.split(" ", 1)[1] for ln in log.read_text().splitlines()]
    assert lines == [
        "START backend=shd period=60 cap=120 accuracy=0 peek=8 config=built-in",
        "CYCLE on=12.5s records=3 fix=1 acc=8 written=1",
        "CYCLE on=120s records=3 fix=0",
        "STOP backend=shd",
    ]
