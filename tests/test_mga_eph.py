"""tools/mga-eph.py against pyubx2's decoder, on public broadcast ephemeris.

The fixture is an excerpt of BKG's merged broadcast navigation file
BRDC00WRD_S_20263330000_01D_MN (IGS data), 2026-11-29: 4 GPS records,
1 GLONASS, 1 Galileo.
"""

from __future__ import annotations

import importlib.util
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pyubx2 import SET, UBXReader

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/brdc-2026-11-29-excerpt.rnx"
NOW = datetime(2026, 11, 29, 2, 30, tzinfo=UTC)

_spec = importlib.util.spec_from_file_location("mga_eph", ROOT / "tools/mga-eph.py")
mga = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(mga)  # type: ignore[union-attr]

# RINEX field -> (pyubx2 attribute, LSB as a power of two, value is an angle in radians)
SCALED = {
    "tgd": ("tgd", -31, False), "af2": ("af2", -55, False), "af1": ("af1", -43, False),
    "af0": ("af0", -31, False), "crs": ("crs", -5, False), "deltaN": ("deltaN", -43, True),
    "m0": ("m0", -31, True), "cuc": ("cuc", -29, False), "cus": ("cus", -29, False),
    "e": ("e", -33, False), "sqrtA": ("sqrtA", -19, False), "cic": ("cic", -29, False),
    "omega0": ("omega0", -31, True), "cis": ("cis", -29, False), "crc": ("crc", -5, False),
    "i0": ("i0", -31, True), "omega": ("omega", -31, True), "omegaDot": ("omegaDot", -43, True),
    "idot": ("idot", -43, True),
}


def decode(frame: bytes):
    return UBXReader.parse(frame, msgmode=SET)  # raises on a bad checksum or length


def text() -> str:
    return FIXTURE.read_text()


def test_parse_keeps_gps_only():
    ephs = mga.parse_gps(text())
    assert sorted(e["sv"] for e in ephs) == [6, 10, 26, 31]


@pytest.mark.parametrize("e", mga.parse_gps(FIXTURE.read_text()), ids=lambda e: f"G{e['sv']:02d}")
def test_gps_eph_round_trips_through_pyubx2(e):
    msg = decode(mga.mga_gps_eph(e))
    assert msg.identity == "MGA-GPS-EPH"
    assert (msg.type, msg.version, msg.svId, msg.svHealth) == (1, 0, e["sv"], 0)
    assert msg.iodc == int(e["iodc"])
    assert msg.toe == pytest.approx(e["toe"], abs=8)
    toc_sow = (e["toc"] - mga.GPS_EPOCH).total_seconds() % (7 * 86400)
    assert msg.toc == pytest.approx(toc_sow, abs=8)
    assert msg.uraIndex == mga.ura_index(e["accuracy"])
    for field, (attr, exp, angle) in SCALED.items():
        want = e[field] / math.pi if angle else e[field]
        # half an LSB, plus pyubx2's rounding of scaled values to 12 decimals
        assert getattr(msg, attr) == pytest.approx(want, abs=2.0**exp / 2 * 1.0001 + 5e-13), field


def test_ura_index_boundaries():
    assert mga.ura_index(2.4) == 0
    assert mga.ura_index(2.41) == 1
    assert mga.ura_index(6144.0) == 14
    assert mga.ura_index(1e6) == 15


def test_select_picks_closest_toe_and_drops_stale():
    ephs = mga.parse_gps(text())
    assert len(mga.select(ephs, NOW, 4)) == 4
    late = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)  # toe 02:00 GPS is 7 h away
    assert mga.select(ephs, late, 4) == []


def test_select_skips_unhealthy():
    ephs = mga.parse_gps(text())
    ephs[0] = dict(ephs[0], health=1.0)
    assert ephs[0]["sv"] not in [e["sv"] for e in mga.select(ephs, NOW, 4)]


def test_time_and_position_frames(tmp_path):
    t = decode(mga.mga_ini_time_utc(NOW))
    assert t.identity == "MGA-INI-TIME-UTC"
    assert (t.year, t.month, t.day, t.hour, t.minute, t.second) == (2026, 11, 29, 2, 30, 0)
    assert t.leapSecs == mga.LEAP_SECONDS
    coords = tmp_path / "coords"
    coords.write_text("1 12.34567 -98.76543\n0.0\n10:00:00 9\n")  # made-up point
    p = decode(mga.mga_ini_pos_llh(*mga.read_fix(str(coords))))
    assert p.identity == "MGA-INI-POS-LLH"
    assert (p.lat, p.lon) == pytest.approx((12.34567, -98.76543), abs=1e-7)


def test_frames_without_fix_have_no_position(tmp_path):
    coords = tmp_path / "coords"
    coords.write_text("0 0 0\n-\n- 3\n")
    out = [decode(f).identity for f in mga.frames(text(), NOW, str(coords), 4)]
    assert out == ["MGA-INI-TIME-UTC"] + ["MGA-GPS-EPH"] * 4
