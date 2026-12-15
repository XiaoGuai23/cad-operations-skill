"""Filesystem fixtures for exercising real links, including Windows without elevated rights."""
import os
from pathlib import Path

import pytest


@pytest.fixture(params=["symlink", "junction"] if os.name == "nt" else ["symlink"])
def external_file_link(request):
    """Link a temporary bundle to an external file and return its relative member name."""
    def create(root: Path, external_file: Path) -> str:
        if request.param == "junction":
            import _winapi

            directory = root / "external"
            _winapi.CreateJunction(str(external_file.parent), str(directory))
            link = directory / external_file.name
        else:
            link = root / ("escape" + external_file.suffix)
            try:
                link.symlink_to(external_file)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                pytest.skip("Windows file symlinks require a privilege missing on this host (WinError 1314)")
        assert link.samefile(external_file)
        return link.relative_to(root).as_posix()

    return create
