"""Generated closed shells with explicit orientation contradictions."""

from hashlib import sha256
import math

import pytest

from cad_skill_core.modeling3d import catia_input
from cad_skill_core.modeling3d import catia_periodic as periodic


_REPORT = {"reported_face_count": 4, "reported_body_count": 1}


def _round_disk(*, reverse=False, bad_seams=True, conflict=False, broken=False, hole=False):
    """Two disk caps joined by the outer half of a ring torus, R=4, r=1."""
    rows = []

    def add(rhs):
        rows.append(f"#{len(rows)+1} = {rhs};\n")
        return f"#{len(rows)}"

    def point(x, z):
        return add(f"CARTESIAN_POINT('',({x}.,0.,{z}.))")

    def placement(x, z, axis, ref):
        return add(f"AXIS2_PLACEMENT_3D('',{point(x,z)},{axis},{ref})")

    add("( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )")
    add("( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) )")
    add("( NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT() )")
    context = add("( GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT((#1,#2,#3)) "
                  "REPRESENTATION_CONTEXT('Context','3D') )")
    x = add("DIRECTION('',(1.,0.,0.))")
    y = add("DIRECTION('',(0.,1.,0.))")
    neg_y = add("DIRECTION('',(0.,-1.,0.))")
    z = add("DIRECTION('',(0.,0.,1.))")
    bottom = placement(0, -1, z, x)
    top = placement(0, 1, z, x)
    middle = placement(0, 0, z, x)
    points = [add(f"VERTEX_POINT('',{point(px, pz)})") for pz in (-1, 1) for px in (4, -4)]

    def arc(i, j, axis, radius):
        circle = add(f"CIRCLE('',{axis},{radius}.)")
        return add(f"EDGE_CURVE('',{points[i]},{points[j]},{circle},.T.)")

    edges = [
        arc(0, 1, bottom, 4), arc(1, 0, bottom, 4), arc(2, 3, top, 4), arc(3, 2, top, 4),
        arc(0, 2, placement(4, 0, y if bad_seams else neg_y, z), 1),
        arc(1, 3, placement(-4, 0, neg_y if bad_seams else y, z), 1),
    ]

    def boundary(indices, outer):
        oriented = [add(f"ORIENTED_EDGE('',*,*,{edges[abs(n)-1]},.{('T' if n > 0 else 'F')}.)")
                    for n in indices]
        loop = add(f"EDGE_LOOP('',({','.join(oriented)}))")
        kind = "FACE_OUTER_BOUND" if outer else "FACE_BOUND"
        return add(f"{kind}('',{loop},.T.)")

    def face(surface, indices, forward=True, inner=None):
        if reverse:
            indices = [-n for n in reversed(indices)]
        bound = boundary(indices, True)
        if inner:
            bound += "," + boundary(inner, False)
        return add(f"ADVANCED_FACE('',({bound}),{surface},.{('T' if forward else 'F')}.)")

    if hole:
        # A second group of edges on these same planar faces. Its two
        # cylindrical patches and both planar inner rings wind backwards.
        points.extend(add(f"VERTEX_POINT('',{point(px, pz)})") for pz in (-1, 1) for px in (1, -1))
        edges.extend([arc(4, 5, bottom, 1), arc(5, 4, bottom, 1),
                      arc(6, 7, top, 1), arc(7, 6, top, 1)])
        vector = add(f"VECTOR('',{z},1.)")
        for i, u in enumerate((1, -1)):
            line = add(f"LINE('',{point(u, -1)},{vector})")
            edges.append(add(f"EDGE_CURVE('',{points[4+i]},{points[6+i]},{line},.T.)"))
    faces = [
        face(add(f"PLANE('',{bottom})"), [-2, -1], conflict, [-8, -7] if hole else None),
        face(add(f"PLANE('',{top})"), [3, 4], True, [9, 10] if hole else None),
        face(add(f"TOROIDAL_SURFACE('',{middle},4.,1.)"), [1, 6, -3, -5]),
        face(add(f"TOROIDAL_SURFACE('',{middle},4.,1.)"), [2, 5, -4, 6 if broken else -6]),
    ]
    if hole:
        faces.extend([
            face(add(f"CYLINDRICAL_SURFACE('',{middle},1.)"), [7, 12, -9, -11], False),
            face(add(f"CYLINDRICAL_SURFACE('',{middle},1.)"), [8, 11, -10, -12], False),
        ])
    shell = add(f"CLOSED_SHELL('',({','.join(faces)}))")
    solid = add(f"MANIFOLD_SOLID_BREP('',{shell})")
    app = add("APPLICATION_CONTEXT('automotive design')")
    ctx = add(f"PRODUCT_CONTEXT('',{app},'mechanical')")
    product = add(f"PRODUCT('disk','disk','',({ctx}))")
    form = add(f"PRODUCT_DEFINITION_FORMATION('','',{product})")
    definition_ctx = add(f"PRODUCT_DEFINITION_CONTEXT('part definition',{app},'design')")
    definition = add(f"PRODUCT_DEFINITION('design','',{form},{definition_ctx})")
    shape = add(f"PRODUCT_DEFINITION_SHAPE('','',{definition})")
    rep = add(f"ADVANCED_BREP_SHAPE_REPRESENTATION('',({solid},{middle}),{context})")
    add(f"SHAPE_DEFINITION_REPRESENTATION({shape},{rep})")
    return ("ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('CAD model exported by cadmpeg'),'2;1');\n"
            "FILE_NAME('test','1970-01-01T00:00:00',(''),(''),'','','');\n"
            "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\nENDSEC;\nDATA;\n" + "".join(rows)
            + "ENDSEC;\nEND-ISO-10303-21;\n").encode("ascii")


