"""Build and verify the 3 public reproducible CAD acceptance counterexample bundles.

Covers the three high-priority engineering verification failure classes:
1. `case-01-fake-dim-wrong-geometry`: 标注数字正确但实际几何错误（篡改标注文字伪装合规，真实圆孔/边长及跨图配合尺寸错误）
2. `case-02-collateral-entity-damage`: 局部修改误伤其他图元（授权改单孔却误移邻近销孔、误删基准线）
3. `case-03-stale-acceptance-after-edit`: 图纸改了却沿用旧验收结果（签发验收与批注账本后私改图纸，哈希失配自动失效）

Usage:
  # Rebuild and verify all 3 public bundles in-place:
  python examples/public-regressions/build_and_verify_cases.py

  # Verify existing committed bundles without regenerating DXFs:
  python examples/public-regressions/build_and_verify_cases.py --verify-only
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

import ezdxf

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "runtime" / "cad-2d-skill" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from cad_skill_core.benchmark.regression_flywheel import (  # noqa: E402
    export_acceptance_issue_to_regression_bundle,
    run_acceptance_regression_bundle,
)
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance  # noqa: E402
from cad_skill_core.revision.common import sha256_file  # noqa: E402


def _sanitize_paths_for_public_repo(obj: Any, repo_root: Path) -> Any:
    """Normalize machine-local absolute paths into clean repo-relative POSIX paths for committed reports."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "generated_at":
                out[k] = "2026-01-01T00:00:00Z"
            else:
                out[k] = _sanitize_paths_for_public_repo(v, repo_root)
        return out
    if isinstance(obj, list):
        return [_sanitize_paths_for_public_repo(x, repo_root) for x in obj]
    if isinstance(obj, str):
        for cand_root in (repo_root.resolve(), repo_root):
            prefix = str(cand_root)
            if obj.lower().startswith(prefix.lower()):
                rel = obj[len(prefix) :].lstrip("/\\").replace("\\", "/")
                return rel or "."
        if ("/pytest-" in obj or "/tmp" in obj or "\\Temp\\" in obj) and ("/" in obj or "\\" in obj):
            return Path(obj).name
    return obj


def _new_mm_doc() -> ezdxf.document.Drawing:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    # setup=True defaults to a metre-based EZDXF style. These coordinates are mm.
    doc.header["$DIMLFAC"] = 1.0
    style = doc.dimstyles.get("EZDXF")
    style.update_dxf_attribs({
        "dimlfac": 1.0, "dimtxt": 2.5, "dimasz": 2.5, "dimgap": 0.75,
        "dimexo": 1.0, "dimexe": 2.0, "dimdec": 2, "dimdsep": ord("."),
    })
    if "OUTLINE" not in doc.layers:
        doc.layers.add("OUTLINE", color=7, lineweight=70)
    if "DIM" not in doc.layers:
        doc.layers.add("DIM", color=3, lineweight=35)
    if "CENTER" not in doc.layers:
        doc.layers.add("CENTER", color=1, lineweight=35)
    return doc


