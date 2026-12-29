"""Exercise the trusted local 2.18.1 installer and its offline CLI in one disposable Windows profile.

Run python -I -B -X utf8 verify_engines.py <local-2.18.1-installer.exe>.
No desktop CAD, network, default profile or system Python is used for the drawing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory, gettempdir


ENGINES = ("libredwg", "libredwg-alt", "acadsharp")
TOOLS = ("dwg/dxf2dwg.exe", "dwg/dwg2dxf.exe", "dwg/dwgwrite.exe", "dwg/dwgread.exe",
         "acadsharp/cad-convert.exe")
MARKER = b"Disposable offline conversion acceptance 2.18.1\n"

# Run the standalone code under the disposable interpreter. Its module path is
# deliberately outside py/pkgs, with an intact second toolset earlier on PATH.
STANDALONE = r"""
import sys
from pathlib import Path
package, runtime, src, out, writer, reader = sys.argv[1:]
sys.path.insert(0, package)
def local_only(event, args):
    if event in {"socket.connect", "urllib.Request"}:
        raise AssertionError("Unexpected network operation")
sys.addaudithook(local_only)
import cad_skill_core
from cad_skill_core.cad_drivers import native_ops, offline_engines
assert Path(cad_skill_core.__file__).resolve().is_relative_to(Path(package))
assert offline_engines._BUNDLE_ROOT is None and offline_engines.bundle_root() == Path(runtime)
def forbidden(*a, **kw):
    raise AssertionError("Unexpected desktop CAD operation")
native_ops.execute_native_cad_job = native_ops.select_preferred_installation = forbidden
status = native_ops.setup_libredwg_converter(force=True)
assert status["bundled"] and not status["can_auto_install"]
assert status["ready"] == bool(writer)
assert "cad_skill_core.cad_drivers._sharp_bundle" not in sys.modules
result = native_ops.convert_dxf_to_dwg_verified(Path(src), Path(out))
if writer:
    assert result["status"] == "succeeded" and result["roundtrip_verified"], result
    assert (result["engine_id"],result["readback_engine_id"]) == (writer,reader), result
    back = native_ops.convert_dwg_to_dxf_verified(Path(result["dwg_path"]), Path(out)/"back")
    assert back["status"] == "succeeded" and back["engine_id"] == reader, back
    print(back["dxf_path"])
else:
    assert result["status"] == "unavailable" and not list(Path(out).rglob("*.dwg")), result
    print("blocked")
"""


def require(value, reason):
    if not value:
        raise RuntimeError(str(reason))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(path):
    return (digest(path), path.stat().st_mtime_ns)


def profile(home):
    home.mkdir()
    (home / ".cad-test").write_bytes(MARKER)
    tmp = home / "tmp"
    tmp.mkdir()
    win = Path(os.environ["SystemRoot"])
    env = {key: os.environ[key] for key in ("SystemDrive", "SystemRoot", "WINDIR", "PROCESSOR_ARCHITECTURE",
           "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS", "OS") if key in os.environ}
    env.update(USERPROFILE=str(home), HOME=str(home), CODEX_HOME=str(home / ".codex"),
               HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):], TEMP=str(tmp), TMP=str(tmp),
               TMPDIR=str(tmp), LOCALAPPDATA=str(home / "LocalAppData"), APPDATA=str(home / "AppData"),
               PATH=os.pathsep.join(map(str, (win / "System32", win))), PATHEXT=".COM;.EXE;.BAT;.CMD",
               ComSpec=str(win / "System32/cmd.exe"), CAD_ALLOW_NATIVE="0", CAD_DISABLE_USER_TOOLS="1",
               CAD_SKILL_SANDBOX="1")
    return env


# Keep the drawing and its independent readback in the installed private interpreter.
DRAWING = r"""
import sys, math
from pathlib import Path
import ezdxf
mode, file = sys.argv[1:]
layers = {"粗实线":7, "细实线":3, "标注线":3, "中心线":1, "虚线":2, "剖面线":3, "文字":7, "图框":7}
colors = ("dimclrd","dimclre","dimclrt")
caption = "轴套 中文标注"
if mode == "make":
    doc = ezdxf.new("R2018", units=4)
    for layer, aci in layers.items():
        doc.layers.add(layer, color=aci)
    doc.styles.add("CN",font="msyh.ttc")
    doc.dimstyles.add("DIM", dxfattribs={"dimtxsty":"CN","dimtxt":3.5,"dimasz":2.5,
        "dimtad":1,"dimdec":2,"dimdsep":46})
    doc.header["$CECOLOR"] = 256
    doc.header["$CLAYER"] = "粗实线"
    doc.header["$DIMSTYLE"] = "DIM"
    for name in colors:
        doc.header["$"+name.upper()] = 256
        for style in doc.dimstyles:
            style.dxf.set(name,256)
    msp = doc.modelspace()
    msp.add_line((0,0),(120,0),dxfattribs={"layer":"粗实线","color":256})
    msp.add_text(caption,dxfattribs={"layer":"文字","style":"CN","height":3.5}).set_placement((5,6))
    dim = msp.add_linear_dim(base=(0,-12),p1=(0,0),p2=(120,0),text="<>",
                             dimstyle="DIM",dxfattribs={"layer":"标注线"})
    dim.render()
    doc.saveas(file)
