"""Plan current-user CAD Skill shortcuts. No writes, target activation, or link resolution."""
from __future__ import annotations

import ctypes as ct
import os
from pathlib import Path, PureWindowsPath
import re
from struct import unpack_from, error as StructError
from uuid import UUID


# Only these exact names in these three locations are eligible. In particular, do
# not scan the desktop, touch vendor links, or create new desktop shortcuts.
_NAMES = {"studio": "CAD Studio", "solidworks": "CAD SolidWorks"}
_TARGETS = {
    f"{place}_{kind}": (place, name, name)
    for place in ("desktop", "programs", "menu") for kind, name in _NAMES.items()
}
_TARGETS["menu_shell"] = ("menu", "CAD Skill Shell", "CAD Shell")

_SHELL_LINK = UUID("00021401-0000-0000-c000-000000000046").bytes_le
_COMPUTER = UUID("20d04fe0-3aea-1069-a2d8-08002b30309d").bytes_le
_PROFILE = "5e6c858f-0e22-4760-9afe-ea3317b67173"
_ROAMING_APP_DATA = "3eb685db-65f9-4cf6-a03a-e3ef65729f3d"
_LOCAL_APP_DATA = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"
_USER_ROOT = UUID("59031a47-3f72-44a7-89c5-5595fe6b30ee").bytes_le
_USER_FILES = UUID("f3ce0f7c-4901-4acc-8648-d5d44b04ef8f").bytes_le
# KnownFolderDataBlock -> (matching SpecialFolderDataBlock CSIDL, local physical folder).
# Never ask the shell to open a folder identifier supplied by a link.
_FOLDERS = {
    UUID(_PROFILE).bytes_le: (0x28, _PROFILE),
    UUID(_LOCAL_APP_DATA).bytes_le: (0x1c, _LOCAL_APP_DATA),
    _USER_FILES: (0xffffffff, _PROFILE),
}
_SYSTEM32 = 0x800  # LOAD_LIBRARY_SEARCH_SYSTEM32


def _local(path):
    """Reject UNC, device paths and nonlocal drives before touching any user files."""
    if (not re.fullmatch(r"[A-Za-z]:", path.drive) or not path.is_absolute() or ".." in path.parts
            or re.search(r"%[^%]+%|:", str(path)[2:])):
        return False
    return ct.WinDLL("kernel32", winmode=_SYSTEM32).GetDriveTypeW(path.anchor) in (2, 3, 6)


def _known(guid):
    # KF_FLAG_DONT_VERIFY avoids probing or creating the destination directory.
    shell = ct.WinDLL("shell32", winmode=_SYSTEM32)
    ole = ct.WinDLL("ole32", winmode=_SYSTEM32)
    result = ct.c_wchar_p()
    try:
        if shell.SHGetKnownFolderPath(UUID(guid).bytes_le, 0x4000, None, ct.byref(result)) == 0 and result.value:
            path = Path(result.value)
            if _local(path):
                return path
    finally:
        if result:
            ole.CoTaskMemFree(result)
    return None


def shortcut_targets(home: Path, roaming: Path, *, sandbox: bool) -> dict[str, Path]:
    """Honor redirected local known folders. Test installs never consult the real profile."""
    if sandbox:
        desktop = home / "Desktop"
        programs = roaming / "Microsoft/Windows/Start Menu/Programs"
    elif os.name == "nt":
        # A process using a different profile must not modify the signed-in user's shortcuts.
        if home != _known(_PROFILE):
            return {}
        desktop = _known("b4bfcc3a-db2c-424c-b029-7fe99a87c641")
        programs = None
        if roaming == _known(_ROAMING_APP_DATA):
            programs = _known("a77f5d77-2e2b-44c3-a6a2-aba601054a51")
    else:
        return {}
    locations = {"desktop": desktop, "programs": programs, "menu": programs / "CAD Skill" if programs else None}
    return {key: locations[place] / (label + ".lnk")
            for key, (place, label, _) in _TARGETS.items() if locations[place] is not None}


