"""A dimension picture belongs to its top-level owner, in either layout."""
import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


def _drawing(tmp_path, placement, space):
    doc = ezdxf.new("R2010", units=4)
    model = doc.modelspace().add_line((0, 0), (100, 0))
    layout = doc.modelspace() if space == "model" else doc.layout()
    container = layout if placement == "direct" else doc.blocks.new("DETAIL")
    dim = container.add_linear_dim(base=(0, 12), p1=(0, 0), p2=(100, 0))
    dim.render()
    label, = dim.dimension.get_geometry_block().query("MTEXT")
    owner = dim.dimension
    if placement != "direct":
        group = doc.blocks.new("VIEWS")
        group.add_blockref("DETAIL", (4, 8))
        owner = layout.add_blockref("VIEWS", (12, 20), dxfattribs={
            "rotation": 30, "xscale": 2 if placement == "nonuniform" else 1,
        })
    path = tmp_path / "original.dxf"
    doc.saveas(path)
    return path, layout.name, model.dxf.handle, owner.dxf.handle, label.dxf.handle


def _assert_outside_scope(report, space, layout, owner):
    scope = report["checks_by_id"]["modification_scope_untouched"]
    assert report["status"] == scope["status"] == "failed"
    if space == "model":
        assert scope["evidence"]["unexpected_mutations"] == [owner]
    else:
        assert {"code": "paperspace_entities_changed", "layout": layout, "handles": [owner]} in (
            scope["evidence"]["structural_changes"]
        )


@pytest.mark.parametrize("space", ["model", "paper"])
@pytest.mark.parametrize("placement", ["direct", "nested", "nonuniform"])
def test_dimension_picture_is_part_of_its_owning_entity(tmp_path, placement, space):
    before, layout, line, owner, label = _drawing(tmp_path, placement, space)
    doc = ezdxf.readfile(before)
    assert doc.entitydb[label].text == "100"
    # Moving only the permitted line must not falsely flag a serialized dimension.
    doc.entitydb[line].translate(9, 1, 0)
    allowed = tmp_path / "allowed.dxf"
    doc.saveas(allowed)
    options = dict(baseline_dxf=before, authorized_handles=[line], planned_additions=[], run_native_delivery=False)
    clean = run_unified_acceptance(allowed, **options)
    assert clean["checks_by_id"]["modification_scope_untouched"]["status"] == "passed"

    doc.entitydb[label].text = "250"
    altered = tmp_path / "altered.dxf"
    doc.saveas(altered)
    report = run_unified_acceptance(altered, **options)
    _assert_outside_scope(report, space, layout, owner)


@pytest.mark.parametrize("space", ["model", "paper"])
@pytest.mark.parametrize("tier", ["light", "delivery"])
@pytest.mark.parametrize("change", ["geometry", "visibility"])
def test_dimension_arrow_reference_is_compared_with_empty_authority(tmp_path, tier, space, change):
    before, layout, _, owner, _ = _drawing(tmp_path, "direct", space)
    doc = ezdxf.readfile(before)
    arrow = doc.entitydb[owner].get_geometry_block().query("INSERT").first
    if change == "geometry":
        arrow.block().add_line((0, 0), (2, 4))
    else:
        # Hiding just this arrow leaves all primitives in its definition unchanged.
        arrow.dxf.invisible = 1
    after = tmp_path / "arrow.dxf"
    doc.saveas(after)
    report = run_unified_acceptance(
        after, tier=tier, baseline_dxf=before, authorized_handles=[], planned_additions=[], run_native_delivery=False,
    )
    _assert_outside_scope(report, space, layout, owner)
