"""Isolated LibreDWG 0.15 Win64 layer writer for private conversion candidates.

Use the library's typed API, never offsets into DWG files or C structs. One
document per child keeps the native allocator and global state out of Studio.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys


# Members of the same archive pinned by native_ops._LIBREDWG_WIN64_SHA256.
_BUNDLE = {
    "dwg2dxf.exe": "0d6dcd09bbc2c9639fcece144f0f50e017c95d0b188aab54f410a3a73d6ba8c6",
    "dwgread.exe": "b12d0468e75759a544718dcfc0b7e07cb02020e113d28969f76e351f61380436",
    "dxf2dwg.exe": "403f419825abc8bc58fe7f84628456903b4d2c62bd0791af5b434eea69f62306",
    "libiconv-2.dll": "ff31fa811f9c07cc7fdaa68c9e8bca3a7b4fdf6e0a079a58175ea58ba139c7ae",
    "libpcre2-16-0.dll": "3e8dbd40f92e96ae24f7386bd129fb055865da8f55f2fb03eb7744315976942f",
    "libpcre2-8-0.dll": "a499fb8a7eff453d6e4f0842576bc5171d40a1505d8f7f13fff6cee51b738a62",
    "libredwg-0.dll": "2d88ce61663c0d3a88a5a9c05a068171c3e19c88a8b3fa5c9107c327a1d19dc9"
}
_PLOT_BIT = 16


def supported(writer: Path) -> bool:
    if (sys.platform != "win32" or sys.maxsize < 2**32 or getattr(sys, "frozen", False)
            or writer.name.lower() != "dxf2dwg.exe"):
        return False
    try:
        home = writer.parent.resolve(strict=True)
        for name, expected in _BUNDLE.items():
            file = home / name
            if file.is_symlink() or not file.is_file() or file.resolve() != file:
                return False
            with file.open("rb") as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != expected:
                    return False
    except OSError:
        return False
    return True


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
    _write(writer.parent, hidden)
    if expected != _content(writer.parent, "output.dwg", hidden, original=False):
        raise ValueError("DWG objects changed beyond the requested plot flags")


if __name__ == "__main__":
    _main()