def _require(ok):
    if not ok:
        raise ValueError("unsupported shortcut")


def _local_id_list(data):
    """Recognize filesystem items under This PC or the current user's physical profile.

    Never pass an existing link to the shell. For deleted targets LinkInfo is
    often absent, so use the Unicode long names in Windows file entry items.
    """
    user_root = None
    if data[:20] == b"\x14\x00\x1f\x50" + _COMPUTER:
        size, kind = unpack_from("<HB", data, 20)
        _require(kind == 0x2f and size >= 7 and re.fullmatch(rb"[A-Za-z]:\\\0", data[23:27]))
        path = PureWindowsPath(data[23:26].decode("ascii"))
        pos = 20 + size
    else:
        # Existing files beneath the profile can start at UsersFiles rather than This PC.
        _require(data[2:20] == b"\x1f\x49" + _USER_ROOT)
        pos = user_root = unpack_from("<H", data)[0]
        _require(pos == 20 or (pos == 58 and unpack_from("<HHI", data, 20) == (38, 1, 0xbeef0026)
                               and data[56:58] == b"\x14\x00"))
        profile = _known(_PROFILE)
        _require(profile is not None)
        path = PureWindowsPath(profile)
    prefixes = {}
    while pos < len(data) - 2:
        size, kind = unpack_from("<HB", data, pos)
        item = data[pos:pos + size]
        _require(len(item) == size and size >= 18)
        prefixes[pos] = path
        if pos == user_root:
            _require(kind == 0x74 and item[6:10] == b"CFSF" and item[12] in (0x31, 0x35))
            kind = item[12]
        pos += size
        _require(kind in ((0x32, 0x36) if pos == len(data) - 2 else (0x31, 0x35)))
        ext = unpack_from("<H", item, size - 2)[0]
        length, version, signature = unpack_from("<HHI", item, ext)
        _require(ext >= 14 and length + ext == size and version == 9 and signature == 0xbeef0004)
        offset = unpack_from("<H", item, ext + 16)[0]
        _require(18 <= offset < length - 2)
        name, sep, _ = item[ext + offset:-2].decode("utf-16-le").partition("\0")
        _require(sep and name and not name.endswith((" ", "."))
                 and not re.search(r'[\\/:*?"<>|\x00-\x1f]|%[^%]+%', name))
        path /= name
    _require(data[pos:] == b"\0\0" and len(prefixes) >= 2)
    return path, prefixes, user_root


def _self_icon(block, target):
    """Only an icon on the executable itself can use a profile-relative companion record."""
    ansi = block[8:268].partition(b"\0")[0]
    wide, separator, _ = block[268:].decode("utf-16-le").partition("\0")
    _require(separator and ansi == wide.encode("mbcs", "replace"))
    # Construct the only permitted relative spelling. Never expand arbitrary variables.
    for variable, guid in (("%USERPROFILE%", _PROFILE), ("%LOCALAPPDATA%", _LOCAL_APP_DATA)):
        if wide.casefold().startswith(variable.casefold() + "\\"):
            root = _known(guid)
            _require(root is not None and target.is_relative_to(root))
            return wide.casefold() == (variable + "\\" + str(target.relative_to(root))).casefold()
    return False


