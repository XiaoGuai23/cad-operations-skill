"""Enterprise Institute Standard Packs (`.cad-pack`) & Hot-Swappable Standard-Part `BLOCK` Library.

Packages design-institute or factory delivery standards into portable `.cad-pack.zip` bundles containing:
1. `manifest.json` (`cad-enterprise-pack/v1`): organization metadata, drawing-number encoder pattern,
   custom `INSERT + ATTRIB` title-block field mapping, countersignature bar (`会签栏`), and symbol catalog;
2. `standard.yaml`: `DrawingStandard` layer colors, 2:1 lineweights, fonts, and sheet protected zones;
3. Optional `plot_style.ctb`: binary/JSON plot-style table;
4. Parametric & extracted standard-part `BLOCK` symbol library (`hex_bolt_m12`, `socket_screw_m8`,
   `bearing_6205`, `o_ring_seal`, `gate_valve`, `check_valve`, `circuit_breaker_qf`, `earth_ground`, plus
   any custom blocks harvested from a sample DXF).

Security & Reliability Guarantees:
- Strict Zip-Slip & path-traversal defense on archive entries and manifest relative paths (`standard_yaml`,
  `custom_blocks_dxf`, `ctb_file`);
- Idempotent re-application (`apply_enterprise_pack_to_dxf` replaces prior enterprise title blocks, countersignature
  bars, and identical standard symbol placements without ghosting or entity count growth);
- Atomic file persistence via sibling temporary file + `os.replace` (safe for `source_dxf == output_dxf` and
  crash/exception-safe).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any, Literal
import zipfile

import ezdxf
from ezdxf import bbox as dxf_bbox
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cad_skill_core.dxf_metadata import save_dxf
from .profile import DrawingStandard, load_standard
from .sample_learner import learn_standard_from_dxf, save_standard_yaml

_ENT_PACK_APPID = "CAD_ENT_PACK"
_MAX_PACK_MEMBER_COUNT = 128
_MAX_PACK_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB per archive entry
_MAX_PACK_TOTAL_UNCOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MiB across whole archive
_MAX_DRAWING_NO_TEMPLATE_LEN = 128
_SAFE_TEMPLATE_TOKEN_RE = re.compile(
    r"\{(org_code|project_code|discipline|year|seq(?::(?:0?[1-8])?d)?)\}"
)
_COUNTERSIGN_DEPTS: tuple[str, ...] = ("工艺", "结构", "电气", "标准化")


class PackSymbolError(KeyError, ValueError):
    """Raised when a requested pack symbol is undeclared, forbidden, or self-referential."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


BUILTIN_SYMBOL_CATALOG: dict[str, dict[str, str]] = {
    "hex_bolt_m12": {"category": "mechanical_fastener", "title_zh": "GB/T 5782 六角头螺栓 M12"},
    "socket_screw_m8": {"category": "mechanical_fastener", "title_zh": "GB/T 70.1 内六角圆柱头螺钉 M8"},
    "bearing_6205": {"category": "mechanical_bearing", "title_zh": "GB/T 276 深沟球轴承 6205 (25×52×15)"},
    "o_ring_seal": {"category": "mechanical_seal", "title_zh": "GB/T 3452.1 O形橡胶密封圈截面"},
    "gate_valve": {"category": "water_valve", "title_zh": "国标给排水闸阀符号"},
    "check_valve": {"category": "water_valve", "title_zh": "国标给排水止回阀符号"},
    "circuit_breaker_qf": {"category": "electrical_primary", "title_zh": "GB/T 4728 高压断路器符号"},
    "earth_ground": {"category": "electrical_primary", "title_zh": "保护接地符号"},
}


def _validate_safe_pack_relpath(rel_path: str, *, field_name: str) -> str:
    """Validate that a manifest/archive member path stays strictly inside the pack root."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError(f"empty {field_name} path in enterprise pack")
    if "\x00" in rel_path or "\\" in rel_path:
        raise ValueError(f"unsafe {field_name} path containing backslash or NUL in enterprise pack: {rel_path!r}")
    if rel_path.startswith("/") or re.match(r"^[A-Za-z]:", rel_path):
        raise ValueError(f"absolute or drive-qualified {field_name} path is forbidden in enterprise pack: {rel_path!r}")
    posix = PurePosixPath(rel_path)
    parts = posix.parts
    if not parts or any(seg in {"", ".", ".."} for seg in parts):
        raise ValueError(f"path traversal segment in {field_name} is forbidden in enterprise pack: {rel_path!r}")
    return "/".join(parts)


_FORBIDDEN_BLOCK_IDENT_CHARS = frozenset({'<', '>', '/', '\\', '"', ':', ';', '?', '*', '|', '=', '`'})
_PACK_LINETYPE_PATTERNS: dict[str, list[float]] = {
    "CENTER": [2.0, 1.25, -0.25, 0.25, -0.25],
    "CENTER2": [1.0, 0.625, -0.125, 0.125, -0.125],
    "DASHDOT": [2.0, 1.25, -0.25, 0.25, -0.25],
    "HIDDEN": [1.0, 0.5, -0.5],
    "DASHED": [1.0, 0.5, -0.5],
}


def _validate_safe_block_identifier(name: str, *, field_name: str) -> str:
    """Reject empty, anonymous, AutoCAD internal (`*...` / `AC$...`), or illegal-char block names."""
    if not isinstance(name, str) or not name.strip():
        raise PackSymbolError(f"empty {field_name} block/symbol name in enterprise pack")
    cleaned = name.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_BLOCK_IDENT_CHARS for ch in cleaned):
        raise PackSymbolError(f"illegal control or symbol-table character in {field_name}: {name!r}")
    if cleaned.startswith("*") or cleaned.upper().startswith("AC$"):
        raise PackSymbolError(f"system or anonymous block reference is forbidden in {field_name}: {name!r}")
    return cleaned


def _validate_drawing_no_template(template: str) -> str:
    """Strictly validate `drawing_no_template` against format-string bombs and attribute leaks."""
    if not isinstance(template, str) or not template.strip():
        raise ValueError("drawing_no_template must be a non-empty string")
    if len(template) > _MAX_DRAWING_NO_TEMPLATE_LEN:
        raise ValueError(f"drawing_no_template exceeds max length ({_MAX_DRAWING_NO_TEMPLATE_LEN} chars)")
    if any(ch in template for ch in ("\x00", "\r", "\n")):
        raise ValueError("drawing_no_template must not contain NUL or newline characters")
    remainder = _SAFE_TEMPLATE_TOKEN_RE.sub("", template)
    if "{" in remainder or "}" in remainder:
        raise ValueError(
            "unsafe placeholder or format specifier in drawing_no_template; "
            "only {org_code}, {project_code}, {discipline}, {year}, and {seq[:01..08d]} are permitted"
        )
    return template


def _validate_zip_archive_members(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Validate all entries in a `.cad-pack.zip` against Zip-Slip, symlinks, case collisions, and zip-bomb sizes."""
    infos = zf.infolist()
    if len(infos) > _MAX_PACK_MEMBER_COUNT:
        raise ValueError(
            f"enterprise pack archive has too many entries ({len(infos)} > {_MAX_PACK_MEMBER_COUNT})"
        )
    members: dict[str, zipfile.ZipInfo] = {}
    seen_casefold: dict[str, str] = {}
    declared_total_bytes = 0
    for zinfo in infos:
        raw_name = zinfo.filename
        if raw_name.endswith("/"):
            trimmed = raw_name.rstrip("/")
            if trimmed:
                norm_dir = _validate_safe_pack_relpath(trimmed, field_name="zip directory entry")
                folded_dir = f"dir:{norm_dir.casefold()}"
                if folded_dir in seen_casefold and seen_casefold[folded_dir] != norm_dir:
                    raise ValueError(
                        f"case-insensitive duplicate directory entry in enterprise pack archive: {raw_name!r}"
                    )
                seen_casefold[folded_dir] = norm_dir
            continue
        norm_name = _validate_safe_pack_relpath(raw_name, field_name="zip archive entry")
        folded_name = norm_name.casefold()
        if folded_name in seen_casefold:
            raise ValueError(
                f"case-insensitive duplicate entry in enterprise pack archive: "
                f"{raw_name!r} collides with {seen_casefold[folded_name]!r}"
            )
        seen_casefold[folded_name] = norm_name
        unix_mode = (zinfo.external_attr >> 16) & 0o170000
        if unix_mode == 0o120000:
            raise ValueError(f"symlink entry is forbidden in enterprise pack archive: {raw_name!r}")
        if zinfo.file_size < 0 or zinfo.file_size > _MAX_PACK_MEMBER_BYTES:
            raise ValueError(f"enterprise pack entry {raw_name!r} exceeds size limit ({zinfo.file_size} bytes)")
        declared_total_bytes += int(zinfo.file_size)
        if declared_total_bytes > _MAX_PACK_TOTAL_UNCOMPRESSED_BYTES:
            raise ValueError(
                f"enterprise pack archive exceeds total uncompressed size limit "
                f"({declared_total_bytes} > {_MAX_PACK_TOTAL_UNCOMPRESSED_BYTES} bytes)"
            )
        members[norm_name] = zinfo
    return members


def _safe_extract_zip_member(
    zf: zipfile.ZipFile,
    members: Mapping[str, zipfile.ZipInfo],
    rel_path: str,
    dest_root: Path,
    *,
    field_name: str,
    cumulative_bytes: list[int] | None = None,
) -> Path:
    """Safely stream one validated zip member into `dest_root` without `ZipFile.extract` path risks."""
    norm_rel = _validate_safe_pack_relpath(rel_path, field_name=field_name)
    zinfo = members.get(norm_rel)
    if zinfo is None:
        raise ValueError(f"enterprise pack archive is missing required {field_name} entry: {norm_rel!r}")
    root_resolved = dest_root.resolve(strict=True)
    target = (root_resolved / norm_rel).resolve(strict=False)
    if not target.is_relative_to(root_resolved) or target == root_resolved:
        raise ValueError(f"Archive path escaped destination root for {field_name}: {rel_path!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    chunks: list[bytes] = []
    with zf.open(zinfo, "r") as src_fp:
        while True:
            buf = src_fp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > _MAX_PACK_MEMBER_BYTES:
                raise ValueError(f"enterprise pack entry {norm_rel!r} decompressed past {_MAX_PACK_MEMBER_BYTES} bytes")
            if cumulative_bytes is not None:
                cumulative_bytes[0] += len(buf)
                if cumulative_bytes[0] > _MAX_PACK_TOTAL_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"enterprise pack archive decompressed past total limit {_MAX_PACK_TOTAL_UNCOMPRESSED_BYTES} bytes"
                    )
            chunks.append(buf)
    target.write_bytes(b"".join(chunks))
    return target


def _safe_resolve_dir_member(
    pack_dir: Path,
    rel_path: str,
    *,
    field_name: str,
    must_exist: bool = True,
) -> Path | None:
    """Safely resolve a pack member inside an unpacked directory, blocking `..` and escaping symlinks."""
    norm_rel = _validate_safe_pack_relpath(rel_path, field_name=field_name)
    root_resolved = pack_dir.resolve(strict=True)
    candidate = (root_resolved / norm_rel).resolve(strict=False)
    if not candidate.is_relative_to(root_resolved) or candidate == root_resolved:
        raise ValueError(f"enterprise pack directory member escaped pack root for {field_name}: {rel_path!r}")
    if not candidate.is_file():
        if must_exist:
            raise ValueError(f"enterprise pack directory is missing {field_name} file: {norm_rel!r}")
        return None
    return candidate


class EnterpriseTitleBlockSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_name: str = "ENT_TITLE_BLOCK"
    width_mm: float = Field(default=180.0, gt=0.0, le=500.0)
    height_mm: float = Field(default=56.0, gt=0.0, le=300.0)
    include_countersign_bar: bool = True
    drawing_no_template: str = "{org_code}-{discipline}-{seq:04d}"
    attrib_labels: dict[str, str] = Field(
        default_factory=lambda: {
            "ORG_NAME": "设计单位",
            "PROJECT_NAME": "项目名称",
            "DRAWING_TITLE": "图名",
            "DRAWING_NO": "图号",
            "SCALE": "比例",
            "MATERIAL": "材料",
            "DESIGNER": "设计",
            "CHECKER": "校核",
            "APPROVER": "审定",
            "DATE": "日期",
        }
    )

    @model_validator(mode="after")
    def validate_title_block_spec(self) -> EnterpriseTitleBlockSpec:
        raw_bname = self.block_name.strip() if isinstance(self.block_name, str) else ""
        sanitized_bname = re.sub(r"_+", "_", re.sub(r'[<>/\\":;?*|=`]+', "_", raw_bname))
        self.block_name = _validate_safe_block_identifier(sanitized_bname, field_name="title_block.block_name")
        self.drawing_no_template = _validate_drawing_no_template(self.drawing_no_template)
        return self


class EnterprisePackManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["cad-enterprise-pack/v1"] = "cad-enterprise-pack/v1"
    pack_id: str
    organization_name: str
    org_code: str = "DESIGN"
    version: str = "1.0.0"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    standard_yaml: str = "standard.yaml"
    ctb_file: str | None = None
    custom_blocks_dxf: str | None = None
    title_block: EnterpriseTitleBlockSpec = Field(default_factory=EnterpriseTitleBlockSpec)
    available_symbols: list[str] = Field(default_factory=lambda: list(BUILTIN_SYMBOL_CATALOG.keys()))

    @model_validator(mode="after")
    def validate_archive_member_paths(self) -> EnterprisePackManifest:
        self.standard_yaml = _validate_safe_pack_relpath(self.standard_yaml, field_name="standard_yaml")
        if self.ctb_file is not None:
            self.ctb_file = _validate_safe_pack_relpath(self.ctb_file, field_name="ctb_file")
        if self.custom_blocks_dxf is not None:
            self.custom_blocks_dxf = _validate_safe_pack_relpath(self.custom_blocks_dxf, field_name="custom_blocks_dxf")
        tb_upper = self.title_block.block_name.upper()
        cleaned_syms: list[str] = []
        seen_syms: set[str] = set()
        for sym in self.available_symbols:
            valid_sym = _validate_safe_block_identifier(sym, field_name="available_symbols")
            if valid_sym.upper() == tb_upper:
                raise ValueError(f"available_symbols must not reference title block {self.title_block.block_name!r}")
            if valid_sym not in seen_syms:
                seen_syms.add(valid_sym)
                cleaned_syms.append(valid_sym)
        self.available_symbols = cleaned_syms
        return self


