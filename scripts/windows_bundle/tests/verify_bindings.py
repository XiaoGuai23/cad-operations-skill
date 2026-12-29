"""Offline end-to-end check for the locally built 2.18.1 EXE and original 2.17.5 EXE.

Run with python -I -B -X utf8 verify_bindings.py <new.exe> <2.17.5.exe>.
Only run trusted local builds. The new EXE's resource markers are a guard
against accidentally choosing the wrong installer, not a publisher signature.
"""
from __future__ import annotations

import argparse
from codecs import BOM_UTF8
import hashlib
import importlib.util
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory, gettempdir


OLD_SHA = "dad454e36ca7b63766ddbf04cd7c4bc7b6bc2ce93692c3278999e2d761b5abb7"
MARKER = b"synthetic-setting-do-not-copy-274"
LATER = b"synthetic-setting-edited-after-274"
HIDDEN = "unused-path-not-for-logs-274"
PRODUCTS = ("cad-skill.exe", "cad-cn.exe", "python-cad.exe",
            "CAD Studio.exe", "CAD SolidWorks.exe", "CAD Shell.exe")
CLIENTS = ("codex", "claude_code", "claude_desktop", "cursor")
MENU = {"menu_studio": "CAD Studio", "menu_solidworks": "CAD SolidWorks", "menu_shell": "CAD Skill Shell"}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_installers(new, old):
    require(digest(old) == OLD_SHA, "Expected the original 2.17.5 installer. No installer was run.")
    with new.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        require(data[:2] == b"MZ" and all(data.find(token.encode("utf-16-le")) >= 0 for token in
                ("CAD Skill Windows 离线整合包", "2.18.1", "--sandbox", ".cad-test")),
                "Expected a local 2.18.1 sandbox-capable build. No installer was run.")


def profile(home):
    home.mkdir()
    (home / ".cad-test").write_bytes(b"Isolated 2.18.1 binding acceptance\n")
    tmp = home / "tmp"
    tmp.mkdir()
    win = Path(os.environ["SystemRoot"])
    env = {k: os.environ[k] for k in ("SystemDrive", "SystemRoot", "WINDIR", "PROCESSOR_ARCHITECTURE",
           "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS", "OS") if k in os.environ}
    env.update(USERPROFILE=str(home), HOME=str(home), CODEX_HOME=str(home / ".codex"),
               HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):], TEMP=str(tmp), TMP=str(tmp),
               TMPDIR=str(tmp), LOCALAPPDATA=str(home / "LocalAppData"), APPDATA=str(home / "AppData"),
               PATH=os.pathsep.join(map(str, (win / "System32", win))), PATHEXT=".COM;.EXE;.BAT;.CMD",
               ComSpec=str(win / "System32/cmd.exe"), CAD_ALLOW_NATIVE="0", CAD_DISABLE_USER_TOOLS="1",
               CAD_SKILL_SANDBOX="1")
    return env


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def simulate_conflicts(home, app, env):
    shadow = home / "Old Python" / "Python312" / "Scripts"
    alias = home / "Microsoft/WindowsApps"
    (home / HIDDEN).mkdir()
    # These names have no executable code. Never run a bare command in the outer process.
    for command in ("cad-skill", "cad-cn", "python-cad", "python", "py", "dwg2dxf", "dxf2dwg"):
        write(shadow / (command + ".exe"), b"inert external placeholder")
    write(alias / "python3.exe", b"inert alias placeholder")
    for module in ("cad_skill_core", "ezdxf", "sitecustomize"):
        write(shadow / (module + ".py"), b"raise RuntimeError('external module loaded')\n")
    env.update(PATH=os.pathsep.join(map(str, (shadow, home / HIDDEN, alias, app))),
               PATHEXT=".CMD;.EXE;.BAT;.COM", LIBREDWG_BIN_DIR=str(shadow))
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"):
        env[name] = str(shadow)
    env["__PYVENV_LAUNCHER__"] = str(shadow/"missing-launcher.exe")
    env["VIRTUAL_ENV_PROMPT"] = "old-project"
    for name in ("python.exe","dwg2dxf.exe","dxf2dwg.exe"):
        write(app/name,b"inert unmanaged fixture")
    return shadow


