"""Metadata-only inspection of a supplied Windows PATH. Never launch or import a candidate."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path, PureWindowsPath
import re
import stat

_MANAGED = ("cad-skill", "cad-cn", "python-cad")
_COMMANDS = _MANAGED + ("python", "python3", "py", "dwg2dxf", "dxf2dwg")
_APP_EXEC_LINK = 0x8000001B


@lru_cache(maxsize=1)
def _kernel():
    if os.name != "nt":
        return None
    k = ct.WinDLL("kernel32", use_last_error=True, winmode=0x800)
    k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ct.POINTER(wintypes.WIN32_FIND_DATAW)]
    k.FindFirstFileW.restype = wintypes.HANDLE
    k.FindClose.argtypes = [wintypes.HANDLE]
    return k


def _local_drive(root):
    # Only fixed local drives and RAM disks. Do not enumerate drives, reconnect
    # mapped shares or look for a missing removable volume.
    k = _kernel()
    return bool(k and k.GetDriveTypeW(root) in (3, 6))


def _metadata(path):
    """Inspect one exact component. FindFirstFileW returns the link's own tag, not its destination."""
    k = _kernel()
    data = wintypes.WIN32_FIND_DATAW()
    handle = k.FindFirstFileW(str(path), ct.byref(data))
    if handle == ct.c_void_p(-1).value:
        return "absent" if ct.get_last_error() in (2, 3) else "unknown"
    k.FindClose(handle)
    if data.cFileName.casefold() != path.name.casefold():
        return "unknown"
    if data.dwFileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "alias" if data.dwReserved0 == _APP_EXEC_LINK else "unknown"
    if data.dwFileAttributes & stat.FILE_ATTRIBUTE_OFFLINE:
        return "unknown"
    return "directory" if data.dwFileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY else "file"


def _entries(raw):
    # Never expand variables in the current process or probe a relative directory.
    start = 0
    quoted = False
    for index, char in enumerate(raw):
        if char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            yield raw[start:index]
            start = index + 1
    if raw:
        yield raw[start:]


def _directory(entry):
    entry = entry.strip()
    if len(entry) >= 2 and entry[0] == entry[-1] == '"':
        entry = entry[1:-1]
    if (not re.match(r"^[A-Za-z]:[\\/]", entry)
            or re.search(r'[<>:"|?*\x00-\x1f]|%[^%]+%', entry[2:])):
        return None
    for part in re.split(r"[\\/]+", entry[3:]):
        if (part.endswith((".", " ")) or re.fullmatch(
                r"(?i)(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", part)):
            return None
    return PureWindowsPath(entry)


def _kind(name, candidate, app, metadata):
    if metadata == "alias" or (candidate.parent.name.lower() == "windowsapps" and candidate.suffix == ".exe"):
        return "alias"
    if candidate.suffix == ".exe" and candidate.is_relative_to(app):
        rel = candidate.relative_to(app).parts
        if len(rel) == 1 and name in _MANAGED:
            return "bundle"
        if (len(rel) == 4 and rel[0].lower() == "v" and re.fullmatch(r"r[0-9a-f]{12}", rel[1].lower())
                and ((name in ("python", "python3") and rel[2].lower() == "py")
                     or (name in ("dwg2dxf", "dxf2dwg") and rel[2].lower() == "dwg"))):
            return "bundle"
    return "external"


