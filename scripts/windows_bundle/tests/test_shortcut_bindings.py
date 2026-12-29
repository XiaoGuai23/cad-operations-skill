"""Use disposable profiles and inert targets. No shortcut or application is launched."""
import ctypes as ct
import importlib.util
import os
from pathlib import Path, PureWindowsPath
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "shortcut_bindings.py"
spec = importlib.util.spec_from_file_location("shortcut_bindings_test", source)
links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(links)


class ShortcutPaths(unittest.TestCase):
    def test_sandbox_only_has_explicit_targets(self):
        home = Path("test home")
        roaming = home / "AppData"
        with patch.object(links, "_known", side_effect=AssertionError("read the real profile")):
            targets = links.shortcut_targets(home, roaming, sandbox=True)
        programs = roaming / "Microsoft/Windows/Start Menu/Programs"
        self.assertEqual(targets, {
            "desktop_studio": home / "Desktop/CAD Studio.lnk",
            "desktop_solidworks": home / "Desktop/CAD SolidWorks.lnk",
            "programs_studio": programs / "CAD Studio.lnk",
            "programs_solidworks": programs / "CAD SolidWorks.lnk",
            "menu_studio": programs / "CAD Skill/CAD Studio.lnk",
            "menu_solidworks": programs / "CAD Skill/CAD SolidWorks.lnk",
            "menu_shell": programs / "CAD Skill/CAD Skill Shell.lnk",
        })

    def test_ignore_missing_optional_links_and_unknown_keys(self):
        for key in ["desktop_studio", "programs_studio", "desktop_solidworks", "programs_solidworks"]:
            new, status = links.plan_shortcut(key, None, Path("test"))
            self.assertIsNone(new)
            self.assertTrue(status.startswith("SKIP "))
        new, status = links.plan_shortcut("../anything", b"other", Path("test"))
        self.assertEqual(new, b"other")
        self.assertTrue(status.startswith("SKIP "))


