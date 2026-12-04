"""Studio 2.0: Interactive 2D Vector CAD Viewer, Crease-Edge 3D Viewer, Visual Forms & DXF Revision Diff."""

from __future__ import annotations

from importlib.resources import files


_ZONE_DEFAULT_TAB = {
    "all": "mech2d",
    "mech": "mech2d",
    "civil": "bridge",
    "env": "envsci",
    "elec": "sld",
}

_TAB_TO_ZONE = {
    "mech2d": "mech",
    "model3d": "mech",
    "revise": "mech",
    "sld": "elec",
    "pavement": "civil",
    "bridge": "civil",
    "envsci": "env",
}


def render_studio_html(
    *,
    initial_zone: str | None = None,
    initial_tab: str | None = None,
) -> str:
    """Return self-contained HTML5/CSS/JS CAD Studio 2.0 application."""

    norm_zone = str(initial_zone or "").strip().lower()
    norm_tab = str(initial_tab or "").strip().lower()
    resolved_zone = norm_zone if norm_zone in _ZONE_DEFAULT_TAB else "all"
    if norm_tab in _TAB_TO_ZONE:
        resolved_tab = norm_tab
        if norm_zone not in _ZONE_DEFAULT_TAB:
            resolved_zone = _TAB_TO_ZONE[norm_tab]
    else:
        resolved_tab = _ZONE_DEFAULT_TAB[resolved_zone]

    html = _STUDIO_HTML_TEMPLATE
    studio_assets = files("cad_skill_core.web_assets").joinpath("assets/studio")
    for marker, filename in (
        ("SCENE_INDEX_JS", "scene-index.js"),
        ("MEASURE_JS", "measure.js"),
        ("DIMENSION_DRAG_JS", "dimension-drag.js"),
    ):
        html = html.replace(f"/* {marker} */", studio_assets.joinpath(filename).read_text(encoding="utf-8"))
    if resolved_zone != "all":
        html = html.replace(
            '<button class="zone-pill active" data-zone="all"',
            '<button class="zone-pill" data-zone="all"',
            1,
        )
        html = html.replace(
            f'<button class="zone-pill" data-zone="{resolved_zone}"',
            f'<button class="zone-pill active" data-zone="{resolved_zone}"',
            1,
        )
    if resolved_tab != "mech2d":
        html = html.replace(
            '<button class="tab-btn active" data-zone="mech" data-tab="mech2d">',
            '<button class="tab-btn" data-zone="mech" data-tab="mech2d">',
            1,
        )
        html = html.replace(
            f'data-tab="{resolved_tab}"',
            f'data-tab="{resolved_tab}" data-initial-active="1"',
            1,
        ).replace(
            '<button class="tab-btn" data-zone="' + _TAB_TO_ZONE[resolved_tab] + f'" data-tab="{resolved_tab}" data-initial-active="1"',
            '<button class="tab-btn active" data-zone="' + _TAB_TO_ZONE[resolved_tab] + f'" data-tab="{resolved_tab}"',
            1,
        )
    html = html.replace('let activeZone = "all";', f'let activeZone = "{resolved_zone}";', 1)
    html = html.replace('let activeTab = "mech2d";', f'let activeTab = "{resolved_tab}";', 1)
    return html


