"""Small record fixtures for read-only CATProduct evidence. No vendor files."""

import hashlib
import json
from pathlib import Path
import struct

import pytest

from cad_skill_core.modeling3d import catia_product


def _fixture(*, names=None, positions=b"", extra=b"", kind=b"CATProduct", root_name="架体"):
    if names is None:
        names = ["Frame", "_InstanceName", "Frame.1", "_Position",
                 "Pin", "Pin.1", "Pin.2", "Unassigned", "IsRoot"]
    words = ["ASMPRODUCT", root_name, "_PartNumber", "_Reps", *names]
    packed = bytearray()
    for name in words:
        if isinstance(name, bytes):
            packed.extend(name)
            continue
        token = name.encode("utf-8")
        packed.append(len(token) + 1)
        packed.extend(token)
    table = b"\x7c\x02" + struct.pack("<I", 6 + len(packed)) + packed
    payload = positions + table + extra + bytes([0x34, len(kind)]) + kind + b"\x9f"
    return (b"V5_CFV2\0" + struct.pack(">II", 16 + len(payload), 12) + payload
            + struct.pack(">I", 12) + b"CB__END\0")


def _packed_position(x=42.5, *, first=0xE7, prefix=0xF4):
    return (bytes([0xE8, prefix, 7, 0x37, 0x8D, 0x81, first])
            + b"\xe8\xe8\xe8\xe7\xe8\xe8\xe8\xe7\xe6" + struct.pack("<d", x)
            + b"\xe9\xe8\xfe")


def _block(tag, payload):
    return bytes([0x7C, tag]) + struct.pack("<I", 6 + len(payload)) + payload


def _object_record(size, flags, kind, label, attrs, number=2):
    header = flags + bytes([kind, label, 0xEA]) + struct.pack("<I", number) + bytes(size - 15)
    return _block(5, b"\0" + _block(6, header) + _block(7, attrs + b"\xfe") + bytes(6))


def test_preflight_preserves_physical_evidence_without_placing_parts(tmp_path):
    product = tmp_path / "frame.CaTPrOdUcT"
    data = _fixture(positions=_packed_position() * 3)
    product.write_bytes(data)
    report = catia_product.inspect_catia_product(product)
    json.dumps(report, allow_nan=False)
    assert report["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert report["assembly_name"] == "架体"
    assert report["review_required"] is True
    assert report["status"] == "partial" and report["assembly_ready"] is False
    assert report["reference_count"] == 2
    assert report["instance_count"] == report["transform_candidate_count"] == 3
    assert [item["name"] for item in report["instances"]] == ["Frame.1", "Pin.1", "Pin.2"]
    assert [item["name"] for item in report["unmatched_tokens"]] == ["Unassigned"]
    for item in [report["assembly_name_evidence"], *report["instances"], *report["references"]]:
        pos = item["offset"]
        assert data[pos:pos + item["length"]] == item["name"].encode()
    assert report["resolved_transform_count"] == report["resolved_reference_count"] == 0
    assert all(not item["transform_resolved"] and "transform" not in item for item in report["instances"])
    assert all(not item["path_resolved"] for item in report["references"])
    for candidate in report["transform_candidates"]:
        pos = candidate["offset"]
        assert data[pos:pos + candidate["length"]] == _packed_position()
        assert candidate["last_three_scalars"] == [42.5, -1, 0]
        assert not candidate["instance_bound"]
    assert product.read_bytes() == data and list(tmp_path.iterdir()) == [product]


def test_no_directory_or_reference_access_even_for_path_like_names(tmp_path, monkeypatch):
    product = tmp_path / "frame.catproduct"
    product.write_bytes(_fixture(names=["../other.CATPart", "_InstanceName", "Frame A", "_Position",
                                        "Pin", "I_Pin.2", "Pin_1", "I_Pin.3", "IsRoot"]))
    opened = []
    original = Path.open

    def read_only(path, mode="r", *args, **kwargs):
        assert path == product and mode == "rb"
        opened.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_only)
    monkeypatch.setattr(Path, "iterdir", lambda *args: pytest.fail("directory scan"))
    monkeypatch.setattr(Path, "glob", lambda *args: pytest.fail("reference lookup"))
    report = catia_product.inspect_catia_product(product)
    assert opened == [product]
    assert [item["reference_name_candidate"] for item in report["instances"]] == [
        "../other.CATPart", "Pin", "Pin_1",
    ]
    assert report["transform_candidate_count"] == 0


