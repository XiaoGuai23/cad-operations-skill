"""Bounded, local DWG routing. Never discover CAD or substitute a PATH executable for a bundle member."""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

PRIMARY = "libredwg"
ALTERNATE = "libredwg-alt"
SHARP = "acadsharp"
ENGINES = (PRIMARY, ALTERNATE, SHARP)
_SHARP_FILES = frozenset({
    "cad-convert.exe", "System.Memory.dll", "System.Buffers.dll",
    "System.Numerics.Vectors.dll", "System.Runtime.CompilerServices.Unsafe.dll",
})


def _module_bundle_root() -> Path | None:
    packages = Path(__file__).resolve().parents[2]
    if packages.name.casefold() == "pkgs" and packages.parent.name.casefold() == "py":
        return packages.parent.parent
    return None


# The runtime containing the loaded module always wins, including a portable
# copy. Standalone clients may use the installed binaries, never its Python.
_BUNDLE_ROOT = _module_bundle_root()


def bundle_root() -> Path | None:
    if _BUNDLE_ROOT is not None:
        return _BUNDLE_ROOT
    from ._installed_bundle import installed_runtime
    return installed_runtime()


def bundle_needs_repair() -> bool:
    if _BUNDLE_ROOT is not None:
        return False
    from ._installed_bundle import installation_needs_repair
    return installation_needs_repair()


def bundle_selected() -> bool:
    """A damaged installation must not silently unlock PATH or a network install."""
    return bundle_root() is not None or bundle_needs_repair()


def packaged_tool(name: str) -> Path | None:
    from ._libredwg_plot import verified_cli
    root = bundle_root()
    if root is None or name not in {"dxf2dwg", "dwg2dxf", "dwgwrite", "dwgread"}:
        return None
    path = root/"dwg"/(name+".exe")
    return path if verified_cli(path) else None


def sharp_inventory_ready(root: Path) -> bool:
    """Only prove availability for a manifest that has no DWG.

    Never use this query to choose an executable. Only the private interpreter
    can observe its own fixed, verified engine for a short sequence of queries.
    All other cases go through the normal on-disk check.
    """
    if root != bundle_root():
        return False
    if _BUNDLE_ROOT is not None and os.name == "nt" and Path(sys.executable) == root/"py/python.exe":
        try:
            from ._sharp_bundle import FILES
            if type(FILES) is not dict or FILES.keys() != _SHARP_FILES:
                return False
            from ._worker_inventory import observe
            if observe(root/"acadsharp", FILES):
                return True
        except (ImportError, OSError, AttributeError, TypeError, RuntimeError, ValueError, SyntaxError):
            pass
    return sharp_worker() is not None


def sharp_worker() -> Path | None:
    root = bundle_root()
    if root is None or os.name != "nt":
        return None
    try:
        if _BUNDLE_ROOT is None:
            from ._installed_bundle import SHARP_FILES as FILES
        else:
            from ._sharp_bundle import FILES
        directory = root/"acadsharp"
        if set(FILES) != _SHARP_FILES or {f.name for f in directory.iterdir()} != _SHARP_FILES:
            return None
        for name, digest in FILES.items():
            member = directory/name
            if member.is_symlink() or member.resolve(strict=True) != member or not member.is_file():
                return None
            with member.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    return None
        return directory/"cad-convert.exe"
    except (ImportError, OSError, ValueError, TypeError, RuntimeError, SyntaxError):
        return None


def views(*, required: str | None = None, prefer: str = PRIMARY) -> tuple[str, ...]:
    if required is not None:
        if required not in ENGINES:
            raise ValueError("Unknown offline reader")
        return (required,)
    if bundle_root() is None:
        return (PRIMARY,)
    return (prefer,) + tuple(key for key in ENGINES if key != prefer)


def attempt(engine, operation, result):
    return {"engine_id": engine, "operation": operation,
            "status": result["status"], "error_code": result.get("error_code"),
            "warnings": result.get("engine_warnings", 0),
            **({"exit_code": result["exit_code"]} if "exit_code" in result else {})}


def identified(result, engine, attempts):
    return {**result, "engine_id": engine, "engine_attempts": attempts,
            "fallback_used": used_fallback(attempts)}


def used_fallback(attempts):
    return any(a["engine_id"] in (ALTERNATE, SHARP) and a["status"] != "unavailable" for a in attempts)


def timeout_value(value):
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError("转换时限须为正数")
    return value


def check_dxf_boundary(path: Path) -> None:
    """Reject incomplete converter output before a tolerant DXF recovery can hide lost entities."""
    from ezdxf.lldxf.validator import is_dxf_file
    from .libredwg import _BINARY_DXF_SENTINEL

    with path.open("rb") as source:
        header = source.read(512)
        size = source.seek(0, os.SEEK_END)
        source.seek(max(0, size - 512))
        tail = source.read()
    if header.startswith(_BINARY_DXF_SENTINEL):
        # The EOF group code is one zero byte in R12 and two in R13+.
        complete = b"\0SECTION\0" in header and tail.endswith(b"\0EOF\0")
    else:
        lines = tail.rstrip(b" \t\r\n\x1a").splitlines()
        complete = [line.strip() for line in lines[-2:]] == [b"0", b"EOF"] and is_dxf_file(str(path))
    if not complete:
        raise ValueError("转换器输出的 DXF 缺少完整的 SECTION 或 EOF 记录")