def _ensure_builtin_symbol_block(doc: ezdxf.document.Drawing, symbol_name: str) -> str:
    """Create a clean native DXF `BLOCK` definition for `symbol_name` if not already defined."""
    bname = f"STD_{symbol_name.upper()}"
    if bname in doc.blocks:
        return bname
    blk = doc.blocks.new(name=bname)
    lay = "OUTLINE" if "OUTLINE" in doc.layers else "0"
    thin = "THIN" if "THIN" in doc.layers else lay

    if symbol_name == "hex_bolt_m12":
        # Top/front simplified M12 hex head (s=18, h=7.5) + shank Ø12×35
        blk.add_lwpolyline([(-9, 0), (9, 0), (9, 7.5), (-9, 7.5), (-9, 0)], dxfattribs={"layer": lay})
        blk.add_line((-4.5, 0), (-4.5, 7.5), dxfattribs={"layer": thin})
        blk.add_line((4.5, 0), (4.5, 7.5), dxfattribs={"layer": thin})
        blk.add_lwpolyline([(-6, 0), (6, 0), (6, -35), (-6, -35), (-6, 0)], dxfattribs={"layer": lay})
        blk.add_lwpolyline([(-5, -10), (5, -10), (5, -35), (-5, -35)], dxfattribs={"layer": thin})
    elif symbol_name == "socket_screw_m8":
        blk.add_lwpolyline([(-6.5, 0), (6.5, 0), (6.5, 8.0), (-6.5, 8.0), (-6.5, 0)], dxfattribs={"layer": lay})
        blk.add_lwpolyline([(-3.0, 4.0), (3.0, 4.0), (3.0, 8.0), (-3.0, 8.0)], dxfattribs={"layer": thin})
        blk.add_lwpolyline([(-4.0, 0), (4.0, 0), (4.0, -25.0), (-4.0, -25.0), (-4.0, 0)], dxfattribs={"layer": lay})
    elif symbol_name == "bearing_6205":
        # Half-symmetrical bearing cross-section (ID=25, OD=52, B=15)
        blk.add_lwpolyline([(-7.5, 12.5), (7.5, 12.5), (7.5, 26.0), (-7.5, 26.0), (-7.5, 12.5)], dxfattribs={"layer": lay})
        blk.add_circle((0.0, 19.25), 4.2, dxfattribs={"layer": lay})
        blk.add_line((-7.5, 16.5), (-3.8, 16.5), dxfattribs={"layer": thin})
        blk.add_line((3.8, 16.5), (7.5, 16.5), dxfattribs={"layer": thin})
    elif symbol_name == "o_ring_seal":
        blk.add_lwpolyline([(-2.2, -1.8), (2.2, -1.8), (2.2, 1.8), (-2.2, 1.8), (-2.2, -1.8)], dxfattribs={"layer": thin})
        blk.add_circle((0.0, 0.0), 1.75, dxfattribs={"layer": lay})
    elif symbol_name == "gate_valve":
        blk.add_lwpolyline([(-6, -4), (6, 4), (6, -4), (-6, 4), (-6, -4)], dxfattribs={"layer": lay})
        blk.add_line((0, 0), (0, 7), dxfattribs={"layer": lay})
        blk.add_line((-4, 7), (4, 7), dxfattribs={"layer": lay})
    elif symbol_name == "check_valve":
        blk.add_lwpolyline([(-6, -4), (6, 0), (-6, 4), (-6, -4)], dxfattribs={"layer": lay})
        blk.add_line((6, -4), (6, 4), dxfattribs={"layer": lay})
    elif symbol_name == "circuit_breaker_qf":
        blk.add_line((0, -6), (0, -2), dxfattribs={"layer": lay})
        blk.add_line((0, 2), (0, 6), dxfattribs={"layer": lay})
        blk.add_line((-2, -2), (2, 2), dxfattribs={"layer": lay})
        blk.add_line((-2, 2), (2, -2), dxfattribs={"layer": lay})
    elif symbol_name == "earth_ground":
        blk.add_line((0, 0), (0, -3), dxfattribs={"layer": lay})
        blk.add_line((-4, -3), (4, -3), dxfattribs={"layer": lay})
        blk.add_line((-2.6, -4.8), (2.6, -4.8), dxfattribs={"layer": lay})
        blk.add_line((-1.2, -6.6), (1.2, -6.6), dxfattribs={"layer": lay})
    else:
        raise KeyError(f"unknown standard symbol: {symbol_name!r}")
    return bname


def _ensure_enterprise_title_block_def(
    doc: ezdxf.document.Drawing,
    tb_spec: EnterpriseTitleBlockSpec,
    text_style: str,
) -> str:
    bname = tb_spec.block_name
    if bname in doc.blocks:
        blk = doc.blocks.get(bname)
        for old_ent in list(blk):
            blk.delete_entity(old_ent)
    else:
        blk = doc.blocks.new(name=bname)
    w, h = tb_spec.width_mm, tb_spec.height_mm
    frame_l = "FRAME" if "FRAME" in doc.layers else "0"
    thin_l = "THIN" if "THIN" in doc.layers else frame_l
    txt_l = "TEXT" if "TEXT" in doc.layers else frame_l

    # Origin (0, 0) at bottom-right corner of printable frame -> box spans [-w..0, 0..h]
    sx = w / 180.0
    sy = h / 56.0
    st = min(sx, sy)
    y_div1 = round(18.0 * sy, 4)
    y_div2 = round(38.0 * sy, 4)
    x_div1 = round(-110.0 * sx, 4)
    x_div2 = round(-52.0 * sx, 4)
    blk.add_lwpolyline([(-w, 0), (0, 0), (0, h), (-w, h), (-w, 0)], dxfattribs={"layer": frame_l})
    blk.add_line((-w, y_div1), (0, y_div1), dxfattribs={"layer": thin_l})
    blk.add_line((-w, y_div2), (0, y_div2), dxfattribs={"layer": thin_l})
    blk.add_line((x_div1, 0), (x_div1, h), dxfattribs={"layer": thin_l})
    blk.add_line((x_div2, 0), (x_div2, y_div2), dxfattribs={"layer": thin_l})

    # Static field captions + dynamic ATTDEF slots scaled strictly inside [-w, 0] x [0, h]
    slots = [
        ("ORG_NAME", (-106.0, 44.0), 3.5),
        ("PROJECT_NAME", (-176.0, 44.0), 3.0),
        ("DRAWING_TITLE", (-106.0, 24.0), 4.2),
        ("MATERIAL", (-176.0, 24.0), 3.0),
        ("DRAWING_NO", (-48.0, 6.5), 3.2),
        ("SCALE", (-106.0, 6.5), 2.8),
        ("DESIGNER", (-176.0, 10.5), 2.5),
        ("CHECKER", (-144.0, 10.5), 2.5),
        ("APPROVER", (-176.0, 3.0), 2.5),
        ("DATE", (-144.0, 3.0), 2.5),
    ]
    pad_x = min(2.0, 0.04 * w)
    pad_y = min(1.5, 0.05 * h)
    for tag, (ax0, ay0), th0 in slots:
        th = round(max(1.2, th0 * st), 4)
        ax = round(min(-pad_x, max(-w + pad_x, ax0 * sx)), 4)
        ay = round(min(max(pad_y, h - th - pad_y), max(pad_y, ay0 * sy)), 4)
        prompt_zh = tb_spec.attrib_labels.get(tag, tag)
        blk.add_attdef(
            tag=tag,
            insert=(ax, ay),
            text=prompt_zh,
            dxfattribs={"layer": txt_l, "style": text_style, "height": th, "prompt": prompt_zh},
        )
    return bname


def create_enterprise_pack(
    output_pack_path: Path | str,
    *,
    pack_id: str,
    organization_name: str | None = None,
    company_name: str | None = None,
    org_code: str = "INST",
    sample_dxf_path: Path | str | None = None,
    base_standard_profile: str = "gb-mechanical",
    ctb_path: Path | str | None = None,
    drawing_no_template: str = "{org_code}-{discipline}-{seq:04d}",
    include_countersign_bar: bool = True,
) -> dict[str, Any]:
    """Build a portable `.cad-pack.zip` bundle (or unpacked directory manifest) from a preset or sample DXF."""
    resolved_org_name = str(organization_name if organization_name is not None else (company_name or "")).strip()
    if not resolved_org_name:
        raise ValueError("organization_name (or company_name) must be a non-empty string")
    raw_out = Path(output_pack_path).expanduser().resolve()
    write_dir_mode = raw_out.exists() and raw_out.is_dir()
    if write_dir_mode:
        safe_zip_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(pack_id).strip()) or "enterprise-pack"
        out_zip = raw_out / f"{safe_zip_stem}.cad-pack.zip"
    else:
        out_zip = raw_out
        if out_zip.suffix.lower() not in {".zip", ".cadpack"} and not out_zip.name.endswith(".cad-pack.zip"):
            out_zip = out_zip.with_name(f"{out_zip.name}.cad-pack.zip")
        out_zip.parent.mkdir(parents=True, exist_ok=True)

    tb_bname_default = f"{org_code.strip().upper()}_TITLEBLOCK"
    harvested_blocks: list[str] = []
    if sample_dxf_path is not None:
        learned = learn_standard_from_dxf(Path(sample_dxf_path).expanduser().resolve(strict=True), profile_name=pack_id)
        standard = learned.standard
        src_doc = ezdxf.readfile(Path(sample_dxf_path).expanduser().resolve(strict=True))
        for blk in src_doc.blocks:
            bname = str(blk.name).strip()
            if (
                not bname
                or bname.startswith("*")
                or bname.upper().startswith("AC$")
                or bname.upper() == tb_bname_default
                or bname.upper() == "ENT_TITLE_BLOCK"
                or bname.upper().endswith("_TITLEBLOCK")
                or bname.upper().endswith("_TITLE_BLOCK")
            ):
                continue
            if len(list(blk)) > 0:
                harvested_blocks.append(bname)
    else:
        standard = load_standard(base_standard_profile, trusted_builtin_only=True)

    tb_spec = EnterpriseTitleBlockSpec(
        block_name=tb_bname_default,
        include_countersign_bar=include_countersign_bar,
        drawing_no_template=drawing_no_template,
    )
    ctb_rel = "plot_style.ctb" if ctb_path is not None else None
    custom_dxf_rel = "custom_blocks.dxf" if harvested_blocks and sample_dxf_path is not None else None

    manifest = EnterprisePackManifest(
        pack_id=pack_id,
        organization_name=resolved_org_name,
        org_code=org_code.strip().upper(),
        ctb_file=ctb_rel,
        custom_blocks_dxf=custom_dxf_rel,
        title_block=tb_spec,
        available_symbols=[*BUILTIN_SYMBOL_CATALOG.keys(), *harvested_blocks],
    )

    tmp_zip: Path | None = None
    dir_manifest_path: Path | None = None
    try:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            std_file = tdir / "standard.yaml"
            save_standard_yaml(standard, std_file)
            man_file = tdir / "manifest.json"
            man_text = json.dumps(manifest.model_dump(), ensure_ascii=False, indent=2)
            man_file.write_text(man_text, encoding="utf-8")

            with tempfile.NamedTemporaryFile(
                mode="wb",
                suffix=".zip",
                prefix=f".{out_zip.stem}.tmp-",
                dir=out_zip.parent,
                delete=False,
            ) as tf:
                tmp_zip = Path(tf.name)

            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(man_file, arcname="manifest.json")
                zf.write(std_file, arcname="standard.yaml")
                if ctb_path is not None:
                    zf.write(Path(ctb_path).expanduser().resolve(strict=True), arcname="plot_style.ctb")
                if custom_dxf_rel and sample_dxf_path is not None:
                    zf.write(Path(sample_dxf_path).expanduser().resolve(strict=True), arcname="custom_blocks.dxf")

            os.replace(tmp_zip, out_zip)
            tmp_zip = None

            if write_dir_mode:
                dir_manifest_path = raw_out / "manifest.json"
                dir_manifest_path.write_text(man_text, encoding="utf-8")
                save_standard_yaml(standard, raw_out / "standard.yaml")
                if ctb_path is not None:
                    (raw_out / "plot_style.ctb").write_bytes(
                        Path(ctb_path).expanduser().resolve(strict=True).read_bytes()
                    )
                if custom_dxf_rel and sample_dxf_path is not None:
                    (raw_out / "custom_blocks.dxf").write_bytes(
                        Path(sample_dxf_path).expanduser().resolve(strict=True).read_bytes()
                    )
    finally:
        if tmp_zip is not None and tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)

    primary_pack_path = dir_manifest_path if dir_manifest_path is not None else out_zip
    return {
        "pack_path": str(primary_pack_path),
        "zip_path": str(out_zip),
        "manifest_path": str(dir_manifest_path) if dir_manifest_path is not None else None,
        "manifest": manifest.model_dump(),
        "harvested_custom_blocks": harvested_blocks,
    }


