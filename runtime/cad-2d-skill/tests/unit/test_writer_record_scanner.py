"""Differential checks for counting serialized DXF owners in large entity sections."""
from collections import Counter

import pytest

from cad_skill_core import writer_copy as writer


def _tags(*pairs):
    return b"".join(b"%3d\n%s\n" % (code, value) for code, value in pairs)


_HEADER = _tags((0, b"SECTION"), (2, b"HEADER"), (9, b"$LASTSAVEDBY"), (1, b"ezdxf"),
                (0, b"ENDSEC"), (0, b"SECTION"), (2, b"TABLES"), (0, b"TABLE"),
                (2, b"APPID"), (70, b"2"), (0, b"APPID"), (5, b"AA"), (2, b"EZDXF"),
                (0, b"ENDTAB"), (0, b"ENDSEC"), (0, b"SECTION"), (2, b"ENTITIES"))
_FOOTER = _tags((0, b"ENDSEC"), (0, b"SECTION"), (2, b"OBJECTS"), (0, b"DICTIONARY"),
                (5, b"BB"), (330, b"0"), (3, b"EZDXF_META"), (350, b"CC"),
                (0, b"DICTIONARY"), (5, b"CC"), (330, b"BB"), (3, b"WRITTEN_BY_EZDXF"),
                (350, b"DD"), (0, b"DICTIONARYVAR"), (5, b"DD"), (330, b"CC"),
                (1, b"stamp"), (0, b"ENDSEC"), (0, b"EOF"))
_LINE = _tags((0, b"LINE"), (5, b"1000"), (330, b"17"), (100, b"AcDbEntity"),
              (8, b"WALL"), (100, b"AcDbLine"), (10, b"1"), (20, b"2"), (30, b"0"),
              (11, b"3"), (21, b"4"), (31, b"0"))


@pytest.fixture(scope="module")
def model():
    return b"".join(_LINE.replace(b"1000", b"%X" % i, 1) for i in range(0x1000, 0x2800))


def test_reopened_shared_xdata_handle_cannot_be_detached():
    from io import StringIO
    import ezdxf

    doc = ezdxf.new("R2018")
    doc.appids.add("SITE")
    line = doc.modelspace().add_line((0, 0), (10, 10))
    doc.write(StringIO())
    handle = doc.rootdict["EZDXF_META"]["CREATED_BY_EZDXF"].dxf.handle
    alias = "00" + handle.lower()
    line.set_xdata("SITE", [(1005, alias)])
    data = StringIO()
    doc.write(data)
    reopened = ezdxf.read(StringIO(data.getvalue()))
    assert not reopened.audit().has_errors and handle in reopened.entitydb
    assert reopened.modelspace()[0].get_xdata("SITE")[0].value == alias
    with pytest.raises(ValueError, match="共享引用"):
        writer.clean_dxf_bytes(data.getvalue().encode("utf-8"))


def test_bulk_owner_and_dictionary_links_use_numeric_handle_identity():
    body = _LINE.replace(b"\n17\n", b"\n000Dd\n")
    with pytest.raises(ValueError, match="共享引用"):
        writer.clean_dxf_bytes(_HEADER + body + _FOOTER)
    linked = _FOOTER.replace(b"350\nDD\n", b"350\n00dd\n")
    assert writer.clean_dxf_bytes(_HEADER + _LINE + linked) == writer.clean_dxf_bytes(_HEADER + _LINE + _FOOTER)
    # A textual tag that looks like a hexadecimal ID is still a name.
    assert writer._one([writer._Tag(2, b"00aa", 0, 0)], 2) == b"00AA"


def _outcome(raw):
    try:
        return writer.clean_dxf_bytes(raw)
    except ValueError as exc:
        return type(exc), str(exc)


def _compare(raw, monkeypatch):
    optimized = _outcome(raw)
    with monkeypatch.context() as patch:
        patch.setattr(writer, "_scan_entity_owners", lambda *_: None)
        assert optimized == _outcome(raw)
    return optimized


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_bulk_owners_preserve_offsets_and_all_reference_counts(model, monkeypatch, newline):
    first = _LINE.replace(b"1000", b"38AF").replace(b"\n17\n", b"\ncc\n")
    last = _LINE.replace(b"1000", b"38B0").replace(b"\n17\n", b"\naa\n")
    body = first + model + last
    raw = (_HEADER + body + _FOOTER).replace(b"\n", newline)
    scan = writer._scan_entity_owners
    owners = Counter()

    def capture(*args):
        result = scan(*args)
        if result is not None:
            owners.update(result[1])
        return result

    monkeypatch.setattr(writer, "_scan_entity_owners", capture)
    cleaned, removed = _compare(raw, monkeypatch)
    assert owners == {b"17": 0x1800, b"CC": 1, b"AA": 1}
    assert removed == ("$LASTSAVEDBY", "WRITTEN_BY_EZDXF")
    assert b"EZDXF_META" in cleaned and b"APPID" in cleaned
    assert body.replace(b"\n", newline) in cleaned


@pytest.mark.parametrize("code", [*range(320, 370), *range(390, 400), 480, 481, 1005])
def test_extra_entity_references_still_reject_shared_dictionary_fields(monkeypatch, code):
    extra = _tags((code, b" dd "))
    error, message = _compare(_HEADER + _LINE + extra + _FOOTER, monkeypatch)
    assert error is ValueError and "共享引用" in message


def test_primary_owner_counts_as_a_shared_dictionary_reference(monkeypatch):
    raw = _HEADER + _LINE.replace(b"\n17\n", b"\ndD\n") + _FOOTER
    error, message = _compare(raw, monkeypatch)
    assert error is ValueError and "共享引用" in message


def test_failed_scan_does_not_count_partial_section_twice(monkeypatch):
    raw = _HEADER + _LINE + _tags((0, b"POINT"), (330, b"23")) + _FOOTER
    seen = Counter()
    list(writer._records(raw, entity_pointers=seen))
    assert not seen
    _compare(raw, monkeypatch)


@pytest.mark.parametrize("extra", [
    b"  1\n", b"x\nvalue\n", b" -1\nval\n", b"\n0\n", b"000\nSECTION\n  2\nOBJECTS\n",
    b"  0\nUNKNOWN\n  1\nENDSEC\n", b"1001\neZDxF\n1000\nliteral\n",
    b"  1\n  0\n  2\nENDSEC\n", b"  1\n\n", b"  1\n\x00\x80\n", b"0330\ndD\n",
    b"  1\nENDSEC\n  1\n330\n  1\nDD\n", b"0330\nDD\n  0\nENDSEC\n",
    b"  0\nENDSEC\n  0\nSECTION\n  2\nENTITIES\n" + _LINE,
    b"  0\nENDSEC\n  0\nSECTION\n  2\nOBJECTS\n  0\nDICTIONARY\n  5\nBB\n",
])
def test_unsupported_or_malformed_entity_groups_match_stream_result(monkeypatch, extra):
    _compare(_HEADER + _LINE + extra + _FOOTER, monkeypatch)


def test_valid_xdata_keeps_application_registration(model, monkeypatch):
    raw = _HEADER + model + _tags((1001, b"eZdXf"), (1000, b"ordinary data")) + _FOOTER
    cleaned, removed = _compare(raw, monkeypatch)
    assert "APPID:EZDXF" not in removed
    assert b"ordinary data" in cleaned
