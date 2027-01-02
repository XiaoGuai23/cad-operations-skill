"""Live artifact checks must survive warm reads, replacement and long batches."""
import hashlib
import json
import os

import ezdxf
import pytest
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.cad_drivers import delivery_evidence as evidence, native_ops
from cad_skill_core.revision import common
from cad_skill_core.revision.dwg_ecosystem import compute_dxf_entity_graph_digest


def pair(tmp_path):
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (12345, 0))
    dxf = tmp_path/"轴承.dxf"
    doc.saveas(dxf)
    pdf = tmp_path/"轴承.pdf"
    c = Canvas(str(pdf), pageCompression=0)
    c.line(0, 0, 12345, 0)
    c.save()
    return dxf, pdf


@pytest.mark.parametrize("size", [0, 1, 32767, 32768, 32769, 1024*1024+17])
def test_full_hash_including_short_reads(size, tmp_path, monkeypatch):
    path = tmp_path/"binary"
    data = os.urandom(size)
    path.write_bytes(data)
    original = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: original(fd, min(317, n)))
    assert common.sha256_file(path) == hashlib.sha256(data).hexdigest()


def test_summary_copies_do_not_change_digest_cache(tmp_path):
    dxf, pdf = pair(tmp_path)
    for _ in range(2):
        graph = compute_dxf_entity_graph_digest(dxf)
        assert graph["entity_count"] >= 1
        graph["entity_count"] = -99
        pages = evidence.compute_pdf_stream_digest(pdf, require_painted=True)["pages"]
        assert len(pages) == 1 and pages[0]["size_pt"][0] > 0 and pages[0]["crop_box_pt"]
        pages[0]["size_pt"][0] = -99
        pages[0]["crop_box_pt"].clear()
        pages.clear()


@pytest.mark.parametrize("index", [0, 1])
def test_same_length_time_and_path_do_not_hide_a_changed_payload(tmp_path, index):
    dxf, pdf = pair(tmp_path)
    manifest = evidence.build_merkle_delivery_manifest(dxf, pdf_path=pdf, audit_report={"状态": "通过"})
    assert evidence.verify_merkle_delivery_manifest(manifest, base_dir=tmp_path)["verified"]
    path = (dxf, pdf)[index]
    old = path.stat()
    data = path.read_bytes()
    assert b"12345" in data
    path.write_bytes(data.replace(b"12345", b"12346"))
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    report = evidence.verify_merkle_delivery_manifest(manifest, base_dir=tmp_path)
    assert not report["verified"] and report["tampered_leaves"]


def test_same_directory_lexical_cache_never_confers_file_trust(tmp_path):
    dxf, pdf = pair(tmp_path)
    manifest = evidence.build_merkle_delivery_manifest(dxf, pdf_path=pdf)
    assert evidence.verify_merkle_delivery_manifest(manifest, base_dir=tmp_path)["verified"]
    pdf.unlink()
    pdf.mkdir()
    assert not evidence.verify_merkle_delivery_manifest(manifest, base_dir=tmp_path)["verified"]
    for raw in ("../moved.pdf", r"C:\other\stale.pdf", r"\\outside\share\a.pdf", "sheet.pdf:alt"):
        assert not evidence._ordinary_manifest_name(raw)


def test_manifest_omission_uses_current_verified_capabilities(monkeypatch, tmp_path):
    dxf, _ = pair(tmp_path)
    tools = {}
    monkeypatch.setattr(native_ops.offline, "bundle_root", lambda: None)
    monkeypatch.setattr(native_ops.offline, "bundle_needs_repair", lambda: False)
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", tools.get)
    def status():
        result = evidence.build_merkle_delivery_manifest(dxf)
        return result["leaves"]["dwg_structure_leaf"]["status"]
    assert status() == "converter_unavailable"
    tools["dxf2dwg"] = tmp_path/"w"
    assert status() == "converter_unavailable"
    tools["dwg2dxf"] = tmp_path/"r"
    assert status() == "not_provided"
    tools.pop("dxf2dwg")
    assert status() == "converter_unavailable"


@pytest.mark.skipif(os.name != "nt", reason="Only Win64 packages include this engine")
def test_packaged_capability_rechecks_every_byte_and_the_directory(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from cad_skill_core.cad_drivers import offline_engines

    folder = tmp_path/"acadsharp"
    folder.mkdir()
    files = {}
    for name in offline_engines._SHARP_FILES:
        content = (name.encode() + b"a")*8
        (folder/name).write_bytes(content)
        files[name] = hashlib.sha256(content).hexdigest()
    monkeypatch.setattr(offline_engines, "_BUNDLE_ROOT", tmp_path)
    monkeypatch.setitem(sys.modules, offline_engines.__package__+"._sharp_bundle", SimpleNamespace(FILES=files))
    ready = lambda: offline_engines.sharp_inventory_ready(tmp_path)
    assert ready() and ready()
    for name in files:
        f = folder/name
        old = f.stat()
        raw = f.read_bytes()
        f.write_bytes(raw[:-1]+b"b")
        os.utime(f, ns=(old.st_atime_ns, old.st_mtime_ns))
        assert not ready()
        f.write_bytes(raw)
        assert ready()
        with monkeypatch.context() as patch:
            patch.setitem(files, name, "f"*64)
            assert not ready()
    (folder/"unexpected.dll").write_bytes(b"unrecognized")
    assert not ready()
    (folder/"unexpected.dll").unlink()
    (folder/"cad-convert.exe").unlink()
    assert not ready()


@pytest.mark.skipif(os.name != "nt", reason="Only Win64 packages include this engine")
def test_packaged_omitted_dwg_requires_exact_pair_or_full_status(monkeypatch, tmp_path):
    from cad_skill_core.cad_drivers import offline_engines

    calls = []
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: tmp_path)
    monkeypatch.setattr(offline_engines, "sharp_inventory_ready", lambda root: bool((root/"pair").is_file()))
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status",
                        lambda **kw: calls.append(kw) or {"export_ready": False})
    (tmp_path/"pair").write_bytes(b"ok")
    assert native_ops.manifest_export_ready() and not calls
    (tmp_path/"pair").unlink()
    assert not native_ops.manifest_export_ready()
    assert calls == [{"libredwg_only": True}]


@pytest.mark.parametrize("raw", [{"状态": "通过", "值": True, "数": 1, "x": -0.0},
                                  {"a": [1, 2, None], "nested": {3: ("a", True)}}])
def test_canonical_records_retain_exact_json_semantics(raw):
    canonical = json.loads(json.dumps(raw, ensure_ascii=False))
    token = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    expected = hashlib.sha256(b"cad-audit-evidence-digest/v1:verified:" + token).hexdigest()
    _, digest, returned = evidence._canonical_audit_digest(raw)
    assert digest == expected and returned == canonical and returned is not raw
    if "a" in returned:
        returned["a"].append(99)
        assert raw["a"] == [1, 2, None]
