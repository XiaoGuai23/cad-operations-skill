from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def generate_plate(tmp_path: Path, instructions: str) -> dict:
    return call_mcp_tool(
        MCPWorkspaceSandbox(tmp_path),
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，" + instructions,
            "project_name": "安装板",
            "include_image_base64": False,
        },
    )


@pytest.mark.parametrize(
    ("instructions", "centers"),
    [
        ("中心钻2孔，孔径10毫米，沿水平方向对称，孔距40毫米", [(40, 40), (80, 40)]),
        ("以左下角为原点，在(30,40)钻Ø10通孔，在(90,40)钻Ø10通孔", [(30, 40), (90, 40)]),
        ("以板中心为原点，在（-30，0），（30，0）各钻Ø10通孔", [(30, 40), (90, 40)]),
        ("在(30,40)钻10毫米的通孔", [(30, 40)]),
        ("中间开一个10毫米的通孔", [(60, 40)]),
        ("中心开1个10通孔", [(60, 40)]),
        ("中心钻一个孔，孔径10毫米", [(60, 40)]),
    ],
)
def test_plate_holes_in_delivered_dxf(tmp_path: Path, instructions: str, centers: list) -> None:
    result = generate_plate(tmp_path, instructions)
    assert not result["isError"], result
    dxf = next(a["path"] for a in result["structuredContent"]["artifacts"] if a["name"] == "drawing.dxf")
    model = ezdxf.readfile(dxf).modelspace()
    front = next(
        points for outline in model.query('LWPOLYLINE[layer=="OUTLINE"]')
        if (points := outline.get_points("xy"))
        and max(x for x, y in points) - min(x for x, y in points) == pytest.approx(120)
        and max(y for x, y in points) - min(y for x, y in points) == pytest.approx(80)
    )
    ox, oy = min(x for x, y in front), min(y for x, y in front)
    circles = sorted(model.query('CIRCLE[layer=="OUTLINE"]'), key=lambda c: c.dxf.center.x)
    assert len(circles) == len(centers)
    for circle, (x, y) in zip(circles, centers):
        assert (circle.dxf.center.x - ox, circle.dxf.center.y - oy, 2 * circle.dxf.radius) == pytest.approx((x, y, 10))


@pytest.mark.parametrize("instructions", ["中心钻2孔，孔径10毫米", "在(30,40)钻通孔"])
def test_underspecified_hole_brief_blocks_dxf(tmp_path: Path, instructions: str) -> None:
    result = generate_plate(tmp_path, instructions)
    assert result["isError"]
    assert result["structuredContent"]["status"] == "blocked_by_spec_validation"
    assert result["structuredContent"]["artifacts"] == []
