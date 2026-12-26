"""The source drawing and rendered text are never evidence of the stored DWG precision."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess

import ezdxf
import pytest

from cad_skill_core.cad_drivers import _libredwg_dimdec as precision
from cad_skill_core.cad_drivers import native_ops, roundtrip, vector_pdf_delivery as plots
from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
from cad_skill_core.revision.common import sha256_file


def _drawing(tmp_path, decimals=0):
    doc = ezdxf.new("R2018", units=4)
    doc.dimstyles.add("DIM_ACTUAL", dxfattribs={"dimdec": decimals, "dimzin": 8})
    msp = doc.modelspace()
    msp.add_line((0, 0), (80, 0))
    msp.add_linear_dim(base=(40, 10), p1=(0, 0), p2=(80, 0), dimstyle="DIM_ACTUAL").render()
    source = tmp_path / "source.dxf"
    doc.saveas(source)
    return source


def _omit_271(source, raw, style_name):
    lines = iter(source.read_bytes().splitlines(keepends=True))
    active = False
    with raw.open("wb") as stream:
        for code, value in zip(lines, lines, strict=True):
            if code.strip() == b"0":
                active = False
            elif code.strip() == b"2" and value.strip() == style_name:
                active = True
            if not (active and code.strip() == b"271"):
                stream.write(code + value)


@pytest.fixture
def readback(tmp_path):
    source = _drawing(tmp_path)
    raw = tmp_path / "readback.dxf"
    _omit_271(source, raw, b"DIM_ACTUAL")
    dwg = tmp_path / "private.dwg"
    dwg.write_bytes(b"AC1032" + bytes(80))
    reader = tmp_path / "dwg2dxf.exe"
    reader.with_name("dwgread.exe").write_bytes(b"fixture")
    style = ezdxf.readfile(raw).dimstyles.get("DIM_ACTUAL")
    assert not style.dxf.hasattr("dimdec")
    handle = int(style.dxf.handle, 16)
    obj = {"object": "DIMSTYLE", "name": "DIM_ACTUAL", "handle": [0, 1, handle], "DIMDEC": 0}
    data = {"FILEHEADER": {"version": "AC1032"}, "HEADER": {"DIMDEC": 2}, "OBJECTS": [obj]}
    return source, raw, dwg, reader, data


def _interpret(readback, monkeypatch, *, trusted=True, replace=None, custom=None):
    _, raw, dwg, reader, data = readback

    def inspect(args, **kwargs):
        assert trusted and Path(args[0]) == reader.with_name("dwgread.exe")
        assert args[1:] == ["-O", "JSON", dwg.name] and kwargs["cwd"] == dwg.parent
        if replace:
            replace.write_bytes(b"changed")
        return subprocess.CompletedProcess(args, 0, stdout=custom or json.dumps(data).encode())

    monkeypatch.setattr(precision, "supported", lambda writer: trusted)
    monkeypatch.setattr(subprocess, "run", inspect)
    return precision.resolve_dimdec(
        dwg, raw, reader, dwg_sha256=sha256_file(dwg), raw_sha256=sha256_file(raw), timeout=3,
    )


def test_omission_fails_plain_equivalence_and_documented_zero_has_separate_readback(readback, monkeypatch):
    source, raw, dwg, _, _ = readback
    initial = [p.read_bytes() for p in (source, raw, dwg)]
    before = roundtrip.verify_dxf_structural_equivalence(source, raw, compare_edit_geometry=True)
    assert before.status == "failed"
    change, = roundtrip._edit_geometry_check(before)["dimension_precision"]["changes"]
    assert (change["style"], change["field"], change["before"], change["after"]) == ("DIM_ACTUAL", "DIMDEC", 0, 2)
    assert change["after_explicit"] is False
    decoded, proof = _interpret(readback, monkeypatch)
    assert [p.read_bytes() for p in (source, raw, dwg)] == initial
    assert decoded.read_bytes().replace(b"271\r\n     0\r\n", b"", 1) == initial[1]
    assert proof["raw_dxf_sha256"] == sha256(initial[1]).hexdigest()
    assert proof["dwg_sha256"] == sha256(initial[2]).hexdigest()
    assert proof["decoded_dxf_sha256"] == sha256_file(decoded)
    assert roundtrip.verify_dxf_structural_equivalence(source, decoded, compare_edit_geometry=True).status == "passed"
    # A source with matching cached labels and two decimal places must still fail.
    _drawing(source.parent, decimals=2)
    drift = roundtrip.verify_dxf_structural_equivalence(source, decoded, compare_edit_geometry=True)
    assert drift.status == "failed"
    changed, = roundtrip._edit_geometry_check(drift)["dimension_precision"]["changes"]
    assert (changed["before"], changed["after"], changed["after_explicit"]) == (2, 0, True)


@pytest.mark.parametrize("case", [
    "missing", "duplicate_name", "duplicate_handle", "duplicate_field", "case_collision", "wrong_handle",
    "wrong_name", "nonzero", "boolean", "string", "fractional", "version", "untrusted", "dwg_replaced",
    "raw_replaced", "malformed", "duplicate_271",
])
def test_missing_or_ambiguous_proof_never_decodes_a_zero(readback, monkeypatch, case):
    _, raw, dwg, _, data = readback
    obj = data["OBJECTS"][0]
    custom = None
    if case == "missing":
        del obj["DIMDEC"]
    elif case in ("duplicate_name", "case_collision", "duplicate_handle"):
        data["OBJECTS"].append({
            **obj, "name": {"duplicate_name": "DIM_ACTUAL", "case_collision": "dim_actual",
                            "duplicate_handle": "Other"}[case],
            "handle": obj["handle"] if case == "duplicate_handle" else [0, 1, 237],
        })
    elif case == "duplicate_field":
        custom = json.dumps(data).replace('"DIMDEC": 0', '"DIMDEC": 0, "DIMDEC": 0').encode()
    elif case == "wrong_handle":
        obj["handle"][2] += 1
    elif case == "wrong_name":
        obj["name"] = "OTHER"
    elif case in ("nonzero", "boolean", "string", "fractional"):
        obj["DIMDEC"] = {"nonzero": 2, "boolean": False, "string": "0", "fractional": 0.0}[case]
    elif case == "version":
        data["FILEHEADER"]["version"] = "AC1027"
    elif case == "malformed":
        custom = b"{}"
    elif case == "duplicate_271":
        _, _, pos = precision._omissions(raw)[0]
        data = raw.read_bytes()
        raw.write_bytes(data[:pos] + b"271\r\n0\r\n271\r\n2\r\n" + data[pos:])
    with pytest.raises(ValueError, match="DIMDEC"):
        _interpret(readback, monkeypatch, trusted=case != "untrusted", custom=custom,
                   replace={"dwg_replaced": dwg, "raw_replaced": raw}.get(case))
    assert not raw.with_name("readback.dimdec.dxf").exists()


def test_explicit_precision_is_never_overwritten(readback, monkeypatch):
    source, raw, _, _, _ = readback
    raw.write_bytes(_drawing(source.parent, decimals=2).read_bytes())
    assert _interpret(readback, monkeypatch, trusted=False) == (raw, None)
    assert ezdxf.readfile(raw).dimstyles.get("DIM_ACTUAL").dxf.dimdec == 2


@pytest.mark.parametrize("binary", ["dwg2dxf", "dwg2dxf.exe"])
@pytest.mark.parametrize("usage", ["unused", "other_style", "override", "inherited", "in_block", "paper"])
def test_other_readers_only_block_unresolved_precision_actually_used(readback, monkeypatch, binary, usage):
    source, raw, dwg, reader, data = readback
    doc = ezdxf.new("R2018", units=4)
    doc.dimstyles.add("EXPLICIT", dxfattribs={"dimdec": 3})
    if usage != "unused":
        space = doc.blocks.new("DETAIL") if usage == "in_block" else doc.layout() if usage == "paper" else doc.modelspace()
        d = space.add_linear_dim(
            base=(40, 10), p1=(0, 0), p2=(80, 0), dimstyle="EXPLICIT" if usage == "other_style" else "Standard",
        )
        d.render()
        if usage == "override":
            d.dimension.set_acad_dstyle({"dimdec": 0})
    doc.saveas(source)
    _omit_271(source, raw, b"Standard")
    assert not ezdxf.readfile(raw).dimstyles.get("Standard").dxf.hasattr("dimdec")
    case = source, raw, dwg, reader.with_name(binary), data
    if usage in {"inherited", "in_block", "paper"}:
        with pytest.raises(ValueError, match="Standard.*DIMDEC"):
            _interpret(case, monkeypatch, trusted=False)
    else:
        assert _interpret(case, monkeypatch, trusted=False) == (raw, None)


def test_real_precision_receipt_is_bound_to_one_export(tmp_path, monkeypatch):
    writer = native_ops._find_libredwg_cli("dxf2dwg")
    reader = native_ops._find_libredwg_cli("dwg2dxf")
    if not writer or not reader or reader.parent != writer.parent or not precision.supported(writer):
        pytest.skip("Requires the pinned Win64 LibreDWG writer and reader")
    monkeypatch.setattr(native_ops, "execute_native_cad_job", lambda *a, **kw: pytest.fail("desktop CAD"))
    monkeypatch.setattr(plots, "_LIBREDWG_ROUNDTRIP_CACHE", {})
    source = _drawing(tmp_path)
    report = plots.run_opensource_vector_delivery_verification(source, tmp_path / "delivery")
    assert report["status"] == "passed", report["checks"]
    assert not plots._LIBREDWG_ROUNDTRIP_CACHE
    def verify(receipt):
        return verify_delivery_evidence_freshness(receipt, allowed_roots=[tmp_path])

    assert verify(report)["status"] == "passed"
    checks = report["checks"]
    proof = checks["dxf_readback_equivalence"]["edit_geometry_check"]["dimension_precision"]["dwg_evidence"]
    assert proof["dwg_sha256"] == sha256_file(tmp_path / "delivery" / "source.dwg")
    raw = tmp_path / "delivery" / ".opensource-delivery-work" / "reopen" / "readback.dxf"
    assert proof["raw_dxf_sha256"] == sha256_file(raw)
    assert proof["decoded_dxf_sha256"] == sha256_file(raw.with_name("readback.dimdec.dxf"))
    for key in ("dwg_sha256", "raw_dxf_sha256", "decoded_dxf_sha256", "reader_sha256", "json_sha256",
                "fields", "missing_proof", "missing_digest", "readback_dwg", "reused", "unexpected_path"):
        altered = deepcopy(report)
        checks = altered["checks"]
        reopened = checks["dwg_reopen_audit"]
        details = checks["dxf_readback_equivalence"]["edit_geometry_check"]["dimension_precision"]
        if key == "missing_proof":
            del details["dwg_evidence"]
        elif key == "missing_digest":
            del reopened["dimdec_evidence_sha256"]
        elif key == "readback_dwg":
            reopened["readback_dwg_sha256"] = "a" * 64
        elif key == "reused":
            reopened["conversion_reused"] = True
        elif key == "fields":
            details["dwg_evidence"]["fields"][0]["dwg_value"] = False
            reopened["dimdec_evidence_sha256"] = precision.evidence_digest(details["dwg_evidence"])
        else:
            details["dwg_evidence"][key] = "a" * 64
        assert not verify(altered)["fresh"], key
