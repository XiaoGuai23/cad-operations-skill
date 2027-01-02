"""Preparing an isolated Drawing never makes stale converter bytes acceptable."""
from hashlib import sha256
import os

import ezdxf
import pytest

from cad_skill_core.cad_drivers import _delivery_reuse as reuse, vector_pdf_delivery as plots


@pytest.fixture(scope="module")
def drawing_bytes():
    from io import StringIO

    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    for i in range(5200):
        model.add_line((i, 0), (i + 0.25, 1))
    data = StringIO()
    doc.write(data)
    return data.getvalue().encode("utf-8")


@pytest.fixture
def loaded(tmp_path, drawing_bytes, monkeypatch):
    monkeypatch.setattr(reuse, "_drawings", {})
    path = tmp_path / "reopened.dxf"
    path.write_bytes(drawing_bytes)
    assert reuse.large_dxf(path)
    digest = sha256(drawing_bytes).hexdigest()
    before = reuse.private_copy(path, digest, "readback", plots._private_drawing, plots._check_delivery_file)
    before.modelspace()[0].dxf.end = (4444, 7777)
    return path, digest


def test_resolution_checks_the_new_file_and_never_shares_a_mutable_graph(loaded, monkeypatch):
    path, digest = loaded
    copies, checked = [], []
    cls = type(reuse._drawings["readback"][1])
    original = cls.copy

    def clone(self):
        copies.append(self)
        return original(self)

    def check(file, signature):
        checked.append(file)
        plots._check_delivery_file(file, signature)

    monkeypatch.setattr(cls, "copy", clone)
    preparation = reuse.prepare_readback()
    assert len(copies) == 1
    new_path = path.with_name("another.dxf")
    new_path.write_bytes(path.read_bytes())
    one = reuse.private_copy(new_path, digest, "readback", plots._private_drawing, check, prepared=preparation)
    assert checked == [new_path, new_path] and len(copies) == 1
    assert one.modelspace()[0].dxf.end == (0.25, 1, 0)
    assert one.filename == str(new_path)
    one.modelspace()[0].dxf.end = (8, 9)
    two = reuse.private_copy(new_path, digest, "readback", plots._private_drawing, check, prepared=preparation)
    assert two is not one and len(copies) == 2
    assert two.modelspace()[0].dxf.end == (0.25, 1, 0)


def test_changed_or_replaced_readback_cannot_inherit_prepared_geometry(loaded):
    path, digest = loaded
    preparation = reuse.prepare_readback()
    attr = path.stat()
    data = path.read_bytes().replace(b"\n0.25\n", b"\n0.75\n", 1)
    changed = sha256(data).hexdigest()
    assert digest != changed
    path.write_bytes(data)
    os.utime(path, ns=(attr.st_atime_ns, attr.st_mtime_ns))
    with pytest.raises(ValueError):
        reuse.private_copy(path, digest, "readback", plots._private_drawing, plots._check_delivery_file,
                           prepared=preparation)
    new = reuse.private_copy(path, changed, "readback", plots._private_drawing, plots._check_delivery_file,
                             prepared=preparation)
    assert new.modelspace()[0].dxf.end == (0.75, 1, 0)


def test_last_file_check_remains_mandatory_on_a_prepared_hit(loaded):
    path, digest = loaded
    preparation = reuse.prepare_readback()
    checked = []

    def replace(file, signature):
        plots._check_delivery_file(file, signature)
        checked.append(file)
        if len(checked) == 1:
            file.write_bytes(file.read_bytes() + b"\n")

    with pytest.raises(ValueError):
        reuse.private_copy(path, digest, "readback", plots._private_drawing, replace, prepared=preparation)
    assert checked == [path]


def test_replaced_slot_with_same_digest_discards_preparation(loaded, monkeypatch):
    path, digest = loaded
    preparation = reuse.prepare_readback()
    assert preparation is not None
    old = reuse._drawings["readback"]
    reuse._drawings["readback"] = (digest, old[1])
    assert reuse._drawings["readback"] is not old
    cls = type(old[1])
    original = cls.copy
    copies = []

    def clone(self):
        copies.append(self)
        return original(self)

    monkeypatch.setattr(cls, "copy", clone)
    current = reuse.private_copy(path, digest, "readback", plots._private_drawing,
                                 plots._check_delivery_file, prepared=preparation)
    assert copies == [old[1]]
    assert current.modelspace()[0].dxf.end == (0.25, 1, 0)
    assert preparation.take(old) is None


