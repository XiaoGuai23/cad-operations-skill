"""The LibreDWG profile parses converter bytes only, with a full-reader fallback."""
from __future__ import annotations

import hashlib
import io

import ezdxf
import pytest
from ezdxf.lldxf.tagwriter import TagCollector

from cad_skill_core.cad_drivers import _delivery_reuse as reuse
from cad_skill_core.cad_drivers._plot_sheet import PlainSnapshot, prepare_plain_model
from cad_skill_core.dxf_safety import parse_dxf_bytes


_START = "  0\nSECTION\n  2\nENTITIES\n"
_END = "  0\nENDSEC\n"
_MARKER = "999\nLibreDWG 0.15\n"
_THUMBNAIL = "  0\nSECTION\n  2\nTHUMBNAILIMAGE\n 90\n        5\n310\n\n" + _END


def _sample(n=1):
    """A tiny standalone model with the group layouts emitted by LibreDWG 0.15."""
    doc = ezdxf.new("R2018", units=4)
    doc.header.custom_vars.append("Title", "厂房平面图")
    doc.layers.add("建筑")
    m = doc.modelspace()
    m.add_lwpolyline([(0, 0, 0.3), (4, 1, -0.4), (11, 5, 0)], format="xyb", close=True)
    for i in range(n):
        m.add_line((i, 0), (3, 0.4), dxfattribs={"layer": "建筑"})
    m.add_circle((5, 5), 1.8)
    m.add_arc((20, 10), 5.5, 15, 175)
    m.add_text("  中文标题  ", height=2.5, dxfattribs={"insert": (7, 8), "align_point": (9, 10)})
    m.add_mtext(r"{\W0.8;说明\P钢板}", dxfattribs={
        "insert": (5, 9), "char_height": 2.2, "width": 10, "defined_height": 12,
        "attachment_point": 5, "line_spacing_factor": 1.2,
    })
    for fill in (False, True):
        h = m.add_hatch(color=7)
        h.paths.add_polyline_path([(1, 2), (5, 2), (5, 7), (1, 7)], is_closed=True)
        if not fill:
            h.set_pattern_fill("ANSI31", scale=0.5)
    stream = io.StringIO()
    doc.write(stream)
    before, rest = stream.getvalue().split(_START)
    body, after = rest.split(_END, 1)
    # Unlike ezdxf, the converter includes these explicit attributes.
    body = body.replace(" 90\n3\n 70\n1\n", " 90\n        3\n 70\n     1\n 43\n0.0\n")
    body = body.replace("中文标题  \n", "中文标题  \n  7\nStandard\n")
    body = body.replace(" 40\n2.2\n", "210\n0.0\n220\n0.0\n230\n1.0\n 11\n1.0\n 21\n0.0\n 31\n0.0\n 40\n2.2\n")
    body = body.replace(" 71\n5\n", " 71\n     5\n 72\n     1\n")
    body = body.replace(" 44\n1.2\n", "  7\nStandard\n 73\n     1\n 44\n1.2\n")
    body = body.replace(" 91\n1\n 92\n3\n", " 91\n        1\n 92\n        3\n")
    after = after.replace("  0\nEOF\n", _THUMBNAIL + "  0\nEOF\n")
    return _MARKER + before + _START + body + _END + after


def _equivalent(actual, expected):
    assert list(actual.entitydb) == list(expected.entitydb)
    assert str(actual.entitydb.handles) == str(expected.entitydb.handles)
    assert list(actual.header.custom_vars) == list(expected.header.custom_vars) == [("Title", "厂房平面图")]
    assert list(actual.header.varnames()) == list(expected.header.varnames())
    for name in expected.header.varnames():
        # Drawing._setup_metadata stamps $TDCREATE anew on every ezdxf load.
        if name != "$TDCREATE":
            assert actual.header[name] == expected.header[name]
    for handle, other in expected.entitydb.items():
        entity = actual.entitydb[handle]
        assert entity is not other and entity.dxftype() == other.dxftype()
        assert entity.dxfattribs() == other.dxfattribs()
        assert TagCollector.dxftags(entity) == TagCollector.dxftags(other)
    for layout in expected.layouts:
        assert [e.dxf.handle for e in layout] == [e.dxf.handle for e in actual.layouts.get(layout.name)]
    left, right = actual.audit(), expected.audit()
    assert not (left.errors or left.fixes or right.errors or right.fixes)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_readback_matches_full_reader_including_exported_tags_order_and_audit(newline):
    data = _sample().replace("\n", newline).encode()
    expected = parse_dxf_bytes(data)
    doc, snapshot = reuse.parse_dxf_bytes(data, readback=True)
    assert isinstance(snapshot, PlainSnapshot)
    _equivalent(doc, expected)
    stamp = doc.header["$TDCREATE"]
    m = doc.modelspace()
    m[0][0] = (123, 456)
    m[-4].dxf.text = "edited"
    m[-3].text = "edited"
    m[-2].pattern.lines[0].angle = 10
    m[-1].paths[0].vertices.clear()
    doc.layers.get("建筑").lock()
    doc.header.custom_vars.clear()
    clone = snapshot.copy()
    assert clone.header["$TDCREATE"] == stamp
    _equivalent(clone, expected)


