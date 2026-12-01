"""tools/shd-time.py: record layout and answer decoding, from shd's dispatcher."""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("shd_time", ROOT / "tools/shd-time.py")
st = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(st)  # type: ignore[union-attr]


def answer(command: int, result: int, tail: bytes = b"") -> bytes:
    ans = bytearray(0x418)
    struct.pack_into("<IIBBBxIi", ans, 0, 0x418, 0, 1, 0, 0, command, result)
    ans[20 : 20 + len(tail)] = tail
    return bytes(ans)


def test_set_record_layout() -> None:
    rec = st.set_record(1796083200, 0)
    assert len(rec) == 1044
    assert struct.unpack_from("<IIII", rec, 0) == (1044, 0x25, 0, 9)
    assert struct.unpack_from("<Ih", rec, 16) == (1796083200, 0)
    assert struct.unpack_from("<I", rec, 144) == (6,)


def test_get_answer_decoded() -> None:
    ans = answer(0x1A, 0, struct.pack("<IH", 946736151, 0x0100))
    assert st.parse_answer(ans, 0x1A) == {"result": 0, "seconds": 946736151, "zone": 0x0100}


def test_failed_set_reported() -> None:
    assert st.parse_answer(answer(9, -1), 9) == {"result": -1}


def test_answer_to_other_command_rejected() -> None:
    with pytest.raises(ValueError):
        st.parse_answer(answer(4, 0), 9)
    with pytest.raises(ValueError):
        st.parse_answer(b"\0" * 10, 9)
