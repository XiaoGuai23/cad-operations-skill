"""Unified 4-Zone Engineering Sample Catalog & Showcase Portal (`/` and `/showcase`) synced with `docs/index.html`."""

from __future__ import annotations

import re

_TAG_TEXT_I18N_RE = re.compile(
    r'(<(?P<tag>[a-zA-Z0-9]+)\b[^>]*?\bdata-zh="[^"]*"[^>]*?\bdata-en="(?P<en>[^"]*)"[^>]*>)(?P<body>[^<]*)(</(?P=tag)>)'
)
_TAG_HTML_I18N_RE = re.compile(
    r'(<(?P<tag>[a-zA-Z0-9]+)\b[^>]*?\bdata-zh-html="[^"]*"[^>]*?\bdata-en-html="(?P<en>[^"]*)"[^>]*>)(?P<body>.*?)(</(?P=tag)>)',
    re.DOTALL,
)


def render_showcase_html(*, initial_lang: str = "zh", editor_available: bool = True) -> str:
    """Return self-contained bilingual 4-zone CAD sample catalog & showcase portal HTML."""

    lang_code = "en" if str(initial_lang).lower().startswith("en") else "zh"
    editor = (
        '<a class="studio-link" href="/solidworks" data-zh="打开 SOLIDWORKS 工作树 →" '
        'data-en="Open the SOLIDWORKS feature tree →">打开 SOLIDWORKS 工作树 →</a>'
        if editor_available else
        '<a class="doc-link" href="../references/solidworks-mcp.md" data-zh="查看 SOLIDWORKS 工作树说明 →" '
        'data-en="Read the SOLIDWORKS feature tree guide →">查看 SOLIDWORKS 工作树说明 →</a>'
    )
    html = _SHOWCASE_HTML_TEMPLATE.replace("<!--SOLIDWORKS_LINK-->", editor)
    if lang_code == "en":
        html = html.replace('<html lang="zh-CN">', '<html lang="en">', 1)
        html = html.replace('const INITIAL_LANG = "zh";', 'const INITIAL_LANG = "en";', 1)
        html = html.replace(">🌐 English</button>", ">🌐 简体中文</button>", 1)
        html = _TAG_HTML_I18N_RE.sub(lambda m: f"{m.group(1)}{m.group('en')}{m.group(5)}", html)
        html = _TAG_TEXT_I18N_RE.sub(lambda m: f"{m.group(1)}{m.group('en')}{m.group(5)}", html)
    return html


