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
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .profile import DrawingStandard, load_standard
from .sample_learner import learn_standard_from_dxf, save_standard_yaml

_ENT_PACK_APPID = "CAD_ENT_PACK"
_MAX_PACK_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB per archive entry
_COUNTERSIGN_DEPTS: tuple[str, ...] = ("工艺", "结构", "电气", "标准化")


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


def _validate_zip_archive_members(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Validate all entries in a `.cad-pack.zip` against Zip-Slip, symlinks, and zip-bomb sizes."""
    members: dict[str, zipfile.ZipInfo] = {}
    for zinfo in zf.infolist():
        raw_name = zinfo.filename
        if raw_name.endswith("/"):
            trimmed = raw_name.rstrip("/")
            if trimmed:
                _validate_safe_pack_relpath(trimmed, field_name="zip directory entry")
            continue
        norm_name = _validate_safe_pack_relpath(raw_name, field_name="zip archive entry")
        unix_mode = (zinfo.external_attr >> 16) & 0o170000
        if unix_mode == 0o120000:
            raise ValueError(f"symlink entry is forbidden in enterprise pack archive: {raw_name!r}")
        if zinfo.file_size > _MAX_PACK_MEMBER_BYTES:
            raise ValueError(f"enterprise pack entry {raw_name!r} exceeds size limit ({zinfo.file_size} bytes)")
        members[norm_name] = zinfo
    return members


def _safe_extract_zip_member(
    zf: zipfile.ZipFile,
    members: Mapping[str, zipfile.ZipInfo],
    rel_path: str,
    dest_root: Path,
    *,
    field_name: str,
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
    width_mm: float = 180.0
    height_mm: float = 56.0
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
    blk.add_lwpolyline([(-w, 0), (0, 0), (0, h), (-w, h), (-w, 0)], dxfattribs={"layer": frame_l})
    blk.add_line((-w, 18), (0, 18), dxfattribs={"layer": thin_l})
    blk.add_line((-w, 38), (0, 38), dxfattribs={"layer": thin_l})
    blk.add_line((-110, 0), (-110, h), dxfattribs={"layer": thin_l})
    blk.add_line((-52, 0), (-52, 38), dxfattribs={"layer": thin_l})

    # Static field captions + dynamic ATTDEF slots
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
    for tag, (ax, ay), th in slots:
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
    organization_name: str,
    org_code: str = "INST",
    sample_dxf_path: Path | str | None = None,
    base_standard_profile: str = "gb-mechanical",
    ctb_path: Path | str | None = None,
    drawing_no_template: str = "{org_code}-{discipline}-{seq:04d}",
    include_countersign_bar: bool = True,
) -> dict[str, Any]:
    """Build a portable `.cad-pack.zip` bundle from a preset or an institute sample DXF + optional `.ctb`."""
    out_zip = Path(output_pack_path).expanduser().resolve()
    if out_zip.suffix.lower() not in {".zip", ".cadpack"} and not out_zip.name.endswith(".cad-pack.zip"):
        out_zip = out_zip.with_name(f"{out_zip.name}.cad-pack.zip")
    out_zip.parent.mkdir(parents=True, exist_ok=True)

    harvested_blocks: list[str] = []
    if sample_dxf_path is not None:
        learned = learn_standard_from_dxf(Path(sample_dxf_path).expanduser().resolve(strict=True), profile_name=pack_id)
        standard = learned.standard
        src_doc = ezdxf.readfile(Path(sample_dxf_path).expanduser().resolve(strict=True))
        for blk in src_doc.blocks:
            bname = str(blk.name)
            if bname.startswith("*") or bname.upper().startswith("AC$"):
                continue
            if len(list(blk)) > 0:
                harvested_blocks.append(bname)
    else:
        standard = load_standard(base_standard_profile)

    tb_spec = EnterpriseTitleBlockSpec(
        block_name=f"{org_code.upper()}_TITLEBLOCK",
        include_countersign_bar=include_countersign_bar,
        drawing_no_template=drawing_no_template,
    )
    ctb_rel = "plot_style.ctb" if ctb_path is not None else None
    custom_dxf_rel = "custom_blocks.dxf" if harvested_blocks and sample_dxf_path is not None else None

    manifest = EnterprisePackManifest(
        pack_id=pack_id,
        organization_name=organization_name,
        org_code=org_code.upper(),
        ctb_file=ctb_rel,
        custom_blocks_dxf=custom_dxf_rel,
        title_block=tb_spec,
        available_symbols=[*BUILTIN_SYMBOL_CATALOG.keys(), *harvested_blocks],
    )

    tmp_zip: Path | None = None
    try:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            std_file = tdir / "standard.yaml"
            save_standard_yaml(standard, std_file)
            man_file = tdir / "manifest.json"
            man_file.write_text(json.dumps(manifest.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")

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
    finally:
        if tmp_zip is not None and tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)

    return {
        "pack_path": str(out_zip),
        "manifest": manifest.model_dump(),
        "harvested_custom_blocks": harvested_blocks,
    }


def load_enterprise_pack(pack_path: Path | str) -> tuple[EnterprisePackManifest, DrawingStandard]:
    """Load and validate `manifest.json` + `standard.yaml` from a `.cad-pack.zip` archive or directory."""
    p = Path(pack_path).expanduser().resolve(strict=True)
    if p.is_dir():
        man_path = _safe_resolve_dir_member(p, "manifest.json", field_name="manifest.json", must_exist=True)
        assert man_path is not None
        man = EnterprisePackManifest.model_validate(json.loads(man_path.read_text(encoding="utf-8")))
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
            man_extracted = _safe_extract_zip_member(zf, members, "manifest.json", tdir, field_name="manifest.json")
            man = EnterprisePackManifest.model_validate(json.loads(man_extracted.read_text(encoding="utf-8")))
            std_extracted = _safe_extract_zip_member(zf, members, man.standard_yaml, tdir, field_name="standard_yaml")
            std = load_standard(std_extracted)
            return man, std


def encode_enterprise_drawing_number(
    manifest: EnterprisePackManifest,
    *,
    discipline: str = "MECH",
    seq: int = 1,
) -> str:
    return manifest.title_block.drawing_no_template.format(
        org_code=manifest.org_code,
        discipline=discipline.upper(),
        seq=int(seq),
    )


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


def _is_legacy_countersign_entity(
    ent: Any,
    *,
    cs_x: float,
    cs_y: float,
    fx_min: float,
) -> bool:
    """Detect untagged countersignature-bar entities left by an older pack version in `[cs_x, fx_min] x [cs_y, cs_y+80]`."""
    dt = ent.dxftype()
    lay = str(ent.dxf.get("layer", "") or "").upper()
    if dt == "TEXT" and lay == "TEXT":
        txt = str(ent.dxf.get("text", "") or "").strip()
        style = str(ent.dxf.get("style", "") or "").upper()
        if txt in _COUNTERSIGN_DEPTS and style == "ENT_STD_TEXT":
            ins = ent.dxf.insert
            if cs_x - 1.0 <= float(ins.x) <= fx_min + 1.0 and cs_y - 1.0 <= float(ins.y) <= cs_y + 81.0:
                return True
    elif dt == "LWPOLYLINE" and lay == "THIN":
        pts = [(float(pt[0]), float(pt[1])) for pt in ent.get_points("xy")]
        if len(pts) in {4, 5}:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            if (
                abs(min(xs) - cs_x) <= 0.25
                and abs(max(xs) - fx_min) <= 0.25
                and abs(min(ys) - cs_y) <= 0.25
                and abs(max(ys) - (cs_y + 80.0)) <= 0.25
            ):
                return True
    elif dt == "LINE" and lay == "THIN":
        sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
        ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
        if abs(sy - ey) <= 0.1 and abs(min(sx, ex) - cs_x) <= 0.25 and abs(max(sx, ex) - fx_min) <= 0.25:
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

    # 1. Sync enterprise layer colors & lineweights
    for lname, lstyle in standard.layers.items():
        lw_hundredths = int(round(lstyle.lineweight_mm * 100.0))
        if lname in doc.layers:
            lay_obj = doc.layers.get(lname)
            lay_obj.color = lstyle.color
            lay_obj.dxf.lineweight = lw_hundredths
        else:
            doc.layers.add(lname, color=lstyle.color, lineweight=lw_hundredths)

    txt_style_name = "ENT_STD_TEXT"
    if txt_style_name not in doc.styles:
        doc.styles.add(txt_style_name, font=standard.text_styles["normal"].font)

    # Import custom harvested blocks if pack includes `custom_blocks.dxf` (strictly Zip-Slip validated)
    if manifest.custom_blocks_dxf:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            c_path: Path | None = None
            if p_pack.is_dir():
                c_path = _safe_resolve_dir_member(
                    p_pack,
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
                        )
            if c_path is not None:
                from ezdxf.addons import Importer

                lib_doc = ezdxf.readfile(c_path)
                imp = Importer(lib_doc, doc)
                for bname in manifest.available_symbols:
                    if bname not in BUILTIN_SYMBOL_CATALOG and bname in lib_doc.blocks and bname not in doc.blocks:
                        imp.import_block(bname)
                imp.finalize()

    msp = doc.modelspace()
    tb_bname_upper = manifest.title_block.block_name.strip().upper()

    # Remove prior enterprise title-block INSERTs & XDATA-tagged countersignature bars BEFORE computing frame bounds
    for ent in list(msp):
        if not ent.is_alive:
            continue
        role = _get_ent_pack_xdata_role(ent)
        if role in {"TITLE_BLOCK", "COUNTERSIGN_BAR"} or _is_enterprise_title_block_insert(ent, tb_bname_upper):
            msp.delete_entity(ent)

    # Determine bottom-right inner frame corner
    frame_pts = [
        pt
        for e in msp
        if e.is_alive and e.dxftype() == "LWPOLYLINE" and str(e.dxf.get("layer", "")).upper() in {"FRAME", "BORDER"}
        for pt in e.get_points("xy")
    ]
    if frame_pts:
        fx_max = max(float(p[0]) for p in frame_pts)
        fy_min = min(float(p[1]) for p in frame_pts)
        fx_min = min(float(p[0]) for p in frame_pts)
        fy_max = max(float(p[1]) for p in frame_pts)
    else:
        fx_min, fy_min, fx_max, fy_max = 25.0, 10.0, 410.0, 287.0

    cs_x = max(5.0, fx_min - 12.0)
    cs_y = max(fy_min + 20.0, fy_max - 110.0)
    for ent in list(msp):
        if ent.is_alive and _is_legacy_countersign_entity(ent, cs_x=cs_x, cs_y=cs_y, fx_min=fx_min):
            msp.delete_entity(ent)

    # 2. Inject `INSERT + ATTRIB` enterprise title block
    tb_bname = _ensure_enterprise_title_block_def(doc, manifest.title_block, txt_style_name)
    auto_dwg_no = encode_enterprise_drawing_number(manifest, discipline=discipline, seq=sequence_no)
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
            [(cs_x, cs_y), (fx_min, cs_y), (fx_min, cs_y + 80.0), (cs_x, cs_y + 80.0), (cs_x, cs_y)],
            dxfattribs={"layer": "THIN"},
        )
        _tag_ent_pack_xdata(cs_box, "COUNTERSIGN_BAR", manifest.pack_id)
        for idx_cs, dept in enumerate(_COUNTERSIGN_DEPTS):
            ry = cs_y + idx_cs * 20.0
            if idx_cs > 0:
                cs_div = msp.add_line((cs_x, ry), (fx_min, ry), dxfattribs={"layer": "THIN"})
                _tag_ent_pack_xdata(cs_div, "COUNTERSIGN_BAR", manifest.pack_id)
            cs_txt = msp.add_text(dept, dxfattribs={"layer": "TEXT", "style": txt_style_name, "height": 2.4})
            cs_txt.set_placement((cs_x + 1.5, ry + 8.0))
            _tag_ent_pack_xdata(cs_txt, "COUNTERSIGN_BAR", manifest.pack_id)

    # 3. Place requested standard-part `BLOCK` symbols (deduplicated at identical pose for idempotency)
    placed_symbols: list[dict[str, Any]] = []
    for item in insert_symbols:
        sym = str(item["symbol"])
        x = float(item["x"])
        y = float(item["y"])
        scale = float(item.get("scale", 1.0))
        rot = float(item.get("rotation_deg", 0.0))
        if sym in BUILTIN_SYMBOL_CATALOG:
            target_bname = _ensure_builtin_symbol_block(doc, sym)
        elif sym in doc.blocks:
            target_bname = sym
        else:
            raise KeyError(f"symbol {sym!r} not found in pack {manifest.pack_id!r}")

        for old_ins in list(msp.query(f'INSERT[name=="{target_bname}"]')):
            if not old_ins.is_alive:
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

    # 4. Atomic disk persistence via sibling temporary DXF + `os.replace` (safe when `source_dxf == output_dxf`)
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
        doc.saveas(tmp_dxf)
        reopened = ezdxf.readfile(tmp_dxf)
        auditor = reopened.audit()
        os.replace(tmp_dxf, out_path)
        tmp_dxf = None
    finally:
        if tmp_dxf is not None and tmp_dxf.exists():
            tmp_dxf.unlink(missing_ok=True)

    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "pack_id": manifest.pack_id,
        "organization_name": manifest.organization_name,
        "encoded_drawing_no": attrs_vals["DRAWING_NO"],
        "title_block_handle": str(tb_ref.dxf.handle).upper(),
        "placed_symbols": placed_symbols,
        "output_dxf": str(out_path),
        "audit_error_count": len(auditor.errors),
    }
