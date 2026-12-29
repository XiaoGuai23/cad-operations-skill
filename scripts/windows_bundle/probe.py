"""Verify a real, private DXF → DWG → DXF round trip, without desktop CAD."""
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import tempfile

def check(ok, message):
    if not ok:
        raise RuntimeError(message)

def check_dependencies(bundle, version):
    """Check the private Win64 runtime against the lock and its active dependency markers."""
    from importlib.metadata import distributions
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    records=json.loads((bundle/"licenses/dependencies.lock.json").read_text("utf8"))
    locked={canonicalize_name(item["name"]):item["version"] for item in records}
    check(len(locked)==len(records), "离线组件清单存在重复项")
    locked["cad-operations-skill"]=version
    packages=list(distributions(path=[str(bundle/"py/pkgs")]))
    actual={canonicalize_name(item.name):item.version for item in packages}
    check(locked==actual and len(actual)==len(packages), "离线组件与版本清单不符")
    for package in packages:
        for raw in package.requires or ():
            requirement=Requirement(raw)
            if requirement.marker and not requirement.marker.evaluate({"extra":""}):
                continue
            dependency=canonicalize_name(requirement.name)
            check(dependency in actual and actual[dependency] in requirement.specifier,
                  "离线组件依赖不匹配 "+package.name+" / "+raw)
    return locked

