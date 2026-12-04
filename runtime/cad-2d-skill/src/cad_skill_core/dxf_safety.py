"""Shared DXF input-size and anti-DXF-bomb safety limits usable across domain and MCP layers."""

from __future__ import annotations

from pathlib import Path

from cad_skill_core.path_guard import MCPSandboxError

DEFAULT_MAX_INPUT_BYTES = 32 * 1024 * 1024  # 32 MiB guard against oversized uploads/XREFs
DEFAULT_MAX_DXF_ENTITIES = 100_000
DEFAULT_MAX_ABS_COORD = 1.0e8


class DXFBombError(MCPSandboxError):
    """Raised when an input DXF exceeds entity-count or coordinate magnitude safety bounds."""


def inspect_dxf_safety_limits(
    dxf_path: Path,
    *,
    max_entities: int = DEFAULT_MAX_DXF_ENTITIES,
    max_abs_coord: float = DEFAULT_MAX_ABS_COORD,
) -> dict[str, int | float]:
    """Pre-scan an ASCII/UTF-8 DXF for excessive entity count or astronomical coordinates."""

    resolved = Path(dxf_path).resolve(strict=True)
    entity_markers = 0
    max_seen_coord = 0.0
    in_entities_or_blocks = False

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
                upper_val = val.upper()
                if upper_val == "SECTION":
                    prev_was_section_name_code = True
                elif upper_val == "ENDSEC":
                    in_entities_or_blocks = False
                elif in_entities_or_blocks and upper_val not in {"BLOCK", "ENDBLK", "VERTEX", "SEQEND"}:
                    entity_markers += 1
                    if entity_markers > max_entities:
                        raise DXFBombError(
                            f"DXF safety guard blocked {resolved.name}: entity count exceeds limit ({max_entities})"
                        )
            elif in_entities_or_blocks and code in {"10", "20", "30", "11", "21", "31", "40"}:
                try:
                    num = abs(float(val))
                except ValueError:
                    continue
                if num > max_abs_coord:
                    raise DXFBombError(
                        f"DXF safety guard blocked {resolved.name}: coordinate/radius magnitude {num:.3e} exceeds {max_abs_coord:.1e}"
                    )
                if num > max_seen_coord:
                    max_seen_coord = num

    return {"entity_markers": entity_markers, "max_abs_coord": max_seen_coord}
