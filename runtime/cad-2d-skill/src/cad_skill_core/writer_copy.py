"""Remove the optional ezdxf writer fields from an ASCII DXF copy.

Do not serialize a loaded drawing for this job: that would update dates, and can
lose unrecognised groups. A change is a splice of complete, identified DXF tags.
"""
from __future__ import annotations

import re
from collections import Counter
from io import BytesIO
from pathlib import Path
from typing import Iterator, NamedTuple

from .dxf_metadata import _KEYS

_WRITERS = {key.encode("ascii") for key in _KEYS}


class _Tag(NamedTuple):
    code: int
    value: bytes
    start: int
    end: int


_Record = list[_Tag]
_Edit = tuple[int, int, bytes]


# Common model entities have one owner (330) and otherwise only group codes
# 1..299. Anything else, including any additional pointer or XDATA, needs the
# full record reader. Match pairs, not lines: a value may itself look like a tag.
_SIMPLE_ENTITY = re.compile(
    rb"  0\r?\n(?:LINE|LWPOLYLINE|CIRCLE|ARC|TEXT|MTEXT|HATCH)\r?\n"
    rb"  5\r?\n[0-9a-fA-F]{1,16}\r?\n330\r?\n([0-9a-fA-F]{1,16})\r?\n"
    rb"100\r?\nAcDbEntity\r?\n  8\r?\n[^\r\n]+\r?\n"
    rb"(?:(?: [1-9][0-9]|[12][0-9][0-9]|  [1-9])\r?\n[^\n]*\n)++"
)


def _handle_key(value: bytes) -> bytes:
    """Compare hexadecimal IDs by value without modifying the serialized tags."""
    key = value.strip().upper()
    if key.startswith(b"0") and not key.translate(None, b"0123456789ABCDEF"):
        return key.lstrip(b"0") or b"0"
    return key


def _scan_entity_owners(data: bytes, start: int) -> tuple[int, dict[bytes, int]] | None:
    """Count all owners in one contiguous ENTITIES section or fall back as a whole."""
    owners: dict[bytes, int] = {}
    pos = start
    while match := _SIMPLE_ENTITY.match(data, pos):
        owner = _handle_key(match[1])
        owners[owner] = owners.get(owner, 0) + 1
        pos = match.end()
    if pos == start or not data.startswith((b"  0\nENDSEC\n", b"  0\r\nENDSEC\r\n"), pos):
        return None
    return pos, owners


def _records(data: bytes, *, entity_pointers: Counter[bytes] | None = None) -> Iterator[_Record]:
    stream = BytesIO(data)
    record: _Record = []
    while True:
        pos = stream.tell()
        group = stream.readline()
        if not group:
            break
        if not group.strip() and not data[pos:].strip():
            break
        value = stream.readline()
        if not value or not group.strip().isdigit():
            raise ValueError("DXF 组码或值不完整，未生成交付副本")
        code = int(group)
        if code == 0 and record:
            yield record
            if (entity_pointers is not None and len(record) == 2
                    and record[0].code == 0 and record[0].value == b"SECTION"
                    and record[1].code == 2 and record[1].value == b"ENTITIES"):
                batch = _scan_entity_owners(data, pos)
                if batch is not None:
                    end, owners = batch
                    entity_pointers.update(owners)
                    stream.seek(end)
                    record = []
                    continue
            record = []
        record.append(_Tag(code, value.rstrip(b"\r\n"), pos, stream.tell()))
    if record:
        yield record


def _one(record: _Record, code: int) -> bytes:
    fields = [tag.value for tag in record if tag.code == code]
    if len(fields) > 1:
        raise ValueError("DXF 对象存在重复字段，无法安全处理写入标记")
    if not fields:
        return b""
    return _handle_key(fields[0]) if code in (5, 330) else fields[0].strip().upper()


def _entries(record: _Record) -> dict[bytes, tuple[_Tag, _Tag]]:
    entries = {}
    for i, tag in enumerate(record):
        if tag.code != 3:
            continue
        key = tag.value.upper()
        if key in entries or i + 1 >= len(record) or record[i + 1].code not in (350, 360):
            raise ValueError("DXF 字典键重复或引用不完整")
        entries[key] = tag, record[i + 1]
    return entries


def _replace_value(data: bytes, tag: _Tag, value: bytes) -> _Edit:
    start = data.index(b"\n", tag.start, tag.end) + 1
    return start, start + len(tag.value), value


