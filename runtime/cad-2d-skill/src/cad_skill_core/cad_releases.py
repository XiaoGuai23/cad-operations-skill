"""Release metadata shared by AutoCAD discovery, execution and driver probes."""

from dataclasses import dataclass
import re
from typing import Literal


VendorId = Literal["autodesk", "zwsoft", "gstarsoft", "caxa", "oda"]


@dataclass(frozen=True, slots=True)
class CADReleaseSpec:
    """Release metadata for one supported CAD product version."""

    vendor: VendorId
    product_family: str
    version: str
    release_code: str
    version_pattern: str
    registry_subkeys: tuple[str, ...] = ()
    default_dwg_magic: bytes = b"AC1032"


AUTOCAD_RELEASE_MATRIX: tuple[CADReleaseSpec, ...] = (
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2026",
        release_code="R25.1",
        version_pattern=r"^R?25\.1(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R25.1", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R25.1"),
    ),
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2025",
        release_code="R25.0",
        version_pattern=r"^R?25\.0(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R25.0", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R25.0"),
    ),
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2024",
        release_code="R24.3",
        version_pattern=r"^R?24\.3(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R24.3", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R24.3"),
    ),
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2023",
        release_code="R24.2",
        version_pattern=r"^R?24\.2(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R24.2", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R24.2"),
    ),
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2022",
        release_code="R24.1",
        version_pattern=r"^R?24\.1(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R24.1", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R24.1"),
    ),
    CADReleaseSpec(
        vendor="autodesk",
        product_family="AutoCAD",
        version="2021",
        release_code="R24.0",
        version_pattern=r"^R?24\.0(?:\.|$)",
        registry_subkeys=(r"SOFTWARE\Autodesk\AutoCAD\R24.0", r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD\R24.0"),
    ),
)

RELEASE_BY_VERSION = {spec.version: spec for spec in AUTOCAD_RELEASE_MATRIX}


def match_autocad_release(core_ver: str, acad_ver: str) -> CADReleaseSpec | None:
    for spec in AUTOCAD_RELEASE_MATRIX:
        rx = re.compile(spec.version_pattern, re.IGNORECASE)
        if rx.match(core_ver.strip()) and rx.match(acad_ver.strip()):
            return spec
    return None
