"""Offline, evidence-preserving import of a bounded subset of CATIA V5 files."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Iterator

from cad_skill_core.revision.common import sha256_file

from .catia_product import _PART_TAG, _PRODUCT_TAG


# Only this tested standalone CLI is admitted. Do not look up executables on
# PATH, in client-supplied directories, or next to the input document.
_READER_SHA256 = "30b6f5bb9c7b944d08cce61fcfc34db73b9cf648600abc796989345589ab19bf"
_MAX_PART_BYTES = 256 * 1024 * 1024
_MAX_STEP_BYTES = 512 * 1024 * 1024
_MAX_REPORT_BYTES = 32 * 1024 * 1024
_HISTORY_ONLY = {"history.object-records-unresolved", "history.modeling-scope-unresolved"}


def _cadmpeg_executable() -> Path:
    configured = os.environ.get("CAD_SKILL_CADMPEG_EXE", "").strip()
    if configured:
        exe = Path(configured)
        if not exe.is_absolute():
            raise ValueError("CAD_SKILL_CADMPEG_EXE must be an absolute path")
    else:
        here = Path(__file__).resolve().parent
        root = next((p for p in here.parents if p / "runtime/cad-2d-skill/src/cad_skill_core/modeling3d" == here), None)
        if root is None or not (root / "pyproject.toml").is_file():
            raise RuntimeError("请指定已验证的 cadmpeg 0.7.8 程序 CAD_SKILL_CADMPEG_EXE，或提供配套 STEP。")
        exe = root / "output/tools/cad-operations/cadmpeg-0.7.8/cadmpeg.exe"
    if not exe.is_file():
        raise RuntimeError("未找到离线 CATPart 读取器 cadmpeg 0.7.8，请提供配套 STEP 或配置 CAD_SKILL_CADMPEG_EXE。")
    exe = exe.resolve(strict=True)
    if exe.suffix.lower() != ".exe" or sha256_file(exe) != _READER_SHA256:
        raise ValueError("CATPart 读取器与已验证的 cadmpeg 0.7.8 文件不一致，已停止运行。")
    return exe


def _bounded_file(path: Path, limit: int) -> None:
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError(f"Missing, empty, linked or oversized {path.suffix} file (limit {limit // 2**20} MiB)")


def _validate_part(path: Path) -> None:
    _bounded_file(path, _MAX_PART_BYTES)
    with path.open("rb") as stream:
        header = stream.read(16)
        if len(header) < 16 or header[:8] != b"V5_CFV2\0":
            raise ValueError("Expected a native V5_CFV2 CATPart container")
        directory, size = struct.unpack(">II", header[8:])
        if directory < 16 or directory + size != path.stat().st_size or size < 12:
            raise ValueError("Unsupported or truncated CATPart directory")
        stream.seek(-12, os.SEEK_END)
        if stream.read(12) != struct.pack(">I", size) + b"CB__END\0":
            raise ValueError("Invalid CATPart directory trailer")
        stream.seek(16)
        found_part = False
        overlap = max(len(_PART_TAG), len(_PRODUCT_TAG)) - 1
        tail = b""
        while stream.tell() < directory:
            chunk = stream.read(min(directory - stream.tell(), 1024 * 1024))
            if not chunk:
                raise ValueError("Truncated CATPart data")
            # Reject ambiguous containers even if the first marker was valid.
            window = tail + chunk
            if _PRODUCT_TAG in window:
                raise ValueError("Conflicting CATPart and CATProduct document type records")
            found_part = found_part or _PART_TAG in window
            tail = window[-overlap:]
    if not found_part:
        raise ValueError("Missing CATPart document type record")


def _validate_step(path: Path) -> str:
    _bounded_file(path, _MAX_STEP_BYTES)
    with path.open("rb") as stream:
        header = stream.read(256).removeprefix(b"\xef\xbb\xbf").lstrip()
        if not header.startswith(b"ISO-10303-21;"):
            raise ValueError("Expected ISO-10303-21 STEP data")
    return sha256_file(path)


class _UnresolvedTopology(ValueError):
    """A matching reader report with loss records, never a malformed envelope."""

    def __init__(self, data: dict, blocked: set):
        self.data = data
        super().__init__("CATPart 存在无法确认的几何或拓扑，已停止转换。 " + ", ".join(sorted(blocked)))


def _conversion_report(path: Path, step_hash: str) -> dict[str, Any]:
    _bounded_file(path, _MAX_REPORT_BYTES)
    try:
        data = json.loads(path.read_bytes())
        result, export, check = data["decode_report"], data["export"], data["check_report"]
        output, = data["written_outputs"]
        if (data["command"] != "convert" or data["status"] != "ok" or data.get("refusal")
                or data["generator"].split("+")[0] != "cadmpeg 0.7.8"
                or result["transfer"]["geometry_transferred"] is not True
                or output["path"] != "converted.step" or output["kind"] != "cad" or output["sha256"] != step_hash):
            raise ValueError("CATPart 转换报告与 STEP 输出不一致。")
        losses = Counter()
        blocked = set()
        for loss in [*result["losses"], *export["losses"]]:
            value = loss["code"]["value"]
            code = value["code"]
            if loss["severity"] == "info":
                continue
            losses[code] += 1
            if loss["severity"] != "warning" and not (
                loss["severity"] == "blocking" and value["namespace"] == "catia" and code in _HISTORY_ONLY
            ):
                blocked.add(code)
        findings = Counter(item["severity"] for item in check["findings"])
        if findings.keys() - {"warning", "info"}:
            raise ValueError("CATPart 存在无法确认的几何或拓扑，已停止转换。")
        if blocked:
            raise _UnresolvedTopology(data, blocked)
        counts = check["entity_counts"]
        exported = export["census"]["counts"]
        if (type(exported.get("ADVANCED_FACE")) is not int or type(exported.get("MANIFOLD_SOLID_BREP")) is not int
                or type(counts["faces"]) is not int or counts["faces"] <= 0 or counts["faces"] != exported.get("ADVANCED_FACE")
                or type(counts["bodies"]) is not int or counts["bodies"] <= 0
                or counts["bodies"] != exported.get("MANIFOLD_SOLID_BREP")):
            raise ValueError("CATPart 的面或实体数量与导出的 STEP 不一致，可能存在缺面或开放曲面。")
        return {
            "reader": data["generator"], "reader_sha256": _READER_SHA256,
            "reported_face_count": counts["faces"], "reported_body_count": counts["bodies"],
            "loss_counts": dict(losses), "finding_counts": dict(findings),
        }
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("CATPart 转换报告不完整，无法验证转换结果。") from exc


def _region_topology(solid) -> list[int]:
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_VERTEX
    from OCP.TopExp import TopExp
    from OCP.TopTools import TopTools_IndexedMapOfShape
    from OCP.TopoDS import TopoDS

    def table(kind):
        items = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(solid, kind, items)
        return items

    if table(TopAbs_SHELL).Extent() != 1:
        raise ValueError("CATPart 恢复后实体壳的数量发生变化。")
    edges = table(TopAbs_EDGE)
    # OCCT may add a zero-length topological edge at a sphere/cone pole.
    count = sum(not BRep_Tool.Degenerated_s(TopoDS.Edge_s(edges.FindKey(i))) for i in range(1, edges.Extent() + 1))
    return [table(TopAbs_FACE).Extent(), count, table(TopAbs_VERTEX).Extent()]


def _check_disjoint_regions(solids: list) -> int:
    """A shared boundary is allowed, a common solid or a nested region is not."""
    from itertools import combinations
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopTools import TopTools_ListOfShape

    if len(solids) > 16:
        raise ValueError("CATPart 独立区域数量超过离线交叠检查预算。")
    pairs = 0
    for left, right in combinations(solids, 2):
        check = BRepAlgoAPI_Common()
        arguments, tools = TopTools_ListOfShape(), TopTools_ListOfShape()
        arguments.Append(left)
        tools.Append(right)
        check.SetArguments(arguments)
        check.SetTools(tools)
        check.SetNonDestructive(True)
        check.Build()
        if (not check.IsDone() or check.Shape().IsNull()
                or TopExp_Explorer(check.Shape(), TopAbs_SOLID).More()):
            raise ValueError("CATPart 的独立实体发生体积交叠或无法核实。")
        pairs += 1
    return pairs


def _solid_evidence(step: Path, report: dict[str, Any] | None = None) -> dict[str, Any]:
    from .step_brep import read_step
    from .step_integrity import validate_step_shape, validate_step_source

    validate_step_source(step)
    shape = validate_step_shape(read_step(step))
    from OCP.Bnd import Bnd_Box
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Check
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    box = Bnd_Box()
    body_count = face_count = 0
    expected = (report or {}).get("expected_region_topology")
    observed, regions = [], []
    solids = TopExp_Explorer(shape, TopAbs_SOLID)
    while solids.More():
        solid = solids.Current()
        # A topologically closed solid can still cross itself and yield a
        # plausible bounding box with a radically wrong net volume.
        check = BRepAlgoAPI_Check(solid, True, True)
        if not check.IsValid():
            reasons = Counter(str(item.GetCheckStatus()).split(".")[-1] for item in check.Result())
            raise ValueError(f"STEP 实体存在自相交或无效边，已停止转换。{dict(reasons)}")
        body_count += 1
        if expected is not None:
            observed.append(_region_topology(solid))
            regions.append(solid)
        BRepBndLib.AddOptimal_s(solid, box, False, False)
        faces = TopExp_Explorer(solid, TopAbs_FACE)
        while faces.More():
            face_count += 1
            faces.Next()
        solids.Next()
    if expected is not None and sorted(observed) != expected:
        raise ValueError("CATPart 恢复前后各实体的面、边或顶点数量不一致。")
    region_pairs = _check_disjoint_regions(regions) if len(regions) > 1 else 0
    if (not body_count or report is not None and (
            body_count != report["reported_body_count"] or face_count != report["reported_face_count"])
            or box.IsVoid() or box.IsOpen() or not all(math.isfinite(n) for n in box.Get())):
        raise ValueError("CATPart 实体、面数或边界复核失败。")
    mass, surface = GProp_GProps(), GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, mass, 1e-7, True)
    BRepGProp.SurfaceProperties_s(shape, surface, 1e-7)
    center = list(mass.CentreOfMass().Coord())
    if (not all(math.isfinite(n) for n in [mass.Mass(), surface.Mass(), *center])
            or mass.Mass() <= 0 or surface.Mass() <= 0):
        raise ValueError("STEP contains invalid mass properties")
    return {**({"region_topology": sorted(observed), "checked_region_pairs": region_pairs} if observed else {}),
            "solid_count": body_count, "face_count": face_count, "volume_mm3": mass.Mass(),
            "surface_mm2": surface.Mass(), "centroid_mm": center,
            "bbox_mm": list(box.Get()), "self_intersection_check": "passed", "engine": "OpenCASCADE"}


def _compare_reference(geometry: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    """Screen gross transfer defects. This is not a profile or tolerance certification."""
    def delta(key: str) -> float:
        return max(abs(a - b) for a, b in zip(geometry[key], reference[key], strict=True))

    limits = {"bbox_delta_mm": 0.02, "centroid_delta_mm": 0.02, "volume_relative": 1e-4, "surface_relative": 1e-4}
    differences = {
        "bbox_delta_mm": delta("bbox_mm"), "centroid_delta_mm": delta("centroid_mm"),
        "volume_relative": abs(geometry["volume_mm3"] / reference["volume_mm3"] - 1.0),
        "surface_relative": abs(geometry["surface_mm2"] / reference["surface_mm2"] - 1.0),
    }
    failed = [f"{key}={value:.6g}" for key, value in differences.items()
              if not math.isfinite(value) or value > limits[key]]
    if geometry["solid_count"] != reference["solid_count"]:
        failed.append("solid_count")
    if failed:
        raise ValueError("CATPart 与参考 STEP 的几何量不一致，未发布结果。 " + ", ".join(failed))
    return {"status": "metrics_match", "limits": limits, "differences": differences,
            "reference_geometry": reference, "geometry_equivalence_verified": False}


def _screen_part_reference(reference: Path | str, geometry: dict[str, Any], native_step: Path) -> dict[str, Any]:
    from .catia_surface import check_surface_samples
    from .projected_assembly import inspect_projected_assembly

    path = Path(reference).expanduser().resolve(strict=True)
    if path.suffix.lower() not in {".step", ".stp"}:
        raise ValueError("Expected a STEP/STP reference part")
    digest = _validate_step(path)
    staged = native_step.parent / "reference.step"
    shutil.copyfile(path, staged)
    if _validate_step(staged) != digest:
        raise ValueError("Reference STEP changed during import")
    if inspect_projected_assembly(staged) is not None:
        raise ValueError("A single CATPart requires a single-part STEP reference")
    metrics = _compare_reference(geometry, _solid_evidence(staged))
    # A mirrored pattern can preserve all aggregate measures, including the
    # centroid. Check local geometry in both directions in the original frame.
    samples = check_surface_samples(native_step, staged)
    if sha256_file(path) != digest:
        raise ValueError("Reference STEP changed during comparison")
    return {"reference_sha256": digest, **metrics, "surface_check": samples}


class _StrictExportRefused(ValueError):
    """The reader failed with a report. Its refusal must be checked before any second pass."""


def _run_reader(exe: Path, stage: Path, args: list[str]) -> None:
    from cad_skill_core.cad_drivers.native_ops import _minimal_cli_tool_env

    try:
        completed = subprocess.run(
            [str(exe), *args], cwd=stage, timeout=90, check=False, env=_minimal_cli_tool_env(stage, exe),
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("CATPart 读取器运行失败或超时，请提供配套 STEP。") from exc
    if completed.returncode != 0:
        error = ValueError
        if (completed.returncode == 1 and args[:2] == ["convert", "part.CATPart"]
                and (stage / "map.json").is_file() and not (stage / "converted.step").exists()):
            error = _StrictExportRefused
        raise error("离线读取器无法可靠转换此 CATPart，请提供同版本 STEP。")


def _report_values(report: dict) -> dict:
    """Expose the same record identifiers and coordinates to Python, MCP and HTTP."""
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("CATPart 转换报告含重复的记录标识。")
        return out

    # Native carriers are indexed by integers and may store tuple coordinates.
    # Reject non-finite data or ambiguous keys before publishing any STEP.
    return json.loads(json.dumps(report, ensure_ascii=False, allow_nan=False), object_pairs_hook=unique)


def _convert_part(
    part: Path, stage: Path, *, include_planar_fills: bool = False, separate_review: bool = False,
) -> tuple[Path, dict[str, Any]]:
    from .catia_recovery import inspect_native_fills

    exe = _cadmpeg_executable()
    source_hash = sha256_file(part)
    step = stage / "converted.step"
    mixed = None
    checked_solid = None
    try:
        _run_reader(exe, stage, ["convert", part.name, "-o", "converted.step", "--report", "map.json",
                                 "--reject-errors", "--reject-empty", "--no-salvage", "--geometry-findings",
                                 "--limits", "service"])
        digest = _validate_step(step)
        report = _conversion_report(stage / "map.json", digest)
    except _StrictExportRefused:
        from .catia_recovery import recover_refused_offsets

        recovered = recover_refused_offsets(exe, part)
        if recovered is None:
            raise
        step, report = recovered
        digest = _validate_step(step)
    except _UnresolvedTopology as error:
        from .catia_recovery import recover_carriers, recover_planar_fills

        recovered = recover_carriers(exe, part, step, error.data)
        if recovered is not None:
            step, report = recovered
        elif include_planar_fills:
            mixed = recover_planar_fills(exe, part, step, error.data)
            if mixed is None:
                raise
            step, report, geometry = mixed
            checked_solid = step.with_suffix(".solid-check.step")
        else:
            raise
        digest = _validate_step(step)
    fills = inspect_native_fills(exe, part, report, mixed=mixed is not None)
    unresolved_fills = fills is not None and fills["status"] == "unresolved"
    if mixed is None:
        try:
            geometry = _solid_evidence(step, report)
        except ValueError:
            if any("display_check" in r for r in report.get("repairs", ())):
                raise  # The display screen is bound to the exact re-exported STEP.
            from .catia_periodic import try_repair_periodic_step

            fixed = stage / "oriented.step"
            result = try_repair_periodic_step(step, fixed, report)
            if result is None or result["repair"]["original_step_sha256"] != digest:
                raise
            step, digest, geometry = fixed, _validate_step(fixed), result["geometry"]
            report.setdefault("repairs", []).append(result["repair"])
        for repair in report.get("repairs", ()):
            if "display_check" in repair:
                from .catia_boundaries import check_display_metrics

                check_display_metrics(geometry, repair)
        if unresolved_fills and include_planar_fills:
            from .catia_fill_export import restore_planar_fills

            mixed = restore_planar_fills(part, step, digest, report, geometry)
            checked_solid = step
            step, report, geometry = mixed
            digest = _validate_step(step)
    if separate_review:
        # Use only the exact solid validated by this conversion. Never choose
        # a body from a user-supplied mixed STEP or guess a sibling filename.
        if checked_solid is None or mixed is None:
            raise ValueError("未发现可分开核实的实体与独立平面片。")
        expected = report["repairs"][-1]["solid_step_sha256"]
        if _validate_step(checked_solid) != expected:
            raise ValueError("CATPart 实体校验件在分离前发生变化。")
        separate = stage / "solid-only.step"
        with separate.open("xb") as stream, checked_solid.open("rb") as original:
            shutil.copyfileobj(original, stream)
        if _validate_step(separate) != expected:
            raise ValueError("CATPart 实体审图件与核验记录不符。")
    warnings = ["已解析 CATPart 实体，未验证设计历史、PMI 和公差。投影尺寸来自几何，须对照原设计复核。"]
    if report.get("repairs"):
        warnings.append("根据原生曲面与拓扑记录恢复了几何。请核对交线、接缝及原设计尺寸，实体检查不证明几何等价。")
        warnings.extend(r["trim_warning"] for r in report["repairs"] if r.get("trim_warning"))
        if any(r.get("approximate") for r in report["repairs"]):
            warnings.append("部分曲面或交线使用样条近似，采样误差记录在转换报告中。")
        if any(r.get("metadata_not_preserved") for r in report["repairs"]):
            warnings.append("旋转面已按原生母线重建，名称、外观及设计历史未保留。")
    scope = {}
    if mixed is not None:
        scope = {"geometry_scope": "solid_and_planar_fills", "solid_only": False,
                 "geometry_equivalence_verified": False, "visibility_verified": False}
        warnings.append("混合审图 STEP 保留了独立平面片。体积和包围盒仅计实体，禁止用于纯实体投影或装配。")
        warnings.append("原模型中片面的显隐、抑制状态及中间特征未核实。请确认审图所需的片面范围。")
        if geometry.get("sheet_within_solid_tolerance"):
            warnings.append("平面片与实体最小距离不超过 0.000001 mm。未区分贴合、内含或穿过，未核验组合布尔运算。")
    elif unresolved_fills:
        scope = {"geometry_scope": "solid_only_unresolved_native_fills", "solid_only": True,
                 "unresolved_native_fills": True, "geometry_equivalence_verified": False, "review_required": True}
        warnings.append(f"仅导出实体。原生文件含 {fills['declared_feature_count']} 项 Fill 声明，"
                        "未能核实是否另有独立片体。请对照原设计复核，勿据此认定全部几何已保留。")
    if _validate_step(step) != digest or sha256_file(part) != source_hash:
        raise ValueError("CATPart 或 STEP 在离线转换期间发生变化。")
    return step, {
        **scope,
        "method": "cadmpeg_catpart", "native_geometry_read": True, "step_sha256": digest,
        "conversion": _report_values(report), "geometry": geometry, "warnings": warnings,
    }


@contextmanager
def resolve_catia_source(
    path: Path, *, companion_step_path: Path | str | None = None, reference_step_path: Path | str | None = None,
    stage_parent: Path | str | None = None, _include_planar_fills: bool = False,
    _separate_review: bool = False,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Only explicit paths are used. Neither sibling STEP names nor product links are followed."""
    source = Path(path).expanduser().resolve(strict=True)
    suffix = source.suffix.lower()
    if suffix not in {".catpart", ".catproduct"}:
        raise ValueError("Expected CATPart or CATProduct")
    if _separate_review and not _include_planar_fills:
        raise ValueError("Separate review requires verified native CATPart fills")
    if type(_include_planar_fills) is not bool or (_include_planar_fills and (
            suffix != ".catpart" or companion_step_path is not None or reference_step_path is not None)):
        raise ValueError("include_planar_fills requires a native CATPart alone")
    if reference_step_path is not None and (suffix != ".catpart" or companion_step_path is not None):
        raise ValueError("reference_step_path requires a native CATPart without a companion STEP")
    info: dict[str, Any] = {"format": suffix[1:], "review_required": True, "pmi_verified": False}
    if suffix == ".catproduct":
        from .catia_product import inspect_catia_product

        if companion_step_path is None:
            raise ValueError("CATProduct 可用 read-xcaf-bom 预检。工程图需要 --companion-step 指定同版本装配 STEP。")
        preflight = inspect_catia_product(source)
        info.update(product_preflight=preflight, source_sha256=preflight["source_sha256"])
    else:
        _validate_part(source)
        info["source_sha256"] = sha256_file(source)
    # Keep conversion on the destination volume. Some Windows virtual temp
    # directories cannot atomically persist a file written by a child process.
    if stage_parent is not None:
        from ._projection_output import _output_directory

        stage_parent = _output_directory(Path(stage_parent))
    with TemporaryDirectory(prefix=".cad-v5-", dir=stage_parent) as folder:
        stage = Path(folder)
        if companion_step_path is not None:
            companion = Path(companion_step_path).expanduser().resolve(strict=True)
            if companion.suffix.lower() not in {".step", ".stp"} or source.samefile(companion):
                raise ValueError("请显式提供独立的 .step 或 .stp 配套文件。")
            digest = _validate_step(companion)
            step = stage / "companion.step"
            shutil.copyfile(companion, step)
            if _validate_step(step) != digest:
                raise ValueError("Companion STEP changed during import")
            info.update(
                method="explicit_companion_step", native_geometry_read=False, step_sha256=digest,
                warnings=["几何来自显式指定的配套 STEP。原生文件与 STEP 的几何及版本一致性待复核。"],
            )
        else:
            part = stage / "part.CATPart"
            shutil.copyfile(source, part)
            if sha256_file(part) != info["source_sha256"]:
                raise ValueError("CATPart changed during import")
            if _separate_review:
                step, conversion = _convert_part(part, stage, include_planar_fills=True, separate_review=True)
            elif _include_planar_fills:
                step, conversion = _convert_part(part, stage, include_planar_fills=True)
            else:
                step, conversion = _convert_part(part, stage)
            info.update(conversion)
            if reference_step_path is not None:
                info["reference_check"] = _screen_part_reference(reference_step_path, info["geometry"], step)
        if sha256_file(source) != info["source_sha256"]:
            raise ValueError("CATIA source changed during import")
        yield step, info


def convert_catia_part_to_step(
    path: Path | str, output_dir: Path | str, *, reference_step_path: Path | str | None = None,
    include_planar_fills: bool = False,
) -> dict[str, Any]:
    """Retain the independently checked STEP without ever replacing a previous export."""
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe

    source = Path(path).expanduser().resolve(strict=True)
    if source.suffix.lower() != ".catpart":
        raise ValueError("convert-step 仅支持原生 CATPart 零件。CATProduct 请先使用 read-xcaf-bom 预检。")
    with resolve_catia_source(source, stage_parent=output_dir, reference_step_path=reference_step_path,
                              _include_planar_fills=include_planar_fills) as (step, info):
        name = "review-with-fills.step" if info.get("solid_only") is False else "converted.step"
        output = _publish_output_safe(
            step, step.parent.parent / name, expected_sha256=info["step_sha256"],
        )
        return {
            "schema": "cad-catia-step-conversion/v1", "status": "partial",
            "source_import": info, "output_step_path": str(output), "warnings": info["warnings"],
        }
