"""Build the Windows x64 offline installer. Only official, hash-pinned archives are used."""
from __future__ import annotations
import argparse
import ast
import concurrent.futures
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
import uuid
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

HERE = Path(__file__).resolve().parent
converter_spec = importlib.util.spec_from_file_location("build_converter",HERE/"build_converter.py")
converter = importlib.util.module_from_spec(converter_spec)
converter_spec.loader.exec_module(converter)
sld_spec = importlib.util.spec_from_file_location("build_sld_kernels", HERE/"build_sld_kernels.py")
sld = importlib.util.module_from_spec(sld_spec)
sld_spec.loader.exec_module(sld)
ZIG_PREFIX = "https://files.pythonhosted.org/packages/9d/53/b15661c6f4442c0e1ec1223c17f7a47e5cc108cb171bbdadbc675479582d/"
CSC = Path(os.environ["WINDIR"])/"Microsoft.NET/Framework64/v4.0.30319/csc.exe"
PYTHON = "python-3.12.10-embed-amd64.zip"
LIBRE = "libredwg-0.15-win64.zip"
REPO_URL = "https://github.com/XiaoGuai23/cad-operations-skill"
GNU="https://github.com/LibreDWG/libredwg/releases/download/0.15/"
MINGW="https://repo.msys2.org/mingw/sources/"
EXTRA = [
    (PYTHON,"https://www.python.org/ftp/python/3.12.10/","4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"),
    (LIBRE,GNU,"d1470a554df855d6adc6423e6e6dc564ff1ac64506d552c34816ce6b454e23da"),
    ("libredwg-0.15.tar.xz", GNU,"fa24ad4798fcb68ac3432bc6658f037a58d094bde764fa2ca32d86a25266b48d"),
    ("mingw-w64-libiconv-1.18-1.src.tar.zst",MINGW,"d40dc594479c0fba9aa492c5cbf63dd81a7cc4b91cc1d93619bb43c622d04709"),
    ("mingw-w64-pcre2-10.47-1.src.tar.zst",MINGW,"d1af57f4346ec9542f1d191c94c470340f6268bfa732718f6db1b89d75fd6502"),
]
FONT_RECORD = (
    "unifont-16.0.04.otf",
    "https://ftp.gnu.org/gnu/unifont/unifont-16.0.04/unifont-16.0.04.otf",
    "0e3981ab552231b5a2a870f2b61741903a4bf25c23ef5aeb05fdced1b3c7af4d",
)
SCRIPTS = ("cad_cn.py", "_libredwg_bylayer.py")
# Pin the executable, isolation policy, dispatch code and release manifest into
# all stable launchers. Conversion workers have their own independent checks.
BOOTSTRAP = (
    "skills.json", "install.py", "studio.py", "client_bindings.py", "shortcut_bindings.py",
    "path_diagnostics.py", "licenses/SLD/build.json",
    "py/python.exe", "py/python312.dll", "py/python312.zip", "py/python312._pth",
    "py/pkgs/cad_skill_core/__init__.py", "py/pkgs/cad_skill_core/__main__.py",
    "py/pkgs/cad_skill_core/cli.py", "py/pkgs/cad_skill_core/cad_cn.py",
)
CLI_NOTE = (
    "**Windows 整合包。** 下文的 `cad-skill`、`cad-cn` 和 Python 脚本分别用 "
    "`& (Join-Path $cadHome 'cad-skill.exe')`、`& (Join-Path $cadHome 'cad-cn.exe')` 和 "
    "`& (Join-Path $cadHome 'python-cad.exe')`，后续参数保持原样。"
)

def digest(path: Path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()

def json_text(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n"

def contains_build_path(data, private_roots):
    # Allow documented placeholders such as C:\Users\<you>, not literal local
    # profiles. Normalize JSON-escaped and Windows path separators alike.
    flat=re.sub(rb"[\\/]+",b"/",data).lower()
    if re.search(rb"[a-z]:/users/[^<%$\s/]",flat):
        return True
    return any(root.as_posix().lower().encode("utf8")+b"/" in flat for root in private_roots)

def read(name):
    return json.loads((HERE/name).read_text("utf-8-sig"))

def put(path,data):
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data,str) else data)

