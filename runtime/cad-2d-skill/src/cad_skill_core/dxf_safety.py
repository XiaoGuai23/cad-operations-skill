"""Shared DXF input-size and anti-DXF-bomb safety limits usable across domain and MCP layers."""

from __future__ import annotations

from math import isfinite
from pathlib import Path
from typing import Any

from cad_skill_core.path_guard import MCPSandboxError

BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
DEFAULT_MAX_INPUT_BYTES = 32 * 1024 * 1024  # 32 MiB guard against oversized uploads/XREFs
DEFAULT_MAX_DXF_ENTITIES = 100_000
DEFAULT_MAX_ABS_COORD = 1.0e8
DEFAULT_MAX_INSERT_ARRAY_CELLS = 10_000

_COORD_CODES_INT = frozenset({10, 20, 30, 11, 21, 31, 12, 22, 32, 13, 23, 33, 14, 24, 34, 40, 44, 45})
_INSERT_SCALE_CODES_INT = frozenset({41, 42, 43})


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
    return bool(block_cf and block_cf.startswith(("*model_space", "*paper_space")))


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
    max_seen_coord = 0.0
    current_section = ""
    prev_was_section_name_code = False
    awaiting_block_name = False
    current_block_cf: str | None = None
    current_entity = ""
    ins_target_cf = ""
    ins_cols = 1
    ins_rows = 1
    ins_col_sp = 0.0
    ins_row_sp = 0.0

    block_direct_prims: dict[str, int] = {}
    block_edges: dict[str, list[tuple[str, int]]] = {}
    top_direct_prims = 0
    top_edges: list[tuple[str, int]] = []

    def _flush_pending_insert() -> None:
        nonlocal entity_markers
        if current_entity != "INSERT":
            return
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

    for code, val in tag_iter:
        if code == 2 and prev_was_section_name_code:
            sec_up = str(val).strip().upper()
            current_section = sec_up if sec_up in {"ENTITIES", "BLOCKS"} else ""
            prev_was_section_name_code = False
            awaiting_block_name = False
            current_block_cf = None
            continue
        prev_was_section_name_code = False

        if code == 0:
            _flush_pending_insert()
            awaiting_block_name = False
            current_entity = ""
            ins_target_cf = ""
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
            if awaiting_block_name and code in {2, 3}:
                b_cf = str(val).strip().casefold()
                if b_cf:
                    current_block_cf = b_cf
                    if not _is_layout_space_block(b_cf):
                        block_direct_prims.setdefault(b_cf, 0)
                        block_edges.setdefault(b_cf, [])
                    awaiting_block_name = False
            elif current_entity == "INSERT" and code == 2 and not ins_target_cf:
                ins_target_cf = str(val).strip().casefold()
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
            elif code in _COORD_CODES_INT or (current_entity == "INSERT" and code in _INSERT_SCALE_CODES_INT):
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

    _flush_pending_insert()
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
        prefix = bstream.read(len(BINARY_DXF_SENTINEL))
        if prefix == BINARY_DXF_SENTINEL:
            data = prefix + bstream.read()
            return _inspect_binary_dxf(
                resolved,
                data,
                max_entities=max_entities,
                max_abs_coord=max_abs_coord,
                max_insert_cells=max_insert_cells,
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
    with resolved.open("r", encoding="utf-8", errors="replace") as stream:
        return _scan_dxf_tag_stream(
            _ascii_pairs(stream),
            filename=resolved.name,
            max_entities=max_entities,
            max_abs_coord=max_abs_coord,
            max_insert_cells=max_insert_cells,
        )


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
    return ezdxf.readfile(resolved)
