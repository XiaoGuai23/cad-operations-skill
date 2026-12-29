"""Offline checks for local page readiness, launch handoff and retry."""
import contextlib
import importlib.util
import io
import mmap
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock, skipUnless
import uuid


_spec = importlib.util.spec_from_file_location(
    "bundle_studio", Path(__file__).resolve().parents[1] / "studio.py"
)
studio = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(studio)


class StudioTests(TestCase):
    def setUp(self):
        self.server = SimpleNamespace(started=True, should_exit=False)
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.browse = self.enterContext(mock.patch.object(studio, "_open_browser", return_value=True))
        self.sleep = self.enterContext(mock.patch.object(studio.time, "sleep"))

    def test_no_redirects_or_proxy(self):
        with mock.patch.object(studio.http.client, "HTTPConnection") as http:
            page = http.return_value.getresponse.return_value
            page.getheader.return_value = "text/html; charset=utf-8"
            page.read.return_value = b"<html>Studio</html>"
            for code in (302, 404, 503, 200):
                page.status = code
                self.assertEqual(studio._page_ready(45678, "studio"), code == 200)
            http.assert_called_with("127.0.0.1", 45678, timeout=2)
            http.return_value.request.assert_called_with("GET", "/studio")
            http.return_value.request.side_effect = TimeoutError
            self.assertFalse(studio._page_ready(45678, "studio"))
            self.assertEqual(http.return_value.close.call_count, 5)

    def test_slow_page_opens_once_after_ready(self):
        with mock.patch.object(studio, "_page_ready", side_effect=[False, False, True]), \
                mock.patch.object(studio.time, "monotonic", side_effect=[0, 31]), \
                mock.patch.object(studio, "_notify_installer") as signal:
            studio._ready(self.server, 45678, "studio", "test", True)
        self.assertEqual(self.sleep.call_count, 2)
        signal.assert_called_once_with(45678)
        self.browse.assert_called_once_with("http://127.0.0.1:45678/studio")
        self.assertIn("等待", self.output.getvalue())

    def test_stopping_during_probe_does_not_launch(self):
        def stop(*args):
            self.server.should_exit = True
            return True
        with mock.patch.object(studio, "_page_ready", side_effect=stop):
            studio._ready(self.server, 45678, "studio", "test", True)
        self.browse.assert_not_called()

    def test_no_browser_still_prints_solidworks_url(self):
        with mock.patch.object(studio, "_page_ready", return_value=True), \
                mock.patch.object(studio, "_notify_installer"):
            studio._ready(self.server, 45678, "solidworks", "test", False)
        self.assertIn("http://127.0.0.1:45678/solidworks", self.output.getvalue())
        self.browse.assert_not_called()

    def test_browser_failure_offers_explicit_retry(self):
        self.browse.side_effect = [False, True]
        with mock.patch.object(studio, "_page_ready", return_value=True), \
                mock.patch.object(studio, "_notify_installer"), \
                mock.patch.object(studio.sys, "stdin", isatty=lambda: True), \
                mock.patch("builtins.input", return_value="") as prompt:
            studio._ready(self.server, 45678, "studio", "test", True)
        prompt.assert_called_once()
        self.assertIn("未能打开默认浏览器", self.output.getvalue())
        self.assertEqual(self.browse.call_count, 2)

    @skipUnless(os.name == "nt", "Windows readiness signal")
    def test_private_signal_contains_only_port(self):
        token = uuid.uuid4().hex
        with mock.patch.dict(os.environ, CAD_STUDIO_READY_ID=token), \
                mmap.mmap(-1, 4, tagname="Local\\CADStudio-" + token) as shared:
            studio._notify_installer(45678)
            self.assertEqual(int.from_bytes(shared[:], "little"), 45678)
            self.assertNotIn("CAD_STUDIO_READY_ID", os.environ)