@unittest.skipUnless(os.name == "nt", "Native .lnk creation requires Windows")
class WindowsShortcuts(unittest.TestCase):
    def setUp(self):
        # Keep the OS profile case when possible. Exceptionally deep temp roots
        # still need room for disposable target names and the legacy shell API.
        parent = Path(tempfile.gettempdir()).resolve()
        if len(str(parent).encode("utf-16-le")) > 2 * 175:
            parent = source.parents[2]
        temp = tempfile.TemporaryDirectory(prefix="cad-links-", dir=parent)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.app = self.home / "New App" / "CAD-Skill"
        self.app.mkdir(parents=True)
        self.old = self.home / "Prior" / "CAD-Skill"
        self.old.mkdir(parents=True)
        self.exe = self.old / "CAD Studio.exe"

    def plan(self, key, original, expected, app=None):
        replacement, status = links.plan_shortcut(key, original, app or self.app)
        self.assertTrue(status.startswith(expected+" "), status)
        if expected in ("SKIP", "CURRENT", "REVIEW"):
            self.assertEqual(replacement, original)
        else:
            self.assertNotEqual(replacement, original)
        return replacement

    def test_get_only_redirected_current_user_folders(self):
        roaming = self.home / "roaming"
        desktop = self.home / "local sync" / "Desktop"
        programs = self.home / "relocated" / "Programs"
        with patch.object(links, "_known", side_effect=[self.home, desktop, roaming, programs]):
            out = links.shortcut_targets(self.home, roaming, sandbox=False)
        self.assertEqual(out["desktop_studio"].parent, desktop)
        self.assertEqual(out["menu_shell"].parent, programs / "CAD Skill")
        with patch.object(links, "_known", return_value=self.home / "different-user"):
            self.assertEqual(links.shortcut_targets(self.home, roaming, sandbox=False), {})
        with patch.object(links, "_known", side_effect=[self.home, None, None]):
            self.assertEqual(links.shortcut_targets(self.home, roaming, sandbox=False), {})

    def test_menu_links_use_version_independent_root_before_extraction(self):
        for key, name in [("menu_studio", "CAD Studio.exe"), ("menu_solidworks", "CAD SolidWorks.exe"),
                          ("menu_shell", "CAD Shell.exe")]:
            data = self.plan(key, None, "CREATED")
            target, strings = links._read(data)
            self.assertEqual(target, self.app / name)
            self.assertEqual(strings[16], str(self.app))
            self.assertFalse(strings.get(32))
            (self.app / name).write_bytes(b"inert placeholder")
            self.plan(key, data, "CURRENT")
        self.assertFalse(list(self.home.rglob("*.lnk")))

    def test_stale_and_missing_target_with_unicode_spaces_and_argument(self):
        app = self.home / "项目 ★ 图纸" / "CAD-Skill"
        app.mkdir(parents=True)
        for name, key in [("CAD Studio.exe", "desktop_studio"), ("CAD SolidWorks.exe", "programs_solidworks")]:
            old = self.old / name
            for exists in (False, True):
                if exists:
                    old.write_bytes(b"testing only")
                data = links._create(old, "模型", "--no-browser", icon=True)
                if exists:
                    old.unlink()
                updated = self.plan(key, data, "UPDATED", app)
                target, values = links._read(updated)
                self.assertEqual(target, app / name)
                self.assertEqual(values[4], "模型")
                self.assertEqual(values[32], "--no-browser")
                self.assertEqual(values[64], str(target))
                self.plan(key, updated, "CURRENT", app)

    def test_special_characters_and_utf16_length_boundary(self):
        parent = self.home / "AC" / "#!sandbox.{a1b2-c3d4}"
        suffix = "CAD-Skill/CAD Studio.exe"
        used = len(str(parent / "x" / suffix).encode("utf-16-le")) // 2 - 1
        app = parent / ("a" * (242 - used)) / "CAD-Skill"
        app.mkdir(parents=True)
        link = self.plan("menu_studio", None, "CREATED", app)
        self.plan("menu_studio", link, "CURRENT", app)
        # A non-BMP character occupies two UTF-16 code units.
        too_long = parent / ("a" * (258 - used) + "\U00020000") / "CAD-Skill"
        with patch.object(links, "_create", side_effect=AssertionError("oversized target sent to shell")):
            for original in (None, link):
                result, status = links.plan_shortcut("menu_studio", original, too_long)
                self.assertEqual(result, original)
                self.assertTrue(status.startswith("REVIEW ") and "长度" in status)

    def test_profile_blocks_must_match_physical_prefix(self):
        data = links._create(self.exe)
        size = struct.unpack_from("<H", data, 76)[0]
        end = 78 + size
        target, prefixes, _ = links._local_id_list(data[78:end])
        offset = next(k for k, v in prefixes.items() if v == self.home)
        flags = struct.unpack_from("<I", data, 20)[0]
        if flags & 2:
            end += struct.unpack_from("<I", data, end)[0]
        for bit in (4, 8, 16, 32, 64):
            if flags & bit:
                end += 2 + 2 * struct.unpack_from("<H", data, end)[0]
        profile_guid = bytes.fromhex("8f856c5e220e60479afeea3317b67173")
        special = struct.pack("<4I", 16, 0xa0000005, 0x28, offset)
        known = struct.pack("<II16sI", 28, 0xa000000b, profile_guid, offset)
        def record(blocks):
            return data[:end] + blocks + bytes(4)
        with patch.object(links, "_known", return_value=self.home):
            self.assertEqual(links._read(record(special + known))[0], target)
            for blocks in (special, known, special + known + known, special + special + known,
                           special + known[:-4] + bytes(4), special + known.replace(profile_guid, bytes(16)),
                           special[:8] + bytes(4) + special[12:] + known):
                self.plan("desktop_studio", record(blocks), "REVIEW")
        with patch.object(links, "_known", return_value=self.home / "different"):
            self.plan("desktop_studio", record(special + known), "REVIEW")

    def test_only_matching_self_icon_can_use_profile_macro(self):
        def icon(wide, ansi=None):
            narrow = (ansi or wide).encode("mbcs", "replace")
            return struct.pack("<II260s520s", 788, 0xa0000007, narrow, wide.encode("utf-16-le"))
        profile = PureWindowsPath("C:/Users/fixture")
        target = profile / "CAD-Skill/CAD Studio.exe"
        relative = r"%USERPROFILE%\CAD-Skill\CAD Studio.exe"
        with patch.object(links, "_known", return_value=profile):
            self.assertTrue(links._self_icon(icon(relative), target))
            self.assertFalse(links._self_icon(icon(relative.replace("USERPROFILE", "OTHER")), target))
            self.assertFalse(links._self_icon(icon(relative.replace("Studio", "Shell")), target))
            with self.assertRaises(ValueError):
                links._self_icon(icon(relative, "different"), target)

    def test_never_replace_other_products_custom_args_or_misnamed_links(self):
        custom = links._create(self.exe, arguments="--custom private-argument")
        with patch.object(links, "_create", side_effect=AssertionError("unexpected rebinding")):
            data, status = links.plan_shortcut("menu_studio", custom, self.app)
            self.assertEqual(data, custom)
            self.assertTrue(status.startswith("REVIEW "))
            self.assertNotIn("private-argument", status)
        for target in [self.home / "CAD Studio.exe", self.old / "acad.exe",
                       self.old / "CAD SolidWorks.exe", self.old / "CAD Studio.cmd"]:
            self.plan("desktop_studio", links._create(target), "REVIEW")
        self.plan("menu_shell", links._create(self.old / "CAD Shell.exe", arguments="--no-browser"), "REVIEW")

    def test_invalid_locations_or_unrecognized_data_are_not_loaded(self):
        valid = links._create(self.exe)
        elevated = bytearray(valid)
        struct.pack_into("<I", elevated, 20, struct.unpack_from("<I", valid, 20)[0] | 0x2000)
        with patch.object(links, "_create", side_effect=AssertionError("untrusted data reused")):
            for raw in [b"", b"unrelated", bytes(262145), bytes(elevated), valid[:-1], valid+b"more",
                        valid[:78]+b"\x00\x00"+valid[80:], valid[:78]+b"\x14\x00\x1f\x58"+valid[82:]]:
                self.plan("menu_studio", raw, "REVIEW")
            for path in [Path(r"\\invalid.invalid\CAD-Skill"), Path(r"C:\temp\..\CAD-Skill"),
                         Path(r"C:\%USERPROFILE%\CAD-Skill"), self.home / "CustomApp"]:
                self.plan("menu_studio", None, "REVIEW", path)

    def test_partial_writes_and_link_info_disagreement_are_not_accepted(self):
        self.exe.write_bytes(b"unexecutable")
        valid = links._create(self.exe)
        with patch.object(links, "_create", side_effect=AssertionError("truncated link accepted")):
            for n in range(len(valid)):
                self.plan("desktop_studio", valid[:n], "REVIEW")
            info = 78 + struct.unpack_from("<H", valid, 76)[0]
            self.assertTrue(valid[20] & 2)
            clash = bytearray(valid)
            _, header, mode = struct.unpack_from("<III", valid, info)
            self.assertEqual(mode, 1)
            offset = struct.unpack_from("<I", valid, info+(28 if header == 36 else 16))[0]
            clash[info + offset] = ord("X") if clash[info + offset] != ord("X") else ord("Y")
            self.plan("desktop_studio", bytes(clash), "REVIEW")
            network = bytearray(valid)
            struct.pack_into("<I", network, info+8, 2)
            self.plan("desktop_studio", bytes(network), "REVIEW")

    def test_windows_script_host_interop_without_executing_targets(self):
        # The installer doesn't depend on WSH or PowerShell. Exercise a common
        # third-party link writer and independently read the resulting stable link.
        system = ct.create_unicode_buffer(32768)
        self.assertTrue(ct.WinDLL("kernel32", winmode=0x800).GetSystemDirectoryW(system, len(system)))
        shell = Path(system.value) / "WindowsPowerShell/v1.0/powershell.exe"
        if not shell.is_file():
            self.skipTest("Windows PowerShell unavailable")
        slot = self.home / "CAD Studio.lnk"
        env = dict(os.environ, CAD_TEST_LINK=str(slot), CAD_TEST_EXE=str(self.exe),
                   CAD_TEST_APP=str(self.app / self.exe.name))
        def powershell(code):
            subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command",
                            "$ErrorActionPreference='Stop'; $s=New-Object -ComObject WScript.Shell; "
                            "$link=$s.CreateShortcut($env:CAD_TEST_LINK); "+code],
                           cwd=self.home, env=env, stdin=subprocess.DEVNULL, check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
        powershell("$link.TargetPath=$env:CAD_TEST_EXE; $link.Arguments='--no-browser'; $link.Save()")
        source = slot.read_bytes()
        if links._read(source)[1].get(8):
            # The link's relative fallback must not name a different program.
            before = "CAD Studio.exe".encode("utf-16-le")
            pos = source.rindex(before)
            conflict = source[:pos] + "BAD Studio.exe".encode("utf-16-le") + source[pos+len(before):]
            self.plan("desktop_studio", conflict, "REVIEW")
        result = self.plan("desktop_studio", source, "UPDATED")
        slot.write_bytes(result)
        powershell("if($link.TargetPath -ne $env:CAD_TEST_APP -or $link.Arguments -ne '--no-browser' "
                   "-or $link.WorkingDirectory -ne (Split-Path -Parent $env:CAD_TEST_APP)){throw 'Wrong target'}")


if __name__ == "__main__":
    unittest.main()