_SHOWCASE_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>CAD Operations Skill — 机械、土木、环保与电气 CAD 出图和改图</title>
  <style>
    :root {
      --bg: #060b16;
      --panel: #0f192e;
      --panel-alt: #162340;
      --border: #253861;
      --text: #f1f5f9;
      --muted: #94a3b8;
      /* GPT 4-Discipline Palette: Mechanical=Blue, Civil=Ochre, Environmental=Green, Electrical=Purple */
      --mech: #38bdf8;
      --mech-rule: #2563eb;
      --civil: #f59e0b;
      --civil-rule: #b45309;
      --env: #34d399;
      --env-rule: #059669;
      --elec: #c084fc;
      --elec-rule: #7c3aed;
      --ok: #10b981;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html { scroll-behavior: smooth; }
    body {
      font-family: "Microsoft YaHei", "PingFang SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background:
        radial-gradient(900px 420px at 12% -6%, rgba(37, 99, 235, 0.14), transparent 65%),
        radial-gradient(850px 420px at 88% 2%, rgba(124, 58, 237, 0.12), transparent 65%),
        linear-gradient(180deg, #060b16 0%, #081020 100%);
      color: var(--text);
      line-height: 1.6;
    }
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      background-image:
        linear-gradient(to right, rgba(56, 189, 248, 0.03) 1px, transparent 1px),
        linear-gradient(to bottom, rgba(56, 189, 248, 0.03) 1px, transparent 1px);
      background-size: 36px 36px;
      z-index: 0;
    }
    a { color: var(--mech); text-decoration: none; }
    a:hover { text-decoration: underline; }

    header {
      position: sticky;
      top: 0;
      z-index: 50;
      background: rgba(9, 15, 29, 0.88);
      backdrop-filter: blur(14px);
      border-bottom: 1px solid rgba(56, 189, 248, 0.18);
      padding: 10px 22px;
    }
    .topbar {
      max-width: 1240px;
      margin: 0 auto;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 800;
      font-size: 16.5px;
      letter-spacing: 0.2px;
      color: #fff;
    }
    .brand-logo {
      width: 30px;
      height: 30px;
      border-radius: 8px;
      background: linear-gradient(135deg, #2563eb, #7c3aed);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 15px;
      box-shadow: 0 4px 14px rgba(37, 99, 235, 0.38);
    }
    .nav-pills {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      background: rgba(15, 25, 46, 0.85);
      border: 1px solid var(--border);
      padding: 4px;
      border-radius: 999px;
    }
    .nav-pills a {
      padding: 4px 12px;
      border-radius: 999px;
      font-size: 12.5px;
      font-weight: 600;
      color: #cbd5e1;
      text-decoration: none;
      transition: .15s;
    }
    .nav-pills a:hover { background: rgba(56, 189, 248, 0.15); color: var(--mech); }

    .btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 7px 14px;
      border-radius: 8px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border);
      background: var(--panel-alt);
      color: var(--text);
      text-decoration: none !important;
      white-space: nowrap;
      flex-shrink: 0;
      transition: .15s;
    }
    .btn:hover { border-color: var(--mech); color: var(--mech); transform: translateY(-1px); }
    .btn.primary {
      background: linear-gradient(135deg, #0284c7, #2563eb);
      border-color: #38bdf8;
      color: #fff;
      box-shadow: 0 6px 20px rgba(2, 132, 199, 0.32);
    }
    .btn.primary:hover { filter: brightness(1.08); color: #fff; }
    .btn.sm { padding: 4px 10px; font-size: 11.5px; border-radius: 6px; }
    .btn.active { border-color: var(--mech); background: rgba(56, 189, 248, 0.18); color: #7dd3fc; }

    .container {
      position: relative;
      z-index: 1;
      max-width: 1240px;
      margin: 0 auto;
      padding: 22px 20px 68px 20px;
      display: flex;
      flex-direction: column;
      gap: 32px;
    }

    /* Compact Catalog Intro + Immediate 4-Card Engineering Catalog */
    .catalog-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
      flex-wrap: wrap;
      padding-bottom: 4px;
    }
    .catalog-title {
      font-size: 28px;
      font-weight: 800;
      color: #fff;
      line-height: 1.25;
    }
    .catalog-sub {
      font-size: 14.5px;
      color: #cbd5e1;
      margin-top: 4px;
    }
    .catalog-quick-links {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }

    .entry-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 16px;
    }
    @media (max-width: 1080px) {
      .entry-grid { grid-template-columns: repeat(2, 1fr); }
    }
    @media (max-width: 620px) {
      .entry-grid { grid-template-columns: 1fr; }
    }
    .entry-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-top-width: 3px;
      border-radius: 14px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      transition: transform .18s, box-shadow .18s;
    }
    .entry-card:hover {
      transform: translateY(-4px);
      box-shadow: 0 16px 34px rgba(0, 0, 0, 0.42);
    }
    .entry-card.c-mech { border-top-color: var(--mech-rule); }
    .entry-card.c-civil { border-top-color: var(--civil-rule); }
    .entry-card.c-env { border-top-color: var(--env-rule); }
    .entry-card.c-elec { border-top-color: var(--elec-rule); }
    .entry-thumb {
      display: block;
      aspect-ratio: 16 / 9;
      background: #ffffff;
      overflow: hidden;
      border-bottom: 1px solid var(--border);
    }
    .entry-thumb img { width: 100%; height: 100%; object-fit: cover; transition: transform .25s; display: block; }
    .entry-card:hover .entry-thumb img { transform: scale(1.03); }
    .entry-body { padding: 14px 16px; display: flex; flex-direction: column; gap: 7px; flex: 1; }
    .entry-title { font-size: 16.5px; font-weight: 800; color: #fff; display: flex; align-items: center; gap: 6px; }
    .entry-desc { font-size: 13px; color: var(--muted); flex: 1; line-height: 1.55; }
    .entry-actions {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding-top: 8px;
      border-top: 1px solid rgba(37, 56, 97, 0.55);
      font-size: 12.5px;
      font-weight: 700;
    }

    /* Interactive Blueprint Layer HUD & Prompt Launcher */
    .hero-stage {
      display: grid;
      grid-template-columns: 1.05fr 1fr;
      gap: 22px;
      background: linear-gradient(145deg, rgba(15, 25, 46, 0.95), rgba(11, 19, 37, 0.92));
      border: 1px solid rgba(56, 189, 248, 0.24);
      border-radius: 16px;
      padding: 22px 24px;
      align-items: center;
    }
    @media (max-width: 960px) {
      .hero-stage { grid-template-columns: 1fr; padding: 18px; }
    }
    .prompt-demo-box {
      background: #070d19;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
      margin: 12px 0;
    }
    .prompt-chips { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 9px; }
    .p-chip {
      font-size: 11.5px;
      padding: 3px 9px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--panel);
      color: var(--muted);
      cursor: pointer;
      transition: .15s;
    }
    .p-chip.active, .p-chip:hover {
      border-color: var(--mech);
      color: #fff;
      background: rgba(2, 132, 199, 0.28);
    }
    .prompt-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      background: #0d1629;
      border: 1px solid #2b4270;
      border-radius: 8px;
      padding: 8px 11px;
      font-family: Consolas, Monaco, monospace;
      font-size: 12.5px;
      color: #7dd3fc;
    }
    .cad-hud {
      background: #070c17;
      border: 1px solid #2d4473;
      border-radius: 14px;
      overflow: hidden;
    }
    .cad-hud-bar {
      background: #0e182c;
      border-bottom: 1px solid var(--border);
      padding: 8px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 11.5px;
    }
    .hud-dots { display: flex; gap: 5px; align-items: center; }
    .hud-dot { width: 9px; height: 9px; border-radius: 50%; }
    .lyr-toggles { display: flex; gap: 5px; flex-wrap: wrap; }
    .lyr-chip {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: #13203b;
      color: #cbd5e1;
      cursor: pointer;
      user-select: none;
    }
    .lyr-chip.on { border-color: var(--mech); color: #7dd3fc; background: rgba(56, 189, 248, 0.16); }
    .cad-hud-stage {
      background: #e9eff6;
      padding: 10px;
      height: 262px;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .cad-hud-foot {
      background: #09101f;
      border-top: 1px solid var(--border);
      padding: 6px 12px;
      display: flex;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      font-family: Consolas, monospace;
      font-size: 11px;
      color: var(--muted);
    }

    /* Tailored Per-Discipline Result-First Workbenches */
    .zone-panel {
      background: linear-gradient(160deg, rgba(15, 25, 46, 0.96), rgba(11, 18, 34, 0.96));
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 24px 26px;
      scroll-margin-top: 70px;
      box-shadow: 0 14px 38px rgba(0, 0, 0, 0.3);
    }
    .zone-top {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      flex-wrap: wrap;
      padding-bottom: 16px;
      margin-bottom: 20px;
      border-bottom: 1px solid var(--border);
    }
    .zone-badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 11.5px;
      font-weight: 700;
      padding: 3px 10px;
      border-radius: 999px;
    }
    .zb-mech { background: rgba(37, 99, 235, 0.18); color: var(--mech); border: 1px solid rgba(56, 189, 248, 0.45); }
    .zb-civil { background: rgba(180, 83, 9, 0.2); color: var(--civil); border: 1px solid rgba(245, 158, 11, 0.45); }
    .zb-env { background: rgba(5, 150, 105, 0.18); color: var(--env); border: 1px solid rgba(52, 211, 153, 0.45); }
    .zb-elec { background: rgba(124, 58, 237, 0.2); color: var(--elec); border: 1px solid rgba(192, 132, 252, 0.45); }
    .zb-warn { background: rgba(245, 158, 11, 0.14); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.45); }

    .zone-grid {
      display: grid;
      grid-template-columns: 1.02fr 1.18fr;
      gap: 24px;
      align-items: start;
    }
    @media (max-width: 980px) {
      .zone-grid { grid-template-columns: 1fr; }
    }

    .feat-cards { display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px; }
    .feat-card {
      background: rgba(8, 14, 27, 0.72);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 14px;
      display: flex;
      gap: 12px;
      align-items: flex-start;
    }
    .feat-icon {
      width: 34px;
      height: 34px;
      border-radius: 8px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 16px;
      flex-shrink: 0;
    }
    .feat-card h4 { font-size: 13.5px; color: #fff; margin-bottom: 2px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .feat-card p { font-size: 12.5px; color: var(--muted); line-height: 1.5; }

    .io-strip {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-bottom: 14px;
    }
    @media (max-width: 580px) {
      .io-strip { grid-template-columns: 1fr; }
    }
    .io-box {
      background: #081020;
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 10px 12px;
      font-size: 12px;
    }
    .io-box strong { display: block; color: #e2e8f0; margin-bottom: 3px; font-size: 11.5px; letter-spacing: 0.3px; }
    .io-box span { color: var(--muted); }

    .exit-bar {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      padding-top: 8px;
      border-top: 1px solid rgba(37, 56, 97, 0.5);
      font-size: 12.5px;
    }

    /* Result-First Showcase Window + Collapsible Animated Process Drawer */
    .showcase-window {
      background: #070c17;
      border: 1px solid #2b406c;
      border-radius: 12px;
      overflow: hidden;
    }
    .sw-toolbar {
      background: #0d172b;
      border-bottom: 1px solid var(--border);
      padding: 8px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
    }
    .sw-body { padding: 12px; background: #0a1120; }
    .sw-body img { width: 100%; border-radius: 7px; display: block; background: #fff; border: 1px solid #1e293b; }

    details.proc-drawer {
      margin-top: 10px;
      background: #0b1426;
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
    }
    details.proc-drawer summary {
      padding: 9px 14px;
      cursor: pointer;
      font-size: 12.5px;
      font-weight: 700;
      color: #bae6fd;
      background: rgba(15, 25, 46, 0.9);
      user-select: none;
    }
    details.proc-drawer summary:hover { color: #fff; background: rgba(37, 99, 235, 0.22); }
    details.proc-drawer .drawer-body { padding: 10px; background: #070c17; border-top: 1px solid var(--border); }
    details.proc-drawer .drawer-body img { width: 100%; border-radius: 6px; display: block; background: #fff; }

    .gauge-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 8px;
      margin-bottom: 12px;
    }
    .gauge-card {
      background: #08101f;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 11.5px;
    }
    .gauge-top { display: flex; justify-content: space-between; margin-bottom: 5px; font-weight: 700; }
    .gauge-track { height: 6px; background: #172442; border-radius: 999px; overflow: hidden; }
    .gauge-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #d97706, #10b981); }
    .filmstrip {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      margin-top: 10px;
    }
    .film-item {
      background: #0d172b;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 5px;
      cursor: pointer;
      text-align: center;
      font-size: 11px;
      color: var(--muted);
      transition: .15s;
    }
    .film-item.active, .film-item:hover { border-color: var(--civil); color: #fff; background: rgba(180, 83, 9, 0.22); }

    .process-stepper {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
      margin-top: 10px;
    }
    @media (max-width: 680px) {
      .process-stepper { grid-template-columns: repeat(2, 1fr); }
    }
    .proc-node {
      background: #0d182c;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 8px;
      cursor: pointer;
      font-size: 11.5px;
      transition: .15s;
    }
    .proc-node.active, .proc-node:hover {
      border-color: var(--env);
      background: rgba(16, 185, 129, 0.14);
    }
    .proc-node strong { display: block; color: #fff; font-size: 11.5px; }
    .proc-node span { font-size: 10.5px; color: var(--env); font-family: Consolas, monospace; }
    .proc-readout {
      margin-top: 8px;
      background: rgba(16, 185, 129, 0.08);
      border: 1px solid rgba(52, 211, 153, 0.35);
      border-radius: 8px;
      padding: 8px 12px;
      font-size: 12px;
      color: #d1fae5;
    }

    .sym-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 8px;
      margin-top: 10px;
    }
    @media (max-width: 620px) {
      .sym-grid { grid-template-columns: repeat(2, 1fr); }
    }
    .sym-card {
      background: #0d172b;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px;
      text-align: center;
      font-size: 11px;
      color: #cbd5e1;
    }
    .sym-card svg { height: 34px; width: 100%; margin-bottom: 3px; }

    /* Interactive Tiered Acceptance Simulator */
    .sim-panel {
      background: linear-gradient(155deg, #0d172b, #091120);
      border: 1px solid rgba(56, 189, 248, 0.3);
      border-radius: 16px;
      padding: 24px 26px;
      scroll-margin-top: 70px;
    }
    .sim-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin: 14px 0 16px 0; }
    .sim-grid {
      display: grid;
      grid-template-columns: 1.2fr 0.8fr;
      gap: 18px;
      align-items: start;
    }
    @media (max-width: 920px) {
      .sim-grid { grid-template-columns: 1fr; }
    }
    .acc-list {
      background: #070c17;
      border: 1px solid var(--border);
      border-radius: 11px;
      overflow: hidden;
    }
    .acc-row {
      padding: 10px 14px;
      border-bottom: 1px solid #162340;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      font-size: 12.5px;
    }
    .acc-row:last-child { border-bottom: none; }
    .st-pill {
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }
    .st-pass { background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.45); }
    .st-fail { background: rgba(239, 68, 68, 0.16); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.5); }
    .st-pend { background: rgba(245, 158, 11, 0.15); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.45); }

    .code-box {
      background: #060a13;
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
    }
    .code-head {
      background: #0d1629;
      border-bottom: 1px solid var(--border);
      padding: 8px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    pre.code-pre {
      padding: 16px;
      overflow-x: auto;
      font-family: Consolas, Monaco, monospace;
      font-size: 12.5px;
      line-height: 1.55;
      color: #e2e8f0;
    }

    /* Concluding 3 Action Exits */
    .final-exits {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 14px;
    }
    @media (max-width: 820px) {
      .final-exits { grid-template-columns: 1fr; }
    }
    .exit-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .exit-card h3 { font-size: 15px; color: #fff; }
    .exit-card p { font-size: 12.5px; color: var(--muted); flex: 1; }

    footer {
      position: relative;
      z-index: 1;
      border-top: 1px solid var(--border);
      padding: 24px;
      text-align: center;
      font-size: 12.5px;
      color: var(--muted);
    }
  </style>
</head>
<body>
  <header>
    <div class="topbar">
      <div class="brand">
        <span class="brand-logo">📐</span>
        <span>CAD Operations Skill</span>
      </div>
      <nav class="nav-pills">
        <a href="#zone-mech" data-zh="⚙️ 机械制图" data-en="⚙️ Mechanical">⚙️ 机械制图</a>
        <a href="#zone-civil" data-zh="🌉 土木工程" data-en="🌉 Civil">🌉 土木工程</a>
        <a href="#zone-env" data-zh="💧 环境科学" data-en="💧 Environmental">💧 环境科学</a>
        <a href="#zone-elec" data-zh="⚡ 电气工程" data-en="⚡ Electrical">⚡ 电气工程</a>
        <a href="#quick-start" data-zh="🚀 快速开始" data-en="🚀 Quick Start">🚀 快速开始</a>
      </nav>
      <div style="display:flex;gap:8px;align-items:center;">
        <button class="btn sm" id="btnLang" onclick="toggleLang()">🌐 English</button>
        <a class="btn primary sm studio-link" id="btnTopStudio" href="/studio?zone=all&amp;tab=mech2d" data-zh="🛠️ 打开交互制图工作台" data-en="🛠️ Open CAD Studio">🛠️ 打开交互制图工作台</a>
      </div>
    </div>
  </header>

  <main class="container">
    <!-- ==================== 1. COMPACT HEADER & IMMEDIATE 4-CARD ENGINEERING SAMPLE CATALOG ==================== -->
    <section>
      <div class="catalog-head">
        <div>
          <h1 class="catalog-title" data-zh="四大工程专业分区入口" data-en="Four Engineering Discipline Catalog">四大工程专业分区入口</h1>
          <p class="catalog-sub" data-zh="机械、土木、环保与电气 CAD 出图和改图 — 先定位所属专业查看真实成果样图，再一键进入示例输入或本地工作台" data-en="Mechanical, civil, environmental and electrical CAD drafting and revision — inspect real sample results first, then jump to inputs or Studio">
            机械、土木、环保与电气 CAD 出图和改图 — 先定位所属专业查看真实成果样图，再一键进入示例输入或本地工作台
          </p>
        </div>
        <div class="catalog-quick-links">
          <a class="btn sm" href="#quick-start" data-zh="📦 快速开始 ↓" data-en="📦 Quick Start ↓">📦 快速开始 ↓</a>
          <a class="btn sm" href="#launch-local-studio" data-zh="💻 如何启动工作台 ↓" data-en="💻 How to Launch Studio ↓">💻 如何启动工作台 ↓</a>
        </div>
      </div>

      <div class="entry-grid" style="margin-top:14px;">
        <article class="entry-card c-mech">
          <a class="entry-thumb" href="#zone-mech">
            <img class="asset-img" data-asset="zone-mechanical-cover.png" src="../assets/showcase/zone-mechanical-cover.png" alt="机械制图封面：夹具实体轮廓" />
          </a>
          <div class="entry-body">
            <div class="entry-title" data-zh="⚙️ 机械制图" data-en="⚙️ Mechanical Drafting">⚙️ 机械制图</div>
            <div class="entry-desc" data-zh="画零件和总装图、GB/T 1800 公差/DFM 校核、建放样/扫掠/布尔三维模型、红线 PDF 自动销项与院标包套用。" data-en="Draft 2D parts/assemblies, GB/T 1800 tolerance/DFM checks, Loft/Sweep/CSG 3D solids, Redline PDF closeout, and .cad-pack standards.">画零件和总装图、GB/T 1800 公差/DFM 校核、建放样/扫掠/布尔三维模型、红线 PDF 自动销项与院标包套用。</div>
            <div class="entry-actions">
              <a href="#zone-mech" style="color:var(--mech);" data-zh="看法兰改孔 ↓" data-en="See Flange Hole Revision ↓">看法兰改孔 ↓</a>
              <a class="studio-link" data-zone="mech" href="/studio?zone=mech&amp;tab=mech2d" style="color:var(--mech);" data-zh="进入机械台 →" data-en="Mech Studio →">进入机械台 →</a>
            </div>
          </div>
        </article>

        <article class="entry-card c-civil">
          <a class="entry-thumb" href="#zone-civil">
            <img class="asset-img" data-asset="zone-civil-cover.png" src="../assets/showcase/zone-civil-cover.png" alt="土木工程封面：T梁与桥面横断面" />
          </a>
          <div class="entry-body">
            <div class="entry-title" data-zh="🌉 土木工程" data-en="🌉 Civil Engineering">🌉 土木工程</div>
            <div class="entry-desc" data-zh="做简支 T 梁与连续小箱梁验算、弯斜桥放样、JTG E1/E2 抗震、22 张 A3 图册与路面分层断面。" data-en="Run T-girder &amp; continuous box-girder checks, curved/skewed stakeout, JTG E1/E2 seismic, 22-sheet albums, and pavement sections.">做简支 T 梁与连续小箱梁验算、弯斜桥放样、JTG E1/E2 抗震、22 张 A3 图册与路面分层断面。</div>
            <div class="entry-actions">
              <a href="#zone-civil" style="color:var(--civil);" data-zh="看桥梁图册 ↓" data-en="See Bridge CAD Album ↓">看桥梁图册 ↓</a>
              <a class="studio-link" data-zone="civil" href="/studio?zone=civil&amp;tab=bridge" style="color:var(--civil);" data-zh="进入土木台 →" data-en="Civil Studio →">进入土木台 →</a>
            </div>
          </div>
        </article>

        <article class="entry-card c-env">
          <a class="entry-thumb" href="#zone-env">
            <img class="asset-img" data-asset="zone-environmental-cover.png" src="../assets/showcase/zone-environmental-cover.png" alt="环境科学封面：相邻构筑物与水线标高" />
          </a>
          <div class="entry-body">
            <div class="entry-title" data-zh="💧 环境科学" data-en="💧 Environmental Science">💧 环境科学</div>
            <div class="entry-desc" data-zh="生成污水厂水力高程、厂区综合管网防碰撞、阀门井大样、暴雨调蓄演算与暖通/天正代理实体重建。" data-en="Generate WWTP hydraulic profiles, yard piping clash audits, valve vaults, storm routing, and HVAC/Tianzheng proxy reconstruction.">生成污水厂水力高程、厂区综合管网防碰撞、阀门井大样、暴雨调蓄演算与暖通/天正代理实体重建。</div>
            <div class="entry-actions">
              <a href="#zone-env" style="color:var(--env);" data-zh="看污水厂高程图 ↓" data-en="See WWTP Elevation Sheet ↓">看污水厂高程图 ↓</a>
              <a class="studio-link" data-zone="env" href="/studio?zone=env&amp;tab=envsci" style="color:var(--env);" data-zh="进入环境台 →" data-en="Env Studio →">进入环境台 →</a>
            </div>
          </div>
        </article>

        <article class="entry-card c-elec">
          <a class="entry-thumb" href="#zone-electrical">
            <img class="asset-img" data-asset="zone-electrical-cover.png" src="../assets/showcase/zone-electrical-cover.png" alt="电气工程封面：母线、主变与下游支路" />
          </a>
          <div class="entry-body">
            <div class="entry-title" data-zh="⚡ 电气工程" data-en="⚡ Electrical Engineering">⚡ 电气工程</div>
            <div class="entry-desc" data-zh="支持双母/分段/内桥/外桥/3/2断路器 6 种主接线自动排布、IEC 60909 短路校验与防跳二次图。" data-en="Generate 6 substation SLD topologies (double/bridge/3-2 breaker), IEC 60909 short-circuit checks, and DC anti-pumping schematics.">支持双母/分段/内桥/外桥/3/2断路器 6 种主接线自动排布、IEC 60909 短路校验与防跳二次图。</div>
            <div class="entry-actions">
              <a href="#zone-elec" style="color:var(--elec);" data-zh="看变电站主接线图 ↓" data-en="See Substation Main SLD ↓">看变电站主接线图 ↓</a>
              <a class="studio-link" data-zone="elec" href="/studio?zone=elec&amp;tab=sld" style="color:var(--elec);" data-zh="进入电气台 →" data-en="Elec Studio →">进入电气台 →</a>
            </div>
          </div>
        </article>
      </div>
    </section>

    <!-- ==================== INTERACTIVE BLUEPRINT HUD & STUDIO PROMPT LAUNCHER ==================== -->
    <section class="hero-stage">
      <div>
        <span class="zone-badge zb-mech" data-zh="✨ 网页交互体验 · 图层开关与指令直达" data-en="✨ Interactive Web Preview · Layer Toggles &amp; Studio Launcher">✨ 网页交互体验 · 图层开关与指令直达</span>
        <h2 style="font-size:22px;color:#fff;margin-top:8px;" data-zh="框选改图、图层切换与实时参数出图" data-en="Marquee Revision, Layer Toggling &amp; Parametric Drafting">框选改图、图层切换与实时参数出图</h2>
        <p style="font-size:13.5px;color:var(--muted);margin-top:4px;" data-zh="右侧可直接体验蓝图图层开关；选择下方任一专业典型任务即可带参数进入本地 Web Studio 实操：" data-en="Toggle real CAD layers on the right, or pick a representative task below to jump straight into the matching Studio tab:">右侧可直接体验蓝图图层开关；选择下方任一专业典型任务即可带参数进入本地 Web Studio 实操：</p>

        <div class="prompt-demo-box">
          <div class="prompt-chips">
            <span class="p-chip active" onclick="selectHeroPreset(0, this)" data-zh="⚙️ 法兰改孔 (Φ12→Φ16)" data-en="⚙️ Flange Resize (Φ12→Φ16)">⚙️ 法兰改孔 (Φ12→Φ16)</span>
            <span class="p-chip" onclick="selectHeroPreset(1, this)" data-zh="🌉 4×25m 桥梁图册" data-en="🌉 4×25m Bridge Album">🌉 4×25m 桥梁图册</span>
            <span class="p-chip" onclick="selectHeroPreset(2, this)" data-zh="💧 污水厂高程样图" data-en="💧 WWTP Elevation Sample">💧 污水厂高程样图</span>
            <span class="p-chip" onclick="selectHeroPreset(3, this)" data-zh="⚡ 110kV 变电主接线" data-en="⚡ 110kV Substation SLD">⚡ 110kV 变电主接线</span>
          </div>
          <div class="prompt-bar">
            <span id="heroPromptText">指令 &gt; 把右侧螺栓孔 #92 从 Φ12 扩孔至 Φ16，保持节圆 Φ102 与其余 5 孔不变</span>
            <a class="btn primary sm studio-link" id="heroTryBtn" href="/studio?zone=mech&amp;tab=revise" data-zh="进入对应工作台 →" data-en="Open in Studio →">进入对应工作台 →</a>
          </div>
        </div>
      </div>

      <div class="cad-hud">
        <div class="cad-hud-bar">
          <div class="hud-dots">
            <span class="hud-dot" style="background:#ef4444;"></span>
            <span class="hud-dot" style="background:#f59e0b;"></span>
            <span class="hud-dot" style="background:#10b981;"></span>
            <strong style="margin-left:6px;color:#e2e8f0;" data-zh="实时蓝图视窗 (点击图层开关)" data-en="Live Blueprint HUD (Toggle Layers)">实时蓝图视窗 (点击图层开关)</strong>
          </div>
          <div class="lyr-toggles">
            <span class="lyr-chip on" onclick="toggleHeroLayer('svgLyrOutline', this)">OUTLINE</span>
            <span class="lyr-chip on" onclick="toggleHeroLayer('svgLyrCenter', this)">CENTER</span>
            <span class="lyr-chip on" onclick="toggleHeroLayer('svgLyrDim', this)">DIM</span>
            <span class="lyr-chip on" onclick="toggleHeroLayer('svgLyrDiff', this)">🔴🟢 DIFF</span>
          </div>
        </div>
        <div class="cad-hud-stage">
          <svg viewBox="0 0 460 265" width="100%" height="100%" style="background:#ffffff;border:1px solid #cbd5e1;border-radius:6px;" onmousemove="updateHeroCoords(event, this)">
            <rect x="10" y="10" width="440" height="245" fill="none" stroke="#1e293b" stroke-width="1.6"/>
            <rect x="295" y="205" width="155" height="50" fill="#f8fafc" stroke="#1e293b" stroke-width="1"/>
            <line x1="295" y1="230" x2="450" y2="230" stroke="#1e293b" stroke-width="0.8"/>
            <text x="305" y="222" font-size="10" fill="#0f172a" font-weight="bold" data-zh="连接法兰盘 · FLG-2026" data-en="Connecting Flange · FLG-2026">连接法兰盘 · FLG-2026</text>
            <text x="305" y="245" font-size="9" fill="#475569">Scale 1:1  |  mm  |  PASSED</text>
            <g id="svgLyrCenter" stroke="#dc2626" stroke-width="0.9" stroke-dasharray="10,3,2,3" fill="none">
              <line x1="55" y1="132" x2="295" y2="132"/><line x1="175" y1="18" x2="175" y2="246"/><circle cx="175" cy="132" r="68"/>
            </g>
            <g id="svgLyrOutline" stroke="#0f172a" stroke-width="1.8" fill="none">
              <circle cx="175" cy="132" r="95"/><circle cx="175" cy="132" r="34"/>
              <circle cx="209" cy="73.1" r="8.5"/><circle cx="141" cy="73.1" r="8.5"/><circle cx="107" cy="132" r="8.5"/>
              <circle cx="141" cy="190.9" r="8.5"/><circle cx="209" cy="190.9" r="8.5"/>
            </g>
            <g id="svgLyrDiff">
              <circle cx="243" cy="132" r="8.5" fill="none" stroke="#ef4444" stroke-width="1.8" stroke-dasharray="4,3"/>
              <circle cx="243" cy="132" r="12" fill="rgba(16,185,129,0.12)" stroke="#10b981" stroke-width="2.4"/>
              <rect x="225" y="114" width="36" height="36" fill="none" stroke="#0284c7" stroke-width="1.2" stroke-dasharray="4,3"/>
              <line x1="255" y1="120" x2="306" y2="66" stroke="#10b981" stroke-width="1.6"/>
              <rect x="302" y="46" width="142" height="24" rx="5" fill="#0f172a"/>
              <text x="310" y="62" font-size="10" fill="#6ee7b7" font-weight="bold" data-zh="新孔 Φ16 (原 Φ12 红虚线)" data-en="New Φ16 (Old Φ12 Dashed)">新孔 Φ16 (原 Φ12 红虚线)</text>
            </g>
            <g id="svgLyrDim" stroke="#0369a1" stroke-width="1" fill="#0369a1" font-size="10">
              <line x1="80" y1="30" x2="270" y2="30"/><line x1="80" y1="26" x2="80" y2="132" stroke-width="0.6"/>
              <line x1="270" y1="26" x2="270" y2="132" stroke-width="0.6"/>
              <text x="156" y="26" stroke="none" font-weight="bold">Φ140 OD</text>
              <line x1="141" y1="132" x2="209" y2="132"/>
              <text x="161" y="127" stroke="none" font-weight="bold">Φ48</text>
            </g>
          </svg>
        </div>
        <div class="cad-hud-foot">
          <span id="heroCoordTxt">X: 51.0 mm, Y: 0.0 mm</span>
          <span style="color:#34d399;" data-zh="compare_untouched: 其余图元 0 误改 (OK)" data-en="compare_untouched: 0 collateral edits (OK)">compare_untouched: 其余图元 0 误改 (OK)</span>
        </div>
      </div>
    </section>

    <!-- ==================== ZONE 1: MECHANICAL DRAFTING (RESULT FIRST, EXPANDABLE PROCESS) ==================== -->
    <section class="zone-panel" id="zone-mech">
      <div class="zone-top">
        <div>
          <span class="zone-badge zb-mech" data-zh="专区 01 · 蓝色标记 · MECHANICAL DRAFTING" data-en="ZONE 01 · BLUE ACCENT · MECHANICAL DRAFTING">专区 01 · 蓝色标记 · MECHANICAL DRAFTING</span>
          <h2 style="font-size:23px;margin-top:6px;" data-zh="⚙️ 机械制图：零件/总装出图、三维建模与手术级局部改图" data-en="⚙️ Mechanical Drafting: 2D Parts/Assemblies, 3D Solids &amp; Surgical Revision">⚙️ 机械制图：零件/总装出图、三维建模与手术级局部改图</h2>
          <p style="color:var(--muted);font-size:13.5px;margin-top:4px;" data-zh="根据项目书、尺寸表或现有底图，生成国标/ISO 工程图、构建三维水密模型，或对指定图元执行零误伤修订。" data-en="Generate GB/ISO mechanical sheets, build watertight 3D STEP/GLB models, or apply zero-collateral revisions to selected CAD entities.">根据项目书、尺寸表或现有底图，生成国标/ISO 工程图、构建三维水密模型，或对指定图元执行零误伤修订。</p>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <a class="btn primary sm studio-link" data-zone="mech" href="/studio?zone=mech&amp;tab=mech2d" data-zh="二维零件与总装台 →" data-en="2D Drafting Tab →">二维零件与总装台 →</a>
          <a class="btn sm studio-link" data-zone="mech" href="/studio?zone=mech&amp;tab=model3d#viewer3d" data-zh="三维建模视口 →" data-en="3D Solid Viewport →">三维建模视口 →</a>
          <a class="btn sm studio-link" data-zone="mech" href="/studio?zone=mech&amp;tab=revise" data-zh="局部精改台 →" data-en="Surgical Revise Tab →">局部精改台 →</a>
        </div>
      </div>

      <div class="zone-grid">
        <div>
          <div class="feat-cards">
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--mech);">📐</div>
              <div>
                <h4 data-zh="二维零件图与装配图" data-en="2D Part &amp; Assembly Sheets">二维零件图与装配图</h4>
                <p data-zh="绘制法兰、阶梯轴、直齿轮、轴承透盖、带筋支座及夹具总装的正投影和剖视图，自动附加粗糙度 Ra、形位公差框与装配明细表。" data-en="Draft orthographic and sectioned views for flanges, stepped shafts, spur gears, bearing caps, and fixtures with surface finish Ra, GD&amp;T, and BOM tables.">绘制法兰、阶梯轴、直齿轮、轴承透盖、带筋支座及夹具总装的正投影和剖视图，自动附加粗糙度 Ra、形位公差框与装配明细表。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--mech);">🧊</div>
              <div>
                <h4 data-zh="三维建模与 3D→2D 投影联动" data-en="3D Watertight Modeling &amp; 2D Projection">三维建模与 3D→2D 投影联动</h4>
                <p data-zh="导出 STEP、STL 和 GLB。Windows 整合包还可连接已打开的 SOLIDWORKS，按工作树创建原生零件。" data-en="Export STEP, STL and GLB. The Windows bundle can also create parts in a running SOLIDWORKS session.">导出 STEP、STL 和 GLB。Windows 整合包还可连接已打开的 SOLIDWORKS，按工作树创建原生零件。</p>
                <!--SOLIDWORKS_LINK-->
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--mech);">✏️</div>
              <div>
                <h4 data-zh="点选/框选局部改图与红绿叠图" data-en="Marquee Local Revision &amp; Red/Green Diff">点选/框选局部改图与红绿叠图</h4>
                <p data-zh="原地拉框改孔径、加圆周孔阵、倒角/倒圆角或移标注，内置 compare_untouched 确保范围外图元零误伤。" data-en="Marquee-select features to resize holes, add bolt circles, chamfer/fillet corners, or move callouts with compare_untouched protection.">原地拉框改孔径、加圆周孔阵、倒角/倒圆角或移标注，内置 compare_untouched 确保范围外图元零误伤。</p>
              </div>
            </div>
          </div>

          <div class="io-strip">
            <div class="io-box">
              <strong data-zh="📥 输入资料" data-en="📥 REQUIRED INPUTS">📥 输入资料</strong>
              <span data-zh="零件尺寸、视图与公差要求（.md / .docx / .csv）；局部改图另需当前 DXF 底图及批注。" data-en="Dimensions, required views &amp; tolerances (.md / .docx / .csv); baseline DXF + comments for revisions.">零件尺寸、视图与公差要求（.md / .docx / .csv）；局部改图另需当前 DXF 底图及批注。</span>
            </div>
            <div class="io-box">
              <strong data-zh="📦 交付文件" data-en="📦 DELIVERABLES">📦 交付文件</strong>
              <span data-zh="可编辑 DXF、三维 STEP/GLB、PNG/SVG 预览、revised.dxf 红绿叠图与 acceptance-report.json。" data-en="Editable DXF, 3D STEP/GLB, PNG/SVG previews, revised.dxf Red/Green diff &amp; acceptance-report.json.">可编辑 DXF、三维 STEP/GLB、PNG/SVG 预览、revised.dxf 红绿叠图与 acceptance-report.json。</span>
            </div>
          </div>

          <div class="exit-bar">
            <strong style="color:#e2e8f0;" data-zh="案例出口：" data-en="Next Steps:">案例出口：</strong>
            <a class="doc-link" href="../examples/project_brief.md" data-zh="查看示例输入 (project_brief.md)" data-en="Sample Input (project_brief.md)">查看示例输入 (project_brief.md)</a> ·
            <a class="doc-link" href="../companion-skills/cad-2d-geometry/references/new-drawing-workflow.md" data-zh="二维出图指南" data-en="2D Drafting Guide">二维出图指南</a> ·
            <a class="doc-link" href="../references/solidworks-mcp.md" data-zh="三维与 SolidWorks" data-en="3D &amp; SolidWorks">三维与 SolidWorks</a> ·
            <a class="doc-link" href="../references/revision-tools.md" data-zh="局部修订指南" data-en="Revision Guide">局部修订指南</a>
          </div>
        </div>

        <div>
          <!-- Result-First Static Image -->
          <div class="showcase-window">
            <div class="sw-toolbar">
              <strong style="color:var(--mech);" data-zh="✅ 案例结果：连接法兰单孔 Φ12 → Φ16 红绿叠图与实测核验" data-en="✅ Result: Flange Hole Φ12 → Φ16 Red/Green Diff &amp; Measured Check">✅ 案例结果：连接法兰单孔 Φ12 → Φ16 红绿叠图与实测核验</strong>
              <div style="display:flex;gap:5px;">
                <button class="btn sm active" onclick="setZoneMedia('mechMainImg', 'demo-mechanical-revise-result.png', this)" data-zh="改孔叠图结果" data-en="Revision Diff">改孔叠图结果</button>
                <button class="btn sm" onclick="setZoneMedia('mechMainImg', 'jig-assembly-2d.png', this)" data-zh="夹具总装2D" data-en="2D Assembly">夹具总装2D</button>
                <a class="btn sm asset-href" data-asset="demo-mechanical-revise-result.png" href="../assets/showcase/demo-mechanical-revise-result.png" target="_blank" data-zh="原尺寸大图 ↗" data-en="Full Size ↗">原尺寸大图 ↗</a>
              </div>
            </div>
            <div class="sw-body">
              <img id="mechMainImg" class="asset-img" data-asset="demo-mechanical-revise-result.png" src="../assets/showcase/demo-mechanical-revise-result.png" alt="机械制图改孔结果叠图" />
            </div>
          </div>

          <!-- Action-Named Collapsible Process GIF -->
          <details class="proc-drawer">
            <summary data-zh="▶ 展开查看 Φ12 改为 Φ16 的改孔过程（6–9 秒实录动图）" data-en="▶ View the Φ12 → Φ16 Hole Revision Process (6–9s Animated GIF)">▶ 展开查看 Φ12 改为 Φ16 的改孔过程（6–9 秒实录动图）</summary>
            <div class="drawer-body">
              <img class="asset-img" data-asset="demo-mechanical-revise.gif" src="../assets/showcase/demo-mechanical-revise.gif" alt="机械制图局部改图过程动图" />
            </div>
          </details>
        </div>
      </div>
    </section>

    <!-- ==================== ZONE 2: CIVIL ENGINEERING (RESULT FIRST, EXPANDABLE PROCESS) ==================== -->
    <section class="zone-panel" id="zone-civil">
      <div class="zone-top">
        <div>
          <span class="zone-badge zb-civil" data-zh="专区 02 · 赭色标记 · CIVIL &amp; HIGHWAY BRIDGE" data-en="ZONE 02 · OCHRE ACCENT · CIVIL &amp; HIGHWAY BRIDGE">专区 02 · 赭色标记 · CIVIL &amp; HIGHWAY BRIDGE</span>
          <h2 style="font-size:23px;margin-top:6px;" data-zh="🌉 土木工程：公路 T 梁桥结构验算、22 张图册与道路路面断面" data-en="🌉 Civil Engineering: Highway Bridge Checks, 22-Sheet Album &amp; Pavement Sections">🌉 土木工程：公路 T 梁桥结构验算、22 张图册与道路路面断面</h2>
          <p style="color:var(--muted);font-size:13.5px;margin-top:4px;" data-zh="面向公路桥梁设计与市政道路工程，贯通结构验算、电算对账、22 张 A3 施工图册、Word 说明书及分层路面结构断面。" data-en="Covers highway T-girder bridges and municipal pavements from ULS/SLS checks and FEM cross-audits to 22-sheet A3 albums, Word reports, and hatched road sections.">面向公路桥梁设计与市政道路工程，贯通结构验算、电算对账、22 张 A3 施工图册、Word 说明书及分层路面结构断面。</p>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <a class="btn primary sm studio-link" data-zone="civil" href="/studio?zone=civil&amp;tab=bridge" data-zh="公路桥梁工作台 →" data-en="Bridge Workbench →">公路桥梁工作台 →</a>
          <a class="btn sm studio-link" data-zone="civil" href="/studio?zone=civil&amp;tab=pavement" data-zh="道路路面断面台 →" data-en="Pavement Section Tab →">道路路面断面台 →</a>
        </div>
      </div>

      <div class="zone-grid">
        <div>
          <div class="feat-cards">
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--civil);">🧮</div>
              <div>
                <h4 data-zh="公路桥梁计算与独立电算复核" data-en="Bridge ULS/SLS Analysis &amp; FEM Cross-Check">公路桥梁计算与独立电算复核</h4>
                <p data-zh="自动计算水文、横向分布、弯剪包络与三维钢束净距（拦截腹板越界）；提供桥梁博士/Midas 结果时按构件和工况逐项对照。" data-en="Computes hydrology, load distribution, M/V envelopes, and 3D tendon web clearance; compares item-by-item when Dr.Bridge/Midas FEM results are supplied.">自动计算水文、横向分布、弯剪包络与三维钢束净距（拦截腹板越界）；提供桥梁博士/Midas 结果时按构件和工况逐项对照。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--civil);">📚</div>
              <div>
                <h4 data-zh="22 张 A3 施工图册与 Word 说明书" data-en="22-Sheet A3 CAD Album &amp; Word Thesis">22 张 A3 施工图册与 Word 说明书</h4>
                <p data-zh="输出总说明、工程量表、总体立面/平面、2% 双坡横断面、钢束三维坐标、双柱墩与系梁详图，以及带三级目录的 .docx 论文和 300 DPI 计算图。" data-en="Outputs general notes, quantity schedules, elevation/plan, 2% crowned deck section, 3D tendon coordinates, pier/tie-beam details, .docx report, and 300-DPI figures.">输出总说明、工程量表、总体立面/平面、2% 双坡横断面、钢束三维坐标、双柱墩与系梁详图，以及带三级目录的 .docx 论文和 300 DPI 计算图。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--civil);">🛣️</div>
              <div>
                <h4 data-zh="道路路面结构分层断面图" data-en="Layered Road Pavement Cross-Sections">道路路面结构分层断面图</h4>
                <p data-zh="按面层、基层、底基层材料与厚度自动生成原生 HATCH 填充与精确尺寸标注的路面结构 DXF。" data-en="Generates layered DXF pavement sections with native HATCH patterns and true layer thickness annotations.">按面层、基层、底基层材料与厚度自动生成原生 HATCH 填充与精确尺寸标注的路面结构 DXF。</p>
              </div>
            </div>
          </div>

          <div class="gauge-grid">
            <div class="gauge-card">
              <div class="gauge-top"><span data-zh="1#边梁抗弯承载力 Md/Mu" data-en="Exterior Girder Flexure Md/Mu">1#边梁抗弯承载力 Md/Mu</span><span style="color:#34d399;">6461 / 9079 kN·m</span></div>
              <div class="gauge-track"><div class="gauge-fill" style="width:71%;"></div></div>
            </div>
            <div class="gauge-card">
              <div class="gauge-top"><span data-zh="支座截面抗剪 Vd/Vu" data-en="Support Section Shear Vd/Vu">支座截面抗剪 Vd/Vu</span><span style="color:#34d399;">1240 / 2032 kN</span></div>
              <div class="gauge-track"><div class="gauge-fill" style="width:61%;"></div></div>
            </div>
          </div>

          <div class="io-strip">
            <div class="io-box">
              <strong data-zh="📥 输入资料" data-en="📥 REQUIRED INPUTS">📥 输入资料</strong>
              <span data-zh="桥梁跨径、梁片数、截面与桩长参数（可附电算表）；或路宽、横坡与各结构层厚度。" data-en="Bridge span, girder count, section &amp; pile lengths (optional FEM tables); or road width, slope &amp; layer thicknesses.">桥梁跨径、梁片数、截面与桩长参数（可附电算表）；或路宽、横坡与各结构层厚度。</span>
            </div>
            <div class="io-box">
              <strong data-zh="📦 交付文件" data-en="📦 DELIVERABLES">📦 交付文件</strong>
              <span data-zh="22 张 A3 DXF + 书签合并 PDF、Word 说明书 (.docx)、300 DPI 计算插图、路面 DXF。" data-en="22 A3 DXFs + bookmarked PDF, Word thesis (.docx), 300-DPI figures, and pavement DXF.">22 张 A3 DXF + 书签合并 PDF、Word 说明书 (.docx)、300 DPI 计算插图、路面 DXF。</span>
            </div>
          </div>

          <div style="font-size:11.5px;line-height:1.5;color:#fde68a;background:rgba(245,158,11,0.11);border:1px solid rgba(245,158,11,0.38);border-radius:8px;padding:8px 11px;margin-bottom:10px;" data-zh="⚠️ 工程计算免责声明：本仓库桥梁水文、荷载横向分布、内力包络与配筋验算仅用于教学演示、毕业设计或方案初估对账，不可直接作为正式施工图设计依据；正式工程出图须经持证注册结构工程师采用独立商业软件复核签章。" data-en="⚠️ Engineering Disclaimer: Bridge hydraulic, load-distribution, and ULS/SLS checks in this repository are for educational, thesis, or preliminary cross-checking use only — NOT a formal construction design basis without licensed PE sign-off.">⚠️ 工程计算免责声明：本仓库桥梁水文、荷载横向分布、内力包络与配筋验算仅用于教学演示、毕业设计或方案初估对账，不可直接作为正式施工图设计依据；正式工程出图须经持证注册结构工程师采用独立商业软件复核签章。</div>

          <div class="exit-bar">
            <strong style="color:#e2e8f0;" data-zh="案例出口：" data-en="Next Steps:">案例出口：</strong>
            <a class="doc-link" href="../examples/bridge_3x30m_spec.json" data-zh="3×30m 独立桥梁算例 (bridge_3x30m_spec.json)" data-en="3×30m Standalone Bridge Input (bridge_3x30m_spec.json)">3×30m 独立桥梁算例 (bridge_3x30m_spec.json)</a> ·
            <a class="doc-link" href="../examples/pavement_structure_spec.json" data-zh="查看路面示例输入 (pavement_structure_spec.json)" data-en="Pavement Input (pavement_structure_spec.json)">查看路面示例输入 (pavement_structure_spec.json)</a> ·
            <a class="doc-link" href="../references/civil-bridge-engineering.md" data-zh="桥梁计算与图册指南" data-en="Bridge Album Guide">桥梁计算与图册指南</a> ·
            <a class="doc-link" href="../references/pavement-structure-cad.md" data-zh="道路路面指南" data-en="Pavement Guide">道路路面指南</a>
          </div>
        </div>

        <div>
          <!-- Result-First Static Bridge Sheet + Filmstrip -->
          <div class="showcase-window">
            <div class="sw-toolbar">
              <strong style="color:var(--civil);" id="civilViewerTitle" data-zh="✅ 案例结果：图 05 · 主梁标准横断面（2%双向横坡）" data-en="✅ Result: Sheet 05 · Standard T-Girder Deck Cross-Section">✅ 案例结果：图 05 · 主梁标准横断面（2%双向横坡）</strong>
              <a class="btn sm asset-href" id="civilFullLink" data-asset="bridge-05-cross-section-2d.png" href="../assets/showcase/bridge-05-cross-section-2d.png" target="_blank" data-zh="原尺寸大图 ↗" data-en="Full Size ↗">原尺寸大图 ↗</a>
            </div>
            <div class="sw-body">
              <img id="civilMainImg" class="asset-img" data-asset="bridge-05-cross-section-2d.png" src="../assets/showcase/bridge-05-cross-section-2d.png" alt="土木桥梁标准横断面成果图" />
            </div>
          </div>
          <div class="filmstrip">
            <div class="film-item active" onclick="switchCivilFilm('bridge-05-cross-section-2d.png', '✅ 案例结果：图 05 · 主梁标准横断面（2%双向横坡）', '✅ Result: Sheet 05 · Standard Deck Cross-Section', this)" data-zh="图05 横断面" data-en="Sheet 05">图05 横断面</div>
            <div class="film-item" onclick="switchCivilFilm('bridge-03-elevation-2d.png', '✅ 案例结果：图 03 · 桥型总体立面图 (1:400)', '✅ Result: Sheet 03 · General Elevation (1:400)', this)" data-zh="图03 立面" data-en="Sheet 03">图03 立面</div>
            <div class="film-item" onclick="switchCivilFilm('bridge-15-pier-general-2d.png', '✅ 案例结果：图 15 · 双柱式桥墩一般构造', '✅ Result: Sheet 15 · Double-Column Pier Layout', this)" data-zh="图15 桥墩" data-en="Sheet 15">图15 桥墩</div>
            <div class="film-item" onclick="switchCivilFilm('bridge-calc-figures-grid.png', '✅ 案例结果：论文与答辩 300 DPI 计算插图', '✅ Result: 300-DPI Thesis Calculation Figures', this)" data-zh="300DPI 计算图" data-en="300-DPI Figs">300DPI 计算图</div>
          </div>

          <!-- Action-Named Collapsible Process GIF -->
          <details class="proc-drawer">
            <summary data-zh="▶ 展开查看 03 立面 → 05 横断面 → 15 桥墩的图册导览过程（6–9 秒动图）" data-en="▶ View the Sheet 03 → 05 → 15 Bridge Album Tour Process (6–9s GIF)">▶ 展开查看 03 立面 → 05 横断面 → 15 桥墩的图册导览过程（6–9 秒动图）</summary>
            <div class="drawer-body">
              <img class="asset-img" data-asset="demo-civil-album.gif" src="../assets/showcase/demo-civil-album.gif" alt="土木桥梁施工图册导览动图" />
            </div>
          </details>
        </div>
      </div>
    </section>

    <!-- ==================== ZONE 3: ENVIRONMENTAL SCIENCE (RESULT FIRST, EXPANDABLE PROCESS) ==================== -->
    <section class="zone-panel" id="zone-env">
      <div class="zone-top">
        <div>
          <span class="zone-badge zb-env" data-zh="专区 03 · 绿色标记 · ENVIRONMENTAL &amp; HVAC" data-en="ZONE 03 · GREEN ACCENT · ENVIRONMENTAL &amp; HVAC">专区 03 · 绿色标记 · ENVIRONMENTAL &amp; HVAC</span>
          <span class="zone-badge zb-mech" style="margin-left:6px;" data-zh="高程+管综+暴雨调蓄已内置 · 特殊工艺流程图按项目定制" data-en="Elevation + Yard Clash + Storm Built-In · Custom PFD by Project">高程+管综+暴雨调蓄已内置 · 特殊工艺流程图按项目定制</span>
          <h2 style="font-size:23px;margin-top:6px;" data-zh="💧 环境科学：污水厂高程/综合管网防碰撞/暴雨调蓄与天正重建" data-en="💧 Environmental Science: WWTP Hydraulic Elevation Tour &amp; Custom Piping Revision">💧 环境科学：污水厂高程/综合管网防碰撞/暴雨调蓄与天正重建</h2>
          <p style="color:var(--muted);font-size:13.5px;margin-top:4px;" data-zh="覆盖污水厂水力及污泥高程、厂区综合管网三维交叉净距（GB 50014）、标准阀门井大样、暴雨调蓄演算与 GB/T 50114 暖通/天正代理实体重建（复杂加药工艺流程图支持项目定制）。" data-en="Covers WWTP hydraulic profiles, 3D yard piping vertical clearance (GB 50014), valve vault details, storm-surge routing, and GB/T 50114 HVAC / Tianzheng proxy reconstruction (special PFDs Custom by Project).">覆盖污水厂水力及污泥高程、厂区综合管网三维交叉净距（GB 50014）、标准阀门井大样、暴雨调蓄演算与 GB/T 50114 暖通/天正代理实体重建（复杂加药工艺流程图支持项目定制）。</p>
        </div>
        <a class="btn primary sm studio-link" data-zone="env" href="/studio?zone=env&amp;tab=envsci" data-zh="打开环境样图与底图台 →" data-en="Open Env Sample &amp; DXF Tab →">打开环境样图与底图台 →</a>
      </div>

      <div class="zone-grid">
        <div>
          <div class="feat-cards">
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--env);">🌊</div>
              <div>
                <h4><span data-zh="水力及污泥流程高程图" data-en="Hydraulic &amp; Sludge Elevation Sheet">水力及污泥流程高程图</span> <span class="st-pill st-pass" data-zh="已有样图 + 参数化生成" data-en="Sample Available + Parametric">已有样图 + 参数化生成</span></h4>
                <p data-zh="内置 1.3×10⁴ m³/d 公开样图导览，并支持按规模、构筑物标高与洪水位参数化生成 A3 水力及污泥高程 DXF（自动拦截重力流倒坡与尾水雍水）。" data-en="Includes the 1.3×10⁴ m³/d guided sample plus parametric A3 WWTP hydraulic &amp; sludge elevation DXF generation with gravity-backflow and floodwater checks.">内置 1.3×10⁴ m³/d 公开样图导览，并支持按规模、构筑物标高与洪水位参数化生成 A3 水力及污泥高程 DXF（自动拦截重力流倒坡与尾水雍水）。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--env);">🕳️</div>
              <div>
                <h4><span data-zh="厂区综合管网防碰撞与阀门井大样" data-en="Yard Piping Clash Audit &amp; Valve Vaults">厂区综合管网防碰撞与阀门井大样</span> <span class="st-pill st-pass" data-zh="参数化直出" data-en="Parametric Ready">参数化直出</span></h4>
                <p data-zh="自动生成 A3 厂区综合管网平面、检查井坐标表（J-01..J-N）、三维交叉管外壁净距校核（GB 50014 ≥0.15m）及标准圆形/矩形阀门井大样。" data-en="Generates A3 yard piping plans, manhole schedules (J-01..J-N), 3D crossing vertical-clearance checks (GB 50014 ≥0.15m), and valve vault details.">自动生成 A3 厂区综合管网平面、检查井坐标表（J-01..J-N）、三维交叉管外壁净距校核（GB 50014 ≥0.15m）及标准圆形/矩形阀门井大样。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--env);">🔥</div>
              <div>
                <h4><span data-zh="暴雨调蓄演算与暖通/天正底图重建" data-en="Storm Routing &amp; HVAC / Tianzheng Reconstruction">暴雨调蓄演算与暖通/天正底图重建</span> <span class="st-pill st-pass" data-zh="内置支持" data-en="Built-In">内置支持</span></h4>
                <p data-zh="支持外江高潮顶托耦合暴雨调蓄溢流演算、GB/T 50114 采暖系统斜轴测与材料表同源出图，以及天正 TArch/T20 ACAD_PROXY_ENTITY 墙窗柱解码重建。" data-en="Supports tidal storm-surge overflow routing, GB/T 50114 heating axonometrics/schedules, and Tianzheng ACAD_PROXY_ENTITY wall/opening reconstruction.">支持外江高潮顶托耦合暴雨调蓄溢流演算、GB/T 50114 采暖系统斜轴测与材料表同源出图，以及天正 TArch/T20 ACAD_PROXY_ENTITY 墙窗柱解码重建。</p>
              </div>
            </div>
          </div>

          <div class="io-strip">
            <div class="io-box">
              <strong data-zh="📥 输入资料" data-en="📥 REQUIRED INPUTS">📥 输入资料</strong>
              <span data-zh="确认的工艺顺序、构筑物编号、水位/池底/管底标高表；厂区管网与单体图（项目定制）另需总平底图与管井数据。" data-en="Confirmed process sequence, unit IDs, and elevation tables; yard piping &amp; tank plans (Custom by Project) require base DXF + manhole data.">确认的工艺顺序、构筑物编号、水位/池底/管底标高表；厂区管网与单体图（项目定制）另需总平底图与管井数据。</span>
            </div>
            <div class="io-box">
              <strong data-zh="📦 可查看成果与交付" data-en="📦 SAMPLE &amp; DELIVERABLES">📦 可查看成果与交付</strong>
              <span data-zh="公开全厂高程样图导览 + 上传既有给排水 DXF 底图执行局部批注修改与分级验收。" data-en="Guided full-plant WWTP elevation sample + existing water/wastewater DXF upload for local revision &amp; acceptance.">公开全厂高程样图导览 + 上传既有给排水 DXF 底图执行局部批注修改与分级验收。</span>
            </div>
          </div>

          <div class="exit-bar">
            <strong style="color:#e2e8f0;" data-zh="案例出口：" data-en="Next Steps:">案例出口：</strong>
            <a class="doc-link" href="../examples/wwtp_hydraulic_spec.json" data-zh="参数化污水厂示例 (wwtp_hydraulic_spec.json)" data-en="Parametric WWTP Spec (wwtp_hydraulic_spec.json)">参数化污水厂示例 (wwtp_hydraulic_spec.json)</a> ·
            <a class="asset-href" data-asset="municipal-elevation-2d.png" href="../assets/showcase/municipal-elevation-2d.png" target="_blank" data-zh="打开原尺寸高程样图 ↗" data-en="Open Full-Size WWTP Sample ↗">打开原尺寸高程样图 ↗</a> ·
            <a class="doc-link" href="../references/revision-tools.md" data-zh="底图局部修订指南" data-en="Local Revision Guide">底图局部修订指南</a> ·
            <a class="doc-link" href="../references/review-and-environment.md" data-zh="审图与环境指南" data-en="Review &amp; Environment Guide">审图与环境指南</a>
          </div>
        </div>

        <div>
          <!-- Result-First Static WWTP Elevation Sheet -->
          <div class="showcase-window">
            <div class="sw-toolbar">
              <strong style="color:var(--env);" data-zh="✅ 已有样图：1.3×10⁴ m³/d 污水厂全厂水力及污泥高程图" data-en="✅ Published Sample: 1.3×10⁴ m³/d WWTP Hydraulic &amp; Sludge Elevation">✅ 已有样图：1.3×10⁴ m³/d 污水厂全厂水力及污泥高程图</strong>
              <a class="btn sm asset-href" data-asset="municipal-elevation-2d.png" href="../assets/showcase/municipal-elevation-2d.png" target="_blank" data-zh="原尺寸全图 ↗" data-en="Full Sheet ↗">原尺寸全图 ↗</a>
            </div>
            <div class="sw-body">
              <img id="envMainImg" class="asset-img" data-asset="municipal-elevation-2d.png" src="../assets/showcase/municipal-elevation-2d.png" alt="污水厂全厂高程静态样图" />
            </div>
          </div>

          <div class="process-stepper">
            <div class="proc-node active" onclick="selectEnvNode(0, this)"><strong data-zh="① 格栅及提升泵房" data-en="① Screen &amp; Lift">① 格栅及提升泵房</strong><span data-zh="地面 ±0.00m" data-en="Ground ±0.00m">地面 ±0.00m</span></div>
            <div class="proc-node" onclick="selectEnvNode(1, this)"><strong data-zh="② 曝气沉砂池" data-en="② Grit Chamber">② 曝气沉砂池</strong><span data-zh="水面 +3.10m" data-en="WL +3.10m">水面 +3.10m</span></div>
            <div class="proc-node" onclick="selectEnvNode(2, this)"><strong data-zh="③ 改良 SBR 池" data-en="③ Modified SBR">③ 改良 SBR 池</strong><span>+2.70 / +1.20m</span></div>
            <div class="proc-node" onclick="selectEnvNode(3, this)"><strong data-zh="④ 混凝过滤消毒" data-en="④ Filter &amp; UV">④ 混凝过滤消毒</strong><span data-zh="水面 +1.95m" data-en="WL +1.95m">水面 +1.95m</span></div>
            <div class="proc-node" onclick="selectEnvNode(4, this)"><strong data-zh="⑤ 污泥浓缩脱水" data-en="⑤ Sludge Line">⑤ 污泥浓缩脱水</strong><span data-zh="泥线排泥闭环" data-en="Sludge Loop">泥线排泥闭环</span></div>
          </div>
          <div class="proc-readout" id="envNodeReadout">
            📍 ① 粗/细格栅及提升泵房：进水总管接入格栅渠，经潜污泵一次提升至后续重力流处理构筑物，核对进水管底标高与水泵扬程衔接。
          </div>

          <!-- Action-Named Collapsible Process GIF -->
          <details class="proc-drawer">
            <summary data-zh="▶ 展开查看主水线高亮 → 污泥线切换 → SBR 标高放大的导览过程（6–9 秒动图）" data-en="▶ View the Main Water Line → Sludge Line → SBR Elevation Zoom Tour (6–9s GIF)">▶ 展开查看主水线高亮 → 污泥线切换 → SBR 标高放大的导览过程（6–9 秒动图）</summary>
            <div class="drawer-body">
              <img class="asset-img" data-asset="demo-environmental-tour.gif" src="../assets/showcase/demo-environmental-tour.gif" alt="污水厂高程样图导览动图" />
            </div>
          </details>
        </div>
      </div>
    </section>

    <!-- ==================== ZONE 4: ELECTRICAL ENGINEERING (RESULT FIRST, EXPANDABLE PROCESS) ==================== -->
    <section class="zone-panel" id="zone-elec">
      <span id="zone-electrical" style="display:block;height:0;"></span>
      <div class="zone-top">
        <div>
          <span class="zone-badge zb-elec" data-zh="专区 04 · 紫色标记 · SUBSTATION ELECTRICAL SLD" data-en="ZONE 04 · PURPLE ACCENT · SUBSTATION ELECTRICAL SLD">专区 04 · 紫色标记 · SUBSTATION ELECTRICAL SLD</span>
          <h2 style="font-size:23px;margin-top:6px;" data-zh="⚡ 电气工程：变电站主接线图生成、标准符号标注与回路核对" data-en="⚡ Electrical Engineering: Substation Main SLD Generation, Symbols &amp; Bay Audit">⚡ 电气工程：变电站主接线图生成、标准符号标注与回路核对</h2>
          <p style="color:var(--muted);font-size:13.5px;margin-top:4px;" data-zh="根据高低压电压等级、母线制式、主变台数与进出线间隔清单，自动生成单线图并核对设备数量。" data-en="Automatically lay out single-line diagrams and verify bay/transformer counts from voltage levels, busbar schemes, and feeder lists.">根据高低压电压等级、母线制式、主变台数与进出线间隔清单，自动生成单线图并核对设备数量。</p>
        </div>
        <a class="btn primary sm studio-link" data-zone="elec" href="/studio?zone=elec&amp;tab=sld" data-zh="打开电气主接线工作台 →" data-en="Open Electrical SLD Tab →">打开电气主接线工作台 →</a>
      </div>

      <div class="zone-grid">
        <div>
          <div class="feat-cards">
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--elec);">⚡</div>
              <div>
                <h4 data-zh="6 大母线与接线拓扑自动排布" data-en="6 Substation Topologies Auto-Layout">6 大母线与接线拓扑自动排布</h4>
                <p data-zh="全面支持单母线、单母线分段、双母线（含母联）、内桥接线、外桥接线与 3/2 断路器接线，自动排布 500kV~10kV 各级母线与间隔。" data-en="Supports single-bus, sectionalized, double-bus, inner-bridge, outer-bridge, and 3/2 breaker topologies across 500kV–10kV.">全面支持单母线、单母线分段、双母线（含母联）、内桥接线、外桥接线与 3/2 断路器接线，自动排布 500kV~10kV 各级母线与间隔。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--elec);">🔌</div>
              <div>
                <h4 data-zh="标准一次设备符号与标题栏" data-en="Standard Primary Equipment Symbols &amp; Title Block">标准一次设备符号与标题栏</h4>
                <p data-zh="规范绘制断路器、隔离开关、双绕组主变、电压互感器 PT、避雷器与并联电容器组，自带标准图框标题栏。" data-en="Draws circuit breakers QF, disconnectors QS, two-winding transformers T, PTs, arresters, and shunt capacitor banks C with borders and title blocks.">规范绘制断路器、隔离开关、双绕组主变、电压互感器 PT、避雷器与并联电容器组，自带标准图框标题栏。</p>
              </div>
            </div>
            <div class="feat-card">
              <div class="feat-icon" style="color:var(--elec);">🔎</div>
              <div>
                <h4 data-zh="IEC 60909 短路校验 + 直流防跳二次原理图" data-en="IEC 60909 Short-Circuit + DC Anti-Pumping Schematic">IEC 60909 短路校验 + 直流防跳二次原理图</h4>
                <p data-zh="内置三相短路冲击电流/热稳定 (Ik'', ip, I²t) 与断路器开断校验，一键导出 DC110V/220V 合跳闸防跳二次原理图与端子排 DXF。" data-en="Computes IEC 60909 short-circuit peak/thermal stability (Ik'', ip, I²t), verifies breakers, and drafts DC anti-pumping secondary schematics &amp; terminal strips.">内置三相短路冲击电流/热稳定 (Ik'', ip, I²t) 与断路器开断校验，一键导出 DC110V/220V 合跳闸防跳二次原理图与端子排 DXF。</p>
              </div>
            </div>
          </div>

          <div class="io-strip">
            <div class="io-box">
              <strong data-zh="📥 输入资料" data-en="📥 REQUIRED INPUTS">📥 输入资料</strong>
              <span data-zh="高低压电压等级、母线形式、主变数量、进出线间隔名称与无功补偿组数。" data-en="HV/LV voltage levels, busbar scheme, transformer count, feeder bay names, and capacitor bank count.">高低压电压等级、母线形式、主变数量、进出线间隔名称与无功补偿组数。</span>
            </div>
            <div class="io-box">
              <strong data-zh="📦 交付文件" data-en="📦 DELIVERABLES">📦 交付文件</strong>
              <span data-zh="分层可编辑 DXF、矢量打印 PDF、网页无损 SVG 及 audit_sld 核对报告。" data-en="Layered editable DXF, vector printable PDF, lossless SVG, and audit_sld verification report.">分层可编辑 DXF、矢量打印 PDF、网页无损 SVG 及 audit_sld 核对报告。</span>
            </div>
          </div>

          <div class="exit-bar">
            <strong style="color:#e2e8f0;" data-zh="案例出口：" data-en="Next Steps:">案例出口：</strong>
            <a class="doc-link" href="../examples/electrical_sld_spec.json" data-zh="查看示例输入 (electrical_sld_spec.json)" data-en="Sample Input (electrical_sld_spec.json)">查看示例输入 (electrical_sld_spec.json)</a> ·
            <a class="doc-link" href="../references/electrical-main-sld.md" data-zh="电气主接线操作指南" data-en="Electrical Main SLD Guide">电气主接线操作指南</a>
          </div>
        </div>

        <div>
          <!-- Result-First Static SLD Sheet -->
          <div class="showcase-window">
            <div class="sw-toolbar">
              <strong style="color:var(--elec);" data-zh="✅ 案例结果：110kV/35kV 变电站电气主接线单线图" data-en="✅ Result: 110kV/35kV Substation Main Single-Line Diagram">✅ 案例结果：110kV/35kV 变电站电气主接线单线图</strong>
              <a class="btn sm asset-href" data-asset="electrical-sld-2d.png" href="../assets/showcase/electrical-sld-2d.png" target="_blank" data-zh="原尺寸主接线图 ↗" data-en="Full SLD Sheet ↗">原尺寸主接线图 ↗</a>
            </div>
            <div class="sw-body">
              <img id="elecMainImg" class="asset-img" data-asset="electrical-sld-2d.png" src="../assets/showcase/electrical-sld-2d.png" alt="110kV/35kV变电站电气主接线图静态结果" />
            </div>
          </div>

          <div class="sym-grid">
            <div class="sym-card">
              <svg viewBox="0 0 80 36" stroke="#c084fc" stroke-width="1.8" fill="none">
                <line x1="10" y1="18" x2="30" y2="18"/><line x1="50" y1="18" x2="70" y2="18"/>
                <line x1="30" y1="18" x2="48" y2="8"/><line x1="47" y1="14" x2="53" y2="22"/><line x1="47" y1="22" x2="53" y2="14"/>
              </svg>
              <span data-zh="断路器 QF" data-en="Breaker QF">断路器 QF</span>
            </div>
            <div class="sym-card">
              <svg viewBox="0 0 80 36" stroke="#38bdf8" stroke-width="1.8" fill="none">
                <line x1="10" y1="18" x2="30" y2="18"/><line x1="50" y1="18" x2="70" y2="18"/>
                <line x1="30" y1="18" x2="48" y2="9"/><line x1="50" y1="13" x2="50" y2="23"/>
              </svg>
              <span data-zh="隔离开关 QS" data-en="Isolator QS">隔离开关 QS</span>
            </div>
            <div class="sym-card">
              <svg viewBox="0 0 80 36" stroke="#34d399" stroke-width="1.8" fill="none">
                <line x1="8" y1="18" x2="24" y2="18"/><line x1="56" y1="18" x2="72" y2="18"/>
                <circle cx="34" cy="18" r="10"/><circle cx="46" cy="18" r="10"/>
              </svg>
              <span data-zh="双绕组主变 T" data-en="Transformer T">双绕组主变 T</span>
            </div>
            <div class="sym-card">
              <svg viewBox="0 0 80 36" stroke="#f59e0b" stroke-width="1.8" fill="none">
                <line x1="12" y1="18" x2="36" y2="18"/><line x1="36" y1="8" x2="36" y2="28"/>
                <line x1="43" y1="8" x2="43" y2="28"/><line x1="43" y1="18" x2="66" y2="18"/>
              </svg>
              <span data-zh="补偿电容器 C" data-en="Capacitor C">补偿电容器 C</span>
            </div>
          </div>

          <!-- Action-Named Collapsible Process GIF -->
          <details class="proc-drawer">
            <summary data-zh="▶ 展开查看从间隔清单生成单线图并放大接点的过程（6–9 秒动图）" data-en="▶ View the Bay Schedule → SLD Generation &amp; Junction Zoom Process (6–9s GIF)">▶ 展开查看从间隔清单生成单线图并放大接点的过程（6–9 秒动图）</summary>
            <div class="drawer-body">
              <img class="asset-img" data-asset="demo-electrical-sld.gif" src="../assets/showcase/demo-electrical-sld.gif" alt="变电站电气主接线图生成动图" />
            </div>
          </details>
        </div>
      </div>
    </section>

    <!-- ==================== INTERACTIVE TIERED ACCEPTANCE SIMULATOR ==================== -->
    <section class="sim-panel" id="acceptance-sim">
      <div>
        <span class="zone-badge zb-mech" data-zh="UNIFIED TIERED ACCEPTANCE · CLI / MCP / STUDIO 同源" data-en="UNIFIED TIERED ACCEPTANCE · SHARED ACROSS CLI / MCP / STUDIO">UNIFIED TIERED ACCEPTANCE · CLI / MCP / STUDIO 同源</span>
        <h2 style="font-size:21px;margin-top:6px;" data-zh="🛡️ 统一分级验收与公开反例交互演练台" data-en="🛡️ Unified Tiered Acceptance &amp; Public Counterexample Simulator">🛡️ 统一分级验收与公开反例交互演练台</h2>
        <p style="color:var(--muted);font-size:13px;margin-top:3px;" data-zh="点击下方不同交付档位或高危工程反例，实时查看同一份验收引擎如何判定通过、失败、待确认及缺失证据：" data-en="Select a verification tier or public engineering counterexample below to inspect passed, failed, and pending checks plus missing evidence:">点击下方不同交付档位或高危工程反例，实时查看同一份验收引擎如何判定通过、失败、待确认及缺失证据：</p>
      </div>

      <div class="sim-tabs">
        <button class="btn sm active" onclick="renderAccScenario('light_ok', this)" data-zh="🟢 日常改图 (light 档)" data-en="🟢 Daily Revision (light)">🟢 日常改图 (light 档)</button>
        <button class="btn sm" onclick="renderAccScenario('delivery_ok', this)" data-zh="📦 正式交付 (delivery 档 · 原生CAD)" data-en="📦 Native Sign-Off (delivery · CAD)">📦 正式交付 (delivery 档 · 原生CAD)</button>
        <button class="btn sm" onclick="renderAccScenario('opensource_ok', this)" data-zh="🌐 无CAD开源交付 (opensource · .ctb)" data-en="🌐 Headless Vector Delivery (opensource · .ctb)">🌐 无CAD开源交付 (opensource · .ctb)</button>
        <button class="btn sm" onclick="renderAccScenario('case_fake_dim', this)" data-zh="🚨 反例01：标注正确但几何错误" data-en="🚨 Case 01: Fake Dimension Text">🚨 反例01：标注正确但几何错误</button>
        <button class="btn sm" onclick="renderAccScenario('case_collateral', this)" data-zh="🚨 反例02：局部修改误伤邻孔" data-en="🚨 Case 02: Collateral Entity Edit">🚨 反例02：局部修改误伤邻孔</button>
        <button class="btn sm" onclick="renderAccScenario('case_stale_hash', this)" data-zh="🚨 反例03：改图后沿用旧验收" data-en="🚨 Case 03: Stale Sign-Off Hash">🚨 反例03：改图后沿用旧验收</button>
      </div>

      <div class="sim-grid">
        <div class="acc-list" id="accSimList"></div>
        <div class="code-box">
          <div class="code-head">
            <strong style="font-size:12px;color:#7dd3fc;" data-zh="复现 CLI 命令 (点击一键复制)" data-en="Reproducible CLI Command (Click to Copy)">复现 CLI 命令 (点击一键复制)</strong>
            <button class="btn sm" onclick="copyTextById('accCmdCode', this)" data-zh="📋 复制命令" data-en="📋 Copy">📋 复制命令</button>
          </div>
          <pre class="code-pre" id="accCmdCode"></pre>
        </div>
      </div>
    </section>

    <!-- ==================== QUICK START & CONCLUDING THREE ACTION EXITS ==================== -->
    <section id="quick-start" style="scroll-margin-top:70px;">
      <span id="launch-local-studio" style="display:block;height:0;"></span>
      <div style="margin-bottom:14px;">
        <h2 style="font-size:22px;color:#fff;" data-zh="快速开始：启动本地 Studio、复现示例与配置 MCP" data-en="Quick Start: Launch Local Studio, Reproduce Examples &amp; Configure MCP">快速开始：启动本地 Studio、复现示例与配置 MCP</h2>
        <p style="font-size:13.5px;color:var(--muted);margin-top:3px;" data-zh="从浏览工程样图到自己动手出图与审改，按需选择以下三种接入方式：" data-en="Move from inspecting engineering samples to drafting and revising your own sheets via Web Studio, CLI, or MCP:">从浏览工程样图到自己动手出图与审改，按需选择以下三种接入方式：</p>
      </div>

      <div class="code-box" style="margin-bottom:18px;">
        <div class="code-head">
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button class="btn sm active" id="tabBtnOne" onclick="switchInstallTab('oneline', this)" data-zh="⚡ 一行安装 Skill / uvx" data-en="⚡ One-Line Install / uvx">⚡ 一行安装 Skill / uvx</button>
            <a class="btn primary sm studio-link" id="quickOpenStudio" href="/studio?zone=all&amp;tab=mech2d" data-zh="🛠️ 打开 CAD Studio" data-en="🛠️ Open CAD Studio">🛠️ 打开 CAD Studio</a>
            <button class="btn sm" id="tabBtnWeb" onclick="switchInstallTab('web', this)" data-zh="查看启动命令" data-en="Show launch commands">查看启动命令</button>
            <button class="btn sm" id="tabBtnCli" onclick="switchInstallTab('cli', this)" data-zh="🧪 复现公开示例" data-en="🧪 Reproduce Examples">🧪 复现公开示例</button>
            <button class="btn sm" id="tabBtnMcp" onclick="switchInstallTab('mcp', this)" data-zh="🔌 配置 MCP 智能体" data-en="🔌 Configure MCP">🔌 配置 MCP 智能体</button>
          </div>
          <button class="btn sm" onclick="copyTextById('installCodePre', this)" data-zh="📋 复制命令" data-en="📋 Copy">📋 复制命令</button>
        </div>
        <pre class="code-pre" id="installCodePre"># 1) 一行安装 Skill 到 Claude Code / Cursor / Codex / Antigravity
