"""Synthetic Windows PATH order checks. Never inspect or run commands from the real PATH."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import tempfile
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "path_diagnostics.py"
spec = importlib.util.spec_from_file_location("test_diagnostics", source)
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)


class PathOrderTests(unittest.TestCase):
    def setUp(self):
        self.app = PureWindowsPath(r"D:\test\CAD-Skill")
        self.old = PureWindowsPath(r"C:\test\old Python\Scripts")
        self.files = {}
        self.probed = []
        self.drives = []
        for target, method in [("_local_drive", self.local), ("_metadata", self.metadata)]:
            guard = patch.object(diag, target, method)
            guard.start()
            self.addCleanup(guard.stop)

    def local(self, anchor):
        self.drives.append(anchor)
        return anchor in ("C:\\", "D:\\")

    def metadata(self, path):
        self.probed.append(path)
        return self.files.get(path, "absent" if path.suffix else "directory")

    def inspect(self, directories, extensions=".COM;.EXE;.BAT;.CMD", **kwargs):
        return diag.inspect_path(self.app, ";".join(str(path) for path in directories), extensions, **kwargs)

    def test_empty_path_never_falls_back_to_process_environment(self):
        report = self.inspect([], "")
        self.assertEqual(report["cad_skill_status"], "missing")
        self.assertTrue(report["use_cad_shell"])
        self.assertIn("CAD Skill Shell", report["advice"])
        self.assertIn("PowerShell", report["scope"])
        self.assertEqual(set(report["commands"]), {
            "cad-skill", "cad-cn", "python-cad", "python", "python3", "py", "dwg2dxf", "dxf2dwg"})
        for details in report["commands"].values():
            self.assertIsNone(details["first"])
            self.assertEqual(details["matches"], [])
            self.assertFalse(details["ambiguous"])
        self.assertFalse(self.probed or self.drives)

    def test_directory_before_extension_and_cwd_only_if_explicit(self):
        cwd = PureWindowsPath("C:/test/project")
        self.files.update({
            self.app/"cad-skill.exe": "file", self.old/"cad-skill.CMD": "file",
            self.old/"cad-skill.bat": "file", cwd/"cad-skill.exe": "file"})
        report = self.inspect([self.old, self.app], ".exe;.CMD;.BAT;.cmd")
        command = report["commands"]["cad-skill"]
        self.assertEqual(command["status"], "external")
        self.assertEqual(command["first"], str(self.old/"cad-skill.cmd"))
        self.assertEqual([m["path"] for m in command["matches"]],
                         [str(self.old/"cad-skill.cmd"), str(self.old/"cad-skill.bat"), str(self.app/"cad-skill.exe")])
        self.assertEqual(report["conflicts"], ["cad-skill"])
        self.assertEqual(report["ambiguous"], ["cad-skill"])
        self.assertTrue(report["use_cad_shell"])
        report = self.inspect([self.app, cwd, self.old], cwd=cwd)
        items = report["commands"]["cad-skill"]["matches"]
        self.assertEqual([m["source"] for m in items], ["cwd", "path", "path", "path"])
        self.assertEqual(items[0]["path"], str(cwd/"cad-skill.exe"))

    def test_separate_bundle_roots_from_system_python(self):
        py = self.app / "v/r123456789abc/py"
        dwg = py.parent / "dwg"
        for name in ("cad-skill", "cad-cn", "python-cad"):
            self.files[self.app / (name+".exe")] = "file"
        self.files.update({py/"python.exe": "file", self.old/"python.exe": "file", self.old/"py.exe": "file",
                           dwg/"dxf2dwg.exe": "file", dwg/"dwg2dxf.exe": "file", self.old/"cad-skill.exe": "file"})
        report = self.inspect([self.app, py, dwg, self.old])
        self.assertFalse(report["conflicts"] or report["use_cad_shell"])
        self.assertEqual(report["cad_skill_status"], "bundle")
        self.assertEqual(report["ambiguous"], ["cad-skill", "python"])
        self.assertEqual(report["commands"]["py"]["status"], "external")
        for name in ("python", "dxf2dwg", "dwg2dxf"):
            self.assertEqual(report["commands"][name]["status"], "bundle")

    def test_wrong_executable_in_exact_directory_and_duplicate_path(self):
        self.files[self.app / "cad-skill.cmd"] = "file"
        self.files[self.app / "cad-skill.exe"] = "file"
        report = self.inspect([self.app, str(self.app).swapcase(), str(self.app)+"\\"], ".CMD;.EXE")
        self.assertEqual(report["conflicts"], ["cad-skill"])
        self.assertEqual(len(report["commands"]["cad-skill"]["matches"]), 2)
        self.assertEqual(self.probed.count(self.app/"cad-skill.exe"), 1)

    def test_network_device_relative_unexpanded_and_reparse_paths_not_probed(self):
        self.files[PureWindowsPath("C:/test/junction")] = "unknown"
        self.files[self.app / "cad-skill.exe"] = "file"
        paths = [r"\\server\private-share\bin", r"\\?\C:\private-device", r"..\private-relative",
                 r"X:\private-mapped-drive", r"%HOME%\private-variable", r"C:\test\junction\private-subfolder",
                 r"C:\test\..\private-traversal", r"C:\test\private:ads", "C:private", "C:/aux/private", self.app]
        report = self.inspect(paths)
        self.assertEqual(report["skipped"], 10)
        self.assertEqual(report["cad_skill_status"], "uncertain")
        self.assertTrue(report["use_cad_shell"])
        self.assertEqual(report["commands"]["cad-skill"]["first_kind"], "bundle")
        self.assertNotIn("private", json.dumps(report))
        self.assertFalse(any("private" in str(item) for item in self.probed))
        self.assertNotIn(r"\\server", str(self.drives))

    def test_no_following_reparse_files_or_app_execution_aliases(self):
        aliases = PureWindowsPath(r"C:\test\Microsoft\WindowsApps")
        self.files[aliases / "python3.exe"] = "file"
        self.files[self.old / "python.exe"] = "alias"
        self.files[self.old / "cad-cn.exe"] = "unknown"
        self.files[self.app / "cad-cn.exe"] = "file"
        report = self.inspect([self.old, aliases, self.app])
        for key in ("python", "python3"):
            command = report["commands"][key]
            self.assertEqual(command["status"], "alias")
            self.assertTrue(command["ambiguous"])
            self.assertIn("别名", command["note"])
        self.assertEqual(report["skipped_files"], 1)
        self.assertEqual(report["commands"]["cad-cn"]["status"], "uncertain")
        self.assertFalse(report["conflicts"])

    def test_unknown_or_missing_pathext_is_disclosed(self):
        self.files[self.app / "cad-skill.exe"] = "file"
        defaults = self.inspect([self.app], "")
        self.assertEqual(defaults["cad_skill_status"], "bundle")
        self.assertIn("估算", defaults["scope"])
        unsupported = self.inspect([self.app], ".;")
        self.assertEqual(unsupported["cad_skill_status"], "uncertain")
        self.assertIsNone(unsupported["commands"]["cad-skill"]["first"])
        self.assertEqual(unsupported["skipped_extensions"], 1)

    def test_malformed_extensions_and_late_skips(self):
        self.files[self.app / "cad-skill.exe"] = "file"
        report = self.inspect([self.app, "relative"], ".EXE")
        self.assertEqual(report["cad_skill_status"], "bundle")
        self.assertTrue(report["commands"]["cad-skill"]["incomplete"])
        self.assertEqual(report["commands"]["py"]["status"], "uncertain")
        report = self.inspect([self.app], ".EXE;.\\private;.CMD:private;.*")
        self.assertEqual(report["skipped_extensions"], 3)
        self.assertTrue(report["use_cad_shell"])
        self.assertNotIn("private", json.dumps(report))
        self.assertFalse(any("private" in str(item) for item in self.probed))

    def test_do_not_report_unmatched_path_strings_or_read_contents(self):
        root = PureWindowsPath("D:/test/测试;资料")
        self.files[root / "cad-cn.cmd"] = "file"
        with patch("builtins.open", side_effect=AssertionError("opened a file")), \
             patch("pathlib.Path.open", side_effect=AssertionError("opened a file")), \
             patch("subprocess.Popen", side_effect=AssertionError("started a process")):
            report = self.inspect(['"'+str(root)+'"', r"C:\test\not-for-logs"])
        self.assertEqual(report["commands"]["cad-cn"]["first"], str(root / "cad-cn.cmd"))
        self.assertNotIn("not-for-logs", json.dumps(report))
        self.assertEqual(report["conflicts"], ["cad-cn"])


@unittest.skipUnless(os.name == "nt", "Read native file metadata on Windows")
class NativeMetadataTests(unittest.TestCase):
    def test_placeholder_files_in_isolated_profile(self):
        with tempfile.TemporaryDirectory(prefix="cad-path-") as tmp:
            home = Path(tmp).resolve()
            app = home / "CAD-Skill"
            old = home / "旧路径 测试"
            for directory in (app, old):
                directory.mkdir()
            (app/"cad-skill.exe").write_bytes(b"inert placeholder")
            (old/"cad-skill.CMD").write_bytes(b"inert placeholder")
            (old/"python.exe").write_bytes(b"inert placeholder")
            (old/"py.cmd").mkdir()
            with patch("builtins.open", side_effect=AssertionError("unexpected file open")), \
                 patch("pathlib.Path.open", side_effect=AssertionError("unexpected file open")), \
                 patch("subprocess.Popen", side_effect=AssertionError("unexpected process creation")):
                report = diag.inspect_path(app, f'"{old}";{app}', ".COM;.EXE;.CMD")
            self.assertEqual(report["conflicts"], ["cad-skill"])
            self.assertEqual(report["commands"]["py"]["status"], "missing")
            self.assertEqual(report["commands"]["python"]["status"], "external")
            self.assertEqual(report["commands"]["cad-skill"]["matches"][-1]["kind"], "bundle")
            self.assertNotIn("placeholder", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
