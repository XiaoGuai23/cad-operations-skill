"""Flange brief interpretation, source attribution and publication boundaries."""

import json
from math import dist

import ezdxf
import pytest

from cad_skill_core.documents import compile_spec_from_files, extract_sources
from cad_skill_core.pipeline import PipelineOptions, run_task


_ORIGINAL = "4 个直径 12 mm 的均布通孔"


def _compile(tmp_path, clause, *, pitch=104, **kwargs):
    brief = tmp_path / "flange.md"
    brief.write_text(
        "# 法兰 P2026\n外径 140 mm，内孔直径 46 mm，厚度 18 mm，"
        f"螺栓孔节圆直径 {pitch} mm，{clause}。材料 45钢。\n",
        encoding="utf-8",
    )
    return compile_spec_from_files(
        [brief], enable_preferences=False, output_path=tmp_path / "spec.json", **kwargs,
    )


@pytest.mark.parametrize(("clause", "count"), [
    (_ORIGINAL, 4),
    ("均布 4 个直径 12 mm 的通孔", 4),
    ("4-Φ12 均布", 4),
    ("螺栓孔数 4 个，孔径 12 mm，均布", 4),
    ("均布 6 个直径 12 mm 的通孔", 6),
    ("六个直径 1.2 厘米的均匀分布通孔", 6),
    ("4 处 Ø12 毫米的均布通孔", 4),
    ("4-Φ12 均布，螺栓孔分布圆直径 104 mm，适配 M10 螺栓", 4),
    ("均布 4 个直径 12 mm 的通孔，厚度 18 mm，无沉孔", 4),
    ("4-Φ12 均布，M10 螺栓，外径 140±1 内孔 46", 4),
    ("4-Φ12 均布，内孔 46±0.2 mm，厚度 18 mm", 4),
    ("4-Φ12 均布，孔径 12±0.1 mm，无定位销孔", 4),
    ("4-Φ12 均布，螺栓孔数 4 个，安装孔径 12 mm，未注倒角 1×45°", 4),
    ("均布 4 个直径 12 mm 的通孔，首孔角度 0°", 4),
    ("4-Φ12 均布，另注明孔径 12 mm，孔距角 90°", 4),
    ("4-Φ12 均布，首孔位于水平中心线上", 4),
])
def test_flange_equivalent_clauses_keep_user_dimensions_and_sources(tmp_path, clause, count):
    spec = _compile(tmp_path, clause)
    assert spec.validation.readiness == "fit_ready"
    expected = dict(outer_diameter=140, bore_diameter=46, thickness=18,
                    bolt_circle_diameter=104, hole_diameter=12, hole_count=count)
    assert {k: spec.geometry.parameters[k] for k in expected} == expected
    source = next(f for f in extract_sources([tmp_path / "flange.md"]) if clause in f.text)
    params = {p.name: p for p in spec.validation.parameter_provenance}
    for name, unit in (("hole_count", "个"), ("hole_diameter", "mm")):
        param = params[name]
        assert param.origin == "user_specified" and param.unit == unit
        assert param.source_id == source.id[:16] and param.source_locator == source.locator
        assert param.source_file == "flange.md"


@pytest.mark.parametrize("count", [4, 6])
def test_flange_reordered_holes_reopen_on_pitch_circle(tmp_path, count):
    _compile(tmp_path, _ORIGINAL.replace("4", str(count)))
    task = tmp_path / "task"
    result = run_task(tmp_path / "spec.json", task, options=PipelineOptions(run_autocad=False))
    assert result.status == "partial"
    circles = ezdxf.readfile(task / "output" / "drawing.dxf").modelspace().query("CIRCLE")
    center, = [c.dxf.center for c in circles if c.dxf.radius == 70]
    holes = [c.dxf.center for c in circles if c.dxf.radius == 6]
    assert len(holes) == count
    assert [dist(p, center) * 2 for p in holes] == pytest.approx([104] * count)
    assert any((p.x - center.x, p.y - center.y) == pytest.approx((52, 0)) for p in holes)


@pytest.mark.parametrize("clause", [
    "4-Φ12 或 Φ14 均布",
    "螺栓孔数 4 个，孔径 12 或 14 mm，均布",
    "4-Φ12 均布，孔径 12 至 14 mm",
    "4-Φ12 均布，螺栓孔直径 12 或 14 mm",
    "4-Φ12 均布，首孔与水平轴夹角 45°",
    "4-Φ12 均布，首孔与水平轴夹角",
    "4-Φ12 均布，第一个孔从 30 度开始",
    "4-Φ12 均布，起始角为 22.5°",
    "4-Φ12 均布，首孔相对基准 A 转 45°",
    "4-Φ12 均布，另有 2 个定位销孔 Φ6",
    "4-Φ12 均布，2 个 Φ6 定位孔",
    "4-Φ12 均布，另加 4-Φ12",
    "4-Φ12 + 4-Φ12",
    "4-Φ12 均布，另 4-Φ12",
    "4-Φ12 均布，均布四个直径12或14 mm通孔",
    "4-Φ12 均布，第二组 4-Φ12 均布",
    "4-Φ12 均布，另开 2 个直径 6 mm 的通孔",
    "内外两圈各 4-Φ12 均布",
])
def test_flange_unsupported_pattern_cannot_leave_partial_geometry(tmp_path, clause):
    spec = _compile(tmp_path, clause)
    assert spec.validation.readiness == "incomplete"
    assert spec.validation.missing
    assert not spec.geometry.entities