def load_enterprise_pack(pack_path: Path | str) -> tuple[EnterprisePackManifest, DrawingStandard]:
    """Load and validate `manifest.json` + `standard.yaml` from a `.cad-pack.zip` archive, directory, or JSON manifest."""
    p = Path(pack_path).expanduser().resolve(strict=True)
    if p.is_file() and p.suffix.lower() == ".json":
        man = EnterprisePackManifest.model_validate(json.loads(p.read_text(encoding="utf-8-sig")))
        base_dir = p.parent
        std_path = _safe_resolve_dir_member(base_dir, man.standard_yaml, field_name="standard_yaml", must_exist=False)
        if man.custom_blocks_dxf is not None:
            _safe_resolve_dir_member(base_dir, man.custom_blocks_dxf, field_name="custom_blocks_dxf", must_exist=False)
        if man.ctb_file is not None:
            _safe_resolve_dir_member(base_dir, man.ctb_file, field_name="ctb_file", must_exist=False)
        std = load_standard(std_path) if std_path is not None else load_standard("gb-mechanical", trusted_builtin_only=True)
        return man, std
    if p.is_dir():
        man_path = _safe_resolve_dir_member(p, "manifest.json", field_name="manifest.json", must_exist=True)
        assert man_path is not None
        man = EnterprisePackManifest.model_validate(json.loads(man_path.read_text(encoding="utf-8-sig")))
        std_path = _safe_resolve_dir_member(p, man.standard_yaml, field_name="standard_yaml", must_exist=True)
        assert std_path is not None
        if man.custom_blocks_dxf is not None:
            _safe_resolve_dir_member(p, man.custom_blocks_dxf, field_name="custom_blocks_dxf", must_exist=False)
        if man.ctb_file is not None:
            _safe_resolve_dir_member(p, man.ctb_file, field_name="ctb_file", must_exist=False)
        std = load_standard(std_path)
        return man, std

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        with zipfile.ZipFile(p, "r") as zf:
            members = _validate_zip_archive_members(zf)
            cumulative_bytes = [0]
            man_extracted = _safe_extract_zip_member(
                zf,
                members,
                "manifest.json",
                tdir,
                field_name="manifest.json",
                cumulative_bytes=cumulative_bytes,
            )
            man = EnterprisePackManifest.model_validate(json.loads(man_extracted.read_text(encoding="utf-8-sig")))
            std_extracted = _safe_extract_zip_member(
                zf,
                members,
                man.standard_yaml,
                tdir,
                field_name="standard_yaml",
                cumulative_bytes=cumulative_bytes,
            )
            if man.custom_blocks_dxf is not None and man.custom_blocks_dxf in members:
                _safe_extract_zip_member(
                    zf,
                    members,
                    man.custom_blocks_dxf,
                    tdir,
                    field_name="custom_blocks_dxf",
                    cumulative_bytes=cumulative_bytes,
                )
            if man.ctb_file is not None and man.ctb_file in members:
                _safe_extract_zip_member(
                    zf,
                    members,
                    man.ctb_file,
                    tdir,
                    field_name="ctb_file",
                    cumulative_bytes=cumulative_bytes,
                )
            std = load_standard(std_extracted)
            return man, std


def encode_enterprise_drawing_number(
    manifest: EnterprisePackManifest,
    *,
    discipline: str = "MECH",
    seq: int = 1,
    project_code: str = "PROJ",
    year: int | None = None,
) -> str:
    """Safely encode drawing numbers via whitelisted regex placeholders (zero `.format()` exposure)."""
    tpl = _validate_drawing_no_template(manifest.title_block.drawing_no_template)
    if isinstance(seq, bool):
        raise ValueError("seq must be an integer, not bool")
    seq_int = int(seq)
    if seq_int < 0 or seq_int > 99_999_999:
        raise ValueError(f"seq out of supported range [0, 99999999]: {seq_int}")
    yr_val = int(year) if year is not None else datetime.now(timezone.utc).year
    org_s = str(manifest.org_code).strip().upper()
    proj_s = str(project_code).strip().upper()
    disc_s = str(discipline).strip().upper()
    year_s = f"{yr_val:04d}"

    def _replace_match(m: re.Match[str]) -> str:
        tok = m.group(1)
        if tok == "org_code":
            return org_s
        if tok == "project_code":
            return proj_s
        if tok == "discipline":
            return disc_s
        if tok == "year":
            return year_s
        if tok == "seq" or tok == "seq:d":
            return str(seq_int)
        if tok.startswith("seq:"):
            spec = tok.split(":", 1)[1][:-1]  # e.g. '04' or '4'
            width = int(spec)
            if spec.startswith("0"):
                return str(seq_int).zfill(width)
            return str(seq_int).rjust(width)
        raise ValueError(f"unsupported template placeholder: {tok!r}")

    return _SAFE_TEMPLATE_TOKEN_RE.sub(_replace_match, tpl)


def _get_ent_pack_xdata_role(ent: Any) -> str | None:
    try:
        if not ent.has_xdata(_ENT_PACK_APPID):
            return None
        tags = ent.get_xdata(_ENT_PACK_APPID)
        for code, val in tags:
            if code == 1000:
                return str(val)
    except Exception:
        return None
    return None


def _tag_ent_pack_xdata(ent: Any, role: str, pack_id: str) -> None:
    ent.set_xdata(_ENT_PACK_APPID, [(1000, role), (1000, pack_id)])


def _is_enterprise_title_block_insert(ent: Any, target_bname_upper: str) -> bool:
    if ent.dxftype() != "INSERT":
        return False
    bname_u = str(ent.dxf.get("name", "") or "").strip().upper()
    return (
        bname_u == target_bname_upper
        or bname_u == "ENT_TITLE_BLOCK"
        or bname_u.endswith("_TITLEBLOCK")
        or bname_u.endswith("_TITLE_BLOCK")
    )


def _merge_collinear_spans(
    raw_spans: list[tuple[float, float, float, str]],
    *,
    coord_tol: float = 0.5,
    gap_tol: float = 1.0,
) -> list[tuple[float, float, float, set[str]]]:
    """Group axis-aligned segments by perpendicular coordinate and merge touching/overlapping intervals."""
    if not raw_spans:
        return []
    buckets: list[list[tuple[float, float, float, str]]] = []
    for coord, t0, t1, hnd in sorted(raw_spans, key=lambda item: (item[0], item[1], item[2])):
        if buckets and abs(coord - buckets[-1][0][0]) <= coord_tol:
            buckets[-1].append((coord, t0, t1, hnd))
        else:
            buckets.append([(coord, t0, t1, hnd)])

    merged: list[tuple[float, float, float, set[str]]] = []
    for grp in buckets:
        avg_coord = sum(it[0] for it in grp) / len(grp)
        intervals = sorted((min(it[1], it[2]), max(it[1], it[2]), it[3]) for it in grp)
        cur_s, cur_e, cur_h = intervals[0][0], intervals[0][1], {intervals[0][2]}
        for ns, ne, nh in intervals[1:]:
            if ns <= cur_e + gap_tol:
                cur_e = max(cur_e, ne)
                cur_h.add(nh)
            else:
                merged.append((avg_coord, cur_s, cur_e, cur_h))
                cur_s, cur_e, cur_h = ns, ne, {nh}
        merged.append((avg_coord, cur_s, cur_e, cur_h))
    return merged


def _extract_sheet_frame_rectangles_on_layers(
    msp: Any,
    allowed_layers: set[str],
    *,
    require_origin_proximity: bool = False,
) -> list[tuple[float, float, float, float, set[str]]]:
    """Extract axis-aligned full-sheet rectangles (`>= 165 x 165 mm`) from `LWPOLYLINE`/`POLYLINE` and `LINE` loops."""
    rects: list[tuple[float, float, float, float, set[str]]] = []
    h_raw: list[tuple[float, float, float, str]] = []
    v_raw: list[tuple[float, float, float, str]] = []
    line_lengths: dict[str, float] = {}

    for ent in msp:
        if not ent.is_alive:
            continue
        lay = str(ent.dxf.get("layer", "") or "").strip().upper()
        if lay not in allowed_layers:
            continue
        dt = ent.dxftype()
        hnd = str(ent.dxf.handle).upper()

        if dt in {"LWPOLYLINE", "POLYLINE"}:
            if dt == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                is_closed = bool(ent.closed)
            else:
                pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                is_closed = bool(ent.is_closed)
            if len(pts) < 4:
                continue
            if not is_closed and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 1.0:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            xmin, xmax = min(xs), max(xs)
            ymin, ymax = min(ys), max(ys)
            if (xmax - xmin) < 165.0 or (ymax - ymin) < 165.0:
                continue
            if require_origin_proximity and (xmin > 60.0 or ymin > 60.0):
                continue
            on_perim = all(
                min(abs(px - xmin), abs(px - xmax), abs(py - ymin), abs(py - ymax)) <= 0.8
                for px, py in pts
            )
            corners_ok = all(
                any(math.hypot(px - cx, py - cy) <= 1.2 for px, py in pts)
                for cx, cy in ((xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax))
            )
            if on_perim and corners_ok:
                rects.append((xmin, ymin, xmax, ymax, {hnd}))
        elif dt == "LINE":
            sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
            ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
            seg_len = math.hypot(ex - sx, ey - sy)
            if seg_len < 15.0:
                continue
            line_lengths[hnd] = seg_len
            if abs(sy - ey) <= 0.4:
                h_raw.append(((sy + ey) * 0.5, sx, ex, hnd))
            elif abs(sx - ex) <= 0.4:
                v_raw.append(((sx + ex) * 0.5, sy, ey, hnd))

    h_spans = [s for s in _merge_collinear_spans(h_raw) if (s[2] - s[1]) >= 165.0]
    v_spans = [s for s in _merge_collinear_spans(v_raw) if (s[2] - s[1]) >= 165.0]
    for i_b in range(len(h_spans)):
        yb, xb0, xb1, hb_hnds = h_spans[i_b]
        for i_t in range(i_b + 1, len(h_spans)):
            yt, xt0, xt1, ht_hnds = h_spans[i_t]
            if (yt - yb) < 165.0:
                continue
            for i_l in range(len(v_spans)):
                xl, yl0, yl1, vl_hnds = v_spans[i_l]
                if require_origin_proximity and (xl > 60.0 or yb > 60.0):
                    continue
                if not (xb0 - 1.2 <= xl <= xb1 + 1.2 and xt0 - 1.2 <= xl <= xt1 + 1.2):
                    continue
                if not (yl0 - 1.2 <= yb and yl1 + 1.2 >= yt):
                    continue
                for i_r in range(i_l + 1, len(v_spans)):
                    xr, yr0, yr1, vr_hnds = v_spans[i_r]
                    if (xr - xl) < 165.0:
                        continue
                    if not (xb0 - 1.2 <= xr <= xb1 + 1.2 and xt0 - 1.2 <= xr <= xt1 + 1.2):
                        continue
                    if not (yr0 - 1.2 <= yb and yr1 + 1.2 >= yt):
                        continue
                    # verify horizontal spans actually cover [xl, xr]
                    if xb0 <= xl + 1.2 and xb1 >= xr - 1.2 and xt0 <= xl + 1.2 and xt1 >= xr - 1.2:
                        rw = xr - xl
                        rh = yt - yb
                        prot = {
                            h
                            for h in (hb_hnds | ht_hnds)
                            if line_lengths.get(h, 0.0) >= 0.90 * rw
                        } | {
                            h
                            for h in (vl_hnds | vr_hnds)
                            if line_lengths.get(h, 0.0) >= 0.90 * rh
                        }
                        rects.append((xl, yb, xr, yt, prot))

    deduped: list[tuple[float, float, float, float, set[str]]] = []
    for x0, y0, x1, y1, hset in rects:
        matched = False
        for idx, (dx0, dy0, dx1, dy1, dhset) in enumerate(deduped):
            if (
                abs(x0 - dx0) <= 0.8
                and abs(y0 - dy0) <= 0.8
                and abs(x1 - dx1) <= 0.8
                and abs(y1 - dy1) <= 0.8
            ):
                dhset.update(hset)
                matched = True
                break
        if not matched:
            deduped.append((x0, y0, x1, y1, set(hset)))
    return deduped


