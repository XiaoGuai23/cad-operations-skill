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
    Any platform. Creates a new watched DXF and atomically updates it with the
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
from uuid import uuid4

import ezdxf

from cad_skill_core.dxf_safety import safe_readfile
from cad_skill_core.process.snapshots import write_partial_dxf
from cad_skill_core.revision.common import sha256_file

from .com_retry import with_com_retry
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
_PS_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")


def _is_windows() -> bool:
    return os.name == "nt"


def _sanitize_ps_inline(text: str) -> str:
    """Strip CR/LF and all C0/line-separator control characters so '#' comments can never be broken out of."""
    return _PS_CONTROL_RE.sub(" ", str(text or "")).strip()


def _ps_num(v: float) -> str:
    if not math.isfinite(v):
        raise ValueError("COM replay requires finite coordinates and angles")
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
        width = float(ent.dxf.get("width", 1.0))
        if width != 1.0:
            lines.append(f"$o.ScaleFactor = {_ps_num(width)}")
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
        # ActiveX accepts native MTEXT codes including paragraph breaks and stacked tolerances.
        txt = ent.text
        if not ent.plain_text().strip():
            return []
        ins = ent.dxf.insert
        width = float(ent.dxf.get("width", 0.0) or 0.0) or 100.0
        h = float(ent.dxf.get("char_height", 2.5) or 2.5)
        lines = [
            f"$o = $ms.AddMText({_pt(ins.x, ins.y)}, {_ps_num(width)}, {_ps_str(txt)}); $o.Height = {_ps_num(h)}; $o.Layer = {layer}"
        ]
        if ent.dxf.attachment_point != 1:
            # AutoCAD adjusts InsertionPoint when the attachment changes.
            lines.append(f"$o.AttachmentPoint = {int(ent.dxf.attachment_point)}; $o.InsertionPoint = {_pt(ins.x, ins.y)}")
        rotation = ent.get_rotation()
        if abs(rotation) > 1e-6:
            lines.append(f"$o.Rotation = {_ps_num(math.radians(rotation))}")
        return lines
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


def _replay_entities(src: Path, journal: dict[str, Any], last: int) -> tuple[ezdxf.document.Drawing, dict[str, Any]]:
    """Preflight every requested frame before writing the first one."""
    expected = journal.get("dxf_sha256")
    if expected is not None and sha256_file(src).lower() != str(expected).lower():
        raise ValueError("Replay journal no longer matches the source DXF hash")
    doc = safe_readfile(src)
    if expected is not None and sha256_file(src).lower() != str(expected).lower():
        raise ValueError("Replay journal no longer matches the source DXF hash")
    entities = {str(e.dxf.handle).upper(): e for e in doc.modelspace()}
    if "stage_count" in journal and journal["stage_count"] != len(journal["stages"]):
        raise ValueError("Replay stage count does not match the journal")
    selected = {}
    for index, stage in enumerate(journal["stages"][: last + 1]):
        if not isinstance(stage, dict) or not isinstance(stage.get("handles"), (list, tuple)):
            raise ValueError("Replay stages require a list of modelspace handles")
        if "entity_count" in stage and stage["entity_count"] != len(stage["handles"]):
            raise ValueError("Replay stage entity count does not match its handles")
        if stage.get("index", index) != index:
            raise ValueError("Replay stage indices must be consecutive and zero-based")
        for raw in stage.get("handles", []):
            handle = str(raw).upper()
            if handle not in entities or handle in selected:
                raise ValueError(f"Missing or repeated modelspace entity handle in replay: {handle}")
            selected[handle] = entities[handle]
    if last == len(journal["stages"]) - 1 and "entity_count" in journal:
        if len(selected) != len(entities) or len(selected) != journal["entity_count"]:
            raise ValueError("Final replay stage does not cover the current source DXF")
    return doc, selected


