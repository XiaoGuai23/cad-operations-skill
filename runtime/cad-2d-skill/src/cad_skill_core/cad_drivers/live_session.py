"""Live Active CAD Session Bridge (AutoCAD / ZWCAD / GstarCAD COM + Cross-Platform Watched DXF).

Closes the interactive gap between live open CAD sessions and verified file-based
pipelines:
- On Windows with a running AutoCAD (`AutoCAD.Application`), ZWCAD (`ZWCAD.Application`),
  or GstarCAD (`GCAD.Application`) GUI session: probes the active document via COM,
  exports a disposable live DXF snapshot without clobbering the user's unsaved `.dwg`,
  renders a high-DPI PNG viewport preview for conversational review, and optionally
  dispatches audited CAD commands when write policy permits.
- On macOS / Linux (or headless Windows): attaches to an active watched `.dxf` session
  (`live_dxf_path`), reporting live modelspace state, selection/layer summary, and
  instant rendered PNG screenshot so conversational "look & revise" works everywhere.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Literal

import ezdxf

from cad_skill_core.autocad.system_tools import trusted_system_directory
from cad_skill_core.dxf_safety import safe_readfile
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.preview import preview_file

from .com_retry import with_com_retry

LIVE_COM_PROGIDS: tuple[tuple[str, str], ...] = (
    ("autocad", "AutoCAD.Application"),
    ("zwcad", "ZWCAD.Application"),
    ("gstarcad", "GCAD.Application"),
)
_ALLOWED_COM_PROGIDS: frozenset[str] = frozenset(prog for _, prog in LIVE_COM_PROGIDS)
# PowerShell 5.1/7 CharTraits.IsSingleQuote treats ONLY ASCII `'` and U+2018..U+201B as quote delimiters
# (never U+2032 CAD arc-minute/foot prime `′` or U+FF07).
_PS_SINGLE_QUOTE_CHARS: frozenset[str] = frozenset(
    {
        "'",
        "\u2018",  # ‘ LEFT SINGLE QUOTATION MARK
        "\u2019",  # ’ RIGHT SINGLE QUOTATION MARK
        "\u201a",  # ‚ SINGLE LOW-9 QUOTATION MARK
        "\u201b",  # ‛ SINGLE HIGH-REVERSED-9 QUOTATION MARK
    }
)


def _escape_ps_single_quoted(value: str) -> str:
    """Escape ASCII `'` and all PowerShell-equivalent Unicode single-quote delimiters by doubling (`c -> c + c`)."""
    cleaned = str(value).replace("\x00", "")
    return "".join((ch + ch) if ch in _PS_SINGLE_QUOTE_CHARS else ch for ch in cleaned)
_POWERSHELL_PRESERVED_ENV: frozenset[str] = frozenset(
    {
        "PATHEXT",
        "PROGRAMDATA",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
)


def _resolve_windows_powershell() -> Path | None:
    """Locate Windows PowerShell strictly under WinAPI System32 (never via PATH / CWD)."""
    if os.name != "nt":
        return None
    try:
        sys_dir = trusted_system_directory()
    except Exception:
        return None
    for cand in (
        sys_dir / "WindowsPowerShell" / "v1.0" / "powershell.exe",
        sys_dir / "powershell.exe",
    ):
        if cand.is_file():
            return cand
    return None


def _minimal_powershell_env(work_dir: Path | None = None, ps_exe: Path | None = None) -> dict[str, str]:
    """Build a secret-stripped minimal environment for Windows PowerShell COM subprocesses."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in _POWERSHELL_PRESERVED_ENV
    }
    if os.name == "nt":
        try:
            sys_dir = trusted_system_directory()
            sys_root = sys_dir.parent
            path_dirs = [str(sys_dir)]
            if ps_exe is not None and str(ps_exe.parent).casefold() != str(sys_dir).casefold():
                path_dirs.append(str(ps_exe.parent))
            env["PATH"] = os.pathsep.join(path_dirs)
            # Only the built-in modules are needed for Add-Type and ConvertTo-Json.
            env["PSModulePath"] = str(sys_dir / "WindowsPowerShell" / "v1.0" / "Modules")
            env["SystemRoot"] = str(sys_root)
            env["WINDIR"] = str(sys_root)
            env["COMSPEC"] = str(sys_dir / "cmd.exe")
        except Exception:
            if ps_exe is not None:
                env["PATH"] = str(ps_exe.parent)
    else:
        env["PATH"] = "/usr/bin:/bin"
    if work_dir is not None:
        env["TEMP"] = str(work_dir)
        env["TMP"] = str(work_dir)
    else:
        for tmp_key in ("TEMP", "TMP"):
            if tmp_key in os.environ:
                env[tmp_key] = os.environ[tmp_key]
    return env


