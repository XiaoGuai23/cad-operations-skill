"""Per-drawing coordinate formatting preserves decimal boundaries and entity styles."""
import json
from math import nextafter

import ezdxf

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots
from cad_skill_core.revision import dwg_ecosystem as graph


def test_graph_number_format_keeps_signed_input_equivalence_and_rounding():
    d = ezdxf.new("R2010")
    values = [0.0, -0.0, 1e-16, -1e-16, 0.0000005, -0.0000005,
              nextafter(0.0000005, 1), nextafter(0.0000005, 0)]
    line = d.modelspace().add_line((0, 0), (1, 1))
    numbers = graph._GraphNumbers()
    for x in [*values, *(i / 3 for i in range(4300)), *reversed(values)]:
        line.dxf.start = (x, -x, 1.0)
        assert numbers.point(line.dxf.start) == graph._fpt(line.dxf.start)
        assert numbers.number(x) == graph._f6(x)
    assert len(numbers) <= 4096


def test_graph_default_then_override_same_handle_and_layer():
    d = ezdxf.new("R2010")
    m = d.modelspace()
    line = m.add_line((0.0, 2.0), (3.0, 4.0))
    numbers = graph._GraphNumbers()

    def current():
        return graph._fast_entity_digest_record(line, numbers)[1]

    baseline = current()
    assert b"v2|256|0|7:BYLAYER|-1|1.000000|0|0.000000|0.000000,0.000000,1.000000|" in baseline
    for key, value in [
        ("color", 2), ("true_color", 0xABCDEF), ("lineweight", 25), ("linetype", "Continuous"),
        ("ltscale", 1.5), ("thickness", 2.0), ("invisible", 1), ("extrusion", (0, 0, -1)),
    ]:
        line.dxf.set(key, value)
        assert current() != baseline
        line.dxf.discard(key)
        assert current() == baseline
    line.dxf.end = (3.0, 4.000002)
    assert current() != baseline


def test_plot_rounding_signed_zero_overrides_and_no_shared_layer_visibility():
    d = ezdxf.new("R2010")
    d.layers.add("A路", color=7)
    m = d.modelspace()
    coords = [(0.0, -0.0), (-0.0, 0.0), (0.0005, -0.0005), (0.000499999, -0.000499999)]
    for i, (x, y) in enumerate(coords):
        attrs = {"layer": "a路"}
        if i == 1:
            attrs.update(color=3, true_color=0xF0C01A, lineweight=25)
        m.add_line((x, y), (15, 9), dxfattribs=attrs)
    m.add_circle((10, 10), 3.0)
    scene, _ = plots._try_fast_extract_modelspace_plot_scene_and_tables(d)
    primitives = scene["primitives"]
    assert len(primitives) == 5
    got = [item["d"][:2] for item in primitives[:4]]
    expected = [[round(x, 3), round(y, 3)] for x, y in coords]
    assert json.dumps(got) == json.dumps(expected)
    assert primitives[1]["rgb"] == [240, 192, 26] and primitives[1]["lw"] == 0.25
    assert "rgb" not in primitives[2] and "lw" not in primitives[2]
    d.layers.get("A路").off()
    new_scene, _ = plots._try_fast_extract_modelspace_plot_scene_and_tables(d)
    assert [item["k"] for item in new_scene["primitives"]] == ["circle"]
