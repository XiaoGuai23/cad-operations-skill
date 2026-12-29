"""Run the reducer housing regression with the installed Windows launchers.

Only use a trusted local release and its verified SHA-256. Run with -I -B.
The drawing and all registrations live in a new disposable profile.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_engines import digest, profile, require

FIXTURE = HERE.parents[2] / "runtime/cad-2d-skill/tests/fixtures/reducer_housing/drawing-spec.json"


def exercise(setup, home):
    env = profile(home)
    app = home / "LocalAppData/CAD-Skill"
    cad = app / "cad-skill.exe"
    python = app / "python-cad.exe"

    def invoke(program, *argv, expected=0):
        proc = subprocess.run([str(program), *map(str, argv)], cwd=home, env=env, input=b"",
                              timeout=480, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        require(proc.returncode == expected, (program.name, argv[0], proc.returncode,
                                              proc.stderr[-500:].decode("utf8", "replace")))
        return proc.stdout

    def cli(*argv, expected=0):
        return json.loads(invoke(cad, *argv, "--json", expected=expected))

    require((home / ".cad-test").is_file(), "Missing sandbox marker")
    invoke(setup, "--sandbox", home)
    identity = cli("--runtime-info")
    require(identity["version"] == "2.17.6" and identity["python_isolated"] and
            Path(identity["command"]) == cad, identity)
    job = home / "箱体"
    (job / "input").mkdir(parents=True)
    (job / "work").mkdir()
    spec = job / "input/drawing-spec.json"
    shutil.copyfile(FIXTURE, spec)
    (job / "input/project.md").write_text("FreeCAD TechDraw 3-view coordinates. Regression only.\n",
                                           encoding="utf8")
    require(cli("validate-spec", spec)["status"] == "valid", "Invalid control specification")
    run = cli("run", job, "--no-autocad")
    audit = json.loads((job / "output/audit.json").read_bytes())
    require(run["status"] == "partial" and run["delivery_allowed"] is False, run)
    required = {"load_spec", "preflight", "write_dxf", "inspect_drawing", "audit_mechanical_dfm", "review_drawing"}
    require(required <= {c["operation"] for c in audit["pipeline_calls"]}, "Incomplete trace")
    dxf = job / "output/drawing.dxf"
    report = job / "acceptance.json"
    products = job / "release"
    result = cli("acceptance", dxf, "--spec", spec, "--tier", "delivery", "--driver", "opensource",
                 "--delivery-dir", products, "--out", report)
    require(result["status"] == "passed" and result["delivery_allowed"] is True, result.get("status"))
    workflow = result["workflow"]
    require(workflow["origin"] == "controlled_pipeline" and workflow["inspection"]["native_dimensions"] == 9
            and workflow["inspection"]["source_entities"] == 94, "Housing structure changed")
    require(all(check["status"] == "passed" for check in result["checks"]), "Incomplete acceptance")
    files = (dxf, products / "drawing.dwg", products / "drawing.pdf", report)
    hashes = list(map(digest, files))
    check_report = (
        "import sys,json\n"
        "from cad_skill_core.inspection.unified_acceptance import verify_acceptance_report_freshness as verify\n"
        "print(json.dumps(verify(sys.argv[1],expected_target_dxf=sys.argv[2])))"
    )

    def fresh():
        return json.loads(invoke(python, "-c", check_report, report, dxf))["fresh"]

    require(fresh(), "New evidence did not survive process restart")
    reopened = cli("convert", files[1], "--output-dir", job / "reopened")
    dims = reopened["native_dimensions"]
    require(dims["count"] == dims["measured"] == 9 and dims["overridden"] == dims["suppressed"] == 0,
            "Native dimensions changed on readback")
    require(not reopened["delivery_allowed"], "Conversion promoted a working copy")
    print("PASS controlled generation, 94 source entities, 9 measured dimensions, DWG/PDF and fresh evidence")
    for state in ("incomplete", "blocked", "failed", "pending_confirmation"):
        folder = home / state
        folder.mkdir()
        copy = folder / "external.dxf"
        shutil.copyfile(dxf, copy)
        raw = json.loads(FIXTURE.read_bytes())
        raw["validation"]["readiness"] = state
        (folder / "drawing-spec.json").write_text(json.dumps(raw), encoding="utf8")
        denied = cli("acceptance", copy, "--tier", "delivery", "--allow-pending", "--driver", "opensource",
                     "--delivery-dir", folder / "products", expected=1)
        require(denied["workflow"]["origin"] == "external" and not denied["delivery_allowed"], state)
        require("READINESS_" + state.upper() in {i["code"] for i in denied["workflow"]["issues"]}, state)
        require(not any(p.suffix.lower() in {".pdf", ".dwg"} for p in folder.rglob("*")), state)
    weaker = json.loads(FIXTURE.read_bytes())
    weaker["dimensions"].pop()
    spec.write_text(json.dumps(weaker), encoding="utf8")
    require(not fresh(), "Stale approval survived a deleted dimension")
    require(cli("run", job, "--no-autocad", expected=1)["status"] == "failed", "Weakened rerun")
    require(hashes == list(map(digest, files)), "Previous files were replaced")
    print("PASS external origin, four readiness gates, changed spec and blocked rerun")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    exe = args.installer.resolve(strict=True)
    parent = Path(gettempdir()).resolve(strict=True)
    require(os.name == "nt" and all(re.fullmatch(r"[A-Za-z]:", p.drive) for p in (parent, exe)),
            "Use local Windows drives")
    require(exe.name == "CAD-Skill-2.17.6-Win64.exe" and digest(exe) == args.sha256.lower(),
            "Verify installer name and SHA-256 first")
    with TemporaryDirectory(prefix="cad-p0-", dir=parent) as temp:
        exercise(exe, Path(temp) / "验收 A")
