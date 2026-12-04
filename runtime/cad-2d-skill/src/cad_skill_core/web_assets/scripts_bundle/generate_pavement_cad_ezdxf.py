#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI wrapper delegating pavement cross-section DXF generation to `cad_skill_core.civil.pavement`."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "runtime" / "cad-2d-skill" / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from cad_skill_core.civil.pavement import fmt_th, make_pavement_dxf, safe_name  # noqa: E402

DEFAULT_AUTOCAD = os.environ.get("AUTOCAD_EXE", "acad.exe")


def make_dxf(spec: dict[str, Any], outdir: Path) -> Path:
    return make_pavement_dxf(spec, Path(outdir))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("spec")
    ap.add_argument("--out", default="output")
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--acad", default=DEFAULT_AUTOCAD)
    args = ap.parse_args()
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
    dxf = make_dxf(spec, Path(args.out))
    print(dxf)
    if args.open and Path(args.acad).exists():
        subprocess.Popen([args.acad, str(dxf)], cwd=str(Path(args.out).resolve()))
    return 0


__all__ = ["fmt_th", "main", "make_dxf", "safe_name"]


if __name__ == "__main__":
    raise SystemExit(main())
