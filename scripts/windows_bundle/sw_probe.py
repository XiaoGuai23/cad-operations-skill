"""Portable flange acceptance. Only --run may ask the SW 2026 bridge to attach."""
from __future__ import annotations

import inspect
import json
import logging
import math
from pathlib import Path
import re
import sys

PHASES = {
    "validation", "confirm", "attach", "preflight", "new_document", "sketch", "feature",
    "step_verification", "save", "close_staging", "probe_reopen", "edit_probe",
    "diameter_probe", "close_probe", "publish", "final_reopen", "readback", "geometry", "complete",
}
COUNTS = {"features": 6, "driving_dimensions": 24, "fixed_centers": 20, "paired_centers": 8}
REVISION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,6}){1,5}")


def _number(x):
    return type(x) in (int, float) and 0 < x < 1e12 and math.isfinite(x)


def flange_verified(native, report):
    """Additional test-case checks after the regular exporter has verified plan, file and report."""
    try:
        if (native.get("status") != "verified" or report.get("status") != "verified"
                or report.get("simulation") is not False or report["phase"] != "complete"
                or not REVISION.fullmatch(report["revision"]) or not report["revision"].startswith("34.")
                or any(type(native[k]) is not int or native[k] != n for k, n in COUNTS.items())
                or report["document_types"] != [1, 1, 1]
                or any(type(k) is not int for k in report["document_types"])
                or report["planned_features"] != 6 or report["driving_dimensions"] != 24
                or report["verified_fixed_circle_centers"] != 20
                or report["edit_probe"]["paired_centers_checked"] != 8):
            return False
        trial = report["diameter_probe"]
        steps = report["readback"]
        if ([s["id"] for s in steps] != ["f1", "f2", "f3", "f4", "f5", "f6"]
                or trial["pilot_id"] != "f5" or not isinstance(trial["parameter"], str)
                or not trial["parameter"].strip() or trial["paired_centers_checked"] != 8
                or trial["restored"] is not True or trial["saved_changes"] is not False):
            return False
        matches = [d for d in steps[4]["dimensions"] if d["key"] == trial["parameter"]]
        if (len(matches) != 1 or matches[0]["role"] != "diameter_1"
                or not _number(matches[0]["value_mm"]) or abs(matches[0]["value_mm"] - 12) > 1e-5):
            return False
        values = [trial[k] for k in ("original_mm", "probe_mm", "restored_mm",
                                     "original_volume_mm3", "probe_volume_mm3", "restored_volume_mm3")]
        if not all(map(_number, values)):
            return False
        original, test, restored, before, changed, after = values
        return (abs(original - 12) <= 1e-5 and test < original - 1e-5 and abs(restored - original) <= 1e-5
                and changed > before + max(1e-10, before * 1e-10)
                and abs(after - before) <= max(1e-6, before * 1e-7))
    except (AttributeError, IndexError, KeyError, TypeError, OverflowError):
        return False


def feedback(status, report, commit):
    """An allowlist only. The full local report can contain paths and COM exception text."""
    summary = {"status": status, "commit": commit, "test": "SW2026-flange"}
    if isinstance(report.get("phase"), str) and report["phase"] in PHASES:
        summary["phase"] = report["phase"]
    if report.get("stop_reason") == "hidden_document":
        summary["stop_reason"] = "hidden_document"
    for name, pattern in (("revision", REVISION), ("hresult", r"0x[0-9a-fA-F]{8}"), ("feature_id", r"f[1-6]")):
        if isinstance(report.get(name), str) and re.fullmatch(pattern, report[name]):
            summary[name] = report[name]
    for k in ("save_errors", "open_errors", "save_warnings", "probe_open_warnings", "open_warnings"):
        if type(report.get(k)) is int and -(2**31) <= report[k] < 2**32:
            summary[k] = report[k]
    prefs = report.get("preferences")
    if isinstance(prefs, list) and prefs:
        summary["preferences_restored"] = all(isinstance(p, dict) and p.get("restored") is True for p in prefs)
    if status == "verified":
        summary.update(COUNTS)
        for field, key in (("sha256", "part_sha256"), ("plan_sha256", "plan_sha256")):
            value = report.get(field)
            if isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value):
                summary[key] = value
        summary["diameter_mm"] = [report["diameter_probe"][k] for k in ("original_mm", "probe_mm", "restored_mm")]
        summary["volume_mm3"] = [report["diameter_probe"][k] for k in
                                 ("original_volume_mm3", "probe_volume_mm3", "restored_volume_mm3")]
        summary["document_types"] = report["document_types"]
    return summary


