"""Content invalidation and geometric parity for P&ID extraction."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import random
from threading import Barrier

import ezdxf
import pytest

from cad_skill_core.process import netlist as pn


def _pump_drawing() -> ezdxf.document.Drawing:
    doc = ezdxf.new("R2010")
    doc.layers.add("PIPE")
    block = doc.blocks.new("PUMP")
    block.add_circle((0, 0), 5)
    msp = doc.modelspace()
    ins = msp.add_blockref("PUMP", (0, 0))
    ins.add_attrib("TAG", "P-123", (0, 8))
    msp.add_line((5, 0), (55, 0), dxfattribs={"layer": "PIPE"})
    msp.add_line((56, 0), (86, 0), dxfattribs={"layer": "PIPE"})
    msp.add_text("PL-101-DN80", dxfattribs={"insert": (12, 3)})
    return doc


def test_path_replacement_same_metadata_and_nested_mutations(tmp_path: Path) -> None:
    p = tmp_path / "pump.dxf"
    _pump_drawing().saveas(p)
    expected = pn.extract_pid_netlist(ezdxf.readfile(p))
    for _ in range(3):
        observed = pn.extract_pid_netlist(p)
        assert observed == expected
        observed["components"][0]["attribs"]["TAG"] = "bad"
        observed["components"][0]["ports"][0]["xy"].clear()
        observed["nodes"][0]["handles"].clear()
        observed["nets"][0]["stream_labels"].append("bad")
    assert pn.extract_pid_netlist(p, snap_tol_mm=0.5)["net_count"] == 2
    assert pn.extract_pid_netlist(p)["net_count"] == 1

    st = p.stat()
    p.write_bytes(p.read_bytes().replace(b"P-123", b"P-345"))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert p.stat().st_size == st.st_size
    changed = pn.extract_pid_netlist(p)
    assert changed["components"][0]["tag"] == "P-345"
    assert changed == pn.extract_pid_netlist(ezdxf.readfile(p))
    assert pn.verify_pid_netlist(changed) == pn.verify_pid_netlist(p)


def test_in_memory_mapping_invalidates_on_every_normalized_input() -> None:
    doc = _pump_drawing()
    msp = doc.modelspace()
    result = pn.extract_pid_netlist(doc)
    result["components"][0]["ports"].clear()
    assert pn.extract_pid_netlist(doc)["components"][0]["ports"]
    assert pn.extract_pid_netlist(doc, snap_tol_mm=0.5)["net_count"] == 2
    assert pn.extract_pid_netlist(doc)["net_count"] == 1
    msp[0].attribs[0].dxf.text = "P-456"
    assert pn.extract_pid_netlist(doc)["components"][0]["tag"] == "P-456"
    msp[3].dxf.text = "PL-303-DN80"
    assert pn.extract_pid_netlist(doc)["nets"][0]["stream_labels"] == ["PL-303-DN80"]
    doc.blocks.get("PUMP")[0].dxf.radius = 9
    assert pn.extract_pid_netlist(doc)["components"][0]["bbox"] == [-9, -9, 9, 9]
    doc.layers.get("PIPE").dxf.linetype = "DASHED"
    result = pn.extract_pid_netlist(doc)
    assert all(c["is_instrument_signal"] for c in result["conductors"])
    msp[2].dxf.start = (60, 0)
    assert pn.extract_pid_netlist(doc)["net_count"] == 2


def test_distinct_scalings_do_not_collide_at_six_decimals() -> None:
    doc = ezdxf.new()
    doc.blocks.new("PUMP").add_line((-1000, 0), (1000, 0))
    doc.modelspace().add_blockref("PUMP", (0, 0))
    doc.modelspace().add_blockref("PUMP", (0, 100), dxfattribs={"xscale": 1.0000004})
    first, second = pn.extract_pid_netlist(doc)["components"]
    assert first["bbox"][2] == 1000
    assert second["bbox"][2] == 1000.0004


@pytest.mark.parametrize("radius,sx,sy", [(1000, 1, 1.0000004), (5e6, 3e-6, 3.9e-6)])
def test_unequal_circle_axes_keep_world_extent(radius: float, sx: float, sy: float) -> None:
    doc = ezdxf.new()
    doc.blocks.new("PUMP").add_circle((0, 0), radius)
    doc.modelspace().add_blockref("PUMP", (0, 0), dxfattribs={"xscale": sx, "yscale": sy})
    assert pn.extract_pid_netlist(doc)["components"][0]["bbox"] == [
        round(value, 6) for value in (-radius * sx, -radius * sy, radius * sx, radius * sy)
    ]


def test_concurrent_publication_and_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pn, "_FAST_DXF_FILE_CACHE", {})
    p = tmp_path / "base.dxf"
    _pump_drawing().saveas(p)
    payload = p.read_bytes()
    paths = [tmp_path / f"{i}.dxf" for i in range(pn._FAST_DXF_FILE_LIMIT + 5)]
    for i, path in enumerate(paths):
        path.write_bytes(payload.replace(b"P-123", f"P-{130 + i}".encode()))
    for path in paths[:pn._FAST_DXF_FILE_LIMIT]:
        assert pn._try_fast_load_ascii_pid_dxf(path) is not None
    gate = Barrier(4)
    original = pn._flat_entity_prefix

    def simultaneous(text: str):
        gate.wait(timeout=10)
        return original(text)

    with ThreadPoolExecutor(max_workers=4) as pool:
        with monkeypatch.context() as hooks:
            hooks.setattr(pn, "_flat_entity_prefix", simultaneous)
            docs = list(pool.map(pn._try_fast_load_ascii_pid_dxf, [p] * 4))
        assert docs[0] is not None and all(d is docs[0] for d in docs)
        assert len(pn._FAST_DXF_FILE_CACHE) == pn._FAST_DXF_FILE_LIMIT
        results = list(pool.map(pn.extract_pid_netlist, paths))
    assert len(pn._FAST_DXF_FILE_CACHE) == pn._FAST_DXF_FILE_LIMIT
    assert [r["components"][0]["tag"] for r in results] == [f"P-{130+i}" for i in range(len(paths))]


@pytest.mark.parametrize("end,nets", [(10.0, 1), (9.99999996, 2)])
def test_fit_spline_preserves_snap_boundary(tmp_path: Path, end: float, nets: int) -> None:
    p = tmp_path / "fit.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_spline([(0, 0), (3, 0), (7, 0), (end, 0)])
    msp.add_line((12, 0), (32, 0))
    doc.saveas(p)
    parsed = pn._try_fast_load_ascii_pid_dxf(p)
    assert parsed is not None
    assert parsed._msp[0].sample_spline_xy()[-1] == (end, 0.0)
    reference = pn.extract_pid_netlist(ezdxf.readfile(p), snap_tol_mm=2.0)
    assert reference["net_count"] == nets
    assert pn.extract_pid_netlist(p, snap_tol_mm=2.0) == reference


def test_fit_spline_uses_absolute_coordinates_and_independent_samples(tmp_path: Path) -> None:
    p = tmp_path / "origin.dxf"
    doc = ezdxf.new("R2010")
    for x in (0.0, 1e10):
        doc.modelspace().add_spline([(x, 0), (x + 3, 2), (x + 7, -1), (x + 10, 0)])
    doc.saveas(p)
    parsed = pn._try_fast_load_ascii_pid_dxf(p)
    assert parsed is not None
    for fast, ent in zip(parsed._msp, ezdxf.readfile(p).modelspace(), strict=True):
        for distance in (0.25, 0.01):
            expected = [(pt.x, pt.y) for pt in ent.flattening(distance=distance)]
            pts = fast.sample_spline_xy(distance)
            assert pts == expected
            pts.clear()
            assert fast.sample_spline_xy(distance) == expected


@pytest.mark.parametrize("tolerance", [None, 0.1, 1e-7, 1e-13])
def test_control_spline_respects_knot_tolerance(tmp_path: Path, tolerance: float | None) -> None:
    path = tmp_path / "control.dxf"
    doc = ezdxf.new("R2010")
    spline = doc.modelspace().add_open_spline(
        [(0, 0), (3, 5), (7, -5), (9, 1), (14, 2)],
        degree=3,
        knots=[0, 0, 0, 0, 0.4234567891234, 1, 1, 1, 1],
        dxfattribs={"layer": "PIPE"},
    )
    if tolerance is not None:
        spline.dxf.knot_tolerance = tolerance
    doc.saveas(path)
    reference = ezdxf.readfile(path)
    expected = next(iter(reference.modelspace()))
    fast = pn._try_fast_load_ascii_pid_dxf(path)
    if not hasattr(ezdxf.entities.spline, "round_knots"):
        assert fast is None
        assert pn.extract_pid_netlist(path) == pn.extract_pid_netlist(reference)
        return
    assert fast is not None
    curve = next(iter(fast.modelspace()))
    for distance in (0.25, 0.01):
        points = list(expected.flattening(distance))
        assert curve.sample_spline_xy(distance) == [(v.x, v.y) for v in points]
        assert list(curve.flattening(distance)) == points
    assert pn.extract_pid_netlist(path) == pn.extract_pid_netlist(reference)


def test_control_spline_falls_back_without_knot_rounding(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "fallback.dxf"
    doc = ezdxf.new("R2010")
    doc.modelspace().add_open_spline([(0, 0), (3, 5), (7, -5), (9, 1)], degree=3)
    doc.saveas(path)
    monkeypatch.delattr(ezdxf.entities.spline, "round_knots", raising=False)
    assert pn._try_fast_load_ascii_pid_dxf(path) is None
    assert isinstance(pn._load_dxf_doc(path), ezdxf.document.Drawing)


def test_fit_spline_with_out_of_plane_values_uses_full_parser(tmp_path: Path) -> None:
    p = tmp_path / "nonplanar.dxf"
    doc = ezdxf.new("R2010")
    doc.modelspace().add_spline([(0, 0, 0), (3, 2, 1e-5), (7, -1, 0), (10, 0, 0)])
    doc.saveas(p)
    assert pn._try_fast_load_ascii_pid_dxf(p) is None
    assert pn.extract_pid_netlist(p) == pn.extract_pid_netlist(ezdxf.readfile(p))


def test_fit_chords_are_identical_to_adaptive_flattening() -> None:
    rng = random.Random(202)
    counts = {True: 0, False: 0}
    for i in range(72):
        x0 = rng.choice([-1e6, 0., 1e6])
        y0 = rng.uniform(-1000, 1000)
        bend = rng.choice((0.05, 8., 100.))
        fit = tuple((x0 + j * 40., y0 + bend * rng.uniform(-1, 1), 0.) for j in range(3 + i % 6))
        distance = rng.choice((0.125, 0.25, 1.0))
        bs = pn.fit_points_to_cad_cv(fit)
        counts[pn._fit_base_segments(bs, distance) is not None] += 1
        expected = tuple((v.x, v.y) for v in bs.flattening(distance=distance))
        assert pn._cached_fit_spline_xy(fit, distance) == expected
    assert all(counts.values())

    # A short terminal span can cause the ordinary endpoint comparison to
    # close the interval before four steps, so defer it to the full sampler.
    tiny = ((0., 0., 0.), (100., 2., 0.), (200., 0., 0.), (200.001, 0., 0.))
    bs = pn.fit_points_to_cad_cv(tiny)
    assert pn._fit_base_segments(bs, 1.0) is None
    assert pn._cached_fit_spline_xy(tiny, 1.0) == tuple((v.x, v.y) for v in bs.flattening(distance=1.0))


@pytest.mark.parametrize("bad_code,bad_value", [("30", "1"), ("41", "0"), ("66", "3"), ("70", "2"), ("210", "0.5")])
def test_parser_rejects_invalid_or_unsupported_inserts(bad_code: str, bad_value: str) -> None:
    codes = ["5", "8", "10", "20", "2", bad_code]
    vals = ["AA", "EQUIP", "3", "4", "PUMP", bad_value]
    assert pn._build_fast_ent_slice("INSERT", codes, vals, 0, len(codes)) is None


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_flat_prefix_returns_whole_first_nonstandard_record_to_parser(tmp_path: Path, eol: str) -> None:
    p = tmp_path / "mixed.dxf"
    doc = _pump_drawing()
    msp = doc.modelspace()
    msp[0].add_attrib("SERVICE", "锅炉水", (1, 9))
    msp.add_arc((110, 0), 20, 0, 90)
    msp.add_line((110, 20), (180, 20), dxfattribs={"layer": "PIPE"})
    doc.saveas(p)
    source = p.read_text(encoding="utf-8").replace("\n", eol)
    p.write_bytes(source.encode("utf-8"))
    remaining, records, names = pn._flat_entity_prefix(source)
    assert [r.dxftype() for r in records] == ["INSERT", "LINE", "LINE", "TEXT"]
    assert names == {"PUMP"}
    assert [att.text for att in records[0].attribs] == ["P-123", "锅炉水"]
    assert f"ENTITIES{eol}  0{eol}ARC" in remaining
    assert pn.extract_pid_netlist(p) == pn.extract_pid_netlist(ezdxf.readfile(p))

    # An extra extrusion field changes the entire second LINE's meaning.
    parts = source.split(f"ENTITIES{eol}", 1)
    tail = parts[1].replace(f"  0{eol}TEXT", f"210{eol}0.5{eol}  0{eol}TEXT", 1)
    changed = parts[0] + f"ENTITIES{eol}" + tail
    remaining, records, _ = pn._flat_entity_prefix(changed)
    assert [r.dxftype() for r in records] == ["INSERT", "LINE"]
    assert f"ENTITIES{eol}  0{eol}LINE" in remaining
    p.write_bytes(changed.encode("utf-8"))
    assert pn._try_fast_load_ascii_pid_dxf(p) is None


def test_nonfinite_conductor_is_not_cached(tmp_path: Path) -> None:
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (88, 0))
    p = tmp_path / "broken.dxf"
    doc.saveas(p)
    valid = p.read_bytes()
    p.write_bytes(valid.replace(b"\n88.0", b"\nnan"))
    with pytest.raises(ValueError, match="Non-finite"):
        pn.extract_pid_netlist(p)
    p.write_bytes(valid)
    assert pn.extract_pid_netlist(p)["nets"][0]["total_length_mm"] == 88.0


def test_malformed_attrib_sequence_does_not_reuse_prior_parse(tmp_path: Path) -> None:
    p = tmp_path / "attrib.dxf"
    _pump_drawing().saveas(p)
    assert pn._try_fast_load_ascii_pid_dxf(p) is not None
    p.write_bytes(p.read_bytes().replace(b"SEQEND", b"ATTRIB"))
    assert pn._try_fast_load_ascii_pid_dxf(p) is None


def test_sparse_and_grid_topology_match_for_shuffled_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(17)
    doc = ezdxf.new()
    lines = []
    for y in range(-160, 180, 20):
        x = rng.uniform(-50, 50)
        lines.extend([
            ((x + 100, y), (x, y)),
            ((x + 68, y + 11), (x + 68, y)),
            ((x + 152, y), (x + 101, y)),
            ((x + 153.5, y), (x + 210, y)),
        ])
    rng.shuffle(lines)
    for a, b in lines:
        doc.modelspace().add_line(a, b)
    actual = pn.extract_pid_netlist(doc)
    assert any(n["is_t_junction"] for n in actual["nodes"])
    monkeypatch.setattr(pn, "_sparse_pipe_splits", lambda *args: None)
    monkeypatch.setattr(pn, "_separated_row_clusters", lambda *args: None)
    # Force fresh evaluation instead of comparing to a restored result.
    token = pn._READONLY_PARSE_SCOPE.set(True)
    try:
        reference = pn.extract_pid_netlist(doc)
    finally:
        pn._READONLY_PARSE_SCOPE.reset(token)
    assert actual == reference
    assert pn.verify_pid_netlist(actual) == pn.verify_pid_netlist(reference)


@pytest.mark.parametrize("dot", [True, False])
def test_true_crossings_still_distinguish_solder_junctions(dot: bool) -> None:
    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_line((-20, -3), (20, -3))
    msp.add_line((2, -20), (2, 20))
    if dot:
        msp.add_circle((2, -3), 0.6)
    nl = pn.extract_pid_netlist(doc)
    assert nl["net_count"] == (1 if dot else 2)
    assert bool(nl["unbridged_crossings"]) == (not dot)
    assert any(n["is_solder_junction"] for n in nl["nodes"]) == dot
