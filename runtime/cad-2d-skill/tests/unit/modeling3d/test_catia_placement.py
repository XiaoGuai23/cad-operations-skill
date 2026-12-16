"""Check only explicitly supplied, synthetic product and STL evidence."""

import json
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_placement import crosscheck_catia_placements
from tests.unit.modeling3d.test_catia_product import _fixture, _linked_fixture, _object_record
from tests.unit.modeling3d.test_catia_stl import _binary, _LOCAL, _ROTATION, _TRANSLATION


def _position(r, t):
    values = [*r.T.ravel(), *t]
    return b"\xe8\xf4\x07\x37\x8d\x81" + b"".join(b"\xe6" + struct.pack("<d", x) for x in values) + b"\xfe"


def _record_product(tmp_path, *, copies=1):
    names = ["Hub", "_InstanceName", "Hub.1", "_Position", "PRDBAGREP", "3DIC", "ASMGEOMETRY",
             "Assembly_geom", "Pin", "Pin.1", "IsRoot"]
    root = _object_record(40, b"\x08\0", 40, 41, b"")
    def component(label, instance):
        attr = bytes(36) + bytes([45]) + b"\x82\xe8\xc0\x12\x37" + bytes([instance, 0xFE])
        return _object_record(39, b"\0\x08", 40, label, attr)
    rep = _object_record(38, b"\0\0", 48, 49, bytes([47, 0x83]) + _position(_ROTATION, _TRANSLATION))
    geom = _object_record(38, b"\0\0", 50, 51, bytes([47, 0x83]) + _position(np.eye(3), np.zeros(3)))
    product = tmp_path / "product.CATProduct"
    product.write_bytes(_fixture(names=names, positions=root + geom + component(52, 53) + copies * rep + component(44, 46)))
    hub, pin, assembly = (tmp_path / name for name in ("a.stl", "b.stl", "c.stl"))
    hub.write_bytes(_binary("Hub", _LOCAL))
    pin.write_bytes(_binary("Pin", _LOCAL * 2))
    assembly.write_bytes(pin.read_bytes() + _binary("Hub", _LOCAL @ _ROTATION.T + _TRANSLATION))
    return product, assembly, [hub, pin]


def test_named_matching_uses_column_vectors_and_ignores_geometry_frames(tmp_path):
    product, assembly, parts = _record_product(tmp_path)
    report = crosscheck_catia_placements(product, assembly, parts[::-1], units="mm")
    json.dumps(report, allow_nan=False)
    assert report["status"] == "partial" and report["review_required"] and not report["assembly_ready"]
    assert report["native_match_count"] == report["native_candidate_count"] == 1
    assert report["identity_only_count"] == 1 and report["native_link_match_count"] == 0
    pin, hub = report["placements"]
    assert pin["instance_name"] == "Pin.1" and pin["native_offset"] is None
    assert pin["evidence"] == "stl_identity_only"
    assert hub["instance_name"] == "Hub.1" and hub["native_max_error_mm"] < 1e-4
    np.testing.assert_array_equal(np.array(hub["native_world_transform_4x4"])[:3, :3], _ROTATION)
    assert report["sources"]["part_stls"]["Hub"]["path"] == str(parts[0])


def test_duplicate_positions_do_not_bind_by_order(tmp_path):
    args = _record_product(tmp_path, copies=2)
    report = crosscheck_catia_placements(*args, units="mm")
    assert report["native_match_count"] == 0 and len(report["unmatched_native_offsets"]) == 2
    assert report["placements"][1]["evidence"] == "ambiguous_native"