def _read(data):
    """Conservative subset of MS-SHLLINK. Unrecognized/custom data stays byte-for-byte intact."""
    _require(76 <= len(data) <= 262144 and data[:20] == b"L\0\0\0" + _SHELL_LINK)
    flags = unpack_from("<I", data, 20)[0]
    # Require a Unicode link with a file ID list. Reject target expansion, elevation and hotkeys.
    _require(flags & 0x81 == 0x81 and not flags & ~0x40ff and unpack_from("<IIH", data, 56) == (0, 1, 0))
    length = unpack_from("<H", data, 76)[0]
    pos = 78 + length
    _require(pos + 4 <= len(data))
    target, prefixes, user_root = _local_id_list(data[78:pos])
    _require(user_root is None or flags & 2)  # Require the physical path for virtual UsersFiles links.
    if flags & 2:
        size, header, mode, _, base, network, suffix = unpack_from("<7I", data, pos)
        _require(header in (28, 36) and mode == 1 and not network and header <= base < suffix < size)
        info = data[pos:pos + size]
        _require(len(info) == size and info[suffix] == 0)
        if header == 36:
            start, end = unpack_from("<II", info, 28)
            _require(header <= start < end <= size - 2 and info[end:end+2] == b"\0\0")
            path = info[start:end].decode("utf-16-le").partition("\0")[0]
        else:
            path = info[base:suffix].partition(b"\0")[0].decode("mbcs")
        _require(PureWindowsPath(path) == target)
        pos += size
    values = {}
    for bit in (4, 8, 16, 32, 64):
        if flags & bit:
            size = unpack_from("<H", data, pos)[0] * 2
            pos += 2
            values[bit] = data[pos:pos + size].decode("utf-16-le")
            _require("\0" not in values[bit])
            pos += size
    if values.get(8):
        relative = PureWindowsPath(values[8])
        _require(not relative.anchor and relative.name.casefold() == target.name.casefold())
    # Keep links with custom shell extensions, alternate targets or other payloads untouched.
    special = known = None
    icon = False
    while pos < len(data) - 4:
        size, signature = unpack_from("<II", data, pos)
        _require(8 <= size <= len(data) - pos - 4)
        if signature == 0xa0000005:
            _require(size == 16 and special is None)
            special = unpack_from("<II", data, pos + 8)
        elif signature == 0xa000000b:
            _require(size == 28 and known is None)
            known = unpack_from("<16sI", data, pos + 8)
        elif signature == 0xa0000007:
            _require(not icon and size == 788 and flags & 0x4000
                     and values.get(64) and PureWindowsPath(values[64]) == target)
            _require(_self_icon(data[pos:pos + size], target))
            icon = True
        else:
            _require(signature in (0xa0000003, 0xa0000009))
        pos += size
    _require(data[pos:] == b"\0\0\0\0" and icon == bool(flags & 0x4000))
    if special or known or user_root:
        # Both records must identify the very same child item and match its
        # physical prefix. No relative fallback to a different profile or host.
        _require(known and special and known[0] in _FOLDERS)
        guid, offset = known
        csidl, folder = _FOLDERS[guid]
        _require(special == (csidl, offset) and offset in prefixes)
        _require((guid == _USER_FILES and offset == user_root)
                 or (guid != _USER_FILES and user_root is None))
        _require(prefixes[offset] == _known(folder))
    return target, values