def shortcuts(home, links):
    desktop = home / "Desktop"
    programs = home / "AppData/Microsoft/Windows/Start Menu/Programs"
    legacy = home / "Prior" / "CAD-Skill"
    foreign = home / "Other product"
    write(legacy / "CAD Studio.exe", b"inert former launcher")
    write(foreign / "CAD SolidWorks.exe", b"another product")
    write(desktop / "CAD Studio.lnk", links._create(legacy / "CAD Studio.exe", arguments="--no-browser"))
    write(programs / "CAD SolidWorks.lnk", links._create(legacy / "CAD SolidWorks.exe"))
    other = desktop / "CAD SolidWorks.lnk"
    write(other, links._create(foreign / "CAD SolidWorks.exe"))
    return other


def clients(home, app, shadow):
    # Expected bytes are derived directly from the fixture, not from the patcher.
    paths = (home / ".codex/config.toml", home / ".claude.json",
             home / "AppData/Claude/claude_desktop_config.json", home / ".cursor/mcp.json")
    commands = ("cad-skill", str(shadow / "cad-skill.exe"), "cad-skill.exe", "cad-skill")
    target = json.dumps(str(app / "cad-skill.exe"), ensure_ascii=False)
    originals, updated = {}, {}
    for key, path, old in zip(CLIENTS, paths, commands):
        token = json.dumps(old, ensure_ascii=False)
        if key == "codex":
            text = (f'workshop = "{MARKER.decode()}"\r\n[mcp_servers.cad]\r\n'
                    f'command = {token} # keep comment\r\nargs = ["mcp-stdio", "--read-only"]\r\n')
        else:
            doc = {"mcpServers": {
                "cad-operations-skill": {"command": old, "args": ["mcp-stdio", "--workspace", str(app/"workspace")]},
                "other": {"command": "other-tool", "args": [MARKER.decode()]}},
                "unrelated": MARKER.decode()}
            if key == "claude_code":
                doc["projects"] = {"sample": {"mcpServers": {"unrelated": {"command": "other-tool"}}}}
            text = json.dumps(doc, ensure_ascii=False, indent=2).replace("\n", "\r\n") + "\r\n"
            if key == "cursor":
                text = "// local preference\r\n" + text
        prefix = BOM_UTF8 if key in ("cursor", "codex") else b""
        originals[path] = prefix + text.encode()
        updated[path] = prefix + text.replace(token, target, 1).encode()
        write(path, originals[path])
    return originals, updated


def snapshot(home, app):
    paths = [file for file in app.iterdir() if file.is_file()]
    for directory in (".codex/skills", ".agents/skills", "AppData/Microsoft", "Desktop", "LocalAppData/CAD-Skill/workspace",
                      "Old Python", "Microsoft", "Prior", "Other product"):
        paths.extend(file for file in (home / directory).rglob("*") if file.is_file())
    return {str(file.relative_to(home)): digest(file) for file in paths}


def check_private(data):
    for value in (MARKER, LATER, HIDDEN.encode()):
        require(value not in data and value.decode().encode("utf-16-le") not in data,
                "Unrelated client settings or unmatched PATH entries were copied")


def check_backups(app):
    for folder in (app / "history", app / "logs"):
        for file in folder.rglob("*"):
            if file.is_file():
                check_private(file.read_bytes())


