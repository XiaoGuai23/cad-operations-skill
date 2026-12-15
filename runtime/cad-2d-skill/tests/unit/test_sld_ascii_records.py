"""SLD byte decoder parity on mixed flat entities and malformed records."""

from __future__ import annotations

import hashlib
from math import cos, radians, sin
from pathlib import Path
import random

import ezdxf
import numpy as np
import pytest

from cad_skill_core.dxf_safety import read_dxf_readonly_cached
from cad_skill_core.electrical import sld


def _line(handle: int, layer: str, x: str) -> str:
    return (
        f"  0\nLINE\n  5\n{handle:X}\n330\n17\n100\nAcDbEntity\n  8\n{layer}\n100\nAcDbLine\n"
        f" 10\n{x}\n 20\n-0.0\n 30\n0.0\n 11\n{handle}.0\n 21\n2.1234567890123456\n 31\n0.0"
    )


def _body() -> bytes:
    values = ["-0.0", "0.0", "1e-300", "1.2345678901234567", "-1.23e-7", "1e8"]
    layers = ["WIRE", "EQUIP", "BUS", "电气", "TITLE", "EL-FAULT-BADGE", "QA-REDLINE-DIAG", "wire"]
    rows = [_line(i, layers[i % len(layers)], values[i % len(values)]) for i in range(1, 96)]
    rows.insert(12, "  0\nCIRCLE\n  5\nA3\n330\n17\n100\nAcDbEntity\n  8\nEQUIP\n100\nAcDbCircle\n"
                    " 10\n4.0\n 20\n8.0\n 30\n0.0\n 40\n1.5")
    rows.insert(41, "  0\nARC\n  5\nA4\n330\n17\n100\nAcDbEntity\n  8\nWIRE\n100\nAcDbCircle\n"
                    " 10\n5.0\n 20\n8.0\n 30\n0.0\n 40\n1.0\n100\nAcDbArc\n 50\n0\n 51\n180")
    rows.append("  0\nTEXT\n  5\nA5\n330\n17\n100\nAcDbEntity\n  8\nTEXT\n100\nAcDbText\n"
                " 10\n2\n 20\n1\n 30\n0.0\n 40\n2.5\n  1\n变压器 T1\n  7\nStandard\n 11\n2\n 21\n3\n"
                " 31\n0.0\n100\nAcDbText\n 73\n2\n1001\nCAD_TITLEBLOCK\n1000\nname")
    return "\n".join(rows).encode()


def _parse(body: bytes, key_name: str) -> dict | None:
    raw = b"  0\nSECTION\n  2\nENTITIES\n" + body + b"\n  0\nENDSEC\n  0\nEOF\n"
    key = (key_name, len(raw), 0, 0, hashlib.sha256(raw).hexdigest())
    return sld._try_fast_parse_ascii_sld(raw, key)


def test_flat_records_carry_identical_geometry_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _body()
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", sld.OrderedDict())
    actual = _parse(body, "actual")
    assert actual is not None
    assert actual["type_counts"] == {"LINE": 95, "ARC": 1, "CIRCLE": 1, "TEXT": 1}
    assert actual["texts"] == ["变压器 T1"]
    assert len(actual["jumper_wire_indices"]) == 1
    if sld._decode_sld_lines is not None:
        rows = sld._decode_sld_lines(body, 0, len(body), 98, 1e8)
        assert rows is not None
        coords, ids, layers, other, count, end = rows
        assert end == len(body)
        with_end = body + b"\n  0\nENDSEC\n  0\nEOF\n"
        assert sld._decode_sld_lines(with_end, 0, len(with_end), 98, 1e8, True) == rows
        assert sld._decode_sld_lines(body, 0, len(body), 98, 1e8, True) is None
        assert len(ids) == 95 and len(layers) == 8 and count == 3
        assert other == [
            (b"EQUIP", 4., 8., 1.5),
            (b"WIRE", 5., 8., 1., 0., 180.),
            (b"TEXT", 2., 1., 2.5, "变压器 T1".encode(), 0., 0, 2., 3., 2, b"name"),
        ]
        expected = np.array([[float(v) for v in row[1:]] for row in sld._FAST_LINE_BYTES_RE.findall(body)])
        assert coords == expected.tobytes()
    monkeypatch.setattr(sld, "_decode_sld_lines", None)
    reference = _parse(body, "reference")
    assert reference is not None
    assert list(actual["wire_segs"]) == list(reference["wire_segs"])
    for key in actual:
        if key == "wire_segs":
            continue
        if key == "equip_np_pack":
            for a, b in zip(actual[key], reference[key], strict=True):
                np.testing.assert_equal(a, b)
        elif isinstance(actual[key], np.ndarray):
            assert actual[key].tobytes() == reference[key].tobytes()
        else:
            assert actual[key] == reference[key]