def _probe_windows_active_com(driver_preference: str = "auto") -> dict[str, Any] | None:
    ps_exe = _resolve_windows_powershell()
    if os.name != "nt" or ps_exe is None:
        return None
    ps_env = _minimal_powershell_env(ps_exe=ps_exe)
    candidates = [
        (drv, prog)
        for drv, prog in LIVE_COM_PROGIDS
        if driver_preference in {"auto", drv}
    ]
    for drv_id, prog_id in candidates:
        safe_drv = _escape_ps_single_quoted(drv_id)
        safe_prog = _escape_ps_single_quoted(prog_id)
        ps_script = (
            f"$app = [Runtime.InteropServices.Marshal]::GetActiveObject('{safe_prog}'); "
            "$doc = $app.ActiveDocument; "
            "if ($null -eq $doc) { throw 'No active CAD document' }; "
            "$out = @{ "
            f"driver_id = '{safe_drv}'; prog_id = '{safe_prog}'; "
            "app_name = [string]$app.Name; app_version = [string]$app.Version; "
            "doc_name = [string]$doc.Name; doc_full_name = [string]$doc.FullName; "
            "saved = [bool]$doc.Saved; "
            "modelspace_count = [int]$doc.ModelSpace.Count "
            "}; "
            "$out | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                [str(ps_exe), "-STA", "-NoProfile", "-NonInteractive", "-Command", with_com_retry(ps_script)],
                env=ps_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and not proc.stderr.strip():
                data = json.loads(proc.stdout.lstrip("\ufeff"))
                if (isinstance(data, dict) and data.get("driver_id") == drv_id
                        and data.get("prog_id") == prog_id and isinstance(data.get("doc_name"), str)
                        and data["doc_name"].strip() and isinstance(data.get("doc_full_name"), str)):
                    return {**data, "mode": "com_active_window", "connected": True}
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


def probe_live_cad_session(
    *,
    live_dxf_path: Path | str | None = None,
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto",
) -> dict[str, Any]:
    """Inspect active running CAD GUI session (Windows COM) or attached live DXF file."""
    if driver_preference != "auto" and driver_preference not in dict(LIVE_COM_PROGIDS):
        raise ValueError(f"unsupported CAD driver preference: {driver_preference}")
    if live_dxf_path is None or driver_preference != "auto":
        com_info = _probe_windows_active_com(driver_preference)
        if com_info is not None:
            return com_info

    if live_dxf_path is not None:
        p = Path(live_dxf_path).expanduser().resolve(strict=True)
        digest = sha256_file(p)
        doc = safe_readfile(p)
        if sha256_file(p) != digest:
            raise ValueError("Watched DXF changed during inspection")
        alive = [e for e in doc.modelspace() if e.is_alive]
        layers = sorted({str(e.dxf.get("layer", "0")) for e in alive})
        type_counts: dict[str, int] = {}
        for ent in alive:
            dt = ent.dxftype()
            type_counts[dt] = type_counts.get(dt, 0) + 1
        return {
            "mode": "watched_dxf_session",
            "connected": True,
            "driver_id": "ezdxf-live",
            "doc_name": p.name,
            "doc_full_name": str(p),
            "sha256": digest,
            "modelspace_count": len(alive),
            "layers": layers,
            "entity_types": type_counts,
        }

    return {
        "mode": "none",
        "connected": False,
        "platform": os.name,
        "supported_com_progids": [prog for _, prog in LIVE_COM_PROGIDS],
        "hint_zh": (
            "未检测到正在运行的 AutoCAD/中望/浩辰 活动窗口；在 Windows 下打开图纸即可通过 COM 实时连接，"
            "或在任意平台传入 live_dxf_path 绑定实时监听图纸并回传高清截图。"
        ),
    }


def capture_live_session_snapshot(
    output_dir: Path | str,
    *,
    live_dxf_path: Path | str | None = None,
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto",
    regions: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Export/read the active CAD session drawing and render a high-DPI PNG screenshot."""
    status = probe_live_cad_session(live_dxf_path=live_dxf_path, driver_preference=driver_preference)
    if not status.get("connected"):
        return {"status": "not_connected", "session": status, "preview_png_path": None}

    # A shared CLI output directory may contain earlier captures or unrelated user files.
    root = Path(output_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="snapshot-", dir=root))
    snap_dxf = out / "live_snapshot.dxf"

    def export_error(message: str) -> dict[str, Any]:
        return {"status": "export_failed", "session": status, "error": message, "preview_png_path": None}

    if status.get("mode") == "com_active_window" and os.name == "nt":
        prog_id = str(status.get("prog_id", ""))
        if prog_id not in _ALLOWED_COM_PROGIDS:
            raise ValueError(f"unsupported COM ProgID: {prog_id!r}")
        ps_exe = _resolve_windows_powershell()
        if ps_exe is None:
            return export_error("trusted Windows PowerShell executable not found")
        raw_stem = str(snap_dxf.with_suffix(""))
        if any(ord(ch) < 32 or ord(ch) == 127 or ch in ("\x85", "\u2028", "\u2029") for ch in raw_stem):
            raise ValueError("unsafe control character in snapshot path")
        escaped_out = _escape_ps_single_quoted(raw_stem)
        safe_prog = _escape_ps_single_quoted(prog_id)
        expected_name = _escape_ps_single_quoted(status["doc_name"])
        expected_path = _escape_ps_single_quoted(status.get("doc_full_name") or "")
        ps_export = (
            f"$app = [Runtime.InteropServices.Marshal]::GetActiveObject('{safe_prog}'); "
            "$doc = $app.ActiveDocument; "
            f"if ([string]$doc.Name -ne '{expected_name}' -or [string]$doc.FullName -ne '{expected_path}') "
            "{ throw 'Active CAD document changed before export' }; "
            "$ssName = 'cad_skill_' + [guid]::NewGuid().ToString('N'); "
            "$ss = $doc.SelectionSets.Add($ssName); "
            "try { "
            "  $ss.Select(5); "
            f"  $doc.Export('{escaped_out}', 'DXF', $ss) "
            "} finally { "
            "  $ss.Delete() "
            "}"
        )
        try:
            proc = subprocess.run(
                [str(ps_exe), "-STA", "-NoProfile", "-NonInteractive", "-Command", with_com_retry(ps_export)],
                env=_minimal_powershell_env(out, ps_exe=ps_exe),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return export_error(f"COM DXF export failed: {exc}")
        if proc.returncode != 0 or proc.stderr.strip() or not snap_dxf.is_file() or not snap_dxf.stat().st_size:
            return export_error(proc.stderr.strip() or "COM DXF export did not write live_snapshot.dxf")
    else:
        assert live_dxf_path is not None
        try:
            src_p = Path(live_dxf_path).expanduser().resolve(strict=True)
            shutil.copyfile(src_p, snap_dxf)
            if sha256_file(snap_dxf) != status.get("sha256") or sha256_file(src_p) != status.get("sha256"):
                return export_error("Watched DXF changed before capture")
        except OSError as exc:
            return export_error(f"Watched DXF unavailable during capture: {exc}")

    from cad_skill_core.fonts.style_map import build_auto_style_font_map

    prev_dir = out / "preview"
    try:
        safe_readfile(snap_dxf)
    except (OSError, ValueError, ezdxf.DXFError) as exc:
        return export_error(f"Invalid DXF snapshot: {exc}")
    try:
        font_map = build_auto_style_font_map(snap_dxf)
        prev_rep = preview_file(snap_dxf, prev_dir, regions=regions, font_map=font_map, pdf=False)
    except (OSError, ValueError, RuntimeError, ezdxf.DXFError) as exc:
        return {**export_error(str(exc)), "status": "preview_failed", "snapshot_dxf_path": str(snap_dxf)}
    png_path = prev_dir / prev_rep["images"][0] if prev_rep.get("images") else None
    out_png = out / "live_viewport.png"
    if png_path is None or not png_path.is_file() or not png_path.stat().st_size:
        return {**export_error("Preview did not produce an image"), "status": "preview_failed",
                "snapshot_dxf_path": str(snap_dxf)}
    shutil.copyfile(png_path, out_png)

    return {
        "status": "captured",
        "session": status,
        "snapshot_dxf_path": str(snap_dxf),
        "snapshot_sha256": sha256_file(snap_dxf),
        "preview_png_path": str(out_png),
        "preview_images": prev_rep.get("images", []),
    }
