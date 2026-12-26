"""Offline package acceptance. Never install into the developer's actual profile."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, gettempdir

# These two original builds implement --sandbox. Never execute an unrecognized
# previous installer in an automated migration test.
PREVIOUS={
    "15ea248a5a0920714762311bd1fd38d68353d4c9c20011660c85bf9152b97c45":"2.16.1",
    "3cc9dd26797e9f556d7d33b7bb4cff8f53346d49f899dcd3eeddb3a90b162381":"2.16.1 SW1",
}

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()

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
                and doc.count("**Windows 整合包")==1 and doc.count("**本机出图偏好")<=1, name)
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
    env.update(USERPROFILE=str(home),HOME=str(home),CODEX_HOME=str(home/".codex"),
        HOMEDRIVE=home.drive,HOMEPATH=str(home)[len(home.drive):],
        TEMP=str(tmp),TMP=str(tmp),TMPDIR=str(tmp),LOCALAPPDATA=str(home/"LocalAppData"),
        APPDATA=str(home/"AppData"),PATH=os.pathsep.join([str(win/"System32"),str(win)]))
    def run(*args,timeout=360,answer="",reject=False):
        p=subprocess.run(list(map(str,args)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            text=True,encoding="utf8",errors="replace",input=answer,
            cwd=home,env=env,creationflags=subprocess.CREATE_NO_WINDOW,timeout=timeout)
        if reject:
            require(p.returncode!=0, "An older installer downgraded the package")
            return
        if p.returncode:
            logs=sorted((app/"logs").glob("*.log"))
            tail=logs[-1].read_text("utf8")[-2000:] if logs else ""
            raise RuntimeError(str(p.returncode)+" "+p.stderr[-1000:]+" "+p.stdout[-500:]+"\n"+tail)
        return p.stdout.strip()
    roots=[home/host/"skills" for host in (".codex",".agents")]
    def install():
        run(exe,"--sandbox",home)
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
        preserved=roots[0]/"cad-operations/references/solidworks-mcp.md"
        preserved.write_bytes(preserved.read_bytes()+b"\nCustom workshop instructions\n")
        original=sha(preserved)
        (app/"workspace/customer.dxf").write_bytes(b"Keep this drawing")
        original_files=current_files(app,roots)
        records=history()
        staged=install()
        require(staged[0]["version"]==staged[1]["version"] and staged[0]["version"]!="2.16.1",
                "Release was not upgraded")
        require(sha(preserved)==original,"Customized workflow changed")
        require(not staged[1]["local_overrides"],"Unmodified older defaults not replaced")
        info=json.loads(run(app/"cad-skill.exe","--bundle-info"))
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
        require(original_files==current_files(app,roots),"Rollback did not restore the prior installation")
        require(run(app/"cad-skill.exe","--version")=="cad-skill 2.16.1","Prior CLI stopped working")
        print("PASS",label,"upgrade, preserved custom guide, blocked downgrade, independent rollback")
        return
    manifests=install()
    require(manifests[0]==manifests[1],"Unexpected difference between skill copies")
    version=manifests[0]["version"]
    active=(app/"active.txt").read_text().strip()
    initial=sorted((app/"logs").glob("*.log"))[-1].read_text("utf-8")
    proof=json.loads(next(line[5:] for line in initial.splitlines() if line.startswith("TEST ")))
    require(proof["dwg"]=="AC1032" and proof["dimensions"]==1 and proof["bylayer"] and proof["layers"]==8,proof)
    cad=app/"cad-skill.exe"
    info=json.loads(run(cad,"--bundle-info"))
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
    entry=roots[0]/"cad-2d-geometry"/"SKILL.md"
    entry.write_bytes(entry.read_bytes()+"\n本地规则\n".encode("utf8"))
    edited=sha(entry)
    untouched=roots[1]/"cad-operations"/"references"/"local-notes.md"
    untouched.write_bytes(b"keep")
    main=roots[1]/"cad-operations"/"SKILL.md"
    main.write_bytes(main.read_bytes()+b"\nLocal SOP\n")
    original=sha(main)
    records=history()
    before=current_files(app,roots)
    after=install()
    require(edited==sha(entry) and after[0]["local_overrides"].get("cad-2d-geometry/SKILL.md")==edited,"Local edits lost")
    require(untouched.read_bytes()==b"keep" and sha(main)==original,"User files changed")
    report=json.loads(run(cad,"--bundle-info"))
    require({Path(item["file"]) for item in report["guide_differences"]}=={main,entry},
            "Personalized main or companion guide not surfaced")
    require(all(Path(item["reference"]).is_file() for item in report["guide_differences"]),
            "Missing comparison guide")
    require((app/"active.txt").read_text().strip()==active and len(list((app/"v").iterdir()))==1,
            "Same installer created another runtime")
    latest=history()-records
    require(len(latest)==1,"Unexpected upgrade history")
    restore(next(iter(latest)))
    require(current_files(app,roots)==before,"Reinstallation rollback changed user's files")
    print("PASS",version,"clean install, 10 skills x 2, private CLI, DWG, SW history, exchange files, reinstallation, custom guide warnings and rollback")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("installer",type=Path)
    parser.add_argument("--previous",type=Path,action="append",default=[],
                        help="Also test upgrade, downgrade protection and rollback with a known 2.16.1 EXE")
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
