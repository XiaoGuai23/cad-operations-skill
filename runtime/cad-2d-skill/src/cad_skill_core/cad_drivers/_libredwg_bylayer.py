"""Win64 LibreDWG 0.15 private AC1032 writer for explicitly requested ByLayer colors.

Run in a private directory with input.dwg. Stdin must select the header fields
and named DIMSTYLE fields explicitly. Only verified bytes become output.dwg.
The pinned archive checks and JSON storage normalization follow _libredwg_plot.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys


# The native worker runs with -I -S, so neither site-packages nor a working
# directory may be imported. Reuse the adjacent trusted, stdlib-only module.
if __package__:
    from ._libredwg_plot import _content as _read_content, _fields, supported
else:
    import runpy

    _plot = runpy.run_path(str(Path(__file__).resolve().with_name("_libredwg_plot.py")))
    _read_content, _fields, supported = (_plot[k] for k in ("_content", "_fields", "supported"))


def _content(home: Path, filename: str) -> dict:
    return _read_content(home, filename, set(), original=False)


_DIM = frozenset({"DIMCLRD", "DIMCLRE", "DIMCLRT"})
_BYLAYER = {"index": 256, "rgb": "c0000100"}


def _parse(request: object) -> tuple[list[str], dict[str, list[str]]]:
    def fields(values, allowed):
        if (not isinstance(values, list) or any(not isinstance(k, str) or k not in allowed
                                               for k in values) or len(values) != len(set(values))):
            raise ValueError("Invalid color field selection")
        return values

    if not isinstance(request, dict) or set(request) != {"header", "styles"}:
        raise ValueError("Expected header and styles")
    header = fields(request["header"], _DIM | {"CECOLOR"})
    styles = request["styles"]
    if not isinstance(styles, dict) or (not styles and not header):
        raise ValueError("Missing color field selection")
    for name, selected in styles.items():
        if not isinstance(name, str) or not name.strip() or not fields(selected, _DIM):
            raise ValueError("Invalid dimension style selection")
    return header, styles


def _expect(data: dict, header: list[str], styles: dict[str, list[str]]) -> None:
    def plan(record, fields):
        for key in fields:
            if not isinstance(record.get(key), dict):
                raise ValueError("Missing color field " + key)
            record[key] = _BYLAYER

    plan(data["HEADER"], header)
    pending = set(styles)
    for record in data["OBJECTS"]:
        if record.get("object") == "DIMSTYLE" and record["name"] in styles:
            name = record["name"]
            if name not in pending:
                raise ValueError("Duplicate dimension style " + name)
            plan(record, styles[name])
            pending.remove(name)
    if pending:
        raise ValueError(f"Missing dimension styles: {sorted(pending)}")


def _write(home: Path, header: list[str], styles: dict[str, list[str]]) -> None:
    import ctypes as ct

    dll = ct.CDLL(str(home / "libredwg-0.dll"), winmode=0x900)
    ptr, string, integer = ct.c_void_p, ct.c_char_p, ct.c_int

    # Public Dwg_Color (dwg.h) and Dwg_DYNAPI_field (dwg_api.h) for the
    # pinned 0.15 Win64 ABI. No offsets into Dwg_Data or DIMSTYLE records.
    class Color(ct.Structure):
        _fields_ = [
            ("index", ct.c_int16), ("flag", ct.c_uint16), ("raw", ct.c_uint16),
            ("rgb", ct.c_uint32), ("method", integer), ("name", ptr),
            ("book_name", ptr), ("handle", ptr), ("alpha_raw", ct.c_uint32),
            ("alpha_type", ct.c_uint8), ("alpha", ct.c_uint8),
        ]

    class Field(ct.Structure):
        _fields_ = [
            ("name", string), ("type", string), ("size", ct.c_uint16),
            ("offset", ct.c_uint16), ("flags", ct.c_uint16), ("dxf", ct.c_int16),
        ]

    def api(name, returns, *args):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, returns
        return fn

    def check(field, name):
        if (not field or field.contents.type != b"CMC" or field.contents.name != name
                or field.contents.size != ct.sizeof(Color)):
            raise ValueError(f"Unexpected LibreDWG color ABI for {name}")

    header_field = api("dwg_dynapi_header_field", ct.POINTER(Field), string)
    style_field = api("dwg_dynapi_entity_field", ct.POINTER(Field), string, string)
    set_header = api("dwg_dynapi_header_set_value", ct.c_bool, ptr, string, ptr, ct.c_bool)
    set_style = api("dwg_dynapi_entity_set_value", ct.c_bool, ptr, string, string, ptr, ct.c_bool)
    get_styles = api("dwg_getall_DIMSTYLE", ct.POINTER(ptr), ptr)
    get_name = api("dwg_dynapi_entity_utf8text", ct.c_bool, ptr, string, string,
                   ct.POINTER(string), ct.POINTER(integer), ptr)
    version = api("dwg_version_as", integer, string)(b"r2018")
    release = api("dwg_free", None, ptr)
    read = api("dwg_read_file", integer, string, ptr)
    write = api("dwg_write_file", integer, string, ptr)
    doc = api("dwg_new_Document", ptr, integer, integer, integer)(version, 0, 0)
    if not doc:
        raise ValueError("Cannot allocate the DWG candidate")
    release(doc)
    if read(b"input.dwg", doc):
        raise ValueError("Cannot read the DWG candidate")
    try:
        # 0xC0 = ByLayer. Keep ACI 256 in the low bits, otherwise the
        # pinned dwg2dxf exports the header as ACI 0 (ByBlock).
        color = Color(index=256, rgb=0xC0000100, method=0xC0)
        for key in header:
            field = key.encode("ascii")
            check(header_field(field), field)
            if not set_header(doc, field, ct.byref(color), False):
                raise ValueError("Failed to set " + key)
        remaining = set(styles)
        table = get_styles(doc) if remaining else None
        i = 0
        while table and table[i] and remaining:
            style = table[i]
            i += 1
            name, allocated = string(), integer()
            if (not get_name(style, b"DIMSTYLE", b"name", ct.byref(name), ct.byref(allocated), None)
                    or not name.value):
                raise ValueError("Invalid DIMSTYLE name")
            decoded = name.value.decode("utf8")
            if decoded in remaining:
                for key in styles[decoded]:
                    field = key.encode("ascii")
                    check(style_field(b"DIMSTYLE", field), field)
                    if not set_style(style, b"DIMSTYLE", field, ct.byref(color), False):
                        raise ValueError("Failed to set DIMSTYLE " + key)
                remaining.remove(decoded)
        if remaining or write(b"candidate.dwg", doc):
            raise ValueError("Failed to write the ByLayer candidate")
    finally:
        release(doc)


def _main() -> None:
    writer = Path(sys.argv[1]).resolve(strict=True)
    if not sys.flags.isolated or not sys.flags.no_site or not supported(writer):
        raise ValueError("Expected isolated Python and a verified LibreDWG 0.15 Win64 bundle")
    header, styles = _parse(json.load(sys.stdin, object_pairs_hook=_fields))
    src, dst, candidate = map(Path, ("input.dwg", "output.dwg", "candidate.dwg"))
    if (src.is_symlink() or not src.is_file() or any(
            p.is_symlink() or p.exists() for p in (dst, candidate))):
        raise ValueError("Expected an isolated conversion directory")
    home = writer.parent
    expected = _content(home, src.name)
    _expect(expected, header, styles)
    if not supported(writer):
        raise ValueError("LibreDWG components changed before ByLayer correction")
    _write(home, header, styles)
    if not supported(writer) or candidate.is_symlink() or _content(home, candidate.name) != expected:
        raise ValueError("DWG content changed beyond the requested ByLayer fields")
    candidate.rename(dst)


if __name__ == "__main__":
    _main()
