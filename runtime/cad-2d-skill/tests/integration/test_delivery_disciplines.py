"""Specialist results must reach review_drawing even without the generator's audit files."""

import json

import ezdxf
import pytest

from cad_skill_core.inspection.workflow import review_drawing


def _approved(path, name):
    before = path.read_bytes()
    review = review_drawing(path)
    assert review["delivery_allowed"], review["issues"]
    assert review["inspection"]["disciplines"][name]["status"] == "passed"
    assert path.read_bytes() == before


def _blocked(path, expected):
    review = review_drawing(path)
    assert expected in {i["code"] for i in review["issues"]}, review["issues"]
    assert not review["delivery_allowed"] and review["status"] in {"failed", "pending_confirmation"}


def _network(path):
    doc = ezdxf.new("R2010", setup=True, units=4)
    for layer in ("PIPE", "TEXT", "EQUIP", "FRAME"):
        doc.layers.add(layer)
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    doc.blocks.new("PUMP").add_circle((0, 0), 9)
    doc.blocks.new("TANK").add_lwpolyline([(-15, -22), (15, -22), (15, 22), (-15, 22)], close=True)
    for block, tag, x in (("TANK", "TK-101", 65), ("PUMP", "P-101", 200), ("TANK", "TK-102", 345)):
        ins = model.add_blockref(block, (x, 150), dxfattribs={"layer": "EQUIP"})
        ins.add_attrib("TAG", tag, (x - 10, 183), dxfattribs={"height": 3.5})
    for x, end, tag in ((80, 191, "CW-101-DN100"), (209, 330, "CW-102-DN80")):
        model.add_line((x, 150), (end, 150), dxfattribs={"layer": "PIPE"})
        model.add_text(tag, dxfattribs={"layer": "TEXT", "height": 3.2, "insert": (x + 27, 154)})
    model.add_text("给水加压系统工艺流程图", dxfattribs={"layer": "TEXT", "height": 5, "insert": (145, 249)})
    doc.saveas(path)
    return doc


@pytest.mark.parametrize("change", ["open", "empty", "hidden"])
def test_water_process_network_must_exist_and_connect(tmp_path, change):
    path = tmp_path / "drawing.dxf"
    doc = _network(path)
    model = doc.modelspace()
    pipes = model.query('LINE[layer=="PIPE"]')
    if change == "open":
        pipes[-1].dxf.end = (300, 150)
    elif change == "empty":
        for pipe in list(pipes):
            model.delete_entity(pipe)
    else:
        doc.layers.get("PIPE").off()
    doc.saveas(path)
    _blocked(path, "DANGLING_NET_END" if change == "open" else "PID_NETWORK_UNVERIFIED")


def test_pid_positive_and_inconclusive_specialist(tmp_path, monkeypatch):
    from cad_skill_core.process import netlist

    path = tmp_path / "renamed.dxf"
    _network(path)
    _approved(path, "pid")
    monkeypatch.setattr(netlist, "verify_pid_netlist", lambda doc: {"status": "pending_confirmation"})
    _blocked(path, "PID_NETWORK_UNVERIFIED")


def test_renamed_process_layer_and_deleted_title_cannot_remove_review_on_retry(tmp_path):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    path = tmp_path / "repeat.dxf"
    doc = _network(path)
    model = doc.modelspace()
    model.query('LINE[layer=="PIPE"]')[-1].dxf.end = (300, 150)
    doc.saveas(path)
    first = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
    assert not first["delivery_allowed"]
    for line in model.query('LINE[layer=="PIPE"]'):
        line.dxf.layer = "0"
    for text in list(model.query("TEXT")):
        if "工艺流程图" in text.dxf.text:
            model.delete_entity(text)
    doc.saveas(path)
    retry = run_unified_acceptance(path, tier="delivery", run_native_delivery=False,
                                   supersede_stale_acceptance=True)
    retention = retry["checks_by_id"]["artifact_hash_freshness"]
    assert retention["status"] == "failed"
    assert "retained_requirement:discipline_checks" in retention["missing_evidence"]