def _create(target, description="", arguments="", icon=False):
    """Have Windows create a fresh IShellLinkW as bytes, without a temporary relative path."""
    ole = ct.WinDLL("ole32", winmode=_SYSTEM32)
    ptr = ct.c_void_p
    shell, persist, stream = ptr(), ptr(), ptr()

    def invoke(obj, slot, types=(), args=()):
        vtable = ct.cast(obj, ct.POINTER(ct.POINTER(ptr))).contents
        method = ct.WINFUNCTYPE(ct.c_long, ptr, *types)(vtable[slot])
        _require(method(obj, *args) >= 0)

    # A caller may already have initialized a different COM apartment.
    hr = ole.CoInitializeEx(None, 2)
    _require(hr >= 0 or hr == -2147417850)  # RPC_E_CHANGED_MODE
    try:
        iid = UUID("000214f9-0000-0000-c000-000000000046").bytes_le  # IShellLinkW
        _require(ole.CoCreateInstance(_SHELL_LINK, None, 1, iid, ct.byref(shell)) >= 0)
        invoke(shell, 20, (ct.c_wchar_p,), (str(target),))          # SetPath
        invoke(shell, 9, (ct.c_wchar_p,), (str(target.parent),))    # SetWorkingDirectory
        if description:
            invoke(shell, 7, (ct.c_wchar_p,), (description,))        # SetDescription
        if arguments:
            invoke(shell, 11, (ct.c_wchar_p,), (arguments,))         # SetArguments
        if icon:
            invoke(shell, 17, (ct.c_wchar_p, ct.c_int), (str(target), 0))
        iid = UUID("00000109-0000-0000-c000-000000000046").bytes_le  # IPersistStream
        invoke(shell, 0, (ptr, ptr), (iid, ct.byref(persist)))
        _require(ole.CreateStreamOnHGlobal(None, True, ct.byref(stream)) >= 0)
        invoke(persist, 6, (ptr, ct.c_int), (stream, False))        # Save
        size = ct.c_ulonglong()
        seek = (ct.c_longlong, ct.c_ulong, ptr)
        invoke(stream, 5, seek, (0, 1, ct.byref(size)))              # IStream::Seek
        _require(76 <= size.value <= 262144)
        invoke(stream, 5, seek, (0, 0, None))
        output = ct.create_string_buffer(size.value)
        count = ct.c_ulong()
        invoke(stream, 3, (ptr, ct.c_ulong, ptr), (output, size.value, ct.byref(count)))
        _require(count.value == size.value)
        return output.raw
    finally:
        for obj in (stream, persist, shell):
            if obj:
                invoke(obj, 2)  # Release
        if hr >= 0:
            ole.CoUninitialize()


def plan_shortcut(key: str, original: bytes | None, app: Path) -> tuple[bytes | None, str]:
    """Return a proposed byte replacement. The installer owns all backup, commit and restore."""
    if key not in _TARGETS:
        return original, "SKIP 未管理的快捷方式"
    place, _, program = _TARGETS[key]
    if original is None and place != "menu":
        return None, "SKIP 未新建额外快捷方式"
    target = app / (program + ".exe")
    values = {}
    try:
        if os.name != "nt" or not _local(app) or app.name.casefold() != "cad-skill":
            return original, "REVIEW 安装位置不适合自动绑定"
        if len(str(target).encode("utf-16-le")) >= 2 * 260:
            return original, "REVIEW 快捷方式目标超过 Windows Shell 常规路径长度限制，保留原状"
        if original is not None:
            previous, values = _read(original)
            if len(str(previous).encode("utf-16-le")) >= 2 * 260:
                return original, "REVIEW 旧快捷方式目标超过 Windows Shell 常规路径长度限制，保留原状"
            if previous.name.casefold() != target.name.casefold() or previous.parent.name.casefold() != "cad-skill":
                return original, "REVIEW 保留其他程序的同名快捷方式"
            args = values.get(32, "")
            if args and (args != "--no-browser" or key == "menu_shell"):
                return original, "REVIEW 保留含自定义参数的快捷方式"
            if ((values.get(16) and PureWindowsPath(values[16]) != previous.parent)
                    or (values.get(64) and PureWindowsPath(values[64]) != previous)):
                return original, "REVIEW 保留自定义工作目录或图标"
            if previous == target:
                return original, "CURRENT 已绑定当前安装目录"
        data = _create(target, values.get(4, ""), values.get(32, ""), bool(values.get(64)))
        # Fail closed if the shell truncated a name or produced an unsupported link.
        path, written = _read(data)
        _require(path == target and PureWindowsPath(written[16]) == target.parent)
        _require(all(values.get(bit, "") == written.get(bit, "") for bit in (4, 32)))
        if values.get(64):
            _require(PureWindowsPath(written[64]) == target)
        return data, ("CREATED 已创建开始菜单入口" if original is None else "UPDATED 已修复旧版启动入口")
    except (OSError, ValueError, StructError, KeyError, AttributeError, ct.ArgumentError):
        return original, "REVIEW 无法安全识别或生成快捷方式，保留原状"
