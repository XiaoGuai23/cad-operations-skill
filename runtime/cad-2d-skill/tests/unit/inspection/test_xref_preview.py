from pathlib import Path

import ezdxf
from ezdxf import units, xref
import pytest

from cad_skill_core import cli


def make_pair(directory: Path, overlay=False):
    host_path, ref_path = directory / "host.dxf", directory / "building.dxf"
    doc = ezdxf.new("R2013", units=units.MM)
    insert = xref.attach(doc, block_name="Plan", filename="../wrong-path/missing.dwg",
                         insert=(10, 20), scale=1000, rotation=90, overlay=overlay)
    doc.saveas(host_path)

    reference = ezdxf.new("R2013", units=units.M)
    reference.header["$INSBASE"] = (2, 3, 0)
    reference.modelspace().add_line((2, 3), (3, 3))
    reference.saveas(ref_path)
    return host_path, ref_path, insert.dxf.handle


@pytest.mark.parametrize("overlay", [True, False])
def test_preview_uses_explicit_file_and_existing_insert_transform(tmp_path, monkeypatch, overlay):
    host, ref, handle = make_pair(tmp_path, overlay)
    originals = [f.read_bytes() for f in (host, ref)]
    out = tmp_path / "preview.dxf"
    monkeypatch.setattr(xref, "find_xref", lambda *args: pytest.fail("looked up a stored path"))
    command = ["xref-preview", str(host), "--block", "plan", "--reference", str(ref), "--out", str(out), "--json"]
    assert cli.main(command) == 0
    assert originals == [f.read_bytes() for f in (host, ref)]
    preview = ezdxf.readfile(out)
    definition = preview.blocks.get("Plan")
    assert not definition.block.is_xref and not definition.block.is_xref_overlay
    assert not definition.block.dxf.get("xref_path")
    line, = preview.entitydb[handle].virtual_entities()
    assert line.dxf.start.isclose((10, 20, 0)) and line.dxf.end.isclose((10, 1020, 0))

    previous = out.read_bytes()
    assert cli.main(command) != 0
    assert out.read_bytes() == previous


def test_nested_dependency_rejected_without_publishing_or_overwriting_inputs(tmp_path):
    host, ref, _ = make_pair(tmp_path)
    doc = ezdxf.readfile(ref)
    xref.define(doc, "Remote", "//example.invalid/unknown.dwg")
    grouped = doc.blocks.new("Floor")
    grouped.add_blockref("Remote", (0, 0))
    doc.modelspace().add_blockref("Floor", (0, 0))
    doc.saveas(ref)
    before = [f.read_bytes() for f in (host, ref)]
    out = tmp_path / "preview.dxf"
    command = ["xref-preview", str(host), "--block", "Plan", "--reference", str(ref), "--out"]
    for destination in (out, host, ref):
        assert cli.main([*command, str(destination)]) != 0
    assert not out.exists()
    assert [f.read_bytes() for f in (host, ref)] == before


def test_xref_placed_via_paper_space_block_and_unused_xref(tmp_path):
    host, ref, _ = make_pair(tmp_path)
    doc = ezdxf.readfile(host)
    doc.modelspace().delete_all_entities()
    outer = doc.blocks.new("Details")
    placement = outer.add_blockref("Plan", (20, 30))
    doc.layout().add_blockref("Details", (10, 10))
    xref.define(doc, "Unused", "unused.dwg")
    doc.saveas(host)
    out = tmp_path / "sheet.dxf"
    command = ["xref-preview", str(host), "--reference", str(ref), "--out", str(out), "--block"]
    assert cli.main([*command, "Unused"]) != 0
    assert not out.exists()
    assert cli.main([*command, "Plan"]) == 0
    preview = ezdxf.readfile(out)
    nested = preview.entitydb[placement.dxf.handle]
    line, = nested.virtual_entities()
    assert line.dxf.start.isclose((20, 30, 0)) and line.dxf.end.isclose((21, 30, 0))
