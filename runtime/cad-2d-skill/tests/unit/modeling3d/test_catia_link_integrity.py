"""Synthetic CATProduct record damage must not create trusted instance links."""

import struct

import pytest

from cad_skill_core.modeling3d import catia_product as product
from tests.unit.modeling3d.test_catia_product import _block, _linked_fixture, _object_record


def _inspect(tmp_path, data, name="check"):
    path = tmp_path / f"{name}.CATProduct"
    path.write_bytes(data)
    return product.inspect_catia_product(path)


def _attributes(data, item):
    link = item["link_evidence"]["link_offsets"][0]
    return data.index(b"\x7c\x0a", link) + 6


@pytest.mark.parametrize(("index", "value"), [
    (1, 0x81), (1, 0x83), (1, 0xFF),  # empty, missing second item, invalid count
    (2, 0xFE), (3, 0xFE), (3, 0x83), (4, 0x81),  # terminator, invalid pointer, root, invalid key
    (9, 0xFE), (10, 0x83), (11, 0xFF), (12, 0xFE),  # invalid bag framing or pointer
])
def test_damaged_connector_list_keeps_only_unbound_positions(tmp_path, index, value):
    data = bytearray(_linked_fixture(bytes(range(16)), second_position=20))
    baseline = _inspect(tmp_path, data, "original")
    assert baseline["position_record_link_count"] == 2
    data[_attributes(data, baseline["instances"][0]) + index] = value
    report = _inspect(tmp_path, data)
    assert report["name_record_pair_count"] == report["transform_candidate_count"] == 2
    assert report["reference_document_id_count"] == report["position_record_link_count"] == 0
    assert not any(p["instance_bound"] for p in report["transform_candidates"])


@pytest.mark.parametrize("prefix", [0, 0x80, 0x81, 0xD1, 0xE8, 0xFE, 0xFF])
def test_bad_position_prefix_retains_independent_document_evidence(tmp_path, prefix):
    data = bytearray(_linked_fixture(bytes(range(16)), second_position=20))
    previous = _inspect(tmp_path, data, "original")
    offset = previous["instances"][0]["position_offset"]
    data[offset - 1] = prefix
    report = _inspect(tmp_path, data)
    assert report["transform_candidate_count"] == report["reference_document_id_count"] == 2
    assert report["position_record_link_count"] == 1
    assert report["instances"][0]["link_status"] == "document_only"
    assert report["instances"][0]["position_offset"] is None
    assert not next(p for p in report["transform_candidates"] if p["offset"] == offset)["instance_bound"]
    assert report["instances"][1]["position_offset"] == previous["instances"][1]["position_offset"]


@pytest.mark.parametrize("fault", ["kind", "slot", "zero_key", "duplicate_key"])
def test_conflicting_reference_metadata_disables_links(tmp_path, fault):
    data = bytearray(_linked_fixture(bytes(range(16))))
    a = _inspect(tmp_path, data, "original")["instances"][0]
    if fault == "kind":
        data[a["link_evidence"]["link_offsets"][0] + 39] = 1
    elif fault == "slot":
        for offset in a["link_evidence"]["link_offsets"]:
            data[offset + 59] += 1
    else:
        key = b"\x80" + struct.pack("<I", 1000)
        other = b"\x80" + struct.pack("<I", 1001)
        assert data.count(key) == 2 and data.count(other) == 2
        data = data.replace(key, other if fault == "duplicate_key" else b"\x80" + bytes(4))
    report = _inspect(tmp_path, data)
    assert report["position_record_link_count"] == report["reference_document_id_count"] == 0


def _with_connector_objects():
    """Give each connector an explicit object whose header repeats its key."""
    data = _linked_fixture(bytes(range(16)))
    start = data.index(b"\x7c\x04")
    links = data.index(b"\x7c\x08")
    table = data.index(b"\x7c\x02")
    end = table + struct.unpack_from("<I", data, table + 2)[0]
    objects = bytearray(data[start + 6:links - 1])
    relations = bytearray(data[links:table])
    for index in (0, 1):
        key = b"\x80" + struct.pack("<I", 1000 + index)
        number = 14 + index
        relations[relations.index(key) - 1] = 0x81 + number
        record = bytearray(_object_record(39, b"\x00\x08", 55, 55, b"", number=number))
        record[7 + 22:7 + 27] = key
        objects.extend(record)
    words = data[table + 6:end].replace(b"\x07IsRoot", b"\x0aCONNECTOR\x07IsRoot")
    payload = _block(4, objects + b"\xde") + relations + _block(2, words) + data[end:-12]
    return bytearray(data[:8] + struct.pack(">II", len(payload) + 16, 12) + payload + data[-12:])


@pytest.mark.parametrize("fault", ["wrong_object", "wrong_key", "unknown_object"])
def test_explicit_connector_pointer_and_record_key_must_agree(tmp_path, fault):
    data = _with_connector_objects()
    before = _inspect(tmp_path, data, "original")
    assert before["reference_document_id_count"] == 2 and before["position_record_link_count"] == 1
    attr = _attributes(data, before["instances"][0])
    if fault == "wrong_key":
        key = b"\x80" + struct.pack("<I", 1000)
        data[data.index(key, data.index(key) + 5) + 1] ^= 1
    else:
        data[attr + 3] = 0x90 if fault == "wrong_object" else 0xAA
    report = _inspect(tmp_path, data)
    assert report["reference_document_id_count"] == report["position_record_link_count"] == 0
    assert report["transform_candidate_count"] == 1


def test_two_connectors_require_distinct_keys_pointers_and_exact_framing():
    codes = {"_Connectors": 52, "_BagRepsList": 53}
    first, second = b"\x80abcd", b"\x80efgh"
    prefix = b"\x34\x83\x81\x8f" + first
    suffix = b"\x35\x82\x81\xd1\x58\x81\xfe"
    assert product._connector_list(prefix + b"\xd1\x50" + second + suffix, codes) == (
        [(14, first), (80, second)], 88,
    )
    for invalid in [b"\x8f" + second, b"\xd1\x50" + first, b"\xd1\x4f" + second,
                    b"\xd1\x50" + second + b"\0", b"\xd1\x50" + second[:-1]]:
        assert product._connector_list(prefix + invalid + suffix, codes) is None


def test_position_prefix_accepts_only_supported_widths_and_ranges():
    for value in (b"\x83", b"\xc6", b"\xd1\x50", b"\xd5\x00", b"\xda\x1e"):
        assert product._position_prefix(value)
    for value in (b"", b"\xd1\x4f", b"\xdb\x01", b"\x83\xfe", b"\xda\x1e\0"):
        assert not product._position_prefix(value)
