"""Offline package acceptance. Never install into the developer's actual profile."""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, gettempdir

# These original builds implement --sandbox. Never execute an unrecognized
# previous installer in an automated migration test.
PREVIOUS={
    "397dfe6ef2e5708b496ef76a488132695943e23979c554a37a87bedd080ba251":"2.18.1",
    "d2fb8e7b98e3dd7f9a43d1dca0e7554b0fd5fe52b044973a6ae7e26ed429d955":"2.18.0",
    "574c2730f47bc811d51284adda8e83e21aa0fba7352f3b83f4f2657d3d9e30ac":"2.17.6",
    "dad454e36ca7b63766ddbf04cd7c4bc7b6bc2ce93692c3278999e2d761b5abb7":"2.17.5",
    "1788a6459895374a5c131ec0c87dc94d8fb50a21085ac3b54fd2f02f13efac95":"2.17.4",
    "f0942fb933c17cc237ac4b97ce52dff00500347b82c0b84a89d246754eae5f6a":"2.17.3",
    "15ea248a5a0920714762311bd1fd38d68353d4c9c20011660c85bf9152b97c45":"2.16.1",
    "3cc9dd26797e9f556d7d33b7bb4cff8f53346d49f899dcd3eeddb3a90b162381":"2.16.1 SW1",
    "5edb67871cba08da0c058c184b9dc4bb03c86e35c51688628ffc984576a77ec6":"2.17.0",
    "d729d080446a256da61122c588a6749af0cb26acb1447ceab77a377217b6dd41":"2.17.1",
    "92e96710e0b1b99059d90f4201395b37b87e36d55d0a962b95acee0d8c072d3f":"2.17.2",
}

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()

def check_sld(app,info):
    """Check the installed runtime itself, also after an upgrade changed active.txt."""
    spec=importlib.util.spec_from_file_location("sld_release",Path(__file__).with_name("build_sld_kernels.py"))
    builder=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    active=(app/"active.txt").read_text("ascii").strip()
    require(len(active)==13 and active[0]=="r" and all(c in "0123456789abcdef" for c in active[1:]),
            "Unexpected active SLD runtime")
    root=app/"v"/active
    require(info["active"]==active and Path(info["runtime"])==root and Path(info["python"])==root/"py/python.exe",
            "SLD probe would use another runtime")
    notices=root/"licenses/SLD"
    package=root/"py/pkgs/cad_skill_core/electrical"
    status=info["sld_acceleration"]
    require(status["metadata_valid"] and status["notices_valid"] and not status["import_checked"]
            and status["modules"]==dict.fromkeys(builder.KERNELS,True),"SLD integrity report incomplete")
    metadata=json.loads((notices/"build.json").read_bytes())
    require((metadata["compiler"],metadata["sha256"])==(builder.WHEEL,builder.WHEEL_SHA256),
            "Wrong SLD toolchain record")
    require(metadata["sources"]=={n+".cpp":sha(builder.SOURCES/(n+".cpp")) for n in builder.KERNELS},
            "SLD sources differ from the build checkout")
    expected={n+".pyd":sha(package/(n+".pyd")) for n in builder.KERNELS}
    expected.update({"licenses/"+n+".txt":sha(notices/(n+".txt")) for n in builder.NOTICES})
    require(metadata["outputs"]==expected,"Installed SLD modules or notices differ from the build record")
    builder.verify_sld_kernels(root/"py/python.exe")

def check_manifest(root):
    raw=json.loads((root/".cad-operations-manifest.json").read_text("utf-8"))
    combined={**raw["entries"], **raw.get("local_overrides",{})}
    names={k.partition("/")[0] for k in combined}
    require(len(names)==10 and "cad-operations" in names,"Bad skill count")
    for name in names:
        if name+"/SKILL.md" in raw.get("local_overrides",{}):
            continue
        doc=(root/name/"SKILL.md").read_text("utf-8-sig")
        require("name: "+name in doc and "图框" in doc and "cad-skill.exe" in doc
                and doc.count("**Windows 整合包")==1 and doc.count("**本机出图偏好")<=1
                and "--runtime-info" in doc and "$cadHome" in doc
                and "--doctor" in doc and raw["bundle_id"] in doc, name)
        if name in {"cad-operations","cad-2d-geometry","cad-font-annotation"}:
            require("local-drawing.md" in doc and "cad-cn.exe" in doc,name)
    for rel,value in combined.items():
        p=root/rel
        require(p.resolve().is_relative_to(root),rel)
        if value is None:
            require(not p.exists(),rel)
        elif value=="directory":
            require(p.is_dir(),rel)
        else:
            require(sha(p)==value,rel)
    return raw