def check_info(text, home, app, shadow, runtime, edited):
    check_private(text.encode())
    info = json.loads(text)
    require(info["bundle_id"] == "CAD-Skill-2.18.1-Win64" and info["version"] == "2.18.1"
            and not info["native_desktop_checked"], "Incorrect bundle or desktop CAD probe")
    require(Path(info["runtime"]) == runtime and Path(info["python"]) == runtime / "py/python.exe"
            and Path(info["command"]) == app / "cad-skill.exe", "Wrong active runtime")
    require({Path(v["file"]) for v in info["guide_differences"]} == {edited}, "Custom guide not surfaced")
    require(info["status"]=="review" and info["active"]==runtime.name and info["python_isolated"] and
            info["registration"]["agents"]["cad-delivery-copy"]=="legacy_fallback" and
            all(r["manifest_matches"] and len(r["skills"])==10 for r in info["registration"].values()),
            "Missing private-runtime or custom-route diagnostics")
    require(set(map(Path, info["skill_roots"].values())) == {home / ".codex/skills", home / ".agents/skills"},
            "Unexpected skill destination")
    path = info["path_resolution"]
    require(path["cad_skill_status"] == "external" and path["use_cad_shell"] and
            set(path["conflicts"]) == {"cad-skill", "cad-cn", "python-cad"}, "Outer conflicts not reported")
    for name in ("cad-skill", "cad-cn", "python-cad", "python", "py", "dwg2dxf", "dxf2dwg"):
        command = path["commands"][name]
        require(command["status"] == "external" and Path(command["first"]) == shadow / (name + ".exe"),
                "Lost original PATH order: " + name)
    require(path["commands"]["python3"]["status"] == "alias" and
            path["commands"]["cad-skill"]["matches"][-1]["kind"] == "bundle", "Lost alias or bundle path")
    bindings = info["bindings"]
    for key in (*CLIENTS, *MENU, "desktop_studio", "programs_solidworks"):
        require(bindings[key].startswith("CURRENT"), "Binding not current: " + key)
    require(bindings["desktop_solidworks"].startswith("REVIEW"), "Foreign shortcut not protected")


def check_targets(links, home, app, updated):
    for path, expected in updated.items():
        require(path.read_bytes() == expected, "Unexpected client edit: " + path.name)
    example = json.loads((app / "mcp-example.json").read_text("utf-8-sig"))["mcpServers"]["cad-operations-skill"]
    require(Path(example["command"]) == app / "cad-skill.exe" and example["args"][0] == "mcp-stdio",
            "Example still refers to old command")
    programs = home / "AppData/Microsoft/Windows/Start Menu/Programs"
    menu = programs / "CAD Skill"
    require({p.stem for p in menu.glob("*.lnk")} == set(MENU.values()), "Unexpected Start menu entries")
    for label, exe in (("CAD Studio", "CAD Studio"), ("CAD SolidWorks", "CAD SolidWorks"),
                       ("CAD Skill Shell", "CAD Shell")):
        target, fields = links._read((menu / (label + ".lnk")).read_bytes())
        require(target == app / (exe + ".exe") and Path(fields[16]) == app and not fields.get(32),
                "Start menu binding mismatch: " + label)
    studio, options = links._read((home / "Desktop/CAD Studio.lnk").read_bytes())
    solidworks, _ = links._read((programs / "CAD SolidWorks.lnk").read_bytes())
    require(studio == app / "CAD Studio.exe" and options[32] == "--no-browser" and
            solidworks == app / "CAD SolidWorks.exe", "Stale shortcut or lost argument")


# This executes only in the new verified private process. Verify lookup first
# so no conflicting command is ever intentionally started.
CHILD = r"""
import os, sys, subprocess, shutil, cad_skill_core, ezdxf
from pathlib import Path
app, runtime, shadow = map(Path, sys.argv[1:])
assert sys.flags.isolated and sys.flags.no_user_site and sys.flags.ignore_environment
assert Path(sys.executable) == runtime/'py/python.exe'
assert all(Path(p).is_relative_to(runtime/'py') for p in (*sys.path, cad_skill_core.__file__, ezdxf.__file__))
assert not any(k in os.environ for k in ('PYTHONPATH','PYTHONHOME','PYTHONUSERBASE','VIRTUAL_ENV',
    'CONDA_PREFIX','CONDA_DEFAULT_ENV','CAD_SKILL_PARENT_PATH','CAD_SKILL_PARENT_EXT',
    '__PYVENV_LAUNCHER__','VIRTUAL_ENV_PROMPT'))
assert Path(os.environ['LIBREDWG_BIN_DIR']) == runtime/'dwg'
assert str(shadow).lower() not in os.environ['PATH'].lower()
assert cad_skill_core.__version__ == '2.18.1'
for name, folder in [('cad-skill',app),('cad-cn',app),('python-cad',app),('python',runtime/'py'),
                     ('dwg2dxf',runtime/'dwg'),('dxf2dwg',runtime/'dwg')]:
    if Path(shutil.which(name) or '') != folder/(name+'.exe'):
        raise RuntimeError('wrong command binding: '+name)
for args, expected in [(['cad-skill','--version'],'cad-skill 2.18.1'),
    (['python','-I','-B','-c','import cad_skill_core;print(cad_skill_core.__version__)'],'2.18.1')]:
    value=subprocess.check_output(args, cwd=app, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert value.decode('utf8').strip() == expected
print('private child OK')
"""


