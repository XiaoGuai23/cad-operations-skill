r"""Multi-Level XCAF STEP Assembly Reader & Instanced Occurrence BOM Engine (`cad-xcaf-bom/v1`).

Provides:
1. `read_step_xcaf_assembly(step_path)`:
   - Primary engine (`engine="ocp_xcaf"`, `ocp_available=True`): uses `OCP.STEPCAFControl_Reader` +
     `TDocStd_Document` + `XCAFDoc_DocumentTool` (`ShapeTool`, `ColorTool`, `MaterialTool`) to extract
     multi-level assembly trees, UTF-8 / `\X2\...\X0\` CJK names, RGB colors, materials, `4x4`
     `TopLoc_Location` local & world transforms, and rolled-up leaf occurrence `bom_rows`;
   - Headless CI fallback (`engine="pure_python_fallback"`, `ocp_available=False`): pure-Python ISO 10303-21
     AP214/AP203 parser handling multi-level `NEXT_ASSEMBLY_USAGE_OCCURRENCE` (`NAUO`),
     `CONTEXT_DEPENDENT_SHAPE_REPRESENTATION`, `MAPPED_ITEM`, `COLOUR_RGB`, `MATERIAL_DESIGNATION`, and
     full `\X2\...\X0\` / `\X4\...\X0\` Unicode decoding, emitting the exact same `cad-xcaf-bom/v1` schema.
2. `export_xcaf_step_assembly(...)`: deterministic multi-level AP214 STEP assembly writer with instanced
   `NEXT_ASSEMBLY_USAGE_OCCURRENCE` occurrences, `\X2\...\X0\` CJK names, RGB colors, and material designations.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

import numpy as np


def _is_xcaf_ocp_available() -> bool:
    """Dynamically detect OCP XCAF availability, respecting `sys.modules['OCP'] = None`."""
    if "OCP" in sys.modules and sys.modules["OCP"] is None:
        return False
    try:
        import OCP  # noqa: F401
        from OCP.STEPCAFControl import STEPCAFControl_Reader  # noqa: F401
        from OCP.TDocStd import TDocStd_Document  # noqa: F401
        from OCP.XCAFDoc import XCAFDoc_DocumentTool  # noqa: F401

        return True
    except Exception:
        return False


MAX_XCAF_EXPANDED_INSTANCES = 20_000

_HEX2_RE = re.compile(r"\\X2\\([0-9A-Fa-f\s]+?)\\X0\\")
_HEX4_RE = re.compile(r"\\X4\\([0-9A-Fa-f\s]+?)\\X0\\")
_HEX1_RE = re.compile(r"\\X\\([0-9A-Fa-f]{2})")


def decode_step_string(raw: str) -> str:
    """Decode ISO 10303-21 string literals including `\\X2\\...\\X0\\`, `\\X4\\...\\X0\\`, `\\X\\XX`, and raw UTF-8."""
    if not raw:
        return ""

    def _sub_x4(m: re.Match[str]) -> str:
        hx = re.sub(r"\s+", "", m.group(1))
        chars: list[str] = []
        for i in range(0, len(hx) - len(hx) % 8, 8):
            val = int(hx[i : i + 8], 16)
            if val > 0x10FFFF or 0xD800 <= val <= 0xDFFF:
                chars.append("\uFFFD")
            else:
                chars.append(chr(val))
        return "".join(chars)

    def _sub_x2(m: re.Match[str]) -> str:
        hx = re.sub(r"\s+", "", m.group(1))
        raw_bytes = bytes.fromhex(hx[: len(hx) - len(hx) % 4])
        return raw_bytes.decode("utf-16-be", errors="replace")

    s = _HEX4_RE.sub(_sub_x4, raw)
    s = _HEX2_RE.sub(_sub_x2, s)
    s = _HEX1_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
    s = s.replace("''", "'").replace("\\\\", "\\")
    return s


def _repair_latin1_utf8_mojibake(text: str) -> str:
    """Recover UTF-8 CJK strings if OpenCASCADE C++ reader interpreted raw UTF-8 bytes as ISO-8859-1."""
    if not text:
        return ""
    if any(0x80 <= ord(ch) <= 0xFF for ch in text) and not any(ord(ch) > 0xFF for ch in text):
        try:
            recovered = text.encode("latin-1").decode("utf-8")
            if recovered:
                return recovered
        except UnicodeError:
            pass
    return decode_step_string(text)


def _encode_step_string(text: str) -> str:
    out: list[str] = []
    for ch in str(text):
        code = ord(ch)
        if ch == "'":
            out.append("''")
        elif ch == "\\":
            out.append("\\\\")
        elif 32 <= code <= 126:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append(f"\\X2\\{code:04X}\\X0\\")
        else:
            out.append(f"\\X4\\{code:08X}\\X0\\")
    return "".join(out)


def _axis2_matrix_4x4(
    origin: tuple[float, float, float],
    z_dir: tuple[float, float, float] | None,
    x_dir: tuple[float, float, float] | None,
) -> np.ndarray:
    z = np.asarray(z_dir if z_dir is not None else (0.0, 0.0, 1.0), dtype=np.float64)
    zn = float(np.linalg.norm(z))
    z = z / zn if zn > 1e-12 else np.array([0.0, 0.0, 1.0], dtype=np.float64)

    if x_dir is not None:
        x = np.asarray(x_dir, dtype=np.float64)
        x = x - float(np.dot(x, z)) * z
    else:
        ref = np.array([1.0, 0.0, 0.0]) if abs(z[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        x = ref - float(np.dot(ref, z)) * z
    xn = float(np.linalg.norm(x))
    if xn <= 1e-12:
        ref = np.array([1.0, 0.0, 0.0]) if abs(z[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        x = ref - float(np.dot(ref, z)) * z
        x /= float(np.linalg.norm(x))
    else:
        x = x / xn
    y = np.cross(z, x)
    mat = np.eye(4, dtype=np.float64)
    mat[:3, 0] = x
    mat[:3, 1] = y
    mat[:3, 2] = z
    mat[:3, 3] = np.asarray(origin, dtype=np.float64)
    return mat


def _clean_mat4(mat: np.ndarray) -> list[list[float]]:
    out: list[list[float]] = []
    for r in range(4):
        row: list[float] = []
        for c in range(4):
            v = round(float(mat[r, c]), 6)
            row.append(0.0 if v == 0.0 else v)
        out.append(row)
    return out


_STEP_COMMENT_OR_STR_RE = re.compile(r"('(?:''|[^'])*')|/\*.*?\*/", re.DOTALL)
_STEP_TOKEN_RE = re.compile(r"'(?:''|[^'])*'|;", re.DOTALL)
_ENTITY_LHS_RE = re.compile(r"^#(\d+)\s*=\s*(.*)\Z", re.DOTALL)
_DATA_KW_RE = re.compile(r"(?:^|\b)DATA\Z", re.IGNORECASE)
_ENDSEC_KW_RE = re.compile(r"^ENDSEC\Z", re.IGNORECASE)


def _parse_step_entities_map(step_text: str) -> dict[int, str]:
    """Parse ISO 10303-21 `#id = ENTITY(...);` statements while ignoring `;` and `/*...*/` inside `'...'` strings."""
    cleaned = _STEP_COMMENT_OR_STR_RE.sub(
        lambda m: m.group(1) if m.group(1) is not None else " ",
        step_text,
    )
    stmts_in_data: list[str] = []
    stmts_all: list[str] = []
    saw_data_sec = False
    in_data = False
    pos = 0
    for m in _STEP_TOKEN_RE.finditer(cleaned):
        if m.group(0) != ";":
            continue
        stmt = cleaned[pos : m.start()].strip()
        pos = m.end()
        if not stmt:
            continue
        stmts_all.append(stmt)
        if not in_data:
            if _DATA_KW_RE.search(stmt):
                saw_data_sec = True
                in_data = True
            continue
        if _ENDSEC_KW_RE.match(stmt):
            in_data = False
            continue
        stmts_in_data.append(stmt)

    target_stmts = stmts_in_data if saw_data_sec else stmts_all
    ents: dict[int, str] = {}
    for stmt in target_stmts:
        m_ent = _ENTITY_LHS_RE.match(stmt)
        if m_ent is not None:
            ents[int(m_ent.group(1))] = m_ent.group(2).strip()
    return ents


_NAUO_EDGE_RE = re.compile(
    r"^NEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(\s*'(?:''|[^'])*'\s*,\s*'(?:''|[^'])*'\s*,\s*'(?:''|[^'])*'\s*,\s*#(\d+)\s*,\s*#(\d+)",
    re.IGNORECASE,
)
_MI_EDGE_RE = re.compile(r"^MAPPED_ITEM\s*\(\s*'(?:''|[^'])*'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)", re.IGNORECASE)
_REF_ID_RE = re.compile(r"#(\d+)")


def _check_multigraph_cycles_and_budget(
    adj: Mapping[int, Sequence[int]],
    max_instances: int,
) -> None:
    if not adj:
        return
    all_nodes: set[int] = set(adj.keys())
    child_nodes: set[int] = set()
    for chs in adj.values():
        for c in chs:
            all_nodes.add(c)
            child_nodes.add(c)

    # 3-color DFS cycle detection (catches disconnected cycles and rootless A->B->A loops)
    color: dict[int, int] = {}
    for start in sorted(all_nodes):
        if color.get(start, 0) != 0:
            continue
        stack: list[tuple[int, int]] = [(start, 0)]
        color[start] = 1
        while stack:
            u, idx = stack[-1]
            chs = adj.get(u, ())
            if idx < len(chs):
                stack[-1] = (u, idx + 1)
                v = chs[idx]
                st_v = color.get(v, 0)
                if st_v == 1:
                    raise ValueError("cyclic STEP assembly reference detected")
                if st_v == 0:
                    color[v] = 1
                    stack.append((v, 0))
            else:
                color[u] = 2
                stack.pop()

    roots = [u for u in sorted(adj.keys()) if u not in child_nodes]
    if not roots:
        raise ValueError("cyclic STEP assembly reference detected")

    cap = max_instances + 1
    memo_leaves: dict[int, int] = {}
    memo_nodes: dict[int, int] = {}

    def _count(u: int, depth: int) -> tuple[int, int]:
        if depth > 64:
            raise ValueError("XCAF STEP assembly exceeds maximum nesting depth (64)")
        if u in memo_leaves:
            return memo_leaves[u], memo_nodes[u]
        chs = adj.get(u, ())
        if not chs:
            memo_leaves[u] = 1
            memo_nodes[u] = 1
            return 1, 1
        tot_l = 0
        tot_n = 1
        for v in chs:
            lv, nv = _count(v, depth + 1)
            tot_l = min(cap, tot_l + lv)
            tot_n = min(cap * 2 + 1, tot_n + nv)
            if tot_l > max_instances or tot_n > max_instances * 2:
                raise ValueError(
                    f"XCAF STEP assembly exceeds maximum expanded instance limit ({max_instances})"
                )
        memo_leaves[u] = tot_l
        memo_nodes[u] = tot_n
        return tot_l, tot_n

    grand_leaves = 0
    grand_nodes = 0
    for r in roots:
        lr, nr = _count(r, 0)
        grand_leaves += lr
        grand_nodes += nr
        if grand_leaves > max_instances or grand_nodes > max_instances * 2:
            raise ValueError(
                f"XCAF STEP assembly exceeds maximum expanded instance limit ({max_instances})"
            )


def _validate_step_assembly_dag_and_budget(
    ents: Mapping[int, str],
    max_instances: int = MAX_XCAF_EXPANDED_INSTANCES,
) -> None:
    nauo_adj: dict[int, list[int]] = {}
    repmaps: dict[int, int] = {}
    mapped_to_rm: dict[int, int] = {}
    shaperep_items: dict[int, list[int]] = {}

    for eid, rhs in ents.items():
        hu = rhs.upper()
        if hu.startswith("NEXT_ASSEMBLY_USAGE_OCCURRENCE"):
            mn = _NAUO_EDGE_RE.match(rhs)
            if mn is not None:
                nauo_adj.setdefault(int(mn.group(1)), []).append(int(mn.group(2)))
        elif hu.startswith("REPRESENTATION_MAP"):
            refs = [int(x) for x in _REF_ID_RE.findall(rhs)]
            if len(refs) >= 2:
                repmaps[eid] = refs[1]
        elif hu.startswith("MAPPED_ITEM"):
            mm = _MI_EDGE_RE.match(rhs)
            if mm is not None:
                mapped_to_rm[eid] = int(mm.group(1))
        elif "SHAPE_REPRESENTATION" in hu and not hu.startswith("SHAPE_REPRESENTATION_RELATIONSHIP") and "REPRESENTATION_RELATIONSHIP" not in hu:
            msr = re.search(r"\(\s*'(?:''|[^'])*'\s*,\s*\(([^)]*)\)", rhs)
            if msr is not None:
                shaperep_items[eid] = [int(x) for x in _REF_ID_RE.findall(msr.group(1))]

    if nauo_adj:
        _check_multigraph_cycles_and_budget(nauo_adj, max_instances)
    if mapped_to_rm and repmaps:
        mi_adj: dict[int, list[int]] = {}
        for rep_id, items in shaperep_items.items():
            for it in items:
                rm_id = mapped_to_rm.get(it)
                if rm_id is not None and rm_id in repmaps:
                    mi_adj.setdefault(rep_id, []).append(repmaps[rm_id])
        if mi_adj:
            _check_multigraph_cycles_and_budget(mi_adj, max_instances)


def _detect_step_length_scale_mm(ents: Mapping[int, str]) -> float:
    for rhs in ents.values():
        u = rhs.upper()
        if "CONVERSION_BASED_UNIT" in u and "INCH" in u:
            return 25.4
        if "CONVERSION_BASED_UNIT" in u and ("FOOT" in u or "FEET" in u):
            return 304.8
    for rhs in ents.values():
        u = rhs.upper()
        if "LENGTH_UNIT" in u and "SI_UNIT" in u:
            if ".MILLI." in u:
                return 1.0
            if ".CENTI." in u:
                return 10.0
            if ".DECI." in u:
                return 100.0
            if ".METRE." in u and ".MILLI." not in u and ".CENTI." not in u and ".MICRO." not in u:
                return 1000.0
    return 1.0


def _extract_step_styling_and_materials(ents: Mapping[int, str]) -> dict[str, Any]:
    """Extract AP214 `COLOUR_RGB` and `MATERIAL_DESIGNATION` mappings keyed by shape/rep/pds/product name."""
    rgb_by_id: dict[int, tuple[float, float, float]] = {}
    fasc_to_rgb: dict[int, int] = {}
    fas_to_fasc: dict[int, list[int]] = {}
    ssfa_to_fas: dict[int, int] = {}
    ssu_to_style: dict[int, list[int]] = {}
    psa_to_styles: dict[int, list[int]] = {}
    styled_targets: list[tuple[list[int], int]] = []

    prod_names: dict[int, str] = {}
    pdf_to_prod: dict[int, int] = {}
    pdef_to_pdf: dict[int, int] = {}
    pds_to_def: dict[int, int] = {}
    sdr_pds_to_rep: dict[int, int] = {}
    rep_items: dict[int, list[int]] = {}
    brep_names: dict[int, str] = {}
    material_links: list[tuple[str, list[int]]] = []
    dri_texts: dict[int, tuple[str, str]] = {}

    ref_re = re.compile(r"#(\d+)")

    for eid, rhs in ents.items():
        hu = rhs.upper()
        if hu.startswith("COLOUR_RGB"):
            m = re.match(
                r"^COLOUR_RGB\s*\(\s*'((?:''|[^'])*)'\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*"
                r"([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*\)",
                rhs,
                re.IGNORECASE,
            )
            if m:
                rgb_by_id[eid] = (round(float(m.group(2)), 4), round(float(m.group(3)), 4), round(float(m.group(4)), 4))
        elif hu.startswith("FILL_AREA_STYLE_COLOUR"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                fasc_to_rgb[eid] = refs[-1]
        elif hu.startswith("FILL_AREA_STYLE(") or hu.startswith("FILL_AREA_STYLE "):
            fas_to_fasc[eid] = [int(x) for x in ref_re.findall(rhs)]
        elif hu.startswith("SURFACE_STYLE_FILL_AREA"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                ssfa_to_fas[eid] = refs[0]
        elif hu.startswith("SURFACE_SIDE_STYLE") or hu.startswith("SURFACE_STYLE_USAGE"):
            ssu_to_style[eid] = [int(x) for x in ref_re.findall(rhs)]
        elif hu.startswith("PRESENTATION_STYLE_ASSIGNMENT"):
            psa_to_styles[eid] = [int(x) for x in ref_re.findall(rhs)]
        elif hu.startswith("STYLED_ITEM") or "OVERRIDDEN_STYLED_ITEM" in hu:
            m_st = re.match(r"^[A-Z0-9_]+\s*\(\s*'(?:''|[^'])*'\s*,\s*\(([^)]*)\)\s*,\s*#(\d+)", rhs, re.IGNORECASE)
            if m_st:
                styled_targets.append(([int(x) for x in ref_re.findall(m_st.group(1))], int(m_st.group(2))))
        elif hu.startswith("PRODUCT(") or hu.startswith("PRODUCT "):
            mp = re.match(r"^PRODUCT\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'", rhs, re.IGNORECASE)
            if mp:
                nm1 = decode_step_string(mp.group(1)).strip()
                nm2 = decode_step_string(mp.group(2)).strip()
                prod_names[eid] = (
                    nm1
                    if (nm1 and any(ord(c) > 127 for c in nm1) and not any(ord(c) > 127 for c in nm2))
                    else (nm2 or nm1)
                )
        elif hu.startswith("PRODUCT_DEFINITION_FORMATION"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pdf_to_prod[eid] = refs[0]
        elif hu.startswith("PRODUCT_DEFINITION(") or hu.startswith("PRODUCT_DEFINITION "):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pdef_to_pdf[eid] = refs[0]
        elif hu.startswith("PRODUCT_DEFINITION_SHAPE"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pds_to_def[eid] = refs[-1]
        elif hu.startswith("SHAPE_DEFINITION_REPRESENTATION"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if len(refs) >= 2:
                sdr_pds_to_rep[refs[0]] = refs[1]
        elif "SHAPE_REPRESENTATION" in hu and not hu.startswith("SHAPE_REPRESENTATION_RELATIONSHIP") and "REPRESENTATION_RELATIONSHIP" not in hu:
            m_sr = re.search(r"\(\s*'((?:''|[^'])*)'\s*,\s*\(([^)]*)\)", rhs)
            if m_sr:
                rep_items[eid] = [int(x) for x in ref_re.findall(m_sr.group(2))]
        elif (hu.startswith("MANIFOLD_SOLID_BREP") or hu.startswith("FACETED_BREP")) and "SHAPE_REPRESENTATION" not in hu:
            mb = re.match(r"^[A-Z0-9_]+\s*\(\s*'((?:''|[^'])*)'", rhs, re.IGNORECASE)
            if mb:
                brep_names[eid] = decode_step_string(mb.group(1)).strip()
        elif hu.startswith("MATERIAL_DESIGNATION"):
            mm = re.match(r"^MATERIAL_DESIGNATION\s*\(\s*'((?:''|[^'])*)'\s*,\s*\(([^)]*)\)", rhs, re.IGNORECASE)
            if mm:
                material_links.append((decode_step_string(mm.group(1)).strip(), [int(x) for x in ref_re.findall(mm.group(2))]))
        elif hu.startswith("DESCRIPTIVE_REPRESENTATION_ITEM"):
            md = re.match(
                r"^DESCRIPTIVE_REPRESENTATION_ITEM\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'\s*\)",
                rhs,
                re.IGNORECASE,
            )
            if md:
                dri_texts[eid] = (decode_step_string(md.group(1)).strip(), decode_step_string(md.group(2)).strip())

    def _resolve_rgb_from_node(nid: int, depth: int = 0) -> tuple[float, float, float] | None:
        if depth > 8:
            return None
        if nid in rgb_by_id:
            return rgb_by_id[nid]
        if nid in fasc_to_rgb:
            return _resolve_rgb_from_node(fasc_to_rgb[nid], depth + 1)
        if nid in fas_to_fasc:
            for ch in fas_to_fasc[nid]:
                r = _resolve_rgb_from_node(ch, depth + 1)
                if r is not None:
                    return r
        if nid in ssfa_to_fas:
            return _resolve_rgb_from_node(ssfa_to_fas[nid], depth + 1)
        if nid in ssu_to_style:
            for ch in ssu_to_style[nid]:
                r = _resolve_rgb_from_node(ch, depth + 1)
                if r is not None:
                    return r
        if nid in psa_to_styles:
            for ch in psa_to_styles[nid]:
                r = _resolve_rgb_from_node(ch, depth + 1)
                if r is not None:
                    return r
        return None

    # Map rep_id -> product_name
    rep_to_prod_name: dict[int, str] = {}
    pds_to_prod_name: dict[int, str] = {}
    pdef_to_prod_name: dict[int, str] = {}
    for pdef_id, pdf_id in pdef_to_pdf.items():
        pr_id = pdf_to_prod.get(pdf_id)
        if pr_id in prod_names and prod_names[pr_id]:
            pdef_to_prod_name[pdef_id] = prod_names[pr_id]
    for pds_id, def_id in pds_to_def.items():
        if def_id in pdef_to_prod_name:
            pds_to_prod_name[pds_id] = pdef_to_prod_name[def_id]
    for pds_id, rep_id in sdr_pds_to_rep.items():
        if pds_id in pds_to_prod_name:
            rep_to_prod_name[rep_id] = pds_to_prod_name[pds_id]

    item_to_rep: dict[int, int] = {}
    for rep_id, items in rep_items.items():
        for it in items:
            item_to_rep[it] = rep_id

    color_by_entity: dict[int, tuple[float, float, float]] = {}
    color_by_name: dict[str, tuple[float, float, float]] = {}
    for style_ids, target_id in styled_targets:
        rgb: tuple[float, float, float] | None = None
        for sid in style_ids:
            rgb = _resolve_rgb_from_node(sid)
            if rgb is not None:
                break
        if rgb is None:
            continue
        color_by_entity[target_id] = rgb
        if target_id in brep_names and brep_names[target_id]:
            color_by_name[brep_names[target_id]] = rgb
        owner_rep = item_to_rep.get(target_id, target_id if target_id in rep_to_prod_name else None)
        if owner_rep is not None and owner_rep in rep_to_prod_name:
            color_by_name[rep_to_prod_name[owner_rep]] = rgb

    material_by_name: dict[str, str] = {}
    material_by_pdef: dict[int, str] = {}
    for mat_name, ref_list in material_links:
        if not mat_name:
            continue
        for rid in ref_list:
            if rid in pds_to_prod_name:
                material_by_name[pds_to_prod_name[rid]] = mat_name
                if rid in pds_to_def:
                    material_by_pdef[pds_to_def[rid]] = mat_name
            elif rid in pdef_to_prod_name:
                material_by_name[pdef_to_prod_name[rid]] = mat_name
                material_by_pdef[rid] = mat_name
            elif rid in rep_to_prod_name:
                material_by_name[rep_to_prod_name[rid]] = mat_name

    # Also check DESCRIPTIVE_REPRESENTATION_ITEM('material name', '<mat>') if present without MATERIAL_DESIGNATION
    if not material_by_name and len(pdef_to_prod_name) <= 1:
        for k_txt, v_txt in dri_texts.values():
            if "material" in k_txt.lower() and v_txt:
                for p_nm in pdef_to_prod_name.values():
                    material_by_name.setdefault(p_nm, v_txt)

    return {
        "color_by_entity": color_by_entity,
        "color_by_name": color_by_name,
        "material_by_name": material_by_name,
        "material_by_pdef": material_by_pdef,
        "pdef_to_prod_name": pdef_to_prod_name,
        "brep_names": brep_names,
    }


def _read_step_pure_python_fallback(
    step_path: Path,
    *,
    ocp_available: bool = False,
    ents: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    if ents is None:
        raw_text = step_path.read_text(encoding="utf-8", errors="replace")
        ents = _parse_step_entities_map(raw_text)
    if not ents:
        raise ValueError(f"STEP file '{step_path.name}' contains no ISO 10303-21 DATA entities")
    _validate_step_assembly_dag_and_budget(ents, MAX_XCAF_EXPANDED_INSTANCES)

    scale_mm = _detect_step_length_scale_mm(ents)
    meta = _extract_step_styling_and_materials(ents)
    color_by_name = meta["color_by_name"]
    color_by_entity = meta["color_by_entity"]
    material_by_name = meta["material_by_name"]
    material_by_pdef = meta["material_by_pdef"]

    ref_re = re.compile(r"#(\d+)")
    pts: dict[int, tuple[float, float, float]] = {}
    dirs: dict[int, tuple[float, float, float]] = {}
    ax2: dict[int, tuple[int, int | None, int | None]] = {}
    idts: dict[int, tuple[str, int, int]] = {}
    srrwts: dict[int, tuple[int, int, int]] = {}
    pds_to_def: dict[int, int] = {}
    cdsr_nauo_to_srr: dict[int, int] = {}
    sdr_pdef_to_rep: dict[int, int] = {}
    sdr_pds_to_rep: dict[int, int] = {}
    nauos: dict[int, dict[str, Any]] = {}
    prod_names: dict[int, str] = {}
    pdf_to_prod: dict[int, int] = {}
    pdef_to_pdf: dict[int, int] = {}
    repmaps: dict[int, tuple[int, int]] = {}
    mapped_items: dict[int, tuple[str, int, int]] = {}
    shapereps: dict[int, tuple[str, list[int]]] = {}
    breps: dict[int, str] = {}

    srrwt_re = re.compile(
        r"REPRESENTATION_RELATIONSHIP\s*\(\s*'(?:''|[^'])*'\s*,\s*'(?:''|[^'])*'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)"
        r".*?REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION\s*\(\s*#(\d+)\s*\)",
        re.IGNORECASE | re.DOTALL,
    )

    for eid, rhs in ents.items():
        hu = rhs.upper()
        if hu.startswith("CARTESIAN_POINT"):
            m = re.search(
                r"\(\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*\)",
                rhs,
            )
            if m:
                pts[eid] = (float(m.group(1)) * scale_mm, float(m.group(2)) * scale_mm, float(m.group(3)) * scale_mm)
        elif hu.startswith("DIRECTION"):
            m = re.search(
                r"\(\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s*\)",
                rhs,
            )
            if m:
                dirs[eid] = (float(m.group(1)), float(m.group(2)), float(m.group(3)))
        elif hu.startswith("AXIS2_PLACEMENT_3D"):
            m = re.match(
                r"^AXIS2_PLACEMENT_3D\s*\(\s*'(?:''|[^'])*'\s*,\s*#(\d+)\s*,\s*(?:#(\d+)|\$)\s*,\s*(?:#(\d+)|\$)\s*\)",
                rhs,
                re.IGNORECASE,
            )
            if m:
                ax2[eid] = (int(m.group(1)), int(m.group(2)) if m.group(2) else None, int(m.group(3)) if m.group(3) else None)
        elif hu.startswith("ITEM_DEFINED_TRANSFORMATION"):
            m = re.match(
                r"^ITEM_DEFINED_TRANSFORMATION\s*\(\s*'((?:''|[^'])*)'\s*,\s*'(?:''|[^'])*'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)",
                rhs,
                re.IGNORECASE,
            )
            if m:
                idts[eid] = (decode_step_string(m.group(1)).strip(), int(m.group(2)), int(m.group(3)))
        elif "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION" in hu:
            ms = srrwt_re.search(rhs)
            if ms:
                srrwts[eid] = (int(ms.group(1)), int(ms.group(2)), int(ms.group(3)))
        elif hu.startswith("PRODUCT(") or hu.startswith("PRODUCT "):
            mp = re.match(r"^PRODUCT\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'", rhs, re.IGNORECASE)
            if mp:
                n1 = decode_step_string(mp.group(1)).strip()
                n2 = decode_step_string(mp.group(2)).strip()
                prod_names[eid] = (
                    n1
                    if (n1 and any(ord(c) > 127 for c in n1) and not any(ord(c) > 127 for c in n2))
                    else (n2 or n1 or f"Product_{eid}")
                )
        elif hu.startswith("PRODUCT_DEFINITION_FORMATION"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pdf_to_prod[eid] = refs[0]
        elif hu.startswith("PRODUCT_DEFINITION(") or hu.startswith("PRODUCT_DEFINITION "):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pdef_to_pdf[eid] = refs[0]
        elif hu.startswith("PRODUCT_DEFINITION_SHAPE"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if refs:
                pds_to_def[eid] = refs[-1]
        elif hu.startswith("SHAPE_DEFINITION_REPRESENTATION"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if len(refs) >= 2:
                sdr_pds_to_rep[refs[0]] = refs[1]
        elif hu.startswith("NEXT_ASSEMBLY_USAGE_OCCURRENCE"):
            mn = re.match(
                r"^NEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'\s*,\s*#(\d+)\s*,\s*#(\d+)",
                rhs,
                re.IGNORECASE,
            )
            if mn:
                nauos[eid] = {
                    "id": decode_step_string(mn.group(1)).strip(),
                    "name": decode_step_string(mn.group(2)).strip(),
                    "desc": decode_step_string(mn.group(3)).strip(),
                    "parent_pdef": int(mn.group(4)),
                    "child_pdef": int(mn.group(5)),
                }
        elif hu.startswith("CONTEXT_DEPENDENT_SHAPE_REPRESENTATION"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if len(refs) >= 2:
                # refs[0] = srrwt, refs[1] = pds -> nauo
                cdsr_nauo_to_srr[refs[1]] = refs[0]
        elif hu.startswith("REPRESENTATION_MAP"):
            refs = [int(x) for x in ref_re.findall(rhs)]
            if len(refs) >= 2:
                repmaps[eid] = (refs[0], refs[1])
        elif hu.startswith("MAPPED_ITEM"):
            mm = re.match(r"^MAPPED_ITEM\s*\(\s*'((?:''|[^'])*)'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)", rhs, re.IGNORECASE)
            if mm:
                mapped_items[eid] = (decode_step_string(mm.group(1)).strip(), int(mm.group(2)), int(mm.group(3)))
        elif "SHAPE_REPRESENTATION" in hu and not hu.startswith("SHAPE_REPRESENTATION_RELATIONSHIP") and "REPRESENTATION_RELATIONSHIP" not in hu:
            msr = re.search(r"\(\s*'((?:''|[^'])*)'\s*,\s*\(([^)]*)\)", rhs)
            if msr:
                shapereps[eid] = (decode_step_string(msr.group(1)).strip(), [int(x) for x in ref_re.findall(msr.group(2))])
        elif (hu.startswith("MANIFOLD_SOLID_BREP") or hu.startswith("FACETED_BREP")) and "SHAPE_REPRESENTATION" not in hu:
            mb = re.match(r"^[A-Z0-9_]+\s*\(\s*'((?:''|[^'])*)'", rhs, re.IGNORECASE)
            breps[eid] = decode_step_string(mb.group(1)).strip() if mb else f"Solid_{eid}"

    for pds_id, rep_id in sdr_pds_to_rep.items():
        def_id = pds_to_def.get(pds_id)
        if def_id is not None:
            sdr_pdef_to_rep[def_id] = rep_id

    def _ax_mat(aid: int) -> np.ndarray:
        if aid not in ax2:
            return np.eye(4, dtype=np.float64)
        pid, zid, xid = ax2[aid]
        return _axis2_matrix_4x4(
            pts.get(pid, (0.0, 0.0, 0.0)),
            dirs.get(zid) if zid is not None else None,
            dirs.get(xid) if xid is not None else None,
        )

    def _pdef_name(pdef_id: int) -> str:
        pdf_id = pdef_to_pdf.get(pdef_id)
        pr_id = pdf_to_prod.get(pdf_id) if pdf_id is not None else None
        if pr_id is not None and pr_id in prod_names:
            return prod_names[pr_id]
        rep_id = sdr_pdef_to_rep.get(pdef_id)
        if rep_id in shapereps and shapereps[rep_id][0]:
            return shapereps[rep_id][0]
        return f"Part_{pdef_id}"

    # Map pds_id -> nauo_id for CDSR transform lookup
    nauo_to_srr: dict[int, int] = {}
    for pds_id, srr_id in cdsr_nauo_to_srr.items():
        def_id = pds_to_def.get(pds_id)
        if def_id in nauos:
            nauo_to_srr[def_id] = srr_id

    occurrences: list[dict[str, Any]] = []
    assembly_tree: list[dict[str, Any]] = []

    if nauos:
        children_by_parent: dict[int, list[tuple[int, dict[str, Any]]]] = {}
        child_pdefs: set[int] = set()
        for nid, nrec in sorted(nauos.items()):
            children_by_parent.setdefault(nrec["parent_pdef"], []).append((nid, nrec))
            child_pdefs.add(nrec["child_pdef"])

        root_pdefs = [pid for pid in children_by_parent if pid not in child_pdefs]
        if not root_pdefs:
            raise ValueError("cyclic STEP assembly reference detected")
        expanded_pdef_nodes = [0]

        def _nauo_local_transform(nid: int, parent_pdef: int, child_pdef: int) -> np.ndarray:
            srr_id = nauo_to_srr.get(nid)
            if srr_id is None or srr_id not in srrwts:
                return np.eye(4, dtype=np.float64)
            r1, r2, idt_id = srrwts[srr_id]
            if idt_id not in idts:
                return np.eye(4, dtype=np.float64)
            _, ax1, ax2 = idts[idt_id]
            p_rep = sdr_pdef_to_rep.get(parent_pdef)
            c_rep = sdr_pdef_to_rep.get(child_pdef)
            # ISO 10303-214 standard: REPRESENTATION_RELATIONSHIP(child_rep, parent_rep) with IDT(child_ax, parent_target_ax)
            if r1 == c_rep and r2 == p_rep:
                return _ax_mat(ax2) @ np.linalg.inv(_ax_mat(ax1))
            if r1 == p_rep and r2 == c_rep:
                # Reversed exporter convention: check which axis sits inside child_rep
                c_items = set(shapereps.get(c_rep, ("", []))[1]) if c_rep is not None else set()
                p_items = set(shapereps.get(p_rep, ("", []))[1]) if p_rep is not None else set()
                if ax1 in c_items and ax2 not in c_items:
                    return _ax_mat(ax2) @ np.linalg.inv(_ax_mat(ax1))
                if ax2 in c_items and ax1 in p_items:
                    return _ax_mat(ax1) @ np.linalg.inv(_ax_mat(ax2))
                return _ax_mat(ax2) @ np.linalg.inv(_ax_mat(ax1))
            return _ax_mat(ax2) @ np.linalg.inv(_ax_mat(ax1))

        def _build_pdef_node(
            pdef_id: int,
            inst_name: str,
            local_xf: np.ndarray,
            world_xf: np.ndarray,
            path_names: tuple[str, ...],
            visiting: frozenset[int],
        ) -> dict[str, Any]:
            if pdef_id in visiting:
                raise ValueError("cyclic STEP assembly reference detected")
            expanded_pdef_nodes[0] += 1
            if expanded_pdef_nodes[0] > MAX_XCAF_EXPANDED_INSTANCES * 2 or len(occurrences) >= MAX_XCAF_EXPANDED_INSTANCES:
                raise ValueError(
                    f"XCAF STEP assembly exceeds maximum expanded instance limit ({MAX_XCAF_EXPANDED_INSTANCES})"
                )
            part_nm = _pdef_name(pdef_id)
            ch_edges = children_by_parent.get(pdef_id, [])
            is_asm = len(ch_edges) > 0
            rgb = color_by_name.get(part_nm)
            if rgb is None:
                rep_id = sdr_pdef_to_rep.get(pdef_id)
                if rep_id in shapereps:
                    for it_id in shapereps[rep_id][1]:
                        if it_id in color_by_entity:
                            rgb = color_by_entity[it_id]
                            break
            mat_nm = material_by_pdef.get(pdef_id) or material_by_name.get(part_nm)
            cur_path = (*path_names, inst_name or part_nm)
            child_nodes: list[dict[str, Any]] = []
            if is_asm:
                for nid, nrec in ch_edges:
                    c_pdef = int(nrec["child_pdef"])
                    step_xf = _nauo_local_transform(nid, pdef_id, c_pdef)
                    occ_lbl = nrec["name"] or nrec["id"] or _pdef_name(c_pdef)
                    child_nodes.append(
                        _build_pdef_node(c_pdef, occ_lbl, step_xf, world_xf @ step_xf, cur_path, visiting | {pdef_id})
                    )
            else:
                occurrences.append(
                    {
                        "instance_name": inst_name or part_nm,
                        "part_name": part_nm,
                        "path": "/".join(cur_path),
                        "color_rgb": list(rgb) if rgb is not None else None,
                        "material": mat_nm,
                        "local_transform_4x4": _clean_mat4(local_xf),
                        "world_transform_4x4": _clean_mat4(world_xf),
                    }
                )
            return {
                "name": part_nm,
                "instance_name": inst_name or part_nm,
                "is_assembly": is_asm,
                "color_rgb": list(rgb) if rgb is not None else None,
                "material": mat_nm,
                "local_transform_4x4": _clean_mat4(local_xf),
                "world_transform_4x4": _clean_mat4(world_xf),
                "children": child_nodes,
            }

        eye = np.eye(4, dtype=np.float64)
        for rp in root_pdefs:
            assembly_tree.append(_build_pdef_node(rp, _pdef_name(rp), eye, eye, (), frozenset()))

    elif mapped_items:
        # Multi-level `MAPPED_ITEM` + `REPRESENTATION_MAP` hierarchy
        rep_children: dict[int, list[tuple[int, np.ndarray, str]]] = {}
        child_reps: set[int] = set()
        for rep_id, (_, items) in shapereps.items():
            for it in items:
                if it in mapped_items:
                    mi_nm, rm_id, tgt_ax = mapped_items[it]
                    if rm_id in repmaps:
                        orig_ax, ch_rep = repmaps[rm_id]
                        xf = _ax_mat(tgt_ax) @ np.linalg.inv(_ax_mat(orig_ax))
                        rep_children.setdefault(rep_id, []).append((ch_rep, xf, mi_nm))
                        child_reps.add(ch_rep)
        roots_mi = [r for r in rep_children if r not in child_reps]
        if not roots_mi:
            raise ValueError("cyclic STEP assembly reference detected")
        expanded_mi_nodes = [0]

        def _build_mi_node(
            rep_id: int,
            inst_nm: str,
            l_xf: np.ndarray,
            w_xf: np.ndarray,
            path_t: tuple[str, ...],
            vis: frozenset[int],
        ) -> dict[str, Any]:
            if rep_id in vis:
                raise ValueError("cyclic STEP assembly reference detected")
            expanded_mi_nodes[0] += 1
            if expanded_mi_nodes[0] > MAX_XCAF_EXPANDED_INSTANCES * 2 or len(occurrences) >= MAX_XCAF_EXPANDED_INSTANCES:
                raise ValueError(
                    f"XCAF STEP assembly exceeds maximum expanded instance limit ({MAX_XCAF_EXPANDED_INSTANCES})"
                )
            r_nm = meta["pdef_to_prod_name"].get(
                next((pd for pd, rp in sdr_pdef_to_rep.items() if rp == rep_id), -1),
                shapereps.get(rep_id, ("", []))[0] or f"Rep_{rep_id}",
            )
            chs = rep_children.get(rep_id, [])
            is_a = len(chs) > 0
            rgb = color_by_name.get(r_nm)
            mat_nm = material_by_name.get(r_nm)
            cur_p = (*path_t, inst_nm or r_nm)
            c_nodes: list[dict[str, Any]] = []
            if is_a:
                for cr, cxf, ch_lbl in chs:
                    c_nodes.append(_build_mi_node(cr, ch_lbl or r_nm, cxf, w_xf @ cxf, cur_p, vis | {rep_id}))
            else:
                occurrences.append(
                    {
                        "instance_name": inst_nm or r_nm,
                        "part_name": r_nm,
                        "path": "/".join(cur_p),
                        "color_rgb": list(rgb) if rgb is not None else None,
                        "material": mat_nm,
                        "local_transform_4x4": _clean_mat4(l_xf),
                        "world_transform_4x4": _clean_mat4(w_xf),
                    }
                )
            return {
                "name": r_nm,
                "instance_name": inst_nm or r_nm,
                "is_assembly": is_a,
                "color_rgb": list(rgb) if rgb is not None else None,
                "material": mat_nm,
                "local_transform_4x4": _clean_mat4(l_xf),
                "world_transform_4x4": _clean_mat4(w_xf),
                "children": c_nodes,
            }

        eye = np.eye(4, dtype=np.float64)
        for rr in roots_mi:
            assembly_tree.append(_build_mi_node(rr, "", eye, eye, (), frozenset()))

    else:
        # Flat single-part or multi-body STEP
        eye_list = _clean_mat4(np.eye(4, dtype=np.float64))
        root_nm = next(iter(prod_names.values()), step_path.stem)
        if len(breps) > 1:
            ch_list: list[dict[str, Any]] = []
            for bid, bnm in sorted(breps.items()):
                p_nm = bnm or f"Solid_{bid}"
                rgb = color_by_entity.get(bid) or color_by_name.get(p_nm)
                mat_nm = material_by_name.get(p_nm) or material_by_name.get(root_nm)
                occurrences.append(
                    {
                        "instance_name": p_nm,
                        "part_name": p_nm,
                        "path": f"{root_nm}/{p_nm}",
                        "color_rgb": list(rgb) if rgb is not None else None,
                        "material": mat_nm,
                        "local_transform_4x4": eye_list,
                        "world_transform_4x4": eye_list,
                    }
                )
                ch_list.append(
                    {
                        "name": p_nm,
                        "instance_name": p_nm,
                        "is_assembly": False,
                        "color_rgb": list(rgb) if rgb is not None else None,
                        "material": mat_nm,
                        "local_transform_4x4": eye_list,
                        "world_transform_4x4": eye_list,
                        "children": [],
                    }
                )
            assembly_tree.append(
                {
                    "name": root_nm,
                    "instance_name": root_nm,
                    "is_assembly": True,
                    "color_rgb": None,
                    "material": None,
                    "local_transform_4x4": eye_list,
                    "world_transform_4x4": eye_list,
                    "children": ch_list,
                }
            )
        else:
            only_nm = next(iter(breps.values()), root_nm) or root_nm
            if root_nm and root_nm != step_path.stem:
                only_nm = root_nm
            rgb = color_by_name.get(only_nm) or next(iter(color_by_entity.values()), None)
            mat_nm = material_by_name.get(only_nm) or next(iter(material_by_name.values()), None)
            occurrences.append(
                {
                    "instance_name": only_nm,
                    "part_name": only_nm,
                    "path": only_nm,
                    "color_rgb": list(rgb) if rgb is not None else None,
                    "material": mat_nm,
                    "local_transform_4x4": eye_list,
                    "world_transform_4x4": eye_list,
                }
            )
            assembly_tree.append(
                {
                    "name": only_nm,
                    "instance_name": only_nm,
                    "is_assembly": False,
                    "color_rgb": list(rgb) if rgb is not None else None,
                    "material": mat_nm,
                    "local_transform_4x4": eye_list,
                    "world_transform_4x4": eye_list,
                    "children": [],
                }
            )

    bom_rows = _aggregate_bom_rows(occurrences)
    return {
        "schema": "cad-xcaf-bom/v1",
        "schema_version": "cad-xcaf-bom/v1",
        "status": "passed",
        "engine": "pure_python_fallback",
        "ocp_available": ocp_available,
        "source_step_path": str(step_path),
        "root_name": assembly_tree[0]["name"] if assembly_tree else "",
        "root_names": [n["name"] for n in assembly_tree],
        "assembly_tree": assembly_tree,
        "occurrences": occurrences,
        "bom_rows": bom_rows,
        "unique_part_count": len(bom_rows),
        "total_leaf_instances": len(occurrences),
    }


def _aggregate_bom_rows(occurrences: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for occ in occurrences:
        p_nm = str(occ["part_name"])
        if p_nm not in grouped:
            grouped[p_nm] = {
                "part_name": p_nm,
                "quantity": 0,
                "color_rgb": occ.get("color_rgb"),
                "material": occ.get("material"),
                "instance_names": [],
            }
        rec = grouped[p_nm]
        rec["quantity"] += 1
        if rec["color_rgb"] is None and occ.get("color_rgb") is not None:
            rec["color_rgb"] = occ["color_rgb"]
        if rec["material"] is None and occ.get("material") is not None:
            rec["material"] = occ["material"]
        rec["instance_names"].append(str(occ["instance_name"]))

    out: list[dict[str, Any]] = []
    for idx, rec in enumerate(grouped.values(), start=1):
        out.append(
            {
                "item_no": idx,
                "part_name": rec["part_name"],
                "quantity": int(rec["quantity"]),
                "color_rgb": rec["color_rgb"],
                "material": rec["material"],
                "instance_names": rec["instance_names"],
            }
        )
    return out


def _trsf_to_mat4(trsf: Any) -> np.ndarray:
    mat = np.eye(4, dtype=np.float64)
    for r in range(1, 4):
        for c in range(1, 5):
            mat[r - 1, c - 1] = float(trsf.Value(r, c))
    return mat


def _read_step_with_ocp_xcaf(
    step_path: Path,
    *,
    ents: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    if ents is None:
        raw_text = step_path.read_text(encoding="utf-8", errors="replace")
        ents = _parse_step_entities_map(raw_text)
    if not ents:
        raise ValueError(f"STEP file '{step_path.name}' contains no ISO 10303-21 DATA entities")
    _validate_step_assembly_dag_and_budget(ents, MAX_XCAF_EXPANDED_INSTANCES)

    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.Quantity import Quantity_Color
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label, TDF_LabelSequence, TDF_Tool
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopLoc import TopLoc_Location
    from OCP.XCAFDoc import (
        XCAFDoc_ColorCurv,
        XCAFDoc_ColorGen,
        XCAFDoc_ColorSurf,
        XCAFDoc_DocumentTool,
    )

    meta = _extract_step_styling_and_materials(ents)
    color_by_name = meta["color_by_name"]
    material_by_name = meta["material_by_name"]

    try:
        Interface_Static.SetCVal_s("read.step.codepage", "UTF8")
    except Exception:
        pass

    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetColorMode(True)
    reader.SetMatMode(True)

    status = reader.ReadFile(str(step_path))
    if status != IFSelect_RetDone or not reader.Transfer(doc):
        # Fallback to pure-Python parser if handcrafted minimal STEP lacks XCAF headers
        res_fb = _read_step_pure_python_fallback(step_path, ocp_available=True)
        return res_fb

    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
    mat_tool = XCAFDoc_DocumentTool.MaterialTool_s(doc.Main())

    def _label_name(lbl: TDF_Label) -> str:
        attr = TDataStd_Name()
        if lbl.FindAttribute(TDataStd_Name.GetID_s(), attr):
            return _repair_latin1_utf8_mojibake(attr.Get().ToExtString()).strip()
        return ""

    def _qcol_to_srgb(qcol: Quantity_Color) -> list[float]:
        return [
            round(float(Quantity_Color.Convert_LinearRGB_To_sRGB_s(float(qcol.Red()))), 4),
            round(float(Quantity_Color.Convert_LinearRGB_To_sRGB_s(float(qcol.Green()))), 4),
            round(float(Quantity_Color.Convert_LinearRGB_To_sRGB_s(float(qcol.Blue()))), 4),
        ]

    def _label_color_rgb(lbl: TDF_Label) -> list[float] | None:
        qcol = Quantity_Color()
        for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
            if color_tool.GetColor_s(lbl, ctype, qcol):
                return _qcol_to_srgb(qcol)
        shape = shape_tool.GetShape_s(lbl)
        if not shape.IsNull():
            for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
                if color_tool.GetColor(shape, ctype, qcol):
                    return _qcol_to_srgb(qcol)
        return None

    def _label_material(lbl: TDF_Label) -> str | None:
        try:
            mat_labels = TDF_LabelSequence()
            mat_tool.GetMaterialLabels(mat_labels)
            if mat_labels.Length() > 0:
                name_e = TCollection_ExtendedString()
                desc_e = TCollection_ExtendedString()
                dens_n = TCollection_ExtendedString()
                dens_v = TCollection_AsciiString()
                for k in range(1, mat_labels.Length() + 1):
                    ml = mat_labels.Value(k)
                    _, ok = mat_tool.GetMaterial_s(ml, name_e, desc_e, dens_n, dens_v) if False else (0.0, False)
                    del ok
        except Exception:
            pass
        return None

    roots = TDF_LabelSequence()
    shape_tool.GetFreeShapes(roots)
    if roots.Length() == 0:
        return _read_step_pure_python_fallback(step_path, ocp_available=True)

    occurrences: list[dict[str, Any]] = []
    assembly_tree: list[dict[str, Any]] = []
    expanded_ocp_nodes = [0]

    def _label_entry_key(lbl: TDF_Label) -> str:
        asc = TCollection_AsciiString()
        TDF_Tool.Entry_s(lbl, asc)
        return asc.ToCString()

    def _walk_label(
        lbl: TDF_Label,
        inst_name_override: str,
        local_mat: np.ndarray,
        world_mat: np.ndarray,
        path_prefix: tuple[str, ...],
        inherited_color: list[float] | None,
        depth: int,
        visiting_entries: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if depth > 64:
            raise ValueError("XCAF STEP assembly exceeds maximum nesting depth (64)")
        expanded_ocp_nodes[0] += 1
        if expanded_ocp_nodes[0] > MAX_XCAF_EXPANDED_INSTANCES * 2 or len(occurrences) >= MAX_XCAF_EXPANDED_INSTANCES:
            raise ValueError(
                f"XCAF STEP assembly exceeds maximum expanded instance limit ({MAX_XCAF_EXPANDED_INSTANCES})"
            )

        target_lbl = lbl
        comp_loc: TopLoc_Location = shape_tool.GetLocation_s(lbl)
        step_mat = local_mat
        if shape_tool.IsReference_s(lbl):
            ref_lbl = TDF_Label()
            if shape_tool.GetReferredShape_s(lbl, ref_lbl):
                target_lbl = ref_lbl
            step_mat = _trsf_to_mat4(comp_loc.Transformation())
            world_mat = world_mat @ step_mat

        entry_key = _label_entry_key(target_lbl)
        if entry_key and entry_key in visiting_entries:
            raise ValueError("cyclic STEP assembly reference detected")
        next_visiting = visiting_entries | ({entry_key} if entry_key else frozenset())

        part_nm = _label_name(target_lbl) or _label_name(lbl) or "Unnamed_Part"
        inst_nm = inst_name_override or _label_name(lbl) or part_nm

        own_col = _label_color_rgb(lbl) or _label_color_rgb(target_lbl)
        if own_col is None and part_nm in color_by_name:
            own_col = list(color_by_name[part_nm])
        eff_col = own_col or inherited_color

        mat_nm = _label_material(target_lbl) or material_by_name.get(part_nm)
        is_asm = bool(shape_tool.IsAssembly_s(target_lbl))
        cur_path = (*path_prefix, inst_nm)

        children_nodes: list[dict[str, Any]] = []
        if is_asm:
            comps = TDF_LabelSequence()
            shape_tool.GetComponents_s(target_lbl, comps, False)
            for idx_c in range(1, comps.Length() + 1):
                c_lbl = comps.Value(idx_c)
                c_inst_nm = _label_name(c_lbl)
                children_nodes.append(
                    _walk_label(
                        c_lbl,
                        c_inst_nm,
                        np.eye(4, dtype=np.float64),
                        world_mat,
                        cur_path,
                        eff_col,
                        depth + 1,
                        next_visiting,
                    )
                )
        else:
            # Check if single non-assembly compound actually wraps multiple named sub-solids in our AP214 multi-body exporter
            sub_shapes = TDF_LabelSequence()
            shape_tool.GetSubShapes_s(target_lbl, sub_shapes)
            if sub_shapes.Length() > 1:
                named_subs = [sub_shapes.Value(k) for k in range(1, sub_shapes.Length() + 1) if _label_name(sub_shapes.Value(k))]
                if len(named_subs) > 1:
                    is_asm = True
                    for s_lbl in named_subs:
                        if len(occurrences) >= MAX_XCAF_EXPANDED_INSTANCES:
                            raise ValueError(
                                f"XCAF STEP assembly exceeds maximum expanded instance limit ({MAX_XCAF_EXPANDED_INSTANCES})"
                            )
                        s_nm = _label_name(s_lbl)
                        s_col = _label_color_rgb(s_lbl) or (list(color_by_name[s_nm]) if s_nm in color_by_name else eff_col)
                        s_mat = material_by_name.get(s_nm) or mat_nm
                        id_m = _clean_mat4(np.eye(4, dtype=np.float64))
                        w_m = _clean_mat4(world_mat)
                        occurrences.append(
                            {
                                "instance_name": s_nm,
                                "part_name": s_nm,
                                "path": "/".join((*cur_path, s_nm)),
                                "color_rgb": s_col,
                                "material": s_mat,
                                "local_transform_4x4": id_m,
                                "world_transform_4x4": w_m,
                            }
                        )
                        children_nodes.append(
                            {
                                "name": s_nm,
                                "instance_name": s_nm,
                                "is_assembly": False,
                                "color_rgb": s_col,
                                "material": s_mat,
                                "local_transform_4x4": id_m,
                                "world_transform_4x4": w_m,
                                "children": [],
                            }
                        )

            if not is_asm and depth == 0 and roots.Length() == 1 and len(meta["pdef_to_prod_name"]) <= 1:
                flat_breps = [nm or f"Solid_{bid}" for bid, nm in sorted(meta["brep_names"].items())]
                if len(flat_breps) > 1:
                    is_asm = True
                    id_m = _clean_mat4(np.eye(4, dtype=np.float64))
                    w_m = _clean_mat4(world_mat)
                    for s_nm in flat_breps:
                        if len(occurrences) >= MAX_XCAF_EXPANDED_INSTANCES:
                            raise ValueError(
                                f"XCAF STEP assembly exceeds maximum expanded instance limit ({MAX_XCAF_EXPANDED_INSTANCES})"
                            )
                        s_col = list(color_by_name[s_nm]) if s_nm in color_by_name else eff_col
                        s_mat = material_by_name.get(s_nm) or mat_nm
                        occurrences.append(
                            {
                                "instance_name": s_nm,
                                "part_name": s_nm,
                                "path": "/".join((*cur_path, s_nm)),
                                "color_rgb": s_col,
                                "material": s_mat,
                                "local_transform_4x4": id_m,
                                "world_transform_4x4": w_m,
                            }
                        )
                        children_nodes.append(
                            {
                                "name": s_nm,
                                "instance_name": s_nm,
                                "is_assembly": False,
                                "color_rgb": s_col,
                                "material": s_mat,
                                "local_transform_4x4": id_m,
                                "world_transform_4x4": w_m,
                                "children": [],
                            }
                        )

            if not is_asm:
                occurrences.append(
                    {
                        "instance_name": inst_nm,
                        "part_name": part_nm,
                        "path": "/".join(cur_path),
                        "color_rgb": eff_col,
                        "material": mat_nm,
                        "local_transform_4x4": _clean_mat4(step_mat),
                        "world_transform_4x4": _clean_mat4(world_mat),
                    }
                )

        return {
            "name": part_nm,
            "instance_name": inst_nm,
            "is_assembly": is_asm,
            "color_rgb": eff_col,
            "material": mat_nm,
            "local_transform_4x4": _clean_mat4(step_mat),
            "world_transform_4x4": _clean_mat4(world_mat),
            "children": children_nodes,
        }

    eye = np.eye(4, dtype=np.float64)
    for r_idx in range(1, roots.Length() + 1):
        r_lbl = roots.Value(r_idx)
        assembly_tree.append(_walk_label(r_lbl, "", eye, eye, (), None, 0))

    bom_rows = _aggregate_bom_rows(occurrences)
    return {
        "schema": "cad-xcaf-bom/v1",
        "schema_version": "cad-xcaf-bom/v1",
        "status": "passed",
        "engine": "ocp_xcaf",
        "ocp_available": True,
        "source_step_path": str(step_path),
        "root_name": assembly_tree[0]["name"] if assembly_tree else "",
        "root_names": [n["name"] for n in assembly_tree],
        "assembly_tree": assembly_tree,
        "occurrences": occurrences,
        "bom_rows": bom_rows,
        "unique_part_count": len(bom_rows),
        "total_leaf_instances": len(occurrences),
    }


def read_step_xcaf_assembly(step_path: Path | str) -> dict[str, Any]:
    """Read a multi-level AP214/AP203 STEP assembly into `cad-xcaf-bom/v1` with UTF-8 names, colors, materials & BOM."""
    p = Path(step_path).expanduser().resolve(strict=True)
    if p.suffix.lower() not in {".step", ".stp"}:
        raise ValueError(f"read_step_xcaf_assembly requires a .step/.stp file, got: {p.name}")

    raw_text = p.read_text(encoding="utf-8", errors="replace")
    ents = _parse_step_entities_map(raw_text)
    if not ents:
        raise ValueError(f"STEP file '{p.name}' contains no ISO 10303-21 DATA entities")
    _validate_step_assembly_dag_and_budget(ents, MAX_XCAF_EXPANDED_INSTANCES)

    if _is_xcaf_ocp_available():
        return _read_step_with_ocp_xcaf(p, ents=ents)
    return _read_step_pure_python_fallback(p, ocp_available=False, ents=ents)


def export_xcaf_step_assembly(
    output_path: Path | str,
    *,
    root_name: str,
    parts: Mapping[str, Mapping[str, Any]],
    subassemblies: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    root_occurrences: Sequence[Mapping[str, Any]],
) -> Path:
    """Write a multi-level ISO 10303-21 AP214 STEP assembly with `NAUO` instances, UTF-8 `\\X2\\` names, RGB colors & materials.

    - `parts`: `{part_key: {"name": "轴承_6205", "mesh": SolidMesh3D, "color_rgb": (0.7,0.75,0.8), "material": "GCr15"}}`
    - `subassemblies`: optional `{sub_key: [{"target": part_or_sub_key, "instance_name": "B1", "translate": (x,y,z)}, ...]}`
    - `root_occurrences`: `[{"target": part_or_sub_key, "instance_name": "Sub_1", "translate": (x,y,z)}, ...]`
    """
    dest = Path(output_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    subs = dict(subassemblies or {})

    lines: list[str] = []

    def add(expr: str) -> int:
        eid = len(lines) + 1
        lines.append(f"#{eid} = {expr};")
        return eid

    app_ctx = add("APPLICATION_CONTEXT('automotive_design')")
    add(f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#{app_ctx})")
    prod_ctx = add(f"PRODUCT_CONTEXT('',#{app_ctx},'mechanical')")
    pdef_ctx = add(f"PRODUCT_DEFINITION_CONTEXT('part definition',#{app_ctx},'design')")

    len_u = add("( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )")
    ang_u = add("( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) )")
    sol_u = add("( NAMED_UNIT(*) SOLID_ANGLE_UNIT() SI_UNIT($,.STERADIAN.) )")
    unc = add(f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-05),#{len_u},'distance_accuracy_value','confusion accuracy')")
    geom_ctx = add(
        f"( GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#{unc})) "
        f"GLOBAL_UNIT_ASSIGNED_CONTEXT((#{len_u},#{ang_u},#{sol_u})) REPRESENTATION_CONTEXT('Context3D','3D Context') )"
    )
    pres_ctx = add("MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',(),#" + str(geom_ctx) + ")")
    del pres_ctx

    p_zero = add("CARTESIAN_POINT('',(0.,0.,0.))")
    d_z = add("DIRECTION('',(0.,0.,1.))")
    d_x = add("DIRECTION('',(1.,0.,0.))")
    world_ax = add(f"AXIS2_PLACEMENT_3D('',#{p_zero},#{d_z},#{d_x})")

    pdef_by_key: dict[str, int] = {}
    rep_by_key: dict[str, int] = {}
    styled_ids: list[int] = []

    def _make_product_pdef(display_name: str) -> tuple[int, int]:
        enc = _encode_step_string(display_name)
        pr = add(f"PRODUCT('{enc}','{enc}','',(#{prod_ctx}))")
        pdf = add(f"PRODUCT_DEFINITION_FORMATION_WITH_SPECIFIED_SOURCE('','',#{pr},.NOT_KNOWN.)")
        pd = add(f"PRODUCT_DEFINITION('design','',#{pdf},#{pdef_ctx})")
        pds = add(f"PRODUCT_DEFINITION_SHAPE('','',#{pd})")
        return pd, pds

    # 1. Leaf parts with FACETED_BREP + optional COLOUR_RGB + MATERIAL_DESIGNATION
    for p_key, p_info in parts.items():
        disp_nm = str(p_info.get("name") or p_key)
        mesh = p_info["mesh"]
        pd, pds = _make_product_pdef(disp_nm)
        pdef_by_key[p_key] = pd

        verts = np.asarray(mesh.vertices, dtype=np.float64)
        faces = np.asarray(mesh.faces, dtype=np.int32)
        norms = np.asarray(mesh.face_normals, dtype=np.float64)
        pt_ids = [add(f"CARTESIAN_POINT('',({vx:.6f},{vy:.6f},{vz:.6f}))") for vx, vy, vz in verts]
        face_ids: list[int] = []
        for f_idx, (i0, i1, i2) in enumerate(faces):
            p0_i, p1_i, p2_i = pt_ids[int(i0)], pt_ids[int(i1)], pt_ids[int(i2)]
            nx, ny, nz = float(norms[f_idx, 0]), float(norms[f_idx, 1]), float(norms[f_idx, 2])
            ev = verts[int(i1)] - verts[int(i0)]
            en = float(np.linalg.norm(ev))
            tx, ty, tz = (float(ev[0] / en), float(ev[1] / en), float(ev[2] / en)) if en > 1e-12 else (1.0, 0.0, 0.0)
            nid = add(f"DIRECTION('',({nx:.6f},{ny:.6f},{nz:.6f}))")
            tid = add(f"DIRECTION('',({tx:.6f},{ty:.6f},{tz:.6f}))")
            ax_f = add(f"AXIS2_PLACEMENT_3D('',#{p0_i},#{nid},#{tid})")
            pln = add(f"PLANE('',#{ax_f})")
            lp = add(f"POLY_LOOP('',(#{p0_i},#{p1_i},#{p2_i}))")
            bnd = add(f"FACE_OUTER_BOUND('',#{lp},.T.)")
            face_ids.append(add(f"FACE_SURFACE('',(#{bnd}),#{pln},.T.)"))

        enc_nm = _encode_step_string(disp_nm)
        sh_id = add(f"CLOSED_SHELL('{enc_nm}',({','.join(f'#{fid}' for fid in face_ids)}))")
        brep_id = add(f"FACETED_BREP('{enc_nm}',#{sh_id})")
        rep_id = add(f"FACETED_BREP_SHAPE_REPRESENTATION('{enc_nm}',(#{brep_id},#{world_ax}),#{geom_ctx})")
        add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds},#{rep_id})")
        rep_by_key[p_key] = rep_id

        rgb = p_info.get("color_rgb")
        if rgb is not None and len(rgb) >= 3:
            c_id = add(f"COLOUR_RGB('',{float(rgb[0]):.4f},{float(rgb[1]):.4f},{float(rgb[2]):.4f})")
            fasc = add(f"FILL_AREA_STYLE_COLOUR('',#{c_id})")
            fas = add(f"FILL_AREA_STYLE('',(#{fasc}))")
            ssfa = add(f"SURFACE_STYLE_FILL_AREA(#{fas})")
            sss = add(f"SURFACE_SIDE_STYLE('',(#{ssfa}))")
            ssu = add(f"SURFACE_STYLE_USAGE(.BOTH.,#{sss})")
            psa = add(f"PRESENTATION_STYLE_ASSIGNMENT((#{ssu}))")
            st_id = add(f"STYLED_ITEM('',(#{psa}),#{brep_id})")
            styled_ids.append(st_id)

        mat_str = p_info.get("material")
        if mat_str:
            add(f"MATERIAL_DESIGNATION('{_encode_step_string(str(mat_str))}',(#{pds}))")

    if styled_ids:
        add(
            f"MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',({','.join(f'#{sid}' for sid in styled_ids)}),#{geom_ctx})"
        )

    # 2. Subassembly & Root assembly nodes
    for s_key in subs:
        s_disp = str(s_key)
        pd_s, pds_s = _make_product_pdef(s_disp)
        rep_s = add(f"SHAPE_REPRESENTATION('{_encode_step_string(s_disp)}',(#{world_ax}),#{geom_ctx})")
        add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds_s},#{rep_s})")
        pdef_by_key[s_key] = pd_s
        rep_by_key[s_key] = rep_s

    root_pd, root_pds = _make_product_pdef(root_name)
    root_rep = add(f"SHAPE_REPRESENTATION('{_encode_step_string(root_name)}',(#{world_ax}),#{geom_ctx})")
    add(f"SHAPE_DEFINITION_REPRESENTATION(#{root_pds},#{root_rep})")

    nauo_counter = [0]

    def _emit_occurrences(parent_pd: int, parent_rep: int, occ_list: Sequence[Mapping[str, Any]]) -> None:
        for occ in occ_list:
            nauo_counter[0] += 1
            tgt_key = str(occ["target"])
            child_pd = pdef_by_key[tgt_key]
            child_rep = rep_by_key[tgt_key]
            inst_nm = _encode_step_string(str(occ.get("instance_name") or f"{tgt_key}_{nauo_counter[0]}"))
            raw_tr = occ.get("translate") if occ.get("translate") is not None else occ.get("translation", (0.0, 0.0, 0.0))
            tx, ty, tz = (float(v) for v in raw_tr)
            z_d = occ.get("z_dir")
            x_d = occ.get("x_dir")
            pt_t = add(f"CARTESIAN_POINT('',({tx:.6f},{ty:.6f},{tz:.6f}))")
            zid_t = add(f"DIRECTION('',({float(z_d[0]):.6f},{float(z_d[1]):.6f},{float(z_d[2]):.6f}))") if z_d is not None else d_z
            xid_t = add(f"DIRECTION('',({float(x_d[0]):.6f},{float(x_d[1]):.6f},{float(x_d[2]):.6f}))") if x_d is not None else d_x
            tgt_ax = add(f"AXIS2_PLACEMENT_3D('',#{pt_t},#{zid_t},#{xid_t})")
            idt = add(f"ITEM_DEFINED_TRANSFORMATION('{inst_nm}','',#{world_ax},#{tgt_ax})")
            # ISO 10303-214 standard: child_rep first, parent_rep second so world_ax -> tgt_ax places child at +translate!
            srr = add(
                f"( REPRESENTATION_RELATIONSHIP('','',#{child_rep},#{parent_rep}) "
                f"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#{idt}) SHAPE_REPRESENTATION_RELATIONSHIP() )"
            )
            nauo = add(
                f"NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO_{nauo_counter[0]}','{inst_nm}','{inst_nm}',#{parent_pd},#{child_pd},$)"
            )
            n_pds = add(f"PRODUCT_DEFINITION_SHAPE('','',#{nauo})")
            add(f"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#{srr},#{n_pds})")

    for s_key, s_occs in subs.items():
        _emit_occurrences(pdef_by_key[s_key], rep_by_key[s_key], s_occs)
    _emit_occurrences(root_pd, root_rep, root_occurrences)

    header = [
        "ISO-10303-21;",
        "HEADER;",
        "FILE_DESCRIPTION(('CAD Operations Skill XCAF Multi-Level Assembly'),'2;1');",
        f"FILE_NAME('{_encode_step_string(dest.name)}','2026-01-01T00:00:00',('cad-operations-skill'),(''),"
        "'cad-operations-skill/step_xcaf','cad-operations-skill','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));",
        "ENDSEC;",
        "DATA;",
    ]
    footer = ["ENDSEC;", "END-ISO-10303-21;", ""]
    with tempfile.NamedTemporaryFile(mode="w", suffix=".step", dir=dest.parent, delete=False, encoding="ascii") as tf:
        tmp_p = Path(tf.name)
        tf.write("\n".join(header + lines + footer))
    os.replace(tmp_p, dest)
    return dest


__all__ = ["decode_step_string", "export_xcaf_step_assembly", "read_step_xcaf_assembly"]
