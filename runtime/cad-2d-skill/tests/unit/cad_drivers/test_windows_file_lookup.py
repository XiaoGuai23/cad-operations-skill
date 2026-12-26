"""Windows tool searches must use the current search order and current disk state."""

import os
from pathlib import Path

import pytest

from cad_skill_core.cad_drivers import native_ops


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")


def test_windows_cli_candidates_keep_quoted_order_and_ignore_relative_folders(tmp_path: Path):
    first = tmp_path / "转换 工具"
    second = tmp_path / "second"
    entries = ("", ".", "bin", f'"{first}"', str(first).upper(), str(second))
    assert native_ops._windows_cli_candidates("dwg2dxf", entries) == (
        str(first / "dwg2dxf.exe"),
        str(second / "dwg2dxf.exe"),
    )


def test_windows_cli_lookup_rechecks_each_tool_and_directory(tmp_path: Path, monkeypatch):
    first = tmp_path / "转换 工具"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.delenv("LIBREDWG_BIN_DIR", raising=False)
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")
    monkeypatch.setenv("PATH", os.pathsep.join((f'"{first}"', str(second))))
    find = native_ops._find_libredwg_cli
    for suffix in (".bat", ".cmd", ".ps1", ""):
        (first / ("dwg2dxf" + suffix)).touch()
    assert find("dwg2dxf") is None

    reader = second / "dwg2dxf.exe"
    writer = first / "dxf2dwg.exe"
    reader.touch()
    writer.touch()
    assert find("dwg2dxf") == reader.resolve()
    assert find("dxf2dwg") == writer.resolve()

    preferred = first / reader.name
    preferred.touch()
    assert find("dwg2dxf") == preferred.resolve()
    monkeypatch.setenv("PATH", os.pathsep.join((str(second), str(first))))
    assert find("dwg2dxf") == reader.resolve()

    reader.unlink()
    reader.mkdir()
    assert find("dwg2dxf") == preferred.resolve()
    preferred.unlink()
    assert find("dwg2dxf") is None
    assert find("dxf2dwg") == writer.resolve()
