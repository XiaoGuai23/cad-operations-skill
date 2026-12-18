"""Learn reusable DrawingStandard profiles from sample DXF drawings."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

import ezdxf
import yaml

from ._sheet_measurements import FRAME_ALIASES, measure_sheet
from .profile import (
    DimensionStyle,
    DrawingStandard,
    LayerStyle,
    ProtectedZone,
    SheetSize,
    Spacing,
    TextStyle,
    load_standard,
    resolve_standard_profile_path,
)

_DEFAULT_PROFILE_PATH = resolve_standard_profile_path("gb-mechanical")

_LAYER_ALIASES: dict[str, tuple[str, ...]] = {
    "OUTLINE": ("OUTLINE", "STRUCT", "PAVEMENT", "VISIBLE", "CONTOUR", "粗实线", "轮廓", "轮廓线"),
    "THIN": ("THIN", "WIRE", "EQUIP", "FINE", "细实线"),
    "CENTER": ("CENTER", "AXIS", "CENTERLINE", "中心线", "轴线"),
    "HIDDEN": ("HIDDEN", "DASH", "DASHED", "虚线"),
    "DIM": ("DIM", "DIMENSION", "DIMS", "尺寸", "标注"),
    "TEXT": ("TEXT", "NOTE", "NOTES", "ANNOTATION", "文字", "说明"),
    "HATCH": ("HATCH", "SECTION", "FILL", "剖面", "填充"),
    "FRAME": FRAME_ALIASES,
}


@dataclass(frozen=True, slots=True)
class SampleLearningResult:
    """Learned DrawingStandard plus diagnostic evidence from a sample DXF."""

    standard: DrawingStandard
    matched_layers: dict[str, str]
    detected_sheet: str | None
    sample_extents_mm: tuple[float, float] | None
    sample_styles: tuple[str, ...]
    sample_dimstyles: tuple[str, ...]
    detected_habits: dict[str, Any] = field(default_factory=dict)


def learn_standard_from_dxf(
    dxf_path: Path,
    *,
    base_standard: DrawingStandard | None = None,
    profile_name: str | None = None,
    preference_memory_path: Path | None = None,
    confirm_preferences: bool = False,
) -> SampleLearningResult:
    """Inspect a sample DXF read-only and derive a validated DrawingStandard."""

    path = Path(dxf_path)
    if not path.is_file():
        raise FileNotFoundError(f"sample DXF does not exist: {path}")
    doc = ezdxf.readfile(path)
    measured = measure_sheet(doc)
    base = (
        base_standard.model_copy(deep=True)
        if base_standard is not None
        else load_standard(resolve_standard_profile_path("gb-mechanical"))
    )

    sample_layers = {
        layer.dxf.name.upper(): layer
        for layer in doc.layers
        if layer.dxf.name.upper() not in {"0", "DEFPOINTS"}
    }
    learned_layers: dict[str, LayerStyle] = {}
    matched_layers: dict[str, str] = {}

    for canonical, aliases in _LAYER_ALIASES.items():
        fallback = base.layers[canonical]
        chosen = None
        for alias in aliases:
            if alias.upper() in sample_layers:
                chosen = sample_layers[alias.upper()]
                matched_layers[canonical] = chosen.dxf.name
                break
        if chosen is None:
            learned_layers[canonical] = fallback
            continue
        raw_color = abs(int(chosen.color)) if int(chosen.color) != 0 else fallback.color
        color = min(max(raw_color, 1), 255)
        raw_lw = int(chosen.dxf.get("lineweight", -1))
        lineweight_mm = round(raw_lw / 100.0, 2) if raw_lw > 0 else fallback.lineweight_mm
        raw_lt = str(chosen.dxf.get("linetype", fallback.linetype)).strip().upper()
        linetype = raw_lt if raw_lt in {"CONTINUOUS", "CENTER", "HIDDEN"} else fallback.linetype
        learned_layers[canonical] = LayerStyle(
            linetype=linetype,
            lineweight_mm=lineweight_mm,
            color=color,
        )

    # Extract text styles
    learned_text_styles = {
        key: style.model_copy(deep=True) for key, style in base.text_styles.items()
    }
    sample_style_names: list[str] = []
    preferred_text_style = None
    for style in doc.styles:
        sname = style.dxf.name
        sample_style_names.append(sname)
        if sname.upper() in {"NORMAL", "CN", "CNSTYLE", "FANGSONG", "TEXT", "HZ"}:
            preferred_text_style = style
            break
    if preferred_text_style is not None:
        raw_h = measured.length_mm(preferred_text_style.dxf.get("height"))
        raw_w = float(preferred_text_style.dxf.get("width", 1.0) or 1.0)
        height_mm = raw_h if (isfinite(raw_h) and 1.5 <= raw_h <= 20.0) else base.text_styles["normal"].height_mm
        width_factor = raw_w if (isfinite(raw_w) and 0.3 <= raw_w <= 2.0) else base.text_styles["normal"].width_factor
        learned_text_styles["normal"] = TextStyle(
            font=base.text_styles["normal"].font,
            height_mm=round(height_mm, 2),
            width_factor=round(width_factor, 2),
        )

    # Extract dimension style parameters (prefer user/custom dimstyles over built-in defaults)
    sample_dimstyle_names = [ds.dxf.name for ds in doc.dimstyles]
    builtin_dimstyles = {"STANDARD", "ISO-25", "ANNOTATIVE", "EZDXF"}
    chosen_dim = next(
        (
            ds
            for ds in doc.dimstyles
            if ds.dxf.name.upper() not in builtin_dimstyles
            and not ds.dxf.name.upper().startswith("EZ_")
        ),
        None,
    )
    if chosen_dim is None:
        chosen_dim = next(
            (ds for ds in doc.dimstyles if ds.dxf.name.upper() != "STANDARD"),
            doc.dimstyles.get("Standard") if "Standard" in doc.dimstyles else None,
        )

    dim_base = base.dimension
    if chosen_dim is not None:
        dimtxt = measured.length_mm(chosen_dim.dxf.get("dimtxt"))
        dimgap = measured.length_mm(chosen_dim.dxf.get("dimgap"))
        dimasz = measured.length_mm(chosen_dim.dxf.get("dimasz"))
        learned_dim = DimensionStyle(
            text_height_mm=round(dimtxt if 1.5 <= dimtxt <= 20.0 else dim_base.text_height_mm, 2),
            gap_mm=round(dimgap if 0.5 <= dimgap <= 25.0 else dim_base.gap_mm, 2),
            arrow_size_mm=round(dimasz if 1.0 <= dimasz <= 20.0 else dim_base.arrow_size_mm, 2),
            lineweight_mm=dim_base.lineweight_mm,
        )
    else:
        learned_dim = dim_base.model_copy(deep=True)

    protected_zones = {
        key: zone.model_copy(deep=True) for key, zone in base.protected_zones.items()
    }
    if measured.title_mm is not None:
        width, height = measured.title_mm
        # Layout anchors this zone to the printable area, after sheet margins.
        protected_zones["title_block"] = ProtectedZone(
            anchor="bottom-right", width_mm=width, height_mm=height, margin_mm=0.0,
        )

    sheets = {
        name: SheetSize(width_mm=size.width_mm, height_mm=size.height_mm)
        for name, size in base.sheets.items()
    }
    standard = DrawingStandard(
        name=profile_name or f"learned-{path.stem}",
        description=(
            f"Configurable project profile learned from sample DXF '{path.name}'; "
            "not a complete reproduction of any standards publication."
        ),
        profile_type="configurable-project-profile",
        scope="automation-defaults",
        family="GB/T",
        units="mm",
        projection="first-angle",
        layers=learned_layers,
        text_styles=learned_text_styles,
        dimension=learned_dim,
        spacing=Spacing(
            view_gap_mm=base.spacing.view_gap_mm,
            dimension_gap_mm=base.spacing.dimension_gap_mm,
        ),
        sheets=sheets,
        protected_zones=protected_zones,
    )
    from .preference_memory import extract_habits_from_sample_dxf, learn_preferences_from_sample_dxf

    habit_info = extract_habits_from_sample_dxf(path)
    if preference_memory_path is not None:
        learn_preferences_from_sample_dxf(
            path,
            preference_memory_path,
            confirm=confirm_preferences,
        )
    return SampleLearningResult(
        standard=standard,
        matched_layers=matched_layers,
        detected_sheet=measured.sheet,
        sample_extents_mm=measured.extents_mm,
        sample_styles=tuple(sample_style_names),
        sample_dimstyles=tuple(sample_dimstyle_names),
        detected_habits=habit_info["habits"],
    )


def save_standard_yaml(standard: DrawingStandard, path: Path) -> Path:
    """Serialize a validated DrawingStandard to UTF-8 YAML."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = standard.model_dump(mode="json")
    destination.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return destination
