"""Build the source-bound, offline SOLIDWORKS 2026 test ZIP without running Setup or a desktop."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CORE = Path("runtime/cad-2d-skill/src/cad_skill_core")
VERSION = "2.18.2-rc.1"
EXE = "SW-Probe.exe"


def git(*args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", str(REPO), *args]).decode("utf-8")


def checked_revision(wanted, head, status):
    if not re.fullmatch("[a-f0-9]{40}", wanted) or wanted != head or status:
        raise ValueError("Build the exact requested 40-character PR commit from a clean checkout")
    return head


def revision(wanted):
    if wanted is None:
        return "working-tree"
    return checked_revision(wanted, git("rev-parse", "HEAD").strip(),
                            git("status", "--porcelain=v1", "--untracked-files=all"))


def build_tools():
    spec = importlib.util.spec_from_file_location("windows_build", HERE / "build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def stage_python(b, cache, runtime, commit):
    # Same locked embedded interpreter and wheel extraction as the standard package.
    # Do not invoke dependencies(): the probe needs no DWG programs, SDK or installer.
    py = runtime / "py"
    pkgs = py / "pkgs"
    name, url, sha = b.EXTRA[0]
    b.archive_into(b.get(cache, True, (name, url + name, sha)), py)
    b.put(py / "python312._pth", "python312.zip\r\n.\r\npkgs\r\n")
    for pin in b.read("dependencies.lock.json"):
        wheel = b.get(cache, True, (pin["file"], pin["url"], pin["sha256"]))
        b.archive_into(wheel, pkgs, wheel=True)
    files = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", CORE.as_posix())
    for rel in sorted(filter(None, files.split("\0"))):
        src = REPO / rel
        if src.suffix != ".py":
            continue
        dest = pkgs / "cad_skill_core" / src.relative_to(REPO / CORE)
        if src.resolve(strict=True) != src or dest.name == "_sw_bundle.py" or dest.exists():
            raise ValueError("Unexpected source path: " + rel)
        data = src.read_bytes()
        compile(data, rel, "exec", dont_inherit=True)
        if b.contains_build_path(data, (REPO, runtime, Path.home(), Path(sys.prefix))):
            raise ValueError("Private build path in " + rel)
        b.put(dest, data)
    b.put(runtime / "LICENSE.txt", (REPO / "LICENSE").read_bytes())
    b.put(runtime / "dependencies.lock.json", (HERE / "dependencies.lock.json").read_bytes())
    b.put(runtime / "sw_probe.py", (HERE / "sw_probe.py").read_bytes())
    source_version = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    inputs = [HERE / name for name in ("SwBridge.cs", "SwProbeLauncher.cs", "build.py", "build_sw_probe.py",
                                       "sw_probe.py", "dependencies.lock.json", "app.manifest")]
    inputs += [REPO / CORE / "modeling3d" / name for name in ("sw_delivery.py", "sw_features.py")]
    sources = {}
    for path in inputs:
        rel = path.relative_to(REPO).as_posix()
        local = path.read_bytes().replace(b"\r\n", b"\n")
        source = local if commit == "working-tree" else subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(REPO), "cat-file", "blob", commit + ":" + rel])
        if source.replace(b"\r\n", b"\n") != local:
            raise ValueError("Source differs from the PR commit: " + rel)
        sources[rel] = hashlib.sha256(source).hexdigest()
    b.put(runtime / "probe.json", b.json_text({
        "candidate": VERSION, "commit": commit, "source_version": source_version,
        "private_python": name, "private_python_sha256": sha,
        "inputs": sources, "input_format": "Git blob SHA-256" if commit != "working-tree" else "working tree LF SHA-256",
        "checkout_bytes_sha256": {path.relative_to(REPO).as_posix(): b.digest(path) for path in inputs},
    }))


def compile_probe(b, work, runtime, commit):
    stamp = work / "ProbeBuild.cs"
    b.put(stamp, """using System.Reflection;
