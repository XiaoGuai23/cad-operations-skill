#!/usr/bin/env python3
"""CLI wrapper delegating electrical SLD generation to `cad_skill_core.electrical`."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import List, Optional

_REPO_SRC = Path(__file__).resolve().parents[1] / "runtime" / "cad-2d-skill" / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from cad_skill_core.electrical.diagram_engine import (  # noqa: E402
    SUPPORTED_BUS_TOPOLOGIES,
    BusTopology,
    Diagram,
    Entity,
    default_output_name,
    draw_diagram,
    entity_primitive,
    export_dxf,
    export_pdf,
    export_svg,
    main as _diagram_main,
    normalize_bus_topology,
    normalize_level,
    stage_records_with_handles,
    validate_electrical_sld_spec,
)


def main(argv: Optional[List[str]] = None) -> int:
    return _diagram_main(argv, generator="cad_skill_core.electrical.sld")


__all__ = [
    "BusTopology",
    "Diagram",
    "Entity",
    "SUPPORTED_BUS_TOPOLOGIES",
    "default_output_name",
    "draw_diagram",
    "entity_primitive",
    "export_dxf",
    "export_pdf",
    "export_svg",
    "main",
    "normalize_bus_topology",
    "normalize_level",
    "stage_records_with_handles",
    "validate_electrical_sld_spec",
]


if __name__ == "__main__":
    raise SystemExit(main())
