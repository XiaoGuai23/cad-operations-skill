"""Duplicate identity checks must see raw DXF tags before ezdxf merges records."""
from io import TextIOWrapper

import ezdxf
import pytest
from ezdxf.lldxf import tagger
from ezdxf.lldxf.const import DXFStructureError

from cad_skill_core.cad_drivers.roundtrip import _duplicate_handle_issue


def _sample(tmp_path, body, *, newline=b"\r\n", prefix=b"", tail=b""):
    path = tmp_path / "handles.dxf"
    # Cross the small-file cutoff and include values that resemble real group codes.
    pairs = [(0, "SECTION"), (2, "ENTITIES"), (9, "$HANDSEED"), (5, "ABC")]
    for i in range(5000):
        pairs.extend([(0, "LINE"), (5, f"{65536+i:X}"), (1, ("  5", "105", "  0", "331")[i % 4])])
    lines = []
    for code, value in [*pairs, *body, (0, "ENDSEC"), (0, "EOF")]:
        lines.extend((f"{code:3}" if isinstance(code, int) else code, value))
    path.write_bytes(prefix + newline.join(s.encode("utf8") for s in lines) + newline + tail)
    return path


def _duplicate(path, handle, record):
    issue = _duplicate_handle_issue(path)
    assert issue is not None and issue.code == "DXF_DUPLICATE_HANDLE" and issue.severity == "error"
    assert issue.details == {"handle": handle, "record": record}
    assert issue.message == f"Repeated DXF handle {handle} on {record} in {path.name}"


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_real_duplicate_over_original_records_and_tags_beyond_eof(tmp_path, newline):
    tail = b"  0\nCIRCLE\n  5\n10000\ninvalid\n"
    path = _sample(tmp_path, [(0, "CIRCLE"), (5, "ABC")], newline=newline, tail=tail)
    assert _duplicate_handle_issue(path) is None
    path = _sample(tmp_path, [(0, "CIRCLE"), (5, "10000")], newline=newline, tail=tail)
    _duplicate(path, "10000", "CIRCLE")


@pytest.mark.parametrize("code,value,prefix", [
    ("  5", "1000a", b""), ("  5", " 001000A  ", b""), ("  5", "1000A", b"\xef\xbb\xbf"),
    ("005", "1000A", b""), ("+05", "1000A", b""), ("\t5 ", "1000A", b""),
    (" 5 ", "1000A", b""), ("５", "1000A", b""), ("5", "1000A", b""),
])
def test_noncanonical_handle_representation(tmp_path, code, value, prefix):
    path = _sample(tmp_path, [(0, " point "), (code, value)], prefix=prefix)
    _duplicate(path, "1000A", "POINT")


@pytest.mark.parametrize("body", [
    [(0, "DIMSTYLE"), (105, "CC"), (5, "10000")],
    [(0, "SORTENTSTABLE"), (5, "CC"), (331, "10000"), (5, "10000")],
    [(0, "XRECORD"), (5, "CC"), (5, "10000")],
    [(0, "POINT"), (105, "10000")],
    [(0, "SECTION"), (5, "10000")],
])
def test_nonidentity_collisions_are_not_errors(tmp_path, body):
    assert _duplicate_handle_issue(_sample(tmp_path, body)) is None
    _duplicate(_sample(tmp_path, [*body, (0, "CIRCLE"), (5, "10000")]), "10000", "CIRCLE")


@pytest.mark.parametrize("name,code", [
    ("DIMSTYLE", 105), ("XRECORD", 5), ("SORTENTSTABLE", 5), ("LINE", 5),
])
def test_special_record_header_is_checked_and_first_issue_wins(tmp_path, name, code):
    path = _sample(tmp_path, [(0, name), (code, "10000"), (0, "CIRCLE"), (5, "10001"), ("bad", "x")])
    _duplicate(path, "10000", name)


@pytest.mark.parametrize("code", ["   ", "x00", " 5x", "1 5", "-0x", ""])
def test_invalid_group_code_keeps_parser_error(tmp_path, code):
    with pytest.raises(DXFStructureError, match="Invalid group code"):
        _duplicate_handle_issue(_sample(tmp_path, [(code, "10000")]))


def test_mixed_newlines_and_unusual_blank_handle(tmp_path):
    path = _sample(tmp_path, [(0, "LINE"), (5, "  "), (0, "POINT"), (5, "000")])
    path.write_bytes(path.read_bytes().replace(b"POINT\r\n", b"POINT\r", 1))
    _duplicate(path, "0", "POINT")


def test_padded_dimstyle_and_four_digit_extended_data(tmp_path):
    path = _sample(tmp_path, [(0, "LINE"), (5, "BEEF"), (1001, "APP"), (1005, "10000"),
                               (0, "DIMSTYLE"), ("0105", "BEEF")])
    _duplicate(path, "BEEF", "DIMSTYLE")


def test_binary_duplicate_identity(tmp_path):
    path = tmp_path / "binary.dxf"
    doc = ezdxf.new("R2018")
    first, second = [doc.modelspace().add_line((x, 0), (x, 12)) for x in (1, 2)]
    doc.saveas(path, fmt="bin")
    assert _duplicate_handle_issue(path) is None
    raw = path.read_bytes()

    def marker(entity):
        return b"\x00\x00LINE\x00\x05\x00" + entity.dxf.handle.encode("ascii") + b"\x00"

    assert raw.count(marker(second)) == 1
    path.write_bytes(raw.replace(marker(second), marker(first)))
    _duplicate(path, first.dxf.handle, "LINE")


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_clean_canonical_stream_without_constructing_every_dxf_tag(tmp_path, monkeypatch, newline):
    path = _sample(tmp_path, [(0, "DIMSTYLE"), (105, "7A")], newline=newline)

    def slow_loader(stream: TextIOWrapper):
        pytest.fail("Canonical unique handles should not need a full tag decode")

    monkeypatch.setattr(tagger, "ascii_tags_loader", slow_loader)
    assert _duplicate_handle_issue(path) is None
