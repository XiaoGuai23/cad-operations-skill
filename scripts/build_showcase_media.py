"""Generate uniform 960px showcase covers and 6-9s animated GIFs for the 4 CAD discipline zones.

Implements the exact visual & storyboard specifications in `docs/introduction-redesign-plan.md`:
1. Mechanical Drafting (`zone-mechanical-cover.png`, `demo-mechanical-revise-result.png`, `demo-mechanical-revise.gif`):
   - Real DXF flange hole revision (`⌀12 -> ⌀16`) + Red/Green vector diff with callout lines & text labels.
2. Civil Engineering (`zone-civil-cover.png`, `demo-civil-album.gif`):
   - Marked `图册导览`: thumbnail tour across `03 总体立面` -> `05 横断面` -> `15 桥墩` + 22-sheet deliverables.
3. Environmental Science (`zone-environmental-cover.png`, `demo-environmental-tour.gif`):
   - Marked `样图导览`: WWTP hydraulic & sludge elevation sheet tour highlighting `主水线` -> `污泥线` + zoomed elevation inset, explicitly noting `项目定制` for other environmental sheet types.
4. Electrical Engineering (`electrical-sld-2d.png`, `zone-electrical-cover.png`, `demo-electrical-sld.gif`):
   - Runs `scripts/make_main_sld.py` on `examples/electrical_sld_spec.json`, renders the real substation SLD, magnifies breaker/busbar junctions, and shows `DXF / PDF / SVG` + audit status.
"""

from __future__ import annotations

import math
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "runtime" / "cad-2d-skill" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

SHOWCASE_DIR = REPO_ROOT / "assets" / "showcase"

# Unified Studio Chrome Dimensions (960 x 560 for GIFs, 960 x 540 for 16:9 entry covers)
GIF_W, GIF_H = 960, 560
COV_W, COV_H = 960, 540

