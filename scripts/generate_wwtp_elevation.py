#!/usr/bin/env python3
"""Cross-platform CLI entrypoint to generate parametric WWTP hydraulic & sludge elevation CAD sheets.

Example (works on macOS, Linux, and Windows with zero PYTHONPATH setup):
  python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence


def _bootstrap() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    src_dir = repo_root / "runtime" / "cad-2d-skill" / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))


def main(argv: Sequence[str] | None = None) -> int:
    _bootstrap()
    from cad_skill_core.environmental import generate_wwtp_hydraulic_bundle

    parser = argparse.ArgumentParser(description="Generate audited parametric WWTP hydraulic elevation DXF/PNG sheets.")
    parser.add_argument("spec_path", nargs="?", type=Path, default=None, help="Optional WWTP JSON specification file.")
    parser.add_argument("--out", type=Path, default=Path("output/wwtp"), dest="output_dir")
    parser.add_argument("--stem", default="wwtp_hydraulic_elevation")
    parser.add_argument("--capacity", type=float, default=None, help="Override design capacity (m3/d).")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(list(argv) if argv is not None else None)

    spec = (
        json.loads(args.spec_path.read_text(encoding="utf-8-sig"))
        if args.spec_path is not None
        else {}
    )
    if args.capacity is not None:
        spec["capacity_m3_d"] = args.capacity

    res = generate_wwtp_hydraulic_bundle(spec, args.output_dir, stem=args.stem)
    res.pop("preview_png_path", None)
    print(json.dumps(res, ensure_ascii=False, indent=2 if not args.as_json else None))
    return 0 if res["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