doc=ezdxf.readfile(file)
msp=doc.modelspace()
for layer,aci in layers.items():
    item=doc.layers.get(layer)
    assert item.color==aci and not item.dxf.hasattr("true_color"),layer
line,=msp.query("LINE")
text,=msp.query("TEXT")
dim,=msp.query("DIMENSION")
assert line.dxf.layer=="粗实线" and line.dxf.start.isclose((0,0,0)) and line.dxf.end.isclose((120,0,0))
assert text.dxf.layer=="文字" and text.dxf.text==caption,repr(text.dxf.text)
assert dim.dxf.layer=="标注线" and dim.dxf.text in ("<>","") and math.isclose(dim.get_measurement(),120)
assert dim.get_geometry_block() is not None
bylayer=(256,-1073741568,0xC0000100)
assert doc.header.get("$CECOLOR") in bylayer
for entity in (line,text,dim):
    assert entity.dxf.color in bylayer and not entity.dxf.hasattr("true_color")
for key in colors:
    assert doc.header.get("$"+key.upper()) in bylayer,key
    assert doc.dimstyles.get(dim.dxf.dimstyle).dxf.get(key) in bylayer,key
print("verified")
"""


def guard(home, runtime, target, *, missing=False):
    """Allow injection only into normal, unlinked copies created in this test."""
    require((home / ".cad-test").read_bytes() == MARKER, "Test marker changed")
    require(runtime.parent == home/"LocalAppData/CAD-Skill/v" and
            re.fullmatch(r"r[0-9a-f]{12}", runtime.name), "Unexpected active runtime")
    require(target.relative_to(runtime).as_posix() in TOOLS, "Unexpected fault target")
    require(target.parent.resolve(strict=True) == target.parent and target.parent.is_relative_to(home),
            "Redirected test folder")
    if missing:
        require(not os.path.lexists(target), "Unexpected replacement file")
    else:
        meta = target.lstat()
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and
                not meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, "Not a private file")


def exercise(installer, home):
    env = profile(home)
    app = home/"LocalAppData/CAD-Skill"
    cad, py = app/"cad-skill.exe", app/"python-cad.exe"

    def run(*args, expected=0):
        result = subprocess.run(list(map(str, args)), cwd=home, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=480, creationflags=subprocess.CREATE_NO_WINDOW)
        stdout = result.stdout.decode("utf8", "replace").strip()
        if result.returncode != expected:
            message = stdout[-1700:] + result.stderr[-650:].decode("utf8", "replace")
            if args[0] == installer:
                log = max((app/"logs").glob("*.log"), key=lambda p: p.stat().st_mtime_ns, default=None)
                if log:
                    message += log.read_bytes()[-1100:].decode("utf8", "replace")
            raise RuntimeError(f"{Path(args[0]).name}: exit {result.returncode}, expected {expected}\n{message}")
        return stdout

    run(installer, "--sandbox", home)
    active = (app/"active.txt").read_text("ascii").strip()
    runtime = app/"v"/active
    require(re.fullmatch(r"r[0-9a-f]{12}", active) and run(cad,"--version") == "cad-skill 2.18.1",
            "Unexpected installation")
    targets = [runtime/name for name in TOOLS]
    for path in targets:
        guard(home, runtime, path)
    original = {path:path.read_bytes() for path in targets}
    # A valid, identical copy is available on the *outer* PATH and in the
    # legacy tool location. Missing private engines must still fail closed.
    external = home/".cad-operations/tools/libredwg"
    shutil.copytree(runtime/"dwg", external)
    shadow = {f:fingerprint(f) for f in external.iterdir() if f.is_file()}
    env.update(PATH=str(external)+";"+env["PATH"], LIBREDWG_BIN_DIR=str(external), CAD_DISABLE_USER_TOOLS="0")
    source = home/"轴套 尺寸图.dxf"
    require(run(py, "-c", DRAWING, "make", source)=="verified", "Input fixture did not round-trip")
    source_fingerprint = fingerprint(source)

    def standalone(label, writer="", reader=""):
        package = Path(__file__).resolve().parents[3]/"runtime/cad-2d-skill/src"
        result = run(runtime/"py/python.exe", "-I", "-B", "-X", "utf8", "-c", STANDALONE,
                     package, runtime, source, home/("standalone-"+label), writer, reader)
        if writer:
            require(run(py, "-c", DRAWING, "check", result) == "verified", "Standalone drawing drift")
        else:
            require(result == "blocked", "Standalone client used external tools")
        require(fingerprint(source) == source_fingerprint, "Standalone client changed the source")
        print("PASS standalone",label,"uses verified bundle only, no download even with force",flush=True)

    def health(available, *, missing_primary_reader=False):
        report = json.loads(run(cad, "--doctor"))
        conversion = report["conversion"]
        require(report["native_desktop_checked"] is False and report["active"] == active
                and report["python_isolated"] and Path(report["runtime"]) == runtime, "Wrong runtime")
        require(conversion["available_engines"] == list(available)
                and conversion["ready"] == bool(available), conversion)
        degraded = bool(available) and (missing_primary_reader or len(available) < len(ENGINES))
        require(("CONVERSION_DEGRADED" in report["issues"]) == degraded
                and ("CONVERSION_UNAVAILABLE" in report["issues"]) == (not available), report["issues"])
        if missing_primary_reader:
            require(conversion["offline_engines"]["libredwg"] == {"read": False, "write": True}, conversion)
        commands = report["path_resolution"]["commands"]
        require(all(Path(commands[name]["first"]) == external/(name+".exe") for name in ("dwg2dxf","dxf2dwg")),
                "The controlled outer PATH conflict is not visible")
        for key in ("dwg2dxf_path","dxf2dwg_path"):
            if conversion[key]:
                require(Path(conversion[key]).parent == runtime/"dwg", "Used an external tool")

    def convert(src, folder, stem, *, failure=False):
        writing = src.suffix == ".dxf"
        fmt = "dwg" if writing else "dxf"
        path = folder / (stem + "." + fmt)
        before = fingerprint(src)
        if failure:
            folder.mkdir(exist_ok=True)
            path.write_bytes(b"Existing file must remain unchanged")
            saved = fingerprint(path)
        result = json.loads(run(cad, "convert", src, "--output-dir", folder, "--output-stem", stem,
                                "--json", expected=int(failure)))
        require(fingerprint(src) == before and result["source_sha256"] == before[0], "Source changed")
        require(result["output_format"] == fmt and result["artifact_role"] == "working_copy"
                and not result["delivery_allowed"], result)
        attempts = result["engine_attempts"]
        operation = "write" if writing else "read"
        if failure:
            require(result["status"] == "unavailable" and not result["roundtrip_verified"]
                    and result["readback_engine_id"] is None and not result.get("output_path")
                    and not result.get(fmt+"_path") and not result.get("output_sha256"), result)
            require([(a["engine_id"],a["operation"],a["status"]) for a in attempts] ==
                    [(e,operation,"unavailable") for e in ENGINES], result)
            require(fingerprint(path) == saved, "Failed conversion overwrote an existing target")
            return result, path
        require(result["status"] == "succeeded" and Path(result["output_path"]) == path
                and Path(result[fmt+"_path"]) == path and result["output_sha256"] == digest(path), result)
        dim = result["native_dimensions"]
        require(dim["count"] == dim["measured"] == dim["top_level"] == 1
                and dim["suppressed"] == dim["overridden"] == 0, dim)
        require(any(a["operation"] == operation and a["status"] == "succeeded"
                    and a["engine_id"] == result["engine_id"] for a in attempts), result)
        return result, path

    def roundtrip(label, writer, reader):
        output = home / label
        written, dwg = convert(source, output, "轴套")
        require(written["engine_id"] == writer and written["readback_engine_id"] == reader
                and written["roundtrip_verified"] and written["checked_native_dimensions"] == 1
                and written["fallback_used"] == (writer != ENGINES[0] or reader != ENGINES[0]), written)
        require(dwg.read_bytes()[:6] == b"AC1032", "Unexpected DWG file header")
        steps = [(a["operation"],a["engine_id"]) for a in written["engine_attempts"] if a["status"]=="succeeded"]
        require(steps == [("write",writer),("readback",reader),("verify",reader)], written)
        require([a["engine_id"] for a in written["engine_attempts"] if a["operation"]=="write"]
                == list(ENGINES[:ENGINES.index(writer)+1]), written)
        imported, dxf = convert(dwg, output, "回读")
        require(imported["engine_id"] == reader and imported["readback_engine_id"] is None
                and imported["roundtrip_verified"] is False and imported["fallback_used"] == (reader!=ENGINES[0]),
                imported)
        require([a["engine_id"] for a in imported["engine_attempts"]] == list(ENGINES[:ENGINES.index(reader)+1]),
                imported)
        require(run(py, "-c", DRAWING, "check", dxf)=="verified", "Output geometry or dimension drift")
        print("PASS", label, writer, "->", reader, "Chinese, eight layers, ByLayer, native dimension", flush=True)
        return dwg

    def remove(index):
        target = targets[index]
        guard(home,runtime,target)
        require(target.read_bytes() == original[target], "Private binary changed unexpectedly")
        target.unlink()

    def unavailable(label, dwg):
        health(())
        for path in (source, dwg):
            convert(path, home/label, "已有图纸", failure=True)
        require({f.name for f in (home/label).iterdir()} == {"已有图纸.dwg","已有图纸.dxf"}, "Stale publication")
        print("PASS", label, "both directions rejected, sources and existing destinations preserved", flush=True)

    primary, alternate, sharp = ENGINES
    health(ENGINES)
    # The same private path must remain selected when the caller has no
    # default installation and only explicitly opens this portable copy.
    default = env["LOCALAPPDATA"]
    env["LOCALAPPDATA"] = str(home/"empty-default")
    try:
        info = json.loads(run(cad, "--bundle-info"))
        require(Path(info["command"]) == cad and Path(info["runtime"]) == runtime and
                info == json.loads(run(cad, "--doctor")) and run(cad,"--version") == "cad-skill 2.18.1"
                and not (home/"empty-default/CAD-Skill").exists(), "Portable entry drifted")
    finally:
        env["LOCALAPPDATA"] = default
    print("PASS explicit portable launcher without a default installation",flush=True)
    dwg = roundtrip("primary", primary, primary)
    standalone("primary", primary, primary)
    remove(1)
    health(ENGINES, missing_primary_reader=True)
    roundtrip("missing-primary-reader", primary, alternate)
    standalone("mixed", primary, alternate)
    remove(0)
    health((alternate, sharp))
    roundtrip("alternate", alternate, alternate)
    standalone("alternate", alternate, alternate)
    remove(2)
    remove(3)
    health((sharp,))
    roundtrip("sharp", sharp, sharp)
    standalone("sharp", sharp, sharp)
    remove(4)
    unavailable("missing", dwg)
    standalone("missing")
    for path in targets:
        guard(home, runtime, path, missing=True)
        with path.open("xb") as stream:
            stream.write(b"Unusable disposable test fixture")
    unavailable("corrupt", dwg)
    standalone("corrupt")
    require(fingerprint(source) == source_fingerprint and all(fingerprint(p)==stamp for p,stamp in shadow.items()),
            "Modified source or outer tools")
    print("PASS no desktop discovery, external PATH or user-tool fallback", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", type=Path)
    args = parser.parse_args()
    require(os.name == "nt", "Requires Windows")
    installer = args.installer.resolve(strict=True)
    require(re.fullmatch(r"[A-Za-z]:", installer.drive), "Use a trusted local build")
    with installer.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        require(data[:2] == b"MZ" and all(data.find(token.encode("utf-16-le")) >= 0 for token in
                ("CAD Skill Windows 离线整合包","2.18.1","--sandbox",".cad-test")),
                "Expected a trusted local 2.18.1 sandbox installer")
    parent = Path(gettempdir()).resolve()
    require(re.fullmatch(r"[A-Za-z]:", parent.drive), "Local temporary folder required")
    with TemporaryDirectory(dir="\\\\?\\" + str(parent), prefix="cad-eng-") as temp:
        exercise(installer, parent/Path(temp).name/"转换 A")


if __name__ == "__main__":
    main()
