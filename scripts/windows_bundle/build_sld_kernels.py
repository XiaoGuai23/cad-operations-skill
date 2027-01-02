"""Build the two optional SLD kernels offline for the embedded Windows runtime.

The release builder supplies either the pinned PyPI wheel or its complete,
unmodified ziglang directory. No package is installed, and neither the compiler
nor any build inputs are included in the runtime. Use a new scratch directory.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

SOURCES = Path(__file__).resolve().parents[2] / "runtime/cad-2d-skill/src/cad_skill_core/electrical"
KERNELS = ("_sld_ascii", "_sld_graph")
WHEEL = "ziglang-0.14.1-py3-none-win_amd64.whl"
# https://pypi.org/project/ziglang/0.14.1/#files
WHEEL_SHA256 = "e4f7e089a44d5ce34181853a90cdb8456e63c6640f5d44b844a117055326c375"
# Sorted UTF-8 paths relative to ziglang/, NUL, then binary SHA-256 of each file.
TREE_SHA256 = "6f92254906bbc98b9297859ac161b532a4109edc5ddf8bb4fbf56fbd5ff86136"
NOTICES = {
    "Zig": "LICENSE",
    "mingw-w64": "lib/libc/mingw/COPYING",
    "libcxx": "lib/libcxx/LICENSE.TXT",
    "libcxxabi": "lib/libcxxabi/LICENSE.TXT",
    "libunwind": "lib/libunwind/LICENSE.TXT",
}


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _toolchain(compiler: Path, work: Path) -> Path:
    if compiler.name == WHEEL:
        # Hash and unpack the same file handle. No pip, network or host site packages.
        with compiler.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != WHEEL_SHA256:
                raise ValueError("SLD compiler wheel digest mismatch")
            stream.seek(0)
            with ZipFile(stream) as archive:
                archive.extractall(work, members=(name for name in archive.namelist() if name.startswith("ziglang/")))
        return work / "ziglang/zig.exe"
    if compiler.name != "zig.exe" or compiler.parent.name != "ziglang":
        raise ValueError("Expected the offline " + WHEEL + " or its unpacked ziglang/zig.exe")
    tree = compiler.parent
    digest = hashlib.sha256()
    names = []
    for folder, dirs, files in os.walk(tree):
        for child in dirs + files:
            path = Path(folder) / child
            if path.is_symlink() or os.path.isjunction(path):
                raise ValueError("Links are not accepted in the compiler tree")
        names.extend((Path(folder) / f).relative_to(tree).as_posix() for f in files)
    for name in sorted(names):
        digest.update(name.encode("utf-8") + b"\0" + _digest(tree / name))
    if digest.hexdigest() != TREE_SHA256:
        raise ValueError("SLD compiler directory differs from the pinned wheel")
    return compiler


def _check_image(data: bytes) -> set[str]:
    """Require an x64 DLL with the expected CPython ABI and no extra DLLs."""
    def read(fmt: str, at: int):
        try:
            return struct.unpack_from("<" + fmt, data, at)
        except struct.error as exc:
            raise ValueError("Truncated SLD module") from exc

    def offset(rva: int, size: int) -> int:
        for _, start, length, file_pos in sections:
            if start <= rva and rva + size <= start + length:
                pos = file_pos + rva - start
                if pos + size <= len(data):
                    return pos
        raise ValueError("SLD import outside a PE section")

    if not data.startswith(b"MZ"):
        raise ValueError("Missing SLD executable header")
    pe, = read("I", 60)
    sig, arch, n, _, _, _, optional, flags = read("4sHHIIIHH", pe)
    hdr = pe + 24
    if (sig != b"PE\0\0" or arch != 0x8664 or not (flags & 0x2000) or not 1 <= n <= 96
            or optional < 240 or read("H", hdr)[0] != 0x20B or read("I", hdr + 108)[0] != 16
            or any(read("II", hdr + 112 + 13 * 8))):
        raise ValueError("Expected a Win64 extension without delay-loaded dependencies")
    sections = [read("IIII", hdr + optional + i * 40 + 8) for i in range(n)]
    rva, size = read("II", hdr + 120)
    pos = offset(rva, size)
    imports = set()
    for start in range(pos, pos + size - 19, 20):
        desc = read("IIIII", start)
        if not any(desc):
            break
        loc = offset(desc[3], 1)
        end = data.find(b"\0", loc, loc + 128)
        if end < 0:
            raise ValueError("Invalid SLD module import name")
        name = data[loc:end].decode("ascii").lower()
        if name not in {"kernel32.dll", "python312.dll"} and not re.fullmatch(
            r"api-ms-win-crt-(heap|math|private|runtime|stdio|string)-l1-1-0\.dll", name
        ):
            raise ValueError("Unexpected SLD dependency " + name)
        imports.add(name)
    else:
        raise ValueError("Unterminated SLD import directory")
    if "python312.dll" not in imports:
        raise ValueError("Missing CPython 3.12 import")
    if re.search(rb"[A-Za-z](?::[\\/]|[\x00]:[\x00][\\/][\x00])", data):
        raise ValueError("Local source path found in SLD image")
    return imports


def _environment() -> dict[str, str]:
    # Inherited compiler flags and PYVENV launchers can redirect an otherwise
    # isolated build. Keep OS settings but no interpreter or tool overrides.
    return {key: value for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP",
                               "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "OS"}}


def build_sld_kernels(compiler: Path, output: Path, work: Path) -> dict[str, str]:
    """Compile from repository sources only; return hashes for exactly the staged files."""
    output, work = Path(output).resolve(), Path(work).resolve()
    if (output.is_relative_to(work) or work.is_relative_to(output)
            or any(p.exists() and (not p.is_dir() or any(p.iterdir())) for p in (output, work))):
        raise ValueError("Use distinct, empty SLD output and build directories")
    if os.name != "nt" or sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        raise ValueError("SLD bundling requires 64-bit CPython 3.12 on Windows")
    prefix = Path(sys.base_prefix)
    include, lib = prefix / "include", prefix / "libs/python312.lib"
    if not (include / "Python.h").is_file() or not lib.is_file():
        raise ValueError("CPython 3.12 development headers and import library required")
    work.mkdir(parents=True, exist_ok=True)
    zig = _toolchain(Path(compiler).resolve(strict=True), work)
    env = dict(_environment(), ZIG_LIB_DIR=str(zig.parent / "lib"),
               ZIG_LOCAL_CACHE_DIR=str(work / "local"), ZIG_GLOBAL_CACHE_DIR=str(work / "global"),
               TEMP=str(work), TMP=str(work))
    staged = {}
    for name in KERNELS:
        source = SOURCES / (name + ".cpp")
        if source.resolve(strict=True) != source:
            raise ValueError("Expected a regular repository SLD source file")
        (work / source.name).write_bytes(source.read_bytes())
        target = name + ".pyd"
        subprocess.run([str(zig), "c++", "-target", "x86_64-windows-gnu", "-std=c++17", "-O3",
                        "-ffp-contract=off", "-shared", "-s", "-I", str(include), source.name, str(lib),
                        "-o", target], cwd=work, env=env, check=True, timeout=600)
        staged[target] = (work / target).read_bytes()
        _check_image(staged[target])
    for key, relative in NOTICES.items():
        staged["licenses/" + key + ".txt"] = (zig.parent / relative).read_bytes()
    (output / "licenses").mkdir(parents=True)
    for relative, data in staged.items():
        with (output / relative).open("xb") as dst:
            dst.write(data)
    return {name: hashlib.sha256(buf).hexdigest() for name, buf in staged.items()}


def verify_sld_kernels(python: Path) -> None:
    """Import the staged binaries and check both bindings in the interpreter that ships."""
    probe = r"""
