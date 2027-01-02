"""Current-user, file-level transactional deployment and rollback for the offline bundle."""
from __future__ import annotations
from contextlib import contextmanager, ExitStack
from datetime import datetime
import hashlib
import importlib.util
from functools import lru_cache
import json
import msvcrt
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

BUNDLE = Path(__file__).resolve().parent
APP = BUNDLE.parents[1]
ID = BUNDLE.name
MANIFEST = ".cad-operations-manifest.json"
STATE = ".cad-skill-state.json"
# v2 uses a different ownership marker intentionally. Both 2.16.1 installers
# check this field before committing, so they cannot silently replace v2.
PRODUCT = "CAD-Skill.Windows.v2"
LEGACY_PRODUCT = "CAD-Skill"
ROUTES = {
    "cad-operations/SKILL.md": "主技能",
    "cad-operations/references/gear-sections.md": "齿轮剖视",
    "cad-operations/references/solidworks-mcp.md": "SOLIDWORKS 工作树",
    "cad-operations/references/local-drawing.md": "中文出图",
    "cad-operations/skill-version.json": "版本记录",
}
PROGRAMS = ("cad-skill.exe", "cad-cn.exe", "python-cad.exe", "CAD Studio.exe", "CAD SolidWorks.exe", "CAD Shell.exe")
CLIENTS = frozenset({"codex","claude_code","claude_desktop","cursor"})
OWNED = {*PROGRAMS, "使用说明.txt", "mcp-example.json", "active.txt", STATE}
ID_PATTERN = re.compile(r"r[0-9a-f]{12}")
HISTORY_PATTERN = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
MISSING = None
DELIVERY_GUIDE = "cad-delivery-copy/SKILL.md"
UNCHECKED = object()

def io_path(path):
    """Use an extended absolute path for deep I/O, never for stored identities or CLI arguments."""
    text=str(path)
    if os.name!="nt" or text.startswith("\\\\?\\") or len(text.encode("utf-16-le")) < 440:
        return path
    check(path.is_absolute() and ".." not in path.parts and
          not any(part.endswith((" ",".")) or ":" in part for part in path.parts[1:]),
          "无法安全处理过长或含特殊目录名的路径。")
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\"+text[2:])
    return Path("\\\\?\\"+text)

def encoded(data):
    return (json.dumps(data,indent=2,ensure_ascii=False,sort_keys=True)+"\n").encode("utf8")

def sha(data):
    return None if data is MISSING else hashlib.sha256(data).hexdigest()

def decode_record(data):
    def unique(items):
        fields=dict(items)
        check(len(fields)==len(items), "安装记录存在重复字段，请先核对文件。")
        return fields
    return json.loads(data.decode("utf-8-sig"),object_pairs_hook=unique)

def load(path):
    return decode_record(io_path(path).read_bytes())

def check(ok, text):
    if not ok: raise RuntimeError(str(text))