def _layer_ps_lines(doc: ezdxf.document.Drawing, used: list[str]) -> tuple[list[str], list[str]]:
    # Do not restyle a borrowed document's existing layers or swallow a failed Add.
    lines = [
        "$knownLayers = @{}",
        "$newLayers = @{}",
        "foreach ($item in $doc.Layers) { if ($item.Name) { $knownLayers[$item.Name] = $true } }",
    ]
    finish: list[str] = []
    for name in used:
        if name == "0":
            continue
        quoted = _ps_str(name)
        lines.append(f"if (-not $knownLayers.ContainsKey({quoted})) {{")
        lines.append(f"    $layer = $doc.Layers.Add({quoted})")
        lines.append(f"    $newLayers[{quoted}] = $layer")
        if name in doc.layers:
            layer = doc.layers.get(name)
            lines.append(f"    $layer.Color = {int(layer.color)}")
            if layer.dxf.lineweight >= 0:
                lines.append(f"    $layer.Lineweight = {int(layer.dxf.lineweight)}")
            if not layer.dxf.plot:
                lines.append("    $layer.Plottable = $false")
            # Apply restrictions only after drawing, and only on layers we created.
            for active, prop, value in ((layer.is_off(), "LayerOn", "$false"),
                                        (layer.is_frozen(), "Freeze", "$true"),
                                        (layer.is_locked(), "Lock", "$true")):
                if active:
                    finish.append(f"if ($newLayers.ContainsKey({quoted})) {{ $newLayers[{quoted}].{prop} = {value} }}")
        lines.extend([f"    $knownLayers[{quoted}] = $true", "}"])
    return lines, finish


