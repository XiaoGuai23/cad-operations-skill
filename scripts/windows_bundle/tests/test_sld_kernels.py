"""Exercise the offline compiler boundary without starting a CAD session or downloading a toolchain."""
import importlib.util
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_sld_kernels", HERE / "build_sld_kernels.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def image(imp=b"python312.dll"):
    """PE32+ fixture with one section and two import descriptors."""
    blob = bytearray(1536)
    blob[:2] = b"MZ"
    struct.pack_into("<I", blob, 60, 128)
    struct.pack_into("<4sHHIIIHH", blob, 128, b"PE\0\0", 0x8664, 1, 0, 0, 0, 240, 0x2000)
    struct.pack_into("<H", blob, 152, 0x20b)
    struct.pack_into("<I", blob, 152 + 108, 16)
    struct.pack_into("<II", blob, 152 + 120, 4096, 60)
    struct.pack_into("<IIII", blob, 392 + 8, 1024, 4096, 1024, 512)
    for i, name in enumerate([imp, b"KERNEL32.dll"]):
        struct.pack_into("<I", blob, 512 + 20 * i + 12, 4096 + 128 * (i + 1))
        loc = 512 + 128 * (i + 1)
        blob[loc:loc + len(name)] = name
    return bytes(blob)


class KernelBuildTests(TestCase):
    def test_build_rejects_untrusted_wheel_and_unpacked_toolchain_before_execution(self):
        with TemporaryDirectory() as tmp, mock.patch.object(build.subprocess, "run") as run:
            root = Path(tmp).resolve()
            (root / "ziglang").mkdir()
            for name in [build.WHEEL, "zig.exe", "ziglang/zig.exe"]:
                f = root / name
                f.write_bytes(b"not a compiler")
                with self.assertRaises(ValueError):
                    build._toolchain(f, root / "build")
            run.assert_not_called()

    def test_imports_are_limited_to_interpreter_and_system_runtime(self):
        blob = image()
        self.assertEqual(build._check_image(blob), {"kernel32.dll", "python312.dll"})
        for bad in (image(b"python311.dll"), image(b"unexpected.dll"),
                    image(b"api-ms-win-crt-unexpected-l1-1-0.dll"), blob[:560],
                    blob.replace(b"MZ", b"MO"), blob + b"E:\\path\\source.cpp",
                    blob + "X:/work/cache/".encode("utf-16le")):
            with self.subTest(size=len(bad)), self.assertRaises(ValueError):
                build._check_image(bad)

    def test_wrong_architecture_and_malformed_import_offsets_are_rejected(self):
        for offset, value in [(132, 0x14c), (152, 0x10b), (152 + 120, 0xdeadbeef),
                              (152 + 112 + 13 * 8, 0x3000), (512 + 12, 0x500000)]:
            blob = bytearray(image())
            struct.pack_into("<I", blob, offset, value)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                build._check_image(bytes(blob))

    def test_payload_self_test_is_isolated_and_does_not_use_host_packages(self):
        with TemporaryDirectory() as tmp, mock.patch.object(build.subprocess, "run") as run:
            interpreter = Path(tmp).resolve() / "python.exe"
            interpreter.touch()
            build.verify_sld_kernels(interpreter)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[0], str(interpreter))
            self.assertIn("-I", cmd)
            self.assertIn("-B", cmd)
            self.assertIn("parse_entities", cmd[-1])
            self.assertIn("pairs", cmd[-1])
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertNotIn("PYTHONPATH", run.call_args.kwargs["env"])
            self.assertNotIn("PYTHONHOME", run.call_args.kwargs["env"])
            self.assertNotIn("__PYVENV_LAUNCHER__", run.call_args.kwargs["env"])
            profile = Path(run.call_args.kwargs["env"]["USERPROFILE"])
            self.assertEqual(profile.parent, interpreter.parent)
            self.assertFalse(profile.exists())
            self.assertNotIn("pip install", cmd[-1])
            self.assertNotIn("zig.exe", cmd[-1])

    def test_build_never_places_compiler_inputs_under_release_output(self):
        with TemporaryDirectory() as tmp, mock.patch.object(build.subprocess, "run") as run:
            root = Path(tmp).resolve()
            for output, work in ((root, root), (root, root / "cache"), (root / "output", root)):
                with self.assertRaisesRegex(ValueError, "distinct"):
                    build.build_sld_kernels(root / build.WHEEL, output, work)
            run.assert_not_called()

    def test_nonempty_output_refuses_to_touch_preexisting_files(self):
        with TemporaryDirectory() as tmp, mock.patch.object(build.subprocess, "run") as run:
            root = Path(tmp).resolve()
            out = root / "owned"
            out.mkdir()
            existing = out / "_sld_ascii.pyd"
            existing.write_bytes(b"existing")
            with self.assertRaises(ValueError):
                build.build_sld_kernels(root / build.WHEEL, out, root / "work")
            self.assertEqual(existing.read_bytes(), b"existing")
            run.assert_not_called()