def _build_case_01_fake_dim_wrong_geometry(out_root: Path, tmp_dir: Path) -> dict[str, Any]:
    """Case 01: Displayed dimension says `⌀20` and `100`, while actual geometry is `⌀16` and `85`."""
    # 1. Mating shaft sheet (`⌀20` journal)
    shaft_doc = _new_mm_doc()
    s_msp = shaft_doc.modelspace()
    s_msp.add_lwpolyline([(0, -10), (60, -10), (60, 10), (0, 10)], close=True, dxfattribs={"layer": "OUTLINE"})
    shaft_circle = s_msp.add_circle((90, 0), 10.0, dxfattribs={"layer": "OUTLINE"})  # True diameter = 20.0 mm
    shaft_path = tmp_dir / "mating_shaft.dxf"
    shaft_doc.saveas(shaft_path)

    # 2. Faulty bearing plate: actual width=85, actual bore diameter=16 (r=8), but dimensions lie ("100" and "⌀20")!
    bad_doc = _new_mm_doc()
    b_msp = bad_doc.modelspace()
    plate_poly = b_msp.add_lwpolyline([(0, 0), (85, 0), (85, 60), (0, 60)], close=True, dxfattribs={"layer": "OUTLINE"})
    bad_bore = b_msp.add_circle((42.5, 30), 8.0, dxfattribs={"layer": "OUTLINE"})  # Actual ⌀16.0, NOT ⌀20!
    d_len = b_msp.add_linear_dim(
        base=(42.5, -12),
        p1=(0, 0),
        p2=(85, 0),
        text="100",  # Deceptive manual text override!
        dxfattribs={"layer": "DIM"},
    )
    d_len.render()
    d_dia = b_msp.add_linear_dim(
        base=(42.5, 48),
        p1=(34.5, 30),
        p2=(50.5, 30),
        text="⌀20",  # Deceptive diameter override!
        dxfattribs={"layer": "DIM"},
    )
    d_dia.render()
    faulty_path = tmp_dir / "faulty_plate.dxf"
    bad_doc.saveas(faulty_path)

    # 3. Fixed bearing plate: edit from faulty_plate.dxf so entity handles stay identical while true geometry is corrected!
    ok_doc = ezdxf.readfile(faulty_path)
    ok_msp = ok_doc.modelspace()
    ok_poly = ok_doc.entitydb[str(plate_poly.dxf.handle)]
    ok_poly.set_points([(0, 0), (100, 0), (100, 60), (0, 60)])
    ok_poly.closed = True
    ok_bore = ok_doc.entitydb[str(bad_bore.dxf.handle)]
    ok_bore.dxf.center = (50.0, 30.0, 0.0)
    ok_bore.dxf.radius = 10.0  # True ⌀20.0!
    # Replace deceptive overridden dimensions with genuine associative `<>` dimensions
    for old_dim_h in (str(d_len.dimension.dxf.handle), str(d_dia.dimension.dxf.handle)):
        if old_dim_h in ok_doc.entitydb:
            ok_msp.delete_entity(ok_doc.entitydb[old_dim_h])
    ok_len = ok_msp.add_linear_dim(base=(50, -12), p1=(0, 0), p2=(100, 0), dxfattribs={"layer": "DIM"})
    ok_len.render()
    ok_dia = ok_msp.add_linear_dim(base=(50, 50), p1=(40, 30), p2=(60, 30), text="⌀<>", dxfattribs={"layer": "DIM"})
    ok_dia.render()
    fixed_path = tmp_dir / "fixed_plate.dxf"
    ok_doc.saveas(fixed_path)

    manifest = {
        "schema": "cad-drawing-set/v1",
        "units": "mm",
        "drawings": [
            {
                "id": "shaft",
                "path": shaft_path.name,
                "sha256": sha256_file(shaft_path),
                "editable": False,
            },
            {
                "id": "plate",
                "path": faulty_path.name,
                "sha256": sha256_file(faulty_path),
                "editable": True,
            },
        ],
        "parameters": [
            {
                "id": "FIT_BORE_DIA_20",
                "expected": 20.0,
                "tolerance": 1e-3,
                "members": [
                    {
                        "drawing": "shaft",
                        "selector": {"handle": str(shaft_circle.dxf.handle)},
                        "measure": "diameter",
                    },
                    {
                        "drawing": "plate",
                        "selector": {"handle": str(bad_bore.dxf.handle)},
                        "measure": "diameter",
                    },
                ],
            }
        ],
    }
    manifest_path = tmp_dir / "drawing-set.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    return export_acceptance_issue_to_regression_bundle(
        out_root,
        case_id="case-01-fake-dim-wrong-geometry",
        title="反例 01：标注数字正确但实际几何错误",
        description_zh=(
            "底板零件图上的尺寸文字被人工强行覆写为 `100` 与 `⌀20`，看似与轴零件图（`⌀20` 配合轴颈）一致，"
            "但底板真实多段线跨度仅为 `85 mm`、真实圆孔直径仅为 `16 mm`。统一验收同时拦截『标注文字与真实几何不符』与『跨图配合实测不一致』。"
        ),
        faulty_dxf_path=faulty_path,
        fixed_dxf_path=fixed_path,
        fixed_filename="fixed-mm.dxf",
        drawing_set_manifest_path=manifest_path,
        expected_failed_checks=["geometry_and_dimension_truth", "cross_drawing_set_consistency"],
    )