def checked_candidate(result: dict, folder: Path, extension: str) -> tuple[Path, str]:
    """Bind success to a real, complete output of this exact attempt before leaving its scope."""
    from .native_ops import _validate_dwg_header
    from ..revision.common import sha256_file

    name = result.get(extension + "_path")
    if not isinstance(name, (Path, str)):
        raise ValueError("转换器未返回输出文件")
    path = Path(name)
    if path.parent != folder or path.suffix.casefold() != "." + extension:
        raise ValueError("转换结果不在当前独立工作目录")
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or path.resolve(strict=True) != path
            or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("转换器未生成独立文件")
    if extension == "dwg":
        _validate_dwg_header(path)
    else:
        check_dxf_boundary(path)
    return path, sha256_file(path)


def error_result(exc, message):
    timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
    if isinstance(exc, subprocess.CalledProcessError):
        number = int(exc.returncode)
        # Windows may return an unsigned NTSTATUS. POSIX uses a negative
        # number for a child terminated by a signal. Never echo its command.
        crashed = number < 0 or 0x80000000 <= number <= 0xffffffff
        return {"status":"failed", "error_code": "engine-crashed" if crashed else "conversion-failed",
                "exit_code": number,
                "message_zh": message + ("进程异常退出" if crashed else "工具返回错误") + f" ({number})"}
    return {"status": "failed", "error_code": "timeout" if timeout else "conversion-failed",
            "message_zh": message + ("超时" if timeout else "失败") + " (" + type(exc).__name__ + ")"}


def failure(attempts, failures):
    # Report a concrete conversion error ahead of later "not installed" entries.
    engine, result = next(((k,v) for k,v in reversed(failures) if v["status"] == "failed"), failures[-1])
    if bundle_needs_repair():
        result = {**result, "message_zh": "整合包的版本或启动入口不一致，请运行整合包修复后重启当前程序。"}
    elif len(attempts) > 1:
        result = dict(result)
        summary = "、".join(dict.fromkeys(a["engine_id"] for a in attempts))
        detail = ("所有包内转换路径均不可用，请重新运行整合包进行修复。" if result["status"] == "unavailable"
                  else str(result.get("message_zh", "")))
        result["message_zh"] = "离线转换未通过（" + summary + "）。" + detail
    return identified(result, engine, attempts)


def sharp_convert(src: Path, folder: Path, stem: str, *, reading: bool, timeout: float) -> dict:
    from .native_ops import _minimal_cli_tool_env, _validate_dwg_header, _validate_dxf_file, _publish_output_safe
    from ..revision.common import sha256_file
    from .libredwg import _encoder_bytes

    worker = sharp_worker()
    if worker is None:
        return {"status": "unavailable", "error_code": "engine-unavailable",
                "message_zh": "包内 ACadSharp 组件缺失或未通过校验。"}
    ext, mode = ("dxf", "read") if reading else ("dwg", "write")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix="s") as sandbox:
        stage = Path(sandbox)
        original = sha256_file(src)
        if reading:
            _validate_dwg_header(src)
            shutil.copyfile(src, stage/"input.dwg")
            if sha256_file(stage/"input.dwg") != original:
                raise ValueError("DWG changed while staging")
        else:
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != original:
                raise ValueError("DXF changed while staging")
            (stage/"input.dxf").write_bytes(_encoder_bytes(raw))
        result = subprocess.run([str(worker), mode], cwd=stage, env=_minimal_cli_tool_env(stage, worker),
                                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        signal = re.fullmatch(rb"ACadSharp " + mode.encode("ascii") + rb" ([0-9]{1,9})", result.stdout.strip())
        if signal is None or sharp_worker() != worker:
            raise ValueError("ACadSharp verification failed")
        candidate = stage/("converted."+ext)
        if not candidate.is_file() or candidate.resolve(strict=True) != candidate or candidate.is_symlink():
            raise ValueError("No private ACadSharp result")
        saved = sha256_file(candidate)
        if reading:
            from ezdxf import DXFError
            try:
                _validate_dxf_file(candidate)
            except DXFError as exc:
                raise ValueError("Invalid ACadSharp DXF") from exc
        if sha256_file(src) != original:
            raise ValueError("Source changed during conversion")
        version = _validate_dwg_header(src if reading else candidate)
        path = _publish_output_safe(candidate, folder/(stem+"."+ext), expected_sha256=saved)
    return {"status":"succeeded", ext+"_path":str(path), "driver_id":SHARP, "dwg_version":version,
            "driver_version":"3.8.67", "engine_warnings":int(signal[1])}
