"""Partial DXF files and PNG frames "up to stage k" of a process journal."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

import ezdxf

from cad_skill_core.dxf_safety import read_dxf_private
from cad_skill_core.revision.common import sha256_file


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
    *,
    create_only: bool = False,
    previous_sha256: str | None = None,
) -> dict[str, Any]:
    """Write a DXF containing only stages ``0..upto_index``; written atomically (tmp + replace).

    Atomic replacement matters for watched-DXF live sessions: a viewer polling the
    file never reads a half-written drawing. Only replace a prior frame when
    the caller provides the SHA-256 returned for that frame.
    """

    src = Path(dxf_path).resolve(strict=True)
    raw = Path(out_path).expanduser()
    if raw.is_symlink():
        raise ValueError("Replay output cannot be a symlink")
    out = raw.resolve()
    if src == out or (out.exists() and src.samefile(out)):
        raise ValueError("Replay output must be a different file from the source DXF")
    digest = journal.get("dxf_sha256")
    if digest is not None:
        digest = str(digest).lower()
    if digest is not None and sha256_file(src) != digest:
        raise ValueError("Replay journal no longer matches the source DXF hash")
    out.parent.mkdir(parents=True, exist_ok=True)
    keep, _ = _handles_upto(journal, upto_index)
    # Entity deletion and saveas must never change a shared read-only Drawing.
    # For R12, re-encoding a decoded U+00D8 in a GBK file can write a
    # literal Python escape instead of the original DXF Unicode sequence.
    doc = read_dxf_private(src, preserve_escapes=True)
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
            # R12 inputs can omit handles. Persist the reader-assigned values
            # in the subset so reopening it cannot renumber surviving entities.
            if doc.dxfversion == ezdxf.DXF12:
                doc.header["$HANDLING"] = 1
            doc.saveas(tmp)
        saved = {ent.dxf.handle.upper() for ent in read_dxf_private(tmp).modelspace()}
        if saved != keep:
            raise ValueError("Saved replay frame does not match the journal's entity handles")
        if digest is not None and sha256_file(tmp if final_stage else src) != digest:
            raise ValueError("Source DXF changed while preparing the replay frame")
        frame_sha256 = sha256_file(tmp)
        if create_only or previous_sha256 is None:
            # Never truncate a pre-existing drawing, even if it appeared during rendering.
            try:
                if os.name == "nt":
                    os.rename(tmp, out)  # Windows rename fails if the target exists.
                else:
                    os.link(tmp, out)
            except FileExistsError as exc:
                raise ValueError("Choose a new watched DXF path; this file already exists") from exc
        else:
            if (
                out.is_symlink() or not out.is_file() or out.stat().st_nlink != 1
                or sha256_file(out) != previous_sha256
            ):
                raise ValueError("The watched DXF changed outside this replay")
            os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": str(out), "kept": len(saved), "removed": removed, "upto_index": int(upto_index),
            "sha256": frame_sha256}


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
    stem = f"stage_{k + 1:02d}"
    if any(os.path.lexists(out / (stem + suffix)) for suffix in (".dxf", ".png", "_preview")):
        stem += "-" + uuid4().hex
    partial = write_partial_dxf(dxf_path, journal, k, out / f"{stem}.dxf", create_only=True)
    prev_dir = out / f"{stem}_preview"
    font_map = build_auto_style_font_map(Path(partial["path"]))
    if render_lock is not None:
        with render_lock:
            rep = preview_file(Path(partial["path"]), prev_dir, font_map=font_map)
    else:
        rep = preview_file(Path(partial["path"]), prev_dir, font_map=font_map)
    png: Path | None = None
    if rep.get("images"):
        src_png = prev_dir / rep["images"][0]
        png = out / f"{stem}.png"
        with src_png.open("rb") as source, png.open("xb") as target:
            shutil.copyfileobj(source, target)
    st = stages[k]
    return {
        "stage_index": k,
        "stage_id": st.get("id"),
        "stage_title": st.get("title"),
        "stages_total": len(stages),
        "partial_dxf_path": partial["path"],
        "png_path": str(png) if png else None,
    }