@pytest.mark.parametrize("answer", [{"confirmed_parameters": {"hole_diameter": 14}}, {"supplemental_text": "孔径 14 mm"}])
@pytest.mark.parametrize("clause", [
    "螺栓孔数 4 个，孔径 12 或 14 mm，均布",
    "均布四个直径 12 或 14 mm 的通孔",
    "4 个直径 12 或 14 的均布通孔",
])
def test_flange_diameter_clarification_replaces_choice_without_guessing(tmp_path, answer, clause):
    unresolved = _compile(tmp_path, clause)
    assert "hole_diameter" not in unresolved.geometry.parameters
    assert unresolved.geometry.parameters["hole_count"] == 4
    spec = _compile(tmp_path, clause, **answer)
    assert spec.validation.readiness == "fit_ready"
    holes = [e for e in spec.geometry.entities if e.kind == "circular" and e.radius == 7]
    assert {tuple(e.center) for e in holes} == {(52, 0), (-52, 0), (0, 52), (0, -52)}


@pytest.mark.parametrize(("count", "start", "valid"), [(4, 45, False), (8, 45, True), (6, 90, False), (4, 90, True)])
def test_flange_start_angle_must_match_an_actual_hole(tmp_path, count, start, valid):
    spec = _compile(tmp_path, f"{count}-Φ12 均布，首孔角度 {start}°")
    assert spec.validation.readiness == ("fit_ready" if valid else "incomplete")
    assert bool(spec.geometry.entities) == valid


@pytest.mark.parametrize("clause", [
    "1 个直径 12 mm 的均布通孔",
    "均布 1 个直径 12 mm 的通孔",
    "2.4-Φ12 均布",
    "2.4 个直径 12 mm 的均布通孔",
    "4 或 6 个直径 12 mm 的均布通孔",
    "至少 4 个直径 12 mm 的均布通孔",
    "均布 4 或 6 个直径 12 mm 的通孔",
    "均布四至六个直径 12 mm 的通孔",
    "至少 4 个直径 12 mm 的通孔",
    "4 或 6-Φ12 均布",
    "螺栓孔数 4 或 6 个，孔径 12 mm，均布",
    "螺栓孔数 4.5 个，孔径 12 mm，均布",
    "均布 4 个直径 12 mm 的通孔（螺纹 M14）",
    "均布 4 个直径 12 mm 的通孔，沉孔直径 16 mm 深 6 mm",
    "4-Φ12 均布盲孔，深 10 mm",
    "4-Φ12 均布，孔深 10 mm",
    "4-Φ12 均布，攻 M14",
    "4-Φ12 均布（M14）",
    "4-Φ12/Φ18深6",
    "沉孔 4-Φ18 深 6，均布 4-Φ12",
    "螺栓孔数 4 个，孔径 12 mm，锪孔直径 16 mm 深 6 mm",
    "4 个直径 12 mm 的均布沉孔",
    "4 个直径 12 mm 的均布沉头孔",
    "均布 4 个直径 12 mm 的沉头孔",
    "4 个直径 12 mm 的均布螺纹孔",
    "4 个直径 12 mm 的均布盲孔",
    "4 个直径 12 mm 的均布通孔（螺纹 M14）",
    "4 个直径 12 mm 的均布通孔，沉孔直径 16 mm 深 6 mm",
    "4 个 M12 的均布通孔",
    "螺栓孔：4×M12",
    "盲孔数 4，盲孔径 12 mm",
    "中心开 1 个直径 46 mm 的通孔",
    "4 个直径 12 mm 的均布中心通孔",
    "4 个均布通孔",
    "直径 12 mm 的均布通孔",
])
def test_flange_special_or_ambiguous_holes_cannot_supply_plain_bolt_pattern(tmp_path, clause):
    spec = _compile(tmp_path, clause)
    assert spec.validation.readiness == "incomplete"
    assert spec.validation.missing
    assert not spec.geometry.entities


@pytest.mark.parametrize("supplement", [
    "均布 4 或 6 个直径 12 mm 的通孔", "沉孔直径 16 mm 深 6 mm", "首孔角度 45°", "另加 2 个定位销孔", "孔径 12 或 14 mm",
])
def test_flange_supplement_cannot_hide_unresolved_pattern(tmp_path, supplement):
    spec = _compile(tmp_path, _ORIGINAL, supplemental_text=supplement)
    assert spec.validation.readiness == "incomplete"
    assert spec.validation.missing
    assert not spec.geometry.entities


