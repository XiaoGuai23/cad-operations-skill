"""An empty hidden-line result must never be published as a successful view."""

from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.modeling3d import step_hlr


@pytest.fixture
def box():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(-17., 20., 31.), 43., 11., 19.).Shape()


def _fail_updates(monkeypatch, fault, attempts):
    """Reproduce the silent empty DataStructure returned by OCCT Update()."""
    from OCP import HLRBRep

    original = HLRBRep.HLRBRep_Algo
    calls = []

    class Broken:
        def Add(self, shape):
            self.shape = shape

        def Projector(self, projector):
            self.projector = projector

        def Update(self):
            pass

        def DataStructure(self):
            if fault == "missing":
                return None
            return SimpleNamespace(NbEdges=lambda: 0 if fault == "empty" else 12, NbFaces=lambda: 0)

        def Hide(self):
            pytest.fail("incomplete HLR data must not be used for hiding")

    def factory():
        instance = Broken() if len(calls) < attempts else original()
        calls.append(instance)
        return instance

    monkeypatch.setattr(HLRBRep, "HLRBRep_Algo", factory)
    return calls


@pytest.mark.parametrize(("fault", "reason"), [("missing", "empty_update"), ("empty", "empty_update"),
                                               ("partial", "incomplete_face_set")])
def test_single_topology_retry_preserves_projection(box, monkeypatch, tmp_path, fault, reason):
    from OCP import BRepBuilderAPI
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    original = BRepBuilderAPI.BRepBuilderAPI_Copy
    copied = []

    def copy(shape, geom, mesh):
        assert not geom and not mesh
        result = original(shape, geom, mesh)
        clone = result.Shape()
        assert not clone.IsSame(shape)
        left = TopExp_Explorer(shape, TopAbs_FACE)
        right = TopExp_Explorer(clone, TopAbs_FACE)
        while left.More():
            f, g = TopoDS.Face_s(left.Current()), TopoDS.Face_s(right.Current())
            assert BRep_Tool.Surface_s(f) == BRep_Tool.Surface_s(g)
            left.Next()
            right.Next()
        assert not right.More()
        copied.append(clone)
        return result

    monkeypatch.setattr(BRepBuilderAPI, "BRepBuilderAPI_Copy", copy)
    calls = _fail_updates(monkeypatch, fault, 1)
    output = tmp_path / "views.dxf"
    result = step_hlr.project_step_analytic_views(box, views=("front", "top", "left"), output_dxf_path=output)
    front, top, left = [result["views"][key] for key in ("front", "top", "left")]
    assert result["projection"] == "first-angle" and result["scale"] == "1:1"
    assert front["hlr_retry"] == dict(method="copy_topology", reason=reason, face_count=6)
    assert "hlr_retry" not in top and "hlr_retry" not in left
    assert len(calls) == 4 and len(copied) == 1
    assert front["bbox_mm"] == pytest.approx([-17., 31., 26., 50.])
    assert top["bbox_mm"][0] == -17. and top["bbox_mm"][3] < 31.
    assert left["bbox_mm"][1] == 31. and left["bbox_mm"][0] > 26.
    doc = ezdxf.readfile(output)
    assert not doc.audit().has_errors
    for name in ("FRONT", "TOP", "LEFT"):
        assert len(doc.modelspace().query(f'LINE[layer=="{name}_VISIBLE"]')) == 4


def test_retry_is_bounded_and_retains_existing_output(box, monkeypatch, tmp_path):
    calls = _fail_updates(monkeypatch, "empty", 3)
    out = tmp_path / "views.dxf"
    out.write_bytes(b"previous")
    with pytest.raises(ValueError, match="front.*empty_update"):
        step_hlr.project_step_analytic_views(box, views=("front",), output_dxf_path=out)
    assert len(calls) == 2 and out.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [out]


def test_hidden_only_result_fails_on_the_second_attempt(box, monkeypatch, tmp_path):
    from OCP import HLRBRep
    from OCP.TopoDS import TopoDS_Shape

    original = HLRBRep.HLRBRep_HLRToShape
    attempts = []

    class HiddenOnly:
        def __init__(self, algo):
            self.result = original(algo)
            attempts.append(self)

        def VCompound(self):
            return TopoDS_Shape()

        Rg1LineVCompound = OutLineVCompound = VCompound

        def HCompound(self):
            return self.result.VCompound()

        OutLineHCompound = Rg1LineHCompound = VCompound

    monkeypatch.setattr(HLRBRep, "HLRBRep_HLRToShape", HiddenOnly)
    with pytest.raises(ValueError, match="front.*no_visible_edges"):
        step_hlr.project_step_analytic_views(box, views=("front",), output_dxf_path=tmp_path / "view.dxf")
    assert len(attempts) == 2 and not list(tmp_path.iterdir())


def test_all_visible_edges_filtered_out_never_pass(box, monkeypatch, tmp_path):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.gp import gp_Pnt

    # This edge survives HLR enumeration but is below the DXF length floor.
    tiny = BRepBuilderAPI_MakeEdge(gp_Pnt(), gp_Pnt(5e-6, 0., 0.)).Edge()
    hidden = BRepBuilderAPI_MakeEdge(gp_Pnt(), gp_Pnt(1., 0., 0.)).Edge()
    monkeypatch.setattr(step_hlr, "_exact_hlr_compounds", lambda *a, **kw: ((tiny,), (hidden,), None))
    with pytest.raises(ValueError, match="no visible geometry.*top"):
        step_hlr.project_step_analytic_views(box, views=("top",), output_dxf_path=tmp_path / "view.dxf")
    assert not list(tmp_path.iterdir())


def test_simple_projector_uses_same_retry_before_emitting_entities(box, monkeypatch):
    calls = _fail_updates(monkeypatch, "empty", 1)
    doc = ezdxf.new("R2010")
    doc.linetypes.add("HIDDEN", pattern=[3., 2., -1.])
    entities, counts = step_hlr._draw_view(doc, box, "FRONT", (0., -1., 0.), (1., 0., 0.), .02)
    assert counts["hlr_retry"]["reason"] == "empty_update"
    assert counts["visible"] == 4
    assert len(calls) == 2 and len(entities) == len(doc.modelspace())