import struct, sys
from pathlib import Path
import numpy as np
from cad_skill_core.electrical import sld, _sld_ascii, _sld_graph
root = Path(sys.executable).resolve().parent / "pkgs/cad_skill_core/electrical"
for name, module in (("_sld_ascii", _sld_ascii), ("_sld_graph", _sld_graph)):
    if Path(module.__file__).resolve() != root / (name + ".pyd"):
        raise RuntimeError("Wrong SLD kernel path")
if sld._decode_sld_lines is not _sld_ascii.parse_entities or sld._sld_graph is not _sld_graph:
    raise RuntimeError("SLD kernels not connected to audit")
record = (b"  0\nLINE\n  5\nF\n330\n17\n100\nAcDbEntity\n  8\nWIRE\n100\nAcDbLine\n"
          b" 10\n-0.5\n 20\n3\n 30\n0.0\n 11\n12\n 21\n3\n 31\n0.0\n  0\nENDSEC\n")
decoded = _sld_ascii.parse_entities(record, 0, len(record), 20, 1e6, True)
if not decoded or decoded[2] != (b"WIRE",) or struct.unpack("4d", decoded[0]) != (-.5, 3., 12., 3.):
    raise RuntimeError("SLD decoder probe failed")
boxes = np.array([[0,0,2,1], [3,0,4,0], [3,2,4,5]], dtype=float)
pairs = _sld_graph.pairs(boxes, np.arange(3, dtype=np.int32), 1.)
if pairs is None or struct.unpack("4i", pairs) != (0,0,1,2):
    raise RuntimeError("SLD graph probe failed")
print("PASS packaged SLD decoder and graph")
"""
    python = Path(python).resolve(strict=True)
    # ezdxf consults Path.home() during import. Isolate this probe from the
    # builder's settings and any previous installation.
    with TemporaryDirectory(dir=python.parent) as home:
        env = _environment()
        env.update(USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, TEMP=home, TMP=home)
        subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c", probe], cwd=python.parent,
                       env=env, check=True, timeout=120)