def _detect_inner_work_frame_with_paper_min_x(
    msp: Any,
) -> tuple[tuple[float, float, float, float], set[str], float]:
    """Detect `(fx_min, fy_min, fx_max, fy_max)`, frame handles, and outer paper left edge `paper_x_min`."""
    rects = _extract_sheet_frame_rectangles_on_layers(
        msp,
        {"FRAME", "BORDER", "TK", "图框"},
        require_origin_proximity=False,
    )
    if not rects:
        rects = _extract_sheet_frame_rectangles_on_layers(
            msp,
            {"THIN", "0"},
            require_origin_proximity=True,
        )
    if not rects:
        return (25.0, 10.0, 410.0, 287.0), set(), 0.0

    all_frame_handles: set[str] = set()
    for r in rects:
        all_frame_handles.update(r[4])

    outer = max(rects, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
    ow = outer[2] - outer[0]
    oh = outer[3] - outer[1]
    oarea = ow * oh
    inner_cands = [
        r
        for r in rects
        if r[0] >= outer[0] - 0.8
        and r[1] >= outer[1] - 0.8
        and r[2] <= outer[2] + 0.8
        and r[3] <= outer[3] + 0.8
        and (r[2] - r[0]) * (r[3] - r[1]) < oarea - 100.0
        and (r[2] - r[0]) >= 0.72 * ow
        and (r[3] - r[1]) >= 0.72 * oh
    ]
    if inner_cands:
        chosen = min(inner_cands, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
        paper_x_min = float(outer[0])
    else:
        chosen = outer
        paper_x_min = min(0.0, float(chosen[0]))
    return (float(chosen[0]), float(chosen[1]), float(chosen[2]), float(chosen[3])), all_frame_handles, paper_x_min


def _detect_inner_work_frame(msp: Any) -> tuple[tuple[float, float, float, float], set[str]]:
    """Detect the inner working frame `(fx_min, fy_min, fx_max, fy_max)` and all sheet-frame entity handles."""
    bounds, handles, _paper_x_min = _detect_inner_work_frame_with_paper_min_x(msp)
    return bounds, handles


def _compute_countersign_placement(
    fx_min: float,
    fy_min: float,
    fy_max: float,
    paper_x_min: float = 0.0,
) -> tuple[float, float, float]:
    """Compute `(cs_x0, cs_x1, cs_y)` without overflowing past `paper_x_min` into negative sheet coordinates."""
    left_margin = fx_min - paper_x_min
    if left_margin >= 12.0 - 1e-6:
        return fx_min - 12.0, fx_min, max(fy_min + 20.0, fy_max - 110.0)
    if left_margin >= 8.0 - 1e-6:
        return paper_x_min, fx_min, max(fy_min + 20.0, fy_max - 110.0)
    return fx_min, fx_min + 12.0, max(fy_min, fy_max - 80.0)


_APPROVED_ENTERPRISE_CJK_FONT_STEMS: frozenset[str] = frozenset(
    {
        "simsun",
        "nsimsun",
        "fangsong",
        "simfang",
        "simhei",
        "kaiti",
        "simkai",
        "msyh",
        "msyhbd",
        "microsoftyahei",
        "deng",
        "dengxian",
        "stsong",
        "stheiti",
        "stheitilight",
        "stheitimedium",
        "songti",
        "songtisc",
        "pingfang",
        "pingfangsc",
        "heiti",
        "heitisc",
        "notosanscjk",
        "notosanscjkregular",
        "notosanssc",
        "notosansscvf",
        "notoserifsc",
        "sourcehansans",
        "sourcehansanssc",
        "wqymicrohei",
        "wqyzenhei",
        "unifont",
        "cadciunifont",
        "arialuni",
        "arialunicode",
        "arialunicodems",
        "msyhl",
        "dengb",
        "fangsonggb2312",
        "kaitigb2312",
    }
)


def _normalize_font_family_token(raw_font: str) -> str:
    base = Path(str(raw_font or "").replace("\\", "/")).name.strip()
    low = base.casefold()
    for suf in (".ttf", ".ttc", ".otf", ".shx"):
        if low.endswith(suf):
            base = base[: -len(suf)]
            break
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", base.casefold())


def _is_approved_enterprise_cjk_font(font_name: str) -> bool:
    tok = _normalize_font_family_token(font_name)
    if not tok:
        return False
    if tok in _APPROVED_ENTERPRISE_CJK_FONT_STEMS or tok.startswith(("cadciunifont", "notosanscjk", "notosanssc", "songti", "pingfang", "stheiti")):
        return True
    try:
        from cad_skill_core.fonts.models import load_font_policy

        policy = load_font_policy()
        for cjk_name in policy.cjk:
            ptok = _normalize_font_family_token(cjk_name)
            if ptok and tok == ptok:
                return True
    except Exception:
        pass
    return False


def _resolve_enterprise_pack_style_font(
    doc: ezdxf.document.Drawing,
    raw_font: str,
) -> tuple[str, str]:
    """Resolve `ENT_STD_TEXT` `(font, bigfont)`, replacing `'project-default'` placeholders with real CJK-capable fonts."""
    from cad_skill_core.fonts.style_map import (
        _ensure_shx_suffix,
        is_cjk_bigfont_shx,
        is_single_byte_shx,
        normalize_shx_font_pair,
    )

    cleaned = str(raw_font or "").strip()
    if cleaned.casefold() not in {"", "project-default", "default", "auto"}:
        return normalize_shx_font_pair(cleaned, default_single_byte_shx="gbenor.shx")

    for cand_style in ("normal", "TEXT", "title"):
        if cand_style in doc.styles:
            st_cand = doc.styles.get(cand_style)
            c_font = str(st_cand.dxf.get("font", "") or "").strip()
            c_big = str(st_cand.dxf.get("bigfont", "") or "").strip()
            c_font_is_ttf = c_font.lower().endswith((".ttf", ".ttc", ".otf"))
            if (
                c_big
                and c_big.casefold() not in {"project-default", "default", "auto"}
                and not c_font_is_ttf
                and (is_cjk_bigfont_shx(c_big) or c_big.lower().endswith(".shx"))
            ):
                if (
                    c_font
                    and c_font.casefold() not in {"project-default", "default", "auto"}
                    and not is_cjk_bigfont_shx(c_font)
                    and is_single_byte_shx(c_font)
                ):
                    prim_f = _ensure_shx_suffix(c_font)
                else:
                    prim_f = "gbenor.shx"
                return prim_f, _ensure_shx_suffix(c_big)
            if not c_big and c_font and c_font.casefold() not in {"project-default", "default", "auto", "txt", "txt.shx"}:
                if is_cjk_bigfont_shx(c_font):
                    return normalize_shx_font_pair(c_font, default_single_byte_shx="gbenor.shx")
                if _is_approved_enterprise_cjk_font(c_font):
                    return c_font, ""
    return "gbenor.shx", "gbcbig.shx"


_TITLE_BLOCK_KEYWORDS: tuple[str, ...] = (
    "图号",
    "图名",
    "比例",
    "材料",
    "材质",
    "设计",
    "审核",
    "校核",
    "审定",
    "批准",
    "日期",
    "阶段",
    "重量",
    "设计单位",
    "项目名称",
    "标题栏",
    "图签",
    "TITLE",
    "DRAWING NO",
    "DWG NO",
    "DWGNO",
    "SCALE",
    "CHECKED",
    "APPROVED",
)


_TB_IDENT_ATTR_TAGS: frozenset[str] = frozenset(
    {
        "DRAWING_NO",
        "DWGNO",
        "DWG_NO",
        "DRAWING_TITLE",
        "PROJECT_NAME",
        "ORG_NAME",
        "SCALE",
        "DESIGNER",
        "CHECKER",
        "APPROVER",
        "图纸序号",
        "图纸名称",
        "图签名字",
        "图号",
        "图名",
        "比例",
        "设计",
        "审核",
        "校核",
    }
)


def _is_legacy_title_block_insert(
    ent: Any,
    target_bname_upper: str,
    *,
    doc: Any | None = None,
    tb_zone: tuple[float, float, float, float] | None = None,
    has_legacy_frame: bool = True,
) -> bool:
    """Positively verify a legacy title-block `INSERT` by template identity, title-block attributes, AND corner zone.

    Never matches generic terminal-block names such as `TB_01` or blocks located outside the bottom-right title-block zone.
    """
    if ent.dxftype() != "INSERT":
        return False
    if _is_enterprise_title_block_insert(ent, target_bname_upper):
        return True

    # Spatial gate: any non-pack legacy title block MUST reside inside the bottom-right title-block corner zone!
    eb = _entity_bbox_2d(ent)
    if tb_zone is not None:
        zx0, zy0, zx1, zy1 = tb_zone
        if eb is not None:
            if eb[0] < zx0 - 8.0 or eb[1] < zy0 - 8.0 or eb[2] > zx1 + 8.0 or eb[3] > zy1 + 18.0:
                return False
            bw = eb[2] - eb[0]
        else:
            ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
            if not (zx0 - 8.0 <= float(ins.x) <= zx1 + 8.0 and zy0 - 8.0 <= float(ins.y) <= zy1 + 18.0):
                return False
            bw = 0.0
    else:
        bw = (eb[2] - eb[0]) if eb is not None else 0.0

    bname_raw = str(ent.dxf.get("name", "") or "").strip()
    bname_u = bname_raw.upper()
    attrib_tags = {
        str(att.dxf.get("tag", "") or "").strip().upper()
        for att in getattr(ent, "attribs", ())
    }
    tb_tag_hits = set(attrib_tags & _TB_IDENT_ATTR_TAGS)
    block_kw_hits = 0
    if doc is not None and bname_raw in doc.blocks:
        try:
            blk_def = doc.blocks.get(bname_raw)
            for bent in blk_def:
                bdt = bent.dxftype()
                if bdt == "ATTDEF":
                    btag = str(bent.dxf.get("tag", "") or "").strip().upper()
                    if btag in _TB_IDENT_ATTR_TAGS:
                        tb_tag_hits.add(btag)
                elif bdt in {"TEXT", "MTEXT"}:
                    bt = (
                        str(bent.dxf.get("text", "") or "")
                        if bdt == "TEXT"
                        else (bent.plain_text() if hasattr(bent, "plain_text") else str(getattr(bent, "text", "") or ""))
                    ).upper()
                    if any(kw in bt for kw in _TITLE_BLOCK_KEYWORDS):
                        block_kw_hits += 1
        except Exception:
            pass

    if not has_legacy_frame:
        # Frameless sheet: only replace if docked at bottom-right AND carrying >=2 verified title-block attributes + >=60mm width
        return len(tb_tag_hits) >= 2 and bw >= 60.0

    if len(tb_tag_hits) >= 2 or (len(tb_tag_hits) >= 1 and block_kw_hits >= 1) or block_kw_hits >= 2:
        return True

    explicit_tb_bnames = ("TITLE", "图纸图签", "图签", "标题栏")
    if any(tok in bname_u for tok in explicit_tb_bnames) and bw >= 50.0:
        return True
    return False


_PACK_BASELINE_DICT_KEY = "CAD_SKILL_PACK_BASELINE"


def _entity_preservation_record(ent: Any) -> dict[str, Any]:
    dt = ent.dxftype()
    eb = _entity_bbox_2d(ent)
    rec: dict[str, Any] = {
        "handle": str(ent.dxf.handle).upper(),
        "dxftype": dt,
        "layer": str(ent.dxf.get("layer", "0") or "0"),
        "bbox": [round(v, 3) for v in eb] if eb is not None else None,
    }
    if dt == "INSERT":
        ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
        rec["block_name"] = str(ent.dxf.get("name", "") or "")
        rec["insert_xy"] = [round(float(ins.x), 3), round(float(ins.y), 3)]
    return rec


def _write_pack_baseline_manifest(doc: Any, payload: Mapping[str, Any]) -> None:
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    xr = doc.objects.add_xrecord()
    chunks = [raw_json[i : i + 200] for i in range(0, len(raw_json), 200)] or [""]
    xr.reset([(1, ch) for ch in chunks])
    doc.rootdict[_PACK_BASELINE_DICT_KEY] = xr


def _read_pack_baseline_manifest(doc: Any) -> dict[str, Any] | None:
    if _PACK_BASELINE_DICT_KEY not in doc.rootdict:
        return None
    try:
        xr = doc.rootdict[_PACK_BASELINE_DICT_KEY]
        raw = "".join(str(val) for code, val in xr.tags if code == 1)
        parsed = json.loads(raw) if raw else None
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _has_default_wcs_extrusion(ent: Any) -> bool:
    try:
        ext = ent.dxf.get("extrusion", None)
    except Exception:
        return True
    if ext is None:
        return True
    return abs(float(ext.x)) <= 1e-6 and abs(float(ext.y)) <= 1e-6 and abs(float(ext.z) - 1.0) <= 1e-6


def _entity_bbox_2d(ent: Any) -> tuple[float, float, float, float] | None:
    """Compute robust 2D WCS bounding box `(xmin, ymin, xmax, ymax)` including fast primitive paths & fallback text metrics."""
    dt = ent.dxftype()
    if dt == "LINE":
        try:
            s = ent.dxf.start
            e = ent.dxf.end
            sx, sy = float(s.x), float(s.y)
            ex, ey = float(e.x), float(e.y)
            return (sx if sx < ex else ex, sy if sy < ey else ey, sx if sx > ex else ex, sy if sy > ey else ey)
        except Exception:
            pass
    elif dt == "POINT":
        try:
            loc = ent.dxf.location
            px, py = float(loc.x), float(loc.y)
            return (px, py, px, py)
        except Exception:
            pass
    elif dt == "CIRCLE" and _has_default_wcs_extrusion(ent):
        try:
            c = ent.dxf.center
            cx, cy = float(c.x), float(c.y)
            r = abs(float(ent.dxf.radius))
            return (cx - r, cy - r, cx + r, cy + r)
        except Exception:
            pass
    elif dt == "LWPOLYLINE" and not getattr(ent, "has_arc", True) and _has_default_wcs_extrusion(ent):
        try:
            pts = ent.get_points("xy")
            if pts:
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                return (min(xs), min(ys), max(xs), max(ys))
        except Exception:
            pass

    box_ext: tuple[float, float, float, float] | None = None
    try:
        ext = dxf_bbox.extents([ent])
        if ext is not None and ext.has_data:
            box_ext = (
                float(ext.extmin.x),
                float(ext.extmin.y),
                float(ext.extmax.x),
                float(ext.extmax.y),
            )
    except Exception:
        box_ext = None

    if dt in {"TEXT", "MTEXT"}:
        if dt == "TEXT":
            txt = str(ent.dxf.get("text", "") or "").strip()
            h = max(1.0, float(ent.dxf.get("height", 3.5) or 3.5))
            rot = float(ent.dxf.get("rotation", 0.0) or 0.0)
            try:
                _al, p1, _p2 = ent.get_placement()
                ins_pt = p1 if p1 is not None else ent.dxf.insert
                px, py = float(ins_pt.x), float(ins_pt.y)
            except Exception:
                px, py = float(ent.dxf.insert.x), float(ent.dxf.insert.y)
        else:
            txt = (ent.plain_text() if hasattr(ent, "plain_text") else str(getattr(ent, "text", "") or "")).strip()
            h = max(1.0, float(ent.dxf.get("char_height", 3.5) or 3.5))
            rot = float(ent.get_rotation() if hasattr(ent, "get_rotation") else (ent.dxf.get("rotation", 0.0) or 0.0))
            px, py = float(ent.dxf.insert.x), float(ent.dxf.insert.y)
        lines = txt.splitlines() or [txt]
        w_est = max(
            h * 0.6,
            max((sum(0.95 if ord(ch) > 0x02FF else 0.60 for ch in ln) * h for ln in lines), default=h),
        )
        h_est = h * max(1, len(lines))
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        corners = [
            (px + lx * ca - ly * sa, py + lx * sa + ly * ca)
            for lx in (0.0, w_est)
            for ly in (0.0, h_est)
        ]
        tx0 = min(p[0] for p in corners)
        ty0 = min(p[1] for p in corners)
        tx1 = max(p[0] for p in corners)
        ty1 = max(p[1] for p in corners)
        if box_ext is None:
            return (tx0, ty0, tx1, ty1)
        return (min(box_ext[0], tx0), min(box_ext[1], ty0), max(box_ext[2], tx1), max(box_ext[3], ty1))

    return box_ext


def _detect_loose_title_block_evidence(
    msp: Any,
    *,
    fx_max: float,
    fy_min: float,
    tb_width: float,
    tb_height: float,
    protected_handles: set[str],
    has_legacy_frame: bool,
) -> tuple[bool, tuple[float, float, float, float] | None]:
    """Positively identify whether the bottom-right corner contains an old loose LINE/LWPOLYLINE+TEXT title block."""
    clean_w = max(float(tb_width), 180.0)
    clean_h = max(float(tb_height), 56.0)
    zx0 = fx_max - clean_w - 2.0
    zx1 = fx_max + 2.0
    zy0 = fy_min - 2.0
    zy1 = fy_min + clean_h + 2.0

    explicit_tb_layers = {"FRAME", "BORDER", "TITLE", "TITLEBLOCK", "TK", "图框", "标题栏"}
    candidate_layers = explicit_tb_layers | {"THIN", "TEXT", "0"}

    docked_boxes: list[tuple[float, float, float, float]] = []
    grid_h_lines: list[tuple[float, float, float]] = []
    grid_v_lines: list[tuple[float, float, float]] = []
    keyword_hits = 0
    explicit_layer_box_found = False

    for ent in msp:
        if not ent.is_alive:
            continue
        hnd = str(ent.dxf.handle).upper()
        if hnd in protected_handles:
            continue
        if _get_ent_pack_xdata_role(ent) is not None:
            continue
        lay = str(ent.dxf.get("layer", "") or "").strip().upper()
        if lay not in candidate_layers:
            continue
        dt = ent.dxftype()
        if dt in {"TEXT", "MTEXT"}:
            eb = _entity_bbox_2d(ent)
            if eb is None:
                continue
            if not (zx0 - 2.0 <= eb[0] and eb[2] <= zx1 + 2.0 and zy0 - 2.0 <= eb[1] and eb[3] <= zy1 + 2.0):
                continue
            raw_t = (
                str(ent.dxf.get("text", "") or "")
                if dt == "TEXT"
                else (ent.plain_text() if hasattr(ent, "plain_text") else str(getattr(ent, "text", "") or ""))
            ).upper()
            if any(kw in raw_t for kw in _TITLE_BLOCK_KEYWORDS):
                keyword_hits += 1
        elif dt in {"LWPOLYLINE", "POLYLINE"}:
            if dt == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                closed = bool(ent.closed)
            else:
                pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                closed = bool(ent.is_closed)
            if len(pts) < 4:
                continue
            if not closed and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 1.2:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            bx0, bx1 = min(xs), max(xs)
            by0, by1 = min(ys), max(ys)
            bw, bh = bx1 - bx0, by1 - by0
            if 65.0 <= bw <= (clean_w + 25.0) and 18.0 <= bh <= (clean_h + 35.0):
                if abs(bx1 - fx_max) <= 3.0 and abs(by0 - fy_min) <= 3.0:
                    docked_boxes.append((bx0, by0, bx1, by1))
                    if lay in explicit_tb_layers:
                        explicit_layer_box_found = True
        elif dt == "LINE":
            sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
            ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
            xlo, xhi = min(sx, ex), max(sx, ex)
            ylo, yhi = min(sy, ey), max(sy, ey)
            if xlo < zx0 - 1.5 or xhi > zx1 + 1.5 or ylo < zy0 - 1.5 or yhi > zy1 + 1.5:
                continue
            if abs(sy - ey) <= 0.4 and (xhi - xlo) >= 30.0:
                grid_h_lines.append(((sy + ey) * 0.5, xlo, xhi))
            elif abs(sx - ex) <= 0.4 and (yhi - ylo) >= 12.0:
                grid_v_lines.append(((sx + ex) * 0.5, ylo, yhi))

    if docked_boxes:
        outer_tb = max(docked_boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        has_dividers = (len(grid_h_lines) + len(grid_v_lines)) >= 1
        if has_legacy_frame and (explicit_layer_box_found or has_dividers or keyword_hits >= 1):
            return True, outer_tb
        if not has_legacy_frame and has_dividers and keyword_hits >= 2:
            return True, outer_tb

    # Grid of loose horizontal + vertical lines docked near `(fx_max, fy_min)` with title-block field captions
    touches_right = any(abs(xhi - fx_max) <= 3.0 for _y, _xlo, xhi in grid_h_lines)
    touches_bottom = any(abs(ylo - fy_min) <= 3.0 for _x, ylo, _yhi in grid_v_lines)
    if len(grid_h_lines) >= 2 and len(grid_v_lines) >= 1 and (touches_right or touches_bottom):
        if (has_legacy_frame and keyword_hits >= 1) or keyword_hits >= 2:
            gx0 = min(
                [xlo for _y, xlo, _xhi in grid_h_lines] + [x for x, _ylo, _yhi in grid_v_lines]
            )
            gy1 = max(
                [y for y, _xlo, _xhi in grid_h_lines] + [yhi for _x, _ylo, yhi in grid_v_lines]
            )
            return True, (min(gx0, fx_max - tb_width), fy_min, fx_max, max(gy1, fy_min + tb_height))

    return False, None


def _cleanup_loose_title_block_entities(
    msp: Any,
    *,
    tb_box: tuple[float, float, float, float],
    protected_handles: set[str],
) -> int:
    """Remove verified loose `LINE`/`LWPOLYLINE`/`TEXT`/`MTEXT` title-block primitives inside `tb_box`."""
    zx0 = tb_box[0] - 1.2
    zy0 = tb_box[1] - 1.2
    zx1 = tb_box[2] + 1.2
    zy1 = tb_box[3] + 0.6
    removable_layers = {"FRAME", "BORDER", "THIN", "TEXT", "TITLE", "TITLEBLOCK", "TK", "图框", "标题栏", "0"}
    removable_types = {"LINE", "LWPOLYLINE", "POLYLINE", "TEXT", "MTEXT", "SOLID", "HATCH"}

    removed = 0
    for ent in list(msp):
        if not ent.is_alive:
            continue
        hnd = str(ent.dxf.handle).upper()
        if hnd in protected_handles:
            continue
        if _get_ent_pack_xdata_role(ent) == "STD_SYMBOL":
            continue
        dt = ent.dxftype()
        if dt not in removable_types:
            continue
        lay = str(ent.dxf.get("layer", "") or "").strip().upper()
        if lay not in removable_layers:
            continue

        eb = _entity_bbox_2d(ent)
        in_zone = False
        if eb is not None:
            ex0, ey0, ex1, ey1 = eb
            pad_x = 1.5 if dt in {"TEXT", "MTEXT"} else 0.0
            pad_y = 1.5 if dt in {"TEXT", "MTEXT"} else 0.0
            if zx0 - pad_x <= ex0 and ex1 <= zx1 + pad_x and zy0 - pad_y <= ey0 and ey1 <= zy1 + 0.6:
                in_zone = True

        if in_zone:
            msp.delete_entity(ent)
            removed += 1
    return removed


def _collect_frameless_zone_overlaps(
    msp: Any,
    *,
    tb_rect: tuple[float, float, float, float],
    cs_rect: tuple[float, float, float, float] | None,
    ignored_handles: set[str],
) -> list[dict[str, Any]]:
    """Return preserved user modelspace entities whose 2D bbox overlaps `tb_rect` or `cs_rect`."""
    overlaps: list[dict[str, Any]] = []

    def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return a[2] >= b[0] + 0.05 and a[0] <= b[2] - 0.05 and a[3] >= b[1] + 0.05 and a[1] <= b[3] - 0.05

    for ent in msp:
        if not ent.is_alive:
            continue
        hnd = str(ent.dxf.handle).upper()
        if hnd in ignored_handles:
            continue
        if _get_ent_pack_xdata_role(ent) is not None:
            continue
        eb = _entity_bbox_2d(ent)
        if eb is None:
            continue
        hit_zones: list[str] = []
        if _boxes_overlap(eb, tb_rect):
            hit_zones.append("title_block")
        if cs_rect is not None and _boxes_overlap(eb, cs_rect):
            hit_zones.append("countersign_bar")
        if hit_zones:
            dt = ent.dxftype()
            lay = str(ent.dxf.get("layer", "0") or "0")
            overlaps.append(
                {
                    "handle": hnd,
                    "layer": lay,
                    "type": dt,
                    "dxftype": dt,
                    "bbox": [round(eb[0], 3), round(eb[1], 3), round(eb[2], 3), round(eb[3], 3)],
                    "zone": hit_zones[0] if len(hit_zones) == 1 else "+".join(hit_zones),
                }
            )
    return overlaps


def _is_legacy_countersign_entity(
    ent: Any,
    *,
    cs_x0: float,
    cs_x1: float,
    cs_y: float,
    fx_min: float,
) -> bool:
    """Detect untagged countersignature-bar entities left by an older pack version."""
    dt = ent.dxftype()
    lay = str(ent.dxf.get("layer", "") or "").upper()
    cand_spans = ((cs_x0, cs_x1), (min(fx_min - 12.0, fx_min), max(fx_min - 12.0, fx_min)))
    x_lo = min(s[0] for s in cand_spans) - 1.0
    x_hi = max(max(s[1] for s in cand_spans), 13.0) + 1.0
    if dt == "TEXT" and lay == "TEXT":
        txt = str(ent.dxf.get("text", "") or "").strip()
        style = str(ent.dxf.get("style", "") or "").upper()
        if txt in _COUNTERSIGN_DEPTS and style == "ENT_STD_TEXT":
            ins = ent.dxf.insert
            if x_lo <= float(ins.x) <= x_hi and cs_y - 1.0 <= float(ins.y) <= cs_y + 81.0:
                return True
    elif dt == "LWPOLYLINE" and lay == "THIN":
        pts = [(float(pt[0]), float(pt[1])) for pt in ent.get_points("xy")]
        if len(pts) in {4, 5}:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            if (
                any(abs(min(xs) - s0) <= 0.25 and abs(max(xs) - s1) <= 0.25 for s0, s1 in cand_spans)
                and abs(min(ys) - cs_y) <= 0.25
                and abs(max(ys) - (cs_y + 80.0)) <= 0.25
            ):
                return True
    elif dt == "LINE" and lay == "THIN":
        sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
        ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
        if (
            abs(sy - ey) <= 0.1
            and any(abs(min(sx, ex) - s0) <= 0.25 and abs(max(sx, ex) - s1) <= 0.25 for s0, s1 in cand_spans)
        ):
            if any(abs(sy - (cs_y + idx_cs * 20.0)) <= 0.25 for idx_cs in (1, 2, 3)):
                return True
    return False


def apply_enterprise_pack_to_dxf(
    source_dxf: Path | str,
    pack_path: Path | str,
    output_dxf: Path | str,
    *,
    title_attributes: Mapping[str, str] | None = None,
    discipline: str = "MECH",
    sequence_no: int = 1,
    insert_symbols: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Apply an enterprise `.cad-pack` (layer styles, `INSERT+ATTRIB` title block, countersignature bar & symbols) to a DXF."""
    src_path = Path(source_dxf).expanduser().resolve(strict=True)
    out_path = Path(output_dxf).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    p_pack = Path(pack_path).expanduser().resolve(strict=True)

    manifest, standard = load_enterprise_pack(p_pack)
    doc = ezdxf.readfile(src_path)

    if _ENT_PACK_APPID not in doc.appids:
        doc.appids.add(_ENT_PACK_APPID)

    # 1. Sync enterprise layer colors, linetypes & lineweights
    for lname, lstyle in standard.layers.items():
        lw_hundredths = int(round(lstyle.lineweight_mm * 100.0))
        lt_name = lstyle.linetype
        if lt_name.casefold() != "continuous" and lt_name not in doc.linetypes:
            lt_pat = _PACK_LINETYPE_PATTERNS.get(lt_name.upper(), [1.0, 0.5, -0.5])
            doc.linetypes.add(lt_name, pattern=lt_pat, description=f"{lt_name} enterprise")
        if lname in doc.layers:
            lay_obj = doc.layers.get(lname)
            lay_obj.color = abs(int(lstyle.color))
            lay_obj.dxf.color = abs(int(lstyle.color))
            lay_obj.on()
            lay_obj.thaw()
            lay_obj.dxf.lineweight = lw_hundredths
            if lt_name in doc.linetypes or lt_name.casefold() == "continuous":
                lay_obj.dxf.linetype = lt_name
        else:
            doc.layers.add(lname, color=abs(int(lstyle.color)), linetype=lt_name, lineweight=lw_hundredths)

    # Always sync ENT_STD_TEXT font, width factor & AutoCAD variable height (0.0) on both initial application and upgrades
    txt_style_name = "ENT_STD_TEXT"
    norm_tstyle = standard.text_styles["normal"]
    resolved_ent_font, resolved_ent_bigfont = _resolve_enterprise_pack_style_font(doc, norm_tstyle.font)
    if txt_style_name in doc.styles:
        st_obj = doc.styles.get(txt_style_name)
        st_obj.dxf.font = resolved_ent_font
        st_obj.dxf.bigfont = resolved_ent_bigfont
        st_obj.dxf.width = norm_tstyle.width_factor
        st_obj.dxf.height = 0.0
    else:
        ent_s_attribs: dict[str, Any] = {"width": norm_tstyle.width_factor, "height": 0.0}
        if resolved_ent_bigfont:
            ent_s_attribs["bigfont"] = resolved_ent_bigfont
        doc.styles.add(
            txt_style_name,
            font=resolved_ent_font,
            dxfattribs=ent_s_attribs,
        )

    # Import & refresh custom harvested blocks if pack includes `custom_blocks.dxf`
    if manifest.custom_blocks_dxf:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            c_path: Path | None = None
            if p_pack.is_dir() or p_pack.suffix.lower() == ".json":
                pack_base_dir = p_pack if p_pack.is_dir() else p_pack.parent
                c_path = _safe_resolve_dir_member(
                    pack_base_dir,
                    manifest.custom_blocks_dxf,
                    field_name="custom_blocks_dxf",
                    must_exist=False,
                )
            else:
                with zipfile.ZipFile(p_pack, "r") as zf:
                    members = _validate_zip_archive_members(zf)
                    norm_cb = _validate_safe_pack_relpath(manifest.custom_blocks_dxf, field_name="custom_blocks_dxf")
                    if norm_cb in members:
                        c_path = _safe_extract_zip_member(
                            zf,
                            members,
                            norm_cb,
                            tdir,
                            field_name="custom_blocks_dxf",
                            cumulative_bytes=[0],
                        )
            if c_path is not None:
                from ezdxf.addons import Importer

                lib_doc = ezdxf.readfile(c_path)
                imp = Importer(lib_doc, doc)
                for bname in manifest.available_symbols:
                    if bname in BUILTIN_SYMBOL_CATALOG or bname not in lib_doc.blocks:
                        continue
                    if bname.startswith("*") or bname.upper().startswith("AC$"):
                        continue
                    if bname not in doc.blocks:
                        imp.import_block(bname)
                    else:
                        src_blk = lib_doc.blocks.get(bname)
                        dst_blk = doc.blocks.get(bname)
                        for old_ent in list(dst_blk):
                            dst_blk.delete_entity(old_ent)
                        dst_blk.block.dxf.base_point = src_blk.block.dxf.base_point
                        imp.import_entities(list(src_blk), dst_blk)
                imp.finalize()

    msp = doc.modelspace()
    tb_bname_upper = manifest.title_block.block_name.strip().upper()
    prior_baseline_manifest = _read_pack_baseline_manifest(doc)

    # Snapshot all pre-existing non-pack modelspace entities BEFORE any modifications
    pre_non_pack_records: dict[str, dict[str, Any]] = {}
    for ent in msp:
        if not ent.is_alive:
            continue
        if _get_ent_pack_xdata_role(ent) in {"TITLE_BLOCK", "COUNTERSIGN_BAR", "SHEET_FRAME"}:
            continue
        if _is_enterprise_title_block_insert(ent, tb_bname_upper):
            continue
        rec_e = _entity_preservation_record(ent)
        pre_non_pack_records[rec_e["handle"]] = rec_e

    # 1a. Remove ONLY our own prior enterprise pack XDATA entities / identical pack title-block INSERTs first
    for ent in list(msp):
        if not ent.is_alive:
            continue
        role = _get_ent_pack_xdata_role(ent)
        if role in {"TITLE_BLOCK", "COUNTERSIGN_BAR", "SHEET_FRAME"} or _is_enterprise_title_block_insert(ent, tb_bname_upper):
            msp.delete_entity(ent)

    # 1b. Detect inner work frame FIRST so legacy title-block verification is strictly bounded to the corner zone
    (fx_min, fy_min, fx_max, fy_max), protected_frame_handles, paper_x_min = _detect_inner_work_frame_with_paper_min_x(
        msp
    )
    has_legacy_frame = len(protected_frame_handles) > 0
    tb_w = float(manifest.title_block.width_mm)
    tb_h = float(manifest.title_block.height_mm)
    tb_zone = (fx_max - max(tb_w, 190.0) - 2.0, fy_min - 2.0, fx_max + 2.0, fy_min + max(tb_h, 65.0) + 2.0)

    authorized_replaced_handles: set[str] = set()
    removed_tb_inserts = 0
    for ent in list(msp):
        if not ent.is_alive:
            continue
        h_u = str(ent.dxf.handle).upper()
        if h_u in protected_frame_handles:
            continue
        if _is_legacy_title_block_insert(
            ent,
            tb_bname_upper,
            doc=doc,
            tb_zone=tb_zone,
            has_legacy_frame=has_legacy_frame,
        ):
            authorized_replaced_handles.add(h_u)
            removed_tb_inserts += 1
            msp.delete_entity(ent)

    has_loose_tb, loose_tb_box = _detect_loose_title_block_evidence(
        msp,
        fx_max=fx_max,
        fy_min=fy_min,
        tb_width=manifest.title_block.width_mm,
        tb_height=manifest.title_block.height_mm,
        protected_handles=protected_frame_handles,
        has_legacy_frame=has_legacy_frame,
    )
    has_legacy_tb = bool(removed_tb_inserts > 0 or has_loose_tb)

    cleaned_loose_count = 0
    if has_loose_tb and loose_tb_box is not None:
        before_loose_handles = {str(e.dxf.handle).upper() for e in msp if e.is_alive}
        cleaned_loose_count = _cleanup_loose_title_block_entities(
            msp,
            tb_box=loose_tb_box,
            protected_handles=protected_frame_handles,
        )
        after_loose_handles = {str(e.dxf.handle).upper() for e in msp if e.is_alive}
        authorized_replaced_handles.update(before_loose_handles - after_loose_handles)

    # Left binding margin countersignature bar adaptively docked without overflowing paper_x_min
    cs_x0, cs_x1, cs_y = _compute_countersign_placement(fx_min, fy_min, fy_max, paper_x_min)
    removed_cs_entities = 0
    if has_legacy_frame or has_legacy_tb:
        for ent in list(msp):
            if ent.is_alive and _is_legacy_countersign_entity(
                ent, cs_x0=cs_x0, cs_x1=cs_x1, cs_y=cs_y, fx_min=fx_min
            ):
                authorized_replaced_handles.add(str(ent.dxf.handle).upper())
                msp.delete_entity(ent)
                removed_cs_entities += 1

    # On frameless drawings without any legacy title block, NEVER delete user entities; check overlap & add tagged frame
    tb_rect = (fx_max - tb_w, fy_min, fx_max, fy_min + tb_h)
    cs_rect = (
        (cs_x0, cs_y, cs_x1, cs_y + 80.0)
        if manifest.title_block.include_countersign_bar
        else None
    )

    # Persist protected outside-replacement-zone entity manifest for independent post-audit readback
    if prior_baseline_manifest is not None and isinstance(prior_baseline_manifest.get("protected_outside_entities"), list):
        protected_outside_list = list(prior_baseline_manifest["protected_outside_entities"])
    else:
        protected_outside_list = [
            rec_v
            for h_k, rec_v in sorted(pre_non_pack_records.items())
            if h_k not in authorized_replaced_handles
        ]
    _write_pack_baseline_manifest(
        doc,
        {
            "pack_id": manifest.pack_id,
            "tb_rect": [round(v, 3) for v in tb_rect],
            "cs_rect": [round(v, 3) for v in cs_rect] if cs_rect is not None else None,
            "protected_outside_entities": protected_outside_list,
        },
    )

    title_block_overlaps: list[dict[str, Any]] = []
    audit_issues: list[dict[str, Any]] = []
    raw_overlaps = _collect_frameless_zone_overlaps(
        msp,
        tb_rect=tb_rect,
        cs_rect=cs_rect,
        ignored_handles=protected_frame_handles,
    )
    if not has_legacy_frame and not has_legacy_tb:
        title_block_overlaps = raw_overlaps
        if title_block_overlaps:
            ov_handles = [ov["handle"] for ov in title_block_overlaps]
            audit_issues.append(
                {
                    "code": "FRAMELESS_TITLE_BLOCK_OVERLAP",
                    "severity": "error",
                    "message": (
                        f"无图框原图中有 {len(title_block_overlaps)} 个图元与标准图框标题栏/会签栏区域重叠 "
                        f"(handles: {', '.join(ov_handles[:8])})；已完整保留全部原图图元，请先平移图纸或指定更大图幅"
                    ),
                    "overlapping_handles": ov_handles,
                    "title_block_rect": list(tb_rect),
                }
            )
        else:
            # Clean frameless part with zero overlap -> frame cleanly with XDATA-tagged A3 outer + inner border
            frame_lay = "FRAME" if "FRAME" in doc.layers else "0"
            outer_frame = msp.add_lwpolyline(
                [(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0), (0.0, 0.0)],
                dxfattribs={"layer": frame_lay},
            )
            _tag_ent_pack_xdata(outer_frame, "SHEET_FRAME", manifest.pack_id)
            inner_frame = msp.add_lwpolyline(
                [(fx_min, fy_min), (fx_max, fy_min), (fx_max, fy_max), (fx_min, fy_max), (fx_min, fy_min)],
                dxfattribs={"layer": frame_lay},
            )
            _tag_ent_pack_xdata(inner_frame, "SHEET_FRAME", manifest.pack_id)
    elif raw_overlaps:
        frame_meta_layers = {"FRAME", "BORDER", "TITLE", "TITLEBLOCK", "TK", "图框", "标题栏"}
        interior_overlaps = [
            ov
            for ov in raw_overlaps
            if "countersign_bar" in str(ov.get("zone", ""))
            or str(ov.get("layer", "")).strip().upper() not in frame_meta_layers
        ]
        if interior_overlaps:
            title_block_overlaps = interior_overlaps
            ov_handles = [ov["handle"] for ov in interior_overlaps]
            audit_issues.append(
                {
                    "code": "ENTERPRISE_ZONE_GEOMETRY_OVERLAP",
                    "severity": "error",
                    "message": f"图框内业务图元与院标会签栏/标题栏发生叠压干涉 ({len(interior_overlaps)} 处)",
                    "overlapping_handles": ov_handles,
                }
            )

    # 2. Inject `INSERT + ATTRIB` enterprise title block docked at inner work frame `(fx_max, fy_min)`
    tb_bname = _ensure_enterprise_title_block_def(doc, manifest.title_block, txt_style_name)
    proj_code = str(title_attributes.get("PROJECT_CODE", "PROJ")) if title_attributes else "PROJ"
    auto_dwg_no = encode_enterprise_drawing_number(
        manifest,
        discipline=discipline,
        seq=sequence_no,
        project_code=proj_code,
    )
    attrs_vals = {
        "ORG_NAME": manifest.organization_name,
        "PROJECT_NAME": "标准化工装项目",
        "DRAWING_TITLE": src_path.stem,
        "DRAWING_NO": auto_dwg_no,
        "SCALE": "1:1",
        "MATERIAL": "45钢",
        "DESIGNER": "CAD-Skill",
        "CHECKER": "待校核",
        "APPROVER": "待审定",
        "DATE": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    if title_attributes:
        attrs_vals.update({k.upper(): str(v) for k, v in title_attributes.items()})

    tb_ref = msp.add_blockref(tb_bname, (fx_max, fy_min), dxfattribs={"layer": "FRAME"})
    tb_ref.add_auto_attribs(attrs_vals)
    _tag_ent_pack_xdata(tb_ref, "TITLE_BLOCK", manifest.pack_id)

    # Optional left-margin countersignature bar (`会签栏`) tagged for idempotent replacement
    if manifest.title_block.include_countersign_bar:
        cs_box = msp.add_lwpolyline(
            [(cs_x0, cs_y), (cs_x1, cs_y), (cs_x1, cs_y + 80.0), (cs_x0, cs_y + 80.0), (cs_x0, cs_y)],
            dxfattribs={"layer": "THIN"},
        )
        _tag_ent_pack_xdata(cs_box, "COUNTERSIGN_BAR", manifest.pack_id)
        bar_w = cs_x1 - cs_x0
        txt_pad_x = 1.0 if bar_w < 11.5 else 1.5
        txt_h = 2.0 if bar_w < 11.5 else 2.4
        for idx_cs, dept in enumerate(_COUNTERSIGN_DEPTS):
            ry = cs_y + idx_cs * 20.0
            if idx_cs > 0:
                cs_div = msp.add_line((cs_x0, ry), (cs_x1, ry), dxfattribs={"layer": "THIN"})
                _tag_ent_pack_xdata(cs_div, "COUNTERSIGN_BAR", manifest.pack_id)
            cs_txt = msp.add_text(dept, dxfattribs={"layer": "TEXT", "style": txt_style_name, "height": txt_h})
            cs_txt.set_placement((cs_x0 + txt_pad_x, ry + 8.0))
            _tag_ent_pack_xdata(cs_txt, "COUNTERSIGN_BAR", manifest.pack_id)

    # 3. Place requested standard-part `BLOCK` symbols (validated against manifest & system-block self-references)
    manifest_sym_set = set(manifest.available_symbols)
    placed_symbols: list[dict[str, Any]] = []
    for item in insert_symbols:
        sym = _validate_safe_block_identifier(str(item["symbol"]), field_name="insert_symbols.symbol")
        if sym.upper() == tb_bname_upper:
            raise PackSymbolError(f"symbol {sym!r} must not self-reference enterprise title block")
        if sym not in manifest_sym_set:
            raise PackSymbolError(f"symbol {sym!r} not found in pack {manifest.pack_id!r} manifest")
        x = float(item["x"])
        y = float(item["y"])
        scale = float(item.get("scale", 1.0))
        rot = float(item.get("rotation_deg", 0.0))
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(scale) and math.isfinite(rot)):
            raise ValueError("insert_symbols coordinates, scale, and rotation_deg must be finite numbers")
        if abs(scale) <= 1e-6:
            raise ValueError(f"insert_symbols scale must be non-zero, got {scale}")

        if sym in BUILTIN_SYMBOL_CATALOG:
            target_bname = _ensure_builtin_symbol_block(doc, sym)
        elif sym in doc.blocks:
            target_bname = sym
        else:
            raise PackSymbolError(f"symbol {sym!r} not found in pack {manifest.pack_id!r}")

        for old_ins in [
            e
            for e in msp
            if e.is_alive and e.dxftype() == "INSERT" and str(e.dxf.get("name", "")) == target_bname
        ]:
            if not old_ins.is_alive:
                continue
            if _get_ent_pack_xdata_role(old_ins) != "STD_SYMBOL":
                continue
            ox, oy = float(old_ins.dxf.insert.x), float(old_ins.dxf.insert.y)
            osx = float(old_ins.dxf.get("xscale", 1.0))
            osy = float(old_ins.dxf.get("yscale", 1.0))
            orot = float(old_ins.dxf.get("rotation", 0.0))
            if (
                math.hypot(ox - x, oy - y) <= 1e-4
                and abs(osx - scale) <= 1e-4
                and abs(osy - scale) <= 1e-4
                and abs((orot - rot + 180.0) % 360.0 - 180.0) <= 1e-3
            ):
                msp.delete_entity(old_ins)

        ins = msp.add_blockref(
            target_bname,
            (x, y),
            dxfattribs={"layer": str(item.get("layer", "OUTLINE")), "xscale": scale, "yscale": scale, "rotation": rot},
        )
        _tag_ent_pack_xdata(ins, "STD_SYMBOL", manifest.pack_id)
        placed_symbols.append({"symbol": sym, "block_name": target_bname, "handle": str(ins.dxf.handle).upper(), "xy": [x, y]})

    # 4. Atomic disk persistence via sibling temporary DXF + `os.replace` ONLY after zero-error audit!
    pre_audit = doc.audit()
    if len(pre_audit.errors) > 0:
        raise ValueError(
            f"enterprise pack modified DXF failed pre-save audit ({len(pre_audit.errors)} errors); "
            f"refusing to write {out_path}"
        )

    tmp_dxf: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".dxf",
            prefix=f".{out_path.stem}.tmp-",
            dir=out_path.parent,
            delete=False,
            encoding="utf-8",
        ) as tf:
            tmp_dxf = Path(tf.name)
        save_dxf(doc, tmp_dxf)
        reopened = ezdxf.readfile(tmp_dxf)
        auditor = reopened.audit()
        if len(auditor.errors) > 0:
            raise ValueError(
                f"enterprise pack output DXF failed audit ({len(auditor.errors)} errors); "
                f"refusing to overwrite {out_path}"
            )
        os.replace(tmp_dxf, out_path)
        tmp_dxf = None
    finally:
        if tmp_dxf is not None and tmp_dxf.exists():
            tmp_dxf.unlink(missing_ok=True)

    # Verify zero unauthorized loss of pre-existing entities outside the replacement zone
    reopened_check = ezdxf.readfile(out_path)
    live_after_by_h = {
        str(e.dxf.handle).upper(): _entity_preservation_record(e)
        for e in reopened_check.modelspace()
        if e.is_alive
    }
    lost_outside = [
        rec_p
        for rec_p in protected_outside_list
        if str(rec_p["handle"]).upper() not in live_after_by_h
    ]
    if lost_outside:
        audit_issues.append(
            {
                "code": "OUTSIDE_ZONE_ENTITY_DELETED",
                "severity": "error",
                "deleted_entities": lost_outside,
                "message": f"套用院标后丢失替换区域外的原图实体 ({len(lost_outside)} 处)",
            }
        )

    passed = len(title_block_overlaps) == 0 and len(audit_issues) == 0
    removed_legacy_total = cleaned_loose_count + removed_tb_inserts + removed_cs_entities
    return {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "pack_id": manifest.pack_id,
        "organization_name": manifest.organization_name,
        "encoded_drawing_no": attrs_vals["DRAWING_NO"],
        "title_block_handle": str(tb_ref.dxf.handle).upper(),
        "inner_frame_bounds": [fx_min, fy_min, fx_max, fy_max],
        "countersign_x_span": [cs_x0, cs_x1],
        "has_legacy_frame": has_legacy_frame,
        "has_legacy_title_block": has_legacy_tb,
        "removed_legacy_entities": removed_legacy_total,
        "cleaned_loose_title_entities": cleaned_loose_count,
        "preserved_outside_entity_count": len(protected_outside_list) - len(lost_outside),
        "title_block_overlaps": title_block_overlaps,
        "audit_issues": audit_issues,
        "placed_symbols": placed_symbols,
        "output_dxf": str(out_path),
        "audit_error_count": len(lost_outside),
    }


apply_enterprise_pack = apply_enterprise_pack_to_dxf


def audit_against_enterprise_pack(
    dxf_path: Path | str,
    pack_path: Path | str,
    *,
    source_dxf: Path | str | None = None,
) -> dict[str, Any]:
    """Audit `dxf_path` against an enterprise `.cad-pack` (layers, title-block INSERT, frameless overlaps & outside-zone preservation)."""
    src_path = Path(dxf_path).expanduser().resolve(strict=True)
    p_pack = Path(pack_path).expanduser().resolve(strict=True)
    manifest, standard = load_enterprise_pack(p_pack)
    doc = ezdxf.readfile(src_path)
    msp = doc.modelspace()

    issues: list[dict[str, Any]] = []
    non_pack_frame_ents = [
        e for e in msp if e.is_alive and _get_ent_pack_xdata_role(e) not in {"TITLE_BLOCK", "COUNTERSIGN_BAR", "SHEET_FRAME"}
    ]
    (fx_min, fy_min, fx_max, fy_max), frame_handles, paper_x_min = _detect_inner_work_frame_with_paper_min_x(
        non_pack_frame_ents
    )
    has_legacy_frame = len(frame_handles) > 0
    tb_w = float(manifest.title_block.width_mm)
    tb_h = float(manifest.title_block.height_mm)
    tb_rect = (fx_max - tb_w, fy_min, fx_max, fy_min + tb_h)
    cs_x0, cs_x1, cs_y = _compute_countersign_placement(fx_min, fy_min, fy_max, paper_x_min)
    cs_rect = (
        (cs_x0, cs_y, cs_x1, cs_y + 80.0)
        if manifest.title_block.include_countersign_bar
        else None
    )

    tb_bname_upper = manifest.title_block.block_name.strip().upper()
    tb_inserts = [
        e for e in msp if e.is_alive and e.dxftype() == "INSERT" and str(e.dxf.get("name", "")).strip().upper() == tb_bname_upper
    ]
    if not tb_inserts:
        issues.append(
            {
                "code": "MISSING_ENTERPRISE_TITLE_BLOCK",
                "severity": "error",
                "message": f"未检测到院标图签块 INSERT[{manifest.title_block.block_name}]",
            }
        )
    else:
        tb_ins = tb_inserts[0]
        ins_x, ins_y = float(tb_ins.dxf.insert.x), float(tb_ins.dxf.insert.y)
        sx = float(tb_ins.dxf.get("xscale", 1.0))
        sy = float(tb_ins.dxf.get("yscale", 1.0))
        rot = float(tb_ins.dxf.get("rotation", 0.0))
        if (
            math.hypot(ins_x - fx_max, ins_y - fy_min) > 1.5
            or abs(sx - 1.0) > 1e-3
            or abs(sy - 1.0) > 1e-3
            or abs((rot + 180.0) % 360.0 - 180.0) > 0.1
        ):
            issues.append(
                {
                    "code": "ENTERPRISE_TITLE_BLOCK_TAMPERED",
                    "severity": "error",
                    "message": "院标图签块插入点、缩放比例或旋转角度异常",
                    "expected_insert": [fx_max, fy_min],
                    "actual_insert": [ins_x, ins_y],
                    "xscale": sx,
                    "yscale": sy,
                    "rotation": rot,
                }
            )
        bdef_name = str(tb_ins.dxf.get("name", ""))
        if bdef_name not in doc.blocks or sum(1 for be in doc.blocks.get(bdef_name) if be.is_alive) < 2:
            issues.append(
                {
                    "code": "ENTERPRISE_TITLE_BLOCK_DEF_EMPTY",
                    "severity": "error",
                    "message": f"院标图签块定义 {bdef_name} 为空或缺失",
                }
            )
        att_map = {
            str(att.dxf.get("tag", "") or "").strip().upper(): str(att.dxf.get("text", "") or "").strip()
            for att in getattr(tb_ins, "attribs", ())
        }
        missing_atts = [
            req_tag
            for req_tag in ("ORG_NAME", "DRAWING_TITLE", "DRAWING_NO", "SCALE")
            if not att_map.get(req_tag)
        ]
        if missing_atts:
            issues.append(
                {
                    "code": "ENTERPRISE_TITLE_BLOCK_EMPTY_ATTRIBS",
                    "severity": "error",
                    "missing_tags": missing_atts,
                    "message": f"院标图签块关键属性为空或缺失: {', '.join(missing_atts)}",
                }
            )

    if manifest.title_block.include_countersign_bar:
        has_cs_box = False
        found_depts: set[str] = set()
        for ent in msp:
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            if dt == "LWPOLYLINE":
                eb = _entity_bbox_2d(ent)
                if (
                    eb is not None
                    and abs(eb[0] - cs_x0) <= 1.5
                    and abs(eb[2] - cs_x1) <= 1.5
                    and abs(eb[1] - cs_y) <= 1.5
                    and abs(eb[3] - (cs_y + 80.0)) <= 1.5
                ):
                    has_cs_box = True
            elif dt in {"TEXT", "MTEXT"}:
                txt_v = (
                    str(ent.dxf.get("text", "") or "").strip()
                    if dt == "TEXT"
                    else (ent.plain_text().strip() if hasattr(ent, "plain_text") else "")
                )
                if txt_v in _COUNTERSIGN_DEPTS:
                    ins = ent.dxf.insert
                    if cs_x0 - 2.0 <= float(ins.x) <= cs_x1 + 4.0 and cs_y - 2.0 <= float(ins.y) <= cs_y + 82.0:
                        found_depts.add(txt_v)
        if not has_cs_box or len(found_depts) < len(_COUNTERSIGN_DEPTS):
            issues.append(
                {
                    "code": "MISSING_ENTERPRISE_COUNTERSIGN_BAR",
                    "severity": "error",
                    "message": "缺失或损坏的院标会签栏框线及专业签署栏位",
                }
            )

    for lname, lstyle in standard.layers.items():
        if lname not in doc.layers:
            issues.append(
                {
                    "code": "MISSING_ENTERPRISE_LAYER",
                    "severity": "error",
                    "layer": lname,
                    "message": f"缺失院标图层 {lname}",
                }
            )
            continue
        lay_obj = doc.layers.get(lname)
        raw_dxf_color = int(lay_obj.dxf.get("color", lay_obj.color))
        if raw_dxf_color < 0 or lay_obj.is_off() or lay_obj.is_frozen():
            issues.append(
                {
                    "code": "ENTERPRISE_LAYER_DISABLED",
                    "severity": "error",
                    "layer": lname,
                    "message": f"院标图层 {lname} 被关闭或冻结",
                }
            )
        if abs(int(lay_obj.color)) != int(lstyle.color):
            issues.append(
                {
                    "code": "ENTERPRISE_LAYER_COLOR_MISMATCH",
                    "severity": "error",
                    "layer": lname,
                    "expected_aci": lstyle.color,
                    "actual_aci": abs(int(lay_obj.color)),
                }
            )
        exp_lw = int(round(lstyle.lineweight_mm * 100.0))
        act_lw = int(lay_obj.dxf.get("lineweight", -3))
        if act_lw != exp_lw:
            issues.append(
                {
                    "code": "ENTERPRISE_LAYER_LINEWEIGHT_MISMATCH",
                    "severity": "error",
                    "layer": lname,
                    "expected_lineweight": exp_lw,
                    "actual_lineweight": act_lw,
                }
            )
        act_lt = str(lay_obj.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip()
        if act_lt.casefold() != lstyle.linetype.casefold():
            issues.append(
                {
                    "code": "ENTERPRISE_LAYER_LINETYPE_MISMATCH",
                    "severity": "error",
                    "layer": lname,
                    "expected_linetype": lstyle.linetype,
                    "actual_linetype": act_lt,
                }
            )

    from cad_skill_core.fonts.style_map import dxf_style_matches_font_pair

    norm_tstyle_audit = standard.text_styles.get("normal")
    if "ENT_STD_TEXT" not in doc.styles:
        issues.append(
            {
                "code": "MISSING_ENTERPRISE_TEXT_STYLE",
                "severity": "error",
                "style": "ENT_STD_TEXT",
                "message": "缺失院标字体样式 ENT_STD_TEXT",
            }
        )
    elif norm_tstyle_audit is not None:
        exp_ent_f, exp_ent_big = _resolve_enterprise_pack_style_font(doc, norm_tstyle_audit.font)
        st_ent = doc.styles.get("ENT_STD_TEXT")
        act_ent_f = str(st_ent.dxf.get("font", "") or "").strip()
        act_ent_big = str(st_ent.dxf.get("bigfont", "") or "").strip()
        illegal_ttf_big = act_ent_f.lower().endswith((".ttf", ".ttc", ".otf")) and bool(act_ent_big)
        exact_pair_ok = (
            not illegal_ttf_big
            and act_ent_f.casefold() == exp_ent_f.casefold()
            and act_ent_big.casefold() == exp_ent_big.casefold()
        )
        if illegal_ttf_big or (not exact_pair_ok and not dxf_style_matches_font_pair(st_ent, exp_ent_f, exp_ent_big)):
            issues.append(
                {
                    "code": "ENTERPRISE_TEXT_STYLE_FONT_MISMATCH",
                    "severity": "error",
                    "style": "ENT_STD_TEXT",
                    "expected_font": exp_ent_f,
                    "expected_bigfont": exp_ent_big,
                    "actual_font": act_ent_f,
                    "actual_bigfont": act_ent_big,
                }
            )
        act_ent_h = float(st_ent.dxf.get("height", 0.0) or 0.0)
        if abs(act_ent_h) > 1e-6:
            issues.append(
                {
                    "code": "ENTERPRISE_TEXT_STYLE_FIXED_HEIGHT",
                    "severity": "error",
                    "style": "ENT_STD_TEXT",
                    "expected_height": 0.0,
                    "actual_height": act_ent_h,
                    "message": f"院标文字样式 ENT_STD_TEXT 固定字高必须为 0.0（实测 {act_ent_h}）",
                }
            )

    overlaps = _collect_frameless_zone_overlaps(
        msp,
        tb_rect=tb_rect,
        cs_rect=cs_rect,
        ignored_handles=frame_handles,
    )
    if overlaps and not has_legacy_frame:
        issues.append(
            {
                "code": "FRAMELESS_TITLE_BLOCK_OVERLAP",
                "severity": "error",
                "message": f"无图框图元与院标标题栏/会签栏发生几何重叠 ({len(overlaps)} 处)",
                "overlapping_handles": [ov["handle"] for ov in overlaps],
            }
        )
    elif overlaps and has_legacy_frame:
        frame_meta_layers = {"FRAME", "BORDER", "TITLE", "TITLEBLOCK", "TK", "图框", "标题栏"}
        interior_overlaps = [
            ov
            for ov in overlaps
            if "countersign_bar" in str(ov.get("zone", ""))
            or str(ov.get("layer", "")).strip().upper() not in frame_meta_layers
        ]
        if interior_overlaps:
            issues.append(
                {
                    "code": "ENTERPRISE_ZONE_GEOMETRY_OVERLAP",
                    "severity": "error",
                    "message": f"图框内业务图元与院标会签栏/标题栏发生叠压干涉 ({len(interior_overlaps)} 处)",
                    "overlapping_handles": [ov["handle"] for ov in interior_overlaps],
                }
            )

    # Independent outside-replacement-zone entity preservation check (via explicit `source_dxf` or embedded baseline manifest)
    expected_outside_records: list[dict[str, Any]] = []
    if source_dxf is not None:
        orig_doc = ezdxf.readfile(Path(source_dxf).expanduser().resolve(strict=True))
        orig_msp = orig_doc.modelspace()
        (ofx_min, ofy_min, ofx_max, ofy_max), orig_frame_handles, orig_paper_x_min = _detect_inner_work_frame_with_paper_min_x(
            orig_msp
        )
        orig_has_frame = len(orig_frame_handles) > 0
        otb_zone = (ofx_max - max(tb_w, 190.0) - 2.0, ofy_min - 2.0, ofx_max + 2.0, ofy_min + max(tb_h, 65.0) + 2.0)
        ocs_x0, ocs_x1, ocs_y = _compute_countersign_placement(ofx_min, ofy_min, ofy_max, orig_paper_x_min)
        for oent in orig_msp:
            if not oent.is_alive:
                continue
            if _get_ent_pack_xdata_role(oent) in {"TITLE_BLOCK", "COUNTERSIGN_BAR", "SHEET_FRAME"}:
                continue
            if _is_enterprise_title_block_insert(oent, tb_bname_upper):
                continue
            oh = str(oent.dxf.handle).upper()
            if oh not in orig_frame_handles and _is_legacy_title_block_insert(
                oent, tb_bname_upper, doc=orig_doc, tb_zone=otb_zone, has_legacy_frame=orig_has_frame
            ):
                continue
            if orig_has_frame and _is_legacy_countersign_entity(
                oent, cs_x0=ocs_x0, cs_x1=ocs_x1, cs_y=ocs_y, fx_min=ofx_min
            ):
                continue
            oeb = _entity_bbox_2d(oent)
            if oeb is not None and orig_has_frame:
                if otb_zone[0] - 1.5 <= oeb[0] and oeb[2] <= otb_zone[2] + 1.5 and otb_zone[1] - 1.5 <= oeb[1] and oeb[3] <= otb_zone[3] + 1.5:
                    continue
            expected_outside_records.append(_entity_preservation_record(oent))
    else:
        embedded_bl = _read_pack_baseline_manifest(doc)
        if embedded_bl is not None and isinstance(embedded_bl.get("protected_outside_entities"), list):
            expected_outside_records = list(embedded_bl["protected_outside_entities"])

    if expected_outside_records:
        live_by_h = {str(e.dxf.handle).upper(): _entity_preservation_record(e) for e in msp if e.is_alive}
        missing_or_altered: list[dict[str, Any]] = []
        for exp_rec in expected_outside_records:
            eh = str(exp_rec["handle"]).upper()
            cur_rec = live_by_h.get(eh)
            if cur_rec is None:
                missing_or_altered.append({"reason": "deleted", **exp_rec})
            elif cur_rec.get("dxftype") != exp_rec.get("dxftype") or cur_rec.get("block_name") != exp_rec.get("block_name"):
                missing_or_altered.append({"reason": "mutated", "expected": exp_rec, "actual": cur_rec})
        if missing_or_altered:
            issues.append(
                {
                    "code": "OUTSIDE_ZONE_ENTITY_DELETED",
                    "severity": "error",
                    "message": f"院标替换区域外原图实体丢失或被篡改 ({len(missing_or_altered)} 处)",
                    "missing_or_altered_entities": missing_or_altered,
                }
            )

    has_errors = any(it.get("severity") == "error" for it in issues)
    return {
        "status": "failed" if has_errors else "passed",
        "passed": not has_errors,
        "pack_id": manifest.pack_id,
        "has_legacy_frame": has_legacy_frame,
        "title_block_overlaps": overlaps,
        "issues": issues,
    }


audit_enterprise_pack = audit_against_enterprise_pack


def prepare_enterprise_pack_for_pipeline(
    pack_path: Path | str,
    *,
    base_standard: DrawingStandard,
    spec: Any,
) -> tuple[EnterprisePackManifest, DrawingStandard, DrawingStandard, str]:
    """Load an enterprise `.cad-pack` and construct the pre-layout `DrawingStandard` before `plan_layout()` runs.

    Ensures canonical enterprise layers/colors/lineweights/linetypes, `ENT_STD_TEXT` style, and exact
    enterprise `title_block` protected-zone dimensions are bound *prior* to layout planning and rendering.
    """
    from .profile import ProtectedZone

    p_pack = Path(pack_path).expanduser().resolve(strict=True)
    manifest, pack_standard = load_enterprise_pack(p_pack)

    merged_layers = {**base_standard.layers, **pack_standard.layers}
    merged_text_styles = {**base_standard.text_styles, **pack_standard.text_styles}
    # Keep `ENT_STD_TEXT` out of `pre_layout_standard.text_styles` so `write_dxf` does not lock a fixed
    # style height (`3.5 mm`); `construct_enterprise_pack_on_document` registers `ENT_STD_TEXT` with `height=0.0`.
    merged_text_styles.pop("ENT_STD_TEXT", None)

    has_assembly_bom = (
        str(getattr(getattr(spec, "project", None), "drawing_type", "") or "") == "assembly"
        and bool(getattr(spec, "parts_list", None))
    )
    min_layout_tb_w = 180.0 if has_assembly_bom else 132.0
    min_layout_tb_h = 32.0
    eff_tb_w = max(float(manifest.title_block.width_mm), min_layout_tb_w)
    eff_tb_h = max(float(manifest.title_block.height_mm), min_layout_tb_h)

    merged_zones = dict(base_standard.protected_zones)
    orig_tb = merged_zones.get("title_block")
    if orig_tb is not None:
        merged_zones["title_block"] = orig_tb.model_copy(
            update={
                "width_mm": eff_tb_w,
                "height_mm": eff_tb_h,
            }
        )
    else:
        merged_zones["title_block"] = ProtectedZone(
            anchor="bottom-right",
            width_mm=eff_tb_w,
            height_mm=eff_tb_h,
            margin_mm=0.0,
        )

    pre_layout_standard = base_standard.model_copy(
        update={
            "family": str(spec.standard.family),
            "layers": merged_layers,
            "text_styles": merged_text_styles,
            "dimension": pack_standard.dimension,
            "protected_zones": merged_zones,
        }
    )

    proj_code = str(getattr(spec.project, "drawing_number", "") or "PROJ")
    encoded_no = encode_enterprise_drawing_number(
        manifest,
        discipline="MECH",
        seq=1,
        project_code=re.sub(r"[^A-Za-z0-9_-]+", "", proj_code) or "PROJ",
    )
    extra_font_text = " ".join(
        [
            manifest.organization_name,
            encoded_no,
            "标准化工装项目 设计单位 项目名称 图名 图号 比例 材料 设计 校核 审定 日期 CAD-Skill 待校核 待审定",
            " ".join(_COUNTERSIGN_DEPTS),
        ]
    )
    return manifest, pack_standard, pre_layout_standard, extra_font_text


def construct_enterprise_pack_on_document(
    doc: ezdxf.document.Drawing,
    *,
    manifest: EnterprisePackManifest,
    pack_standard: DrawingStandard,
    pack_path: Path | str,
    spec: Any,
    sheet_width_mm: float,
    sheet_height_mm: float,
) -> dict[str, Any]:
    """Construct enterprise sheet frame, `INSERT+ATTRIB` title block, countersign bar, and custom blocks in-memory.

    Executed once during initial document synthesis *before* saving `drawing.dxf` and rendering previews,
    achieving Compliance-by-Construction with `post_hoc_repairs == 0` (zero post-render entity deletions/mutations).
    """
    p_pack = Path(pack_path).expanduser().resolve(strict=True)
    if _ENT_PACK_APPID not in doc.appids:
        doc.appids.add(_ENT_PACK_APPID)

    # Ensure canonical enterprise linetypes & layer styles match `pack_standard`
    for lname, lstyle in pack_standard.layers.items():
        lw_hundredths = int(round(lstyle.lineweight_mm * 100.0))
        lt_name = lstyle.linetype
        if lt_name.casefold() != "continuous" and lt_name not in doc.linetypes:
            lt_pat = _PACK_LINETYPE_PATTERNS.get(lt_name.upper(), [1.0, 0.5, -0.5])
            doc.linetypes.add(lt_name, pattern=lt_pat, description=f"{lt_name} enterprise")
        if lname in doc.layers:
            lay_obj = doc.layers.get(lname)
            lay_obj.color = abs(int(lstyle.color))
            lay_obj.dxf.color = abs(int(lstyle.color))
            lay_obj.on()
            lay_obj.thaw()
            lay_obj.dxf.lineweight = lw_hundredths
            lay_obj.dxf.linetype = lt_name
        else:
            doc.layers.add(lname, color=abs(int(lstyle.color)), linetype=lt_name, lineweight=lw_hundredths)

    # Ensure ENT_STD_TEXT style uses verified CJK font pair and AutoCAD variable height (`0.0`)
    txt_style_name = "ENT_STD_TEXT"
    norm_tstyle = pack_standard.text_styles["normal"]
    resolved_ent_font, resolved_ent_bigfont = _resolve_enterprise_pack_style_font(doc, norm_tstyle.font)
    if txt_style_name in doc.styles:
        st_obj = doc.styles.get(txt_style_name)
        st_obj.dxf.font = resolved_ent_font
        st_obj.dxf.bigfont = resolved_ent_bigfont
        st_obj.dxf.width = norm_tstyle.width_factor
        st_obj.dxf.height = 0.0
    else:
        ent_s_attribs: dict[str, Any] = {"width": norm_tstyle.width_factor, "height": 0.0}
        if resolved_ent_bigfont:
            ent_s_attribs["bigfont"] = resolved_ent_bigfont
        doc.styles.add(txt_style_name, font=resolved_ent_font, dxfattribs=ent_s_attribs)

    # Import custom blocks from `.cad-pack` if present
    if manifest.custom_blocks_dxf:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            c_path: Path | None = None
            if p_pack.is_dir() or p_pack.suffix.lower() == ".json":
                pack_base_dir = p_pack if p_pack.is_dir() else p_pack.parent
                c_path = _safe_resolve_dir_member(
                    pack_base_dir,
                    manifest.custom_blocks_dxf,
                    field_name="custom_blocks_dxf",
                    must_exist=False,
                )
            else:
                with zipfile.ZipFile(p_pack, "r") as zf:
                    members = _validate_zip_archive_members(zf)
                    norm_cb = _validate_safe_pack_relpath(manifest.custom_blocks_dxf, field_name="custom_blocks_dxf")
                    if norm_cb in members:
                        c_path = _safe_extract_zip_member(
                            zf,
                            members,
                            norm_cb,
                            tdir,
                            field_name="custom_blocks_dxf",
                            cumulative_bytes=[0],
                        )
            if c_path is not None:
                from ezdxf.addons import Importer

                lib_doc = ezdxf.readfile(c_path)
                imp = Importer(lib_doc, doc)
                for bname in manifest.available_symbols:
                    if bname in BUILTIN_SYMBOL_CATALOG or bname not in lib_doc.blocks:
                        continue
                    if bname.startswith("*") or bname.upper().startswith("AC$"):
                        continue
                    if bname not in doc.blocks:
                        imp.import_block(bname)
                imp.finalize()

    msp = doc.modelspace()
    fx_min, fy_min = 10.0, 10.0
    fx_max, fy_max = float(sheet_width_mm) - 10.0, float(sheet_height_mm) - 10.0
    paper_x_min = 0.0

    # Emit outer paper trim border tagged `SHEET_FRAME`
    frame_lay = "FRAME" if "FRAME" in doc.layers else "0"
    outer_frame = msp.add_lwpolyline(
        [(0.0, 0.0), (float(sheet_width_mm), 0.0), (float(sheet_width_mm), float(sheet_height_mm)), (0.0, float(sheet_height_mm)), (0.0, 0.0)],
        dxfattribs={"layer": frame_lay},
    )
    _tag_ent_pack_xdata(outer_frame, "SHEET_FRAME", manifest.pack_id)

    # Construct enterprise `INSERT + ATTRIB` title block directly at `(fx_max, fy_min)`
    tb_bname = _ensure_enterprise_title_block_def(doc, manifest.title_block, txt_style_name)
    raw_proj_no = str(getattr(spec.project, "drawing_number", "") or "PROJ")
    safe_proj_code = re.sub(r"[^A-Za-z0-9_-]+", "", raw_proj_no) or "PROJ"
    encoded_dwg_no = encode_enterprise_drawing_number(
        manifest,
        discipline="MECH",
        seq=1,
        project_code=safe_proj_code,
    )
    mat_text = (
        str(spec.requirements.material.text)
        if getattr(spec.requirements, "material", None) is not None
        else "45钢"
    )
    attrs_vals = {
        "ORG_NAME": manifest.organization_name,
        "PROJECT_NAME": str(spec.project.name or "标准化工装项目"),
        "DRAWING_TITLE": str(spec.project.name or "零件图"),
        "DRAWING_NO": encoded_dwg_no,
        "SCALE": str(spec.sheet.scale),
        "MATERIAL": mat_text,
        "DESIGNER": "CAD-Skill",
        "CHECKER": "待校核",
        "APPROVER": "待审定",
        "DATE": "2026-01-01",
    }
    tb_ref = msp.add_blockref(tb_bname, (fx_max, fy_min), dxfattribs={"layer": frame_lay})
    tb_ref.add_auto_attribs(attrs_vals)
    _tag_ent_pack_xdata(tb_ref, "TITLE_BLOCK", manifest.pack_id)

    cs_x0, cs_x1, cs_y = _compute_countersign_placement(fx_min, fy_min, fy_max, paper_x_min)
    if manifest.title_block.include_countersign_bar:
        cs_box = msp.add_lwpolyline(
            [(cs_x0, cs_y), (cs_x1, cs_y), (cs_x1, cs_y + 80.0), (cs_x0, cs_y + 80.0), (cs_x0, cs_y)],
            dxfattribs={"layer": "THIN"},
        )
        _tag_ent_pack_xdata(cs_box, "COUNTERSIGN_BAR", manifest.pack_id)
        bar_w = cs_x1 - cs_x0
        txt_pad_x = 1.0 if bar_w < 11.5 else 1.5
        txt_h = 2.0 if bar_w < 11.5 else 2.4
        for idx_cs, dept in enumerate(_COUNTERSIGN_DEPTS):
            ry = cs_y + idx_cs * 20.0
            if idx_cs > 0:
                cs_div = msp.add_line((cs_x0, ry), (cs_x1, ry), dxfattribs={"layer": "THIN"})
                _tag_ent_pack_xdata(cs_div, "COUNTERSIGN_BAR", manifest.pack_id)
            cs_txt = msp.add_text(dept, dxfattribs={"layer": "TEXT", "style": txt_style_name, "height": txt_h})
            cs_txt.set_placement((cs_x0 + txt_pad_x, ry + 8.0))
            _tag_ent_pack_xdata(cs_txt, "COUNTERSIGN_BAR", manifest.pack_id)

    return {
        "pack_id": manifest.pack_id,
        "organization_name": manifest.organization_name,
        "title_block_handle": str(tb_ref.dxf.handle).upper(),
        "encoded_drawing_no": attrs_vals["DRAWING_NO"],
        "inner_frame_bounds": [fx_min, fy_min, fx_max, fy_max],
        "countersign_x_span": [cs_x0, cs_x1],
    }