def get(cache, offline, record):
    filename,url,expected = record
    if Path(filename).name != filename or not url.startswith("https://"):
        raise ValueError("Invalid dependency record")
    dest=cache/filename
    if not dest.is_file():
        if offline:
            raise FileNotFoundError(dest)
        print("Downloading", filename,flush=True)
        tmp=cache/(filename+"."+uuid.uuid4().hex+".part")
        for i in range(3):
            try:
                with urllib.request.urlopen(url,timeout=150) as response, tmp.open("wb") as out:
                    if not response.url.startswith("https://"):
                        raise ValueError("Not HTTPS")
                    shutil.copyfileobj(response,out)
                break
            except OSError:
                if i==2:raise
                time.sleep(2+i)
        if digest(tmp)!=expected:
            raise ValueError("Unexpected hash for "+filename)
        tmp.replace(dest)
    if digest(dest)!=expected:
        raise ValueError("Unexpected hash for "+filename)
    return dest

def dependencies(cache,offline):
    data=read("dependencies.lock.json")
    cache.mkdir(exist_ok=True,parents=True)
    records=[(n,url+n,h) for n,url,h in EXTRA]+[(r["file"],r["url"],r["sha256"]) for r in data]
    records.append(FONT_RECORD)
    records.extend(converter.artifacts())
    records.append((sld.WHEEL, ZIG_PREFIX + sld.WHEEL, sld.WHEEL_SHA256))
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda r:get(cache,offline,r),records))
    return data

def archive_into(path,dest,*,wheel=False):
    with ZipFile(path) as z:
        for info in z.infolist():
            if info.is_dir():continue
            name=info.filename
            parts=PurePosixPath(name).parts
            if name.startswith("/") or ".." in parts or "\\" in name or ":" in name:
                raise ValueError(f"Invalid archive member {name}")
            if wheel and (parts[0].endswith(".data") or name.endswith(".pth")):
                # No editable installs, path hooks or pip script wrappers.
                if parts[0].endswith(".data") and parts[1] in ("purelib","platlib"):
                    parts=parts[2:]
                elif name.endswith(".pth") or parts[1:3]==("data","share"):
                    continue
                else:
                    raise ValueError(f"Unexpected wheel layout {name}")
            target=dest.joinpath(*parts)
            if target.exists():
                raise ValueError(f"Duplicated archive member {name}")
            put(target,z.read(info))

def clean_guide(doc):
    # Ship the public instructions unchanged in both the skills and the Web UI.
    # Reject obsolete examples instead of rewriting a user's launcher location.
    text=doc.read_text("utf-8")
    required=("mcp-example.json", "cad-skill.exe", "--doctor --json", "--bundle-info",
              "CAD Skill Shell", "mcp-stdio", "mcp-http", "--workspace", "ACadSharp")
    if any(item not in text for item in required) or re.search(
        r'(?i)C:\\+Projects\\+cad-operations-skill|(?:\$env:PYTHONPATH\s*=|"PYTHONPATH"\s*:)',text
    ):
        raise ValueError("Refresh MCP launcher instructions in "+str(doc))

