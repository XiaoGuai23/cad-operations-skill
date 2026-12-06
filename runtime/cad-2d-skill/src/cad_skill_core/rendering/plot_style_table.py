"""Canonical Python↔JS Plot-Style Table (`cad-plot-style-table/v1`).

Single source of truth for:
  1. AutoCAD Color Index (ACI 1..255) plot RGB (`0..1` float tuples & `#rrggbb` hex),
     plus Dark/Light CAD viewport theme palettes;
  2. Built-in `gb-standard.ctb` and `monochrome.ctb` pen widths (`mm`) & color rules,
     plus the standard AutoCAD `.ctb` 0..24 lineweight index table;
  3. Canonical CAD linetype dash codes & dash-array patterns (`CONTINUOUS`, `HIDDEN`/`DASHED`,
     `CENTER`/`DASHDOT`, `PHANTOM`/`DIVIDE`).

Consumed by:
  - `cad_drivers/vector_pdf_delivery.py` (ReportLab Vector PDF `.ctb` plotting & stream verification)
  - `rendering/vector_scene.py` (2D scene layer colors & default GB/T lineweights)
  - `mcp/studio_ui.py` & `mcp/mcp_app_ui.py` (injected into browser Canvas 2D as
    `globalThis.CAD_PLOT_STYLE_TABLE` for zero Python↔JS WYSIWYG drift).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any

from ezdxf.colors import aci2rgb

PLOT_STYLE_TABLE_SCHEMA = "cad-plot-style-table/v1"
MM_TO_PT = 72.0 / 25.4


@dataclass(frozen=True, slots=True)
class CTBColorStyle:
    rgb: tuple[float, float, float]
    lineweight_mm: float
    use_object_lineweight: bool = False


# Standard AutoCAD `.ctb` lineweight index table (indices 0..24 -> mm)
DEFAULT_CTB_LW_TABLE: dict[int, float] = {
    0: 0.00, 1: 0.05, 2: 0.09, 3: 0.10, 4: 0.13, 5: 0.15, 6: 0.18, 7: 0.20, 8: 0.25,
    9: 0.30, 10: 0.35, 11: 0.40, 12: 0.50, 13: 0.53, 14: 0.60, 15: 0.70, 16: 0.80, 17: 0.90,
    18: 1.00, 19: 1.06, 20: 1.20, 21: 1.40, 22: 1.58, 23: 2.00, 24: 2.11,
}

# Authoritative CAD linetype dash patterns (in PDF points / reference units)
LINETYPE_DASH_PATTERNS: dict[str, list[float]] = {
    "solid": [],
    "dashed": [4.0, 2.2],
    "center": [7.0, 2.2, 1.5, 2.2],
    "phantom": [7.0, 2.0, 1.5, 2.0, 1.5, 2.0],
}

# Viewport Dark & Light CAD UI palettes for ACI 1..9 (with ACI 10..255 derived from canonical `aci2rgb`)
ACI_DARK_PRIMARY_HEX: dict[int, str] = {
    1: "#ff4d4f",  # Red (Centerlines / Alerts)
    2: "#facc15",  # Yellow (Dimensions)
    3: "#4ade80",  # Green
    4: "#22d3ee",  # Cyan (Hidden lines)
    5: "#60a5fa",  # Blue
    6: "#e879f9",  # Magenta
    7: "#f8fafc",  # White on dark background (Outlines / Text)
    8: "#94a3b8",  # Grey (Hatch / Grid)
    9: "#cbd5e1",  # Light Grey
}

ACI_LIGHT_PRIMARY_HEX: dict[int, str] = {
    1: "#dc2626",
    2: "#b45309",
    3: "#15803d",
    4: "#0e7490",
    5: "#1d4ed8",
    6: "#a21caf",
    7: "#0f172a",  # Crisp black/slate on white paper
    8: "#64748b",
    9: "#94a3b8",
}

# Built-in GB/T 14665 (`gb-standard.ctb`) ACI 1..9 pen widths & RGBs
BUILTIN_GB_CTB: dict[int, CTBColorStyle] = {
    1: CTBColorStyle((0.0, 0.0, 0.0), 0.18),  # Red -> CENTER / thin
    2: CTBColorStyle((0.0, 0.0, 0.0), 0.25),  # Yellow -> HIDDEN
    3: CTBColorStyle((0.0, 0.0, 0.0), 0.18),  # Green -> DIM
    4: CTBColorStyle((0.0, 0.0, 0.0), 0.25),  # Cyan -> TEXT
    5: CTBColorStyle((0.0, 0.0, 0.0), 0.18),  # Blue -> HATCH
    6: CTBColorStyle((0.0, 0.0, 0.0), 0.18),  # Magenta -> PHANTOM
    7: CTBColorStyle((0.0, 0.0, 0.0), 0.50),  # White/Black -> OUTLINE thick (2:1 ratio)
    8: CTBColorStyle((0.30, 0.30, 0.30), 0.15),
    9: CTBColorStyle((0.45, 0.45, 0.45), 0.15),
}

# Built-in `monochrome.ctb` ACI 1..9 pen widths (all strokes pure black `(0.0, 0.0, 0.0)`)
BUILTIN_MONOCHROME_CTB: dict[int, CTBColorStyle] = {
    aci: CTBColorStyle((0.0, 0.0, 0.0), style.lineweight_mm, style.use_object_lineweight)
    for aci, style in BUILTIN_GB_CTB.items()
}


def rgb_float_to_hex(rgb: tuple[float, float, float] | list[float]) -> str:
    r = max(0, min(255, int(max(0.0, min(1.0, float(rgb[0]))) * 255.0 + 0.5)))
    g = max(0, min(255, int(max(0.0, min(1.0, float(rgb[1]))) * 255.0 + 0.5)))
    b = max(0, min(255, int(max(0.0, min(1.0, float(rgb[2]))) * 255.0 + 0.5)))
    return f"#{r:02x}{g:02x}{b:02x}"


def _build_aci_plot_tables() -> tuple[dict[int, tuple[float, float, float]], dict[int, str]]:
    rgb_map: dict[int, tuple[float, float, float]] = {}
    hex_map: dict[int, str] = {}
    for idx in range(1, 256):
        if idx == 7:
            rgb_t = (0.0, 0.0, 0.0)
        else:
            c = aci2rgb(idx)
            rgb_t = (round(c.r / 255.0, 4), round(c.g / 255.0, 4), round(c.b / 255.0, 4))
        rgb_map[idx] = rgb_t
        hex_map[idx] = rgb_float_to_hex(rgb_t)
    return rgb_map, hex_map


ACI_PLOT_RGB_1_255, ACI_PLOT_HEX_1_255 = _build_aci_plot_tables()


def aci_to_plot_rgb(aci: int) -> tuple[float, float, float]:
    """Convert an AutoCAD Color Index (1..255) to canonical plot RGB `(0..1)`, mapping ACI 7 to black."""
    return ACI_PLOT_RGB_1_255.get(int(aci), (0.0, 0.0, 0.0))


def aci_theme_hex_pair(aci: int) -> tuple[str, str]:
    """Return `(dark_theme_hex, light_theme_hex)` for any ACI `1..255`."""
    c = abs(int(aci)) if aci else 7
    if c in ACI_DARK_PRIMARY_HEX:
        return ACI_DARK_PRIMARY_HEX[c], ACI_LIGHT_PRIMARY_HEX[c]
    if 1 <= c <= 255:
        canon_hex = ACI_PLOT_HEX_1_255[c]
        return canon_hex, canon_hex
    return "#38bdf8", "#1e293b"


def resolve_layer_default_lineweight_mm(lname: str, raw_lw: int | None = None) -> float:
    """Resolve physical plot lineweight in mm from DXF group code 370 (1/100 mm) or GB/T layer role."""
    if raw_lw is not None:
        lw_int = int(raw_lw)
        if lw_int == 0:
            return 0.0
        if lw_int > 0:
            return round(max(0.05, min(2.11, lw_int / 100.0)), 3)
    up = str(lname or "0").upper()
    if any(k in up for k in ("OUTLINE", "FRAME", "BORDER", "BUS", "WALL", "GIRDER", "REBAR", "PIPE-SUPP", "PIPE-RETN")):
        return 0.50
    if any(k in up for k in ("DIM", "CENTER", "AXIS", "HIDDEN", "HATCH", "THIN", "GRID")):
        return 0.18
    return 0.35


def resolve_linetype_dash_code(
    linetype: str | None,
    *,
    layer_name: str = "0",
    has_entity_lt: bool = False,
) -> str:
    lt_up = str(linetype or "CONTINUOUS").strip().upper() or "CONTINUOUS"
    lu = str(layer_name or "0").strip().upper()
    if "HIDDEN" in lt_up or "DASHED" in lt_up or (not has_entity_lt and lt_up == "CONTINUOUS" and lu == "HIDDEN"):
        return "dashed"
    if "CENTER" in lt_up or "DASHDOT" in lt_up or (not has_entity_lt and lt_up == "CONTINUOUS" and lu == "CENTER"):
        return "center"
    if "PHANTOM" in lt_up or "DIVIDE" in lt_up:
        return "phantom"
    return "solid"


def resolve_canonical_plot_style(
    prim: Mapping[str, Any],
    *,
    layer_info: Mapping[str, Any] | None = None,
    ctb_name: str | None = "gb-standard.ctb",
) -> dict[str, Any]:
    """Deterministically resolve `{aci, ctb_name, rgb, hex, color_hex, lineweight_mm, lineweight_pt, dash_code, dash_pattern}`
    with bit-for-bit parity against JS `resolveCanonicalPlotStyle2D` and `vector_pdf_delivery.py`.
    """
    lname = str(prim.get("l") or (layer_info or {}).get("name") or "0")
    ctb_raw = "gb-standard.ctb" if ctb_name is None else str(ctb_name)
    ctb_norm = ctb_raw.strip().lower()
    is_mono = "monochrome" in ctb_norm
    is_color_aci = ctb_norm in {"", "none", "color", "aci", "object"}
    resolved_ctb = "monochrome.ctb" if is_mono else ("none" if is_color_aci else "gb-standard.ctb")

    has_explicit_aci = False
    eff_aci = int((layer_info or {}).get("aci_color") or (layer_info or {}).get("aci") or 7)
    if eff_aci <= 0 or eff_aci > 255:
        eff_aci = 7
    if prim.get("aci") is not None:
        try:
            p_aci = int(prim["aci"])
            if 1 <= p_aci <= 255:
                eff_aci = p_aci
                has_explicit_aci = True
        except (TypeError, ValueError):
            pass

    true_rgb: tuple[float, float, float] | None = None
    raw_rgb = prim.get("rgb")
    if isinstance(raw_rgb, (list, tuple)) and len(raw_rgb) == 3:
        vals = [float(v) for v in raw_rgb]
        if any(v > 1.0 for v in vals):
            vals = [v / 255.0 for v in vals]
        true_rgb = (
            round(max(0.0, min(1.0, vals[0])), 4),
            round(max(0.0, min(1.0, vals[1])), 4),
            round(max(0.0, min(1.0, vals[2])), 4),
        )

    obj_lw: float | None = None
    if prim.get("lw") is not None:
        try:
            cand_lw = float(prim["lw"])
            if cand_lw >= 0.0:
                obj_lw = cand_lw
        except (TypeError, ValueError):
            obj_lw = None

    explicit_layer_lw: float | None = None
    if layer_info is not None and layer_info.get("lineweight_mm") is not None:
        try:
            cand_llw = float(layer_info["lineweight_mm"])
            if cand_llw >= 0.0:
                explicit_layer_lw = cand_llw
        except (TypeError, ValueError):
            explicit_layer_lw = None

    gb_style = BUILTIN_GB_CTB.get(eff_aci, CTBColorStyle((0.0, 0.0, 0.0), 0.25))
    if true_rgb is not None:
        rgb = (0.0, 0.0, 0.0) if is_mono else true_rgb
        lw_mm = obj_lw if obj_lw is not None else (explicit_layer_lw if explicit_layer_lw is not None else 0.25)
    else:
        if is_mono:
            rgb = (0.0, 0.0, 0.0)
        elif is_color_aci:
            rgb = aci_to_plot_rgb(eff_aci)
        else:
            rgb = gb_style.rgb
        if obj_lw is not None:
            lw_mm = obj_lw
        elif explicit_layer_lw is not None:
            lw_mm = explicit_layer_lw
        elif has_explicit_aci:
            lw_mm = gb_style.lineweight_mm
        else:
            lw_mm = 0.50 if lname.upper() in {"OUTLINE", "FRAME", "BORDER"} else gb_style.lineweight_mm

    lw_mm_r = round(float(lw_mm), 4)
    lw_pt_r = round(max(0.05, lw_mm_r * MM_TO_PT), 4)

    raw_ent_lt = str(prim.get("lt") or "").strip().upper()
    has_ent_lt = bool(raw_ent_lt and raw_ent_lt not in {"BYLAYER", "BYBLOCK"})
    eff_lt = raw_ent_lt if has_ent_lt else str((layer_info or {}).get("linetype") or "CONTINUOUS").strip().upper()
    dash_code = resolve_linetype_dash_code(eff_lt, layer_name=lname, has_entity_lt=has_ent_lt)
    dash_pat = list(LINETYPE_DASH_PATTERNS[dash_code])

    hex_str = rgb_float_to_hex(rgb)
    return {
        "aci": eff_aci,
        "ctb_name": resolved_ctb,
        "rgb": [rgb[0], rgb[1], rgb[2]],
        "hex": hex_str,
        "color_hex": hex_str,
        "lineweight_mm": lw_mm_r,
        "lineweight_pt": lw_pt_r,
        "dash_code": dash_code,
        "dash_pattern": dash_pat,
    }


def build_canonical_plot_style_payload() -> dict[str, Any]:
    """Return JSON-serializable canonical plot-style dictionary for browser Canvas 2D injection."""
    return {
        "schema_version": PLOT_STYLE_TABLE_SCHEMA,
        "mm_to_pt": round(MM_TO_PT, 8),
        "aci_plot_rgb": {str(k): [v[0], v[1], v[2]] for k, v in ACI_PLOT_RGB_1_255.items()},
        "aci_plot_hex": {str(k): v for k, v in ACI_PLOT_HEX_1_255.items()},
        "aci_dark_hex": {str(k): v for k, v in ACI_DARK_PRIMARY_HEX.items()},
        "aci_light_hex": {str(k): v for k, v in ACI_LIGHT_PRIMARY_HEX.items()},
        "default_lw_table_mm": {str(k): v for k, v in DEFAULT_CTB_LW_TABLE.items()},
        "ctb_tables": {
            "gb-standard.ctb": {
                str(k): {"rgb": [s.rgb[0], s.rgb[1], s.rgb[2]], "hex": rgb_float_to_hex(s.rgb), "lineweight_mm": s.lineweight_mm}
                for k, s in BUILTIN_GB_CTB.items()
            },
            "monochrome.ctb": {
                str(k): {"rgb": [0.0, 0.0, 0.0], "hex": "#000000", "lineweight_mm": s.lineweight_mm}
                for k, s in BUILTIN_MONOCHROME_CTB.items()
            },
        },
        "dash_patterns": LINETYPE_DASH_PATTERNS,
    }


CANONICAL_PLOT_STYLE_JSON: str = json.dumps(
    build_canonical_plot_style_payload(),
    separators=(",", ":"),
    sort_keys=True,
)


def export_js_plot_style_bootstrap() -> str:
    """Return inline JS snippet binding `globalThis.CAD_PLOT_STYLE_TABLE` and `resolveCanonicalPlotStyle2D`."""
    return (
        f"globalThis.CAD_PLOT_STYLE_TABLE = Object.freeze({CANONICAL_PLOT_STYLE_JSON});\n"
        """    function resolveCanonicalPlotStyle2D(prim, layerInfo = null, ctbName = "gb-standard.ctb") {
      const tbl = (typeof globalThis !== "undefined" && globalThis.CAD_PLOT_STYLE_TABLE) ? globalThis.CAD_PLOT_STYLE_TABLE : null;
      const mmToPt = tbl?.mm_to_pt || (72.0 / 25.4);
      const lname = String(prim?.l || layerInfo?.name || "0");
      const ctbRaw = (ctbName === undefined || ctbName === null) ? "gb-standard.ctb" : String(ctbName);
      const ctbNorm = ctbRaw.trim().toLowerCase();
      const isMono = ctbNorm.includes("monochrome");
      const isColorAci = (ctbNorm === "" || ctbNorm === "none" || ctbNorm === "color" || ctbNorm === "aci" || ctbNorm === "object");
      const resolvedCtb = isMono ? "monochrome.ctb" : (isColorAci ? "none" : "gb-standard.ctb");

      let hasExplicitAci = false;
      let effAci = Number(layerInfo?.aci_color ?? layerInfo?.aci ?? 7);
      if (!Number.isFinite(effAci) || effAci <= 0 || effAci > 255) effAci = 7;
      if (prim?.aci !== undefined && prim?.aci !== null) {
        const pAci = Number(prim.aci);
        if (Number.isFinite(pAci) && pAci >= 1 && pAci <= 255) {
          effAci = Math.trunc(pAci);
          hasExplicitAci = true;
        }
      }

      let trueRgb = null;
      if (Array.isArray(prim?.rgb) && prim.rgb.length === 3) {
        let vals = prim.rgb.map(Number);
        if (vals.every(Number.isFinite)) {
          if (vals.some(v => v > 1.0)) vals = vals.map(v => v / 255.0);
          trueRgb = vals.map(v => Math.round(Math.max(0.0, Math.min(1.0, v)) * 10000) / 10000);
        }
      }

      const rawObjLw = (prim?.lw !== undefined && prim?.lw !== null && Number.isFinite(Number(prim.lw))) ? Number(prim.lw) : null;
      const objLw = (rawObjLw !== null && rawObjLw >= 0) ? rawObjLw : null;
      const rawLayerLw = (layerInfo?.lineweight_mm !== undefined && layerInfo?.lineweight_mm !== null && Number.isFinite(Number(layerInfo.lineweight_mm)))
        ? Number(layerInfo.lineweight_mm)
        : null;
      const expLayerLw = (rawLayerLw !== null && rawLayerLw >= 0) ? rawLayerLw : null;

      const gbEntry = tbl?.ctb_tables?.["gb-standard.ctb"]?.[String(effAci)] || { rgb: [0, 0, 0], lineweight_mm: 0.25 };
      let rgb;
      let lwMm;
      if (trueRgb) {
        rgb = isMono ? [0.0, 0.0, 0.0] : trueRgb;
        lwMm = objLw !== null ? objLw : (expLayerLw !== null ? expLayerLw : 0.25);
      } else {
        if (isMono) {
          rgb = [0.0, 0.0, 0.0];
        } else if (isColorAci) {
          rgb = tbl?.aci_plot_rgb?.[String(effAci)] ? tbl.aci_plot_rgb[String(effAci)].slice() : [0.0, 0.0, 0.0];
        } else {
          rgb = gbEntry.rgb.slice();
        }
        if (objLw !== null) {
          lwMm = objLw;
        } else if (expLayerLw !== null) {
          lwMm = expLayerLw;
        } else if (hasExplicitAci) {
          lwMm = gbEntry.lineweight_mm;
        } else {
          const upL = lname.toUpperCase();
          lwMm = (upL === "OUTLINE" || upL === "FRAME" || upL === "BORDER") ? 0.50 : gbEntry.lineweight_mm;
        }
      }

      const lwMmR = Math.round(lwMm * 10000) / 10000;
      const lwPtR = Math.round(Math.max(0.05, lwMmR * mmToPt) * 10000) / 10000;
      const toHex2 = v => Math.max(0, Math.min(255, Math.round(v * 255))).toString(16).padStart(2, "0");
      const hex = `#${toHex2(rgb[0])}${toHex2(rgb[1])}${toHex2(rgb[2])}`;

      const rawEntLt = String(prim?.lt || "").trim().toUpperCase();
      const hasEntLt = Boolean(rawEntLt && rawEntLt !== "BYLAYER" && rawEntLt !== "BYBLOCK");
      const effLt = (hasEntLt ? rawEntLt : String(layerInfo?.linetype || "CONTINUOUS").trim().toUpperCase()) || "CONTINUOUS";
      const upLayer = lname.trim().toUpperCase();
      let dashCode = "solid";
      if (effLt.includes("HIDDEN") || effLt.includes("DASHED") || (!hasEntLt && effLt === "CONTINUOUS" && upLayer === "HIDDEN")) {
        dashCode = "dashed";
      } else if (effLt.includes("CENTER") || effLt.includes("DASHDOT") || (!hasEntLt && effLt === "CONTINUOUS" && upLayer === "CENTER")) {
        dashCode = "center";
      } else if (effLt.includes("PHANTOM") || effLt.includes("DIVIDE")) {
        dashCode = "phantom";
      }
      const dashPat = (tbl?.dash_patterns?.[dashCode] || []).slice();
      return { aci: effAci, ctb_name: resolvedCtb, rgb, hex, color_hex: hex, lineweight_mm: lwMmR, lineweight_pt: lwPtR, dash_code: dashCode, dash_pattern: dashPat };
    }
    if (typeof globalThis !== "undefined") {
      globalThis.resolveCanonicalPlotStyle2D = resolveCanonicalPlotStyle2D;
    }"""
    )
