"""Re-draw a journaled DXF step by step into a live CAD session.

Two transports, chosen automatically (``mode="auto"``) or explicitly:

``com``
    Windows + a running AutoCAD / ZWCAD (中望) / GstarCAD (浩辰) GUI. A generated
    PowerShell script adds each stage's entities through COM (``AddLine``,
    ``AddCircle``, ``AddArc``, ``AddText``, ``AddLightWeightPolyline``,
    ``AddMText``), zooms to extents and pauses, so the user watches the drawing being
    built in the real CAD window. By default it draws into a **new document**; drawing
    into the active document requires ``target="active_document"`` explicitly, and the
    user's unsaved work is never saved or closed by the script.

``watched_dxf``
    Any platform. Rewrites ``live_dxf_path`` atomically after each stage with the
    drawing "up to stage k"; viewers that reload on change (Studio live session, DXF
    viewers with auto-reload) show it growing. AutoCAD does not auto-reload DXF, so
    use ``com`` for AutoCAD.

``script_only``
    Write the COM script and return its path without running anything (for review
    or for running on another Windows machine).
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any, Callable, Literal

import ezdxf

from cad_skill_core.dxf_safety import safe_readfile
from cad_skill_core.process.snapshots import write_partial_dxf

from .live_session import (
    LIVE_COM_PROGIDS,
    _escape_ps_single_quoted,
    _minimal_powershell_env,
    _resolve_windows_powershell,
    probe_live_cad_session,
)

LiveDrawMode = Literal["auto", "com", "watched_dxf", "script_only"]
LiveDrawTarget = Literal["new_document", "active_document"]

_COM_SUPPORTED = frozenset({"LINE", "CIRCLE", "ARC", "TEXT", "MTEXT", "LWPOLYLINE"})
_PS_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")


def _is_windows() -> bool:
    return os.name == "nt"


def _sanitize_ps_inline(text: str) -> str:
    """Strip CR/LF and all C0/line-separator control characters so '#' comments can never be broken out of."""
    return _PS_CONTROL_RE.sub(" ", str(text or "")).strip()


def _ps_num(v: float) -> str:
    return repr(round(float(v), 6))


def _ps_str(s: str) -> str:
    return "'" + _escape_ps_single_quoted(s) + "'"


def _pt(x: float, y: float) -> str:
    return f"(P {_ps_num(x)} {_ps_num(y)})"


_TEXT_ALIGN = {
    # Full 15-entry (halign, valign) -> AutoCAD ActiveX AcAlignment enum (0..14)
    (0, 0): 0,   # acAlignmentLeft
    (1, 0): 1,   # acAlignmentCenter
    (2, 0): 2,   # acAlignmentRight
    (3, 0): 3,   # acAlignmentAligned
    (4, 0): 4,   # acAlignmentMiddle
    (5, 0): 5,   # acAlignmentFit
    (0, 3): 6,   # acAlignmentTopLeft
    (1, 3): 7,   # acAlignmentTopCenter
    (2, 3): 8,   # acAlignmentTopRight
    (0, 2): 9,   # acAlignmentMiddleLeft
    (1, 2): 10,  # acAlignmentMiddleCenter
    (2, 2): 11,  # acAlignmentMiddleRight
    (0, 1): 12,  # acAlignmentBottomLeft
    (1, 1): 13,  # acAlignmentBottomCenter
    (2, 1): 14,  # acAlignmentBottomRight
}


def _entity_ps_lines(ent: Any) -> list[str]:
    dt = ent.dxftype()
    layer = _ps_str(str(ent.dxf.get("layer", "0") or "0"))
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return [f"$o = $ms.AddLine({_pt(s.x, s.y)}, {_pt(e.x, e.y)}); $o.Layer = {layer}"]
    if dt == "CIRCLE":
        c = ent.dxf.center
        return [f"$o = $ms.AddCircle({_pt(c.x, c.y)}, {_ps_num(ent.dxf.radius)}); $o.Layer = {layer}"]
    if dt == "ARC":
        c = ent.dxf.center
        sa = math.radians(float(ent.dxf.start_angle))
        ea = math.radians(float(ent.dxf.end_angle))
        return [
            f"$o = $ms.AddArc({_pt(c.x, c.y)}, {_ps_num(ent.dxf.radius)}, {_ps_num(sa)}, {_ps_num(ea)}); $o.Layer = {layer}"
        ]
    if dt == "TEXT":
        txt = str(ent.dxf.get("text", ""))
        if not txt.strip():
            return []
        ins = ent.dxf.insert
        h = float(ent.dxf.get("height", 2.5) or 2.5)
        lines = [f"$o = $ms.AddText({_ps_str(txt)}, {_pt(ins.x, ins.y)}, {_ps_num(h)}); $o.Layer = {layer}"]
        halign = int(ent.dxf.get("halign", 0))
        valign = int(ent.dxf.get("valign", 0))
        acad_align = _TEXT_ALIGN.get((halign, 0 if halign in (3, 4, 5) else valign), 0)
        if acad_align != 0:
            ap = ent.dxf.get("align_point") or ins
            lines.append(f"$o.Alignment = {acad_align}; $o.TextAlignmentPoint = {_pt(ap.x, ap.y)}")
        rot = float(ent.dxf.get("rotation", 0.0) or 0.0)
        if abs(rot) > 1e-6:
            lines.append(f"$o.Rotation = {_ps_num(math.radians(rot))}")
        return lines
    if dt == "MTEXT":
        txt = ent.plain_text()
        if not txt.strip():
            return []
        ins = ent.dxf.insert
        width = float(ent.dxf.get("width", 0.0) or 0.0) or 100.0
        h = float(ent.dxf.get("char_height", 2.5) or 2.5)
        return [
            f"$o = $ms.AddMText({_pt(ins.x, ins.y)}, {_ps_num(width)}, {_ps_str(txt)}); $o.Height = {_ps_num(h)}; $o.Layer = {layer}"
        ]
    if dt == "LWPOLYLINE":
        pts_xyb = list(ent.get_points("xyb"))
        if len(pts_xyb) < 2:
            return []
        flat = ", ".join(f"{_ps_num(x)}, {_ps_num(y)}" for x, y, _b in pts_xyb)
        lines = [f"$o = $ms.AddLightWeightPolyline([double[]]@({flat})); $o.Layer = {layer}"]
        for v_idx, (_x, _y, bulge) in enumerate(pts_xyb):
            if abs(float(bulge)) > 1e-9:
                lines.append(f"$o.SetBulge({v_idx}, {_ps_num(bulge)})")
        if ent.closed:
            lines.append("$o.Closed = $true")
        return lines
    return []


def build_com_replay_script(
    dxf_path: Path | str,
    journal: dict[str, Any],
    *,
    prog_id: str = "AutoCAD.Application",
    target: LiveDrawTarget = "new_document",
    pace_ms: int = 400,
    upto_stage: int | None = None,
) -> dict[str, Any]:
    """Build a PowerShell COM script that draws the journal stage by stage.

    Progress is printed as ``STAGE <n>/<total> <title>`` lines so callers can stream
    it. Entity types without a COM equivalent here (DIMENSION, HATCH, INSERT, ...) are
    skipped and counted, never silently dropped from the report.
    """

    if prog_id not in {p for _, p in LIVE_COM_PROGIDS}:
        raise ValueError(f"unsupported COM ProgID: {prog_id}")
    src = Path(dxf_path).resolve(strict=True)
    doc = safe_readfile(src)
    by_handle = {str(e.dxf.get("handle", "")).upper(): e for e in doc.modelspace()}
    stages = journal.get("stages", [])
    last = len(stages) - 1 if upto_stage is None else max(0, min(int(upto_stage), len(stages) - 1))
    layers_used = sorted({str(e.dxf.get("layer", "0") or "0") for e in by_handle.values()})

    lines: list[str] = [
        "$ErrorActionPreference = 'Stop'",
        # The unary comma keeps PowerShell from unrolling the array, so COM receives a
        # SAFEARRAY of doubles (VT_R8) instead of an object[] of VARIANTs.
        "function P([double]$x, [double]$y) { ,([double[]]@($x, $y, 0.0)) }",
        f"$app = [Runtime.InteropServices.Marshal]::GetActiveObject({_ps_str(prog_id)})",
        "$app.Visible = $true",
    ]
    if target == "new_document":
        lines.append("$doc = $app.Documents.Add()")
    else:
        lines.append("$doc = $app.ActiveDocument")
    lines += [
        "$ms = $doc.ModelSpace",
        "foreach ($ln in @(" + ", ".join(_ps_str(n) for n in layers_used) + ")) { try { [void]$doc.Layers.Add($ln) } catch {} }",
    ]

    skipped: dict[str, int] = {}
    drawn = 0
    total = last + 1
    for st in stages[: last + 1]:
        n = int(st["index"]) + 1
        title = _sanitize_ps_inline(str(st.get("title", "")))
        lines.append(f"# --- stage {n}: {title}")
        for h in st.get("handles", []):
            ent = by_handle.get(str(h).upper())
            if ent is None:
                continue
            dt = ent.dxftype()
            if dt not in _COM_SUPPORTED:
                skipped[dt] = skipped.get(dt, 0) + 1
                continue
            ent_lines = _entity_ps_lines(ent)
            if ent_lines:
                lines.extend(ent_lines)
                drawn += 1
            else:
                key = f"{dt}(empty)"
                skipped[key] = skipped.get(key, 0) + 1
        lines.append("$app.ZoomExtents()")
        lines.append(f"Write-Output {_ps_str(f'STAGE {n}/{total} {title}')}")
        if pace_ms > 0:
            lines.append(f"Start-Sleep -Milliseconds {int(pace_ms)}")
    lines.append("Write-Output 'DONE'")
    return {
        "script": "\r\n".join(lines) + "\r\n",
        "prog_id": prog_id,
        "target": target,
        "stages": total,
        "entities_drawn": drawn,
        "skipped_by_type": skipped,
    }


def _resolve_prog_id(driver_preference: str) -> str:
    for drv, prog in LIVE_COM_PROGIDS:
        if driver_preference in {"auto", drv}:
            return prog
    return LIVE_COM_PROGIDS[0][1]


def live_draw_journal(
    dxf_path: Path | str,
    journal: dict[str, Any],
    output_dir: Path | str,
    *,
    mode: LiveDrawMode = "auto",
    target: LiveDrawTarget = "new_document",
    pace_ms: int = 400,
    upto_stage: int | None = None,
    live_dxf_path: Path | str | None = None,
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto",
    on_stage: Callable[[int, int, str], None] | None = None,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Replay ``journal`` into a live CAD session; returns a report of what actually ran."""

    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    stages = journal.get("stages", [])
    if not stages:
        raise ValueError("journal has no stages")
    last = len(stages) - 1 if upto_stage is None else max(0, min(int(upto_stage), len(stages) - 1))
    pace_ms = max(0, min(int(pace_ms), 5000))

    session: dict[str, Any] | None = None
    resolved_mode = mode
    if mode == "auto":
        session = probe_live_cad_session(driver_preference=driver_preference)
        if session.get("mode") == "com_active_window":
            resolved_mode = "com"
        elif live_dxf_path is not None:
            resolved_mode = "watched_dxf"
        else:
            return {
                "status": "not_connected",
                "mode": "auto",
                "session": session,
                "hint_zh": (
                    "没有检测到运行中的 AutoCAD/中望/浩辰（COM 仅 Windows 可用）。"
                    "可传 live_dxf_path 使用监听 DXF 模式，或用 mode=script_only 生成脚本到 Windows 上运行。"
                ),
            }

    if resolved_mode in {"com", "script_only"}:
        prog_id = (session or {}).get("prog_id") or _resolve_prog_id(driver_preference)
        built = build_com_replay_script(
            dxf_path, journal, prog_id=prog_id, target=target, pace_ms=pace_ms, upto_stage=last
        )
        script_path = out / "live_draw.ps1"
        # UTF-8 with BOM so Windows PowerShell 5.1 reads Chinese text correctly.
        script_path.write_text(built["script"], encoding="utf-8-sig")
        report: dict[str, Any] = {
            "mode": resolved_mode,
            "target": target,
            "prog_id": prog_id,
            "script_path": str(script_path),
            "stages": built["stages"],
            "entities_drawn": built["entities_drawn"],
            "skipped_by_type": built["skipped_by_type"],
            "pace_ms": pace_ms,
        }
        if resolved_mode == "script_only":
            return {"status": "script_written", **report}
        ps_exe = _resolve_windows_powershell()
        if not _is_windows() or ps_exe is None:
            return {
                "status": "unsupported_platform",
                **report,
                "hint_zh": "COM 逐步落图只能在装有 AutoCAD/中望/浩辰 的 Windows 上运行；脚本已生成，可拷贝到 Windows 执行。",
            }
        proc = subprocess.Popen(
            [str(ps_exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
            env=_minimal_powershell_env(out, ps_exe=ps_exe),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        msg_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()

        def _pump_stream(stream: Any, tag: str) -> None:
            try:
                if stream is not None:
                    for raw_ln in iter(stream.readline, ""):
                        msg_queue.put((tag, raw_ln))
            except Exception:
                pass
            finally:
                msg_queue.put((tag, None))

        t_out = threading.Thread(target=_pump_stream, args=(proc.stdout, "stdout"), daemon=True)
        t_err = threading.Thread(target=_pump_stream, args=(proc.stderr, "stderr"), daemon=True)
        t_out.start()
        t_err.start()

        done_stages = 0
        stderr_chunks: list[str] = []
        eof_streams: set[str] = set()
        timed_out = False
        deadline = time.monotonic() + max(0.05, float(timeout_s))

        while len(eof_streams) < 2:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            try:
                tag, payload = msg_queue.get(timeout=min(0.1, remaining))
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive() and not t_err.is_alive():
                    break
                continue
            if payload is None:
                eof_streams.add(tag)
                continue
            if tag == "stderr":
                stderr_chunks.append(payload)
                continue
            line = payload.strip()
            if line.startswith("STAGE "):
                done_stages += 1
                if on_stage is not None:
                    head, _, title = line[6:].partition(" ")
                    n, _, tot = head.partition("/")
                    try:
                        on_stage(int(n), int(tot), title)
                    except Exception:
                        pass

        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait(timeout=5)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        while True:
            try:
                tag, payload = msg_queue.get_nowait()
                if tag == "stderr" and payload:
                    stderr_chunks.append(payload)
            except queue.Empty:
                break

        err = "".join(stderr_chunks).strip()
        if timed_out:
            err = f"live_draw COM replay timed out after {timeout_s:g}s" + (f": {err}" if err else "")
        return {
            "status": "completed" if (not timed_out and rc == 0 and done_stages == built["stages"]) else "failed",
            **report,
            "stages_completed": done_stages,
            "returncode": rc,
            "timed_out": timed_out,
            "error": err[-2000:] if err else None,
        }

    # watched_dxf
    if live_dxf_path is None:
        raise ValueError("watched_dxf mode requires live_dxf_path")
    _ = safe_readfile(Path(dxf_path).expanduser().resolve(strict=True))
    live_p = Path(live_dxf_path).expanduser().resolve()
    frames: list[dict[str, Any]] = []
    for k in range(last + 1):
        rep = write_partial_dxf(dxf_path, journal, k, live_p)
        frames.append({"stage_index": k, "title": stages[k].get("title"), "entities": rep["kept"]})
        if on_stage is not None:
            try:
                on_stage(k + 1, last + 1, str(stages[k].get("title", "")))
            except Exception:
                pass
        if pace_ms > 0 and k < last:
            time.sleep(pace_ms / 1000.0)
    return {
        "status": "completed",
        "mode": "watched_dxf",
        "live_dxf_path": str(live_p),
        "stages": last + 1,
        "pace_ms": pace_ms,
        "frames": frames,
    }