def _build_case_02_collateral_entity_damage(out_root: Path, tmp_dir: Path) -> dict[str, Any]:
    """Case 02: Local hole edit accidentally moves neighboring dowel hole and deletes datum axis."""
    base_doc = _new_mm_doc()
    msp = base_doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    hole_target = msp.add_circle((35, 40), 6.0, dxfattribs={"layer": "OUTLINE"})   # Authorized target #H1 (⌀12 -> ⌀16)
    hole_neighbor = msp.add_circle((90, 40), 5.0, dxfattribs={"layer": "OUTLINE"})  # Untouched dowel #H2 (must stay at 90,40 r=5)
    datum_axis = msp.add_line((0, 40), (120, 40), dxfattribs={"layer": "CENTER"})   # Untouched center axis
    baseline_path = tmp_dir / "baseline.dxf"
    base_doc.saveas(baseline_path)

    target_handle = str(hole_target.dxf.handle)
    neighbor_handle = str(hole_neighbor.dxf.handle)
    axis_handle = str(datum_axis.dxf.handle)

    # Faulty edit: enlarges target hole to r=8 (⌀16), BUT shifts neighbor dowel to x=96 and deletes datum_axis!
    bad_doc = ezdxf.readfile(baseline_path)
    bad_doc.entitydb[target_handle].dxf.radius = 8.0
    bad_doc.entitydb[neighbor_handle].dxf.center = (96.0, 40.0, 0.0)
    bad_doc.modelspace().delete_entity(bad_doc.entitydb[axis_handle])
    faulty_path = tmp_dir / "faulty_collateral.dxf"
    bad_doc.saveas(faulty_path)

    # Clean edit: enlarges ONLY authorized target hole to r=8, leaving all other handles untouched
    ok_doc = ezdxf.readfile(baseline_path)
    ok_doc.entitydb[target_handle].dxf.radius = 8.0
    fixed_path = tmp_dir / "fixed_isolated.dxf"
    ok_doc.saveas(fixed_path)

    return export_acceptance_issue_to_regression_bundle(
        out_root,
        case_id="case-02-collateral-entity-damage",
        title="反例 02：局部修改误伤其他图元",
        description_zh=(
            f"改图任务仅授权把左侧安装孔 `#{target_handle}` 从 `⌀12` 扩孔至 `⌀16`。"
            f"错误改图结果在扩孔同时误将右侧定位销孔 `#{neighbor_handle}` 平移了 `6 mm` 并误删了中心基准线 `#{axis_handle}`，"
            "被 `modification_scope_untouched` 非目标图元快照比对精准拦截。"
        ),
        faulty_dxf_path=faulty_path,
        fixed_dxf_path=fixed_path,
        baseline_dxf_path=baseline_path,
        authorized_handles=[target_handle],
        expected_failed_checks=["modification_scope_untouched"],
    )


