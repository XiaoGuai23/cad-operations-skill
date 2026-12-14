"""Interactive CAD Annotation Grip Relocation (`DIMENSION`, `LEADER`, `TEXT`, `MTEXT`).

Allows Studio's `✋ 夹点微调` tool to drag a dimension text midpoint, leader landing vertex, or text label
to a new world `(x, y)` position while strictly preserving nominal dimension measurement, layer/style
metadata, DXF audit validity, and zero collateral changes on untouched entities.
"""

from __future__ import annotations

from math import hypot, isclose, isfinite
import os
from pathlib import Path
import tempfile
from typing import Any

from ezdxf.entities.dimstyleoverride import DimStyleOverride

from cad_skill_core.dxf_safety import DEFAULT_MAX_ABS_COORD, read_dxf_private

from .common import RevisionError, compare_untouched, save_revision_candidate, sha256_file, snapshot_modelspace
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
    try:
        tx, ty = float(target_xy[0]), float(target_xy[1])
    except (TypeError, ValueError, IndexError) as exc:
        raise RevisionError(f"无效的目标坐标 target_xy={target_xy!r}") from exc
    if not (isfinite(tx) and isfinite(ty)):
        raise RevisionError(f"目标坐标必须为有限数值：{target_xy!r}")
    if abs(tx) > DEFAULT_MAX_ABS_COORD or abs(ty) > DEFAULT_MAX_ABS_COORD:
        raise RevisionError(
            f"目标坐标超出安全范围（最大绝对值 {DEFAULT_MAX_ABS_COORD:.1e}）：({tx}, {ty})"
        )

    src = Path(source_dxf).expanduser().resolve(strict=True)
    current_sha = sha256_file(src)
    if expected_sha256 and expected_sha256.lower() != current_sha.lower():
        raise RevisionError("图纸版本哈希已变化，请刷新画布后再拖拽标注夹点。")

    doc = read_dxf_private(src)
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
            except Exception as exc:
                raise RevisionError(f"标注 #{hu} 夹点重绘失败，已中止修改：{exc}") from exc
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
            ext_v = live_ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
            ex, ey, ez = float(ext_v[0]), float(ext_v[1]), float(ext_v[2])
            is_wcs = abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0
            old_ins = live_ent.dxf.insert
            if is_wcs:
                ocs_target = (tx, ty, float(old_ins.z))
            else:
                ocs = live_ent.ocs()
                wcs_cur = ocs.to_wcs(old_ins)
                ocs_v = ocs.from_wcs((tx, ty, float(wcs_cur.z)))
                ocs_target = (float(ocs_v.x), float(ocs_v.y), float(ocs_v.z))

            if halign in {3, 5}:
                # ALIGNED (3) and FIT (5) span between `insert` and `align_point` and expose their midpoint as the grip!
                if live_ent.dxf.hasattr("align_point"):
                    old_ap = live_ent.dxf.align_point
                    anc_x = 0.5 * (float(old_ins.x) + float(old_ap.x))
                    anc_y = 0.5 * (float(old_ins.y) + float(old_ap.y))
                    anc_z = 0.5 * (float(old_ins.z) + float(old_ap.z))
                else:
                    anc_x, anc_y, anc_z = float(old_ins.x), float(old_ins.y), float(old_ins.z)
                dx = ocs_target[0] - anc_x
                dy = ocs_target[1] - anc_y
                dz = ocs_target[2] - anc_z
                live_ent.dxf.insert = (float(old_ins.x) + dx, float(old_ins.y) + dy, float(old_ins.z) + dz)
                if live_ent.dxf.hasattr("align_point"):
                    old_ap = live_ent.dxf.align_point
                    live_ent.dxf.align_point = (
                        float(old_ap.x) + dx,
                        float(old_ap.y) + dy,
                        float(old_ap.z) + dz,
                    )
            else:
                live_ent.dxf.insert = ocs_target
                if halign != 0 or valign != 0 or live_ent.dxf.hasattr("align_point"):
                    live_ent.dxf.align_point = ocs_target
        elif dtype == "MTEXT":
            live_ent.dxf.insert = (tx, ty, float(live_ent.dxf.insert.z))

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
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_p.stem}-", suffix=".tmp.dxf", dir=out_p.parent)
    os.close(fd)
    tmp_p = Path(tmp_name)
    try:
        save_revision_candidate(doc, tmp_p)
        if dtype == "DIMENSION":
            rb_doc = read_dxf_private(tmp_p)
            rb_ent = rb_doc.entitydb.get(hu)
            if rb_ent is None or not rb_ent.dxf.hasattr("text_midpoint"):
                raise RevisionError(f"标注 #{hu} 保存回读校验失败：未找到标注文字中点")
            tm_wcs = rb_ent.ocs().to_wcs(rb_ent.dxf.text_midpoint)
            dist = hypot(float(tm_wcs.x) - tx, float(tm_wcs.y) - ty)
            if dist > 0.5:
                raise RevisionError(
                    f"标注 #{hu}（dimtype={rb_ent.dimtype}）不支持自由重定位文字夹点："
                    f"回读位置 ({tm_wcs.x:.2f}, {tm_wcs.y:.2f}) 未移动到目标 ({tx:.2f}, {ty:.2f})"
                )
        os.replace(tmp_p, out_p)
    except Exception:
        tmp_p.unlink(missing_ok=True)
        raise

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