def _replay_text_fonts(doc: ezdxf.document.Drawing, entities: dict[str, Any]) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Bind mixed-language labels to a verified Windows font without altering existing styles."""
    used: dict[str, set[str]] = {}
    for ent in entities.values():
        if ent.dxftype() in {"TEXT", "MTEXT"}:
            key = str(ent.dxf.style or "standard").casefold()
            used.setdefault(key, set()).update(ch for ch in ent.plain_text() if ch.isprintable() and not ch.isspace())
    mixed = {key: chars for key, chars in used.items() if any(ord(c) > 127 for c in chars)}
    if not mixed:
        return {}, []
    from cad_skill_core.autocad.system_tools import trusted_system_directory
    from cad_skill_core.fonts import style_map
    from fontTools.ttLib import TTFont

    fonts: dict[str, dict[str, str]] = {}
    warnings = []
    try:
        root = (trusted_system_directory().parent / "Fonts").resolve(strict=True) if os.name == "nt" else None
        mapping = style_map.build_auto_style_font_map_for_doc(doc) if root else {}
    except (OSError, RuntimeError, ValueError):
        root, mapping = None, {}
    for key, chars in mixed.items():
        try:
            font = Path(mapping[key]).resolve(strict=True)
            if (font.parent == root and font.suffix.lower() in {".ttf", ".ttc"}
                    and style_map._font_covers_text(font, chars)):
                with TTFont(font, lazy=True, fontNumber=0 if font.suffix.lower() == ".ttc" else -1) as tt:
                    family = tt["name"].getDebugName(1)
                if family:
                    fonts[key] = {"filename": font.name, "family": family}
                    continue
        except (KeyError, OSError, ValueError):
            pass
        warnings.append(f"文字样式 {key} 无可核验的 Windows 字体，沿用目标样式，须在 CAD 中复核字形。")
    return fonts, warnings


def build_com_replay_script(
    dxf_path: Path | str,
    journal: dict[str, Any],
    *,
    prog_id: str = "AutoCAD.Application",
    target: LiveDrawTarget = "new_document",
    pace_ms: int = 400,
    upto_stage: int | None = None,
    expected_document: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Build a PowerShell COM script that draws the journal stage by stage.

    Progress is printed as ``STAGE <n>/<total> <title>`` lines so callers can stream
    it. Entity types without a COM equivalent here (DIMENSION, HATCH, INSERT, ...) are
    skipped and counted, never silently dropped from the report.
    """

    if prog_id not in {p for _, p in LIVE_COM_PROGIDS}:
        raise ValueError(f"unsupported COM ProgID: {prog_id}")
    if target not in {"new_document", "active_document"}:
        raise ValueError(f"unsupported live draw target: {target}")
    src = Path(dxf_path).expanduser().resolve(strict=True)
    stages = journal.get("stages", [])
    if not stages:
        raise ValueError("journal has no stages")
    last = len(stages) - 1 if upto_stage is None else max(0, min(int(upto_stage), len(stages) - 1))
    doc, by_handle = _replay_entities(src, journal, last)
    layers_used = sorted({str(e.dxf.get("layer", "0") or "0") for e in by_handle.values()
                          if e.dxftype() in _COM_SUPPORTED})
    fonts, font_warnings = _replay_text_fonts(doc, by_handle)

    lines: list[str] = [
        # The unary comma keeps PowerShell from unrolling the array, so COM receives a
        # SAFEARRAY of doubles (VT_R8) instead of an object[] of VARIANTs.
        "function P([double]$x, [double]$y) { ,([double[]]@($x, $y, 0.0)) }",
        f"$app = [Runtime.InteropServices.Marshal]::GetActiveObject({_ps_str(prog_id)})",
        "$app.Visible = $true",
    ]
    for index, spec in enumerate(fonts.values()):
        filename = _ps_str(spec["filename"])
        lines.append(f"$fontPath{index} = [IO.Path]::Combine($env:WINDIR, 'Fonts', {filename})")
        lines.append(f"if (-not [IO.File]::Exists($fontPath{index})) {{ throw 'Missing replay font' }}")
    if target == "new_document":
        lines.append("$doc = $app.Documents.Add()")
    else:
        lines.append("$doc = $app.ActiveDocument")
        if expected_document is not None:
            name, path = expected_document
            lines.append(
                f"if ([string]$doc.Name -ne {_ps_str(name)} -or [string]$doc.FullName -ne {_ps_str(path)}) "
                "{ throw 'Active CAD document changed before replay' }"
            )
        lines.extend([
            "$cadName = [string]$doc.Name",
            "$cadPath = [string]$doc.FullName",
            "function Confirm-CadReplayDocument {",
            "    $active = $app.ActiveDocument",
            "    if ([string]$active.Name -ne $cadName -or [string]$active.FullName -ne $cadPath) "
            "{ throw 'Active CAD document changed during replay' }",
            "}",
        ])
    lines.append("$ms = $doc.ModelSpace")
    layer_setup, layer_finish = _layer_ps_lines(doc, layers_used)
    lines.extend(layer_setup)
    style_vars = {}
    for index, (key, spec) in enumerate(fonts.items()):
        variable = f"$cadStyle{index}"
        style_vars[key] = variable
        lines.extend([
            f"{variable} = $doc.TextStyles.Add(('CADOPS_' + [Guid]::NewGuid().ToString('N')))",
            f"{variable}.FontFile = $fontPath{index}",
            f"{variable}.SetFont({_ps_str(spec['family'])}, $false, $false, 1, 4)",
        ])

    skipped: dict[str, int] = {}
    drawn = 0
    total = last + 1
    stage_totals = []
    for n, st in enumerate(stages[: last + 1], start=1):
        title = _sanitize_ps_inline(str(st.get("title", "")))
        lines.append(f"# --- stage {n}: {title}")
        if target == "active_document":
            lines.append("Confirm-CadReplayDocument")
        for h in st.get("handles", []):
            ent = by_handle[str(h).upper()]
            dt = ent.dxftype()
            if dt not in _COM_SUPPORTED:
                skipped[dt] = skipped.get(dt, 0) + 1
                continue
            ent_lines = _entity_ps_lines(ent)
            if ent_lines:
                if dt in {"TEXT", "MTEXT"}:
                    style = style_vars.get(str(ent.dxf.style or "standard").casefold())
                    if style:
                        ent_lines.insert(1, f"$o.StyleName = {style}.Name")
                lines.extend(ent_lines)
                drawn += 1
            else:
                key = f"{dt}(empty)"
                skipped[key] = skipped.get(key, 0) + 1
        stage_totals.append(drawn)
        if target == "active_document":
            lines.append("Confirm-CadReplayDocument")
        if n == total:
            lines.extend(layer_finish)
            if fonts or layer_finish:
                lines.append("$doc.Regen(1)")
        lines.append("$app.ZoomExtents()")
        lines.append(f"Write-Output {_ps_str(f'STAGE {n}/{total} {title}')}")
        if pace_ms > 0 and n < total:
            lines.append(f"Start-Sleep -Milliseconds {int(pace_ms)}")
    lines.append("Write-Output 'DONE'")
    return {
        "script": with_com_retry("\n".join(lines)).replace("\n", "\r\n"),
        "prog_id": prog_id,
        "target": target,
        "stages": total,
        "entities_drawn": drawn,
        "stage_entity_totals": stage_totals,
        "text_fonts": fonts,
        "font_warnings": font_warnings,
        "skipped_by_type": skipped,
    }