def _build_case_03_stale_acceptance_after_edit(out_root: Path, tmp_dir: Path) -> dict[str, Any]:
    """Case 03: Drawing modified after `acceptance-report.json` and `comment-ledger.json` were issued."""
    v1_doc = _new_mm_doc()
    msp = v1_doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 70), (0, 70)], close=True, dxfattribs={"layer": "OUTLINE"})
    main_hole = msp.add_circle((50, 35), 12.0, dxfattribs={"layer": "OUTLINE"})
    v1_path = tmp_dir / "verified_v1.dxf"
    v1_doc.saveas(v1_path)
    v1_sha = sha256_file(v1_path)

    ledger = {
        "schema": "cad-comment-ledger/v1",
        "drawing_sha256": v1_sha,
        "units": "mm",
        "tolerance": 1e-4,
        "padding": 4.0,
        "comments": [
            {
                "id": "REV-C1",
                "text": "主通孔半径保持 12mm (⌀24)",
                "source": {"reviewer": "chief-engineer"},
                "targets": [{"handle": str(main_hole.dxf.handle)}],
                "checks": [
                    {
                        "type": "property",
                        "target": {"handle": str(main_hole.dxf.handle)},
                        "attribute": "radius",
                        "value": 12.0,
                    }
                ],
            }
        ],
    }
    ledger_path = tmp_dir / "comment-ledger.json"
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")

    # Issue genuine passing acceptance report on v1
    prior_acc_path = tmp_dir / "acceptance-report.json"
    v1_acc = run_unified_acceptance(
        v1_path,
        tier="light",
        comment_ledger=ledger_path,
        output_report_path=prior_acc_path,
    )
    assert v1_acc["status"] == "passed"

    # Now mutate the DXF silently (changing hole radius 12 -> 9.5) while keeping old v1 ledger & acceptance report!
    stealth_doc = ezdxf.readfile(v1_path)
    stealth_doc.entitydb[str(main_hole.dxf.handle)].dxf.radius = 9.5
    stealth_path = tmp_dir / "faulty_mutated_after_signoff.dxf"
    stealth_doc.saveas(stealth_path)

    return export_acceptance_issue_to_regression_bundle(
        out_root,
        case_id="case-03-stale-acceptance-after-edit",
        title="反例 03：图纸改了却沿用旧验收结果",
        description_zh=(
            "图纸 `verified_v1.dxf` 通过审查并生成了绑定文件 SHA-256 的 `prior-acceptance-report.json` 与 `comment-ledger.json`。"
            "随后图纸几何被改动（主孔半径由 `12 mm` 变为 `9.5 mm`，文件哈希改变），却试图继续沿用旧验收报告与旧批注账本出图。"
            "统一验收立即触发哈希失效保护，同时拦截过期验收报告与过期批注账本。"
        ),
        faulty_dxf_path=stealth_path,
        fixed_dxf_path=v1_path,
        comment_ledger_path=ledger_path,
        prior_acceptance_report_path=prior_acc_path,
        expected_failed_checks=["artifact_hash_freshness", "comment_ledger_verification"],
    )


def build_all_public_cases(public_root: Path) -> list[dict[str, Any]]:
    public_root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        for builder in (
            _build_case_01_fake_dim_wrong_geometry,
            _build_case_02_collateral_entity_damage,
            _build_case_03_stale_acceptance_after_edit,
        ):
            sub_tmp = tmp / builder.__name__
            sub_tmp.mkdir(parents=True, exist_ok=True)
            res = builder(public_root, sub_tmp)
            # Sanitize machine-local absolute paths in committed check-report.json
            cdir = Path(res["bundle_dir"])
            clean_res = _sanitize_paths_for_public_repo(res, REPO_ROOT)
            (cdir / "check-report.json").write_text(
                json.dumps(clean_res, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            results.append(clean_res)
    return results


def verify_all_public_cases(public_root: Path) -> list[dict[str, Any]]:
    bundle_files = sorted(public_root.glob("case-*/bundle.json"))
    if len(bundle_files) < 3:
        raise RuntimeError(f"expected >=3 public regression bundles in {public_root}, found {len(bundle_files)}")
    results = [run_acceptance_regression_bundle(bf.parent) for bf in bundle_files]
    return [_sanitize_paths_for_public_repo(r, REPO_ROOT) for r in results]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify public reproducible CAD regression cases.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Target directory for public regression bundles.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Re-run verification on existing bundles without regenerating input DXFs.",
    )
    args = parser.parse_args(argv)

    results = verify_all_public_cases(args.root) if args.verify_only else build_all_public_cases(args.root)
    all_ok = all(r["passed"] for r in results)
    summary = {
        "total_cases": len(results),
        "passed_cases": sum(1 for r in results if r["passed"]),
        "all_passed": all_ok,
        "cases": [
            {
                "case_id": r["case_id"],
                "title": r["title"],
                "passed": r["passed"],
                "expected_failed_checks": r["expected_failed_checks"],
                "actual_failed_checks": r["actual_failed_checks"],
                "fixed_passed": r["fixed_passed"],
            }
            for r in results
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