def _remove_dictionary_fields(
    objects: dict[bytes, _Record], pointers: Counter[bytes], edits: list[_Edit], removed: list[str],
) -> None:
    for root_id, root in objects.items():
        if root[0].value.strip().upper() != b"DICTIONARY" or not any(
            t.code == 3 and t.value.upper() == b"EZDXF_META" for t in root
        ):
            continue
        if _one(root, 330) not in {b"0", b""}:
            continue
        name, link = _entries(root)[b"EZDXF_META"]
        handle = _handle_key(link.value)
        meta = objects.get(handle)
        if not meta or meta[0].value.strip().upper() != b"DICTIONARY" or _one(meta, 330) != root_id:
            raise ValueError("EZDXF_META 字典缺失或所有者不一致")
        fields = _entries(meta)
        keys = _WRITERS.intersection(fields)
        if not keys:
            continue
        members = []
        for key in sorted(keys):
            k, ref = fields[key]
            child = _handle_key(ref.value)
            prop = objects.get(child)
            if (not prop or prop[0].value.strip().upper() != b"DICTIONARYVAR"
                    or _one(prop, 330) != handle or pointers[child] != 1
                    or any(t.code not in (0, 1, 5, 100, 280, 330) for t in prop)
                    or sum(t.code == 1 for t in prop) != 1):
                raise ValueError(f"{key.decode()} 存在共享引用、扩展数据或所有者不一致")
            members.append((k.start, ref.end, b""))
            edits.append((prop[0].start, prop[-1].end, b""))
            removed.append(key.decode())
        # Only detach an empty, unshared, plain dictionary. Custom layout,
        # project and dimension metadata must remain available on the copy.
        if (len(fields) == len(keys) and pointers[handle] == 1 + len(keys)
                and all(t.code in (0, 3, 5, 100, 280, 281, 330, 350, 360) for t in meta)):
            edits.extend(((name.start, link.end, b""), (meta[0].start, meta[-1].end, b"")))
        else:
            edits.extend(members)


def _remove_model_fields(record: _Record, edits: list[_Edit], removed: list[str]) -> int:
    """The R12 model-space XDATA may survive an upgrade to a modern DXF."""
    if _one(record, 2) not in (b"$MODEL_SPACE", b"*MODEL_SPACE"):
        return 0
    apps = [i for i, t in enumerate(record) if t.code == 1001]
    dropped = 0
    for a, b in zip(apps, apps[1:] + [len(record)]):
        if record[a].value.upper() != b"EZDXF":
            continue
        tags = record[a + 1:b]
        if not any(t.value in _WRITERS for t in tags):
            continue
        if len(tags) % 2 or any(t.code != 1000 for t in tags):
            raise ValueError("模型空间的 EZDXF 扩展数据不成对，未生成交付副本")
        keys = [i for i in range(0, len(tags), 2) if tags[i].value in _WRITERS]
        if len(keys) * 2 == len(tags):
            edits.append((record[a].start, tags[-1].end, b""))
            dropped += 1
        else:
            edits.extend((tags[i].start, tags[i + 1].end, b"") for i in keys)
        removed.extend(tags[i].value.decode() for i in keys)
    return dropped


def _apply(raw: bytes, edits: list[_Edit]) -> bytes:
    if not edits:
        return raw
    output = bytearray()
    offset = 0
    for start, end, replacement in sorted(edits):
        if start < offset:
            raise ValueError("DXF 字段引用重叠，停止清理")
        output.extend(raw[offset:start])
        output.extend(replacement)
        offset = end
    output.extend(raw[offset:])
    return bytes(output)