def inspect_path(app: Path, raw_path: str, extensions: str, *, cwd: Path | None = None) -> dict:
    """Report static lookup order, not executable identity. No environment or registry lookup.

    Only matched file paths leave the function. In particular, skipped PATH entries, private
    directories, drive names and OS error messages must not be copied into diagnostics.
    """
    app = PureWindowsPath(app)
    exts = []
    ignored = 0
    for item in (extensions or ".COM;.EXE;.BAT;.CMD").lower().split(";"):
        item = item.strip()
        if not item:
            continue
        if not re.fullmatch(r"\.[a-z0-9_+-]{1,32}", item) or len(exts) >= 32:
            ignored += 1
        elif item not in exts:
            exts.append(item)
    hits = {name: [] for name in _COMMANDS}
    incomplete = set()
    earlier = set()

    def uncertain(names):
        for name in names:
            incomplete.add(name)
            if not hits[name]:
                earlier.add(name)

    if ignored or not exts:
        uncertain(_COMMANDS)
    drive_ok = {}
    ancestors = {}
    seen = set()
    skipped = 0
    blocked_files = 0
    sources = [("cwd", str(cwd))] if cwd is not None else []
    sources.extend(("path", value) for value in _entries(raw_path or ""))
    for source, entry in sources:
        folder = _directory(entry)
        if folder in seen:
            continue
        if folder is None or len(seen) >= 512:
            skipped += 1
            uncertain(_COMMANDS)
            continue
        seen.add(folder)
        if folder.anchor not in drive_ok:
            drive_ok[folder.anchor] = _local_drive(folder.anchor)
        state = "directory" if drive_ok[folder.anchor] else "unknown"
        part = PureWindowsPath(folder.anchor)
        for component in folder.parts[1:]:
            if state != "directory":
                break
            part /= component
            if part not in ancestors:
                ancestors[part] = _metadata(part)
            state = ancestors[part]
        if state != "directory":
            if state != "absent":
                skipped += 1
                uncertain(_COMMANDS)
            continue
        for name in _COMMANDS:
            for extension in exts:
                candidate = folder / (name + extension)
                entry_type = _metadata(candidate)
                if entry_type in ("file", "alias"):
                    hits[name].append({"path": str(candidate), "kind": _kind(name, candidate, app, entry_type),
                                       "source": source})
                elif entry_type == "unknown":
                    blocked_files += 1
                    uncertain([name])

    result = {}
    for name, matches in hits.items():
        first = matches[0] if matches else {}
        status = "uncertain" if name in earlier else first.get("kind", "missing")
        alias = any(match["kind"] == "alias" for match in matches)
        note = {
            "bundle": "首个命中位于整合包目录，未核对文件版本。",
            "external": "首个命中位于整合包之外或为其他类型的同名命令。",
            "alias": "可能是 Windows 应用执行别名，未解析实际程序。",
            "missing": "在已检查范围内未找到命令。",
            "uncertain": "存在未检查的候选位置，无法确定实际优先项。",
        }[status]
        if alias and status != "alias":
            note += "另有疑似 Windows 应用执行别名。"
        if len(matches) > 1:
            note += f"共找到 {len(matches)} 个同名候选，已按查找顺序列出。"
        result[name] = {
            "first": first.get("path"), "first_kind": first.get("kind"), "status": status, "matches": matches,
            "incomplete": name in incomplete, "ambiguous": name in incomplete or len(matches) > 1 or alias,
            "note": note,
        }
    # A user's ordinary Python, py launcher or standalone DWG tools are not a conflict.
    conflicts = [name for name in _MANAGED if result[name]["first_kind"] in ("external", "alias")]
    use_shell = bool(conflicts or result["cad-skill"]["status"] != "bundle")
    return {
        "commands": result,
        "conflicts": conflicts,
        "ambiguous": [name for name in _COMMANDS if result[name]["ambiguous"]],
        "cad_skill_status": result["cad-skill"]["status"],
        "use_cad_shell": use_shell,
        "advice": ("请打开开始菜单中的 CAD Skill Shell 或使用整合包启动器完整路径。"
                   if use_shell else "可继续使用整合包启动器完整路径。"),
        "scope": ("按 PATH 和 PATHEXT 静态检查本地文件，不执行程序，不代表 PowerShell 的函数、别名或实际调用结果。"
                  + ("已先检查指定工作目录。" if cwd is not None else "未检查工作目录。")
                  + ("" if extensions else "未提供 PATHEXT，按 .COM、.EXE、.BAT、.CMD 估算。")),
        "skipped": skipped,
        "skipped_files": blocked_files,
        "skipped_extensions": ignored,
    }
