"""Compatibility entry for installed skills and the offline installer probe."""


def _private_launcher():
    # A direct call through an arbitrary Python must stop before importing a
    # stale cad_skill_core from that interpreter or from the script directory.
    import sys

    if not (sys.flags.isolated and sys.flags.ignore_environment and sys.flags.no_user_site):
        return False
    import os
    from pathlib import Path

    python = Path(sys.executable)
    runtime = python.parent.parent
    if not (python.is_absolute() and python == runtime / "py/python.exe"
            and runtime.parent.name == "v" and os.environ.get("CAD_DISABLE_USER_TOOLS") == "1"
            and Path(os.environ.get("LIBREDWG_BIN_DIR", "")) == runtime / "dwg"
            and all(Path(entry).is_relative_to(python.parent) for entry in sys.path)):
        return False
    try:
        with (runtime.parents[1] / "active.txt").open("rb") as marker:
            data = marker.read(65)
        return len(data) <= 64 and data.decode("ascii").strip() == runtime.name
    except (OSError, UnicodeError):
        return False


if __name__ == "__main__" and not _private_launcher():
    raise SystemExit(
        "请用本次选定的整合包目录 $cadHome。仅未指定时设 $cadHome = Join-Path $env:LOCALAPPDATA 'CAD-Skill'。"
        "先运行 & (Join-Path $cadHome 'cad-skill.exe') --runtime-info 核对版本，"
        "再运行 & (Join-Path $cadHome 'cad-cn.exe') 并保留原参数。无需另装 Python 或下载 DWG 转换器。"
    )


from cad_skill_core.cad_cn import LAYERS, main, run

__all__ = ["LAYERS", "main", "run"]

if __name__ == "__main__":
    raise SystemExit(main())
