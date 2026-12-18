"""Bounded, workspace-local inventory reuse after MCP path and safety checks."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from struct import Struct, calcsize
from sys import getsizeof
from threading import Lock

from cad_skill_core.dxf_safety import DXFContentKey, dxf_file_content_key


_MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
# Keep full precision and source order. Each record stores the presence
# of bounds, the layer/type group and four unrounded WCS limits.
_INDEX = Struct("<?I4d")
_SLOT_BYTES = calcsize("P")


@dataclass(frozen=True, slots=True)
class _Snapshot:
    key: DXFContentKey
    header: bytes
    rows: tuple[bytes, ...]
    index: bytes
    groups: tuple[tuple[str, str], ...]
    size_bytes: int

    def select(self, box, layers, types, start, stop):
        """Filter fixed-width metadata without decoding every DXF entity."""
        total = len(self.rows)
        if box is None and layers is None and types is None:
            return total, range(total)[start:stop], 0, []
        import numpy as np

        records = np.frombuffer(self.index, dtype=[("bounded", "?"), ("group", "<u4"), ("box", "<f8", 4)])
        if box is None:
            keep = np.ones(total, dtype=bool)
        else:
            x0, y0, x1, y1 = records["box"].T
            keep = ((x1 >= box[0]) & (x0 <= box[2]) & (y1 >= box[1]) & (y0 <= box[3])) | ~records["bounded"]
        if layers is not None or types is not None:
            allowed = np.fromiter(
                ((layers is None or layer in layers) and (types is None or kind in types)
                 for layer, kind in self.groups), dtype=bool, count=len(self.groups),
            )
            keep &= allowed[records["group"]]
        count, samples = 0, []
        if box is not None:
            unknown = np.flatnonzero(keep & ~records["bounded"])
            count = len(unknown)
            samples = [json.loads(self.rows[i])["handle"] for i in unknown[:10]]
        hits = np.flatnonzero(keep)
        return len(hits), hits[start:stop], count, samples

    def entity(self, index, include_vertices):
        entity = json.loads(self.rows[index])
        if not include_vertices and "vertices" in entity["geometry"]:
            valid, _, *limits = _INDEX.unpack_from(self.index, index * _INDEX.size)
            _omit_vertices(entity["geometry"], limits if valid else None)
        return entity


def _omit_vertices(geometry, extent):
    geometry["vertex_count"] = len(geometry.pop("vertices"))
    if extent is not None:
        geometry["bounds"] = [round(v, 4) for v in extent]


def inventory_lock(workspace):
    """Serialize cold fills within a workspace, including the initial safety scan."""
    return vars(workspace).setdefault("_inventory_lock", Lock())


class _Builder:
    """Pack rows as they arrive so the audited DXF and a full inventory never coexist."""

    def __init__(self, key):
        self.key = key
        self.encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode
        self.rows = []
        self.index = bytearray()
        self.groups = {}
        # Include all retained objects and tuple slots, not just the JSON payload.
        self.size = (getsizeof(key) + sum(map(getsizeof, key)) + 2 * getsizeof(()) + getsizeof(b"")
                     + getsizeof(_Snapshot(key, b"", (), b"", (), 0)) + getsizeof(_MAX_SNAPSHOT_BYTES))

    def add(self, entity, extent):
        if self.rows is None:
            return
        try:
            group = (entity["layer"].casefold(), entity["type"].upper())
            group_id = self.groups.get(group)
            if group_id is None:
                group_id = len(self.groups)
                self.groups[group] = group_id
                self.size += getsizeof(group) + sum(map(getsizeof, group)) + _SLOT_BYTES
            row = self.encode(entity).encode("utf-8")
            record = _INDEX.pack(extent is not None, group_id, *(extent or (0, 0, 0, 0)))
        except (TypeError, ValueError, OverflowError):
            self.rows = None
            return
        self.size += getsizeof(row) + _SLOT_BYTES + _INDEX.size
        if self.size > _MAX_SNAPSHOT_BYTES:
            self.rows = None
            self.index.clear()
            self.groups.clear()
        else:
            self.rows.append(row)
            self.index.extend(record)

    def finish(self, header) -> _Snapshot | None:
        structure = header["drawing_structure"]
        if self.rows is None or structure["unresolved_inserts"] or any("xref" in b for b in structure["blocks"]):
            return None
        try:
            metadata = self.encode(header).encode("utf-8")
        except (TypeError, ValueError, OverflowError):
            return None
        size = self.size + getsizeof(metadata)
        if size <= _MAX_SNAPSHOT_BYTES:
            return _Snapshot(self.key, metadata, tuple(self.rows), bytes(self.index), tuple(self.groups), size)
        return None


def inventory_page(workspace, path: Path, load, *, box, layers, types, start, limit, include_vertices, inspected=None):
    """Return independent pages using identical candidate tests with and without reuse."""
    # The caller holds inventory_lock and has authorized and scanned this path.
    unfiltered = box is None and layers is None and types is None
    key = None
    if box is not None or limit is not None:
        if inspected is None:
            raise ValueError("Inventory requires a checked DXF input")
        resolved, key = dxf_file_content_key(path)
        if resolved != path or inspected[0] != key[-1]:
            workspace._inventory_snapshot = None
            raise ValueError("DXF changed during inventory query")
    cached = getattr(workspace, "_inventory_snapshot", None) if key is not None else None
    if cached is not None and cached.key != key:
        workspace._inventory_snapshot = cached = None
    builder = _Builder(key) if key is not None and cached is None else None
    page, samples = [], []
    matched = uncertain = 0
    stop = start + limit if limit is not None else None

    def visit(entity, extent):
        nonlocal matched, uncertain
        if builder is not None:
            builder.add(entity, extent)
        if box is not None and extent is not None:
            x0, y0, x1, y1 = extent
            if x1 < box[0] or x0 > box[2] or y1 < box[1] or y0 > box[3]:
                return
        review = box is not None and extent is None
        in_page = matched >= start and (stop is None or matched < stop)
        if layers is not None and entity["layer"].casefold() not in layers:
            return
        if types is not None and entity["type"].upper() not in types:
            return
        if review:
            uncertain += 1
            if len(samples) < 10:
                samples.append(entity["handle"])
        if in_page:
            geometry = entity["geometry"]
            if not include_vertices and "vertices" in geometry:
                _omit_vertices(geometry, extent)
            page.append(entity)
        matched += 1

    if cached is None:
        full = unfiltered and limit is None and include_vertices
        header = load(path, _visit=None if full else visit, _source_bytes=inspected[1] if inspected else None)
        rows = header.pop("entities")
        if full:
            total = matched = len(rows)
            page = rows[start:] if start else rows
        else:
            total = sum(header["entity_counts"].values())
    else:
        header = json.loads(cached.header)
        total = len(cached.rows)
        matched, hits, uncertain, samples = cached.select(box, layers, types, start, stop)
        page = [cached.entity(int(i), include_vertices) for i in hits]
    if inspected is not None:
        resolved, final_key = dxf_file_content_key(path)
        if (resolved != path or header["sha256"] != inspected[0] or final_key[-1] != inspected[0]
                or (key is not None and final_key != key)):
            workspace._inventory_snapshot = None
            raise ValueError("DXF changed during inventory query")
        if builder is not None:
            workspace._inventory_snapshot = builder.finish(header)
    if uncertain:
        header["region_review"] = {
            "reason": "unknown_bounds_included", "count": uncertain, "sample_handles": samples,
        }
    return header, total, matched, page
