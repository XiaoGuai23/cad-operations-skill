"""Compatibility entry. The runtime launches its own isolated helper directly."""
from cad_skill_core.cad_drivers._libredwg_bylayer import _main, supported

if __name__ == "__main__":
    _main()
