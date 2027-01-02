"""Decode simple UTF-8 modelspace sheets for private delivery copies.

Only exact, self-contained group layouts are eligible. ezdxf loads the header,
tables, blocks and objects. Unknown attributes, references, ownership
or section layouts cause a full parse of the original bytes. Source and
LibreDWG readback records are parsed independently, with distinct profiles.
General DXF reads and edits use the regular reader.
"""
from __future__ import annotations

import math
import pickle
import re

import numpy as np
from ezdxf.document import Drawing
from ezdxf.entities import Arc, Circle, DXFGraphic, Hatch, Line, LWPolyline, MText, Text, factory
from ezdxf.entities.pattern import Pattern, PatternLine
from ezdxf.lldxf.const import DXFError
from ezdxf.math import Vec3

from cad_skill_core.dxf_safety import parse_dxf_bytes

_HEADER = "  0\nSECTION\n  2\nHEADER\n  9\n$ACADVER\n  1\n"
_READBACK_HEADER = "999\nLibreDWG 0.15\n" + _HEADER
_ENTITIES = "  0\nSECTION\n  2\nENTITIES\n"
_END = "  0\nENDSEC\n"
_HANDLE = re.compile("[1-9A-F][0-9A-F]{0,15}").fullmatch
# Record values retain the type, handle, owner, AcDbEntity marker and layer.
# The per-type code lists below begin after those five values.
_PREAMBLE = ["  5", "330", "100", "  8"]
_LINE = ["100", " 10", " 20", " 30", " 11", " 21", " 31"]
_CIRCLE = ["100", " 10", " 20", " 30", " 40"]
_ARC = _CIRCLE + ["100", " 50", " 51"]
_TEXT = _CIRCLE + ["  1", "100"]
_MTEXT = _CIRCLE + [" 71", "  1"]
_RB_TEXT = _CIRCLE + ["  1", "  7", " 11", " 21", " 31", "100"]
_RB_MTEXT = [
    "100", " 10", " 20", " 30", "210", "220", "230", " 11", " 21", " 31",
    " 40", " 41", " 46", " 71", " 72", "  1", "  7", " 73", " 44",
]
_HATCH = [
    " 62", "100", " 10", " 20", " 30", "210", "220", "230", "  2", " 70", " 71",
    " 91", " 92", " 72", " 73", " 93",
]
_FILL = [" 97", " 75", " 76"]
_PATTERN = [" 52", " 41", " 77", " 78", " 53", " 43", " 44", " 45", " 46", " 79"]


def _point(v: list[str], i: int) -> Vec3:
    x, y, z = float(v[i]), float(v[i + 1]), float(v[i + 2])
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        raise ValueError
    return Vec3(x, y, z)


def _polyline(codes: list[str], values: list[str]) -> LWPolyline | None:
    if codes[:3] != ["100", " 90", " 70"] or values[5] != "AcDbPolyline" or values[7] not in ("0", "1"):
        return None
    vertices = []
    i = 8
    while i < len(values):
        if codes[i - 5 : i - 3] != [" 10", " 20"]:
            return None
        x, y = float(values[i]), float(values[i + 1])
        i += 2
        bulge = 0.0
        if i < len(values) and codes[i - 5] == " 42":
            bulge = float(values[i])
            i += 1
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(bulge)):
            return None
        vertices.append((x, y, 0.0, 0.0, bulge))
    if len(vertices) < 2 or len(vertices) != int(values[6]):
        return None
    entity = LWPolyline()
    entity.dxf.__dict__["flags"] = int(values[7])
    entity.lwpoints.values = np.asarray(vertices, dtype=np.float64)
    return entity


