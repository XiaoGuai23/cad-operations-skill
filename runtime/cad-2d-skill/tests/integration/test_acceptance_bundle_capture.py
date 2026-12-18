"""Regression archives must preserve originals and explicit pre-edit authority."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.benchmark.regression_flywheel import (
    export_acceptance_issue_to_regression_bundle as export_bundle,
    run_acceptance_regression_bundle as replay_bundle,
)
from cad_skill_core.cli import main
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def _scene(folder):
    folder.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2010", units=4)
    hole = doc.modelspace().add_circle((10, 10), 2)
    baseline = folder / "base.dxf"
    doc.saveas(baseline)
    hole.dxf.radius = 4
    faulty = folder / "part.dxf"
    doc.saveas(faulty)
    return baseline, faulty, hole.dxf.handle


def _tree(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _rules(path, label):
    path.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "required_title_fields": [{"label": label}]}),
                    encoding="utf-8")
    return path


def test_duplicate_or_incomplete_export_preserves_every_published_byte(tmp_path):
    root = tmp_path / "archive"
    _, first, _ = _scene(tmp_path / "first")
    _, second, _ = _scene(tmp_path / "second")
    rules = _rules(tmp_path / "quality.json", "ID")
    options = dict(title="Quality", case_id="case", quality_rules_path=rules)
    res = export_bundle(root, faulty_dxf_path=first, **options)
    assert res["passed"] and Path(res["bundle_dir"]) == root / "case"
    before = _tree(root)
    _rules(rules, "REV")
    with pytest.raises(FileExistsError):
        export_bundle(root, faulty_dxf_path=second, **options)
    assert _tree(root) == before
    rules.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        export_bundle(root, faulty_dxf_path=second, **dict(options, case_id="incomplete"))
    assert list(root.iterdir()) == [root / "case"]
    assert _tree(root) == before


def test_concurrent_case_id_has_one_winner(tmp_path):
    root = tmp_path / "archive"
    base, faulty, _ = _scene(tmp_path)

    def capture(title):
        try:
            return export_bundle(root, case_id="shared", title=title, faulty_dxf_path=faulty,
                                 baseline_dxf_path=base, authorized_handles=[])["title"]
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(capture, ["first", "second"]))
    winner, = [r for r in results if r is not None]
    assert list(root.iterdir()) == [root / "shared"]
    replay = replay_bundle(root / "shared")
    assert replay["passed"] and replay["title"] == winner


def test_explicit_empty_scope_and_fixture_names_survive_replay_and_cli(tmp_path, capsys):
    base, source, _ = _scene(tmp_path)
    faulty = tmp_path / "fixed.dxf"
    faulty.write_bytes(source.read_bytes())
    res = export_bundle(tmp_path, case_id="case", title="Empty", faulty_dxf_path=faulty,
                        baseline_dxf_path=base, fixed_dxf_path=base, authorized_handles=[])
    folder = Path(res["bundle_dir"])
    spec = json.loads((folder / "bundle.json").read_text(encoding="utf-8"))
    assert (folder / spec["faulty_dxf"]).read_bytes() == faulty.read_bytes()
    assert res["passed"] and res["fixed_passed"]
    assert res["actual_failed_checks"] == ["modification_scope_untouched"]
    assert "--no-authorized-handles" in (folder / "README.md").read_text(encoding="utf-8")
    assert main(["acceptance", str(faulty), "--baseline", str(base), "--no-authorized-handles", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"


@pytest.mark.parametrize("via_http", [False, True])
def test_capture_keeps_candidates_separate_and_binds_quality_rules(tmp_path, via_http):
    base, faulty, handle = _scene(tmp_path)
    rules = _rules(tmp_path / "quality.json", "ID")
    params = dict(action="capture_acceptance", case_id="test", dxf_path=faulty.name,
                  baseline_dxf_path=base.name, candidate_handles=[handle], authorized_handles=[],
                  quality_rules_path=rules.name)
    if via_http:
        with TestClient(create_mcp_http_app(tmp_path)) as client:
            reply = client.post("/api/v1/regressions", json=params)
            assert reply.status_code == 200, reply.text
            data = reply.json()
    else:
        result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_manage_regressions", params)
        assert not result["isError"], result
        data = result["structuredContent"]
    assert set(data["actual_failed_checks"]) == {"drawing_quality", "modification_scope_untouched"}
    bundle = Path(data["bundle_dir"])
    assert (bundle / "inputs" / "quality-rules.json").read_bytes() == rules.read_bytes()
    assert replay_bundle(bundle)["passed"]


def test_candidates_alone_never_grant_permission_or_read_outside_rules(tmp_path):
    ws = tmp_path / "ws"
    base, faulty, handle = _scene(ws)
    sandbox = MCPWorkspaceSandbox(ws)
    args = dict(action="capture_acceptance", case_id="candidate", dxf_path=faulty.name,
                baseline_dxf_path=base.name, candidate_handles=[handle])
    result = call_mcp_tool(sandbox, "cad_manage_regressions", args)
    checks = result["structuredContent"]["faulty_acceptance"]["checks"]
    scope = next(c for c in checks if c["id"] == "modification_scope_untouched")
    assert scope["status"] == "pending_confirmation"
    outside = _rules(tmp_path / "outside.json", "X")
    result = call_mcp_tool(sandbox, "cad_manage_regressions",
                           dict(args, case_id="outside", quality_rules_path=str(outside)))
    assert result["isError"] and result["structuredContent"]["error_type"] == "MCPSandboxError"


def test_capture_checks_secondary_manifest_paths_before_publishing(tmp_path):
    ws = tmp_path / "ws"
    _, faulty, _ = _scene(ws)
    _, external, _ = _scene(tmp_path / "external")
    manifest = ws / "set.json"
    manifest.write_text(json.dumps({"drawings": [{"path": str(external)}]}), encoding="utf-8")
    result = call_mcp_tool(
        MCPWorkspaceSandbox(ws), "cad_manage_regressions",
        dict(action="capture_acceptance", case_id="invalid", dxf_path=faulty.name,
             drawing_set_manifest_path=manifest.name),
    )
    assert result["isError"] and result["structuredContent"]["error_type"] == "MCPSandboxError"
    assert not list((ws / ".cad-memory" / "acceptance-regressions").iterdir())


def test_archived_scope_and_legacy_omission_are_distinct(tmp_path):
    base, faulty, handle = _scene(tmp_path)
    root = tmp_path / "archive"
    data = export_bundle(root, case_id="explicit", title="Granted", faulty_dxf_path=faulty,
                         baseline_dxf_path=base, authorized_handles=[handle])
    checks = data["faulty_acceptance"]["checks"]
    assert next(c for c in checks if c["id"] == "modification_scope_untouched")["status"] == "passed"
    export_bundle(root, case_id="legacy", title="Legacy", faulty_dxf_path=faulty,
                  baseline_dxf_path=base, authorized_handles=[])
    legacy = root / "legacy"
    spec_path = legacy / "bundle.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec.pop("authorized_handles_explicit")
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    checks = replay_bundle(legacy)["faulty_acceptance"]["checks"]
    assert next(c for c in checks if c["id"] == "modification_scope_untouched")["status"] == "pending_confirmation"
