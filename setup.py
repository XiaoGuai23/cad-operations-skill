"""Use the same optional extension configuration as the runtime distribution."""

from pathlib import Path
import runpy


root = Path(__file__).resolve().parent
entry = root / "runtime" / "cad-2d-skill" / "setup.py"
if Path.cwd().resolve() != root or entry.resolve(strict=True) != entry:
    raise RuntimeError("Build the project from its own directory using the bundled runtime setup.py")
runpy.run_path(str(entry), run_name="__main__")