npx skills add XiaoGuai23/cad-operations-skill

# 2) 免克隆直接运行 CLI / Web Studio (uvx)
uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill mcp-http --port 8765</pre>
      </div>

      <div class="final-exits">
        <div class="exit-card">
          <h3 data-zh="🧪 复现示例" data-en="🧪 Reproduce Examples">🧪 复现示例</h3>
          <p data-zh="运行 3 组公开可复现审图反例与电气/路面/桥梁示例输入，验证真实输出。" data-en="Run the 3 public regression counterexamples and electrical/pavement/bridge sample specs.">运行 3 组公开可复现审图反例与电气/路面/桥梁示例输入，验证真实输出。</p>
          <div><a class="btn sm doc-link" href="../examples/public-regressions/README.md" data-zh="打开公开示例说明 →" data-en="Open Example Suite →">打开公开示例说明 →</a></div>
        </div>
        <div class="exit-card">
          <h3 data-zh="🛠️ 启动 Studio" data-en="🛠️ Launch Studio">🛠️ 启动 Studio</h3>
          <p data-zh="在浏览器画布点选/框选图元、切换图层、查看红绿叠图并导出 DXF/STEP/PDF。" data-en="Marquee-select CAD entities, toggle layers, inspect Red/Green diffs, and export DXF/STEP/PDF.">在浏览器画布点选/框选图元、切换图层、查看红绿叠图并导出 DXF/STEP/PDF。</p>
          <div><a class="btn primary sm studio-link" href="/studio?zone=all&amp;tab=mech2d" data-zh="立即进入工作台 →" data-en="Enter Web Studio →">立即进入工作台 →</a></div>
        </div>
        <div class="exit-card">
          <h3 data-zh="🔌 配置 MCP" data-en="🔌 Configure MCP">🔌 配置 MCP</h3>
          <p data-zh="通过 stdio 或 Streamable HTTP 将全部受控 CAD 工具接入 Claude Code、Codex 与 Antigravity。" data-en="Connect all validated CAD tools to Claude Code, Codex, Cursor, and Antigravity via MCP.">通过 stdio 或 Streamable HTTP 将全部受控 CAD 工具接入 Claude Code、Codex 与 Antigravity。</p>
          <div><a class="btn sm doc-link" href="../references/mcp-server-guide.md" data-zh="查看 MCP 接入指南 →" data-en="Read MCP Guide →">查看 MCP 接入指南 →</a></div>
        </div>
      </div>
    </section>
  </main>

  <footer>
    MIT License · <b>CAD Operations Skill</b> · 机械、土木、环保与电气 CAD 出图和改图 · Mechanical, civil, environmental and electrical CAD drafting and revision
  </footer>

  <script>
    const INITIAL_LANG = "zh";
    const ON_LOCAL_SERVER = (
      window.location.protocol.startsWith("http") &&
      !window.location.hostname.endsWith("github.io") &&
      window.location.hostname !== "t3-page.localhost"
    );
    const ON_GITHUB_PAGES = window.location.hostname.endsWith("github.io");
    const GH_REPO_BASE = "https://github.com/XiaoGuai23/cad-operations-skill";
    const GH_RAW_SHOWCASE = "https://raw.githubusercontent.com/XiaoGuai23/cad-operations-skill/main/assets/showcase";
    const ASSET_PREFIX = ON_LOCAL_SERVER
      ? "/assets/showcase"
      : (ON_GITHUB_PAGES ? GH_RAW_SHOWCASE : "../assets/showcase");

    if (!ON_LOCAL_SERVER) {
      document.querySelectorAll("a.studio-link").forEach(a => {
        a.href = `${GH_REPO_BASE}#launch-local-studio`;
        a.dataset.zh = a.id === "quickOpenStudio" || a.id === "btnTopStudio"
          ? "📖 查看 CAD Studio 启动说明" : a.dataset.zh.replace(/\s*→$/, "") + " · 启动说明";
        a.dataset.en = a.id === "quickOpenStudio" || a.id === "btnTopStudio"
          ? "📖 CAD Studio launch guide" : a.dataset.en.replace(/\s*→$/, "") + " · Launch guide";
      });
      if (ON_GITHUB_PAGES) {
        document.querySelectorAll("a.doc-link").forEach(a => {
          const raw = a.getAttribute("href") || "";
          if (raw.startsWith("../")) {
            a.href = `${GH_REPO_BASE}/blob/main/${raw.slice(3)}`;
          }
        });
        document.querySelectorAll("img.asset-img").forEach(img => {
          const asset = img.getAttribute("data-asset");
          if (asset) {
            img.src = `${ASSET_PREFIX}/${asset}`;
          }
        });
        document.querySelectorAll("a.asset-href").forEach(a => {
          const asset = a.getAttribute("data-asset");
          if (asset) {
            a.href = `${ASSET_PREFIX}/${asset}`;
          }
        });
      }
    }

    const HERO_PRESETS = [
      {
        zh: "指令 > 把右侧螺栓孔 #92 从 Φ12 扩孔至 Φ16，保持节圆 Φ102 与其余 5 孔不变",
        en: "Prompt > Resize right bolt hole #92 from Φ12 to Φ16 while keeping BCD Φ102 & other 5 holes untouched",
        studioHref: "/studio?zone=mech&tab=revise"
      },
      {
        zh: "指令 > 生成 4×25m 预应力混凝土 T 梁桥 22 张 A3 施工图册 + 带书签合并 PDF + Word 说明书",
        en: "Prompt > Generate 4×25m PC T-girder bridge 22-sheet A3 album + bookmarked PDF + Word report",
        studioHref: "/studio?zone=civil&tab=bridge"
      },
      {
        zh: "导览 > 查看 1.3×10⁴ m³/d 污水厂水力及污泥高程样图（主水线/污泥线同图表达，其余图种按项目定制）",
        en: "Tour > Inspect 1.3×10⁴ m³/d WWTP hydraulic & sludge elevation sample (other sheets Custom by Project)",
        studioHref: "/studio?zone=env&tab=envsci"
      },
      {
        zh: "指令 > 生成 110kV/35kV 单母分段变电站主接线图，配置 2 台主变与 4 回低压出线并核对数量",
        en: "Prompt > Generate 110kV/35kV sectionalized substation SLD with 2 transformers & 4 LV feeders",
        studioHref: "/studio?zone=elec&tab=sld"
      }
    ];
    let curHeroPresetIdx = 0;
    let curAccScenarioKey = "light_ok";
    let curEnvNodeIdx = 0;
    let curCivilTitlePair = [
      "✅ 案例结果：图 05 · 主梁标准横断面（2%双向横坡）",
      "✅ Result: Sheet 05 · Standard T-Girder Deck Cross-Section"
    ];

    function selectHeroPreset(idx, el) {
      curHeroPresetIdx = idx;
      document.querySelectorAll(".p-chip").forEach(c => c.classList.remove("active"));
      if (el) el.classList.add("active");
      const p = HERO_PRESETS[idx];
      document.getElementById("heroPromptText").textContent = curLang === "en" ? p.en : p.zh;
      const tryBtn = document.getElementById("heroTryBtn");
      if (tryBtn && ON_LOCAL_SERVER) {
        tryBtn.href = p.studioHref;
      }
    }
    function toggleHeroLayer(layerId, chipEl) {
      const g = document.getElementById(layerId);
      if (!g) return;
      const hidden = g.style.display === "none";
      g.style.display = hidden ? "inline" : "none";
      chipEl.classList.toggle("on", hidden);
    }
    function updateHeroCoords(ev, svgEl) {
      const rect = svgEl.getBoundingClientRect();
      const svgX = ((ev.clientX - rect.left) / rect.width) * 460;
      const svgY = ((ev.clientY - rect.top) / rect.height) * 265;
      const wx = ((svgX - 175) * 0.75).toFixed(1);
      const wy = ((132 - svgY) * 0.75).toFixed(1);
      document.getElementById("heroCoordTxt").textContent = `X: ${wx} mm, Y: ${wy} mm`;
    }

    function setZoneMedia(imgId, assetFile, btnEl) {
      const img = document.getElementById(imgId);
      if (img) {
        img.dataset.asset = assetFile;
        img.src = `${ASSET_PREFIX}/${assetFile}`;
      }
      const scope = (img && img.closest(".showcase-window")) || (btnEl && btnEl.closest(".showcase-window")) || (btnEl && btnEl.parentElement);
      if (scope) {
        scope.querySelectorAll("a.asset-href").forEach(a => {
          a.dataset.asset = assetFile;
          a.href = `${ASSET_PREFIX}/${assetFile}`;
        });
      }
      if (btnEl && btnEl.parentElement) {
        Array.from(btnEl.parentElement.children).forEach(b => {
          if (b.tagName === "BUTTON") b.classList.remove("active");
        });
        btnEl.classList.add("active");
      }
    }

    function switchCivilFilm(assetFile, titleZh, titleEn, itemEl) {
      setZoneMedia("civilMainImg", assetFile, null);
      const fullLink = document.getElementById("civilFullLink");
      if (fullLink) {
        fullLink.dataset.asset = assetFile;
        fullLink.href = `${ASSET_PREFIX}/${assetFile}`;
      }
      curCivilTitlePair = [titleZh, titleEn];
      document.getElementById("civilViewerTitle").textContent = curLang === "en" ? titleEn : titleZh;
      document.querySelectorAll(".film-item").forEach(x => x.classList.remove("active"));
      if (itemEl) itemEl.classList.add("active");
    }

    const ENV_NODE_NOTES = [
      {
        zh: "📍 ① 粗/细格栅及提升泵房：进水总管接入格栅渠，经潜污泵一次提升至后续重力流处理构筑物，核对进水管底标高与水泵扬程衔接。",
        en: "📍 ① Bar Screen & Lift Pump Station: Raw influent enters screen channels and lifts once to downstream gravity-flow units; checks invert & pump head."
      },
      {
        zh: "📍 ② 曝气沉砂池（设计水面 +3.10m）：去除砂粒与油脂，出水按重力流进入改良 SBR 生化反应池。",
        en: "📍 ② Aerated Grit Chamber (Design WL +3.10m): Removes grit and grease before gravity flow into the modified SBR biological basins."
      },
      {
        zh: "📍 ③ 改良 SBR 反应池（最高水位 +2.70m / 最低水位 +1.20m / 池底 -3.30m）：核心生化脱氮除磷构筑物，滗水器间歇排水并设剩余污泥排泥管。",
        en: "📍 ③ Modified SBR Basin (Max WL +2.70m / Min WL +1.20m / Floor -3.30m): Biological N/P removal with decanter effluent & waste sludge draw-off."
      },
      {
        zh: "📍 ④ 混凝沉淀及精密过滤 + 紫外消毒（水面 +1.95m → 受纳水体）：深度除磷与悬浮物截留，尾水达标排放。",
        en: "📍 ④ Coagulation Filtration + UV Disinfection (WL +1.95m → Receiving Water): Tertiary phosphorus & SS polishing prior to discharge."
      },
      {
        zh: "📍 ⑤ 污泥重力浓缩 → 贮泥池 → 污泥脱水机房：独立污泥高程闭环线（橙色虚线表达），上清液回流至进水泵房。",
        en: "📍 ⑤ Gravity Thickener → Sludge Holding → Dewatering Building: Dedicated sludge elevation line with supernatant return loop to lift station."
      }
    ];
    function selectEnvNode(idx, nodeEl) {
      curEnvNodeIdx = idx;
      document.querySelectorAll(".proc-node").forEach(n => n.classList.remove("active"));
      if (nodeEl) nodeEl.classList.add("active");
      const note = ENV_NODE_NOTES[idx];
      document.getElementById("envNodeReadout").textContent = curLang === "en" ? note.en : note.zh;
    }

    const ACC_SCENARIOS = {
      light_ok: {
        cmd: `python -m cad_skill_core.cli acceptance output/revised.dxf \\\n  --tier light --baseline output/baseline.dxf --authorized-handle 92 --json`,
        rows: [
          ["审查与验收记录哈希时效 (artifact_hash_freshness)", "Artifact & Sign-Off Hash Freshness (artifact_hash_freshness)", "passed", "PASSED", "SHA-256 与最新改图记录完全一致", "Target DXF SHA-256 matches revision record"],
          ["几何结构与标注真值核验 (geometry_and_dimension_truth)", "Geometry & Dimension Truth (geometry_and_dimension_truth)", "passed", "PASSED", "DXF 重开 0 错误，标注数值等于真实几何", "DXF reopen 0 errors; displayed dimensions match geometry"],
          ["局部修改范围隔离保护 (modification_scope_untouched)", "Untouched Modification Scope (modification_scope_untouched)", "passed", "PASSED", "仅授权句柄 #92 变更，其余图元 0 误伤", "Only authorized handle #92 changed; 0 collateral edits"],
          ["跨图配合尺寸物理实测 (cross_drawing_set_consistency)", "Cross-Sheet Mating Measurement (cross_drawing_set_consistency)", "passed", "PASSED", "上下游配合孔径实测偏差 0.000 mm", "Mating bore/shaft deviation 0.000 mm"],
          ["哈希绑定批注账本核验 (comment_ledger_verification)", "Hash-Bound Comment Ledger (comment_ledger_verification)", "passed", "PASSED", "全部有效审图批注断言已核销", "All review assertions verified"],
          ["正式 DWG/PDF 原生交付证据 (formal_dwg_pdf_delivery)", "Formal Native DWG/PDF Evidence (formal_dwg_pdf_delivery)", "pend", "PENDING", "light 档免跑；待补: dwg_reopen, editability, dxf_readback, pdf_replot", "Optional in light tier; lists 4 native delivery evidences"]
        ]
      },
      delivery_ok: {
        cmd: `python -m cad_skill_core.cli acceptance output/drawing.dxf \\\n  --tier delivery --driver autocad --fail-on-pending --out output/acceptance-report.json --json`,
        rows: [
          ["审查与验收记录哈希时效 (artifact_hash_freshness)", "Artifact & Sign-Off Hash Freshness (artifact_hash_freshness)", "passed", "PASSED", "DXF / DWG / PDF 三件套 SHA-256 全链路锁定", "DXF / DWG / PDF SHA-256 digests locked end-to-end"],
          ["几何结构与标注真值核验 (geometry_and_dimension_truth)", "Geometry & Dimension Truth (geometry_and_dimension_truth)", "passed", "PASSED", "原生关联标注无炸开、无文字篡改", "Associative dimensions intact with zero text overrides"],
          ["局部修改范围隔离保护 (modification_scope_untouched)", "Untouched Modification Scope (modification_scope_untouched)", "passed", "PASSED", "非目标图元快照 100% 一致", "Untouched entity snapshot 100% identical"],
          ["正式 DWG/PDF 原生交付证据 (formal_dwg_pdf_delivery)", "Formal Native DWG/PDF Evidence (formal_dwg_pdf_delivery)", "passed", "PASSED", "保存重开 0 错误 + 隔离副本可编辑 + DXF 回读等价 + 多页 PDF 独立重打逐页一致", "Reopen audit + disposable editability + DXF readback + multi-page PDF replot"]
        ]
      },
      opensource_ok: {
        cmd: `python -m cad_skill_core.cli acceptance output/drawing.dxf \\\n  --tier delivery --driver opensource --ctb gb-standard.ctb --json`,
        rows: [
          ["审查与验收记录哈希时效 (artifact_hash_freshness)", "Artifact & Sign-Off Hash Freshness (artifact_hash_freshness)", "passed", "PASSED", "无商业 CAD 环境下 DXF / 矢量 PDF 哈希全链路锁定", "DXF & vector PDF SHA-256 digests locked without commercial CAD"],
          ["几何结构与标注真值核验 (geometry_and_dimension_truth)", "Geometry & Dimension Truth (geometry_and_dimension_truth)", "passed", "PASSED", "ezdxf 独立审计 0 错误，关联尺寸真值一致", "ezdxf audit 0 errors; associative dimension truth verified"],
          ["开源双引擎矢量 PDF 闭环交付 (formal_dwg_pdf_delivery)", "Open-Source Dual-Engine Vector PDF Delivery (formal_dwg_pdf_delivery)", "passed", "PASSED", "应用 gb-standard.ctb 线宽样式，双独立渲染引擎逐页像素/墨迹对账通过", "Applied gb-standard.ctb plot style; dual-engine independent vector PDF replot compare passed"]
        ]
      },
      case_fake_dim: {
        cmd: `cd examples/public-regressions/case-01-fake-dim-wrong-geometry\npython -m cad_skill_core.cli acceptance inputs/faulty_plate.dxf \\\n  --tier light --manifest inputs/drawing-set.json --json`,
        rows: [
          ["几何结构与标注真值核验 (geometry_and_dimension_truth)", "Geometry & Dimension Truth (geometry_and_dimension_truth)", "failed", "FAILED", "拦截篡改标注：文字显示 100 / Φ20，但定义点与圆孔真实几何为 85 / Φ16！", "Blocked fake text override: label says 100 / Φ20 but true geometry is 85 / Φ16!"],
          ["跨图配合尺寸物理实测 (cross_drawing_set_consistency)", "Cross-Sheet Mating Measurement (cross_drawing_set_consistency)", "failed", "FAILED", "拦截跨图失配：配合轴颈实测 Φ20.0 mm vs 底板孔实测 Φ16.0 mm！", "Blocked cross-sheet mismatch: mating shaft Φ20.0 mm vs plate bore Φ16.0 mm!"],
          ["正式 DWG/PDF 原生交付证据 (formal_dwg_pdf_delivery)", "Formal Native DWG/PDF Evidence (formal_dwg_pdf_delivery)", "pend", "PENDING", "因前置几何真值失败已阻断交付", "Blocked because upstream geometry truth check failed"]
        ]
      },
      case_collateral: {
        cmd: `cd examples/public-regressions/case-02-collateral-entity-damage\npython -m cad_skill_core.cli acceptance inputs/faulty_collateral.dxf \\\n  --tier light --baseline inputs/baseline.dxf --authorized-handle 93 --json`,
        rows: [
          ["几何结构与标注真值核验 (geometry_and_dimension_truth)", "Geometry & Dimension Truth (geometry_and_dimension_truth)", "passed", "PASSED", "DXF 语法与图元结构合法", "DXF syntax and entity structure valid"],
          ["局部修改范围隔离保护 (modification_scope_untouched)", "Untouched Modification Scope (modification_scope_untouched)", "failed", "FAILED", "拦截越界误伤：仅授权改左孔，却检测到右侧定位销孔被平移 6mm 且中心基准线被删！", "Blocked collateral damage: unauthorized +6mm shift on right dowel hole & deleted centerline!"]
        ]
      },
      case_stale_hash: {
        cmd: `cd examples/public-regressions/case-03-stale-acceptance-after-edit\npython -m cad_skill_core.cli acceptance inputs/faulty_mutated_after_signoff.dxf \\\n  --tier light --ledger inputs/comment-ledger.json --prior-acceptance inputs/prior-acceptance-report.json --json`,
        rows: [
          ["审查与验收记录哈希时效 (artifact_hash_freshness)", "Artifact & Sign-Off Hash Freshness (artifact_hash_freshness)", "failed", "FAILED", "STALE_ACCEPTANCE_HASH_MISMATCH：图纸主孔由 R12 私改为 R9.5，旧验收结论自动作废！", "STALE_ACCEPTANCE_HASH_MISMATCH: bore mutated R12->R9.5 after sign-off; prior report invalidated!"],
          ["哈希绑定批注账本核验 (comment_ledger_verification)", "Hash-Bound Comment Ledger (comment_ledger_verification)", "failed", "FAILED", "批注账本绑定的 drawing_sha256 与当前文件不符，拒绝沿用旧签字记录！", "Ledger drawing_sha256 mismatches current DXF; stale sign-off rejected!"]
        ]
      }
    };

    function renderAccScenario(key, btnEl) {
      curAccScenarioKey = key;
      if (btnEl) {
        document.querySelectorAll(".sim-tabs .btn").forEach(b => b.classList.remove("active"));
        btnEl.classList.add("active");
      }
      const sc = ACC_SCENARIOS[key];
      document.getElementById("accCmdCode").textContent = sc.cmd;
      const clsMap = { passed: "st-pass", failed: "st-fail", pend: "st-pend" };
      const en = curLang === "en";
      document.getElementById("accSimList").innerHTML = sc.rows.map(([tZh, tEn, kind, badge, dZh, dEn]) => `
        <div class="acc-row">
          <div>
            <div style="font-weight:700;color:#f8fafc;">${en ? tEn : tZh}</div>
            <div style="font-size:11.5px;color:var(--muted);margin-top:2px;">${en ? dEn : dZh}</div>
          </div>
          <span class="st-pill ${clsMap[kind]}">${badge}</span>
        </div>
      `).join("");
    }

    const INSTALL_SNIPPETS = {
      oneline: `# 1) One-line Skill install for Claude Code / Cursor / Codex / Antigravity\nnpx skills add XiaoGuai23/cad-operations-skill\n\n# 2) Zero-clone Web Studio or CLI execution via uvx\nuvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill mcp-http --port 8765`,
      web: `# macOS / Linux (bash / zsh) & Windows (PowerShell) — install once at repo root:\npip install -e .\ncad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace\n\n# http://127.0.0.1:8765/        -> 4-Zone Sample Catalog & Acceptance Portal (same as /showcase)\n# http://127.0.0.1:8765/studio  -> Dedicated Interactive Marquee Revision & Drafting Studio`,
      cli: `# 1. Verify all 3 public regression counterexamples\npython examples/public-regressions/build_and_verify_cases.py --verify-only\n\n# 2. Parametric WWTP elevation & standalone 3x30m bridge calculation\npython scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp\npython scripts/run_bridge_suite.py --spec examples/bridge_3x30m_spec.json --out output/bridge_3x30m\n\n# 3. Run unified tiered acceptance\ncad-skill acceptance output/wwtp/wwtp_hydraulic_elevation.dxf --tier light --json`,
      mcp: `{\n  "mcpServers": {\n    "cad-operations": {\n      "command": "uvx",\n      "args": [\n        "--from", "git+https://github.com/XiaoGuai23/cad-operations-skill",\n        "cad-skill", "mcp-stdio", "--workspace", "./output/mcp_workspace"\n      ]\n    }\n  }\n}`
    };
    function switchInstallTab(key, btnEl) {
      btnEl.parentElement.querySelectorAll(".btn").forEach(b => b.classList.remove("active"));
      btnEl.classList.add("active");
      document.getElementById("installCodePre").textContent = INSTALL_SNIPPETS[key];
    }
    function copyTextById(id, btnEl) {
      const txt = document.getElementById(id)?.textContent || "";
      navigator.clipboard?.writeText(txt);
      const old = btnEl.textContent;
      btnEl.textContent = curLang === "en" ? "✅ Copied" : "✅ 已复制";
      setTimeout(() => { btnEl.textContent = old; }, 1400);
    }

    const urlLang = new URLSearchParams(window.location.search).get("lang");
    let curLang = (urlLang === "en" || (urlLang !== "zh" && INITIAL_LANG === "en")) ? "en" : "zh";

    function applyLang() {
      const en = curLang === "en";
      document.documentElement.lang = en ? "en" : "zh-CN";
      document.getElementById("btnLang").textContent = en ? "🌐 简体中文" : "🌐 English";
      document.querySelectorAll("[data-zh][data-en]").forEach(el => {
        el.textContent = en ? el.getAttribute("data-en") : el.getAttribute("data-zh");
      });
      document.querySelectorAll("[data-zh-html][data-en-html]").forEach(el => {
        el.innerHTML = en ? el.getAttribute("data-en-html") : el.getAttribute("data-zh-html");
      });
      selectHeroPreset(curHeroPresetIdx, document.querySelectorAll(".p-chip")[curHeroPresetIdx]);
      selectEnvNode(curEnvNodeIdx, document.querySelectorAll(".proc-node")[curEnvNodeIdx]);
      document.getElementById("civilViewerTitle").textContent = en ? curCivilTitlePair[1] : curCivilTitlePair[0];
      renderAccScenario(curAccScenarioKey, null);
    }
    function toggleLang() {
      curLang = curLang === "zh" ? "en" : "zh";
      applyLang();
    }

    applyLang();
  </script>
</body>
</html>
"""