def exercise(new, old, home):
    env = profile(home)
    app = home / "LocalAppData/CAD-Skill"
    cad = app / "cad-skill.exe"
    spec = importlib.util.spec_from_file_location("verify_links", Path(__file__).resolve().parents[1]/"shortcut_bindings.py")
    links = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(links)

    def run(*args, answer=b"", expected=0):
        result = subprocess.run([str(a) for a in args], cwd=home, env=env, input=answer, capture_output=True,
                                timeout=480, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode!=expected:
            log = max((app/"logs").glob("*.log"), key=lambda f: f.stat().st_mtime_ns, default=None)
            tail = log.read_bytes()[-1400:] if log else b""
            message = result.stderr[-900:] + result.stdout[-500:] + tail
            check_private(message)
            raise RuntimeError(f"{Path(args[0]).name} failed ({result.returncode})\n" + message.decode("utf8", "replace"))
        return result.stdout.decode("utf8", "replace").strip()

    def install(exe):
        require((home/".cad-test").is_file() and home.is_absolute(), "Invalid isolated profile")
        run(exe, "--sandbox", home)

    def history():
        return set((app/"history").glob("*/restore.cmd"))

    install(old)
    require(run(cad, "--version") == "cad-skill 2.17.5", "Unexpected starting version")
    prior=(app/"active.txt").read_bytes()
    old_id=prior.decode("ascii").strip()
    require(re.fullmatch("r[0-9a-f]{12}",old_id),"Unexpected original release id")
    shadow = simulate_conflicts(home, app, env)
    protected = shortcuts(home, links)
    original, updated = clients(home, app, shadow)
    guide = home / ".codex/skills/cad-operations/SKILL.md"
    guide.write_bytes(guide.read_bytes()+b"\nPersonal workshop instructions\n")
    legacy=home/".agents/skills/cad-delivery-copy/SKILL.md"
    write(legacy,b"Use old/portable/LocalAppData/CAD-Skill")
    write(app/"workspace/user.dxf", b"Unrelated customer drawing")
    baseline = snapshot(home, app)
    records = history()
    print("PASS 2.17.5 sandbox and isolated conflict fixtures", flush=True)

    install(new)
    changes = history() - records
    require(len(changes) == 1, "Expected one reversible upgrade")
    record = changes.pop().parent
    active = (app / "active.txt").read_text("ascii").strip()
    require(re.fullmatch(r"r[0-9a-f]{12}", active), "Invalid runtime identifier")
    runtime = app / "v" / active
    require(all(digest(app/name) == digest(runtime/"launcher.exe") for name in PRODUCTS), "Launcher mismatch")
    require(run(cad, "--version") == "cad-skill 2.18.1", "Unexpected upgrade version")
    check_info(run(cad, "--bundle-info"), home, app, shadow, runtime, guide)
    check_info(run(cad, "--doctor"), home, app, shadow, runtime, guide)
    marker=app/"active.txt"
    current=marker.read_bytes()
    try:
        marker.write_bytes(prior)
        require(json.loads(run(cad,"--doctor",expected=1))["status"]=="error","Old active marker accepted")
        run(app/"python-cad.exe","--version",expected=1)
    finally:
        marker.write_bytes(current)
    check_targets(links, home, app, updated)
    check_backups(app)
    after = snapshot(home, app)
    original_paths = [protected, guide, legacy, app/"workspace/user.dxf",
                      app/"python.exe",app/"dxf2dwg.exe",app/"dwg2dxf.exe"]
    for path, value in baseline.items():
        if home/path in original_paths or Path(path).parts[0] in ("Old Python", "Microsoft", "Prior", "Other product"):
            require(after.get(path) == value, "Unmanaged file changed: " + Path(path).name)
    require(run(app/"python-cad.exe", "-c", CHILD, app, runtime, shadow) == "private child OK",
            "Private subprocess check failed")
    shell = run(app/"CAD Shell.exe", "--check")
    require(all(v in shell for v in ("cad-skill 2.18.1", "Python 3.12.10", "--generated")), "CAD Shell check failed")
    print("PASS private Python, CAD Shell, eight PATH lookups, four user MCP files and shortcut bindings", flush=True)

    records = history()
    runtimes = set((app / "v").iterdir())
    install(new)
    require(history() == records and snapshot(home, app) == after and set((app / "v").iterdir()) == runtimes,
            "Reinstall changed managed state")
    check_info(run(cad, "--bundle-info"), home, app, shadow, runtime, guide)
    check_targets(links, home, app, updated)
    check_backups(app)
    print("PASS repeat install, private backup boundaries and untouched user settings", flush=True)

    for path, data in updated.items():
        path.write_bytes(data.replace(MARKER, LATER))
    # Simulate restore.cmd's private interpreter guard.
    env.pop("__PYVENV_LAUNCHER__")
    for rel in ("py/python312._pth","dwg/dwg2dxf.exe","dwg/dxf2dwg.exe"):
        old_file=app/"v"/old_id/rel
        raw=old_file.read_bytes()
        try:
            if rel.endswith(".exe"):
                old_file.unlink()
            else:
                old_file.write_bytes(b"invalid old policy")
            refused=run(runtime/"py/python.exe","-I","-B","-X","utf8",runtime/"install.py","--restore",
                        record.name,answer=b"YES\n",expected=1)
            require("已停止还原" in refused and marker.read_bytes()==current and not (record/"restored.txt").exists()
                    and snapshot(home,app)==after and all(p.read_bytes()==v.replace(MARKER,LATER)
                                                         for p,v in updated.items()),
                    "Rollback changed the active installation with a damaged historical file: "+rel)
        finally:
            old_file.write_bytes(raw)
    print("PASS damaged prior Python policy and either missing 2.17.5 converter blocked before rollback",flush=True)
    run(runtime/"py/python.exe", "-I", "-B", "-X", "utf8", runtime/"install.py", "--restore",
        record.name, answer=b"YES\n")
    require((record/"restored.txt").is_file() and snapshot(home, app) == baseline, "Rollback did not restore prior files")
    for path, data in original.items():
        require(path.read_bytes() == data.replace(MARKER, LATER), "Rollback lost user changes: " + path.name)
    require(run(cad, "--version") == "cad-skill 2.17.5", "Restored launcher failed")
    check_backups(app)
    print("PASS 2.17.5 restored, original commands recovered and later client edits retained", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new", type=Path)
    parser.add_argument("previous", type=Path)
    args = parser.parse_args()
    require(os.name == "nt", "Only available on Windows")
    new, old = args.new.resolve(strict=True), args.previous.resolve(strict=True)
    validate_installers(new, old)
    parent = Path(gettempdir()).resolve()
    require(re.fullmatch(r"[A-Za-z]:", parent.drive), "A local temporary directory is required")
    # Keep cleanup compatible with Windows installations without long-path support.
    with TemporaryDirectory(dir="\\\\?\\" + str(parent), prefix="cad-bind-") as temp:
        exercise(new, old, parent / Path(temp).name / "升级 01")


if __name__ == "__main__":
    main()
