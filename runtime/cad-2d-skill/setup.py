"""Opt in to C++17 single-line diagram kernels from either source distribution."""

from contextlib import ExitStack
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext


class BuildSLD(build_ext):
    def build_extensions(self):
        flags = (
            ["/std:c++17", "/O2", "/EHsc", "/fp:strict"]
            if self.compiler.compiler_type == "msvc"
            else ["-std=c++17", "-O3", "-ffp-contract=off"]
        )
        for extension in self.extensions:
            extension.extra_compile_args = flags.copy()
        super().build_extensions()


def sld_extensions():
    enabled = os.environ.get("CAD_SKILL_BUILD_SLD", "")
    if enabled in ("", "0"):
        return []
    if enabled != "1":
        raise ValueError("CAD_SKILL_BUILD_SLD must be 0 or 1")

    project = Path.cwd().resolve()
    runtime = Path(__file__).resolve().parent
    if runtime not in (project, project / "runtime" / "cad-2d-skill"):
        raise RuntimeError("Unexpected runtime source directory")
    extensions = []
    for name in ("_sld_ascii", "_sld_graph"):
        source = runtime / "src" / "cad_skill_core" / "electrical" / (name + ".cpp")
        if source.resolve(strict=True) != source:
            raise RuntimeError("Expected a bundled SLD extension source")
        extensions.append(Extension(
            f"cad_skill_core.electrical.{name}",
            sources=[source.relative_to(project).as_posix()],
            language="c++",
        ))
    return extensions


# setuptools installs the entire build/lib tree, including files left there by
# an older release. Isolate each wheel without deleting a developer's build.
with ExitStack() as resources:
    options = {}
    if "bdist_wheel" in sys.argv and "--skip-build" not in sys.argv:
        work = resources.enter_context(TemporaryDirectory(prefix="cad-wheel-"))
        options["build"] = {"build_base": work}
    setup(ext_modules=sld_extensions(), cmdclass={"build_ext": BuildSLD}, options=options)