[assembly: AssemblyVersion("2.18.2.0")]
[assembly: AssemblyFileVersion("2.18.2.0")]
[assembly: AssemblyInformationalVersion("%s+%s")]
internal static class ProbeBuild {
    internal const string Version="%s", Commit="%s";
    internal static readonly bool Release=%s;
}
""" % (VERSION, commit, VERSION, commit, str(commit != "working-tree").lower()))
    opts = ("/warnaserror+", "/win32manifest:" + str(HERE / "app.manifest"))
    bridge = runtime / "sw-bridge.exe"
    b.compile_csharp(bridge, [HERE / "SwBridge.cs", stamp], "/r:Microsoft.CSharp.dll",
                     "/r:System.Web.Extensions.dll", *opts)
    b.put(runtime / "py/pkgs/cad_skill_core/modeling3d/_sw_bundle.py",
          'BRIDGE_SHA256 = "' + b.digest(bridge) + '"\n')
    index = work / "index.txt"
    b.put(index, "".join(b.digest(p) + " " + p.relative_to(runtime).as_posix() + "\n"
                         for p in sorted(runtime.rglob("*")) if p.is_file()))
    b.compile_csharp(runtime.parent / EXE, [HERE / "SwProbeLauncher.cs", stamp],
                     "/resource:" + str(index) + ",index", *opts)


def verify_offline(b, work, runtime):
    b.check_bridge_contract(runtime, work)
    root = runtime.parent
    cmd = [str(root / EXE), "--self-check"]
    poisoned = dict(os.environ, PYTHONHOME="invalid", PYTHONPATH="invalid", VIRTUAL_ENV="invalid",
                    CONDA_PREFIX="invalid", __PYVENV_LAUNCHER__="invalid", PATH="invalid")
    subprocess.run(cmd, cwd=work, check=True, env=poisoned, timeout=240)
    (feedback,) = (root / "runs").glob("*/feedback.json")
    data = json.loads(feedback.read_text("utf-8"))
    if data["status"] != "self_check_passed" or data["stage"] != "offline":
        raise RuntimeError("Self-check did not complete")
    # Test the exact compiled launcher and its resource index before archiving.
    script = runtime / "sw_probe.py"
    original = script.read_bytes()
    try:
        script.write_bytes(original + b"\n# integrity test\n")
        failed = subprocess.run(cmd, cwd=work, timeout=240, capture_output=True)
        (result,) = set((root / "runs").glob("*/feedback.json")) - {feedback}
        if not failed.returncode or json.loads(result.read_text("utf-8"))["stage"] != "integrity":
            raise RuntimeError("Launcher did not reject a modified payload")
    finally:
        script.write_bytes(original)
    print("PASS portable self-check, Python isolation and integrity rejection (no CAD)", flush=True)


def archive(b, root, out, commit):
    name = f"CAD-Skill-{VERSION}-SW-Probe-Win64-{commit[:12]}"
    out.mkdir(parents=True, exist_ok=True)
    dest = out / (name + ".zip")
    sums = out / "SHA256SUMS.txt"
    if sums.exists() or dest.exists():
        raise FileExistsError("Use a new output directory")
    # Never collect runs, reports, test objects or the developer's build directory.
    package = {root / f: b.digest(root / f) for f in (EXE, "使用说明.txt")}
    index = (root.parent / "index.txt").read_text("utf-8").splitlines()
    pinned = {root / "runtime" / line[65:]: line[:64] for line in index}
    if set(pinned) != {p for p in (root / "runtime").rglob("*") if p.is_file()}:
        raise ValueError("Runtime file set changed after verification")
    package.update(pinned)
    draft = dest.with_suffix(".partial")
    with ZipFile(draft, "x", compression=ZIP_DEFLATED, compresslevel=6) as bundle:
        for f in package:
            if f.resolve(strict=True) != f:
                raise ValueError("Unexpected redirection")
            bundle.write(f, "SW2026/" + f.relative_to(root).as_posix())
    with ZipFile(draft) as bundle:
        if len(bundle.namelist()) != len(package):
            raise ValueError("Unexpected ZIP entries")
        for f, expected in package.items():
            with bundle.open("SW2026/" + f.relative_to(root).as_posix()) as data:
                if hashlib.file_digest(data, "sha256").hexdigest() != expected:
                    raise ValueError("Archive verification failed")
    revision(commit)
    draft.rename(dest)
    row = b.digest(dest) + "  " + dest.name
    with sums.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(row + "\n")
    print(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="Read-only Windows bundle download cache")
    parser.add_argument("--work", type=Path, required=True, help="New build directory outside the checkout")
    parser.add_argument("--out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--commit", help="Full clean PR commit, required for ZIP output")
    mode.add_argument("--check-only", action="store_true", help="Working tree, self-check only, no ZIP or live mode")
    args = parser.parse_args()
    if bool(args.commit is not None) != bool(args.out):
        parser.error("Use --commit with --out or --check-only with no --out")
    if sys.platform != "win32":
        parser.error("The test tool is built on Windows x64")
    commit = revision(args.commit)
    work, cache = args.work.resolve(), args.cache.resolve(strict=True)
    out = args.out.resolve() if args.out else None
    if any(p.is_relative_to(cache) or p.is_relative_to(REPO) for p in (work, out) if p):
        parser.error("Keep output and working files outside the checkout and the download cache")
    if out and (out.is_relative_to(work) or work.is_relative_to(out)):
        parser.error("Use separate working and output directories")
    work.mkdir(parents=True, exist_ok=False)
    tmp = work / "tmp"
    tmp.mkdir()
    for key in ("TMP", "TEMP", "TMPDIR", "MPLCONFIGDIR", "XDG_CACHE_HOME"):
        os.environ[key] = str(tmp)
    b = build_tools()
    root = work / "portable"
    runtime = root / "runtime"
    stage_python(b, cache, runtime, commit)
    compile_probe(b, work, runtime, commit)
    b.put(root / "使用说明.txt", "\ufeff" + f"""CAD Skill {VERSION} · SOLIDWORKS 2026 法兰实测工具
