"""Create a verified delivery copy of a drawing without editing the source."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .autocad.models import _reject_reparse_components
from .cad_drivers import native_ops
from .cad_drivers._libredwg_plot import _fields, verified_cli
from .dxf_metadata import _KEYS
from .dimension_labels import dimension_summary
from .drawing_effort import drawing_plan
from .inspection.gear_review import can_deliver, gear_summary, review_gears, verify_gear_readback
from .dxf_safety import DEFAULT_MAX_INPUT_BYTES, safe_readfile
from .revision.common import sha256_file
from .writer_copy import clean_dxf_bytes, restore_dwg_color_input


def _read_dwg(path: Path) -> dict:
    """Inspect actual DWG header, properties and objects, independently of DXF export."""
    if native_ops._validate_dwg_header(path) != "AC1032":
        raise ValueError("仅支持 AC1032 格式 DWG，请核对文件类型或提供文本 DXF")
    # DXF output cannot establish the original DWG's security and signature state.
    reader = native_ops._find_libredwg_cli("dwgread")
    if reader is None or reader.name.lower() != "dwgread.exe" or not verified_cli(reader):
        raise ValueError("DWG 副本属性核验需要 Windows 64 位整合包内已校验的 dwgread.exe。普通格式转换仍可尝试备用引擎，属性核验请用整合包修复后重试。")
    try:
        output = subprocess.run(
            [str(reader), "-O", "JSON", path.name], cwd=path.parent,
            env=native_ops._minimal_cli_tool_env(path.parent, reader),
            check=True, capture_output=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if not verified_cli(reader):
            raise ValueError("DWG 属性读取工具或其依赖已变化")
        data = json.loads(output.stdout, object_pairs_hook=_fields)
    except (ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("无法独立读取并核对 DWG 属性，未生成副本") from exc
    _check_dwg(data)
    return data


def _check_dwg(data: dict) -> None:
    head = data["FILEHEADER"]
    if head["version"] != "AC1032":
        raise ValueError("当前仅支持整合包使用的 AC1032 格式 DWG，请提供文本 DXF")
    if (head.get("security_type") != 0 or head.get("vbaproj_address") != 0
            or any(data["Security"].values()) or data.get("Signature") or data.get("VBAProject")):
        raise ValueError("图纸有保护、签名或宏信息，不能生成清理副本")
    if any(key not in data["HEADER"] for key in ("TDUCREATE", "TDUUPDATE", "TDINDWG")):
        raise ValueError("无法核对 DWG 图纸时间")
    if any("PROXY" in str(obj.get("entity", obj.get("object", ""))).upper()
           or obj.get("has_ds_data") for obj in data["OBJECTS"]):
        raise ValueError("DWG 带有代理对象或附加保护数据，请提供可核对的文本 DXF")


def _dwg_fields(data: dict) -> set[str]:
    """Resolve only the root metadata dictionary, never visible drawing text."""
    found = set()
    if data["SummaryInfo"].get("LASTSAVEDBY") == "ezdxf":
        found.add("$LASTSAVEDBY")
    dictionaries = {o["handle"][-1]: o for o in data["OBJECTS"] if o.get("object") == "DICTIONARY"}
    for root in dictionaries.values():
        if root["ownerhandle"][-1] != 0 or "EZDXF_META" not in root.get("items", {}):
            continue
        meta = dictionaries[root["items"]["EZDXF_META"][-1]]
        if meta["ownerhandle"][-1] != root["handle"][-1]:
            raise ValueError("DWG 元数据字典的所有者不一致")
        found.update(set(_KEYS).intersection(meta.get("items", {})))
    return found


def _check_properties(before: dict, after: dict, removed: tuple[str, ...]) -> None:
    """Reject unexplained changes to saved properties, entities or custom data."""
    if _dwg_fields(after):
        raise ValueError("DWG 回读仍有自动写入字段")
    summary = dict(before["SummaryInfo"])
    if summary.get("LASTSAVEDBY") == "ezdxf":
        summary["LASTSAVEDBY"] = ""
    if summary != after["SummaryInfo"]:
        raise ValueError("DWG 图纸摘要或自定义属性发生变化")
    for key in ("Security", "AppInfo", "AppInfoHistory", "RevHistory", "FileDepList",
                "AcDs", "THUMBNAILIMAGE", "Template"):
        if before.get(key) != after.get(key):
            raise ValueError(f"DWG 的 {key} 发生变化，未生成副本")
    if before["HEADER"] != after["HEADER"]:
        raise ValueError("DWG 图纸时间或系统变量发生变化，未生成副本")
    _check_objects(before["OBJECTS"], after["OBJECTS"], removed)


def _check_objects(before: list[dict], after: list[dict], removed: tuple[str, ...]) -> None:
    """Compare decoded objects by handle, allowing only known storage differences."""
    left = {o["handle"][-1]: dict(o) for o in before}
    right = {o["handle"][-1]: dict(o) for o in after}
    if len(left) != len(before) or len(right) != len(after):
        raise ValueError("DWG 中有重复句柄")
    for obj in list(left.values()):
        if obj.get("object") != "DICTIONARY" or obj["ownerhandle"][-1]:
            continue
        entries = dict(obj.get("items", {}))
        if "EZDXF_META" not in entries:
            continue
        handle = entries["EZDXF_META"][-1]
        meta = left[handle]
        fields = dict(meta.get("items", {}))
        for key in set(_KEYS).intersection(removed, fields):
            child = left.pop(fields.pop(key)[-1])
            if child.get("object") != "DICTIONARYVAR" or child["ownerhandle"][-1] != handle:
                raise ValueError("DWG 写入字段的所有者不一致")
        meta.update(items=fields, numitems=len(fields))
        if not fields and handle not in right:
            del entries["EZDXF_META"], left[handle]
            obj.update(items=entries, numitems=len(entries))
    if "APPID:EZDXF" in removed:
        for handle, app in list(left.items()):
            if app.get("object") == "APPID" and app.get("name") == "EZDXF":
                owner = left[app["ownerhandle"][-1]]
                owner["entries"] = [ref for ref in owner["entries"] if ref[-1] != handle]
                del left[handle]
    if left.keys() != right.keys():
        raise ValueError("DWG 对象清单发生了额外变化")
    for handle, a in left.items():
        b = right[handle]
        kind = a.get("entity", a.get("object"))
        for obj in (a, b):
            for key in ("index", "bitsize", "size"):
                obj.pop(key, None)
            if kind in ("LAYOUT", "PLACEHOLDER", "DICTIONARYVAR"):
                obj.pop("type", None)  # Re-indexed class number.
        if (kind == "TEXT" and "alignment_pt" not in a and b.get("alignment_pt") == [0, 0]
                and not a.get("vert_alignment") and not a.get("horiz_alignment")):
            a.update(alignment_pt=[0, 0], dataflags=a["dataflags"] & ~2)
        if kind == "STYLE":
            # Win64 adds the font family pair to the end of existing style EED.
            old, new = a.get("eed", []), b.get("eed", [])
            if (len(new) == len(old) + 2 and new[:-2] == old and new[-2].get("code") == 0
                    and new[-1] == {"code": 71, "value": 34}
                    and str(new[-2].get("value", "")).casefold() == Path(a["font_file"]).stem.casefold()):
                a["eed"] = new
        if a != b:
            raise ValueError(f"DWG 的 {kind} 对象属性发生变化，未生成副本")


def _convert(result: dict, key: str) -> Path:
    if result.get("status") != "succeeded" or not result.get(key):
        raise ValueError("图纸转换或回读未通过，未生成副本。"
                         + str(result.get("message_zh", ""))[:400])
    return Path(str(result[key]))


def _to_dxf(source: Path, folder: Path) -> Path:
    return _convert(native_ops.convert_dwg_to_dxf_verified(
        source, folder, libredwg_only=True), "dxf_path")


def _verify_copy(before: Path, after: Path, *, presentation=None) -> None:
    from .cad_cn import text_map
    from .cad_drivers.roundtrip import verify_dxf_structural_equivalence

    if clean_dxf_bytes(after.read_bytes())[1]:
        raise ValueError("交付副本回读仍有可清理的自动写入字段")
    original, reopened = safe_readfile(before), safe_readfile(after)
    if dimension_summary(original) != dimension_summary(reopened):
        raise ValueError("原生标注的类型、数量或显示方式发生变化，未生成副本")
    from .inspection.engineering_style import inspect_engineering_style
    checked = inspect_engineering_style(reopened, presentation=presentation)
    if checked["status"] != "passed":
        raise ValueError(checked["issues"][0]["message"] + "，未生成副本")
    contours = verify_gear_readback(reopened, review_gears(original))
    if not can_deliver(contours):
        raise ValueError(gear_summary(contours) + " 未生成副本。")
    if (text_map(original) != text_map(reopened)
            or verify_dxf_structural_equivalence(
                before, after, compare_edit_geometry=True).status != "passed"):
        raise ValueError("文字或几何回读不一致，未生成副本")


def _inspect_content(doc, presentation, *, working_copy=False):
    from .inspection.engineering_style import inspect_engineering_style
    from .inspection.native_editability import inspect_native_editability

    style = inspect_engineering_style(doc, presentation=presentation)
    native = inspect_native_editability(doc)
    style["native_editability"] = native
    if not native["passed"]:
        sample = working_copy and set(native["entity_counts"]) == {"DIMENSION"}
        if not sample:
            style["status"] = "failed"
        style["warnings" if sample else "issues"].append({
            "code": "NATIVE_GEOMETRY_REQUIRED", "severity": "warning" if sample else "error",
            "message": ("只有尺寸样例，可制作工作副本，不能作为完整工程图交付" if sample
                        else "缺少可编辑主体或存在无法核对的对象"),
        })
    return style


def _prepare(source: Path, folder: Path, check_only: bool, name: str,
             expected_count: int | None, presentation=None) -> tuple[Path, tuple[str, ...], dict, dict, dict, dict]:
    native = None
    if source.suffix == ".dwg":
        native = _read_dwg(source)
        dxf = _to_dxf(source, folder / "before")
    else:
        dxf = source
    drawing = safe_readfile(dxf)
    style = _inspect_content(drawing, presentation, working_copy=True)
    inspection = style["native_editability"]
    dimensions = inspection["native_dimensions"]
    plan = drawing_plan(drawing, native=inspection)
    contours = review_gears(drawing, name=name, expected_count=expected_count)
    del drawing, inspection
    data, found = clean_dxf_bytes(dxf.read_bytes())
    if native is not None and not _dwg_fields(native).issubset(found):
        raise ValueError("DWG 与 DXF 的写入字段核对不一致，未生成副本")
    if check_only or not found or not can_deliver(contours) or style["status"] != "passed":
        return source, found, dimensions, plan, contours, style
    cleaned = folder / "copy.dxf"
    if native is None:
        cleaned.write_bytes(data)
        _verify_copy(dxf, cleaned, **({"presentation": presentation} if presentation else {}))
        return cleaned, found, dimensions, plan, contours, style
    cleaned.write_bytes(restore_dwg_color_input(data, native))
    result = native_ops.convert_dxf_to_dwg_verified(
        cleaned, folder / "encoded", libredwg_only=True,
        preserve_default_color=native["HEADER"].get("CECOLOR") != {"rgb": "c2000000"})
    candidate = _convert(result, "dwg_path")
    _check_properties(native, _read_dwg(candidate), found)
    _verify_copy(dxf, _to_dxf(candidate, folder / "after"), **({"presentation": presentation} if presentation else {}))
    return candidate, found, dimensions, plan, contours, style


def _checked_source(source: Path) -> Path:
    source = Path(source).expanduser()
    _reject_reparse_components(source, "source")
    ext = source.suffix.lower()
    if ext not in (".dxf", ".dwg") or not source.is_file() or ":" in source.name:
        raise ValueError("请选择普通 DXF 或 DWG 图纸文件")
    if not 0 < source.stat().st_size <= DEFAULT_MAX_INPUT_BYTES:
        raise ValueError("图纸为空或超过 32 MiB 输入上限")
    return source


def _snapshot(source: Path, folder: Path) -> tuple[Path, str]:
    digest = sha256_file(source)
    snapshot = folder / ("input" + source.suffix.lower())
    shutil.copyfile(source, snapshot)
    if sha256_file(snapshot) != digest:
        raise ValueError("读取期间原图发生变化，请重新检查")
    return snapshot, digest


def plan_drawing_file(source: Path) -> dict:
    """Read only. No delivery rewrite, property changes, or native desktop fallback."""
    source = _checked_source(source)
    with TemporaryDirectory(prefix="cad-plan-") as stage:
        folder = Path(stage)
        snapshot, digest = _snapshot(source, folder)
        try:
            dxf = _to_dxf(snapshot, folder / "read") if snapshot.suffix == ".dwg" else snapshot
            plan = drawing_plan(safe_readfile(dxf))
        except (OSError, ValueError):
            raise
        except Exception as exc:
            raise ValueError("无法读取图纸结构以估算工时") from exc
        if sha256_file(source) != digest or sha256_file(snapshot) != digest:
            raise ValueError("估算期间原图发生变化，请重新检查")
        return plan


def check_gear_file(source: Path, *, expected_count: int | None = None) -> dict:
    """Inspect a stable DXF or LibreDWG snapshot. No original edits or desktop CAD."""
    source = _checked_source(source)
    with TemporaryDirectory(prefix="cad-gear-") as stage:
        folder = Path(stage)
        snapshot, digest = _snapshot(source, folder)
        try:
            dxf = _to_dxf(snapshot, folder / "read") if snapshot.suffix == ".dwg" else snapshot
            contours = review_gears(safe_readfile(dxf), required=True, expected_count=expected_count)
        except (OSError, ValueError):
            raise
        except Exception as exc:
            raise ValueError("图纸结构无法读取，齿轮剖视未核验") from exc
        if sha256_file(source) != digest or sha256_file(snapshot) != digest:
            raise ValueError("检查期间原图发生变化，请重新检查")
        return {"command": "check-gears", "source_sha256": digest,
                "status": contours["status"], "verified": contours["status"] == "passed",
                "gear_contours": contours}


def check_drawing_style(source: Path, *, presentation=None) -> dict:
    """Inspect an immutable DXF snapshot or the actual DWG readback."""
    source = _checked_source(source)
    with TemporaryDirectory(prefix="cad-style-") as stage:
        folder = Path(stage)
        snapshot, digest = _snapshot(source, folder)
        dxf = _to_dxf(snapshot, folder / "read") if snapshot.suffix == ".dwg" else snapshot
        doc = safe_readfile(dxf)
        style = _inspect_content(doc, presentation)
        if sha256_file(source) != digest or sha256_file(snapshot) != digest:
            raise ValueError("检查期间图纸发生变化")
        return {**style, "source_sha256": digest, "delivery_allowed": False}


def delivery_copy(source: Path, output_dir: Path | None = None, *, expected_count: int | None = None,
                  presentation=None) -> dict:
    """Check only when output_dir is absent. Never publish into an existing folder."""
    source = _checked_source(source)
    check_only = output_dir is None
    if output_dir is not None:
        output_dir = Path(os.path.abspath(Path(output_dir).expanduser()))
        _reject_reparse_components(output_dir, "output_dir")
        if os.path.lexists(output_dir):
            raise ValueError("输出目录已存在，请指定新的交付目录")
    with TemporaryDirectory(prefix="cad-delivery-") as stage:
        folder = Path(stage)
        snapshot, digest = _snapshot(source, folder)
        try:
            candidate, fields, dimensions, plan, contours, style = _prepare(
                snapshot, folder, check_only, source.name, expected_count, presentation,
            )
        except (OSError, ValueError):
            raise
        except Exception as exc:
            raise ValueError("图纸结构或属性无法完整核对，未生成副本") from exc
        if sha256_file(source) != digest or sha256_file(snapshot) != digest:
            raise ValueError("处理期间原图发生变化，请重新检查")
        report = {
            "command": "clean-copy", "status": "passed", "mode": "check" if check_only else "copy",
            "artifact_role": "working_copy", "delivery_allowed": False, "origin": "external",
            "source_sha256": digest, "writer_fields_detected": list(fields), "verified": True,
            "native_dimensions": dimensions,
            "drawing_time_plan": plan,
            "gear_contours": contours,
            "engineering_style": style,
            "removed": [] if check_only else list(fields),
            "writer_fields_remaining": list(fields) if check_only else [],
        }
        if style["status"] != "passed":
            report.update(status="failed", verified=False, removed=[], writer_fields_remaining=list(fields),
                          message_zh=style["issues"][0]["message"])
            return report
        if not can_deliver(contours):
            report.update(status=contours["status"], verified=False, removed=[],
                          writer_fields_remaining=list(fields), message_zh=gear_summary(contours))
            return report
        if output_dir is not None:
            checksum = sha256_file(candidate)
            _reject_reparse_components(output_dir, "output_dir")
            output_dir.mkdir(parents=True, exist_ok=False)
            published = native_ops._publish_output_safe(
                candidate, output_dir / source.name, expected_sha256=checksum)
            report.update(output_path=str(published.resolve()), output_sha256=checksum,
                          byte_identical=digest == checksum)
        return report
