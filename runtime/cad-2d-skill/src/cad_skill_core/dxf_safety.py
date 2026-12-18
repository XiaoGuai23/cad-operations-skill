"""Shared DXF input-size and anti-DXF-bomb safety limits usable across domain and MCP layers."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import io
from math import isfinite
import os
from pathlib import Path
import re
import threading
from typing import Any, Iterator

from cad_skill_core.path_guard import MCPSandboxError

BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
DEFAULT_MAX_INPUT_BYTES = 32 * 1024 * 1024  # 32 MiB guard against oversized uploads/XREFs
DEFAULT_MAX_DXF_ENTITIES = 100_000
DEFAULT_MAX_ABS_COORD = 1.0e8
DEFAULT_MAX_INSERT_ARRAY_CELLS = 10_000
DEFAULT_MAX_LWPOLYLINE_VERTICES = 100_000
DEFAULT_MAX_ABS_BULGE = 1.0e6

_COORD_CODES_INT = frozenset({10, 20, 30, 11, 21, 31, 12, 22, 32, 13, 23, 33, 14, 24, 34, 40, 44, 45})
_INSERT_SCALE_CODES_INT = frozenset({41, 42, 43})
_BULGE_ENTITIES = frozenset({"LWPOLYLINE", "VERTEX", "HATCH"})
_LAYOUT_SPACE_BLOCK_RE = re.compile(r"^\*(?:model_space|paper_space\d*)$")


class DXFBombError(MCPSandboxError):
    """Raised when an input DXF exceeds entity-count, MINSERT array, or coordinate magnitude safety bounds."""


def _check_coord_magnitude(
    num: float,
    *,
    filename: str,
    max_abs_coord: float,
    max_seen_coord: float,
) -> float:
    if not isfinite(num):
        raise DXFBombError(f"DXF safety guard blocked {filename}: non-finite coordinate/radius value")
    mag = abs(num)
    if mag > max_abs_coord:
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: coordinate/radius magnitude {mag:.3e} exceeds {max_abs_coord:.1e}"
        )
    return mag if mag > max_seen_coord else max_seen_coord


def _check_insert_array_state(
    *,
    filename: str,
    ins_cols: int,
    ins_rows: int,
    ins_col_sp: float,
    ins_row_sp: float,
    entity_markers: int,
    max_entities: int,
    max_abs_coord: float,
    max_insert_cells: int,
) -> None:
    cells = ins_cols * ins_rows
    if ins_cols > max_insert_cells or ins_rows > max_insert_cells or cells > max_insert_cells:
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: MINSERT array cell count "
            f"({ins_cols}x{ins_rows}={cells}) exceeds limit ({max_insert_cells})"
        )
    if entity_markers + max(0, cells - 1) > max_entities:
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: entity count exceeds limit ({max_entities})"
        )
    if ins_cols > 1 and abs(ins_col_sp) * (ins_cols - 1) > max_abs_coord:
        span_x = abs(ins_col_sp) * (ins_cols - 1)
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: MINSERT array span magnitude {span_x:.3e} exceeds {max_abs_coord:.1e}"
        )
    if ins_rows > 1 and abs(ins_row_sp) * (ins_rows - 1) > max_abs_coord:
        span_y = abs(ins_row_sp) * (ins_rows - 1)
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: MINSERT array span magnitude {span_y:.3e} exceeds {max_abs_coord:.1e}"
        )


def _is_layout_space_block(block_cf: str | None) -> bool:
    return bool(block_cf and _LAYOUT_SPACE_BLOCK_RE.fullmatch(block_cf))


def _verify_block_graph_and_virtual_expansion(
    *,
    filename: str,
    block_direct_prims: dict[str, int],
    block_edges: dict[str, list[tuple[str, int]]],
    top_direct_prims: int,
    top_edges: list[tuple[str, int]],
    max_entities: int,
    max_insert_cells: int,
) -> int:
    """Detect cyclic BLOCK graphs and enforce multiplicative virtual entity & nested MINSERT caps."""
    state: dict[str, int] = {}
    memo: dict[str, tuple[int, int]] = {}
    all_blocks = set(block_direct_prims) | set(block_edges)

    def _eval_block(blk_cf: str) -> tuple[int, int]:
        st = state.get(blk_cf, 0)
        if st == 1:
            raise DXFBombError(
                f"DXF safety guard blocked {filename}: cyclic BLOCK reference detected ({blk_cf})"
            )
        if st == 2:
            return memo[blk_cf]
        state[blk_cf] = 1
        virt_cnt = int(block_direct_prims.get(blk_cf, 0))
        max_cells = 1
        for child_cf, edge_cells in block_edges.get(blk_cf, ()):
            if child_cf and child_cf in all_blocks:
                child_virt, child_cells = _eval_block(child_cf)
            else:
                child_virt, child_cells = 1, 1
            nested_cells = edge_cells * max(1, child_cells)
            if nested_cells > max_insert_cells:
                raise DXFBombError(
                    f"DXF safety guard blocked {filename}: nested MINSERT array cell count "
                    f"({nested_cells}) exceeds limit ({max_insert_cells})"
                )
            if nested_cells > max_cells:
                max_cells = nested_cells
            virt_cnt += edge_cells * max(1, child_virt)
            if virt_cnt > max_entities:
                raise DXFBombError(
                    f"DXF safety guard blocked {filename}: virtual expanded entity count "
                    f"({virt_cnt}) exceeds limit ({max_entities})"
                )
        state[blk_cf] = 2
        memo[blk_cf] = (virt_cnt, max_cells)
        return virt_cnt, max_cells

    for blk_name in sorted(all_blocks):
        if state.get(blk_name, 0) == 0:
            _eval_block(blk_name)

    total_virtual = int(top_direct_prims)
    if total_virtual > max_entities:
        raise DXFBombError(
            f"DXF safety guard blocked {filename}: entity count exceeds limit ({max_entities})"
        )
    for child_cf, edge_cells in top_edges:
        if child_cf and child_cf in memo:
            child_virt, child_cells = memo[child_cf]
        else:
            child_virt, child_cells = 1, 1
        nested_cells = edge_cells * max(1, child_cells)
        if nested_cells > max_insert_cells:
            raise DXFBombError(
                f"DXF safety guard blocked {filename}: nested MINSERT array cell count "
                f"({nested_cells}) exceeds limit ({max_insert_cells})"
            )
        total_virtual += edge_cells * max(1, child_virt)
        if total_virtual > max_entities:
            raise DXFBombError(
                f"DXF safety guard blocked {filename}: virtual expanded entity count "
                f"({total_virtual}) exceeds limit ({max_entities})"
            )
    return total_virtual


def _scan_dxf_tag_stream(
    tag_iter: Any,
    *,
    filename: str,
    max_entities: int,
    max_abs_coord: float,
    max_insert_cells: int,
) -> dict[str, int | float]:
    entity_markers = 0
    vertex_markers = 0
    max_vertices = max(max_entities * 8, 500_000)
    max_lwpoly_verts = min(max_entities, DEFAULT_MAX_LWPOLYLINE_VERTICES)
    max_seen_coord = 0.0
    current_section = ""
    prev_was_section_name_code = False
    awaiting_block_name = False
    pending_block_code3: str | None = None
    current_block_cf: str | None = None
    current_entity = ""
    ins_target_cf = ""
    dim_block_cf = ""
    lwpoly_verts = 0
    ins_cols = 1
    ins_rows = 1
    ins_col_sp = 0.0
    ins_row_sp = 0.0

    block_direct_prims: dict[str, int] = {}
    block_edges: dict[str, list[tuple[str, int]]] = {}
    top_direct_prims = 0
    top_edges: list[tuple[str, int]] = []

    def _flush_pending_entity() -> None:
        nonlocal entity_markers
        if current_entity == "INSERT":
            if ins_target_cf and _is_layout_space_block(ins_target_cf):
                raise DXFBombError(
                    f"DXF safety guard blocked {filename}: illegal INSERT reference to layout block ({ins_target_cf})"
                )
            if ins_cols > 1 or ins_rows > 1:
                _check_insert_array_state(
                    filename=filename,
                    ins_cols=ins_cols,
                    ins_rows=ins_rows,
                    ins_col_sp=ins_col_sp,
                    ins_row_sp=ins_row_sp,
                    entity_markers=entity_markers,
                    max_entities=max_entities,
                    max_abs_coord=max_abs_coord,
                    max_insert_cells=max_insert_cells,
                )
                entity_markers += ins_cols * ins_rows - 1
            cells = ins_cols * ins_rows
            if current_section == "ENTITIES" or _is_layout_space_block(current_block_cf):
                top_edges.append((ins_target_cf, cells))
            elif current_section == "BLOCKS" and current_block_cf:
                block_edges.setdefault(current_block_cf, []).append((ins_target_cf, cells))
        elif current_entity in {"DIMENSION", "ACAD_TABLE"} and dim_block_cf:
            if _is_layout_space_block(dim_block_cf):
                raise DXFBombError(
                    f"DXF safety guard blocked {filename}: illegal {current_entity} reference to layout block ({dim_block_cf})"
                )
            if current_section == "ENTITIES" or _is_layout_space_block(current_block_cf):
                top_edges.append((dim_block_cf, 1))
            elif current_section == "BLOCKS" and current_block_cf:
                block_edges.setdefault(current_block_cf, []).append((dim_block_cf, 1))

    for code, val in tag_iter:
        if code == 2 and prev_was_section_name_code:
            sec_up = str(val).strip().upper()
            current_section = sec_up if sec_up in {"ENTITIES", "BLOCKS"} else ""
            prev_was_section_name_code = False
            awaiting_block_name = False
            pending_block_code3 = None
            current_block_cf = None
            continue
        prev_was_section_name_code = False

        if code == 0:
            if awaiting_block_name and pending_block_code3:
                current_block_cf = pending_block_code3
                if not _is_layout_space_block(pending_block_code3):
                    block_direct_prims.setdefault(pending_block_code3, 0)
                    block_edges.setdefault(pending_block_code3, [])
            _flush_pending_entity()
            awaiting_block_name = False
            pending_block_code3 = None
            current_entity = ""
            ins_target_cf = ""
            dim_block_cf = ""
            lwpoly_verts = 0
            ins_cols = 1
            ins_rows = 1
            ins_col_sp = 0.0
            ins_row_sp = 0.0

            upper_val = str(val).strip().upper()
            if upper_val == "SECTION":
                prev_was_section_name_code = True
                current_section = ""
                current_block_cf = None
            elif upper_val == "ENDSEC":
                current_section = ""
                current_block_cf = None
            elif current_section == "BLOCKS" and upper_val == "BLOCK":
                awaiting_block_name = True
                pending_block_code3 = None
                current_block_cf = None
            elif current_section == "BLOCKS" and upper_val == "ENDBLK":
                current_block_cf = None
            elif current_section in {"ENTITIES", "BLOCKS"}:
                if upper_val == "VERTEX":
                    current_entity = "VERTEX"
                    vertex_markers += 1
                    if vertex_markers > max_vertices:
                        raise DXFBombError(
                            f"DXF safety guard blocked {filename}: VERTEX count exceeds limit ({max_vertices})"
                        )
                elif upper_val not in {"BLOCK", "ENDBLK", "SEQEND"}:
                    current_entity = upper_val
                    entity_markers += 1
                    if entity_markers > max_entities:
                        raise DXFBombError(
                            f"DXF safety guard blocked {filename}: entity count exceeds limit ({max_entities})"
                        )
                    if upper_val != "INSERT":
                        if current_section == "ENTITIES" or _is_layout_space_block(current_block_cf):
                            top_direct_prims += 1
                        elif current_section == "BLOCKS" and current_block_cf:
                            block_direct_prims[current_block_cf] = block_direct_prims.get(current_block_cf, 0) + 1
        elif current_section in {"ENTITIES", "BLOCKS"}:
            if awaiting_block_name and code == 2:
                b_cf = str(val).strip().casefold()
                if b_cf:
                    current_block_cf = b_cf
                    if not _is_layout_space_block(b_cf):
                        block_direct_prims.setdefault(b_cf, 0)
                        block_edges.setdefault(b_cf, [])
                    awaiting_block_name = False
                    pending_block_code3 = None
            elif awaiting_block_name and code == 3 and pending_block_code3 is None:
                c3 = str(val).strip().casefold()
                if c3:
                    pending_block_code3 = c3
            elif current_entity == "INSERT" and code == 2 and not ins_target_cf:
                ins_target_cf = str(val).strip().casefold()
            elif current_entity in {"DIMENSION", "ACAD_TABLE"} and code == 2 and not dim_block_cf:
                dim_block_cf = str(val).strip().casefold()
            elif current_entity == "LWPOLYLINE" and code == 90:
                try:
                    v_cnt = abs(int(val))
                except (TypeError, ValueError):
                    v_cnt = 0
                if v_cnt > max_lwpoly_verts:
                    raise DXFBombError(
                        f"DXF safety guard blocked {filename}: LWPOLYLINE vertex count "
                        f"({v_cnt}) exceeds limit ({max_lwpoly_verts})"
                    )
            elif current_entity == "INSERT" and code in {70, 71}:
                try:
                    cnt = max(1, abs(int(val)))
                except (TypeError, ValueError):
                    cnt = 1
                if code == 70:
                    ins_cols = cnt
                else:
                    ins_rows = cnt
                _check_insert_array_state(
                    filename=filename,
                    ins_cols=ins_cols,
                    ins_rows=ins_rows,
                    ins_col_sp=ins_col_sp,
                    ins_row_sp=ins_row_sp,
                    entity_markers=entity_markers,
                    max_entities=max_entities,
                    max_abs_coord=max_abs_coord,
                    max_insert_cells=max_insert_cells,
                )
            elif current_entity in _BULGE_ENTITIES and code == 42:
                try:
                    b_num = float(val[0] if isinstance(val, (tuple, list)) and val else val)
                except (TypeError, ValueError):
                    continue
                if not isfinite(b_num) or abs(b_num) > DEFAULT_MAX_ABS_BULGE:
                    raise DXFBombError(
                        f"DXF safety guard blocked {filename}: polyline bulge magnitude "
                        f"{abs(b_num) if isfinite(b_num) else b_num} exceeds {DEFAULT_MAX_ABS_BULGE:.1e}"
                    )
            elif code in _COORD_CODES_INT or (current_entity == "INSERT" and code in _INSERT_SCALE_CODES_INT):
                if current_entity == "LWPOLYLINE" and code == 10:
                    lwpoly_verts += 1
                    vertex_markers += 1
                    if lwpoly_verts > max_lwpoly_verts:
                        raise DXFBombError(
                            f"DXF safety guard blocked {filename}: LWPOLYLINE vertex count "
                            f"({lwpoly_verts}) exceeds limit ({max_lwpoly_verts})"
                        )
                    if vertex_markers > max_vertices:
                        raise DXFBombError(
                            f"DXF safety guard blocked {filename}: VERTEX count exceeds limit ({max_vertices})"
                        )
                if isinstance(val, (tuple, list)):
                    for comp in val:
                        try:
                            num = float(comp)
                        except (TypeError, ValueError):
                            continue
                        max_seen_coord = _check_coord_magnitude(
                            num,
                            filename=filename,
                            max_abs_coord=max_abs_coord,
                            max_seen_coord=max_seen_coord,
                        )
                else:
                    try:
                        num = float(val)
                    except (TypeError, ValueError):
                        continue
                    max_seen_coord = _check_coord_magnitude(
                        num,
                        filename=filename,
                        max_abs_coord=max_abs_coord,
                        max_seen_coord=max_seen_coord,
                    )
                    if current_entity == "INSERT":
                        if code == 44:
                            ins_col_sp = num
                        elif code == 45:
                            ins_row_sp = num
                        if ins_cols > 1 or ins_rows > 1:
                            _check_insert_array_state(
                                filename=filename,
                                ins_cols=ins_cols,
                                ins_rows=ins_rows,
                                ins_col_sp=ins_col_sp,
                                ins_row_sp=ins_row_sp,
                                entity_markers=entity_markers,
                                max_entities=max_entities,
                                max_abs_coord=max_abs_coord,
                                max_insert_cells=max_insert_cells,
                            )

    _flush_pending_entity()
    virtual_entities = _verify_block_graph_and_virtual_expansion(
        filename=filename,
        block_direct_prims=block_direct_prims,
        block_edges=block_edges,
        top_direct_prims=top_direct_prims,
        top_edges=top_edges,
        max_entities=max_entities,
        max_insert_cells=max_insert_cells,
    )
    eff_count = max(entity_markers, virtual_entities)
    return {
        "entity_markers": eff_count,
        "max_abs_coord": max_seen_coord,
    }


def _inspect_binary_dxf(
    resolved: Path,
    data: bytes,
    *,
    max_entities: int,
    max_abs_coord: float,
    max_insert_cells: int,
) -> dict[str, int | float]:
    from ezdxf.lldxf.tagger import binary_tags_loader

    try:
        raw_iter = ((int(tag.code), tag.value) for tag in binary_tags_loader(data, errors="surrogateescape"))
        return _scan_dxf_tag_stream(
            raw_iter,
            filename=resolved.name,
            max_entities=max_entities,
            max_abs_coord=max_abs_coord,
            max_insert_cells=max_insert_cells,
        )
    except DXFBombError:
        raise
    except Exception as exc:
        raise DXFBombError(f"DXF safety guard blocked {resolved.name}: malformed binary DXF ({exc})") from exc


def inspect_dxf_safety_limits(
    dxf_path: Path,
    *,
    max_entities: int = DEFAULT_MAX_DXF_ENTITIES,
    max_abs_coord: float = DEFAULT_MAX_ABS_COORD,
    max_insert_cells: int = DEFAULT_MAX_INSERT_ARRAY_CELLS,
) -> dict[str, int | float]:
    """Pre-scan an ASCII/UTF-8 or Binary DXF for excessive entity count, MINSERT bombs, or astronomical coordinates."""

    resolved = Path(dxf_path).resolve(strict=True)
    with resolved.open("rb") as bstream:
        return _inspect_dxf_stream(
            resolved, bstream, max_entities=max_entities, max_abs_coord=max_abs_coord,
            max_insert_cells=max_insert_cells,
        )


def parse_dxf_bytes(data: bytes) -> Any:
    """Parse the exact DXF snapshot supplied by the caller, without repairs or text changes."""
    import ezdxf
    from ezdxf.filemanagement import dxf_stream_info
    from ezdxf.lldxf.tagger import binary_tags_loader

    if data.startswith(BINARY_DXF_SENTINEL):
        return ezdxf.document.Drawing.load(binary_tags_loader(data, errors="surrogateescape"))
    # Only the header is needed for the legacy code page. Stream both passes
    # to avoid a second full-sized Unicode copy for large referenced drawings.
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="ignore") as header:
        info = dxf_stream_info(header)
    with io.TextIOWrapper(io.BytesIO(data), encoding=info.encoding, errors="surrogateescape") as stream:
        return ezdxf.read(stream)


def read_xref_bytes(path: Path) -> bytes:
    """Take a size-bounded snapshot for XREF content checks and hashing."""
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > DEFAULT_MAX_INPUT_BYTES:
            raise MCPSandboxError(f"XREF file exceeds {DEFAULT_MAX_INPUT_BYTES} byte limit: {path.name}")
        data = stream.read(size + 1)
    if len(data) != size:
        raise MCPSandboxError(f"XREF size changed while reading: {path.name}")
    return data


def inspect_dxf_bytes(path: Path, data: bytes, *, max_entities: int = DEFAULT_MAX_DXF_ENTITIES) -> None:
    """Run the file pre-scan on exactly the bytes a reader is about to parse."""
    with io.BytesIO(data) as stream:
        _inspect_dxf_stream(path, stream, max_entities=max_entities)


inspect_xref_bytes = inspect_dxf_bytes


def _inspect_dxf_stream(
    resolved: Path,
    bstream: Any,
    *,
    max_entities: int = DEFAULT_MAX_DXF_ENTITIES,
    max_abs_coord: float = DEFAULT_MAX_ABS_COORD,
    max_insert_cells: int = DEFAULT_MAX_INSERT_ARRAY_CELLS,
) -> dict[str, int | float]:
    prefix = bstream.read(len(BINARY_DXF_SENTINEL))
    bstream.seek(0)
    if prefix == BINARY_DXF_SENTINEL:
        return _inspect_binary_dxf(
            resolved, bstream.read(), max_entities=max_entities,
            max_abs_coord=max_abs_coord, max_insert_cells=max_insert_cells,
        )

    def _ascii_pairs(stream: Any) -> Any:
        while True:
            code_line = stream.readline()
            if not code_line:
                break
            val_line = stream.readline()
            if not val_line:
                if not code_line.strip():
                    break
                raise DXFBombError(f"DXF safety guard blocked {resolved.name}: truncated ASCII DXF tag pair")
            raw_code = code_line.strip()
            try:
                code_int = int(raw_code)
            except ValueError as exc:
                raise DXFBombError(
                    f"DXF safety guard blocked {resolved.name}: invalid ASCII group code {raw_code!r}"
                ) from exc
            yield code_int, val_line.strip()

    # Fast line-pair scan before full DOM materialization
    with io.TextIOWrapper(bstream, encoding="utf-8", errors="replace") as stream:
        return _scan_dxf_tag_stream(
            _ascii_pairs(stream),
            filename=resolved.name,
            max_entities=max_entities,
            max_abs_coord=max_abs_coord,
            max_insert_cells=max_insert_cells,
        )


_READONLY_DXF_CACHE_MAX = 16
_READONLY_DXF_CACHE_LOCK = threading.Lock()
DXFContentKey = tuple[str, int, int, int, str]
_READONLY_DXF_CACHE: OrderedDict[DXFContentKey, Any] = OrderedDict()
_READONLY_PARSE_SCOPE: ContextVar[bool] = ContextVar("cad_readonly_dxf_parse_scope", default=False)
_IN_READONLY_CACHE_FILL: ContextVar[bool] = ContextVar("cad_in_readonly_cache_fill", default=False)
_SHARED_LEGACY_AUDIT_CACHE: ContextVar[dict[DXFContentKey, Any] | None] = ContextVar(
    "cad_shared_legacy_audit_cache", default=None
)


def dxf_file_stat_key(dxf_path: Path | str) -> tuple[Path, tuple[str, int, int, int]]:
    """Return `(resolved_path, (path_str, st_size, st_mtime_ns, st_ino))` for cache keying."""
    resolved = Path(dxf_path).expanduser().resolve(strict=True)
    st = resolved.stat()
    return resolved, (str(resolved), int(st.st_size), int(st.st_mtime_ns), int(getattr(st, "st_ino", 0)))


def dxf_file_content_key(dxf_path: Path | str, *, digest: str | None = None) -> tuple[Path, DXFContentKey]:
    """Disambiguate same-size edits made with retained modification times."""
    resolved, stat_key = dxf_file_stat_key(dxf_path)
    if digest is None:
        with resolved.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return resolved, (*stat_key, digest)


_R12_UNICODE = re.compile(
    r"(?<!\\)\\U\+([Dd][89AaBb][0-9A-Fa-f]{2})\\U\+([Dd][CcDdEeFf][0-9A-Fa-f]{2})"
    r"|(?<!\\)\\U\+([0-9A-Fa-f]{4})"
)


def _printable_codepoint(match: re.Match[str]) -> str:
    if match[3] is None:
        code = 0x10000 + (int(match[1], 16) - 0xD800) * 1024 + int(match[2], 16) - 0xDC00
    else:
        code = int(match[3], 16)
    # Do not turn literal escapes, controls or lone surrogates into DXF commands.
    char = chr(code)
    return char if code > 127 and char.isprintable() else match[0]


def decode_r12_labels(doc: Any, *, copy_on_change: bool = False) -> Any:
    """Decode legacy text on a fresh parse, before hashing geometry or caching it.

    R12 files use the source code page plus UTF-16 escapes for additional
    symbols. LibreDWG may return those symbols as Unicode after a round trip.
    Leave the input bytes, escaped backslashes and modern DXF strings alone.
    For a caller-owned document, copy only when a label must change. Reopening
    the source file instead would discard the caller's unsaved edits.
    """
    if getattr(doc, "dxfversion", None) == "AC1009":
        for entity in doc.entitydb.values():
            if entity.dxftype() in {"TEXT", "ATTRIB", "ATTDEF"}:
                raw = entity.dxf.get("text", "")
                if raw and "\\U+" in raw:
                    decoded = _R12_UNICODE.sub(_printable_codepoint, raw)
                    if raw != decoded:
                        if copy_on_change:
                            from copy import deepcopy

                            return decode_r12_labels(deepcopy(doc))
                        entity.dxf.text = decoded
    return doc


def read_dxf_private(
    path: Path, *, preserve_escapes: bool = False, copy_from_scope: bool = False,
) -> Any:
    """Read an isolated Drawing. Only a decoded inspection may reuse a scoped parse."""
    import ezdxf

    if copy_from_scope and not preserve_escapes and _READONLY_PARSE_SCOPE.get():
        from copy import deepcopy

        return deepcopy(read_dxf_readonly_cached(path))
    # Explicit encoding bypasses the scoped readfile(path) cache shortcut.
    doc = ezdxf.readfile(path, encoding=None)
    return doc if preserve_escapes else decode_r12_labels(doc)


def read_dxf_readonly_cached(
    dxf_path: Path | str, *, _loader: Any = None, _expected_sha256: str | None = None,
) -> Any:
    """Return a read-only `ezdxf` Drawing bound to the file identity and SHA-256.

    Callers MUST treat the returned `Drawing` as read-only (never mutate entities/layers without restoring).
    """
    import ezdxf

    resolved, cache_key = dxf_file_content_key(dxf_path, digest=_expected_sha256)
    with _READONLY_DXF_CACHE_LOCK:
        cached = _READONLY_DXF_CACHE.get(cache_key)
        if cached is not None:
            _READONLY_DXF_CACHE.move_to_end(cache_key)
            return cached

    loader_fn = _loader if _loader is not None else ezdxf.readfile
    tok_fill = _IN_READONLY_CACHE_FILL.set(True)
    try:
        doc = decode_r12_labels(loader_fn(resolved))
    finally:
        _IN_READONLY_CACHE_FILL.reset(tok_fill)
    if dxf_file_content_key(resolved)[1] != cache_key:
        raise ValueError("DXF changed while parsing the read-only drawing")
    with _READONLY_DXF_CACHE_LOCK:
        _READONLY_DXF_CACHE[cache_key] = doc
        _READONLY_DXF_CACHE.move_to_end(cache_key)
        while len(_READONLY_DXF_CACHE) > _READONLY_DXF_CACHE_MAX:
            _READONLY_DXF_CACHE.popitem(last=False)
    return doc


class _ReadonlyScopeEzdxfProxy:
    """Transparent `ezdxf` module proxy that routes read-only `readfile(path)` through `read_dxf_readonly_cached`
    ONLY while `readonly_dxf_parse_scope()` is active in the current ContextVar execution context.
    """

    def __init__(self, real_mod: Any) -> None:
        object.__setattr__(self, "_real_mod", real_mod)

    def readfile(self, filename: Any, *args: Any, **kwargs: Any) -> Any:
        real_mod = object.__getattribute__(self, "_real_mod")
        if _READONLY_PARSE_SCOPE.get() and not args and not kwargs:
            return read_dxf_readonly_cached(filename)
        return real_mod.readfile(filename, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_real_mod"), name)


_PROXY_PATCH_LOCK = threading.Lock()
_PROXY_PATCHED_MODULES: set[str] = set()


def _ensure_readonly_ezdxf_proxies_installed() -> None:
    """Install the ContextVar-gated `ezdxf` proxy on read-only inspection modules once."""
    import ezdxf as real_ezdxf

    target_mod_names = (
        "cad_skill_core.inspection.rubric_scorer",
        "cad_skill_core.inspection.legacy_audit",
        "cad_skill_core.cad_drivers.libredwg",
        "cad_skill_core.cad_drivers.roundtrip",
    )
    with _PROXY_PATCH_LOCK:
        for mod_name in target_mod_names:
            if mod_name in _PROXY_PATCHED_MODULES:
                continue
            try:
                mod = __import__(mod_name, fromlist=["ezdxf"])
                cur = getattr(mod, "ezdxf", None)
                if cur is real_ezdxf:
                    setattr(mod, "ezdxf", _ReadonlyScopeEzdxfProxy(real_ezdxf))
                _PROXY_PATCHED_MODULES.add(mod_name)
            except Exception:
                pass


_SCOPE_RF_REFCOUNT = 0
_SAVED_EZDXF_READFILE: Any = None


@contextmanager
def readonly_dxf_parse_scope() -> Iterator[dict[DXFContentKey, Any]]:
    """ContextVar-isolated scope in which read-only DXF inspection modules share a single `ezdxf.readfile` parse."""
    global _SCOPE_RF_REFCOUNT, _SAVED_EZDXF_READFILE
    import ezdxf as real_ezdxf

    _ensure_readonly_ezdxf_proxies_installed()
    with _PROXY_PATCH_LOCK:
        if _SCOPE_RF_REFCOUNT == 0:
            prev_rf = real_ezdxf.readfile
            _SAVED_EZDXF_READFILE = prev_rf

            def _scoped_readfile(filename: Any, *args: Any, **kwargs: Any) -> Any:
                if _READONLY_PARSE_SCOPE.get() and not _IN_READONLY_CACHE_FILL.get() and not args and not kwargs:
                    return read_dxf_readonly_cached(filename, _loader=prev_rf)
                return prev_rf(filename, *args, **kwargs)

            real_ezdxf.readfile = _scoped_readfile  # type: ignore[assignment]
        _SCOPE_RF_REFCOUNT += 1

    tok_scope = _READONLY_PARSE_SCOPE.set(True)
    existing_memo = _SHARED_LEGACY_AUDIT_CACHE.get()
    tok_memo = None
    memo = existing_memo if existing_memo is not None else {}
    if existing_memo is None:
        tok_memo = _SHARED_LEGACY_AUDIT_CACHE.set(memo)
    try:
        yield memo
    finally:
        if tok_memo is not None:
            _SHARED_LEGACY_AUDIT_CACHE.reset(tok_memo)
        _READONLY_PARSE_SCOPE.reset(tok_scope)
        with _PROXY_PATCH_LOCK:
            _SCOPE_RF_REFCOUNT = max(0, _SCOPE_RF_REFCOUNT - 1)
            if _SCOPE_RF_REFCOUNT == 0 and _SAVED_EZDXF_READFILE is not None:
                real_ezdxf.readfile = _SAVED_EZDXF_READFILE  # type: ignore[assignment]
                _SAVED_EZDXF_READFILE = None


def safe_readfile(
    dxf_path: Path | str,
    *,
    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES,
    max_entities: int = DEFAULT_MAX_DXF_ENTITIES,
    max_abs_coord: float = DEFAULT_MAX_ABS_COORD,
    max_insert_cells: int = DEFAULT_MAX_INSERT_ARRAY_CELLS,
) -> Any:
    """Validate DXF file size, binary/ASCII entity count, MINSERT bounds, and coordinate magnitude before reading."""
    import ezdxf

    resolved = Path(dxf_path).expanduser().resolve(strict=True)
    size = resolved.stat().st_size
    if max_input_bytes > 0 and size > max_input_bytes:
        raise DXFBombError(
            f"DXF safety guard blocked {resolved.name}: file size {size} bytes exceeds limit ({max_input_bytes})"
        )
    inspect_dxf_safety_limits(
        resolved,
        max_entities=max_entities,
        max_abs_coord=max_abs_coord,
        max_insert_cells=max_insert_cells,
    )
    if _READONLY_PARSE_SCOPE.get():
        return read_dxf_readonly_cached(resolved)
    return decode_r12_labels(ezdxf.readfile(resolved))