def main():
    bundle = Path(__file__).resolve().parent
    root = bundle.parents[1]
    import cad_skill_core
    import ezdxf
    import pypdfium2
    import numpy
    import matplotlib
    import docx
    import reportlab
    import uvicorn
    import manifold3d
    import cryptography
    import cffi
    import _cffi_backend
    import pycparser
    from cryptography.hazmat.bindings import _rust
    from cad_skill_core import cad_cn
    from cad_skill_core.cad_drivers import _libredwg_bylayer
    from cad_skill_core.modeling3d.sw_features import examples, rebuild
    from cad_skill_core.modeling3d.sw_delivery import installed_bridge
    from cad_skill_core.mcp.sw_studio import editor_html
    from cad_skill_core.cad_drivers.native_ops import _find_libredwg_cli
    from cad_skill_core.cad_drivers._libredwg_plot import supported
    from cad_skill_core.geometry.dxf_writer import _add_layers, _add_linetypes
    from cad_skill_core.geometry.gear_pair import MountedGear, draw_gear_pair_section
    from cad_skill_core.geometry.gear_section import SpurGearParameters
    from cad_skill_core.standards import load_standard
    from cad_skill_core.mcp.http_app import create_mcp_http_app
    check(sys.flags.isolated and sys.dont_write_bytecode, "运行环境未隔离")
    for m in (ezdxf, numpy, pypdfium2, matplotlib, docx, reportlab, cad_skill_core, cad_cn,
              _libredwg_bylayer, manifold3d, cryptography, cffi, _cffi_backend, pycparser, _rust):
        check(Path(m.__file__).resolve().is_relative_to(bundle), "加载了外部 Python 组件 " + m.__name__)
    metadata = json.loads((bundle / "skills/cad-operations/skill-version.json").read_text("utf8"))
    check(metadata["version"] == cad_skill_core.__version__ and
          metadata["bundle_id"] == f"CAD-Skill-{cad_skill_core.__version__}-Win64","技能版本不一致")
    locked=check_dependencies(bundle,cad_skill_core.__version__)
    for lib in (cryptography,cffi,pycparser):
        check(lib.__version__==locked[lib.__name__],
              "离线组件与版本清单不符 "+lib.__name__)
    router = (bundle / "skills/cad-operations/SKILL.md").read_text("utf8")
    check("solidworks-mcp.md" in router and "local-drawing.md" in router and
          all(word in router for word in ("cad-cn.exe", "--bundle-info", "--runtime-info", "--doctor --json",
                                         "drawing-workflow.md", "$cadHome")), "技能主指引缺少私有运行入口或验收指引")
    guide = (bundle / "skills/cad-operations/references/gear-sections.md").read_text("utf8")
    check("gear-sections.md" in router and "check-gears" in guide and "--expect-sections" in guide,
          "缺少齿轮剖视检查指引")
    check(installed_bridge() == bundle / "sw-bridge.exe", "SOLIDWORKS 建模组件校验失败")
    check('id="addBoss"' in editor_html() and 'id="native"' in editor_html(), "工作树页面校验失败")
    flange = rebuild(examples()["flange"])
    check(len(flange.steps) == 6 and flange.plan["bounds"] == [-85, -85, 0, 85, 85, 50]
          and 469000 < flange.mesh.signed_volume_mm3() < 470000, "工作树重建测试未通过")
    writer = _find_libredwg_cli("dxf2dwg")
    reader = _find_libredwg_cli("dwg2dxf")
    check(writer == bundle / "dwg" / "dxf2dwg.exe" and reader == bundle / "dwg" / "dwg2dxf.exe"
          and supported(writer), "DWG 组件校验失败")
    with tempfile.TemporaryDirectory(dir=root / "cache",prefix="check-") as d:
        tmp = Path(d)
        workspace = tmp / "studio"
        workspace.mkdir()
        app = create_mcp_http_app(workspace)
        check(app is not None, "工作台组件未就绪")
        doc = ezdxf.new("R2018", units=4)
        profile = load_standard("gb-mechanical")
        _add_linetypes(doc, profile)
        _add_layers(doc, profile)
        doc.styles.add("CN", font="msyh.ttc")
        doc.dimstyles.add("DIM", dxfattribs={"dimtxsty":"CN", "dimtxt":3.5, "dimasz":2.5,
            "dimtad":1,"dimdec":2,"dimdsep":46,"dimclrd":4,"dimclrt":3,"dimclre":5})
        doc.header["$CLAYER"] = "OUTLINE"
        doc.header["$CECOLOR"] = 5
        msp = doc.modelspace()
        msp.add_line((0,0),(120,0),dxfattribs={"layer":"OUTLINE","color":1})
        msp.add_text("中文标注",dxfattribs={"layer":"TEXT","style":"CN","height":3.5}).set_placement((5,6))
        dim = msp.add_linear_dim(base=(0,-12),p1=(0,0),p2=(120,0),text="<>",
                                 dimstyle="DIM",dxfattribs={"layer":"DIM"})
        dim.render()
        # Check two meshing wheels on continuous shafts in the same offline round trip.
        pinion = SpurGearParameters(module_mm=4, teeth=24, face_width=52, bore_diameter=30)
        wheel = SpurGearParameters(module_mm=4, teeth=41, face_width=60, bore_diameter=40,
            hub_width=68, hub_diameter=68, rim_inner_diameter=128, web_thickness=16,
            web_hole_count=6, web_hole_diameter=10, web_hole_pcd=98)
        draw_gear_pair_section(msp, MountedGear(pinion, (200,120), (-70,70)),
                               MountedGear(wheel, (330,120), (-82,76)))
        src = tmp / "probe.dxf"
        doc.saveas(src)
        out = tmp / "proof"
        result = cad_cn.run(SimpleNamespace(input=src,generated=True,out=out,
                 dwg=True,minimum=1,frame=None,require=["中文标注"],expect_sections=2))
        check(not result["errors"], "DWG 实测未通过 " + " ".join(result["errors"]))
        found = result["readback"]
        gears = found["gear_contours"]
        check(gears["status"] == "passed" and gears["detected"] == 2 and
              [s["view"] for s in gears["sections"]] == ["assembly", "assembly"],
              "双轮啮合剖视未通过 DWG 回读")
        check(found["dynamic"] == 1 and not found["object_color_overrides"] and found["CECOLOR"] == 256,
              "标注或随层颜色未通过回读")
        check(len(cad_cn.LAYERS)==8 and all(found["layers"].get(name) == aci for name,aci in cad_cn.LAYERS.values()),
              "中文图层或打印配色不一致")
        check((out / "sheet.dwg").read_bytes()[:6] == b"AC1032", "DWG 文件头不完整")
        # Test the second implementation itself, not a fallback that could
        # actually repeat the successful primary conversion.
        from cad_skill_core.cad_drivers import offline_engines as engines, libredwg
        from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence
        check(engines.packaged_tool("dwgread") and engines.packaged_tool("dwgwrite")
              and engines.sharp_worker(), "备用转换组件完整性检查失败")
        sharp=engines.sharp_convert(out/"sheet.dxf",tmp/"second","check",reading=False,timeout=40)
        check(sharp["status"]=="succeeded","备用 DWG 写入器自检失败")
        reopened=engines.sharp_convert(Path(sharp["dwg_path"]),tmp/"second","read",reading=True,timeout=40)
        check(reopened["status"]=="succeeded","备用 DWG 读取器自检失败")
        rb=Path(reopened["dxf_path"])
        eq=verify_dxf_structural_equivalence(out/"sheet.dxf",rb,compare_edit_geometry=True)
        check(eq.status=="passed" and libredwg.compare_native_dimensions(out/"sheet.dxf",rb)==1,
              "第二引擎未通过几何或标注回读检查")
        print(json.dumps(dict(version=cad_skill_core.__version__,bundle_id=metadata["bundle_id"],
                   verified_engines=["libredwg","acadsharp"],backup_programs=True,
                   driver="LibreDWG 0.15",dwg="AC1032",native_desktop_checked=False,
                   dimensions=1,layers=8,bylayer=True,gear_sections=gears["detected"],
                   sw_features=len(flange.steps),pending=result["pending"]),ensure_ascii=False))

if __name__ == "__main__":
    main()
