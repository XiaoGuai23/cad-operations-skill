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
_COORD_CODES_STR = frozenset(str(c) for c in _COORD_CODES_INT)
_INSERT_SCALE_CODES_STR = frozenset(str(c) for c in _INSERT_SCALE_CODES_INT)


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


def _inspect_binary_dxf(
    resolved: Path,
    data: bytes,
    *,
    max_entities: int,
    max_abs_coord: float,
    max_insert_cells: int,
) -> dict[str, int | float]:
    from ezdxf.lldxf.tagger import binary_tags_loader

    entity_markers = 0
    max_seen_coord = 0.0
    in_entities_or_blocks = False
    prev_was_section_name_code = False
    current_entity = ""
    ins_cols = 1
    ins_rows = 1
    ins_col_sp = 0.0
    ins_row_sp = 0.0

    try:
        tag_iter = binary_tags_loader(data, errors="surrogateescape")
        for tag in tag_iter:
            code = int(tag.code)
            val = tag.value

            if code == 2 and prev_was_section_name_code:
                in_entities_or_blocks = str(val).strip().upper() in {"ENTITIES", "BLOCKS"}
                prev_was_section_name_code = False
                continue
            prev_was_section_name_code = False

            if code == 0:
                if current_entity == "INSERT" and (ins_cols > 1 or ins_rows > 1):
                    _check_insert_array_state(
                        filename=resolved.name,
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
                current_entity = ""
                ins_cols = 1
                ins_rows = 1
                ins_col_sp = 0.0
                ins_row_sp = 0.0

                upper_val = str(val).strip().upper()
                if upper_val == "SECTION":
                    prev_was_section_name_code = True
                elif upper_val == "ENDSEC":
                    in_entities_or_blocks = False
                elif in_entities_or_blocks and upper_val not in {"BLOCK", "ENDBLK", "VERTEX", "SEQEND"}:
                    current_entity = upper_val
                    entity_markers += 1
                    if entity_markers > max_entities:
                        raise DXFBombError(
                            f"DXF safety guard blocked {resolved.name}: entity count exceeds limit ({max_entities})"
                        )
            elif in_entities_or_blocks:
                if current_entity == "INSERT" and code in {70, 71}:
                    try:
                        cnt = max(1, abs(int(val)))
                    except (TypeError, ValueError):
                        cnt = 1
                    if code == 70:
                        ins_cols = cnt
                    else:
                        ins_rows = cnt
                    _check_insert_array_state(
                        filename=resolved.name,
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
                                filename=resolved.name,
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
                            filename=resolved.name,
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
                                    filename=resolved.name,
                                    ins_cols=ins_cols,
                                    ins_rows=ins_rows,
                                    ins_col_sp=ins_col_sp,
                                    ins_row_sp=ins_row_sp,
                                    entity_markers=entity_markers,
                                    max_entities=max_entities,
                                    max_abs_coord=max_abs_coord,
                                    max_insert_cells=max_insert_cells,
                                )
        if current_entity == "INSERT" and (ins_cols > 1 or ins_rows > 1):
            _check_insert_array_state(
                filename=resolved.name,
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
    except DXFBombError:
        raise
    except Exception as exc:
        raise DXFBombError(f"DXF safety guard blocked {resolved.name}: malformed binary DXF ({exc})") from exc

    return {"entity_markers": entity_markers, "max_abs_coord": max_seen_coord}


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

    entity_markers = 0
    max_seen_coord = 0.0
    in_entities_or_blocks = False
    current_entity = ""
    ins_cols = 1
    ins_rows = 1
    ins_col_sp = 0.0
    ins_row_sp = 0.0

    # Fast line-pair scan before full DOM materialization
    with resolved.open("r", encoding="utf-8", errors="replace") as stream:
        prev_was_section_name_code = False
        while True:
            code_line = stream.readline()
            if not code_line:
                break
            val_line = stream.readline()
            if not val_line:
                break
            code = code_line.strip()
            val = val_line.strip()

            if code == "2" and prev_was_section_name_code:
                in_entities_or_blocks = val.upper() in {"ENTITIES", "BLOCKS"}
                prev_was_section_name_code = False
                continue
            prev_was_section_name_code = False

            if code == "0":
                if current_entity == "INSERT" and (ins_cols > 1 or ins_rows > 1):
                    _check_insert_array_state(
                        filename=resolved.name,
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
                current_entity = ""
                ins_cols = 1
                ins_rows = 1
                ins_col_sp = 0.0
                ins_row_sp = 0.0

                upper_val = val.upper()
                if upper_val == "SECTION":
                    prev_was_section_name_code = True
                elif upper_val == "ENDSEC":
                    in_entities_or_blocks = False
                elif in_entities_or_blocks and upper_val not in {"BLOCK", "ENDBLK", "VERTEX", "SEQEND"}:
                    current_entity = upper_val
                    entity_markers += 1
                    if entity_markers > max_entities:
                        raise DXFBombError(
                            f"DXF safety guard blocked {resolved.name}: entity count exceeds limit ({max_entities})"
                        )
            elif in_entities_or_blocks:
                if current_entity == "INSERT" and code in {"70", "71"}:
                    try:
                        cnt = max(1, abs(int(val)))
                    except ValueError:
                        cnt = 1
                    if code == "70":
                        ins_cols = cnt
                    else:
                        ins_rows = cnt
                    _check_insert_array_state(
                        filename=resolved.name,
                        ins_cols=ins_cols,
                        ins_rows=ins_rows,
                        ins_col_sp=ins_col_sp,
                        ins_row_sp=ins_row_sp,
                        entity_markers=entity_markers,
                        max_entities=max_entities,
                        max_abs_coord=max_abs_coord,
                        max_insert_cells=max_insert_cells,
                    )
                elif code in _COORD_CODES_STR or (current_entity == "INSERT" and code in _INSERT_SCALE_CODES_STR):
                    try:
                        num = float(val)
                    except ValueError:
                        continue
                    max_seen_coord = _check_coord_magnitude(
                        num,
                        filename=resolved.name,
                        max_abs_coord=max_abs_coord,
                        max_seen_coord=max_seen_coord,
                    )
                    if current_entity == "INSERT":
                        if code == "44":
                            ins_col_sp = num
                        elif code == "45":
                            ins_row_sp = num
                        if ins_cols > 1 or ins_rows > 1:
                            _check_insert_array_state(
                                filename=resolved.name,
                                ins_cols=ins_cols,
                                ins_rows=ins_rows,
                                ins_col_sp=ins_col_sp,
                                ins_row_sp=ins_row_sp,
                                entity_markers=entity_markers,
                                max_entities=max_entities,
                                max_abs_coord=max_abs_coord,
                                max_insert_cells=max_insert_cells,
                            )

    if current_entity == "INSERT" and (ins_cols > 1 or ins_rows > 1):
        _check_insert_array_state(
            filename=resolved.name,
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

    return {"entity_markers": entity_markers, "max_abs_coord": max_seen_coord}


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
