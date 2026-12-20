"""Keep projection workspaces and published drawings separate from previous runs."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

import ezdxf

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.task import _reject_reparse_chain


def _output_directory(path: Path) -> Path:
    directory = path.expanduser().absolute()
    _reject_reparse_chain(directory, stop=None)
    directory.mkdir(parents=True, exist_ok=True)
    _reject_reparse_chain(directory, stop=None)
    return directory.resolve(strict=True)


def reserve_sheet_task(output_dir: Path | str) -> Path:
    """Claim a fresh task atomically, retaining the original paths on first use."""
    root = _output_directory(Path(output_dir))
    if not any(os.path.lexists(root / f"projected_2d.{ext}") for ext in ("dxf", "svg", "png")):
        task = root / "hlr_task"
        try:
            task.mkdir(mode=0o700)
            return task
        except FileExistsError:
            pass
    task = Path(mkdtemp(prefix="projection-", dir=root)) / "hlr_task"
    task.mkdir(mode=0o700)
    return task


def publish_projection_dxf(doc: ezdxf.document.Drawing, output: Path) -> Path:
    """Reopen the staged DXF before publishing under a non-overwriting name."""
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe

    if os.name == "nt" and (":" in output.name or output.is_reserved()):
        raise ValueError(f"invalid projection output filename: {output.name!r}")
    parent = _output_directory(output.parent)
    with TemporaryDirectory(prefix=".step-hlr-", dir=parent) as temporary:
        staged = Path(temporary) / "views.dxf"
        save_dxf(doc, staged)
        errors = ezdxf.readfile(staged).audit().errors
        if errors:
            raise RuntimeError(f"saved HLR DXF failed audit with {len(errors)} error(s)")
        return _publish_output_safe(staged, parent / output.name)