def _hatch(codes: list[str], v: list[str]) -> Hatch | None:
    """A single closed external polyline, no islands, associativity or seed points."""
    # 71, 91, 92, 72, 73: non-associative, one path, external polyline,
    # no bulges, closed. Linked geometry always uses the full reader.
    if (
        codes[:16] != _HATCH or v[6] != "AcDbHatch"
        or v[15:20] != ["0", "1", "3", "0", "1"]
        or not v[13] or v[14] not in ("0", "1") or not 1 <= int(v[5]) <= 255
        or _point(v, 10) != Vec3(0, 0, 1)
    ):
        return None
    size = int(v[20])
    solid = int(v[14])
    tail = 21 + 2 * size
    if not 3 <= size <= 4096 or codes[16:tail - 5] != [" 10", " 20"] * size:
        return None
    if codes[tail - 5:] != _FILL + ([] if solid else _PATTERN) + [" 98"]:
        return None
    if v[tail] != "0" or v[tail + 1] not in ("0", "1", "2") or v[tail + 2] != "1" or v[-1] != "0":
        return None
    vertices = list(map(float, v[21:tail]))
    if not all(map(math.isfinite, vertices)) or (v[13].upper() == "SOLID") != bool(solid):
        return None
    entity = Hatch()
    attrs = entity.dxf.__dict__
    attrs.update(
        color=int(v[5]), elevation=_point(v, 7), extrusion=_point(v, 10),
        pattern_name=v[13], solid_fill=solid, associative=0,
        hatch_style=int(v[tail + 1]), pattern_type=1,
    )
    entity.paths.add_polyline_path(zip(vertices[::2], vertices[1::2]), is_closed=True, flags=3)
    if not solid:
        # DXF stores the actual scaled and rotated pattern. Applying the
        # pattern name again would change both spacing and absolute phase.
        if v[tail + 5:tail + 7] != ["0", "1"] or v[-2] != "0":
            return None
        numbers = list(map(float, v[tail + 3:-2]))
        if not all(map(math.isfinite, numbers)) or numbers[1] <= 0:
            return None
        attrs.update(pattern_angle=numbers[0], pattern_scale=numbers[1], pattern_double=0)
        entity.pattern = Pattern([PatternLine(numbers[4], numbers[5:7], numbers[7:9])])
    return entity


def _plain_entity(codes: list[str], v: list[str]) -> DXFGraphic | None:
    """Use the native DXFNamespace storage with already typed attributes."""
    kind = v[0]
    if kind == "LINE" and codes == _LINE and v[5] == "AcDbLine":
        entity = Line()
        entity.dxf.__dict__.update(start=_point(v, 6), end=_point(v, 9))
        return entity
    if kind == "LWPOLYLINE":
        return _polyline(codes, v)
    if kind == "HATCH":
        return _hatch(codes, v)

    origin, size = _point(v, 6), float(v[9])
    if not math.isfinite(size) or size <= 0:
        return None
    if kind == "CIRCLE" and codes == _CIRCLE and v[5] == "AcDbCircle":
        entity = Circle()
        entity.dxf.__dict__.update(center=origin, radius=size)
    elif kind == "ARC" and codes == _ARC and v[5] == "AcDbCircle" and v[10] == "AcDbArc":
        start, end = float(v[11]), float(v[12])
        if not (math.isfinite(start) and math.isfinite(end)):
            return None
        entity = Arc()
        entity.dxf.__dict__.update(center=origin, radius=size, start_angle=start, end_angle=end)
    elif kind == "TEXT" and codes == _TEXT and v[5] == v[11] == "AcDbText":
        entity = Text()
        entity.dxf.__dict__.update(insert=origin, height=size, text=v[10])
    elif kind == "MTEXT" and codes == _MTEXT and v[5] == "AcDbMText" and 1 <= int(v[10]) <= 9:
        entity = MText()
        entity.dxf.__dict__.update(insert=origin, char_height=size, attachment_point=int(v[10]))
        entity.text = v[11]
    else:
        return None
    return entity