def test_no_position_inference_from_view_records_or_corrupt_numbers(tmp_path):
    product = tmp_path / "x.CATProduct"
    data = _fixture(positions=(
        _packed_position(first=0xE9) + _packed_position(float("nan")) + _packed_position(prefix=0xE0)
        + _packed_position()[:-2]
    ), extra=_packed_position())
    product.write_bytes(data)
    report = catia_product.inspect_catia_product(product)
    assert report["transform_candidates"] == []
    assert report["instance_count"] == 3


def test_raw_position_offsets_stay_private_and_do_not_supply_missing_occurrences(tmp_path):
    product = tmp_path / "fixture.CATProduct"
    standard = _packed_position()
    alternate = b"\xe9\xf4\x07\x04" + standard[3:]
    data = _fixture(names=["Axis", "Axis.1", "_Position", "IsRoot"], positions=standard + alternate)
    product.write_bytes(data)
    report = catia_product.inspect_catia_product(product)
    assert report["transform_candidate_count"] == 2 and report["instance_count"] == 1
    assert report["resolved_transform_count"] == 0
    assert [x["record_prefix_hex"] for x in report["transform_candidates"]] == ["e8f407", "e9f40704"]
    for item in report["transform_candidates"]:
        offset = item["offset"]
        end = offset + item["length"]
        assert catia_product._position_values(data, offset, end) == (
            [1, 0, 0, 0, 1, 0, 0, 0, 1, 42.5, -1, 0], end,
        )
        assert "values" not in item and not item["instance_bound"]
        assert catia_product._position_values(data, offset, end - 1) is None
        assert catia_product._position_values(data, offset + 1, end) is None
        assert catia_product._position_values(data, offset, len(data) + 1) is None
        assert catia_product._position_values(data, -1, end) is None


def test_sized_object_fields_corroborate_names_but_do_not_bind_positions(tmp_path):
    product = tmp_path / "fixture.CATProduct"
    names = ["Hub", "_InstanceName", "Hub.1", "_Position", "PRDBAGREP", "3DIC",
             "ASMGEOMETRY", "Assembly_geom", "IsRoot"]
    base = 40  # First four entries are ASMPRODUCT, title, _PartNumber, _Reps.
    root = _object_record(40, b"\x08\0", base, base + 1, b"")
    attr = bytes(36) + bytes([base + 5]) + b"\x82\xe8\xc0\x12\x37" + bytes([base + 6, 0xFE])
    component = _object_record(39, b"\0\x08", base, base + 4, attr)
    pos = bytes([base + 7, 0x83]) + _packed_position()
    rep = _object_record(38, b"\0\0", base + 8, base + 9, pos)
    geom = _object_record(38, b"\0\0", base + 10, base + 11, pos)
    data = _fixture(names=names, positions=root + geom + rep + component)
    product.write_bytes(data)
    report = catia_product.inspect_catia_product(product)
    assert report["name_record_pair_count"] == 1
    evidence = report["instances"][0]["name_record_evidence"]
    assert data[evidence["reference_index_offset"]] == base + 4
    assert data[evidence["instance_index_offset"]] == base + 6
    assert [c["record_owner_type"] for c in report["transform_candidates"]] == ["ASMGEOMETRY", "PRDBAGREP"]
    assert not any(c["instance_bound"] for c in report["transform_candidates"])
    assert report["resolved_transform_count"] == 0
    for records in [root + root + component, component, root + component.replace(attr, attr[:-2] + b"\xff\xfe"),
                    root + component.replace(b"\x7c\x07", b"\x7c\x08")]:
        product.write_bytes(_fixture(names=names, positions=records))
        report = catia_product.inspect_catia_product(product)
        assert report["instance_count"] == 1
        assert report["name_record_pair_count"] == 0


