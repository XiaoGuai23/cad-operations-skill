"""Thin MCP-layer compatibility re-exports over core domain and font modules."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

from typing import Any

from cad_skill_core.civil.pavement import generate_pavement_bundle, make_pavement_dxf
from cad_skill_core.electrical.sld import (
    SUPPORTED_BUS_TOPOLOGIES,
    BusTopology,
    audit_electrical_sld,
    generate_electrical_sld_bundle as _core_generate_electrical_sld_bundle,
    normalize_bus_topology,
    validate_electrical_sld_spec,
)
from cad_skill_core.fonts.style_map import (
    build_auto_style_font_map,
    build_auto_style_font_map_for_doc,
)

from .sandbox import validate_safe_single_name
from cad_skill_core.web_assets import _candidate_repo_root


def _is_verified_source_repo(root: Path | None) -> bool:
    """Return True ONLY when ``root`` is an authentic CAD Operations source tree (never an untrusted CWD)."""
    if root is None:
        return False
    try:
        resolved = Path(root).expanduser().resolve()
    except OSError:
        return False
    return (
        (resolved / "SKILL.md").is_file()
        and (resolved / "runtime" / "cad-2d-skill" / "pyproject.toml").is_file()
    )


def generate_electrical_sld_bundle(
    spec: dict[str, Any],
    output_dir: Path,
    *,
    stem: str = "electrical_sld",
    expect_text: list[tuple[str, int]] | None = None,
    render_lock=None,
    fault_spec: dict[str, Any] | None = None,
    auto_size_from_fault: bool = False,
    visual_gate: bool = False,
) -> dict[str, Any]:
    clean_stem = validate_safe_single_name(stem, label="stem")
    return _core_generate_electrical_sld_bundle(
        spec,
        output_dir,
        stem=clean_stem,
        expect_text=expect_text,
        render_lock=render_lock,
        fault_spec=fault_spec,
        auto_size_from_fault=auto_size_from_fault,
        visual_gate=visual_gate,
    )


def _load_script_module(
    script_name: str,
    module_alias: str,
    *,
    repo_root: Path | None = None,
):
    if module_alias in sys.modules:
        return sys.modules[module_alias]
    clean_name = validate_safe_single_name(script_name, label="script_name")
    bundled_script = Path(__file__).resolve().parents[1] / "web_assets" / "scripts_bundle" / clean_name
    cand_repo = repo_root if repo_root is not None else _candidate_repo_root()
    if _is_verified_source_repo(cand_repo):
        assert cand_repo is not None
        candidates: tuple[Path, ...] = (
            Path(cand_repo).resolve() / "scripts" / clean_name,
            bundled_script,
        )
    else:
        # Wheel / out-of-tree installs MUST load exclusively from the trusted package bundle (never CWD/scripts).
        candidates = (bundled_script,)
    script_path = next((p for p in candidates if p.is_file()), None)
    if script_path is None:
        raise FileNotFoundError(f"required script not found in {candidates}: {clean_name}")
    spec = importlib.util.spec_from_file_location(module_alias, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load module spec for {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_alias] = module
    spec.loader.exec_module(module)
    return module


__all__ = [
    "BusTopology",
    "SUPPORTED_BUS_TOPOLOGIES",
    "_load_script_module",
    "audit_electrical_sld",
    "build_auto_style_font_map",
    "build_auto_style_font_map_for_doc",
    "generate_electrical_sld_bundle",
    "generate_pavement_bundle",
    "make_pavement_dxf",
    "normalize_bus_topology",
    "validate_electrical_sld_spec",
]
