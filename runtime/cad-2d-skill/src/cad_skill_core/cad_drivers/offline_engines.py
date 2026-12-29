"""Bounded, local DWG routing. Never discover CAD or substitute a PATH executable for a bundle member."""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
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


# Pin the location of this loaded module only. Tools and dependencies must
# still be rediscovered and checked on disk for each probe and each use.
_BUNDLE_ROOT = _module_bundle_root()


def bundle_root() -> Path | None:
    return _BUNDLE_ROOT


def packaged_tool(name: str) -> Path | None:
    from ._libredwg_plot import verified_cli
    root = bundle_root()
    if root is None or name not in {"dxf2dwg", "dwg2dxf", "dwgwrite", "dwgread"}:
        return None
    path = root/"dwg"/(name+".exe")
    return path if verified_cli(path) else None


def sharp_worker() -> Path | None:
    root = bundle_root()
    if root is None or os.name != "nt":
        return None
    try:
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
    if len(attempts) > 1:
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