def _resolve_prog_id(driver_preference: str) -> str:
    for drv, prog in LIVE_COM_PROGIDS:
        if driver_preference in {"auto", drv}:
            return prog
    raise ValueError(f"unsupported CAD driver preference: {driver_preference}")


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

    if mode not in {"auto", "com", "script_only", "watched_dxf"}:
        raise ValueError(f"unsupported live draw mode: {mode}")
    if target not in {"new_document", "active_document"}:
        raise ValueError(f"unsupported live draw target: {target}")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be positive and finite")
    preferred_prog_id = _resolve_prog_id(driver_preference)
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
        expected_document = None
        if resolved_mode == "com" and target == "active_document":
            session = session or probe_live_cad_session(driver_preference=driver_preference)
            if session.get("mode") != "com_active_window" or not session.get("doc_name"):
                return {"mode": resolved_mode, "status": "not_connected", "session": session,
                        "hint_zh": "无法确认活动文档，未执行重画。"}
            expected_document = (session["doc_name"], session.get("doc_full_name") or "")
        prog_id = (session or {}).get("prog_id") or preferred_prog_id
        built = build_com_replay_script(
            dxf_path, journal, prog_id=prog_id, target=target, pace_ms=pace_ms, upto_stage=last,
            expected_document=expected_document,
        )
        script_path = out / "live_draw.ps1"
        # The generator already emits CRLF. Write bytes to prevent CRCRLF on Windows.
        try:
            script_file = script_path.open("xb")
        except FileExistsError:
            script_path = out / f"live_draw-{uuid4().hex}.ps1"
            script_file = script_path.open("xb")
        with script_file:
            script_file.write(built["script"].encode("utf-8-sig"))
        report: dict[str, Any] = {
            "mode": resolved_mode,
            "target": target,
            "prog_id": prog_id,
            "script_path": str(script_path),
            "stages": built["stages"],
            "entities_planned": built["entities_drawn"],
            "entities_drawn": 0,
            "skipped_by_type": built["skipped_by_type"],
            "text_fonts": built["text_fonts"],
            "font_warnings": built["font_warnings"],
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
            [str(ps_exe), "-STA", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
            env=_minimal_powershell_env(out, ps_exe=ps_exe),
            stdin=subprocess.DEVNULL,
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
        received_done = False
        progress_error = None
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
            if progress_error:
                continue
            if line == "DONE":
                if received_done or done_stages != built["stages"]:
                    progress_error = "unexpected COM replay completion marker"
                received_done = True
            elif line.startswith("STAGE "):
                head, _, title = line[6:].partition(" ")
                if received_done or done_stages >= built["stages"] or head != f"{done_stages + 1}/{built['stages']}":
                    progress_error = "invalid COM replay stage sequence"
                    continue
                done_stages += 1
                if on_stage is not None:
                    try:
                        on_stage(done_stages, built["stages"], title)
                    except Exception:
                        pass

        try:
            rc = proc.wait(timeout=5 if timed_out else max(0.01, min(5, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            timed_out = True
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
        elif not err:
            if rc != 0:
                err = f"COM replay worker exited with code {rc}"
            elif progress_error or not received_done:
                err = progress_error or "COM replay did not confirm completion"
        complete = not err and not timed_out and rc == 0 and received_done and not progress_error
        return {
            "status": "completed" if complete else "failed",
            **report,
            "entities_drawn": built["stage_entity_totals"][done_stages - 1] if done_stages else 0,
            "stages_completed": done_stages,
            "returncode": rc,
            "timed_out": timed_out,
            "error": err[-2000:] if err else None,
        }

    # watched_dxf
    if live_dxf_path is None:
        raise ValueError("watched_dxf mode requires live_dxf_path")
    src = Path(dxf_path).expanduser().resolve(strict=True)
    live_p = Path(live_dxf_path).expanduser()
    if live_p.suffix.lower() != ".dxf" or live_p.is_symlink():
        raise ValueError("watched_dxf requires a regular .dxf target")
    live_p = live_p.resolve()
    _replay_entities(src, journal, last)
    frames: list[dict[str, Any]] = []
    previous_sha256 = None
    for k in range(last + 1):
        rep = write_partial_dxf(src, journal, k, live_p, create_only=k == 0, previous_sha256=previous_sha256)
        previous_sha256 = rep["sha256"]
        frames.append({"stage_index": k, "title": stages[k].get("title"), "entities": rep["kept"],
                       "sha256": previous_sha256})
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
