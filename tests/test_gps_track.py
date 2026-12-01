"""tools/gps-track.py: GPX writing (valid after every append, segments, repair), on synthetic points."""

from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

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
