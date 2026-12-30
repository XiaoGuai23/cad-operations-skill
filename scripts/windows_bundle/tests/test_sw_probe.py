"""Offline contract for the stand-alone SW 2026 probe. Never attach to a desktop."""
from copy import deepcopy
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock
from tempfile import TemporaryDirectory
from zipfile import ZipFile

HERE = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeTests(TestCase):
    def setUp(self):
        self.assertTrue((HERE / "sw_probe.py").is_file(), "portable probe entry point missing")
        self.probe = load("sw_probe")
        self.native = dict(status="verified", features=6, driving_dimensions=24,
                           fixed_centers=20, paired_centers=8)
        self.report = dict(
            status="verified", phase="complete", simulation=False, revision="34.4.1",
            document_types=[1, 1, 1], planned_features=6, driving_dimensions=24,
            verified_fixed_circle_centers=20, edit_probe=dict(paired_centers_checked=8),
            readback=[
                dict(id="f" + str(i), dimensions=[
                    dict(key="D1@BoltSketch", role="diameter_1", value_mm=12)
                ] if i == 5 else []) for i in range(1, 7)
            ],
            diameter_probe=dict(
                parameter="D1@BoltSketch", pilot_id="f5", original_mm=12, probe_mm=11.9,
                restored_mm=12.0, original_volume_mm3=103000, probe_volume_mm3=103005,
                restored_volume_mm3=103000, paired_centers_checked=8, restored=True,
                saved_changes=False,
            ),
        )

    def test_after_native_verification_requires_the_2026_flange_contract(self):
        self.assertTrue(self.probe.flange_verified(self.native, self.report))
        for key, value in (
            ("simulation", True), ("revision", "33.4.1"), ("revision", "34.x"),
            ("phase", "readback"), ("document_types", [1, 1]), ("document_types", [True, 1, 1]),
            ("document_types", [1, 2, 1]), ("driving_dimensions", 23), ("planned_features", 5),
            ("verified_fixed_circle_centers", 19), ("diameter_probe", None),
            ("edit_probe", {"paired_centers_checked": 7}), ("readback", []),
        ):
            with self.subTest(key=key, value=value):
                self.assertFalse(self.probe.flange_verified(self.native, {**self.report, key: value}))
        self.assertFalse(self.probe.flange_verified({**self.native, "status": "failed"}, self.report))

    def test_trial_rejects_wrong_pilot_or_no_geometry_or_restoration(self):
        for key, value in (
            ("pilot_id", "f4"), ("parameter", "D1@OtherSketch"), ("probe_mm", 12),
            ("probe_mm", -0.1), ("probe_mm", float("nan")), ("original_mm", 15),
            ("restored_mm", 11.9), ("probe_volume_mm3", 103000),
            ("restored_volume_mm3", 103005), ("original_volume_mm3", float("inf")),
            ("paired_centers_checked", 7), ("restored", False), ("saved_changes", True),
        ):
            with self.subTest(key=key):
                report = deepcopy(self.report)
                report["diameter_probe"][key] = value
                self.assertFalse(self.probe.flange_verified(self.native, report))

    def test_feedback_never_copies_exceptions_paths_or_free_text(self):
        private = r"C:\Users\private-person\secret.SLDPRT"
        report = dict(message=private, phase="preflight", feature_id=private, revision="34.5\n" + private,
                      error_type=private, warnings=[private], hresult="0x8002802B", filename=private)
        summary = self.probe.feedback("failed", report, "a" * 40)
        self.assertNotIn("private-person", json.dumps(summary))
        self.assertEqual((summary["phase"], summary["hresult"]), ("preflight", "0x8002802B"))
        self.assertEqual(summary["status"], "failed")

    def test_only_known_hidden_document_reason_is_safe_to_share(self):
        details = dict(phase="close_probe", stop_reason="hidden_document")
        summary = self.probe.feedback("failed", details, "a" * 40)
        self.assertEqual((summary.get("phase"), summary.get("stop_reason")), ("close_probe", "hidden_document"))
        details["stop_reason"] = r"C:\private\other.SLDPRT"
        self.assertNotIn("stop_reason", self.probe.feedback("failed", details, "a" * 40))

    def test_feedback_preserves_volume_trial_and_failed_preference_restoration(self):
        self.report.update(probe_open_warnings=2, preferences=[{"restored": True}],
                           sha256="b" * 64, plan_sha256="d" * 64)
        summary = self.probe.feedback("verified", self.report, "a" * 40)
        self.assertEqual((summary["part_sha256"], summary["plan_sha256"]), ("b" * 64, "d" * 64))
        self.report["sha256"] = r"C:\private\other.SLDPRT"
        self.assertNotIn("part_sha256", self.probe.feedback("verified", self.report, "a" * 40))
        self.assertEqual(summary.get("volume_mm3"), [103000, 103005, 103000])
        self.assertEqual(summary["probe_open_warnings"], 2)
        self.assertIs(summary["preferences_restored"], True)
        self.report["preferences"].append({"restored": False})
        summary = self.probe.feedback("failed", self.report, "a" * 40)
        self.assertIs(summary["preferences_restored"], False)
        self.assertNotIn("preferences_restored", self.probe.feedback("cancelled", {}, "a" * 40))

    def test_archive_has_short_root_and_never_contains_run_data(self):
        build = load("build_sw_probe")
        sha = "a" * 40
        tools = SimpleNamespace(digest=lambda p: hashlib.sha256(p.read_bytes()).hexdigest())
        with TemporaryDirectory() as tmp, mock.patch.object(build, "git", side_effect=[sha, ""]):
            # Match main(): the workspace may be under a redirected runner TEMP.
            # Resolve it before creating any files, never the individual payload entries.
            work = Path(tmp).resolve(strict=True)
            root, out = work / "portable", work / "out"
            for rel in ("runs/private/part.SLDPRT", "runs/private/feedback.json", "SW-Probe.exe",
                        "使用说明.txt", "runtime/py/python.exe"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"sample")
            index = tools.digest(root / "runtime/py/python.exe") + " py/python.exe\n"
            (root.parent / "index.txt").write_text(index)
            with redirect_stdout(io.StringIO()):
                build.archive(tools, root, out, sha)
            (package,) = out.glob("*.zip")
            self.assertIn(sha[:12], package.name)
            with ZipFile(package) as z:
                self.assertEqual(set(z.namelist()), {
                    "SW2026/SW-Probe.exe", "SW2026/使用说明.txt", "SW2026/runtime/py/python.exe",
                })
            self.assertEqual((out / "SHA256SUMS.txt").read_text().strip(), tools.digest(package) + "  " + package.name)

    def test_missing_or_mutated_runtime_cannot_be_archived(self):
        build = load("build_sw_probe")
        tools = SimpleNamespace(digest=lambda p: hashlib.sha256(p.read_bytes()).hexdigest())
        with TemporaryDirectory() as tmp, mock.patch.object(build, "git", side_effect=["a" * 40, ""]):
            work = Path(tmp).resolve(strict=True)
            root = work / "portable"
            (root / "runtime").mkdir(parents=True)
            (root / "SW-Probe.exe").write_bytes(b"launcher")
            (root / "使用说明.txt").write_bytes(b"description")
            (root / "runtime/script.py").write_bytes(b"changed")
            (root.parent / "index.txt").write_text("0" * 64 + " script.py\n")
            with self.assertRaisesRegex(ValueError, "Archive verification failed"):
                build.archive(tools, root, work / "out", "a" * 40)
            with mock.patch.object(Path, "resolve", return_value=work / "other"):
                with self.assertRaisesRegex(ValueError, "Unexpected redirection"):
                    build.archive(tools, root, work / "redirected", "a" * 40)

    def test_self_check_never_calls_native_and_live_requires_confirmation(self):
        runs = []

        # Only the external desktop boundary is replaced. No COM calls are allowed in CI.
        def export(part, directory, *, confirm, required_major):
            self.assertTrue((directory / "part.swmodel.json").is_file())
            runs.append((confirm, required_major))
            (directory / "sw-report.json").write_text('{"status":"cancelled","phase":"confirm"}')
            return {"status": "cancelled"}, None

        part = SimpleNamespace(model={"name": "flange"})
        delivery = SimpleNamespace(export_native=export,
                                   save_json=lambda p, obj: p.write_text(json.dumps(obj)))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, _ = self.probe.exercise(delivery, part, root, live=False)
            self.assertEqual(status, "self_check_passed")
            self.assertEqual(runs, [])
            self.assertEqual(list(root.iterdir()), [])
            status, _ = self.probe.exercise(delivery, part, root, live=True)
            self.assertEqual(status, "cancelled")
            self.assertEqual(runs, [(True, 34)])

    def test_release_rejects_unbound_or_modified_source(self):
        self.assertTrue((HERE / "build_sw_probe.py").is_file())
        build = load("build_sw_probe")
        sha = "a" * 40
        self.assertEqual(build.checked_revision(sha, sha, ""), sha)
        for wanted, actual, dirty in (
            (sha[:12], sha, ""), (sha, "b" * 40, ""), (sha, sha, "?? untracked"),
            (sha, sha, " M scripts/windows_bundle/SwBridge.cs"),
        ):
            with self.assertRaises(ValueError):
                build.checked_revision(wanted, actual, dirty)
