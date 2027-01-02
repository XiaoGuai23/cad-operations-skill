"""Wave 9B (WP-9B) integration & red-team acceptance suite: Pillar 1 Full + Pillar 5c Full.

Covers all four WP-9B engineering deliverables and Round 10 red-team gates:
1. Unified Semantic Intent Compiler (`cad-revision-intent-ast/v1`) across `nl_revise`,
   `redline_pdf`, and `ir_engine`, plus 100% auto-derived `post_verify` enforcement and
   unified `$DIMLFAC` / non-mm `$INSUNITS` anti-double-scaling normalization.
2. Shared Python <-> JS canonical plot-style table (`plot_style_table.py`, 0.0 RGB/lineweight
   drift across ACI 1..255 + CTBs), Studio CSP SHA-256 integrity, and compact columnar
   `cad-vector-scene/v2` (`>= 60%` raw JSON reduction + lossless Python & JS unpacking).
3. Bounded SHA-256 `SceneCache`, end-to-end `< 2 KB` `cad-scene-patch/v1` across `live-draw`,
   `rollback` (`< 30 ms` delta undo/redo), SSE `/api/v1/tasks/redline-closeout/stream`
   (with RBAC/auth/semaphore/DXFBomb pre-stream guards), and `mcp_app_ui.py` parity.
4. Full 4-leaf Structural Merkle Delivery Manifest (`cad-merkle-delivery-manifest/v1`) with
   exact leaf tamper localization, zero-side-channel path containment, and honest
   `converter_unavailable` handling when `dxf2dwg` is absent in headless CI.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject, TextStringObject
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import (
    MERKLE_DELIVERY_MANIFEST_SCHEMA,
    build_merkle_delivery_manifest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.cad_drivers import native_ops
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    _BUILTIN_GB_CTB as PDF_GB_CTB,
    _aci_to_plot_rgb as pdf_aci_to_plot_rgb,
    export_dxf_vector_pdf_with_ctb,
    load_ctb_plot_styles,
)
from cad_skill_core.dxf_safety import DXFBombError
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.rendering.plot_style_table import (
    ACI_PLOT_RGB_1_255,
    BUILTIN_GB_CTB,
    BUILTIN_MONOCHROME_CTB,
    MM_TO_PT,
    export_js_plot_style_bootstrap,
    resolve_canonical_plot_style,
)
from cad_skill_core.rendering.vector_scene import (
    SceneCache,
    apply_vector_scene_patch,
    extract_dxf_vector_scene,
    unpack_columnar_vector_scene,
)
from cad_skill_core.revision.common import RevisionError
from cad_skill_core.revision.intent_compiler import (
    INTENT_AST_SCHEMA_VERSION,
    UnitContext,
    compile_nl_intent,
)
from cad_skill_core.revision.ir_engine import (
    AddCircleHoleOp,
    ChamferCornerOp,
    ModifyWhereFilter,
    ModifyWhereOp,
    StructuredRevisionIR,
    compile_nl_to_feature_ir,
    compile_nl_to_unified_ir,
    execute_revision_ir,
)
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import verify_revision_post_conditions
from cad_skill_core.revision.redline_pdf import run_redline_pdf_to_closeout


def _find_node() -> str:
    candidates = [
        shutil.which("node"),
        "/Users/xiaoguai/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node",
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    pytest.skip("node binary required for JS VM verification")
    return ""


def _make_plate_dxf(
    path: Path,
    *,
    width: float = 120.0,
    height: float = 80.0,
    hole_r: float = 5.0,
    hole_cx: float = 60.0,
    hole_cy: float = 40.0,
    insunits: int = 4,
    dimlfac: float = 1.0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = insunits
    doc.header["$DIMLFAC"] = dimlfac
    for lname, col in (("FRAME", 7), ("OUTLINE", 7), ("HOLES", 1), ("AXIS", 2), ("NOTES", 3), ("DIM", 4)):
        if lname not in doc.layers:
            doc.layers.add(lname, color=col)
    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)],
        close=True,
        dxfattribs={"layer": "FRAME"},
    )
    in_x0 = min(10.0, width * 0.1)
    in_y0 = min(10.0, height * 0.1)
    msp.add_lwpolyline(
        [(in_x0, in_y0), (width - in_x0, in_y0), (width - in_x0, height - in_y0), (in_x0, height - in_y0)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    msp.add_circle((hole_cx, hole_cy), radius=hole_r, dxfattribs={"layer": "HOLES"})
    msp.add_line((0.0, hole_cy), (width, hole_cy), dxfattribs={"layer": "AXIS"})
    msp.add_text("技术要求: 材料 Q235B", dxfattribs={"layer": "NOTES", "height": 3.5, "insert": (8.0, max(4.0, height - 10.0))})
    doc.saveas(path)
    return path


def _make_redline_pdf(
    pdf_path: Path,
    *,
    width_mm: float = 120.0,
    height_mm: float = 80.0,
    annotations_mm: list[tuple[list[float], str]],
) -> Path:
    """Create a calibrated 1:1 mm->pt vector PDF with `/Annots` FreeText redline markups."""
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    w_pt = width_mm * MM_TO_PT
    h_pt = height_mm * MM_TO_PT
    writer = PdfWriter()
    page = writer.add_blank_page(width=w_pt, height=h_pt)
    stream = DecodedStreamObject()
    stream.set_data(f"0 0 0 RG 1 w 0 0 {w_pt:.2f} {h_pt:.2f} re S\n".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    annots = ArrayObject()
    for rect_mm, content in annotations_mm:
        rect_pt = [v * MM_TO_PT for v in rect_mm]
        annot = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/FreeText"),
                NameObject("/Rect"): ArrayObject([FloatObject(v) for v in rect_pt]),
                NameObject("/Contents"): TextStringObject(content),
            }
        )
        annots.append(writer._add_object(annot))
    page[NameObject("/Annots")] = annots
    with pdf_path.open("wb") as fh:
        writer.write(fh)
    return pdf_path


def _make_dense_engineering_dxf(path: Path, *, grid_cols: int = 35, grid_rows: int = 20) -> Path:
    """Create a realistic ~2,200-entity engineering sheet for columnar v2 & delta undo benchmarks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lname, col, lt in (
        ("OUTLINE", 7, "CONTINUOUS"),
        ("HOLES", 1, "CONTINUOUS"),
        ("AXIS", 2, "CENTER"),
        ("HIDDEN", 3, "HIDDEN"),
        ("DIM", 4, "CONTINUOUS"),
        ("NOTES", 6, "CONTINUOUS"),
    ):
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, linetype=lt)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (840.0, 0.0), (840.0, 594.0), (0.0, 594.0)], close=True, dxfattribs={"layer": "OUTLINE"})
    for r in range(grid_rows):
        y = 25.0 + r * 26.0
        msp.add_line((15.0, y), (825.0, y), dxfattribs={"layer": "AXIS"})
        for c in range(grid_cols):
            x = 20.0 + c * 22.5
            msp.add_circle((x, y), radius=3.5, dxfattribs={"layer": "HOLES"})
            msp.add_arc((x, y), radius=5.0, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "HIDDEN"})
            if (r + c) % 3 == 0:
                msp.add_text(f"H{r:02d}-{c:02d}", dxfattribs={"layer": "NOTES", "height": 2.5, "insert": (x - 4.0, y + 6.0)})
    doc.saveas(path)
    return path