@pytest.mark.parametrize("scalar", [True, False])
@pytest.mark.parametrize("bad", [b"nan", b"+inf", b"-1.1e8", b"1e9999"])
def test_coordinate_limits_are_enforced(
    monkeypatch: pytest.MonkeyPatch, bad: bytes, scalar: bool
) -> None:
    if scalar:
        monkeypatch.setattr(sld, "_np", None)
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", sld.OrderedDict())
    body = _body().replace(b" 10\n0.0\n", b" 10\n" + bad + b"\n", 1)
    assert _parse(body, "limit") is None


@pytest.mark.parametrize("version", ["R12", "R2000", "R2004", "R2007", "R2010"])
@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_label_decoding_is_independent_of_readonly_cache(tmp_path: Path, version: str, eol: bytes) -> None:
    p = tmp_path / "labels.dxf"
    doc = ezdxf.new(version)
    if version in ("R2000", "R2004"):
        doc.encoding = "gbk"  # ezdxf writes $DWGCODEPAGE = ANSI_936 for gbk
    doc.modelspace().add_text("主变", dxfattribs={"insert": (2, 3)})
    doc.saveas(p)
    data = p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", eol)
    p.write_bytes(data)
    first = sld.audit_electrical_sld(p, expectations=["主变"], labels_only=True)
    assert read_dxf_readonly_cached(p).modelspace()[0].dxf.text == "主变"
    second = sld.audit_electrical_sld(p, expectations=["主变"], labels_only=True)
    assert first["failed_expectations"] == second["failed_expectations"] == []
    assert first["status"] == second["status"] == "labels_passed_equipment_unverified"
    key = (str(p), len(data), 0, 0, hashlib.sha256(data).hexdigest())
    fast = sld._try_fast_parse_ascii_sld(data, key)
    assert (fast is not None) == (version in ("R2007", "R2010"))


def test_invalid_spans_and_noncanonical_records_do_not_drop_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _body()
    decoder = sld._decode_sld_lines
    if decoder is not None:
        for start, stop, limit in ((-1, len(body), 100), (0, len(body) + 1, 100), (10, 9, 100), (0, len(body), 97)):
            assert decoder(body, start, stop, limit, 1e8) is None
        for bad in (body[:84], body.replace(b" 20\n-0.0", b" 20\n1x", 1), body + b"\n  0\nINSERT\n"):
            assert decoder(bad, 0, len(bad), 200, 1e8) is None
    invisible = body.replace(b"  8\nEQUIP", b" 60\n1\n  8\nEQUIP", 1)
    actual = _parse(invisible, "invisible")
    monkeypatch.setattr(sld, "_decode_sld_lines", None)
    reference = _parse(invisible, "baseline")
    assert actual is not None and reference is not None
    assert actual["raw_entity_count"] == reference["raw_entity_count"] == 97
    assert actual["layer_counts"] == reference["layer_counts"]


def test_empty_labels_rotation_and_extra_xdata(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _body().replace("变压器 T1".encode(), b"").replace(b"  7\nStandard", b" 50\n90\n  7\nStandard\n 72\n1")
    decoder = sld._decode_sld_lines
    if decoder is not None:
        rows = decoder(source, 0, len(source), 100, 1e8)
        assert rows is not None
        assert rows[3][-1] == (b"TEXT", 2., 1., 2.5, b"", 90., 1, 2., 3., 2, b"name")
        for malformed in (
            source + b"\n1000\nEXTRA", source.replace(b"CAD_TITLEBLOCK", b"APP"),
            source.replace(b" 51\n180", b" 51\nnan"), source.replace(b" 40\n1.5", b" 40\n1e999"),
            source.replace(b" 73\n2", b" 73\nx"), source.replace(b" 72\n1", b" 72\n"),
            source[:-4],
        ):
            assert decoder(malformed, 0, len(malformed), 100, 1e8) is None
    first = _parse(source, "empty")
    monkeypatch.setattr(sld, "_decode_sld_lines", None)
    reference = _parse(source, "empty_py")
    assert first is not None and reference is not None
    assert first["texts"] == reference["texts"] == []
    assert first["type_counts"] == reference["type_counts"]


def test_projected_text_bounds_match_exhaustive_corner_rotation() -> None:
    rng = random.Random(72)
    for halign in (0, 1, 2, 4):
        for valign in range(4):
            for angle in (-270., -90., 0., 90., 180., 270., 360., *(rng.uniform(-720, 720) for _ in range(25))):
                x, y = rng.uniform(-1e6, 1e6), rng.uniform(-1e6, 1e6)
                h = rng.uniform(0.2, 12)
                width = sld._visual_text_width_units("主变1") * h
                u = {0: (0., width), 2: (-width, 0.)}.get(halign, (-width / 2, width / 2))
                if valign == 2 or (halign == 4 and not valign):
                    v = (-h / 2, h / 2)
                else:
                    v = (-h, 0.) if valign == 3 else (0., h)
                c, s = cos(radians(angle)), sin(radians(angle))
                xs = [x + i * c - j * s for i in u for j in v]
                ys = [y + i * s + j * c for i in u for j in v]
                actual = sld._compute_text_bbox_from_fields("主变1", x, y, x, y, True, h, 1., angle, halign, valign)
                assert actual == (min(xs), min(ys), max(xs), max(ys))
