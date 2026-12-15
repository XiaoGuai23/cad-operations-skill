"""Check both setuptools entry points without writing to checkout build directories."""

from __future__ import annotations

import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest
import setuptools


RUNTIME = Path(__file__).resolve().parents[2]
ROOT = RUNTIME.parents[1]
KERNELS = {"_sld_graph", "_sld_ascii"}


@pytest.fixture(params=[ROOT, RUNTIME], ids=["root", "runtime"])
def project(request, tmp_path: Path) -> Path:
    """Stage only the files needed to test discovery and artifact inclusion."""
    source = request.param
    if source == ROOT:
        for name in ("setup.py", "pyproject.toml", "MANIFEST.in", "README.md", "LICENSE"):
            shutil.copyfile(ROOT / name, tmp_path / name)
        runtime = tmp_path / "runtime" / "cad-2d-skill"
        runtime.mkdir(parents=True)
    else:
        runtime = tmp_path
    for name in ("setup.py", "pyproject.toml", "MANIFEST.in"):
        shutil.copyfile(RUNTIME / name, runtime / name)
    package = runtime / "src" / "cad_skill_core"
    electrical = package / "electrical"
    electrical.mkdir(parents=True)
    (package / "__init__.py").touch()
    (electrical / "__init__.py").touch()
    readme = package / "web_assets" / "docs_bundle" / "SKILL.md"
    readme.parent.mkdir(parents=True)
    readme.write_text("Sample package", encoding="utf-8")
    for kernel in KERNELS:
        shutil.copyfile(RUNTIME / "src" / "cad_skill_core" / "electrical" / (kernel + ".cpp"),
                        electrical / (kernel + ".cpp"))
        for suffix in (".pyd", ".so"):
            (electrical / (kernel + suffix)).write_bytes(b"stale local binary")
    return tmp_path


def test_only_explicit_opt_in_registers_both_bundled_extensions(project, monkeypatch):
    monkeypatch.chdir(project)
    calls = []
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: calls.append(kwargs))
    for value in ("", "0", "1"):
        monkeypatch.setenv("CAD_SKILL_BUILD_SLD", value)
        runpy.run_path(str(project / "setup.py"), run_name="__main__")
    assert calls[0]["ext_modules"] == calls[1]["ext_modules"] == []
    extensions = calls[2]["ext_modules"]
    assert {item.name for item in extensions} == {"cad_skill_core.electrical." + name for name in KERNELS}
    for extension in extensions:
        assert extension.language == "c++"
        assert not extension.optional
        (path,) = map(Path, extension.sources)
        assert not path.is_absolute() and path.resolve(strict=True).is_relative_to(project.resolve())
        assert path.name == extension.name.split(".")[-1] + ".cpp"
    monkeypatch.setenv("CAD_SKILL_BUILD_SLD", "../../other.cpp")
    with pytest.raises(ValueError, match="CAD_SKILL_BUILD_SLD"):
        runpy.run_path(str(project / "setup.py"), run_name="__main__")


def test_default_wheel_is_pure_and_sdist_includes_native_sources(project):
    # An earlier checkout can leave unrelated files even after changing
    # package-data patterns. A build must not include or remove them.
    stale = project / "build/lib/cad_skill_core/web_assets/scripts_bundle"
    (stale / "__pycache__").mkdir(parents=True)
    retained = [stale / "__pycache__/obsolete.pyc", stale / "retired.py", stale / "old.pyd"]
    for path in retained:
        path.write_bytes(b"prior build")
    env = dict(os.environ, CAD_SKILL_BUILD_SLD="0", PYTHONUTF8="1")
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [sys.executable, "-c", "import setuptools.build_meta as b; b.build_sdist('dist'); b.build_wheel('dist')"],
        cwd=project, env=env, check=True, capture_output=True, text=True,
    )
    (wheel,) = (project / "dist").glob("*.whl")
    assert wheel.name.endswith("-py3-none-any.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert "cad_skill_core/electrical/__init__.py" in archive.namelist()
        assert not any(name.endswith((".cpp", ".so", ".pyd", ".pyc", ".pyo", "/retired.py"))
                       for name in archive.namelist())
    assert all(path.read_bytes() == b"prior build" for path in retained)
    (sdist,) = (project / "dist").glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        assert {Path(name).stem for name in names if name.endswith(".cpp")} == KERNELS
        assert not any(name.endswith((".so", ".pyd", ".pyc", ".pyo")) for name in names)
        if (project / "runtime").is_dir():
            assert any(name.endswith("/runtime/cad-2d-skill/setup.py") for name in names)
