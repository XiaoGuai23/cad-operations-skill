"""Pluggable native 3D CAD adapters and AutoCAD 3DSOLID script generator."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from math import cos, pi, sin
from pathlib import Path
import shutil
from typing import Any, Literal, Protocol

from .models import (
    BearingCap3D,
    Box3D,
    BoxBoss3D,
    CompoundSolid3D,
    Cylinder3D,
    CylinderBoss3D,
    ExtrudePolygon3D,
    Flange3D,
    Model3DSpec,
    RibbedBracket3D,
    SlottedBracket3D,
    SpurGear3D,
    SteppedShaft3D,
)


_TransformRow = tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class CATIAV5Occurrence:
    """One instance for comparison. The path distinguishes repeated references.

    The three rows map local coordinates into the assembly root frame, with
    translation in mm in the last column. An unknown placement stays None.
    """

    instance_path: tuple[str, ...]
    reference_name: str
    root_transform: tuple[_TransformRow, _TransformRow, _TransformRow] | None


@dataclass(frozen=True, slots=True)
class CATIAV5AcceptanceSnapshot:
    """Read-only comparison evidence. None means no verified measurement."""

    document_name: str
    document_kind: Literal["CATPart", "CATProduct"]
    # xmin, ymin, zmin, xmax, ymax, zmax in the document frame.
    bbox_mm: tuple[float, float, float, float, float, float] | None
    volume_mm3: float | None
    occurrences: tuple[CATIAV5Occurrence, ...] | None


class CATIAV5COMAdapter(Protocol):
    """Reserved for future read-only acceptance of a user-selected open document.

    No COM implementation is registered. Geometry and assembly observations
    are solely for comparison against independently generated deliverables.
    """

    def read_acceptance_snapshot(self) -> CATIAV5AcceptanceSnapshot: ...


def _probe_desktop_capabilities() -> dict[str, Any]:
    has_pywin32 = importlib.util.find_spec("win32com") is not None

    freecad_cmd = shutil.which("FreeCADCmd")
    if freecad_cmd is None:
        for candidate in (
            Path(r"C:\Program Files\FreeCAD 1.0\bin\FreeCADCmd.exe"),
            Path(r"C:\Program Files\FreeCAD 0.21\bin\FreeCADCmd.exe"),
        ):
            if candidate.is_file():
                freecad_cmd = str(candidate)
                break

    sw_root = Path(r"C:\Program Files\SOLIDWORKS Corp")
    sw_installed = sw_root.is_dir() and any(sw_root.glob("**/SLDWORKS.exe"))

    return {
        "freecad_headless": {
            "available": freecad_cmd is not None,
            "executable": freecad_cmd,
        },
        "solidworks_com": {
            "available": bool(has_pywin32 and sw_installed),
            "pywin32_installed": has_pywin32,
            "solidworks_detected": sw_installed,
        },
    }


def probe_3d_capabilities(*, skip_native: bool = False) -> dict[str, Any]:
    """Report code backends and optionally inspect desktop CAD for explicit diagnostics."""
    has_build123d = importlib.util.find_spec("build123d") is not None
    has_cadquery = importlib.util.find_spec("cadquery") is not None
    if skip_native:
        desktop = {
            "freecad_headless": {"status": "not_probed", "available": None, "executable": None},
            "solidworks_com": {
                "status": "not_probed",
                "available": None,
                "pywin32_installed": None,
                "solidworks_detected": None,
            },
        }
    else:
        desktop = _probe_desktop_capabilities()

    return {
        "builtin_manifold_mesh": {
            "available": True,
            "formats": ["step", "stl", "obj", "glb", "dxf3d", "png_iso"],
            "note": "Zero-external-install deterministic watertight B-Rep/mesh & 3D->2D projection engine.",
        },
        "build123d_brep": {
            "available": has_build123d,
            "formats": ["step", "stl", "brep"] if has_build123d else [],
        },
        "cadquery_brep": {
            "available": has_cadquery,
            "formats": ["step", "stl"] if has_cadquery else [],
        },
        **desktop,
        "catia_v5_com": {
            "status": "disabled",
            "enabled": False,
            "available": None,
            "verification_status": "unverified",
            "scope": "acceptance_only",
            "read_only": True,
            "auto_discovery": False,
            "formats": [],
            "note": "Reserved for read-only geometry and assembly comparison. No discovery, registry probe, startup, connection, conversion or drawing generation.",
        },
        "autocad_3dsolid_script": {
            "available": True,
            "note": "Generates controlled Core Console .scr scripts for ACIS 3DSOLID creation.",
        },
    }


_UNSAFE_SCR_PATH_CHARS = frozenset({'"', ";", "\x85", "\u2028", "\u2029"})


def _has_unsafe_scr_char(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _UNSAFE_SCR_PATH_CHARS for ch in text)


def _safe_scr_path(path: Path | str) -> str:
    raw_text = str(path)
    if not raw_text or _has_unsafe_scr_char(raw_text):
        raise ValueError(f"unsafe path character for AutoCAD script: {path!r}")
    p = Path(path)
    if not p.is_absolute() and len(p.parts) == 1 and p.name not in {"", ".", ".."}:
        clean_name = p.name
        if _has_unsafe_scr_char(clean_name):
            raise ValueError(f"unsafe path character for AutoCAD script: {path!r}")
        return f'"{clean_name}"'
    resolved_text = str(p.resolve())
    if _has_unsafe_scr_char(resolved_text):
        raise ValueError(f"unsafe path character for AutoCAD script: {path!r}")
    return f'"{resolved_text}"'


def generate_autocad_3d_script(spec_3d: Model3DSpec, output_dwg_path: Path) -> str:
    """Generate a deterministic AutoCAD Core Console (.scr) script for native ACIS 3DSOLIDs."""

    dwg_literal = _safe_scr_path(output_dwg_path)
    body = spec_3d.body
    lines = [
        "; Controlled AutoCAD Core Console 3DSOLID script generated by cad-operations-skill",
        "FILEDIA 0",
        "CMDDIA 0",
        "_UNITS 2 4 1 2 0 _N",
        "INSUNITS 4",
        "-LAYER _M SOLID3D _C 7 SOLID3D ",
    ]

    if isinstance(body, Box3D):
        hw, hd = body.width / 2.0, body.depth / 2.0
        lines.append(f"_BOX {-hw:.4f},{-hd:.4f},0 {hw:.4f},{hd:.4f},{body.height:.4f}")
        lines.append("_SETVAR USERS1 _LAST")
        for hx, hy, hd_i in body.through_holes:
            r = hd_i / 2.0
            lines.append(f"_CYLINDER {hx:.4f},{hy:.4f},0 {r:.4f} {body.height:.4f}")
            lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, Cylinder3D):
        r_out = body.outer_diameter / 2.0
        lines.append(f"_CYLINDER 0,0,0 {r_out:.4f} {body.height:.4f}")
        if body.bore_diameter > 0:
            r_in = body.bore_diameter / 2.0
            lines.append(f"_CYLINDER 0,0,0 {r_in:.4f} {body.height:.4f}")
            lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, Flange3D):
        r_out = body.outer_diameter / 2.0
        total_h = body.thickness + (body.hub_height if body.hub_height > 0 else 0.0)
        lines.append(f"_CYLINDER 0,0,0 {r_out:.4f} {body.thickness:.4f}")
        if body.hub_height > 0 and body.hub_diameter is not None:
            r_hub = body.hub_diameter / 2.0
            lines.append(f"_CYLINDER 0,0,{body.thickness:.4f} {r_hub:.4f} {body.hub_height:.4f}")
            lines.append("_UNION _ALL ")
        if body.bore_diameter > 0:
            r_bore = body.bore_diameter / 2.0
            lines.append(f"_CYLINDER 0,0,0 {r_bore:.4f} {total_h:.4f}")
            lines.append("_SUBTRACT _P  _L ")
        if body.hole_count > 0 and body.bolt_circle_diameter and body.hole_diameter:
            r_bcd = body.bolt_circle_diameter / 2.0
            r_h = body.hole_diameter / 2.0
            for k in range(body.hole_count):
                ang = 2.0 * pi * k / body.hole_count
                hx, hy = r_bcd * cos(ang), r_bcd * sin(ang)
                lines.append(f"_CYLINDER {hx:.4f},{hy:.4f},0 {r_h:.4f} {body.thickness:.4f}")
                lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, SteppedShaft3D):
        z = 0.0
        for idx, (length, dia) in enumerate(body.steps):
            lines.append(f"_CYLINDER 0,0,{z:.4f} {dia/2.0:.4f} {length:.4f}")
            if idx > 0:
                lines.append("_UNION _ALL ")
            z += length
        if body.bore_diameter > 0:
            lines.append(f"_CYLINDER 0,0,0 {body.bore_diameter/2.0:.4f} {z:.4f}")
            lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, CompoundSolid3D):
        h_b = body.base_height
        if body.base_shape == "box":
            hw, hd = body.width / 2.0, body.depth / 2.0
            lines.append(f"_BOX {-hw:.4f},{-hd:.4f},0 {hw:.4f},{hd:.4f},{h_b:.4f}")
        else:
            lines.append(f"_CYLINDER 0,0,0 {body.outer_diameter/2.0:.4f} {h_b:.4f}")
        for boss in body.bosses:
            if isinstance(boss, CylinderBoss3D):
                lines.append(f"_CYLINDER {boss.x:.4f},{boss.y:.4f},{h_b:.4f} {boss.diameter/2.0:.4f} {boss.height:.4f}")
                lines.append("_UNION _ALL ")
                if boss.bore_diameter > 0:
                    lines.append(f"_CYLINDER {boss.x:.4f},{boss.y:.4f},0 {boss.bore_diameter/2.0:.4f} {h_b + boss.height:.4f}")
                    lines.append("_SUBTRACT _P  _L ")
            else:
                assert isinstance(boss, BoxBoss3D)
                bhw, bhd = boss.width / 2.0, boss.depth / 2.0
                lines.append(
                    f"_BOX {boss.x - bhw:.4f},{boss.y - bhd:.4f},{h_b:.4f} "
                    f"{boss.x + bhw:.4f},{boss.y + bhd:.4f},{h_b + boss.height:.4f}"
                )
                lines.append("_UNION _ALL ")
        for hx, hy, hd_i in body.through_holes:
            lines.append(f"_CYLINDER {hx:.4f},{hy:.4f},0 {hd_i/2.0:.4f} {h_b:.4f}")
            lines.append("_SUBTRACT _P  _L ")
        for cb in body.counterbores:
            z_step = h_b - cb.cbore_depth
            lines.append(f"_CYLINDER {cb.x:.4f},{cb.y:.4f},0 {cb.through_diameter/2.0:.4f} {h_b:.4f}")
            lines.append("_SUBTRACT _P  _L ")
            lines.append(f"_CYLINDER {cb.x:.4f},{cb.y:.4f},{z_step:.4f} {cb.cbore_diameter/2.0:.4f} {cb.cbore_depth:.4f}")
            lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, SlottedBracket3D):
        hw, hh = body.width / 2.0, body.height / 2.0
        r = body.corner_radius
        th = body.thickness
        lines.append(f"_BOX {-hw + r:.4f},{-hh:.4f},0 {hw - r:.4f},{hh:.4f},{th:.4f}")
        lines.append(f"_BOX {-hw:.4f},{-hh + r:.4f},0 {hw:.4f},{hh - r:.4f},{th:.4f}")
        lines.append("_UNION _ALL ")
        for sx in (-1.0, 1.0):
            for sy in (-1.0, 1.0):
                lines.append(f"_CYLINDER {sx * (hw - r):.4f},{sy * (hh - r):.4f},0 {r:.4f} {th:.4f}")
                lines.append("_UNION _ALL ")
        sr = body.slot_width / 2.0
        half_s = (body.slot_length - body.slot_width) / 2.0
        lines.append(f"_BOX {-half_s:.4f},{-sr:.4f},0 {half_s:.4f},{sr:.4f},{th:.4f}")
        lines.append("_SUBTRACT _P  _L ")
        for sx in (-1.0, 1.0):
            lines.append(f"_CYLINDER {sx * half_s:.4f},0,0 {sr:.4f} {th:.4f}")
            lines.append("_SUBTRACT _P  _L ")
        if body.hole_diameter is not None:
            hr = body.hole_diameter / 2.0
            hx, hy = hw - body.hole_inset, hh - body.hole_inset
            for sx in (-1.0, 1.0):
                for sy in (-1.0, 1.0):
                    lines.append(f"_CYLINDER {sx * hx:.4f},{sy * hy:.4f},0 {hr:.4f} {th:.4f}")
                    lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, ExtrudePolygon3D):
        lines.append("_SETVAR DELOBJ 1")
        outer_pts = " ".join(f"{x:.4f},{y:.4f}" for x, y in body.outer_loop)
        lines.append(f"_.PLINE {outer_pts} _C")
        lines.append(f"_.EXTRUDE _L  {body.height:.4f}")
        for inner in body.inner_loops:
            inner_pts = " ".join(f"{x:.4f},{y:.4f}" for x, y in inner)
            lines.append(f"_.PLINE {inner_pts} _C")
            lines.append(f"_.EXTRUDE _L  {body.height:.4f}")
            lines.append("_SUBTRACT _ALL _R _L  _L ")

    elif isinstance(body, BearingCap3D):
        rf = body.flange_diameter / 2.0
        rs = body.spigot_diameter / 2.0
        rb = body.bore_diameter / 2.0
        r_rec = (rs + rb) / 2.0
        tf = body.flange_thickness
        th = body.total_height
        z_fl = tf * 0.65
        lines.append(f"_CYLINDER 0,0,0 {rf:.4f} {tf:.4f}")
        lines.append(f"_CYLINDER 0,0,{tf:.4f} {rs:.4f} {th - tf:.4f}")
        lines.append("_UNION _ALL ")
        lines.append(f"_CYLINDER 0,0,0 {rb:.4f} {th:.4f}")
        lines.append("_SUBTRACT _P  _L ")
        lines.append(f"_CYLINDER 0,0,{z_fl:.4f} {r_rec:.4f} {th - z_fl:.4f}")
        lines.append("_SUBTRACT _P  _L ")
        if body.hole_count > 0:
            r_bcd = body.bolt_circle_diameter / 2.0
            rh = body.hole_diameter / 2.0
            for k in range(body.hole_count):
                ang = 2.0 * pi * k / body.hole_count
                lines.append(f"_CYLINDER {r_bcd * cos(ang):.4f},{r_bcd * sin(ang):.4f},0 {rh:.4f} {tf:.4f}")
                lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, RibbedBracket3D):
        L = body.base_length
        W = body.base_width
        H = body.total_height
        t1 = body.base_thickness
        t2 = body.wall_thickness
        tr = body.rib_thickness
        r_boss = body.boss_hole_diameter / 2.0
        r_mnt = body.mount_hole_diameter / 2.0
        hw = W / 2.0
        hr = tr / 2.0
        z_hole = round(H - max(r_boss + 12.0, H * 0.30), 2)
        x_rib_end = round(L - max(22.0, r_mnt * 3.0), 2)
        z_rib_top = round(
            min(H - 8.0, z_hole - r_boss - 2.5)
            if z_hole - r_boss - 2.5 > t1 + 10.0
            else t1 + (H - t1) * 0.45,
            2,
        )
        lines.append(f"_BOX 0,{-hw:.4f},0 {L:.4f},{hw:.4f},{t1:.4f}")
        lines.append(f"_BOX 0,{-hw:.4f},{t1:.4f} {t2:.4f},{hw:.4f},{H:.4f}")
        if x_rib_end > t2 + 1.0 and z_rib_top > t1 + 1.0 and tr > 0.0:
            lines.append(f"_WEDGE {t2:.4f},{-hr:.4f},{t1:.4f} {x_rib_end:.4f},{hr:.4f},{z_rib_top:.4f}")
        lines.append("_UNION _ALL ")
        if r_boss > 0.0:
            lines.append(f"_CYLINDER 0,0,{z_hole:.4f} {r_boss:.4f} _A {t2:.4f},0,{z_hole:.4f}")
            lines.append("_SUBTRACT _P  _L ")
        if r_mnt > 0.0:
            xm = L - max(18.0, r_mnt * 2.2)
            ym = hw - max(15.0, r_mnt * 1.8)
            for sy in (-1.0, 1.0):
                lines.append(f"_CYLINDER {xm:.4f},{sy * ym:.4f},0 {r_mnt:.4f} {t1:.4f}")
                lines.append("_SUBTRACT _P  _L ")

    elif isinstance(body, SpurGear3D):
        m = body.module_mm
        z = body.teeth
        b = body.face_width
        r_p = m * z / 2.0
        r_a = m * (z + 2.0) / 2.0
        r_f = m * (z - 2.5) / 2.0
        r_bore = body.bore_diameter / 2.0
        dtheta = 2.0 * pi / z

        outer_ccw: list[tuple[float, float]] = []
        for k in range(z):
            tc = k * dtheta
            profile_steps = (
                (tc - 0.36 * dtheta, r_f),
                (tc - 0.25 * dtheta, r_p),
                (tc - 0.13 * dtheta, r_a),
                (tc, r_a),
                (tc + 0.13 * dtheta, r_a),
                (tc + 0.25 * dtheta, r_p),
                (tc + 0.36 * dtheta, r_f),
                (tc + 0.50 * dtheta, r_f),
            )
            for ang, rad in profile_steps:
                outer_ccw.append((rad * cos(ang), rad * sin(ang)))

        lines.append("_SETVAR DELOBJ 1")
        r_core = max(r_bore + 0.5, r_f * 0.92) if r_bore < r_f * 0.92 else r_f * 0.95
        lines.append(f"_CYLINDER 0,0,0 {r_core:.4f} {b:.4f}")
        outer_pts = " ".join(f"{x:.4f},{y:.4f}" for x, y in outer_ccw)
        lines.append(f"_.PLINE {outer_pts} _C")
        lines.append(f"_.EXTRUDE _L  {b:.4f}")
        lines.append("_UNION _ALL ")
        if r_bore > 0.0:
            lines.append(f"_CYLINDER 0,0,0 {r_bore:.4f} {b:.4f}")
            lines.append("_SUBTRACT _P  _L ")
            kw = body.keyway_width if body.keyway_width is not None else round(max(4.0, body.bore_diameter * 0.28), 1)
            kd = body.keyway_depth if body.keyway_depth is not None else round(max(1.8, kw * 0.42), 1)
            x_back = min(r_f - 1.5, r_bore + kd)
            if kw > 0.0 and x_back > r_bore:
                lines.append(f"_BOX 0,{-kw / 2.0:.4f},0 {x_back:.4f},{kw / 2.0:.4f},{b:.4f}")
                lines.append("_SUBTRACT _P  _L ")

    elif getattr(body, "kind", "") in {"loft_3d", "sweep_3d", "shell_3d", "boolean_csg_3d"}:
        from .mesh_kernel import build_solid_mesh

        bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, bmax_z = build_solid_mesh(body, circle_segments=32).actual_bbox_mm()
        lines.append(f"_BOX {bmin_x:.4f},{bmin_y:.4f},{bmin_z:.4f} {bmax_x:.4f},{bmax_y:.4f},{bmax_z:.4f}")

    else:
        raise ValueError(f"unsupported 3D body kind for native 3DSOLID script: {type(body).__name__}")

    lines.extend(
        [
            "_VPOINT 1,-1,1",
            "_ZOOM _E",
            "_SAVEAS",
            "2018",
            dwg_literal,
            "_QUIT _Y",
        ]
    )
    return "\n".join(lines) + "\n"