def release(value):
    check(isinstance(value,str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+",value),
          "版本记录无效，已停止更新。请核对安装目录和技能清单。")
    return tuple(map(int, value.split(".")))

def prevent_downgrade(previous, candidate, location):
    if release(previous) > release(candidate):
        raise RuntimeError(f"{location} 已有较新版本 {previous}，未降级到 {candidate}。"
                           "请使用新版安装包，或通过原安装目录 history 中的备份还原。")

def guides(entries):
    """A preserved companion can route a task to an old executable just like the main guide."""
    result={name:label for name,label in ROUTES.items() if name in entries}
    for name in entries:
        if name.count("/")==1 and name.endswith("/SKILL.md"):
            result.setdefault(name,name.partition("/")[0])
    return result

def safe(path):
    """Reject symlinks, directory junctions and other reparse points before user writes."""
    check(path.is_absolute() and ".." not in path.parts, f"目录无效 {path}")
    for p in [*reversed(path.parents),path]:
        try: st=io_path(p).lstat()
        except FileNotFoundError:continue
        check(not (getattr(st,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_REPARSE_POINT),
              f"发现目录链接，已停止写入 {p}")
    return path

def as_dir(path):
    safe(path)
    io_path(path).mkdir(exist_ok=True,parents=True)
    return safe(path)

def get(path):
    safe(path)
    native=io_path(path)
    if not native.exists():return MISSING
    check(native.is_file(), f"文件名与已有目录相同 {path}")
    return native.read_bytes()

def swap(path,data,*,keep_acl=False,expected=UNCHECKED):
    safe(path)
    dest=io_path(path)
    if data is MISSING:
        if expected is not UNCHECKED:check(get(path)==expected,"文件正在被其他程序修改 "+str(path))
        if dest.exists():dest.unlink()
        return
    as_dir(path.parent)
    with tempfile.NamedTemporaryFile(mode="wb",prefix=".cad-tmp-",dir=io_path(path.parent),delete=False) as stream:
        temp=Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        # A client can write its settings while this installer is flushing the temporary copy.
        if expected is not UNCHECKED:check(get(path)==expected,"文件正在被其他程序修改 "+str(path))
        if keep_acl:
            # Preserve the destination's permissions. Never replace a client
            # settings file using a temporary file's potentially broader ACL.
            import ctypes
            from ctypes import wintypes
            replace=ctypes.WinDLL("kernel32",use_last_error=True).ReplaceFileW
            replace.argtypes=[wintypes.LPCWSTR]*3+[wintypes.DWORD,ctypes.c_void_p,ctypes.c_void_p]
            replace.restype=wintypes.BOOL
            if not replace(str(dest),str(temp),None,0,None,None):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            temp.replace(dest)
    finally:temp.unlink(missing_ok=True)

@contextmanager
def locked(path):
    safe(path)
    with io_path(path).open("a+b") as f:
        f.seek(0)
        try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError as e:raise RuntimeError("另一个安装或同步任务正在运行，请稍后重试。") from e
        try:yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

def validate_write_profile():
    """Never combine a real application root with another process's skill or MCP profile."""
    home=Path.home()
    local=Path(os.environ.get("LOCALAPPDATA",""))
    if os.environ.get("CAD_SKILL_SANDBOX")=="1":
        check(local==home/"LocalAppData" and APP==local/"CAD-Skill" and
              Path(os.environ.get("APPDATA",""))==home/"AppData" and
              Path(os.environ.get("CODEX_HOME",""))==home/".codex" and
              io_path(safe(home/".cad-test")).is_file(),"测试目录与当前安装目录不一致。")
        return
    links=helper("shortcut_bindings")
    # LocalAppData can be redirected outside the Windows profile. Compare it
    # independently, without assuming a subfolder or replacing CODEX_HOME.
    check(home==Path(os.environ.get("USERPROFILE",""))==links._known(links._PROFILE),
          "USERPROFILE 与 Windows 当前用户目录不一致，已停止安装或还原。")
    check(local==APP.parent==links._known(links._LOCAL_APP_DATA),
          "LOCALAPPDATA 与 Windows 当前用户的安装目录不一致，已停止安装或还原。")

def get_roots():
    home=Path.home()
    configured=os.environ.get("CODEX_HOME","")
    codex=Path(configured) if configured.strip() else home/".codex"
    check(codex.is_absolute() and ".." not in codex.parts and helper("shortcut_bindings")._local(codex),
          "请为 CODEX_HOME 设置本地绝对路径。")
    roots={"app":APP,"codex":codex/"skills"}
    agents=home/".agents"/"skills"
    if agents!=roots["codex"]:roots["agents"]=agents
    for key,root in roots.items():
        check(not any(root.is_relative_to(other) for k,other in roots.items() if k!=key),
              "各技能目录和安装目录不能相互嵌套。")
    return roots

def allowed(key,rel,entries):
    if key=="app":return rel in OWNED
    if key not in ("codex","agents"):return False
    return rel==MANIFEST or (rel in entries and entries[rel]!="directory")

@lru_cache(maxsize=3)
def helper(name):
    # In isolated mode the script directory intentionally isn't on sys.path.
    check(name in {"client_bindings","shortcut_bindings","path_diagnostics"},"未知安装器组件")
    path=safe(Path(__file__).resolve().with_name(name+".py"))
    spec=importlib.util.spec_from_file_location("_bundle_"+name,io_path(path))
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def binding_targets(roots):
    home=Path.home()
    isolated=(APP==home/"LocalAppData/CAD-Skill" and (home/".cad-test").is_file())
    if os.environ.get("CAD_SKILL_SANDBOX")=="1":
        check(isolated,"测试目录与当前安装目录不一致。")
    roaming=home/"AppData" if isolated else Path(os.environ.get("APPDATA") or home/"AppData/Roaming")
    links=helper("shortcut_bindings")
    files=links.shortcut_targets(home,roaming,sandbox=isolated)
    files.update(helper("client_bindings").client_targets(home,roots["codex"].parent,roaming))
    if not isolated and roaming!=links._known(links._ROAMING_APP_DATA):
        # APPDATA may point at a project's private profile. Do not bind
        # that file as though it were the user's Claude Desktop config.
        files.pop("claude_desktop",None)
    return files

def path_resolution():
    return helper("path_diagnostics").inspect_path(
        APP, os.environ.get("CAD_SKILL_PARENT_PATH",os.environ.get("PATH","")),
        os.environ.get("CAD_SKILL_PARENT_EXT",os.environ.get("PATHEXT","")))

def binding_bytes(name, path):
    # No scanning of projects, mapped drives, linked folders or shared files.
    check(helper("shortcut_bindings")._local(path),"非本地路径")
    if name in CLIENTS:
        check(path.is_relative_to(Path.home()),"保留自定义或共享客户端目录")
    safe(path)
    try:
        attrs=io_path(path).lstat()
    except FileNotFoundError:
        return None
    check(stat.S_ISREG(attrs.st_mode) and attrs.st_nlink==1
          and not (getattr(attrs,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_READONLY)
          and attrs.st_size<=helper("client_bindings").MAX_CONFIG_BYTES,"保留特殊文件")
    return get(path)

def binding_plan(targets, *, inspect_only=False):
    notes={}
    changes=[]
    for name,path in targets.items():
        try:
            old=binding_bytes(name,path)
            if name in CLIENTS:
                if old is None:
                    notes[name]="SKIP 未设置用户级入口"
                    continue
                new,status=helper("client_bindings").plan_client(name,old,APP)
            else:
                new,status=helper("shortcut_bindings").plan_shortcut(name,old,APP)
            if new!=old:
                check(new is not None and status.startswith(("CREATED ","UPDATED ")),"无法确认启动入口")
                if inspect_only:
                    status="REVIEW 可重跑整合包修复此入口"
                else:
                    changes.append(("bind-"+name,path.name,old,new))
            notes[name]=status
        except (RuntimeError,OSError,ValueError,TypeError,OverflowError):
            notes[name]="REVIEW 无法安全处理该入口，保留原状"
    return notes,changes

def isolated_environment():
    return {k:v for k,v in os.environ.items() if not k.upper().startswith(
        ("PYTHON","CAD_SKILL_PARENT_","CONDA_","VIRTUAL_ENV")) and k.upper()!="__PYVENV_LAUNCHER__"}

def private_python():
    exe=BUNDLE/"py/python.exe"
    check(sys.flags.isolated and sys.flags.no_user_site and sys.flags.ignore_environment and
          Path(sys.executable)==exe and Path(getattr(sys,"_base_executable",sys.executable))==exe and
          all(Path(name).is_absolute() and Path(name).is_relative_to(exe.parent) for name in sys.path),
          "解释器或依赖路径与整合包不一致，已停止。请使用整合包内的启动程序。")
    return exe

def verify_launchers(manifest):
    """Run the actual stable executables before the transaction can succeed."""
    wanted=manifest["version"]
    env=isolated_environment()
    def run(*args):
        p=subprocess.run(list(map(str,args)),cwd=APP,env=env,stdin=subprocess.DEVNULL,capture_output=True,
                         timeout=75,creationflags=subprocess.CREATE_NO_WINDOW)
        if p.returncode:
            # Record just the controlled command and exception class. Client content and
            # arbitrary output from third-party libraries must not enter the install log.
            kinds=re.findall(rb"(?m)^([A-Za-z_][A-Za-z0-9_]{0,60}(?:Error|Exception)):",p.stderr)
            hint=" "+kinds[-1].decode("ascii") if kinds else ""
            raise RuntimeError(f"安装后启动验证失败 {Path(args[0]).name} {args[1]} ({p.returncode})"+hint)
        return p.stdout.decode("utf-8","replace").strip()
    expected=sha(io_path(BUNDLE/"launcher.exe").read_bytes())
    check(all(sha(get(APP/name))==expected for name in PROGRAMS),"安装后启动器与整合包不一致")
    check(run(APP/"cad-skill.exe","--version")=="cad-skill "+wanted,"命令版本未切换")
    data=decode_record(run(APP/"python-cad.exe","-c",
        "import os,sys,shutil,json,cad_skill_core as c;"
        "print(json.dumps([sys.executable,c.__version__,sys.flags.isolated,sys.flags.no_user_site,"
        "shutil.which('python'),shutil.which('cad-skill'),shutil.which('cad-cn'),os.getenv('LIBREDWG_BIN_DIR'),"
        "shutil.which('python-cad'),shutil.which('dwg2dxf'),shutil.which('dxf2dwg')]))"
        ).encode("utf-8"))
    expected_py=BUNDLE/"py/python.exe"
    check(data[1:4]==[wanted,1,1] and Path(data[0])==expected_py and
          all(data[4:]) and list(map(Path,data[4:]))==[
              expected_py,APP/"cad-skill.exe",APP/"cad-cn.exe",BUNDLE/"dwg",
              APP/"python-cad.exe",BUNDLE/"dwg/dwg2dxf.exe",BUNDLE/"dwg/dxf2dwg.exe"],
          "私有运行环境或子进程启动入口不匹配")
    check("cad-skill "+wanted in run(APP/"CAD Shell.exe","--check"),"专用命令环境检查失败")
    identity=decode_record(run(APP/"cad-skill.exe","--runtime-info").encode("utf-8"))
    report=decode_record(run(APP/"cad-skill.exe","--doctor").encode("utf-8"))
    check(report["active"]==ID and report["version"]==wanted and report["python_isolated"]
          and identity=={name:report[name] for name in RUNTIME_FIELDS}
          and all(report["launcher_integrity"].values()) and report["status"] in ("ok","review")
          and all(r["manifest_matches"] for r in report["registration"].values()),
          "安装后启动器或技能注册核对失败")
    print("VERIFIED private Python, launchers, child commands and CAD Skill Shell",wanted,flush=True)

def show(pct,message):
    print("STEP "+str(pct)+" "+message,flush=True)

def probe(expected):
    interpreter=private_python()
    env=isolated_environment()
    for name in list(env):
        if name.startswith(("CAD_","PYTHON","MCP_","AUTOCAD")):env.pop(name,None)
    cache=as_dir(APP/"cache")
    win=os.environ["SystemRoot"]
    env.update(LIBREDWG_BIN_DIR=str(BUNDLE/"dwg"), XDG_CACHE_HOME=str(cache),
               MPLCONFIGDIR=str(cache/"matplotlib"), MPLBACKEND="Agg",
               XDG_CONFIG_HOME=str(cache/"cfg"), CAD_DISABLE_USER_TOOLS="1",
               PATH=os.pathsep.join([str(Path(win)/"System32"),win]))
    result=subprocess.run([str(interpreter),"-I","-B","-X","utf8",str(BUNDLE/"probe.py")],
           capture_output=True,encoding="utf8",errors="replace",timeout=280,env=env,cwd=BUNDLE,
           creationflags=subprocess.CREATE_NO_WINDOW)
    if result.stderr: print(result.stderr.strip(),file=sys.stderr)
    if result.returncode:
        if result.stdout: print(result.stdout.strip(),file=sys.stderr)
        raise RuntimeError("绘图、工作树或 DWG 回读检查未通过，未切换技能。请查看安装日志。")
    proof=json.loads(result.stdout.splitlines()[-1])
    check(proof["version"]==expected, "技能版本与运行组件不匹配。")
    print("TEST "+json.dumps(proof, ensure_ascii=False),flush=True)
    return proof["pending"]

def read_existing(root, version):
    # Validate the version record independently. An older manifest can remain
    # after a manual update, and some flat installs have no manifest at all.
    metadata=get(root/"cad-operations/skill-version.json")
    if metadata is not None:
        try:
            info=decode_record(metadata)
        except (UnicodeError,ValueError):
            info=None  # Preserve unrecognized custom content.
        if isinstance(info,dict) and info.get("name")=="cad-operations" and info.get("version"):
            prevent_downgrade(info["version"],version,root)
    data=get(root/MANIFEST)
    if data is None:
        return {},{},None
    try:
        manifest=decode_record(data)
        check(type(manifest.get("schema")) is int and manifest["schema"]==1
              and isinstance(manifest["entries"],dict) and manifest["entries"].get("cad-operations")=="directory"
              and isinstance(manifest.get("local_overrides",{}),dict), "清单结构不符")
        for table in ("entries","local_overrides"):
            inventory=manifest.get(table,{})
            seen=set()
            for name,value in inventory.items():
                norm=os.path.normcase(name)
                check(norm not in seen and not any(c in name for c in "\\:\0")
                      and not any(p in ("",".","..") for p in name.split("/")), "清单路径无效")
                seen.add(norm)
                if table=="entries" and "/" in name:
                    check(inventory.get(name.rpartition("/")[0])=="directory","清单缺失上级目录")
                if table=="local_overrides" and value is None:
                    continue
                check(value=="directory" or isinstance(value,str) and re.fullmatch("[a-f0-9]{64}",value),
                      "清单摘要无效")
    except Exception as e:
        raise RuntimeError(f"原有技能清单格式有误，已停止更新。请核对 {root/MANIFEST}") from e
    prevent_downgrade(manifest.get("version"),version,root)
    return manifest["entries"],manifest.get("local_overrides",{}),data

def changes_for_skills(key,root,manifest,legacy,conflicts):
    """Keep edited files in place. Never use an untrusted old manifest to choose a target path."""
    before,overrides,oldmanifest=read_existing(root,manifest["version"])
    inv=manifest["entries"]
    routes=guides(inv)
    keep={}
    changes=[]
    for rel,proposed in inv.items():
        path=safe(root/rel)
        if proposed=="directory":
            check(not io_path(path).exists() or io_path(path).is_dir(),f"目标目录存在同名文件 {path}")
            continue
        new=io_path(BUNDLE/"skills"/rel).read_bytes()
        check(sha(new)==proposed,"安装资源校验失败 "+rel)
        old=get(path)
        local=sha(old)
        if local==proposed:continue
        if (rel in overrides and local==overrides[rel]) or (
            local is not None and local!=before.get(rel) and local not in legacy.get(rel,())):
            keep[rel]=local
            conflicts.append((key,rel))
            print("KEEP",key,rel,flush=True)
            if rel in routes:
                print("MERGE", routes[rel], path, "参考新版", BUNDLE/"skills"/rel, flush=True)
            if rel.startswith("cad-operations/scripts/"):
                print("LOCAL SCRIPT",path,"保留原文件。cad-cn.exe 默认执行整合包内的脚本。",flush=True)
        else:changes.append((key,rel,old,new))
    # Unknown user files are deliberately unmanaged; nothing outside the incoming list is deleted.
    newmanifest=encoded({**manifest,"local_overrides":keep})
    if newmanifest!=oldmanifest:changes.append((key,MANIFEST,oldmanifest,newmanifest))
    return changes

def previous_install(manifest):
    raw=get(APP/STATE)
    marker=get(APP/"active.txt")
    if raw is None:
        check(marker is None,"原安装记录不完整，请先保留原目录并核对 active.txt。")
        return {}
    state=decode_record(raw)
    check(isinstance(state,dict) and state.get("product") in (PRODUCT,LEGACY_PRODUCT)
          and isinstance(state.get("files"),dict),
          "安装目录已有其他软件的记录或记录不完整，已停止更新。")
    previous=state.get("active")
    check(isinstance(previous,str) and ID_PATTERN.fullmatch(previous)
          and (marker is None or marker.strip()==previous.encode("ascii")),
          "当前运行目录与安装记录不一致。请保留 history 备份并核对 active.txt。")
    prevent_downgrade(state.get("version"),manifest["version"],APP)
    return state

def program_changes(manifest,conflicts):
    state=previous_install(manifest)
    launch=io_path(BUNDLE/"launcher.exe").read_bytes()
    new={name:launch for name in PROGRAMS}
    new["使用说明.txt"]=b"\xef\xbb\xbf"+io_path(BUNDLE/"Welcome.txt").read_text("utf-8-sig").encode("utf8")
    new["mcp-example.json"]=encoded({"mcpServers":{"cad-operations-skill":{
        "command":str(APP/"cad-skill.exe"),"args":["mcp-stdio","--workspace",str(APP/"workspace")]}}})
    files={rel:sha(data) for rel,data in new.items()}
    new[STATE]=encoded({"product":PRODUCT,"version":manifest["version"],
                        "bundle_id":manifest["bundle_id"],"active":ID,"files":files})
    new["active.txt"]=(ID+"\n").encode("ascii")
    changes=[]
    for rel,data in new.items():
        old=get(APP/rel)
        if old==data:continue
        if old is not None and rel not in (STATE,"active.txt"):
            check(rel in state.get("files",{}),f"发现同名文件，无法安全覆盖 {APP/rel}")
            if sha(old)!=state["files"][rel]:
                check(rel not in PROGRAMS, f"启动程序与安装记录不符，未覆盖 {APP/rel}。请先保留并核对该文件。")
                print("KEEP app",rel,flush=True)
                conflicts.append(("app",rel))
                continue
        changes.append(("app",rel,old,data))
    return changes

def delivery_route(root):
    """Report a pre-bundle dispatcher without executing, copying or replacing its contents."""
    path=root/DELIVERY_GUIDE
    try:
        native=io_path(safe(path))
        attrs=native.lstat()
        if (not stat.S_ISREG(attrs.st_mode) or attrs.st_nlink!=1 or attrs.st_size>131072 or
                getattr(attrs,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_OFFLINE):
            return "review"
        text=native.read_text("utf-8-sig").casefold()
    except FileNotFoundError:
        return "absent"
    except (RuntimeError,OSError,UnicodeError):
        return "review"
    if re.search(r"(?:^|[\s(])(?:get-command|where\.exe)\s+cad-skill",text):
        return "legacy_fallback"
    # A pinned portable root may be the intended installation. Its guide
    # still requires review. A string match cannot authenticate a runtime.
    if re.search(r"[/\\]portable[/\\]",text) and "--runtime-info" not in text:
        return "legacy_fallback"
    return "review"

def registrations(roots,manifest):
    routes=[]
    records={}
    for key,root in roots.items():
        if key not in ("agents","codex"):continue
        try:
            current=load(safe(root/MANIFEST))
            matches=(isinstance(current,dict) and all(current.get(field)==manifest[field] for field in
                     ("schema","version","bundle_id","entries")))
        except (RuntimeError,ValueError,OSError,TypeError,RecursionError):
            matches=False
        skills={}
        for rel,label in guides(manifest["entries"]).items():
            local=root/rel
            try:
                data=get(local)
                outcome=("current" if sha(data)==manifest["entries"][rel] else
                         "missing" if data is None else "different")
            except (OSError,RuntimeError):
                outcome="unreadable"
            if rel.endswith("/SKILL.md"):skills[rel.split("/")[0]]=outcome
            if outcome!="current":
                routes.append({"root":key,"guide":label,"file":str(local),
                               "reference":str(BUNDLE/"skills"/rel)})
        records[key]={"manifest_matches":matches,"skills":skills,"cad-delivery-copy":delivery_route(root)}
    return records,routes

RUNTIME_FIELDS=("bundle_id","version","active","command","runtime","python","core","python_isolated")

def runtime_identity(manifest):
    """Only inspect this bundle. Never resolve user roots, external commands or MCP settings."""
    from importlib.metadata import Distribution
    state=previous_install(manifest)
    marker=get(APP/"active.txt")
    check(marker and marker.strip()==ID.encode("ascii") and state.get("product")==PRODUCT and state.get("active")==ID
          and state.get("version")==manifest["version"] and state.get("bundle_id")==manifest["bundle_id"],
          "运行组件与已安装版本不一致，请使用当前版本的安装包修复。")
    interpreter=private_python()
    pkgs=BUNDLE/"py/pkgs"
    expected=safe(pkgs/"cad_skill_core/__init__.py")
    metadata=safe(pkgs/("cad_operations_skill-"+manifest["version"]+".dist-info")/"METADATA")
    core=importlib.util.find_spec("cad_skill_core")
    check(core and core.origin and Path(core.origin)==expected and io_path(metadata).is_file()
          and Distribution.at(io_path(metadata.parent)).version==manifest["version"],
          "离线组件缺失或版本不匹配。")
    import cad_skill_core
    check(Path(cad_skill_core.__file__)==expected and cad_skill_core.__version__==manifest["version"],
          "运行代码版本与安装记录不一致。")
    return {"bundle_id":manifest["bundle_id"],"version":cad_skill_core.__version__,"active":ID,
            "command":str(APP/"cad-skill.exe"),"runtime":str(BUNDLE),"python":str(interpreter),
            "core":str(cad_skill_core.__file__),"python_isolated":True}

def runtime_info(manifest):
    """Verify the three command launchers as a set before selecting this local installation."""
    identity=runtime_identity(manifest)
    expected=sha(get(BUNDLE/"launcher.exe"))
    check(expected and all(sha(get(APP/name))==expected for name in
                           ("cad-skill.exe","cad-cn.exe","python-cad.exe")),
          "绘图命令与当前整合包不一致。")
    # ASCII JSON also round-trips through legacy Windows PowerShell console encodings.
    print(json.dumps(identity,ensure_ascii=True))

def conversion_issue(conversion):
    if not conversion["ready"]:
        return "CONVERSION_UNAVAILABLE"
    # A one-way path remains in available_engines for fallback. It is not a
    # healthy installation, even if another reader completes the round trip.
    if len(conversion["available_engines"])<3 or any(
            not (cap["read"] and cap["write"]) for cap in conversion["offline_engines"].values()):
        return "CONVERSION_DEGRADED"
    return None

SLD_KERNELS = ("_sld_ascii", "_sld_graph")
SLD_NOTICES = ("Zig", "mingw-w64", "libcxx", "libcxxabi", "libunwind")
SLD_COMPILER = "ziglang-0.14.1-py3-none-win_amd64.whl"
SLD_COMPILER_SHA256 = "e4f7e089a44d5ce34181853a90cdb8456e63c6640f5d44b844a117055326c375"

def sld_integrity():
    """Inspect private files only. A correct digest does not imply a successful import."""
    notices=BUNDLE/"licenses/SLD"
    package=BUNDLE/"py/pkgs/cad_skill_core/electrical"
    result={"metadata_valid":False,"modules":{name:None for name in SLD_KERNELS},
            "notices_valid":None,"import_checked":False,"python_fallback_supported":True}
    try:
        path=io_path(safe(notices/"build.json"))
        if not path.is_file() or not 0<path.stat().st_size<=65536:
            return result
        with path.open("rb") as stream:
            data=stream.read(65537)
        if len(data)>65536:
            return result
        record=decode_record(data)
        sources,outputs=record["sources"],record["outputs"]
        if (record["compiler"]!=SLD_COMPILER or record["sha256"]!=SLD_COMPILER_SHA256
                or not isinstance(sources,dict) or not isinstance(outputs,dict)
                or set(sources)!={n+".cpp" for n in SLD_KERNELS}
                or set(outputs)!={n+".pyd" for n in SLD_KERNELS} | {"licenses/"+n+".txt" for n in SLD_NOTICES}
                or not all(isinstance(h,str) and re.fullmatch("[0-9a-f]{64}",h)
                           for h in (*sources.values(),*outputs.values()))):
            return result
    except (KeyError,TypeError,ValueError,OSError,RuntimeError):
        return result

    def matches(path,expected):
        try:
            path=io_path(safe(path))
            if not path.is_file() or not 0<path.stat().st_size<=64*1024*1024:
                return False
            with path.open("rb") as stream:
                return hashlib.file_digest(stream,"sha256").hexdigest()==expected
        except (OSError,RuntimeError):
            return False

    # Never derive a path from the metadata. A missing accelerator is advisory;
    # the SLD reader and connectivity checks have independent Python fallbacks.
    result["metadata_valid"]=True
    result["modules"]={n:matches(package/(n+".pyd"),outputs[n+".pyd"]) for n in SLD_KERNELS}
    result["notices_valid"]=all(matches(notices/(n+".txt"),outputs["licenses/"+n+".txt"]) for n in SLD_NOTICES)
    return result

def bundle_info(roots,manifest):
    """Report the private runtime and live guide differences. No subprocesses or writes."""
    from importlib.metadata import version
    identity=runtime_identity(manifest)
    mesh=importlib.util.find_spec("manifold3d")
    check(mesh and mesh.origin and Path(mesh.origin).resolve().is_relative_to(BUNDLE),"离线建模组件缺失或不匹配。")
    package=Path(identity["core"]).parent
    components={
        "cad_cn":package/"cad_cn.py",
        "dwg_to_dxf":BUNDLE/"dwg/dwg2dxf.exe",
        "dxf_to_dwg":BUNDLE/"dwg/dxf2dwg.exe",
        "feature_tree":package/"modeling3d/sw_features.py",
        "exchange_export":package/"modeling3d/sw_delivery.py",
        "studio":BUNDLE/"studio.py",
    }
    for name,path in components.items():
        if name not in ("dwg_to_dxf","dxf_to_dwg"):
            check(io_path(safe(path)).is_file(),"离线组件不存在，请重新运行整合包修复。 "+name)
    from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status
    conversion=probe_dwg_converter_status(libredwg_only=True)
    bindings,_=binding_plan(binding_targets(roots),inspect_only=True)
    registration,routes=registrations(roots,manifest)
    dirs={key:str(r) for key,r in roots.items() if key!="app"}
    expected=sha(io_path(BUNDLE/"launcher.exe").read_bytes())
    integrity={name:sha(get(APP/name))==expected for name in PROGRAMS}
    resolution=path_resolution()
    issues=[]
    if routes:issues.append("GUIDE_DIFFERENCES")
    if any(not r["manifest_matches"] for r in registration.values()):issues.append("SKILL_MANIFEST_MISMATCH")
    if any(r["cad-delivery-copy"]!="absent" for r in registration.values()):issues.append("CUSTOM_DELIVERY_ROUTE")
    if resolution["conflicts"]:issues.append("PATH_CONFLICT")
    if any(s.startswith("REVIEW ") or "待核对" in s for s in bindings.values()):issues.append("BINDING_REVIEW")
    if not all(integrity.values()):issues.append("LAUNCHER_MISMATCH")
    problem=conversion_issue(conversion)
    if problem:issues.append(problem)
    sld=sld_integrity()
    if not sld["metadata_valid"] or not all(sld["modules"].values()):
        issues.append("SLD_ACCELERATION_UNVERIFIED")
    if sld["notices_valid"] is False:
        issues.append("SLD_NOTICE_MISMATCH")
    status="degraded" if not all(integrity.values()) or not conversion["ready"] else "review" if issues else "ok"
    result={**identity,
            "status":status,"issues":issues,"registration":registration,
            "sld_acceleration":sld,
            "modeling_kernel":mesh.origin,"modeling_kernel_version":version("manifold3d"),
            "offline_components":{**{key:str(p) for key,p in components.items()},
                "dwg_to_dxf":conversion["dwg2dxf_path"],"dxf_to_dwg":conversion["dxf2dwg_path"]},"skill_roots":dirs,
            "guide_differences":routes,"native_desktop_checked":False,
            "bindings":bindings,"path_resolution":resolution,"conversion":conversion,
            "launchers":{name:str(APP/name) for name in PROGRAMS},
            "python_version":".".join(map(str,sys.version_info[:3])),
            "launcher_integrity":integrity}
    print(json.dumps(result,ensure_ascii=False))

# Published installers pinned in smoke.PREVIOUS, indexed by launcher digest.
# The aggregate covers the exact required files below in each original ZIP.
# A fresh snapshot alone would bless corruption predating the upgrade.
PRIOR_BOOTSTRAPS={
    # 2.16.1-SW1
    "86bca2a53b2e06275a9ff24d898f707988a079cc0b7aba97b98aa2a517095f8d":
        "65d825473028e03f0017cb8caecf178105d93a55ca9275662d43647df1f6001d",
    # 2.16.1
    "c4192a286b90539ddff3607ce98ad2748bae55c0f6924fa4e5739fa6b50ac489":
        "b40b49e74878454d554de4188f0a91fa80912feb057fb13360aacfdd5043bfb0",
    # 2.17.0
    "a55ec056bf077fe5152a35f0bb3f60224aad8281d4d020fe1b675e96e18724c0":
        "49958702382ab50dae283e1985f8efa65c14fe6c0253160f5974225a9529f2d7",
    # 2.17.1
    "6e501bbff42d255316f27fef629ef386a3526afea3ce4ae903c1bd0248e2fc66":
        "81027cbfbe547b1a733b7b0f63b93968ead6ab5f53c2d7148129bbc00843b8da",
    # 2.17.2
    "966556b4264576579bc4264e41b0b7fecdbd7c168f95f32037b942378ec7b3f4":
        "82e79c8ef45a61400f24f2c18c3d96605f7c57b164a17ba510d8e392bca1fe0f",
    # 2.17.3
    "4f6dfcf4492d9d5d2577afecdb82328041a0761b5d760a8eacfbe6a8829914aa":
        "ccadd399a832248d29376589dc5c7686b13c28a3a623b54d96b6c213ae80e7ff",
    # 2.17.4
    "43a5aa7355309a07fa6d231dda8369c459930296ca36321f25be638de92f50ee":
        "514fb758c12b7413df3cb1cadf8235815a7ad86bfbcd0993e0ca5967e063c870",
    # 2.17.5
    "53389bbb129c70be6650bb758ab58447d721f55abc33a57bd0b031015ab9ce97":
        "d7807d332e6738f83e792acd04926ec85db31ef02a8878e7da5525d2f0616c90",
    # 2.17.6
    "56bc64d4e133e6735fc394b6b9e3a5fae0037c6ad2de389829576a6604ddd4e1":
        "7e3cff847104f7d4d676ea973ebccf2a378c7ecc068dbce4e0ce8d0a8c9e1ba7",
    # 2.18.0
    "9ae177b21df538f81e31f9dbd8b52b4156a5853712bffb11663ffeaea9ada9f7":
        "5aa3b9a721ca47e7aae1818d36c7a03c462ec1d485ffed9da33a256491e8bca7",
    # 2.18.1
    "61a469ec1d4071fb77548ea96b44c649a9fe2eacfe835d10c21430d4e4d135eb":
        "88d1d717652b14c80a945bc0495ea1f34acc819d62a742e4ca279a2549389057",
}

def prior_runtime(app_files):
    """Check the projected app root and hash its boot files. Never run historical code."""
    def projected(name):
        # An explicit None removes a file. Only unchanged files come from disk.
        return app_files[name] if name in app_files else get(APP/name)

    marker,raw=projected("active.txt"),projected(STATE)
    check(marker and raw and len(marker)<=64 and len(raw)<=65536,"原安装记录不完整")
    state=decode_record(raw)
    previous=state["active"]
    version=release(state["version"])
    legacy=version<(2,17,0)
    dual=version>=(2,17,6)
    product=LEGACY_PRODUCT if legacy else PRODUCT
    check(ID_PATTERN.fullmatch(previous) and marker.strip()==previous.encode("ascii") and
          state.get("product")==product,"原运行目录与安装记录不一致")
    root=APP/"v"/previous
    manifest=load(safe(root/"skills.json"))
    bundle_id=None if legacy else f"CAD-Skill-{state['version']}-Win64"
    check(manifest["version"]==state["version"] and manifest.get("bundle_id")==state.get("bundle_id")==bundle_id,
          "原运行目录的版本记录不一致")
    # 2.16.1 SW1 added the SolidWorks launcher without changing the version.
    programs=["cad-skill.exe","cad-cn.exe","python-cad.exe","CAD Studio.exe"]
    required=["skills.json","launcher.exe","install.py","studio.py","py/python.exe",
              "py/python312.dll","py/python312.zip","py/python312._pth",
              "py/pkgs/cad_skill_core/__init__.py","py/pkgs/cad_skill_core/__main__.py",
              "py/pkgs/cad_skill_core/cli.py",f"py/pkgs/cad_operations_skill-{state['version']}.dist-info/METADATA",
              "skills/cad-operations/scripts/cad_cn.py" if legacy else "py/pkgs/cad_skill_core/cad_cn.py"]
    if not legacy or "CAD SolidWorks.exe" in state["files"]:
        programs.append("CAD SolidWorks.exe")
        required.append("sw-bridge.exe")
    if dual:
        # The new launcher pins these modules, but conversion workers fail over independently.
        programs.append("CAD Shell.exe")
        required.extend(("client_bindings.py","shortcut_bindings.py","path_diagnostics.py"))
        if version>=(2,18,2):
            required.append("licenses/SLD/build.json")
    else:
        # Earlier launchers refuse every command if either converter is missing.
        required.extend(("dwg/dwg2dxf.exe","dwg/dxf2dwg.exe","dwg/dwgread.exe","dwg/libredwg-0.dll",
                         "dwg/libiconv-2.dll","dwg/libpcre2-8-0.dll","dwg/libpcre2-16-0.dll"))
    hashes={}
    for rel in required:
        path=io_path(safe(root/rel))
        check(0<path.stat().st_size<=64*1024*1024,"原运行组件大小异常")
        with path.open("rb") as source:
            hashes[rel]=hashlib.file_digest(source,"sha256").hexdigest()
    for name in programs:
        check(hashes["launcher.exe"]==state["files"].get(name)==sha(projected(name)),
              "原启动器与安装记录不一致 "+name)
    pinned=PRIOR_BOOTSTRAPS.get(hashes["launcher.exe"])
    if pinned:
        index="\n".join(hashes[rel]+" "+rel for rel in sorted(hashes))
        check(sha(index.encode("ascii"))==pinned,"原运行组件与已发布版本不一致")
    elif version>=(2,18,2) and hashes["launcher.exe"]==sha(get(BUNDLE/"launcher.exe")):
        # During a repair of this build the two identical launchers pin the
        # same SLD manifest. The optional kernels themselves may be absent.
        record="licenses/SLD/build.json"
        check(hashes[record]==sha(get(BUNDLE/record)),"原单线图组件清单与启动器不一致")
    return hashes

def changes_runtime(before):
    if not any(name in before for name in (*PROGRAMS,STATE,"active.txt")):
        return False
    # Only a fresh installation recorded both activation files as absent.
    return not (before.get(STATE,UNCHECKED) is None and before.get("active.txt",UNCHECKED) is None)

def make_backup(roots,changes,conflicts):
    token=datetime.now().strftime("%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:8]
    hist=as_dir(APP/"history"/token)
    items=[]
    for key,rel,old,new in changes:
        record={"root":key,"rel":rel,"before":sha(old),"after":sha(new)}
        if key.startswith("bind-") and key[5:] in CLIENTS:
            # Only the original command tokens are reversible. Never copy a
            # client's environment, account details, credentials or workspaces.
            plan=helper("client_bindings").revert_plan(key[5:],old,new,APP)
            data=encoded(plan)
            swap(hist/(key+".json"),data)
            record["plan_sha256"]=sha(data)
        elif old is not None:
            backup=hist/"original"/key/rel
            swap(backup,old)
            check(sha(get(backup))==sha(old),"备份校验失败 "+rel)
        items.append(record)
    used={entry["root"] for entry in items}
    info={"release":ID,"roots":{k:str(r) for k,r in roots.items() if not k.startswith("bind-") or k in used},
          "files":items,"preserved":conflicts}
    old_app={rel:old for key,rel,old,new in changes if key=="app"}
    if changes_runtime(old_app):
        try:
            info["prior_runtime"]=prior_runtime(old_app)
        except (KeyError,TypeError,AttributeError,ValueError,OSError,RuntimeError):
            # Repair must remain possible when the existing runtime is broken.
            info["prior_runtime"]=None
            print("REVIEW 原运行目录不完整，不能安全切回此版本。",flush=True)
    swap(hist/"records.json",encoded(info))
    cmd='@echo off\r\nsetlocal DisableDelayedExpansion\r\nset "__PYVENV_LAUNCHER__="\r\ncd /d "%~dp0" || exit /b 1\r\n' + (
        '"..\\..\\v\\'+ID+'\\py\\python.exe" -I -B -X utf8 "..\\..\\v\\'+ID+'\\install.py" --restore '+token+
        '\r\nset "_rc=%errorlevel%"\r\npause\r\nexit /b %_rc%\r\n')
    swap(hist/"restore.cmd",cmd.encode("ascii"))
    return hist

class IncompleteRollback(RuntimeError):
    pass

def commit(roots,changes,*,validate=None):
    applied=[]
    try:
        for key,rel,old,new in changes:
            path=roots[key]/rel
            binding=key.startswith("bind-")
            existing=binding_bytes(key[5:],path) if binding else get(path)
            check(existing==old,"文件正在被其他程序修改 "+str(path))
            preserve=binding and old is not None and new is not None
            swap(path,new,keep_acl=preserve,expected=old)
            applied.append((path,old,new,preserve))
        for path,old,new,_ in applied:
            check(get(path)==new,"文件落盘核对失败 "+str(path))
        if validate is not None:validate()
    except BaseException as exc:
        failures=[]
        for path,old,new,preserve in reversed(applied):
            try:
                check(get(path)==new, "文件已变化")
                swap(path,old,keep_acl=preserve,expected=new)
            except Exception as error:failures.append(f"{path}  {error}")
        if failures:
            raise IncompleteRollback("部分文件未能还原，请保留 history 备份。\n"+"\n".join(failures)) from exc
        if isinstance(exc, OSError) and getattr(exc,"winerror",None) in (5,32,33):
            destination=getattr(exc,"filename2",None) or getattr(exc,"filename",None)
            raise RuntimeError("文件被占用或没有写入权限，已撤回本次改动。请保存并关闭相关程序后重试。 "+str(destination or "")) from exc
        raise

def check_restore_target(roots,token):
    check(HISTORY_PATTERN.fullmatch(token),"还原编号无效")
    hist=safe(APP/"history"/token)
    info=load(safe(hist/"records.json"))
    check(info["release"]==ID and info["roots"].get("app")==str(APP),
          "当前用户或安装目录已更改，请在原账户中运行还原。")
    if "global" in info["roots"]:
        roots["global"]=roots["codex"].parent
    if info["roots"].get("codex")!=str(roots["codex"]):
        expected=Path(info["roots"]["codex"]).parent
        raise RuntimeError("本次 CODEX_HOME 与安装时不一致。请核对原路径 "+str(expected)+
                           "，在使用该 CODEX_HOME 的终端中重新运行 restore.cmd。未改动技能。")
    used={item["root"] for item in info["files"]}
    required={k:r for k,r in info["roots"].items() if not k.startswith("bind-") or k in used}
    current={k:str(r) for k,r in roots.items() if not k.startswith("bind-") or k in used}
    check(required==current and used.issubset(required),"当前用户目录和原安装位置不同，已停止还原。")
    check(not io_path(hist/"restored.txt").exists(),"该备份已还原。")
    return hist,info

def verify_restore_runtime(info,changes):
    before={item["rel"]:item["before"] for item in info["files"] if item["root"]=="app"}
    if not changes_runtime(before):
        return
    wanted={rel:new for key,rel,old,new in changes if key=="app"}
    try:
        expected=info.get("prior_runtime")
        check(expected and prior_runtime(wanted)==expected,"原运行组件已变化")
    except (KeyError,TypeError,AttributeError,ValueError,OSError,RuntimeError) as exc:
        raise RuntimeError("原运行目录已缺失、损坏或改变，已停止还原。请保留当前版本与 history 备份。") from exc

def restore(roots,inv,token,*,ask=True):
    hist,info=check_restore_target(roots,token)
    changes=[]
    for item in info["files"]:
        key,rel=item["root"],item["rel"]
        if key.startswith("bind-"):
            name=key[5:]
            path=binding_targets(roots).get(name)
            check(path is not None and key in roots and path.parent==roots[key] and path.name==rel,
                  "绑定目标变化，停止还原")
            cur=binding_bytes(name,path)
            if sha(cur)==item["before"]:continue
            if name in CLIENTS:
                data=get(hist/(key+".json"))
                check(data is not None and sha(data)==item.get("plan_sha256") and cur is not None,
                      "客户端命令备份无效")
                before=helper("client_bindings").revert_client(name,cur,decode_record(data),APP)
                changes.append((key,rel,cur,before))
                continue
        else:
            if key=="global":
                valid=rel in GLOBAL_FILES
            elif key in ("agents","codex") and item["after"] is None and item["before"] is not None:
                valid=duplicate_rel(rel,inv)
            else:
                valid=allowed(key,rel,inv)
            check(key in roots and valid,"备份路径无效")
            cur=get(roots[key]/rel)
        if sha(cur)==item["before"]:continue
        check(sha(cur)==item["after"],"安装后文件有变化，已停止还原 "+str(roots[key]/rel))
        before=None if item["before"] is None else get(hist/"original"/key/rel)
        check(sha(before)==item["before"],"原文件备份损坏 "+rel)
        if key.startswith("bind-"):
            links=helper("shortcut_bindings")
            check(links.plan_shortcut(key[5:],cur,APP)[1].startswith("CURRENT ") and
                  links.plan_shortcut(key[5:],before,APP)[1].startswith(("CREATED ","UPDATED ")),
                  "快捷方式已变化或不是本产品入口")
        changes.append((key,rel,cur,before))
    verify_restore_runtime(info,changes)
    if ask:
        if input(f"确认撤销 {token} 对 {len(changes)} 个文件的更改？输入 YES 并回车继续。 ").strip()!="YES":
            print("已取消。")
            return
        verify_restore_runtime(info,changes)
    def receipt():
        verify_restore_runtime(info,[])
        swap(hist/"restored.txt",b"Restored\n")
    commit(roots,changes,validate=receipt)
    print("已还原。项目和备份保留在原位置。重新打开 Codex 以加载当前技能。")


GLOBAL_FILES = ("AGENTS.override.md", "AGENTS.md")
BEGIN = "<!-- cad-operations:begin -->"
END = "<!-- cad-operations:end -->"
RULE = ("当用户要求 CAD 工程制图、按 PDF 或 PPTX 样图转绘、减速器装配图、"
        "DXF/DWG 修改或验收时，优先使用 $cad-operations，先阅读当前技能指引。"
        "尊重用户指定的其他工具和项目要求。一般图片创作不触发此规则。")


def global_change(root):
    # Only edit this installer's marked paragraph in the active user guide.
    for rel in GLOBAL_FILES:
        raw = get(root/rel)
        data = raw or b""
        check(len(data) <= 2**20 and b"\0" not in data, "请先核对全局指引格式 "+rel)
        text = data.decode("utf-8-sig")
        if text.strip() or rel == "AGENTS.md":
            break
    nl = "\r\n" if "\r\n" in text else "\n"
    block = nl.join((BEGIN, RULE, END))
    if BEGIN in text or END in text:
        check(text.count(BEGIN)==text.count(END)==1 and text.index(BEGIN)<text.index(END),
              "CAD 全局指引标记不完整，未覆盖个人配置。")
        left, body = text.split(BEGIN)
        middle, right = body.split(END)
        check(middle.strip() in ("", RULE),
              "CAD 指引段内有自定义内容，请先核对。")
        text = left+block+right
    else:
        text += (nl+nl if text else "")+block+nl
    new = (b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b"")+text.encode("utf8")
    check(len(new) <= 32768, "全局指引过长，请先整理后再修复。")
    return [] if new == raw else [("global", rel, raw, new)]


def duplicate_rel(rel, entries):
    if not isinstance(rel,str) or not re.fullmatch(r"[\w .()\-]{1,120}/SKILL\.md",rel):
        return False
    name=rel.split("/")[0]
    return (name == name.strip(" .") and not (Path(name).is_reserved()) and
            name.casefold() not in {n.casefold() for n in entries if "/" not in n})


def duplicate_changes(key, root, manifest, legacy, notes):
    entries=manifest["entries"]
    names={name for name,value in entries.items() if value=="directory" and "/" not in name}
    changes=[]
    for folder in sorted(root.iterdir()):
        rel=folder.name+"/SKILL.md"
        if not duplicate_rel(rel,entries):
            continue
        try:
            if not folder.is_dir() or folder.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            entry=safe(folder/"SKILL.md")
            if not entry.is_file() or entry.stat().st_size > 2**20:
                continue
            data=get(entry)
            match=re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)",data.decode("utf-8-sig"),re.S)
            name=re.search(r"(?m)^name:[ \t]*['\"]?([\w-]+)['\"]?[ \t]*\r?$",match[1]) if match else None
            if not name or name[1] not in names:
                continue
            canonical=name[1]+"/SKILL.md"
            trusted=sha(data)==entries.get(canonical) or sha(data) in legacy.get(canonical,())
            metadata=get(folder/"skill-version.json")
            if metadata is not None:
                info=decode_record(metadata)
                if not isinstance(info,dict) or info.get("name")!=name[1]:
                    trusted=False
                elif release(info.get("version")) > release(manifest["version"]):
                    trusted=False
                elif info.get("source_repository","").rstrip("/").removesuffix(".git").casefold()==(
                        "https://github.com/xiaoguai23/cad-operations-skill"):
                    # Published installers ship a known template. A leftover
                    # version file alone does not identify an edited copy.
                    if "entry_sha256" in info:
                        trusted=trusted and info["entry_sha256"]==sha(data)
                    elif not (info.get("distribution") or info.get("bundle_id")):
                        # Legacy repository checkouts without installer metadata.
                        trusted=True
            if not trusted:
                notes.append("未确认来源或版本较新，保留 "+str(folder))
                continue
            # Remove only the discovery entry after make_backup verified its bytes.
            changes.append((key,rel,data,None))
            print("RETIRE",key,rel,flush=True)
        except (OSError,RuntimeError,ValueError,AttributeError,TypeError) as exc:
            notes.append("跳过无法核对的入口 "+str(folder))
            print("SKIP",key,rel,type(exc).__name__,flush=True)
    return changes

def main():
    check(ID_PATTERN.fullmatch(ID) and BUNDLE.parent.name=="v","运行目录无效。")
    manifest=load(BUNDLE/"skills.json")
    check(manifest.get("bundle_id")==f"CAD-Skill-{manifest['version']}-Win64" and
          set(ROUTES).issubset(manifest["entries"]), "整合包标识或关键指引不完整。")
    if sys.argv[1:]==["--runtime-info"]:
        return runtime_info(manifest)
    check(APP.name=="CAD-Skill","安装目录无效。")
    if sys.argv[1:]!=["--info"]:
        validate_write_profile()
    roots=get_roots()
    if sys.argv[1:]==["--info"]:
        return bundle_info(roots,manifest)
    targets=binding_targets(roots)
    all_roots={**roots,**{"bind-"+name:path.parent for name,path in targets.items()}}
    legacy=load(BUNDLE/"legacy.json")
    as_dir(APP)
    with ExitStack() as stack:
        stack.enter_context(locked(APP/".cad-install.lock"))
        repair=sys.argv[1:]==["--repair"]
        if len(sys.argv)==1 or repair:
            previous_install(manifest)
            show(68,"正在检查绘图环境并回读 DWG")
            pending=probe(manifest["version"])
        elif len(sys.argv)!=3 or sys.argv[1]!="--restore":
            raise SystemExit(2)
        else:
            check_restore_target(all_roots,sys.argv[2])
        for key,r in roots.items():
            if key not in ("app","global"):
                as_dir(r)
                stack.enter_context(locked(r/".cad-operations-sync.lock"))
        if len(sys.argv)==3:
            return restore(all_roots,manifest["entries"],sys.argv[2])
        show(84,"正在比对 10 个技能和本地修改")
        changes=[]
        conflicts=[]
        for key,r in roots.items():
            if key!="app":
                changes+=changes_for_skills(key,r,manifest,legacy,conflicts)
        notes=[]
        if repair:
            show(87,"正在核对重复技能和 Codex 全局指引")
            duplicates=[]
            for key,r in roots.items():
                if key!="app":
                    duplicates+=duplicate_changes(key,r,manifest,legacy,notes)
            all_roots["global"]=roots["codex"].parent
            changes+=global_change(all_roots["global"])
            changes+=duplicates
            print("REPAIR",len(duplicates),"duplicate entries; global guide checked",flush=True)
        programs=program_changes(manifest,conflicts)
        status=path_resolution()
        print("PATH_STATUS",status["cad_skill_status"],",".join(status["conflicts"]),flush=True)
        delivery={k:delivery_route(r) for k,r in roots.items() if k!="app"}
        for key,route in delivery.items():
            if route!="absent":print("REVIEW",key,"cad-delivery-copy",route,flush=True)
        reports,bindings=binding_plan(targets)
        for name,message in reports.items():
            print("BINDING",name,message,flush=True)
        # Keep the version switch last. A client/shortcut conflict cannot
        # leave a partially updated app after a failed transaction.
        changes += [c for c in programs if c[1] not in (STATE,"active.txt")]
        changes += bindings
        changes += [c for c in programs if c[1] in (STATE,"active.txt")]
        as_dir(APP/"workspace")
        def verify():
            show(97,"正在实测私有 Python 和启动入口")
            verify_launchers(manifest)
            final,_=binding_plan(targets,inspect_only=True)
            for key,rel,old,new in bindings:
                check(final[key[5:]].startswith("CURRENT ") or
                      (key[5:] in CLIENTS and final[key[5:]].startswith("REVIEW ") and
                       get(targets[key[5:]])==new),"安装后入口核对失败 "+key)
        if changes:
            show(89,"正在备份已有文件")
            hist=make_backup(all_roots,changes,conflicts)
            print("HISTORY",hist.name,len(changes),flush=True)
            show(94,"正在更新技能和启动入口")
            try:
                commit(all_roots,changes,validate=verify)
            except IncompleteRollback:
                raise
            except Exception:
                # Nothing from this attempt remains active. Keep the original file backups
                # but do not offer a redundant rollback of this failed attempt.
                io_path(hist/"restore.cmd").unlink(missing_ok=True)
                swap(hist/"cancelled.txt",b"All writes rolled back\n")
                print("ROLLED_BACK",flush=True)
                raise
        else:verify()
        show(99,"已核对安装文件")
        if status["conflicts"]:
            notes.append("发现同名命令，请使用安装目录中的 CAD Shell.exe。")
        if any(r!="absent" for r in delivery.values()):
            notes.append("发现独立的 cad-delivery-copy 指引，已保留。请核对其启动路径，避免回退旧版。")
        if any(msg.startswith("REVIEW ") or "待核对" in msg for msg in reports.values()):
            notes.append("部分自定义入口已保留，请查看日志 BINDING。")
        key_guides=[label for rel,label in guides(manifest["entries"]).items() if any(path==rel for _,path in conflicts)]
        if key_guides:
            labels="、".join(key_guides[:3])+("等" if len(key_guides)>3 else "")
            notes.append("保留了自定义指引（"+labels+"）。请按日志 MERGE 合并新版，再重新打开 Codex。")
        elif conflicts:
            notes.append(f"保留了 {len(conflicts)} 处个人修改，详情见日志。")
        if any(rel.startswith("cad-operations/scripts/") for _,rel in conflicts):
            notes.append("自定义脚本未自动启用，使用方法见安装目录的使用说明。")
        if pending:notes.append("部分字体需复核，详情见日志。")
        print("RESULT "+"".join(notes),flush=True)

if __name__=="__main__":
    try:main()
    except Exception as exc:
        if sys.argv[1:]==["--runtime-info"]:
            print('{"status":"error","error":"RUNTIME_VERIFICATION_FAILED"}')
            print("私有运行目录核验失败，请核对所选安装包。",file=sys.stderr)
            sys.exit(1)
        print("ERROR "+str(exc).replace("\n"," ")[:450],flush=True)
        if len(sys.argv)>1 and sys.argv[1]=="--restore":sys.exit(1)
        raise