def current_files(app,roots):
    """Files actually managed by the installer, plus the user's workspace."""
    paths=[p for p in app.iterdir() if p.is_file()]
    for folder in [*roots,app/"workspace"]:
        paths.extend(p for p in folder.rglob("*") if p.is_file())
    return {str(p):sha(p) for p in paths}

def check_gear_cli(run, app, home):
    """Check a complete section, a missing rim edge and an unrecognized second view."""
    cad=app/"cad-skill.exe"
    good, bad=home/"零件 A.dxf", home/"零件 B.dxf"
    run(app/"python-cad.exe","-c","""
import sys, ezdxf
from cad_skill_core.geometry.gear_section import SpurGearParameters, draw_gear_section
doc=ezdxf.new("R2018")
msp=doc.modelspace()
wheel=SpurGearParameters(module_mm=4, teeth=41, face_width=60, bore_diameter=40,
    hub_width=68, hub_diameter=68, rim_inner_diameter=128, web_thickness=16,
    web_hole_count=6, web_hole_diameter=10, web_hole_pcd=98)
entities=draw_gear_section(msp, wheel, origin=(150,120))
doc.saveas(sys.argv[1])
rim=next(e for e in entities if e.dxftype()=="LINE" and
         {tuple(e.dxf.start)[:2],tuple(e.dxf.end)[:2]}=={(180,154),(180,184)})
msp.delete_entity(rim)
doc.saveas(sys.argv[2])
""",good,bad)
    before=(sha(good),sha(bad))
    result=json.loads(run(cad,"check-gears",good,"--expect-sections",1,"--json"))
    require(result["verified"] and result["gear_contours"]["detected"]==1 and
            result["gear_contours"]["sections"][0]["view"]=="part",result)
    missing=json.loads(run(cad,"check-gears",good,"--expect-sections",2,"--json",expected=2))
    require(missing["status"]=="pending_confirmation" and not missing["verified"],missing)
    blocked=json.loads(run(cad,"clean-copy",bad,"--check-only","--json",expected=1))
    require(blocked["status"]=="failed" and not blocked["verified"] and
            "GEAR_RIM_CONTOUR_MISSING" in {e["code"] for e in blocked["gear_contours"]["issues"]},blocked)
    require((sha(good),sha(bad))==before,"Read-only checks changed the gear drawings")

def check_trace_cli(run, app, home):
    source = home / "样图 一.pdf"
    folder = home / "转绘 草稿"
    cad = app / "cad-skill.exe"
    run(app / "python-cad.exe", "-c",
        "import sys; from reportlab.pdfgen.canvas import Canvas; "
        "c=Canvas(sys.argv[1]); c.rect(20,25,120,90); c.circle(80,65,30); c.save()", source)
    report = json.loads(run(cad, "trace-reference", source, "1", folder, "--json"))
    draft = folder / "draft.dxf"
    require(report["status"] == "needs_visual_review" and report["delivery_allowed"] is False
            and report["entities"] == {"CIRCLE": 1, "LINE": 4}
            and report["sha256"] == sha(source) and report["draft_sha256"] == sha(draft)
            and json.loads((folder / "review.json").read_bytes()) == report, "Trace evidence mismatch")
    copy = home / "重命名.dxf"
    copy.write_bytes(draft.read_bytes())
    rejected = json.loads(run(cad, "acceptance", copy, "--tier", "delivery", "--no-native",
                              "--allow-pending", "--json", expected=1))
    require(not rejected["delivery_allowed"] and "REFERENCE_TRACE_DRAFT" in
            {i["code"] for i in rejected["workflow"]["issues"]}, "Trace released as drawing")
    print("PASS reference trace, page and DXF hashes, renamed draft blocked", flush=True)