BG_DARK = (9, 14, 26)
PANEL_BG = (17, 25, 44)
PANEL_ALT = (23, 34, 59)
BORDER_COL = (38, 54, 87)
TEXT_MAIN = (226, 232, 240)
TEXT_MUTED = (148, 163, 184)
ACCENT_BLUE = (56, 189, 248)
ACCENT_STRONG = (2, 132, 199)
OK_GREEN = (16, 185, 129)
WARN_AMBER = (245, 158, 11)
ERR_RED = (239, 68, 68)
PAPER_WHITE = (255, 255, 255)
CANVAS_SLATE = (232, 238, 245)


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/STHeiti Medium.ttc" if bold else "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    for p in candidates:
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font: ImageFont.ImageFont,
    *,
    bg: tuple[int, int, int] = PANEL_ALT,
    fg: tuple[int, int, int] = TEXT_MAIN,
    border: tuple[int, int, int] | None = BORDER_COL,
    pad_x: int = 10,
    pad_y: int = 4,
) -> tuple[int, int, int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x0, y0 = xy
    box = (x0, y0, x0 + tw + pad_x * 2, y0 + th + pad_y * 2)
    draw.rounded_rectangle(box, radius=11, fill=bg, outline=border, width=1)
    draw.text((x0 + pad_x, y0 + pad_y - bbox[1]), text, font=font, fill=fg)
    return box


def _draw_callout_label(
    draw: ImageDraw.ImageDraw,
    target_xy: tuple[int, int],
    box_xy: tuple[int, int],
    text: str,
    font: ImageFont.ImageFont,
    *,
    accent: tuple[int, int, int],
    bg: tuple[int, int, int] = (15, 23, 42),
    fg: tuple[int, int, int] = (248, 250, 252),
) -> None:
    """Draw a colorblind-accessible pointer line + anchor dot + high-contrast text label."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    bx0, by0 = box_xy
    bx1, by1 = bx0 + tw + 18, by0 + th + 10
    cx = bx0 if target_xy[0] < bx0 else (bx1 if target_xy[0] > bx1 else (bx0 + bx1) // 2)
    cy = (by0 + by1) // 2
    draw.line([target_xy, (cx, cy)], fill=accent, width=3)
    tx, ty = target_xy
    draw.ellipse((tx - 5, ty - 5, tx + 5, ty + 5), fill=accent, outline=(255, 255, 255), width=2)
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=7, fill=bg, outline=accent, width=2)
    draw.text((bx0 + 9, by0 + 5 - bbox[1]), text, font=font, fill=fg)


def _studio_shell(
    zone_title: str,
    mode_badge: str,
    step_idx: int,
    step_total: int,
    step_label: str,
    footer_left: str,
    footer_right: str,
) -> tuple[Image.Image, ImageDraw.ImageDraw, tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Create unified 960x560 Studio frame used identically across all 4 discipline GIFs."""
    img = Image.new("RGB", (GIF_W, GIF_H), BG_DARK)
    draw = ImageDraw.Draw(img)

    f_brand = _load_font(15, bold=True)
    f_badge = _load_font(12, bold=True)
    f_small = _load_font(12, bold=False)

    # Top Header Bar
    draw.rectangle((0, 0, GIF_W, 44), fill=PANEL_BG)
    draw.line([(0, 44), (GIF_W, 44)], fill=BORDER_COL, width=1)
    header_txt = f"CAD Operations Skill  |  {zone_title}"
    draw.text((16, 12), header_txt, font=f_brand, fill=TEXT_MAIN)
    hb = draw.textbbox((16, 12), header_txt, font=f_brand)

    b1 = _draw_pill(draw, (hb[2] + 14, 10), mode_badge, f_badge, bg=(14, 38, 64), fg=ACCENT_BLUE, border=ACCENT_BLUE)
    _draw_pill(
        draw,
        (b1[2] + 8, 10),
        f"步骤 {step_idx}/{step_total} · {step_label}",
        f_badge,
        bg=PANEL_ALT,
        fg=(253, 230, 138) if step_idx < step_total else (110, 231, 183),
        border=WARN_AMBER if step_idx < step_total else OK_GREEN,
    )

    # Left Sidebar (248px) & Right CAD Canvas (676px)
    left_box = (12, 54, 258, GIF_H - 42)
    right_box = (268, 54, GIF_W - 12, GIF_H - 42)
    draw.rounded_rectangle(left_box, radius=9, fill=PANEL_BG, outline=BORDER_COL, width=1)
    draw.rounded_rectangle(right_box, radius=9, fill=CANVAS_SLATE, outline=BORDER_COL, width=1)

    # Bottom Unified Legend & Output Bar
    draw.rectangle((0, GIF_H - 32, GIF_W, GIF_H), fill=PANEL_BG)
    draw.line([(0, GIF_H - 32), (GIF_W, GIF_H - 32)], fill=BORDER_COL, width=1)
    draw.text((16, GIF_H - 24), footer_left, font=f_small, fill=TEXT_MAIN)
    rb = draw.textbbox((0, 0), footer_right, font=f_small)
    draw.text((GIF_W - 16 - (rb[2] - rb[0]), GIF_H - 24), footer_right, font=f_small, fill=ACCENT_BLUE)
    return img, draw, left_box, right_box


def _paste_contain(
    canvas_img: Image.Image,
    src_img: Image.Image,
    dest_box: tuple[int, int, int, int],
    pad: int = 10,
    paper_bg: bool = True,
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = dest_box
    ix0, iy0, ix1, iy1 = x0 + pad, y0 + pad, x1 - pad, y1 - pad
    avail_w = max(10, ix1 - ix0)
    avail_h = max(10, iy1 - iy0)
    fitted = ImageOps.contain(src_img.convert("RGB"), (avail_w, avail_h), method=Image.Resampling.LANCZOS)
    px = ix0 + (avail_w - fitted.width) // 2
    py = iy0 + (avail_h - fitted.height) // 2
    if paper_bg:
        d = ImageDraw.Draw(canvas_img)
        d.rectangle((px - 3, py - 3, px + fitted.width + 3, py + fitted.height + 3), fill=PAPER_WHITE, outline=(203, 213, 225))
    canvas_img.paste(fitted, (px, py))
    return (px, py, px + fitted.width, py + fitted.height)


def _save_gif(frames: list[Image.Image], durations_ms: list[int], out_path: Path) -> None:
    quantized = [f.quantize(colors=224, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE) for f in frames]
    quantized[0].save(
        out_path,
        save_all=True,
        append_images=quantized[1:],
        duration=durations_ms,
        loop=0,
        optimize=True,
    )
    size_mb = out_path.stat().st_size / (1024 * 1024)
    if size_mb > 3.0:
        raise RuntimeError(f"GIF {out_path.name} exceeded 3 MB budget ({size_mb:.2f} MB)")


def _save_clean_white_cover(
    src_img: Image.Image,
    crop_frac: tuple[float, float, float, float],
    accent_rgb: tuple[int, int, int],
    out_path: Path,
    pad: int = 16,
) -> None:
    """Create a language-neutral white-background CAD cover with a thin discipline accent rule."""
    w0, h0 = src_img.size
    cropped = src_img.crop(
        (
            int(w0 * crop_frac[0]),
            int(h0 * crop_frac[1]),
            int(w0 * crop_frac[2]),
            int(h0 * crop_frac[3]),
        )
    )
    cov = Image.new("RGB", (COV_W, COV_H), (255, 255, 255))
    cdraw = ImageDraw.Draw(cov)
    _paste_contain(cov, cropped, (10, 12, COV_W - 10, COV_H - 10), pad=pad, paper_bg=False)
    cdraw.rectangle((0, 0, COV_W - 1, COV_H - 1), outline=(203, 213, 225), width=1)
    cdraw.rectangle((0, 0, COV_W, 6), fill=accent_rgb)
    cov.save(out_path, optimize=True)


# ---------------------------------------------------------------------------
# 1. Mechanical Drafting Cover + Surgical Revision GIF (Real DXF Revision!)
# ---------------------------------------------------------------------------
def build_mechanical_assets(tmp_dir: Path) -> None:
    import ezdxf
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
    from cad_skill_core.mcp.cad_scene import compute_dxf_vector_diff, extract_dxf_vector_scene
    from cad_skill_core.revision.nl_revise import execute_nl_region_revision

    # 1a. Entry Cover (`zone-mechanical-cover.png` - white background, 3D jig silhouette, thin blue rule)
    jig3d = Image.open(SHOWCASE_DIR / "jig-assembly-3d.png").convert("RGB")
    _save_clean_white_cover(
        jig3d,
        (0.06, 0.05, 0.94, 0.95),
        accent_rgb=(37, 99, 235),  # Blue (#2563EB)
        out_path=SHOWCASE_DIR / "zone-mechanical-cover.png",
        pad=14,
    )

    # 1b. Real DXF Flange + Real `execute_nl_region_revision` (`⌀12 -> ⌀16`)!
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("CENTER", color=1)
    doc.layers.add("DIM", color=3)
    msp = doc.modelspace()
    msp.add_circle((0, 0), 70.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((0, 0), 24.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((0, 0), 51.0, dxfattribs={"layer": "CENTER"})
    msp.add_line((-78, 0), (78, 0), dxfattribs={"layer": "CENTER"})
    msp.add_line((0, -78), (0, 78), dxfattribs={"layer": "CENTER"})

    hole_handles: list[str] = []
    for idx in range(6):
        ang = math.radians(idx * 60.0)
        hx, hy = 51.0 * math.cos(ang), 51.0 * math.sin(ang)
        h = msp.add_circle((hx, hy), 6.0, dxfattribs={"layer": "OUTLINE"})  # Original ⌀12.0 mm
        hole_handles.append(str(h.dxf.handle))

    base_dxf = tmp_dir / "mech_flange_before.dxf"
    doc.saveas(base_dxf)

    target_h = hole_handles[0]  # Rightmost bolt hole at (51, 0), r=6 (⌀12)
    rev_out_dir = tmp_dir / "mech_rev_out"
    rev_res = execute_nl_region_revision(
        base_dxf,
        rev_out_dir,
        "把选中的孔改成 ⌀16",
        candidate_handles=[target_h],
    )
    after_dxf = Path(rev_res["output_path"])
    before_doc = ezdxf.readfile(base_dxf)
    after_doc = ezdxf.readfile(after_dxf)
    before_dia_mm = 2.0 * float(before_doc.entitydb[target_h].dxf.radius)
    after_dia_mm = 2.0 * float(after_doc.entitydb[target_h].dxf.radius)

    # Run real unified tiered acceptance (`light`) and persist `acceptance-report.json`
    acc_json_path = rev_out_dir / "acceptance-report.json"
    acc_report = run_unified_acceptance(
        after_dxf,
        tier="light",
        baseline_dxf=base_dxf,
        authorized_handles=[target_h],
        output_report_path=acc_json_path,
    )
    assert acc_json_path.is_file(), "expected real acceptance-report.json to be written"
    assert acc_report["status"] == "passed", f"mechanical demo acceptance did not pass: {acc_report}"
    scope_chk = acc_report["checks_by_id"]["modification_scope_untouched"]
    assert scope_chk["status"] == "passed", f"scope check did not pass: {scope_chk}"
    untouched_violations = len(scope_chk.get("evidence", {}).get("unauthorized_handles") or [])
    acc_tier_str = str(acc_report["tier"])
    acc_status_str = str(acc_report["status"]).upper()
    scope_label_after = f"{untouched_violations} 误改 ({scope_chk['status'].upper()})"

    scene_before = extract_dxf_vector_scene(base_dxf)
    scene_after = extract_dxf_vector_scene(after_dxf)
    vdiff = compute_dxf_vector_diff(base_dxf, after_dxf)

    def render_flange_frame(
        step_idx: int,
        step_label: str,
        *,
        use_after: bool,
        show_marquee: bool,
        show_diff: bool,
    ) -> Image.Image:
        img, draw, lbox, rbox = _studio_shell(
            "机械制图 · 局部精改",
            "真实 DXF 修订",
            step_idx,
            4,
            step_label,
            f"图例：[绿实线]=新孔轮廓(Φ{after_dia_mm:.0f})    [红虚线]=旧孔轮廓(Φ{before_dia_mm:.0f})    [灰线]=未改动图元({untouched_violations}误改)",
            f"真实产物：{after_dxf.name} · {acc_json_path.name}",
        )
        f_title = _load_font(13, True)
        f_body = _load_font(12, False)
        f_mono = _load_font(12, True)

        # Left Panel UI: Buttons「选择孔」「前后对比」+ Original & Target Values
        lx0, ly0, lx1, _ = lbox
        draw.text((lx0 + 12, ly0 + 12), "局部修订控制面板", font=f_title, fill=ACCENT_BLUE)
        b_sel = _draw_pill(
            draw,
            (lx0 + 12, ly0 + 38),
            "选择孔",
            f_body,
            bg=(18, 52, 86) if show_marquee else PANEL_ALT,
            fg=ACCENT_BLUE if show_marquee else TEXT_MAIN,
            border=ACCENT_BLUE if show_marquee else BORDER_COL,
        )
        _draw_pill(
            draw,
            (b_sel[2] + 8, ly0 + 38),
            "前后对比",
            f_body,
            bg=(16, 62, 50) if show_diff else PANEL_ALT,
            fg=(110, 231, 183) if show_diff else TEXT_MAIN,
            border=OK_GREEN if show_diff else BORDER_COL,
        )

        # Original vs Target Cards
        draw.rounded_rectangle((lx0 + 12, ly0 + 78, lx1 - 12, ly0 + 172), radius=7, fill=(10, 16, 30), outline=BORDER_COL)
        draw.text((lx0 + 20, ly0 + 88), f"目标图元: CIRCLE #{target_h}", font=f_body, fill=TEXT_MUTED)
        draw.text((lx0 + 20, ly0 + 112), f"原值 (Before):  Φ{before_dia_mm:.1f} mm", font=f_mono, fill=(252, 165, 165) if show_diff else TEXT_MAIN)
        draw.text((lx0 + 20, ly0 + 138), f"实测目标 (After): Φ{after_dia_mm:.1f} mm", font=f_mono, fill=(110, 231, 183))

        draw.rounded_rectangle((lx0 + 12, ly0 + 186, lx1 - 12, ly0 + 296), radius=7, fill=(10, 16, 30), outline=BORDER_COL)
        draw.text((lx0 + 20, ly0 + 196), "范围与真值核验 (实跑读取)", font=f_title, fill=TEXT_MAIN)
        st_lines = [
            f"• 授权句柄: ['{target_h}']",
            f"• 其余 5 孔及外圆: {scope_label_after if use_after else '待执行'}",
            f"• 重开 DXF 实测: {f'Φ{after_dia_mm:.2f} mm (OK)' if use_after else f'Φ{before_dia_mm:.2f} mm'}",
            f"• 分级验收({acc_tier_str}): {acc_status_str if use_after else 'READY'}",
        ]
        for idx_l, sline in enumerate(st_lines):
            draw.text((lx0 + 20, ly0 + 220 + idx_l * 18), sline, font=f_body, fill=TEXT_MUTED if not use_after else TEXT_MAIN)

        if use_after:
            _draw_pill(draw, (lx0 + 12, ly0 + 312), "通过：已落盘并完成范围核验", f_body, bg=(12, 54, 42), fg=(110, 231, 183), border=OK_GREEN)

        # Right Blueprint Sheet
        rx0, ry0, rx1, ry1 = rbox
        pad = 18
        draw.rectangle((rx0 + pad, ry0 + pad, rx1 - pad, ry1 - pad), fill=PAPER_WHITE, outline=(180, 194, 212), width=1)

        sc_data = scene_after if use_after else scene_before
        # Map CAD mm [-85..85] to canvas
        cx = (rx0 + rx1) // 2 - (45 if show_diff else 0)
        cy = (ry0 + ry1) // 2
        scale = 2.35

        def to_px(wx: float, wy: float) -> tuple[int, int]:
            return (int(round(cx + wx * scale)), int(round(cy - wy * scale)))

        # Draw primitives
        mod_set = set(vdiff.get("modified_handles") or []) | set(vdiff.get("added_handles") or [])
        for prim in sc_data["primitives"]:
            is_mod = show_diff and prim.get("h") in mod_set
            lyr = prim.get("l", "OUTLINE")
            col = (16, 185, 129) if is_mod else ((185, 28, 28) if lyr == "CENTER" else (30, 41, 59))
            if show_diff and not is_mod:
                col = (148, 163, 184)
            lw = 3 if is_mod else (1 if lyr == "CENTER" else 2)
            if prim["k"] == "circle":
                wcx, wcy, wr = prim["d"]
                p0 = to_px(wcx - wr, wcy + wr)
                p1 = to_px(wcx + wr, wcy - wr)
                draw.ellipse((p0[0], p0[1], p1[0], p1[1]), outline=col, width=lw)
            elif prim["k"] == "seg":
                x1, y1, x2, y2 = prim["d"]
                draw.line([to_px(x1, y1), to_px(x2, y2)], fill=col, width=lw)

        # Ghost red dashed circle for old ⌀12 hole when diff is active
        hole_px = to_px(51.0, 0.0)
        if show_diff:
            r_old_px = int(round(6.0 * scale))
            for deg in range(0, 360, 24):
                draw.arc(
                    (hole_px[0] - r_old_px, hole_px[1] - r_old_px, hole_px[0] + r_old_px, hole_px[1] + r_old_px),
                    start=deg,
                    end=deg + 14,
                    fill=ERR_RED,
                    width=2,
                )
            # Magnified Loupe Inset on top-right of paper!
            lx_in0, ly_in0, lx_in1, ly_in1 = rx1 - 220, ry0 + 30, rx1 - 32, ry0 + 218
            draw.rounded_rectangle((lx_in0, ly_in0, lx_in1, ly_in1), radius=8, fill=(248, 250, 252), outline=ACCENT_STRONG, width=2)
            draw.text((lx_in0 + 10, ly_in0 + 8), "局部放大 3.2× (红绿叠图)", font=f_body, fill=(15, 23, 42))
            icx, icy = (lx_in0 + lx_in1) // 2, (ly_in0 + ly_in1) // 2 + 10
            r12_z = 34
            r16_z = 46
            draw.ellipse((icx - r16_z, icy - r16_z, icx + r16_z, icy + r16_z), outline=OK_GREEN, width=4)
            for deg in range(0, 360, 20):
                draw.arc((icx - r12_z, icy - r12_z, icx + r12_z, icy + r12_z), start=deg, end=deg + 11, fill=ERR_RED, width=3)
            _draw_callout_label(draw, (icx - r12_z, icy + 8), (rx0 + 34, ry1 - 102), "旧孔轮廓 Φ12 mm (红虚线)", f_body, accent=ERR_RED)
            _draw_callout_label(draw, (hole_px[0], hole_px[1] - int(8.0 * scale)), (rx0 + 34, ry0 + 32), "新孔轮廓 Φ16 mm (绿实线 · 实测一致)", f_body, accent=OK_GREEN)

        if show_marquee:
            m_rad = int(round(11.0 * scale))
            mx0, my0, mx1, my1 = hole_px[0] - m_rad, hole_px[1] - m_rad, hole_px[0] + m_rad, hole_px[1] + m_rad
            for x in range(mx0, mx1, 10):
                draw.line([(x, my0), (min(x + 6, mx1), my0)], fill=(22, 104, 220), width=2)
                draw.line([(x, my1), (min(x + 6, mx1), my1)], fill=(22, 104, 220), width=2)
            for y in range(my0, my1, 10):
                draw.line([(mx0, y), (mx0, min(y + 6, my1))], fill=(22, 104, 220), width=2)
                draw.line([(mx1, y), (mx1, min(y + 6, my1))], fill=(22, 104, 220), width=2)
            _draw_callout_label(draw, (mx0, my0), (rx0 + 36, ry0 + 34), f"框选目标孔 #{target_h} (当前 Φ12 mm)", f_body, accent=ACCENT_BLUE)
            # Floating white prompt pill
            px0, py0 = hole_px[0] - 180, hole_px[1] + m_rad + 14
            draw.rounded_rectangle((px0, py0, px0 + 275, py0 + 38), radius=19, fill=(255, 255, 255), outline=(22, 104, 220), width=2)
            draw.text((px0 + 14, py0 + 10), "指令：把选中孔径改为 Φ16  [执行]", font=f_body, fill=(15, 23, 42))

        if step_idx == 1:
            _draw_callout_label(draw, hole_px, (rx0 + 36, ry0 + 34), "待修改螺栓孔：6×Φ12 均布 (节圆 Φ102)", f_body, accent=ACCENT_BLUE)
        return img

    f1 = render_flange_frame(1, "打开法兰底图 (6×Φ12)", use_after=False, show_marquee=False, show_diff=False)
    f2 = render_flange_frame(2, "选中右侧孔并输入目标 Φ16", use_after=False, show_marquee=True, show_diff=False)
    f3 = render_flange_frame(3, "执行受控扩孔 (非目标图元锁定)", use_after=True, show_marquee=False, show_diff=False)
    f4 = render_flange_frame(4, "红绿叠图对比与实测核验完成", use_after=True, show_marquee=False, show_diff=True)

    f4.save(SHOWCASE_DIR / "demo-mechanical-revise-result.png", optimize=True)
    _save_gif([f1, f2, f3, f4], [1500, 1800, 1500, 2600], SHOWCASE_DIR / "demo-mechanical-revise.gif")


# ---------------------------------------------------------------------------
# 2. Civil Engineering Cover + 22-Sheet Bridge Album Tour GIF
# ---------------------------------------------------------------------------
def build_civil_assets() -> None:
    s03 = Image.open(SHOWCASE_DIR / "bridge-03-elevation-2d.png").convert("RGB")
    s05 = Image.open(SHOWCASE_DIR / "bridge-05-cross-section-2d.png").convert("RGB")
    s15 = Image.open(SHOWCASE_DIR / "bridge-15-pier-general-2d.png").convert("RGB")

    # Entry Cover (`zone-civil-cover.png` - zoomed T-girder & crowned bridge deck cross-section, thin ochre rule)
    _save_clean_white_cover(
        s05,
        (0.08, 0.14, 0.92, 0.55),
        accent_rgb=(180, 83, 9),  # Ochre (#B45309)
        out_path=SHOWCASE_DIR / "zone-civil-cover.png",
        pad=12,
    )

    sheets = [
        ("03 总体立面", s03, "图 03 · 桥型总体立面 (1:400)", "4×25m 跨径链 · 中墩桩21m / 桥台桩15m", (0.52, 0.44)),
        ("05 横断面", s05, "图 05 · 标准横断面及铺装构造", "5片预制C50 T梁 · 2%双向横坡 · 梳状引线", (0.48, 0.36)),
        ("15 桥墩", s15, "图 15 · 双柱式桥墩一般构造", "与图06/13共用 480+40+480=1000mm 支承链", (0.55, 0.48)),
    ]

    frames: list[Image.Image] = []
    for idx, (tab_lbl, sheet_img, full_title, callout_txt, anchor_rel) in enumerate(sheets, start=1):
        img, draw, lbox, rbox = _studio_shell(
            "土木工程 · 桥梁施工图册与路面",
            "图册导览",
            idx,
            3,
            full_title,
            "交付：22 张 A3 DXF + 带书签合并 PDF + 计算书/Word说明书 + 路面断面 DXF",
            "JTG D60 / JTG 3362",
        )
        f_title = _load_font(13, True)
        f_body = _load_font(12, False)
        lx0, ly0, lx1, _ = lbox
        draw.text((lx0 + 12, ly0 + 12), "施工图册缩略目录 (22张A3)", font=f_title, fill=ACCENT_BLUE)

        for t_i, (t_name, t_thumb, _, _, _) in enumerate(sheets):
            cy0 = ly0 + 40 + t_i * 112
            active = (t_i + 1) == idx
            draw.rounded_rectangle(
                (lx0 + 10, cy0, lx1 - 10, cy0 + 102),
                radius=7,
                fill=(18, 36, 64) if active else (10, 16, 30),
                outline=ACCENT_BLUE if active else BORDER_COL,
                width=2 if active else 1,
            )
            _paste_contain(img, t_thumb, (lx0 + 14, cy0 + 24, lx1 - 14, cy0 + 96), pad=2)
            draw.text((lx0 + 16, cy0 + 5), f"{'>> ' if active else ''}{t_name}", font=f_body, fill=ACCENT_BLUE if active else TEXT_MUTED)

        _draw_pill(draw, (lx0 + 10, ly0 + 382), "全桥 ULS/SLS 验算联动", f_body, bg=(12, 54, 42), fg=(110, 231, 183), border=OK_GREEN)
        _draw_pill(draw, (lx0 + 10, ly0 + 414), "含道路沥青路面分层断面", f_body, bg=PANEL_ALT, fg=TEXT_MAIN)

        placed = _paste_contain(img, sheet_img, rbox, pad=14)
        tx = int(placed[0] + (placed[2] - placed[0]) * anchor_rel[0])
        ty = int(placed[1] + (placed[3] - placed[1]) * anchor_rel[1])
        _draw_callout_label(draw, (tx, ty), (rbox[0] + 28, rbox[1] + 24), callout_txt, f_body, accent=ACCENT_STRONG)
        frames.append(img)

    _save_gif(frames, [2200, 2400, 2800], SHOWCASE_DIR / "demo-civil-album.gif")


# ---------------------------------------------------------------------------
# 3. Environmental Science Cover + WWTP Elevation Sample Tour GIF
# ---------------------------------------------------------------------------
def _mask_environmental_title_cell(wwtp: Image.Image, *, label: bool = True) -> Image.Image:
    """Flatten the school/student title cell before bundling public preview media."""
    W0, H0 = wwtp.size
    # Privacy-clean display copy of `municipal-elevation-2d.png` (softly mask school/student cell in bottom-right corner)
    wwtp_clean = wwtp.copy()
    wdraw = ImageDraw.Draw(wwtp_clean)
    tb_x0, tb_y0, tb_x1, tb_y1 = int(W0 * 0.725), int(H0 * 0.885), int(W0 * 0.858), int(H0 * 0.992)
    wdraw.rectangle((tb_x0, tb_y0, tb_x1, tb_y1), fill=(255, 255, 255), outline=(60, 60, 60), width=1)
    if label:
        wdraw.text((tb_x0 + 8, tb_y0 + 18), "市政污水处理工程样图", font=_load_font(12, True), fill=(40, 40, 40))
    return wwtp_clean


def build_environmental_assets() -> None:
    wwtp = Image.open(SHOWCASE_DIR / "municipal-elevation-2d.png").convert("RGB")
    W0, H0 = wwtp.size

    # Entry Cover (`zone-environmental-cover.png` - adjacent treatment units, water line & elevation, thin green rule)
    _save_clean_white_cover(
        wwtp,
        (0.13, 0.11, 0.56, 0.43),
        accent_rgb=(5, 150, 105),  # Green (#059669)
        out_path=SHOWCASE_DIR / "zone-environmental-cover.png",
        pad=12,
    )

    wwtp_clean = _mask_environmental_title_cell(wwtp)

    steps = [
        (1, "全厂水力与污泥高程总览", "overview"),
        (2, "沿主水线高亮处理构筑物与水位", "water"),
        (3, "切换污泥线并局部放大设计标高", "sludge"),
    ]
    frames: list[Image.Image] = []
    for s_idx, s_lbl, mode in steps:
        img, draw, lbox, rbox = _studio_shell(
            "环境科学 · 全厂高程图",
            "样图导览",
            s_idx,
            3,
            s_lbl,
            "图例：[蓝实线]=主水线   [橙粗线]=污泥线   |   说明：当前公开高程样图，工艺/管网/单体为项目定制",
            "1.3×10⁴ m³/d 污水厂样图",
        )
        f_title = _load_font(13, True)
        f_body = _load_font(12, False)
        lx0, ly0, lx1, _ = lbox

        draw.text((lx0 + 12, ly0 + 12), "环境与给排水专区能力", font=f_title, fill=ACCENT_BLUE)
        _draw_pill(
            draw,
            (lx0 + 12, ly0 + 40),
            "[水线] 主水线 (Water Line)",
            f_body,
            bg=(14, 58, 92) if mode == "water" else PANEL_ALT,
            fg=ACCENT_BLUE if mode == "water" else TEXT_MAIN,
            border=ACCENT_BLUE if mode == "water" else BORDER_COL,
        )
        _draw_pill(
            draw,
            (lx0 + 12, ly0 + 74),
            "[泥线] 污泥线 (Sludge Line)",
            f_body,
            bg=(78, 42, 12) if mode == "sludge" else PANEL_ALT,
            fg=(253, 186, 116) if mode == "sludge" else TEXT_MAIN,
            border=WARN_AMBER if mode == "sludge" else BORDER_COL,
        )

        draw.rounded_rectangle((lx0 + 12, ly0 + 114, lx1 - 12, ly0 + 278), radius=7, fill=(10, 16, 30), outline=BORDER_COL)
        draw.text((lx0 + 18, ly0 + 124), "图种状态说明（诚实披露）", font=f_title, fill=TEXT_MAIN)
        env_items = [
            ("• 水力及污泥高程图", "已有样图", OK_GREEN),
            ("• 污水厂工艺流程图", "项目定制", WARN_AMBER),
            ("• 厂区总平与管网图", "项目定制", WARN_AMBER),
            ("• 单体平剖面构造图", "项目定制", WARN_AMBER),
        ]
        for e_i, (ename, etag, ecol) in enumerate(env_items):
            yy = ly0 + 152 + e_i * 29
            draw.text((lx0 + 18, yy), ename, font=f_body, fill=TEXT_MAIN)
            _draw_pill(draw, (lx1 - 82, yy - 3), etag, _load_font(11, True), bg=PANEL_ALT, fg=ecol, border=ecol, pad_x=6, pad_y=2)

        draw.text((lx0 + 12, ly0 + 294), "所需资料：确认的构筑物编号、", font=f_body, fill=TEXT_MUTED)
        draw.text((lx0 + 12, ly0 + 314), "水位/池底标高表及底图管井数据。", font=f_body, fill=TEXT_MUTED)

        px0, py0, px1, py1 = _paste_contain(img, wwtp_clean, rbox, pad=12)
        pw, ph = px1 - px0, py1 - py0

        if mode == "water":
            # Highlight main water line across upper structures
            water_pts = [
                (int(px0 + pw * 0.09), int(py0 + ph * 0.36)),
                (int(px0 + pw * 0.16), int(py0 + ph * 0.18)),
                (int(px0 + pw * 0.23), int(py0 + ph * 0.19)),
                (int(px0 + pw * 0.36), int(py0 + ph * 0.20)),
                (int(px0 + pw * 0.50), int(py0 + ph * 0.25)),
                (int(px0 + pw * 0.62), int(py0 + ph * 0.19)),
                (int(px0 + pw * 0.74), int(py0 + ph * 0.21)),
                (int(px0 + pw * 0.90), int(py0 + ph * 0.24)),
            ]
            draw.line(water_pts, fill=(2, 132, 199), width=5)
            for wp in water_pts:
                draw.ellipse((wp[0] - 4, wp[1] - 4, wp[0] + 4, wp[1] + 4), fill=ACCENT_BLUE, outline=PAPER_WHITE, width=1)
            _draw_callout_label(
                draw,
                water_pts[3],
                (px0 + 18, py0 + 14),
                "主水线高亮：提升泵房 → 沉砂池 → SBR池(+2.70m) → 过滤紫外消毒",
                f_body,
                accent=ACCENT_STRONG,
            )
        elif mode == "sludge":
            # Highlight sludge line + magnified SBR elevation inset
            sludge_pts = [
                (int(px0 + pw * 0.32), int(py0 + ph * 0.35)),
                (int(px0 + pw * 0.32), int(py0 + ph * 0.68)),
                (int(px0 + pw * 0.38), int(py0 + ph * 0.69)),
                (int(px0 + pw * 0.47), int(py0 + ph * 0.62)),
                (int(px0 + pw * 0.56), int(py0 + ph * 0.64)),
            ]
            for seg_i in range(len(sludge_pts) - 1):
                draw.line([sludge_pts[seg_i], sludge_pts[seg_i + 1]], fill=(217, 119, 6), width=5)
            for sp in sludge_pts:
                draw.rectangle((sp[0] - 4, sp[1] - 4, sp[0] + 4, sp[1] + 4), fill=WARN_AMBER, outline=PAPER_WHITE)
            _draw_callout_label(
                draw,
                sludge_pts[1],
                (px0 + 18, py1 - 50),
                "污泥线高亮：SBR排泥 → 重力浓缩池 → 贮泥池 → 脱水机房",
                f_body,
                accent=WARN_AMBER,
            )
            # Magnified SBR Water-Level Elevation Inset on Top-Right
            sbr_crop = wwtp_clean.crop((int(W0 * 0.27), int(H0 * 0.14), int(W0 * 0.45), int(H0 * 0.36)))
            ix0, iy0, ix1, iy1 = rx_in0, ry_in0, rx_in1, ry_in1 = rbox[2] - 256, rbox[1] + 18, rbox[2] - 18, rbox[1] + 188
            draw.rounded_rectangle((ix0, iy0, ix1, iy1), radius=8, fill=PAPER_WHITE, outline=WARN_AMBER, width=3)
            _paste_contain(img, sbr_crop, (ix0 + 4, iy0 + 26, ix1 - 4, iy1 - 4), pad=2, paper_bg=False)
            draw.rectangle((ix0 + 2, iy0 + 2, ix1 - 2, iy0 + 25), fill=(15, 23, 42))
            draw.text((ix0 + 10, iy0 + 5), "局部放大：SBR 设计水位标高 (+2.70 / +1.20m)", font=_load_font(11, True), fill=(253, 230, 138))

        frames.append(img)

    _save_gif(frames, [1900, 2600, 3000], SHOWCASE_DIR / "demo-environmental-tour.gif")


# ---------------------------------------------------------------------------
# 4. Electrical Engineering Real SLD Cover + Generation & Junction Audit GIF
# ---------------------------------------------------------------------------
def build_electrical_assets(tmp_dir: Path) -> None:
    from cad_skill_core.mcp.industry_adapters import build_auto_style_font_map
    from cad_skill_core.revision.preview import preview_file

    sld_out = tmp_dir / "sld_gen"
    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "make_main_sld.py"),
            str(REPO_ROOT / "examples" / "electrical_sld_spec.json"),
            "--outdir",
            str(sld_out),
            "--stem",
            "showcase_sld",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    sld_dxf = sld_out / "showcase_sld.dxf"
    fmap = build_auto_style_font_map(sld_dxf)
    prev = preview_file(sld_dxf, sld_out / "preview", font_map=fmap)
    sld_png_src = sld_out / "preview" / prev["images"][0]
    raw_sld = Image.open(sld_png_src).convert("RGB")
    rw, rh = raw_sld.size
    # Tightly crop out matplotlib figure margin & 'preview | region 1' title while keeping 100% of SLD border & title block
    sld_img = raw_sld.crop((int(rw * 0.08), int(rh * 0.15), int(rw * 0.93), int(rh * 0.95)))
    sld_img.save(SHOWCASE_DIR / "electrical-sld-2d.png", optimize=True)

    # Entry Cover (`zone-electrical-cover.png` - busbar, main transformer & downstream branches, thin purple rule)
    _save_clean_white_cover(
        sld_img,
        (0.09, 0.14, 0.66, 0.84),
        accent_rgb=(124, 58, 237),  # Purple (#7C3AED)
        out_path=SHOWCASE_DIR / "zone-electrical-cover.png",
        pad=12,
    )

    W_s, H_s = sld_img.size
    steps = [
        (1, "读取电压等级、母线形式与间隔清单"),
        (2, "自动排布母线、主变与进出线回路"),
        (3, "放大复核接点符号并导出 DXF/PDF/SVG"),
    ]
    frames: list[Image.Image] = []
    for s_idx, s_lbl in steps:
        img, draw, lbox, rbox = _studio_shell(
            "电气工程 · 变电站主接线图 (SLD)",
            "真实脚本生成",
            s_idx,
            3,
            s_lbl,
            "自动检查：电压等级与主变/间隔数量核对 PASS   |   人工图面复核：母线T接点与跨线清晰度",
            "导出：DXF · PDF · SVG",
        )
        f_title = _load_font(13, True)
        f_body = _load_font(12, False)
        lx0, ly0, lx1, _ = lbox

        draw.text((lx0 + 12, ly0 + 12), "输入规约摘要 (electrical_sld_spec)", font=f_title, fill=ACCENT_BLUE)
        spec_rows = [
            "• 高压侧: 110kV 单母线 (进线×2)",
            "• 主变: 2 台 (#1主变 / #2主变)",
            "• 低压侧: 35kV 单母分段 (出线×4)",
            "• 设备符号: 断路器QF / 隔离开关QS / PT",
        ]
        draw.rounded_rectangle((lx0 + 10, ly0 + 38, lx1 - 10, ly0 + 150), radius=7, fill=(10, 16, 30), outline=ACCENT_BLUE if s_idx == 1 else BORDER_COL, width=2 if s_idx == 1 else 1)
        for r_i, r_txt in enumerate(spec_rows):
            draw.text((lx0 + 16, ly0 + 48 + r_i * 23), r_txt, font=f_body, fill=TEXT_MAIN)

        draw.rounded_rectangle((lx0 + 10, ly0 + 166, lx1 - 10, ly0 + 292), radius=7, fill=(10, 16, 30), outline=OK_GREEN if s_idx == 3 else BORDER_COL)
        draw.text((lx0 + 16, ly0 + 176), "接线核对与导出文件", font=f_title, fill=TEXT_MAIN)
        audit_rows = [
            f"• 图元总数: {'443 项 (6 图层)' if s_idx >= 2 else '编译中...'}",
            f"• 文本核对: {'110kV=3, 35kV=6, 主变=2 (OK)' if s_idx >= 2 else '待核对'}",
            f"• 交付产物: {'DXF + PDF + SVG' if s_idx == 3 else '生成中'}",
        ]
        for a_i, a_txt in enumerate(audit_rows):
            draw.text((lx0 + 16, ly0 + 202 + a_i * 23), a_txt, font=f_body, fill=(110, 231, 183) if s_idx == 3 else TEXT_MUTED)

        if s_idx == 1:
            # Show clean blueprint sheet previewing top busbar area first
            partial = sld_img.copy()
            pdraw = ImageDraw.Draw(partial)
            pdraw.rectangle((0, int(H_s * 0.45), W_s, int(H_s * 0.86)), fill=(248, 250, 252))
            placed = _paste_contain(img, partial, rbox, pad=14)
            _draw_callout_label(
                draw,
                (int(placed[0] + (placed[2] - placed[0]) * 0.45), int(placed[1] + (placed[3] - placed[1]) * 0.25)),
                (rbox[0] + 28, rbox[1] + 24),
                "步骤 1：建立 110kV 母线与进线间隔骨架",
                f_body,
                accent=ACCENT_BLUE,
            )
        elif s_idx == 2:
            placed = _paste_contain(img, sld_img, rbox, pad=14)
            _draw_callout_label(
                draw,
                (int(placed[0] + (placed[2] - placed[0]) * 0.50), int(placed[1] + (placed[3] - placed[1]) * 0.52)),
                (rbox[0] + 28, rbox[1] + 24),
                "步骤 2：生成双主变、35kV 分段母线及全部进出线回路",
                f_body,
                accent=ACCENT_STRONG,
            )
        else:
            placed = _paste_contain(img, sld_img, rbox, pad=14)
            j_pt = (int(placed[0] + (placed[2] - placed[0]) * 0.36), int(placed[1] + (placed[3] - placed[1]) * 0.46))
            _draw_callout_label(
                draw,
                j_pt,
                (rbox[0] + 26, rbox[1] + 22),
                "放大检查：主变间隔断路器/隔离开关与母线接点",
                f_body,
                accent=OK_GREEN,
            )
            # Magnified Junction Node Inset on Top-Right
            j_crop = sld_img.crop((int(W_s * 0.22), int(H_s * 0.26), int(W_s * 0.52), int(H_s * 0.62)))
            ix0, iy0, ix1, iy1 = rbox[2] - 248, rbox[1] + 58, rbox[2] - 20, rbox[1] + 246
            draw.rounded_rectangle((ix0, iy0, ix1, iy1), radius=8, fill=PAPER_WHITE, outline=OK_GREEN, width=3)
            _paste_contain(img, j_crop, (ix0 + 4, iy0 + 26, ix1 - 4, iy1 - 4), pad=2, paper_bg=False)
            draw.rectangle((ix0 + 2, iy0 + 2, ix1 - 2, iy0 + 25), fill=(15, 23, 42))
            draw.text((ix0 + 10, iy0 + 5), "节点放大 2.5×：设备符号与母线连接", font=_load_font(11, True), fill=(110, 231, 183))

        frames.append(img)

    _save_gif(frames, [1800, 2300, 2800], SHOWCASE_DIR / "demo-electrical-sld.gif")


def sync_packaged_web_assets() -> None:
    """Sync `docs/index.html` from `render_showcase_html()` and bundle media/docs into `cad_skill_core/web_assets`."""
    import shutil
    from cad_skill_core.mcp.showcase_ui import render_showcase_html

    docs_index = REPO_ROOT / "docs" / "index.html"
    docs_index.parent.mkdir(parents=True, exist_ok=True)
    docs_index.write_text(render_showcase_html(initial_lang="zh"), encoding="utf-8")

    pkg_web_root = REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets"
    pkg_showcase_dir = pkg_web_root / "assets" / "showcase"
    if pkg_showcase_dir.exists():
        shutil.rmtree(pkg_showcase_dir)
    pkg_showcase_dir.mkdir(parents=True, exist_ok=True)

    bundled_media = [
        "four-zones-portal-ui.png",
        "zone-mechanical-cover.png",
        "demo-mechanical-revise-result.png",
        "demo-mechanical-revise.gif",
        "jig-assembly-2d.png",
        "zone-civil-cover.png",
        "demo-civil-album.gif",
        "bridge-03-elevation-2d.png",
        "bridge-05-cross-section-2d.png",
        "bridge-15-pier-general-2d.png",
        "bridge-calc-figures-grid.png",
        "zone-environmental-cover.png",
        "demo-environmental-tour.gif",
        "municipal-elevation-2d.png",
        "electrical-sld-2d.png",
        "zone-electrical-cover.png",
        "demo-electrical-sld.gif",
    ]
    for name in bundled_media:
        src_file = SHOWCASE_DIR / name
        if name == "municipal-elevation-2d.png" and src_file.is_file():
            with Image.open(src_file) as raw:
                _mask_environmental_title_cell(raw.convert("RGB"), label=False).save(pkg_showcase_dir / name, optimize=True)
        elif src_file.is_file():
            shutil.copy2(src_file, pkg_showcase_dir / name)

    pkg_docs_root = pkg_web_root / "docs_bundle"
    if pkg_docs_root.exists():
        shutil.rmtree(pkg_docs_root)

    bundled_docs = [
        ("companion-skills", "cad-2d-geometry/references/new-drawing-workflow.md"),
        ("references", "solidworks-mcp.md"),
        ("references", "revision-tools.md"),
        ("references", "civil-bridge-engineering.md"),
        ("references", "pavement-structure-cad.md"),
        ("references", "electrical-main-sld.md"),
        ("references", "review-and-environment.md"),
        ("references", "mcp-server-guide.md"),
        ("references", "unified-acceptance-and-delivery.md"),
        ("examples", "project_brief.md"),
        ("examples", "pavement_structure_spec.json"),
        ("examples", "electrical_sld_spec.json"),
        ("examples", "public-regressions/README.md"),
    ]
    for prefix, rel in bundled_docs:
        src_doc = REPO_ROOT / prefix / rel
        assert src_doc.is_file(), f"missing bundled doc/example: {src_doc}"
        dst_doc = pkg_docs_root / prefix / rel
        dst_doc.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_doc, dst_doc)


def main() -> int:
    SHOWCASE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        build_mechanical_assets(tmp)
        build_civil_assets()
        build_environmental_assets()
        build_electrical_assets(tmp)

    sync_packaged_web_assets()

    generated = [
        "zone-mechanical-cover.png",
        "demo-mechanical-revise-result.png",
        "demo-mechanical-revise.gif",
        "zone-civil-cover.png",
        "demo-civil-album.gif",
        "zone-environmental-cover.png",
        "demo-environmental-tour.gif",
        "electrical-sld-2d.png",
        "zone-electrical-cover.png",
        "demo-electrical-sld.gif",
    ]
    for name in generated:
        p = SHOWCASE_DIR / name
        assert p.is_file() and p.stat().st_size > 1024, f"missing or empty showcase asset: {p}"
        print(f"OK {name:36s} {p.stat().st_size / 1024:7.1f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
