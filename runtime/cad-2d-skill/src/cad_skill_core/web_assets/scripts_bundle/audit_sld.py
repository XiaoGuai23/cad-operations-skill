#!/usr/bin/env python3
"""CLI wrapper delegating electrical SLD auditing to `cad_skill_core.electrical.sld`."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "runtime" / "cad-2d-skill" / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from cad_skill_core.electrical.diagram_engine import _print_cli_json  # noqa: E402
from cad_skill_core.electrical.sld import (  # noqa: E402
    audit_electrical_sld,
    find_axis_crossings,
    parse_sld_expectation,
)


def parse_expectation(raw: str) -> tuple[str, int]:
    try:
        return parse_sld_expectation(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_box_csv(raw: str) -> tuple[float, float, float, float]:
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(f"expected x0,y0,x1,y1, got {raw!r}")
    try:
        vals = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid numeric box {raw!r}") from exc
    return vals[0], vals[1], vals[2], vals[3]


def audit(
    path: Path | str | Any,
    expectations: Sequence[tuple[str, int] | str] = (),
    crossing_limit: int = 40,
    *,
    expect_text: Sequence[tuple[str, int] | str] | None = None,
    dxf_doc: Any | None = None,
    labels_only: bool = False,
    expected_transformers: int | None = None,
    expected_transformer_count: int | None = None,
    expected_topology: str | Sequence[str] | None = None,
    visual_gate: bool = False,
    inner_border: Sequence[float] | None = None,
    titleblock_zone: Sequence[float] | None = None,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
) -> dict[str, Any]:
    return audit_electrical_sld(
        path,
        expectations,
        crossing_limit,
        expect_text=expect_text,
        dxf_doc=dxf_doc,
        labels_only=labels_only,
        expected_transformers=expected_transformers,
        expected_transformer_count=expected_transformer_count,
        expected_topology=expected_topology,
        visual_gate=visual_gate,
        inner_border=inner_border,
        titleblock_zone=titleblock_zone,
        emit_redline_dxf_path=emit_redline_dxf_path,
        emit_redline_png_path=emit_redline_png_path,
    )


def _normalize_cli_topology(raw_list: list[str] | None) -> str | list[str] | None:
    if not raw_list:
        return None
    tokens: list[str] = []
    for item in raw_list:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    if not tokens:
        return None
    return tokens[0] if len(tokens) == 1 else tokens


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit a generated SLD DXF file")
    parser.add_argument("dxf", type=Path, help="DXF file to audit")
    parser.add_argument(
        "--expect-text",
        action="append",
        default=[],
        type=parse_expectation,
        metavar="PATTERN=COUNT",
        help="Require a text pattern to occur COUNT times; can be repeated",
    )
    parser.add_argument(
        "--labels-only",
        action="store_true",
        help="Only count text labels and report equipment as unverified",
    )
    parser.add_argument("--crossing-limit", type=int, default=40)
    parser.add_argument(
        "--expected-transformers",
        type=int,
        default=None,
        help="Require at least N main transformer symbols in the SLD",
    )
    parser.add_argument(
        "--expected-transformer-count",
        type=int,
        default=None,
        help="Alias for --expected-transformers",
    )
    parser.add_argument(
        "--expected-topology",
        action="append",
        default=None,
        help="Expected busbar topology (single/sectionalized/double/inner_bridge/outer_bridge/one_and_half); repeatable or comma-separated",
    )
    parser.add_argument(
        "--visual-gate",
        action="store_true",
        help="Run cross-discipline visual containment & overlap gate alongside SLD topology checks",
    )
    parser.add_argument(
        "--inner-border",
        type=_parse_box_csv,
        default=None,
        metavar="X0,Y0,X1,Y1",
        help="Optional explicit inner frame bounding box in mm for visual gate",
    )
    parser.add_argument(
        "--titleblock-zone",
        type=_parse_box_csv,
        default=None,
        metavar="X0,Y0,X1,Y1",
        help="Optional explicit titleblock exclusion zone in mm for visual gate",
    )
    parser.add_argument(
        "--emit-redline-dxf",
        type=Path,
        default=None,
        help="Optional output path for QA-REDLINE-DIAG diagnostic DXF when visual gate finds violations",
    )
    parser.add_argument(
        "--emit-redline-png",
        type=Path,
        default=None,
        help="Optional output path for QA-REDLINE-DIAG diagnostic PNG preview when visual gate finds violations",
    )
    args = parser.parse_args()

    report = audit(
        args.dxf,
        args.expect_text,
        args.crossing_limit,
        labels_only=args.labels_only,
        expected_transformers=args.expected_transformers,
        expected_transformer_count=args.expected_transformer_count,
        expected_topology=_normalize_cli_topology(args.expected_topology),
        visual_gate=args.visual_gate,
        inner_border=args.inner_border,
        titleblock_zone=args.titleblock_zone,
        emit_redline_dxf_path=args.emit_redline_dxf,
        emit_redline_png_path=args.emit_redline_png,
    )
    _print_cli_json(report)
    return 0 if report["status"] in {"passed", "labels_passed_equipment_unverified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