def _linked_fixture(document, fault=None, *, second_position=None, single_unplaced=False):
    names = ["Plate", "_InstanceName", "Plate.1", "_Position", "PRDBAGREP", "3DIC",
             "PRDREP", "Shape 1", "_Connectors", "_BagRepsList", "Plate.2", "IsRoot"]
    objects = [_object_record(40, b"\x08\0", 40, 41, b"")]
    links = []

    def link(kind, parent, attrs, identity=None):
        raw = (b"\x14\0\xe5\x2e\0\0\0\x11\x03" + (identity or current_id) + b"\x07\0\0\0\x05\0\x09"
               + bytes([kind]) + bytes(20) + b"\x87" + parent)
        return _block(9, raw + _block(10, attrs + b"\xfe"))

    # Same part and two unrelated object numbers. Reverse both bag and link order.
    records = [(11, 88, 21, 46), (8, 13, 26, 54)]
    if single_unplaced:
        names.remove("Plate.2")
        records = records[:1]
    for idx, (owner, bag, shape, occurrence) in enumerate(records):
        current_id = b"X" * 16 if fault == "same_name_different_id" and idx else document
        key = b"\x80" + struct.pack("<I", 1000 + idx)
        ptr = b"\xd1\x58" if bag == 88 else bytes([0x81 + bag])
        attr = bytes(8) + bytes([52]) + key + bytes(22) + bytes([45, 0x82, 0xE8, 0xC0, 0x12, 0x37, occurrence, 0xFE])
        objects.append(_object_record(39, b"\0\x08", 40, 44, attr, owner))
        objects.append(_object_record(38, b"\0\x04", 50, 51, b"", shape))
        position = bytes([47, 0x83]) + _packed_position(x=50) if idx == 0 and not single_unplaced else b""
        if idx and second_position is not None:
            position = bytes([47, 0x83]) + _packed_position(x=second_position)
        reps = bytes([43]) + b"\x81\xe8\xe0\x1a\x37\xfe\xfe"
        objects.insert(1, _object_record(38, b"\0\0", 48, 49, position + reps, bag))
        if fault == "connector":
            key = b"\x80BAD!"
        bag_list = bytes([52, 0x82, 0x81, 0x8F]) + key + bytes([53, 0x82, 0x81]) + ptr + b"\x81"
        links.append(link(2, b"\x8c" if fault == "nested" and idx else b"\x83", bag_list))
        links.insert(0, link(3, bytes([0x81 + owner]), bytes([43, 0x82, 0x81, 0x81 + shape, 0x81])))
        if fault == "pointer":
            ptr = b"\xd1\xff"
        links.insert(1, link(4, ptr, b"", b"?" * 16 if fault == "identity" else current_id))
    if fault == "duplicate":
        links.append(links[0])
    if fault == "duplicate_occurrence":
        names[-2] = "Plate.1"
    table = _block(4, b"".join(objects) + b"\xde")
    relations = _block(8, b"".join(links))
    if fault == "truncated":
        relations = relations[:-1]
    if fault == "bad_size":
        relations = relations[:8] + bytes([255]) * 4 + relations[12:]
    if fault == "invalid_object_table":
        table = table[:-1] + b"\0"
    return _fixture(names=names, positions=table + relations)


def test_reference_and_position_links_for_repeated_instances_do_not_depend_on_order(tmp_path):
    path = tmp_path / "linked.CATProduct"
    document = bytes(range(16))
    data = _linked_fixture(document)
    path.write_bytes(data)
    report = catia_product.inspect_catia_product(path)
    assert report["reference_document_id_count"] == 2 and report["position_record_link_count"] == 1
    first, second = report["instances"]
    assert first["name"] == "Plate.1" and second["name"] == "Plate.2"
    assert first["reference_document_id"] == second["reference_document_id"] == document.hex()
    assert first["link_status"] == "position_record"
    assert first["position_offset"] == report["transform_candidates"][0]["offset"]
    assert report["transform_candidates"][0]["instance_bound"] is True
    assert first["link_evidence"]["bag_object_id"] == 88
    assert second["link_status"] == "no_position_attribute" and second["position_offset"] is None
    assert report["resolved_transform_count"] == 0 and report["assembly_ready"] is False
    for item in report["instances"]:
        offset = item["link_evidence"]["document_id_offset"]
        assert data[offset:offset + 16] == document
        assert not item["transform_resolved"]


@pytest.mark.parametrize("fault", [
    "connector", "pointer", "identity", "duplicate", "duplicate_occurrence",
    "nested", "same_name_different_id", "truncated", "bad_size", "invalid_object_table",
])
def test_inconsistent_object_links_do_not_assign_document_or_position(tmp_path, fault):
    path = tmp_path / "broken.CATProduct"
    path.write_bytes(_linked_fixture(bytes(range(16)), fault=fault))
    report = catia_product.inspect_catia_product(path)
    assert report["name_record_pair_count"] == 2 and report["transform_candidate_count"] == 1
    assert not report["transform_candidates"][0]["instance_bound"]
    assert report["reference_document_id_count"] == report["position_record_link_count"] == 0
    assert all(x["link_status"] == "unresolved" for x in report["instances"])