_STUDIO_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>CAD Operations Skill · 智能自动出图工作台 — CAD Operations Studio 2.0</title>
  <style>
    :root {
      --bg: #090e1a;
      --panel: #11192c;
      --panel-alt: #17223b;
      --border: #263657;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-strong: #0284c7;
      --ok: #10b981;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: "Microsoft YaHei", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      height: 100vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    header {
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      padding: 9px 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-shrink: 0;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15.5px; }
    .badge {
      font-size: 11.5px;
      padding: 2px 8px;
      border-radius: 999px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      color: var(--muted);
      white-space: nowrap;
    }
    .badge.ok { border-color: rgba(16,185,129,.5); color: #34d399; }
    .badge.warn { border-color: rgba(245,158,11,.5); color: #fbbf24; }
    .row { display: flex; gap: 7px; align-items: center; flex-wrap: wrap; }
    input.api-key {
      background: var(--bg);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 4px 9px;
      border-radius: 6px;
      font-size: 12px;
      width: 165px;
    }
    main {
      flex: 1;
      display: grid;
      grid-template-columns: 420px 1fr;
      gap: 12px;
      padding: 12px;
      min-height: 0;
    }
    .sidebar {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      display: flex;
      flex-direction: column;
      min-height: 0;
      overflow: hidden;
    }
    .nav-tabs {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 5px;
      padding: 10px;
      border-bottom: 1px solid var(--border);
      background: #0d1526;
    }
    .tab-btn {
      background: var(--panel-alt);
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 7px 6px;
      border-radius: 6px;
      cursor: pointer;
      font-size: 12px;
      font-weight: 600;
      text-align: center;
    }
    .tab-btn.active {
      background: rgba(56,189,248,.16);
      border-color: var(--accent);
      color: var(--accent);
    }
    .sidebar-body {
      flex: 1;
      overflow-y: auto;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 11px;
    }
    .sidebar-footer {
      padding: 10px 12px;
      border-top: 1px solid var(--border);
      background: #0d1526;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .sec-title { font-size: 12px; font-weight: 700; color: var(--accent); letter-spacing: .3px; }
    .form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .field { display: flex; flex-direction: column; gap: 3px; }
    .field.full { grid-column: 1 / -1; }
    .field label { font-size: 11.5px; color: var(--muted); }
    .field input, .field select, textarea {
      background: #080d18;
      border: 1px solid var(--border);
      border-radius: 6px;
      color: #f1f5f9;
      padding: 6px 8px;
      font-size: 12.5px;
      font-family: inherit;
    }
    textarea { font-family: Consolas, monospace; min-height: 76px; resize: vertical; line-height: 1.45; }
    .dropzone {
      border: 1.5px dashed #3b5280;
      border-radius: 8px;
      padding: 10px;
      text-align: center;
      font-size: 12px;
      color: var(--muted);
      background: rgba(23,34,59,.45);
      cursor: pointer;
      transition: .15s;
    }
    .dropzone:hover, .dropzone.drag { border-color: var(--accent); color: var(--accent); background: rgba(56,189,248,.08); }
    button.primary, button.secondary, button.ghost {
      padding: 7px 12px;
      border-radius: 6px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid transparent;
    }
    button.primary { background: var(--accent-strong); color: #fff; }
    button.primary:hover { background: #0369a1; }
    button.secondary { background: var(--panel-alt); border-color: var(--border); color: var(--text); }
    button.secondary:hover { border-color: var(--accent); }
    button.ghost { background: transparent; border-color: var(--border); color: var(--muted); padding: 4px 8px; font-size: 11.5px; }
    button.ghost.active, button.ghost:hover { border-color: var(--accent); color: var(--accent); }
    .alert {
      font-size: 12px;
      padding: 8px 10px;
      border-radius: 6px;
      background: rgba(245,158,11,.13);
      border: 1px solid rgba(245,158,11,.4);
      color: #fde68a;
      display: none;
      white-space: pre-wrap;
    }
    .alert.error { background: rgba(239,68,68,.14); border-color: rgba(239,68,68,.45); color: #fecaca; }
    .alert.ok { background: rgba(16,185,129,.13); border-color: rgba(16,185,129,.45); color: #a7f3d0; }
    .layer-table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
    .layer-table th, .layer-table td { border-bottom: 1px solid var(--border); padding: 4px 5px; text-align: left; }
    .layer-table input { width: 100%; background: #080d18; border: 1px solid var(--border); color: var(--text); padding: 3px 5px; border-radius: 4px; font-size: 11.5px; }
    .entity-list {
      max-height: 175px;
      overflow-y: auto;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: #080d18;
      font-size: 11.5px;
    }
    .ent-row {
      padding: 5px 8px;
      border-bottom: 1px solid #162038;
      cursor: pointer;
      display: flex;
      justify-content: space-between;
      gap: 6px;
    }
    .ent-row:hover { background: #13203a; }
    .ent-row.selected { background: rgba(56,189,248,.22); color: #7dd3fc; font-weight: 600; }

    /* Right Workspace */
    .workspace {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      display: grid;
      grid-template-rows: auto 1fr auto auto;
      min-height: 0;
      overflow: hidden;
    }
    .ws-toolbar {
      padding: 8px 12px;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      background: #0d1526;
      flex-wrap: wrap;
    }
    .stage {
      position: relative;
      display: grid;
      grid-template-columns: 1fr;
      min-height: 0;
      background: #060a12;
      overflow: hidden;
    }
    .stage.split { grid-template-columns: 1fr 1fr; }
    .viewport {
      position: relative;
      width: 100%;
      height: 100%;
      min-height: 0;
      overflow: hidden;
      border-right: 1px solid var(--border);
    }
    .viewport:last-child { border-right: none; }
    canvas.cad-canvas { width: 100%; height: 100%; display: block; }
    .floating-layers {
      position: absolute;
      top: 48px;
      right: 12px;
      z-index: 20;
      background: rgba(15,23,42,.9);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 11.5px;
      max-height: 240px;
      overflow-y: auto;
      min-width: 145px;
      backdrop-filter: blur(6px);
    }
    .canvas-clear-btn {
      position: absolute;
      top: 10px;
      right: 12px;
      z-index: 21;
      width: 30px;
      height: 30px;
      padding: 0;
      border-radius: 50%;
      border: 1px solid rgba(15, 23, 42, 0.22);
      background: rgba(255, 255, 255, 0.94);
      color: #334155;
      font-size: 15px;
      font-weight: 700;
      line-height: 1;
      display: none;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.16);
      transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease, transform 0.12s ease;
    }
    .canvas-clear-btn.dark-mode {
      background: rgba(15, 23, 42, 0.88);
      color: #e2e8f0;
      border-color: rgba(148, 163, 184, 0.35);
    }
    .canvas-clear-btn:hover {
      background: #ef4444;
      color: #ffffff;
      border-color: #dc2626;
      transform: scale(1.06);
    }
    .lyr-item { display: flex; align-items: center; gap: 6px; padding: 2px 0; cursor: pointer; }
    .color-dot { width: 9px; height: 9px; border-radius: 2px; display: inline-block; border: 1px solid rgba(255,255,255,.3); }
    .floating-3d-bar {
      position: absolute;
      top: 10px;
      left: 10px;
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
      z-index: 4;
    }
    .diff-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      padding: 12px;
      height: 100%;
      overflow: auto;
      align-items: center;
    }
    .diff-card {
      background: #0b1220;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px;
      text-align: center;
    }
    .diff-card img { max-width: 100%; max-height: 430px; background: #fff; border-radius: 4px; margin-top: 6px; }
    .status-strip {
      padding: 5px 12px;
      background: #090f1d;
      border-top: 1px solid var(--border);
      font-family: Consolas, monospace;
      font-size: 11.5px;
      color: var(--muted);
      display: flex;
      justify-content: space-between;
    }
    .artifact-strip {
      padding: 8px 12px;
      border-top: 1px solid var(--border);
      background: #0d1526;
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
    }
    .dl-chip {
      font-size: 11.5px;
      padding: 4px 9px;
      border-radius: 5px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      color: var(--accent);
      cursor: pointer;
    }
    .dl-chip:hover { border-color: var(--accent); background: rgba(56,189,248,.12); }
    details.adv-json summary { font-size: 11.5px; color: var(--muted); cursor: pointer; padding: 4px 0; }
    .cad-canvas.marquee-mode { cursor: crosshair; }
    .prompt-pill {
      position: absolute;
      display: none;
      align-items: center;
      gap: 8px;
      min-width: 320px;
      max-width: min(480px, calc(100% - 28px));
      height: 50px;
      padding: 0 8px 0 18px;
      background: #ffffff;
      border-radius: 999px;
      box-shadow: 0 10px 30px rgba(15, 23, 42, 0.22), 0 2px 6px rgba(15, 23, 42, 0.08);
      border: 1px solid rgba(15, 23, 42, 0.09);
      z-index: 20;
    }
    .prompt-pill input {
      flex: 1;
      border: none !important;
      outline: none !important;
      background: transparent !important;
      font-size: 14px;
      color: #1e293b !important;
      padding: 0 !important;
      min-width: 140px;
    }
    .prompt-pill input::placeholder { color: #64748b; }
    .prompt-pill .hit-tag {
      font-size: 11px;
      color: #1d4ed8;
      background: rgba(37, 99, 235, 0.1);
      padding: 2px 8px;
      border-radius: 999px;
      white-space: nowrap;
    }
    .pill-submit {
      width: 34px;
      height: 34px;
      padding: 0;
      border-radius: 50%;
      border: none;
      background: #18181b;
      color: #ffffff;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      flex-shrink: 0;
    }
    .pill-submit:hover { background: #1668dc; transform: scale(1.05); }
    .pill-cancel {
      width: 24px;
      height: 24px;
      padding: 0;
      border-radius: 50%;
      border: none;
      background: transparent;
      color: #94a3b8;
      font-size: 13px;
      cursor: pointer;
      flex-shrink: 0;
    }
    .pill-cancel:hover { color: #ef4444; }

    /* ===================== 4-Zone Overview Portal & Discipline Grouping ===================== */
    :root {
      --z-mech: #38bdf8;
      --z-civil: #d97706;
      --z-env: #10b981;
      --z-elec: #a855f7;
    }
    .mode-switch {
      display: inline-flex;
      background: #080d18;
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 2px;
      gap: 2px;
    }
    .mode-btn {
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: .15s;
    }
    .mode-btn.active {
      background: rgba(56,189,248,.18);
      color: var(--accent);
    }
    .zone-strip {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 4px;
      padding: 8px 10px 0 10px;
      background: #0d1526;
    }
    .zone-pill {
      background: #09101e;
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 4px 4px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      cursor: pointer;
      text-align: center;
      transition: .15s;
    }
    .zone-pill.active, .zone-pill:hover {
      border-color: var(--accent);
      color: var(--accent);
      background: rgba(56,189,248,.12);
    }
    .zone-pill[data-zone="mech"].active { border-color: var(--z-mech); color: var(--z-mech); background: rgba(56,189,248,.15); }
    .zone-pill[data-zone="civil"].active { border-color: var(--z-civil); color: var(--z-civil); background: rgba(129,140,248,.16); }
    .zone-pill[data-zone="env"].active { border-color: var(--z-env); color: var(--z-env); background: rgba(52,211,153,.15); }
    .zone-pill[data-zone="elec"].active { border-color: var(--z-elec); color: var(--z-elec); background: rgba(251,191,36,.15); }

    /* Workbench Quick-Template Visual Cards */
    .tpl-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 6px;
    }
    .tpl-card {
      background: linear-gradient(145deg, #0d1629, #09101e);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 9px;
      cursor: pointer;
      text-align: left;
      transition: .15s;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .tpl-card:hover {
      border-color: var(--accent);
      background: rgba(56,189,248,.1);
      transform: translateY(-1px);
    }
    .tpl-card strong { font-size: 11.5px; color: #f1f5f9; display: flex; align-items: center; gap: 5px; }
    .tpl-card span { font-size: 10.5px; color: var(--muted); font-family: Consolas, monospace; }

    .canvas-hud-hint {
      position: absolute;
      bottom: 10px;
      left: 12px;
      z-index: 12;
      pointer-events: none;
      background: rgba(9, 15, 29, 0.84);
      border: 1px solid rgba(56, 189, 248, 0.28);
      border-radius: 999px;
      padding: 4px 12px;
      font-size: 11px;
      color: #cbd5e1;
      backdrop-filter: blur(6px);
      box-shadow: 0 4px 14px rgba(0,0,0,0.3);
    }

    .overview-portal {
      flex: 1;
      overflow-y: auto;
      padding: 24px 28px 56px 28px;
      display: none;
      background:
        radial-gradient(880px 380px at 12% -5%, rgba(56, 189, 248, 0.13), transparent 65%),
        radial-gradient(820px 380px at 88% 2%, rgba(129, 140, 248, 0.12), transparent 65%),
        var(--bg);
    }
    .ov-container {
      max-width: 1220px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 28px;
    }
    .ov-hero-stage {
      background: linear-gradient(145deg, rgba(17,25,44,.96), rgba(11,18,34,.94));
      border: 1px solid rgba(56,189,248,.3);
      border-radius: 16px;
      padding: 24px 26px;
      display: grid;
      grid-template-columns: 1.08fr 1fr;
      gap: 22px;
      align-items: center;
      box-shadow: 0 20px 50px rgba(0,0,0,.38);
    }
    @media (max-width: 980px) {
      .ov-hero-stage { grid-template-columns: 1fr; }
    }
    .ov-eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 3px 11px;
      border-radius: 999px;
      background: rgba(56,189,248,.12);
      border: 1px solid rgba(56,189,248,.35);
      color: #7dd3fc;
      font-size: 11.5px;
      font-weight: 700;
      margin-bottom: 10px;
    }
    .ov-hero-title {
      font-size: 27px;
      line-height: 1.25;
      font-weight: 800;
      color: #f8fafc;
      margin-bottom: 8px;
    }
    .ov-hero-sub { font-size: 13.5px; color: #cbd5e1; line-height: 1.6; margin-bottom: 14px; }
    .ov-prompt-box {
      background: #070c17;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 14px;
    }
    .ov-p-chips { display: flex; gap: 5px; flex-wrap: wrap; margin-bottom: 8px; }
    .ov-p-chip {
      font-size: 11px;
      padding: 3px 9px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--panel);
      color: var(--muted);
      cursor: pointer;
    }
    .ov-p-chip.active, .ov-p-chip:hover { border-color: var(--z-mech); color: #fff; background: rgba(2,132,199,.28); }
    .ov-prompt-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      background: #0d1629;
      border: 1px solid #2b4270;
      border-radius: 7px;
      padding: 7px 10px;
      font-family: Consolas, monospace;
      font-size: 12px;
      color: #7dd3fc;
    }
    .ov-kpi-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
    .ov-kpi {
      background: rgba(23,34,59,.62);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 8px 10px;
    }
    .ov-kpi strong { display: block; font-size: 16.5px; color: #fff; }
    .ov-kpi span { font-size: 11px; color: var(--muted); }

    /* Interactive Hero SVG CAD HUD */
    .ov-cad-hud {
      background: #070c17;
      border: 1px solid #2d4473;
      border-radius: 12px;
      overflow: hidden;
    }
    .ov-hud-top {
      background: #0d172b;
      border-bottom: 1px solid var(--border);
      padding: 7px 11px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      font-size: 11px;
    }
    .ov-lyr-chip {
      padding: 2px 7px;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: #13203b;
      color: #cbd5e1;
      cursor: pointer;
      font-size: 10.5px;
      user-select: none;
    }
    .ov-lyr-chip.on { border-color: var(--z-mech); color: #7dd3fc; background: rgba(56,189,248,.16); }
    .ov-hud-stage { background: #e9eff6; padding: 10px; height: 268px; display: flex; align-items: center; justify-content: center; }
    .ov-hud-foot {
      background: #09101f;
      border-top: 1px solid var(--border);
      padding: 5px 11px;
      display: flex;
      justify-content: space-between;
      font-family: Consolas, monospace;
      font-size: 11px;
      color: var(--muted);
    }

    /* 4 Color-Coded Entry Cards */
    .ov-entry-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 14px;
    }
    @media (max-width: 1060px) {
      .ov-entry-grid { grid-template-columns: repeat(2, 1fr); }
    }
    @media (max-width: 620px) {
      .ov-entry-grid { grid-template-columns: 1fr; }
    }
    .ov-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-top-width: 3px;
      border-radius: 12px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      transition: transform .16s, box-shadow .16s;
    }
    .ov-card:hover { transform: translateY(-3px); box-shadow: 0 14px 30px rgba(0,0,0,.38); }
    .ov-card.c-mech { border-top-color: var(--z-mech); }
    .ov-card.c-civil { border-top-color: var(--z-civil); }
    .ov-card.c-env { border-top-color: var(--z-env); }
    .ov-card.c-elec { border-top-color: var(--z-elec); }
    .ov-card img {
      width: 100%;
      aspect-ratio: 16 / 10;
      object-fit: cover;
      border-bottom: 1px solid var(--border);
      background: #f8fafc;
    }
    .ov-card-body {
      padding: 13px 15px;
      display: flex;
      flex-direction: column;
      gap: 7px;
      flex: 1;
    }
    .ov-card-title { font-size: 15.5px; font-weight: 800; color: #f8fafc; display: flex; justify-content: space-between; align-items: center; gap: 6px; }
    .ov-card-desc { font-size: 12.5px; color: var(--muted); line-height: 1.5; flex: 1; }

    /* Tailored Per-Discipline Zone Panels */
    .ov-zone-section {
      background: linear-gradient(160deg, rgba(17,25,44,.96), rgba(11,18,34,.96));
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 22px 24px;
      display: grid;
      grid-template-columns: 1.02fr 1.18fr;
      gap: 22px;
      align-items: start;
      scroll-margin-top: 18px;
    }
    @media (max-width: 980px) {
      .ov-zone-section { grid-template-columns: 1fr; }
    }
    .ov-zone-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap; }
    .ov-zone-head h2 { font-size: 20px; color: #f8fafc; }
    .ov-lead { font-size: 13px; color: #cbd5e1; line-height: 1.6; margin-bottom: 12px; }
    .ov-bento-list { display: flex; flex-direction: column; gap: 9px; margin-bottom: 12px; }
    .ov-bento-item {
      background: rgba(8,14,27,.72);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 10px 12px;
      display: flex;
      gap: 10px;
      align-items: flex-start;
    }
    .ov-bento-ico {
      width: 32px;
      height: 32px;
      border-radius: 7px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 15px;
      flex-shrink: 0;
    }
    .ov-bento-item h4 { font-size: 13px; color: #fff; margin-bottom: 2px; }
    .ov-bento-item p { font-size: 12px; color: var(--muted); line-height: 1.48; }
    .ov-io-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px; }
    .ov-io-box {
      background: #081020;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 11px;
      font-size: 11.5px;
      color: var(--muted);
      line-height: 1.5;
    }
    .ov-io-box strong { display: block; color: #e2e8f0; margin-bottom: 2px; }
    .ov-media-frame {
      background: #070c17;
      border: 1px solid #2b406c;
      border-radius: 11px;
      overflow: hidden;
    }
    .ov-media-bar {
      background: #0d172b;
      border-bottom: 1px solid var(--border);
      padding: 7px 11px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 11.5px;
    }
    .ov-media-body { padding: 10px; background: #0a1120; }
    .ov-media-body img { width: 100%; border-radius: 6px; border: 1px solid #1e293b; background: #fff; display: block; }

    /* Civil Gauges & Filmstrip */
    .ov-gauge-row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 10px; }
    .ov-gauge { background: #08101f; border: 1px solid var(--border); border-radius: 8px; padding: 7px 10px; font-size: 11px; }
    .ov-gauge-bar { height: 5px; background: #172442; border-radius: 999px; overflow: hidden; margin-top: 4px; }
    .ov-gauge-fill { height: 100%; background: linear-gradient(90deg, #38bdf8, #10b981); border-radius: 999px; }
    .ov-filmstrip { display: grid; grid-template-columns: repeat(5, 1fr); gap: 5px; margin-top: 8px; }
    .ov-film {
      background: #0d172b;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 5px 4px;
      text-align: center;
      font-size: 11px;
      color: var(--muted);
      cursor: pointer;
    }
    .ov-film.active, .ov-film:hover { border-color: var(--z-civil); color: #fff; background: rgba(129,140,248,.16); }

    /* Env Process Stepper */
    .ov-proc-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 5px; margin-top: 8px; }
    @media (max-width: 720px) { .ov-proc-grid { grid-template-columns: repeat(2, 1fr); } }
    .ov-proc-node {
      background: #0d182c;
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 6px 7px;
      cursor: pointer;
      font-size: 11px;
    }
    .ov-proc-node.active, .ov-proc-node:hover { border-color: var(--z-env); background: rgba(16,185,129,.14); }
    .ov-proc-node strong { display: block; color: #fff; font-size: 11px; }
    .ov-proc-node span { font-size: 10px; color: var(--z-env); font-family: Consolas, monospace; }
    .ov-proc-note {
      margin-top: 7px;
      background: rgba(16,185,129,.08);
      border: 1px solid rgba(52,211,153,.35);
      border-radius: 7px;
      padding: 7px 10px;
      font-size: 11.5px;
      color: #d1fae5;
    }

    /* Electrical SVG Symbol Cards */
    .ov-sym-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 7px; margin-top: 8px; }
    .ov-sym-card { background: #0d172b; border: 1px solid var(--border); border-radius: 7px; padding: 7px; text-align: center; font-size: 11px; color: #cbd5e1; }
    .ov-sym-card svg { height: 32px; width: 100%; margin-bottom: 2px; }

    /* Acceptance Simulator inside Overview */
    .ov-sim-box {
      background: linear-gradient(155deg, #0d172b, #091120);
      border: 1px solid rgba(56,189,248,.3);
      border-radius: 14px;
      padding: 20px 22px;
    }
    .ov-sim-grid { display: grid; grid-template-columns: 1.18fr 0.82fr; gap: 16px; margin-top: 12px; align-items: start; }
    @media (max-width: 920px) { .ov-sim-grid { grid-template-columns: 1fr; } }
    .ov-acc-list { background: #070c17; border: 1px solid var(--border); border-radius: 9px; overflow: hidden; }
    .ov-acc-row { padding: 9px 12px; border-bottom: 1px solid #162340; display: flex; justify-content: space-between; align-items: center; gap: 10px; font-size: 12px; }
    .ov-acc-row:last-child { border-bottom: none; }

    /* Pre-Drafting Dimension Provenance & One-Shot Completion Card */
    .pf-card {
      background: linear-gradient(160deg, #0b1426, #080f1d);
      border: 1px solid #2b426f;
      border-radius: 9px;
      padding: 10px 11px;
      margin-top: 6px;
      font-size: 12px;
      line-height: 1.5;
    }
    .pf-card.warn { border-color: rgba(245, 158, 11, 0.68); background: linear-gradient(160deg, rgba(45, 29, 8, 0.55), #09101e); }
    .pf-card.ok { border-color: rgba(16, 185, 129, 0.58); }
    .pf-card.err { border-color: rgba(248, 113, 113, 0.65); }
    .pf-msg { font-size: 12px; color: #f8fafc; font-weight: 600; margin-bottom: 8px; }
    .pf-bucket { margin-top: 6px; }
    .pf-bucket-title { font-size: 11px; font-weight: 700; color: var(--muted); margin-bottom: 4px; }
    .pf-chips { display: flex; flex-wrap: wrap; gap: 5px; }
    .pf-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 11px;
      border: 1px solid var(--border);
      background: #0d172b;
      color: #e2e8f0;
    }
    .pf-chip.user { border-color: rgba(52, 211, 153, 0.5); color: #d1fae5; background: rgba(16, 185, 129, 0.12); }
    .pf-chip.derived { border-color: rgba(56, 189, 248, 0.5); color: #e0f2fe; background: rgba(56, 189, 248, 0.12); }
    .pf-chip.assumed { border-color: rgba(251, 191, 36, 0.55); color: #fef3c7; background: rgba(245, 158, 11, 0.14); }
    .pf-miss-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 7px; margin-top: 6px; }
    .pf-miss-item label { display: block; font-size: 11px; color: #fde68a; margin-bottom: 2px; font-weight: 600; }
    .pf-miss-item input { width: 100%; font-size: 12px; padding: 5px 7px; border: 1px solid rgba(251, 191, 36, 0.55); border-radius: 6px; background: #070d19; color: #fff; }

    .tag-custom {
      display: inline-block;
      font-size: 10.5px;
      padding: 1px 7px;
      border-radius: 999px;
      border: 1px solid rgba(245,158,11,.55);
      color: #fbbf24;
      background: rgba(245,158,11,.12);
      margin-left: 4px;
    }
    .tag-ready {
      display: inline-block;
      font-size: 10.5px;
      padding: 1px 7px;
      border-radius: 999px;
      border: 1px solid rgba(16,185,129,.55);
      color: #34d399;
      background: rgba(16,185,129,.12);
      margin-left: 4px;
    }
    .tag-fail {
      display: inline-block;
      font-size: 10.5px;
      padding: 1px 7px;
      border-radius: 999px;
      border: 1px solid rgba(239,68,68,.55);
      color: #f87171;
      background: rgba(239,68,68,.14);
    }
    .ov-shared-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 14px;
    }
    @media (max-width: 900px) {
      .ov-shared-grid { grid-template-columns: 1fr; }
    }
    .ov-shared-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      font-size: 12.5px;
      line-height: 1.6;
      color: #cbd5e1;
    }
    .ov-shared-card h3 { font-size: 14.5px; color: var(--accent); margin-bottom: 6px; }

    /* ===== Drafting process: timeline replay, live stream, pinned checks ===== */
    .proc-bar {
      position: absolute;
      left: 12px;
      right: 12px;
      bottom: 12px;
      z-index: 21;
      background: rgba(15, 23, 42, 0.94);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 10px 7px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.38);
      backdrop-filter: blur(8px);
      font-size: 12px;
      color: #cbd5e1;
    }
    .proc-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .proc-row button.ghost { padding: 3px 8px; font-size: 12px; }
    .proc-row input[type=range] { flex: 1; min-width: 120px; accent-color: #f97316; }
    .proc-row select { background: #080d18; border: 1px solid var(--border); color: #f1f5f9; border-radius: 5px; padding: 2px 5px; font-size: 11.5px; }
    .proc-counter { font-variant-numeric: tabular-nums; color: #f8fafc; min-width: 54px; text-align: center; }
    .proc-caption { margin-top: 5px; display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; line-height: 1.45; }
    .proc-caption strong { color: #fdba74; font-size: 12.5px; }
    .proc-basis { color: #94a3b8; font-size: 11.5px; }
    .proc-basis b { color: #cbd5e1; font-weight: 600; }
    .proc-tag { border-radius: 999px; padding: 1px 8px; font-size: 10.5px; font-weight: 700; border: 1px solid; }
    .proc-tag.rec { color: #34d399; border-color: rgba(52, 211, 153, 0.5); }
    .proc-tag.inf { color: #fbbf24; border-color: rgba(251, 191, 36, 0.5); }
    .proc-tag.live { color: #f87171; border-color: rgba(248, 113, 113, 0.6); animation: procPulse 1.1s ease-in-out infinite; }
    @keyframes procPulse { 50% { opacity: 0.45; } }
    .proc-panel {
      position: absolute;
      top: 46px;
      left: 12px;
      width: min(330px, calc(100% - 24px));
      max-height: calc(100% - 150px);
      overflow-y: auto;
      z-index: 20;
      background: rgba(15, 23, 42, 0.95);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 11.5px;
      color: #cbd5e1;
      box-shadow: 0 12px 30px rgba(0, 0, 0, 0.4);
    }
    .proc-panel h4 { font-size: 12px; color: var(--accent); margin: 8px 0 4px; }
    .proc-panel h4:first-child { margin-top: 0; }
    .proc-step { display: flex; gap: 6px; align-items: baseline; padding: 3px 5px; border-radius: 5px; cursor: pointer; }
    .proc-step:hover { background: rgba(56, 189, 248, 0.08); }
    .proc-step.cur { background: rgba(249, 115, 22, 0.16); color: #fed7aa; }
    .proc-step.done { color: #e2e8f0; }
    .proc-step.todo { color: #64748b; }
    .proc-step .n { font-variant-numeric: tabular-nums; color: #64748b; min-width: 20px; }
    .proc-step .g { color: #64748b; font-size: 10.5px; margin-left: auto; white-space: nowrap; }
    .proc-chk { padding: 3px 5px; border-radius: 5px; cursor: pointer; display: flex; gap: 6px; }
    .proc-chk:hover { background: rgba(56, 189, 248, 0.08); }
    .proc-chk.error .i { color: #f87171; }
    .proc-chk.warn .i { color: #fbbf24; }
    .proc-chk.info .i { color: #93c5fd; }
    .proc-ok { color: #6ee7b7; padding: 2px 5px; }
    .proc-nc { color: #94a3b8; padding: 2px 5px; }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span>📐 CAD Operations Studio 2.0</span>
      <span id="healthBadge" class="badge">连接中...</span>
      <div class="mode-switch">
        <a class="mode-btn" id="btnModeOverview" href="/showcase" style="text-decoration:none;">🧭 四区介绍导览</a>
        <span class="mode-btn active" id="btnModeWorkbench">🛠️ 交互制图工作台</span>
      </div>
    </div>
    <div class="row">
      <div id="driverBadges" class="row"></div>
      <input id="apiKeyInput" class="api-key" type="password" placeholder="可选 API Key" />
    </div>
  </header>

  <main id="workbenchMain">
    <!-- Left Parameter & Revision Control Panel -->
    <aside class="sidebar">
      <div class="zone-strip" id="zoneFilterStrip">
        <button class="zone-pill active" data-zone="all" onclick="filterStudioZone('all')">全部四区</button>
        <button class="zone-pill" data-zone="mech" onclick="filterStudioZone('mech')">⚙️ 机械制图</button>
        <button class="zone-pill" data-zone="civil" onclick="filterStudioZone('civil')">🌉 土木工程</button>
        <button class="zone-pill" data-zone="env" onclick="filterStudioZone('env')">💧 环境科学</button>
        <button class="zone-pill" data-zone="elec" onclick="filterStudioZone('elec')">⚡ 电气工程</button>
      </div>
      <div class="nav-tabs" id="workbenchNavTabs">
        <button class="tab-btn active" data-zone="mech" data-tab="mech2d">1. 二维机械图</button>
        <button class="tab-btn" data-zone="mech" data-tab="model3d">2. 三维+工程图</button>
        <button class="tab-btn" data-zone="elec" data-tab="sld">3. ⚡ 电气主接线</button>
        <button class="tab-btn" data-zone="civil" data-tab="pavement">4. 路面结构图</button>
        <button class="tab-btn" data-zone="civil" data-tab="bridge">5. 🌉 土木桥梁</button>
        <button class="tab-btn" data-zone="env" data-tab="envsci">6. 💧 环境科学</button>
        <button class="tab-btn" data-zone="mech" data-tab="revise" title="上传 DXF 局部改图与对比">7. ✏️ 局部精改</button>
      </div>

      <div class="sidebar-body" id="sidebarBody">
        <!-- Dynamic form injected per tab -->
      </div>

      <div class="sidebar-footer">
        <div id="alertBox" class="alert"></div>
        <div class="row" id="actionRow">
          <button class="primary" id="btnRunSync" style="flex:1;">⚡ 立即生成并交互预览</button>
          <button class="secondary" id="btnRunStream" title="边生成边在画布上逐步显示每个制图阶段（Server-Sent Events）">🎬 边画边看</button>
          <button class="secondary" id="btnRunAsync" title="在独立隔离的 Python 子进程中排队执行">后台队列</button>
        </div>
      </div>
    </aside>

    <!-- Right Interactive CAD Canvas & 3D Viewport -->
    <section class="workspace">
      <div class="ws-toolbar">
        <div class="row" id="auditBadges">
          <span class="badge">就绪 — 选择左侧参数点击“立即生成”，鼠标滚轮无级缩放图纸</span>
        </div>
        <div class="row">
          <span class="badge" id="versionBadge2D" style="display:none;">v0 原图</span>
          <button class="ghost" id="btnUndo2D" style="display:none;" title="回退到上一版 DXF (Undo)">↶ 撤销</button>
          <button class="ghost" id="btnRedo2D" style="display:none;" title="前进到下一版 DXF (Redo)">↷ 重做</button>
          <button class="ghost" id="btnVectorDiff2D" style="display:none;" title="在矢量画布原地叠加红(旧轮廓/已删)绿(新增/已改)对比">🔴🟢 红绿叠图 Diff</button>
          <button class="ghost" id="btnQuickDiff2D" style="display:none;" title="一键对比框选口语改图前后的分屏差异">🔍 分屏对比</button>
          <button class="ghost" id="btnLegacyAudit2D" title="独立检测篡改尺寸、炸开标注、轮廓微缝断口、重线与压线">🩺 存量体检</button>
          <button class="ghost" id="btnUnifiedAcceptance2D" title="统一分级验收入口（日常轻量 light / 正式交付 delivery）：查看通过、失败、待确认及缺失证据">🛡️ 分级验收</button>
          <button class="ghost" id="btnLegacyClean2D" style="display:none;" title="一键自动清理零长退化图元、重叠图元并吸附闭合轮廓微缝">🧹 自动清洗</button>
          <button class="ghost" id="btnSendToRevise" style="display:none;">✏️ 送入局部改图台</button>
          <button class="ghost active" id="btnMarquee2D" title="拉出蓝色虚线框仅识别完整框住的局部图元（自动排除框外穿透线与大面积填充），或直接单击图元精准点选！">🟦 点选/框选改图</button>
          <button class="ghost" id="btnDistance2D" disabled aria-pressed="false" title="捕捉两个端点、顶点或圆心">测距</button>
          <button class="ghost" id="btnAngle2D" disabled aria-pressed="false" title="依次捕捉边上的点、顶点、另一条边上的点">测角</button>
          <button class="ghost" id="btnFit2D">⛶ 适应窗口</button>
          <button class="ghost" id="btnTheme2D">☀️ 白纸蓝图</button>
          <button class="ghost" id="btnGrid2D"># 坐标网格</button>
          <button class="ghost" id="btnToggleLayers">图层面板</button>
        </div>
      </div>

      <div class="stage" id="stage">
        <!-- 2D Vector CAD Canvas -->
        <div class="viewport" id="vp2d">
          <canvas id="canvas2d" class="cad-canvas marquee-mode"></canvas>
          <svg id="measureOverlay2D" aria-hidden="true" width="100%" height="100%" style="display:none;position:absolute;inset:0;pointer-events:none;stroke:#0891b2;stroke-width:2;fill:#fff">
            <polyline fill="none" stroke-dasharray="5 3"></polyline><circle r="4"></circle><circle r="4"></circle><circle r="4"></circle>
          </svg>
          <button type="button" class="canvas-clear-btn" id="btnClearCanvas2D" title="关闭并移除当前图纸">✕</button>
          <div class="canvas-hud-hint" id="canvasHudHint2D">🖱️ 滚轮无级缩放 · 左键框选仅识别框内完整图元 · 单击精准点选 · Space+拖拽平移 · Alt+拖动尺寸线</div>
          <div id="pinChipsBar2D" style="display:none;position:absolute;top:10px;left:12px;z-index:18;display:flex;flex-wrap:wrap;gap:6px;max-width:75%;pointer-events:auto;"></div>
          <div class="floating-layers" id="layerPanel" style="display:none;"></div>
          <!-- Drafting process: step list, pinned checks, passed and not-checked items -->
          <div class="proc-panel" id="procPanel" style="display:none;"></div>
          <!-- Drafting process timeline (replay / live stream) -->
          <div class="proc-bar" id="procBar" style="display:none;">
            <div class="proc-row">
              <button class="ghost" id="procPrev" title="上一步">⏮</button>
              <button class="ghost" id="procPlay" title="从头播放制图过程">▶ 回放</button>
              <button class="ghost" id="procNext" title="下一步">⏭</button>
              <input type="range" id="procSlider" min="0" max="0" value="0" title="拖动查看任一步骤时的图纸" />
              <span class="proc-counter" id="procCounter">0/0</span>
              <select id="procSpeed" title="回放与边画边看的节奏">
                <option value="1100">慢速</option>
                <option value="550" selected>中速</option>
                <option value="220">快速</option>
              </select>
              <button class="ghost" id="procAll" title="显示完整图纸">全图</button>
              <button class="ghost active" id="procChecksToggle" title="把检查结果标在图上">检查上图</button>
              <button class="ghost" id="procListToggle" title="步骤列表 / 检查清单">步骤与检查</button>
              <button class="ghost" id="procLiveDraw" title="在运行中的 AutoCAD / 中望 / 浩辰 里按步骤重画（Windows COM）；不可用时生成脚本">🖥️ CAD 重画</button>
              <button class="ghost" id="procClose" title="关闭过程视图">✕</button>
            </div>
            <div class="proc-caption">
              <span class="proc-tag rec" id="procTag">实录</span>
              <strong id="procTitle">—</strong>
              <span class="proc-basis" id="procBasis"></span>
            </div>
          </div>
          <!-- Unified Tiered Acceptance Panel (CLI / MCP / Studio Shared Report) -->
          <div id="acceptancePanel2D" style="display:none;position:absolute;top:12px;right:12px;width:min(540px,calc(100% - 24px));max-height:calc(100% - 24px);overflow-y:auto;background:rgba(15,23,42,0.96);border:1px solid var(--border);border-radius:10px;padding:12px 14px;z-index:22;box-shadow:0 14px 36px rgba(0,0,0,0.45);backdrop-filter:blur(8px);">
            <div class="row" style="justify-content:space-between;margin-bottom:8px;">
              <strong style="font-size:13px;color:var(--accent);">🛡️ 统一分级验收报告 (Unified Acceptance)</strong>
              <div class="row" style="gap:5px;">
                <select id="selAcceptanceTier" style="background:#080d18;border:1px solid var(--border);color:#f1f5f9;border-radius:5px;padding:3px 6px;font-size:11.5px;">
                  <option value="light">日常改图轻量检查 (light)</option>
                  <option value="delivery">正式交付核验 (delivery)</option>
                </select>
                <button class="ghost" id="btnRunAcceptanceNow">重新核验</button>
                <button class="ghost" id="btnCaptureAcceptanceReg" style="display:none;color:#fbbf24;border-color:rgba(245,158,11,.5);" title="将当前发现的问题一键沉淀为可自动复跑的回归包">📥 沉淀回归</button>
                <button class="ghost" onclick="document.getElementById('acceptancePanel2D').style.display='none'">✕</button>
              </div>
            </div>
            <div id="acceptanceBody2D" style="font-size:12px;line-height:1.5;color:#cbd5e1;">尚未执行分级验收</div>
          </div>
          <!-- Image 1 Style Floating White Rounded Prompt Pill (supports secondary edit & delete!) -->
          <div class="proc-bar" id="holeScope" style="display:none;bottom:auto;top:10px" aria-label="孔径修改预览">
            <div class="proc-row"><strong id="scopeHeading"></strong><span>红色虚线为新孔轮廓</span></div>
            <div class="proc-row" id="scopeChoices"></div>
            <div class="proc-row"><button id="scopeApply">应用修改</button><button id="scopeCancel" class="ghost">取消</button></div>
          </div>
          <div class="prompt-pill" id="promptPill2D">
            <input id="pillInput2D" type="text" placeholder="输入指令如：把孔改成Φ18 / 删掉虚线 / 问题一" autocomplete="off" />
            <span class="hit-tag" id="pillHits2D">0 图元</span>
            <button class="pill-cancel" id="pillDelete2D" style="display:none;color:#dc2626;" title="删除该条批注">🗑️</button>
            <button class="pill-cancel" id="pillCancel2D" title="关闭胶囊">✕</button>
            <button class="pill-submit" id="pillSubmit2D" title="执行改图或保存批注（支持二次修改）">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">
                <polyline points="20 6 9 17 4 12"></polyline>
              </svg>
            </button>
          </div>
        </div>

        <!-- 3D Industrial Crease-Edge Viewport -->
        <div class="viewport" id="vp3d" style="display:none;">
          <div class="floating-3d-bar">
            <button class="ghost" onclick="set3DView(-0.58, 0.68)">等轴测</button>
            <button class="ghost" onclick="set3DView(-1.5708, 0)">主视</button>
            <button class="ghost" onclick="set3DView(0, 0)">俯视</button>
            <button class="ghost" onclick="set3DView(-1.5708, -1.5708)">右视</button>
            <button class="ghost" id="btnRenderMode3D" onclick="cycle3DMode()">实体+棱线</button>
          </div>
          <canvas id="viewer3d" class="cad-canvas"></canvas>
        </div>

        <!-- Before/After Revision Diff View -->
        <div class="viewport" id="vpDiff" style="display:none;">
          <div class="diff-grid" id="diffGrid"></div>
        </div>

        <!-- Dedicated Environmental Sample Tour Viewport (Isolated from 2D / 3D / Revision Diff) -->
        <div class="viewport" id="vpEnvSample" style="display:none;">
          <div class="diff-grid" id="envSampleGrid"></div>
        </div>
      </div>

      <div class="status-strip">
        <span id="measureReadout2D" style="display:none"></span>
        <span id="coordReadout">光标坐标 X: 0.00 mm, Y: 0.00 mm  |  滚轮缩放 · 左键拖拽平移</span>
        <span id="sceneStats">图元: 0 · 缩放: 100%</span>
      </div>

      <div class="artifact-strip" id="artifactBar">
        <span style="font-size:11.5px;color:var(--muted);">工程产物下载区：生成后在此一键下载 .dxf / .dwg / .svg / .png / .pdf / .glb / .stl</span>
      </div>
    </section>
  </main>

  <input type="file" id="hiddenFileInput" style="display:none;" accept=".dxf,.dwg,.md,.txt,.csv,.tsv,.docx,.pdf,.json" />

  <script>
    /* MEASURE_JS */
    // ===================== Global Studio State =====================
    let activeZone = "all";
    let activeTab = "mech2d";
    let savedStageStateBeforeEnv = null;
    let lastTaskData = null;
    let cadScene = null;
    let hiddenLayers = new Set();
    let darkCadTheme = false; // Default: crisp white GB/T blueprint paper mode!
    let showCadGrid = false;
    let marqueeMode2D = true;
    const measure2D = new StudioMeasurement(sceneCandidates2D, selectablePrimitive2D);
    let spaceHeld2D = false;
    let isSelectingBox2D = false;
    let selStartScreen2D = null;
    let activeMarquee2D = null; // { wx0, wy0, wx1, wy1, handles: [] }
    let savedRegionPins2D = []; // [{ idx, wx0, wy0, wx1, wy1, text, handles, applied }]
    let editingPinIndex2D = null; // index into savedRegionPins2D when re-editing an existing pin!
    let highlightedHandle = null;
    let highlightedHandleSet = null;
    let hoverHandle2D = null;
    let vectorDiffActive2D = false;
    let currentVectorDiff2D = null;
    let versionStack2D = [];
    let versionCursor2D = -1;
    let legacyAuditIssues2D = [];
    let currentAcceptance2D = null;

    // Drafting process (journal replay / live stream / pinned checks)
    let procJournal = null;        // cad-process-journal/v1 (or live-accumulated stages)
    let procChecks = null;         // cad-process-checks/v1
    let procSceneRef = null;       // cadScene object the journal belongs to (overlay off when scene changes)
    let procHandleStage = new Map(); // handle -> stage index
    let procStageIndexById = new Map();
    let procStep = -1;             // -1 = complete drawing; otherwise drawing "after stage procStep"
    let procTimer = null;
    let procShowChecks = true;
    let procLive = false;
    let procFocusMarkerId = null;
    let procTaskId = null;

    // 2D Camera (world mm -> screen px: sx = camPanX + wx * camScale, sy = camPanY - wy * camScale)
    let camScale = 1.8, camPanX = 60, camPanY = 420;
    let isPanning2D = false, panStartX = 0, panStartY = 0;

    // 3D Camera & Crease-Edge Mesh
    let mesh3d = null;
    let rotX = -0.58, rotY = 0.68, zoom3d = 1.0, renderMode3D = 0; // 0=solid+edges, 1=xray, 2=wireframe
    let drag3D = false, last3DX = 0, last3DY = 0;

    // Revision Workspace State
    let revState = {
      dxfPath: null,
      taskId: null,
      sha256: null,
      units: "mm",
      entities: [],
      selectedEntity: null
    };

    // Pavement Dynamic Layers State
    let pavLayers = [
      { name: "细粒式沥青混凝土", material: "AC-13C", thickness: 40 },
      { name: "中粒式沥青混凝土", material: "AC-20C", thickness: 60 },
      { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
      { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
    ];

    function authHeaders() {
      const k = document.getElementById("apiKeyInput").value.trim();
      const h = { "Content-Type": "application/json" };
      if (k) h["Authorization"] = "Bearer " + k;
      return h;
    }

    function setAlert(msg, kind = "warn") {
      const box = document.getElementById("alertBox");
      if (!msg) { box.style.display = "none"; return; }
      box.style.display = "block";
      box.className = "alert" + (kind === "error" ? " error" : (kind === "ok" ? " ok" : ""));
      box.textContent = msg;
    }

    // ===================== Sidebar Form Templates =====================
    function renderSidebar() {
      const body = document.getElementById("sidebarBody");
      const actRow = document.getElementById("actionRow");
      actRow.style.display = activeTab === "revise" ? "none" : "flex";
      setAlert("");

      if (activeTab === "mech2d") {
        body.innerHTML = `
          <div class="sec-title">方式一：一句话口语描述 或 拖入项目书 (.docx/.pdf/.md)</div>
          <div class="dropzone" onclick="triggerUpload('doc')">📄 点击或拖拽上传项目需求文档 (.docx / .pdf / .csv / .md)</div>
          <div class="field full">
            <label>自然语言工程描述（支持口语直接解析，留空则使用下方参数表单）</label>
            <textarea id="m2dBrief" placeholder="例如：画一个45钢直齿圆柱齿轮，模数3齿数28齿宽30轴孔24"></textarea>
          </div>
          <div class="tpl-grid">
            <div class="tpl-card" onclick="fillM2DBrief('设计一个45钢直齿圆柱齿轮，模数3齿数28齿宽30轴孔24')">
              <strong>⚙️ 直齿圆柱齿轮</strong><span>m=3 · z=28 · 45钢</span>
            </div>
            <div class="tpl-card" onclick="fillM2DBrief('画一个HT200减速器轴承透盖，外径130止口直径90内孔42高度32厚12，在110节圆上均布6个9的孔')">
              <strong>🔩 减速器轴承透盖</strong><span>Φ130 · 6×Φ9 · HT200</span>
            </div>
            <div class="tpl-card" onclick="fillM2DBrief('做一个Q235B带加强筋L型直角支座，底板长130底板宽84总高92厚14加强筋厚10轴承孔28安装孔径12')">
              <strong>📐 带加强筋L型支座</strong><span>130×84×92 · Q235B</span>
            </div>
            <div class="tpl-card" onclick="fillM2DBrief('画个304不锈钢连接法兰，外径150内孔48厚20，在112的节圆上均布6个14的螺栓孔')">
              <strong>⭕ 不锈钢连接法兰</strong><span>Φ150 · BCD112 · 6×Φ14</span>
            </div>
            <div class="tpl-card" onclick="fillM2DBrief('设计一根45钢三段阶梯轴，第一段直径26长32，第二段40长50，第三段22长28')">
              <strong>📏 三段阶梯传动轴</strong><span>Φ26 / Φ40 / Φ22</span>
            </div>
            <button class="tpl-card" onclick="loadFlangeRedline(this)">
              <strong>法兰制图与圈改</strong><span>播放制图 · 圈选安装孔 · 核对修改范围</span>
            </button>
            <div class="tpl-card" onclick="fillAssemblyBomDemo()">
              <strong>📋 夹具总装图+明细表</strong><span>A2图幅 · 6件BOM表</span>
            </div>
          </div>

          <div class="sec-title" style="margin-top:4px;">方式二：可视化标准零件参数表单 & 行业制图标准</div>
          <div class="form-grid">
            <div class="field full">
              <label>制图标准风格预设 (GB/T · 重工 · 市政 · ISO)</label>
              <select id="m2dStdProfile">
                <option value="gb-mechanical">GB/T 机械精加工默认标准 (0.70/0.35mm)</option>
                <option value="gb-heavy-machinery">GB/T 重工装备与夹具总装标准 (高对比粗轮廓)</option>
                <option value="gb-civil-construction">GB/T 市政与土建结构图标准</option>
                <option value="iso-international">ISO 国际英文工程蓝图标准 (English Title Block)</option>
              </select>
            </div>
            <div class="field">
              <label>零件族 (共 6 类三视图标准件)</label>
              <select id="m2dFamily" onchange="syncM2DFormVisibility()">
                <option value="spur-gear">⚙ 直齿圆柱齿轮 (Spur Gear)</option>
                <option value="bearing-cap">🔩 减速器轴承透盖 (Bearing Cap)</option>
                <option value="ribbed-bracket">📐 带加强筋L型支座 (Ribbed Bracket)</option>
                <option value="flange">连接法兰盘 (Flange)</option>
                <option value="stepped-shaft">多阶梯传动轴 (Shaft)</option>
                <option value="slotted-bracket">圆角腰形槽支架板</option>
              </select>
            </div>
            <div class="field"><label>材料牌号</label><input id="m2dMat" value="45钢" /></div>
            <div class="field"><label>图纸名称</label><input id="m2dName" value="直齿圆柱齿轮" /></div>
            <div class="field"><label>图号</label><input id="m2dNo" value="GEAR-2026-01" /></div>
          </div>
          <div id="m2dParamFields" class="form-grid"></div>
          <div style="margin:3px 0 6px 0;display:flex;gap:6px;flex-wrap:wrap;">
            <button class="ghost" style="font-size:11px;" onclick="fillM2DBrief('画一个直齿圆柱齿轮，模数 3，齿数 28');checkCompile2D();">💡 体验出图前漏项提醒：仅输入 m=3, z=28</button>
          </div>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;margin:2px 0;">
            <input type="checkbox" id="chkProSymbols" checked /> ✨ 附加国标表面粗糙度 Ra 三角勾 + 基准 [A] + 形位公差框
          </label>
          <button class="secondary" onclick="checkCompile2D()">🔍 预检尺寸来源与装配完整性 (区分已指定 / 已推导 / 待补尺寸)</button>
          <div id="preflightCard2D" style="display:none;"></div>
        `;
        syncM2DFormVisibility();
      } else if (activeTab === "model3d") {
        body.innerHTML = `
          <div class="sec-title">三维参数化水密实体 (.STEP/.GLB/.STL) + 3D→2D 国标工程图联动</div>
          <div class="field full">
            <label>三维零件族 (与二维 1:1 全对齐，自动导出工业 .STEP)</label>
            <select id="m3dMode" onchange="syncM3DFields()">
              <option value="assembly_coupled_3d">🔗 多零件装配工程变更联动 (夹具 / 对夹法兰 / 轴承透盖 · 3D+剖视+BOM+拍板)</option>
              <option value="spur_gear_3d">⚙ 直齿圆柱齿轮三维实体 (Spur Gear 3D · 真实轮齿+键槽)</option>
              <option value="bearing_cap_3d">🔩 减速器轴承透盖三维实体 (Bearing Cap 3D · 止口+双腔)</option>
              <option value="ribbed_bracket_3d">📐 带三角形加强筋 L 型支座 (Ribbed Bracket 3D)</option>
              <option value="compound_3d">✨ 多特征组合实体 (底座 + 凸台 + 沉头孔 + 通孔)</option>
              <option value="flange_3d">带颈螺栓连接法兰 (Flange 3D)</option>
              <option value="stepped_shaft_3d">空心/实心多阶梯轴 (Shaft 3D)</option>
              <option value="brief_3d">口语一句话直出三维模型 + .STEP</option>
            </select>
          </div>
          <div id="m3dDynamic"></div>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;">
            <input type="checkbox" id="chk3DWith2D" checked /> 同时正交投影生成二维国标三视图（双视口同屏检视）
          </label>
        `;
        syncM3DFields();
      } else if (activeTab === "sld") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-elec);">⚡ 典型变电站拓扑预设（点击一键载入）</div>
          <div class="tpl-grid">
            <div class="tpl-card" onclick="applySldPreset('110kV/35kV 变电站电气主接线图','110kV','双母线',2,2,'35kV','单母分段',4,2)">
              <strong>⚡ 110/35kV 枢纽站</strong><span>双母线 · 2主变 · 4出线</span>
            </div>
            <div class="tpl-card" onclick="applySldPreset('35kV/10kV 区域配电变电站主接线图','35kV','单母分段',2,2,'10kV','单母分段',6,2)">
              <strong>🔌 35/10kV 区域站</strong><span>单母分段 · 2主变 · 6出线</span>
            </div>
          </div>
          <div class="sec-title" style="margin-top:4px;">变电站电气主接线图可视化配置</div>
          <div class="form-grid">
            <div class="field full"><label>工程图名</label><input id="sldTitle" value="110kV/35kV 变电站电气主接线图" /></div>
            <div class="field"><label>高压侧电压等级</label><input id="sldHvName" value="110kV" /></div>
            <div class="field">
              <label>高压侧母线制式</label>
              <select id="sldHvBus">
                <option value="双母线" selected>双母线 (含母联间隔)</option>
                <option value="单母分段">单母线分段</option>
                <option value="单母线">单母线</option>
              </select>
            </div>
            <div class="field"><label>高压进线回路数</label><input type="number" id="sldHvIn" value="2" min="1" max="6" /></div>
            <div class="field"><label>主变压器台数</label><input type="number" id="sldTrCount" value="2" min="1" max="4" /></div>
            <div class="field"><label>低压侧电压等级</label><input id="sldLvName" value="35kV" /></div>
            <div class="field">
              <label>低压侧母线制式</label>
              <select id="sldLvBus">
                <option value="单母分段" selected>单母线分段</option>
                <option value="单母线">单母线</option>
              </select>
            </div>
            <div class="field"><label>低压出线回路数</label><input type="number" id="sldLvOut" value="4" min="1" max="8" /></div>
            <div class="field"><label>无功补偿电容组数</label><input type="number" id="sldCap" value="2" min="0" max="4" /></div>
          </div>
        `;
      } else if (activeTab === "pavement") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-civil);">🛣️ 道路路面结构层可视化设计表</div>
          <div class="tpl-grid">
            <div class="tpl-card" onclick="applyPavPreset('asphalt')">
              <strong>🛣️ 城市主干路沥青路面</strong><span>AC-13C/AC-20C · 总厚 480mm</span>
            </div>
            <div class="tpl-card" onclick="applyPavPreset('concrete')">
              <strong>🚛 重载水泥混凝土路面</strong><span>C40面板260 · 水稳基层200</span>
            </div>
          </div>
          <div class="form-grid">
            <div class="field full"><label>图纸标题</label><input id="pavTitle" value="主干路沥青混凝土路面结构图" /></div>
            <div class="field"><label>路面示意总宽 (mm)</label><input type="number" id="pavWidth" value="10000" step="500" /></div>
            <div class="field"><label>竖向厚度放大倍数</label><input type="number" id="pavExag" value="5" min="1" max="15" /></div>
          </div>
          <div class="row" style="justify-content:space-between;">
            <span style="font-size:11.5px;color:var(--muted);">自上而下结构层（单位 mm）：</span>
            <button class="ghost" onclick="addPavLayer()">+ 新增结构层</button>
          </div>
          <table class="layer-table">
            <thead><tr><th>结构层名称</th><th>材料</th><th style="width:68px;">厚(mm)</th><th></th></tr></thead>
            <tbody id="pavTableBody"></tbody>
          </table>
        `;
        renderPavTable();
      } else if (activeTab === "bridge") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-civil);">🌉 公路桥梁结构验算 & 22 张毕业设计施工图册 (JTG 3362/3363)</div>
          <div class="tpl-grid">
            <div class="tpl-card" onclick="applyBridgePreset('3x30')">
              <strong>🌉 3×30m 独立跨河大桥</strong><span>6片T梁 · 12.0m桥宽 · 非示范预设</span>
            </div>
            <div class="tpl-card" onclick="applyBridgePreset('wenchang')">
              <strong>📐 4×25m 示范标准桥</strong><span>5片T梁 · 9.0m桥宽 · 22张图册</span>
            </div>
          </div>
          <div style="font-size:11px;line-height:1.45;color:#fde68a;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.42);border-radius:6px;padding:7px 9px;margin-bottom:4px;">
            ⚠️ <strong>工程计算免责声明：</strong>本模块验算成果仅供教学演示、毕业设计或方案初估对账参考，<strong>不可直接作为正式施工图设计依据</strong>；正式工程出图须经注册结构工程师采用独立商业有限元软件复核签章。
          </div>
          <div class="form-grid">
            <div class="field full">
              <label>施工图图种（与 22 张毕业设计图册 & Word 说明书同源联动）</label>
              <select id="brgSheetRole">
                <option value="05_cross">图 05 · 主梁标准横断面及 2% 双向横坡铺装构造图</option>
                <option value="03_elev">图 03 · 桥型总体布置图（立面图 1:400）</option>
                <option value="06_girder">图 06 · 预制 T 梁一般构造图（含 480+40+480 支承链）</option>
                <option value="08_tendon">图 08 · 预制 T 梁预应力钢束构造及张拉布置图</option>
                <option value="09_coords">图 09 · 预应力钢束三维束心坐标及定位钢筋图 (DW1)</option>
                <option value="10_webrebar">图 10 · 主梁梁肋普通钢筋构造图 (@100/@150 实画箍筋)</option>
                <option value="13_bearing">图 13 · 板式橡胶支座及 C40 垫石构造图 (1.87m³)</option>
                <option value="15_pier">图 15 · 双柱式桥墩一般构造图 (480+40+480=1000mm)</option>
                <option value="18_capsec">图 18 · 桥墩盖梁弯起筋及抗震挡块构造图 (DK1/DK2)</option>
                <option value="19_1_tie">图 19-1 · 桩顶横系梁钢筋构造及节点详图 (XL1/XL2)</option>
                <option value="21_earwall">图 21 · 桥台耳墙及背墙钢筋展开图 (EB1~EB3)</option>
                <option value="mech_env">力学计算图 · 横向分布影响线与弯矩/剪力组合包络图</option>
              </select>
            </div>
            <div class="field full"><label>工程项目名称</label><input id="brgProj" value="4×25m 装配式预应力混凝土简支T梁桥" /></div>
            <div class="field"><label>跨数 × 标准跨径 (m)</label><input id="brgSpanExpr" value="4×25" /></div>
            <div class="field"><label>主梁片数 / 单幅桥宽(m)</label><input id="brgDeckExpr" value="5片 / 9.0" /></div>
            <div class="field"><label>桥墩桩长 (m, 独立推导)</label><input type="number" id="brgPierPile" value="21" step="1" /></div>
            <div class="field"><label>桥台桩长 (m, 独立推导)</label><input type="number" id="brgAbutPile" value="15" step="1" /></div>
            <div class="field"><label>预应力钢束数 (束)</label><input type="number" id="brgTendons" value="5" min="2" max="8" /></div>
            <div class="field"><label>钢筋/钢束溯源查询</label><input id="brgBarLookup" value="EB1" placeholder="如 N4 / GJ1 / GL3 / EB1" /></div>
          </div>
          <div class="row" style="gap:6px;">
            <button class="secondary" style="flex:1;" onclick="runBridgeLiveCalc()">🧮 实时运行全桥 ULS/SLS 验算</button>
            <button class="secondary" onclick="runBridgeBarLookup()">🔎 查选筋依据</button>
          </div>
          <div id="brgCalcSummary" style="font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;">
            💡 支持一键切换 3×30m 独立跨河大桥或 4×25m 示范桥，验算抗弯/抗剪/抗裂、三维钢束净距及墩台桩长，并直接渲染 A3 矢量蓝图。
          </div>
        `;
      } else if (activeTab === "envsci") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-env);">💧 环境科学 · 污水处理厂参数化高程生成与样图导览</div>
          <div style="font-size:12px;line-height:1.52;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:7px;padding:9px 11px;">
            <div><strong style="color:#34d399;">● 方式一：参数化生成 A3 水力及污泥高程 DXF（含重力流防倒坡校核）</strong></div>
            <div style="color:var(--muted);font-size:11.5px;margin:2px 0 6px 0;">输入处理规模、工艺制式与受纳水体洪水位，点击下方「⚡ 立即生成并交互预览」即可直出分层可编辑 DXF。</div>
            <div><strong style="color:#fbbf24;">● 厂区综合管网 / 单体池体施工平剖面（项目定制 · Custom by Project）</strong></div>
            <div style="color:var(--muted);font-size:11.5px;margin-top:2px;">按已确认构筑物尺寸、管井坐标表及总平底图执行定制绘制或局部框选改图。</div>
          </div>

          <div class="sec-title">参数化生成全厂水力及污泥高程图 (.dxf + 水头跌落校核)</div>
          <div class="form-grid">
            <div class="field full"><label>工程图名</label><input id="envTitle" value="2.5×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图" /></div>
            <div class="field"><label>设计规模 (×10⁴ m³/d)</label><input type="number" id="envCap" value="2.5" step="0.5" min="0.2" /></div>
            <div class="field">
              <label>核心生化与深度工艺</label>
              <select id="envProc">
                <option value="AAO" selected>A²/O + 高效沉淀 + 精密滤布 + 紫外</option>
                <option value="SBR">改良 SBR + 混凝过滤 + 紫外消毒</option>
              </select>
            </div>
            <div class="field"><label>尾水排放设计水位 (m)</label><input type="number" id="envOutWl" value="1.85" step="0.05" /></div>
            <div class="field"><label>受纳水体 50年洪水位 (m)</label><input type="number" id="envFlood" value="1.45" step="0.05" /></div>
          </div>

          <div class="sec-title">公开污水厂样图导览（1.3×10⁴ m³/d 静态样图与动图）</div>
          <div class="row" style="gap:6px;">
            <button class="secondary" style="flex:1;" onclick="previewEnvAsset('/assets/showcase/demo-environmental-tour.gif', '1.3×10⁴ m³/d 污水厂主水线与污泥线导览动图（样图导览）')">▶ 播放水线/泥线导览动图</button>
            <button class="secondary" onclick="previewEnvAsset('/assets/showcase/municipal-elevation-2d.png', '1.3×10⁴ m³/d 污水处理厂水力及污泥流程高程布置样图（静态全图）')">🔍 高清静态全图</button>
          </div>
          <div class="tpl-grid">
            <div class="tpl-card" onclick="previewEnvAsset('/assets/showcase/demo-environmental-tour.gif', '① 格栅及提升泵房 → 一次提升进重力流构筑物 (地面 ±0.00m)')">
              <strong>① 格栅及提升泵房</strong><span>地面 ±0.00m · 潜污泵提升</span>
            </div>
            <div class="tpl-card" onclick="previewEnvAsset('/assets/showcase/demo-environmental-tour.gif', '③ 改良 SBR 生化反应池 → 最高水位 +2.70m / 最低水位 +1.20m')">
              <strong>③ 改良 SBR 反应池</strong><span>+2.70m / +1.20m · 核心生化</span>
            </div>
            <div class="tpl-card" onclick="previewEnvAsset('/assets/showcase/municipal-elevation-2d.png', '④ 混凝沉淀过滤与紫外消毒 → 设计水面 +1.95m 达标尾水排放')">
              <strong>④ 深度过滤与消毒</strong><span>水面 +1.95m · 尾水达标</span>
            </div>
            <div class="tpl-card" onclick="previewEnvAsset('/assets/showcase/municipal-elevation-2d.png', '⑤ 污泥重力浓缩与脱水机房 → 独立污泥线与上清液回流闭环')">
              <strong>⑤ 污泥浓缩脱水线</strong><span>泥线独立高程 · 回流闭环</span>
            </div>
          </div>

          <div class="sec-title">导入给排水/厂区管网 DXF / DWG 底图进行局部修订与验收</div>
          <div class="dropzone" onclick="triggerUpload('dxf')">📂 上传现有总平管网 / 构筑物平剖面 .dxf / .dwg 底图进入画布点选改图</div>
        `;
      } else if (activeTab === "revise") {
        renderReviseSidebar();
      }
    }

    function fillAssemblyBomDemo() {
      document.getElementById("m2dBrief").value = [
        "# 导向支架钻孔夹具总装",
        "图号：JZ-03-00",
        "图幅：A2",
        "类型：装配图",
        "外径：160 mm",
        "内孔：52 mm",
        "节圆直径：116 mm",
        "安装孔：6×Φ14",
        "厚度：24 mm",
        "技术要求：1. 装配前所有配合面去毛刺并清洗干净。",
        "技术要求：2. 紧固螺钉按对角顺序均匀拧紧。",
        "",
        "序号 | 零件名称 | 数量 | 材料",
        "1 | 夹具体 | 1 | 45钢",
        "2 | 定位套 | 1 | 40Cr",
        "3 | 导向支架 | 1 | HT150",
        "4 | 法兰压紧螺栓 | 1 | 45钢",
        "5 | 定向挡销 | 1 | GCr15",
        "6 | 可换钻模板 | 2 | 45钢"
      ].join("\n");
    }

    function syncM2DFormVisibility() {
      const fam = document.getElementById("m2dFamily").value;
      const box = document.getElementById("m2dParamFields");
      if (fam === "spur-gear") {
        document.getElementById("m2dName").value = "直齿圆柱齿轮";
        document.getElementById("m2dNo").value = "GEAR-2026-01";
        document.getElementById("m2dMat").value = "45钢";
        box.innerHTML = `
          <div class="field"><label>模数 m (mm)</label><input type="number" id="g_m" value="3" step="0.5" /></div>
          <div class="field"><label>齿数 z</label><input type="number" id="g_z" value="28" /></div>
          <div class="field"><label>齿宽 b (mm)</label><input type="number" id="g_b" value="30" /></div>
          <div class="field"><label>轴孔径 d0 (mm)</label><input type="number" id="g_bore" value="24" /></div>
        `;
      } else if (fam === "bearing-cap") {
        document.getElementById("m2dName").value = "减速器轴承透盖";
        document.getElementById("m2dNo").value = "CAP-2026-02";
        document.getElementById("m2dMat").value = "HT200";
        box.innerHTML = `
          <div class="field"><label>凸缘外径 (mm)</label><input type="number" id="bc_od" value="130" /></div>
          <div class="field"><label>止口外径 (mm)</label><input type="number" id="bc_sp" value="90" /></div>
          <div class="field"><label>轴通孔径 (mm)</label><input type="number" id="bc_id" value="42" /></div>
          <div class="field"><label>总高度 (mm)</label><input type="number" id="bc_h" value="32" /></div>
          <div class="field"><label>凸缘厚度 (mm)</label><input type="number" id="bc_ft" value="12" /></div>
          <div class="field"><label>螺钉节圆 BCD</label><input type="number" id="bc_bcd" value="110" /></div>
          <div class="field"><label>螺钉孔数</label><input type="number" id="bc_hc" value="6" /></div>
          <div class="field"><label>螺钉孔径 (mm)</label><input type="number" id="bc_hd" value="9" /></div>
        `;
      } else if (fam === "ribbed-bracket") {
        document.getElementById("m2dName").value = "带加强筋L型支座";
        document.getElementById("m2dNo").value = "BRK-RIB-03";
        document.getElementById("m2dMat").value = "Q235B";
        box.innerHTML = `
          <div class="field"><label>底板长 L (mm)</label><input type="number" id="rb_l" value="130" /></div>
          <div class="field"><label>底板宽 W (mm)</label><input type="number" id="rb_w" value="84" /></div>
          <div class="field"><label>支座总高 H (mm)</label><input type="number" id="rb_h" value="92" /></div>
          <div class="field"><label>底板/立板厚 (mm)</label><input type="number" id="rb_t" value="14" /></div>
          <div class="field"><label>加强筋厚 (mm)</label><input type="number" id="rb_rt" value="10" /></div>
          <div class="field"><label>立板轴承孔 (mm)</label><input type="number" id="rb_bd" value="28" /></div>
          <div class="field"><label>底板安装孔径 (mm)</label><input type="number" id="rb_hd" value="12" /></div>
        `;
      } else if (fam === "flange") {
        document.getElementById("m2dName").value = "连接法兰盘";
        document.getElementById("m2dNo").value = "FLG-2026-01";
        box.innerHTML = `
          <div class="field"><label>外径 OD (mm)</label><input type="number" id="f_od" value="140" /></div>
          <div class="field"><label>内孔 ID (mm)</label><input type="number" id="f_id" value="48" /></div>
          <div class="field"><label>厚度 T (mm)</label><input type="number" id="f_th" value="20" /></div>
          <div class="field"><label>节圆直径 BCD (mm)</label><input type="number" id="f_bcd" value="102" /></div>
          <div class="field"><label>螺栓孔数</label><input type="number" id="f_hc" value="4" /></div>
          <div class="field"><label>螺栓孔径 (mm)</label><input type="number" id="f_hd" value="14" /></div>
        `;
      } else if (fam === "stepped-shaft") {
        document.getElementById("m2dName").value = "阶梯传动轴";
        box.innerHTML = `
          <div class="field"><label>轴段1 直径×长度</label><input id="s_1" value="26×32" /></div>
          <div class="field"><label>轴段2 直径×长度</label><input id="s_2" value="40×50" /></div>
          <div class="field"><label>轴段3 直径×长度</label><input id="s_3" value="22×28" /></div>
        `;
      } else {
        document.getElementById("m2dName").value = "圆角腰形槽安装板";
        box.innerHTML = `
          <div class="field"><label>板宽 W (mm)</label><input type="number" id="b_w" value="140" /></div>
          <div class="field"><label>板高 H (mm)</label><input type="number" id="b_h" value="80" /></div>
          <div class="field"><label>板厚 T (mm)</label><input type="number" id="b_t" value="12" /></div>
          <div class="field"><label>圆角 R (mm)</label><input type="number" id="b_r" value="8" /></div>
          <div class="field"><label>腰形槽长 (mm)</label><input type="number" id="b_sl" value="46" /></div>
          <div class="field"><label>腰形槽宽 (mm)</label><input type="number" id="b_sw" value="14" /></div>
        `;
      }
    }

    function syncM3DFields() {
      const m = document.getElementById("m3dMode").value;
      const box = document.getElementById("m3dDynamic");
      if (m === "assembly_coupled_3d") {
        box.innerHTML = `
          <div class="field full">
            <label>装配体模板族 (声明式 AssemblyMateSpec · 同轴/贴合配合 + 国标紧固件选长)</label>
            <select id="asmChgFamily" onchange="syncAsmFamilyPresets()">
              <option value="drilling_jig">🛠 导向支架钻孔夹具总装 (JZ-03-00 · 底板+钻套+GB/T 70.1沉头螺钉)</option>
              <option value="flange_bolted_joint">⭕ 对夹螺栓连接带颈法兰总装 (FLJ-01-00 · 双法兰+缠绕垫+GB/T 5782螺栓)</option>
              <option value="bearing_cap_assembly">🔩 减速器轴承座透盖总装 (BCA-02-00 · 止口透盖+调整垫片+GB/T 70.1螺钉)</option>
            </select>
          </div>
          <div id="asmPresetChips" class="tpl-grid" style="margin-bottom:6px;"></div>
          <div class="field full">
            <label>工程变更指令 (基于上一轮基线增量重算；留空则生成 v0 基线总装)</label>
            <input id="asmChgPrompt" placeholder="例如：把这套夹具的底板加厚 5 mm" />
          </div>
          <div class="row" style="gap:6px;margin:6px 0;">
            <button class="secondary" id="btnAsmInitBaseline" style="flex:1;font-size:12px;" onclick="runCoupledAssemblyChangeStudio(true)">🏗 生成 v0 装配基线</button>
            <button class="primary" id="btnAsmPropagateChange" style="flex:1.25;font-size:12px;" onclick="runCoupledAssemblyChangeStudio(false)">⚡ 执行工程变更联动</button>
          </div>
          <div id="asmCoupledImpactCard" style="display:none;margin-top:8px;"></div>
        `;
        syncAsmFamilyPresets();
      } else if (m === "spur_gear_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>模数 m (mm)</label><input type="number" id="g3_m" value="3" step="0.5" /></div>
            <div class="field"><label>齿数 z</label><input type="number" id="g3_z" value="28" /></div>
            <div class="field"><label>齿宽 b (mm)</label><input type="number" id="g3_b" value="30" /></div>
            <div class="field"><label>轴孔径 d0 (mm)</label><input type="number" id="g3_bore" value="24" /></div>
          </div>
        `;
      } else if (m === "bearing_cap_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>凸缘外径 (mm)</label><input type="number" id="bc3_od" value="130" /></div>
            <div class="field"><label>止口外径 (mm)</label><input type="number" id="bc3_sp" value="90" /></div>
            <div class="field"><label>轴通孔径 (mm)</label><input type="number" id="bc3_id" value="42" /></div>
            <div class="field"><label>总高度 (mm)</label><input type="number" id="bc3_h" value="32" /></div>
            <div class="field"><label>凸缘厚度 (mm)</label><input type="number" id="bc3_ft" value="12" /></div>
            <div class="field"><label>螺钉节圆 BCD</label><input type="number" id="bc3_bcd" value="110" /></div>
            <div class="field"><label>螺钉孔数</label><input type="number" id="bc3_hc" value="6" /></div>
            <div class="field"><label>螺钉孔径 (mm)</label><input type="number" id="bc3_hd" value="9" /></div>
          </div>
        `;
      } else if (m === "ribbed_bracket_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>底板长 L (mm)</label><input type="number" id="rb3_l" value="130" /></div>
            <div class="field"><label>底板宽 W (mm)</label><input type="number" id="rb3_w" value="84" /></div>
            <div class="field"><label>支座总高 H (mm)</label><input type="number" id="rb3_h" value="92" /></div>
            <div class="field"><label>底板/立板厚 (mm)</label><input type="number" id="rb3_t" value="14" /></div>
            <div class="field"><label>加强筋厚 (mm)</label><input type="number" id="rb3_rt" value="10" /></div>
            <div class="field"><label>立板轴承孔 (mm)</label><input type="number" id="rb3_bd" value="28" /></div>
            <div class="field"><label>底板安装孔径 (mm)</label><input type="number" id="rb3_hd" value="12" /></div>
          </div>
        `;
      } else if (m === "compound_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>底板长度 W (mm)</label><input type="number" id="c3_w" value="150" /></div>
            <div class="field"><label>底板宽度 D (mm)</label><input type="number" id="c3_d" value="96" /></div>
            <div class="field"><label>底板厚度 H (mm)</label><input type="number" id="c3_h" value="18" /></div>
            <div class="field"><label>底板圆角 R (mm)</label><input type="number" id="c3_r" value="8" /></div>
            <div class="field"><label>中心圆柱凸台外径</label><input type="number" id="c3_bd" value="54" /></div>
            <div class="field"><label>中心凸台高度</label><input type="number" id="c3_bh" value="24" /></div>
            <div class="field"><label>中心轴承通孔径</label><input type="number" id="c3_bbore" value="26" /></div>
            <div class="field"><label>四角沉头孔 M8/Φ9×Φ15</label><input type="number" id="c3_cb" value="4" disabled /></div>
          </div>
        `;
      } else if (m === "flange_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>法兰外径 (mm)</label><input type="number" id="f3_od" value="145" /></div>
            <div class="field"><label>中心通孔 (mm)</label><input type="number" id="f3_id" value="46" /></div>
            <div class="field"><label>底盘厚度 (mm)</label><input type="number" id="f3_th" value="18" /></div>
            <div class="field"><label>法兰颈外径 (mm)</label><input type="number" id="f3_hdia" value="74" /></div>
            <div class="field"><label>法兰颈高度 (mm)</label><input type="number" id="f3_hh" value="22" /></div>
            <div class="field"><label>节圆直径 BCD</label><input type="number" id="f3_bcd" value="108" /></div>
            <div class="field"><label>螺栓孔数</label><input type="number" id="f3_hc" value="6" /></div>
            <div class="field"><label>螺栓孔径 (mm)</label><input type="number" id="f3_hd" value="12" /></div>
          </div>
        `;
      } else if (m === "stepped_shaft_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>第1段 长度,直径</label><input id="sh3_1" value="30,26" /></div>
            <div class="field"><label>第2段 长度,直径</label><input id="sh3_2" value="46,42" /></div>
            <div class="field"><label>第3段 长度,直径</label><input id="sh3_3" value="28,22" /></div>
            <div class="field"><label>轴向中心通孔 (mm)</label><input type="number" id="sh3_bore" value="10" /></div>
          </div>
        `;
      } else {
        box.innerHTML = `
          <div class="field full">
            <label>一句口语描述三维零件</label>
            <textarea id="m3dBriefTxt">做一个304不锈钢带颈法兰，外径150内孔48底盘厚18颈径76颈高24，在112的分布圆上均布6个12的孔</textarea>
          </div>
        `;
      }
    }

    function renderPavTable() {
      const tb = document.getElementById("pavTableBody");
      if (!tb) return;
      tb.innerHTML = "";
      pavLayers.forEach((l, i) => {
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td><input value="${l.name}" onchange="pavLayers[${i}].name=this.value" /></td>
          <td><input value="${l.material}" onchange="pavLayers[${i}].material=this.value" /></td>
          <td><input type="number" value="${l.thickness}" onchange="pavLayers[${i}].thickness=+this.value" /></td>
          <td><button class="ghost" onclick="pavLayers.splice(${i},1);renderPavTable()">×</button></td>
        `;
        tb.appendChild(tr);
      });
    }
    function addPavLayer() { pavLayers.push({ name: "结构层", material: "级配碎石", thickness: 150 }); renderPavTable(); }

    // ===================== Build Request Payload from Visual Forms =====================
    function buildGeneratePayload() {
      if (activeTab === "mech2d") {
        const stdProf = document.getElementById("m2dStdProfile")?.value || "gb-mechanical";
        const proSym = document.getElementById("chkProSymbols") ? document.getElementById("chkProSymbols").checked : true;
        const brief = document.getElementById("m2dBrief").value.trim();
        if (brief) return { domain: "mechanical_2d", markdown_brief: brief, standard_profile: stdProf, include_pro_symbols: proSym };
        const fam = document.getElementById("m2dFamily").value;
        const name = document.getElementById("m2dName").value.trim() || "机械零件";
        const dno = document.getElementById("m2dNo").value.trim() || "MECH-01";
        const mat = document.getElementById("m2dMat").value.trim() || "45钢";
        let md = `# ${name}\n图号：${dno}\n材料：${mat}\n`;
        if (fam === "spur-gear") {
          md += `模数：${+document.getElementById("g_m").value} mm\n齿数：${+document.getElementById("g_z").value}\n齿宽：${+document.getElementById("g_b").value} mm\n轴孔：${+document.getElementById("g_bore").value} mm\n`;
        } else if (fam === "bearing-cap") {
          md += `轴承透盖\n外径：${+document.getElementById("bc_od").value} mm\n止口直径：${+document.getElementById("bc_sp").value} mm\n内孔：${+document.getElementById("bc_id").value} mm\n高度：${+document.getElementById("bc_h").value} mm\n厚度：${+document.getElementById("bc_ft").value} mm\n节圆直径：${+document.getElementById("bc_bcd").value} mm\n安装孔：${+document.getElementById("bc_hc").value}×Φ${+document.getElementById("bc_hd").value}\n`;
        } else if (fam === "ribbed-bracket") {
          md += `加强筋直角支座\n底板长：${+document.getElementById("rb_l").value} mm\n底板宽：${+document.getElementById("rb_w").value} mm\n总高：${+document.getElementById("rb_h").value} mm\n厚度：${+document.getElementById("rb_t").value} mm\n加强筋厚：${+document.getElementById("rb_rt").value} mm\n轴承孔：${+document.getElementById("rb_bd").value} mm\n安装孔径：${+document.getElementById("rb_hd").value} mm\n`;
        } else if (fam === "flange") {
          md += `外径：${+document.getElementById("f_od").value} mm\n内孔：${+document.getElementById("f_id").value} mm\n厚度：${+document.getElementById("f_th").value} mm\n`;
          const hc = +document.getElementById("f_hc").value;
          if (hc > 0) md += `节圆直径：${+document.getElementById("f_bcd").value} mm\n安装孔：${hc}×Φ${+document.getElementById("f_hd").value}\n`;
        } else if (fam === "stepped-shaft") {
          ["s_1", "s_2", "s_3"].forEach((id, idx) => {
            const v = document.getElementById(id).value.trim();
            if (v) md += `轴段${idx + 1}：Φ${v}\n`;
          });
        } else {
          md += `宽度：${+document.getElementById("b_w").value} mm\n高度：${+document.getElementById("b_h").value} mm\n厚度：${+document.getElementById("b_t").value} mm\n圆角：R${+document.getElementById("b_r").value}\n腰形槽长：${+document.getElementById("b_sl").value} mm\n腰形槽宽：${+document.getElementById("b_sw").value} mm\n`;
        }
        return { domain: "mechanical_2d", markdown_brief: md, standard_profile: stdProf, include_pro_symbols: proSym };
      }

      if (activeTab === "model3d") {
        const m = document.getElementById("m3dMode").value;
        const with2d = document.getElementById("chk3DWith2D").checked;
        if (m === "brief_3d") {
          return { domain: "model_3d", markdown_brief: document.getElementById("m3dBriefTxt").value.trim(), with_2d_sheet: with2d };
        }
        let bodyObj;
        let pName = "三维参数化零件";
        let mat3d = "45钢";
        if (m === "spur_gear_3d") {
          pName = "直齿圆柱齿轮";
          bodyObj = {
            kind: "spur_gear_3d",
            module_mm: +document.getElementById("g3_m").value,
            teeth: +document.getElementById("g3_z").value,
            face_width: +document.getElementById("g3_b").value,
            bore_diameter: +document.getElementById("g3_bore").value,
            source_id: "src"
          };
        } else if (m === "bearing_cap_3d") {
          pName = "减速器轴承透盖";
          mat3d = "HT200";
          bodyObj = {
            kind: "bearing_cap_3d",
            flange_diameter: +document.getElementById("bc3_od").value,
            spigot_diameter: +document.getElementById("bc3_sp").value,
            bore_diameter: +document.getElementById("bc3_id").value,
            total_height: +document.getElementById("bc3_h").value,
            flange_thickness: +document.getElementById("bc3_ft").value,
            bolt_circle_diameter: +document.getElementById("bc3_bcd").value,
            hole_count: +document.getElementById("bc3_hc").value,
            hole_diameter: +document.getElementById("bc3_hd").value,
            source_id: "src"
          };
        } else if (m === "ribbed_bracket_3d") {
          pName = "带加强筋L型直角支座";
          mat3d = "Q235B";
          bodyObj = {
            kind: "ribbed_bracket_3d",
            base_length: +document.getElementById("rb3_l").value,
            base_width: +document.getElementById("rb3_w").value,
            total_height: +document.getElementById("rb3_h").value,
            base_thickness: +document.getElementById("rb3_t").value,
            wall_thickness: +document.getElementById("rb3_t").value,
            rib_thickness: +document.getElementById("rb3_rt").value,
            boss_hole_diameter: +document.getElementById("rb3_bd").value,
            mount_hole_diameter: +document.getElementById("rb3_hd").value,
            source_id: "src"
          };
        } else if (m === "compound_3d") {
          pName = "轴承凸台沉孔安装座";
          const w = +document.getElementById("c3_w").value, d = +document.getElementById("c3_d").value, h = +document.getElementById("c3_h").value;
          const cx = w / 2 - 18, cy = d / 2 - 16;
          bodyObj = {
            kind: "compound_3d",
            base_shape: "box",
            width: w, depth: d, base_height: h,
            corner_radius: +document.getElementById("c3_r").value,
            bosses: [{
              kind: "cylinder_boss", x: 0, y: 0,
              diameter: +document.getElementById("c3_bd").value,
              height: +document.getElementById("c3_bh").value,
              bore_diameter: +document.getElementById("c3_bbore").value
            }],
            through_holes: [],
            counterbores: [
              { x: -cx, y: -cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: cx, y: -cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: cx, y: cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: -cx, y: cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 }
            ],
            source_id: "src"
          };
        } else if (m === "flange_3d") {
          pName = "带颈连接法兰";
          bodyObj = {
            kind: "flange_3d",
            outer_diameter: +document.getElementById("f3_od").value,
            bore_diameter: +document.getElementById("f3_id").value,
            thickness: +document.getElementById("f3_th").value,
            hub_diameter: +document.getElementById("f3_hdia").value,
            hub_height: +document.getElementById("f3_hh").value,
            bolt_circle_diameter: +document.getElementById("f3_bcd").value,
            hole_count: +document.getElementById("f3_hc").value,
            hole_diameter: +document.getElementById("f3_hd").value,
            source_id: "src"
          };
        } else {
          pName = "空心多阶梯传动轴";
          const steps = ["sh3_1", "sh3_2", "sh3_3"].map(id => document.getElementById(id).value.split(",").map(Number));
          bodyObj = { kind: "stepped_shaft_3d", steps, bore_diameter: +document.getElementById("sh3_bore").value, source_id: "src" };
        }
        return {
          domain: "model_3d",
          with_2d_sheet: with2d,
          spec: {
            schema_version: "1.0",
            project: { name: pName, drawing_number: "CAD3D-2026-01" },
            material: { text: mat3d, source_id: "src" },
            technical_notes: [{ text: "未注倒角 C1.5，去毛刺。", source_id: "src" }],
            body: bodyObj,
            provenance: [{ id: "src", file: "studio-form", locator: "form", confidence: 1.0 }]
          }
        };
      }

      if (activeTab === "sld") {
        const hvName = document.getElementById("sldHvName").value.trim();
        const lvName = document.getElementById("sldLvName").value.trim();
        const hvIn = +document.getElementById("sldHvIn").value;
        const trCnt = +document.getElementById("sldTrCount").value;
        const lvOut = +document.getElementById("sldLvOut").value;
        return {
          domain: "electrical_sld",
          spec: {
            title: document.getElementById("sldTitle").value.trim(),
            sheet: { width_mm: 440, height_mm: 317 },
            title_block: { "专业": "电气", "比例": "示意", "图号": "SLD-01" },
            voltage_levels: [
              {
                name: hvName,
                bus: document.getElementById("sldHvBus").value,
                feeders: Array.from({ length: hvIn }, (_, i) => `${hvName}进线${i + 1}`),
                transformers: Array.from({ length: trCnt }, (_, i) => `${i + 1}#主变`),
                pt: 2
              },
              {
                name: lvName,
                bus: document.getElementById("sldLvBus").value,
                feeders: Array.from({ length: lvOut }, (_, i) => `${lvName}出线${i + 1}`),
                pt: 2,
                capacitors: +document.getElementById("sldCap").value
              }
            ]
          }
        };
      }

      if (activeTab === "bridge") {
        const role = document.getElementById("brgSheetRole")?.value || "05_cross";
        const proj = document.getElementById("brgProj")?.value.trim() || "4×25m 装配式预应力混凝土简支T梁桥";
        const spanRaw = (document.getElementById("brgSpanExpr")?.value || "4×25").split(/[×xX*]/);
        const nSpans = Math.max(1, parseInt(spanRaw[0] || "4", 10) || 4);
        const stdSpan = Math.max(10, parseFloat(spanRaw[1] || "25") || 25);
        const deckRaw = (document.getElementById("brgDeckExpr")?.value || "5片 / 9.0").split("/");
        const nGirders = Math.max(3, parseInt((deckRaw[0] || "5").replace(/[^\d]/g, ""), 10) || 5);
        const deckWidthM = Math.max(6.0, parseFloat(deckRaw[1] || "9.0") || 9.0);
        const pierPile = +(document.getElementById("brgPierPile")?.value || 21);
        const abutPile = +(document.getElementById("brgAbutPile")?.value || 15);
        const nTendons = +(document.getElementById("brgTendons")?.value || 5);
        const useWenchang = (nSpans === 4 && Math.abs(stdSpan - 25) < 0.01 && nGirders === 5);
        const baseSpec = {
          preset: useWenchang ? "wenchang" : "",
          project: proj,
          n_spans: nSpans,
          standard_span_m: stdSpan,
          n_girders: nGirders,
          deck_width_m: deckWidthM,
          pile_length_m: pierPile,
          abutment_pile_length_m: abutPile,
          n_tendons: nTendons
        };
        const mapRole = {
          "05_cross": ["t_girder_section", { ...baseSpec, drawing_no: "05", title: "主梁标准横断面及桥面铺装构造图" }],
          "03_elev": ["bridge_elevation", { ...baseSpec, drawing_no: "03", n_spans: nSpans, span_cm: stdSpan * 100, pile_length_cm: pierPile * 100, abutment_pile_length_cm: abutPile * 100 }],
          "06_girder": ["t_girder_general", { ...baseSpec, variant: "longitudinal", drawing_no: "06" }],
          "08_tendon": ["tendon_layout", { ...baseSpec, variant: "layout", drawing_no: "08" }],
          "09_coords": ["tendon_layout", { ...baseSpec, variant: "coordinates", drawing_no: "09" }],
          "10_webrebar": ["rebar_detail", { ...baseSpec, component: "t_girder_web", drawing_no: "10" }],
          "13_bearing": ["bearing_layout", { ...baseSpec, drawing_no: "13" }],
          "15_pier": ["pier_and_abutment", { ...baseSpec, variant: "pier", drawing_no: "15" }],
          "18_capsec": ["rebar_detail", { ...baseSpec, component: "pier_cap_secondary", drawing_no: "18" }],
          "19_1_tie": ["rebar_detail", { ...baseSpec, component: "tie_beam_joint", drawing_no: "19-1" }],
          "21_earwall": ["rebar_detail", { ...baseSpec, component: "abutment_ear_backwall", drawing_no: "21" }],
          "mech_env": ["mechanics_diagrams", { ...baseSpec, drawing_no: "MECH-01" }]
        };
        const [dtype, spec] = mapRole[role] || mapRole["05_cross"];
        return { domain: "civil_bridge", drawing_type: dtype, spec };
      }

      if (activeTab === "envsci") {
        const capWan = Math.max(0.2, +(document.getElementById("envCap")?.value || 2.5));
        const proc = document.getElementById("envProc")?.value || "AAO";
        const outWl = +(document.getElementById("envOutWl")?.value ?? 1.85);
        const floodWl = +(document.getElementById("envFlood")?.value ?? 1.45);
        const bioName = proc === "SBR" ? "改良SBR反应池" : "A2/O生物反应池";
        const procDesc = proc === "SBR" ? "改良SBR生化 + 混凝过滤 + 紫外消毒" : "A2/O生化 + 高效沉淀滤池 + 紫外消毒";
        const baseOut = outWl;
        return {
          domain: "environmental_wwtp",
          spec: {
            title: document.getElementById("envTitle")?.value.trim() || `${capWan}×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图`,
            capacity_m3_d: Math.round(capWan * 10000),
            process_type: procDesc,
            ground_elevation_m: 0.0,
            receiving_flood_level_m: floodWl,
            units: [
              { id: "U01", name: "粗格栅及进水提升泵房", water_level_m: -3.20, bottom_level_m: -5.40, width_mm: 36.0, lift_pump: true },
              { id: "U02", name: "细格栅及旋流沉砂池", water_level_m: +(baseOut + 2.45).toFixed(2), bottom_level_m: +(baseOut - 0.40).toFixed(2), width_mm: 36.0, lift_pump: false },
              { id: "U03", name: bioName, water_level_m: +(baseOut + 1.95).toFixed(2), bottom_level_m: +(baseOut - 3.55).toFixed(2), width_mm: 56.0, lift_pump: false },
              { id: "U04", name: "幅流式二次沉淀池", water_level_m: +(baseOut + 1.35).toFixed(2), bottom_level_m: +(baseOut - 2.65).toFixed(2), width_mm: 42.0, lift_pump: false },
              { id: "U05", name: "高效沉淀及精密滤池", water_level_m: +(baseOut + 0.65).toFixed(2), bottom_level_m: +(baseOut - 1.85).toFixed(2), width_mm: 38.0, lift_pump: false },
              { id: "U06", name: "紫外消毒渠及计量槽", water_level_m: +baseOut.toFixed(2), bottom_level_m: +(baseOut - 1.40).toFixed(2), width_mm: 32.0, lift_pump: false }
            ],
            sludge_units: [
              { id: "S01", name: "回流及剩余污泥泵房", elevation_m: -1.20 },
              { id: "S02", name: "重力污泥浓缩池", elevation_m: 2.60 },
              { id: "S03", name: "储泥池及离心脱水机房", elevation_m: 0.00 }
            ]
          }
        };
      }

      return {
        domain: "pavement",
        spec: {
          title: document.getElementById("pavTitle").value.trim(),
          width: +document.getElementById("pavWidth").value,
          vertical_exaggeration: +document.getElementById("pavExag").value,
          scale_note: `水平按实际尺寸，竖向放大${+document.getElementById("pavExag").value}倍示意`,
          layers: pavLayers,
          annotations: ["未注明单位均为 mm", "结构层厚度以施工图为准"]
        }
      };
    }

    function applyBridgePreset(kind) {
      if (kind === "3x30") {
        document.getElementById("brgProj").value = "3×30m 跨河预应力混凝土简支T梁桥";
        document.getElementById("brgSpanExpr").value = "3×30";
        document.getElementById("brgDeckExpr").value = "6片 / 12.0";
        document.getElementById("brgPierPile").value = 24;
        document.getElementById("brgAbutPile").value = 18;
        document.getElementById("brgTendons").value = 6;
      } else {
        document.getElementById("brgProj").value = "4×25m 装配式预应力混凝土简支T梁桥";
        document.getElementById("brgSpanExpr").value = "4×25";
        document.getElementById("brgDeckExpr").value = "5片 / 9.0";
        document.getElementById("brgPierPile").value = 21;
        document.getElementById("brgAbutPile").value = 15;
        document.getElementById("brgTendons").value = 5;
      }
      runBridgeLiveCalc();
    }

    async function runBridgeLiveCalc() {
      const box = document.getElementById("brgCalcSummary");
      if (!box) return;
      box.textContent = "⏳ 正在执行全桥水文、横向分布、预应力、三维钢束净距及双柱墩/桥台桩基验算...";
      const p = buildGeneratePayload();
      const calcMode = p.spec?.preset === "wenchang" ? "wenchang" : "full";
      const r = await fetch("/api/v1/civil/calc", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ mode: calcMode, params: p.spec || {} })
      });
      const d = await r.json();
      const rep = d.result || {};
      const gc = rep.girder_checks || {};
      const tca = rep.tendon_clearance_audit || {};
      const sup = rep.support_layout || {};
      const ok = rep.calculation_status === "passed";
      box.innerHTML = [
        `<b style="color:${ok ? '#34d399' : '#f87171'};">${ok ? '✅ 全桥结构验算通过 (PASSED)' : '❌ 存在超限项 (' + (rep.failed_checks || []).length + '项)'}</b>`,
        `• 1#边梁抗弯：Md=${gc.uls_flexure?.demand_md_knm} ≤ Mu=${gc.uls_flexure?.capacity_mu_knm} kN·m | 抗剪：Vd=${gc.uls_shear?.demand_vd_kn} ≤ Vu=${gc.uls_shear?.capacity_vu_kn} kN`,
        `• 三维钢束轮廓核查：${tca.status === 'passed' ? 'PASS (全里程束心及波纹管保护层合规)' : 'FAIL'} | 支承链：${sup.pier_chain_expression || '480+40+480=1000'} mm`,
        `• 独立桩长核定：中墩桩 ${rep.project_summary?.pier_pile_length_m} m / 桥台桩 ${rep.project_summary?.abutment_pile_length_m} m | ⚠️ 非正式施工图依据`
      ].join("<br/>");
    }

    async function runBridgeBarLookup() {
      const box = document.getElementById("brgCalcSummary");
      const bid = (document.getElementById("brgBarLookup")?.value || "EB1").trim();
      if (!box || !bid) return;
      const r = await fetch("/api/v1/civil/calc", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ mode: "lookup_bar", bar_id: bid, params: { preset: "wenchang" } })
      });
      const d = await r.json();
      const rec = d.result || {};
      if (!rec.selection_basis) {
        box.textContent = `未找到编号 ${bid}`;
        return;
      }
      box.innerHTML = [
        `<b style="color:#38bdf8;">🔎 钢筋/钢束溯源 [${rec.bar_id || rec.tendon_id}]（所在图号：${rec.sheet_drawing_no}）</b>`,
        `• 统计口径：${rec.quantity_scope?.counting_scope} = ${rec.quantity_scope?.count_per_member}（全桥共 ${rec.quantity_scope?.bridge_total_weight_kg} kg）`,
        `• 选筋依据：${rec.selection_basis?.code_clause} · ${rec.selection_basis?.material_spec}`,
        `• 控制内力：${rec.governing_forces?.control_section} ${rec.governing_forces?.demand_symbol}=${rec.governing_forces?.demand_value} vs ${rec.governing_forces?.capacity_symbol}=${rec.governing_forces?.capacity_value} ${rec.governing_forces?.unit}`
      ].join("<br/>");
    }

    let lastPreflightCompile2D = null;
    let pendingSchematicContext2D = null;
    let currentAssemblyChangeState = { taskId: null, family: null, lastReport: null };

    const _NEW_PART_NOUN_RE = /(?:齿轮|法兰|支座|透盖|端盖|阶梯轴|传动轴|支架|夹具|主接线|桥梁|污水|spur|gear|flange|shaft|bracket|cap)/i;

    function fillM2DBrief(txt) {
      pendingSchematicContext2D = null;
      document.getElementById("m2dBrief").value = txt;
    }

    function resolveEffectiveBriefWithContinuation2D(rawBrief) {
      const cur = String(rawBrief || "").trim();
      if (!cur) return { markdown_text: "", supplemental_text: null, merged_brief_display: "", was_continued: false };
      if (
        pendingSchematicContext2D &&
        pendingSchematicContext2D.baseBrief &&
        cur !== pendingSchematicContext2D.baseBrief &&
        !cur.includes(pendingSchematicContext2D.baseBrief) &&
        !_NEW_PART_NOUN_RE.test(cur)
      ) {
        const merged = `${pendingSchematicContext2D.baseBrief}，${cur}`;
        return {
          markdown_text: pendingSchematicContext2D.baseBrief,
          supplemental_text: cur,
          merged_brief_display: merged,
          was_continued: true
        };
      }
      return { markdown_text: cur, supplemental_text: null, merged_brief_display: cur, was_continued: false };
    }

    function syncAsmFamilyPresets() {
      const famEl = document.getElementById("asmChgFamily");
      const chipsEl = document.getElementById("asmPresetChips");
      const inpEl = document.getElementById("asmChgPrompt");
      if (!famEl || !chipsEl) return;
      const fam = famEl.value;
      if (currentAssemblyChangeState.family !== fam) {
        currentAssemblyChangeState = { taskId: null, family: fam, lastReport: null };
      }
      const map = {
        drilling_jig: [
          ["➕ 底板加厚 5 mm", "把这套夹具的底板加厚 5 mm"],
          ["📐 孔距改为 112×64", "把安装孔孔距改为 112×64 mm"],
          ["🔩 紧固件升 M10", "把紧固件规格升级为 M10"]
        ],
        flange_bolted_joint: [
          ["➕ 法兰各加厚 4 mm", "把法兰盘加厚 4 mm"],
          ["⭕ 节圆扩到 170 mm", "把节圆直径改为 170 mm"],
          ["🔩 螺栓升级 M16", "把连接螺栓升级为 M16"]
        ],
        bearing_cap_assembly: [
          ["➕ 透盖凸缘加厚 5 mm", "把轴承透盖凸缘加厚 5 mm"],
          ["⭕ 节圆改为 124 mm", "把节圆直径改为 124 mm"],
          ["🔩 螺钉升级 M10", "把紧固螺钉升级为 M10"]
        ]
      };
      const items = map[fam] || map.drilling_jig;
      chipsEl.innerHTML = items.map(([lbl, p]) =>
        `<div class="tpl-card" onclick="document.getElementById('asmChgPrompt').value='${p}'"><strong>${lbl}</strong><span>${p}</span></div>`
      ).join("");
      if (inpEl && !inpEl.value.trim()) inpEl.value = items[0][1];
    }

    function renderCoupledAssemblyImpactCard(res) {
      const card = document.getElementById("asmCoupledImpactCard");
      if (!card || !res) return;
      card.style.display = "block";
      const isFailed = res.status !== "passed";
      card.className = "pf-card " + (isFailed ? "err" : "ok");
      const rebuilt = res.rebuilt_steps || [];
      const reused = res.reused_steps || [];
      const autoItems = res.auto_updated_items || [];
      const confItems = res.engineer_confirmation_required || [];
      const failReasons = res.failure_reasons || [];
      const fSpec = res.solved_state?.fastener_spec_str || "";
      const totH = res.solved_state?.total_assembled_height_mm ?? "";
      const mateSummary = res.solved_state?.mate_verification?.summary_zh || "";

      const failHtml = isFailed
        ? `<div class="pf-bucket" style="border:1px solid rgba(239,68,68,0.5);background:rgba(239,68,68,0.12);padding:6px 8px;border-radius:6px;margin-bottom:6px;">
             <div class="pf-bucket-title" style="color:#fca5a5;">⛔ 验收未通过（已拦截不合格规格交付）</div>
             ${failReasons.map(fr => `<div style="font-size:11.5px;color:#fecaca;line-height:1.45;">• ${fr}</div>`).join("")}
           </div>`
        : "";

      const dagHtml = `
        <div class="pf-bucket">
          <div class="pf-bucket-title">🧭 特征依赖图增量求解 · 紧固件 <strong>${fSpec}</strong> · 总高 <strong>${totH} mm</strong></div>
          ${mateSummary ? `<div style="font-size:11px;color:#93c5fd;margin:3px 0 5px;">📐 ${mateSummary}</div>` : ""}
          <div class="pf-chips">
            ${rebuilt.map(s => `<span class="pf-chip derived">🔄 重算: ${s}</span>`).join("")}
            ${reused.map(s => `<span class="pf-chip user">♻️ 复用未变: ${s}</span>`).join("")}
          </div>
        </div>
      `;
      const autoHtml = autoItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🟢 系统已自动联动更新（共 ${autoItems.length} 项 · 多体3D + A-A全剖 + 标注 + BOM）</div>` +
          autoItems.map(it => `<div style="font-size:11.5px;line-height:1.45;margin:4px 0;color:#e2e8f0;">• <strong>${it.before} → ${it.after}</strong>：${it.detail_zh}</div>`).join("") +
          `</div>`
        : `<div class="pf-bucket"><div class="pf-bucket-title">🏗 已生成 v0 装配基线（输入变更指令即可触发跨表/跨视图联动）</div></div>`;

      const confHtml = confItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title" style="color:#fcd34d;">🟡 需工程师确认与拍板（共 ${confItems.length} 项）</div>` +
          confItems.map((ci, idx) => {
            const opts = (ci.decision_options || []).map((opt) =>
              `<button class="secondary" style="font-size:11px;padding:3px 8px;" onclick='applyEngineerDecisionOverride(${JSON.stringify(opt.parameter_updates)}, ${JSON.stringify(opt.label_zh)})'>👉 ${opt.label_zh}</button>`
            ).join("");
            return `
              <div style="font-size:11.5px;line-height:1.45;margin:5px 0;padding:6px 8px;background:rgba(245,158,11,0.1);border:1px solid rgba(245,158,11,0.35);border-radius:6px;">
                <div><strong style="color:#fde68a;">[${idx + 1}] ${ci.affected_feature}</strong> · <span style="color:#94a3b8;">${ci.current_handling_zh}</span></div>
                <div style="color:#f8fafc;margin-top:2px;">❓ ${ci.engineer_question_zh}</div>
                ${opts ? `<div class="row" style="gap:6px;flex-wrap:wrap;margin-top:5px;">${opts}</div>` : ""}
              </div>
            `;
          }).join("") +
          `</div>`
        : "";

      card.innerHTML = `${failHtml}${dagHtml}${autoHtml}${confHtml}`;
    }

    async function runCoupledAssemblyChangeStudio(forceBaseline = false, explicitOverrides = null, overrideLabel = "") {
      const fam = document.getElementById("asmChgFamily")?.value || "drilling_jig";
      const rawPrompt = forceBaseline ? "" : (document.getElementById("asmChgPrompt")?.value || "").trim();
      const baseTaskId = forceBaseline ? null : (currentAssemblyChangeState.family === fam ? currentAssemblyChangeState.taskId : null);
      setAlert(
        forceBaseline
          ? "正在构建装配体三维水密多体 STEP/GLB 与二维 A-A 全剖总装图..."
          : `正在求解配合约束、国标紧固件选长并重绘 3D + 2D 全剖 + 明细表${overrideLabel ? "（拍板：" + overrideLabel + "）" : ""}...`
      );
      const r = await fetch("/api/v1/fixture/propagate-change", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          mode: "propagate",
          assembly_family: fam,
          baseline_task_id: baseTaskId,
          change_prompt: explicitOverrides ? "" : rawPrompt,
          parameter_updates: explicitOverrides || {}
        })
      });
      const d = await r.json();
      if (!r.ok) {
        setAlert(d.error || d.detail || JSON.stringify(d), "error");
        return d;
      }
      currentAssemblyChangeState = { taskId: d.task_id, family: fam, lastReport: d };
      renderCoupledAssemblyImpactCard(d);
      if (d.status !== "passed") {
        setAlert(`⛔ 工程验收未通过：${(d.failure_reasons || []).join("；") || "紧固件长度或装配配合校验未通过"}`, "error");
      } else {
        setAlert(
          overrideLabel
            ? `✅ 已按工程师拍板方案「${overrideLabel}」重算并同步 3D 实体、2D 剖视图与 BOM！`
            : `✅ 装配联动完成：紧固件 ${d.solved_state?.fastener_spec_str || ""} · 自动更新 ${(d.auto_updated_items || []).length} 项 · 待确认 ${(d.engineer_confirmation_required || []).length} 项`,
          "ok"
        );
      }
      await displayTaskResult(d);
      return d;
    }

    async function applyEngineerDecisionOverride(paramUpdates, labelZh) {
      return await runCoupledAssemblyChangeStudio(false, paramUpdates, labelZh);
    }

    function fmtProvVal2D(p) {
      if (typeof p.value === "number") {
        if (!p.unit || p.name === "module_mm") return String(p.value);
        return `${p.value} ${p.unit}`;
      }
      return String(p.value ?? "");
    }

    function renderPreflightCard2D(comp) {
      lastPreflightCompile2D = comp;
      const card = document.getElementById("preflightCard2D");
      if (!card || !comp) return;
      const val = comp.validation || {};
      const readiness = comp.readiness || val.readiness || "fit_ready";
      const msgZh = comp.preflight_message_zh || val.preflight_message_zh || "";
      const provList = comp.parameter_provenance || val.parameter_provenance || [];
      const userItems = provList.filter(p => p.origin === "user_specified");
      const derivedItems = provList.filter(p => p.origin === "derived");
      const matingAssumed = provList.filter(p => p.origin === "system_assumed" && p.affects_mating);
      const nonMatingAssumed = provList.filter(p => p.origin === "system_assumed" && !p.affects_mating);

      card.style.display = "block";
      card.className = "pf-card " + (readiness === "incomplete" ? "err" : (readiness === "schematic_only" ? "warn" : "ok"));

      const userHtml = userItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🟢 用户已指定（直接溯源至输入）</div><div class="pf-chips">${userItems.map(p => `<span class="pf-chip user" title="${p.source_file || ''} · ${p.source_locator || ''}">${p.label_zh} <strong>${fmtProvVal2D(p)}</strong></span>`).join("")}</div></div>`
        : "";
      const drvHtml = derivedItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🔵 由输入自动算得（无需重复确认）</div><div class="pf-chips">${derivedItems.map(p => `<span class="pf-chip derived" title="${p.formula || ''}">${p.label_zh} <strong>${fmtProvVal2D(p)}</strong>${p.formula ? ` <span style="opacity:.75;">(${p.formula.split('=')[0].trim()})</span>` : ""}</span>`).join("")}</div></div>`
        : "";
      const nonMatingHtml = nonMatingAssumed.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">⚪ 次要构造经验默认（不影响主配合）</div><div class="pf-chips">${nonMatingAssumed.map(p => `<span class="pf-chip">${p.label_zh} ${fmtProvVal2D(p)}</span>`).join("")}</div></div>`
        : "";

      let actionHtml = "";
      if (readiness === "schematic_only" && matingAssumed.length) {
        const inputsHtml = matingAssumed.map(p => `
          <div class="pf-miss-item">
            <label for="pfInput_${p.name}">🟡 ${p.label_zh}${p.unit ? ` (${p.unit})` : ""} · 待补配合尺寸</label>
            <input type="number" step="any" id="pfInput_${p.name}" placeholder="示意暂按 ${fmtProvVal2D(p)}" />
          </div>
        `).join("");
        actionHtml = `
          <div class="pf-bucket">
            <div class="pf-bucket-title" style="color:#fcd34d;">⚠️ 尚未指定且影响装配配合的尺寸（共 ${matingAssumed.length} 项，一次补齐即可出配合图）</div>
            <div class="pf-miss-grid">${inputsHtml}</div>
            <div class="row" style="gap:6px;margin-top:8px;">
              <button class="primary" id="btnConfirmAndGenerateFit2D" style="flex:1.25;font-size:12px;" onclick="submitOneShotMatingConfirm2D()">✅ 补齐以上尺寸并出配合图</button>
              <button class="secondary" id="btnGenerateSchematic2D" style="flex:1;font-size:12px;" onclick="generateSchematic2DNow()">📐 先按默认值出示意图</button>
            </div>
          </div>
        `;
      }

      const headBadge = readiness === "fit_ready"
        ? `<span class="badge ok" style="margin-bottom:5px;display:inline-block;">✅ 配合图就绪 (fit_ready)</span>`
        : (readiness === "schematic_only"
          ? `<span class="badge warn" style="margin-bottom:5px;display:inline-block;">📐 可先出示意图 · 待补配合尺寸 (schematic_only)</span>`
          : `<span class="badge warn" style="margin-bottom:5px;display:inline-block;">⛔ 基础参数缺失或冲突</span>`);

      card.innerHTML = `${headBadge}<div class="pf-msg">${msgZh}</div>${userHtml}${drvHtml}${actionHtml}${nonMatingHtml}`;
    }

    async function submitOneShotMatingConfirm2D() {
      const comp = lastPreflightCompile2D;
      if (!comp) return;
      const provList = comp.parameter_provenance || comp.validation?.parameter_provenance || [];
      const matingAssumed = provList.filter(p => p.origin === "system_assumed" && p.affects_mating);
      const confirmed = {};
      const missingLabels = [];
      for (const p of matingAssumed) {
        const inp = document.getElementById("pfInput_" + p.name);
        const raw = inp ? String(inp.value || "").trim() : "";
        if (!raw || Number.isNaN(Number(raw))) {
          missingLabels.push(p.label_zh);
        } else {
          confirmed[p.name] = Number(raw);
        }
      }
      if (missingLabels.length) {
        setAlert(`请先填写待补配合尺寸：${missingLabels.join("、")}（如果暂不确定，可点右侧“先按默认值出示意图”）`, "warn");
        return;
      }
      setAlert("正在绑定补答配合尺寸并生成可追溯配合图...");
      const basePayload = buildGeneratePayload();
      basePayload.confirmed_parameters = confirmed;
      const compResp = await fetch("/api/v1/tasks/compile", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ markdown_text: basePayload.markdown_brief, confirmed_parameters: confirmed })
      });
      if (compResp.ok) {
        renderPreflightCard2D(await compResp.json());
      }
      const r = await fetch("/api/v1/tasks/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify(basePayload)
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      setAlert(`✅ 已按补答尺寸生成正式配合图，成图与统一验收报告均已溯源至本次输入！`, "ok");
      await displayTaskResult(d);
    }

    async function generateSchematic2DNow() {
      setAlert("正在按经验默认尺寸生成示意图（图纸与验收报告将保留待确认标记）...");
      const payload = buildGeneratePayload();
      const r = await fetch("/api/v1/tasks/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify(payload)
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      setAlert(`📐 已生成示意图。${d.preflight_message_zh || "如需升级为配合图，可在左侧卡片一次补齐待确认尺寸。"}`, "warn");
      await displayTaskResult(d);
    }

    async function checkCompile2D() {
      const p = buildGeneratePayload();
      const cont = resolveEffectiveBriefWithContinuation2D(p.markdown_brief);
      const r = await fetch("/api/v1/tasks/compile", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ markdown_text: cont.markdown_text, supplemental_text: cont.supplemental_text })
      });
      const d = await r.json();
      renderPreflightCard2D(d);
      const miss = d.validation?.missing || [], conf = d.validation?.conflicts || [];
      const readiness = d.readiness || d.validation?.readiness || "fit_ready";
      if (cont.was_continued && document.getElementById("m2dBrief")) {
        document.getElementById("m2dBrief").value = cont.merged_brief_display;
      }
      if (miss.length || conf.length || readiness === "incomplete") {
        setAlert(d.preflight_message_zh || `检测到参数缺失或冲突：\n缺失：${miss.join(", ") || "无"}\n冲突：${conf.join(", ") || "无"}`, "warn");
      } else if (readiness === "schematic_only") {
        pendingSchematicContext2D = {
          baseBrief: cont.merged_brief_display,
          unconfirmedParams: d.unconfirmed_mating_params || []
        };
        setAlert(`⚠️ ${d.preflight_message_zh}（可直接填下方待补框，或在主输入框直接追补尺寸）`, "warn");
      } else {
        pendingSchematicContext2D = null;
        setAlert(`✅ ${d.preflight_message_zh || `语义编译检查通过！识别零件族：${d.spec?.geometry?.parameters?.part_family || "已就绪"}`}（自动比例 ${d.spec?.sheet?.scale}）`, "ok");
      }
      return d;
    }

    // ===================== Interactive 2D Vector CAD Canvas =====================
    function resizeCanvases() {
      for (const id of ["canvas2d", "viewer3d"]) {
        const cv = document.getElementById(id);
        if (!cv || !cv.parentElement) continue;
        const rect = cv.parentElement.getBoundingClientRect();
        if (rect.width > 10 && rect.height > 10) {
          cv.width = Math.floor(rect.width * window.devicePixelRatio);
          cv.height = Math.floor(rect.height * window.devicePixelRatio);
        }
      }
      draw2DScene();
      draw3D();
    }
    window.addEventListener("resize", resizeCanvases);

    function fit2DCamera() {
      if (!cadScene) return;
      const cv = document.getElementById("canvas2d");
      const dpr = window.devicePixelRatio || 1;
      const w = cv.width / dpr, h = cv.height / dpr;
      const [minX, minY, maxX, maxY] = cadScene.bounds_mm;
      const spanX = Math.max(maxX - minX, 1), spanY = Math.max(maxY - minY, 1);
      camScale = Math.min((w - 64) / spanX, (h - 64) / spanY);
      camPanX = (w - spanX * camScale) / 2 - minX * camScale;
      camPanY = h - (h - spanY * camScale) / 2 + minY * camScale;
      draw2DScene();
    }

    function drawBlueSpeechBadge2D(ctx, x, y, labelText) {
      const r = 13;
      ctx.save();
      ctx.fillStyle = "#0d6efd";
      ctx.shadowColor = "rgba(13, 110, 253, 0.34)";
      ctx.shadowBlur = 8;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(x - r, y);
      ctx.lineTo(x - r, y + r);
      ctx.lineTo(x, y + r);
      ctx.closePath();
      ctx.fill();
      ctx.shadowBlur = 0;
      if (labelText) {
        ctx.fillStyle = "#ffffff";
        ctx.font = "bold 11px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(String(labelText), x, y + 0.5);
      }
      ctx.restore();
    }

    /* SCENE_INDEX_JS */
    const sceneIndexes = new WeakMap();
    function sceneCandidates2D(x0, y0, x1, y1) {
      const primitives = cadScene.primitives;
      if (primitives.length < 1024) return primitives;
      let index = sceneIndexes.get(primitives);
      if (!index || index.count !== primitives.length) {
        index = {count: primitives.length, query: createSceneIndex(primitives)};
        sceneIndexes.set(primitives, index);
      }
      return index.query(x0,y0,x1,y1);
    }

    function draw2DScene() {
      const cv = document.getElementById("canvas2d");
      if (!cv) return;
      const measuring = measure2D.mode;
      measure2D.syncScene(cadScene);
      for (const id of ["btnDistance2D", "btnAngle2D"]) document.getElementById(id).disabled = !cadScene;
      if (measuring) syncMeasureUI2D();
      const ctx = cv.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = cv.width / dpr, H = cv.height / dpr;
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.fillStyle = darkCadTheme ? "#070c16" : "#e8eef5";
      ctx.fillRect(0, 0, W, H);

      let whiteSheetScreenRect = null;
      if (cadScene && !darkCadTheme) {
        const [bx0, by0, bx1, by1] = cadScene.bounds_mm;
        const sx0 = camPanX + (bx0 - 6) * camScale;
        const sy0 = camPanY - (by1 + 6) * camScale;
        const sx1 = camPanX + (bx1 + 6) * camScale;
        const sy1 = camPanY - (by0 - 6) * camScale;
        whiteSheetScreenRect = { sx0, sy0, sx1, sy1, W, H };
        ctx.save();
        ctx.fillStyle = "#ffffff";
        ctx.shadowColor = "rgba(15, 23, 42, 0.10)";
        ctx.shadowBlur = 18;
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.restore();
      }
      syncClearCanvasButton2D(whiteSheetScreenRect, W, H);

      if (showCadGrid) {
        let stepMm = 10;
        while (stepMm * camScale < 28) stepMm *= 2;
        while (stepMm * camScale > 90 && stepMm > 1) stepMm /= 2;
        ctx.strokeStyle = darkCadTheme ? "rgba(51,65,85,0.32)" : "rgba(203,213,225,0.55)";
        ctx.lineWidth = 0.6;
        const x0 = Math.floor((-camPanX / camScale) / stepMm) * stepMm;
        const x1 = Math.ceil(((W - camPanX) / camScale) / stepMm) * stepMm;
        const y0 = Math.floor(((camPanY - H) / camScale) / stepMm) * stepMm;
        const y1 = Math.ceil((camPanY / camScale) / stepMm) * stepMm;
        ctx.beginPath();
        for (let x = x0; x <= x1; x += stepMm) {
          const sx = camPanX + x * camScale;
          ctx.moveTo(sx, 0); ctx.lineTo(sx, H);
        }
        for (let y = y0; y <= y1; y += stepMm) {
          const sy = camPanY - y * camScale;
          ctx.moveTo(0, sy); ctx.lineTo(W, sy);
        }
        ctx.stroke();
      }

      if (!cadScene) {
        ctx.fillStyle = "#64748b";
        ctx.font = "13px 'Microsoft YaHei', sans-serif";
        ctx.fillText("交互式矢量 CAD 审图画布 — 生成图纸后可直接拉出蓝色虚线框针对局部提问或改图", Math.max(24, W / 2 - 245), H / 2);
        ctx.restore();
        return;
      }

      const lyrMap = {};
      for (const l of cadScene.layers) lyrMap[l.name] = l;

      const diffOn = vectorDiffActive2D && currentVectorDiff2D;
      const diffAdded = diffOn ? new Set(currentVectorDiff2D.added_handles || []) : null;
      const diffMod = diffOn ? new Set(currentVectorDiff2D.modified_handles || []) : null;

      function renderPrimPath2D(p) {
        if (p.k === "seg") {
          const [x1, y1, x2, y2] = p.d;
          ctx.beginPath();
          ctx.moveTo(camPanX + x1 * camScale, camPanY - y1 * camScale);
          ctx.lineTo(camPanX + x2 * camScale, camPanY - y2 * camScale);
          ctx.stroke();
        } else if (p.k === "circle") {
          const [cx, cy, r] = p.d;
          ctx.beginPath();
          ctx.arc(camPanX + cx * camScale, camPanY - cy * camScale, Math.max(r * camScale, 0.5), 0, Math.PI * 2);
          ctx.stroke();
        } else if (p.k === "arc") {
          const [cx, cy, r, sa, ea] = p.d;
          ctx.beginPath();
          ctx.arc(
            camPanX + cx * camScale,
            camPanY - cy * camScale,
            Math.max(r * camScale, 0.5),
            (-sa * Math.PI) / 180,
            (-ea * Math.PI) / 180,
            true
          );
          ctx.stroke();
        } else if (p.k === "poly" || p.k === "solid") {
          ctx.beginPath();
          p.pts.forEach(([x, y], i) => {
            const sx = camPanX + x * camScale, sy = camPanY - y * camScale;
            if (i === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
          });
          if (p.c || p.k === "solid") ctx.closePath();
          if (p.k === "solid") ctx.fill(); else ctx.stroke();
        } else if (p.k === "text") {
          const pxSize = Math.max(p.s * camScale, 1.0);
          if (pxSize >= 3.5) {
            ctx.save();
            ctx.translate(camPanX + p.x * camScale, camPanY - p.y * camScale);
            if (p.r) ctx.rotate((-p.r * Math.PI) / 180);
            ctx.font = `${Math.min(pxSize, 48)}px 'Microsoft YaHei', Arial, sans-serif`;
            if (p.a === "mc") {
              ctx.textAlign = "center";
              ctx.textBaseline = "middle";
            } else if (p.a === "c") {
              ctx.textAlign = "center";
              ctx.textBaseline = "alphabetic";
            } else if (p.a === "ml") {
              ctx.textAlign = "left";
              ctx.textBaseline = "middle";
            } else if (p.a === "mr") {
              ctx.textAlign = "right";
              ctx.textBaseline = "middle";
            }
            ctx.fillText(p.t, 0, 0);
            ctx.restore();
          }
        }
      }

      // 1. If Red/Green Vector Diff is active, render ghost pre-edit / deleted contours in Crimson Red Dashed
      if (diffOn && Array.isArray(currentVectorDiff2D.ghost_before_primitives)) {
        ctx.save();
        ctx.globalAlpha = 0.88;
        ctx.strokeStyle = "#ef4444";
        ctx.fillStyle = "#ef4444";
        ctx.lineWidth = 2.1;
        ctx.setLineDash([6, 4]);
        for (const gp of currentVectorDiff2D.ghost_before_primitives) {
          if (hiddenLayers.has(gp.l)) continue;
          renderPrimPath2D(gp);
        }
        ctx.restore();
      }

      // 2. Render current vector scene primitives (with diff coloring + hover highlight + selection highlight)
      const procOn = procOverlayActive() && procStep >= 0;
      const viewportPrimitives = sceneCandidates2D(
        (-camPanX-3)/camScale, (camPanY-H-3)/camScale,
        (W-camPanX+3)/camScale, (camPanY+3)/camScale);
      for (const p of viewportPrimitives) {
        if (hiddenLayers.has(p.l)) continue;
        let procCurrent = false;
        if (procOn) {
          const si = procHandleStage.get(p.h);
          if (si === undefined || si > procStep) continue;
          procCurrent = si === procStep;
        }
        const lInfo = lyrMap[p.l];
        const isHi = (highlightedHandle && p.h === highlightedHandle) || (highlightedHandleSet && highlightedHandleSet.has(p.h));
        const isHover = !isHi && hoverHandle2D && p.h === hoverHandle2D;
        const isDiffGreen = diffOn && (diffAdded.has(p.h) || diffMod.has(p.h));

        ctx.save();
        let baseStroke;
        if (darkCadTheme) {
          baseStroke = lInfo?.hex_dark || "#f8fafc";
        } else {
          baseStroke = p.l === "CENTER" ? "#b91c1c" : "#111827";
        }
        let stroke = baseStroke;
        let lw = (p.l === "OUTLINE" || p.l === "FRAME" || p.l === "BUS") ? 1.45 : 0.9;
        if (diffOn && !isDiffGreen && !isHi && !isHover) {
          ctx.globalAlpha = 0.24;
        }
        if (isDiffGreen) {
          stroke = "#10b981";
          lw = 2.4;
        }
        if (procCurrent && !isHover && !isHi) {
          stroke = "#f97316";
          lw = Math.max(lw, 1.9);
        }
        if (isHover) {
          stroke = "#f59e0b";
          lw = 2.5;
        }
        if (isHi) {
          stroke = "#1668dc";
          lw = 2.5;
        }
        ctx.strokeStyle = stroke;
        ctx.fillStyle = stroke;
        ctx.lineWidth = lw;

        const lt = lInfo?.linetype || "CONTINUOUS";
        if (!isHi && !isHover && !isDiffGreen && lt.includes("CENTER")) ctx.setLineDash([10, 4, 2, 4]);
        else if (!isHi && !isHover && !isDiffGreen && lt.includes("HIDDEN")) ctx.setLineDash([6, 4]);
        else ctx.setLineDash([]);

        renderPrimPath2D(p);
        ctx.restore();
      }

      // 2b. Drafting process overlay: current stage box + pinned check markers
      drawProcessOverlay2D(ctx);
      if (holeScope && holeScope.scene !== cadScene) dismissHoleScope();
      if (holeScope) {
        ctx.save();
        ctx.setLineDash([5, 3]);
        ctx.strokeStyle = "#ef5449";
        ctx.lineWidth = 2;
        for (const p of holeScope.holes) {
          if (!holeScope.selected.has(p.h)) continue;
          ctx.beginPath();
          ctx.arc(camPanX + p.d[0]*camScale, camPanY - p.d[1]*camScale, holeScope.diameter*camScale/2, 0, 2*Math.PI);
          ctx.stroke();
        }
        ctx.restore();
      }

      // 3. Diff Legend Banner on Canvas
      if (diffOn && currentVectorDiff2D.summary) {
        const sm = currentVectorDiff2D.summary;
        const banner = `🔴 旧轮廓/已删: ${sm.deleted + sm.modified}   🟢 新特征/已改: ${sm.added + sm.modified}   ⚪ 未动图元: ${sm.untouched}`;
        ctx.save();
        ctx.font = "bold 12px 'Microsoft YaHei', sans-serif";
        const bw = ctx.measureText(banner).width + 24;
        ctx.fillStyle = "rgba(15, 23, 42, 0.86)";
        ctx.fillRect(W - bw - 14, 12, bw, 28);
        ctx.fillStyle = "#f8fafc";
        ctx.textBaseline = "middle";
        ctx.fillText(banner, W - bw - 2, 26);
        ctx.restore();
      }

      // 4. Legacy Audit Issue Markers (red/amber badges at exact CAD coordinates)
      for (let i = 0; i < legacyAuditIssues2D.length; i++) {
        const iss = legacyAuditIssues2D[i];
        if (!iss.location_box) continue;
        const [lx0, ly0, lx1, ly1] = iss.location_box;
        const sx0 = camPanX + lx0 * camScale, sy1 = camPanY - ly0 * camScale;
        const sx1 = camPanX + lx1 * camScale, sy0 = camPanY - ly1 * camScale;
        const isErr = iss.severity === "error";
        const col = isErr ? "#ef4444" : "#f59e0b";
        ctx.save();
        ctx.strokeStyle = col;
        ctx.fillStyle = isErr ? "rgba(239,68,68,0.09)" : "rgba(245,158,11,0.09)";
        ctx.lineWidth = 1.6;
        ctx.setLineDash([4, 3]);
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.setLineDash([]);
        ctx.fillStyle = col;
        ctx.beginPath();
        ctx.arc(sx1 + 9, sy0 - 9, 10.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#fff";
        ctx.font = "bold 10.5px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("!" + (i + 1), sx1 + 9, sy0 - 8.5);
        ctx.restore();
      }

      // Saved numbered region comment boxes & pins
      for (const pin of savedRegionPins2D) {
        const sx0 = camPanX + pin.wx0 * camScale, sy1 = camPanY - pin.wy0 * camScale;
        const sx1 = camPanX + pin.wx1 * camScale, sy0 = camPanY - pin.wy1 * camScale;
        ctx.save();
        ctx.fillStyle = "rgba(22, 104, 220, 0.05)";
        ctx.strokeStyle = "rgba(22, 104, 220, 0.55)";
        ctx.lineWidth = 1.4;
        ctx.setLineDash([5, 4]);
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.restore();
        drawBlueSpeechBadge2D(ctx, sx1, sy0, pin.idx);
      }

      // Active Blue Dashed Marquee Box + Top-Right Blue Droplet Speech Badge (Reference Image 1)
      if (activeMarquee2D) {
        const sx0 = camPanX + activeMarquee2D.wx0 * camScale, sy1 = camPanY - activeMarquee2D.wy0 * camScale;
        const sx1 = camPanX + activeMarquee2D.wx1 * camScale, sy0 = camPanY - activeMarquee2D.wy1 * camScale;
        const rw = sx1 - sx0, rh = sy1 - sy0;
        ctx.save();
        ctx.fillStyle = "rgba(22, 104, 220, 0.09)";
        ctx.fillRect(sx0, sy0, rw, rh);
        ctx.strokeStyle = "#1668dc";
        ctx.lineWidth = 2.0;
        ctx.setLineDash([6, 4]);
        ctx.strokeRect(sx0, sy0, rw, rh);
        ctx.restore();
        if (!isSelectingBox2D && Math.abs(rw) > 8 && Math.abs(rh) > 8) {
          drawBlueSpeechBadge2D(ctx, sx1, sy0, "");
        }
      }

      ctx.restore();
      syncPromptPill2DPos();
      document.getElementById("sceneStats").textContent = `图元: ${cadScene.primitive_count}${cadScene.preview_truncated ? "（超过预览上限，仅显示部分图元）" : ""} · 批注: ${savedRegionPins2D.length} · 缩放: ${Math.round(camScale * 50)}%`;
    }

    function syncClearCanvasButton2D(whiteRect = null, viewW = 0, viewH = 0) {
      const btn = document.getElementById("btnClearCanvas2D");
      if (!btn) return;
      const hasLoaded = Boolean(cadScene || revState?.dxfPath || lastTaskData);
      if (!hasLoaded) {
        btn.style.display = "none";
        return;
      }
      btn.style.display = "inline-flex";
      btn.classList.toggle("dark-mode", Boolean(darkCadTheme));
      if (whiteRect && viewW > 60 && viewH > 60 && whiteRect.sx1 > 44 && whiteRect.sy1 > 44 && whiteRect.sx0 < viewW - 44 && whiteRect.sy0 < viewH - 44) {
        const leftPx = Math.max(12, Math.min(viewW - 40, whiteRect.sx1 - 38));
        const topPx = Math.max(8, Math.min(viewH - 40, whiteRect.sy0 + 8));
        btn.style.left = leftPx + "px";
        btn.style.right = "auto";
        btn.style.top = topPx + "px";
      } else {
        btn.style.left = "auto";
        btn.style.right = "12px";
        btn.style.top = "10px";
      }
    }

    function clearCurrentDrawingStudio(ev) {
      if (ev) {
        ev.preventDefault();
        ev.stopPropagation();
      }
      cadScene = null;
      mesh3d = null;
      lastTaskData = null;
      lastNlDiffPair = null;
      pendingDwgUploadFile = null;
      revState = {
        dxfPath: null,
        latestRevisedDxfPath: null,
        originalDwgPath: null,
        originalFilename: null,
        sourceFormat: null,
        dwgVersion: null,
        conversionDriver: null,
        taskId: null,
        sha256: null,
        units: "mm",
        entities: [],
        boxSelectedHandles: [],
        selectedEntity: null
      };
      versionStack2D = [];
      versionCursor2D = -1;
      currentVectorDiff2D = null;
      vectorDiffActive2D = false;
      legacyAuditIssues2D = [];
      currentAcceptance2D = null;
      savedRegionPins2D = [];
      activeMarquee2D = null;
      editingPinIndex2D = null;
      highlightedHandle = null;
      highlightedHandleSet = null;
      hoverHandle2D = null;
      hiddenLayers.clear();

      const fileInp = document.getElementById("hiddenFileInput");
      if (fileInp) fileInp.value = "";
      dismissHoleScope();
      clearProcess();
      closePromptPill2D();
      renderPinChipsBar2D();
      syncVersionButtons2D();
      renderLayerPanel();

      for (const hideId of ["btnClearCanvas2D", "btnLegacyClean2D", "btnQuickDiff2D", "btnSendToRevise", "acceptancePanel2D", "layerPanel", "vp3d", "vpDiff", "vpEnvSample"]) {
        const el = document.getElementById(hideId);
        if (el) el.style.display = "none";
      }
      const vp2d = document.getElementById("vp2d");
      if (vp2d) vp2d.style.display = "block";
      const stage = document.getElementById("stage");
      if (stage) stage.classList.remove("split");

      const badges = document.getElementById("auditBadges");
      if (badges) {
        badges.innerHTML = `<span class="badge">就绪 — 选择左侧参数点击“立即生成”，或点击/拖拽导入本地 .dxf / .dwg 图纸</span>`;
      }
      const bar = document.getElementById("artifactBar");
      if (bar) {
        bar.innerHTML = `<span style="font-size:11.5px;color:var(--muted);">工程产物下载区：生成后在此一键下载 .dxf / .dwg / .svg / .png / .pdf / .glb / .stl</span>`;
      }
      const stats = document.getElementById("sceneStats");
      if (stats) stats.textContent = "图元: 0 · 缩放: 100%";
      if (activeTab === "revise") renderReviseSidebar();
      draw2DScene();
      setAlert("已关闭并清除当前图纸，可重新上传或生成新图纸。", "ok");
    }

    function selectablePrimitive2D(p) {
      return p.h && p.l !== "FRAME" && !hiddenLayers.has(p.l)
        && (!procOverlayActive() || procStep < 0 || procHandleStage.get(p.h) <= procStep);
    }

    function primitiveBounds2D(p) {
      if (p.k === "seg") {
        const [x1, y1, x2, y2] = p.d;
        return [Math.min(x1, x2), Math.min(y1, y2), Math.max(x1, x2), Math.max(y1, y2)];
      }
      if (p.k === "circle") {
        const [cx, cy, r] = p.d;
        return [cx - r, cy - r, cx + r, cy + r];
      }
      if (p.k === "arc") {
        const [cx, cy, r, sa, ea] = p.d;
        const sweep = ((ea - sa) % 360 + 360) % 360 || (Math.abs(ea - sa) >= 359.999 ? 360 : 0);
        if (sweep >= 359.999) return [cx - r, cy - r, cx + r, cy + r];
        const sRad = (sa * Math.PI) / 180, eRad = (ea * Math.PI) / 180;
        let x0 = Math.min(cx + r * Math.cos(sRad), cx + r * Math.cos(eRad));
        let x1 = Math.max(cx + r * Math.cos(sRad), cx + r * Math.cos(eRad));
        let y0 = Math.min(cy + r * Math.sin(sRad), cy + r * Math.sin(eRad));
        let y1 = Math.max(cy + r * Math.sin(sRad), cy + r * Math.sin(eRad));
        for (const [deg, dx, dy] of [[0, 1, 0], [90, 0, 1], [180, -1, 0], [270, 0, -1]]) {
          const rel = ((deg - sa) % 360 + 360) % 360;
          if (rel <= sweep + 1e-6) {
            const px = cx + r * dx, py = cy + r * dy;
            if (px < x0) x0 = px;
            if (px > x1) x1 = px;
            if (py < y0) y0 = py;
            if (py > y1) y1 = py;
          }
        }
        return [x0, y0, x1, y1];
      }
      if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts) && p.pts.length) {
        let x0 = 1e18, y0 = 1e18, x1 = -1e18, y1 = -1e18;
        for (const [x, y] of p.pts) {
          if (x < x0) x0 = x;
          if (x > x1) x1 = x;
          if (y < y0) y0 = y;
          if (y > y1) y1 = y;
        }
        return x0 <= x1 ? [x0, y0, x1, y1] : null;
      }
      if (p.k === "text") {
        const tw = Math.max(p.s, (p.t || "").length * p.s * 0.62);
        const tx0 = (p.a === "mc" || p.a === "c") ? (p.x - tw / 2) : p.x;
        const ty0 = p.a === "mc" ? (p.y - p.s / 2) : p.y;
        return [tx0, ty0, tx0 + tw, ty0 + p.s];
      }
      return null;
    }

    function hitTestMarquee2D(wx0, wy0, wx1, wy1) {
      if (!cadScene || !Array.isArray(cadScene.primitives)) return [];
      const bx0 = Math.min(wx0, wx1), by0 = Math.min(wy0, wy1);
      const bx1 = Math.max(wx0, wx1), by1 = Math.max(wy0, wy1);
      const eps = 1e-3;
      // Aggregate full entity bounds by DXF handle so large HATCH/LEADER/INSERT/LINE
      // entities extending outside the selection window are NEVER partially pulled in.
      const entBounds = new Map();
      for (const p of cadScene.primitives) {
        if (!selectablePrimitive2D(p)) continue;
        const pb = primitiveBounds2D(p);
        if (!pb) continue;
        const cur = entBounds.get(p.h);
        if (!cur) {
          entBounds.set(p.h, [pb[0], pb[1], pb[2], pb[3]]);
        } else {
          if (pb[0] < cur[0]) cur[0] = pb[0];
          if (pb[1] < cur[1]) cur[1] = pb[1];
          if (pb[2] > cur[2]) cur[2] = pb[2];
          if (pb[3] > cur[3]) cur[3] = pb[3];
        }
      }
      const handles = [];
      for (const [h, eb] of entBounds.entries()) {
        if (eb[0] >= bx0 - eps && eb[2] <= bx1 + eps && eb[1] >= by0 - eps && eb[3] <= by1 + eps) {
          handles.push(h);
        }
      }
      return handles;
    }

    function distToSeg2D(px, py, x1, y1, x2, y2) {
      const dx = x2 - x1, dy = y2 - y1;
      const l2 = dx * dx + dy * dy;
      if (l2 <= 1e-12) return Math.hypot(px - x1, py - y1);
      const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / l2));
      return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
    }

    function hitTestPoint2D(wx, wy, tolMm) {
      if (!cadScene) return null;
      let bestHandle = null;
      let bestDist = tolMm;
      for (const p of sceneCandidates2D(wx-tolMm, wy-tolMm, wx+tolMm, wy+tolMm)) {
        if (!selectablePrimitive2D(p)) continue;
        let d = 1e9;
        if (p.k === "seg") {
          d = distToSeg2D(wx, wy, p.d[0], p.d[1], p.d[2], p.d[3]);
        } else if (p.k === "circle") {
          d = Math.abs(Math.hypot(wx - p.d[0], wy - p.d[1]) - p.d[2]);
        } else if (p.k === "arc") {
          const [cx, cy, r, sa, ea] = p.d;
          const ang = ((Math.atan2(wy - cy, wx - cx) * 180) / Math.PI + 360) % 360;
          const sweep = (ea - sa + 360) % 360;
          const rel = (ang - sa + 360) % 360;
          if (rel <= sweep + 2.0) d = Math.abs(Math.hypot(wx - cx, wy - cy) - r);
        } else if (p.k === "poly" || p.k === "solid") {
          const cnt = (p.c || p.k === "solid") ? p.pts.length : p.pts.length - 1;
          for (let i = 0; i < cnt; i++) {
            const [x1, y1] = p.pts[i], [x2, y2] = p.pts[(i + 1) % p.pts.length];
            d = Math.min(d, distToSeg2D(wx, wy, x1, y1, x2, y2));
          }
        } else if (p.k === "text") {
          const tw = Math.max(p.s, (p.t || "").length * p.s * 0.60);
          const tx0 = (p.a === "mc" || p.a === "c") ? (p.x - tw / 2) : p.x;
          const ty0 = p.a === "mc" ? (p.y - p.s / 2) : p.y;
          if (wx >= tx0 - tolMm * 0.4 && wx <= tx0 + tw + tolMm * 0.4 && wy >= ty0 - tolMm * 0.4 && wy <= ty0 + p.s + tolMm * 0.4) {
            d = 0.05;
          }
        }
        if (d < bestDist) {
          bestDist = d;
          bestHandle = p.h;
        }
      }
      return bestHandle;
    }

    function computeHandlesBounds2D(handles) {
      if (!cadScene || !handles?.length) return null;
      const hset = new Set(handles);
      let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
      const acc = (x, y) => { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; };
      for (const p of cadScene.primitives) {
        if (!hset.has(p.h)) continue;
        if (p.k === "seg") { acc(p.d[0], p.d[1]); acc(p.d[2], p.d[3]); }
        else if (p.k === "circle" || p.k === "arc") { acc(p.d[0] - p.d[2], p.d[1] - p.d[2]); acc(p.d[0] + p.d[2], p.d[1] + p.d[2]); }
        else if (p.k === "poly" || p.k === "solid") { p.pts.forEach(([x, y]) => acc(x, y)); }
        else if (p.k === "text") { acc(p.x - 4, p.y - 2); acc(p.x + Math.max(p.s * 3, 10), p.y + p.s + 2); }
      }
      if (x0 > x1) return null;
      return { wx0: x0 - 2.5, wy0: y0 - 2.5, wx1: x1 + 2.5, wy1: y1 + 2.5 };
    }

    function findClickedLegacyPin2D(mx, my) {
      for (let i = legacyAuditIssues2D.length - 1; i >= 0; i--) {
        const iss = legacyAuditIssues2D[i];
        if (!iss.location_box) continue;
        const sx1 = camPanX + iss.location_box[2] * camScale;
        const sy0 = camPanY - iss.location_box[3] * camScale;
        if (Math.hypot(mx - (sx1 + 9), my - (sy0 - 9)) <= 15) return i;
      }
      return -1;
    }

    function syncVersionButtons2D() {
      const bVer = document.getElementById("versionBadge2D");
      const bUndo = document.getElementById("btnUndo2D");
      const bRedo = document.getElementById("btnRedo2D");
      const bVDiff = document.getElementById("btnVectorDiff2D");
      if (versionStack2D.length > 0 && versionCursor2D >= 0) {
        const cur = versionStack2D[versionCursor2D];
        bVer.style.display = "inline-block";
        bVer.textContent = `${cur.label} (${versionCursor2D + 1}/${versionStack2D.length})`;
        bUndo.style.display = versionStack2D.length > 1 ? "inline-block" : "none";
        bRedo.style.display = versionStack2D.length > 1 ? "inline-block" : "none";
        bUndo.disabled = versionCursor2D <= 0;
        bRedo.disabled = versionCursor2D >= versionStack2D.length - 1;
        bUndo.style.opacity = bUndo.disabled ? "0.4" : "1";
        bRedo.style.opacity = bRedo.disabled ? "0.4" : "1";
        bVDiff.style.display = cur.vectorDiff ? "inline-block" : "none";
        bVDiff.classList.toggle("active", vectorDiffActive2D && !!cur.vectorDiff);
      } else {
        bVer.style.display = "none";
        bUndo.style.display = "none";
        bRedo.style.display = "none";
        bVDiff.style.display = "none";
      }
    }

    function renderArtifactBar2D(artifacts, expectedDxfSha256 = null) {
      const bar = document.getElementById("artifactBar");
      if (!bar) return { synced: true, dxfSha256: null };
      bar.innerHTML = "";
      let primaryDxfSha = null;
      let hashSynced = true;
      (artifacts || []).forEach(a => {
        const isDxf = String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf";
        if (isDxf && !primaryDxfSha) {
          primaryDxfSha = a.sha256 || null;
          if (expectedDxfSha256 && primaryDxfSha && primaryDxfSha !== expectedDxfSha256) {
            hashSynced = false;
          }
        }
        const chip = document.createElement("span");
        chip.className = "dl-chip";
        if (a.sha256) chip.dataset.sha256 = a.sha256;
        if (a.path) chip.dataset.path = a.path;
        chip.textContent = `⬇ ${a.name} (${((a.size || 0) / 1024).toFixed(1)} KB)`;
        chip.onclick = async () => {
          const dl = await fetch(a.download_url, { headers: authHeaders() });
          const u = URL.createObjectURL(await dl.blob());
          const l = document.createElement("a");
          l.href = u;
          l.download = a.name;
          l.click();
        };
        bar.appendChild(chip);
      });
      const hasDwgArt = (artifacts || []).some(a => String(a.name || "").toLowerCase().endsWith(".dwg"));
      const activeBind = typeof getActiveVersionBinding2D === "function" ? getActiveVersionBinding2D() : null;
      if (!hasDwgArt && (primaryDxfSha || activeBind?.dxfPath)) {
        const dwgChip = document.createElement("span");
        dwgChip.className = "dl-chip";
        if (activeBind?.sha256) dwgChip.dataset.sha256 = activeBind.sha256;
        if (activeBind?.dxfPath) dwgChip.dataset.path = activeBind.dxfPath;
        dwgChip.textContent = "⬇ 导出为 .dwg";
        dwgChip.onclick = () => exportCurrentDrawingAsDwg();
        bar.appendChild(dwgChip);
      }
      return { synced: hashSynced, dxfSha256: primaryDxfSha };
    }

    function selectRevisedDrawing2D(resData, actionLabel) {
      cadScene = resData.scene;
      lastTaskData = resData;
      const inventory = resData.inventory;
      const dxfArt = (resData.artifacts || []).find(a => a.path === resData.output_path)
        || (resData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      revState = {
        ...revState,
        dxfPath: resData.output_path,
        taskId: resData.task_id || null,
        artifactName: dxfArt?.name || null,
        sha256: cadScene.sha256 || inventory?.sha256 || null,
        units: inventory?.units || revState.units,
        entities: inventory?.entities || [],
        selectedEntity: null
      };
      pushVersionNode2D(resData.output_path, cadScene, resData.vector_diff || null, actionLabel, {
        feedbackId: resData.selection_feedback?.feedback_id || null,
        taskId: resData.task_id || null,
        artifactName: dxfArt?.name || null,
        artifacts: resData.artifacts || []
      });
      syncActiveVersionExports2D();
      if (activeTab === "revise") renderReviseSidebar();
    }

    function getActiveVersionBinding2D() {
      const hasNode = Array.isArray(versionStack2D) && versionStack2D.length > 0 && versionCursor2D >= 0 && versionCursor2D < versionStack2D.length;
      if (hasNode) {
        const node = versionStack2D[versionCursor2D];
        const dxfPath = node.dxfPath || node.scene?.dxf_path || null;
        const sha256 = node.sha256 || node.scene?.sha256 || null;
        const prevNode = versionCursor2D > 0 ? versionStack2D[versionCursor2D - 1] : null;
        const prevPath = prevNode ? (prevNode.dxfPath || prevNode.scene?.dxf_path || null) : null;
        return {
          node,
          dxfPath,
          sha256,
          taskId: node.taskId || node.revision?.taskId || null,
          artifactName: node.artifactName || node.revision?.artifactName || "drawing.dxf",
          originalFilename: node.revision?.originalFilename || revState?.originalFilename || null,
          artifacts: Array.isArray(node.artifacts) ? node.artifacts : [],
          diffPair: (prevPath && dxfPath && prevPath !== dxfPath)
            ? { before: prevPath, after: dxfPath, node }
            : null
        };
      }
      if (revState?.dxfPath) {
        return {
          node: null,
          dxfPath: revState.dxfPath,
          sha256: revState.sha256 || cadScene?.sha256 || null,
          taskId: revState.taskId || null,
          artifactName: revState.artifactName || "drawing.dxf",
          originalFilename: revState.originalFilename || null,
          artifacts: lastTaskData?.artifacts || [],
          diffPair: null
        };
      }
      const fallbackArt = (lastTaskData?.artifacts || []).find(
        a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf"
      );
      return {
        node: null,
        dxfPath: cadScene?.dxf_path || fallbackArt?.path || null,
        sha256: cadScene?.sha256 || fallbackArt?.sha256 || null,
        taskId: lastTaskData?.task_id || revState?.taskId || null,
        artifactName: fallbackArt?.name || "drawing.dxf",
        originalFilename: null,
        artifacts: lastTaskData?.artifacts || [],
        diffPair: null
      };
    }

    function syncActiveVersionExports2D() {
      const active = getActiveVersionBinding2D();
      lastNlDiffPair = active.diffPair;
      const diffBtn = document.getElementById("btnQuickDiff2D");
      if (diffBtn?.style) diffBtn.style.display = active.diffPair ? "inline-block" : "none";
      return renderArtifactBar2D(active.artifacts || [], active.sha256);
    }

    function applyNlRevisionResultToStudio2D(resData, opts = {}) {
      if (opts.expectedSourceScene && opts.expectedSourceScene !== cadScene) {
        return { synced: false, abortedStaleScene: true };
      }
      const actionLabel = opts.defaultActionLabel || resData.action || "改图";
      const upsertPinFn = opts.upsertPinFn || null;
      selectRevisedDrawing2D(resData, actionLabel);
      const canvasSha = revState.sha256;
      const badges = document.getElementById("auditBadges");
      if (badges) {
        badges.innerHTML = `<span class="badge ok">✅ 口语局部改图完成 · ${resData.task_id || ""}</span>`;
        if (resData.rubric_score) appendRubricBadge(resData.rubric_score, badges);
      }
      const barSync = syncActiveVersionExports2D();
      const pNo = typeof upsertPinFn === "function" ? upsertPinFn(true) : null;
      highlightedHandleSet = null;
      renderLayerPanel();
      draw2DScene();
      if (!barSync.synced) {
        setAlert(`⚠️ 检测到下载文件哈希与当前画布不一致（canvas=${canvasSha?.slice(0, 8)} vs file=${barSync.dxfSha256?.slice(0, 8)}），请重新生成或刷新。`, "warn");
        return barSync;
      }
      const prefix = pNo !== null ? `[批注 #${pNo} 已生效] ` : "";
      const suffix = pNo !== null ? `（点击蓝色角标 #${pNo} 可继续二次修改或删除批注）` : "";
      setAlert(`✅ ${prefix}${resData.summary_zh || "局部改图已原地生效！"}${suffix}`, "ok");
      return barSync;
    }

    function initVersionStack2D(dxfPath, scene, sha256 = null, label = "v0 原图", artifacts = null, taskId = null) {
      if (!scene) return;
      const resolvedPath = dxfPath || scene.dxf_path || null;
      const resolvedSha = sha256 || scene.sha256 || null;
      const resolvedArts = Array.isArray(artifacts) ? artifacts : (lastTaskData?.artifacts || []);
      const dxfArt = resolvedArts.find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      const matchesRev = revState.dxfPath === resolvedPath && (!resolvedSha || !revState.sha256 || revState.sha256 === resolvedSha);
      const revSnapshot = matchesRev
        ? { ...revState, dxfPath: resolvedPath, sha256: resolvedSha }
        : {
            dxfPath: resolvedPath,
            taskId: taskId || lastTaskData?.task_id || null,
            artifactName: dxfArt?.name || "drawing.dxf",
            sha256: resolvedSha,
            units: revState?.units || "mm",
            entities: [],
            selectedEntity: null
          };
      revState = { ...revSnapshot };
      versionStack2D = [{
        dxfPath: resolvedPath,
        sha256: resolvedSha,
        scene,
        revision: { ...revSnapshot },
        taskId: revSnapshot.taskId || null,
        artifactName: revSnapshot.artifactName || null,
        vectorDiff: null,
        artifacts: resolvedArts,
        label
      }];
      versionCursor2D = 0;
      currentVectorDiff2D = null;
      vectorDiffActive2D = false;
      legacyAuditIssues2D = [];
      const legBtn = document.getElementById("btnLegacyClean2D");
      if (legBtn?.style) legBtn.style.display = "none";
      syncVersionButtons2D();
      syncActiveVersionExports2D();
    }

    function pushVersionNode2D(dxfPath, scene, vectorDiff, labelSuffix = "", meta = {}) {
      if (!scene) return;
      if (versionCursor2D < versionStack2D.length - 1) {
        versionStack2D = versionStack2D.slice(0, versionCursor2D + 1);
      }
      const nextNo = versionStack2D.length;
      const resolvedPath = dxfPath || scene.dxf_path || null;
      versionStack2D.push({
        dxfPath: resolvedPath,
        sha256: scene.sha256 || null,
        scene,
        revision: revState.dxfPath === resolvedPath ? { ...revState } : null,
        vectorDiff: vectorDiff || null,
        feedbackId: meta?.feedbackId || null,
        taskId: meta?.taskId || null,
        artifactName: meta?.artifactName || null,
        artifacts: Array.isArray(meta?.artifacts) ? meta.artifacts : [],
        label: `v${nextNo}${labelSuffix ? "·" + labelSuffix : ""}`
      });
      versionCursor2D = versionStack2D.length - 1;
      currentVectorDiff2D = vectorDiff || null;
      if (currentVectorDiff2D) vectorDiffActive2D = true; // Auto-highlight red/green changes right after edit!
      syncVersionButtons2D();
    }

    function applyVersionNode2D(idx) {
      if (idx < 0 || idx >= versionStack2D.length) return;
      versionCursor2D = idx;
      const node = versionStack2D[idx];
      cadScene = node.scene;
      currentVectorDiff2D = node.vectorDiff;
      if (!currentVectorDiff2D) vectorDiffActive2D = false;
      if (node.dxfPath) {
        revState = {
          ...(node.revision || {}),
          dxfPath: node.dxfPath,
          sha256: node.sha256,
          taskId: node.taskId || node.revision?.taskId || null,
          artifactName: node.artifactName || node.revision?.artifactName || null,
          units: node.revision?.units || revState?.units || "mm",
          entities: node.revision?.entities || [],
          selectedEntity: null
        };
        if (activeTab === "revise") renderReviseSidebar();
      }
      syncActiveVersionExports2D();
      const diffViewport = document.getElementById("vpDiff");
      if (diffViewport?.style?.display === "block") {
        diffViewport.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
        resizeCanvases();
      }
      highlightedHandle = null;
      highlightedHandleSet = null;
      closePromptPill2D();
      syncVersionButtons2D();
      renderLayerPanel();
      draw2DScene();
      setAlert(`⏱️ 已切换至历史版本 ${node.label}`, "ok");
    }

    function findClickedPinIndex2D(mx, my) {
      for (let i = savedRegionPins2D.length - 1; i >= 0; i--) {
        const pin = savedRegionPins2D[i];
        const sx1 = camPanX + pin.wx1 * camScale;
        const sy0 = camPanY - pin.wy1 * camScale;
        // Blue droplet speech badge is centered at (sx1 + 11, sy0 - 11) with radius 11
        if (Math.hypot(mx - (sx1 + 11), my - (sy0 - 11)) <= 18) return i;
      }
      return -1;
    }

    function renderPinChipsBar2D() {
      const bar = document.getElementById("pinChipsBar2D");
      if (!bar) return;
      if (!savedRegionPins2D.length) {
        bar.style.display = "none";
        bar.innerHTML = "";
        return;
      }
      bar.style.display = "flex";
      bar.innerHTML = "";
      savedRegionPins2D.forEach((pin, idx) => {
        const chip = document.createElement("span");
        chip.style.cssText = "display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:11.5px;cursor:pointer;background:" + (pin.applied ? "rgba(16,185,129,0.92)" : "rgba(22,104,220,0.92)") + ";color:#fff;box-shadow:0 2px 6px rgba(15,23,42,0.18);";
        const shortTxt = pin.text.length > 16 ? pin.text.slice(0, 16) + "…" : pin.text;
        chip.textContent = `#${pin.idx} ${shortTxt} ✎`;
        chip.title = "点击二次修改或重新执行该批注";
        chip.onclick = (ev) => { ev.stopPropagation(); reopenSavedPin2D(idx); };
        bar.appendChild(chip);
      });
    }

    function reopenSavedPin2D(index) {
      const pin = savedRegionPins2D[index];
      if (!pin) return;
      editingPinIndex2D = index;
      const freshHandles = hitTestMarquee2D(pin.wx0, pin.wy0, pin.wx1, pin.wy1);
      activeMarquee2D = {
        wx0: pin.wx0, wy0: pin.wy0, wx1: pin.wx1, wy1: pin.wy1,
        exactHandles: pin.exactHandles,
        handles: pin.exactHandles ? pin.handles : (freshHandles.length ? freshHandles : (pin.handles || []))
      };
      highlightedHandleSet = new Set(activeMarquee2D.handles);
      draw2DScene();
      openPromptPill2D(pin.text);
    }

    function deleteEditingPin2D() {
      if (editingPinIndex2D === null || editingPinIndex2D < 0 || editingPinIndex2D >= savedRegionPins2D.length) return;
      const removed = savedRegionPins2D.splice(editingPinIndex2D, 1)[0];
      savedRegionPins2D.forEach((p, i) => { p.idx = i + 1; });
      editingPinIndex2D = null;
      highlightedHandleSet = null;
      closePromptPill2D();
      renderPinChipsBar2D();
      setAlert(`🗑️ 已删除批注 #${removed.idx}（剩余批注已自动重排编号）`, "ok");
    }

    function openPromptPill2D(prefillText = null) {
      if (!activeMarquee2D) return;
      const pill = document.getElementById("promptPill2D");
      const inp = document.getElementById("pillInput2D");
      const delBtn = document.getElementById("pillDelete2D");
      const cn = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"];
      const idx = editingPinIndex2D !== null ? editingPinIndex2D : savedRegionPins2D.length;
      inp.placeholder = `问题${cn[idx] || (idx + 1)}（输入提问或局部改图指令...）`;
      const onBolt = flangeHoles(activeMarquee2D.handles).some(p => p.l === "FLANGE_BOLTS" && activeMarquee2D.handles.includes(p.h));
      inp.value = prefillText ?? (onBolt ? "这四个安装孔都改到 Ø18，孔心照旧" : "");
      if (delBtn) delBtn.style.display = editingPinIndex2D !== null ? "inline-flex" : "none";
      document.getElementById("pillHits2D").textContent = `${activeMarquee2D.handles.length} 图元`;
      pill.style.display = "flex";
      syncPromptPill2DPos();
      setTimeout(() => { inp.focus(); if (prefillText !== null) inp.select(); }, 20);
    }

    function syncPromptPill2DPos() {
      const pill = document.getElementById("promptPill2D");
      if (!activeMarquee2D || !pill || pill.style.display === "none") return;
      const vp = document.getElementById("vp2d").getBoundingClientRect();
      const sx0 = camPanX + activeMarquee2D.wx0 * camScale;
      const sy0 = camPanY - activeMarquee2D.wy1 * camScale;
      const sx1 = camPanX + activeMarquee2D.wx1 * camScale;
      const sy1 = camPanY - activeMarquee2D.wy0 * camScale;
      const cx = (sx0 + sx1) / 2, cy = (sy0 + sy1) / 2;
      const pw = Math.min(410, vp.width - 28);
      pill.style.left = Math.max(12, Math.min(vp.width - pw - 12, cx - pw * 0.25)) + "px";
      pill.style.top = Math.max(12, Math.min(vp.height - 64, cy - 10)) + "px";
    }

    function closePromptPill2D() {
      activeMarquee2D = null;
      editingPinIndex2D = null;
      const pill = document.getElementById("promptPill2D");
      const delBtn = document.getElementById("pillDelete2D");
      if (pill) pill.style.display = "none";
      if (delBtn) delBtn.style.display = "none";
      draw2DScene();
    }

    let lastNlDiffPair = null;
    let flangeBaseline = null;
    let holeScope = null;

    function circumcircle2D(ax, ay, bx, by, cx, cy) {
      const d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by));
      if (Math.abs(d) < 1e-6) return null;
      const a2 = ax * ax + ay * ay, b2 = bx * bx + by * by, c2 = cx * cx + cy * cy;
      const ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d;
      const uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d;
      const r = Math.hypot(ax - ux, ay - uy);
      return (r > 0 && r < 50000) ? [ux, uy, r] : null;
    }

    function isUniformBoltRing2D(holes, cx, cy) {
      const k = holes.length;
      if (k < 3) return { ok: false, err: 999 };
      const angles = holes
        .map(h => ((Math.atan2(h.d[1] - cy, h.d[0] - cx) + 2 * Math.PI) % (2 * Math.PI)))
        .sort((a, b) => a - b);
      const gaps = [];
      for (let i = 0; i < k - 1; i++) gaps.push(angles[i + 1] - angles[i]);
      gaps.push(angles[0] + 2 * Math.PI - angles[k - 1]);
      if (Math.max(...gaps) > Math.PI * 1.12) return { ok: false, err: 999 };
      const step = (2 * Math.PI) / k;
      const err = Math.max(...gaps.map(g => Math.abs(g - step) / step));
      return { ok: err <= 0.20, err };
    }

    function sortHolesCcw2D(holes, cx, cy) {
      return [...holes].sort((a, b) => {
        let da = ((Math.atan2(a.d[1] - cy, a.d[0] - cx) * 180) / Math.PI + 360) % 360;
        let db = ((Math.atan2(b.d[1] - cy, b.d[0] - cx) * 180) / Math.PI + 360) % 360;
        if (da >= 359.5) da = 0;
        if (db >= 359.5) db = 0;
        return da - db;
      });
    }

    function resolveLocalPartHoleGroup2D(anchorHandles = null) {
      if (!cadScene || !Array.isArray(cadScene.primitives)) {
        return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
      }
      const skipLyr = new Set(["FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"]);
      const solidCircles = [];
      const centerCircles = [];
      for (const p of cadScene.primitives) {
        const lyr = String(p.l || "").toUpperCase();
        if (p.k === "circle") {
          if (lyr.includes("CENTER") || lyr.includes("AXIS")) centerCircles.push(p);
          else if (!skipLyr.has(lyr)) solidCircles.push(p);
        } else if (p.k === "arc" && (lyr.includes("CENTER") || lyr.includes("AXIS"))) {
          const span = ((p.d[4] - p.d[3]) % 360 + 360) % 360;
          if (span === 0 || span >= 240) centerCircles.push(p);
        }
      }
      if (!solidCircles.length) {
        return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
      }

      // Separate local part outer rims & concentric central bores from candidate mounting holes
      const rimHandles = new Set();
      const boreHandles = new Set();
      for (const c of solidCircles) {
        const enclosed = solidCircles.filter(o =>
          o.h !== c.h &&
          c.d[2] >= o.d[2] * 2.05 &&
          Math.hypot(o.d[0] - c.d[0], o.d[1] - c.d[1]) > Math.max(1.2, o.d[2] * 1.05) &&
          Math.hypot(o.d[0] - c.d[0], o.d[1] - c.d[1]) + o.d[2] < c.d[2] * 0.995
        );
        const hasPc = centerCircles.some(pc =>
          Math.hypot(pc.d[0] - c.d[0], pc.d[1] - c.d[1]) <= 1.5 && c.d[2] > pc.d[2] * 1.03
        );
        if (enclosed.length >= 2 || hasPc) rimHandles.add(c.h);
      }
      const rimCircles = solidCircles.filter(c => rimHandles.has(c.h));
      for (const c of solidCircles) {
        if (rimHandles.has(c.h)) continue;
        const onRimCtr = rimCircles.some(rim =>
          Math.hypot(c.d[0] - rim.d[0], c.d[1] - rim.d[1]) <= 1.5 && c.d[2] >= rim.d[2] * 0.16
        );
        const onPcCtr = centerCircles.some(pc =>
          Math.hypot(c.d[0] - pc.d[0], c.d[1] - pc.d[1]) <= 1.5 &&
          c.d[2] < pc.d[2] * 0.92 &&
          solidCircles.filter(h => h.h !== c.h && Math.abs(Math.hypot(h.d[0] - pc.d[0], h.d[1] - pc.d[1]) - pc.d[2]) <= Math.max(0.65, pc.d[2] * 0.03)).length >= 2
        );
        if (onRimCtr || onPcCtr) boreHandles.add(c.h);
      }
      let candidateHoles = solidCircles.filter(c => !rimHandles.has(c.h) && !boreHandles.has(c.h));
      if (!candidateHoles.length) candidateHoles = [...solidCircles];

      const anchorSet = new Set((anchorHandles || []).map(h => String(h).toUpperCase()));
      if (!anchorSet.size) {
        const firstAnchor = candidateHoles[0];
        return resolveLocalPartHoleGroup2D([firstAnchor.h]);
      }

      const pickedHoles = candidateHoles.filter(c => anchorSet.has(String(c.h).toUpperCase()));
      if (pickedHoles.length) {
        const anchor = pickedHoles[0];
        const [ax, ay, ar] = anchor.d;
        const enclosingRims = rimCircles
          .filter(rim =>
            Math.hypot(ax - rim.d[0], ay - rim.d[1]) + ar < rim.d[2] * 0.995 &&
            Math.hypot(ax - rim.d[0], ay - rim.d[1]) > Math.max(1.2, ar * 1.05)
          )
          .sort((a, b) => a.d[2] - b.d[2]);

        let partCx = null, partCy = null, partOuterR = null;
        if (enclosingRims.length) {
          const innerRim = enclosingRims[0];
          const concentric = enclosingRims.filter(r => Math.hypot(r.d[0] - innerRim.d[0], r.d[1] - innerRim.d[1]) <= 1.5);
          const outerRim = concentric[concentric.length - 1];
          partCx = outerRim.d[0]; partCy = outerRim.d[1]; partOuterR = outerRim.d[2];
        }
        const matchingPc = centerCircles.find(pc =>
          Math.abs(Math.hypot(ax - pc.d[0], ay - pc.d[1]) - pc.d[2]) <= Math.max(0.65, pc.d[2] * 0.03) &&
          pc.d[2] > ar * 1.2 &&
          (partCx === null || Math.hypot(pc.d[0] - partCx, pc.d[1] - partCy) <= 2.0)
        );
        if (matchingPc && partCx === null) {
          partCx = matchingPc.d[0]; partCy = matchingPc.d[1];
        }

        if (partCx !== null) {
          const anchorR = Math.hypot(ax - partCx, ay - partCy);
          const rTol = Math.max(0.65, anchorR * 0.025);
          const anchorLyr = String(anchor.l || "").toUpperCase();
          if (anchorR > 1.5) {
            const sameRing = candidateHoles.filter(c =>
              Math.abs(Math.hypot(c.d[0] - partCx, c.d[1] - partCy) - anchorR) <= rTol &&
              (partOuterR === null || Math.hypot(c.d[0] - partCx, c.d[1] - partCy) + c.d[2] < partOuterR * 0.995) &&
              (String(c.l || "").toUpperCase() === anchorLyr || ["OUTLINE", "0", "FLANGE_BOLTS"].includes(anchorLyr))
            );
            if (sameRing.length >= 3 || matchingPc || (sameRing.length >= 2 && anchorLyr === "FLANGE_BOLTS")) {
              return {
                holes: sortHolesCcw2D(sameRing, partCx, partCy),
                pickedHoles,
                center: [partCx, partCy],
                resolvedFromPartContour: false
              };
            }
          }
        }

        // Circumcircle + uniform angular spacing fallback for non-circular / multi-mount plates
        const nearPool = candidateHoles
          .filter(c => c.h !== anchor.h && Math.abs(c.d[2] - ar) <= Math.max(0.35, ar * 0.12))
          .sort((a, b) => Math.hypot(a.d[0] - ax, a.d[1] - ay) - Math.hypot(b.d[0] - ax, b.d[1] - ay))
          .slice(0, 20);
        let best = null;
        for (let i = 0; i < nearPool.length; i++) {
          for (let j = i + 1; j < nearPool.length; j++) {
            const cc = circumcircle2D(ax, ay, nearPool[i].d[0], nearPool[i].d[1], nearPool[j].d[0], nearPool[j].d[1]);
            if (!cc || cc[2] <= Math.max(1.5, ar * 1.35)) continue;
            const [cx, cy, rPcd] = cc;
            const rTol = Math.max(0.65, rPcd * 0.025);
            const ring = candidateHoles.filter(c =>
              Math.abs(Math.hypot(c.d[0] - cx, c.d[1] - cy) - rPcd) <= rTol &&
              Math.abs(c.d[2] - ar) <= Math.max(0.5, ar * 0.35)
            );
            if (ring.length < 3) continue;
            const crossesRim = rimCircles.some(rim => {
              const flags = ring.map(h => Math.hypot(h.d[0] - rim.d[0], h.d[1] - rim.d[1]) + h.d[2] < rim.d[2] * 0.995);
              return flags.some(Boolean) && !flags.every(Boolean);
            });
            if (crossesRim) continue;
            const reg = isUniformBoltRing2D(ring, cx, cy);
            if (!reg.ok) continue;
            if (!best || rPcd < best.rPcd - 0.5 || (Math.abs(rPcd - best.rPcd) <= 0.5 && ring.length > best.ring.length)) {
              best = { cx, cy, rPcd, ring };
            }
          }
        }
        if (best) {
          return {
            holes: sortHolesCcw2D(best.ring, best.cx, best.cy),
            pickedHoles,
            center: [best.cx, best.cy],
            resolvedFromPartContour: false
          };
        }
        return { holes: pickedHoles, pickedHoles, center: [ax, ay], resolvedFromPartContour: false };
      }

      // User clicked a flange's outer rim / central bore / pitch circle -> locate its local bolt circle
      let refCx = null, refCy = null, refOuterR = null;
      for (const c of solidCircles) {
        if (anchorSet.has(String(c.h).toUpperCase())) {
          refCx = c.d[0]; refCy = c.d[1];
          const sameRims = rimCircles.filter(r => Math.hypot(r.d[0] - refCx, r.d[1] - refCy) <= 1.5);
          refOuterR = sameRims.length ? Math.max(...sameRims.map(r => r.d[2])) : c.d[2];
          break;
        }
      }
      if (refCx === null) {
        for (const pc of centerCircles) {
          if (anchorSet.has(String(pc.h).toUpperCase())) {
            refCx = pc.d[0]; refCy = pc.d[1];
            const sameRims = rimCircles.filter(r => Math.hypot(r.d[0] - refCx, r.d[1] - refCy) <= 1.5);
            refOuterR = sameRims.length ? Math.max(...sameRims.map(r => r.d[2])) : pc.d[2] * 1.45;
            break;
          }
        }
      }
      if (refCx !== null && refOuterR !== null) {
        const localCands = candidateHoles.filter(c => {
          const rp = Math.hypot(c.d[0] - refCx, c.d[1] - refCy);
          return rp > 1.5 && rp + c.d[2] < refOuterR * 0.995;
        });
        const clusters = [];
        for (const c of localCands) {
          const rp = Math.hypot(c.d[0] - refCx, c.d[1] - refCy);
          const hit = clusters.find(cl => Math.abs(rp - cl.rp) <= Math.max(0.65, cl.rp * 0.025));
          if (hit) {
            hit.items.push(c);
            hit.rp = hit.items.reduce((s, m) => s + Math.hypot(m.d[0] - refCx, m.d[1] - refCy), 0) / hit.items.length;
          } else {
            clusters.push({ rp, items: [c] });
          }
        }
        const valid = clusters.filter(cl => cl.items.length >= 2).sort((a, b) => b.items.length - a.items.length);
        if (valid.length) {
          return {
            holes: sortHolesCcw2D(valid[0].items, refCx, refCy),
            pickedHoles: [],
            center: [refCx, refCy],
            resolvedFromPartContour: true
          };
        }
      }
      return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
    }

    function flangeHoles(anchorHandles = null) {
      return resolveLocalPartHoleGroup2D(anchorHandles).holes;
    }

    function holeSeatLabel2D(p, cx = 0, cy = 0, idx = 0) {
      const dx = p.d[0] - cx, dy = p.d[1] - cy;
      if (Math.hypot(dx, dy) < 1.0) return `孔#${idx + 1}`;
      const deg = ((Math.atan2(dy, dx) * 180) / Math.PI + 360) % 360;
      if (deg < 22.5 || deg >= 337.5) return "右孔";
      if (deg >= 67.5 && deg < 112.5) return "上孔";
      if (deg >= 157.5 && deg < 202.5) return "左孔";
      if (deg >= 247.5 && deg < 292.5) return "下孔";
      return `${Math.round(deg)}°孔`;
    }

    function dismissHoleScope() {
      holeScope = null;
      document.getElementById("holeScope").style.display = "none";
    }

    function syncScopeSelection() {
      highlightedHandleSet = new Set(holeScope.selected);
      const apply = document.getElementById("scopeApply");
      apply.disabled = !holeScope.selected.size;
      apply.textContent = "应用到 " + holeScope.selected.size + " 个孔";
      for (const input of document.querySelectorAll("#scopeChoices input")) {
        input.checked = holeScope.selected.has(input.value);
      }
      draw2DScene();
    }

    async function previewFlangeScope(text) {
      const rawAnchorHandles = activeMarquee2D?.handles || [];
      if (!rawAnchorHandles.length) return false;
      const localGroup = resolveLocalPartHoleGroup2D(rawAnchorHandles);
      let holes = localGroup.holes;
      const picked = localGroup.pickedHoles;
      const contourAsksHoles = (
        localGroup.resolvedFromPartContour &&
        holes.length >= 2 &&
        /(?:安装孔|螺栓孔|法兰孔|这(?:一)?组孔|同组孔|孔组|孔)/i.test(text) &&
        !/外径|外圆|内径|中心孔|轴孔|内孔/i.test(text)
      );
      if (!picked.length && !contourAsksHoles) return false;
      const diamMatch = /(?:(?:改到|改为|改成|扩大到|扩到|缩到|设为|调整为)\s*[ØΦφ⌀]?\s*(\d+(?:\.\d+)?)|[ØΦφ⌀]\s*(\d+(?:\.\d+)?))\s*(?:mm|毫米)?/i.exec(text);
      if (!diamMatch || /[?？]|能否|是否|多少/.test(text)) {
        if (/(?:改|扩|缩|调|设).*(?:孔径|直径|[ØΦφ⌀]|\d)/.test(text) && !/[?？]|能否|是否|多少/.test(text)) {
          setAlert("请写明孔径和范围，例如“这组孔改到 Ø18”或“这个孔改为 Ø16”，再核对预览。");
          return true;
        }
        return false;
      }
      const diameter = Number(diamMatch[1] || diamMatch[2]);
      if (!(diameter > 0 && diameter < 160)) {
        setAlert("孔径数值超出当前零件合理范围，请核对后再试。", "warn");
        return true;
      }
      const explicitSingle = /(?:这个孔|这一个孔|此孔|该孔|单孔|只改这一个|仅改这一个)/i.test(text) && !/(?:以后|今后|默认)/.test(text.split(/[，,。；;]/)[0] || "");
      const explicitGroup = /(?:(?:这(?:一)?|该|本)\s*(?:组|圈)(?:安装孔|螺栓孔|法兰孔|孔)?|这\s*(?:\d+|两|三|四|六|八|几)\s*个|全部|所有|整组|同组|(?:安装孔|螺栓孔|这些孔).*(?:都|全部|一起)|这次.*(?:整组|同组|都)改)/i.test(text);
      const repeatedPin = activeMarquee2D.exactHandles && savedRegionPins2D[editingPinIndex2D]?.text === text;
      let partCx = localGroup.center[0];
      let partCy = localGroup.center[1];
      let initialHandles = ((explicitGroup || contourAsksHoles) && !repeatedPin)
        ? holes.map(p => p.h)
        : (explicitSingle ? (picked.length ? picked.map(p => p.h) : holes.slice(0, 1).map(p => p.h)) : ((/(?:安装孔|螺栓孔)/.test(text) && picked.length === 1 && !repeatedPin) ? holes.map(p => p.h) : picked.map(p => p.h)));

      // Share backend hole-group attribution & learned scope so canvas candidate list and backend stay 100% aligned
      const dxfPath = cadScene?.dxf_path || revState.dxfPath || null;
      const taskId = (!dxfPath && lastTaskData?.task_id) ? lastTaskData.task_id : null;
      if ((dxfPath || taskId) && !repeatedPin) {
        try {
          const pr = await fetch("/api/v1/tasks/propose-scope", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              dxf_path: dxfPath,
              task_id: taskId,
              picked_handles: picked.length ? picked.map(p => p.h) : rawAnchorHandles,
              prompt_text: text
            })
          });
          if (pr.ok) {
            const prop = await pr.json();
            const byH = new Map(
              (cadScene?.primitives || [])
                .filter(p => p.k === "circle")
                .map(p => [String(p.h).toUpperCase(), p])
            );
            const backendGroup = (Array.isArray(prop.candidate_group_handles) && prop.candidate_group_handles.length)
              ? prop.candidate_group_handles
              : (Array.isArray(prop.peer_bolt_handles) ? prop.peer_bolt_handles : []);
            const mappedGroup = backendGroup.map(h => byH.get(String(h).toUpperCase())).filter(Boolean);
            if (mappedGroup.length) {
              holes = mappedGroup;
            }
            if (Array.isArray(prop.part_instance?.center_mm) && prop.part_instance.center_mm.length === 2) {
              partCx = Number(prop.part_instance.center_mm[0]);
              partCy = Number(prop.part_instance.center_mm[1]);
            }
            if (Array.isArray(prop.proposed_handles) && prop.proposed_handles.length) {
              const propSet = new Set(prop.proposed_handles.map(h => String(h).toUpperCase()));
              const matchedInitial = holes.filter(p => propSet.has(String(p.h).toUpperCase())).map(p => p.h);
              initialHandles = matchedInitial.length
                ? matchedInitial
                : prop.proposed_handles.map(h => byH.get(String(h).toUpperCase())?.h || h);
            }
          }
        } catch (_) {}
      }

      if (!holes.length) return false;
      const anchor = {...activeMarquee2D};
      const pinIndex = editingPinIndex2D;
      closePromptPill2D();
      if (procOverlayActive()) procShowAll();
      const avgCx = Number.isFinite(partCx) ? partCx : (holes.reduce((s, p) => s + p.d[0], 0) / holes.length);
      const avgCy = Number.isFinite(partCy) ? partCy : (holes.reduce((s, p) => s + p.d[1], 0) / holes.length);
      holeScope = {
        scene: cadScene,
        holes,
        diameter,
        pickedHandles: picked.length ? picked.map(p => p.h) : [...rawAnchorHandles],
        proposedHandles: [...initialHandles],
        selected: new Set(initialHandles),
        anchor,
        pinIndex,
        text
      };
      document.getElementById("scopeHeading").textContent = "预览孔径 Ø" + diameter + " mm";
      const choices = document.getElementById("scopeChoices");
      choices.replaceChildren();
      holes.forEach((p, idx) => {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = p.h;
        input.onchange = () => {
          if (input.checked) holeScope.selected.add(p.h);
          else holeScope.selected.delete(p.h);
          syncScopeSelection();
        };
        label.append(input, holeSeatLabel2D(p, avgCx, avgCy, idx));
        choices.append(label);
      });
      document.getElementById("holeScope").style.display = "block";
      syncScopeSelection();
      return true;
    }

    document.getElementById("scopeCancel").onclick = () => {
      dismissHoleScope(); highlightedHandleSet = null; draw2DScene();
    };
    document.getElementById("scopeApply").onclick = () => {
      const review = holeScope;
      if (!review || !review.selected.size || review.scene !== cadScene) return;
      dismissHoleScope();
      const handles = Array.from(review.selected);
      activeMarquee2D = {
        ...review.anchor,
        handles,
        pickedHandles: review.pickedHandles,
        proposedHandles: review.proposedHandles,
        exactHandles: true
      };
      editingPinIndex2D = review.pinIndex;
      document.getElementById("pillInput2D").value = review.text;
      submitPromptPill2D(review.diameter);
    };


    async function submitPromptPill2D(approvedDiameter = null) {
      if (!activeMarquee2D) return;
      const inp = document.getElementById("pillInput2D");
      const txt = inp.value.trim() || "问题一";
      if (approvedDiameter === null && await previewFlangeScope(txt)) return;
      const sourceScene = cadScene;
      const boxMm = [
        +activeMarquee2D.wx0.toFixed(2),
        +activeMarquee2D.wy0.toFixed(2),
        +activeMarquee2D.wx1.toFixed(2),
        +activeMarquee2D.wy1.toFixed(2)
      ];
      const handles = activeMarquee2D.handles;
      const marqueeSnap = { ...activeMarquee2D };
      const targetPinIdx = editingPinIndex2D;
      closePromptPill2D();

      function upsertPinRecord(appliedFlag) {
        const refreshed = marqueeSnap.exactHandles ? handles : hitTestMarquee2D(marqueeSnap.wx0, marqueeSnap.wy0, marqueeSnap.wx1, marqueeSnap.wy1);
        if (targetPinIdx !== null && targetPinIdx >= 0 && targetPinIdx < savedRegionPins2D.length) {
          savedRegionPins2D[targetPinIdx].exactHandles = marqueeSnap.exactHandles;
          savedRegionPins2D[targetPinIdx].text = txt;
          savedRegionPins2D[targetPinIdx].handles = refreshed.length ? refreshed : handles;
          savedRegionPins2D[targetPinIdx].applied = !!appliedFlag;
          renderPinChipsBar2D();
          return savedRegionPins2D[targetPinIdx].idx;
        }
        const pinNo = savedRegionPins2D.length + 1;
        savedRegionPins2D.push({
          idx: pinNo, exactHandles: marqueeSnap.exactHandles,
          wx0: marqueeSnap.wx0, wy0: marqueeSnap.wy0, wx1: marqueeSnap.wx1, wy1: marqueeSnap.wy1,
          text: txt, handles: refreshed.length ? refreshed : handles, applied: !!appliedFlag
        });
        renderPinChipsBar2D();
        return pinNo;
      }

      // Determine current 2D DXF source (supports continuous multi-step marquee edits!)
      let dxfPath = sourceScene?.dxf_path || revState.dxfPath || null;
      let taskId = null;
      let artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) {
          taskId = lastTaskData.task_id;
          artName = dxfArt.name;
        }
      }

      if (dxfPath || taskId) {
        setAlert(`正在解析并执行框选指令：「${txt}」...`);
        try {
          const r = await fetch("/api/v1/tasks/revise-nl", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              dxf_path: dxfPath,
              task_id: dxfPath ? null : taskId,
              artifact_name: artName,
              prompt_text: txt,
              approved_diameter: approvedDiameter,
              picked_handles: marqueeSnap.pickedHandles || handles,
              proposed_handles: marqueeSnap.proposedHandles || null,
              confirmed_handles: marqueeSnap.exactHandles ? handles : null,
              expected_sha256: sourceScene?.sha256,
              region_box: boxMm,
              candidate_handles: handles
            })
          });
          const res = await r.json();
          if (!r.ok) {
            setAlert(res.error || res.detail || JSON.stringify(res), "warn");
            return;
          }

          if (sourceScene !== cadScene) return;
          if (res.mode === "revision" && res.scene) {
            applyNlRevisionResultToStudio2D(res, {
              defaultActionLabel: res.action || "改图",
              upsertPinFn: upsertPinRecord,
              expectedSourceScene: sourceScene
            });
            return;
          }

          if (res.mode === "block_scope_confirmation" && res.block_reference_info) {
            const bInfo = res.block_reference_info;
            const selectedInsHandles = Array.isArray(bInfo.selected_insert_handles) && bInfo.selected_insert_handles.length
              ? bInfo.selected_insert_handles
              : (bInfo.insert_handle ? [bInfo.insert_handle] : handles);
            const coCircles = Array.isArray(bInfo.co_selected_circle_handles) ? bInfo.co_selected_circle_handles : [];
            const fullTargetHandles = [...selectedInsHandles, ...coCircles];
            highlightedHandleSet = new Set(bInfo.all_instance_handles || fullTargetHandles);
            draw2DScene();
            const box = document.getElementById("alertBox");
            box.style.display = "block";
            box.className = "alert";
            box.innerHTML = `
              <div>⚠️ ${res.summary_zh}</div>
              <div class="row" style="gap:8px;margin-top:6px;">
                <button class="primary" style="font-size:11.5px;padding:4px 10px;" id="btnBlkSingle2D">✂️ 仅拆解已选的 ${selectedInsHandles.length} 处修改</button>
                <button class="secondary" style="font-size:11.5px;padding:4px 10px;" id="btnBlkAll2D">🔄 修改块定义同步更新全部 ${bInfo.total_instances} 处</button>
              </div>
            `;
            const _repostBlk = async (modeChoice) => {
              if (sourceScene !== cadScene) {
                setAlert("⚠️ 当前画布已切换至其他图纸，已取消旧图纸的块改图操作。", "warn");
                return;
              }
              const r2 = await fetch("/api/v1/tasks/revise-nl", {
                method: "POST",
                headers: authHeaders(),
                body: JSON.stringify({
                  dxf_path: dxfPath,
                  task_id: dxfPath ? null : taskId,
                  artifact_name: artName,
                  prompt_text: txt,
                  approved_diameter: approvedDiameter,
                  block_edit_mode: modeChoice,
                  picked_handles: marqueeSnap.pickedHandles || fullTargetHandles,
                  confirmed_handles: fullTargetHandles,
                  expected_sha256: sourceScene?.sha256,
                  region_box: boxMm,
                  candidate_handles: fullTargetHandles
                })
              });
              const res2 = await r2.json();
              if (sourceScene !== cadScene) return;
              if (r2.ok && res2.scene) {
                applyNlRevisionResultToStudio2D(res2, {
                  defaultActionLabel: res2.action || "块改图",
                  upsertPinFn: upsertPinRecord,
                  expectedSourceScene: sourceScene
                });
              } else {
                setAlert(res2.error || res2.detail || JSON.stringify(res2), "warn");
              }
            };
            document.getElementById("btnBlkSingle2D").onclick = () => _repostBlk("single_instance");
            document.getElementById("btnBlkAll2D").onclick = () => _repostBlk("block_definition");
            return;
          }

          // Question / inspection pin mode (supports secondary editing!)
          const pinNo = upsertPinRecord(false);
          highlightedHandleSet = new Set(handles);
          draw2DScene();
          setAlert(`💬 [批注 #${pinNo}] ${res.summary_zh || `命中 ${handles.length} 个图元`}（点击角标 #${pinNo} 可二次修改为改图指令或删除）`, "ok");
          return;
        } catch (err) {
          setAlert(String(err), "error");
          return;
        }
      }

      const pinNo = upsertPinRecord(false);
      highlightedHandleSet = new Set(handles);
      draw2DScene();
      setAlert(`已保存框选批注 #${pinNo}（点击角标 #${pinNo} 可随时二次修改或删除）`, "ok");
    }

    document.getElementById("btnQuickDiff2D").onclick = async () => {
      const vpDiff = document.getElementById("vpDiff");
      if (vpDiff.style.display === "block") {
        vpDiff.style.display = "none";
        document.getElementById("vp2d").style.display = "block";
        syncActiveVersionExports2D();
        draw2DScene();
        return;
      }
      const active = getActiveVersionBinding2D();
      if (!active.diffPair) {
        syncActiveVersionExports2D();
        return;
      }
      setAlert("正在渲染改图前后像素级对比图...");
      const dr = await fetch("/api/v1/tasks/diff", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ before_dxf_path: active.diffPair.before, after_dxf_path: active.diffPair.after })
      });
      if (dr.ok) {
        setAlert("✅ 分屏对比已打开（再次点击右上角“🔍 改图前后对比”可切回交互蓝图画布）", "ok");
        await showBeforeAfterDiff(await dr.json(), active.node);
      }
    };

    document.getElementById("pillSubmit2D").onclick = () => submitPromptPill2D();
    document.getElementById("pillCancel2D").onclick = closePromptPill2D;
    document.getElementById("pillDelete2D").onclick = deleteEditingPin2D;
    document.getElementById("pillInput2D").addEventListener("keydown", e => {
      if (e.key === "Enter") submitPromptPill2D();
      else if (e.key === "Escape") closePromptPill2D();
    });

    function renderLayerPanel() {
      const panel = document.getElementById("layerPanel");
      if (!cadScene) { panel.innerHTML = "<span style='color:var(--muted)'>暂无图层</span>"; return; }
      panel.innerHTML = `<div style="font-weight:700;margin-bottom:5px;color:var(--accent);">图层显隐控制</div>`;
      cadScene.layers.forEach(l => {
        const row = document.createElement("label");
        row.className = "lyr-item";
        const checked = !hiddenLayers.has(l.name) ? "checked" : "";
        const dotColor = darkCadTheme ? l.hex_dark : l.hex_light;
        row.innerHTML = `<input type="checkbox" ${checked} /> <span class="color-dot" style="background:${dotColor}"></span> <span>${l.name} (${l.count})</span>`;
        row.querySelector("input").onchange = e => {
          if (e.target.checked) hiddenLayers.delete(l.name); else hiddenLayers.add(l.name);
          draw2DScene();
        };
        panel.appendChild(row);
      });
    }

    // 2D Canvas Wheel Zoom, Marquee Box Selection & Drag Pan
    /* DIMENSION_DRAG_JS */
    const cv2d = document.getElementById("canvas2d");
    installDimensionDrag(cv2d, () => Boolean(measure2D.mode));
    window.addEventListener("keydown", e => { if (e.code === "Space") spaceHeld2D = true; });
    window.addEventListener("keyup", e => { if (e.code === "Space") spaceHeld2D = false; });

    const measureCamera2D = () => ({panX:camPanX, panY:camPanY, scale:camScale});
    function syncMeasureUI2D() {
      const mode = measure2D.mode;
      const overlay = document.getElementById("measureOverlay2D");
      const readout = document.getElementById("measureReadout2D");
      overlay.style.display = mode ? "block" : "none";
      readout.style.display = mode ? "" : "none";
      document.getElementById("coordReadout").style.display = mode ? "none" : "";
      for (const [id, name] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
        const button = document.getElementById(id);
        button.classList.toggle("active", name === mode);
        button.setAttribute("aria-pressed", String(name === mode));
      }
      document.getElementById("btnMarquee2D").classList.toggle("active", !mode && marqueeMode2D);
      cv2d.style.cursor = mode ? "crosshair" : "";
      if (mode) paintMeasure2D();
    }
    function paintMeasure2D() {
      document.getElementById("measureReadout2D").textContent = measure2D.readout();
      measure2D.paint(document.getElementById("measureOverlay2D"), measureCamera2D());
    }
    function setMeasureMode2D(mode) {
      if (mode && (!cadScene || !cv2d.clientWidth)) return;
      measure2D.start(mode, mode ? cadScene : null);
      syncMeasureUI2D();
    }
    for (const [id, mode] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
      document.getElementById(id).onclick = () => setMeasureMode2D(measure2D.mode === mode ? null : mode);
    }
    window.addEventListener("keydown", e => {
      if (e.key === "Escape" && measure2D.mode) setMeasureMode2D(null);
    });

    cv2d.addEventListener("wheel", e => {
      e.preventDefault();
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const wx = (mx - camPanX) / camScale;
      const wy = (camPanY - my) / camScale;
      const factor = e.deltaY < 0 ? 1.16 : 1 / 1.16;
      camScale = Math.max(0.05, Math.min(80.0, camScale * factor));
      camPanX = mx - wx * camScale;
      camPanY = my + wy * camScale;
      draw2DScene();
    }, { passive: false });

    cv2d.addEventListener("mousedown", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      if (measure2D.mode && e.button === 0 && !spaceHeld2D) {
        measure2D.pick(mx, my, measureCamera2D());
        paintMeasure2D();
        return;
      }
      if (holeScope && e.button === 0 && !spaceHeld2D) {
        const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
        const hit = holeScope.holes.find(p => Math.hypot(wx-p.d[0], wy-p.d[1]) <= Math.max(p.d[2], holeScope.diameter/2) + 4/camScale);
        if (hit) {
          if (holeScope.selected.has(hit.h)) holeScope.selected.delete(hit.h);
          else holeScope.selected.add(hit.h);
          syncScopeSelection();
        }
        return;
      }
      if (e.button === 0 && !spaceHeld2D) {
        const hitPin = findClickedPinIndex2D(mx, my);
        if (hitPin >= 0) {
          reopenSavedPin2D(hitPin);
          return;
        }
      }
      if (procTimer && procOverlayActive() && e.button === 0 && !spaceHeld2D) procStopTimer();
      const wantMarquee = (marqueeMode2D || e.shiftKey) && !spaceHeld2D && e.button === 0 && cadScene;
      if (!wantMarquee) {
        isPanning2D = true;
        panStartX = e.clientX - camPanX;
        panStartY = e.clientY - camPanY;
        return;
      }
      editingPinIndex2D = null;
      isSelectingBox2D = true;
      document.getElementById("promptPill2D").style.display = "none";
      selStartScreen2D = [mx, my];
      const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
      activeMarquee2D = { wx0: wx, wy0: wy, wx1: wx, wy1: wy, handles: [] };
      draw2DScene();
    });

    window.addEventListener("mouseup", (ev) => {
      isPanning2D = false;
      drag3D = false;
      if (isSelectingBox2D) {
        isSelectingBox2D = false;
        if (activeMarquee2D) {
          const sx0 = camPanX + activeMarquee2D.wx0 * camScale, sy1 = camPanY - activeMarquee2D.wy0 * camScale;
          const sx1 = camPanX + activeMarquee2D.wx1 * camScale, sy0 = camPanY - activeMarquee2D.wy1 * camScale;
          if (Math.abs(sx1 - sx0) < 9 && Math.abs(sy1 - sy0) < 9) {
            // Single-click entity point-selection mode!
            const rect = cv2d.getBoundingClientRect();
            const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
            const hitLeg = findClickedLegacyPin2D(mx, my);
            if (hitLeg >= 0) {
              const iss = legacyAuditIssues2D[hitLeg];
              highlightedHandleSet = new Set(iss.handles || []);
              closePromptPill2D();
              setAlert(`🩺 [${iss.issue_id} · ${iss.code}] ${iss.message_zh}\n💡 建议：${iss.suggestion_zh || "请核查高亮图元"}`, iss.severity === "error" ? "error" : "warn");
              draw2DScene();
              return;
            }
            const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
            const clickedHandle = hitTestPoint2D(wx, wy, 7.5 / camScale);
            if (clickedHandle) {
              const prevHandles = (ev.ctrlKey || ev.altKey || ev.metaKey) && highlightedHandleSet ? Array.from(highlightedHandleSet) : [];
              const nextSet = new Set(prevHandles);
              if (nextSet.has(clickedHandle) && prevHandles.length > 1) nextSet.delete(clickedHandle);
              else nextSet.add(clickedHandle);
              const picked = Array.from(nextSet);
              const hb = computeHandlesBounds2D(picked) || { wx0: wx - 5, wy0: wy - 5, wx1: wx + 5, wy1: wy + 5 };
              activeMarquee2D = { ...hb, handles: picked };
              highlightedHandleSet = new Set(picked);
              syncCanvasSelectionToReviseSidebar2D(picked);
              draw2DScene();
              openPromptPill2D();
              const meta = cadScene.entities_meta?.[clickedHandle];
              if (meta) {
                document.getElementById("pillInput2D").placeholder = `已点选 #${picked.join(",#")} (${meta.desc})：如 改成Ø18 / 倒角C5 / 倒圆角R6`;
              }
            } else {
              highlightedHandleSet = null;
              syncCanvasSelectionToReviseSidebar2D([]);
              closePromptPill2D();
            }
          } else {
            activeMarquee2D.handles = hitTestMarquee2D(activeMarquee2D.wx0, activeMarquee2D.wy0, activeMarquee2D.wx1, activeMarquee2D.wy1);
            highlightedHandleSet = new Set(activeMarquee2D.handles);
            syncCanvasSelectionToReviseSidebar2D(activeMarquee2D.handles);
            draw2DScene();
            openPromptPill2D();
            if (!activeMarquee2D.handles.length) {
              document.getElementById("pillInput2D").placeholder = "框内无完整图元（请拉大虚线框完整包住目标，或单击点选单根长线）";
            }
          }
        }
      }
    });

    cv2d.addEventListener("mousemove", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
      if (measure2D.mode && !isPanning2D) {
        measure2D.hover = measure2D.nearest(mx, my, measureCamera2D());
        paintMeasure2D();
        return;
      }
      const hoverPin = !isPanning2D && !isSelectingBox2D ? findClickedPinIndex2D(mx, my) : -1;
      const hoverLeg = (!isPanning2D && !isSelectingBox2D && hoverPin < 0) ? findClickedLegacyPin2D(mx, my) : -1;
      const nextHoverH = (!isPanning2D && !isSelectingBox2D && hoverPin < 0 && hoverLeg < 0)
        ? hitTestPoint2D(wx, wy, 7.0 / camScale)
        : null;
      if (nextHoverH !== hoverHandle2D) {
        hoverHandle2D = nextHoverH;
        if (!isPanning2D && !isSelectingBox2D) draw2DScene();
      }
      cv2d.style.cursor = (hoverPin >= 0 || hoverLeg >= 0 || hoverHandle2D) ? "pointer" : "";
      if (hoverPin >= 0) {
        document.getElementById("coordReadout").textContent = `点击批注角标 #${savedRegionPins2D[hoverPin].idx} 可二次修改指令或删除批注`;
      } else if (hoverLeg >= 0) {
        const iss = legacyAuditIssues2D[hoverLeg];
        document.getElementById("coordReadout").textContent = `⚠️ [${iss.code}] ${iss.message_zh}`;
      } else if (hoverHandle2D && cadScene?.entities_meta?.[hoverHandle2D]) {
        const meta = cadScene.entities_meta[hoverHandle2D];
        document.getElementById("coordReadout").textContent = `🎯 命中 #${hoverHandle2D} · ${meta.desc} [${meta.l}]  |  单击点选该图元（按住 Ctrl 可多选相邻边执行倒角/圆角）`;
      } else {
        document.getElementById("coordReadout").textContent = `光标坐标 X: ${wx.toFixed(2)}, Y: ${wy.toFixed(2)} ${StudioMeasurement.unit(cadScene?.units)}  |  左键框选仅识别框内完整图元 · 单击精准点选 · Space+拖拽平移`;
      }
      if (isPanning2D) {
        camPanX = e.clientX - panStartX;
        camPanY = e.clientY - panStartY;
        draw2DScene();
        return;
      }
      if (isSelectingBox2D && selStartScreen2D) {
        const wStartX = (selStartScreen2D[0] - camPanX) / camScale;
        const wStartY = (camPanY - selStartScreen2D[1]) / camScale;
        const bx0 = Math.min(wStartX, wx), by0 = Math.min(wStartY, wy);
        const bx1 = Math.max(wStartX, wx), by1 = Math.max(wStartY, wy);
        const liveHits = hitTestMarquee2D(bx0, by0, bx1, by1);
        activeMarquee2D = {
          wx0: bx0,
          wy0: by0,
          wx1: bx1,
          wy1: by1,
          handles: liveHits
        };
        highlightedHandleSet = new Set(liveHits);
        document.getElementById("coordReadout").textContent = `🟦 框选预览：已完整框住 ${liveHits.length} 个图元（框外大面积填充与穿透长线自动排除）`;
        draw2DScene();
      }
    });
    cv2d.addEventListener("mouseleave", () => {
      if (!measure2D.mode) return;
      measure2D.hover = null;
      paintMeasure2D();
    });
    cv2d.addEventListener("dblclick", () => { if (!measure2D.mode) fit2DCamera(); });
    const clearCanvasBtnEl = document.getElementById("btnClearCanvas2D");
    if (clearCanvasBtnEl) {
      clearCanvasBtnEl.addEventListener("mousedown", ev => ev.stopPropagation());
      clearCanvasBtnEl.addEventListener("mouseup", ev => ev.stopPropagation());
      clearCanvasBtnEl.onclick = clearCurrentDrawingStudio;
    }

    document.getElementById("btnMarquee2D").onclick = e => {
      if (measure2D.mode) {
        setMeasureMode2D(null);
        marqueeMode2D = true;
      } else {
        marqueeMode2D = !marqueeMode2D;
      }
      e.target.classList.toggle("active", marqueeMode2D);
      cv2d.classList.toggle("marquee-mode", marqueeMode2D);
    };
    document.getElementById("btnFit2D").onclick = fit2DCamera;
    document.getElementById("btnTheme2D").onclick = e => {
      darkCadTheme = !darkCadTheme;
      e.target.textContent = darkCadTheme ? "🌙 黑底彩线" : "☀️ 白纸蓝图";
      renderLayerPanel();
      draw2DScene();
    };
    document.getElementById("btnGrid2D").onclick = e => {
      showCadGrid = !showCadGrid;
      e.target.classList.toggle("active", showCadGrid);
      draw2DScene();
    };
    document.getElementById("btnToggleLayers").onclick = () => {
      const p = document.getElementById("layerPanel");
      p.style.display = p.style.display === "none" ? "block" : "none";
      renderLayerPanel();
    };
    document.getElementById("btnUndo2D").onclick = () => {
      if (versionCursor2D > 0) {
        const undoneNode = versionStack2D[versionCursor2D];
        if (undoneNode && (undoneNode.feedbackId || undoneNode.taskId)) {
          fetch("/api/v1/selection-feedback", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              action: "mark_undone",
              feedback_id: undoneNode.feedbackId || null,
              task_id: undoneNode.taskId || null
            })
          }).catch(() => {});
        }
        applyVersionNode2D(versionCursor2D - 1);
      }
    };
    document.getElementById("btnRedo2D").onclick = () => {
      if (versionCursor2D < versionStack2D.length - 1) applyVersionNode2D(versionCursor2D + 1);
    };
    document.getElementById("btnVectorDiff2D").onclick = () => {
      if (!currentVectorDiff2D) return;
      vectorDiffActive2D = !vectorDiffActive2D;
      syncVersionButtons2D();
      draw2DScene();
    };
    document.getElementById("btnLegacyAudit2D").onclick = async () => {
      let dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      let taskId = null, artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) { taskId = lastTaskData.task_id; artName = dxfArt.name; }
      }
      if (!dxfPath && !taskId) { setAlert("请先生成或上传一份 2D DXF 图纸再执行存量体检", "warn"); return; }
      setAlert("正在执行独立存量图纸健康度与防篡改体检...");
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, task_id: dxfPath ? null : taskId, artifact_name: artName })
      });
      const rep = await r.json();
      if (!r.ok) { setAlert(rep.error || rep.detail || JSON.stringify(rep), "error"); return; }
      legacyAuditIssues2D = rep.issues || [];
      const cleanable = (rep.summary?.degenerate_count || 0) + (rep.summary?.duplicate_count || 0) + (rep.summary?.topology_gap_count || 0);
      document.getElementById("btnLegacyClean2D").style.display = cleanable > 0 ? "inline-block" : "none";
      draw2DScene();
      if (!legacyAuditIssues2D.length) {
        setAlert(`✅ 存量体检通过：健康分 ${rep.health_score}/100 (${rep.grade}级)，未发现篡改尺寸、断口微缝或重线！`, "ok");
      } else {
        const topLines = legacyAuditIssues2D.slice(0, 4).map(x => `• [${x.code}] ${x.message_zh}`).join("\n");
        setAlert(`🩺 存量体检报告：健康分 ${rep.health_score}/100 (${rep.grade}级) · 检出错误 ${rep.summary.errors} 项 / 警告 ${rep.summary.warnings} 项（已在画布标出 !1..!${legacyAuditIssues2D.length} 定位角标）：\n${topLines}`, rep.summary.errors > 0 ? "error" : "warn");
      }
    };
    document.getElementById("btnLegacyClean2D").onclick = async () => {
      let dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      if (!dxfPath) return;
      setAlert("正在自动清理退化图元、重叠图元并吸附闭合轮廓微缝...");
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, auto_clean: true })
      });
      const res = await r.json();
      if (!r.ok) { setAlert(res.error || res.detail || JSON.stringify(res), "error"); return; }
      if (res.scene) {
        cadScene = res.scene;
        revState.dxfPath = res.output_path;
        revState.sha256 = res.after_sha256;
        legacyAuditIssues2D = res.after_audit?.issues || [];
        document.getElementById("btnLegacyClean2D").style.display = "none";
        pushVersionNode2D(res.output_path, res.scene, res.vector_diff || null, "清洗");
        renderLayerPanel();
        draw2DScene();
        setAlert(`🧹 自动清洗完成：健康分 ${res.before_health_score} → ${res.after_health_score} (${res.after_grade}级) · 移除退化 ${res.removed_degenerate_handles.length} 项 / 重线 ${res.removed_duplicate_handles.length} 项 / 闭合微缝 ${res.snapped_gap_handles.length} 处！`, "ok");
      }
    };

    function renderAcceptancePanel2D(acc) {
      currentAcceptance2D = acc;
      const panel = document.getElementById("acceptancePanel2D");
      const body = document.getElementById("acceptanceBody2D");
      const btnCap = document.getElementById("btnCaptureAcceptanceReg");
      if (!acc || !body) return;
      document.getElementById("selAcceptanceTier").value = acc.tier || "light";
      btnCap.style.display = acc.status === "failed" ? "inline-block" : "none";

      const stMap = {
        passed: ["✅ 通过 (passed)", "#34d399"],
        failed: ["❌ 失败 (failed)", "#f87171"],
        pending_confirmation: ["⏳ 待确认 (pending_confirmation)", "#fbbf24"]
      };
      const [stLabel, stCol] = stMap[acc.status] || [acc.status, "#cbd5e1"];
      const sm = acc.summary || {};
      const rowsHtml = (acc.checks || []).map(chk => {
        const [cLbl, cCol] = stMap[chk.status] || [chk.status, "#cbd5e1"];
        const missHtml = (chk.missing_evidence || []).length
          ? `<div style="margin-top:3px;font-size:11px;color:#fbbf24;">缺少证据: ${chk.missing_evidence.map(m => `<code>${m}</code>`).join(" · ")}</div>`
          : "";
        return `
          <div style="border-top:1px solid #1e293b;padding:7px 0;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <strong>${chk.title_zh} <span style="font-weight:400;color:var(--muted);font-size:11px;">(${chk.id})</span></strong>
              <span style="color:${cCol};font-weight:700;font-size:11.5px;white-space:nowrap;">${cLbl}</span>
            </div>
            <div style="color:#94a3b8;font-size:11.5px;margin-top:2px;">${chk.summary_zh || ""}</div>
            ${missHtml}
          </div>
        `;
      }).join("");

      const dp = acc.dimension_provenance;
      let provLedgerHtml = "";
      if (dp) {
        const uChips = (dp.user_specified || []).map(p => `${p.label_zh} ${fmtProvVal2D(p)} <span style="opacity:.7;">[${p.source_file || 'input'}·${p.source_locator || ''}]</span>`).join(" · ") || "无";
        const dChips = (dp.derived || []).map(p => `${p.label_zh} ${fmtProvVal2D(p)}${p.formula ? ` (${p.formula})` : ""}`).join(" · ") || "无";
        const mChips = (dp.unconfirmed_mating || []).map(p => `<strong style="color:#fbbf24;">${p.label_zh} ${fmtProvVal2D(p)}</strong>`).join(" · ") || "<span style='color:#34d399;'>0 项（全部配合尺寸已确认）</span>";
        provLedgerHtml = `
          <div style="background:#08101f;border:1px solid #24385b;border-radius:7px;padding:8px 10px;margin-bottom:8px;font-size:11.5px;line-height:1.55;">
            <div style="font-weight:700;color:#38bdf8;margin-bottom:3px;">📏 尺寸来源三分类溯源账本（${dp.readiness === 'schematic_only' ? '当前：示意图' : '当前：配合图就绪'}）</div>
            <div><span style="color:#34d399;">● 用户指定：</span>${uChips}</div>
            <div><span style="color:#38bdf8;">● 公式推导：</span>${dChips}</div>
            <div><span style="color:#fbbf24;">● 待确认配合默认：</span>${mChips}</div>
          </div>
        `;
      }

      body.innerHTML = `
        <div style="background:#0b1220;border:1px solid var(--border);border-radius:7px;padding:8px 10px;margin-bottom:8px;">
          <div>综合结论：<strong style="color:${stCol};">${stLabel}</strong> · 档位：<code>${acc.tier}</code></div>
          <div style="font-size:11px;color:var(--muted);margin-top:2px;">
            图纸 SHA-256: <code>${(acc.target_dxf?.sha256 || "").slice(0, 16)}...</code> ·
            通过 ${sm.passed_count ?? 0} / 失败 ${sm.failed_count ?? 0} / 待确认 ${sm.pending_confirmation_count ?? 0}
          </div>
        </div>
        ${provLedgerHtml}
        ${rowsHtml}
      `;
    }

    async function runStudioUnifiedAcceptance(tierOverride = null) {
      let dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      let taskId = null, artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) { taskId = lastTaskData.task_id; artName = dxfArt.name; }
      }
      if (!dxfPath && !taskId) { setAlert("请先生成或上传一份 2D DXF 图纸再执行统一分级验收", "warn"); return; }
      const tier = tierOverride || document.getElementById("selAcceptanceTier").value || "light";
      const baselinePath = (versionStack2D.length > 1 && versionCursor2D > 0) ? versionStack2D[0].dxfPath : null;
      const r = await fetch("/api/v1/tasks/acceptance", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          dxf_path: dxfPath,
          task_id: dxfPath ? null : taskId,
          artifact_name: artName,
          tier,
          baseline_dxf_path: (baselinePath && baselinePath !== dxfPath) ? baselinePath : null
        })
      });
      const acc = await r.json();
      if (!r.ok) { setAlert(acc.error || acc.detail || JSON.stringify(acc), "error"); return; }
      renderAcceptancePanel2D(acc);
      document.getElementById("acceptancePanel2D").style.display = "block";
    }

    document.getElementById("btnUnifiedAcceptance2D").onclick = () => {
      const panel = document.getElementById("acceptancePanel2D");
      if (panel.style.display === "block") { panel.style.display = "none"; return; }
      if (currentAcceptance2D) {
        renderAcceptancePanel2D(currentAcceptance2D);
        panel.style.display = "block";
      } else {
        runStudioUnifiedAcceptance();
      }
    };
    document.getElementById("btnRunAcceptanceNow").onclick = () => runStudioUnifiedAcceptance();
    document.getElementById("selAcceptanceTier").onchange = e => runStudioUnifiedAcceptance(e.target.value);
    document.getElementById("btnCaptureAcceptanceReg").onclick = async () => {
      if (!currentAcceptance2D) return;
      const dxfPath = currentAcceptance2D.target_dxf?.path || revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) return;
      const r = await fetch("/api/v1/regressions", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          action: "capture_acceptance",
          dxf_path: dxfPath,
          acceptance_tier: currentAcceptance2D.tier || "light",
          title: "Studio 审图沉淀反例"
        })
      });
      const res = await r.json();
      if (r.ok || res.case_id) {
        setAlert(`📥 已沉淀为可自动复跑回归案例 [${res.case_id}]（目录: ${res.bundle_dir}）！`, "ok");
      } else {
        setAlert(res.error || JSON.stringify(res), "error");
      }
    };

    // ===================== Industrial Crease-Edge 3D Viewer =====================
    function parseOBJWithCreaseEdges(txt) {
      const rawV = [], faces = [];
      for (const line of txt.split("\n")) {
        const p = line.trim().split(/\s+/);
        if (p[0] === "v") rawV.push([+p[1], +p[2], +p[3]]);
        else if (p[0] === "f") faces.push(p.slice(1, 4).map(t => parseInt(t.split("/")[0], 10) - 1));
      }
      if (!rawV.length) return null;
      let minX=1e9,minY=1e9,minZ=1e9,maxX=-1e9,maxY=-1e9,maxZ=-1e9;
      for (const [x,y,z] of rawV) {
        if(x<minX)minX=x; if(y<minY)minY=y; if(z<minZ)minZ=z;
        if(x>maxX)maxX=x; if(y>maxY)maxY=y; if(z>maxZ)maxZ=z;
      }
      const cx=(minX+maxX)/2, cy=(minY+maxY)/2, cz=(minZ+maxZ)/2;
      const span = Math.max(maxX-minX, maxY-minY, maxZ-minZ, 1);
      const verts = rawV.map(([x,y,z]) => [(x-cx)/span, (y-cy)/span, (z-cz)/span]);

      // Compute face normals & extract sharp feature/crease edges (angle > 26 deg)
      const fNormals = [];
      const edgeAdj = new Map();
      faces.forEach(([a, b, c], fi) => {
        const va = verts[a], vb = verts[b], vc = verts[c];
        const ux = vb[0]-va[0], uy = vb[1]-va[1], uz = vb[2]-va[2];
        const vx = vc[0]-va[0], vy = vc[1]-va[1], vz = vc[2]-va[2];
        let nx = uy*vz - uz*vy, ny = uz*vx - ux*vz, nz = ux*vy - uy*vx;
        const nl = Math.hypot(nx, ny, nz) || 1;
        fNormals.push([nx/nl, ny/nl, nz/nl]);
        for (const [u, v] of [[a,b],[b,c],[c,a]]) {
          const key = u < v ? `${u}_${v}` : `${v}_${u}`;
          if (!edgeAdj.has(key)) edgeAdj.set(key, { u: Math.min(u,v), v: Math.max(u,v), faces: [] });
          edgeAdj.get(key).faces.push(fi);
        }
      });

      const creaseEdges = [];
      for (const item of edgeAdj.values()) {
        if (item.faces.length === 1) {
          creaseEdges.push([item.u, item.v]);
        } else if (item.faces.length >= 2) {
          const n1 = fNormals[item.faces[0]], n2 = fNormals[item.faces[1]];
          const dot = n1[0]*n2[0] + n1[1]*n2[1] + n1[2]*n2[2];
          if (dot < 0.898) creaseEdges.push([item.u, item.v]); // > ~26 deg sharp CAD edge!
        }
      }
      return { verts, faces, creaseEdges, minZNorm: (minZ - cz) / span };
    }

    function set3DView(rx, ry) { rotX = rx; rotY = ry; draw3D(); }
    function cycle3DMode() {
      renderMode3D = (renderMode3D + 1) % 3;
      document.getElementById("btnRenderMode3D").textContent = ["实体+棱线", "X-Ray 半透明", "工程线框"][renderMode3D];
      draw3D();
    }

    function rotPt3D([x, y, z]) {
      // Z-up CAD world -> rotate around Z by rotY, then tilt by rotX
      const cz = Math.cos(rotY), sz = Math.sin(rotY);
      const x1 = x * cz - y * sz;
      const y1 = x * sz + y * cz;
      const cx = Math.cos(rotX), sx = Math.sin(rotX);
      const y2 = y1 * cx - z * sx;
      const z2 = y1 * sx + z * cx;
      return [x1, z2, y2]; // screen X, screen Y (up), depth
    }

    function draw3D() {
      const cv = document.getElementById("viewer3d");
      if (!cv || cv.parentElement.style.display === "none") return;
      const ctx = cv.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = cv.width / dpr, H = cv.height / dpr;
      ctx.save();
      ctx.scale(dpr, dpr);

      const grad = ctx.createLinearGradient(0, 0, 0, H);
      grad.addColorStop(0, "#0b1324");
      grad.addColorStop(1, "#132038");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, W, H);

      if (!mesh3d) { ctx.restore(); return; }
      const cx = W / 2, cy = H / 2 + 10;
      const sc = Math.min(W, H) * 0.68 * zoom3d;

      // 1. Draw XY Reference Grid on floor z = minZNorm
      ctx.strokeStyle = "rgba(56,189,248,0.13)";
      ctx.lineWidth = 0.7;
      ctx.beginPath();
      const gz = mesh3d.minZNorm;
      for (let g = -0.6; g <= 0.601; g += 0.2) {
        const a1 = rotPt3D([g, -0.6, gz]), a2 = rotPt3D([g, 0.6, gz]);
        ctx.moveTo(cx + a1[0]*sc, cy - a1[1]*sc); ctx.lineTo(cx + a2[0]*sc, cy - a2[1]*sc);
        const b1 = rotPt3D([-0.6, g, gz]), b2 = rotPt3D([0.6, g, gz]);
        ctx.moveTo(cx + b1[0]*sc, cy - b1[1]*sc); ctx.lineTo(cx + b2[0]*sc, cy - b2[1]*sc);
      }
      ctx.stroke();

      // 2. Project vertices
      const proj = mesh3d.verts.map(v => {
        const [rx, ry, rz] = rotPt3D(v);
        return [cx + rx * sc, cy - ry * sc, rz, rx, ry];
      });

      // 3. Draw shaded triangles (if not wireframe)
      if (renderMode3D !== 2) {
        const tris = mesh3d.faces.map(([a, b, c]) => {
          const pa = proj[a], pb = proj[b], pc = proj[c];
          const ux = pb[3]-pa[3], uy = pb[4]-pa[4], uz = pb[2]-pa[2];
          const vx = pc[3]-pa[3], vy = pc[4]-pa[4], vz = pc[2]-pa[2];
          let nx = uy*vz - uz*vy, ny = uz*vx - ux*vz, nz = ux*vy - uy*vx;
          const nl = Math.hypot(nx, ny, nz) || 1;
          nx/=nl; ny/=nl; nz/=nl;
          const diff = Math.max(0, Math.abs(nx * 0.35 + ny * 0.52 + nz * 0.78));
          const spec = Math.pow(Math.max(0, Math.abs(nz)), 12) * 0.28;
          return { pa, pb, pc, depth: (pa[2]+pb[2]+pc[2])/3, lum: Math.min(1, 0.24 + diff * 0.65 + spec) };
        }).sort((m, n) => m.depth - n.depth);

        const alpha = renderMode3D === 1 ? 0.42 : 1.0;
        for (const t of tris) {
          const r = Math.round(52 + t.lum * 135);
          const g = Math.round(92 + t.lum * 142);
          const b = Math.round(135 + t.lum * 115);
          ctx.fillStyle = `rgba(${r},${g},${b},${alpha})`;
          ctx.beginPath();
          ctx.moveTo(t.pa[0], t.pa[1]);
          ctx.lineTo(t.pb[0], t.pb[1]);
          ctx.lineTo(t.pc[0], t.pc[1]);
          ctx.closePath();
          ctx.fill();
        }
      }

      // 4. Crisp CAD Feature / Crease Edges
      ctx.strokeStyle = renderMode3D === 0 ? "#09101d" : "#38bdf8";
      ctx.lineWidth = renderMode3D === 0 ? 1.15 : 0.85;
      ctx.beginPath();
      for (const [u, v] of mesh3d.creaseEdges) {
        ctx.moveTo(proj[u][0], proj[u][1]);
        ctx.lineTo(proj[v][0], proj[v][1]);
      }
      ctx.stroke();

      // 5. RGB XYZ Axis Triad in bottom-left
      const ox = 42, oy = H - 38, alen = 26;
      for (const [vec, col, lbl] of [[[1,0,0],"#ef4444","X"], [[0,1,0],"#22c55e","Y"], [[0,0,1],"#38bdf8","Z"]]) {
        const [ax, ay] = rotPt3D(vec);
        ctx.strokeStyle = col; ctx.fillStyle = col; ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(ox, oy); ctx.lineTo(ox + ax*alen, oy - ay*alen); ctx.stroke();
        ctx.font = "bold 11px Consolas";
        ctx.fillText(lbl, ox + ax*(alen+9) - 3, oy - ay*(alen+9) + 4);
      }
      ctx.restore();
    }

    const cv3d = document.getElementById("viewer3d");
    cv3d.addEventListener("mousedown", e => { drag3D = true; last3DX = e.clientX; last3DY = e.clientY; });
    cv3d.addEventListener("mousemove", e => {
      if (!drag3D) return;
      rotY += (e.clientX - last3DX) * 0.011;
      rotX = Math.max(-3.0, Math.min(0.4, rotX + (e.clientY - last3DY) * 0.011));
      last3DX = e.clientX; last3DY = e.clientY;
      draw3D();
    });
    cv3d.addEventListener("wheel", e => {
      e.preventDefault();
      zoom3d = Math.max(0.35, Math.min(3.5, zoom3d * (e.deltaY < 0 ? 1.12 : 0.89)));
      draw3D();
    }, { passive: false });

    // ===================== Display Generated Task Result =====================
    function appendRubricBadge(rubric, container) {
      if (!rubric || typeof rubric.total_score !== "number") return;
      const bRub = document.createElement("span");
      bRub.className = "badge " + (rubric.total_score >= 82 ? "ok" : "warn");
      bRub.style.cursor = "pointer";
      bRub.textContent = `🏆 图纸评分: ${rubric.total_score}/100 (${rubric.grade}级·${rubric.grade_label_zh || ""})`;
      bRub.title = "点击查看五维 100 分制工程审图明细";
      bRub.onclick = () => {
        const dims = (rubric.dimensions || []).map(x => `• ${x.title_zh}: ${x.score}/${x.max_score}`).join("\n");
        const recs = (rubric.recommendations || []).length ? `\n优化建议：${rubric.recommendations.join("；")}` : "\n结论：工程制图各项指标卓越！";
        setAlert(`🏆 Rubric 百分制审图报告：总分 ${rubric.total_score}/100 (${rubric.grade}级)\n${dims}${recs}`, rubric.total_score >= 82 ? "ok" : "warn");
      };
      container.appendChild(bRub);
    }

    function appendAcceptanceBadge(acc, container) {
      if (!acc || !acc.status) return;
      const bAcc = document.createElement("span");
      const cls = acc.status === "passed" ? "ok" : "warn";
      const lbl = acc.status === "passed" ? "通过" : (acc.status === "failed" ? "失败" : "待确认");
      const pendCnt = acc.summary?.pending_confirmation_count || 0;
      bAcc.className = "badge " + cls;
      bAcc.style.cursor = "pointer";
      bAcc.textContent = `🛡️ 分级验收(${acc.tier}): ${lbl}${pendCnt ? ` · 待确认${pendCnt}项` : ""}`;
      bAcc.title = "点击查看同一份统一分级验收明细（通过 / 失败 / 待确认及缺失证据）";
      bAcc.onclick = () => {
        renderAcceptancePanel2D(acc);
        document.getElementById("acceptancePanel2D").style.display = "block";
      };
      container.appendChild(bAcc);
    }

    // ===================== Drafting Process: replay · live stream · pinned checks =====================
    function procEsc(s) {
      return String(s ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
    }

    function procOverlayActive() {
      return !!(procJournal && cadScene && procSceneRef === cadScene);
    }

    function procStages() {
      return (procJournal && procJournal.stages) || [];
    }

    function procStopTimer() {
      if (procTimer) { clearInterval(procTimer); procTimer = null; }
      const b = document.getElementById("procPlay");
      if (b) b.textContent = "▶ 回放";
    }

    function procIndexMaps() {
      procHandleStage = new Map();
      procStageIndexById = new Map();
      procStages().forEach((st, i) => {
        procStageIndexById.set(st.id, i);
        for (const h of (st.handles || [])) procHandleStage.set(String(h).toUpperCase(), i);
      });
    }

    function clearProcess(hideBar = true) {
      procStopTimer();
      procJournal = null;
      procChecks = null;
      procSceneRef = null;
      procHandleStage = new Map();
      procStageIndexById = new Map();
      procStep = -1;
      procLive = false;
      procFocusMarkerId = null;
      procTaskId = null;
      if (hideBar) {
        document.getElementById("procBar").style.display = "none";
        document.getElementById("procPanel").style.display = "none";
      }
    }

    function setProcess(journal, checks, taskId = null) {
      procStopTimer();
      procJournal = journal;
      procChecks = checks || null;
      procSceneRef = cadScene;
      procLive = false;
      procTaskId = taskId;
      procFocusMarkerId = null;
      procIndexMaps();
      procStep = -1;
      syncProcessUI();
      draw2DScene();
    }

    async function loadProcessForTask(taskId) {
      clearProcess();
      if (!taskId || !cadScene) return;
      try {
        const r = await fetch(`/api/v1/tasks/${encodeURIComponent(taskId)}/process`, { headers: authHeaders() });
        if (!r.ok) return;
        const d = await r.json();
        if (d && d.journal && (d.journal.stages || []).length) setProcess(d.journal, d.checks, taskId);
      } catch (err) {
        console.warn("process load failed", err);
      }
    }

    function procStageVisible(stageId) {
      if (procStep < 0 || !stageId) return true;
      const si = procStageIndexById.get(stageId);
      return si === undefined || si <= procStep;
    }

    function procBasisHtml(basis) {
      const entries = Object.entries(basis || {}).filter(([, v]) => v !== "" && v !== null && v !== undefined);
      return entries.slice(0, 7).map(([k, v]) => {
        const val = typeof v === "boolean" ? (v ? "是" : "否") : (typeof v === "object" ? JSON.stringify(v) : v);
        return `<b>${procEsc(k)}</b> ${procEsc(val)}`;
      }).join(" · ");
    }

    function syncProcessUI() {
      const bar = document.getElementById("procBar");
      const stages = procStages();
      if (!procJournal || !stages.length) {
        bar.style.display = "none";
        document.getElementById("procPanel").style.display = "none";
        return;
      }
      bar.style.display = "block";
      const n = stages.length;
      const slider = document.getElementById("procSlider");
      slider.max = String(Math.max(0, n - 1));
      slider.value = String(procStep < 0 ? n - 1 : procStep);
      document.getElementById("procCounter").textContent = procStep < 0 ? `全图 ${n}步` : `${procStep + 1}/${n}`;

      const tag = document.getElementById("procTag");
      if (procLive) { tag.className = "proc-tag live"; tag.textContent = "● 直播中"; }
      else if (procJournal.inferred) { tag.className = "proc-tag inf"; tag.textContent = "按图层推断"; tag.title = procJournal.meta?.note_zh || "该图没有生成时记录的步骤日志"; }
      else { tag.className = "proc-tag rec"; tag.textContent = "生成实录"; tag.title = "生成器绘图时逐步记录的阶段"; }

      const titleEl = document.getElementById("procTitle");
      const basisEl = document.getElementById("procBasis");
      if (procStep < 0) {
        const cs = procChecks?.summary;
        const total = procJournal.total_elapsed_ms;
        titleEl.textContent = `完整图纸 · ${n} 个制图阶段`;
        basisEl.innerHTML = [
          procJournal.entity_count ? `<b>图元</b> ${procJournal.entity_count}` : "",
          total ? `<b>生成耗时</b> ${Number(total).toFixed(1)} ms` : "",
          cs ? `<b>检查</b> 错误 ${cs.error || 0} · 警告 ${cs.warn || 0} · 通过 ${cs.passed || 0}` : "",
          "点 ▶ 回放 从第一步看起",
        ].filter(Boolean).join(" · ");
      } else {
        const st = stages[procStep];
        titleEl.textContent = `第 ${procStep + 1} 步：${st.title}`;
        const extra = [
          st.group ? `<b>分组</b> ${procEsc(st.group)}` : "",
          `<b>新增图元</b> ${st.entity_count ?? (st.handles || []).length}`,
          (typeof st.elapsed_ms === "number") ? `<b>耗时</b> ${st.elapsed_ms.toFixed(2)} ms` : "",
        ].filter(Boolean).join(" · ");
        const basis = procBasisHtml(st.basis);
        basisEl.innerHTML = basis ? `${basis} · ${extra}` : extra;
      }
      document.getElementById("procChecksToggle").classList.toggle("active", procShowChecks);
      document.getElementById("procLiveDraw").style.display = procLive ? "none" : "inline-block";
      renderProcessPanel();
    }

    function renderProcessPanel() {
      const panel = document.getElementById("procPanel");
      if (panel.style.display === "none" || !procJournal) return;
      const stages = procStages();
      const markerCountByStage = new Map();
      for (const m of (procChecks?.markers || [])) {
        if (!m.stage_id) continue;
        markerCountByStage.set(m.stage_id, (markerCountByStage.get(m.stage_id) || 0) + 1);
      }
      let html = `<h4>制图步骤（${stages.length}）${procJournal.inferred ? " · 按图层推断" : ""}</h4>`;
      stages.forEach((st, i) => {
        const cls = procStep < 0 || i < procStep ? "done" : (i === procStep ? "cur" : "todo");
        const mc = markerCountByStage.get(st.id);
        html += `<div class="proc-step ${cls}" data-step="${i}"><span class="n">${String(i + 1).padStart(2, "0")}</span>`
          + `<span>${procEsc(st.title)}${mc ? ` <span style="color:#fbbf24;">⚠${mc}</span>` : ""}</span>`
          + `<span class="g">${st.entity_count ?? (st.handles || []).length} 图元</span></div>`;
      });
      if (procChecks) {
        const markers = procChecks.markers || [];
        html += `<h4>检查发现（${markers.length}）</h4>`;
        if (!markers.length) html += `<div class="proc-ok">✓ 没有需要标注的问题</div>`;
        for (const m of markers) {
          const icon = m.severity === "error" ? "✖" : (m.severity === "warn" ? "⚠" : "ℹ");
          html += `<div class="proc-chk ${procEsc(m.severity)}" data-marker="${procEsc(m.id)}"><span class="i">${icon}</span>`
            + `<span>${procEsc(m.message_zh)}${m.stage_title ? `<br/><span style="color:#64748b;">出现于：${procEsc(m.stage_title)}</span>` : ""}${m.box ? "" : ` <span style="color:#64748b;">（无坐标）</span>`}</span></div>`;
        }
        const passed = procChecks.passed || [];
        if (passed.length) {
          html += `<h4>已检查通过（${passed.length}）</h4>`;
          for (const p of passed) html += `<div class="proc-ok">✓ ${procEsc(p.item)}：${procEsc(p.detail)}</div>`;
        }
        const nc = procChecks.not_checked || [];
        if (nc.length) {
          html += `<h4>没有检查的内容（${nc.length}）</h4>`;
          for (const c of nc) html += `<div class="proc-nc">○ <b>${procEsc(c.item)}</b>：${procEsc(c.reason)}</div>`;
        }
      }
      panel.innerHTML = html;
      panel.querySelectorAll("[data-step]").forEach(el => {
        el.onclick = () => { procStopTimer(); procGoto(Number(el.dataset.step)); };
      });
      panel.querySelectorAll("[data-marker]").forEach(el => {
        el.onclick = () => procFocusMarker(el.dataset.marker);
      });
      const cur = panel.querySelector(".proc-step.cur");
      if (cur) cur.scrollIntoView({ block: "nearest" });
    }

    function procGoto(i) {
      const n = procStages().length;
      if (!n) return;
      procStep = Math.max(0, Math.min(n - 1, i));
      syncProcessUI();
      draw2DScene();
    }

    function procShowAll() {
      procStopTimer();
      procStep = -1;
      syncProcessUI();
      draw2DScene();
    }

    function procPlayToggle() {
      if (procTimer) { procStopTimer(); return; }
      const n = procStages().length;
      if (!n || procLive) return;
      if (procStep < 0 || procStep >= n - 1) procStep = -1;
      document.getElementById("procPlay").textContent = "⏸ 暂停";
      const tick = () => {
        if (procStep >= n - 1) {
          procStopTimer();
          procShowAll();
          return;
        }
        procGoto(procStep + 1);
      };
      tick();
      procTimer = setInterval(tick, Number(document.getElementById("procSpeed").value || 550));
    }

    function zoom2DToBox(box, padFactor = 3.0) {
      const cv = document.getElementById("canvas2d");
      const dpr = window.devicePixelRatio || 1;
      const w = cv.width / dpr, h = cv.height / dpr;
      const [x0, y0, x1, y1] = box;
      const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      const span = Math.max(x1 - x0, y1 - y0, 6) * padFactor;
      camScale = Math.min(w / span, h / span);
      camPanX = w / 2 - cx * camScale;
      camPanY = h / 2 + cy * camScale;
    }

    function procFocusMarker(markerId) {
      const m = (procChecks?.markers || []).find(x => x.id === markerId);
      if (!m) return;
      procStopTimer();
      procFocusMarkerId = markerId;
      procShowChecks = true;
      if (m.stage_id && procStageIndexById.has(m.stage_id)) {
        procStep = procStageIndexById.get(m.stage_id);
      }
      if (m.box) zoom2DToBox(m.box);
      if (m.handles && m.handles.length) highlightedHandleSet = new Set(m.handles.map(h => String(h).toUpperCase()));
      syncProcessUI();
      draw2DScene();
    }

    function drawProcessOverlay2D(ctx) {
      if (procJournal) {
        // The journal belongs to one scene object; revisions/uploads swap cadScene, which hides it.
        const want = procLive || procOverlayActive();
        const bar = document.getElementById("procBar");
        const disp = want ? "block" : "none";
        if (bar.style.display !== disp) {
          bar.style.display = disp;
          if (!want) document.getElementById("procPanel").style.display = "none";
        }
      }
      if (!procOverlayActive()) return;
      const toSx = x => camPanX + x * camScale;
      const toSy = y => camPanY - y * camScale;
      // Current stage extents
      if (procStep >= 0) {
        const st = procStages()[procStep];
        const box = st && st.bbox;
        if (box) {
          const sx0 = toSx(box[0]) - 6, sy0 = toSy(box[3]) - 6, sx1 = toSx(box[2]) + 6, sy1 = toSy(box[1]) + 6;
          ctx.save();
          ctx.strokeStyle = "rgba(249, 115, 22, 0.9)";
          ctx.fillStyle = "rgba(249, 115, 22, 0.05)";
          ctx.lineWidth = 1.4;
          ctx.setLineDash([6, 4]);
          ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.setLineDash([]);
          const label = `${procStep + 1}. ${st.title}`;
          ctx.font = "bold 11.5px 'Microsoft YaHei', sans-serif";
          const tw = ctx.measureText(label).width + 12;
          ctx.fillStyle = "rgba(249, 115, 22, 0.94)";
          ctx.fillRect(sx0, sy0 - 20, tw, 18);
          ctx.fillStyle = "#fff";
          ctx.textBaseline = "middle";
          ctx.fillText(label, sx0 + 6, sy0 - 11);
          ctx.restore();
        }
      }
      // Pinned check markers (revealed once their stage is drawn)
      if (!procShowChecks || !procChecks) return;
      let n = 0;
      for (const m of (procChecks.markers || [])) {
        if (!m.box) continue;
        n += 1;
        if (!procStageVisible(m.stage_id)) continue;
        const col = m.severity === "error" ? "#ef4444" : (m.severity === "warn" ? "#f59e0b" : "#3b82f6");
        const sx0 = toSx(m.box[0]) - 3, sy0 = toSy(m.box[3]) - 3, sx1 = toSx(m.box[2]) + 3, sy1 = toSy(m.box[1]) + 3;
        const focused = m.id === procFocusMarkerId;
        ctx.save();
        ctx.strokeStyle = col;
        ctx.lineWidth = focused ? 2.6 : 1.5;
        ctx.setLineDash(focused ? [] : [3, 3]);
        ctx.strokeRect(sx0, sy0, Math.max(sx1 - sx0, 6), Math.max(sy1 - sy0, 6));
        ctx.setLineDash([]);
        ctx.fillStyle = col;
        ctx.beginPath();
        ctx.arc(sx1 + 7, sy0 - 7, focused ? 10 : 8.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#fff";
        ctx.font = "bold 9.5px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(String(n), sx1 + 7, sy0 - 6.5);
        if (focused) {
          ctx.font = "bold 11px 'Microsoft YaHei', sans-serif";
          ctx.textAlign = "left";
          const tw = ctx.measureText(m.message_zh).width + 12;
          ctx.fillStyle = "rgba(15, 23, 42, 0.92)";
          ctx.fillRect(sx1 + 18, sy0 - 17, tw, 20);
          ctx.fillStyle = "#f8fafc";
          ctx.fillText(m.message_zh, sx1 + 24, sy0 - 7);
        }
        ctx.restore();
      }
    }

    // ----- Live stream: generate and draw each stage as it is produced (SSE over fetch) -----
    function procBoxOfPrims(prims) {
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      const add = (x, y) => { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; };
      for (const p of prims) {
        if (p.k === "seg") { add(p.d[0], p.d[1]); add(p.d[2], p.d[3]); }
        else if (p.k === "circle" || p.k === "arc") { add(p.d[0] - p.d[2], p.d[1] - p.d[2]); add(p.d[0] + p.d[2], p.d[1] + p.d[2]); }
        else if (p.k === "poly" || p.k === "solid") { for (const [x, y] of p.pts) add(x, y); }
        else if (p.k === "text") { add(p.x, p.y); }
      }
      return Number.isFinite(x0) ? [x0, y0, x1, y1] : null;
    }

    function handleStreamStage(evt) {
      if (!procLive || !procJournal) return;
      if (!cadScene || procSceneRef !== cadScene) {
        cadScene = {
          dxf_name: "live",
          bounds_mm: evt.sheet_bounds || [0, 0, 420, 297],
          layers: (evt.layers || []).map(n => ({ name: n, hex_dark: "#e2e8f0", hex_light: "#1e293b", linetype: "CONTINUOUS", count: 0 })),
          entities_meta: {},
          primitives: [],
          primitive_count: 0,
        };
        procSceneRef = cadScene;
        hiddenLayers.clear();
        document.getElementById("vpEnvSample").style.display = "none";
        document.getElementById("vpDiff").style.display = "none";
        document.getElementById("vp2d").style.display = "block";
        resizeCanvases();
        fit2DCamera();
      }
      const prims = evt.primitives || [];
      for (const p of prims) {
        cadScene.primitives.push(p);
        procHandleStage.set(String(p.h).toUpperCase(), evt.index);
      }
      cadScene.primitive_count = cadScene.primitives.length;
      const st = {
        id: evt.id, index: evt.index, key: evt.key, title: evt.title, group: evt.group,
        basis: evt.basis, entity_count: evt.entity_count, elapsed_ms: evt.elapsed_ms,
        bbox: procBoxOfPrims(prims), handles: [],
      };
      procJournal.stages.push(st);
      procJournal.inferred = !!evt.inferred;
      procStageIndexById.set(st.id, procJournal.stages.length - 1);
      procStep = procJournal.stages.length - 1;
      syncProcessUI();
      draw2DScene();
    }

    async function runGenerateStream() {
      let payload;
      try { payload = buildGeneratePayload(); } catch (err) { setAlert(String(err), "error"); return; }
      clearProcess(false);
      procLive = true;
      procJournal = { schema: "live", stages: [], inferred: false };
      procSceneRef = null;
      document.getElementById("procBar").style.display = "block";
      syncProcessUI();
      setAlert("🎬 边画边看：每完成一个制图阶段就画到右侧画布上...");
      let finalProcess = null;
      let finalResult = null;
      try {
        const r = await fetch("/api/v1/tasks/generate-stream", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({ ...payload, pace_ms: Number(document.getElementById("procSpeed").value || 550) }),
        });
        if (!r.ok || !r.body) {
          const t = await r.text();
          procLive = false;
          setAlert(t || `HTTP ${r.status}`, "error");
          return;
        }
        const reader = r.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        const handleBlock = (raw) => {
          let ev = "message", data = "";
          for (const line of raw.split("\n")) {
            if (line.startsWith("event:")) ev = line.slice(6).trim();
            else if (line.startsWith("data:")) data += line.slice(5).trim();
          }
          if (!data) return;
          const obj = JSON.parse(data);
          if (ev === "stage") handleStreamStage(obj);
          else if (ev === "process") finalProcess = obj;
          else if (ev === "result") finalResult = obj;
          else if (ev === "error") setAlert(obj.error || "生成失败", "error");
        };
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let idx;
          while ((idx = buf.indexOf("\n\n")) >= 0) {
            const raw = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            handleBlock(raw);
          }
        }
      } catch (err) {
        setAlert(String(err), "error");
      }
      procLive = false;
      if (finalResult && finalResult.payload) {
        if (!finalResult.ok) setAlert(finalResult.payload.error || "生成失败", "error");
        else setAlert("");
        await displayTaskResult(finalResult.payload, finalProcess);
      } else {
        syncProcessUI();
      }
    }

    async function runLiveDrawInCad() {
      const taskId = procTaskId || lastTaskData?.task_id;
      if (!taskId) { setAlert("请先生成或打开一张图纸", "warn"); return; }
      setAlert("🖥️ 正在连接运行中的 AutoCAD / 中望 / 浩辰，按步骤重画到新文档...");
      const call = async (mode) => {
        const r = await fetch("/api/v1/live-draw", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ task_id: taskId, mode, pace_ms: Number(document.getElementById("procSpeed").value || 550) }),
        });
        return [r.status, await r.json()];
      };
      try {
        let [code, d] = await call("auto");
        if (d.status === "completed") {
          setAlert(`✅ 已在 ${d.prog_id || d.mode} 中逐步重画 ${d.stages_completed ?? d.stages} 步（${d.entities_drawn ?? ""} 个图元）`, "ok");
          return;
        }
        if (d.status === "not_connected" || d.status === "unsupported_platform") {
          [code, d] = await call("script_only");
        }
        if (d.status === "script_written") {
          const art = (d.artifacts || []).find(a => a.name === "live_draw.ps1");
          const skipped = Object.entries(d.skipped_by_type || {}).map(([k, v]) => `${k}×${v}`).join("、");
          setAlert(`本机没有可连接的 CAD（COM 只支持 Windows）。已生成逐步重画脚本 live_draw.ps1（${d.stages} 步，${d.entities_drawn} 个图元${skipped ? `，跳过 ${skipped}` : ""}），可在装有 AutoCAD/中望/浩辰 的 Windows 上运行。`, "warn");
          if (art) {
            const rr = await fetch(art.download_url, { headers: authHeaders() });
            const blob = await rr.blob();
            const u = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = u; link.download = "live_draw.ps1"; link.click();
            URL.revokeObjectURL(u);
          }
          return;
        }
        setAlert(d.error || d.hint_zh || JSON.stringify(d), "error");
      } catch (err) {
        setAlert(String(err), "error");
      }
    }

    function bindProcessControls() {
      document.getElementById("procPrev").onclick = () => { procStopTimer(); procGoto(procStep < 0 ? procStages().length - 2 : procStep - 1); };
      document.getElementById("procNext").onclick = () => { procStopTimer(); if (procStep >= 0) procGoto(procStep + 1); else procGoto(0); };
      document.getElementById("procPlay").onclick = procPlayToggle;
      document.getElementById("procAll").onclick = procShowAll;
      document.getElementById("procSlider").oninput = (e) => { procStopTimer(); procGoto(Number(e.target.value)); };
      document.getElementById("procChecksToggle").onclick = () => { procShowChecks = !procShowChecks; syncProcessUI(); draw2DScene(); };
      document.getElementById("procListToggle").onclick = () => {
        const p = document.getElementById("procPanel");
        p.style.display = p.style.display === "none" ? "block" : "none";
        renderProcessPanel();
      };
      document.getElementById("procLiveDraw").onclick = runLiveDrawInCad;
      document.getElementById("procClose").onclick = () => { clearProcess(); draw2DScene(); };
      document.getElementById("btnRunStream").onclick = runGenerateStream;
    }

    async function displayTaskResult(data, preloadedProcess = null) {
      lastTaskData = data;
      const dxfArtInit = (data.artifacts || []).find(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
      if (activeTab !== "revise") {
        revState = {
          dxfPath: dxfArtInit?.path || null,
          taskId: data.task_id || null,
          artifactName: dxfArtInit?.name || "drawing.dxf",
          sha256: dxfArtInit?.sha256 || null,
          units: "mm",
          entities: [],
          selectedEntity: null
        };
        lastNlDiffPair = null;
        document.getElementById("btnQuickDiff2D").style.display = "none";
      }
      highlightedHandle = null;
      highlightedHandleSet = null;
      savedRegionPins2D = [];
      editingPinIndex2D = null;
      renderPinChipsBar2D();
      closePromptPill2D();
      savedStageStateBeforeEnv = null;
      document.getElementById("vpEnvSample").style.display = "none";
      document.getElementById("vpDiff").style.display = "none";
      document.getElementById("vp2d").style.display = "block";

      const badges = document.getElementById("auditBadges");
      badges.innerHTML = "";
      const bMain = document.createElement("span");
      bMain.className = "badge " + (["passed","complete","partial"].includes(data.status) ? "ok" : "warn");
      bMain.textContent = `状态: ${data.status} · ${data.task_id || ""}`;
      badges.appendChild(bMain);

      if (data.drawing_readiness === "schematic_only") {
        const bSchem = document.createElement("span");
        bSchem.className = "badge warn";
        bSchem.style.cursor = "pointer";
        const uncCnt = (data.unconfirmed_mating_params || []).length;
        bSchem.textContent = `📐 示意图: ${uncCnt}项配合尺寸待确认（点此查看/补齐）`;
        bSchem.onclick = () => {
          const pf = document.getElementById("preflightCard2D");
          if (pf && pf.style.display !== "none") pf.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
          if (currentAcceptance2D) {
            renderAcceptancePanel2D(currentAcceptance2D);
            document.getElementById("acceptancePanel2D").style.display = "block";
          }
        };
        badges.appendChild(bSchem);
      } else if (data.drawing_readiness === "fit_ready" && (data.parameter_provenance || []).length > 0) {
        const bFit = document.createElement("span");
        bFit.className = "badge ok";
        bFit.style.cursor = "pointer";
        bFit.textContent = `🎯 配合图就绪: 尺寸100%可追溯`;
        bFit.onclick = () => {
          if (currentAcceptance2D) {
            renderAcceptancePanel2D(currentAcceptance2D);
            document.getElementById("acceptancePanel2D").style.display = "block";
          }
        };
        badges.appendChild(bFit);
      }
      if (data.rubric_score) {
        appendRubricBadge(data.rubric_score, badges);
      }
      if (data.unified_acceptance) {
        currentAcceptance2D = data.unified_acceptance;
        appendAcceptanceBadge(data.unified_acceptance, badges);
      } else {
        currentAcceptance2D = null;
      }

      if (data.audit_3d) {
        const b3 = document.createElement("span");
        b3.className = "badge ok";
        b3.textContent = `3D水密流形: ${data.audit_3d.watertight ? "通过" : "异常"} · 体积 ${Math.round(data.audit_3d.actual_volume_mm3)} mm³`;
        badges.appendChild(b3);
      }
      const s2d = data.audit_summary || data.sheet_2d?.audit_summary;
      if (s2d) {
        const b2 = document.createElement("span");
        b2.className = "badge " + ((s2d.errors || 0) === 0 ? "ok" : "warn");
        b2.textContent = `2D审计: 错误 ${s2d.errors ?? 0} / 警告 ${s2d.warnings ?? 0}`;
        badges.appendChild(b2);
      }

      const arts = data.artifacts || [];
      const has2DDxf = arts.some(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
      document.getElementById("btnSendToRevise").style.display = has2DDxf ? "inline-block" : "none";

      // Download chips (bound to active version state)
      renderArtifactBar2D(arts, dxfArtInit?.sha256 || null);

      // Load 2D Vector CAD Scene if task has a 2D DXF
      clearProcess();
      if (has2DDxf && data.task_id) {
        const sr = await fetch(`/api/v1/tasks/${data.task_id}/cad-scene`, { headers: authHeaders() });
        if (sr.ok) {
          cadScene = await sr.json();
          initVersionStack2D(cadScene.dxf_path, cadScene, cadScene.sha256, "v0 原图", arts, data.task_id);
          hiddenLayers.clear();
          renderLayerPanel();
          resizeCanvases();
          fit2DCamera();
          if (preloadedProcess && preloadedProcess.journal && (preloadedProcess.journal.stages || []).length) {
            setProcess(preloadedProcess.journal, preloadedProcess.checks, data.task_id);
          } else {
            await loadProcessForTask(data.task_id);
          }
        }
      }

      // Load 3D Crease-Edge Mesh if task has .obj
      const objArt = arts.find(a => a.name.endsWith(".obj"));
      const vp3d = document.getElementById("vp3d");
      const stage = document.getElementById("stage");
      if (objArt) {
        vp3d.style.display = "block";
        stage.classList.add("split");
        if (!has2DDxf) {
          document.getElementById("vp2d").style.display = "none";
          stage.classList.remove("split");
        }
        const objTxt = await (await fetch(objArt.download_url, { headers: authHeaders() })).text();
        mesh3d = parseOBJWithCreaseEdges(objTxt);
        resizeCanvases();
      } else {
        vp3d.style.display = "none";
        stage.classList.remove("split");
        resizeCanvases();
      }
    }

    // ===================== Step B: Visual DXF / DWG Upload, Highlight & Revision Studio =====================
    let dwgConverterStatus = { ready: false, active_driver: null, can_auto_install: true, hint_zh: "" };
    let pendingDwgUploadFile = null;

    async function refreshDwgConverterStatus() {
      try {
        const r = await fetch("/api/v1/drivers/dwg-status", { headers: authHeaders() });
        if (r.ok) {
          dwgConverterStatus = await r.json();
          let pill = document.getElementById("dwgConvBadge");
          const box = document.getElementById("driverBadges");
          if (box && !pill) {
            pill = document.createElement("span");
            pill.id = "dwgConvBadge";
            box.prepend(pill);
          }
          if (pill) {
            if (dwgConverterStatus.ready) {
              pill.className = "badge ok";
              pill.style.cursor = "default";
              pill.textContent = `DWG: ${dwgConverterStatus.active_driver}`;
              pill.title = dwgConverterStatus.hint_zh || "";
              pill.onclick = null;
            } else {
              pill.className = "badge";
              pill.style.cursor = "pointer";
              pill.style.borderColor = "var(--accent)";
              pill.style.color = "var(--accent)";
              pill.textContent = dwgConverterStatus.import_ready ? "DWG 可导入 · 配置导出"
                : dwgConverterStatus.export_ready ? "DWG 可导出 · 配置导入" : "⚡ 一键配置 DWG 转换器";
              pill.title = dwgConverterStatus.hint_zh || "点击自动下载配置免安装开源 LibreDWG 转换器";
              pill.onclick = () => installDwgConverterStudio(true);
            }
          }
          if (activeTab === "revise") renderReviseSidebar();
        }
      } catch (_) {}
    }

    async function installDwgConverterStudio(autoResume = true) {
      setAlert("⚡ 正在自动下载并校验开源 LibreDWG (dwg2dxf / dxf2dwg) 免安装转换组件，请稍候...");
      try {
        const r = await fetch("/api/v1/drivers/setup-dwg", {
          method: "POST",
          headers: authHeaders()
        });
        const d = await r.json();
        if (!r.ok) {
          setAlert(d.detail || d.message_zh || JSON.stringify(d), "warn");
          return;
        }
        await refreshDwgConverterStatus();
        setAlert(`✅ ${d.message_zh || "DWG 转换器已就绪"}`, "ok");
        if (autoResume && pendingDwgUploadFile) {
          const resumeFile = pendingDwgUploadFile;
          pendingDwgUploadFile = null;
          await loadStudioFile(resumeFile);
        }
      } catch (err) {
        setAlert(`配置 DWG 转换器失败：${err}`, "error");
      }
    }

    function renderReviseSidebar() {
      const body = document.getElementById("sidebarBody");
      const activeName = revState.originalFilename || (revState.dxfPath ? revState.dxfPath.split(/[\\/]/).pop() : "");
      const fmtTag = revState.sourceFormat === "dwg"
        ? ` (DWG${revState.dwgVersion ? " " + revState.dwgVersion : ""} → DXF · ${revState.conversionDriver || "auto"})`
        : "";
      const dwgStatusHtml = dwgConverterStatus.ready
        ? `<div id="revDwgStatusRow" style="font-size:11.5px;color:#34d399;margin-top:4px;">🟢 DWG 双向转译已就绪（当前引擎：${dwgConverterStatus.active_driver}）</div>`
        : `<div id="revDwgStatusRow" style="margin-top:6px;">
             <div>${dwgConverterStatus.import_ready ? "DWG 导入已就绪，导出待配置" : dwgConverterStatus.export_ready ? "DWG 导出已就绪，导入待配置" : ""}</div>
             <button class="secondary" onclick="installDwgConverterStudio(true)" style="width:100%;border-color:var(--accent);color:var(--accent);">
               ${pendingDwgUploadFile ? `⚡ 一键配置 DWG 转换器并打开 ${pendingDwgUploadFile.name}` : "⚡ 一键免安装配置开源 DWG 转换器 (LibreDWG)"}
             </button>
           </div>`;
      const boxSet = new Set((revState.boxSelectedHandles || []).map(h => String(h).toUpperCase()));
      const boxMatchedCount = boxSet.size
        ? revState.entities.filter(e => boxSet.has(String(e.handle).toUpperCase())).length
        : 0;
      const boxOptionHtml = boxSet.size
        ? `<option value="BOX_SELECTED" selected>🟦 仅显示框选/点选图元 (${boxMatchedCount})</option>`
        : "";
      body.innerHTML = `
        <div class="sec-title">第 1 步：导入现有 DXF / DWG 图纸</div>
        <div class="dropzone" onclick="triggerUpload('dxf')">📂 点击或拖拽上传本地 .dxf / .dwg 图纸进入改图台</div>
        <div style="font-size:11.5px;color:var(--muted);display:flex;justify-content:space-between;align-items:center;gap:6px;" id="revFileInfo">
          <span>${revState.dxfPath ? `当前基线：${activeName}${fmtTag} · SHA256: ${revState.sha256?.slice(0,10)}...` : "尚未加载 DXF / DWG（也可在其他标签页生成后点右上角“送入局部改图台”）"}</span>
          ${revState.dxfPath ? `<button type="button" class="ghost" onclick="clearCurrentDrawingStudio(event)" style="padding:2px 7px;font-size:11px;color:#f87171;border-color:rgba(248,113,113,.35);flex-shrink:0;" title="移除当前已导入图纸">✕ 移除</button>` : ""}
        </div>
        ${dwgStatusHtml}

        <div class="sec-title">第 2 步：点击或框选图元（仅识别框内完整图元）</div>
        <div class="field full">
          <select id="revTypeFilter" onchange="renderEntityList()">
            ${boxOptionHtml}
            <option value="ALL">全部可编辑图元 (${revState.entities.length})</option>
            <option value="LINE">直线 LINE</option>
            <option value="CIRCLE">圆孔 CIRCLE</option>
            <option value="LWPOLYLINE">多段线轮廓 LWPOLYLINE</option>
            <option value="DIMENSION">尺寸标注 DIMENSION</option>
          </select>
        </div>
        <div class="entity-list" id="revEntityList"></div>

        <div class="sec-title">第 3 步：零代码局部修改操作</div>
        <div class="field full">
          <label>改图动作</label>
          <select id="revOpKind" onchange="renderRevOpParams()">
            <option value="delete_entities">删除选中图元 (delete_entities)</option>
            <option value="set_length">修改选中直线长度 (set_length)</option>
            <option value="resize_fixed_edge">固定边调整轮廓跨度 (resize_fixed_edge)</option>
            <option value="dimension_move">平移选中尺寸文字位置 (dimension_move)</option>
          </select>
        </div>
        <div id="revOpFields" class="form-grid"></div>
        <div class="row">
          <button class="secondary" onclick="executeRevision(true)" style="flex:1;">🔍 Dry-Run 预演</button>
          <button class="primary" onclick="executeRevision(false)" style="flex:1;">✅ 正式改图并对比</button>
        </div>

        <div class="sec-title" style="margin-top:6px;">第 4 步：检查点快照、回滚与 DWG 导出</div>
        <div class="row" style="gap:6px;">
          <button class="secondary" onclick="createStudioCheckpoint()" style="flex:1;">📸 保存检查点快照</button>
          <button class="secondary" onclick="rollbackLatestStudioCheckpoint()" style="flex:1;">⏪ 回滚最近快照</button>
        </div>
        <div class="row" style="gap:6px;margin-top:6px;">
          <button class="secondary" onclick="exportCurrentDrawingAsDwg()" style="flex:1;">⬇ 导出当前图纸为 .dwg</button>
        </div>
      `;
      renderEntityList();
      renderRevOpParams();
    }

    async function exportCurrentDrawingAsDwg(explicitDxfPath = null, artifactSha = null) {
      const active = getActiveVersionBinding2D();
      const dxfPath = explicitDxfPath || active.dxfPath;
      const expectedSha = explicitDxfPath ? artifactSha : active.sha256;
      const taskId = (!dxfPath && active.taskId) ? active.taskId : null;
      if (!dxfPath && !taskId) {
        setAlert("请先加载或生成一份 DXF / DWG 图纸再导出 .dwg", "warn");
        return;
      }
      const baseStem = (active.originalFilename || (dxfPath ? dxfPath.split(/[\\/]/).pop() : "revised")).replace(/\.(dwg|dxf)$/i, "");
      setAlert("正在调用受信任 CAD / ODA / LibreDWG 驱动导出 .dwg...");
      const r = await fetch("/api/v1/tasks/export-dwg", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          dxf_path: dxfPath || null,
          task_id: taskId,
          artifact_name: active.artifactName || "drawing.dxf",
          expected_sha256: expectedSha || null,
          output_filename: `${baseStem}-revised.dwg`
        })
      });
      const d = await r.json();
      if (!r.ok) {
        setAlert(d.detail || d.error || JSON.stringify(d), "warn");
        return;
      }
      const dwgArt = (d.artifacts || [])[0];
      if (!dwgArt) {
        setAlert("未生成可下载的 .dwg 产物", "error");
        return;
      }
      const dl = await fetch(dwgArt.download_url, { headers: authHeaders() });
      if (!dl.ok) { setAlert("DWG 文件下载失败，请重试", "warn"); return; }
      const url = URL.createObjectURL(await dl.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = dwgArt.name;
      link.click();
      setAlert(`✅ 已导出并下载 ${dwgArt.name}（驱动：${d.conversion_driver || "auto"} · ${d.dwg_version || "DWG"}）`, "ok");
    }

    async function createStudioCheckpoint() {
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) { setAlert("请先加载或生成一份 DXF 图纸再保存检查点", "warn"); return; }
      const r = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "create", dxf_path: dxfPath, label: "studio-manual" })
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.detail || d.error || JSON.stringify(d), "error"); return; }
      setAlert(`📸 已创建检查点 [${d.checkpoint_id}] · SHA256: ${(d.sha256 || "").slice(0, 12)}...`, "ok");
    }

    async function rollbackLatestStudioCheckpoint() {
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) { setAlert("请先加载一份图纸再回滚", "warn"); return; }
      const sourceScene = cadScene;
      const sourceRevision = revState;
      // Each committed edit has its own DXF. A saved checkpoint can belong to an earlier version.
      const lineage = new Set([dxfPath]);
      if (versionStack2D[versionCursor2D]?.dxfPath === dxfPath) {
        for (const node of versionStack2D.slice(0, versionCursor2D + 1)) lineage.add(node.dxfPath);
      }
      const lr = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(), body: JSON.stringify({ action: "list" })
      });
      const ld = await lr.json();
      if (cadScene !== sourceScene || revState !== sourceRevision) return;
      if (!lr.ok) { setAlert(ld.error || ld.detail || JSON.stringify(ld), "error"); return; }
      const latest = (ld.checkpoints || []).find(cp => lineage.has(cp.source_dxf_path));
      if (!latest) { setAlert("当前图纸尚无可用检查点快照", "warn"); return; }
      const rr = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "rollback", checkpoint_id: latest.checkpoint_id, dxf_path: latest.source_dxf_path })
      });
      const rd = await rr.json();
      if (cadScene !== sourceScene || revState !== sourceRevision) return;
      if (!rr.ok) { setAlert(rd.detail || rd.error || JSON.stringify(rd), "error"); return; }
      cadScene = rd.scene;
      revState = {
        ...sourceRevision, dxfPath: rd.restored_dxf_path, sha256: rd.restored_sha256,
        units: rd.inventory.units, entities: rd.inventory.entities || [], selectedEntity: null,
        taskId: null, artifactName: null
      };
      lastTaskData = null;
      lastNlDiffPair = null;
      currentAcceptance2D = null;
      savedRegionPins2D = [];
      highlightedHandle = null;
      highlightedHandleSet = null;
      clearProcess();
      closePromptPill2D();
      renderPinChipsBar2D();
      document.getElementById("btnQuickDiff2D").style.display = "none";
      document.getElementById("vpDiff").style.display = "none";
      document.getElementById("vp2d").style.display = "block";
      document.getElementById("auditBadges").replaceChildren();
      renderArtifactBar2D([], rd.restored_sha256);
      initVersionStack2D(rd.restored_dxf_path, cadScene, rd.restored_sha256, "回滚快照", []);
      renderLayerPanel();
      resizeCanvases();
      fit2DCamera();
      if (activeTab === "revise") renderReviseSidebar();
      setAlert(`⏪ 已回滚至检查点 [${latest.checkpoint_id}]（原始哈希 ${(rd.restored_sha256 || "").slice(0, 12)}... 已恢复）！`, "ok");
    }

    function syncCanvasSelectionToReviseSidebar2D(handles) {
      const clean = Array.isArray(handles) ? handles.filter(Boolean).map(h => String(h).toUpperCase()) : [];
      revState.boxSelectedHandles = clean;
      if (clean.length && Array.isArray(revState.entities) && revState.entities.length) {
        const cset = new Set(clean);
        const matched = revState.entities.filter(e => cset.has(String(e.handle).toUpperCase()));
        revState.selectedEntity = matched[0] || null;
      } else if (!clean.length) {
        revState.selectedEntity = null;
      }
      if (activeTab === "revise") {
        renderReviseSidebar();
      }
    }

    function renderEntityList() {
      const box = document.getElementById("revEntityList");
      if (!box) return;
      const boxSet = new Set((revState.boxSelectedHandles || []).map(h => String(h).toUpperCase()));
      const flt = document.getElementById("revTypeFilter")?.value || (boxSet.size ? "BOX_SELECTED" : "ALL");
      box.innerHTML = "";
      const list = revState.entities.filter(e => {
        if (flt === "BOX_SELECTED") return boxSet.has(String(e.handle).toUpperCase());
        return flt === "ALL" || e.type === flt;
      });
      if (!list.length) {
        box.innerHTML = `<div style="padding:10px;color:var(--muted);">${flt === "BOX_SELECTED" ? "框内无完整可编辑图元（已排除框外穿透图元）" : "无匹配图元"}</div>`;
        return;
      }
      list.slice(0, 120).forEach(ent => {
        const row = document.createElement("div");
        const isSel = revState.selectedEntity?.handle === ent.handle
          || (flt === "BOX_SELECTED" && boxSet.has(String(ent.handle).toUpperCase()));
        row.className = "ent-row" + (isSel ? " selected" : "");
        let brief = "";
        if (ent.geometry?.radius) brief = `R=${ent.geometry.radius}`;
        else if (ent.geometry?.length) brief = `L=${ent.geometry.length}`;
        row.innerHTML = `<span>#${ent.handle} · ${ent.type} [${ent.layer}]</span><span>${brief}</span>`;
        row.onclick = () => {
          revState.selectedEntity = ent;
          revState.boxSelectedHandles = [String(ent.handle).toUpperCase()];
          highlightedHandle = ent.handle;
          highlightedHandleSet = new Set([ent.handle]);
          document.getElementById("vpDiff").style.display = "none";
          document.getElementById("vp2d").style.display = "block";
          renderEntityList();
          renderRevOpParams();
          draw2DScene();
        };
        box.appendChild(row);
      });
    }

    function renderRevOpParams() {
      const box = document.getElementById("revOpFields");
      if (!box) return;
      const op = document.getElementById("revOpKind").value;
      const sel = revState.selectedEntity;
      const multiDelDefault = (Array.isArray(revState.boxSelectedHandles) && revState.boxSelectedHandles.length > 1)
        ? revState.boxSelectedHandles.join(",")
        : (sel?.handle || "");
      if (op === "delete_entities") {
        box.innerHTML = `<div class="field full"><label>目标图元 Handle（多选以逗号分隔）</label><input id="ro_target" value="${multiDelDefault}" /></div>`;
      } else if (op === "set_length") {
        box.innerHTML = `
          <div class="field"><label>直线 Handle</label><input id="ro_target" value="${sel?.handle || ''}" /></div>
          <div class="field"><label>新长度 (mm)</label><input type="number" id="ro_len" value="80" /></div>
          <div class="field full"><label>不动端点</label><select id="ro_fixed"><option value="start">固定起点 (start)</option><option value="end">固定终点 (end)</option></select></div>
        `;
      } else if (op === "resize_fixed_edge") {
        box.innerHTML = `
          <div class="field"><label>轮廓 Handle</label><input id="ro_target" value="${sel?.handle || ''}" /></div>
          <div class="field"><label>新跨度尺寸 (mm)</label><input type="number" id="ro_size" value="120" /></div>
          <div class="field"><label>方向轴</label><select id="ro_axis"><option value="x">水平 X 轴</option><option value="y">竖直 Y 轴</option></select></div>
          <div class="field"><label>固定侧</label><select id="ro_fixed"><option value="min">固定小坐标侧 (min)</option><option value="max">固定大坐标侧 (max)</option></select></div>
        `;
      } else {
        box.innerHTML = `
          <div class="field"><label>标注 Handle</label><input id="ro_target" value="${sel?.handle || ''}" /></div>
          <div class="field"><label>新位置 X,Y</label><input id="ro_pos" value="120,90" /></div>
        `;
      }
    }

    async function executeRevision(dryRun) {
      if (!revState.sha256) { setAlert("请先上传或导入一份 DXF 图纸", "error"); return; }
      const opKind = document.getElementById("revOpKind").value;
      const target = document.getElementById("ro_target")?.value.trim();
      if (!target) { setAlert("请先在上方图元列表中点击或框选目标图元", "warn"); return; }

      let opObj = { id: "op-1", type: opKind };
      if (opKind === "delete_entities") {
        const targetHandles = target.split(/[\s,;，；]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
        opObj.targets = targetHandles.map(h => ({ handle: h }));
      }
      else if (opKind === "set_length") {
        opObj.target = { handle: target };
        opObj.length = +document.getElementById("ro_len").value;
        opObj.fixed = document.getElementById("ro_fixed").value;
      } else if (opKind === "resize_fixed_edge") {
        opObj.targets = [{ handle: target }];
        opObj.axis = document.getElementById("ro_axis").value;
        opObj.fixed = document.getElementById("ro_fixed").value;
        opObj.size = +document.getElementById("ro_size").value;
      } else {
        const [px, py] = document.getElementById("ro_pos").value.split(",").map(Number);
        opObj.target = { handle: target };
        opObj.position = [px, py];
      }

      const reqBody = {
        dxf_path: revState.dxfPath,
        task_id: revState.dxfPath ? null : revState.taskId,
        artifact_name: revState.artifactName || "drawing.dxf",
        dry_run: dryRun,
        plan: {
          schema: "cad-revision/v1",
          baseline_sha256: revState.sha256,
          units: revState.units,
          tolerance: 1e-4,
          operations: [opObj]
        }
      };

      const sourceRevision = revState;
      const sourceScene = cadScene;
      const r = await fetch("/api/v1/tasks/revise", { method: "POST", headers: authHeaders(), body: JSON.stringify(reqBody) });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      if (revState !== sourceRevision || cadScene !== sourceScene) return;
      if (dryRun) {
        setAlert("✅ Dry-Run 安全预演验证通过！几何约束合法，可放心点击“正式改图并对比”。", "ok");
        return;
      }

      setAlert("✅ 改图已完成！正在生成修改前后分屏对比审阅图...", "ok");
      const newDxfArt = (d.artifacts || []).find(a => a.name.endsWith(".dxf"));
      if (newDxfArt?.path && d.scene && d.inventory) {
        const beforeP = sourceRevision.dxfPath || sourceScene?.dxf_path;
        selectRevisedDrawing2D({ ...d, output_path: newDxfArt.path }, "正式改图");
        renderArtifactBar2D(d.artifacts, revState.sha256);
        renderLayerPanel();
        draw2DScene();
        if (beforeP) {
          const dr = await fetch("/api/v1/tasks/diff", {
            method: "POST", headers: authHeaders(),
            body: JSON.stringify({ before_dxf_path: beforeP, after_dxf_path: newDxfArt.path })
          });
          if (cadScene !== d.scene) return;
          if (dr.ok) {
            const diffData = await dr.json();
            if (cadScene === d.scene) await showBeforeAfterDiff(diffData, d);
          } else {
            setAlert("改图已保存，暂时无法显示对比图。", "warn");
          }
        }
        return;
      }
      await displayTaskResult(d);
    }

    async function showBeforeAfterDiff(diffData, revTaskData) {
      const sourceScene = cadScene;
      savedStageStateBeforeEnv = null;
      document.getElementById("vpEnvSample").style.display = "none";
      document.getElementById("vp2d").style.display = "none";
      document.getElementById("vp3d").style.display = "none";
      document.getElementById("stage").classList.remove("split");
      const vpDiff = document.getElementById("vpDiff");
      vpDiff.style.display = "block";

      const arts = diffData.artifacts || [];
      const bArt = arts.find(a => a.name.includes("before") && a.name.endsWith(".png")) || arts[0];
      const aArt = arts.find(a => a.name.includes("after") && a.name.endsWith(".png")) || arts[1];

      const fetchImg = async art => {
        if (!art) return "";
        const res = await fetch(art.download_url, { headers: authHeaders() });
        return URL.createObjectURL(await res.blob());
      };
      const bUrl = await fetchImg(bArt), aUrl = await fetchImg(aArt);
      if (sourceScene !== cadScene) return;
      document.getElementById("diffGrid").innerHTML = `
        <div class="diff-card"><div class="badge">修改前基线 (Before)</div>${bUrl ? `<img src="${bUrl}" />` : ""}</div>
        <div class="diff-card"><div class="badge ok">修改后结果 (After · 邻域问题 ${(diffData.issues||[]).length} 项)</div>${aUrl ? `<img src="${aUrl}" />` : ""}</div>
      `;

      // Always bind bottom download & DWG export chips strictly to the currently selected active version
      syncActiveVersionExports2D();
    }

    // Send generated drawing directly into Revision Studio
    document.getElementById("btnSendToRevise").onclick = async () => {
      if (!lastTaskData) return;
      const dxfArt = (lastTaskData.artifacts || []).find(a => a.name.endsWith(".dxf") && a.name !== "model3d.dxf");
      if (!dxfArt) return;
      const invResp = await fetch("/api/v1/tasks/inventory", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ task_id: lastTaskData.task_id, artifact_name: dxfArt.name })
      });
      if (invResp.ok) {
        const inv = await invResp.json();
        revState = {
          dxfPath: inv.path,
          taskId: lastTaskData.task_id,
          artifactName: dxfArt.name,
          sha256: inv.sha256,
          units: inv.units,
          entities: inv.entities || [],
          selectedEntity: null
        };
        const version = versionStack2D[versionCursor2D];
        if (version?.dxfPath === inv.path && version.sha256 === inv.sha256) version.revision = { ...revState };
        switchTab("revise");
      }
    };

    // ===================== Drag & Drop / File Upload (.dxf + .dwg + docs) =====================
    let uploadMode = "doc";
    function triggerUpload(mode) {
      uploadMode = mode;
      const inp = document.getElementById("hiddenFileInput");
      inp.accept = mode === "dxf" ? ".dxf,.dwg" : ".md,.txt,.csv,.tsv,.docx,.pdf";
      inp.click();
    }

    document.getElementById("hiddenFileInput").onchange = async e => {
      const file = e.target.files[0];
      if (!file) return;
      try { await loadStudioFile(file); }
      finally { e.target.value = ""; }
    };

    document.addEventListener("dragover", e => {
      const dz = e.target?.closest?.(".dropzone");
      const onStage = e.target?.closest?.("#stage");
      if (!dz && !onStage) return;
      e.preventDefault();
      if (dz) dz.classList.add("drag");
    });

    document.addEventListener("dragleave", e => {
      const dz = e.target?.closest?.(".dropzone");
      if (dz && !dz.contains(e.relatedTarget)) dz.classList.remove("drag");
    });

    document.addEventListener("drop", async e => {
      const dz = e.target?.closest?.(".dropzone");
      const onStage = e.target?.closest?.("#stage");
      if (!dz && !onStage) return;
      e.preventDefault();
      document.querySelectorAll(".dropzone.drag").forEach(el => el.classList.remove("drag"));
      const file = e.dataTransfer?.files?.[0];
      if (!file) return;
      await loadStudioFile(file);
    });

    async function loadFlangeRedline(button) {
      button.disabled = true;
      try {
        const root = "/assets/flange-redline/";
        const [drawing, journalFile] = await Promise.all([fetch(root+"flange.dxf"), fetch(root+"journal.json")]);
        if (!drawing.ok || !journalFile.ok) throw new Error("未能加载法兰案例");
        const journal = await journalFile.json();
        const scene = await loadStudioFile(new File([await drawing.blob()], "flange.dxf"), false);
        if (!scene || scene !== cadScene) return;
        if (scene.sha256 !== journal.dxf_sha256) throw new Error("制图记录与法兰样图版本不一致");
        flangeBaseline = scene;
        setProcess(journal, null);
        procPlayToggle();
        setAlert("可暂停回放。点选或框选一个安装孔，提交批注即可预览四孔的修改范围。", "ok");
      } catch (err) { setAlert(String(err), "error"); }
      finally { button.disabled = false; }
    }

    async function loadStudioFile(file, showRevisionForm = true) {
      const buf = await file.arrayBuffer();
      const bytes = new Uint8Array(buf);
      const chunks = [];
      for (let i = 0; i < bytes.byteLength; i += 8192) {
        chunks.push(String.fromCharCode.apply(null, bytes.subarray(i, i + 8192)));
      }
      const b64 = btoa(chunks.join(""));
      const lowerName = file.name.toLowerCase();
      const isCadFile = lowerName.endsWith(".dxf") || lowerName.endsWith(".dwg");

      setAlert(lowerName.endsWith(".dwg") ? `正在安全上传并自动转译 DWG 图纸 ${file.name}...` : `正在安全上传并解析 ${file.name}...`);
      const r = await fetch("/api/v1/uploads", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ filename: file.name, content_base64: b64 })
      });
      const d = await r.json();
      if (!r.ok) {
        if (d.status === "dwg_converter_unavailable") {
          pendingDwgUploadFile = file;
          dwgConverterStatus = { ...dwgConverterStatus, import_ready: false, ready: false };
          if (activeTab === "revise" || showRevisionForm) {
            if (activeTab !== "revise") switchTab("revise");
            else renderReviseSidebar();
          }
          setAlert(`⚠️ 检测到尚未配置 DWG 转换器 —— 请点击左侧「⚡ 一键配置 DWG 转换器并打开 ${file.name}」自动完成免安装配置！`, "warn");
          return;
        }
        setAlert(d.detail || JSON.stringify(d), "error");
        return;
      }
      pendingDwgUploadFile = null;

      if (isCadFile && d.inventory) {
        const srcFmt = d.source_format || (lowerName.endsWith(".dwg") ? "dwg" : "dxf");
        revState = {
          dxfPath: d.uploaded_path,
          originalDwgPath: d.original_dwg_path || null,
          originalFilename: file.name,
          sourceFormat: srcFmt,
          dwgVersion: d.dwg_version || null,
          conversionDriver: d.conversion_driver || null,
          taskId: null,
          sha256: d.inventory.sha256,
          units: d.inventory.units,
          entities: d.inventory.entities || [],
          selectedEntity: null
        };
        if (d.scene) {
          clearProcess();
          lastTaskData = null;
          lastNlDiffPair = null;
          document.getElementById("btnQuickDiff2D").style.display = "none";
          document.getElementById("artifactBar").replaceChildren();
          savedRegionPins2D = [];
          highlightedHandleSet = null;
          highlightedHandle = null;
          renderPinChipsBar2D();
          closePromptPill2D();
          cadScene = d.scene;
          initVersionStack2D(d.uploaded_path, d.scene, d.inventory.sha256, srcFmt === "dwg" ? "v0 导入 DWG" : "v0 导入");
          if (d.legacy_audit?.issues?.length) {
            legacyAuditIssues2D = d.legacy_audit.issues;
            const cleanable = (d.legacy_audit.summary?.degenerate_count || 0) + (d.legacy_audit.summary?.duplicate_count || 0) + (d.legacy_audit.summary?.topology_gap_count || 0);
            document.getElementById("btnLegacyClean2D").style.display = cleanable > 0 ? "inline-block" : "none";
          }
          hiddenLayers.clear();
          savedStageStateBeforeEnv = null;
          document.getElementById("vpEnvSample").style.display = "none";
          document.getElementById("vpDiff").style.display = "none";
          document.getElementById("vp3d").style.display = "none";
          document.getElementById("vp2d").style.display = "block";
          document.getElementById("stage").classList.remove("split");
          renderLayerPanel();
          resizeCanvases();
          fit2DCamera();
        }
        if (d.rubric_score) {
          const badges = document.getElementById("auditBadges");
          const badgeLabel = srcFmt === "dwg"
            ? `已加载本地 DWG (${d.dwg_version || "DWG"} → DXF · ${d.conversion_driver || "auto"}): ${file.name}`
            : `已加载本地 DXF: ${file.name}`;
          badges.innerHTML = `<span class="badge ok">${badgeLabel}</span>`;
          appendRubricBadge(d.rubric_score, badges);
          if (d.unified_acceptance) {
            currentAcceptance2D = d.unified_acceptance;
            appendAcceptanceBadge(d.unified_acceptance, badges);
          }
        }
        if (showRevisionForm || activeTab === "revise") renderReviseSidebar();
        const fmtUpper = srcFmt.toUpperCase();
        const convNote = srcFmt === "dwg" ? `（已通过 ${d.conversion_driver || "auto"} 转换为 DXF，原图等价性待核验）` : "";
        setAlert(`✅ 已加载 ${fmtUpper}${convNote}（共 ${revState.entities.length} 个可编辑图元），点击顶部徽章可查看 100 分制体检明细！`, "ok");
        return d.scene;
      } else {
        const compResp = await fetch("/api/v1/tasks/compile", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ input_paths: [d.uploaded_path] })
        });
        const comp = await compResp.json();
        if (comp.spec) {
          if (activeTab === "mech2d") renderPreflightCard2D(comp);
          if ((comp.readiness || comp.validation?.readiness) === "schematic_only") {
            setAlert(`⚠️ 已解析文档（${comp.spec.project.name}）：${comp.preflight_message_zh}`, "warn");
            return;
          }
          setAlert(`✅ 已从文档提取工程规约（图名：${comp.spec.project.name}），正在自动渲染图纸...`, "ok");
          const genR = await fetch("/api/v1/tasks/generate", {
            method: "POST", headers: authHeaders(),
            body: JSON.stringify({ domain: "mechanical_2d", spec: comp.spec })
          });
          if (genR.ok) await displayTaskResult(await genR.json());
        }
      }
    }

    // ===================== Main Run Buttons & Tab Switching =====================
    document.getElementById("btnRunSync").onclick = async () => {
      try {
        if (activeTab === "model3d" && document.getElementById("m3dMode")?.value === "assembly_coupled_3d") {
          const hasPrompt = Boolean((document.getElementById("asmChgPrompt")?.value || "").trim());
          await runCoupledAssemblyChangeStudio(!hasPrompt && !currentAssemblyChangeState.taskId);
          return;
        }
        const payload = buildGeneratePayload();
        if (activeTab === "mech2d" && payload.markdown_brief) {
          const cont = resolveEffectiveBriefWithContinuation2D(payload.markdown_brief);
          payload.markdown_brief = cont.markdown_text;
          if (cont.supplemental_text) {
            payload.supplemental_brief = cont.supplemental_text;
          }
          const compR = await fetch("/api/v1/tasks/compile", {
            method: "POST", headers: authHeaders(),
            body: JSON.stringify({ markdown_text: cont.markdown_text, supplemental_text: cont.supplemental_text })
          });
          if (compR.ok) {
            const compD = await compR.json();
            renderPreflightCard2D(compD);
            if (cont.was_continued && document.getElementById("m2dBrief")) {
              document.getElementById("m2dBrief").value = cont.merged_brief_display;
            }
            const rd = compD.readiness || compD.validation?.readiness;
            if (rd === "incomplete") {
              setAlert(compD.preflight_message_zh || "参数缺失或存在冲突，请先修正后再生成。", "error");
              return;
            }
            if (rd === "schematic_only") {
              pendingSchematicContext2D = {
                baseBrief: cont.merged_brief_display,
                unconfirmedParams: compD.unconfirmed_mating_params || []
              };
              setAlert(`⚠️ 出图前发现未指定配合尺寸：${compD.preflight_message_zh}（可直接填左侧待补框，或在主输入框追补尺寸）`, "warn");
              const firstMiss = (compD.unconfirmed_mating_params || [])[0];
              if (firstMiss) document.getElementById("pfInput_" + firstMiss)?.focus?.();
              return;
            }
            pendingSchematicContext2D = null;
          }
        }
        setAlert("正在编译几何、核验字体防重叠并生成交互图纸...");
        const r = await fetch("/api/v1/tasks/generate", {
          method: "POST", headers: authHeaders(), body: JSON.stringify(payload)
        });
        const d = await r.json();
        if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
        setAlert("");
        await displayTaskResult(d);
      } catch (err) { setAlert(String(err), "error"); }
    };

    document.getElementById("btnRunAsync").onclick = async () => {
      setAlert("正在提交独立子进程异步队列...");
      try {
        const payload = buildGeneratePayload();
        const r = await fetch("/api/v1/jobs", {
          method: "POST", headers: authHeaders(), body: JSON.stringify(payload)
        });
        const d = await r.json();
        if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
        setAlert(`⏳ 后台子进程任务 ${d.job_id} 运行中...`);
        const timer = setInterval(async () => {
          const jr = await (await fetch(`/api/v1/jobs/${d.job_id}`, { headers: authHeaders() })).json();
          if (["completed", "failed", "cancelled"].includes(jr.status)) {
            clearInterval(timer);
            if (jr.status === "completed" && jr.result) { setAlert(""); await displayTaskResult(jr.result); }
            else setAlert(`后台任务结束: ${jr.status} ${jr.error || ""}`, "error");
          }
        }, 700);
      } catch (err) { setAlert(String(err), "error"); }
    };

    function applySldPreset(title, hvName, hvBus, hvIn, trCnt, lvName, lvBus, lvOut, cap) {
      document.getElementById("sldTitle").value = title;
      document.getElementById("sldHvName").value = hvName;
      document.getElementById("sldHvBus").value = hvBus;
      document.getElementById("sldHvIn").value = hvIn;
      document.getElementById("sldTrCount").value = trCnt;
      document.getElementById("sldLvName").value = lvName;
      document.getElementById("sldLvBus").value = lvBus;
      document.getElementById("sldLvOut").value = lvOut;
      document.getElementById("sldCap").value = cap;
    }

    function applyPavPreset(kind) {
      if (kind === "concrete") {
        document.getElementById("pavTitle").value = "重载道路水泥混凝土路面结构图";
        pavLayers = [
          { name: "水泥混凝土面层", material: "C40水泥混凝土", thickness: 260 },
          { name: "沥青封层", material: "乳化沥青下封层", thickness: 10 },
          { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
          { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
        ];
      } else {
        document.getElementById("pavTitle").value = "主干路沥青混凝土路面结构图";
        pavLayers = [
          { name: "细粒式沥青混凝土", material: "AC-13C", thickness: 40 },
          { name: "中粒式沥青混凝土", material: "AC-20C", thickness: 60 },
          { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
          { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
        ];
      }
      renderPavTable();
    }

    function previewEnvAsset(assetUrl, captionText) {
      const vpEnv = document.getElementById("vpEnvSample");
      const vp2d = document.getElementById("vp2d");
      const vp3d = document.getElementById("vp3d");
      const vpDiff = document.getElementById("vpDiff");
      const stage = document.getElementById("stage");
      if (vpEnv.style.display !== "block") {
        savedStageStateBeforeEnv = {
          vp2d: vp2d.style.display || "block",
          vp3d: vp3d.style.display || "none",
          vpDiff: vpDiff.style.display || "none",
          split: stage.classList.contains("split")
        };
      }
      vp2d.style.display = "none";
      vp3d.style.display = "none";
      vpDiff.style.display = "none";
      stage.classList.remove("split");
      vpEnv.style.display = "block";
      document.getElementById("envSampleGrid").innerHTML = `
        <div class="diff-card" style="grid-column: 1 / -1;">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="badge ok">${captionText}</span>
            <button class="ghost" onclick="closeEnvSamplePreview()">✕ 退出样图导览，返回当前图纸</button>
          </div>
          <div style="margin-top:6px;"><img src="${assetUrl}" style="max-height:520px;width:auto;" alt="${captionText}" /></div>
        </div>
      `;
    }

    function closeEnvSamplePreview() {
      const vpEnv = document.getElementById("vpEnvSample");
      if (!vpEnv || vpEnv.style.display !== "block") return;
      vpEnv.style.display = "none";
      const vp2d = document.getElementById("vp2d");
      const vp3d = document.getElementById("vp3d");
      const vpDiff = document.getElementById("vpDiff");
      const stage = document.getElementById("stage");
      if (savedStageStateBeforeEnv) {
        vp2d.style.display = savedStageStateBeforeEnv.vp2d;
        vp3d.style.display = savedStageStateBeforeEnv.vp3d;
        vpDiff.style.display = savedStageStateBeforeEnv.vpDiff;
        stage.classList.toggle("split", !!savedStageStateBeforeEnv.split);
        savedStageStateBeforeEnv = null;
      } else {
        vp2d.style.display = "block";
        vp3d.style.display = "none";
        vpDiff.style.display = "none";
        stage.classList.remove("split");
      }
      resizeCanvases();
    }

    function filterStudioZone(zone, specificTab = null) {
      activeZone = zone;
      document.querySelectorAll("#zoneFilterStrip .zone-pill").forEach(b => {
        b.classList.toggle("active", b.dataset.zone === zone);
      });
      const tabBtns = Array.from(document.querySelectorAll("#workbenchNavTabs .tab-btn"));
      tabBtns.forEach(b => {
        const match = (zone === "all") || (b.dataset.zone === zone) || (b.dataset.tab === "revise" && zone !== "all");
        b.style.display = match ? "block" : "none";
      });
      const firstMap = { all: "mech2d", mech: "mech2d", civil: "bridge", env: "envsci", elec: "sld" };
      const targetTab = specificTab || firstMap[zone] || "mech2d";
      switchTab(targetTab);
      if (targetTab === "envsci" && !lastTaskData && !cadScene) {
        previewEnvAsset("/assets/showcase/demo-environmental-tour.gif", "1.3×10⁴ m³/d 污水厂主水线与污泥线导览动图（样图导览）");
      }
    }

    async function ensureReviseInventorySynced2D() {
      const active = getActiveVersionBinding2D();
      if (!active.dxfPath && !active.taskId) return;
      const targetScene = cadScene;
      const needsSync = (
        revState.dxfPath !== active.dxfPath
        || (active.sha256 && revState.sha256 !== active.sha256)
      );
      if (needsSync) {
        revState = {
          dxfPath: active.dxfPath,
          taskId: active.taskId || null,
          artifactName: active.artifactName || "drawing.dxf",
          sha256: active.sha256 || null,
          units: revState?.units || "mm",
          entities: [],
          selectedEntity: null
        };
      }
      if (!revState.entities?.length && (active.dxfPath || active.taskId)) {
        try {
          const invBody = active.dxfPath
            ? { dxf_path: active.dxfPath }
            : { task_id: active.taskId, artifact_name: active.artifactName || "drawing.dxf" };
          const invResp = await fetch("/api/v1/tasks/inventory", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify(invBody)
          });
          if (invResp.ok && cadScene === targetScene) {
            const inv = await invResp.json();
            if (!active.sha256 || inv.sha256 === active.sha256) {
              revState = {
                ...revState,
                dxfPath: inv.path || active.dxfPath,
                sha256: inv.sha256 || active.sha256,
                units: inv.units || revState.units || "mm",
                entities: inv.entities || [],
                selectedEntity: null
              };
              const curNode = versionStack2D[versionCursor2D];
              if (curNode && curNode.dxfPath === revState.dxfPath && curNode.sha256 === revState.sha256) {
                curNode.revision = { ...revState };
              }
              if (activeTab === "revise") renderReviseSidebar();
            }
          }
        } catch (_) {}
      }
    }

    function switchTab(t) {
      if (measure2D.mode && t !== activeTab) setMeasureMode2D(null);
      activeTab = t;
      document.querySelectorAll(".tab-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === t));
      if (t !== "envsci") {
        closeEnvSamplePreview();
      }
      if (t === "revise") {
        const active = getActiveVersionBinding2D();
        if ((active.dxfPath || active.taskId) && (revState.dxfPath !== active.dxfPath || revState.sha256 !== active.sha256)) {
          revState = {
            dxfPath: active.dxfPath,
            taskId: active.taskId || null,
            artifactName: active.artifactName || "drawing.dxf",
            sha256: active.sha256 || null,
            units: revState?.units || "mm",
            entities: active.node?.revision?.entities || [],
            selectedEntity: null
          };
        }
        renderReviseSidebar();
        ensureReviseInventorySynced2D();
        return;
      }
      renderSidebar();
    }
    document.querySelectorAll(".tab-btn").forEach(b => b.onclick = () => switchTab(b.dataset.tab));

    async function initStudio() {
      const params = new URLSearchParams(window.location.search);
      const qZone = (params.get("zone") || activeZone || "all").toLowerCase();
      const qTab = (params.get("tab") || (params.has("zone") ? "" : activeTab) || "").toLowerCase();
      const validZones = ["all", "mech", "civil", "env", "elec"];
      const validTabs = ["mech2d", "model3d", "sld", "pavement", "bridge", "envsci", "revise"];
      const resolvedZ = validZones.includes(qZone) ? qZone : "all";
      const resolvedT = validTabs.includes(qTab) ? qTab : null;
      filterStudioZone(resolvedZ, resolvedT);
      bindProcessControls();
      resizeCanvases();
      try {
        const h = await (await fetch("/api/v1/health")).json();
        const hb = document.getElementById("healthBadge");
        hb.textContent = `在线 · ${h.tool_count} MCP Tools`;
        hb.className = "badge ok";
      } catch (_) {}
      try {
        const dr = await fetch("/api/v1/drivers", { headers: authHeaders() });
        if (dr.ok) {
          const d = await dr.json();
          const box = document.getElementById("driverBadges");
          for (const [id, info] of Object.entries(d.drivers || {})) {
            const sp = document.createElement("span");
            sp.className = "badge " + (info.status === "available" ? "ok" : "");
            sp.textContent = `${id.toUpperCase()}: ${info.status}`;
            sp.title = info.reason || "";
            box.appendChild(sp);
          }
        }
      } catch (_) {}
      await refreshDwgConverterStatus();
    }
    initStudio();
  </script>
</body>
</html>
"""