def load_sync(repo):
    spec=importlib.util.spec_from_file_location("sync",repo/"scripts/sync_agent_skills.py")
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def assemble_skills(repo,payload,version):
    sync=load_sync(repo)
    dest=payload/"skills"
    names=sync._stage_skills(repo,dest)
    prefs=read("preferences.json")
    if set(prefs)!={name+"/SKILL.md" for name in names} or len(names)!=10:
        raise ValueError("Please review the skill list before packaging")
    for key,preference in prefs.items():
        file=dest/key
        doc=file.read_text("utf-8")
        head=re.search(r"^# [^\n]+\n",doc,re.M)
        if not head: raise ValueError("Missing title "+key)
        rest=doc[head.end():].lstrip()
        notes=(
            f"**运行版本核对。** 本指引随 CAD-Skill-{version}-Win64 发布。"
            "沿用本次明确选定的本地绝对安装目录 `$cadHome`。仅未指定时设 "
            "`$cadHome = Join-Path $env:LOCALAPPDATA 'CAD-Skill'`。"
            "先运行 `& (Join-Path $cadHome 'cad-skill.exe') --runtime-info`，"
            "核对 bundle_id、command、active、runtime、python、core 和 python_isolated。"
            "核验失败、版本或路径冲突时停止，提示修复所选入口，禁止回退到旧包、PATH 或外部 Python。"
            "排查技能注册及客户端绑定时用 `& (Join-Path $cadHome 'cad-skill.exe') --doctor --json` "
            "检查 launcher_integrity 和 registration。\n\n"
            "**离线 DWG 转换。** 用 `& (Join-Path $cadHome 'cad-skill.exe') setup-dwg --check-only --json` "
            "检查本次整合包。优先使用内置 LibreDWG，失败时由整合包自动尝试备用程序和 ACadSharp。"
            "有可用备用引擎时继续转换并回读校验。不要单独下载转换器或更改 PATH。"
            "全部不可用时保留原图和已有成果，提示修复整合包。未通过回读的 DWG 不得交付。\n\n"
        )
        if "**Windows 整合包" not in doc:
            notes+=CLI_NOTE+"\n\n"
        if "**本机出图偏好" not in doc and "local-drawing.md" not in doc:
            notes+=preference+"\n\n"
        put(file,doc[:head.end()]+"\n"+notes+rest)
    router=dest/"cad-operations"
    guide=(router/"SKILL.md").read_text("utf-8")
    for token in ("--bundle-info","--runtime-info","--doctor --json","$cadHome",
                  "cad-cn.exe","solidworks-mcp.md","local-drawing.md","drawing-workflow.md"):
        if token not in guide:
            raise ValueError("Missing Windows command or workflow in SKILL.md: "+token)
    bundle_id=f"CAD-Skill-{version}-Win64"
    put(router/"skill-version.json",json_text(dict(name="cad-operations",version=version,
        mcp_service_version=version,source_repository=REPO_URL,distribution="Windows x64 offline",
        bundle_id=bundle_id,entry_sha256=digest(router/"SKILL.md"))))
    clean_guide(router/"references/mcp-server-guide.md")
    for name in SCRIPTS:
        put(router/"scripts"/name,(HERE/"overlay/scripts"/name).read_bytes())
    if "cad-cn.exe" not in (router/"references/local-drawing.md").read_text("utf-8"):
        raise ValueError("Missing Windows guide in references/local-drawing.md")
    inv=sync._inventory(dest,names)
    if any("private" in k.split("/") or "__pycache__" in k.split("/") for k in inv):
        raise RuntimeError("Unexpected private material")
    put(payload/"skills.json",json_text({"entries":inv,"version":version,"schema":1,"bundle_id":bundle_id,
                                         "local_overrides":{}}))
    put(payload/"legacy.json",json_text(read("legacy.json")))
    print(f"{len(names)} skills, {len(inv)} manifest entries",flush=True)

