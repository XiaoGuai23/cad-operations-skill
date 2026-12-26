"""Compatibility entry for installed skills and the offline installer probe."""
from cad_skill_core.cad_cn import LAYERS, main, run

__all__ = ["LAYERS", "main", "run"]

if __name__ == "__main__":
    raise SystemExit(main())
