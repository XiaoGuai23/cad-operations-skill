"""Multi-version AutoCAD (2021-2026, R24.0-R25.1) bounded, Authenticode-verified driver."""

from __future__ import annotations

import os
from pathlib import Path

from cad_skill_core.autocad import discovery as _legacy_discovery
from cad_skill_core.autocad.discovery import _bounded_standard_roots, _registry_candidates_for_releases
from cad_skill_core.cad_releases import AUTOCAD_RELEASE_MATRIX, RELEASE_BY_VERSION
from cad_skill_core.autocad.models import (
    AutoCADErrorDetail,
    AutoCADInaccessibleError,
    AutoCADNotInstalledError,
    AutoCADUntrustedError,
    AutoCADWrongVersionError,
)

from .models import DriverProbeReport, NativeCADInstallation


def _validate_multiversion_candidate(
    path: Path,
    *,
    supplied: bool,
    allowed_versions: set[str] | None,
) -> NativeCADInstallation:
    install = _legacy_discovery._validate_candidate(
        path, supplied=supplied, allowed_versions=allowed_versions
    )
    matched_spec = RELEASE_BY_VERSION[install.version]
    release_major_minor = matched_spec.release_code.lstrip("Rr")
    return NativeCADInstallation(
        driver_id="autocad",
        vendor="autodesk",
        product_name=f"AutoCAD {matched_spec.version}",
        version=matched_spec.version,
        release_code=matched_spec.release_code,
        root_dir=install.acad_exe.parent,
        primary_exe=install.acad_exe,
        console_exe=install.core_console_exe,
        fonts_dir=install.fonts_dir,
        primary_identity=install.acad_identity,
        console_identity=install.core_console_identity,
        com_progid=f"AutoCAD.Application.{release_major_minor}",
        trusted=True,
    )


def discover_autocad_installations(
    *,
    configured_path: Path | None = None,
    allowed_versions: tuple[str, ...] | None = None,
) -> tuple[tuple[NativeCADInstallation, ...], tuple[str, ...]]:
    """Discover all trusted AutoCAD installations across 2021-2026 (or allowed_versions)."""

    allowed_set: set[str] | None = None
    if allowed_versions is not None:
        unknown = [v for v in allowed_versions if v not in RELEASE_BY_VERSION]
        if unknown:
            raise ValueError(f"unsupported AutoCAD versions requested: {unknown}")
        allowed_set = set(allowed_versions)

    target_specs = tuple(
        s for s in AUTOCAD_RELEASE_MATRIX if allowed_set is None or s.version in allowed_set
    )

    if configured_path is not None:
        inst = _validate_multiversion_candidate(
            configured_path, supplied=True, allowed_versions=allowed_set
        )
        return (inst,), ()

    found: list[NativeCADInstallation] = []
    seen_roots: set[str] = set()
    failures: list[Exception] = []

    for env_name in ("CAD_INSTALL_ROOT", "ACCORECONSOLE_EXE", "AUTOCAD_EXE"):
        raw = os.environ.get(env_name)
        if not raw:
            continue
        try:
            inst = _validate_multiversion_candidate(
                Path(raw), supplied=True, allowed_versions=allowed_set
            )
            key = str(inst.root_dir).casefold()
            if key not in seen_roots:
                seen_roots.add(key)
                found.append(inst)
        except (AutoCADInaccessibleError, AutoCADWrongVersionError, AutoCADUntrustedError) as err:
            failures.append(err)

    reg_roots, stale_paths = _registry_candidates_for_releases(target_specs)
    std_roots = _bounded_standard_roots(target_specs)

    for cand in _legacy_discovery._deduplicate_paths((*reg_roots, *std_roots)):
        key = str(cand).casefold()
        if key in seen_roots:
            continue
        try:
            inst = _validate_multiversion_candidate(
                cand, supplied=False, allowed_versions=allowed_set
            )
            seen_roots.add(str(inst.root_dir).casefold())
            found.append(inst)
        except (AutoCADInaccessibleError, AutoCADWrongVersionError, AutoCADUntrustedError) as err:
            failures.append(err)

    if found:
        version_rank = {s.version: idx for idx, s in enumerate(AUTOCAD_RELEASE_MATRIX)}
        found.sort(key=lambda item: version_rank.get(item.version, 99))
        return tuple(found), stale_paths

    for exc_type in (AutoCADUntrustedError, AutoCADWrongVersionError, AutoCADInaccessibleError):
        matched_err = next((e for e in failures if isinstance(e, exc_type)), None)
        if matched_err is not None:
            if isinstance(matched_err, AutoCADInaccessibleError):
                has_env = any(
                    os.environ.get(k) for k in ("CAD_INSTALL_ROOT", "ACCORECONSOLE_EXE", "AUTOCAD_EXE")
                )
                exists_on_disk = matched_err.detail.path is not None and matched_err.detail.path.exists()
                if not (has_env or exists_on_disk):
                    continue
            raise matched_err

    raise AutoCADNotInstalledError(
        AutoCADErrorDetail(
            "not-installed",
            "No trusted AutoCAD (2021-2026) installation was found in bounded install locations.",
        )
    )


class AutoCADMultiVersionDriver:
    """NativeCADDriver implementation for AutoCAD 2021-2026."""

    driver_id = "autocad"
    vendor = "autodesk"  # type: ignore[assignment]

    def __init__(self, *, allowed_versions: tuple[str, ...] | None = None) -> None:
        self.allowed_versions = allowed_versions

    def probe(self, configured_path: Path | None = None) -> DriverProbeReport:
        try:
            installs, stale = discover_autocad_installations(
                configured_path=configured_path,
                allowed_versions=self.allowed_versions,
            )
            primary = installs[0]
            return DriverProbeReport(
                driver_id="autocad",
                vendor="autodesk",
                display_name="Autodesk AutoCAD (2021–2026)",
                status="available",
                installations=installs,
                stale_registry_paths=stale,
                com_progid=primary.com_progid,
                supports_headless_console=True,
                supports_batch_script=True,
                supports_com_automation=True,
                supports_dwg_roundtrip=True,
                supports_3dsolid=True,
                reason=f"Found {len(installs)} signature-verified AutoCAD installation(s); preferred={primary.version} ({primary.release_code}).",
            )
        except AutoCADNotInstalledError as err:
            _, stale = _registry_candidates_for_releases(AUTOCAD_RELEASE_MATRIX)
            return DriverProbeReport(
                driver_id="autocad",
                vendor="autodesk",
                display_name="Autodesk AutoCAD (2021–2026)",
                status="not-installed",
                stale_registry_paths=stale,
                com_progid="AutoCAD.Application",
                reason=err.detail.message,
            )
        except AutoCADUntrustedError as err:
            return DriverProbeReport(
                driver_id="autocad",
                vendor="autodesk",
                display_name="Autodesk AutoCAD (2021–2026)",
                status="untrusted",
                reason=err.detail.message,
            )
        except AutoCADWrongVersionError as err:
            return DriverProbeReport(
                driver_id="autocad",
                vendor="autodesk",
                display_name="Autodesk AutoCAD (2021–2026)",
                status="wrong-version",
                reason=err.detail.message,
            )
        except AutoCADInaccessibleError as err:
            return DriverProbeReport(
                driver_id="autocad",
                vendor="autodesk",
                display_name="Autodesk AutoCAD (2021–2026)",
                status="inaccessible",
                reason=err.detail.message,
            )
