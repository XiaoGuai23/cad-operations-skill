"""The future CATIA comparison interface must stay dormant on every probe."""

from dataclasses import FrozenInstanceError
import json
import subprocess
import sys

import pytest

from cad_skill_core.modeling3d import adapters, probe_3d_capabilities


@pytest.mark.parametrize("skip_native", [True, False])
def test_catia_capability_never_probes_or_claims_availability(monkeypatch, skip_native):
    def unexpected(*args, **kwargs):
        pytest.fail("CATIA capability reporting attempted discovery or execution")

    # Explicit diagnostics may still query existing desktop backends. Simulate
    # a working COM backend to ensure that this does not enable CATIA.
    def desktop():
        if skip_native:
            unexpected()
        return {"solidworks_com": {"available": True, "pywin32_installed": True}}

    def code_backend(name):
        assert name in {"build123d", "cadquery"}
        return None

    with monkeypatch.context() as patch:
        patch.setattr(adapters, "_probe_desktop_capabilities", desktop)
        patch.setattr(adapters.importlib.util, "find_spec", code_backend)
        patch.setattr(adapters.shutil, "which", unexpected)
        patch.setattr(subprocess, "Popen", unexpected)
        for module in ("winreg", "win32com", "win32com.client", "pythoncom", "comtypes", "pycatia"):
            patch.setitem(sys.modules, module, None)
        capabilities = probe_3d_capabilities(skip_native=skip_native)
    report = json.loads(json.dumps(capabilities))
    assert report["builtin_manifold_mesh"]["available"] is True
    assert report["solidworks_com"]["available"] is (None if skip_native else True)
    catia = report["catia_v5_com"]
    assert catia["status"] == "disabled" and catia["enabled"] is False
    assert catia["available"] is None and catia["verification_status"] == "unverified"
    assert catia["read_only"] is True and catia["scope"] == "acceptance_only"
    assert catia["auto_discovery"] is False and catia["formats"] == []


def test_catia_contract_only_exposes_immutable_comparison_evidence():
    class FixtureReader:
        def read_acceptance_snapshot(self) -> adapters.CATIAV5AcceptanceSnapshot:
            frame = ((1., 0., 0., 20.), (0., 1., 0., 0.), (0., 0., 1., 0.))
            return adapters.CATIAV5AcceptanceSnapshot(
                document_name="assembly.CATProduct",
                document_kind="CATProduct",
                bbox_mm=(0., 0., 0., 40., 20., 10.),
                volume_mm3=None,
                occurrences=(
                    adapters.CATIAV5Occurrence(("root", "plate.1"), "plate", frame),
                    adapters.CATIAV5Occurrence(("root", "plate.2"), "plate", None),
                ),
            )

    adapter: adapters.CATIAV5COMAdapter = FixtureReader()
    snapshot = adapter.read_acceptance_snapshot()
    assert snapshot.volume_mm3 is None
    assert snapshot.occurrences is not None
    first, second = snapshot.occurrences
    assert first.instance_path != second.instance_path and first.reference_name == second.reference_name
    assert first.root_transform is not None and first.root_transform[0][3] == 20
    assert second.root_transform is None
    with pytest.raises(FrozenInstanceError):
        setattr(snapshot, "volume_mm3", 0)
    with pytest.raises(FrozenInstanceError):
        setattr(second, "root_transform", first.root_transform)
    methods = {name for name in vars(adapters.CATIAV5COMAdapter) if not name.startswith("_")}
    assert methods == {"read_acceptance_snapshot"}
