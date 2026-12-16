"""Read-only CATPart evidence. No conversion, raw records, names or feature text."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Timer
from time import monotonic
from typing import Any

from . import catia_input
from .catia_product import _part_document_id, _product_strings


_MAX_INPUT = min(catia_input._MAX_PART_BYTES, 64 * 1024 * 1024)
_MAX_JSON = 4 * 1024 * 1024
_TIMEOUT_SECONDS = 30
_COUNTS = ("bodies", "regions", "shells", "faces", "loops", "coedges", "edges", "vertices",
           "surfaces", "curves", "pcurves", "pmi", "design.features")
_KINDS = {
    "bodies": {"solid", "sheet", "wire", "point", "unknown"},
    "surfaces": {"plane", "cone", "cylinder", "sphere", "torus", "nurbs", "revolution",
                 "extrusion", "offset", "unknown"},
    "curves": {"line", "circle", "ellipse", "hyperbola", "parabola", "nurbs", "helix", "unknown"},
}
_LOSS_CODES = catia_input._HISTORY_ONLY | {
    "geometry.unresolved-carriers", "geometry.pcurve-circle-plane-mismatch",
    "topology.boundary-graph-not-emitted", "topology.sheet-components-inferred",
    "attributes.pmi-tolerance-untransferred", "attributes.pmi-topology-target-unresolved",
    "attributes.pmi-semantics-unresolved", "history.features-unread",
}


class _Refused(ValueError):
    """The offline reader declined a diagnostic request."""


def _query(exe: Path, stage: Path, deadline: float, *, arena: str | None = None) -> dict:
    from cad_skill_core.cad_drivers.native_ops import _minimal_cli_tool_env

    cmd = ["check", "part.CATPart"]
    if arena is not None:
        by = "kind" if arena == "bodies" else "geometry.value.kind"
        cmd = ["query", "group", "part.CATPart", arena, "--by", by]
    args = [str(exe), *cmd, "--input-format", "catpart", "--limits", "service",
            "--max-input-bytes", str(_MAX_INPUT), "--no-salvage", "--json"]
    env = _minimal_cli_tool_env(stage, exe)
    if monotonic() >= deadline:
        raise TimeoutError
    # Limit the pipe itself. Capturing all stdout before checking its size can
    # exhaust memory. All four read-only requests share one wall-clock budget.
    with subprocess.Popen(args, cwd=stage, env=env, shell=False, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timed_out = Event()

        def expire() -> None:
            # On Windows the killed process can return the reader's refusal
            # code before the caller observes that the clock has advanced.
            timed_out.set()
            proc.kill()

        timer = Timer(max(0.0, deadline - monotonic()), expire)
        timer.start()
        try:
            raw = proc.stdout.read(_MAX_JSON + 1)
            if len(raw) > _MAX_JSON:
                proc.kill()
                raise ValueError("diagnostic report exceeds limit")
            code = proc.wait()
        finally:
            timer.cancel()
            timer.join()
    if timed_out.is_set() or monotonic() >= deadline:
        raise TimeoutError
    if code == 1:
        raise _Refused
    if code:
        raise OSError("reader failed")
    report = json.loads(raw)
    if (report["command"] != cmd[0] or report["generator"].split("+")[0] != "cadmpeg 0.7.8"
            or report["status"] != "ok" or report.get("refusal")):
        raise ValueError("unexpected reader report")
    if arena is None:
        return report
    payload = report["payload"]
    if report["view"] != "group" or payload["arena"] != "geometry." + arena or payload["by"] != by:
        raise ValueError("unexpected group report")
    return payload


def _count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 100_000_000:
        raise ValueError("invalid entity count")
    return value


def _kinds(arena: str, data: dict, total: int) -> dict[str, int]:
    if (_count(data["total_records"]) != total or _count(data["matched_records"]) != total
            or not isinstance(data["groups"], list) or len(data["groups"]) > 128):
        raise ValueError("inconsistent group counts")
    counts = Counter()
    for group in data["groups"]:
        label = group["value"]
        key = label if group["kind"] == "string" and label in _KINDS[arena] else "unclassified"
        counts[key] += _count(group["count"])
    if sum(counts.values()) != total:
        raise ValueError("incomplete group counts")
    return dict(counts)


def _summarize(raw: dict) -> dict:
    decoded, checked = raw["decode_report"], raw["check_report"]
    entities = {key: _count(checked["entity_counts"][key]) for key in _COUNTS}
    transferred = decoded["transfer"]["geometry_transferred"]
    if (type(transferred) is not bool or not isinstance(decoded["losses"], list)
            or not isinstance(checked["findings"], list)):
        raise ValueError("invalid reader report")
    blockers = set()
    losses, findings = Counter(), Counter()
    for item in decoded["losses"]:
        severity = item["severity"]
        if severity == "info":
            continue
        code = item["code"]["value"]
        name = code["code"] if code.get("namespace") == "catia" else "other"
        key = name if name in _LOSS_CODES else "other"
        losses[key] += 1
        if severity != "warning" and not (severity == "blocking" and key in catia_input._HISTORY_ONLY):
            blockers.add(key if key != "other" else "unclassified_blocking_loss")
    for item in checked["findings"]:
        level = item["severity"]
        findings[level if level in ("warning", "info", "error") else "other"] += 1
        if level not in ("warning", "info"):
            blockers.add("reader_check_failed")
    if not transferred:
        blockers.add("geometry_not_transferred")
    if not entities["bodies"] or not entities["faces"]:
        blockers.add("no_body_or_faces")
    return {
        "geometry_transferred": transferred, "entity_counts": entities,
        "loss_counts": dict(losses), "finding_counts": dict(findings),
        "blocking_reasons": sorted(blockers),
    }


def _diagnose(result: dict, exe: Path, stage: Path) -> None:
    deadline = monotonic() + _TIMEOUT_SECONDS
    result.update(_summarize(_query(exe, stage, deadline)))
    # Even a clean check cannot verify a solid, its units or a future export.
    if result["blocking_reasons"]:
        result["conversion_status"] = "blocked"
    for arena in _KINDS:
        total = result["entity_counts"][arena]
        groups = _kinds(arena, _query(exe, stage, deadline, arena=arena), total) if total else {}
        result["geometry_counts"][arena] = groups
        if arena == "bodies" and total and groups.get("solid", 0) != total:
            result["blocking_reasons"].append("non_solid_or_unclassified_body")
            result["conversion_status"] = "blocked"
    unknown_curves = result["geometry_counts"]["curves"].get("unknown", 0)
    unknown_surfaces = result["geometry_counts"]["surfaces"].get("unknown", 0)
    if unknown_curves or unknown_surfaces:
        result["warnings"].append(
            f"读取器未识别 {unknown_curves} 条曲线和 {unknown_surfaces} 个曲面。"
            "转换后可能缺面或轮廓不闭合，建议提供同版 STEP 独立对照。"
        )
    # A raw loss alone cannot predict whether the bounded second pass
    # will have sufficient native evidence. Never run that pass in preflight.
    if (result["blocking_reasons"] == ["geometry.unresolved-carriers"]
            and result["geometry_counts"]["bodies"] == {"solid": 1}):
        result["conversion_status"] = "not_verified"
        result["warnings"].append("读取器报告未解几何。原生恢复尚未执行，需通过 convert-step 复核实体和面数。")
    elif (set(result["blocking_reasons"]) == {
            "geometry.unresolved-carriers", "topology.boundary-graph-not-emitted",
            "no_body_or_faces", "non_solid_or_unclassified_body"}
          and result["geometry_counts"]["bodies"] == {"wire": 1} and unknown_surfaces
          and result["entity_counts"]["regions"] == result["entity_counts"]["shells"] == 1
          and result["entity_counts"]["vertices"] > 0
          and not any(result["entity_counts"][k] for k in ("faces", "loops", "edges", "coedges", "pcurves"))):
        result["conversion_status"] = "not_verified"
        result["warnings"].append("初读仅保留离散顶点。尚未核对原生曲面与内嵌边界记录，需用 convert-step 验证。")
    elif not result["blocking_reasons"]:
        result["conversion_status"] = "not_verified"
    result["reader_status"] = "checked"


def inspect_catia_part(path: Path | str, *, stage_parent: Path | str | None = None) -> dict[str, Any]:
    """Report bounded evidence from one explicit file. Never publish a model or infer units."""
    source = Path(path).expanduser()
    if source.suffix.lower() != ".catpart":
        raise ValueError("Expected a .CATPart file")
    try:
        catia_input._bounded_file(source, _MAX_INPUT)
        catia_input._validate_part(source)
        size = source.stat().st_size
        if not 0 < size <= _MAX_INPUT:
            raise ValueError("Invalid CATPart size")
        with source.open("rb") as stream:
            data = stream.read(size + 1)
        if len(data) != size:
            raise ValueError("CATPart changed during inspection")
    except OSError:
        raise ValueError("Cannot read CATPart input") from None
    try:
        names = _product_strings(data)
    except ValueError:
        names = []
    result = {
        "schema": "catia-part-preflight/v1", "format": "catpart", "status": "partial",
        "review_required": True, "source_bytes": size, "source_sha256": sha256(data).hexdigest(),
        "document_id": _part_document_id(data), "product_name_present": bool(names),
        "reader_status": "unavailable", "conversion_status": "unknown", "geometry_transferred": None,
        "entity_counts": {}, "geometry_counts": {}, "blocking_reasons": [], "loss_counts": {},
        "finding_counts": {}, "units": None, "solid_verified": False, "pmi_verified": False,
        "native_recovery_attempted": False,
        "warnings": ["只读预检未验证实体有效性、单位或 PMI。几何和拓扑数量仅为读取器报告值。"],
    }
    try:
        exe = catia_input._cadmpeg_executable()
    except (OSError, RuntimeError, ValueError):
        result["warnings"].append("可信的离线读取器不可用，仅提供文件元数据。")
        return result
    if stage_parent is not None:
        from ._projection_output import _output_directory

        stage_parent = _output_directory(Path(stage_parent))
    try:
        with TemporaryDirectory(prefix=".cad-part-", dir=stage_parent) as folder:
            stage = Path(folder)
            staged = stage / "part.CATPart"
            staged.write_bytes(data)
            catia_input._validate_part(staged)
            _diagnose(result, exe, stage)
    except TimeoutError:
        result["reader_status"] = "timeout"
    except _Refused:
        result["reader_status"] = "refused"
        result["warnings"].append("读取器拒绝预检，尚未执行原生恢复。可用 convert-step 复核。")
    except OSError:
        result["reader_status"] = "reader_error"
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        result["reader_status"] = "invalid_report"
    if result["reader_status"] != "checked":
        result["warnings"].append("离线诊断未完整执行，缺失的计数不代表零。")
    return result