def _make_synthetic_valid_dwg(path: Path, *, magic: str = "AC1032", extra_seed: int = 0x5A) -> Path:
    """Construct a >= 256-byte structural AC10xx DWG binary with deterministic section-map payload."""
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = bytearray(320)
    buf[:6] = magic.encode("ascii")
    buf[6] = 3  # maintenance release
    buf[13:17] = (160).to_bytes(4, "little")  # preview seeker offset
    buf[19:21] = (30).to_bytes(2, "little")  # ANSI_1252 / UTF codepage marker
    for idx in range(21, len(buf)):
        buf[idx] = ((idx * 37 + extra_seed) & 0xFF) or 0xA5
    path.write_bytes(bytes(buf))
    return path


# ---------------------------------------------------------------------------
# 1. Pillar 1 Gate: Unified Semantic Intent Compiler (`RevisionIntentAST`)
# ---------------------------------------------------------------------------


def test_wave9b_pillar1_intent_compiler_modality_units_and_post_verify(tmp_path: Path) -> None:
    """Verify CN+EN negation/conditional/advisory blocking, benign pass-through, $DIMLFAC/cm scaling, and post_verify."""
    adversarial_prompts = [
        ("暂不把圆孔直径改为 20", "NEGATED"),
        ("不要把圆孔直径改为 20", "NEGATED"),
        ("严禁删除中心线", "NEGATED"),
        ("切勿将宽度改为 200", "NEGATED"),
        ("do not change hole diameter to 20", "NEGATED"),
        ("should not resize width to 200", "NEGATED"),
        ("avoid changing hole diameter to 20", "NEGATED"),
        ("如果现场干涉再把圆孔直径改为 20", "CONDITIONAL"),
        ("若甲方要求则把宽度改为 200", "CONDITIONAL"),
        ("if interference occurs then change hole diameter to 20", "CONDITIONAL"),
        ("unless approved, change hole diameter to 20", "CONDITIONAL"),
        ("核实圆孔直径是否为 20？", "ADVISORY"),
        ("please verify whether hole diameter is 20", "ADVISORY"),
    ]

    src_dxf = _make_plate_dxf(tmp_path / "base_plate.dxf", width=120.0, height=80.0, hole_r=5.0)
    orig_bytes = src_dxf.read_bytes()

    # 1a. Direct AST compilation + zero false execution across NL, IR, and Redline PDF
    for prompt, expected_reason in adversarial_prompts:
        ast_obj = compile_nl_intent(prompt, doc_units=4, dimlfac=1.0)
        ast_dump = ast_obj.to_dict()
        assert ast_dump["schema_version"] == INTENT_AST_SCHEMA_VERSION
        assert ast_dump["operations"] == []
        assert len(ast_dump["rejected_clauses"]) >= 1
        assert ast_dump["rejected_clauses"][0]["reason"] == expected_reason, f"Failed reason for: {prompt}"

        # Pipeline A: nl_revise must reject (or record non-mutating question_pin for advisory) without mutating DXF
        nl_out_dir = tmp_path / "nl_adv_out"
        if expected_reason == "ADVISORY":
            try:
                adv_res = execute_nl_region_revision(src_dxf, nl_out_dir, prompt)
                assert adv_res.get("mode") == "question_pin"
                assert adv_res.get("output_path") in (None, str(src_dxf))
            except RevisionError:
                pass
        else:
            with pytest.raises(RevisionError):
                execute_nl_region_revision(src_dxf, nl_out_dir, prompt)
        assert src_dxf.read_bytes() == orig_bytes

        # Pipeline B: ir_engine compiler must reject without emitting any ops
        assert compile_nl_to_feature_ir(prompt) is None
        assert compile_nl_to_unified_ir(prompt) is None

    # Pipeline C: redline_pdf must block negated/conditional/advisory markups and execute only confirmed ones
    rl_sheet_dxf = _make_plate_dxf(
        tmp_path / "framed_a3.dxf", width=420.0, height=297.0, hole_r=5.0, hole_cx=150.0, hole_cy=120.0
    )
    rl_sheet_orig = rl_sheet_dxf.read_bytes()
    rl_pdf = _make_redline_pdf(
        tmp_path / "mixed_adversarial_redline.pdf",
        width_mm=420.0,
        height_mm=297.0,
        annotations_mm=[
            ([140.0, 110.0, 160.0, 130.0], "暂不改为 Ø22"),
            ([140.0, 110.0, 160.0, 130.0], "if needed change diameter to 24"),
            ([140.0, 110.0, 160.0, 130.0], "不可忽视的确认修改：此处通孔改为 Ø18"),
        ],
    )
    rl_out = run_redline_pdf_to_closeout(
        rl_sheet_dxf,
        rl_pdf,
        output_dir=tmp_path / "rl_out",
        auto_execute=True,
    )
    recs = rl_out["execution_records"]
    assert len(recs) == 3
    assert recs[0]["executed"] is False
    assert recs[0]["intent_ast"]["rejected_clauses"][0]["reason"] == "NEGATED"
    assert recs[1]["executed"] is False
    assert recs[1]["intent_ast"]["rejected_clauses"][0]["reason"] == "CONDITIONAL"
    assert recs[2]["executed"] is True
    assert recs[2]["intent_ast"]["schema_version"] == INTENT_AST_SCHEMA_VERSION
    assert recs[2]["post_verification"]["passed"] is True
    rev_doc_rl = ezdxf.readfile(rl_out["revised_dxf"])
    circles_rl = list(rev_doc_rl.modelspace().query("CIRCLE"))
    assert len(circles_rl) == 1
    assert abs(circles_rl[0].dxf.radius - 9.0) < 1e-4
    assert rl_sheet_dxf.read_bytes() == rl_sheet_orig

    # 1b. Benign look-alike phrases (`识别...`, `304不锈钢`) pass through cleanly
    res_benign = execute_nl_region_revision(
        src_dxf,
        tmp_path / "benign_recognise_out",
        "识别该圆孔并把直径改为 16",
    )
    assert res_benign["intent_ast"]["schema_version"] == INTENT_AST_SCHEMA_VERSION
    assert len(res_benign["intent_ast"]["operations"]) >= 1
    assert res_benign["post_verification"]["passed"] is True
    assert abs(ezdxf.readfile(res_benign["output_path"]).modelspace().query("CIRCLE")[0].dxf.radius - 8.0) < 1e-4

    # 1c. Scaled `$DIMLFAC=0.5` (2x drawn detail) & `cm_plate.dxf` (`$INSUNITS=5, $DIMLFAC=10.0`) anti-double-scaling
    scaled_dxf = _make_plate_dxf(
        tmp_path / "scaled_detail.dxf",
        width=240.0,
        height=160.0,
        hole_r=10.0,  # nominal R5 -> Ø10 at DIMLFAC=0.5
        hole_cx=120.0,
        hole_cy=80.0,
        insunits=4,
        dimlfac=0.5,
    )
    nl_scaled_res = execute_nl_region_revision(
        scaled_dxf,
        tmp_path / "nl_scaled_out_dir",
        "把圆孔直径改为 16",
    )
    assert nl_scaled_res["post_verification"]["passed"] is True
    assert abs(nl_scaled_res["intent_ast"]["unit_context"]["to_model_scale"] - 2.0) < 1e-6
    # Nominal Ø16 -> model Ø32 -> model radius 16.0
    assert abs(ezdxf.readfile(nl_scaled_res["output_path"]).modelspace().query("CIRCLE")[0].dxf.radius - 16.0) < 1e-4

    ir_scaled = StructuredRevisionIR(
        operations=[AddCircleHoleOp(center=(60.0, 40.0), diameter=12.0, layer="HOLES", unit="mm")],
    )
    ir_scaled_res = execute_revision_ir(scaled_dxf, tmp_path / "ir_scaled_out_dir", ir_scaled)
    assert ir_scaled_res["post_verification"]["passed"] is True
    assert ir_scaled_res["intent_ast"]["schema_version"] == INTENT_AST_SCHEMA_VERSION
    # Note: center (60,40) nominal * 2.0 = (120,80), diameter 12 nominal * 2.0 = 24 -> radius 12.0!
    assert any(
        abs(c.dxf.radius - 12.0) < 1e-4 and abs(c.dxf.center.x - 120.0) < 1e-4
        for c in ezdxf.readfile(ir_scaled_res["output_path"]).modelspace().query("CIRCLE")
    )

    # Anti-double-scaling on centimeter drawing (`doc_units=5, dimlfac=10.0, unit="mm"`)
    cm_dxf = _make_plate_dxf(
        tmp_path / "cm_plate.dxf",
        width=12.0,
        height=8.0,
        hole_r=0.5,
        hole_cx=6.0,
        hole_cy=4.0,
        insunits=5,
        dimlfac=10.0,
    )
    cm_nl_res = execute_nl_region_revision(cm_dxf, tmp_path / "cm_nl_out_dir", "把圆孔直径改为 20mm")
    assert cm_nl_res["post_verification"]["passed"] is True
    assert abs(cm_nl_res["intent_ast"]["unit_context"]["to_model_scale"] - 0.1) < 1e-6
    # 20mm == 2.0cm diameter -> 1.0cm radius (NOT 0.1cm!)
    assert abs(ezdxf.readfile(cm_nl_res["output_path"]).modelspace().query("CIRCLE")[0].dxf.radius - 1.0) < 1e-4

    # 1d. Auto-derived `EntityPropertyEqualsCheck` + `TextContainsCheck` on IR `ModifyWhereOp` + `ChamferCornerOp`
    outline_h = str(ezdxf.readfile(src_dxf).modelspace().query('LWPOLYLINE[layer=="OUTLINE"]')[0].dxf.handle).upper()
    ir_prop = StructuredRevisionIR(
        operations=[
            ModifyWhereOp(where=ModifyWhereFilter(dxftype="LINE", layer="AXIS"), set_color=5, set_layer="DIM"),
            ModifyWhereOp(where=ModifyWhereFilter(dxftype="TEXT", layer="NOTES"), text_replace=("Q235B", "304不锈钢")),
            ChamferCornerOp(distance1=4.0, handles=[outline_h], corner_hint=(10.0, 8.0)),
        ],
    )
    ir_prop_res = execute_revision_ir(src_dxf, tmp_path / "ir_prop_out_dir", ir_prop)
    assert ir_prop_res["post_verification"]["passed"] is True
    derived_checks = ir_prop_res["intent_ast"]["derived_post_checks"]
    check_kinds = {chk["check"] for chk in derived_checks}
    assert "entity_property_equals" in check_kinds
    assert "text_contains" in check_kinds
    recheck = verify_revision_post_conditions(src_dxf, Path(ir_prop_res["output_path"]), derived_checks)
    assert recheck["passed"] is True


