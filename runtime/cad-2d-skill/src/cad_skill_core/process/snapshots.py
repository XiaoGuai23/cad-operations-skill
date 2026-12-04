"""Partial DXF files and PNG frames "up to stage k" of a process journal."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from typing import Any

import ezdxf


def _handles_upto(journal: dict[str, Any], upto_index: int) -> tuple[set[str], set[str]]:
    stages = journal.get("stages", [])
    if not stages:
        raise ValueError("journal has no stages")
    k = max(0, min(int(upto_index), len(stages) - 1))
    keep: set[str] = set()
    for st in stages[: k + 1]:
        keep.update(str(h).upper() for h in st.get("handles", []))
    current = {str(h).upper() for h in stages[k].get("handles", [])}
    return keep, current


def write_partial_dxf(
    dxf_path: Path | str,
    journal: dict[str, Any],
    upto_index: int,
    out_path: Path | str,
) -> dict[str, Any]:
    """Write a DXF containing only stages ``0..upto_index``; written atomically (tmp + replace).

    Atomic replacement matters for watched-DXF live sessions: a viewer polling the
    file never reads a half-written drawing.
    """

    src = Path(dxf_path).resolve(strict=True)
    out = Path(out_path).expanduser().resolve()
    if src == out or (out.exists() and src.samefile(out)):
        raise ValueError("Replay output must be a different file from the source DXF")
    out.parent.mkdir(parents=True, exist_ok=True)
    keep, _ = _handles_upto(journal, upto_index)
    doc = ezdxf.readfile(src)
    msp = doc.modelspace()
    removed = 0
    for ent in list(msp):
        if str(ent.dxf.get("handle", "")).upper() not in keep:
            msp.delete_entity(ent)
            removed += 1
    final_stage = upto_index >= len(journal["stages"]) - 1
    if final_stage and removed:
        raise ValueError("Final replay stage does not cover the current source DXF")
    with NamedTemporaryFile(dir=out.parent, suffix=".dxf", delete=False) as staging:
        tmp = Path(staging.name)
    try:
        if final_stage:
            shutil.copyfile(src, tmp)
        else:
            doc.saveas(tmp)
        saved = {ent.dxf.handle.upper() for ent in ezdxf.readfile(tmp).modelspace()}
        if saved != keep:
            raise ValueError("Saved replay frame does not match the journal's entity handles")
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": str(out), "kept": len(saved), "removed": removed, "upto_index": int(upto_index)}


def render_stage_snapshot(
    dxf_path: Path | str,
    journal: dict[str, Any],
    upto_index: int,
    out_dir: Path | str,
    *,
    render_lock=None,
) -> dict[str, Any]:
    """Render a PNG of the drawing as it stood after stage ``upto_index``."""

    from cad_skill_core.fonts.style_map import build_auto_style_font_map
    from cad_skill_core.revision.preview import preview_file

    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    stages = journal.get("stages", [])
    k = max(0, min(int(upto_index), len(stages) - 1))
    partial = write_partial_dxf(dxf_path, journal, k, out / f"stage_{k + 1:02d}.dxf")
    prev_dir = out / f"stage_{k + 1:02d}_preview"
    shutil.rmtree(prev_dir, ignore_errors=True)
    font_map = build_auto_style_font_map(Path(partial["path"]))
    if render_lock is not None:
        with render_lock:
            rep = preview_file(Path(partial["path"]), prev_dir, font_map=font_map)
    else:
        rep = preview_file(Path(partial["path"]), prev_dir, font_map=font_map)
    png: Path | None = None
    if rep.get("images"):
        src_png = prev_dir / rep["images"][0]
        png = out / f"stage_{k + 1:02d}.png"
        png.write_bytes(src_png.read_bytes())
    st = stages[k]
    return {
        "stage_index": k,
        "stage_id": st.get("id"),
        "stage_title": st.get("title"),
        "stages_total": len(stages),
        "partial_dxf_path": partial["path"],
        "png_path": str(png) if png else None,
    }
