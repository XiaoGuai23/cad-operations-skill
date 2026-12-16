"""Evidence-gated second pass for CATPart carriers omitted by the pinned reader."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re

from cad_skill_core.revision.common import sha256_file

from .catia_input import (
    _HISTORY_ONLY, _MAX_REPORT_BYTES, _MAX_STEP_BYTES, _READER_SHA256, _bounded_file, _run_reader, _validate_step,
)
from .catia_topology import STEP_COUNTS, NativeTopology, require

_MAX_CADIR = 160 * 1024 * 1024
_READER = "cadmpeg 0.7.8+gd31e9692123e"
_OMITTED = {
    "topology.face-omitted-unclassified-loop", "topology.face-incomplete-bounds",
    "topology.shell-omitted-unclassified-face", "topology.loop-no-continuous-ordering",
    "topology.face-omitted-outer-loop", "topology.face-no-writable-bounds",
    "topology.shell-omitted-outer-face", "topology.region-solid-reduced-to-sheet",
    "topology.region-edges-recovered", "topology.region-vertices-recovered",
}


def _losses(report, *, boundary=None):
    """Admit only specific omission diagnostics. Each requires separate proof below."""
    decode = report["decode_report"]
    require(report["generator"] == _READER and report["ir_version"] == "11")
    require(decode["transfer"]["geometry_transferred"] is True)
    require(all(x["severity"] in {"info", "warning"} for x in report["check_report"]["findings"]))
    unresolved, omissions = [], Counter()
    for loss in decode["losses"]:
        if loss["severity"] in {"info", "warning"}:
            continue
        code = loss["code"]["value"]
        require(loss["severity"] == "blocking" and code["namespace"] == "catia")
        if code["code"] in _HISTORY_ONLY:
            continue
        if boundary is not None and code["code"] == "topology.boundary-graph-not-emitted":
            require(loss["code"]["kind"] == "namespaced" and code["kind"] == "topology_not_transferred")
            boundary.append(loss["message"])
            continue
        require(code["code"] == "geometry.unresolved-carriers" and code["kind"] == "geometry_not_transferred")
        unresolved.append(loss["message"])
    for loss in report["export"]["losses"]:
        if loss["severity"] in {"info", "warning"}:
            continue
        code = loss["code"]["value"]
        require(loss["severity"] == "error" and code["namespace"] == "step"
                and code["kind"] == "topology_not_transferred" and code["code"] in _OMITTED)
        omissions[code["code"]] += 1
    require(unresolved or omissions)
    return unresolved, omissions


def _read(path, maximum=_MAX_REPORT_BYTES):
    _bounded_file(path, maximum)
    return json.loads(path.read_bytes())


def _output(report, command, kind, path):
    require(report["command"] == command and report["status"] == "ok" and not report["refusal"]
            and report["ir_version"] == "11" and report["generator"] == _READER)
    output = report["written_outputs"][0]
    _bounded_file(path, _MAX_CADIR if command == "dump" else _MAX_STEP_BYTES)
    require(output["kind"] == kind and output["path"] == path.name and output["sha256"] == sha256_file(path))
    return output["sha256"]


def _dump(exe, part, source):
    stage = part.parent
    _run_reader(exe, stage, ["dump", part.name, "-o", "model.cadir.json", "--report", "raw.json",
                             "--limits", "service", "--no-salvage"])
    report = _read(stage / "raw.json")
    path = stage / "model.cadir.json"
    digest = _output(report, "dump", "cad", path)
    _, sidecar = report["written_outputs"]
    require(sidecar == {"path": "model.cadir.fidelity.json", "kind": "decode_sidecar"})
    require(report["decode_report"] == source["decode_report"])
    model = _read(path, _MAX_CADIR)
    require(sha256_file(path) == digest)
    return model, digest


def _has_fill_marker(part: Path) -> bool:
    """The pinned reader resolves compact classes via the V5 catalogue.

    This is only a trigger for reading the declarations. Some parts carry
    the catalogue entry even though no object instantiates the class.
    """
    markers = (b"GSMFill", "GSMFill".encode("utf-16le"), "GSMFill".encode("utf-16be"))
    keep = max(map(len, markers)) - 1
    tail = b""
    with part.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            data = tail + chunk
            if any(marker in data for marker in markers):
                return True
            tail = data[-keep:]
    return False


def inspect_native_fills(exe, part: Path, report: dict, *, mixed: bool) -> dict | None:
    """Check the original CADIR even when no sheet loss was reported."""
    from .catia_mixed import native_fill_inventory

    if not mixed and not report.get("loss_counts", {}).get("topology.sheet-components-inferred"):
        if not _has_fill_marker(part):
            return None
    stage = part.parent
    try:
        original = _read(stage / "map.json")
        digest = report.get("native_cadir_sha256")
        if digest is None:
            model, digest = _dump(exe, part, original)
        else:
            # A recovered solid already has a digest-bound native dump.
            # Do not inspect solved.cadir.json, which represents the export.
            path = stage / "model.cadir.json"
            model = _read(path, _MAX_CADIR)
            require(sha256_file(path) == digest)
        inventory = native_fill_inventory(model, original, mixed=mixed)
        if inventory:
            report["native_cadir_sha256"] = digest
            report["native_fill_inventory"] = inventory
        return inventory
    except (AttributeError, KeyError, IndexError, RecursionError, TypeError, ValueError) as exc:
        raise ValueError("CATPart 的 Fill 声明与片体记录无法核对，已停止转换。") from exc


def _export(exe, stage, model, original, *, rebound=0, bound_counts=None):
    path, step = stage / "solved.cadir.json", stage / "solved.step"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(model, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    _bounded_file(path, _MAX_CADIR)
    digest = sha256_file(path)
    _run_reader(exe, stage, ["convert", path.name, "--input-format", "cadir", "-o", step.name,
                             "--report", "solved.json", "--limits", "service", "--reject-errors",
                             "--reject-empty", "--no-salvage", "--geometry-findings"])
    report = _read(stage / "solved.json")
    require(sha256_file(path) == digest and report["decode_report"] is None)
    require(len(report["written_outputs"]) == 1 and _output(report, "convert", "cad", step) == _validate_step(step))
    expected = dict(original["check_report"]["entity_counts"] if bound_counts is None else bound_counts)
    expected["surfaces_unknown_geometry"] = 0
    expected["surfaces"] -= rebound
    require(len(model["geometry"]["surfaces"]) == expected["surfaces"])
    require(report["check_report"]["entity_counts"] == expected)
    require(all(x["severity"] in {"info", "warning"} for x in report["check_report"]["findings"]))
    require(all(x["severity"] in {"info", "warning"} for x in report["export"]["losses"]))
    # A CADIR re-export does not decode a native file. Keep the original
    # native evidence and never silently replace it with a clean loss list.
    return step, {**report, "decode_report": original["decode_report"]}


def _complete_export(report):
    native = report["check_report"]["entity_counts"]
    step_counts = report["export"]["census"]["counts"]
    require(report["export"]["identity"] == {"kind": "native", "target": "step:ap214"})
    for name, entity in STEP_COUNTS.items():
        require(type(native[name]) is int and type(step_counts[entity]) is int and native[name] == step_counts[entity] > 0)
    require(not any(step_counts.get(k) for k in ("OPEN_SHELL", "SHELL_BASED_SURFACE_MODEL", "BREP_WITH_VOIDS")))


def _regions(geo):
    """Count per connected shell so that no aggregate can hide a missing member."""
    shell = {face["id"]: face["shell"] for face in geo["faces"]}
    owner = {loop["id"]: shell[loop["face"]] for loop in geo["loops"]}
    endpoints = {edge["id"]: (edge["ends"]["start"], edge["ends"]["end"]) for edge in geo["edges"]}
    faces = Counter(shell.values())
    edges = {key: set() for key in faces}
    for use in geo["coedges"]:
        edges[owner[use["owner_loop"]]].add(use["edge"])
    expected = []
    for key, count in faces.items():
        vertices = {v for edge in edges[key] for v in endpoints[edge]}
        expected.append([count, len(edges[key]), len(vertices)])
    require(len(expected) == len(geo["shells"]))
    require(sum(x[1] for x in expected) == len(geo["edges"]))
    require(sum(x[2] for x in expected) == len(geo["vertices"]))
    return sorted(expected)


def _verify_omissions(topo, missing, report):
    """The failed writer must have lost precisely the incident bounds."""
    edges = [e for e in topo.edges.values() if e["carrier"]["curve"] in missing]
    uses = [pair for e in edges for pair in topo.sides[e["id"]]]
    faces = {f["id"] for f, _ in uses}
    loops = {use["owner_loop"] for _, use in uses}
    census = report["export"]["census"]["counts"]
    for entity, expected in (("EDGE_CURVE", len(topo.edges) - len(edges)),
                             ("ADVANCED_FACE", len(topo.faces) - len(faces))):
        require(type(census.get(entity, 0)) is int and census.get(entity, 0) == expected)

    def messages(*codes):
        return Counter(w["message"] for w in report["export"]["losses"]
                       if w["severity"] == "error" and w["code"]["value"]["code"] in codes)

    require(messages("topology.shell-omitted-unclassified-face", "topology.shell-omitted-outer-face") == Counter(
        f"shell {topo.faces[key]['shell']} omitted face {key} because the face has no writable topology"
        for key in faces))
    require(messages("topology.face-omitted-unclassified-loop", "topology.face-omitted-outer-loop") == Counter(
        f"face {topo.loops[key]['face']} omitted loop {key} because the loop has no writable topology"
        for key in loops))


def _repair_known_surfaces(exe, source_step, original, model, unresolved, omissions):
    from .catia_auxiliary import recover_auxiliary_step
    from .catia_intersections import recover_intersections
    from .catia_spherical import recover_spherical_seams
    from .catia_trim_accuracy import native_trim_limits

    stage = source_step.parent
    report, step, repairs = original, source_step, []
    topo = NativeTopology(model, original["check_report"]["entity_counts"])
    missing = {k for k, t in topo.curves.items() if t["geometry"]["value"]["kind"] == "unknown"}
    if missing:
        require(omissions)
        _verify_omissions(topo, missing, original)
        sphere = ("The transferred model retains 1 unresolved curve carriers and 0 unresolved surface carriers "
                  "without exact procedural constructions. Curve carriers: ")
        if len(missing) == 1 and unresolved == [sphere + next(iter(missing)) + "."]:
            repair = recover_spherical_seams(model)
            require(repair and repair["resolved_carriers"] == len(missing))
            unresolved = []
        else:
            limits = native_trim_limits(model, topo) if unresolved else {}
            repair = recover_intersections(topo, model["geometry"]["procedural_curves"], limits)
        repairs.append(repair)
        step, report = _export(exe, stage, model, original)
    else:
        require(not omissions)
    _complete_export(report)
    if unresolved:
        dest = stage / "deduplicated.step"
        repair = recover_auxiliary_step(model, step, dest, report)
        require(repair and repair["resolved_carriers"] == len(unresolved))
        step = dest
        repairs.append(repair)
    require(repairs)
    return step, report, repairs


def _repair_surfaces(exe, source_step, original, model, missing):
    from .catia_ruled import finalize_ruled_step, recover_ruled

    stage = source_step.parent
    counts = original["check_report"]["entity_counts"]
    if counts["procedural_surfaces"]:
        from .catia_rolling_ball import recover_rolling_balls

        repair = recover_rolling_balls(model, original)
        require(repair and repair["resolved_surfaces"] == missing == repair["rebound_procedural_surfaces"])
        step, report = _export(exe, stage, model, original, rebound=missing)
        _complete_export(report)
        return step, report, [repair]
    if missing == 2:
        from .catia_revolution import recover_revolution_step

        step = stage / "revolution.step"
        repair = recover_revolution_step(model, source_step, step, original)
        require(repair and len(repair["restored_faces"]) == missing)
        return step, original, [repair]
    repair = recover_ruled(model, original)
    require(repair and repair["bound_surfaces"] == missing)
    step, report = _export(exe, stage, model, original)
    _complete_export(report)
    output = stage / "separated.step"
    supports = finalize_ruled_step(model, step, output, report)
    require(supports and supports["bound_frame_copies"] + supports.get("bound_wrapped_frames", 0) == missing)
    return output, report, [repair, supports]


def _recover_boundaries(exe, part, original):
    from .catia_boundaries import _check_unbound, bind_boundaries
    from .catia_cgr_screen import screen_cgr_step

    boundary = []
    unresolved, omissions = _losses(original, boundary=boundary)
    require(len(boundary) == 1 and unresolved)
    _check_unbound(original)
    model, digest = _dump(exe, part, original)
    counts, repair, inputs = bind_boundaries(model, part, original, unresolved, boundary)
    require(sha256_file(part) == repair["source_sha256"])
    step, report = _export(exe, part.parent, model, original, bound_counts=counts,
                           rebound=len(repair["merged_frames"]))
    _complete_export(report)
    require(_regions(model["geometry"]) == [[counts["faces"], counts["edges"], counts["vertices"]]])
    repair["display_check"] = screen_cgr_step(step, *inputs)
    require(sha256_file(step) == report["written_outputs"][0]["sha256"])
    return model, digest, counts, step, report, [repair], omissions


def recover_carriers(exe: Path, part: Path, source_step: Path, original: dict) -> tuple[Path, dict] | None:
    """Stage a complete candidate. The caller still performs the ordinary solid checks."""
    try:
        require(len(original["written_outputs"]) == 1)
        sha = _output(original, "convert", "cad", source_step)
        counts = original["check_report"]["entity_counts"]
        if counts["faces"] == 0:
            model, digest, counts, step, report, repairs, omissions = _recover_boundaries(exe, part, original)
        else:
            unresolved, omissions = _losses(original)
            require(all(type(counts[k]) is int and counts[k] > 0 for k in ("bodies", *STEP_COUNTS)))
            require(counts["bodies"] == 1 and counts["regions"] == counts["shells"] <= 16)
            require(counts["faces"] <= 5000 and counts["edges"] <= 15000)
            missing = counts["surfaces_unknown_geometry"]
            require(type(missing) is int and 0 <= missing <= 512)
            model, digest = _dump(exe, part, original)
            if missing:
                step, report, repairs = _repair_surfaces(exe, source_step, original, model, missing)
            else:
                step, report, repairs = _repair_known_surfaces(exe, source_step, original, model, unresolved, omissions)
        require(_validate_step(source_step) == sha)
        findings = Counter(item["severity"] for item in report["check_report"]["findings"])
        losses = Counter(item["code"]["value"]["code"]
                         for group in (original["decode_report"], report["export"]) for item in group["losses"]
                         if item["severity"] != "info")
        return step, {
            "reader": original["generator"], "reader_sha256": _READER_SHA256,
            "reported_face_count": counts["faces"], "reported_body_count": counts["regions"],
            "native_body_count": counts["bodies"], "native_region_count": counts["regions"],
            "expected_region_topology": _regions(model["geometry"]),
            "loss_counts": dict(losses), "finding_counts": dict(findings),
            "original_step_sha256": sha, "native_cadir_sha256": digest,
            "original_export_omissions": dict(omissions), "repairs": repairs,
        }
    except (AttributeError, KeyError, IndexError, TypeError, ArithmeticError, ValueError, RuntimeError):
        # Malformed data, unrecognized diagnostics or ambiguous geometry
        # retain the original rejection and cannot trigger publication.
        return None


def recover_planar_fills(exe: Path, part: Path, source_step: Path, original: dict) -> tuple[Path, dict, dict] | None:
    """Explicit review export only. Never feeds a solid-only consumer."""
    from .catia_mixed import recover_mixed_step

    try:
        unresolved, omissions = _losses(original)
        counts = original["check_report"]["entity_counts"]
        require(unresolved and not omissions and len(original["written_outputs"]) == 1)
        require(type(counts["bodies"]) is int and 1 < counts["bodies"] <= 32)
        require(type(counts["faces"]) is int and 0 < counts["faces"] <= 5000)
        sha = _output(original, "convert", "cad", source_step)
        model, digest = _dump(exe, part, original)
        dest = part.parent / "review-with-fills.step"
        result = recover_mixed_step(model, source_step, dest, original)
        require(result and _validate_step(source_step) == sha)
        repair, geometry = result["repair"], result["geometry"]
        require(repair["original_step_sha256"] == sha and repair["resolved_carriers"] == len(unresolved))
        require(geometry["solid_count"] == 1 and geometry["sheet_count"] + 1 == counts["bodies"])
        require(geometry["total_face_count"] == counts["faces"])
        losses = Counter(item["code"]["value"]["code"]
                         for group in (original["decode_report"], original["export"]) for item in group["losses"]
                         if item["severity"] != "info")
        return dest, {
            "reader": original["generator"], "reader_sha256": _READER_SHA256,
            "reported_face_count": counts["faces"], "reported_body_count": counts["bodies"],
            "loss_counts": dict(losses), "original_step_sha256": sha, "native_cadir_sha256": digest,
            "finding_counts": dict(Counter(i["severity"] for i in original["check_report"]["findings"])),
            "repairs": [repair],
        }, geometry
    except (AttributeError, KeyError, IndexError, TypeError, ArithmeticError, ValueError, RecursionError):
        return None


def _verified_endpoint_refusal(original):
    """Accept only matching strict-export diagnostics about individual edge ends."""
    reason = original["refusal"]
    require(original["command"] == "convert" and original["status"] == "refused"
            and not original.get("written_outputs") and reason["stage"] == "export"
            and reason["code"] == "strict_export_rejected")
    require(original["ir_version"] == "11" and original["generator"] == _READER)
    require(original["export"]["identity"] == {"kind": "native", "target": "step:ap214"})
    expected, found, ids = [], [], []
    for item in original["check_report"]["findings"]:
        if item["severity"] in {"warning", "info"}:
            continue
        require(item["severity"] == "error" and item["check"] == "geometric_consistency"
                and item["rule"] == "geometry_consistency.edge-curve-endpoints-miss-edge-vertex"
                and re.fullmatch(r"catia:standard:edge#(?:0|[1-9][0-9]*)", item["entity"]) and not item["related"])
        ids.append(item["entity"])
        expected.append(f"{item['entity']}: {item['message']} ({item['rule']})")
    require(1 <= len(ids) <= 64 and len(set(ids)) == len(ids))
    require(reason["message"] == "the write's strictness refuses export:record.invalid: " + expected[0])
    for loss in original["export"]["losses"]:
        if loss["severity"] in {"warning", "info"}:
            continue
        code = loss["code"]["value"]
        require(loss["severity"] == "error" and loss["code"]["kind"] == "namespaced"
                and code["kind"] == "topology_not_transferred")
        if code["namespace"] == "export" and code["code"] == "record.invalid":
            found.append(loss["message"])
        else:
            require(code["namespace"] == "step" and code["code"] in _OMITTED)
    require(Counter(expected) == Counter(found))
    return ids


def recover_refused_offsets(exe: Path, part: Path) -> tuple[Path, dict] | None:
    """The original write produced no STEP. Re-export only proven CGM trims."""
    from .catia_rolling_ball import _check_diagnostics

    stage = part.parent
    try:
        original = _read(stage / "map.json")
        errors = _verified_endpoint_refusal(original)
        counts = original["check_report"]["entity_counts"]
        require(original["decode_report"]["transfer"]["geometry_transferred"] is True)
        require(not (stage / "converted.step").exists())
        require(all(type(counts[k]) is int and counts[k] > 0 for k in ("bodies", *STEP_COUNTS)))
        require(counts["bodies"] == counts["regions"] == counts["shells"] == 1)
        require(counts["faces"] <= 5000 and counts["edges"] <= 15000)
        missing = counts["surfaces_unknown_geometry"]
        require(type(missing) is int and 0 < missing <= 512)
        model, digest = _dump(exe, part, original)
        geo = model["geometry"]
        used = {f["surface"] for f in geo["faces"]}
        unknown = {x["id"]: x for x in geo["surfaces"]
                   if x["id"] in used and x["geometry"]["value"].get("kind") == "unknown"}
        require(len(unknown) == missing)
        boundary = {p["curve"] for p in geo["procedural_curves"] if p["definition"]["kind"] == "intersection"
                    and any(s["surface"] in unknown for s in p["definition"]["context"]["sides"])}
        _check_diagnostics(original, unknown, boundary)
        before = _regions(geo)
        from .catia_offsets import recover_offsets

        repair = recover_offsets(model, original)
        require(repair and repair["resolved_surfaces"] == missing == repair["rebound_procedural_surfaces"])
        require(Counter(repair["verified_trim_errors"]) == Counter(errors) and _regions(model["geometry"]) == before)
        repaired = NativeTopology(model, {**counts, "surfaces": counts["surfaces"] - missing})
        require(all(repaired.curve(e)["kind"] != "unknown" for e in repaired.edges.values()))
        step, report = _export(exe, stage, model, original, rebound=missing)
        _complete_export(report)
        losses = Counter(item["code"]["value"]["code"]
                         for group in (original["decode_report"], report["export"]) for item in group["losses"]
                         if item["severity"] != "info")
        return step, {
            "reader": original["generator"], "reader_sha256": _READER_SHA256,
            "reported_face_count": counts["faces"], "reported_body_count": counts["regions"],
            "native_body_count": counts["bodies"], "native_region_count": counts["regions"],
            "expected_region_topology": before, "native_cadir_sha256": digest,
            "original_export_refusal": original["refusal"], "original_endpoint_errors": errors,
            "original_export_omissions": dict(Counter(x["code"]["value"]["code"]
                                                   for x in original["export"]["losses"] if x["severity"] == "error")),
            "loss_counts": dict(losses), "repairs": [repair],
            "finding_counts": dict(Counter(x["severity"] for x in report["check_report"]["findings"])),
        }
    except (AttributeError, KeyError, IndexError, TypeError, ArithmeticError, ValueError, RecursionError):
        return None
