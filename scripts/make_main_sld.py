#!/usr/bin/env python3
"""CLI wrapper delegating electrical SLD generation to `cad_skill_core.electrical`."""
from __future__ import annotations

import argparse
import json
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
    normalize_bus_topology,
    normalize_level,
    stage_records_with_handles,
    validate_electrical_sld_spec,
)
from cad_skill_core.process import build_process_journal, write_json_atomic  # noqa: E402


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Generate electrical main single-line diagram CAD/PDF files.")
    ap.add_argument("spec", help="JSON specification file")
    ap.add_argument("--outdir", default="output", help="output directory")
    ap.add_argument("--stem", default=None, help="output file stem")
    ap.add_argument("--no-dxf", action="store_true", help="skip DXF output")
    ap.add_argument("--no-pdf", action="store_true", help="skip PDF output")
    ap.add_argument("--no-svg", action="store_true", help="skip SVG output")
    args = ap.parse_args(argv)

    spec_path = Path(args.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        d = draw_diagram(spec)
    except ValueError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    stem = args.stem or default_output_name(spec)
    written = []
    if not args.no_dxf:
        p = outdir / f"{stem}.dxf"
        handles = export_dxf(d, p)
        written.append(p)
        journal = build_process_journal(
            p,
            stage_records_with_handles(d, handles),
            domain="electrical_sld",
            generator="cad_skill_core.electrical.sld",
        )
        jp = write_json_atomic(journal, outdir / f"{stem}.journal.json")
        written.append(jp)
    if not args.no_svg:
        p = outdir / f"{stem}.svg"
        export_svg(d, p)
        written.append(p)
    if not args.no_pdf:
        p = outdir / f"{stem}.pdf"
        export_pdf(d, p)
        written.append(p)
    summary = {
        "written": [str(p) for p in written],
        "width_mm": d.width,
        "height_mm": d.height,
        "entities": len(d.entities),
        "stages": len(d.stages),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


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
