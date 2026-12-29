"""Studio 2.0: Interactive 2D Vector CAD Viewer, Crease-Edge 3D Viewer, Visual Forms & DXF Revision Diff.

CSS, HTML shell, and modular JavaScript sources live under ``cad_skill_core/web_assets/assets/studio/``
and are assembled into a self-contained offline-capable HTML document (cached per ``(zone, tab)``).
"""

from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
from importlib.resources import files
from pathlib import Path
import re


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

_STUDIO_ASSET_BUNDLE: tuple[tuple[str, str], ...] = (
    ("STUDIO_CSS", "studio.css"),
    ("CORE_UTILS_JS", "core-utils.js"),
    ("MEASURE_JS", "measure.js"),
    ("CAD_TOOLS_JS", "cad_tools.js"),
    ("FORMS_AND_COMPILE_JS", "forms-and-compile.js"),
    ("CANVAS_RENDERER_JS", "canvas-renderer.js"),
    ("SPATIAL_INDEX_JS", "spatial_index.js"),
    ("SCENE_INDEX_JS", "scene-index.js"),
    ("CANVAS_SELECTION_AND_SCOPE_JS", "canvas-selection-and-scope.js"),
    ("DIMENSION_DRAG_JS", "dimension-drag.js"),
    ("CANVAS_EVENTS_JS", "canvas-events.js"),
    ("ACCEPTANCE_3D_PROCESS_JS", "acceptance-3d-process.js"),
    ("REVISE_AND_UPLOAD_JS", "revise-and-upload.js"),
    ("AI_REVISION_JS", "ai-revision.js"),
    ("WORKBENCH_LAYOUT_JS", "workbench-layout.js"),
)


from cad_skill_core.rendering.plot_style_table import export_js_plot_style_bootstrap


def _studio_assets_mtime_sig() -> tuple[int, ...]:
    """Return mtime_ns signature of the Studio asset bundle so edits hot-reload while unchanged reads stay cached."""

    studio_assets = files("cad_skill_core.web_assets").joinpath("assets/studio")
    stamps: list[int] = []
    for name in ("studio-shell.html", *(fname for _, fname in _STUDIO_ASSET_BUNDLE)):
        try:
            stamps.append(Path(str(studio_assets.joinpath(name))).stat().st_mtime_ns)
        except OSError:
            stamps.append(0)
    try:
        plot_tbl_path = Path(__file__).resolve().parent.parent / "rendering" / "plot_style_table.py"
        stamps.append(plot_tbl_path.stat().st_mtime_ns)
    except OSError:
        stamps.append(0)
    return tuple(stamps)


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
        tab_zone = _TAB_TO_ZONE[norm_tab]
        # An unknown zone, or a zone that doesn't own the tab (e.g. zone=mech&tab=sld),
        # follows the tab's zone so the active tab button is never hidden. "revise" is shown
        # in every specific zone, so it keeps the requested zone.
        if norm_zone not in _ZONE_DEFAULT_TAB or (
            resolved_zone != "all" and norm_tab != "revise" and tab_zone != resolved_zone
        ):
            resolved_zone = tab_zone
    else:
        resolved_tab = _ZONE_DEFAULT_TAB[resolved_zone]
    return _render_studio_html_cached(resolved_zone, resolved_tab, _studio_assets_mtime_sig())


@lru_cache(maxsize=64)
def _render_studio_html_cached(
    resolved_zone: str, resolved_tab: str, _mtime_sig: tuple[int, ...] = ()
) -> str:
    """Render once per (zone, tab); the shell and asset modules are static per process."""

    studio_assets = files("cad_skill_core.web_assets").joinpath("assets/studio")
    html = studio_assets.joinpath("studio-shell.html").read_text(encoding="utf-8")
    for marker, filename in _STUDIO_ASSET_BUNDLE:
        asset_text = studio_assets.joinpath(filename).read_text(encoding="utf-8")
        if marker == "CORE_UTILS_JS":
            asset_text = f"{asset_text}\n    {export_js_plot_style_bootstrap()}"
        placeholder = f"/* {marker} */"
        if placeholder in html:
            html = html.replace(placeholder, asset_text, 1)
        elif marker == "SPATIAL_INDEX_JS":
            html = html.replace("/* SCENE_INDEX_JS */", f"{asset_text}\n    /* SCENE_INDEX_JS */", 1)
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
            '<button class="tab-btn active" data-zone="mech" data-tab="mech2d"',
            '<button class="tab-btn" data-zone="mech" data-tab="mech2d"',
            1,
        )
        # Only ever touch the nav button itself (never a CSS selector or script that mentions the tab).
        html = re.sub(
            rf'<button class="tab-btn"(\s+data-zone="[a-z]+"\s+data-tab="{re.escape(resolved_tab)}")',
            r'<button class="tab-btn active"\1',
            html,
            count=1,
        )
    html = html.replace('let activeZone = "all";', f'let activeZone = "{resolved_zone}";', 1)
    html = html.replace('let activeTab = "mech2d";', f'let activeTab = "{resolved_tab}";', 1)
    return html


@lru_cache(maxsize=64)
def build_studio_csp_header(html: str) -> str:
    """Compute a strict hash-based Content-Security-Policy for the rendered Studio HTML (no unsafe-inline scripts)."""

    hashes: list[str] = []
    for match in re.finditer(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html):
        digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
        hashes.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    script_src = " ".join(["'self'", *hashes])
    return (
        f"default-src 'self'; "
        f"script-src {script_src}; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob:; "
        f"connect-src 'self'; "
        f"font-src 'self' data:; "
        f"object-src 'none'; "
        f"base-uri 'none'; "
        f"frame-ancestors 'none'"
    )