def test_keep_earlier_specialist_requirements_without_breaking_legacy_specs():
    from cad_skill_core.inspection._delivery_requirements import _retains, _spec_constraints

    base = {"project": {"discipline": "electrical"}}
    explicit = {**base, "geometry": {"parameters": {"expected_topology": ["双母线", "单母分段"],
                                                   "expected_transformer_count": 4}}}
    old = _spec_constraints(base, {})
    new = _spec_constraints(explicit, {})
    assert _retains(old, new)
    assert not _retains(new, old)


def test_secondary_control_and_incidental_labels_are_not_a_process_network(tmp_path):
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    m.add_line((0, 0), (18, 20), dxfattribs={"layer": "PIPE"})
    m.add_line((24, 0), (24, 50), dxfattribs={"layer": "WIRE"})
    m.add_text("检修水泵时参阅给水工艺流程图及电气主接线图", dxfattribs={"layer": "A-NOTE", "insert": (0, 72)})
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    review = review_drawing(path)
    assert not review["inspection"].get("disciplines")
    assert review["status"] == "passed", review["issues"]


@pytest.mark.parametrize("hint", [False, True])
def test_sld_split_buses_require_a_real_tie(tmp_path, hint):
    from cad_skill_core.electrical.diagram_engine import draw_diagram, export_dxf

    path = tmp_path / "renamed.dxf"
    spec = {"title": "电气主接线图", "voltage_levels": [
        {"name": "110kV", "bus": "双母线", "feeders": ["进线1", "进线2"], "transformers": ["1#主变", "2#主变"], "pt": 2},
        {"name": "10kV", "bus": "单母分段", "feeders": ["出线1", "出线2", "出线3", "出线4"],
         "transformers": ["1#主变", "2#主变"], "pt": 2},
    ]}
    export_dxf(draw_diagram(spec), path)
    if hint:
        (tmp_path / "drawing-spec.json").write_text(json.dumps(spec), encoding="utf8")
    _approved(path, "electrical_sld")
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    model.delete_entity(max(model.query('LINE[layer=="WIRE"]'), key=lambda e: e.dxf.start.distance(e.dxf.end)))
    # A nearby self-attestation is not approval or an alternate source for the design.
    (tmp_path / "generator.json").write_text('{"status":"passed","expected_topology":"single"}', encoding="utf8")
    doc.saveas(path)
    _blocked(path, "TOPOLOGY_MISMATCH")


def test_hvac_supply_and_return_must_be_distinct_on_paper(tmp_path):
    from cad_skill_core.hvac import generate_hvac_axonometric_sheet
    from tests.integration.test_dec05_audit_all_8_remediations import _make_100kw_two_story_hvac_model

    path = tmp_path / "sheet.dxf"
    generate_hvac_axonometric_sheet(_make_100kw_two_story_hvac_model(), path)
    _approved(path, "hvac")
    doc = ezdxf.readfile(path)
    ret = doc.layers.get("HVAC-PIPE-RETN")
    ret.dxf.linetype = doc.layers.get("HVAC-PIPE-SUPP").dxf.linetype
    doc.saveas(path)
    _blocked(path, "BW_LINETYPE_INDISTINGUISHABLE")


def test_wwtp_water_level_replay_distinguishes_pumps_and_gravity(tmp_path):
    from copy import deepcopy
    from cad_skill_core.environmental.wwtp_drawings import DEFAULT_WWTP_UNITS, generate_wwtp_hydraulic_bundle

    generate_wwtp_hydraulic_bundle({}, tmp_path, stem="base")
    _approved(tmp_path / "base.dxf", "wwtp_hydraulics")
    units = deepcopy(DEFAULT_WWTP_UNITS)
    units[2]["water_level_m"] = 4.85
    generate_wwtp_hydraulic_bundle({"units": units}, tmp_path, stem="bad")
    dxf = tmp_path / "bad.dxf"
    doc = ezdxf.readfile(dxf)
    for label in doc.modelspace().query("TEXT"):
        label.dxf.text = label.dxf.text.replace("FAILED", "PASSED").replace("Δh=-0.20m", "Δh=0.20m")
    doc.saveas(dxf)
    _blocked(dxf, "HYDRAULIC_BACKFLOW_ERROR")
