"""Current-user, file-level transactional deployment and rollback for the offline bundle."""
from __future__ import annotations
from contextlib import contextmanager, ExitStack
from datetime import datetime
import hashlib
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
PROGRAMS = ("cad-skill.exe", "cad-cn.exe", "python-cad.exe", "CAD Studio.exe", "CAD SolidWorks.exe")
OWNED = {*PROGRAMS, "使用说明.txt", "mcp-example.json", "active.txt", STATE}
ID_PATTERN = re.compile(r"r[0-9a-f]{12}")
HISTORY_PATTERN = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
MISSING = None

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
    return decode_record(path.read_bytes())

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
    result=dict(ROUTES)
    for name in entries:
        if name.count("/")==1 and name.endswith("/SKILL.md"):
            result.setdefault(name,name.partition("/")[0])
    return result

def safe(path):
    """Reject symlinks, directory junctions and other reparse points before user writes."""
    check(path.is_absolute() and ".." not in path.parts, f"目录无效 {path}")
    for p in [*reversed(path.parents),path]:
        try: st=p.lstat()
        except FileNotFoundError:continue
        check(not (getattr(st,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_REPARSE_POINT),
              f"发现目录链接，已停止写入 {p}")
    return path

def as_dir(path):
    safe(path)
    path.mkdir(exist_ok=True,parents=True)
    return safe(path)

def get(path):
    safe(path)
    if not path.exists():return MISSING
    check(path.is_file(), f"文件名与已有目录相同 {path}")
    return path.read_bytes()

def swap(path,data):
    safe(path)
    if data is MISSING:
        if path.exists():path.unlink()
        return
    as_dir(path.parent)
    with tempfile.NamedTemporaryFile(mode="wb",prefix=".cad-tmp-",dir=path.parent,delete=False) as stream:
        temp=Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:temp.replace(path)
    finally:temp.unlink(missing_ok=True)

@contextmanager
def locked(path):
    safe(path)
    with path.open("a+b") as f:
        f.seek(0)
        try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError as e:raise RuntimeError("另一个安装或同步任务正在运行，请稍后重试。") from e
        try:yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

def get_roots():
    home=Path.home()
    codex=Path(os.environ.get("CODEX_HOME") or home/".codex")
    check(codex.is_absolute(), "请为 CODEX_HOME 设置绝对路径。")
    roots={"app":APP,"codex":codex/"skills"}
    agents=home/".agents"/"skills"
    if agents!=roots["codex"]:roots["agents"]=agents
    for key,root in roots.items():
        check(not any(root.is_relative_to(other) for k,other in roots.items() if k!=key),
              "各技能目录和安装目录不能相互嵌套。")
    return roots

def allowed(key,rel,entries):
    if key=="app":return rel in OWNED
    return rel==MANIFEST or (rel in entries and entries[rel]!="directory")

def show(pct,message):
    print("STEP "+str(pct)+" "+message,flush=True)

def probe(expected):
    env=dict(os.environ)
    for name in list(env):
        if name.startswith(("CAD_","PYTHON","MCP_","AUTOCAD")):env.pop(name,None)
    cache=as_dir(APP/"cache")
    win=os.environ["SystemRoot"]
    env.update(LIBREDWG_BIN_DIR=str(BUNDLE/"dwg"), XDG_CACHE_HOME=str(cache),
               MPLCONFIGDIR=str(cache/"matplotlib"), MPLBACKEND="Agg",
               XDG_CONFIG_HOME=str(cache/"cfg"), CAD_DISABLE_USER_TOOLS="1",
               PATH=os.pathsep.join([str(Path(win)/"System32"),win]))
    result=subprocess.run([sys.executable,"-I","-B","-X","utf8",str(BUNDLE/"probe.py")],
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
            check(not path.exists() or path.is_dir(),f"目标目录存在同名文件 {path}")
            continue
        new=(BUNDLE/"skills"/rel).read_bytes()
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
    launch=(BUNDLE/"launcher.exe").read_bytes()
    new={name:launch for name in PROGRAMS}
    new["使用说明.txt"]=b"\xef\xbb\xbf"+(BUNDLE/"Welcome.txt").read_text("utf-8-sig").encode("utf8")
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

def bundle_info(roots,manifest):
    """Report the private runtime and live guide differences. No subprocesses or writes."""
    import importlib.util
    from importlib.metadata import version
    state=previous_install(manifest)
    check(state.get("product")==PRODUCT and state.get("active")==ID
          and state.get("version")==manifest["version"] and state.get("bundle_id")==manifest["bundle_id"],
          "运行组件与已安装版本不一致，请使用当前版本的安装包修复。")
    core=importlib.util.find_spec("cad_skill_core")
    mesh=importlib.util.find_spec("manifold3d")
    check(core and mesh and all(Path(s.origin).resolve().is_relative_to(BUNDLE) for s in (core,mesh))
          and version("cad-operations-skill")==manifest["version"],"离线组件缺失或版本不匹配。")
    package=Path(core.origin).parent
    components={
        "cad_cn":package/"cad_cn.py",
        "dwg_to_dxf":BUNDLE/"dwg/dwg2dxf.exe",
        "dxf_to_dwg":BUNDLE/"dwg/dxf2dwg.exe",
        "feature_tree":package/"modeling3d/sw_features.py",
        "exchange_export":package/"modeling3d/sw_delivery.py",
        "studio":BUNDLE/"studio.py",
    }
    for name,path in components.items():
        check(path.is_file() and path.resolve().is_relative_to(BUNDLE),"离线组件不存在，请重新运行整合包修复。 "+name)
    routes=[]
    dirs={key:str(r) for key,r in roots.items() if key!="app"}
    for key,root in dirs.items():
        for rel,label in guides(manifest["entries"]).items():
            local=Path(root)/rel
            if sha(get(local))!=manifest["entries"][rel]:
                routes.append({"root":key,"guide":label,"file":str(local),
                               "reference":str(BUNDLE/"skills"/rel)})
    result={"bundle_id":manifest["bundle_id"],"version":manifest["version"],
            "runtime":str(BUNDLE),"python":sys.executable,"command":str(APP/"cad-skill.exe"),
            "core":core.origin,"modeling_kernel":mesh.origin,"modeling_kernel_version":version("manifold3d"),
            "offline_components":{key:str(p) for key,p in components.items()},"skill_roots":dirs,
            "guide_differences":routes,"native_desktop_checked":False}
    print(json.dumps(result,ensure_ascii=False))

def make_backup(roots,changes,conflicts):
    token=datetime.now().strftime("%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:8]
    hist=as_dir(APP/"history"/token)
    items=[]
    for key,rel,old,new in changes:
        if old is not None:
            backup=hist/"original"/key/rel
            as_dir(backup.parent)
            backup.write_bytes(old)
            check(sha(backup.read_bytes())==sha(old),"备份校验失败 "+rel)
        items.append({"root":key,"rel":rel,"before":sha(old),"after":sha(new)})
    info={"release":ID,"roots":{k:str(r) for k,r in roots.items()},"files":items,"preserved":conflicts}
    swap(hist/"records.json",encoded(info))
    cmd='@echo off\r\nsetlocal\r\ncd /d "%~dp0"\r\n' + (
        '"..\\..\\v\\'+ID+'\\py\\python.exe" -I -B -X utf8 "..\\..\\v\\'+ID+'\\install.py" --restore '+token+
        '\r\nset "_rc=%errorlevel%"\r\npause\r\nexit /b %_rc%\r\n')
    swap(hist/"restore.cmd",cmd.encode("ascii"))
    return hist

class IncompleteRollback(RuntimeError):
    pass

def commit(roots,changes):
    applied=[]
    try:
        for key,rel,old,new in changes:
            path=roots[key]/rel
            check(get(path)==old,"文件正在被其他程序修改 "+str(path))
            swap(path,new)
            applied.append((path,old,new))
        for path,old,new in applied:
            check(get(path)==new,"文件落盘核对失败 "+str(path))
    except BaseException as exc:
        failures=[]
        for path,old,new in reversed(applied):
            try:
                check(get(path)==new, "文件已变化")
                swap(path,old)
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
    check(info["roots"]=={k:str(v) for k,v in roots.items()},"当前用户目录和原安装位置不同，已停止还原。")
    check(not (hist/"restored.txt").exists(),"该备份已还原。")
    return hist,info

def restore(roots,inv,token,*,ask=True):
    hist,info=check_restore_target(roots,token)
    changes=[]
    for item in info["files"]:
        key,rel=item["root"],item["rel"]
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
        changes.append((key,rel,cur,before))
    if ask and input(f"确认撤销 {token} 对 {len(changes)} 个文件的更改？输入 YES 并回车继续。 ").strip()!="YES":
        print("已取消。")
        return
    commit(roots,changes)
    swap(hist/"restored.txt",b"Restored\n")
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
        check(len(middle.strip().splitlines()) <= 1 and len(middle) < 2048,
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
    check(ID_PATTERN.fullmatch(ID) and BUNDLE.parent.name=="v" and APP.name=="CAD-Skill","安装目录无效。")
    roots=get_roots()
    manifest=load(BUNDLE/"skills.json")
    check(manifest.get("bundle_id")==f"CAD-Skill-{manifest['version']}-Win64" and
          set(ROUTES).issubset(manifest["entries"]), "整合包标识或关键指引不完整。")
    if sys.argv[1:]==["--info"]:
        return bundle_info(roots,manifest)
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
            check_restore_target(roots,sys.argv[2])
        for key,r in roots.items():
            if key not in ("app","global"):
                as_dir(r)
                stack.enter_context(locked(r/".cad-operations-sync.lock"))
        if len(sys.argv)==3:
            return restore(roots,manifest["entries"],sys.argv[2])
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
            roots["global"]=roots["codex"].parent
            changes+=global_change(roots["global"])
            changes+=duplicates
            print("REPAIR",len(duplicates),"duplicate entries; global guide checked",flush=True)
        changes+=program_changes(manifest,conflicts)
        as_dir(APP/"workspace")
        if changes:
            show(89,"正在备份已有文件")
            hist=make_backup(roots,changes,conflicts)
            print("HISTORY",hist.name,len(changes),flush=True)
            show(94,"正在更新技能和启动入口")
            try:
                commit(roots,changes)
            except IncompleteRollback:
                raise
            except Exception:
                # Nothing from this attempt remains active. Keep the original file backups
                # but do not offer a redundant rollback of this failed attempt.
                (hist/"restore.cmd").unlink(missing_ok=True)
                swap(hist/"cancelled.txt",b"All writes rolled back\n")
                print("ROLLED_BACK",flush=True)
                raise
        show(99,"已核对安装文件")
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
        print("ERROR "+str(exc).replace("\n"," ")[:450],flush=True)
        if len(sys.argv)>1 and sys.argv[1]=="--restore":sys.exit(1)
        raise