def test_part_document_id_is_specific_to_a_unique_product_container():
    document = bytes(range(16))
    record = b"\x34\x0bCATProdCont\x9f\x3b\x10" + document + b"\x9f\x36\x08"
    part = _fixture(kind=b"CATPart", extra=record)
    assert catia_product._part_document_id(part) == document.hex()
    for invalid in [part[:-1], _fixture(extra=record), _fixture(kind=b"CATPart", extra=record * 2),
                    _fixture(kind=b"CATPart", extra=record + b"\x34\x0aCATProduct\x9f"),
                    part.replace(document, bytes(16)), part.replace(b"CATProdCont", b"CATPartCont")]:
        assert catia_product._part_document_id(invalid) is None


def test_interleaved_connectors_keep_name_evidence_without_guessing_placements(tmp_path):
    product = tmp_path / "fixture.CATProduct"
    opaque = b"\x05Fake\x07Fake.1" + b"A" * 300
    extended = b"\0" + struct.pack("<I", len(opaque)) + opaque
    other_position = b"\xe9\xf4\x07\x04" + _packed_position()[3:]
    data = _fixture(
        names=["Plate", "_InstanceName", "Plate.1", "PRDREP", "Shape 1",
               "CONNECTOR", "ASMGEOMETRY", "Geom", "_Position", "CONNECTION", "Fix.1",
               "CONNECTORSFAMILY", "_Reference", "Bolt", "Bolt.1", extended,
               "Coincidence.2", "_ToProxies", "Spacer", "Spacer.1", extended, "Bolt.2",
               "Unknown", extended, "Unknown.1", "IsRoot", "Ignored", "Ignored.1"],
        positions=other_position + _packed_position() * 3,
    )
    product.write_bytes(data)
    report = catia_product.inspect_catia_product(product)
    assert report["unmatched_tokens"] == []
    references = {r["offset"]: r["name"] for r in report["references"]}
    assert list(references.values()) == ["Plate", "Bolt", "Spacer"]
    assert [i["name"] for i in report["instances"]] == ["Plate.1", "Bolt.1", "Spacer.1", "Bolt.2"]
    for item in report["instances"]:
        name = references[item["reference_name_offset"]]
        assert name == item["reference_name_candidate"] == item["name"].split(".")[0]
        assert data[item["reference_name_offset"]:].startswith(name.encode())
        assert data[item["offset"]:].startswith(item["name"].encode())
        assert not item["transform_resolved"]
    assert report["transform_candidate_count"] == report["instance_count"] == 4
    assert report["transform_candidates"][0]["length"] == len(other_position)
    assert all(not rec["instance_bound"] for rec in report["transform_candidates"])
    assert report["resolved_reference_count"] == report["resolved_transform_count"] == 0


@pytest.mark.parametrize("record", [b"\0", b"\0" * 5, b"\0\xff\xff\xff\xff", b"\0\x02\0\0\0A"])
def test_invalid_extended_dictionary_record_does_not_silently_truncate(tmp_path, record):
    product = tmp_path / "bad.CATProduct"
    product.write_bytes(_fixture(names=["Plate", "Plate.1", "CONNECTOR", record]))
    with pytest.raises(ValueError, match="CATProduct extended string"):
        catia_product.inspect_catia_product(product)


@pytest.mark.parametrize("data", [
    b"ASMPRODUCT" * 30, _fixture()[:-1], _fixture(kind=b"CATPart"),
    _fixture(extra=b"\x34\x07CATPart\x9f"),
    _fixture(extra=b"\x0bASMPRODUCT"),
    _fixture().replace(b"\x7c\x02", b"\x7c\xff"),
    _fixture().replace(b"\x06Frame", b"\xffFrame"),
])
def test_invalid_container_or_ambiguous_table(tmp_path, data):
    product = tmp_path / "bad.CATProduct"
    product.write_bytes(data)
    with pytest.raises(ValueError, match="CATProduct"):
        catia_product.inspect_catia_product(product)


def test_reject_wrong_extension_and_unbounded_input(tmp_path, monkeypatch):
    product = tmp_path / "part.CATPart"
    product.write_bytes(_fixture())
    with pytest.raises(ValueError, match="CATProduct"):
        catia_product.inspect_catia_product(product)
    product = product.rename(tmp_path / "x.CATProduct")
    monkeypatch.setattr(catia_product, "_MAX_BYTES", 64)
    with pytest.raises(ValueError, match="limit"):
        catia_product.inspect_catia_product(product)
