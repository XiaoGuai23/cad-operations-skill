"""Rebuild or verify the fixed Latin hypercube grid with the project's NumPy."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

SRC = Path(__file__).resolve().parents[1] / "runtime/cad-2d-skill/src"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Write the generated JSON to the source tree.")
    args = parser.parse_args()
    sys.path.insert(0, str(SRC))
    from cad_skill_core.modeling3d import assembly_mates as mates

    expected = SRC / "cad_skill_core/modeling3d/tolerance_lhs.json"
    if mates._LHS_TABLE_PATH.resolve() != expected:
        raise RuntimeError("Unexpected source checkout")
    n = mates._LHS_SIZE
    values = mates._seeded_lhs_columns(n).astype("<f8", copy=False)
    digest = hashlib.sha256(values.tobytes()).hexdigest()
    print(f"{n} columns of {n} samples, float64 SHA-256 {digest}")
    if args.write:
        rows = [json.dumps([int(x) if abs(x) == 1 else float(x) for x in row],
                           separators=(",", ":"), allow_nan=False) for row in values]
        expected.write_text("[\n  " + ",\n  ".join(rows) + "\n]\n", encoding="utf8", newline="\n")
    verified = mates._reference_lhs_columns()
    if verified is None or verified.tobytes() != values.tobytes():
        raise SystemExit("Check the sampling rule, pinned digest and packaged JSON.")


if __name__ == "__main__":
    main()
