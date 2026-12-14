"""Run the fixed plate through separate, isolated AutoCAD Core Console sessions."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
from importlib.metadata import version
import json
from math import isfinite
from pathlib import Path
import platform
import shutil
import tempfile
import time

from PIL import ImageOps
from pypdf import PdfReader

from cad_skill_core import __version__
from cad_skill_core.autocad import discovery, executor
from cad_skill_core.autocad.models import AutoCADDiscoveryError, AutoCADNotInstalledError
from cad_skill_core.dxf_safety import safe_readfile
from cad_skill_core.revision.common import atomic_write_text, sha256_file
from cad_skill_core.web_assets import resolve_public_doc_or_example_file

FIXTURE = "public-regressions/case-01-fake-dim-wrong-geometry/inputs/fixed-mm.dxf"
STEPS = ("fixture", "discover", "save_dwg", "reopen_dwg", "inspect_entities", "plot_pdf", "render_png")
# Literal scripts operate only on the fixed fixture, using argv/env for paths.
COMMANDS = {
    "save_dwg": '(command "_.SAVEAS" "2018" (getenv "CAD_REGRESSION_OUTPUT"))',
    "reopen_dwg": '(command "_.DXFOUT" (getenv "CAD_REGRESSION_OUTPUT") "_Version" "2018" "16")',
    "plot_pdf": (
        '(command "_.ZOOM" "_Extents")\n'
        '(command "_.-PLOT" "_No" "Model" "" "DWG To PDF.pc3" "_Yes" '
        '(getenv "CAD_REGRESSION_OUTPUT") "_No" "_Yes")'
    ),
}


def _point(v) -> list[float]:
    return [round(float(n), 6) for n in v]


def _dimension_record(dim) -> dict:
    text = [obj for obj in dim.virtual_entities() if obj.dxftype() in {"TEXT", "MTEXT"}]
    template = dim.dxf.get("text", "") or "<>"
    return {
        "layer": dim.dxf.layer, "kind": dim.dimtype, "mm": round(dim.get_measurement(), 6),
        "uses_measurement": "<>" in template, "template": template,
        "dimlfac": float(dim.override().get("dimlfac", 1.0)),
        "extension_origins": sorted((_point(dim.dxf.defpoint2), _point(dim.dxf.defpoint3))),
        "line_y": round(dim.dxf.defpoint.y, 6),
        "text_midpoint": _point(dim.dxf.text_midpoint),
        "display": [obj.plain_text().strip() for obj in text],
        "display_points": [_point(obj.dxf.insert) for obj in text if not obj.dxf.invisible],
    }


def _inventory(path: Path) -> dict:
    doc = safe_readfile(path)
    model = doc.modelspace()
    outlines = model.query("LWPOLYLINE")
    circles = model.query("CIRCLE")
    dims = model.query("DIMENSION")
    layers = {}
    for name in ("OUTLINE", "DIM", "CENTER"):
        if name not in doc.layers:
            continue
        layer = doc.layers.get(name)
        layers[name] = {
            "color": layer.color, "lineweight": layer.dxf.lineweight,
            "linetype": layer.dxf.linetype.upper(), "locked": layer.is_locked(),
            "visible": layer.is_on() and not layer.is_frozen(), "plottable": bool(layer.dxf.plot),
        }
    # audit() may repair missing styles. Inspect the original fixture as saved.
    audit = copy.deepcopy(doc).audit()
    return {
        "audit_errors": len(audit.errors),
        "units": doc.units,
        "required_layers_present": sorted(layers),
        "layers": layers,
        "entities": dict(sorted(Counter(e.dxftype() for e in model).items())),
        "hidden_entities": sum(bool(e.dxf.invisible) for e in model),
        "outlines": [
            {"layer": e.dxf.layer, "closed": e.closed,
             "straight": not e.has_arc, "wide": bool(e.has_width),
             "xy": [_point(v)[:2] for v in e.vertices_in_wcs()],
             "flat": not e.dxf.thickness and all(_point(v)[2] == 0 for v in e.vertices_in_wcs())}
            for e in outlines
        ],
        "circles": [
            {"layer": e.dxf.layer, "center": _point(e.ocs().to_wcs(e.dxf.center)),
             "flat": not e.dxf.thickness and _point(e.dxf.extrusion) == [0, 0, 1],
             "radius": round(e.dxf.radius, 6)} for e in circles
        ],
        "dimensions": sorted((_dimension_record(e) for e in dims), key=lambda row: row["mm"]),
    }


def _validate_fixture(inv: dict) -> None:
    """Reject a corrupt positive control even when the output repeats the same defect."""
    if inv["audit_errors"] or inv["hidden_entities"] or inv["units"] != 4 or inv["entities"] != {
        "LWPOLYLINE": 1, "CIRCLE": 1, "DIMENSION": 2,
    }:
        raise ValueError("Expected an audited millimetre plate with two native dimensions")
    for name, color, weight in (("OUTLINE", 7, 70), ("DIM", 3, 35), ("CENTER", 1, 35)):
        layer = inv["layers"].get(name)
        if (not layer or layer["locked"] or not layer["visible"] or not layer["plottable"]
                or layer["linetype"] != "CONTINUOUS" or (layer["color"], layer["lineweight"]) != (color, weight)):
            raise ValueError(f"Fixture layer changed: {name}")
    if inv["outlines"] != [{"layer": "OUTLINE", "closed": True, "straight": True, "wide": False, "flat": True,
                           "xy": [[0, 0], [100, 0], [100, 60], [0, 60]]}] or inv["circles"] != [
        {"layer": "OUTLINE", "center": [50, 30, 0], "radius": 10, "flat": True},
    ]:
        raise ValueError("Fixture requires the 100 x 60 mm outline and centred 20 mm bore")
    # Equal measured lengths do not prove the witnesses still mark the same feature.
    anchors = [(20, "⌀", [[40, 30, 0], [60, 30, 0]], 50), (100, "", [[0, 0, 0], [100, 0, 0]], -12)]
    for dim, (size, prefix, origins, line_y) in zip(inv["dimensions"], anchors, strict=True):
        if (dim["layer"] != "DIM" or dim["kind"] != 0 or dim["mm"] != size or dim["dimlfac"] != 1
                or dim["template"] != prefix + "<>" or dim["display"] != [prefix + str(size)]):
            raise ValueError(f"Fixture dimension must measure and display {prefix}{size} mm")
        center = [50, line_y + 2, 0]
        if (dim["extension_origins"] != origins or dim["line_y"] != line_y
                or dim["text_midpoint"] != center or dim["display_points"] != [center]):
            raise ValueError(f"Fixture dimension misplaced: {prefix}{size} mm")


def _file(path: Path) -> dict:
    return {"file": path.name, "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def _native(step: dict, installation, source: Path, target: Path, profile: Path, timeout: float):
    name = step["name"]
    cwd = source.parent
    script = cwd / f"{name}.scr"
    stdout = cwd / f"{name}.stdout.log"
    stderr = cwd / f"{name}.stderr.log"
    marker = "CAD_REGRESSION_" + name.upper()
    script.write_text(
        '(setvar "FILEDIA" 0)\n(setvar "CMDDIA" 0)\n(setvar "BACKGROUNDPLOT" 0)\n'
        + COMMANDS[name] + "\n"
        + f'(if (findfile (getenv "CAD_REGRESSION_OUTPUT")) (princ "\\n{marker}\\n"))\n'
        + "_.QUIT\n_No\n", encoding="ascii",
    )
    step.update(script=script.name, stdout=stdout.name, stderr=stderr.name, input=source.name,
                input_sha256=sha256_file(source), script_sha256=sha256_file(script))
    env = executor._minimal_environment(profile, installation)
    env["CAD_REGRESSION_OUTPUT"] = str(target)
    argv = [
        str(installation.core_console_exe), "/i", str(source), "/s", str(script),
        "/l", "en-US", "/isolate", cwd.name, str(profile),
    ]
    outcome = executor._run_trusted_process(
        installation, argv, protected_inputs=(source, script), absent_outputs=(target,),
        cwd=cwd, env=env, timeout_seconds=timeout, stdout_path=stdout, stderr_path=stderr,
    )
    step.update(return_code=outcome.return_code, timed_out=outcome.timed_out)
    if outcome.timed_out or outcome.return_code:
        raise RuntimeError(f"Core Console timeout={outcome.timed_out}, exit={outcome.return_code}")
    executor._validate_process_logs(stdout, stderr)
    if marker not in [line.strip() for line in executor._decoded_log(stdout).splitlines()]:
        raise ValueError(f"Core Console did not confirm {target.name}")
    if sha256_file(source) != step["input_sha256"] or sha256_file(script) != step["script_sha256"]:
        raise ValueError(f"Protected input changed during {name}")
    step["output"] = _file(target)


def _rasterize(pdf: Path, png: Path) -> dict:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise RuntimeError("PNG rendering requires the cad-2d-skill[pdf-diff] extra (pypdfium2)") from exc

    with pdfium.PdfDocument(str(pdf)) as doc:
        page = doc[0]
        bitmap = page.render(scale=2)
        try:
            image = bitmap.to_pil().convert("RGB")
        finally:
            bitmap.close()
            page.close()
    ink = ImageOps.grayscale(image).point(lambda n: 255 if n < 220 else 0)
    box = ink.getbbox()
    dark_fraction = ink.histogram()[255] / (image.width * image.height)
    if box is None or not 0.0001 < dark_fraction < 0.8:
        raise ValueError("Native PDF rendered blank or solid")
    image.save(png, format="PNG")
    return {"source": pdf.name, "renderer": f"pypdfium2 {version('pypdfium2')}",
            "width": image.width, "height": image.height, "ink_fraction": dark_fraction,
            "ink_bbox": box, "output": _file(png)}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_regression(output_dir: Path, *, autocad_path: Path | None = None, timeout: float = 120) -> Path:
    """Return the report path on pass, native absence, or failure. Keep each run independent."""
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    parent = output_dir.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="acad-", dir=parent))
    report_path = run / "report.json"
    steps = {name: {"name": name, "status": "not_run"} for name in STEPS}
    report = {
        "schema_version": 1, "started_utc": _now(), "status": "running",
        "fixture": FIXTURE, "driver": "AutoCAD Core Console", "runtime_version": __version__,
        "platform": platform.platform(), "python": platform.python_version(),
        "timeout_seconds_per_process": timeout, "steps": list(steps.values()),
    }

    def persist():
        atomic_write_text(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")

    @contextmanager
    def stage(name: str):
        step = steps[name]
        started = time.monotonic()
        step["status"] = "running"
        persist()
        try:
            yield step
        except Exception as exc:
            step["status"] = "unavailable" if isinstance(exc, AutoCADNotInstalledError) else "failed"
            step["error"] = str(exc)
            if isinstance(exc, AutoCADDiscoveryError):
                step["error_code"] = exc.detail.code
                if exc.detail.path:
                    step["candidate_path"] = str(exc.detail.path)
                    if exc.detail.path.is_file():
                        try:
                            step["candidate_product"], step["candidate_version"] = (
                                discovery._read_version_metadata(exc.detail.path)
                            )
                        except (OSError, ValueError, AutoCADDiscoveryError):
                            pass
            raise
        else:
            step["status"] = "passed"
        finally:
            step["duration_seconds"] = round(time.monotonic() - started, 3)
            persist()

    source, dwg, reopened, pdf, png = (run / name for name in
        ("fixture.dxf", "plate.dwg", "reopened.dxf", "plate.pdf", "plate.png"))
    try:
        with stage("fixture") as step:
            original = resolve_public_doc_or_example_file("examples", FIXTURE)
            if original is None:
                raise FileNotFoundError(FIXTURE)
            shutil.copyfile(original, source)
            expected = _inventory(source)
            step.update(output=_file(source), inventory=expected)
            _validate_fixture(expected)
        with stage("discover") as step:
            install = discovery.discover_autocad(autocad_path)
            step.update(release=install.version, console=str(install.core_console_exe),
                        console_sha256=install.core_console_identity.sha256,
                        acad_sha256=install.acad_identity.sha256)
        with tempfile.TemporaryDirectory(prefix="profile-", dir=run) as profile:
            with stage("save_dwg") as step:
                _native(step, install, source, dwg, Path(profile), timeout)
                executor._validate_dwg(dwg)
            with stage("reopen_dwg") as step:
                _native(step, install, dwg, reopened, Path(profile), timeout)
            with stage("inspect_entities") as step:
                actual = _inventory(reopened)
                step["inventory"] = actual
                differences = [k for k in expected if expected[k] != actual[k]]
                if differences:
                    raise ValueError(f"Reopened DWG differs in {', '.join(differences)}")
            with stage("plot_pdf") as step:
                _native(step, install, dwg, pdf, Path(profile), timeout)
                executor._validate_pdf(pdf)
                step["pages"] = len(PdfReader(pdf).pages)
                if step["pages"] != 1:
                    raise ValueError("Expected a single model-space plot")
        with stage("render_png") as step:
            step.update(_rasterize(pdf, png))
    except AutoCADNotInstalledError:
        report["status"] = "unavailable"
    except Exception as exc:
        report.update(status="failed", error=str(exc))
    else:
        report["status"] = "passed"
    report["finished_utc"] = _now()
    persist()
    return report_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("native-regression-runs"))
    parser.add_argument("--autocad-path", type=Path, help="AutoCAD installation or executable")
    parser.add_argument("--timeout", type=float, default=120, help="Seconds per native process")
    args = parser.parse_args(argv)
    if not isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    path = run_regression(args.output_dir, autocad_path=args.autocad_path, timeout=args.timeout)
    status = json.loads(path.read_text(encoding="utf-8"))["status"]
    print(json.dumps({"status": status, "report": str(path)}, ensure_ascii=True))
    return {"passed": 0, "failed": 1, "unavailable": 2}[status]


if __name__ == "__main__":
    raise SystemExit(main())
