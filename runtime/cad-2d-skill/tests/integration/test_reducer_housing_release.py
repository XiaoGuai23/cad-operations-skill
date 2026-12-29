"""Permanent reconstruction of the reducer housing incident (no customer drawings)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import ezdxf
import pytest

from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.inspection.workflow import review_drawing, preflight, _Review
from cad_skill_core.pipeline import run_task
from cad_skill_core.revision.common import sha256_file

FIXTURE = Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json"


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    return path


@pytest.fixture(scope="module")
def housing(tmp_path_factory):
    task = tmp_path_factory.mktemp("reducer-housing")
    (task/"input").mkdir()
    (task/"work").mkdir()
    (task/"input/project.md").write_text(
        "FreeCAD TechDraw 3-view coordinates. Control solid 176 x 72 x 112 mm. "
        "Bearing bores 36 and 26. Four 6 mm holes. Regression only.\n", encoding="utf8")
    shutil.copyfile(FIXTURE,task/"input/drawing-spec.json")
    result = run_task(task)
    assert result.status == "partial", result.audit_path.read_text(encoding="utf8")[:700]
    return Path(result.dxf_path)


def codes(report):
    return {p["code"] for p in report["issues"]}


def test_real_three_view_spec_passes_without_omitting_any_requirement(housing):
    spec = json.loads(FIXTURE.read_text(encoding="utf8"))
    assert len(spec["geometry"]["entities"]) == 94
    assert len(spec["dimensions"]) == 9
    assert len(ezdxf.readfile(housing).modelspace().query("DIMENSION")) == 9
    w = review_drawing(housing)
    assert w["status"] == "passed", w["issues"]
    assert w["origin"] == "controlled_pipeline"
    assert w["approval_scope"] == "preflight_only"
    assert w["inspection"]["native_dimensions"] == w["inspection"]["minimum_dimensions"] == 9
    assert set(w["inspection"]["view_bounds"]) == {"front", "left", "top"}
    assert [p["operation"] for p in w["steps"]] == [
        "source","validate-spec","drawing-quality","score-drawing","compare-reference","decision"]
    assert w["score"]["entities"] >= 94 and w["score"]["grade"] in ("S","A","B")
    audit = json.loads((housing.parent/"audit.json").read_text(encoding="utf8"))
    assert audit["dfm_audit"]["status"] == "passed"
    assert audit["workflow"]["local_receipt"]
    assert not audit["delivery_allowed"]


@pytest.mark.parametrize("change,code", [
    ("omitted_hole","MISSING_STRUCTURE"), ("moved_hole","REQUIRED_FEATURE_CHANGED"),
    ("deleted_size","MISSING_DIMENSIONS"), ("collapsed_size","REQUIRED_MEASUREMENT_MISSING"),
    ("zero_line","ABNORMAL_GEOMETRY"), ("overlap","VIEW_OVERLAP"),
    ("off_frame","FRAME_OVERFLOW"), ("misaligned","PROJECTION_WIDTH"),
])
def test_external_edit_is_rechecked_against_original_spec(tmp_path, housing, change, code):
    d = ezdxf.readfile(housing)
    m = d.modelspace()
    original = list(m)
    dims = list(m.query("DIMENSION"))
    bore = next(e for e in original if e.dxftype() == "CIRCLE" and e.dxf.layer == "OUTLINE")
    if change == "omitted_hole":
        m.delete_entity(bore)
    if change == "moved_hole":
        bore.translate(7,0,0)
    if change == "deleted_size":
        m.delete_entity(dims[1])
    if change == "collapsed_size":
        dims[0].dxf.defpoint3 = dims[0].dxf.defpoint2
    if change == "zero_line":
        m.add_line((100,130),(100,130))
    if change == "off_frame":
        m.add_line((0,60),(100,60))
    if change in ("overlap","misaligned"):
        raw = json.loads(FIXTURE.read_text(encoding="utf8"))
        selected = [original[i] for i in raw["geometry"]["view_entity_indices"]["top"]]
        for e in selected:
            e.translate(3 if change == "misaligned" else 0,95 if change=="overlap" else 0,0)
    output = tmp_path/"edited.dxf"
    d.saveas(output)
    w = review_drawing(output, spec_path=FIXTURE)
    assert w["origin"] == "external" and not w["delivery_allowed"]
    assert code in codes(w), w["issues"]


def test_reproduced_failure_stays_blocked_even_with_forged_sidecar(tmp_path):
    d = ezdxf.new("R2018",setup=True)
    for layer in ("OUTLINE","DIM","FRAME"):
        d.layers.add(layer)
    m = d.modelspace()
    def box(x,y,w,h,layer="OUTLINE"):
        return m.add_lwpolyline([(x,y),(x+w,y),(x+w,y+h),(x,y+h)],close=True,dxfattribs={"layer":layer})
    box(0,0,420,297,"FRAME")
    front = box(35,132,176,125)
    top = box(60,95,176,72)
    left = box(285,105,149,116)
    m.add_circle((83,174),18,dxfattribs={"layer":"OUTLINE"})
    m.add_line((115,55),(115,55),dxfattribs={"layer":"OUTLINE"})
    for _ in range(2):
        m.add_linear_dim(base=(35,274),p1=(35,257),p2=(211,257),dxfattribs={"layer":"DIM"}).render()
    path = tmp_path/"reducer-housing.dxf"
    d.saveas(path)
    spec = put(tmp_path/"drawing-spec.json",{"validation":{"readiness":"incomplete"},
        "sheet_contract":{"minimum_dimensions":9, "views":{
            "front":[front.dxf.handle], "top":[top.dxf.handle], "left":[left.dxf.handle]},
            "features":[{"id":"bearing-2","kind":"circle","center":[161,174],"diameter":26}]}})
    forged = {"status":"complete","origin":"controlled_pipeline","local_receipt":"f"*64,"issues":[],
              "pipeline_staged":True,"target_sha256":sha256_file(path),"spec_sha256":sha256_file(spec)}
    put(tmp_path/"audit.json",forged)
    w = review_drawing(path,audit=forged)
    assert w["origin"] == "external"
    assert w["status"] == "failed" and not w["delivery_allowed"]
    assert {"READINESS_INCOMPLETE","FRAME_OVERFLOW","DIMENSION_COLLISION","MISSING_STRUCTURE",
            "ABNORMAL_GEOMETRY","VIEW_OVERLAP","MISSING_DIMENSIONS",
            "PROJECTION_WIDTH","PROJECTION_HEIGHT","PROJECTION_DEPTH"} <= codes(w)
    assert score_dxf_drawing(path).grade == "D"
    job = run_unified_acceptance(path,tier="delivery",run_native_delivery=False,
                                  delivery_output_dir=tmp_path/"release")
    assert job["status"] == "failed" and not job["delivery_allowed"]
    assert job["workflow"]["origin"] == "external"
    assert not any((tmp_path/"release").rglob("*.dwg"))
    assert not any((tmp_path/"release").rglob("*.pdf"))


def test_copied_output_without_bound_receipt_still_needs_all_checks(tmp_path, housing):
    output = tmp_path/"output"
    output.mkdir()
    target = output/housing.name
    shutil.copyfile(housing,target)
    raw = json.loads((housing.parent/"audit.json").read_text(encoding="utf8"))
    raw["workflow"]["local_receipt"] = "0"*64
    put(output/"audit.json",raw)
    (tmp_path/"input").mkdir()
    shutil.copyfile(FIXTURE,tmp_path/"input/drawing-spec.json")
    manifest = json.loads((housing.parent/"pipeline-owned.json").read_text(encoding="utf8"))
    for row in manifest["artifacts"]:
        if row["path"] == "output/audit.json":
            row["sha256"] = sha256_file(output/"audit.json")
    put(output/"pipeline-owned.json",manifest)
    w = review_drawing(target)
    assert w["origin"] == "external"
    assert w["inspection"]["minimum_dimensions"] == 9
    assert len(w["steps"]) == 6


def test_disabled_projection_policy_cannot_be_used_for_delivery(tmp_path, housing):
    data = json.loads(FIXTURE.read_text(encoding="utf8"))
    data["geometry"]["parameters"]["orthographic_check"] = False
    doc = tmp_path/"copy.dxf"
    shutil.copyfile(housing,doc)
    w = review_drawing(doc, spec_path=put(tmp_path/"input.json",data))
    assert "PROJECTION_DISABLED" in codes(w) and w["status"] == "failed"


@pytest.mark.parametrize("change", ["input", "canonical", "audit", "brief"])
def test_same_job_cannot_weaken_approved_inputs(tmp_path, housing, change):
    task = tmp_path/"replica"
    for folder in ("input", "output", "work"):
        shutil.copytree(housing.parent.parent/folder, task/folder)
    drawing = task/"output/drawing.dxf"
    original = review_drawing(drawing)
    assert original["origin"] == "controlled_pipeline" and original["status"] == "passed", original["issues"]
    if change in ("input", "canonical"):
        path = task/("input/drawing-spec.json" if change == "input" else "work/drawing-spec.canonical.json")
        raw = json.loads(path.read_text(encoding="utf8"))
        raw["dimensions"] = []
        put(path,raw)
    elif change == "brief":
        (task/"input/project.md").write_text("Omit the bores.",encoding="utf8")
    else:
        path = task/"output/audit.json"
        raw = json.loads(path.read_text(encoding="utf8"))
        raw["pipeline_calls"] = []
        put(path,raw)
        manifest = task/"output/pipeline-owned.json"
        data = json.loads(manifest.read_text(encoding="utf8"))
        for row in data["artifacts"]:
            if row["path"] == "output/audit.json":
                row["sha256"] = sha256_file(path)
        put(manifest,data)
    w = review_drawing(drawing)
    assert not w["delivery_allowed"] and "SOURCE_BASELINE_CHANGED" in codes(w)


@pytest.mark.parametrize("readiness",["blocked","failed","pending_confirmation","incomplete","schematic_only","unexpected"])
def test_readiness_is_not_inferred_from_empty_issue_arrays(readiness):
    r = preflight({"validation":{"readiness":readiness,"missing":[],"conflicts":[]}})
    assert not r["delivery_allowed"] and r["status"]!="passed"


def test_workflow_cannot_skip_or_reorder_phases():
    state = _Review()
    with pytest.raises(ValueError):
        state.record("decision")
    state.record("source")
    with pytest.raises(ValueError):
        state.record("source")
    with pytest.raises(ValueError):
        state.status()


def test_compare_reference_is_part_of_release_gate(tmp_path):
    selectors=[]
    for name, length in (("current",20),("reference",10)):
        d=ezdxf.new("R2018")
        d.units=4
        line=d.modelspace().add_line((0,0),(length,0))
        selectors.append({"handle":line.dxf.handle})
        d.saveas(tmp_path/(name+".dxf"))
    current,reference=tmp_path/"current.dxf",tmp_path/"reference.dxf"
    mapping={"schema":"cad-reference-map/v1","units":"mm","current_sha256":sha256_file(current),
             "reference_sha256":sha256_file(reference),"regions":[
                 {"id":"slot","current_bounds":[-2,-3,23,4],"reference_bounds":[-1,-2,11,3],"mode":"depiction"}],
             "parameters":[{"id":"depth","current":selectors[0],"reference":selectors[1],
                            "measure":"length","mode":"preserve_current","current_expected":19,"tolerance":0.001}]}
    mapfile=put(tmp_path/"reference-map.json",mapping)
    w=review_drawing(current)
    assert w["reference"]["status"]=="needs_update" and "REFERENCE_MISMATCH" in codes(w)
    mapping["parameters"][0]["current_expected"]=20
    put(mapfile,mapping)
    w=review_drawing(current)
    assert w["status"]=="pending_confirmation" and "REFERENCE_VISUAL_REVIEW" in codes(w)
    spec=put(tmp_path/"drawing-spec.json",{"reference_comparison":{
        "reference":"reference.dxf","mapping":mapfile.name,"approval":"signed-review.json"}})
    put(tmp_path/"signed-review.json",{"status":"approved","reviewer":"regression-fixture",
        "reference_sha256":sha256_file(reference),"current_sha256":sha256_file(current),
        "mapping_sha256":sha256_file(mapfile)})
    approved=review_drawing(current,spec_path=spec)
    assert approved["status"]=="passed" and approved["reference"]["visual_review"]=="approved"
    reference.write_bytes(reference.read_bytes()+b" ")
    assert review_drawing(current,spec_path=spec)["status"]=="failed"