@pytest.mark.parametrize("answer", [{"confirmed_parameters": {"hole_count": 4}}, {"supplemental_text": "孔数 4 个"}])
@pytest.mark.parametrize("clause", ["均布 4 或 6 个直径 12 mm 的通孔", "4 或 6 个直径 12 mm 的均布通孔"])
def test_flange_count_clarification_reuses_explicit_diameter(tmp_path, answer, clause):
    spec = _compile(tmp_path, clause, **answer)
    assert spec.validation.readiness == "fit_ready"
    assert spec.geometry.parameters["hole_count"] == 4
    assert spec.geometry.parameters["hole_diameter"] == 12


def test_flange_center_hole_does_not_supply_pitch_circle(tmp_path):
    brief = tmp_path / "center.md"
    brief.write_text(f"# 法兰\n外径 140，中心开一个直径 46 mm 的通孔，厚度 18，{_ORIGINAL}", encoding="utf-8")
    spec = compile_spec_from_files([brief], enable_preferences=False)
    assert spec.geometry.parameters["bore_diameter"] == 46
    assert any("bolt_circle_diameter" in m for m in spec.validation.missing)
    assert not spec.geometry.entities


@pytest.mark.parametrize("clause", [
    "4-Φ12 分布圆直径 104 mm", "4-Φ12 节圆 104", "4-Φ12 均布在 Φ104 分布圆上", "Φ104 分布圆 4-Φ12",
])
def test_flange_adjacent_hole_diameter_does_not_supply_pitch_circle(tmp_path, clause):
    brief = tmp_path / "adjacent.md"
    brief.write_text(f"# 法兰\n外径 140，内径 46，厚度 18，{clause}。材料 45钢。", encoding="utf-8")
    spec = compile_spec_from_files([brief], enable_preferences=False)
    assert spec.validation.readiness == "fit_ready"
    assert spec.geometry.parameters["bolt_circle_diameter"] == 104
    assert spec.geometry.parameters["hole_diameter"] == 12


def test_flange_counterbore_circle_cannot_supply_pitch_circle(tmp_path):
    brief = tmp_path / "counterbore.md"
    brief.write_text("# 法兰\n外径 140，内径 46，厚度 18，沉孔分布圆直径 104 mm，4-Φ12 均布。", encoding="utf-8")
    spec = compile_spec_from_files([brief], enable_preferences=False)
    assert spec.validation.readiness == "incomplete"
    assert "bolt_circle_diameter" not in spec.geometry.parameters
    assert not spec.geometry.entities


def test_flange_explicit_confirmation_resolves_count_and_records_origin(tmp_path):
    spec = _compile(tmp_path, _ORIGINAL + "，孔数 6 个", confirmed_parameters={"hole_count": 6})
    assert spec.validation.readiness == "fit_ready"
    assert spec.geometry.parameters["hole_count"] == 6
    count = next(p for p in spec.validation.parameter_provenance if p.name == "hole_count")
    assert count.source_locator == "confirmed_parameters.hole_count"


@pytest.mark.parametrize(("clause", "pitch", "supplement"), [
    ("均布 4 个直径 12 mm 的通孔，孔数 6 个", 104, None),
    (_ORIGINAL + "，孔数 6 个", 104, None),
    ("孔数 6 个\n4 个直径 12 mm 的通孔", 104, None),
    ("", 104, _ORIGINAL + "，孔数 6 个"),
    (_ORIGINAL, 44, None),
])
def test_flange_conflict_cannot_publish_even_with_candidate_entities(tmp_path, clause, pitch, supplement):
    spec = _compile(tmp_path, clause, pitch=pitch, supplemental_text=supplement)
    assert spec.validation.readiness == "incomplete"
    assert not spec.validation.missing
    if pitch == 44:
        assert any("geometric constraint" in c for c in spec.validation.conflicts)
    else:
        assert any("hole_count" in c and "4" in c and "6" in c for c in spec.validation.conflicts)
        assert spec.geometry.entities
    task = tmp_path / "task"
    result = run_task(tmp_path / "spec.json", task, options=PipelineOptions(run_autocad=False))
    assert result.status == "failed"
    audit = json.loads(result.audit_path.read_text(encoding="utf-8"))
    assert any(issue["code"] == "SPEC_CONFLICT" for issue in audit["issues"])
    assert not list(task.rglob("*.dxf"))


def test_flange_conflicts_block_both_brief_and_compiled_mcp_inputs(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    spec = _compile(tmp_path, _ORIGINAL + "，孔数 6 个")
    sandbox = MCPWorkspaceSandbox(tmp_path)
    for args in ({"markdown_brief": (tmp_path / "flange.md").read_text(encoding="utf-8")},
                 {"spec": spec.model_dump(mode="json")}):
        result = call_mcp_tool(sandbox, "cad_generate_mechanical_2d", args)
        assert result["isError"]
        payload = result["structuredContent"]
        assert payload["status"] == "blocked_by_spec_validation"
        assert payload["drawing_readiness"] == "incomplete" and not payload["artifacts"]
    assert not list(sandbox.tasks_root.rglob("*.dxf"))