def runtime(repo,payload,cache,wheels,project):
    version=project["version"]
    py=payload/"py"
    pkgs=py/"pkgs"
    archive_into(cache/PYTHON,py)
    put(py/"python312._pth","python312.zip\r\n.\r\npkgs\r\n")
    for entry in wheels:
        archive_into(cache/entry["file"],pkgs,wheel=True)
    src=repo/"runtime/cad-2d-skill/src/cad_skill_core"
    to=pkgs/"cad_skill_core"
    allowed={".py",".js",".css",".html",".json",".yaml",".md",".png",".gif",".dxf",".j2",".svg"}
    for f in src.rglob("*"):
        rel=f.relative_to(src)
        if any(s.startswith(".") or s=="__pycache__" for s in rel.parts) or not f.is_file():
            continue
        if f.resolve()!=f or f.suffix.lower() not in allowed:continue
        if f.suffix!=".py" and rel.parts[0]!="web_assets" and rel.as_posix()!="modeling3d/tolerance_lhs.json":
            continue
        source=f.read_bytes()
        if f.suffix==".py":
            # Compile the exact bytes being packaged without importing or writing bytecode.
            compile(source, str(rel), "exec", dont_inherit=True)
        put(to/rel,source)
    if not re.search(r"""__version__\s*=\s*["']"""+re.escape(version)+r"""["']""",(to/"__init__.py").read_text("utf-8")):
        raise ValueError("Version mismatch")
    for item in ("mechanical_trace.py", "sheet_pdf.py", "sheet_pptx.py", "scan_paths.py",
                 "inspection/engineering_style.py", "drawing_modes.py", "source_detail.py", "rendering/pdf_font_cache.py",
                 "cad_drivers/_plot_sheet.py", "modeling3d/tolerance_lhs.json",
                 "reference_review.py", "cad_cn.py", "cad_drivers/_libredwg_bylayer.py", "modeling3d/sw_features.py",
                 "modeling3d/sw_delivery.py","mcp/sw_studio.py", "geometry/gear_section.py",
                 "geometry/gear_pair.py", "inspection/gear_contours.py", "inspection/gear_review.py"):
        if not (to/item).is_file():
            raise ValueError("Missing offline feature " + item)
    clean_guide(to/"web_assets/docs_bundle/references/mcp-server-guide.md")
    for doc in ("local-drawing.md", "solidworks-mcp.md", "gear-sections.md", "mcp-server-guide.md",
                "drawing-workflow.md"):
        public=(repo/"references"/doc).read_text("utf-8")
        if (to/"web_assets/docs_bundle/references"/doc).read_text("utf-8")!=public:
            raise ValueError("Resync docs_bundle/references/"+doc+" before building")
    dist=pkgs/f"cad_operations_skill-{version}.dist-info"
    deps="\n".join("Requires-Dist: "+r for r in project["dependencies"])
    put(dist/"METADATA",f"Metadata-Version: 2.1\nName: cad-operations-skill\nVersion: {version}\n{deps}\n")
    put(dist/"LICENSE",(repo/"LICENSE").read_bytes())
    worker=ast.parse((src/"cad_drivers/_libredwg_plot.py").read_text("utf-8"))
    members=next(ast.literal_eval(stmt.value) for stmt in worker.body if isinstance(stmt,ast.Assign)
                 and getattr(stmt.targets[0],"id",None)=="_BUNDLE")
    if len(members)!=8: raise ValueError("Review the new DWG binaries before packaging")
    with ZipFile(cache/LIBRE) as z:
        for name,sha in members.items():
            if Path(name).name!=name:raise ValueError(name)
            buf=z.read(name)
            if hashlib.sha256(buf).hexdigest()!=sha:raise ValueError(name)
            put(payload/"dwg"/name,buf)
    notices=payload/"licenses"
    # Ship the unmodified OFL font within the isolated runtime, not in SYSTEM Fonts.
    font_module=ast.parse((src/"fonts/bundled_font.py").read_text("utf-8"))
    font_constants={stmt.targets[0].id:ast.literal_eval(stmt.value)
                    for stmt in font_module.body if isinstance(stmt,ast.Assign)
                    and isinstance(stmt.targets[0],ast.Name)
                    and stmt.targets[0].id in ("FONT_FILENAME","FONT_SHA256")}
    filename,url,sha=FONT_RECORD
    if font_constants["FONT_SHA256"]!=sha or digest(cache/filename)!=sha:
        raise ValueError("Private engineering font identity mismatch")
    put(to/"fonts/bundled"/font_constants["FONT_FILENAME"],(cache/filename).read_bytes())
    for name in ("LICENSE.txt","NOTICE.txt"):
        put(notices/"Unifont"/name,(HERE/"notices/Unifont"/name).read_bytes())
    for dependency in ("cryptography","cffi","pycparser"):
        version_info=next((r for r in wheels if r["name"].lower()==dependency),None)
        if version_info is None:
            raise ValueError("Missing locked offline dependency "+dependency)
        key=dependency+"-"+version_info["version"]
        source=pkgs/(key+".dist-info")/"licenses"
        license_files=[p for p in source.glob("LICENSE*") if p.is_file()]
        if not license_files:
            raise ValueError("Missing upstream notices for "+key)
        for item in license_files:
            put(notices/key/item.name,item.read_bytes())
    for f in (HERE/"notices").glob("*.txt"):
        put(notices/"LibreDWG"/f.name,f.read_bytes())
    put(notices/"LibreDWG/PCRE2-LICENCE.md",(HERE/"notices/PCRE2-LICENCE.md").read_bytes())
    for name,_,_ in EXTRA[2:]:
        put(notices/"LibreDWG"/name,(cache/name).read_bytes())
    put(notices/"CAD-Operations-MIT.txt",(repo/"LICENSE").read_bytes())
    put(notices/"dependencies.lock.json",json_text(wheels))
    put(notices/"README.txt","CAD Operations Skill "+version+"\n"+REPO_URL+
        "\nPython 3.12.10 x64  https://www.python.org/downloads/release/python-31210/\n"+
        "Python 许可条款见 py/LICENSE.txt。第三方 Python 库的许可和版权声明在 py/pkgs 下相应的 .dist-info 目录内，"+
        "原始发行文件和摘要列于 dependencies.lock.json。\n"+
        "内置 GNU Unifont 16.0.04 私有字体（SIL OFL 1.1），详见 Unifont/NOTICE.txt 和 LICENSE.txt。\n"+
        "DWG 转换组件、授权条款和对应源码详见 LibreDWG/THIRD-PARTY-LibreDWG.txt 和 ACadSharp/NOTICE.txt。\n"+
        "\n".join(f"{r['name']} {r['version']}   https://pypi.org/project/{r['name']}/{r['version']}/" for r in wheels)+"\n")
    private_roots=(repo,payload,Path.home(),Path(sys.base_prefix),Path(sys.prefix))
    for path in (to,payload/"skills"):
        for f in path.rglob("*"):
            if f.suffix.lower() in {".json",".md",".py",".yaml",".html",".js"} and f.is_file():
                if contains_build_path(f.read_bytes(),private_roots):
                    raise ValueError("Build machine path in "+str(f))

