"""Multi-version (AutoCAD 2021-2026) and multi-vendor (ZWCAD/GstarCAD/CAXA/ODA) CAD drivers."""

from .autocad_driver import (
    AUTOCAD_RELEASE_MATRIX,
    AutoCADMultiVersionDriver,
    discover_autocad_installations,
)
from .delivery_evidence import (
    ALL_FORMAL_DELIVERY_CHECKS,
    DELIVERY_EVIDENCE_SCHEMA,
    compare_pdf_pages_independent,
    resolve_plot_layouts,
    run_formal_delivery_verification,
    verify_delivery_evidence_freshness,
)
from .models import (
    CADReleaseSpec,
    DWGRoundTripIssue,
    DWGRoundTripReport,
    DriverProbeReport,
    NativeCADDriver,
    NativeCADInstallation,
    NativeJobKind,
    NativeJobRequest,
    NativeJobResult,
)
from .native_ops import (
    execute_native_cad_job,
    validate_3dsolid_script_allowlist,
    verify_3dsolid_dxf_entities,
)
from .registry import (
    discover_installed_cad_font_roots,
    probe_all_cad_drivers,
    select_preferred_installation,
)
from .roundtrip import verify_dxf_structural_equivalence
from .vendors import (
    CAXADriver,
    DomesticCOMSession,
    GstarCADDriver,
    ODAConverterDriver,
    ZWCADDriver,
    build_console_command,
    build_oda_command,
)

__all__ = [
    "ALL_FORMAL_DELIVERY_CHECKS",
    "AUTOCAD_RELEASE_MATRIX",
    "AutoCADMultiVersionDriver",
    "CAXADriver",
    "CADReleaseSpec",
    "DELIVERY_EVIDENCE_SCHEMA",
    "DWGRoundTripIssue",
    "DWGRoundTripReport",
    "DomesticCOMSession",
    "DriverProbeReport",
    "GstarCADDriver",
    "NativeCADDriver",
    "NativeCADInstallation",
    "NativeJobKind",
    "NativeJobRequest",
    "NativeJobResult",
    "ODAConverterDriver",
    "ZWCADDriver",
    "build_console_command",
    "build_oda_command",
    "compare_pdf_pages_independent",
    "discover_autocad_installations",
    "discover_installed_cad_font_roots",
    "execute_native_cad_job",
    "probe_all_cad_drivers",
    "resolve_plot_layouts",
    "run_formal_delivery_verification",
    "select_preferred_installation",
    "validate_3dsolid_script_allowlist",
    "verify_delivery_evidence_freshness",
    "verify_dxf_structural_equivalence",
]
