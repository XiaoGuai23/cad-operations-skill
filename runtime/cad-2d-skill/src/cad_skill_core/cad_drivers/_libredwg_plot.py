"""Isolated LibreDWG 0.15 Win64 layer writer for private conversion candidates.

Use the library's typed API, never offsets into DWG files or C structs. One
document per child keeps the native allocator and global state out of Studio.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar

_image = ContextVar("_libredwg_exact_comparison", default=None)
_LIBRARY = "libredwg-0.dll"


class LibraryChecks:
    """One immutable, digest-approved image for a single large-sheet job.

    Reopen and compare the entire file at each use. No timestamps, handles
    or approval decisions survive a conversion. Fall back to hashing if
    the speculative read doesn't complete or the image isn't available.
    """

    def __init__(self) -> None:
        self._approved = None

    def _prepare(self, home: Path) -> None:
        from .._file_image import FileImage

        path = home / _LIBRARY
        try:
            st = path.lstat()
            if (not stat.S_ISREG(st.st_mode) or path.resolve(strict=True) != path
                    or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not 8 * 1024**2 <= st.st_size <= 48 * 1024**2):
                return
            with path.open("rb") as src:
                data = src.read(st.st_size + 1)
            image = FileImage(path, data)
            if len(data) == st.st_size and image.digest == _BUNDLE[_LIBRARY]:
                self._approved = image
        except (OSError, MemoryError, RuntimeError, ValueError):
            pass

    @contextmanager
    def preparing(self):
        self.clear()
        home = _private_folder()
        if home is None:
            yield
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                work = pool.submit(self._prepare, home)
            except (OSError, RuntimeError):
                # No background thread: keep ordinary per-file checks.
                work = None
            yield
            if work is not None:
                work.result()

    @contextmanager
    def bind(self):
        token = _image.set(self._approved)
        try:
            yield
        finally:
            _image.reset(token)

    def clear(self) -> None:
        self._approved = None


# Members of the same archive pinned by native_ops._LIBREDWG_WIN64_SHA256.
_BUNDLE = {
    "dwg2dxf.exe": "0d6dcd09bbc2c9639fcece144f0f50e017c95d0b188aab54f410a3a73d6ba8c6",
    "dwgread.exe": "b12d0468e75759a544718dcfc0b7e07cb02020e113d28969f76e351f61380436",
    "dwgwrite.exe": "87a3e311dd22ea1f32c260a42955b48d5baff94a6c4d9854c139d7d85fcb43d7",
    "dxf2dwg.exe": "403f419825abc8bc58fe7f84628456903b4d2c62bd0791af5b434eea69f62306",
    "libiconv-2.dll": "ff31fa811f9c07cc7fdaa68c9e8bca3a7b4fdf6e0a079a58175ea58ba139c7ae",
    "libpcre2-16-0.dll": "3e8dbd40f92e96ae24f7386bd129fb055865da8f55f2fb03eb7744315976942f",
    "libpcre2-8-0.dll": "a499fb8a7eff453d6e4f0842576bc5171d40a1505d8f7f13fff6cee51b738a62",
    "libredwg-0.dll": "2d88ce61663c0d3a88a5a9c05a068171c3e19c88a8b3fa5c9107c327a1d19dc9"
}
_PLOT_BIT = 16


def _private_folder() -> Path | None:
    if __package__:
        from .offline_engines import bundle_root

        root = bundle_root()
        return root / "dwg" if root is not None else None
    # Isolated plot and ByLayer workers run with -I -S and no package imports.
    packages = Path(__file__).resolve().parents[2]
    if packages.name.casefold() == "pkgs" and packages.parent.name.casefold() == "py":
        return packages.parent.parent / "dwg"
    return None


def _verified_member(file: Path, expected: str) -> bool:
    try:
        meta = file.lstat()
        if (not stat.S_ISREG(meta.st_mode) or file.resolve(strict=True) != file
                or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        with file.open("rb") as src:
            image = _image.get()
            if image is not None and image.path == file and image.digest == expected:
                if len(image.data) != meta.st_size:
                    return False
                try:
                    return image.current_digest(src) == expected
                except MemoryError:
                    src.seek(0)
            return hashlib.file_digest(src, "sha256").hexdigest() == expected
    except (OSError, RuntimeError, ValueError):
        return False


def _verified_programs(folder: Path, names: tuple[str, ...]) -> dict[str, Path]:
    """Verify one directory and its shared DLLs once per call, without retaining results."""
    if (sys.platform != "win32" or sys.maxsize < 2**32 or getattr(sys, "frozen", False)
            or not folder.is_absolute()):
        return {}
    try:
        home = folder.resolve(strict=True)
        if home != folder:
            return {}
        private = _private_folder()
        if private is not None:
            # Do not load an unexpected DLL from the Windows application directory.
            if home != private or any(p.suffix.casefold() == ".dll" and p.name.casefold() not in _BUNDLE
                                      for p in home.iterdir()):
                return {}
    except (OSError, RuntimeError, ValueError):
        return {}
    programs = {
        name.lower(): home / name for name in names
        if name.lower().endswith(".exe") and name.lower() in _BUNDLE
        and _verified_member(home / name, _BUNDLE[name.lower()])
    }
    if programs and all(_verified_member(home / name, expected)
                        for name, expected in _BUNDLE.items() if name.endswith(".dll")):
        return programs
    return {}


def probe_private_clis() -> dict[str, Path]:
    """Live status only. No probe results are consumed by the execution checks."""
    home = _private_folder()
    if home is None:
        return {}
    return _verified_programs(home, tuple(name for name in _BUNDLE if name.endswith(".exe")))


def verified_cli(tool: Path, *, require_json: bool = False) -> bool:
    """Recheck exactly the executable and libraries this operation will load.

    An absent primary must not disable a valid alternate, or vice versa.
    Color, plot and precision operations also consume the JSON reader.
    """
    program = tool.name.lower()
    if not tool.is_absolute() or not program.endswith(".exe") or program not in _BUNDLE:
        return False
    names = (tool.name,)
    if require_json and program != "dwgread.exe":
        names += ("dwgread.exe",)
    return len(_verified_programs(tool.parent, names)) == len(names)


def supported(writer: Path) -> bool:
    return (writer.name.lower() in {"dxf2dwg.exe", "dwgwrite.exe"}
            and verified_cli(writer, require_json=True))


def _fields(items):
    # Some classes have both an object type and a second 'type' field.
    record = {}
    for key, value in items:
        if key in record:
            key = (key, len(record))
        record[key] = value
    return record


def _content(home: Path, filename: str, hidden: set[str], *, original: bool) -> dict:
    """Compare decoded object data, ignoring only storage lengths and file offsets."""
    raw = subprocess.run([str(home / "dwgread.exe"), "-O", "JSON", filename],
                         check=True, capture_output=True, timeout=60)
    data = json.loads(raw.stdout, object_pairs_hook=_fields)
    if data["FILEHEADER"]["version"] != "AC1032":
        raise ValueError("Unexpected DWG version")
    data["FILEHEADER"].pop("thumbnail_address", None)
    storage = data.get("R2004_Header", {})
    for field in ("last_section_id", "last_section_address", "secondheader_address",
                  "numsections", "section_map_id", "section_map_address", "section_info_id",
                  "section_array_size", "crc32"):
        storage.pop(field, None)
    found = set()
    for obj in data["OBJECTS"]:
        obj.pop("bitsize", None)
        obj.pop("size", None)
        if obj.get("object") == "LAYER" and obj["name"] in hidden:
            name = obj["name"]
            if name in found:
                raise ValueError("Duplicate layer")
            found.add(name)
            if original:
                obj["flag0"] &= ~_PLOT_BIT
            elif obj["flag0"] & _PLOT_BIT:
                raise ValueError("Layer still prints")
    if found != hidden:
        raise ValueError("Missing layer")
    return data


def _write(home: Path, hidden: set[str]) -> None:
    import ctypes as ct

    # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32.
    dll = ct.CDLL(str(home / "libredwg-0.dll"), winmode=0x900)
    ptr, string, integer = ct.c_void_p, ct.c_char_p, ct.c_int

    def api(name, returns, *args):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, returns
        return fn

    version = api("dwg_version_as", integer, string)(b"r2018")
    release = api("dwg_free", None, ptr)
    read = api("dwg_read_file", integer, string, ptr)
    write = api("dwg_write_file", integer, string, ptr)
    count = api("dwg_get_layer_count", ct.c_uint, ptr)
    layers = api("dwg_get_layers", ct.POINTER(ptr), ptr)
    layer_name = api("dwg_obj_layer_get_name", string, ptr, ct.POINTER(integer))
    set_field = api("dwg_dynapi_entity_set_value", ct.c_bool, ptr, string, string, ptr, ct.c_bool)
    doc = api("dwg_new_Document", ptr, integer, integer, integer)(version, 0, 0)
    if not doc:
        raise ValueError("Cannot allocate a DWG document")
    # Free the template contents. dwg_read_file initializes the Dwg_Data
    # allocation itself, whose size is determined entirely by this library.
    release(doc)
    if read(b"input.dwg", doc):
        raise ValueError("Cannot open the DWG candidate")
    try:
        table = layers(doc)
        if not table:
            raise ValueError("Missing layer table")
        remaining = set(hidden)
        for idx in range(count(doc)):
            layer = table[idx]
            error = integer()
            raw = layer_name(layer, ct.byref(error)) if layer else None
            if error.value or not raw:
                raise ValueError("Invalid layer name")
            name = raw.decode("utf-8")
            if name in remaining:
                flag = ct.c_ubyte(0)  # BITCODE_B
                if not set_field(layer, b"LAYER", b"plotflag", ct.byref(flag), False):
                    raise ValueError("Cannot set layer plotting flag")
                remaining.remove(name)
        if remaining or write(b"output.dwg", doc):
            raise ValueError("Cannot write the corrected DWG candidate")
    finally:
        release(doc)


def _main() -> None:
    writer = Path(sys.argv[1]).resolve(strict=True)
    if not supported(writer) or not sys.flags.isolated:
        raise ValueError("Unsupported LibreDWG worker")
    names = json.load(sys.stdin)
    if not isinstance(names, list) or not names or any(
        not isinstance(n, str) or not n or n.casefold() == "defpoints" for n in names
    ):
        raise ValueError("Invalid layer selection")
    hidden = set(names)
    if Path("input.dwg").is_symlink() or Path("output.dwg").is_symlink() or Path("output.dwg").exists():
        raise ValueError("Expected an isolated conversion directory")
    expected = _content(writer.parent, "input.dwg", hidden, original=True)
    if not supported(writer):
        raise ValueError("LibreDWG components changed before layer correction")
    _write(writer.parent, hidden)
    if not supported(writer) or expected != _content(writer.parent, "output.dwg", hidden, original=False):
        raise ValueError("DWG objects changed beyond the requested plot flags")


if __name__ == "__main__":
    _main()