def compile_csharp(out,sources,*opts):
    args=[str(CSC),"/nologo","/optimize+","/platform:x64","/codepage:65001",
          "/r:System.dll","/r:System.Drawing.dll","/r:System.Windows.Forms.dll",
          "/out:"+str(out),*opts,*map(str,sources)]
    subprocess.run(args,check=True)

def create_icon(work):
    tmp=work/"IconMain.cs"
    put(tmp,'class IconMain { public static void Main(string[] a) { Brand.SaveIcon(a[0]); } }')
    icon=work/"CAD.ico"
    compile_csharp(work/"make-icon.exe",[tmp,HERE/"Brand.cs"])
    subprocess.run([str(work/"make-icon.exe"),str(icon)],check=True)
    return icon

def payload_zip(payload,work):
    path=work/"data.zip"
    catalog=work/"files.txt"
    size=0
    lines=[]
    with ZipFile(path,"w",compression=ZIP_DEFLATED,compresslevel=6) as z:
        for f in sorted(payload.rglob("*")):
            if not f.is_file():continue
            name=f.relative_to(payload).as_posix()
            if f.is_symlink() or any(p.startswith(".") for p in PurePosixPath(name).parts[:1]):
                raise ValueError(name)
            data=f.read_bytes()
            lines.append(hashlib.sha256(data).hexdigest()+" "+name)
            size+=len(data)
            z.writestr(name,data,compress_type=ZIP_STORED if f.suffix in (".zip",".xz",".zst",".jpg",".png",".gif") else ZIP_DEFLATED)
    put(catalog,"\n".join(lines)+"\n")
    print(f"Payload {len(lines)} files, {size:,} bytes, {path.stat().st_size:,} compressed",flush=True)
    return path,catalog,size

def check_bridge_contract(payload,work):
    """Generate the example plans with the embedded interpreter being shipped."""
    sample=work/"bridge-inputs"
    sample.mkdir()
    generate=(
        "import sys, pathlib, json\n"
        "from cad_skill_core.modeling3d.sw_features import examples, rebuild\n"
        "for name, tree in examples().items():\n"
        "    p=pathlib.Path(sys.argv[1])/(name+'.plan.json')\n"
        "    p.write_text(json.dumps(rebuild(tree).plan,ensure_ascii=False),encoding='utf-8')\n"
    )
    env=dict(os.environ,MPLCONFIGDIR=str(work/"mpl"),XDG_CACHE_HOME=str(work/"cache"))
    subprocess.run([str(payload/"py/python.exe"),"-B","-I","-X","utf8","-c",generate,str(sample)],
                   cwd=work,check=True,env=env,timeout=180)
    exercise_bridge(sample,work)

