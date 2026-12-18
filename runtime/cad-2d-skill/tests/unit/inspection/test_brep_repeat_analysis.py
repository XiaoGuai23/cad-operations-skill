"""Repeated B-Rep checks must agree with a fresh analysis after edits."""

from copy import deepcopy
import sys
from unittest.mock import patch

import pytest

from cad_skill_core.inspection import brep_dfm as dfm


pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS_Compound
from OCP.gp import gp_Pnt, gp_Trsf, gp_Vec


def test_repeat_isolates_nested_reports_and_checks_every_option():
    shape = BRepPrimAPI_MakeBox(0.75, 10.0, 10.0).Shape()
    with (
        patch.object(dfm._last_brep, "entry", None, create=True),
        patch.object(dfm, "_analyze_with_ocp_brep", wraps=dfm._analyze_with_ocp_brep) as solve,
    ):
        first = dfm.analyze_brep_dfm(shape)
        expected = deepcopy(first)
        first["violations"][0]["witness_points_mm"][0][0] = -500.0
        second = dfm.analyze_brep_dfm(shape)
        assert second == expected
        second["remediation_patches"][0]["geometry_hint"].clear()
        assert dfm.analyze_brep_dfm(shape) == expected
        assert solve.call_count == 1

        options = {}
        for key, value in [
            ("min_floor_mm", 1.75),
            ("max_hole_ld", 8.0),
            ("min_internal_radius_mm", 0.8),
            ("tool_axis", (1.0, 0.0, 0.0)),
            ("min_wall_mm", 0.5),
        ]:
            options[key] = value
            report = dfm.analyze_brep_dfm(shape, **options)
            assert solve.call_count == 1 + len(options)
        assert report["passed"]


def test_moving_shape_and_editing_children_in_place_invalidates_results():
    shape = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(shape)
    builder.Add(shape, BRepPrimAPI_MakeBox(0.75, 10.0, 10.0).Shape())
    original = dfm.analyze_brep_dfm(shape)
    shift = gp_Trsf()
    shift.SetTranslation(gp_Vec(5.0, 0.0, 0.0))
    shape.Move(TopLoc_Location(shift))
    moved = dfm.analyze_brep_dfm(shape)
    old_x = original["violations"][0]["witness_points_mm"][0][0]
    assert moved["violations"][0]["witness_points_mm"][0][0] == old_x + 5.0

    builder.Add(shape, BRepPrimAPI_MakeBox(gp_Pnt(30.0, 0.0, 0.0), 0.7498, 10.0, 10.0).Shape())
    edited = dfm.analyze_brep_dfm(shape)
    assert edited["measured_min_wall_mm"] == 0.7498
    assert edited["violation_count"] == 2
    with (
        patch.dict(sys.modules, {"OCP.BinTools": None}),
        patch.object(dfm, "_analyze_with_ocp_brep", wraps=dfm._analyze_with_ocp_brep) as solve,
    ):
        assert dfm.analyze_brep_dfm(shape) == edited
        assert solve.call_count == 1


def test_orientation_face_order_and_submicron_edits_match_fresh_analysis():
    first = BRepPrimAPI_MakeBox(0.75, 10.0, 10.0).Shape()
    smaller = BRepPrimAPI_MakeBox(0.7498, 10.0, 10.0).Shape()
    second = BRepPrimAPI_MakeBox(gp_Pnt(30.0, 0.0, 0.0), 0.7498, 10.0, 10.0).Shape()

    def compound(left, right):
        builder = BRep_Builder()
        group = TopoDS_Compound()
        builder.MakeCompound(group)
        builder.Add(group, left)
        builder.Add(group, right)
        return group

    for before, after in [
        (first, first.Reversed()),
        (first, smaller),
        (compound(first, second), compound(second, first)),
    ]:
        original = dfm.analyze_brep_dfm(before)
        changed = dfm.analyze_brep_dfm(after)
        assert changed != original
        with patch.object(dfm, "_brep_snapshot", return_value=None):
            assert changed == dfm.analyze_brep_dfm(after)
