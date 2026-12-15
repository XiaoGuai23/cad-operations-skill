"""Sheet geometry may repeat across revisions. View metadata and transforms can change."""

from dataclasses import replace

import pytest

from cad_skill_core.civil import sheet_packer as sp


def _section(**overrides):
    base = sp.ViewBox(
        name="section-a", title="剖面 A", world_width=2000, world_height=1000,
        preferred_scales=[50], min_scale=50, max_scale=50, margin_mm=6.25,
        world_bounds=(0, 0, 2000, 1000), anchor_hint="top_left",
        annotation_pad_mm=(2.0, 3.0, 4.0, 5.0),
    )
    return replace(base, **overrides)


def test_reused_geometry_rebuilds_labels_scale_origin_and_annotation_offsets(monkeypatch):
    splits = []
    flush = sp._flush_pending_5tuples_or_np

    def count(*args, **kwargs):
        splits.append(1)
        return flush(*args, **kwargs)

    monkeypatch.setattr(sp, "_flush_pending_5tuples_or_np", count)
    first = sp.pack_sheet_views(views=[_section()], header_reserve_mm=17.175)
    a = first.views[0]
    first.views_by_name.clear()
    splits.clear()
    revised = _section(
        name="section-b", title="剖面 B ⌀12", real_unit="cm",
        world_bounds=(500, 200, 900, 400), world_width=400, world_height=200,
        preferred_scales=[100], min_scale=100, max_scale=100,
        annotation_pad_mm=(5.0, 6.0, 1.0, 2.0),
    )
    second = sp.pack_sheet_views(views=[revised], header_reserve_mm=17.175)
    b = second.views_by_name["section-b"]
    assert first.views[0].title == "剖面 A"
    assert b.viewport_bbox_mm == a.viewport_bbox_mm
    assert b.title == revised.title and b.real_unit == "cm" and b.scale_label == "1:100"
    assert b.geom_bbox_mm[0] == pytest.approx(a.geom_bbox_mm[0] + 3)
    assert b.geom_bbox_mm[1] == pytest.approx(a.geom_bbox_mm[1] + 3)
    assert b.origin_x == pytest.approx(b.geom_bbox_mm[0] - 50)
    assert b.origin_y == pytest.approx(b.geom_bbox_mm[1] - 20)
    assert sp.verify_packed_sheet_plan(second)["passed"]
    assert not splits, "the occupied paper rectangles have not changed"


def test_scale_candidates_remain_independent_and_validate_before_reuse():
    preferences = [17, 25, 50]
    view = sp.ViewBox("elevation", 800, 400, preferred_scales=preferences, min_scale=50)
    scales = view.candidate_scale_denoms()
    assert scales == [20, 25, 50]
    scales.clear()
    assert view.candidate_scale_denoms() == [20, 25, 50]
    assert replace(view, allow_non_gb_preferred=True).candidate_scale_denoms() == [17, 25, 50, 20]
    preferences[0] = "1:40"
    assert view.candidate_scale_denoms() == [50, 25]
    preferences[0] = True
    with pytest.raises(ValueError, match="boolean"):
        view.candidate_scale_denoms()


def test_anchor_margin_paper_bounds_and_zones_invalidate_reused_placement():
    view = _section()
    before = sp.pack_sheet_views(views=[view])
    occupied = before.views[0].viewport_bbox_mm
    zones = [list(occupied)]
    after = sp.pack_sheet_views(views=[view], reserved_zones=zones)
    assert after.views[0].viewport_bbox_mm != occupied
    zones[0][:] = [0, 0, 1, 1]
    assert after.reserved_zones_mm == (occupied,)
    assert sp.pack_sheet_views(views=[view], reserved_zones=zones).views == before.views
    for plan in (
        after,
        sp.pack_sheet_views(views=[replace(view, anchor_hint="top_right")]),
        sp.pack_sheet_views(views=[replace(view, margin_mm=15)]),
        sp.pack_sheet_views(views=[view], header_reserve_mm=31.5),
        sp.pack_sheet_views(views=[view], titleblock_zone=occupied),
    ):
        assert sp.verify_packed_sheet_plan(plan)["passed"]
        assert plan.views[0].viewport_bbox_mm != occupied


def test_failed_placement_is_specific_to_the_order_and_reserved_area():
    small, large = _section(), _section(name="full", world_bounds=(0, 0, 6000, 4000))
    rect = (0.0, 0.0, 175.0, 140.0)
    title = (160.0, 0.0, 175.0, 10.0)
    cover = (0.0, 0.0, 170.0, 140.0)
    for views, expected in (((large, small), 0), ((small, large), 1)):
        args = (views, [50, 50], rect, title)
        assert sp._try_pack_at_scales_once(*args, [cover]) == (None, expected)
        placed, failed = sp._try_pack_at_scales_once(*args, [])
        assert failed == -1 and [p.name for p in placed] == [v.name for v in views]
        placed.clear()
        again, _ = sp._try_pack_at_scales_once(*args, [])
        assert len(again) == 2