@pytest.mark.parametrize("old,new", [
    ("AcDbLine\n", "AcDbLine\n420\n1234\n"),   # unrecognized property
    ("AcDbLine\n", "AcDbLine\n330\nDEAD\n"),  # unexpected reference
    ("  8\n建筑\n", "  8\nmissing\n"),
    ("  7\nStandard\n", "  7\nmissing\n"),
    (" 90\n        3\n", " 90\n        4\n"),  # vertex count
    (" 43\n0.0\n", " 43\n1.25\n"),
    (" 11\n9.0\n", " 11\nnan\n"),
    (" 44\n1.2\n", " 44\ninf\n"),
    (" 91\n        1\n", " 91\n        2\n"),
    ("  0\nLINE\n", "  0\nEOF\n  0\nLINE\n"),
    ("  0\nLINE\n", "  0\nSPLINE\n"),
])
def test_unrecognized_body_reopens_original_unmodified_bytes(old, new, monkeypatch):
    before, rest = _sample().split(_START)
    assert old in rest
    raw = (before + _START + rest.replace(old, new, 1)).encode()
    seen = []
    monkeypatch.setattr(reuse, "_full_parse", lambda data: seen.append(data) or "fallback")
    assert reuse.parse_dxf_bytes(raw, readback=True) == ("fallback", None)
    assert seen == [raw]


def test_rejects_ambiguous_handles_wrong_ownership_and_unknown_context_references():
    text = _sample()
    before, rest = text.split(_START)
    body, after = rest.split(_END, 1)
    doc = parse_dxf_bytes(text.encode())
    poly, line = list(doc.modelspace())[:2]
    owner = doc.modelspace().block_record_handle
    paper = doc.layout().block_record_handle
    for old, new in [
        (f"  5\n{line.dxf.handle}\n", f"  5\n{poly.dxf.handle}\n"),
        (f"  5\n{line.dxf.handle}\n", f"  5\n{owner}\n"),
        (f"330\n{owner}\n", f"330\n{paper}\n"),
        (f"330\n{owner}\n", "330\nDEAD\n"),
    ]:
        assert old in body
        raw = before + _START + body.replace(old, new, 1) + _END + after
        assert prepare_plain_model(raw.encode(), readback=True) is None
    assert "330\n0\n" in after
    for target in ("DEAD", line.dxf.handle, "00" + line.dxf.handle.lower()):
        raw = before + _START + body + _END + after.replace("330\n0\n", f"330\n{target}\n", 1)
        assert prepare_plain_model(raw.encode(), readback=True) is None
    for raw in (text.removeprefix(_MARKER), text.replace(_THUMBNAIL, ""), text.replace(_MARKER, _MARKER + "0\nEOF\n")):
        assert prepare_plain_model(raw.encode(), readback=True) is None


def test_independent_large_readback_snapshot_is_hash_bound_and_role_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(reuse, "_drawings", {})
    path = tmp_path / "readback.dxf"
    data = _sample(5200).encode()
    path.write_bytes(data)
    assert reuse.large_dxf(path)
    digest = hashlib.sha256(data).hexdigest()

    def check(p, expected):
        assert hashlib.sha256(p.read_bytes()).hexdigest() == expected

    def reopen():
        return reuse.private_copy(path, digest, "readback", lambda _: pytest.fail("not large"), check)

    first = reopen()
    assert reuse.has_snapshot("readback", digest) and not reuse.has_snapshot("source", digest)
    assert isinstance(reuse._drawings["readback"][1], PlainSnapshot)
    first.modelspace()[1].dxf.end = (777, 777)
    assert reopen().modelspace()[1].dxf.end == (3, 0.4, 0)
    data = data.replace(b" 21\n0.4\n", b" 21\n0.7\n", 1)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert reopen().modelspace()[1].dxf.end == (3, 0.7, 0)