@pytest.mark.parametrize(("reverse", "bad_seams"), [(True, False), (False, True), (True, True)])
def test_only_required_direction_flags_change(tmp_path, reverse, bad_seams):
    raw = _round_disk(reverse=reverse, bad_seams=bad_seams)
    revised, info = periodic._Shell(raw, 4).candidate(tmp_path / "input.step")
    assert info["reversed_bound_count"] == (4 if reverse else 0)
    assert len(info["reversed_meridian_edges"]) == (2 if bad_seams else 0)
    changes = [(a, b) for a, b in zip(raw.splitlines(), revised.splitlines(), strict=True) if a != b]
    assert len(changes) == 4 * reverse + 2 * bad_seams
    for before, after in changes:
        assert b"FACE_OUTER_BOUND(" in before or b"EDGE_CURVE(" in before
        assert after == before.replace(b",.T.);", b",.F.);")


@pytest.mark.parametrize("params", [{"bad_seams": False}, {"broken": True}, {"conflict": True}])
def test_refuse_no_proof_or_conflict(tmp_path, params):
    original = tmp_path / "input.step"
    raw = _round_disk(**params)
    original.write_bytes(raw)
    dest = tmp_path / "repaired.step"
    assert periodic.try_repair_periodic_step(original, dest, _REPORT) is None
    assert not dest.exists() and original.read_bytes() == raw


def test_solid_checks_are_mandatory_and_existing_files_are_preserved(tmp_path, monkeypatch):
    original = tmp_path / "input.step"
    raw = _round_disk()
    original.write_bytes(raw)
    dest = tmp_path / "repaired.step"
    checked = []

    def reject(step, report):
        checked.append((step, report))
        raise ValueError("invalid geometry")

    monkeypatch.setattr(catia_input, "_solid_evidence", reject)
    assert periodic.try_repair_periodic_step(original, dest, _REPORT) is None
    assert len(checked) == 1 and checked[0][1] == _REPORT
    assert not dest.exists() and original.read_bytes() == raw
    dest.write_bytes(b"existing result")
    with pytest.raises(FileExistsError):
        periodic.try_repair_periodic_step(original, dest, _REPORT)
    assert dest.read_bytes() == b"existing result"


def test_real_kernel_reads_unchanged_circles_and_all_faces(tmp_path):
    pytest.importorskip("OCP")
    original = tmp_path / "input.step"
    original.write_bytes(_round_disk())
    dest = tmp_path / "repaired.step"
    info = periodic.try_repair_periodic_step(original, dest, _REPORT)
    assert info is not None
    assert info["repair"]["original_step_sha256"] == sha256(original.read_bytes()).hexdigest()
    assert info["geometry"]["face_count"] == 4
    assert info["geometry"]["self_intersection_check"] == "passed"
    # Integrate pi*(4+sqrt(1-z^2))^2 over z in [-1,1].
    assert info["geometry"]["volume_mm3"] == pytest.approx(math.pi * (32 + 4*math.pi + 4/3))


def test_inner_feature_has_independent_winding_and_must_have_an_anchor(tmp_path):
    raw = _round_disk(hole=True, bad_seams=False)
    shell = periodic._Shell(raw, 6)
    revised, info = shell.candidate(tmp_path / "input.step")
    assert info["bound_components"] == 2 and info["planar_anchor_count"] == 4
    assert info["reversed_bound_count"] == 4
    assert revised.count(b"FACE_BOUND(") == 2
    assert revised.count(b",.F.);") == raw.count(b",.F.);") + 4
    anchors = shell.anchors()
    # Never propagate a majority orientation across a face to another loop.
    with pytest.raises(ValueError):
        shell.windings({k: v for k, v in anchors.items() if v == 1})


def test_repaired_annular_disk_volume(tmp_path):
    pytest.importorskip("OCP")
    original = tmp_path / "input.step"
    original.write_bytes(_round_disk(hole=True, bad_seams=False))
    info = periodic.try_repair_periodic_step(
        original, tmp_path / "output.step", {**_REPORT, "reported_face_count": 6},
    )
    assert info is not None
    assert info["geometry"]["volume_mm3"] == pytest.approx(math.pi * (30 + 4*math.pi + 4/3))
