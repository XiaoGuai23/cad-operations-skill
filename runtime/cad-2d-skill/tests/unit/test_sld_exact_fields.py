"""Verify that the optional native SLD reader preserves binary64 coordinates."""

from __future__ import annotations

import hashlib
import random
import struct

import ezdxf
import pytest

from cad_skill_core.electrical import sld


def _record(value: bytes, name: bytes = b"WIRE") -> bytes:
    return (b"  0\nLINE\n  5\n1A\n330\n17\n100\nAcDbEntity\n  8\n" + name
            + b"\n100\nAcDbLine\n 10\n" + value
            + b"\n 20\n-0.0\n 30\n0.0\n 11\n1.0\n 21\n2.0\n 31\n0.0")


@pytest.fixture
def decoder():
    if sld._decode_sld_lines is None:
        pytest.skip("Optional C++ SLD reader not installed")
    return sld._decode_sld_lines


def test_decimal_rounding_thresholds_and_unaligned_record_tail(decoder):
    values = ["0.0", "-0.0", "-0.00", "+0.75", ".25", "1.", "8.1e-307", "5e-324",
              "0.0000000000000001", "900719925474099.1", "900719925474099.2",
              "900719925474099.3", "-900719925474099.2", "9999999999999999.9",
              "0.30000000000000004", "2.2500000000000004", "2.2499999999999996"]
    rng = random.Random(2418)
    for _ in range(500):
        digits = str(rng.randrange(10**18))
        i = rng.randrange(1, len(digits))
        values.append(rng.choice(["", "-"]) + digits[:i] + "." + digits[i:])
    records = b"\n".join(_record(v.encode(), b"L" * (i % 30 + 1)) for i, v in enumerate(values))
    expected = b"".join(struct.pack("=4d", float(v), -0.0, 1.0, 2.0) for v in values)
    for prefix_len in range(8):
        payload = b" " * prefix_len + records + b"\nnot-part-of-the-input-range"
        decoded = decoder(payload, prefix_len, prefix_len + len(records), len(values), 1e20)
        assert decoded is not None
        assert decoded[0] == expected
        assert decoded[1] == bytes(i % 30 for i in range(len(values)))
        assert decoded[2] == tuple(b"L" * i for i in range(1, 31))


@pytest.mark.parametrize("token", [
    b"1..0", b"-.", b"", b"2.0\x00", b"1.\n0", b"inF", b"NaN", b"1e400",
    b"2.0000000000000004", b"-2.0000000000000004", b"1." + b"0" * 63,
])
def test_decimal_bounds_and_invalid_numbers_fall_back(decoder, token):
    raw = _record(token)
    assert decoder(raw, 0, len(raw), 1, 2.0) is None


def test_interleaved_arc_jumpers_and_line_containment_are_each_checked_once(tmp_path, monkeypatch):
    doc = ezdxf.new("R2010")
    space = doc.modelspace()
    for layer, a, b, c, d in (("BORDER", 0, 0, 200, 100), ("TITLE", 135, 2, 180, 26)):
        corners = [(a, b), (a, d), (c, d), (c, b), (a, b)]
        for p, q in zip(corners, corners[1:]):
            space.add_line(p, q, dxfattribs={"layer": layer})
    wire = {"layer": "WIRE"}
    space.add_arc((200, 35), 2, 0, 180, dxfattribs=wire)
    space.add_line((-2, 60), (10, 60), dxfattribs=wire)
    for x in range(1, 75):
        space.add_line((x, 45), (x, 55), dxfattribs=wire)
    space.add_arc((150, 15), 2, 0, 180, dxfattribs=wire)
    space.add_line((130, 10), (160, 10), dxfattribs=wire)
    path = tmp_path / "mixed.dxf"
    doc.saveas(path)
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", sld.OrderedDict())
    for mode in ("default", "numpy"):
        if mode == "numpy":
            monkeypatch.setattr(sld, "_decode_sld_lines", None)
        snapshot = sld._try_fast_parse_ascii_sld(raw, (mode, len(raw), 0, 0, digest))
        assert snapshot is not None
        assert len(snapshot["jumper_wire_indices"]) == 2
        checks = snapshot["containment_checks"]
        assert checks["out_of_frame_entity_count"] == 2
        assert checks["title_block_intrusion_count"] == 2
        assert not checks["passed"]
