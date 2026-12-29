"""Locate converters for standalone Windows clients, without importing a second Python.

Installation metadata only selects a directory. It never authorizes an executable.
LibreDWG and ACadSharp are checked against hashes in THIS client on every use.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple

# Reproducible Win64 worker built by scripts/windows_bundle/build_converter.py.
# Never import the generated _sharp_bundle.py from a discovered installation.
SHARP_FILES = {
    "cad-convert.exe": "e369f6429e97fd3315cd1ed08d6798517ed40cb6f88c882a607f2772443aa9e3",
    "System.Buffers.dll": "2d78d770c9cb997199154ae8c018b9f1d1efbc86729f7264dde6dbad2a12cac3",
    "System.Memory.dll": "d5e8e4866f9cfa66f7765660f84b210198893e55335487afe5ebda342c0e913d",
    "System.Numerics.Vectors.dll": "20c2fa81b8c70d651099d762954f285fd4f942e63b2d7217c145dab8d4b2f4c9",
    "System.Runtime.CompilerServices.Unsafe.dll": "08cbd7278b66f1e68425a82d4b97181a4130d93e3dd91831407aba7212ccdacf",
}


class _Selection(NamedTuple):
    runtime: Path | None = None
    needs_repair: bool = False


def _ordinary(path: Path, *, directory: bool = False) -> None:
    meta = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if not check(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Unexpected installation member")


def _read(path: Path, limit: int) -> str:
    _ordinary(path)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Oversized installation record")
    return data.decode("utf-8-sig")


def _select(home: Path | None) -> _Selection:
    """Only the current committed runtime is eligible. Never search v/ or PATH."""
    if home is None:
        return _Selection()
    marker = home / "active.txt"
    record = home / ".cad-skill-state.json"
    try:
        try:
            for parent in reversed(home.parents):
                if parent != Path(parent.anchor):
                    _ordinary(parent, directory=True)
            _ordinary(home, directory=True)
        except FileNotFoundError:
            return _Selection()
        if home.resolve(strict=True) != home:
            raise ValueError("Redirected installation")
        if not os.path.lexists(marker) and not os.path.lexists(record):
            if (home / "cad-skill.exe").exists() or (home / "v").exists():
                raise ValueError("Missing version records")
            return _Selection()
        active = _read(marker, 64).strip()
        if not re.fullmatch(r"r[0-9a-f]{12}", active):
            raise ValueError("Bad active version")
        state = json.loads(_read(record, 65536))
        if not isinstance(state, dict) or state.get("product") != "CAD-Skill.Windows.v2":
            raise ValueError("Unknown installation")
        version = state.get("version")
        if (not isinstance(version, str) or not re.fullmatch(r"2\.\d{1,4}\.\d{1,4}", version)
                or tuple(map(int, version.split("."))) < (2, 17, 6)):
            raise ValueError("Unsupported converter layout")
        bundle_id = f"CAD-Skill-{version}-Win64"
        if state.get("active") != active or state.get("bundle_id") != bundle_id:
            raise ValueError("Inconsistent installation")
        runtime = home / "v" / active
        _ordinary(runtime.parent, directory=True)
        _ordinary(runtime, directory=True)
        manifest = json.loads(_read(runtime / "skills.json", 1024 * 1024))
        if (not isinstance(manifest, dict) or manifest.get("schema") != 1
                or manifest.get("version") != version or manifest.get("bundle_id") != bundle_id):
            raise ValueError("Uncommitted installation")
        return _Selection(runtime)
    except (OSError, ValueError, RuntimeError):
        # An incomplete upgrade is not permission to install or run a PATH tool.
        return _Selection(needs_repair=True)


def _default_home() -> Path | None:
    if (sys.platform != "win32" or sys.maxsize < 2**32 or getattr(sys, "frozen", False)
            or os.environ.get("CAD_DISABLE_USER_TOOLS", "").strip() == "1"):
        return None
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local.is_absolute() or not re.fullmatch("[a-zA-Z]:", local.drive) or ".." in local.parts:
        return None
    # A drive letter can point at a network share. Do not reconnect one while
    # checking for offline tools or trigger an interactive removable-drive probe.
    import ctypes

    drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    drive_type.argtypes = (ctypes.c_wchar_p,)
    drive_type.restype = ctypes.c_uint
    if drive_type(local.anchor) not in (3, 6):
        return None
    return local / "CAD-Skill"


# A long-running Studio process must not mix two installations in one job.
# Losing a converter never unlocks an unrelated executable on the caller's PATH.
_SELECTED = _select(_default_home())


def installed_runtime() -> Path | None:
    return _SELECTED.runtime


def installation_needs_repair() -> bool:
    return _SELECTED.needs_repair
