"""Small synthetic record graphs for the A5 duplicate proof, before STEP readback."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256

import pytest

from cad_skill_core.modeling3d.catia_auxiliary import recover_auxiliary_step


def _records(tmp_path):
    poles = [[dict(x=i, y=j, z=0) for j in range(4)] for i in range(4)]
    corners = [poles[0][0], poles[0][-1], poles[-1][-1], poles[-1][0]]
    knots = [0.] * 4 + [1.] * 4
    surface = {
        "kind": "solved",
        "value": {"kind": "nurbs", "u_degree": 3, "v_degree": 3, "u_knots": knots, "v_knots": knots,
                  "poles": {"kind": "polynomial", "rows": poles}, "normal_reversed": False,
                  "u_periodic": False, "v_periodic": False},
    }

    def patch(key, source):
        return {"id": key, "geometry": deepcopy(surface),
                "source_object": {"format": "catia", "object_id": source, "instance_path": []}}

    geometry = {
        "bodies": [{"id": "body", "kind": "solid"}],
        "regions": [{"id": "region", "body": "body"}],
        "shells": [{"id": "shell", "region": "region"}],
        "faces": [{"id": f, "shell": "shell", "surface": f + "s",
                   "loops": {"kind": "classified", "outer": f + "l", "inner": []}} for f in "ab"],
        "surfaces": [patch("as", "cgm-carrier:00006a"), patch("copy", "cgm-a5-surface-frame:0000000123"),
                     {"id": "bs", "geometry": {"kind": "solved", "value": {"kind": "plane"}}}],
        "points": [{"id": i, "position": p} for i, p in enumerate(corners)],
        "vertices": [{"id": i, "point": i} for i in range(4)],
        "edges": [{"id": i, "ends": {"start": i, "end": (i + 1) % 4}} for i in range(4)],
        "coedges": [{"id": f"{f}{i}", "sense": s, "edge": i, "owner_loop": f + "l"}
                    for f, s in zip("ab", ("forward", "reversed")) for i in range(4)],
        "loops": [{"id": f + "l", "face": f, "boundary": {"kind": "ring",
                   "coedges": [f"{f}{i}" for i in indices]}} for f, indices in zip("ab", ("0123", "3210"))],
        "curves": [{"id": i, "geometry": {"kind": "solved", "value": {"kind": "line"}}} for i in range(5)],
    }
    chart = {"carrier_byte_offset": 123, "sides": [{"axis": a, "fixed": v} for a in "uv" for v in (0., 1.)]}
    model = {"units": {"length": "millimeter"}, "geometry": geometry,
             "native": {"catia": {"consolidated_a5_charts": [chart]}}}
    controls = ",".join("(" + ",".join(f"#{1 + 4 * i + j}" for j in range(4)) + ")" for i in range(4))
    spline = (f"B_SPLINE_SURFACE_WITH_KNOTS('',3,3,({controls}),.UNSPECIFIED.,.F.,.F.,.U.,"
              "(4,4),(4,4),(0.,1.),(0.,1.),.UNSPECIFIED.)")
    rows = [f"CARTESIAN_POINT('',({i},{j},0))" for i in range(4) for j in range(4)]
    rows += [spline, spline, "PLANE('',#20)", "TRIMMED_CURVE('',#1)",
             "ADVANCED_FACE('',(),#17,.T.)", "ADVANCED_FACE('',(),#19,.F.)",
             "CLOSED_SHELL('',(#21,#22))", "MANIFOLD_SOLID_BREP('',#23)", "GEOMETRIC_SET('',(#18,#20))"]
    rows += ["VERTEX_POINT('',#1)"] * 4 + ["EDGE_CURVE()"] * 4 + ["ORIENTED_EDGE()"] * 8 + ["EDGE_LOOP()"] * 2
    text = "ISO-10303-21;\nDATA;\n" + "".join(f"#{n} = {row};\n" for n, row in enumerate(rows, 1))
    raw = (text + "ENDSEC;\nEND-ISO-10303-21;\n").encode()
    path = tmp_path / "raw.step"
    path.write_bytes(raw)
    counts = {key: len(value) for key, value in geometry.items()}
    counts["native.catia.consolidated_a5_charts"] = 1
    code = {"namespace": "catia", "kind": "geometry_not_transferred", "code": "geometry.unresolved-carriers"}
    loss = {"code": {"value": code}, "severity": "blocking",
            "message": "Left standard face carrier 0x6a unknown because its class-0x5f record "
                       "is a compact face node or failed counted-owner validation."}
    report = {
        "decode_report": {"transfer": {"geometry_transferred": True}, "losses": [loss]},
        "check_report": {"entity_counts": counts, "findings": []},
        "export": {"losses": [], "census": {"counts": Counter(row.partition("(")[0] for row in rows)}},
        "written_outputs": [{"kind": "cad", "sha256": sha256(raw).hexdigest(), "entities": len(rows)}],
    }
    return model, path, tmp_path / "clean.step", report


def test_only_extra_surface_copy_is_removed(tmp_path):
    model, source, out, report = _records(tmp_path)
    before = source.read_bytes()
    evidence = recover_auxiliary_step(model, source, out, report)
    assert evidence["resolved_carriers"] == evidence["removed_duplicate_surfaces"] == 1
    assert evidence["retained_auxiliary_curves"] == 1
    assert out.read_bytes() == b"".join(row.replace(b"(#18,#20)", b"(#20)")
                                       for row in before.splitlines(True) if not row.startswith(b"#18 ="))
    assert source.read_bytes() == before
    with pytest.raises(FileExistsError):
        recover_auxiliary_step(model, source, out, report)


@pytest.mark.parametrize("fault", [
    "sheet", "missing_face", "hash", "export_error", "other_blocker", "duplicate_loss", "bad_message",
    "wrong_carrier", "chart", "moved_corner", "wrong_ring", "different_pole", "step_pole", "extra_reference",
])
def test_ambiguous_surface_bindings_leave_no_candidate(tmp_path, fault):
    model, source, out, report = _records(tmp_path)
    geo = model["geometry"]
    losses = report["decode_report"]["losses"]
    if fault == "sheet":
        geo["bodies"][0]["kind"] = "sheet"
    elif fault == "missing_face":
        report["export"]["census"]["counts"]["ADVANCED_FACE"] -= 1
    elif fault == "hash":
        report["written_outputs"][0]["sha256"] = "0" * 64
    elif fault == "export_error":
        report["export"]["losses"].append({"severity": "error"})
    elif fault == "other_blocker":
        losses[0]["code"]["value"]["code"] = "topology.invalid"
    elif fault == "duplicate_loss":
        losses *= 2
    elif fault == "bad_message":
        losses[0]["message"] = "The transferred model retains 1 unresolved curve carriers"
    elif fault == "wrong_carrier":
        geo["surfaces"][0]["source_object"]["object_id"] = "cgm-carrier:00006b"
    elif fault == "chart":
        model["native"]["catia"]["consolidated_a5_charts"][0]["sides"].pop()
    elif fault == "moved_corner":
        geo["points"][0]["position"]["z"] = 1e-8
    elif fault == "wrong_ring":
        geo["loops"][0]["boundary"]["coedges"].reverse()
    elif fault == "different_pole":
        geo["surfaces"][1]["geometry"]["value"]["poles"]["rows"][1][1]["z"] = 0.5
    else:
        raw = source.read_bytes()
        raw = (raw.replace(b"(1,1,0)", b"(1,1,1)") if fault == "step_pole"
               else raw.replace(b"PLANE('',#20)", b"PLANE('',#18)"))
        modified = tmp_path / "tampered.step"
        modified.write_bytes(raw)
        source = modified
        report["written_outputs"][0]["sha256"] = sha256(raw).hexdigest()
    assert recover_auxiliary_step(model, source, out, report) is None
    assert not out.exists()