@pytest.mark.parametrize("broken,shift", [(False, 50.), (True, 50.), (False, 45.)])
def test_repeated_definition_requires_link_and_coordinate_agreement(tmp_path, broken, shift):
    product = tmp_path / "case.CATProduct"
    document = bytes(range(16))
    product.write_bytes(_linked_fixture(document, fault="connector" if broken else None))
    assembly, part = tmp_path / "a.stl", tmp_path / "b.stl"
    part.write_bytes(_binary("Plate", _LOCAL))
    assembly.write_bytes(part.read_bytes() + _binary("Plate_1", _LOCAL + [shift, -1., 0.]))
    report = crosscheck_catia_placements(product, assembly, [part], units="mm")
    first, second = report["placements"]
    assert first["instance_name"] is None and first["evidence"] == "stl_identity_only"
    assert report["reference_count"] == 1 and report["instance_count"] == 2
    if broken:
        assert report["native_match_count"] == 1 and report["native_instance_match_count"] == 0
        assert second["instance_name"] is None and second["instance_candidates"] == ["Plate.1", "Plate.2"]
    elif shift != 50:
        assert report["native_conflict_count"] == 1
        assert second["instance_name"] is None and second["native_offset"] is None
        assert second["evidence"] == "native_conflict"
    else:
        assert report["native_link_match_count"] == 1
        assert second["reference_document_id"] == document.hex()
        assert second["instance_name"] == "Plate.1" and second["native_max_error_mm"] == 0


def test_mismatches_do_not_trigger_implicit_component_search(tmp_path):
    product, assembly, parts = _record_product(tmp_path)
    (tmp_path / "Hub.stl").write_bytes(parts[0].read_bytes())
    with pytest.raises(ValueError, match="mm"):
        crosscheck_catia_placements(product, assembly, parts, units="in")
    with pytest.raises(ValueError, match="one local STL"):
        crosscheck_catia_placements(product, assembly, [parts[1]], units="mm")
    with pytest.raises(ValueError, match="duplicate"):
        crosscheck_catia_placements(product, assembly, [parts[0], parts[0]], units="mm")
    assembly.write_bytes(parts[1].read_bytes())
    with pytest.raises(ValueError, match="instance counts"):
        crosscheck_catia_placements(product, assembly, parts, units="mm")


def test_filename_alias_requires_unique_document_and_both_stl_labels(tmp_path):
    product = tmp_path / "case.CATProduct"
    doc = bytes(range(16))
    product.write_bytes(_linked_fixture(doc))
    part = tmp_path / "swivel plate.stl"
    other = tmp_path / "small washer.stl"
    assembly = tmp_path / "total.stl"
    other.write_bytes(_binary("small washer", _LOCAL))
    part.write_bytes(_binary("swivel plate", _LOCAL))
    assembly.write_bytes(part.read_bytes() + _binary("swivel plate_1", _LOCAL + [50., -1., 0.]))
    labels = {doc.hex(): "swivel plate"}

    def check(mapping, paths=None):
        return crosscheck_catia_placements(product, assembly, paths or [part], units="mm", document_labels=mapping)

    for mapping in (None, {doc.hex(): "Swivel Plate"}, {doc.hex(): "swivel"}, {"a" * 32: "swivel plate"}):
        with pytest.raises(ValueError):
            check(mapping)
    with pytest.raises(ValueError, match="one local STL"):
        check(labels, [part, other])
    with pytest.raises(ValueError, match="unique CATProduct"):
        check({**labels, "b" * 32: "small washer"})
    report = check(labels)
    assert report["label_aliases"] == [{
        "reference_document_id": doc.hex(), "reference_name": "Plate", "stl_label": "swivel plate",
    }]
    assert report["status"] == "partial" and report["review_required"] and not report["assembly_ready"]
    assert any("aliases" in text for text in report["warnings"])
    assert report["placements"][1]["reference_name"] == "Plate"
    assert report["placements"][1]["instance_name"] == "Plate.1"
    assert report["placements"][1]["segment_name"] == "swivel plate_1"
    product.write_bytes(_linked_fixture(doc, fault="connector"))
    with pytest.raises(ValueError):
        check(labels)
    product.write_bytes(_linked_fixture(doc))
    part.write_bytes(_binary("Plate", _LOCAL))
    with pytest.raises(ValueError, match="component name"):
        check(labels)
    assembly.write_bytes(part.read_bytes() + _binary("Plate_1", _LOCAL + [50., -1., 0.]))
    assert check({doc.hex(): "Plate"}) == check(None)
    assert "label_aliases" not in check(None)