def test_speculative_copy_failure_still_reopens_candidate(loaded, monkeypatch):
    path, digest = loaded
    cls = type(reuse._drawings["readback"][1])

    def unavailable(self):
        raise ValueError("unsupported cached document")

    monkeypatch.setattr(cls, "copy", unavailable)
    assert reuse.prepare_readback() is None
    current = reuse.private_copy(path, digest, "readback", plots._private_drawing, plots._check_delivery_file)
    assert current.modelspace()[0].dxf.end == (0.25, 1, 0)


def test_compact_curves_keep_explicit_attributes_and_private_points():
    """An extension in a typed namespace must use the full record."""
    from cad_skill_core.cad_drivers._plot_sheet import PlainSnapshot
    from ezdxf.lldxf.tagwriter import TagCollector

    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    for attrs in ({}, {"color": 1, "lineweight": 25}):
        model.add_line((1.25, -2, 3), (99, 100, -6), dxfattribs=attrs)
        model.add_circle((5, 3, 2), 7, dxfattribs=attrs)
        model.add_arc((-6, 4, 2), 3, 75, 390, dxfattribs=attrs)
        model.add_lwpolyline([(3, 4, 0.3), (6, 7, 0)], format="xyb", close=True,
                             dxfattribs={**attrs, "const_width": 0.75})
    entities = list(model)
    for entity in entities:
        # The strict decoder always writes the explicit layer before packing.
        entity.dxf.layer = "0"
    target = ezdxf.new("R2010")
    snapshot = PlainSnapshot(target, entities)
    first = snapshot.copy()
    first.modelspace()[0].dxf.start = (500, 0)
    first.modelspace()[3].lwpoints.values[0, 0] = 900
    second = snapshot.copy()
    for old, new in zip(entities, second.modelspace(), strict=True):
        assert TagCollector.dxftags(old) == TagCollector.dxftags(new)
        assert new.doc is second and new.dxf is not old.dxf


@pytest.mark.skipif(ezdxf.__version__ != "1.4.4", reason="other ezdxf versions always use full extents")
def test_interior_mtext_matches_full_extents_at_edges_and_across_styles():
    from ezdxf import bbox

    doc = ezdxf.new("R2010")
    doc.styles.add("Other", font="DejaVuSans.ttf")
    model = doc.modelspace()
    bounds = (0, 0, 150, 100)
    anchor = model.add_line((0, 0), (150, 100))
    faces, included, omitted = {}, [anchor], []
    for i in range(110):
        value = (r"{\W0.85;焊缝检查\P材质 Q355}" if i % 2 else "Wide iWWmm Ä ㎜") + str(i)
        text = model.add_mtext(value, dxfattribs={
            "insert": ((i * 19) % 180, (i * 31) % 125),
            "char_height": 1.0 + i % 4,
            "style": "Other" if i % 3 else "Standard",
            "text_direction": (1, 0, 0), "extrusion": (0, 0, 1),
        })
        if plots._interior_mtext(text, bounds, faces):
            actual = bbox.extents([text])
            assert 0 < actual.extmin.x <= actual.extmax.x < 150
            assert 0 < actual.extmin.y <= actual.extmax.y < 100
            omitted.append(text)
        else:
            included.append(text)
    assert omitted and len(included) > 1
    full, reduced = bbox.extents(model), bbox.extents(included)
    assert tuple(full.extmin) == tuple(reduced.extmin)
    assert tuple(full.extmax) == tuple(reduced.extmax)
    inner = omitted[0]
    edge = bbox.extents([inner])
    assert not plots._interior_mtext(inner, (0, 0, edge.extmax.x, 100), faces)
    assert not plots._interior_mtext(inner, (0, edge.extmin.y, 150, 100), faces)


@pytest.mark.parametrize("override", [
    {"width": 30}, {"defined_height": 30}, {"text_direction": (0, 1, 0)},
    {"extrusion": (0, 0, -1)}, {"rotation": 5}, {"attachment_point": 2},
    {"line_spacing_factor": 1.5}, {"flow_direction": 3}, {"insert": (50, 50, 1)},
])
def test_nonstandard_mtext_always_uses_full_extent_path(override):
    text = ezdxf.new().modelspace().add_mtext("A", dxfattribs={"insert": (50, 50), **override})
    assert not plots._interior_mtext(text, (0, 0, 100, 100), {})