def exercise_bridge(sample,work,simulated_reports=None):
    """No active-object lookup, COM registration or CAD launch. Test binaries stay outside the payload."""
    dispatch=work/"dispatch-tests.exe"
    compile_csharp(dispatch,[HERE/"SwBridge.cs",HERE/"tests/DispatchTests.cs"],"/r:Microsoft.CSharp.dll",
                   "/r:System.Web.Extensions.dll","/warnaserror+","/main:CadSkill.Native.DispatchTests")
    subprocess.run([str(dispatch)],cwd=work,check=True,timeout=60)
    test=work/"bridge-tests.exe"
    compile_csharp(test,[HERE/"SwBridge.cs",HERE/"tests/BridgeTests.cs"],"/r:Microsoft.CSharp.dll",
                   "/r:System.Web.Extensions.dll","/warnaserror+","/main:CadSkill.Native.BridgeTests")
    args=[str(test),str(sample)]
    if simulated_reports is not None:
        args.append(str(simulated_reports))
    result=subprocess.run(args,cwd=work,capture_output=True,timeout=120)
    lines=result.stdout.decode("utf-8","replace").splitlines()
    if result.returncode or not lines or not lines[-1].startswith("OFFLINE SIMULATION ONLY"):
        raise RuntimeError("Native bridge simulation failed: "+str(lines[-16:])+" "+str(result.stderr[-500:]))
    print(lines[-1],flush=True)

def runtime_identity(payload, destination):
    rows = ['"'+digest(payload/rel)+' '+rel+'"' for rel in BOOTSTRAP]
    put(destination, "internal static class RuntimeIdentity {\n"
        "    internal static readonly string[] Files = new string[] {\n"
        "        "+",\n        ".join(rows)+"\n    };\n}\n")

def author_douyin(payload):
    # Keep the completion screen and the installed 使用说明.txt in sync.
    guide = (payload / "Welcome.txt").read_text("utf-8-sig")
    rows = [line.split() for line in guide.splitlines() if line.strip().startswith("作者抖音号")]
    if len(rows) != 1 or len(rows[0]) != 2 or not re.fullmatch(r"[0-9]{1,15}", rows[0][1]):
        raise ValueError("Expected a single numeric 作者抖音号 in Welcome.txt")
    return rows[0][1]

def finish(payload,work,version,out,validate=False):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("The Windows package requires a numeric release version")
    icon=create_icon(work)
    stamp=work/"Version.cs"
    put(stamp,'using System.Reflection;\n[assembly: AssemblyVersion("'+version+'.0")]\n'+
        '[assembly: AssemblyFileVersion("'+version+'.0")]\n'+
        '[assembly: AssemblyInformationalVersion("'+version+'")]\n')
    identity=work/"RuntimeIdentity.cs"
    runtime_identity(payload,identity)
    compile_csharp(payload/"launcher.exe",[HERE/"Launcher.cs",stamp,identity],"/r:System.Web.Extensions.dll",
                   "/win32icon:"+str(icon),"/win32manifest:"+str(HERE/"app.manifest"))
    bridge=payload/"sw-bridge.exe"
    compile_csharp(bridge,[HERE/"SwBridge.cs",stamp],"/r:Microsoft.CSharp.dll","/r:System.Web.Extensions.dll",
                   "/win32icon:"+str(icon),"/win32manifest:"+str(HERE/"app.manifest"))
    put(payload/"py/pkgs/cad_skill_core/modeling3d/_sw_bundle.py",
        'BRIDGE_SHA256 = "'+digest(bridge)+'"\n')
    if validate:
        subprocess.run([sys.executable,"-I","-B","-X","utf8","-m","unittest","discover",
                        "-s",str(HERE/"tests"),"-p","test_*.py"],check=True)
        check_bridge_contract(payload,work)
    path,catalog,size=payload_zip(payload,work)
    info=work/"BuildInfo.cs"
    put(info,'internal static class BuildInfo { public const string Version="'+version+'";'+
        'public const string Payload="'+digest(path)+'"; public const string Index="'+digest(catalog)+'";'+
        'public const long Bytes='+str(size)+'L; public const string Douyin="'+author_douyin(payload)+'"; }')
    out.mkdir(exist_ok=True,parents=True)
    name="CAD-Skill-"+version+"-Win64.exe"
    dest=out/name
    temp=work/name
    compile_csharp(temp,[HERE/"Setup.cs",HERE/"Window.cs",HERE/"Brand.cs",info,stamp],
          "/target:winexe","/r:System.IO.Compression.dll","/r:System.IO.Compression.FileSystem.dll",
          "/win32icon:"+str(icon),"/win32manifest:"+str(HERE/"app.manifest"),
          "/resource:"+str(path)+",payload","/resource:"+str(catalog)+",index")
    if validate:
        print("Checking clean install and upgrade in a disposable user directory...",flush=True)
        subprocess.run([sys.executable,"-I","-B","-X","utf8",str(HERE/"smoke.py"),str(temp)],check=True)
    draft=out/(name+"."+uuid.uuid4().hex+".tmp")
    shutil.copyfile(temp,draft)
    draft.replace(dest)
    print(dest, digest(dest),flush=True)

