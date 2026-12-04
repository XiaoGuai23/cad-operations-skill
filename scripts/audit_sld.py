#!/usr/bin/env python3
"""CLI wrapper delegating electrical SLD auditing to `cad_skill_core.electrical.sld`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "runtime" / "cad-2d-skill" / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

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


def audit(
    path: Path,
    expectations: list[tuple[str, int]],
    crossing_limit: int = 40,
    *,
    labels_only: bool = False,
) -> dict[str, Any]:
    return audit_electrical_sld(
        path,
        expectations,
        crossing_limit,
        labels_only=labels_only,
    )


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
    args = parser.parse_args()

    report = audit(args.dxf, args.expect_text, args.crossing_limit, labels_only=args.labels_only)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] in {"passed", "labels_passed_equipment_unverified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
