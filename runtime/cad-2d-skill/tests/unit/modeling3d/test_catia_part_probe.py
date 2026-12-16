"""Synthetic CATPart records and a bounded fake stdout. No installed CAD required."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
from threading import Event

import pytest

from cad_skill_core.modeling3d import catia_part_probe as probe
from tests.unit.modeling3d.test_catia_product import _fixture


_SECRET = "private-sketch-text"
_ID = bytes(range(16))


@pytest.fixture
def part(tmp_path, monkeypatch):
    source = tmp_path / "private-source.CATPart"
    source.write_bytes(_fixture(kind=b"CATPart", names=[_SECRET],
                                extra=b"\x34\x0bCATProdCont\x9f\x3b\x10" + _ID + b"\x9f\x36\x08"))
    monkeypatch.setattr(probe.catia_input, "_cadmpeg_executable", lambda: tmp_path / "mock.exe")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected process"))
    return source


def _inspect(part):
    original = part.read_bytes()
    report = probe.inspect_catia_part(part, stage_parent=part.parent)
    assert report["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert report["status"] == "partial" and report["review_required"]
    assert report["document_id"] == _ID.hex() and report["product_name_present"]
    assert report["units"] is None and not report["solid_verified"] and not report["pmi_verified"]
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False)
    assert len(payload) < 4096 and _SECRET not in payload and part.name not in payload and str(part.parent) not in payload
    assert original == part.read_bytes() and list(part.parent.iterdir()) == [part]
    return report


def _check():
    counts = dict.fromkeys(probe._COUNTS, 1)
    counts.update(faces=6, edges=12, vertices=8, surfaces=6, curves=12)
    return {
        "decode_report": {
            "transfer": {"geometry_transferred": True},
            "losses": [{"severity": "blocking", "message": _SECRET,
                        "code": {"value": {"namespace": "catia", "code": "history.object-records-unresolved"}}}],
            "feature_label": _SECRET,
        },
        "check_report": {"entity_counts": counts, "findings": [{"severity": "warning", "message": _SECRET}]},
    }


def _reader(part, monkeypatch, check, *, bad_group=False, returncode=0, unknown=None):
    calls = []

    class FakeProcess:
        def __init__(self, cmd, **opts):
            calls.append(cmd[1])
            assert opts["shell"] is False and opts["stderr"] == subprocess.DEVNULL
            assert opts["cwd"].parent == part.parent and opts["cwd"] != part.parent
            assert (opts["cwd"] / "part.CATPart").read_bytes() == part.read_bytes()
            assert set(cmd) >= {"--limits", "service", "--no-salvage", "--max-input-bytes", "--json"}
            assert cmd[1] in {"query", "check"} and "--report" not in cmd and "-o" not in cmd
            report = {"generator": "cadmpeg 0.7.8+fixture", "command": cmd[1], "status": "ok"}
            if cmd[1] == "check":
                report.update(check)
            else:
                arena = cmd[4]
                level = {"bodies": "solid", "curves": _SECRET, "surfaces": "plane"}[arena]
                if arena == unknown:
                    level = "unknown"
                n = check["check_report"]["entity_counts"][arena]
                report.update(view="group", payload={
                    "arena": f"geometry.{arena}", "by": cmd[6], "total_records": n, "matched_records": n,
                    "groups": [{"kind": "string", "value": level, "count": n + int(bad_group)}],
                })
            self.stdout = BytesIO(json.dumps(report).encode())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stdout.close()

        def wait(self):
            return returncode

        def kill(self):
            calls.append("kill")

    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    return calls


def test_checked_only_returns_bounded_counts_without_design_text(part, monkeypatch):
    calls = _reader(part, monkeypatch, _check())
    report = _inspect(part)
    assert calls == ["check", "query", "query", "query"]
    assert report["reader_status"] == "checked" and report["conversion_status"] == "not_verified"
    assert not report["blocking_reasons"] and report["entity_counts"]["edges"] == 12
    assert report["geometry_counts"] == {"bodies": {"solid": 1}, "curves": {"unclassified": 12},
                                          "surfaces": {"plane": 6}}
    assert report["finding_counts"] == {"warning": 1}
    assert not any("缺面" in warning for warning in report["warnings"])


@pytest.mark.parametrize("arena,expected", [("curves", "12 条曲线"), ("surfaces", "6 个曲面")])
def test_explicit_unknown_geometry_warns_without_asserting_conversion_failure(part, monkeypatch, arena, expected):
    _reader(part, monkeypatch, _check(), unknown=arena)
    report = _inspect(part)
    assert report["reader_status"] == "checked" and report["conversion_status"] == "not_verified"
    assert not report["blocking_reasons"] and any(
        expected in warning and "同版 STEP" in warning for warning in report["warnings"])


def test_blocking_geometry_loss_is_visible_without_echoing_unknown_codes(part, monkeypatch):
    check = _check()
    for name in ("geometry.unresolved-carriers", _SECRET):
        check["decode_report"]["losses"].append(
            {"severity": "blocking", "code": {"value": {"namespace": "catia", "code": name}}})
    _reader(part, monkeypatch, check)
    report = _inspect(part)
    assert report["geometry_transferred"] is True and report["conversion_status"] == "blocked"
    assert set(report["blocking_reasons"]) == {"geometry.unresolved-carriers", "unclassified_blocking_loss"}


@pytest.mark.parametrize("exc", [RuntimeError(_SECRET), ValueError(_SECRET), OSError(_SECRET)])
def test_unavailable_reader_keeps_only_native_metadata(part, monkeypatch, exc):
    def unavailable():
        raise exc

    monkeypatch.setattr(probe.catia_input, "_cadmpeg_executable", unavailable)
    report = _inspect(part)
    assert report["reader_status"] == "unavailable" and report["geometry_transferred"] is None
    assert report["conversion_status"] == "unknown" and not report["entity_counts"]


@pytest.mark.parametrize("fault,status", [
    ("inconsistent", "invalid_report"), ("boolean_count", "invalid_report"),
    ("oversize", "invalid_report"), ("refused", "refused"), ("execution", "reader_error"),
])
def test_diagnostic_failure_never_validates_conversion(part, monkeypatch, fault, status):
    check = _check()
    if fault == "boolean_count":
        check["check_report"]["entity_counts"]["faces"] = True
    if fault == "oversize":
        monkeypatch.setattr(probe, "_MAX_JSON", 16)
    calls = _reader(part, monkeypatch, check, bad_group=fault == "inconsistent",
                    returncode={"refused": 1, "execution": 2}.get(fault, 0))
    report = _inspect(part)
    assert report["reader_status"] == status and report["conversion_status"] == "unknown"
    assert not report["geometry_counts"]
    if fault == "oversize":
        assert calls == ["check", "kill"]


@pytest.mark.parametrize("clock_lags", [False, True])
def test_stalled_diagnostic_times_out_and_cleans_temp_files(part, monkeypatch, clock_lags):
    killed = Event()

    class Stalled:
        def __init__(self, *args, **kwargs):
            self.stdout = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            assert 0 < size <= probe._MAX_JSON + 1 and killed.wait(2)
            return b""

        def kill(self):
            killed.set()

        def wait(self):
            return 1

    monkeypatch.setattr(subprocess, "Popen", Stalled)
    monkeypatch.setattr(probe, "_TIMEOUT_SECONDS", 0.1)
    if clock_lags:
        # The timer thread can fire before the calling thread observes a
        # clock tick on Windows. A killed reader can then exit with code 1.
        monkeypatch.setattr(probe, "monotonic", lambda: 5.0)
    report = _inspect(part)
    assert killed.is_set() and report["reader_status"] == "timeout"
    assert report["conversion_status"] == "unknown"


def test_input_type_size_and_frame_checked_before_any_reader(part, monkeypatch):
    with pytest.raises(ValueError):
        probe.inspect_catia_part(Path("invalid.CATProduct"))
    part.write_bytes(part.read_bytes()[:-1])
    with pytest.raises(ValueError):
        probe.inspect_catia_part(part)
    monkeypatch.setattr(probe, "_MAX_INPUT", 8)
    with pytest.raises(ValueError, match="oversized"):
        probe.inspect_catia_part(part)


@pytest.mark.parametrize("partial_edge", [False, True])
def test_unbound_wire_preflight_cannot_establish_boundary_recovery(monkeypatch, partial_edge):
    raw = _check()
    raw["check_report"]["entity_counts"].update(faces=0, loops=0, coedges=0, edges=int(partial_edge), pcurves=0)
    for name in ("geometry.unresolved-carriers", "topology.boundary-graph-not-emitted"):
        raw["decode_report"]["losses"].append(
            {"severity": "blocking", "code": {"value": {"namespace": "catia", "code": name}}})
    result = {"geometry_counts": {}, "warnings": [], "native_recovery_attempted": False,
              "solid_verified": False}
    monkeypatch.setattr(probe, "_query", lambda *a, **kw: raw)
    kinds = {"bodies": "wire", "surfaces": "unknown", "curves": "line"}
    monkeypatch.setattr(probe, "_kinds", lambda name, _, count: {kinds[name]: count})
    probe._diagnose(result, None, None)
    assert result["reader_status"] == "checked"
    assert result["conversion_status"] == ("blocked" if partial_edge else "not_verified")
    assert "topology.boundary-graph-not-emitted" in result["blocking_reasons"]
    assert not result["native_recovery_attempted"] and not result["solid_verified"]
    assert any("convert-step" in w for w in result["warnings"]) == (not partial_edge)
