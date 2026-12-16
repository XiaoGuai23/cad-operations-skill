"""Read-only evidence from a bounded subset of native CATIA V5 product files.

This is a physical-record preflight, not a general CFV2 stream decoder. In
particular the product dictionary is a string pool, not an ordered BOM.
No filesystem path from that pool is ever interpreted or opened.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import stat
import struct
from typing import Any, NamedTuple


_MAX_BYTES = 64 * 1024 * 1024
_MAX_RECORDS = 8192
_TABLE = b"\x0bASMPRODUCT"
_POSITION = re.compile(b"(?:\xe8\xf4\x07|\xe9\xf4\x07\x04)\x37\x8d\x81")
_NUMBERED = re.compile(r"(?:I_)?(.+)\.([0-9]+)")
_OBJECT = re.compile(rb"\x7c\x05....\x00\x7c\x06", re.DOTALL)
_PRODUCT_ID = b"\x34\x0bCATProdCont\x9f\x3b\x10"
_PART_TAG = b"\x34\x07CATPart\x9f"
_PRODUCT_TAG = b"\x34\x0aCATProduct\x9f"


def _part_document_id(data: bytes) -> str | None:
    """Read only the CATProdCont identifier, not IDs of other CATPart containers."""
    if not data.startswith(b"V5_CFV2\0") or len(data) < 24:
        return None
    stop, size = struct.unpack_from(">II", data, 8)
    if (stop + size != len(data) or size < 12 or not data.endswith(b"CB__END\0")
            or int.from_bytes(data[-12:-8], "big") != size
            or data.find(_PART_TAG, 16, stop) < 0 or data.find(_PRODUCT_TAG, 16, stop) >= 0):
        return None
    start = data.find(_PRODUCT_ID, 16, stop)
    if start < 0 or data.find(_PRODUCT_ID, start + 1, stop) >= 0:
        return None
    start += len(_PRODUCT_ID)
    if start + 19 > stop or data[start + 16:start + 19] != b"\x9f\x36\x08":
        return None
    value = data[start:start + 16]
    return value.hex() if any(value) else None


def _read_snapshot(path: Path) -> bytes:
    if path.suffix.casefold() != ".catproduct":
        raise ValueError("Expected a .CATProduct file")
    if not path.is_file():
        raise ValueError("CATProduct input must be a readable regular file")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 24 <= info.st_size <= _MAX_BYTES:
            raise ValueError("CATProduct size is invalid or exceeds the 64 MiB preflight limit")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError("CATProduct changed size while being read")
    if not data.startswith(b"V5_CFV2\0"):
        raise ValueError("Expected a native V5_CFV2 CATProduct container")
    directory, size = struct.unpack_from(">II", data, 8)
    if (directory < 16 or directory + size != len(data) or size < 12
            or not data.endswith(b"CB__END\0") or int.from_bytes(data[-12:-8], "big") != size):
        raise ValueError("Unsupported or truncated CATProduct directory")
    if data.find(_PRODUCT_TAG, 16, directory) < 0:
        raise ValueError("Missing native CATProduct document type record")
    if data.find(_PART_TAG, 16, directory) >= 0:
        raise ValueError("Conflicting CATPart and CATProduct document type records")
    return data


def _product_strings(data: bytes) -> list[tuple[str, int, int]]:
    """Accept one contiguous length-prefixed dictionary within a sized record."""
    limit = int.from_bytes(data[8:12], "big")
    start = data.find(_TABLE, 16, limit)
    if start < 0 or data.find(_TABLE, start + 1, limit) >= 0:
        raise ValueError("Expected one unambiguous CATProduct ASMPRODUCT table")
    record = data.rfind(b"\x7c\x02", max(16, start - 4096), start)
    if record < 0 or record + 6 > start:
        raise ValueError("Unsupported CATProduct dictionary framing")
    end = record + struct.unpack_from("<I", data, record + 2)[0]
    if end > limit or end <= start:
        raise ValueError("Invalid CATProduct dictionary bounds")
    words = []
    offset = start
    while offset < end:
        if len(words) >= _MAX_RECORDS:
            raise ValueError("CATProduct name table exceeds the preflight record limit")
        if data[offset] == 0:
            # Connector descriptions can use a separate 32-bit payload length.
            # Skip them as opaque bytes, preserving the gap between name tokens.
            if offset + 5 > end:
                raise ValueError("Truncated CATProduct extended string header")
            size = struct.unpack_from("<I", data, offset + 1)[0]
            if not size or offset + 5 + size > end:
                raise ValueError("Invalid CATProduct extended string length")
            words.append(("", offset + 5, size))
            offset += 5 + size
            continue
        stop = offset + data[offset]
        if stop > end:
            raise ValueError("Truncated CATProduct string record")
        raw = data[offset + 1:stop]
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        try:
            value = raw.decode(encoding)
        except UnicodeError:
            value = ""
        # Unknown encodings must not create aliases or spurious names.
        words.append((value if value.isprintable() else "", offset + 1, len(raw)))
        offset = stop
    names = [item[0] for item in words]
    if len(names) < 3 or not names[1] or "_Reps" not in names or "_PartNumber" not in names:
        raise ValueError("Unsupported CATProduct assembly dictionary or unreadable product name")
    return words


def _span(word: tuple[str, int, int]) -> dict[str, Any]:
    name, offset, length = word
    return {"name": name, "offset": offset, "length": length}


def _names(words: list[tuple[str, int, int]]) -> tuple[list[dict], list[dict], list[dict]]:
    """Report name-pattern evidence separately from unresolved dictionary tokens."""
    vocabulary = [item[0] for item in words]
    start = vocabulary.index("_Reps") + 1
    end = next((i for i in range(start, len(words)) if vocabulary[i] == "IsRoot"), len(words))
    instances: list[dict] = []
    references: dict[str, dict] = {}
    unmatched: dict[str, tuple[str, int, int]] = {}
    mixed = False
    for i in range(start, end):
        word = words[i]
        text = word[0]
        if text in {"CONNECTOR", "CONNECTION", "CONNECTORSFAMILY", "ASMGEOMETRY"}:
            mixed = True
            continue
        if not text or text.startswith("_") or text in {"PRDREP", "Shape 1"}:
            continue
        numbered = _NUMBERED.fullmatch(text)
        marker = i > start and vocabulary[i - 1] == "_InstanceName"
        if not marker and not numbered:
            # After the first connector, names and constraint labels alternate.
            # Only admit a new definition next to a matching occurrence or marker.
            if mixed:
                following = vocabulary[i + 1] if i + 1 < end else ""
                child = _NUMBERED.fullmatch(following)
                if following != "_InstanceName" and not (child and child.group(1) == text):
                    continue
            unmatched[text] = word
            continue
        definition = None
        if marker and i >= start + 2 and vocabulary[i - 2] in unmatched:
            definition = vocabulary[i - 2]
        elif numbered:
            stem = numbered.group(1)
            previous = words[i - 1][0]
            # Some V5 exports give a variant definition a numbered suffix
            # while retaining the same base stem for both occurrence names.
            if (text.startswith("I_") and previous in unmatched
                    and re.fullmatch(re.escape(stem) + r"_[0-9]+", previous)):
                definition = previous
            elif stem in unmatched or stem in references:
                definition = stem
        if definition in unmatched:
            references[definition] = {**_span(unmatched.pop(definition)), "path_resolved": False}
        if marker or definition:
            instances.append({
                **_span(word), "evidence": "instance_name_marker" if marker else "numbered_name",
                "reference_name_candidate": definition, "transform_resolved": False,
                "reference_name_offset": references[definition]["offset"] if definition else None,
                "reference_document_id": None, "position_offset": None, "link_status": "unresolved",
            })
        elif not mixed:
            unmatched[text] = word
    return instances, list(references.values()), [_span(word) for word in unmatched.values()]


def _position_values(data: bytes, offset: int, stop: int) -> tuple[list[float], int] | None:
    """Read raw scalars and the exclusive end offset. No frame or binding is assumed."""
    if not 0 <= offset < stop <= len(data):
        return None
    match = _POSITION.match(data, offset, stop)
    if not match:
        return None
    cursor = match.end()
    values = []
    for _ in range(12):
        if cursor >= stop:
            return None
        tag = data[cursor]
        cursor += 1
        if tag == 0xE6 and cursor + 8 <= stop:
            value = struct.unpack_from("<d", data, cursor)[0]
            cursor += 8
        elif 0xE7 <= tag <= 0xE9:
            value = float(0xE8 - tag)
        else:
            return None
        if not math.isfinite(value) or abs(value) > 1e12:
            return None
        values.append(value)
    if cursor >= stop or data[cursor] != 0xFE:
        return None
    return values, cursor + 1


def _position_record(data: bytes, offset: int, stop: int) -> dict[str, Any] | None:
    """Look for twelve packed numbers, rejecting non-rigid or malformed records."""
    raw = _position_values(data, offset, stop)
    if raw is None:
        return None
    values, end = raw
    a, b, c, d, e, f, g, h, i = values[:9]
    det = a * (e*i - f*h) - b * (d*i - f*g) + c * (d*h - e*g)
    residual = max(
        abs(det - 1), abs(a*a + b*b + c*c - 1), abs(d*d + e*e + f*f - 1),
        abs(g*g + h*h + i*i - 1), abs(a*d + b*e + c*f),
        abs(a*g + b*h + c*i), abs(d*g + e*h + f*i),
    )
    if residual > 1e-7:
        return None
    # Do not expose an executable placement. Units, axis convention, parent
    # frame and occurrence binding cannot be established by this record alone.
    return {"offset": offset, "length": end - offset, "rigid_residual": residual,
            "record_prefix_hex": data[offset:offset + (4 if data[offset] == 0xE9 else 3)].hex(),
            "last_three_scalars": values[9:], "instance_bound": False}


class _Object(NamedTuple):
    header: int
    begin: int
    end: int
    flags: bytes
    kind: int
    label: int


class _Link(NamedTuple):
    offset: int
    document: bytes
    slot: int
    parent: int
    attrs: bytes


def _index(raw: bytes) -> int | None:
    if len(raw) == 1 and 0x81 <= raw[0] <= 0xD0:
        return raw[0] - 0x81
    if len(raw) == 2 and raw[0] == 0xD1 and raw[1] >= 0x50:
        return raw[1]
    return None


def _position_prefix(raw: bytes) -> bool:
    """Accept only the short and extended attribute prefixes seen in PRDBAGREP."""
    return ((len(raw) == 1 and 0x82 <= raw[0] <= 0xD0)
            or (len(raw) == 2 and 0xD1 <= raw[0] <= 0xDA
                and (raw[0] != 0xD1 or raw[1] >= 0x50)))


def _connector_list(attr: bytes, codes: dict[str, int]) -> tuple[list[tuple[int, bytes]], int] | None:
    """Consume the declared connector list before reading its single bag pointer."""
    if (len(attr) < 15 or attr[0] != codes["_Connectors"] or attr[2] != 0x81
            or attr[-2:] != b"\x81\xfe"):
        return None
    count = _index(attr[1:2])
    if not count:
        return None
    cursor = 3
    entries = []
    pointers = set()
    keys = set()
    for _ in range(count):
        if cursor >= len(attr):
            return None
        end = cursor + (2 if attr[cursor] == 0xD1 else 1)
        pointer = _index(attr[cursor:end])
        key = attr[end:end + 5]
        if (pointer is None or pointer <= 2 or pointer in pointers
                or len(key) != 5 or key[0] != 0x80 or not any(key[1:]) or key in keys):
            return None
        entries.append((pointer, key))
        pointers.add(pointer)
        keys.add(key)
        cursor = end + 5
    if attr[cursor:cursor + 3] != bytes([codes["_BagRepsList"], 0x82, 0x81]):
        return None
    bag = _index(attr[cursor + 3:-2])
    return (entries, bag) if bag is not None else None


def _external_links(data: bytes, stop: int, headers: set[int]) -> list[_Link]:
    """Read a single 7c08 table of bounded 7c09 records with 7c0a attributes."""
    start = data.find(b"\x7c\x08", 16, stop)
    if start < 0 or start + 6 > stop or data.find(b"\x7c\x08", start + 2, stop) >= 0:
        return []
    # Verify the preceding object table is contiguous and that the headers
    # indexed above were encountered at actual object boundaries.
    table = data.rfind(b"\x7c\x04", 16, start)
    if table < 0 or table + 6 > start or table + struct.unpack_from("<I", data, table + 2)[0] != start:
        return []
    pos = table + 6
    for _ in range(_MAX_RECORDS):
        if pos + 1 == start and data[pos] == 0xDE:
            break
        if pos + 7 > start or data[pos:pos + 2] != b"\x7c\x05":
            return []
        size = struct.unpack_from("<I", data, pos + 2)[0]
        if size <= 7 or pos + size >= start:
            return []
        headers.discard(pos + 7)
        pos += size
    else:
        return []
    if headers:
        return []
    end = start + struct.unpack_from("<I", data, start + 2)[0]
    if end > stop:
        return []
    pos = start + 6
    links = []
    for _ in range(_MAX_RECORDS):
        if pos == end:
            return links
        if pos + 6 > end or data[pos:pos + 2] != b"\x7c\x09":
            return []
        next_pos = pos + struct.unpack_from("<I", data, pos + 2)[0]
        if not pos + 6 < next_pos <= end:
            return []
        if data[pos + 6:pos + 9] == b"\x14\x00\xe5":
            if (next_pos < pos + 68 or next_pos > pos + 2048
                    or data[pos + 9:pos + 15] != b"\x2e\0\0\0\x11\x03"
                    or data[pos + 31:pos + 38] != b"\x07\0\0\0\x05\0\x09"):
                return []
            attrs = data.find(b"\x7c\x0a", pos + 61, pos + 64)
            if (attrs < 0 or attrs + 6 >= next_pos
                    or attrs + struct.unpack_from("<I", data, attrs + 2)[0] != next_pos):
                return []
            parent = _index(data[pos + 60:attrs])
            document = data[pos + 15:pos + 31]
            if (not any(document) or parent is None or struct.unpack_from("<I", data, pos + 38)[0] not in (2, 3, 4)
                    or not 0x82 <= data[pos + 59] <= 0xD0):
                return []
            links.append(_Link(pos, document, data[pos + 59], parent, data[attrs + 6:next_pos]))
        pos = next_pos
    return []


def _link_instances(data: bytes, stop: int, objects: list[_Object], codes: dict[str, int],
                    instances: list[dict], positions: dict[int, dict]) -> None:
    """Join by connector, object pointers and container ID, never by object order."""
    required = {"ASMPRODUCT", "_Connectors", "_BagRepsList", "PRDBAGREP", "3DIC",
                "_Reps", "PRDREP", "Shape 1", "_Position"}
    if not required <= codes.keys():
        return
    numbers = {obj.header: struct.unpack_from("<I", data, obj.header + 11)[0] for obj in objects}
    by_id = {numbers[obj.header]: obj for obj in objects}
    if len(by_id) != len(objects) or any(idx <= 2 for idx in by_id):
        return
    by_header = {item["name_record_evidence"]["header_offset"]: item
                 for item in instances if "name_record_evidence" in item}
    if (not instances or len(by_header) != len(instances)
            or len({item["name"].casefold() for item in instances}) != len(instances)
            or sum(obj.kind == codes["ASMPRODUCT"] for obj in objects) != len(instances)):
        return
    connectors: dict[bytes, int] = {}
    for obj in objects:
        if obj.header not in by_header or data[obj.begin + 8] != codes["_Connectors"]:
            continue
        key = data[obj.begin + 9:obj.begin + 14]
        if key[0] != 0x80 or key in connectors:
            return
        connectors[key] = numbers[obj.header]
    bags: dict[int, tuple[int, _Link]] = {}
    shapes: dict[int, tuple[int, _Link]] = {}
    parents: dict[int, _Link] = {}
    used_keys: set[bytes] = set()
    slots: dict[int, bytes] = {}
    document_slots: dict[bytes, int] = {}
    for link in _external_links(data, stop, set(numbers)):
        if (slots.setdefault(link.slot, link.document) != link.document
                or document_slots.setdefault(link.document, link.slot) != link.slot):
            return
        kind = data[link.offset + 38]
        attr = link.attrs
        if kind == 2:
            # The last connector key in _Connectors must reproduce the
            # instance's own key, including when several instances share a part.
            parsed = _connector_list(attr, codes)
            if parsed is None or link.parent != 2:
                return
            entries, bag = parsed
            for pointer, key in entries:
                if key in used_keys:
                    return
                used_keys.add(key)
                # In dictionaries with explicit connector objects both the
                # object number and the key must identify the very same record.
                target = by_id.get(pointer)
                if "CONNECTOR" in codes or target is not None:
                    if (target is None or target.kind != codes.get("CONNECTOR")
                            or data[target.header + 22:target.header + 27] != key):
                        return
            owner = connectors.get(entries[-1][1])
            if owner is None or owner in bags or any(key in connectors for _, key in entries[:-1]):
                return
            bags[owner] = (bag, link)
        elif kind == 3:
            shape = _index(attr[3:-2])
            if (attr[:3] != bytes([codes["_Reps"], 0x82, 0x81]) or attr[-2:] != b"\x81\xfe"
                    or shape is None or link.parent in shapes):
                return
            shapes[link.parent] = (shape, link)
        elif kind == 4:
            if attr != b"\xfe" or link.parent in parents:
                return
            parents[link.parent] = link
    if (len(bags) != len(instances) or bags.keys() != shapes.keys() or len(bags) != len(parents)
            or {x[0] for x in bags.values()} != parents.keys()
            or len({x[0] for x in shapes.values()}) != len(shapes)):
        return
    verified = []
    documents: dict[str, bytes] = {}
    for owner, (bag_id, first) in bags.items():
        shape_id, second = shapes[owner]
        third = parents[bag_id]
        if not (first.document == second.document == third.document and first.slot == second.slot == third.slot):
            return
        bag = by_id.get(bag_id)
        shape = by_id.get(shape_id)
        if (not bag or not shape or bag.kind != codes["PRDBAGREP"] or bag.label != codes["3DIC"]
                or shape.kind != codes["PRDREP"] or shape.label != codes["Shape 1"]):
            return
        item = by_header[by_id[owner].header]
        label = item["reference_name_candidate"].casefold()
        if documents.setdefault(label, first.document) != first.document:
            return
        verified.append((item, owner, bag_id, shape_id, bag, shape, first, second, third))
    for item, owner, bag_id, shape_id, bag, shape, first, second, third in verified:
        item["reference_document_id"] = first.document.hex()
        item["link_evidence"] = {
            "instance_object_id": owner, "bag_object_id": bag_id, "shape_object_id": shape_id,
            "bag_header_offset": bag.header, "shape_header_offset": shape.header,
            "link_offsets": [first.offset, second.offset, third.offset],
            "document_id_offset": first.offset + 15,
        }
        item["link_status"] = "document_only"
        reps = bytes([codes["_Reps"]]) + b"\x81\xe8\xe0\x1a\x37\xfe\xfe\xfe"
        if data[bag.begin:bag.end] == reps:
            item["link_status"] = "no_position_attribute"
        elif data[bag.begin] == codes["_Position"]:
            for pos in (bag.begin + 2, bag.begin + 3):
                candidate = positions.get(pos)
                if (candidate and candidate.get("owner_header_offset") == bag.header
                        and candidate["record_prefix_hex"] == "e8f407"
                        and data[pos + candidate["length"]:bag.end] == reps):
                    item["position_offset"] = pos
                    item["link_status"] = "position_record"
                    candidate["instance_bound"] = True
                    break


def _record_evidence(data: bytes, words: list[tuple[str, int, int]],
                     instances: list[dict], candidates: list[dict]) -> None:
    """Corroborate dictionary pairs and position owners independently in sized records."""
    stop = words[0][1] - 1
    objects = []
    roots = []
    for count, match in enumerate(_OBJECT.finditer(data, 16, stop), 1):
        if count > _MAX_RECORDS:
            return
        start = match.start()
        header = start + 7
        if header + 40 > stop:
            continue
        size = struct.unpack_from("<I", data, header + 2)[0]
        attrs = header + size
        if size not in (38, 39, 40) or attrs + 6 > stop or data[attrs:attrs + 2] != b"\x7c\x07":
            continue
        end = attrs + struct.unpack_from("<I", data, attrs + 2)[0]
        outer = start + struct.unpack_from("<I", data, start + 2)[0]
        if (not attrs + 6 < end <= attrs + 512 or outer > stop or outer - end not in (6, 18)
                or data[end - 1] != 0xFE or data[header + 10] != 0xEA):
            continue
        flags = data[header + 6:header + 8]
        kind, label = data[header + 8:header + 10]
        if (size == 40 and flags == b"\x08\x00" and label == kind + 1
                and struct.unpack_from("<I", data, header + 11)[0] == 2):
            roots.append(kind)
        elif size in (38, 39) and outer - end == 6:
            objects.append(_Object(header, attrs + 6, end, flags, kind, label))
    # Only the single-byte dictionary index layout is supported here.
    if len(roots) != 1 or roots[0] + len(words) > 256:
        return
    dictionary = dict(enumerate(words, roots[0]))
    codes = {w[0]: code for code, w in dictionary.items()}
    pairs = {(item["reference_name_offset"], item["offset"]): item for item in instances}
    positions = {item["offset"]: item for item in candidates}
    for header, begin, end, flags, kind, label in objects:
        if kind not in dictionary or label not in dictionary:
            continue
        owner = dictionary[kind][0]
        if owner == "ASMPRODUCT" and flags == b"\x00\x08":
            # _InstanceName is a string-index attribute on the very same
            # object whose header names the reference. Never join by ordering.
            field = begin + 36
            if (field + 8 > end or data[field] != codes.get("_InstanceName")
                    or data[field + 1:field + 6] != b"\x82\xe8\xc0\x12\x37"
                    or data[field + 7] != 0xFE or data[field + 6] not in dictionary):
                continue
            pair = (dictionary[label][1], dictionary[data[field + 6]][1])
            if pair in pairs:
                pairs[pair]["name_record_evidence"] = {
                    "object_type": owner, "header_offset": header,
                    "reference_index_offset": header + 9, "instance_index_offset": field + 6,
                    "dictionary_base": roots[0],
                }
        elif owner in {"PRDBAGREP", "ASMGEOMETRY"} and flags == b"\x00\x00":
            for pos in _POSITION.finditer(data, begin, end):
                item = positions.get(pos.start())
                if not item or pos.start() + item["length"] > end:
                    continue
                if not any(p >= begin and data[p] == codes.get("_Position")
                           for p in (pos.start() - 2, pos.start() - 3)):
                    continue
                if owner == "PRDBAGREP" and (
                        data[begin] != codes.get("_Position") or not _position_prefix(data[begin + 1:pos.start()])):
                    continue
                item["record_owner_type"] = owner
                item["owner_header_offset"] = header
    _link_instances(data, stop, objects, codes, instances, positions)


def inspect_catia_product(path: Path) -> dict[str, Any]:
    """Inspect just the named file. All offsets are zero-based physical byte offsets."""
    data = _read_snapshot(Path(path))
    words = _product_strings(data)
    instances, references, unmatched = _names(words)
    candidates = []
    stop = words[0][1] - 1
    position = next((_span(w) for w in words if w[0] == "_Position"), None)
    if position:
        for count, match in enumerate(_POSITION.finditer(data, 0, stop), 1):
            if count > _MAX_RECORDS:
                raise ValueError("CATProduct position records exceed the preflight limit")
            candidate = _position_record(data, match.start(), stop)
            if candidate:
                candidates.append(candidate)
    _record_evidence(data, words, instances, candidates)
    return {
        "schema": "catia-product-preflight/v1", "status": "partial", "assembly_ready": False,
        "review_required": True,
        "source_sha256": hashlib.sha256(data).hexdigest(), "source_bytes": len(data),
        "assembly_name": words[1][0], "assembly_name_evidence": _span(words[1]),
        "instance_count": len(instances), "instances": instances,
        "name_record_pair_count": sum("name_record_evidence" in item for item in instances),
        "reference_document_id_count": sum(item["reference_document_id"] is not None for item in instances),
        "position_record_link_count": sum(item["position_offset"] is not None for item in instances),
        "reference_count": len(references), "references": references,
        "unmatched_tokens": unmatched, "position_marker": position,
        "transform_candidate_count": len(candidates), "transform_candidates": candidates,
        "resolved_transform_count": 0, "resolved_reference_count": 0,
        "limitations": [
            "Name counts reflect recognized dictionary entries, not a complete assembly tree or BOM.",
            "Container IDs are internal reference evidence. No external paths embedded in the product were followed.",
            "Position records may include non-instance frames. Neither count nor order identifies an occurrence.",
            "Record links do not establish matrix convention, units or revision. No assembly geometry was placed.",
        ],
    }
