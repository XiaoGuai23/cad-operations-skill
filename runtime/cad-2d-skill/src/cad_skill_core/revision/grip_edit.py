"""Interactive CAD Annotation Grip Relocation (`DIMENSION`, `LEADER`, `TEXT`, `MTEXT`).

Allows Studio's `✋ 夹点微调` tool to drag a dimension text midpoint, leader landing vertex, or text label
to a new world `(x, y)` position while strictly preserving nominal dimension measurement, layer/style
metadata, DXF audit validity, and zero collateral changes on untouched entities.
"""

from __future__ import annotations

from math import isclose
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.entities.dimstyleoverride import DimStyleOverride

from .common import RevisionError, compare_untouched, sha256_file, snapshot_modelspace
from .dwg_ecosystem import guard_protected_ecosystem_handles
from .transaction import DocumentCheckpoint


def apply_annotation_grip_drag(
    source_dxf: Path | str,
    output_dxf: Path | str,
    *,
    handle: str,
    target_xy: tuple[float, float],
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Relocate annotation grip of `handle` to `target_xy` in ModelSpace with full transactional safety."""
    src = Path(source_dxf).expanduser().resolve(strict=True)
    current_sha = sha256_file(src)
    if expected_sha256 and expected_sha256.lower() != current_sha.lower():
        raise RevisionError("图纸版本哈希已变化，请刷新画布后再拖拽标注夹点。")

    doc = ezdxf.readfile(src)
    hu = str(handle).strip().upper()
    guard_protected_ecosystem_handles(doc, [hu])

    msp = doc.modelspace()
    by_handle = {str(e.dxf.handle).upper(): e for e in msp if e.is_alive}
    if hu not in by_handle:
        raise RevisionError(f"未在模型空间找到可拖拽标注图元 #{hu}")

    ent = by_handle[hu]
    dtype = ent.dxftype()
    if dtype not in {"DIMENSION", "LEADER", "TEXT", "MTEXT"}:
        raise RevisionError(f"图元 #{hu} ({dtype}) 不支持标注夹点微调（仅支持 DIMENSION / LEADER / TEXT / MTEXT）")

    tx, ty = float(target_xy[0]), float(target_xy[1])
    before_snap = snapshot_modelspace(doc)
    before_meas: float | None = None
    if dtype == "DIMENSION":
        try:
            before_meas = float(ent.get_measurement())
        except Exception:
            before_meas = None

    checkpoint = DocumentCheckpoint(doc)
    try:
        live_ent = doc.entitydb[hu]
        if dtype == "DIMENSION":
            try:
                ovr = DimStyleOverride(live_ent)
                ovr.set_location((tx, ty), leader=False)
                ovr.render()
            except Exception:
                live_ent.dxf.text_midpoint = (tx, ty, 0.0)
                raw_dt = int(live_ent.dxf.get("dimtype", 0) or 0)
                live_ent.dxf.dimtype = raw_dt | 128
            if before_meas is not None:
                after_meas = float(live_ent.get_measurement())
                if not isclose(before_meas, after_meas, rel_tol=1e-5, abs_tol=1e-4):
                    raise RevisionError(
                        f"拖拽标注夹点不能改变真实几何测量值（原值 {before_meas:.4f} vs {after_meas:.4f}）"
                    )
        elif dtype == "LEADER":
            verts = list(live_ent.vertices)
            if len(verts) < 2:
                raise RevisionError(f"引线 #{hu} 顶点不足，无法微调")
            verts[-1] = (tx, ty, 0.0)
            live_ent.set_vertices(verts)
        elif dtype == "TEXT":
            halign = int(live_ent.dxf.get("halign", 0) or 0)
            valign = int(live_ent.dxf.get("valign", 0) or 0)
            live_ent.dxf.insert = (tx, ty, 0.0)
            if halign != 0 or valign != 0 or live_ent.dxf.hasattr("align_point"):
                live_ent.dxf.align_point = (tx, ty, 0.0)
        elif dtype == "MTEXT":
            live_ent.dxf.insert = (tx, ty, 0.0)

        aud = doc.audit()
        if aud.has_errors:
            raise RevisionError(f"夹点微调后 DXF 审计未通过（{len(aud.errors)} 项错误）")

        after_snap = snapshot_modelspace(doc)
        untouched_diffs = compare_untouched(before_snap, after_snap, {hu}, 1e-4)
        if untouched_diffs:
            raise RevisionError(f"夹点微调误触了未授权图元：{untouched_diffs[:5]}")
    except Exception:
        checkpoint.restore()
        raise

    out_p = Path(output_dxf).expanduser().resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(out_p)
    return {
        "status": "applied",
        "action": "grip_drag_annotation",
        "handle": hu,
        "dxftype": dtype,
        "target_xy": [round(tx, 3), round(ty, 3)],
        "baseline_sha256": current_sha,
        "output_path": str(out_p),
        "output_sha256": sha256_file(out_p),
        "summary_zh": f"已将 {dtype} #{hu} 夹点平滑避让至 ({tx:.2f}, {ty:.2f}) mm（标称尺寸零变化）",
    }