def _readback_entity(codes: list[str], v: list[str]) -> DXFGraphic | None:
    """LibreDWG writes padded integers and several explicit default attributes."""
    kind = v[0]
    if kind == "LWPOLYLINE":
        if codes[3] != " 43" or float(v[8]) != 0.0:
            return None
        v[7] = v[7].lstrip(" ")
        width = float(v.pop(8))
        del codes[3]
        poly = _polyline(codes, v)
        if poly is not None:
            poly.dxf.__dict__["const_width"] = width
        return poly
    if kind == "HATCH":
        # Only numeric fields follow the pattern name. Leave all strings intact.
        for i in range(14, len(v)):
            v[i] = v[i].lstrip(" ")
        return _hatch(codes, v)
    if kind == "TEXT":
        if codes != _RB_TEXT or v[5] != "AcDbText" or v[15] != "AcDbText":
            return None
        height = float(v[9])
        if not math.isfinite(height) or height <= 0:
            return None
        text = Text()
        text.dxf.__dict__.update(insert=_point(v, 6), height=height, text=v[10],
                                 style=v[11], align_point=_point(v, 12))
        return text
    if kind == "MTEXT":
        if codes != _RB_MTEXT or v[5] != "AcDbMText":
            return None
        height, width, defined = map(float, v[15:18])
        attachment, flow, spacing, factor = int(v[18]), int(v[19]), int(v[22]), float(v[23])
        extrusion, direction = _point(v, 9), _point(v, 12)
        if (not all(map(math.isfinite, (height, width, defined))) or height <= 0 or min(width, defined) < 0
                or not 1 <= attachment <= 9 or flow not in (1, 3, 5) or spacing not in (1, 2)
                or not 0.25 <= factor <= 4 or extrusion != Vec3(0, 0, 1) or direction != Vec3(1, 0, 0)):
            return None
        mtext = MText()
        mtext.dxf.__dict__.update(
            insert=_point(v, 6), extrusion=extrusion, text_direction=direction, char_height=height,
            width=width, defined_height=defined, attachment_point=attachment, flow_direction=flow,
            style=v[21], line_spacing_style=spacing, line_spacing_factor=factor,
        )
        mtext.text = v[20]
        return mtext
    return _plain_entity(codes, v)


def _unsafe_model_context(text: str, handles: set[str]) -> bool:
    """Reject premature EOF and references that depend on binding order."""
    lines = text.split("\n")
    if lines.pop() or len(lines) % 2:
        return True
    for i in range(0, len(lines), 2):
        code = int(lines[i])
        # ezdxf stops at the first EOF even if more sections follow it.
        # Check code/value pairs because leading code padding is optional.
        if code == 0 and lines[i + 1].strip() == "EOF" and i + 2 != len(lines):
            return True
        if code in (5, 105, 480, 481, 1005) or 320 <= code <= 369 or 390 <= code <= 399:
            if lines[i + 1].strip().upper().lstrip("0") in handles:
                return True
    return False


def _readback_context(doc: Drawing, remaining: str, entities: list[DXFGraphic]) -> bool:
    """Only standalone outputs, with complete, unambiguous resource tables."""
    if len(doc.blocks) != 2 or any(len(block) for block in doc.blocks):
        return False
    lines = remaining.split("\n")
    declared: set[str] = set()
    sections = []
    for i in range(0, len(lines) - 1, 2):
        code, value = int(lines[i]), lines[i + 1]
        if code == 0 and value == "SECTION":
            if lines[i + 2] != "  2":
                return False
            sections.append(lines[i + 3])
        elif code in (5, 105) and sections and sections[-1] != "HEADER":
            if not _HANDLE(value) or value in declared:
                return False
            declared.add(value)
        elif code in (480, 481, 1005) or 320 <= code <= 369 or 390 <= code <= 399:
            if value != "0" and value not in doc.entitydb:
                return False
    if (sections != ["HEADER", "CLASSES", "TABLES", "BLOCKS", "ENTITIES", "OBJECTS", "THUMBNAILIMAGE"]
            or declared != set(doc.entitydb.keys())):
        return False
    layers = {layer.dxf.name for layer in doc.layers}
    styles = {style.dxf.name for style in doc.styles}
    return all(e.dxf.layer in layers and (e.dxftype() not in ("TEXT", "MTEXT") or e.dxf.style in styles)
               for e in entities)