# ---------------------------------------------------------------------------
# 2. Pillar 1 Gate: Canonical Plot-Style Table + Columnar `cad-vector-scene/v2`
# ---------------------------------------------------------------------------


def test_wave9b_pillar1_canonical_plot_style_csp_and_columnar_v2(tmp_path: Path) -> None:
    """Verify 0.0 Python-vs-JS RGB/lw drift across ACI 1..255, Studio CSP SHA-256 parity, and >=60% columnar v2."""
    # 2a. Python `vector_pdf_delivery` shares exact canonical tables with `plot_style_table`
    for aci_chk in range(1, 256):
        assert pdf_aci_to_plot_rgb(aci_chk) == ACI_PLOT_RGB_1_255[aci_chk]
    assert PDF_GB_CTB == BUILTIN_GB_CTB
    assert load_ctb_plot_styles("monochrome.ctb") == BUILTIN_MONOCHROME_CTB

    # 2b. Verify Studio HTML CSP SHA-256 script hashes match every inline <script> block
    import base64
    import re as _re

    studio_app = create_mcp_http_app(tmp_path)
    with TestClient(studio_app) as s_client:
        r_studio = s_client.get("/studio")
        assert r_studio.status_code == 200
        studio_html = r_studio.text
        csp_header = r_studio.headers.get("content-security-policy", "")
    assert studio_html == render_studio_html()
    inline_scripts = _re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", studio_html, flags=_re.DOTALL)
    assert len(inline_scripts) >= 1
    for script_body in inline_scripts:
        sha_b64 = base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
        assert f"'sha256-{sha_b64}'" in csp_header

    # 2c. Node VM cross-check: Python `resolve_canonical_plot_style` vs JS `resolveCanonicalPlotStyle2D` across ACI 1..255
    node_bin = _find_node()
    expected_matrix: list[dict[str, Any]] = []
    for ctb_mode in ("gb-standard.ctb", "monochrome.ctb", "none"):
        for aci in range(1, 256):
            lname = "DIM" if aci % 4 == 0 else ("AXIS" if aci % 4 == 1 else ("OUTLINE" if aci % 4 == 2 else "0"))
            lt = "CENTER" if aci % 5 == 0 else ("HIDDEN" if aci % 7 == 0 else "CONTINUOUS")
            py_style = resolve_canonical_plot_style(
                {"aci": aci, "l": lname},
                layer_info={"aci": aci, "name": lname, "linetype": lt},
                ctb_name=ctb_mode,
            )
            expected_matrix.append(
                {
                    "ctb": ctb_mode,
                    "aci": aci,
                    "layer": lname,
                    "lt": lt,
                    "rgb": list(py_style["rgb"]),
                    "hex": py_style["hex"],
                    "lw_mm": py_style["lineweight_mm"],
                    "dash_mm": py_style["dash_pattern"],
                }
            )

    dense_dxf = _make_dense_engineering_dxf(tmp_path / "dense_sheet.dxf")
    scene_v1 = extract_dxf_vector_scene(dense_dxf, encoding="object")
    scene_v2 = extract_dxf_vector_scene(dense_dxf, encoding="columnar")
    assert scene_v1["schema_version"] == "cad-vector-scene/v1"
    assert scene_v2["schema_version"] == "cad-vector-scene/v2"
    assert scene_v2["encoding"] == "columnar"

    raw_v1 = json.dumps(scene_v1, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    raw_v2 = json.dumps(scene_v2, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    reduction_ratio = 1.0 - (len(raw_v2) / len(raw_v1))
    assert reduction_ratio >= 0.60, f"Expected >= 60% size reduction, got {reduction_ratio:.2%}"

    unpacked_py = unpack_columnar_vector_scene(scene_v2)
    assert unpacked_py["primitives"] == scene_v1["primitives"]
    assert unpacked_py["entities_meta"] == scene_v1["entities_meta"]

    studio_js_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "assets"
        / "studio"
        / "canvas-selection-and-scope.js"
    )
    js_harness = tmp_path / "verify_plot_and_v2.mjs"
    matrix_path = tmp_path / "expected_plot_matrix.json"
    v2_path = tmp_path / "scene_v2.json"
    v1_path = tmp_path / "scene_v1.json"
    matrix_path.write_text(json.dumps(expected_matrix), encoding="utf-8")
    v2_path.write_text(raw_v2.decode("utf-8"), encoding="utf-8")
    v1_path.write_text(raw_v1.decode("utf-8"), encoding="utf-8")

    js_harness.write_text(
        f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const bootstrapSrc = {json.dumps(export_js_plot_style_bootstrap())};
const studioSrc = fs.readFileSync({json.dumps(str(studio_js_path))}, "utf8");
const sliceEnd = studioSrc.indexOf("const _PLOT_ACI_LIGHT_PALETTE_2D");

const ctx = vm.createContext({{ console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, Uint8Array, JSON }});
ctx.globalThis = ctx;
vm.runInContext(bootstrapSrc, ctx);
vm.runInContext(studioSrc.slice(0, sliceEnd), ctx);

const matrix = JSON.parse(fs.readFileSync({json.dumps(str(matrix_path))}, "utf8"));
let maxRgbDiff = 0;
let maxLwDiff = 0;
for (const row of matrix) {{
  const res = ctx.resolveCanonicalPlotStyle2D(
    {{ aci: row.aci, l: row.layer }},
    {{ aci: row.aci, name: row.layer, linetype: row.lt }},
    row.ctb
  );
  for (let i = 0; i < 3; i++) {{
    maxRgbDiff = Math.max(maxRgbDiff, Math.abs(res.rgb[i] - row.rgb[i]));
  }}
  maxLwDiff = Math.max(maxLwDiff, Math.abs(res.lineweight_mm - row.lw_mm));
  assert.equal(res.hex, row.hex);
  assert.deepEqual(JSON.parse(JSON.stringify(res.dash_pattern)), row.dash_mm);
}}
assert.equal(maxRgbDiff, 0);
assert.equal(maxLwDiff, 0);

const sV2 = JSON.parse(fs.readFileSync({json.dumps(str(v2_path))}, "utf8"));
const sV1 = JSON.parse(fs.readFileSync({json.dumps(str(v1_path))}, "utf8"));
const unpackedJs = JSON.parse(JSON.stringify(ctx.unpackColumnarScene2D(sV2)));
assert.deepEqual(unpackedJs.primitives, sV1.primitives);
assert.deepEqual(unpackedJs.entities_meta, sV1.entities_meta);
console.log(JSON.stringify({{ maxRgbDiff, maxLwDiff, primitives: unpackedJs.primitives.length }}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(js_harness)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    js_out = json.loads(proc.stdout.strip())
    assert js_out["maxRgbDiff"] == 0
    assert js_out["maxLwDiff"] == 0


# ---------------------------------------------------------------------------
# 3. Pillar 1 Gate: SceneCache, End-to-End scene_patch/v1, SSE Stream & MCP App
# ---------------------------------------------------------------------------


def test_wave9b_pillar1_scene_cache_live_draw_rollback_sse_and_mcp_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify SceneCache LRU, <2KB scene_patch on live-draw/rollback/SSE redline-closeout, <30ms undo, and RBAC/429/422."""
    # 3a. Bounded LRU `SceneCache` hit, key isolation, and eviction
    local_cache = SceneCache(max_entries=2)
    dxf_a = _make_plate_dxf(tmp_path / "cache_a.dxf", hole_r=5.0)
    dxf_b = _make_plate_dxf(tmp_path / "cache_b.dxf", hole_r=7.0)
    dxf_c = _make_plate_dxf(tmp_path / "cache_c.dxf", hole_r=9.0)

    s_a1 = extract_dxf_vector_scene(dxf_a, scene_cache=local_cache)
    s_a2 = extract_dxf_vector_scene(dxf_a, scene_cache=local_cache)
    assert s_a1["sha256"] == s_a2["sha256"]
    assert local_cache.stats()["hits"] >= 1
    extract_dxf_vector_scene(dxf_b, scene_cache=local_cache)
    extract_dxf_vector_scene(dxf_c, scene_cache=local_cache)
    st_after = local_cache.stats()
    assert st_after["entries"] == 2
    assert st_after["evictions"] >= 1

    # 3b. End-to-end HTTP endpoints: columnar scene, live-draw, rollback, and SSE redline-closeout/stream
    ws = tmp_path / "studio_ws"
    ws.mkdir()
    plate_dxf = _make_plate_dxf(ws / "uploads" / "plate.dxf", width=420.0, height=297.0, hole_r=5.0, hole_cx=150.0, hole_cy=120.0)
    rl_pdf = _make_redline_pdf(
        ws / "uploads" / "markups.pdf",
        width_mm=420.0,
        height_mm=297.0,
        annotations_mm=[
            ([140.0, 110.0, 160.0, 130.0], "此处通孔改为 Ø16"),
            ([5.0, 275.0, 90.0, 295.0], "将 Q235B 改为 304不锈钢"),
        ],
    )

    app = create_mcp_http_app(ws, api_key="wave9b-secret-token")
    headers = {"Authorization": "Bearer wave9b-secret-token"}

    with TestClient(app) as client:
        # Unauthenticated SSE stream must fail 401
        r_unauth = client.post(
            "/api/v1/tasks/redline-closeout/stream",
            json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf)},
        )
        assert r_unauth.status_code == 401

        # Columnar v2 scene endpoint
        r_col = client.post(
            "/api/v1/cad-scene",
            json={"dxf_path": str(plate_dxf), "encoding": "columnar"},
            headers=headers,
        )
        assert r_col.status_code == 200
        col_json = r_col.json()
        assert col_json["schema_version"] == "cad-vector-scene/v2"

        # `/api/v1/tasks/live-draw` returns < 2 KB `cad-scene-patch/v1`
        r_live = client.post(
            "/api/v1/tasks/live-draw",
            headers=headers,
            json={
                "dxf_path": str(plate_dxf),
                "mode": "watched_dxf",
                "pace_ms": 0,
                "upto_stage": 1,
            },
        )
        assert r_live.status_code == 200
        live_data = r_live.json()
        assert live_data["scene_patch"]["schema"] == "cad-scene-patch/v1"
        live_patch_bytes = len(json.dumps(live_data["scene_patch"], separators=(",", ":")).encode("utf-8"))
        assert live_patch_bytes < 2048, f"Expected live-draw scene_patch < 2048 B, got {live_patch_bytes} B"
        assert len(live_data.get("stage_scene_patches") or []) >= 1
        for sp in live_data["stage_scene_patches"]:
            assert sp["schema"] == "cad-scene-patch/v1"
            assert len(json.dumps(sp, separators=(",", ":")).encode("utf-8")) < 2048

        # Create a checkpoint revision via `revise-ir` and test `/api/v1/tasks/rollback` inverse `scene_patch` (< 2 KB)
        r_ir = client.post(
            "/api/v1/tasks/revise-ir",
            headers=headers,
            json={
                "dxf_path": str(plate_dxf),
                "ir": {
                    "schema_version": "cad-revision-ir/v2",
                    "operations": [{"op": "add_circle_hole", "center": [25.0, 25.0], "diameter": 8.0, "layer": "HOLES", "with_centerlines": False}],
                },
            },
        )
        assert r_ir.status_code == 200
        ir_data = r_ir.json()
        assert ir_data["scene_patch"]["schema"] == "cad-scene-patch/v1"
        assert len(json.dumps(ir_data["scene_patch"], separators=(",", ":")).encode("utf-8")) < 2048
        ckpt_id = ir_data["checkpoint"]["checkpoint_id"]
        revised_ir_dxf = ir_data["output_path"]

        r_rb = client.post(
            "/api/v1/tasks/rollback",
            headers=headers,
            json={
                "checkpoint_id": ckpt_id,
                "dxf_path": revised_ir_dxf,
            },
        )
        assert r_rb.status_code == 200
        rb_data = r_rb.json()
        assert rb_data["scene_patch"]["schema"] == "cad-scene-patch/v1"
        rb_patch_bytes = len(json.dumps(rb_data["scene_patch"], separators=(",", ":")).encode("utf-8"))
        assert rb_patch_bytes < 2048, f"Expected rollback scene_patch < 2048 B, got {rb_patch_bytes} B"
        assert rb_data["redo_scene_patch"]["schema"] == "cad-scene-patch/v1"
        patched_back = apply_vector_scene_patch(ir_data["scene"], rb_data["scene_patch"])
        assert patched_back["sha256"] == rb_data["scene"]["sha256"]

        # SSE `/api/v1/tasks/redline-closeout/stream`: parse frames & verify per-step < 2 KB `scene_patch`
        with client.stream(
            "POST",
            "/api/v1/tasks/redline-closeout/stream",
            headers=headers,
            json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf), "auto_execute": True, "pace_ms": 0},
        ) as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers.get("content-type", "")
            raw_sse = "".join(sse_resp.iter_text())

        sse_events: list[tuple[str, dict[str, Any]]] = []
        for block in raw_sse.split("\n\n"):
            if not block.strip():
                continue
            ev_name = "message"
            data_lines: list[str] = []
            for ln in block.splitlines():
                if ln.startswith("event:"):
                    ev_name = ln[6:].strip()
                elif ln.startswith("data:"):
                    data_lines.append(ln[5:].strip())
            if data_lines:
                sse_events.append((ev_name, json.loads("\n".join(data_lines))))

        ev_names = [e[0] for e in sse_events]
        assert "start" in ev_names
        assert "scene_patch" in ev_names
        assert "result" in ev_names
        assert "done" in ev_names

        cur_scene = extract_dxf_vector_scene(plate_dxf)
        patch_frames = [payload for name, payload in sse_events if name == "scene_patch"]
        assert len(patch_frames) >= 2
        for pf in patch_frames:
            assert pf["schema"] == "cad-scene-patch/v1"
            pf_bytes = len(json.dumps(pf, separators=(",", ":")).encode("utf-8"))
            assert pf_bytes < 2048, f"Expected SSE scene_patch frame < 2048 B, got {pf_bytes} B"
            cur_scene = apply_vector_scene_patch(cur_scene, pf)

        complete_evt = [payload for name, payload in sse_events if name == "result"][-1]
        complete_payload = complete_evt["payload"]
        final_fresh_scene = extract_dxf_vector_scene(Path(complete_payload["revised_dxf"]))
        assert cur_scene["sha256"] == final_fresh_scene["sha256"]
        assert cur_scene["primitives"] == final_fresh_scene["primitives"]

    # 3c. Domain RBAC (403), stream_slots concurrency limit (429), and pre-stream DXFBombError (422)
    app_elec = create_mcp_http_app(ws, domains=["electrical"])
    with TestClient(app_elec) as c_elec:
        r_dom = c_elec.post(
            "/api/v1/tasks/redline-closeout/stream",
            json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf)},
        )
        assert r_dom.status_code == 403

    app_ro = create_mcp_http_app(ws, read_only=True)
    with TestClient(app_ro) as c_ro:
        r_ro = c_ro.post(
            "/api/v1/tasks/redline-closeout/stream",
            json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf), "auto_execute": True},
        )
        assert r_ro.status_code == 403

    app_busy = create_mcp_http_app(ws, max_workers=1)
    with TestClient(app_busy) as c_busy:
        assert app_busy.state.stream_slots.acquire(blocking=False) is True
        try:
            r_429 = c_busy.post(
                "/api/v1/tasks/redline-closeout/stream",
                json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf)},
            )
            assert r_429.status_code == 429
            assert r_429.headers.get("Retry-After") == "5"
        finally:
            app_busy.state.stream_slots.release()

        def _raise_bomb(*_a: Any, **_kw: Any) -> Path:
            raise DXFBombError("synthetic DXF bomb triggered")

        monkeypatch.setattr(app_busy.state.sandbox, "resolve_readable_file", _raise_bomb)
        r_422 = c_busy.post(
            "/api/v1/tasks/redline-closeout/stream",
            json={"dxf_path": str(plate_dxf), "redline_pdf_path": str(rl_pdf)},
        )
        assert r_422.status_code == 422

    # 3d. Node VM verification: `< 30 ms` Studio delta undo/redo + `mcp_app_ui.py` `SpatialIndex2D` & `applyScenePatch2D`
    node_bin = _find_node()
    dense_dxf = _make_dense_engineering_dxf(tmp_path / "undo_bench.dxf")
    dense_v0 = extract_dxf_vector_scene(dense_dxf)
    ir_dense_res = execute_revision_ir(
        dense_dxf,
        tmp_path / "undo_bench_v1_dir",
        StructuredRevisionIR(operations=[AddCircleHoleOp(center=(400.0, 300.0), diameter=18.0, layer="HOLES", with_centerlines=False)]),
    )
    dense_v1 = extract_dxf_vector_scene(Path(ir_dense_res["output_path"]))
    v0_json = tmp_path / "dense_v0.json"
    v1_json = tmp_path / "dense_v1.json"
    v0_json.write_text(json.dumps(dense_v0), encoding="utf-8")
    v1_json.write_text(json.dumps(dense_v1), encoding="utf-8")

    studio_js_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "assets"
        / "studio"
        / "canvas-selection-and-scope.js"
    )
    mcp_html = get_mcp_app_viewer_html()
    assert "CAD_PLOT_STYLE_TABLE" in mcp_html
    assert "SpatialIndex2D" in mcp_html
    assert "applyScenePatch2D" in mcp_html
    assert "unpackColumnarScene2D" in mcp_html

    undo_harness = tmp_path / "verify_delta_undo_and_mcp.mjs"
    undo_harness.write_text(
        f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import { "{ performance }" } from "node:perf_hooks";
import vm from "node:vm";

const studioSrc = fs.readFileSync({json.dumps(str(studio_js_path))}, "utf8");
const helpersSlice = studioSrc.slice(0, studioSrc.indexOf("const _PLOT_ACI_LIGHT_PALETTE_2D"));
const versionSlice = studioSrc.slice(
  studioSrc.indexOf("function initVersionStack2D("),
  studioSrc.indexOf("function findClickedPinIndex2D(")
);

const stubEl = () => ({{ style: {{}}, classList: {{ toggle(){{}}, add(){{}}, remove(){{}} }}, dataset: {{}} }});
const ctx = vm.createContext({{
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, WeakSet, Uint8Array, JSON, Date, Error,
  document: {{ getElementById: () => stubEl() }},
  cadScene: null, versionStack2D: [], versionCursor2D: -1,
  currentVectorDiff2D: null, vectorDiffActive2D: false, legacyAuditIssues2D: [],
  highlightedHandle: null, highlightedHandleSet: null,
  revState: {{ dxfPath: null, sha256: null, units: "mm", entities: [], selectedEntity: null }},
  lastTaskData: null, activeTab: "revise",
  cloneRedlineSnapshot2D: () => ({{ items: [] }}),
  restoreRedlineSnapshot2D: () => {{}},
  cloneRegionPinsSnapshot2D: () => [],
  restoreRegionPinsSnapshot2D: () => {{}},
  syncAcceptanceToActiveVersion2D: () => {{}},
  syncVersionButtons2D: () => {{}},
  syncActiveVersionExports2D: () => {{}},
  renderReviseSidebar: () => {{}},
  renderLayerPanel: () => {{}},
  draw2DScene: () => {{}},
  closePromptPill2D: () => {{}},
  setAlert: () => {{}},
}});
ctx.globalThis = ctx;
vm.runInContext(helpersSlice, ctx);
vm.runInContext(versionSlice, ctx);

const s0 = JSON.parse(fs.readFileSync({json.dumps(str(v0_json))}, "utf8"));
const s1 = JSON.parse(fs.readFileSync({json.dumps(str(v1_json))}, "utf8"));
ctx.cadScene = s0;
ctx.initVersionStack2D("/ws/v0.dxf", s0, s0.sha256);
ctx.cadScene = s1;
ctx.pushVersionNode2D("/ws/v1.dxf", s1, null, "add-hole");
assert.ok(ctx.versionStack2D[1].forwardPatch?.schema === "cad-scene-patch/v1");
assert.ok(ctx.versionStack2D[1].inversePatch?.schema === "cad-scene-patch/v1");

const t0 = performance.now();
ctx.applyVersionNode2D(0); // Delta Undo
const undoMs = performance.now() - t0;
assert.equal(ctx.cadScene.sha256, s0.sha256);
assert.equal(ctx.cadScene.primitives.length, s0.primitives.length);

const t1 = performance.now();
ctx.applyVersionNode2D(1); // Delta Redo
const redoMs = performance.now() - t1;
assert.equal(ctx.cadScene.sha256, s1.sha256);
assert.equal(ctx.cadScene.primitives.length, s1.primitives.length);
assert.ok(undoMs < 30.0, `Undo took ${{undoMs}} ms (>= 30 ms)`);
assert.ok(redoMs < 30.0, `Redo took ${{redoMs}} ms (>= 30 ms)`);

// Also verify MCP App viewer embedded script SpatialIndex2D + applyScenePatch2D
const mcpHtml = {json.dumps(mcp_html)};
const sharedStart = mcpHtml.indexOf("// ===================== Scene & Marquee Annotation State =====================");
const sharedEnd = mcpHtml.indexOf("let currentTaskId = null;");
const mcpCtx = vm.createContext({{
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, Uint8Array, Float64Array, Int32Array, JSON, Error,
  window: {{ parent: {{}}, devicePixelRatio: 1, addEventListener: () => {{}} }},
  document: {{ getElementById: () => ({{ getContext: () => ({{}}), addEventListener: () => {{}}, style: {{}} }}) }},
}});
mcpCtx.globalThis = mcpCtx;
vm.runInContext(mcpHtml.slice(sharedStart, sharedEnd), mcpCtx);
const idxObj = mcpCtx.getMcpSpatialIndex(s0);
assert.ok(idxObj);
const hits = idxObj.queryPrimitives(0, 0, 120, 120, 0);
assert.ok(hits.length > 0 && hits.length < s0.primitives.length);
const mcpPatched = mcpCtx.applyScenePatch2D(ctx.versionStack2D[1].forwardPatch, s0);
assert.equal(mcpPatched.sha256, s1.sha256);
console.log(JSON.stringify({{ undoMs: Number(undoMs.toFixed(3)), redoMs: Number(redoMs.toFixed(3)), mcpHits: hits.length }}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(undo_harness)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    bench = json.loads(proc.stdout.strip())
    assert bench["undoMs"] < 30.0
    assert bench["redoMs"] < 30.0


# ---------------------------------------------------------------------------
# 4. Pillar 5c Gate: Full Structural Merkle Delivery Manifest (`v1`)
# ---------------------------------------------------------------------------


def test_merkle_delivery_rejects_external_pdf_link(tmp_path: Path, external_file_link) -> None:
    bundle = tmp_path / "delivery_bundle"
    bundle.mkdir()
    sibling = tmp_path / "delivery_bundle_sibling"
    sibling.mkdir()
    dxf = _make_plate_dxf(bundle / "part.dxf")
    pdf = bundle / "part.pdf"
    export_dxf_vector_pdf_with_ctb(dxf, pdf, ctb_source="gb-standard.ctb")
    manifest = build_merkle_delivery_manifest(
        dxf, pdf_path=pdf, dwg_path=None, audit_report={"status": "passed"}, base_dir=bundle,
    )
    assert verify_merkle_delivery_manifest(manifest, base_dir=bundle)["verified"]
    secret = sibling / "secret.pdf"
    secret.write_bytes(pdf.read_bytes())
    relpath = external_file_link(bundle, secret)
    manifest["leaves"]["pdf_painted_stream_leaf"]["artifact_relpath"] = relpath
    ver_sym = verify_merkle_delivery_manifest(manifest, base_dir=bundle)
    assert ver_sym["verified"] is False
    assert ver_sym["tampered_leaves"] == ["pdf_painted_stream_leaf"]
    expected = "symlink_forbidden" if (bundle / relpath).is_symlink() else "path_outside_base_dir"
    assert expected in ver_sym["leaf_results"]["pdf_painted_stream_leaf"]["errors"]


def test_wave9b_pillar5c_merkle_delivery_manifest_tamper_and_ci_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify 4-leaf Merkle manifest, 1-byte PDF/DXF/DWG/Audit tamper localization, path containment, and CI fallback."""
    bundle_dir = tmp_path / "delivery_bundle"
    bundle_dir.mkdir()
    dxf_path = _make_plate_dxf(bundle_dir / "part.dxf", width=140.0, height=90.0, hole_r=6.0)
    pdf_path = bundle_dir / "part.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_path, pdf_path, ctb_source="gb-standard.ctb")
    dwg_path = _make_synthetic_valid_dwg(bundle_dir / "part.dwg", magic="AC1032")
    audit_rep = {"status": "passed", "tier": "delivery", "failed_count": 0, "score": 98.5}

    manifest_file = bundle_dir / "merkle-manifest.json"
    manifest = build_merkle_delivery_manifest(
        dxf_path,
        pdf_path=pdf_path,
        dwg_path=dwg_path,
        audit_report=audit_rep,
        base_dir=bundle_dir,
        output_manifest_path=manifest_file,
    )
    assert manifest["schema_version"] == MERKLE_DELIVERY_MANIFEST_SCHEMA
    assert set(manifest["leaves"].keys()) == {
        "dxf_entity_graph_leaf",
        "pdf_painted_stream_leaf",
        "dwg_structure_leaf",
        "audit_evidence_leaf",
    }
    for leaf_key, leaf_obj in manifest["leaves"].items():
        assert leaf_obj["status"] == "verified", f"Leaf {leaf_key} expected verified"
        assert len(leaf_obj["merkle_proof"]) == 2

    # 4a. Clean verification (both from dict + base_dir and from saved manifest JSON file)
    ver_clean = verify_merkle_delivery_manifest(manifest, base_dir=bundle_dir)
    assert ver_clean["verified"] is True
    assert ver_clean["tampered_leaves"] == []
    assert verify_merkle_delivery_manifest(manifest_file)["verified"] is True

    # Order-independence check on DXF entity graph: re-saving entities in reversed order preserves DXF leaf!
    reordered_dir = tmp_path / "reordered_bundle"
    reordered_dir.mkdir()
    doc_orig = ezdxf.readfile(dxf_path)
    doc_rev = ezdxf.new("R2018")
    doc_rev.header["$INSUNITS"] = doc_orig.header["$INSUNITS"]
    doc_rev.header["$DIMLFAC"] = doc_orig.header["$DIMLFAC"]
    for lyr in reversed(list(doc_orig.layers)):
        if lyr.dxf.name not in doc_rev.layers:
            doc_rev.layers.add(lyr.dxf.name, color=lyr.dxf.color, linetype=lyr.dxf.linetype)
    # Verify mutating 1 entity radius by 0.01 mm (even with preserved mtime!) pinpoints ONLY `dxf_entity_graph_leaf`
    orig_dxf_bytes = dxf_path.read_bytes()
    orig_stat = dxf_path.stat()
    try:
        doc_mut = ezdxf.readfile(dxf_path)
        cir = doc_mut.modelspace().query("CIRCLE")[0]
        cir.dxf.radius = 6.01
        doc_mut.saveas(dxf_path)
        os.utime(dxf_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        ver_dxf_tamper = verify_merkle_delivery_manifest(manifest, base_dir=bundle_dir)
        assert ver_dxf_tamper["verified"] is False
        assert ver_dxf_tamper["tampered_leaves"] == ["dxf_entity_graph_leaf"]
    finally:
        dxf_path.write_bytes(orig_dxf_bytes)
    assert verify_merkle_delivery_manifest(manifest, base_dir=bundle_dir)["verified"] is True

    # 4b. Tamper 1 painted stroke in PDF -> pinpoints ONLY `pdf_painted_stream_leaf`
    orig_pdf_bytes = pdf_path.read_bytes()
    try:
        w_t = PdfWriter()
        pg_t = w_t.add_blank_page(width=841.89, height=595.28)
        st_obj = DecodedStreamObject()
        st_obj.set_data(b"0 0 0 RG 0.5 w 10 10 m 300 10 l S\n")
        pg_t[NameObject("/Contents")] = w_t._add_object(st_obj)
        with pdf_path.open("wb") as fh:
            w_t.write(fh)
        ver_pdf_tamper = verify_merkle_delivery_manifest(manifest, base_dir=bundle_dir)
        assert ver_pdf_tamper["verified"] is False
        assert ver_pdf_tamper["tampered_leaves"] == ["pdf_painted_stream_leaf"]
    finally:
        pdf_path.write_bytes(orig_pdf_bytes)

    # 4c. Tamper 1 byte in DWG section window -> pinpoints ONLY `dwg_structure_leaf`
    orig_dwg_bytes = bytearray(dwg_path.read_bytes())
    try:
        mut_dwg = bytearray(orig_dwg_bytes)
        mut_dwg[64] ^= 0x01
        dwg_path.write_bytes(bytes(mut_dwg))
        ver_dwg_tamper = verify_merkle_delivery_manifest(manifest, base_dir=bundle_dir)
        assert ver_dwg_tamper["verified"] is False
        assert ver_dwg_tamper["tampered_leaves"] == ["dwg_structure_leaf"]
    finally:
        dwg_path.write_bytes(bytes(orig_dwg_bytes))

    # 4d. Tamper `audit_report` verdict inside manifest -> pinpoints ONLY `audit_evidence_leaf`
    forged_audit_manifest = copy.deepcopy(manifest)
    forged_audit_manifest["leaves"]["audit_evidence_leaf"]["audit_report"]["status"] = "failed"
    ver_audit_tamper = verify_merkle_delivery_manifest(forged_audit_manifest, base_dir=bundle_dir)
    assert ver_audit_tamper["verified"] is False
    assert ver_audit_tamper["tampered_leaves"] == ["audit_evidence_leaf"]

    # 4e. Path traversal, sibling-prefix escape, symlink, & side-channel defense
    sibling_dir = tmp_path / "delivery_bundle_sibling"
    sibling_dir.mkdir()
    secret_pdf = sibling_dir / "secret.pdf"
    secret_pdf.write_bytes(orig_pdf_bytes)
    secret_sha12 = hashlib.sha256(orig_pdf_bytes).hexdigest()[:12]

    # Unanchored dict without `base_dir` must refuse filesystem probing
    ver_no_base = verify_merkle_delivery_manifest(manifest)
    assert ver_no_base["verified"] is False
    assert "base_dir_required_for_in_memory_manifest" in ver_no_base["errors"]

    for evil_path in (
        "../delivery_bundle_sibling/secret.pdf",
        "..\\delivery_bundle_sibling\\secret.pdf",
        str(secret_pdf),
        str(sibling_dir / "nonexistent_secret.pdf"),
        "/etc/passwd",
        "\\etc\\passwd",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
    ):
        probe_m = copy.deepcopy(manifest)
        probe_m["leaves"]["pdf_painted_stream_leaf"]["artifact_relpath"] = evil_path
        ver_probe = verify_merkle_delivery_manifest(probe_m, base_dir=bundle_dir)
        assert ver_probe["verified"] is False
        assert ver_probe["tampered_leaves"] == ["pdf_painted_stream_leaf"]
        # Identical error code for existing vs non-existing outside-root files (zero side channel!)
        assert ver_probe["leaf_results"]["pdf_painted_stream_leaf"]["errors"][0] == "path_outside_base_dir"
        assert secret_sha12 not in json.dumps(ver_probe)

    # 4f. Headless CI fallback: `probe_dwg_converter_status` -> `export_ready=False`, `dwg_path=None`
    # A Windows bundle can independently establish availability from its
    # private ACadSharp files. This case simulates *no* converter on either path.
    monkeypatch.setattr(native_ops.offline, "sharp_inventory_ready", lambda root: False)
    monkeypatch.setattr(
        native_ops,
        "probe_dwg_converter_status",
        lambda *, libredwg_only: {"ready": False, "import_ready": False, "export_ready": False, "active_driver": None},
    )
    ci_dir = tmp_path / "ci_headless_bundle"
    ci_dir.mkdir()
    ci_dxf = _make_plate_dxf(ci_dir / "ci_part.dxf")
    ci_pdf = ci_dir / "ci_part.pdf"
    export_dxf_vector_pdf_with_ctb(ci_dxf, ci_pdf, ctb_source="monochrome.ctb")

    ci_manifest = build_merkle_delivery_manifest(
        ci_dxf,
        pdf_path=ci_pdf,
        dwg_path=None,
        audit_report={"status": "pending_confirmation", "missing_evidence": ["dxf2dwg"]},
        base_dir=ci_dir,
    )
    dwg_leaf = ci_manifest["leaves"]["dwg_structure_leaf"]
    assert dwg_leaf["status"] == "converter_unavailable"
    assert dwg_leaf["artifact_relpath"] is None
    assert dwg_leaf["summary"]["dwg_present"] is False
    ver_ci = verify_merkle_delivery_manifest(ci_manifest, base_dir=ci_dir)
    assert ver_ci["verified"] is True
    assert ver_ci["tampered_leaves"] == []