源码提交  {commit}
这是未签名的独立测试工具。核对发布页 SHA-256 后完整解压到可写的本地短路径，例如 D:\\SW。
请避开网络盘、同步目录、联接、符号链接及带分号的路径。内部文件清单由启动器校验。
无需安装、管理员权限或联网。请保留 runtime 目录及全部文件。
仅离线自检可在此目录的 PowerShell 中运行 .\\SW-Probe.exe --self-check。自检不会连接 CAD。
实测前请保存已有工作，手动打开 SOLIDWORKS 2026 经典桌面版，优先使用没有其他文档的会话和空白零件模板。
若检测到隐藏文档，程序会停止以避免误关文档。请检查已有工作并在空白会话中重试。
双击 SW-Probe.exe 并阅读提示，在确认框选择“是”后才连接当前会话。测试期间请勿操作软件。
程序新建法兰，在暂存副本上试改厚度、试改孔径并恢复，再重开核对最终文件。
如需临时关闭创建尺寸时的输入提示，桥接程序将记录并恢复该选项。请勿强制结束进程。
每次结果写入 runs 下独立目录。仅 verified 表示原生实测通过。取消、失败或离线自检均不代表实测通过。
反馈时只提供 feedback.json。请保留本地工作树、计划、详细报告和零件，不会自动发送任何资料。
私有 Python 的授权见 runtime\\py\\LICENSE.txt，各依赖授权见 runtime\\py\\pkgs 中的 dist-info 目录。
""")
    verify_offline(b, work, runtime)
    if out:
        revision(commit)
        archive(b, root, out, commit)


if __name__ == "__main__":
    main()