def _decode_records(body: str, *, readback: bool = False) -> tuple[list[DXFGraphic], set[str], str] | None:
    entities: list[DXFGraphic] = []
    handles: set[str] = set()
    owner = None
    decode = _readback_entity if readback else _plain_entity
    for record in body[4:-1].split("\n  0\n"):
        fields = record.split("\n")
        if len(fields) < 11 or len(fields) % 2 != 1 or len(entities) >= 100_000:
            return None
        codes, values = fields[1::2], fields[0::2]
        if codes[:4] != _PREAMBLE or values[3] != "AcDbEntity":
            return None
        handle, parent, layer = values[1], values[2], values[4]
        if not _HANDLE(handle) or not layer:
            return None
        if owner is None:
            owner = parent
        elif owner != parent:
            return None
        if handle in handles:
            return None
        entity = decode(codes[4:], values)
        if entity is None:
            return None
        handles.add(handle)
        entity.dxf.__dict__.update(handle=handle, owner=parent, layer=layer)
        entities.append(entity)
    if owner is None or not _HANDLE(owner):
        return None
    return entities, handles, owner


def _bind(doc: Drawing, entities: list[DXFGraphic], *, readback: bool = False) -> None:
    # ezdxf loads ENTITIES after TABLES but before BLOCKS/OBJECTS. Reposition
    # only the non-model suffix, using the public non-destructive mapping API.
    suffix = []
    if readback:
        for handle, item in doc.entitydb.items():
            if suffix or item.dxftype() == "BLOCK":
                suffix.append((handle, item))
    # Keep entity order, including solid fills interleaved with outlines.
    db = doc.entitydb
    for entity in entities:
        handle = entity.dxf.handle
        if handle in db:
            raise ValueError("Duplicate handle")
        # The strict decoder only constructs primitives with existing handles
        # and no dictionary. Let the public mapping validate each handle.
        # MTEXT can own sub-entities, so keep the full bind path there.
        if type(entity) is MText:
            factory.bind(entity, doc)
        else:
            entity.doc = doc
            db[handle] = entity
            entity.post_bind_hook()
    for handle, item in suffix:
        del doc.entitydb[handle]
        doc.entitydb[handle] = item
    doc.modelspace().entity_space.entities[:] = entities


def _packed_rows(entities: list[DXFGraphic]) -> bytes:
    """Freeze the strict decoder's typed state without a dict per simple curve.

    Check both the namespace size and each required key. Anything extra follows
    the original dict path, including explicit widths, layers and other overrides.
    """
    rows = []
    names = {}
    for entity in entities:
        cls = type(entity)
        raw = entity.dxf.__dict__
        owner = names.setdefault(raw["owner"], raw["owner"])
        layer = names.setdefault(raw["layer"], raw["layer"])
        if cls is Line and len(raw) == 6:
            a, b = raw["start"], raw["end"]
            rows.append((cls, raw["handle"], owner, layer, a.x, a.y, a.z, b.x, b.y, b.z))
            continue
        if cls is Arc and len(raw) == 8:
            c = raw["center"]
            rows.append((cls, raw["handle"], owner, layer, c.x, c.y, c.z,
                         raw["radius"], raw["start_angle"], raw["end_angle"]))
            continue
        if cls is Circle and len(raw) == 6:
            c = raw["center"]
            rows.append((cls, raw["handle"], owner, layer, c.x, c.y, c.z, raw["radius"]))
            continue
        if cls is LWPolyline and len(raw) == 5 + ("const_width" in raw):
            rows.append((cls, raw["handle"], owner, layer, raw["flags"],
                         raw.get("const_width"), entity.lwpoints.values.tobytes()))
            continue
        attrs = raw.copy()
        del attrs["_entity"]
        attrs["owner"], attrs["layer"] = owner, layer
        extra = None
        if cls is Line:
            attrs["start"], attrs["end"] = tuple(attrs["start"]), tuple(attrs["end"])
        elif cls in (Circle, Arc):
            attrs["center"] = tuple(attrs["center"])
        elif cls is LWPolyline:
            extra = entity.lwpoints.values.tobytes()
        elif cls is MText:
            extra = entity.text
        elif cls is Hatch:
            extra = (entity.paths, entity.pattern)
        elif cls is not Text:
            raise ValueError("Unknown model entity")
        rows.append((cls, attrs, extra))
    return pickle.dumps(rows, protocol=5)


