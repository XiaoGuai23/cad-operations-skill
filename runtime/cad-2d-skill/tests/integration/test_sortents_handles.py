"""Drawing order must not create or mask DXF identity collisions."""
import ezdxf
import pytest

from cad_skill_core.cad_drivers.roundtrip import (
    _duplicate_handle_issue,
    verify_dxf_structural_equivalence,
)


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_redraw_order_can_reuse_entity_handles(tmp_path, fmt):
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    a, b = [model.add_line((0, y), (10, y)).dxf.handle for y in (0, 1)]
    model.set_redraw_order({a: b, b: a})
    path = tmp_path / "ordered.dxf"
    doc.saveas(path, fmt=fmt)
    assert dict(ezdxf.readfile(path).modelspace().get_redraw_order()) == {a: b, b: a}
    assert _duplicate_handle_issue(path) is None
    assert verify_dxf_structural_equivalence(path, path).status == "passed"


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_sort_table_itself_still_needs_a_unique_handle(tmp_path, fmt):
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    h = model.add_circle((0, 0), 1).dxf.handle
    model.set_redraw_order({h: "0"})
    model.get_sortents_table().dxf.handle = h
    path = tmp_path / "collision.dxf"
    doc.saveas(path, fmt=fmt)
    issue = _duplicate_handle_issue(path)
    assert issue and issue.details == {"record": "SORTENTSTABLE", "handle": h}


def test_sort_keys_do_not_register_identities_or_hide_following_records(tmp_path):
    path = tmp_path / "objects.dxf"
    tags = [
        (0, "SECTION"), (2, "OBJECTS"), (0, "SORTENTSTABLE"), (5, "A1"),
        (100, "AcDbSortentsTable"), (330, "1F"),
        (331, "40"), (5, "0"), (331, "41"), (5, "0"), (331, "42"), (5, "A2"),
        (0, "DICTIONARY"), (5, "A2"), (0, "DICTIONARY"), (5, "00a1"),
        (0, "ENDSEC"), (0, "EOF"),
    ]
    path.write_text("".join(f"{k}\n{v}\n" for k, v in tags), encoding="ascii")
    issue = _duplicate_handle_issue(path)
    assert issue and issue.details == {"record": "DICTIONARY", "handle": "A1"}
