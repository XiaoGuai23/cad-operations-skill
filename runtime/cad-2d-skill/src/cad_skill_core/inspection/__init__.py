"""Public four-layer mechanical drawing inspection API."""

from .checks import inspect_drawing
from .legacy_audit import (
    LegacyAuditIssue,
    LegacyAuditReport,
    audit_legacy_dxf,
    clean_legacy_dxf,
)
from .models import (
    AuditIssue,
    AuditReport,
    Category,
    GenerationContext,
    RepairAction,
    RepairResult,
    Severity,
)
from .repair import EngineeringPayloadMutationError, plan_repairs, run_repair_loop
from .unified_acceptance import (
    UNIFIED_ACCEPTANCE_SCHEMA,
    AcceptanceTier,
    CheckStatus,
    run_unified_acceptance,
    verify_acceptance_report_freshness,
)

__all__ = [
    "AcceptanceTier",
    "AuditIssue",
    "AuditReport",
    "Category",
    "CheckStatus",
    "EngineeringPayloadMutationError",
    "GenerationContext",
    "LegacyAuditIssue",
    "LegacyAuditReport",
    "RepairAction",
    "RepairResult",
    "Severity",
    "UNIFIED_ACCEPTANCE_SCHEMA",
    "audit_legacy_dxf",
    "clean_legacy_dxf",
    "inspect_drawing",
    "plan_repairs",
    "run_repair_loop",
    "run_unified_acceptance",
    "verify_acceptance_report_freshness",
]
