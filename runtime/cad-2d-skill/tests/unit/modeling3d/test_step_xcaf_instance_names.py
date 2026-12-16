"""Native and fallback instance names must describe the same positioned occurrence."""

import re

import pytest

from cad_skill_core.modeling3d import step_xcaf
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import ExtrudePolygon3D


@pytest.mark.parametrize("encoding", ["escaped", "raw"])
def test_occurrence_name_is_independent_of_entity_number_and_relationship_id(tmp_path, encoding):
    part = build_solid_mesh(ExtrudePolygon3D(
        kind="extrude_polygon", outer_loop=[(0, 0), (5, 0), (5, 2), (0, 2)], height=3, source_id="sample",
    ))
    path = step_xcaf.export_xcaf_step_assembly(
        tmp_path / "names.step", root_name="主轴",
        parts={"轴承": {"mesh": part}},
        subassemblies={"轴组": [
            {"target": "轴承", "instance_name": "后端轴承", "translation": (0, 0, 40)},
            {"target": "轴承", "instance_name": "前端轴承", "translation": (0, 0, 10)},
        ]},
        root_occurrences=[
            {"target": "轴组", "instance_name": "轴承组", "translation": (0, 0, 2)},
            {"target": "轴承", "instance_name": "#373", "translation": (0, 0, 100)},
        ],
    )
    # Make numeric entity labels sparse, leaving the quoted instance '#373'
    # untouched. Duplicate relationship IDs cannot determine instance names.
    raw = path.read_text(encoding="utf-8")
    raw = re.sub(r"(?<!')#(\d+)", lambda m: f"#{7 * int(m[1]) + 3}", raw)
    raw = raw.replace("'NAUO_1'", "'dup'").replace("'NAUO_2'", "'dup'")
    if encoding == "raw":
        for name in ("后端轴承", "前端轴承", "轴承组"):
            raw = raw.replace(step_xcaf._encode_step_string(name), name)
    path.write_text(raw, encoding="utf-8")
    native = step_xcaf.read_step_xcaf_assembly(path)
    fallback = step_xcaf._read_step_pure_python_fallback(path)
    if step_xcaf._is_xcaf_ocp_available():
        assert native["engine"] == "ocp_xcaf"
    for result in (native, fallback):
        assert {item["path"]: item["world_transform_4x4"][2][3]
                for item in result["occurrences"]} == {
            "主轴/轴承组/后端轴承": 42, "主轴/轴承组/前端轴承": 12, "主轴/#373": 100,
        }
