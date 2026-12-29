"""Isolated Windows guide migration and the legacy cad_cn.py entry. No CAD or network."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).resolve().parents[1]
REPO = BUNDLE.parents[1]
SHIM = BUNDLE / "overlay/scripts/cad_cn.py"
SHIM_REL = "cad-operations/scripts/cad_cn.py"
# Exact bytes shipped in CAD-Skill-2.18.0-Win64.exe, including CRLF.
OLD_SHIM = b'''"""Compatibility entry for installed skills and the offline installer probe."""
from cad_skill_core.cad_cn import LAYERS, main, run

__all__ = ["LAYERS", "main", "run"]

if __name__ == "__main__":
    raise SystemExit(main())
'''.replace(b"\n", b"\r\n")
OLD_GUIDE = "2f55e0cabd7965c3576d6f322898f70748cc6fb3f9e9e5d3cbd9c51d01949a39"


def _module(name):
    spec = importlib.util.spec_from_file_location("test_bundle_" + name, BUNDLE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CompatibilityEntryTests(unittest.TestCase):
    def test_version_bound_guides_from_the_published_2180_bundle_can_migrate(self):
        # The archived workflow checks both version and bundle_id in PowerShell.
        # Keeping that old guide can reject a working installation after upgrade.
        published = {
            "drawing-workflow.md": "5e6e56d361414865d972ba197005ebf296ae503f933317d6d923a7fcb6037e28",
            "solidworks-mcp.md": "e5825cf68287ba0c2fbbe1faf4d6ad7ea44bac79d0209e8617f1c9e79f2676e6",
            "unified-acceptance-and-delivery.md": "b794bbb59a6386851c9da444f8b4a9edfcba1d568bf1b2c6e5f2adb3a88afb80",
        }
        legacy = json.loads((BUNDLE / "legacy.json").read_bytes())
        for name, digest in published.items():
            with self.subTest(guide=name):
                self.assertIn(digest, legacy.get("cad-operations/references/" + name, []))

    def test_unbound_python_stops_before_loading_an_external_package(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            script = folder / "cad_cn.py"
            script.write_bytes(SHIM.read_bytes())
            (folder / "cad_skill_core.py").write_text("raise RuntimeError('loaded stale Python')", encoding="ascii")
            for flags in ([], ["-I"]):
                with self.subTest(flags=flags):
                    p = subprocess.run(
                        [sys.executable, *flags, "-B", "-S", "-X", "utf8", script, "--help"],
                        cwd=folder, capture_output=True, timeout=30,
                    )
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(b"cad-cn.exe", p.stderr)
                    self.assertIn(b"--runtime-info", p.stderr)
                    self.assertNotIn(b"Traceback", p.stderr)

    def test_chosen_portable_runtime_takes_precedence_and_stale_marker_stops(self):
        fake = SimpleNamespace(LAYERS={}, run=object(), main=lambda: 0)
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"cad_skill_core.cad_cn": fake}):
            namespace = runpy.run_path(str(SHIM))
            self.assertIs(namespace["run"], fake.run)
            home = Path(temp) / "portable chosen"
            runtime = home / "v/r123456789abc"
            python = runtime / "py/python.exe"
            python.parent.mkdir(parents=True)
            marker = home / "active.txt"
            marker.write_text(runtime.name, encoding="ascii")
            flags = SimpleNamespace(isolated=True, ignore_environment=True, no_user_site=True)
            with patch.object(sys, "flags", flags), patch.object(sys, "executable", str(python)), \
                    patch.object(sys, "path", [str(python.parent / "pkgs")]), \
                    patch.dict(os.environ, LOCALAPPDATA=temp, LIBREDWG_BIN_DIR=str(runtime / "dwg"),
                               CAD_DISABLE_USER_TOOLS="1"):
                self.assertTrue(namespace["_private_launcher"]())
                marker.write_text("r999999999999", encoding="ascii")
                self.assertFalse(namespace["_private_launcher"]())


@unittest.skipUnless(os.name == "nt", "Windows installer")
class OfflineEntryUpgradeTests(unittest.TestCase):
    def test_all_registered_skills_start_with_scoped_dwg_checks(self):
        build = _module("build")
        version = tomllib.loads((REPO / "pyproject.toml").read_text("utf8"))["project"]["version"]
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            build.assemble_skills(REPO, output, version)
            guides = list((output / "skills").glob("*/SKILL.md"))
            self.assertEqual(len(guides), 10)
            for file in guides:
                with self.subTest(skill=file.parent.name):
                    text = file.read_text("utf8")
                    run = "& (Join-Path $cadHome 'cad-skill.exe') "
                    self.assertIn("仅未指定时", text[:text.index(run + "--runtime-info")])
                    self.assertIn(run + "setup-dwg --check-only --json", text)
                    self.assertIn(run + "--doctor --json", text)
                    self.assertNotIn("cad-skill.exe --runtime-info", text)
                    self.assertIn("不要单独下载转换器", text)
                    self.assertIn("ACadSharp", text)
                    self.assertEqual(text.count("**Windows 整合包"), 1)

    def test_missing_manifest_updates_published_helper_only_and_rollback_restores_it(self):
        m = _module("install")
        legacy = json.loads((BUNDLE / "legacy.json").read_bytes())
        self.assertIn(OLD_GUIDE, legacy["cad-operations/SKILL.md"])
        self.assertIn(m.sha(OLD_SHIM), legacy[SHIM_REL])
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            m.APP = home / "CAD-Skill"
            m.ID = "r123456789abc"
            m.BUNDLE = m.APP / "v" / m.ID
            packaged = m.BUNDLE / "skills" / SHIM_REL
            packaged.parent.mkdir(parents=True)
            packaged.write_bytes(SHIM.read_bytes())
            updated = packaged.read_bytes()
            entries = {"cad-operations": "directory", "cad-operations/scripts": "directory", SHIM_REL: m.sha(updated)}
            manifest = {"schema": 1, "version": "2.18.1", "entries": entries, "local_overrides": {}}
            roots = {"app": m.APP, "codex": home / ".codex/skills", "agents": home / ".agents/skills"}
            custom = OLD_SHIM + b"# Workshop customization\r\n"
            changes, conflicts = [], []
            for key, original in (("codex", OLD_SHIM), ("agents", custom)):
                path = roots[key] / SHIM_REL
                path.parent.mkdir(parents=True)
                path.write_bytes(original)
                changes.extend(m.changes_for_skills(key, roots[key], manifest, legacy, conflicts))
            self.assertEqual(conflicts, [("agents", SHIM_REL)])
            history = m.make_backup(roots, changes, conflicts)
            m.commit(roots, changes)
            self.assertEqual((roots["codex"] / SHIM_REL).read_bytes(), updated)
            self.assertEqual((roots["agents"] / SHIM_REL).read_bytes(), custom)
            m.restore(roots, entries, history.name, ask=False)
            self.assertEqual((roots["codex"] / SHIM_REL).read_bytes(), OLD_SHIM)
            self.assertEqual((roots["agents"] / SHIM_REL).read_bytes(), custom)
            self.assertFalse((roots["codex"] / m.MANIFEST).exists())