def _read_report(folder):
    try:
        with (folder / "sw-report.json").open("rb") as stream:
            data = stream.read(2 * 1024 * 1024 + 1)
        if len(data) <= 2 * 1024 * 1024:
            obj = json.loads(data.decode("utf-8-sig"))
            if isinstance(obj, dict):
                return obj
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def exercise(delivery, part, folder, *, live):
    if not live:
        return "self_check_passed", {}
    delivery.save_json(folder / "part.swmodel.json", part.model)
    native, target = delivery.export_native(part, folder, confirm=True, required_major=34)
    report = _read_report(folder)
    if native.get("status") in ("cancelled", "unavailable"):
        return native["status"], report
    if (target is not None and flange_verified(native, report)
            and delivery._verified(report, folder / "sw-plan.json", target)):
        return "verified", report
    return "failed", report


def main(args):
    if args not in (["--self-check"], ["--run"]):
        return 2
    live = args == ["--run"]
    runtime = Path(__file__).resolve().parent
    folder = Path.cwd().resolve()
    if folder.parent != runtime.parent / "runs" or not re.fullmatch(r"[0-9a-f]{32}", folder.name):
        return 2
    commit = "working-tree"
    stage = "runtime"
    try:
        build = json.loads((runtime / "probe.json").read_text("utf-8"))
        if re.fullmatch("[a-f0-9]{40}", build["commit"]):
            commit = build["commit"]
        elif live or build["commit"] != "working-tree":
            raise ValueError("Not a source-bound candidate")
        # ezdxf can log private font paths while importing the package. No fonts are used in this test.
        logging.getLogger("ezdxf").setLevel(logging.ERROR)
        from cad_skill_core.modeling3d import sw_delivery as delivery
        from cad_skill_core.modeling3d.sw_features import examples, rebuild
        if (not sys.flags.isolated or not sys.dont_write_bytecode or not sys.flags.utf8_mode
                or Path(sys.executable).resolve() != runtime / "py/python.exe"
                or Path(delivery.__file__).resolve() != runtime / "py/pkgs/cad_skill_core/modeling3d/sw_delivery.py"
                or delivery.installed_bridge() != runtime / "sw-bridge.exe"
                or "required_major" not in inspect.signature(delivery.export_native).parameters):
            raise ValueError("Runtime or bridge mismatch")
        stage = "model"
        part = rebuild(examples()["flange"])
        delivery._check_export(part)
        if len(part.plan["features"]) != 6 or part.plan["features"][5]["counterbore_of"] != "f5":
            raise ValueError("Unexpected sample")
        stage = "native" if live else "offline"
        status, details = exercise(delivery, part, folder, live=live)
    except Exception:
        status, details = "failed", _read_report(folder)
    result = feedback(status, details, commit)
    result["stage"] = stage
    if result.get("preferences_restored") is False:
        print("未能确认恢复 SOLIDWORKS 偏好。请立即检查系统选项中的“创建尺寸时输入数值”并恢复原设置。")
    if result.get("stop_reason") == "hidden_document":
        print("检测到隐藏文档，为避免误关已停止。请保存已有工作，优先在没有其他文档的 SOLIDWORKS 2026 会话中实测。")
    with (folder / "feedback.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)
    print(json.dumps(result, ensure_ascii=True))
    return {"self_check_passed": 0, "verified": 0, "cancelled": 3, "unavailable": 4}.get(status, 1)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
