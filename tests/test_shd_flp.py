"""tools/shd-flp.py: shdctl records for the hub's FLP handle, as flp.default.so sends them."""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("shd_flp", ROOT / "tools/shd-flp.py")
sf = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(sf)  # type: ignore[union-attr]


def test_batch_record_matches_the_hal() -> None:
    # the HAL's set-batch record, captured on shdctl: handle 0x2d, command 10, {1000, 15}, length field 0
    rec = sf.record(sf.FLP, sf.CMD_BATCH, sf.batch_payload(1000, 15), length=0)
    assert len(rec) == 1044
    assert rec[:32].hex() == "140400002d000000000000000a000000e80300000f0000000000000000000000"
    assert struct.unpack_from("<I", rec, 144) == (0,)


def test_set_mode_record_matches_the_hal() -> None:
    rec = sf.record(sf.FLP, sf.CMD_SET_PARAMETER, bytes([3, 2]))
    assert rec[:20].hex() == "140400002d0000000000000004000000" + "0302" + "0000"
    assert struct.unpack_from("<I", rec, 144) == (2,)


def test_ack_check() -> None:
    ack = struct.pack("<IIII", 0x418, sf.FLP, 1, sf.CMD_ACTIVATE) + bytes(0x418 - 16)
    assert sf.ack_ok(ack, sf.FLP, sf.CMD_ACTIVATE)
    assert not sf.ack_ok(ack, sf.GPS, sf.CMD_ACTIVATE)
    assert not sf.ack_ok(ack, sf.FLP, sf.CMD_BATCH)
    assert not sf.ack_ok(b"", sf.FLP, sf.CMD_ACTIVATE)