def restore_dwg_color_input(raw: bytes, native: dict) -> bytes:
    """Preserve ambiguous C2 zero colors in the encoder's temporary input.

    LibreDWG 0.15 decodes both C1 and C2 as DXF index zero. The original DWG
    determines which values need 256 on re-encoding. Never guess from DXF alone.
    """
    c2 = {"rgb": "c2000000"}
    names = {b"$" + key.encode() for key in ("CECOLOR", "INTERFERECOLOR")
             if native["HEADER"].get(key) == c2}
    styles = {obj["handle"][-1]: [obj.get("fill_color"), *(line.get("color") for line in obj["lines"])]
              for obj in native["OBJECTS"] if obj.get("object") == "MLINESTYLE" and "lines" in obj}
    if not names and not any(c2 in values for values in styles.values()):
        return raw
    edits = []
    section = b""
    for record in _records(raw):
        kind = record[0].value.strip().upper()
        if kind == b"SECTION" and len(record) > 1:
            section = record[1].value.strip().upper()
            if section == b"HEADER":
                for name, val in zip(record, record[1:]):
                    if name.code == 9 and name.value in names and val.code == 62 and val.value.strip() == b"0":
                        edits.append(_replace_value(raw, val, b"256"))
        elif kind == b"ENDSEC":
            section = b""
        elif section == b"OBJECTS" and kind == b"MLINESTYLE":
            colors = styles.get(int(_one(record, 5), 16), [])
            if c2 not in colors:
                continue
            indices = [i for i, tag in enumerate(record) if tag.code == 62]
            if len(indices) != len(colors):
                raise ValueError("多线样式的颜色条目与 DWG 不一致")
            for i, color in zip(indices, colors):
                if color == c2 and record[i].value.strip() == b"0":
                    edits.append(_replace_value(raw, record[i], b"256"))
                    if i + 1 < len(record) and record[i + 1].code == 420 and record[i + 1].value.strip() == b"0":
                        edits.append((record[i + 1].start, record[i + 1].end, b""))
    return _apply(raw, edits)


def clean_dxf_bytes(raw: bytes) -> tuple[bytes, tuple[str, ...]]:
    """Return the cleaned bytes and exactly which standard fields were removed."""
    if raw.startswith(b"AutoCAD Binary DXF"):
        raise ValueError("请使用文本格式的 DXF 副本进行写入标记清理")
    if (b"BY_EZDXF" not in raw and b"ezdxf" not in raw and
            b"\nEZDXF\r\n" not in raw and b"\nEZDXF\n" not in raw):
        return raw, ()
    edits: list[_Edit] = []
    removed: list[str] = []
    objects: dict[bytes, _Record] = {}
    pointers: Counter[bytes] = Counter()
    section = b""
    app_table: _Record = []
    app: _Record = []
    xdata_uses = 0
    for record in _records(raw, entity_pointers=pointers):
        if record[0].code != 0:
            continue
        kind = record[0].value.strip().upper()
        if kind == b"SECTION":
            section = record[1].value.strip().upper() if len(record) > 1 and record[1].code == 2 else b""
            if section == b"HEADER":
                for name, val in zip(record, record[1:]):
                    if (name.code == 9 and name.value == b"$LASTSAVEDBY"
                            and val.code == 1 and val.value == b"ezdxf"):
                        edits.append(_replace_value(raw, val, b""))
                        removed.append("$LASTSAVEDBY")
            continue
        if kind == b"ENDSEC":
            section = b""
            continue
        for tag in record:
            if tag.code == 1001 and tag.value.upper() == b"EZDXF":
                xdata_uses += 1
            if 320 <= tag.code <= 369 or 390 <= tag.code <= 399 or tag.code in (480, 481, 1005):
                pointers[_handle_key(tag.value)] += 1
        if section == b"OBJECTS" and kind in (b"DICTIONARY", b"DICTIONARYVAR"):
            ident = _one(record, 5)
            if not ident or ident in objects:
                raise ValueError("DXF 字典句柄缺失或重复")
            objects[ident] = record
        if section == b"BLOCKS" and kind == b"BLOCK":
            xdata_uses -= _remove_model_fields(record, edits, removed)
        if section == b"TABLES" and kind in (b"TABLE", b"APPID"):
            if kind == b"TABLE" and _one(record, 2) == b"APPID":
                app_table = record
            if kind == b"APPID" and _one(record, 2) == b"EZDXF":
                app = record
    _remove_dictionary_fields(objects, pointers, edits, removed)
    if (app_table and app and not xdata_uses and not pointers[_one(app, 5)]
            and all(t.code in (0, 2, 5, 70, 100, 330) for t in app)):
        count = next((t for t in app_table if t.code == 70), None)
        if count and count.value.strip().isdigit() and int(count.value) > 0:
            edits.append(_replace_value(raw, count, str(int(count.value) - 1).encode()))
            edits.append((app[0].start, app[-1].end, b""))
            removed.append("APPID:EZDXF")
    return _apply(raw, edits), tuple(dict.fromkeys(removed))


def check_writer_fields(path: Path | bytes) -> None:
    """Check the raw readback before any repair or reserialization."""
    raw = path if isinstance(path, bytes) else path.read_bytes()
    _, found = clean_dxf_bytes(raw)
    if found:
        raise ValueError("交付图纸回读仍有自动写入字段：" + "、".join(found))