def check_installer(exe,home,previous=None):
    if previous is not None:
        label=PREVIOUS.get(sha(previous))
        require(label, "Unrecognized prior installer. No installer was run.")
    home.mkdir()
    (home/".cad-test").write_text("Isolated offline acceptance\n", encoding="ascii")
    tmp=home/"tmp"
    tmp.mkdir()
    app=home/"LocalAppData"/"CAD-Skill"
    win=Path(os.environ["SystemRoot"])
    env={k:os.environ[k] for k in ("SystemDrive","SystemRoot","WINDIR","ComSpec","PROCESSOR_ARCHITECTURE",
         "PROCESSOR_IDENTIFIER","NUMBER_OF_PROCESSORS","OS","PATHEXT") if k in os.environ}
    env.update(USERPROFILE=str(home),HOME=str(home),CODEX_HOME=str(home/".codex"),CAD_SKILL_SANDBOX="1",
        HOMEDRIVE=home.drive,HOMEPATH=str(home)[len(home.drive):],
        TEMP=str(tmp),TMP=str(tmp),TMPDIR=str(tmp),LOCALAPPDATA=str(home/"LocalAppData"),
        APPDATA=str(home/"AppData"),PATH=os.pathsep.join([str(win/"System32"),str(win)]))
    def run(*args,timeout=360,answer="",reject=False,expected=0):
        p=subprocess.run(list(map(str,args)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            text=True,encoding="utf8",errors="replace",input=answer,
            cwd=home,env=env,creationflags=subprocess.CREATE_NO_WINDOW,timeout=timeout)
        if reject:
            require(p.returncode!=0, "An older installer downgraded the package")
            return
        if p.returncode!=expected:
            logs=sorted((app/"logs").glob("*.log"))
            tail=logs[-1].read_text("utf8")[-2000:] if logs else ""
            raise RuntimeError(str(p.returncode)+" "+p.stderr[-1000:]+" "+p.stdout[-500:]+"\n"+tail)
        return p.stdout.strip()
    roots=[home/host/"skills" for host in (".codex",".agents")]
    def install():
        run(exe,"--sandbox",home)
        guide = (app/"使用说明.txt").read_text("utf-8-sig")
        require(guide == Path(__file__).with_name("Welcome.txt").read_text("utf-8-sig"),
                "Installed guide differs from the bundled instructions and author details")
        return [check_manifest(r) for r in roots]
    def history():
        return set((app/"history").glob("*/restore.cmd"))
    def restore(record):
        active=(app/"active.txt").read_text("ascii").strip()
        runtime=app/"v"/active
        run(runtime/"py/python.exe","-I","-B","-X","utf8",runtime/"install.py","--restore",
            record.parent.name,answer="YES\n")
        require((record.parent/"restored.txt").is_file(),"Missing restore receipt")
    if previous is not None:
        run(previous,"--sandbox",home)
        prior=run(app/"cad-skill.exe","--version")
        require(prior=="cad-skill "+label.split()[0],"Unexpected prior release")
        preserved=roots[0]/"cad-operations/references/solidworks-mcp.md"
        preserved.write_bytes(preserved.read_bytes()+b"\nCustom workshop instructions\n")
        original=sha(preserved)
        (app/"workspace/customer.dxf").write_bytes(b"Keep this drawing")
        original_files=current_files(app,roots)
        records=history()
        run(exe,"--sandbox-repair",home)
        staged=[check_manifest(r) for r in roots]
        require("$cad-operations" in (home/".codex/AGENTS.md").read_text("utf8"),"Missing CAD routing")
        require(staged[0]["version"]==staged[1]["version"] and
                tuple(map(int,staged[0]["version"].split("."))) > tuple(map(int,label.split()[0].split(".")))
                and run(app/"cad-skill.exe","--version")=="cad-skill "+staged[0]["version"],
                "Release was not upgraded")
        require(sha(preserved)==original,"Customized workflow changed")
        require(not staged[1]["local_overrides"],"Unmodified older defaults not replaced")
        require((roots[1]/"cad-operations/references/gear-sections.md").is_file() and
                "--expect-sections" in run(app/"cad-skill.exe","check-gears","--help"),
                "Upgraded installation missing gear instructions or CLI")
        info=json.loads(run(app/"cad-skill.exe","--bundle-info"))
        check_sld(app,info)
        require(len(info["guide_differences"])==1 and Path(info["guide_differences"][0]["file"])==preserved,
                "Missing critical merge warning")
        log=max((app/"logs").glob("*.log"),key=lambda p:p.stat().st_mtime_ns).read_text("utf8")
        require("MERGE " in log and "SOLIDWORKS 工作树" in log,"Custom route conflict lost")
        latest=history()-records
        require(len(latest)==1, "Missing separate upgrade history")
        frozen=current_files(app,roots)
        run(previous,"--sandbox",home,reject=True)
        require(frozen==current_files(app,roots),"Old installer altered an active release")
        restore(next(iter(latest)))
        require(not (home/".codex/AGENTS.md").exists(),"Global guide not rolled back")
        require(original_files==current_files(app,roots),"Rollback did not restore the prior installation")
        require(run(app/"cad-skill.exe","--version")==prior,"Prior CLI stopped working")
        print("PASS",label,"upgrade, preserved custom guide, blocked downgrade, independent rollback")
        return
    manifests=install()
    require(manifests[0]==manifests[1],"Unexpected difference between skill copies")
    version=manifests[0]["version"]
    active=(app/"active.txt").read_text().strip()
    initial=sorted((app/"logs").glob("*.log"))[-1].read_text("utf-8")
    proof=json.loads(next(line[5:] for line in initial.splitlines() if line.startswith("TEST ")))
    require(proof["dwg"]=="AC1032" and proof["dimensions"]==1 and proof["bylayer"] and proof["layers"]==8,proof)
    require(proof["gear_sections"]==2,proof)
    require(proof["verified_engines"]==["libredwg","acadsharp"] and proof["backup_programs"],proof)
    cad=app/"cad-skill.exe"
    info=json.loads(run(cad,"--bundle-info"))
    doctor_report=json.loads(run(cad,"--doctor","--json"))
    require(doctor_report==info and info["active"]==active and info["status"] in ("ok","review"),
            "Read-only bundle reports disagree")
    check_sld(app,info)
    fields=("bundle_id","version","active","command","runtime","python","core","python_isolated")
    expected_identity={key:info[key] for key in fields}
    require(Path(expected_identity["command"])==cad and
            Path(expected_identity["python"])==app/"v"/active/"py/python.exe" and
            Path(expected_identity["core"])==app/"v"/active/"py/pkgs/cad_skill_core/__init__.py",
            "Unexpected runtime command, interpreter or module location")
    # Runtime-only selection must work with no usable host configuration.
    original_codex=env["CODEX_HOME"]
    env["CODEX_HOME"]="relative-unusable-codex-home"
    try:
        for args in (("--runtime-info",),("--runtime-info","--json")):
            raw=run(cad,*args)
            require(raw.isascii() and len(raw.splitlines())==1 and json.loads(raw)==expected_identity,
                    "Private runtime diagnostic consulted a host or returned unrelated fields")
    finally:
        env["CODEX_HOME"]=original_codex
    metadata=app/"v"/active/"py/pkgs"/("cad_operations_skill-"+version+".dist-info")/"METADATA"
    if os.name=="nt" and not str(metadata).startswith("\\\\"):
        metadata=Path("\\\\?\\"+str(metadata))
    original_meta=metadata.read_bytes()
    try:
        metadata.write_bytes(b"Metadata-Version: 2.1\nName: cad-operations-skill\nVersion: 0.0.0\n")
        error=json.loads(run(cad,"--runtime-info",expected=1))
        require(error.get("status")=="error" and "runtime" not in error,"Stale runtime identity was accepted")
    finally:
        metadata.write_bytes(original_meta)
    require(json.loads(run(cad,"--runtime-info"))==expected_identity,"Restored runtime identity mismatch")
    require(all(r["manifest_matches"] and r["cad-delivery-copy"]=="absent" and len(r["skills"])==10
                and set(r["skills"].values())=={"current"} for r in info["registration"].values()),
            "Installed skill roots and private runtime disagree")
    require(info["python_isolated"] and all(info["launcher_integrity"].values())
            and info["conversion"]["available_engines"]==["libredwg","libredwg-alt","acadsharp"],
            "Missing private engines or launcher isolation")
    require(info["version"]==version and info["bundle_id"]==f"CAD-Skill-{version}-Win64" and
            Path(info["runtime"])==app/"v"/active and not info["guide_differences"] and
            not info["native_desktop_checked"] and proof["bundle_id"]==info["bundle_id"],info)
    for field in ("python","modeling_kernel","core"):
        require(Path(info[field]).resolve().is_relative_to(app/"v"/active),field)
    components=info["offline_components"]
    require(set(components)=={"cad_cn","dwg_to_dxf","dxf_to_dwg","feature_tree","exchange_export","studio"},
            "Offline tools missing from the bundle report")
    require(all(Path(p).is_file() and Path(p).resolve().is_relative_to(app/"v"/active)
                for p in components.values()),"Tool resolved outside the private installation")
    require(info["modeling_kernel_version"].startswith("4."),"Unexpected private modeling kernel")
    require(proof["sw_features"] == 6 and (app/"CAD SolidWorks.exe").is_file(), "Missing feature editor")
    tree=json.loads(run(cad,"solidworks","--example","slot","--out",home/"SW 建模","--json"))
    require(tree["status"]=="passed" and tree["active_features"]==3 and tree["native"]["status"]=="disabled",tree)
    require({a["name"] for a in tree["artifacts"]}=={"part.swmodel.json","part.step","part.stl","part.glb"},tree)
    for f in tree["artifacts"]:
        require(f["sha256"]==sha(home/"SW 建模"/f["name"]),"Invalid SolidWorks project artifact")
    require(run(cad,"--version")=="cad-skill "+version,"CLI version mismatch")
    check_gear_cli(run,app,home)
    check_trace_cli(run,app,home)
    print(run(app/"python-cad.exe", Path(__file__).resolve().parent / "tests/verify_private_font.py",
              "--require-dwg"), flush=True)
    tests = Path(__file__).resolve().parents[2] / "runtime/cad-2d-skill/tests"
    for filename in ("test_mechanical_trace.py", "test_reference_checklist.py"):
        run(app/"python-cad.exe", "-c",
            "import runpy,sys,unittest; "
            "mod=runpy.run_path(sys.argv[1]); "
            "suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) "
            "for c in mod.values() if isinstance(c,type) and issubclass(c,unittest.TestCase)); "
            "r=unittest.TextTestRunner().run(suite); "
            "sys.exit(0 if r.testsRun and r.wasSuccessful() and not r.skipped else 1)",
            tests / filename)
        print("PASS packaged runtime", filename, flush=True)
    for skill in roots[0].glob("cad-*/SKILL.md"):
        guide=skill.read_text("utf-8-sig")
        require("默认交付检查" in guide and "自动规划工时" in guide and "正式出图前询问时间" not in guide,
                "Missing default checks or time planning in "+skill.parent.name)
    planned=json.loads(run(cad,"plan-time","--sheet","A3","--views","3","--geometry","80",
                           "--dimensions","12","--details","2","--json"))["drawing_time_plan"]
    require(planned["kind"]=="estimate" and planned["estimated_minutes"]>0,"Invalid effort plan")
    source=home/"交付 检查.dxf"
    run(app/"python-cad.exe","-c",
        "import sys,ezdxf; d=ezdxf.new(); d.modelspace().add_line((1,2),(3,4)); d.saveas(sys.argv[1])",
        source)
    original=sha(source)
    before=json.loads(run(cad,"clean-copy",source,"--check-only","--json"))
    require(before["drawing_time_plan"]==json.loads(run(cad,"plan-time",source,"--json"))["drawing_time_plan"],
            "Automatic and explicit plans disagree")
    dest=home/"新交付"
    copied=json.loads(run(cad,"clean-copy",source,"--out",dest,"--json"))
    require("WRITTEN_BY_EZDXF" in before["writer_fields_detected"] and
            copied["native_dimensions"]["count"]==0 and copied["native_dimensions"]==before["native_dimensions"] and
            copied["removed"]==before["writer_fields_detected"] and not copied["writer_fields_remaining"]
            and original==sha(source)==copied["source_sha256"]
            and sha(dest/source.name)==copied["output_sha256"] and list(dest.iterdir())==[dest/source.name],
            "Delivery copy was not verified")
    doctor=json.loads(run(cad,"doctor","--json"))
    require(doctor["native_discovery"]["status"]=="not_requested" and not doctor["native_export_tested"],doctor)
    require(not doctor["resources"]["missing"] and all(d["status"]=="available" for d in doctor["dependencies"].values()),doctor)
    optout=json.loads(run(cad,"doctor","--skip-native","--json"))
    require(optout["native_discovery"]["status"]=="not_requested" and not optout["native_export_tested"],optout)
    tools=json.loads(run(cad,"setup-dwg","--check-only","--json"))
    require(tools["ready"] and tools["active_driver"]=="libredwg",tools)
    for key in ("dwg2dxf_path","dxf2dwg_path"):
        require(Path(tools[key]).resolve().is_relative_to(app/"v"/active),key)
    require("--generated" in run(app/"cad-cn.exe","--help"),"Missing cad-cn flags")
    require("--generated" in run(app/"python-cad.exe",roots[0]/"cad-operations/scripts/cad_cn.py","--help"),
            "Compatibility entry point is missing")
    special='测试参数 "A" & B\\'
    raw=run(app/"python-cad.exe","-c","import sys; print(sys.argv[1])",special)
    require(raw==special,"Unicode or quoted argument failure")
    duplicate=roots[1]/"cad-operations-old"
    duplicate.mkdir()
    data=(roots[1]/"cad-operations/SKILL.md").read_bytes()
    (duplicate/"SKILL.md").write_bytes(data)
    (duplicate/"personal.txt").write_bytes(b"keep")
    guide=home/".codex/AGENTS.md"
    guide.write_bytes(b"User notes")
    records=history()
    run(exe,"--sandbox-repair",home)
    require(not (duplicate/"SKILL.md").exists() and (duplicate/"personal.txt").read_bytes()==b"keep",
            "Duplicate retirement or user file preservation failed")
    require(guide.read_bytes().startswith(b"User notes") and b"$cad-operations" in guide.read_bytes(),
            "Global routing not repaired")
    latest=history()-records
    require(len(latest)==1,"Missing repair history")
    restore(next(iter(latest)))
    require((duplicate/"SKILL.md").read_bytes()==data and guide.read_bytes()==b"User notes",
            "Repair rollback failed")
    print("PASS one-click repair, backup, duplicate deactivation and global guide restore")
    entry=roots[0]/"cad-2d-geometry"/"SKILL.md"
    entry.write_bytes(entry.read_bytes()+"\n本地规则\n".encode("utf8"))
    edited=sha(entry)
    untouched=roots[1]/"cad-operations"/"references"/"local-notes.md"
    untouched.write_bytes(b"keep")
    main=roots[1]/"cad-operations"/"SKILL.md"
    main.write_bytes(main.read_bytes()+b"\nLocal SOP\n")
    gear=roots[1]/"cad-operations/references/gear-sections.md"
    gear.write_bytes(gear.read_bytes()+b"\nGear SOP\n")
    gear_hash=sha(gear)
    original=sha(main)
    records=history()
    before=current_files(app,roots)
    after=install()
    require(edited==sha(entry) and after[0]["local_overrides"].get("cad-2d-geometry/SKILL.md")==edited,"Local edits lost")
    require(untouched.read_bytes()==b"keep" and sha(main)==original,"User files changed")
    report=json.loads(run(cad,"--bundle-info"))
    require(sha(gear)==gear_hash and
            {Path(item["file"]) for item in report["guide_differences"]}=={main,entry,gear},
            "Personalized main or companion guide not surfaced")
    require(all(Path(item["reference"]).is_file() for item in report["guide_differences"]),
            "Missing comparison guide")
    require((app/"active.txt").read_text().strip()==active and len(list((app/"v").iterdir()))==1,
            "Same installer created another runtime")
    latest=history()-records
    require(len(latest)==1,"Unexpected upgrade history")
    restore(next(iter(latest)))
    require(current_files(app,roots)==before,"Reinstallation rollback changed user's files")
    print("PASS",version,"clean install, 10 skills x 2, private CLI, DWG, gear sections and missing edges, SW history, exchange files, reinstallation, custom guide warnings and rollback")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("installer",type=Path)
    parser.add_argument("--previous",type=Path,action="append",default=[],
                        help="Also test upgrade, downgrade protection and rollback with a known previous EXE")
    args=parser.parse_args()
    exe=args.installer.resolve(strict=True)
    previous=[file.resolve(strict=True) for file in args.previous]
    for old in previous:
        require(sha(old) in PREVIOUS,"Unrecognized prior installer. No installer was run.")
    # The Windows system policy for long paths may be disabled. Keep cleanup of the
    # disposable directory on an extended path, but test the EXE with a normal path.
    parent=Path(gettempdir()).resolve()
    native=str(parent)
    if os.name=="nt" and not native.startswith("\\\\"):
        native="\\\\?\\"+native
    with TemporaryDirectory(dir=native,prefix="cad-win-") as tmp:
        test=parent/Path(tmp).name
        check_installer(exe,test/"用户 A")
        for n,old in enumerate(previous):
            check_installer(exe,test/f"升级 {n}",old)

if __name__=="__main__":
    main()