def install_sld_kernels(repo, payload, cache, work):
    """Only a Windows release build needs the compiler. Never use ambient binaries."""
    sources = repo/"runtime/cad-2d-skill/src/cad_skill_core/electrical"
    if any(digest(sources/(name+".cpp")) != digest(sld.SOURCES/(name+".cpp")) for name in sld.KERNELS):
        raise ValueError("Use the release builder from the same checkout as the SLD sources")
    output = work/"sld-out"
    files = sld.build_sld_kernels(cache/sld.WHEEL, output, work/"sld-build")
    notices = payload/"licenses/SLD"
    for relative, expected in files.items():
        path = Path(relative)
        if relative in {name+".pyd" for name in sld.KERNELS}:
            target = payload/"py/pkgs/cad_skill_core/electrical"/path
        elif path.parent == Path("licenses") and path.suffix == ".txt":
            target = notices/path.name
        else:
            raise ValueError("Unexpected SLD output")
        if target.exists() or digest(output/path) != expected:
            raise ValueError("SLD binary or notice mismatch")
        put(target, (output/path).read_bytes())
    put(notices/"build.json", json_text({"compiler": sld.WHEEL, "sha256": sld.WHEEL_SHA256,
                                         "sources": {name+".cpp": digest(sources/(name+".cpp")) for name in sld.KERNELS},
                                         "outputs": files}))
    sld.verify_sld_kernels(payload/"py/python.exe")

def build(args):
    repo=args.repo.resolve()
    if repo != HERE.parents[1]:
        raise ValueError("Run scripts/windows_bundle/build.py from the checkout being packaged")
    project=tomllib.loads((repo/"pyproject.toml").read_text("utf-8"))["project"]
    work=args.work.resolve()
    work.mkdir(exist_ok=True,parents=True)
    payload=work/"payload"
    payload.mkdir(exist_ok=False)
    wheels=dependencies(args.cache.resolve(),args.offline)
    assemble_skills(repo,payload,project["version"])
    runtime(repo,payload,args.cache.resolve(),wheels,project)
    install_sld_kernels(repo,payload,args.cache.resolve(),work)
    converter.build(args.cache.resolve(),work,payload)
    for name in ("probe.py","studio.py","install.py","Welcome.txt","client_bindings.py",
                 "shortcut_bindings.py","path_diagnostics.py"):
        put(payload/name,(HERE/name).read_bytes())
    if not args.stage_only:
        finish(payload,work,project["version"],args.out.resolve(),validate=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo",type=Path,default=HERE.parents[1])
    ap.add_argument("--work",type=Path,help="Keep the intermediate files in a new directory")
    ap.add_argument("--cache",type=Path)
    ap.add_argument("--out",type=Path)
    ap.add_argument("--offline",action="store_true")
    ap.add_argument("--stage-only",action="store_true")
    args=ap.parse_args()
    if args.stage_only and args.work is None:ap.error("--stage-only requires --work")
    args.out=args.out or args.repo/"dist"
    args.cache=args.cache or args.repo/"build/windows-cache"
    if args.work:
        build(args)
    else:
        with tempfile.TemporaryDirectory(prefix="cadpkg-") as tmp:
            args.work=Path(tmp)
            build(args)

if __name__=="__main__":
    main()
