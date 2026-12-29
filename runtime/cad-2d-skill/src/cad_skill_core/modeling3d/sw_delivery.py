"""File boundary for editable part projects and explicit SOLIDWORKS delivery."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from uuid import uuid4

from .sw_features import (
    MAX_BYTES, SCHEMA, ModelError, RebuiltPart, _nonfinite, _object, compile_features, examples,
    read_json, rebuild, require, upgrade_sw1,
)

FORMATS = ("step", "stl", "glb")
_NATIVE = threading.Lock()


def as_project(data: dict, *, conflict: str = "reject") -> dict:
    if isinstance(data, dict) and data.get("schema") == SCHEMA:
        return upgrade_sw1(data, conflict=conflict)
    if not isinstance(data, dict) or "body" not in data or "schema" in data:
        raise ModelError("请选择工作树 .swmodel.json，或参数齐全的 model-3d-spec.json。")
    from .sw_convert import convert_model3d
    try:
        return convert_model3d(data)
    except (ValueError, OverflowError, TypeError, RecursionError) as exc:
        raise ModelError(str(exc)[:320] if isinstance(exc, ValueError) else "旧模型参数无效。") from exc


def save_json(path: Path, obj: dict) -> Path:
    # All deliveries are new files in a fresh directory. Never overwrite previous work.
    if obj.get("schema") == SCHEMA:
        obj = upgrade_sw1(obj)
        compile_features(obj)
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if obj.get("schema") == SCHEMA and len(text.encode("utf-8")) > MAX_BYTES:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        require(len(text.encode("utf-8")) <= MAX_BYTES, "工程超过 256 KiB，请拆分后重试。")
    with path.open("x", encoding="utf-8", newline="\n") as file:
        file.write(text)
    return path


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def installed_bridge() -> Path | None:
    """Use only the build-pinned program beside our embedded Python. No CAD discovery."""
    if os.name != "nt":
        return None
    try:
        from . import _sw_bundle
        root = Path(sys.executable).resolve(strict=True).parent.parent
        bridge = root / "sw-bridge.exe"
        module = root / "py/pkgs/cad_skill_core/modeling3d/_sw_bundle.py"
        if (Path(_sw_bundle.__file__).resolve() == module and bridge.is_file()
                and bridge.resolve(strict=True) == bridge and _digest(bridge) == _sw_bundle.BRIDGE_SHA256):
            return bridge
    except (ImportError, OSError, AttributeError):
        return None
    return None


def _check_export(part: RebuiltPart) -> None:
    """A changed sketch or detached native plan must be rebuilt before writing any file."""
    require(part.complete, "请先将工作树重建到末尾。")
    require(part.unchanged(), "工作树、建模计划或实体网格已更改，请重新生成后再导出。")
    features = compile_features(part.model)
    plan = [{k: v for k, v in f.items() if k != "volume_mm3"} for f in part.plan["features"]]
    require(features == plan and part.model["name"] == part.plan["name"],
            "工作树与已重建的零件不一致，请重新生成后再导出。")


def export_exchange(part: RebuiltPart, folder: Path, fmt: str) -> Path:
    from .exporters import export_binary_stl, export_step, export_glb

    _check_export(part)
    require(fmt in FORMATS, "不支持此交换格式。")
    dest = folder / ("part." + fmt)
    require(not dest.exists() and not dest.is_symlink(), "文件已存在，请选择新目录。")
    if fmt == "step":
        export_step(part.mesh, dest, part_name="CAD-Skill")
    elif fmt == "stl":
        export_binary_stl(part.mesh, dest)
    else:
        export_glb(part.mesh, dest, name=part.model["name"])
    require(dest.is_file() and dest.stat().st_size > 84, "导出的文件为空。")
    return dest


def _verified(details: dict, plan: Path, target: Path) -> bool:
    flags = ("attached", "new_document", "saved", "reopened", "features_verified", "sketches_verified",
             "dimensions_verified", "volume_verified", "bounds_verified", "edit_probe_verified")
    if (details.get("status") != "verified" or details.get("simulation") is not False
            or details.get("phase") != "complete" or details.get("filename") != target.name
            or not all(details.get(flag) is True for flag in flags)):
        return False
    if (details.get("save_errors") != 0 or details.get("open_errors") != 0
            or details.get("plan_sha256") != _digest(plan)):
        return False
    if not target.is_file() or target.resolve(strict=True) != target or target.stat().st_size < 512:
        return False
    if details.get("sha256") != _digest(target):
        return False
    with target.open("rb") as stream:
        head = stream.read(64)
    # Legacy parts are OLE2 compound files; SOLIDWORKS 2015+ writes its own block
    # container: file_id, version 00 00 00 04 at bytes 4..7, then block marker 14 00 06 00 08 00.
    legacy_header = head[:8] == bytes.fromhex("d0cf11e0a1b11ae1")
    modern_header = head[4:8] == b"\x00\x00\x00\x04" and b"\x14\x00\x06\x00\x08\x00" in head
    if not (legacy_header or modern_header):
        return False
    design = json.loads(plan.read_text("utf-8"))
    steps = design["features"]
    circles = sum(len(f["centers"]) for f in design["features"] if f["profile"] == "circle")
    links = [{"pilot_id": f["counterbore_of"], "counterbore_id": f["id"], "centers": len(f["centers"])}
             for f in design["features"] if f.get("counterbore_of")]
    probe = details.get("edit_probe")
    readback = details.get("readback")
    if not isinstance(readback, list) or len(readback) != len(steps):
        return False
    dimension_count = 0
    for step, item in zip(steps, readback):
        if not isinstance(item, dict) or (item.get("id"), item.get("name")) != (step["id"], step["name"]):
            return False
        sketch = item.get("sketch")
        count = len(step["centers"]) if step["profile"] == "circle" else 0
        if not isinstance(sketch, dict) or sketch.get("verified_fixed_circle_centers") != count:
            return False
        dimensions = item.get("dimensions")
        if not isinstance(dimensions, list) or len(dimensions) < count + int(not step["through"]):
            return False
        if any(not isinstance(d, dict) or d.get("driving") is not True or d.get("read_only") is not False
               for d in dimensions):
            return False
        dimension_count += len(dimensions)
    preferences = details.get("preferences")
    return (details.get("planned_features") == len(steps) and details.get("plan_name") == design["name"]
            and details.get("verified_fixed_circle_centers") == circles
            and details.get("counterbore_links") == links
            and isinstance(probe, dict) and probe.get("restored") is True
            and probe.get("paired_centers_checked") == sum(pair["centers"] for pair in links)
            and dimension_count > 0 and details.get("driving_dimensions") == dimension_count
            and isinstance(preferences, list) and (not circles or bool(preferences))
            and all(isinstance(item, dict) and item.get("restored") is True for item in preferences))


def _launch(bridge: Path, plan: Path, target: Path, report: Path, confirm: bool) -> dict:
    args = [str(p) for p in (bridge, plan, target, report)]
    if confirm:
        args.append("--confirm")
    try:
        expected_plan = _digest(plan)
        result = subprocess.run(
            args, cwd=bridge.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            # Never terminate the COM worker mid-operation while a sketch preference is scoped.
            stderr=subprocess.DEVNULL, shell=False, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return {"status": "failed", "message": "无法运行整合包内的 SOLIDWORKS 组件。"}
    try:
        with report.open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
            require(len(raw) <= 2 * 1024 * 1024, "回读报告过大。")
            details = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_nonfinite)
        status = details.get("status")
        if status in ("failed", "cancelled", "unavailable"):
            return {"status": status, "message": str(details.get("message", "未生成原生文件。"))[:800]}
        if not result.returncode and details.get("plan_sha256") == expected_plan and _verified(details, plan, target):
            return {"status": "verified", "message": str(details.get("message", ""))[:800],
                    "filename": target.name, "driving_dimensions": details["driving_dimensions"],
                    "fixed_centers": details["verified_fixed_circle_centers"],
                    "paired_centers": details["edit_probe"]["paired_centers_checked"],
                    "features": len(details["readback"]), "warnings": details.get("warnings", [])}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return {"status": "failed", "message": "缺少有效的原生零件或回读验证报告。请保留工作树并检查 SOLIDWORKS。"}


def export_native(part: RebuiltPart, folder: Path, *, confirm: bool) -> tuple[dict, Path | None]:
    _check_export(part)
    folder = folder.resolve(strict=True)
    plan = save_json(folder / "sw-plan.json", part.plan)
    target = folder / ("Part_" + uuid4().hex[:12] + ".SLDPRT")
    report = folder / "sw-report.json"
    bridge = installed_bridge()
    if not bridge:
        result = {"status": "unavailable", "message": "请使用含 SOLIDWORKS 工作树的 Windows 整合包。原生建模组件不可用，未操作桌面。"}
    elif not _NATIVE.acquire(blocking=False):
        result = {"status": "failed", "message": "已有一个原生建模任务正在运行。"}
    else:
        try:
            result = _launch(bridge, plan, target, report, confirm)
        finally:
            _NATIVE.release()
    if not report.exists():
        save_json(report, result)
    return result, target if result["status"] == "verified" else None


def run_command(args) -> dict:
    require(bool(args.path) != bool(args.example), "指定一个工作树文件或使用 --example 选择一个样例。")
    if args.path:
        with args.path.open("rb") as stream:
            project = as_project(read_json(stream.read(MAX_BYTES + 1)))
    else:
        project = examples()[args.example]
    part = rebuild(project)
    root = args.output_dir.absolute()
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ModelError("输出目录已存在，请指定新的目录，以免覆盖已有零件。") from exc
    files = [save_json(root / "part.swmodel.json", project)]
    for fmt in FORMATS:
        files.append(export_exchange(part, root, fmt))
    native = {"status": "disabled"}
    if args.native:
        native, target = export_native(part, root, confirm=False)
        files += [root / "sw-plan.json", root / "sw-report.json"]
        if target:
            files.append(target)
    artifacts = [{"name": f.name, "path": str(f.resolve()), "bytes": f.stat().st_size, "sha256": _digest(f)} for f in files]
    result = dict(command="solidworks", status="passed" if native["status"] in ("disabled", "verified") else "partial",
                  name=project["name"], units="mm", active_features=len(part.steps), total_features=len(project["features"]),
                  bounds=part.plan["bounds"], volume_mm3=part.plan["volume_mm3"], native=native, artifacts=artifacts,
                  exchange="STEP 为分面实体。编辑参数请使用工作树工程，或经 SOLIDWORKS 验证的原生零件。")
    save_json(root / "result.json", result)
    return result
