"""Windows-only, in-process COM fixture and managed end-to-end bridge simulation."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from cad_skill_core.modeling3d import sw_delivery as delivery
from cad_skill_core.modeling3d.sw_features import examples, rebuild


@pytest.mark.skipif(os.name != "nt", reason="Uses the Windows x64 .NET Framework Automation marshaller")
def test_offline_contract(tmp_path):
    pytest.importorskip("manifold3d")
    here = Path(__file__).resolve().parents[4] / "scripts/windows_bundle"
    spec = importlib.util.spec_from_file_location("cad_test_build", here / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    plans = tmp_path / "inputs"
    plans.mkdir()
    for name, tree in examples().items():
        (plans / f"{name}.plan.json").write_text(json.dumps(rebuild(tree).plan, ensure_ascii=False), "utf-8")
    reports = tmp_path / "reports"
    reports.mkdir()
    build.exercise_bridge(plans, tmp_path, reports)
    for plan in plans.glob("*.plan.json"):
        report = json.loads((reports / (plan.name + ".simulated.json")).read_text("utf-8"))
        assert report["simulation"] is True and report["status"] == "simulated"
        assert report["document_types"] == [1, 1, 1]
        assert delivery._valid_readback(report, json.loads(plan.read_bytes()))
        assert not delivery._verified(report, plan, tmp_path / report["filename"])