class PlainSnapshot:
    """Detached document and model state, never a disk- or caller-supplied pickle."""

    __slots__ = ("__header", "__model", "__readback")

    def __init__(self, doc: Drawing, entities: list[DXFGraphic], *, readback: bool = False) -> None:
        self.__readback = readback
        self.__header = pickle.dumps(doc, protocol=5)
        self.__model = _packed_rows(entities)

    def __len__(self) -> int:
        return len(self.__header) + len(self.__model)

    def copy(self) -> Drawing:
        doc = pickle.loads(self.__header)
        entities = []
        for row in pickle.loads(self.__model):
            cls = row[0]
            entity = cls()
            if len(row) != 3:
                raw = entity.dxf.__dict__
                raw["handle"], raw["owner"] = row[1], row[2]
                if cls is Line:
                    raw["start"] = Vec3(row[4], row[5], row[6])
                    raw["end"] = Vec3(row[7], row[8], row[9])
                elif cls is Circle or cls is Arc:
                    raw["center"] = Vec3(row[4], row[5], row[6])
                    raw["radius"] = row[7]
                    if cls is Arc:
                        raw["start_angle"], raw["end_angle"] = row[8], row[9]
                elif cls is LWPolyline:
                    raw["flags"] = row[4]
                    if row[5] is not None:
                        raw["const_width"] = row[5]
                    entity.lwpoints.values = np.frombuffer(row[6], dtype=np.float64).reshape((-1, 5)).copy()
                else:
                    raise ValueError("Unknown packed curve")
                raw["layer"] = row[3]
                entities.append(entity)
                continue
            _, attrs, extra = row
            if cls is Line:
                attrs["start"], attrs["end"] = Vec3(attrs["start"]), Vec3(attrs["end"])
            elif cls in (Circle, Arc):
                attrs["center"] = Vec3(attrs["center"])
            elif cls is LWPolyline:
                entity.lwpoints.values = np.frombuffer(extra, dtype=np.float64).reshape((-1, 5)).copy()
            elif cls is MText:
                entity.text = extra
            elif cls is Hatch:
                entity.paths, entity.pattern = extra
            vars(entity.dxf).update(attrs)
            entities.append(entity)
        _bind(doc, entities, readback=self.__readback)
        return doc


def _read(text: str, *, readback: bool = False) -> tuple[Drawing, PlainSnapshot] | None:
    header = _READBACK_HEADER if readback else _HEADER
    if not text.startswith(header) or not text.endswith("  0\nEOF\n") or "\r" in text or "\0" in text:
        return None
    before, marker, rest = text.partition(_ENTITIES)
    if not marker or not before.endswith(_END) or "ENTITIES" in before or "ENTITIES" in rest:
        return None
    body, end, after = rest.partition(_END)
    if not end or not body.startswith("  0\n") or not body.endswith("\n") or before.count("\n") % 2:
        return None
    recorded = _decode_records(body, readback=readback)
    if recorded is None:
        return None
    entities, handles, owner = recorded

    remaining = before + _ENTITIES + _END + after
    if not handles or _unsafe_model_context(remaining, handles):
        return None
    doc = parse_dxf_bytes(remaining.encode("utf-8"))
    layout = doc.modelspace()
    if (
        doc.dxfversion not in {"AC1021", "AC1024", "AC1027", "AC1032"}
        or owner != layout.block_record_handle or len(layout)
        or any(block.block.is_xref or block.block.is_xref_overlay for block in doc.blocks)
    ):
        return None

    if readback and not _readback_context(doc, remaining, entities):
        return None
    snapshot = PlainSnapshot(doc, entities, readback=readback)
    _bind(doc, entities, readback=readback)
    return doc, snapshot


def prepare_plain_model(data: bytes, *, readback: bool = False) -> tuple[Drawing, PlainSnapshot] | None:
    if len(data) > 16 * 1024 * 1024 or data.count(b"\n") > 1_800_000:
        return None
    try:
        return _read(data.decode("utf-8").replace("\r\n", "\n"), readback=readback)
    except (DXFError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError,
            StopIteration, pickle.PickleError, RecursionError):
        # The original reader owns all diagnostics for unsupported input.
        return None
