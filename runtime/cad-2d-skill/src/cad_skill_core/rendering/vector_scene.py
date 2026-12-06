"""Extract layer-grouped 2D vector geometry, PaperSpace viewports, Xrefs, and ACI colors from DXF."""

from __future__ import annotations

from collections import OrderedDict
import json
from math import atan2, cos, degrees, hypot, pi, radians, sin
from pathlib import Path
import re
import threading
from typing import Any, Callable, Literal

import ezdxf
from ezdxf import bbox
from ezdxf.lldxf.tagwriter import TagCollector
from ezdxf.render import hatching
from ezdxf.tools.text import plain_mtext

from cad_skill_core.rendering.plot_style_table import (
    ACI_DARK_PRIMARY_HEX as _ACI_DARK_HEX,
    ACI_LIGHT_PRIMARY_HEX as _ACI_LIGHT_HEX,
    aci_theme_hex_pair as _aci_colors,
    resolve_layer_default_lineweight_mm as _resolve_layer_lineweight_mm,
)
from cad_skill_core.revision.common import _plain, sha256_file, snapshot_modelspace, values_close

_SCENE_PRIMITIVE_LIMIT = 100_000
VECTOR_SCENE_V1_SCHEMA = "cad-vector-scene/v1"
VECTOR_SCENE_V2_SCHEMA = "cad-vector-scene/v2"


class SceneCache:
    """Thread-safe bounded content-addressed LRU cache keyed by `(host_sha256, xref_digests, layout_key, plot_style)`.

    Stores pre-serialized object & columnar JSON strings so hot HTTP/MCP hits complete in `< 2 ms`
    with zero mutation bleed and zero cross-directory XREF poisoning.
    """

    def __init__(self, maxsize: int = 64, *, max_entries: int | None = None) -> None:
        eff_max = max_entries if max_entries is not None else maxsize
        self._maxsize = max(1, int(eff_max))
        self._lock = threading.RLock()
        self._store: OrderedDict[tuple[str, tuple[tuple[str, str], ...], str, str], dict[str, str | None]] = OrderedDict()
        self._host_xref_specs: OrderedDict[str, tuple[str, ...]] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    @property
    def maxsize(self) -> int:
        return self._maxsize

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)

    @staticmethod
    def _normalize_xref_digests(raw_xrefs: Any) -> tuple[tuple[str, str], ...]:
        if not raw_xrefs:
            return ()
        items: list[tuple[str, str]] = []
        for entry in raw_xrefs:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                items.append((str(entry[0]), str(entry[1]).strip().lower()))
            else:
                items.append(("", str(entry).strip().lower()))
        items.sort()
        return tuple(items)

    @classmethod
    def normalize_key(
        cls,
        *parts: Any,
    ) -> tuple[str, tuple[tuple[str, str], ...], str, str]:
        if len(parts) == 1 and isinstance(parts[0], tuple):
            parts = parts[0]
        if len(parts) == 3:
            dxf_sha256, layout_key, plot_style = parts
            xref_digests: tuple[tuple[str, str], ...] = ()
        elif len(parts) >= 4:
            dxf_sha256, raw_xrefs, layout_key, plot_style = parts[0], parts[1], parts[2], parts[3]
            xref_digests = cls._normalize_xref_digests(raw_xrefs)
        else:
            dxf_sha256 = parts[0] if parts else ""
            xref_digests = ()
            layout_key = parts[1] if len(parts) > 1 else "Model"
            plot_style = "default"
        return (
            str(dxf_sha256 or "").strip().lower(),
            xref_digests,
            (str(layout_key or "Model").strip() or "Model"),
            (str(plot_style or "default").strip().lower() or "default"),
        )

    def get_host_xref_specs(self, host_sha256: str) -> tuple[str, ...] | None:
        h = str(host_sha256 or "").strip().lower()
        if not h:
            return None
        with self._lock:
            specs = self._host_xref_specs.get(h)
            if specs is not None:
                self._host_xref_specs.move_to_end(h)
            return specs

    def set_host_xref_specs(self, host_sha256: str, specs: tuple[str, ...]) -> None:
        h = str(host_sha256 or "").strip().lower()
        if not h:
            return
        norm_specs = tuple(sorted({str(s) for s in specs if s}))
        with self._lock:
            self._host_xref_specs[h] = norm_specs
            self._host_xref_specs.move_to_end(h)
            while len(self._host_xref_specs) > max(128, self._maxsize * 4):
                self._host_xref_specs.popitem(last=False)

    def record_miss(self) -> None:
        with self._lock:
            self.misses += 1

    def get(
        self,
        key: tuple[Any, ...],
        *,
        dxf_path: Path | None = None,
        encoding: Literal["object", "columnar"] = "object",
    ) -> dict[str, Any] | None:
        norm_k = self.normalize_key(*key)
        if not norm_k[0]:
            return None
        enc = "columnar" if (encoding == "columnar" or (len(key) >= 5 and key[4] == "columnar")) else "object"
        col_json_to_store: str | None = None
        obj_json_to_store: str | None = None
        with self._lock:
            slot = self._store.get(norm_k)
            if slot is None:
                self.misses += 1
                return None
            self._store.move_to_end(norm_k)
            self.hits += 1
            raw_target = slot.get(enc)
            raw_other = slot.get("object" if enc == "columnar" else "columnar")
        if raw_target is not None:
            cloned: dict[str, Any] = json.loads(raw_target)
        elif raw_other is not None:
            other_dict: dict[str, Any] = json.loads(raw_other)
            if enc == "columnar":
                cloned = pack_columnar_vector_scene(other_dict)
                col_json_to_store = json.dumps(cloned, separators=(",", ":"), ensure_ascii=False)
            else:
                cloned = unpack_columnar_vector_scene(other_dict)
                obj_json_to_store = json.dumps(cloned, separators=(",", ":"), ensure_ascii=False)
            with self._lock:
                cur_slot = self._store.get(norm_k)
                if cur_slot is not None:
                    if col_json_to_store is not None:
                        cur_slot["columnar"] = col_json_to_store
                    if obj_json_to_store is not None:
                        cur_slot["object"] = obj_json_to_store
        else:
            return None
        if dxf_path is not None:
            cloned["dxf_name"] = dxf_path.name
            cloned["dxf_path"] = str(dxf_path)
        return cloned

    def get_raw_json(
        self,
        key: tuple[Any, ...],
        *,
        dxf_path: Path | None = None,
        encoding: Literal["object", "columnar"] = "object",
    ) -> str | None:
        """Return pre-serialized JSON string directly on hot hit without `json.loads` -> `json.dumps` churn."""
        norm_k = self.normalize_key(*key)
        if not norm_k[0]:
            return None
        enc = "columnar" if (encoding == "columnar" or (len(key) >= 5 and key[4] == "columnar")) else "object"
        with self._lock:
            slot = self._store.get(norm_k)
            if slot is None:
                return None
            raw_target = slot.get(enc)
            cached_path = slot.get("dxf_path")
            if raw_target is not None and (dxf_path is None or cached_path == str(dxf_path)):
                self._store.move_to_end(norm_k)
                self.hits += 1
                return raw_target
        # Populate missing encoding or rewrite differing dxf_path once
        obj = self.get(key, dxf_path=dxf_path, encoding=encoding)
        if obj is None:
            return None
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)

    def put(
        self,
        key: tuple[Any, ...],
        scene: dict[str, Any],
        *,
        columnar_scene: dict[str, Any] | None = None,
    ) -> None:
        norm_k = self.normalize_key(*key)
        if not norm_k[0]:
            return
        is_col = scene.get("schema_version") == VECTOR_SCENE_V2_SCHEMA and "columns" in scene
        obj_s = None if is_col else json.dumps(scene, separators=(",", ":"), ensure_ascii=False)
        col_s = (
            json.dumps(scene, separators=(",", ":"), ensure_ascii=False)
            if is_col
            else (
                json.dumps(columnar_scene, separators=(",", ":"), ensure_ascii=False)
                if columnar_scene is not None
                else None
            )
        )
        src_p = str(scene.get("dxf_path") or "")
        with self._lock:
            existing = self._store.get(norm_k)
            if existing is not None:
                if obj_s is not None:
                    existing["object"] = obj_s
                if col_s is not None:
                    existing["columnar"] = col_s
                if src_p:
                    existing["dxf_path"] = src_p
            else:
                self._store[norm_k] = {"object": obj_s, "columnar": col_s, "dxf_path": src_p}
            self._store.move_to_end(norm_k)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)
                self.evictions += 1

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._host_xref_specs.clear()
            self.hits = 0
            self.misses = 0
            self.evictions = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "size": len(self._store),
                "entries": len(self._store),
                "maxsize": self._maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
            }


DEFAULT_SCENE_CACHE = SceneCache(maxsize=64)


_PCT_SENTINEL = "__CAD_LITERAL_PCT_7F3A9C__"
_ASCII_CTRL_RE = re.compile(r"%%(\d{3})")
_ACAD_CTRL_MAP: tuple[tuple[re.Pattern[str], str], ...] = (
    # GB 50010 / TSSD / PKPM SHX rebar grade codes (must run before generic %%nnn)
    (re.compile(r"%%130"), "φ"),  # HPB300 plain round bar
    (re.compile(r"%%131"), "Φ"),  # HRB335 ribbed bar
    (re.compile(r"%%132"), "Φ"),  # HRB400 ribbed bar
    (re.compile(r"%%[cC]"), "⌀"),
    (re.compile(r"%%[pP]"), "±"),
    (re.compile(r"%%[dD]"), "°"),
    (re.compile(r"%%[uUoOkK]"), ""),
)
_MTEXT_ATTACH_MAP: dict[int, str] = {
    1: "tl",
    2: "tc",
    3: "tr",
    4: "ml",
    5: "mc",
    6: "mr",
    7: "bl",
    8: "bc",
    9: "br",
}


def _decode_ascii_ctrl(match: re.Match[str]) -> str:
    code = int(match.group(1))
    if 32 <= code <= 126:
        return chr(code)
    return match.group(0)


def decode_autocad_control_codes(text: str) -> str:
    """Decode AutoCAD control codes (`%%%`->`%`, `%%130..132` rebar, `%%c`->`⌀`, `%%p`->`±`, `%%d`->`°`)."""
    if not text or ("%%" not in text and _PCT_SENTINEL not in text):
        return text
    # Protect `%%%` (literal `%`) BEFORE `%%c`/`%%p`/`%%d` so `%%%c` becomes `%c`, never `%⌀`.
    out = text.replace("%%%", _PCT_SENTINEL)
    for pat, repl in _ACAD_CTRL_MAP:
        out = pat.sub(repl, out)
    out = _ASCII_CTRL_RE.sub(_decode_ascii_ctrl, out)
    return out.replace(_PCT_SENTINEL, "%")


def _clean_mtext(raw_mt: str) -> str:
    """Convert raw DXF `MTEXT` into multi-line plain text preserving `\\P` as `\\n` and `%%%` escapes."""
    if not raw_mt:
        return ""
    protected = str(raw_mt).replace("%%%", _PCT_SENTINEL)
    for pat, repl in _ACAD_CTRL_MAP:
        protected = pat.sub(repl, protected)
    protected = _ASCII_CTRL_RE.sub(_decode_ascii_ctrl, protected)
    lines = plain_mtext(protected, split=True)
    joined = "\n".join(line.rstrip("\r") for line in lines)
    return joined.replace(_PCT_SENTINEL, "%")


def _min_text_height_for_units(insunits: int) -> float:
    """Return unit-aware minimum text height so meter/foot drawings (`0.25m`) are never inflated to `1.2`."""
    u = int(insunits or 0)
    if u in {0, 2, 3, 6, 7, 8, 9, 10, 14}:  # unitless, ft, mi, m, km, microinch, mil, yd, dm
        return 0.001
    if u == 1:  # inches
        return 0.005
    if u == 5:  # cm
        return 0.01
    return 0.05  # mm (4) and sub-mm units


def _round_text_size(val: float, min_h: float = 0.001) -> float:
    clamped = max(float(val), min_h)
    return round(clamped, 4) if clamped < 1.0 else round(clamped, 3)


def _entity_extrusion(ent: Any) -> tuple[float, float, float]:
    """Return normalized DXF extrusion vector (defaults to WCS +Z)."""
    try:
        ext = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
        ex, ey, ez = float(ext.x), float(ext.y), float(ext.z)
    except Exception:
        try:
            ex, ey, ez = float(ext[0]), float(ext[1]), float(ext[2])
        except Exception:
            return (0.0, 0.0, 1.0)
    mag = (ex * ex + ey * ey + ez * ez) ** 0.5
    if mag <= 1e-12:
        return (0.0, 0.0, 1.0)
    return (ex / mag, ey / mag, ez / mag)


def _ocs_to_wcs_xy(ent: Any, pt: Any) -> tuple[float, float]:
    """Transform an OCS point (Vec3/tuple) to WCS (x, y) honoring entity extrusion."""
    ex, ey, ez = _entity_extrusion(ent)
    if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
        return float(pt.x), float(pt.y)
    w = ent.ocs().to_wcs(pt)
    return float(w.x), float(w.y)


def _extract_primitive_items(
    ent: Any,
    root_handle: str,
    fallback_layer: str,
    out: list[dict[str, Any]],
    depth: int = 0,
    limit: int = 25_000,
    *,
    is_layer_visible: Callable[[str], bool] | None = None,
    is_layer_plottable: Callable[[str], bool] | None = None,
    min_text_h: float = 0.05,
    parent_lw: int = -1,
    parent_aci: int = 256,
    parent_rgb: list[int] | None = None,
    parent_lt: str = "BYLAYER",
) -> None:
    if depth > 4 or len(out) >= limit:
        return
    if is_layer_plottable is not None and int(ent.dxf.get("invisible", 0) or 0) != 0:
        return
    dxftype = ent.dxftype()
    if dxftype == "ATTRIB" and (int(ent.dxf.get("flags", 0) or 0) & 1) != 0:
        return
    layer = str(ent.dxf.get("layer", fallback_layer) or fallback_layer)
    if layer == "0" and fallback_layer != "0":
        layer = fallback_layer

    raw_ent_lw = int(ent.dxf.get("lineweight", -1) if ent.dxf.hasattr("lineweight") else -1)
    eff_ent_lw = parent_lw if raw_ent_lw == -2 else raw_ent_lw
    raw_ent_col = int(ent.dxf.get("color", 256) if ent.dxf.hasattr("color") else 256)
    eff_ent_aci = parent_aci if raw_ent_col == 0 else raw_ent_col

    ent_rgb: list[int] | None = None
    if ent.dxf.hasattr("true_color"):
        try:
            tc_u = int(ent.dxf.true_color) & 0xFFFFFF
            ent_rgb = [(tc_u >> 16) & 0xFF, (tc_u >> 8) & 0xFF, tc_u & 0xFF]
        except (TypeError, ValueError):
            ent_rgb = None
    eff_ent_rgb = ent_rgb if ent_rgb is not None else (parent_rgb if raw_ent_col == 0 else None)

    raw_ent_lt = str(ent.dxf.get("linetype", "BYLAYER") or "BYLAYER").strip().upper()
    eff_ent_lt = parent_lt if raw_ent_lt == "BYBLOCK" else raw_ent_lt

    is_container = dxftype in {"INSERT", "DIMENSION", "LEADER", "MULTILEADER", "ACAD_PROXY_ENTITY", "POLYLINE"} or (
        dxftype == "LWPOLYLINE" and any(abs(pt[4]) > 1e-7 for pt in ent.get_points("xyseb"))
    )
    if is_container:
        if is_layer_visible is not None and not is_layer_visible(layer):
            return
    else:
        if is_layer_plottable is not None and not is_layer_plottable(layer):
            return

    leaf_start = len(out)

    if dxftype == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        out.append(
            {
                "k": "seg",
                "h": root_handle,
                "l": layer,
                "d": [round(float(s.x), 3), round(float(s.y), 3), round(float(e.x), 3), round(float(e.y), 3)],
            }
        )
    elif dxftype == "CIRCLE":
        ex, ey, _ez = _entity_extrusion(ent)
        r = float(ent.dxf.radius)
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6:
            cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
            out.append(
                {
                    "k": "circle",
                    "h": root_handle,
                    "l": layer,
                    "d": [round(cx, 3), round(cy, 3), round(r, 3)],
                }
            )
        else:
            try:
                pts = [
                    [round(float(p.x), 3), round(float(p.y), 3)]
                    for p in ent.flattening(max(r * 0.02, 0.1))
                ]
                if len(pts) >= 3:
                    out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": True})
            except Exception:
                cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
                out.append(
                    {
                        "k": "circle",
                        "h": root_handle,
                        "l": layer,
                        "d": [round(cx, 3), round(cy, 3), round(r, 3)],
                    }
                )
    elif dxftype == "ARC":
        ex, ey, ez = _entity_extrusion(ent)
        r = float(ent.dxf.radius)
        sa = float(ent.dxf.start_angle)
        ea = float(ent.dxf.end_angle)
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6:
            cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
            if ez < 0.0:
                if abs((ea - sa) % 360.0) < 1e-6 and abs(ea - sa) > 1e-6:
                    sa, ea = 0.0, 360.0
                else:
                    sa, ea = (180.0 - ea) % 360.0, (180.0 - sa) % 360.0
            out.append(
                {
                    "k": "arc",
                    "h": root_handle,
                    "l": layer,
                    "d": [round(cx, 3), round(cy, 3), round(r, 3), round(sa, 3), round(ea, 3)],
                }
            )
        else:
            try:
                pts = [
                    [round(float(p.x), 3), round(float(p.y), 3)]
                    for p in ent.flattening(max(r * 0.02, 0.1))
                ]
                if len(pts) >= 2:
                    out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": False})
            except Exception:
                cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
                out.append(
                    {
                        "k": "arc",
                        "h": root_handle,
                        "l": layer,
                        "d": [round(cx, 3), round(cy, 3), round(r, 3), round(sa, 3), round(ea, 3)],
                    }
                )
    elif dxftype == "LWPOLYLINE":
        has_bulge = any(abs(pt[4]) > 1e-7 for pt in ent.get_points("xyseb"))
        if has_bulge:
            for sub in ent.virtual_entities():
                _extract_primitive_items(
                    sub,
                    root_handle,
                    layer,
                    out,
                    depth + 1,
                    limit,
                    is_layer_visible=is_layer_visible,
                    is_layer_plottable=is_layer_plottable,
                    min_text_h=min_text_h,
                    parent_lw=eff_ent_lw,
                    parent_aci=eff_ent_aci,
                    parent_rgb=eff_ent_rgb,
                    parent_lt=eff_ent_lt,
                )
            leaf_start = len(out)
        else:
            ex, ey, ez = _entity_extrusion(ent)
            if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
                pts = [[round(float(x), 3), round(float(y), 3)] for x, y in ent.get_points("xy")]
            else:
                pts = [[round(float(p.x), 3), round(float(p.y), 3)] for p in ent.vertices_in_wcs()]
            if len(pts) >= 2:
                out.append(
                    {
                        "k": "poly",
                        "h": root_handle,
                        "l": layer,
                        "pts": pts,
                        "c": bool(ent.closed),
                    }
                )
    elif dxftype == "POLYLINE":
        for sub in ent.virtual_entities():
            _extract_primitive_items(
                sub,
                root_handle,
                layer,
                out,
                depth + 1,
                limit,
                is_layer_visible=is_layer_visible,
                is_layer_plottable=is_layer_plottable,
                min_text_h=min_text_h,
                parent_lw=eff_ent_lw,
                parent_aci=eff_ent_aci,
                parent_rgb=eff_ent_rgb,
                parent_lt=eff_ent_lt,
            )
        leaf_start = len(out)
    elif dxftype in {"TEXT", "MTEXT", "ATTRIB"}:
        align_mode = ""
        if dxftype in {"TEXT", "ATTRIB"}:
            txt = decode_autocad_control_codes(str(ent.dxf.get("text", "")))
            _align_enum, p1, p2 = ent.get_placement()
            halign = int(ent.dxf.get("halign", 0))
            valign = int(ent.dxf.get("valign", 0))
            rot = float(ent.dxf.get("rotation", 0.0))
            if halign in {3, 5} and p1 is not None and p2 is not None:
                wx1, wy1 = _ocs_to_wcs_xy(ent, p1)
                wx2, wy2 = _ocs_to_wcs_xy(ent, p2)
                ix, iy = 0.5 * (wx1 + wx2), 0.5 * (wy1 + wy2)
                if abs(wx2 - wx1) > 1e-9 or abs(wy2 - wy1) > 1e-9:
                    rot = degrees(atan2(wy2 - wy1, wx2 - wx1)) % 360.0
            else:
                ins = p1 if p1 is not None else ent.dxf.insert
                ix, iy = _ocs_to_wcs_xy(ent, ins)
            height = float(ent.dxf.get("height", 3.5))
            if halign == 4:
                align_mode = "mc"
            else:
                v_prefix = {3: "t", 2: "m", 1: "b"}.get(valign, "")
                h_suffix = "c" if halign in {1, 3, 5} else ("r" if halign == 2 else "l")
                if v_prefix:
                    align_mode = f"{v_prefix}{h_suffix}"
                elif h_suffix != "l":
                    align_mode = h_suffix
        else:
            raw_mt = str(getattr(ent, "text", "") or "")
            txt = _clean_mtext(raw_mt)
            ix, iy = _ocs_to_wcs_xy(ent, ent.dxf.insert)
            height = float(ent.dxf.get("char_height", 3.5))
            try:
                rot = float(ent.get_rotation())
            except Exception:
                rot = float(ent.dxf.get("rotation", 0.0))
            att_pt = int(ent.dxf.get("attachment_point", 1) or 1)
            align_mode = _MTEXT_ATTACH_MAP.get(att_pt, "tl")
        if txt.strip():
            item_dict: dict[str, Any] = {
                "k": "text",
                "h": root_handle,
                "l": layer,
                "x": round(ix, 3),
                "y": round(iy, 3),
                "s": _round_text_size(height, min_text_h),
                "r": round(rot % 360.0, 2) if abs(rot) > 1e-6 else 0.0,
                "t": txt,
            }
            if align_mode:
                item_dict["a"] = align_mode
            out.append(item_dict)
    elif dxftype == "INSERT":
        try:
            row_cnt = max(1, int(ent.dxf.get("row_count", 1) or 1))
            col_cnt = max(1, int(ent.dxf.get("column_count", 1) or 1))
            if row_cnt * col_cnt > 1:
                for cell_idx, cell_ins in enumerate(ent.multi_insert()):
                    if len(out) >= limit:
                        break
                    cell_start = len(out)
                    saw_cell_attrib = False
                    for sub in cell_ins.virtual_entities():
                        if sub.dxftype() == "ATTRIB":
                            saw_cell_attrib = True
                        _extract_primitive_items(
                            sub,
                            root_handle,
                            layer,
                            out,
                            depth + 1,
                            limit,
                            is_layer_visible=is_layer_visible,
                            is_layer_plottable=is_layer_plottable,
                            min_text_h=min_text_h,
                            parent_lw=eff_ent_lw,
                            parent_aci=eff_ent_aci,
                            parent_rgb=eff_ent_rgb,
                            parent_lt=eff_ent_lt,
                        )
                    if not saw_cell_attrib:
                        for att in getattr(cell_ins, "attribs", ()):
                            _extract_primitive_items(
                                att,
                                root_handle,
                                layer,
                                out,
                                depth + 1,
                                limit,
                                is_layer_visible=is_layer_visible,
                                is_layer_plottable=is_layer_plottable,
                                min_text_h=min_text_h,
                                parent_lw=eff_ent_lw,
                                parent_aci=eff_ent_aci,
                                parent_rgb=eff_ent_rgb,
                                parent_lt=eff_ent_lt,
                            )
                    for prim in out[cell_start:]:
                        if "mc" not in prim:
                            prim["mc"] = cell_idx
                        else:
                            prim["mc"] = f"{cell_idx}:{prim['mc']}"
            else:
                saw_virtual_attrib = False
                for sub in ent.virtual_entities():
                    if sub.dxftype() == "ATTRIB":
                        saw_virtual_attrib = True
                    _extract_primitive_items(
                        sub,
                        root_handle,
                        layer,
                        out,
                        depth + 1,
                        limit,
                        is_layer_visible=is_layer_visible,
                        is_layer_plottable=is_layer_plottable,
                        min_text_h=min_text_h,
                        parent_lw=eff_ent_lw,
                        parent_aci=eff_ent_aci,
                        parent_rgb=eff_ent_rgb,
                        parent_lt=eff_ent_lt,
                    )
                if not saw_virtual_attrib:
                    for att in getattr(ent, "attribs", ()):
                        _extract_primitive_items(
                            att,
                            root_handle,
                            layer,
                            out,
                            depth + 1,
                            limit,
                            is_layer_visible=is_layer_visible,
                            is_layer_plottable=is_layer_plottable,
                            min_text_h=min_text_h,
                            parent_lw=eff_ent_lw,
                            parent_aci=eff_ent_aci,
                            parent_rgb=eff_ent_rgb,
                            parent_lt=eff_ent_lt,
                        )
        except Exception:
            pass
        leaf_start = len(out)
    elif dxftype in {"DIMENSION", "LEADER", "MULTILEADER", "ACAD_PROXY_ENTITY"}:
        sub_start = len(out)
        try:
            for sub in ent.virtual_entities():
                _extract_primitive_items(
                    sub,
                    root_handle,
                    layer,
                    out,
                    depth + 1,
                    limit,
                    is_layer_visible=is_layer_visible,
                    is_layer_plottable=is_layer_plottable,
                    min_text_h=min_text_h,
                    parent_lw=eff_ent_lw,
                    parent_aci=eff_ent_aci,
                    parent_rgb=eff_ent_rgb,
                    parent_lt=eff_ent_lt,
                )
        except Exception:
            pass
        leaf_start = len(out)
        if dxftype == "DIMENSION" and len(out) < limit and not any(p.get("k") == "text" for p in out[sub_start:]):
            raw_dim_t = str(ent.dxf.get("text", "") or "").strip()
            if not raw_dim_t or "<>" in raw_dim_t:
                try:
                    meas_str = f"{float(ent.get_measurement()):g}"
                except Exception:
                    meas_str = ""
                raw_dim_t = raw_dim_t.replace("<>", meas_str) if raw_dim_t else meas_str
            dim_label = _clean_mtext(raw_dim_t).strip()
            if dim_label:
                tm = ent.dxf.get("text_midpoint", None) or ent.dxf.get("defpoint", (0.0, 0.0, 0.0))
                tx, ty = float(tm[0]), float(tm[1])
                dim_txt_h = float(ent.dxf.get("dimtxt", 3.5) or 3.5) if ent.dxf.hasattr("dimtxt") else max(min_text_h, 3.5 if min_text_h >= 0.05 else 0.25)
                out.append(
                    {
                        "k": "text",
                        "h": root_handle,
                        "l": layer,
                        "x": round(tx, 3),
                        "y": round(ty, 3),
                        "s": _round_text_size(dim_txt_h, min_text_h),
                        "r": 0.0,
                        "t": dim_label,
                        "a": "mc",
                    }
                )
    elif dxftype == "HATCH":
        try:
            for line_start, line_end in hatching.hatch_entity(ent, jiggle_origin=False):
                if len(out) >= limit:
                    break
                out.append(
                    {
                        "k": "seg",
                        "h": root_handle,
                        "l": layer,
                        "d": [
                            round(float(line_start.x), 3),
                            round(float(line_start.y), 3),
                            round(float(line_end.x), 3),
                            round(float(line_end.y), 3),
                        ],
                    }
                )
        except Exception:
            pass
    elif dxftype == "SOLID":
        pts = []
        for idx in ("vtx0", "vtx1", "vtx3", "vtx2"):
            if ent.dxf.hasattr(idx):
                v = getattr(ent.dxf, idx)
                vx, vy = _ocs_to_wcs_xy(ent, v)
                pts.append([round(vx, 3), round(vy, 3)])
        if len(pts) >= 3:
            out.append({"k": "solid", "h": root_handle, "l": layer, "pts": pts})
    elif dxftype == "SPLINE":
        try:
            fl = ent.flattening(0.5)
            pts = [[round(float(p.x), 3), round(float(p.y), 3)] for p in fl]
            if len(pts) >= 2:
                out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": bool(ent.closed)})
        except Exception:
            pass
    elif dxftype == "ELLIPSE":
        try:
            pts = [
                [round(float(p.x), 3), round(float(p.y), 3)]
                for p in ent.vertices(ent.params(36))
            ]
            if len(pts) >= 2:
                out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": False})
        except Exception:
            pass

    if leaf_start < len(out):
        explicit_lw_mm: float | None = None
        if eff_ent_lw == 0:
            explicit_lw_mm = 0.0
        elif eff_ent_lw > 0:
            explicit_lw_mm = round(max(0.05, min(2.11, eff_ent_lw / 100.0)), 3)
        explicit_aci: int | None = eff_ent_aci if 1 <= eff_ent_aci <= 255 else None
        explicit_lt: str | None = eff_ent_lt if eff_ent_lt and eff_ent_lt not in {"BYLAYER", "BYBLOCK"} else None
        for emitted in out[leaf_start:]:
            if depth > 0:
                emitted.setdefault("sub", True)
            if explicit_lw_mm is not None and "lw" not in emitted:
                emitted["lw"] = explicit_lw_mm
            if explicit_aci is not None and "aci" not in emitted:
                emitted["aci"] = explicit_aci
            if eff_ent_rgb is not None and "rgb" not in emitted:
                emitted["rgb"] = list(eff_ent_rgb)
            if explicit_lt is not None and "lt" not in emitted:
                emitted["lt"] = explicit_lt


def _describe_root_entity(ent: Any) -> str:
    dt = ent.dxftype()
    if dt == "CIRCLE":
        cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
        r = float(ent.dxf.radius)
        return f"圆孔/圆 ⌀{2.0 * r:.2f} @ ({cx:.1f}, {cy:.1f})"
    if dt == "ARC":
        cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
        r = float(ent.dxf.radius)
        return f"圆弧 R{r:.2f} @ ({cx:.1f}, {cy:.1f})"
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        ln = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y))
        return f"直线 L={ln:.2f}"
    if dt == "LWPOLYLINE":
        pts = list(ent.get_points("xy"))
        return f"{'闭合' if ent.closed else '开放'}多段线 ({len(pts)} 顶点)"
    if dt == "DIMENSION":
        txt = str(ent.dxf.get("text", "")).strip()
        if not txt or "<>" in txt:
            try:
                meas_txt = f"{float(ent.get_measurement()):.2f}"
            except Exception:
                meas_txt = "关联标注"
            txt = txt.replace("<>", meas_txt) if txt else meas_txt
        txt = _clean_mtext(txt).replace("\n", " ").strip()
        return f"尺寸标注「{txt}」"
    if dt in {"TEXT", "MTEXT"}:
        if dt == "TEXT":
            txt = decode_autocad_control_codes(str(ent.dxf.get("text", ""))).strip()
        else:
            raw_mt = str(getattr(ent, "text", "") or "")
            txt = _clean_mtext(raw_mt).replace("\n", " ").strip()
        return f"文字「{txt[:22]}」"
    return dt


def _arc_extent_points(cx: float, cy: float, r: float, sa: float, ea: float) -> list[tuple[float, float]]:
    sweep = (ea - sa) % 360.0 or 360.0
    angles = [sa, sa + sweep]
    first_quadrant = (sa // 90.0 + 1.0) * 90.0
    a = first_quadrant
    while a < sa + sweep:
        angles.append(a)
        a += 90.0
    return [(cx + r * cos(ang * pi / 180.0), cy + r * sin(ang * pi / 180.0)) for ang in angles]


def _primitive_bounds(primitives: list[dict[str, Any]]) -> list[float] | None:
    """Extents of the collected (preview) primitives, used when the preview is truncated."""
    xs: list[float] = []
    ys: list[float] = []
    for prim in primitives:
        kind = prim.get("k")
        if kind == "seg":
            x1, y1, x2, y2 = prim["d"]
            xs += [x1, x2]
            ys += [y1, y2]
        elif kind == "circle":
            cx, cy, r = prim["d"]
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
        elif kind == "arc":
            for px, py in _arc_extent_points(*prim["d"]):
                xs.append(px)
                ys.append(py)
        elif kind in {"poly", "solid"}:
            for px, py in prim["pts"]:
                xs.append(px)
                ys.append(py)
        elif kind == "text":
            px = float(prim["x"])
            py = float(prim["y"])
            h = max(float(prim.get("s", 3.5)), 1e-4)
            lines = str(prim.get("t", "") or "").splitlines() or [""]
            w = max(
                max((sum(0.96 if ord(ch) > 0x02FF else 0.60 for ch in ln) * h for ln in lines), default=h),
                h * 0.6,
            )
            bh = h + max(0, len(lines) - 1) * h * 1.25
            align = str(prim.get("a", "") or "").lower()
            lx0, lx1 = (-w, 0.0) if align in {"r", "tr", "mr", "br"} else ((-0.5 * w, 0.5 * w) if align in {"c", "tc", "mc", "bc"} else (0.0, w))
            ly0, ly1 = (-bh, 0.0) if align in {"tl", "tc", "tr"} else ((-0.5 * bh, 0.5 * bh) if align in {"ml", "mc", "mr"} else (0.0, bh))
            rad = radians(float(prim.get("r", 0.0) or 0.0))
            cr, sr = cos(rad), sin(rad)
            for lx in (lx0, lx1):
                for ly in (ly0, ly1):
                    xs.append(px + lx * cr - ly * sr)
                    ys.append(py + lx * sr + ly * cr)
    if not xs:
        return None
    return [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)]


def depth_guard_ok(host_path: Path, xref_path: Path) -> bool:
    return host_path.resolve() != xref_path.resolve()


def _validate_xref_safety(
    xr_file: Path,
    xref_validator: Callable[[Path], Any] | None = None,
) -> None:
    """Enforce optional caller validator plus 32 MiB size and DXF-bomb safety limits on an XREF file."""
    from cad_skill_core.dxf_safety import DEFAULT_MAX_INPUT_BYTES, inspect_dxf_safety_limits
    from cad_skill_core.path_guard import MCPSandboxError

    if xref_validator is not None:
        xref_validator(xr_file)
    st = xr_file.stat()
    if st.st_size > DEFAULT_MAX_INPUT_BYTES:
        raise MCPSandboxError(f"XREF file exceeds {DEFAULT_MAX_INPUT_BYTES} byte limit: {xr_file.name}")
    inspect_dxf_safety_limits(xr_file)


def _transform_xref_primitive(
    sp: dict[str, Any],
    ix: float,
    iy: float,
    sx: float,
    sy: float,
    rot_deg: float,
) -> dict[str, Any]:
    """Apply full 2D affine INSERT transform (scale -> rotate -> translate) to an XREF primitive."""
    rot_rad = radians(rot_deg)
    ca, sa = cos(rot_rad), sin(rot_rad)

    def _xform_pt(x: float, y: float) -> tuple[float, float]:
        xs, ys = x * sx, y * sy
        return ix + xs * ca - ys * sa, iy + xs * sa + ys * ca

    def _xform_angle_deg(ang_deg: float) -> float:
        a = radians(ang_deg)
        vx, vy = sx * cos(a), sy * sin(a)
        rx = vx * ca - vy * sa
        ry = vx * sa + vy * ca
        return degrees(atan2(ry, rx)) % 360.0

    k = sp["k"]
    if k == "seg":
        x1, y1 = _xform_pt(float(sp["d"][0]), float(sp["d"][1]))
        x2, y2 = _xform_pt(float(sp["d"][2]), float(sp["d"][3]))
        sp["d"] = [round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3)]
    elif k in {"poly", "solid"}:
        sp["pts"] = [
            [round(px, 3), round(py, 3)]
            for px, py in (_xform_pt(float(pt[0]), float(pt[1])) for pt in sp["pts"])
        ]
    elif k == "circle":
        cx, cy, r = float(sp["d"][0]), float(sp["d"][1]), float(sp["d"][2])
        if abs(abs(sx) - abs(sy)) <= 1e-6:
            ncx, ncy = _xform_pt(cx, cy)
            sp["d"] = [round(ncx, 3), round(ncy, 3), round(r * abs(sx), 3)]
        else:
            steps = 36
            pts = []
            for st in range(steps):
                a = 2.0 * pi * (st / steps)
                px, py = _xform_pt(cx + r * cos(a), cy + r * sin(a))
                pts.append([round(px, 3), round(py, 3)])
            sp.pop("d", None)
            sp["k"] = "poly"
            sp["pts"] = pts
            sp["c"] = True
    elif k == "arc":
        cx, cy, r = float(sp["d"][0]), float(sp["d"][1]), float(sp["d"][2])
        sa_deg, ea_deg = float(sp["d"][3]), float(sp["d"][4])
        if abs(abs(sx) - abs(sy)) <= 1e-6:
            ncx, ncy = _xform_pt(cx, cy)
            is_full = abs((ea_deg - sa_deg) % 360.0) < 1e-6 and abs(ea_deg - sa_deg) > 1e-6
            if is_full:
                nsa, nea = 0.0, 360.0
            else:
                ta_s = _xform_angle_deg(sa_deg)
                ta_e = _xform_angle_deg(ea_deg)
                if sx * sy < 0.0:
                    nsa, nea = ta_e, ta_s
                else:
                    nsa, nea = ta_s, ta_e
            sp["d"] = [round(ncx, 3), round(ncy, 3), round(r * abs(sx), 3), round(nsa, 3), round(nea, 3)]
        else:
            sweep = (ea_deg - sa_deg) % 360.0 or 360.0
            steps = 36
            pts = []
            for st in range(steps + 1):
                a = radians(sa_deg + sweep * (st / steps))
                px, py = _xform_pt(cx + r * cos(a), cy + r * sin(a))
                pts.append([round(px, 3), round(py, 3)])
            sp.pop("d", None)
            sp["k"] = "poly"
            sp["pts"] = pts
            sp["c"] = False
    elif k == "text":
        nx, ny = _xform_pt(float(sp["x"]), float(sp["y"]))
        sp["x"] = round(nx, 3)
        sp["y"] = round(ny, 3)
        sp["s"] = _round_text_size(float(sp.get("s", 3.5)) * abs(sy), 0.001)
        orig_r = float(sp.get("r", 0.0) or 0.0)
        if abs(rot_deg) > 1e-9 or sx < 0.0 or sy < 0.0 or abs(sx - sy) > 1e-6:
            sp["r"] = round(_xform_angle_deg(orig_r), 2)
    return sp


def resolve_layout_paper_setup_mm(doc: ezdxf.document.Drawing, layout_name: str) -> dict[str, Any] | None:
    """Extract physical paper dimensions (mm) and PaperSpace plot window from a DXF PaperSpace layout."""
    if not layout_name or layout_name == "Model" or layout_name not in doc.layouts:
        return None
    ps_layout = doc.layouts.get(layout_name)
    dxf = ps_layout.dxf_layout.dxf

    plot_paper_units = int(dxf.get("plot_paper_units", 1) if dxf.hasattr("plot_paper_units") else 1)
    unit_factor = 25.4 if plot_paper_units == 0 else 1.0
    plot_rotation = int(dxf.get("plot_rotation", 0) if dxf.hasattr("plot_rotation") else 0) % 4
    plot_type = int(dxf.get("plot_type", 5) if dxf.hasattr("plot_type") else 5)

    scale_num = float(dxf.get("scale_numerator", 1.0) or 1.0)
    scale_den = float(dxf.get("scale_denominator", 1.0) or 1.0)
    scale_ratio = (scale_num / scale_den) if (scale_num > 0.0 and scale_den > 0.0) else 1.0
    ps_to_mm = unit_factor * scale_ratio

    raw_w = float(dxf.get("paper_width", 0.0) or 0.0) if dxf.hasattr("paper_width") else 0.0
    raw_h = float(dxf.get("paper_height", 0.0) or 0.0) if dxf.hasattr("paper_height") else 0.0
    sheet_w_mm, sheet_h_mm = (raw_h, raw_w) if plot_rotation in {1, 3} else (raw_w, raw_h)

    limmin = dxf.get("limmin", None) if dxf.hasattr("limmin") else None
    limmax = dxf.get("limmax", None) if dxf.hasattr("limmax") else None
    if (sheet_w_mm <= 1.0 or sheet_h_mm <= 1.0) and limmin is not None and limmax is not None:
        lw_ps = float(limmax.x) - float(limmin.x)
        lh_ps = float(limmax.y) - float(limmin.y)
        if lw_ps > 1.0 and lh_ps > 1.0:
            lw_mm = lw_ps * ps_to_mm
            lh_mm = lh_ps * ps_to_mm
            sheet_w_mm, sheet_h_mm = (lh_mm, lw_mm) if plot_rotation in {1, 3} else (lw_mm, lh_mm)

    if sheet_w_mm <= 1.0 or sheet_h_mm <= 1.0:
        return None

    sheet_w_ps = sheet_w_mm / ps_to_mm
    sheet_h_ps = sheet_h_mm / ps_to_mm

    x0_ps = 0.0
    y0_ps = 0.0
    if limmin is not None and limmax is not None:
        lw_ps = float(limmax.x) - float(limmin.x)
        lh_ps = float(limmax.y) - float(limmin.y)
        if abs(lw_ps * ps_to_mm - sheet_w_mm) <= 2.5 and abs(lh_ps * ps_to_mm - sheet_h_mm) <= 2.5:
            x0_ps = float(limmin.x)
            y0_ps = float(limmin.y)

    x1_ps = x0_ps + sheet_w_ps
    y1_ps = y0_ps + sheet_h_ps
    return {
        "paper_size_name": str(dxf.get("paper_size", "") or "") if dxf.hasattr("paper_size") else "",
        "sheet_width_mm": round(sheet_w_mm, 3),
        "sheet_height_mm": round(sheet_h_mm, 3),
        "ps_window": [round(x0_ps, 4), round(y0_ps, 4), round(x1_ps, 4), round(y1_ps, 4)],
        "ps_to_mm": round(ps_to_mm, 6),
        "plot_rotation": plot_rotation,
        "plot_paper_units": plot_paper_units,
        "plot_type": plot_type,
    }


def _default_desc_from_prim(dxftype: str, prim: dict[str, Any] | None) -> str:
    if prim is None:
        return dxftype
    k = prim.get("k")
    if dxftype == "LINE" and k == "seg":
        x1, y1, x2, y2 = prim["d"]
        return f"直线 L={hypot(float(x2) - float(x1), float(y2) - float(y1)):.2f}"
    if dxftype == "CIRCLE" and k == "circle":
        cx, cy, r = prim["d"]
        return f"圆孔/圆 ⌀{2.0 * float(r):.2f} @ ({float(cx):.1f}, {float(cy):.1f})"
    if dxftype == "ARC" and k == "arc":
        cx, cy, r = prim["d"][:3]
        return f"圆弧 R{float(r):.2f} @ ({float(cx):.1f}, {float(cy):.1f})"
    if dxftype == "LWPOLYLINE" and k == "poly":
        pts = prim.get("pts") or []
        return f"{'闭合' if prim.get('c') else '开放'}多段线 ({len(pts)} 顶点)"
    if dxftype in {"TEXT", "MTEXT"} and k == "text":
        txt = str(prim.get("t") or "").replace("\n", " ").strip()
        return f"文字「{txt[:22]}」"
    return dxftype


_STREAM_KIND_TO_CODE: dict[str, int] = {
    "seg": 0,
    "circle": 1,
    "arc": 2,
    "poly": 3,
    "solid": 4,
    "text": 5,
}


def _pack_bool_rle(flags: list[bool]) -> list[int]:
    """Encode indices where `flags[idx]` is True as `[start, run_len, ...]`."""
    runs: list[int] = []
    i = 0
    n = len(flags)
    while i < n:
        if not flags[i]:
            i += 1
            continue
        start = i
        while i < n and flags[i]:
            i += 1
        runs.append(start)
        runs.append(i - start)
    return runs


def _unpack_bool_rle(runs: list[int], total: int) -> list[bool]:
    out = [False] * total
    for k in range(0, len(runs) - 1, 2):
        st = int(runs[k])
        ln = int(runs[k + 1])
        for j in range(max(0, st), min(total, st + ln)):
            out[j] = True
    return out


def pack_columnar_vector_scene(scene: dict[str, Any]) -> dict[str, Any]:
    """Pack a `v1` object scene into compact columnar `cad-vector-scene/v2` (`>=60%` JSON size reduction)."""
    if scene.get("schema_version") == VECTOR_SCENE_V2_SCHEMA and "columns" in scene:
        return scene

    primitives: list[dict[str, Any]] = list(scene.get("primitives") or [])
    entities_meta: dict[str, dict[str, Any]] = dict(scene.get("entities_meta") or {})

    layer_table: list[str] = []
    layer_idx_map: dict[str, int] = {}

    def _intern_layer(name: str) -> int:
        s = str(name or "0")
        idx = layer_idx_map.get(s)
        if idx is None:
            idx = len(layer_table)
            layer_table.append(s)
            layer_idx_map[s] = idx
        return idx

    for lyr in scene.get("layers") or ():
        if isinstance(lyr, dict) and "name" in lyr:
            _intern_layer(str(lyr["name"]))

    # Put all `entities_meta` handles first (`0 .. meta_count-1`) so `meta_columns` needs no handle-ID column!
    handle_table: list[str] = []
    handle_idx_map: dict[str, int] = {}

    def _intern_handle(h: str) -> int:
        s = str(h or "")
        idx = handle_idx_map.get(s)
        if idx is None:
            idx = len(handle_table)
            handle_table.append(s)
            handle_idx_map[s] = idx
        return idx

    for mh in entities_meta:
        _intern_handle(mh)

    first_prim_by_h: dict[str, dict[str, Any]] = {}
    stream_runs: list[int] = []
    segs_c: list[float] = []
    segs_l: list[int] = []
    segs_h: list[int] = []
    segs_sub: list[bool] = []
    segs_o: dict[str, dict[str, Any]] = {}

    cir_c: list[float] = []
    cir_l: list[int] = []
    cir_h: list[int] = []
    cir_sub: list[bool] = []
    cir_o: dict[str, dict[str, Any]] = {}

    arc_c: list[float] = []
    arc_l: list[int] = []
    arc_h: list[int] = []
    arc_sub: list[bool] = []
    arc_o: dict[str, dict[str, Any]] = {}

    poly_c: list[float] = []
    poly_n: list[int] = []
    poly_cl: list[int] = []
    poly_l: list[int] = []
    poly_h: list[int] = []
    poly_sub: list[bool] = []
    poly_o: dict[str, dict[str, Any]] = {}

    sol_c: list[float] = []
    sol_n: list[int] = []
    sol_l: list[int] = []
    sol_h: list[int] = []
    sol_sub: list[bool] = []
    sol_o: dict[str, dict[str, Any]] = {}

    txt_c: list[float] = []
    txt_t: list[str] = []
    txt_a: list[str] = []
    txt_l: list[int] = []
    txt_h: list[int] = []
    txt_sub: list[bool] = []
    txt_o: dict[str, dict[str, Any]] = {}

    _core_prim_keys = {"k", "h", "l", "d", "pts", "c", "x", "y", "s", "r", "t", "a", "sub"}

    def _collect_ovr(p: dict[str, Any], target_o: dict[str, dict[str, Any]], idx: int) -> None:
        ovr: dict[str, Any] = {ok: ov for ok, ov in p.items() if ok not in _core_prim_keys}
        if ovr:
            target_o[str(idx)] = ovr

    for p in primitives:
        k = str(p.get("k") or "")
        code = _STREAM_KIND_TO_CODE.get(k)
        if code is None:
            continue
        h_str = str(p.get("h") or "")
        if h_str and h_str not in first_prim_by_h:
            first_prim_by_h[h_str] = p
        li = _intern_layer(str(p.get("l") or "0"))
        hi = _intern_handle(h_str)
        is_sub = bool(p.get("sub"))

        if stream_runs and stream_runs[-2] == code:
            stream_runs[-1] += 1
        else:
            stream_runs.extend([code, 1])

        if k == "seg":
            idx = len(segs_l)
            d = p["d"]
            segs_c.extend([d[0], d[1], d[2], d[3]])
            segs_l.append(li)
            segs_h.append(hi)
            segs_sub.append(is_sub)
            _collect_ovr(p, segs_o, idx)
        elif k == "circle":
            idx = len(cir_l)
            d = p["d"]
            cir_c.extend([d[0], d[1], d[2]])
            cir_l.append(li)
            cir_h.append(hi)
            cir_sub.append(is_sub)
            _collect_ovr(p, cir_o, idx)
        elif k == "arc":
            idx = len(arc_l)
            d = p["d"]
            arc_c.extend([d[0], d[1], d[2], d[3], d[4]])
            arc_l.append(li)
            arc_h.append(hi)
            arc_sub.append(is_sub)
            _collect_ovr(p, arc_o, idx)
        elif k == "poly":
            idx = len(poly_l)
            pts = p.get("pts") or []
            poly_n.append(len(pts))
            for pt in pts:
                poly_c.extend([pt[0], pt[1]])
            poly_cl.append(1 if p.get("c") else 0)
            poly_l.append(li)
            poly_h.append(hi)
            poly_sub.append(is_sub)
            _collect_ovr(p, poly_o, idx)
        elif k == "solid":
            idx = len(sol_l)
            pts = p.get("pts") or []
            sol_n.append(len(pts))
            for pt in pts:
                sol_c.extend([pt[0], pt[1]])
            sol_l.append(li)
            sol_h.append(hi)
            sol_sub.append(is_sub)
            _collect_ovr(p, sol_o, idx)
        elif k == "text":
            idx = len(txt_l)
            txt_c.extend([p["x"], p["y"], p["s"], p.get("r", 0.0)])
            txt_t.append(str(p.get("t") or ""))
            txt_a.append(str(p.get("a") or ""))
            txt_l.append(li)
            txt_h.append(hi)
            txt_sub.append(is_sub)
            _collect_ovr(p, txt_o, idx)

    type_table: list[str] = []
    type_idx_map: dict[str, int] = {}
    meta_t: list[int] = []
    meta_l: list[int] = []
    meta_ro: list[int] = []
    meta_dyn: list[int] = []
    meta_dimtype: dict[str, int] = {}
    meta_desc_ovr: dict[str, str] = {}

    for m_idx, (mh, m_val) in enumerate(entities_meta.items()):
        dt_str = str(m_val.get("t") or "")
        ti = type_idx_map.get(dt_str)
        if ti is None:
            ti = len(type_table)
            type_table.append(dt_str)
            type_idx_map[dt_str] = ti
        meta_t.append(ti)
        meta_l.append(_intern_layer(str(m_val.get("l") or "0")))
        if m_val.get("ro"):
            meta_ro.append(m_idx)
        if m_val.get("dyn"):
            meta_dyn.append(m_idx)
        if "dimtype" in m_val:
            meta_dimtype[str(m_idx)] = int(m_val["dimtype"])
        act_desc = str(m_val.get("desc") or "")
        if act_desc != _default_desc_from_prim(dt_str, first_prim_by_h.get(mh)):
            meta_desc_ovr[str(m_idx)] = act_desc

    def _compact_col(col: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in col.items() if v}

    out = {k: v for k, v in scene.items() if k not in {"primitives", "entities_meta"}}
    out["schema_version"] = VECTOR_SCENE_V2_SCHEMA
    out["encoding"] = "columnar"
    out["layer_table"] = layer_table
    out["handle_table"] = handle_table
    out["type_table"] = type_table
    out["stream_runs"] = stream_runs
    out["columns"] = {
        "segs": _compact_col({"c": segs_c, "l": segs_l, "h": segs_h, "sub": _pack_bool_rle(segs_sub), "o": segs_o}),
        "circles": _compact_col({"c": cir_c, "l": cir_l, "h": cir_h, "sub": _pack_bool_rle(cir_sub), "o": cir_o}),
        "arcs": _compact_col({"c": arc_c, "l": arc_l, "h": arc_h, "sub": _pack_bool_rle(arc_sub), "o": arc_o}),
        "polys": _compact_col(
            {"c": poly_c, "n": poly_n, "cl": poly_cl, "l": poly_l, "h": poly_h, "sub": _pack_bool_rle(poly_sub), "o": poly_o}
        ),
        "solids": _compact_col({"c": sol_c, "n": sol_n, "l": sol_l, "h": sol_h, "sub": _pack_bool_rle(sol_sub), "o": sol_o}),
        "texts": _compact_col(
            {"c": txt_c, "t": txt_t, "a": txt_a, "l": txt_l, "h": txt_h, "sub": _pack_bool_rle(txt_sub), "o": txt_o}
        ),
    }
    out["meta_columns"] = _compact_col(
        {
            "t": meta_t,
            "l": meta_l,
            "ro": meta_ro,
            "dyn": meta_dyn,
            "dimtype": meta_dimtype,
            "desc": meta_desc_ovr,
        }
    )
    return out


def unpack_columnar_vector_scene(scene: dict[str, Any]) -> dict[str, Any]:
    """Unpack `cad-vector-scene/v2` columnar scene losslessly back into object `primitives` & `entities_meta`."""
    if not isinstance(scene, dict) or "columns" not in scene or isinstance(scene.get("primitives"), list):
        return scene

    layer_table: list[str] = list(scene.get("layer_table") or [])
    handle_table: list[str] = list(scene.get("handle_table") or [])
    type_table: list[str] = list(scene.get("type_table") or [])
    runs: list[int] = list(scene.get("stream_runs") or [])
    cols: dict[str, dict[str, Any]] = dict(scene.get("columns") or {})

    segs = cols.get("segs") or {}
    segs_c = segs.get("c") or []
    segs_l = segs.get("l") or []
    segs_h = segs.get("h") or []
    segs_sub = _unpack_bool_rle(segs.get("sub") or [], len(segs_l))
    segs_o = segs.get("o") or {}

    cirs = cols.get("circles") or {}
    cir_c = cirs.get("c") or []
    cir_l = cirs.get("l") or []
    cir_h = cirs.get("h") or []
    cir_sub = _unpack_bool_rle(cirs.get("sub") or [], len(cir_l))
    cir_o = cirs.get("o") or {}

    arcs = cols.get("arcs") or {}
    arc_c = arcs.get("c") or []
    arc_l = arcs.get("l") or []
    arc_h = arcs.get("h") or []
    arc_sub = _unpack_bool_rle(arcs.get("sub") or [], len(arc_l))
    arc_o = arcs.get("o") or {}

    polys = cols.get("polys") or {}
    poly_c = polys.get("c") or []
    poly_n = polys.get("n") or []
    poly_cl = polys.get("cl") or []
    poly_l = polys.get("l") or []
    poly_h = polys.get("h") or []
    poly_sub = _unpack_bool_rle(polys.get("sub") or [], len(poly_l))
    poly_o = polys.get("o") or {}

    sols = cols.get("solids") or {}
    sol_c = sols.get("c") or []
    sol_n = sols.get("n") or []
    sol_l = sols.get("l") or []
    sol_h = sols.get("h") or []
    sol_sub = _unpack_bool_rle(sols.get("sub") or [], len(sol_l))
    sol_o = sols.get("o") or {}

    txts = cols.get("texts") or {}
    txt_c = txts.get("c") or []
    txt_t = txts.get("t") or []
    txt_a = txts.get("a") or []
    txt_l = txts.get("l") or []
    txt_h = txts.get("h") or []
    txt_sub = _unpack_bool_rle(txts.get("sub") or [], len(txt_l))
    txt_o = txts.get("o") or {}

    cursors = [0, 0, 0, 0, 0, 0]
    poly_pt_cur = 0
    sol_pt_cur = 0
    primitives: list[dict[str, Any]] = []
    first_prim_by_h: dict[str, dict[str, Any]] = {}

    for r_idx in range(0, len(runs) - 1, 2):
        code = int(runs[r_idx])
        cnt = int(runs[r_idx + 1])
        for _ in range(cnt):
            idx = cursors[code]
            cursors[code] += 1
            if code == 0:
                base = idx * 4
                h_s = handle_table[segs_h[idx]]
                p: dict[str, Any] = {
                    "k": "seg",
                    "h": h_s,
                    "l": layer_table[segs_l[idx]],
                    "d": [segs_c[base], segs_c[base + 1], segs_c[base + 2], segs_c[base + 3]],
                }
                if segs_sub[idx]:
                    p["sub"] = True
                ovr = segs_o.get(str(idx))
                if ovr:
                    p.update(ovr)
            elif code == 1:
                base = idx * 3
                h_s = handle_table[cir_h[idx]]
                p = {
                    "k": "circle",
                    "h": h_s,
                    "l": layer_table[cir_l[idx]],
                    "d": [cir_c[base], cir_c[base + 1], cir_c[base + 2]],
                }
                if cir_sub[idx]:
                    p["sub"] = True
                ovr = cir_o.get(str(idx))
                if ovr:
                    p.update(ovr)
            elif code == 2:
                base = idx * 5
                h_s = handle_table[arc_h[idx]]
                p = {
                    "k": "arc",
                    "h": h_s,
                    "l": layer_table[arc_l[idx]],
                    "d": [arc_c[base], arc_c[base + 1], arc_c[base + 2], arc_c[base + 3], arc_c[base + 4]],
                }
                if arc_sub[idx]:
                    p["sub"] = True
                ovr = arc_o.get(str(idx))
                if ovr:
                    p.update(ovr)
            elif code == 3:
                vn = int(poly_n[idx])
                pts = [[poly_c[poly_pt_cur + 2 * j], poly_c[poly_pt_cur + 2 * j + 1]] for j in range(vn)]
                poly_pt_cur += 2 * vn
                h_s = handle_table[poly_h[idx]]
                p = {
                    "k": "poly",
                    "h": h_s,
                    "l": layer_table[poly_l[idx]],
                    "pts": pts,
                    "c": bool(poly_cl[idx]),
                }
                if poly_sub[idx]:
                    p["sub"] = True
                ovr = poly_o.get(str(idx))
                if ovr:
                    p.update(ovr)
            elif code == 4:
                vn = int(sol_n[idx])
                pts = [[sol_c[sol_pt_cur + 2 * j], sol_c[sol_pt_cur + 2 * j + 1]] for j in range(vn)]
                sol_pt_cur += 2 * vn
                h_s = handle_table[sol_h[idx]]
                p = {
                    "k": "solid",
                    "h": h_s,
                    "l": layer_table[sol_l[idx]],
                    "pts": pts,
                }
                if sol_sub[idx]:
                    p["sub"] = True
                ovr = sol_o.get(str(idx))
                if ovr:
                    p.update(ovr)
            else:
                base = idx * 4
                h_s = handle_table[txt_h[idx]]
                p = {
                    "k": "text",
                    "h": h_s,
                    "l": layer_table[txt_l[idx]],
                    "x": txt_c[base],
                    "y": txt_c[base + 1],
                    "s": txt_c[base + 2],
                    "r": txt_c[base + 3],
                    "t": txt_t[idx],
                }
                al = txt_a[idx] if idx < len(txt_a) else ""
                if al:
                    p["a"] = al
                if txt_sub[idx]:
                    p["sub"] = True
                ovr = txt_o.get(str(idx))
                if ovr:
                    p.update(ovr)

            if h_s and h_s not in first_prim_by_h:
                first_prim_by_h[h_s] = p
            primitives.append(p)

    mcols = scene.get("meta_columns") or {}
    meta_t = mcols.get("t") or []
    meta_l = mcols.get("l") or []
    ro_set = set(mcols.get("ro") or ())
    dyn_set = set(mcols.get("dyn") or ())
    dimtypes = mcols.get("dimtype") or {}
    desc_ovr = mcols.get("desc") or {}

    entities_meta: dict[str, dict[str, Any]] = {}
    for m_idx in range(len(meta_t)):
        mh = handle_table[m_idx]
        dt_s = type_table[meta_t[m_idx]]
        desc_s = desc_ovr.get(str(m_idx))
        if desc_s is None:
            desc_s = _default_desc_from_prim(dt_s, first_prim_by_h.get(mh))
        entry: dict[str, Any] = {
            "t": dt_s,
            "l": layer_table[meta_l[m_idx]],
            "ro": m_idx in ro_set,
            "dyn": m_idx in dyn_set,
            "desc": desc_s,
        }
        if str(m_idx) in dimtypes:
            entry["dimtype"] = int(dimtypes[str(m_idx)])
        entities_meta[mh] = entry

    unpacked = {
        k: v
        for k, v in scene.items()
        if k not in {"columns", "meta_columns", "layer_table", "handle_table", "type_table", "stream_runs", "encoding"}
    }
    unpacked["schema_version"] = VECTOR_SCENE_V1_SCHEMA
    unpacked["entities_meta"] = entities_meta
    unpacked["primitives"] = primitives
    return unpacked


def extract_dxf_vector_scene(
    dxf_path: Path,
    *,
    sha256: str | None = None,
    layout_name: str | None = None,
    allowed_xref_roots: tuple[Path, ...] = (),
    primitive_limit: int = _SCENE_PRIMITIVE_LIMIT,
    xref_validator: Callable[[Path], Any] | None = None,
    plot_only: bool = False,
    doc: Any | None = None,
    encoding: Literal["object", "columnar"] = "object",
    plot_style: str = "default",
    use_cache: bool = True,
    scene_cache: SceneCache | None = None,
    include_entity_meta: bool = True,
) -> dict[str, Any]:
    """Read a DXF and return layer metadata, millimetre extents, entity metadata, and interactive vector primitives."""
    if encoding not in {"object", "columnar"}:
        raise ValueError(f"Unsupported vector scene encoding: {encoding!r}")
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached
    from cad_skill_core.revision.dwg_ecosystem import (
        extract_paperspace_viewports,
        inspect_dwg_ecosystem,
        is_dynamic_block_insert,
        is_xref_insert,
        project_modelspace_primitives_through_viewport,
        resolve_safe_xref_dxf_path,
    )

    resolved = Path(dxf_path).resolve(strict=True)
    file_sha = sha256 or (sha256_file(resolved) if doc is None else "")
    req_layout_norm = (layout_name or "Model").strip() or "Model"
    eff_plot_style_key = f"{plot_style or 'default'}|plot_only" if plot_only else str(plot_style or "default")
    active_cache = scene_cache if scene_cache is not None else DEFAULT_SCENE_CACHE
    cacheable = (
        use_cache
        and include_entity_meta
        and doc is None
        and primitive_limit == _SCENE_PRIMITIVE_LIMIT
        and bool(file_sha)
    )
    if cacheable:
        known_xref_specs = active_cache.get_host_xref_specs(file_sha)
        if known_xref_specs is not None:
            xref_digests_pre: list[tuple[str, str]] = []
            for xr_raw in known_xref_specs:
                xr_cand = resolve_safe_xref_dxf_path(xr_raw, resolved, allowed_xref_roots)
                if xr_cand is not None and depth_guard_ok(resolved, xr_cand):
                    _validate_xref_safety(xr_cand, xref_validator=xref_validator)
                    try:
                        xr_sha_c = sha256_file(xr_cand)
                    except Exception:
                        xr_sha_c = "<unreadable>"
                    xref_digests_pre.append((xr_raw, xr_sha_c))
                else:
                    xref_digests_pre.append((xr_raw, "<unresolved>"))
            cached_hit = active_cache.get(
                (file_sha, tuple(xref_digests_pre), req_layout_norm, eff_plot_style_key),
                dxf_path=resolved,
                encoding=encoding,
            )
            if cached_hit is not None:
                return cached_hit
        else:
            active_cache.record_miss()

    doc = doc if doc is not None else read_dxf_readonly_cached(resolved)
    doc_insunits = int(doc.header.get("$INSUNITS", 4))
    min_text_h = _min_text_height_for_units(doc_insunits)
    msp = doc.modelspace()
    eco_info = inspect_dwg_ecosystem(doc, host_dxf_path=resolved, allowed_xref_roots=allowed_xref_roots)

    try:
        ordered_layout_names = [str(n) for n in doc.layout_names_in_taborder() if str(n)]
    except Exception:
        ordered_layout_names = []
    available_layouts: list[str] = ["Model"]
    for ln_cand in (*ordered_layout_names, *(str(lyt.name) for lyt in doc.layouts if str(lyt.name))):
        if ln_cand != "Model" and ln_cand not in available_layouts:
            available_layouts.append(ln_cand)

    layer_defs: dict[str, dict[str, Any]] = {}
    layer_canon_ci: dict[str, str] = {}
    layer_vis_ci: dict[str, bool] = {}
    layer_plot_ci: dict[str, bool] = {}
    for lyr in doc.layers:
        lname = str(lyr.dxf.name)
        aci = int(lyr.color)
        dark_hex, light_hex = _aci_colors(aci)
        ltype = str(lyr.dxf.get("linetype", "CONTINUOUS")).upper()
        raw_lw = int(lyr.dxf.get("lineweight", -3) if lyr.dxf.hasattr("lineweight") else -3)
        lw_mm = _resolve_layer_lineweight_mm(lname, raw_lw)
        is_off = bool(lyr.is_off())
        is_frozen = bool(lyr.is_frozen())
        raw_plot = int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1)
        is_vis = (not is_off) and (not is_frozen)
        is_plot = is_vis and (raw_plot != 0) and (lname.strip().upper() != "DEFPOINTS")
        layer_canon_ci[lname.casefold()] = lname
        layer_vis_ci[lname.casefold()] = is_vis
        layer_plot_ci[lname.casefold()] = is_plot
        layer_defs[lname] = {
            "name": lname,
            "aci": aci,
            "aci_color": aci,
            "hex_dark": dark_hex,
            "hex_light": light_hex,
            "linetype": ltype,
            "lineweight_mm": lw_mm,
            "is_off": is_off,
            "is_frozen": is_frozen,
            "plot": is_plot,
            "plottable": is_plot,
            "count": 0,
        }

    def _host_layer_visible(ln: str) -> bool:
        return layer_vis_ci.get(str(ln or "0").casefold(), True)

    def _host_layer_plottable(ln: str) -> bool:
        s = str(ln or "0").strip()
        if s.upper() == "DEFPOINTS":
            return False
        return layer_plot_ci.get(s.casefold(), True)

    vis_fn = _host_layer_visible if plot_only else None
    plot_fn = _host_layer_plottable if plot_only else None

    def _record_layer_usage(items: list[dict[str, Any]]) -> None:
        for item in items:
            ln = item["l"]
            if ln not in layer_defs:
                canon_name = layer_canon_ci.get(ln.casefold())
                if canon_name and canon_name in layer_defs:
                    layer_defs[ln] = {**layer_defs[canon_name], "name": ln, "count": 0}
                else:
                    fb_aci = 8 if ln.startswith("XREF|") else 7
                    dh, lh = _aci_colors(fb_aci)
                    fb_plot = ln.split("|")[-1].strip().upper() != "DEFPOINTS"
                    layer_defs[ln] = {
                        "name": ln,
                        "aci": fb_aci,
                        "aci_color": fb_aci,
                        "hex_dark": dh,
                        "hex_light": lh,
                        "linetype": "CONTINUOUS",
                        "lineweight_mm": _resolve_layer_lineweight_mm(ln, -3),
                        "is_off": False,
                        "is_frozen": False,
                        "plot": fb_plot,
                        "plottable": fb_plot,
                        "count": 0,
                    }
            layer_defs[ln]["count"] += 1

    req_layout = (layout_name or "Model").strip() or "Model"
    if req_layout in doc.layouts and req_layout != "Model":
        target_layout = req_layout
    elif req_layout != "Model":
        ci_match = next((ln for ln in available_layouts if ln != "Model" and ln.casefold() == req_layout.casefold()), None)
        target_layout = ci_match if ci_match is not None else "Model"
    else:
        target_layout = "Model"
    ms_extract_limit = (
        primitive_limit
        if target_layout == "Model"
        else max(primitive_limit, min(60000, primitive_limit * 8))
    )

    ms_primitives: list[dict[str, Any]] = []
    xref_primitives: list[dict[str, Any]] = []
    xr_doc_cache: dict[Path, ezdxf.document.Drawing | None] = {}
    host_xref_raw_paths: set[str] = set()
    xref_digest_by_raw: dict[str, str] = {}
    entities_meta: dict[str, dict[str, Any]] = {}
    ms_preview_truncated = False

    def _build_entity_meta(ent: Any, layer_name: str) -> dict[str, Any]:
        is_proxy = ent.dxftype() == "ACAD_PROXY_ENTITY"
        is_dyn = is_dynamic_block_insert(doc, ent)
        desc = _describe_root_entity(ent)
        if is_proxy:
            desc = "自定义代理实体 (只读预览)"
        elif is_dyn:
            desc = f"动态块实例 ({ent.dxf.get('name', '*U')})"
        meta_entry: dict[str, Any] = {
            "t": ent.dxftype(),
            "l": layer_name,
            "ro": is_proxy,
            "dyn": is_dyn,
            "desc": desc,
        }
        if ent.dxftype() == "DIMENSION":
            meta_entry["dimtype"] = int(ent.dxf.get("dimtype", 0))
        return meta_entry

    _fast_line_special_keys = {"invisible", "lineweight", "color", "true_color", "linetype"}
    all_msp_simple_lines = True
    for root_ent in msp:
        etype_r = root_ent.dxftype()
        if etype_r == "MESH":
            continue
        if etype_r == "LINE":
            dxf_ns = root_ent.dxf
            raw_d = dxf_ns.__dict__.get("_dxfattribs")
            if isinstance(raw_d, dict) and not (raw_d.keys() & _fast_line_special_keys):
                root_handle = str(raw_d.get("handle", "")).upper()
                root_layer = str(raw_d.get("layer", "0") or "0")
                if plot_fn is None or plot_fn(root_layer):
                    if len(ms_primitives) >= ms_extract_limit:
                        ms_preview_truncated = True
                        break
                    s_pt = raw_d.get("start") or dxf_ns.start
                    e_pt = raw_d.get("end") or dxf_ns.end
                    ms_primitives.append(
                        {
                            "k": "seg",
                            "h": root_handle,
                            "l": root_layer,
                            "d": [
                                round(float(s_pt.x), 3),
                                round(float(s_pt.y), 3),
                                round(float(e_pt.x), 3),
                                round(float(e_pt.y), 3),
                            ],
                        }
                    )
                    if include_entity_meta and root_handle:
                        entities_meta[root_handle] = _build_entity_meta(root_ent, root_layer)
                continue
        else:
            all_msp_simple_lines = False
        root_handle = str(root_ent.dxf.get("handle", "")).upper()
        root_layer = str(root_ent.dxf.get("layer", "0") or "0")
        is_xr, xr_path = (is_xref_insert(doc, root_ent) if etype_r == "INSERT" else (False, None))
        if is_xr:
            if xr_path:
                host_xref_raw_paths.add(str(xr_path))
            if plot_only and (
                int(root_ent.dxf.get("invisible", 0) or 0) != 0 or not _host_layer_visible(root_layer)
            ):
                if xr_path and str(xr_path) not in xref_digest_by_raw:
                    xr_inv = resolve_safe_xref_dxf_path(xr_path, resolved, allowed_xref_roots)
                    if xr_inv is not None and depth_guard_ok(resolved, xr_inv):
                        _validate_xref_safety(xr_inv, xref_validator=xref_validator)
                        try:
                            xref_digest_by_raw[str(xr_path)] = sha256_file(xr_inv)
                        except Exception:
                            xref_digest_by_raw[str(xr_path)] = "<unreadable>"
                    else:
                        xref_digest_by_raw[str(xr_path)] = "<unresolved>"
                continue
            xr_file = resolve_safe_xref_dxf_path(xr_path, resolved, allowed_xref_roots)
            if xr_file is not None and depth_guard_ok(resolved, xr_file):
                if xr_file not in xr_doc_cache:
                    _validate_xref_safety(xr_file, xref_validator=xref_validator)
                    try:
                        xr_doc_cache[xr_file] = read_dxf_readonly_cached(xr_file)
                    except Exception:
                        xr_doc_cache[xr_file] = None
                if xr_path and str(xr_path) not in xref_digest_by_raw:
                    try:
                        xref_digest_by_raw[str(xr_path)] = sha256_file(xr_file)
                    except Exception:
                        xref_digest_by_raw[str(xr_path)] = "<unreadable>"
            elif xr_path and str(xr_path) not in xref_digest_by_raw:
                xref_digest_by_raw[str(xr_path)] = "<unresolved>"
            if xr_file is not None and depth_guard_ok(resolved, xr_file):
                xr_doc = xr_doc_cache[xr_file]
                if xr_doc is not None:
                    xr_vis_ci: dict[str, bool] = {}
                    xr_plot_ci: dict[str, bool] = {}
                    if plot_only:
                        for xlyr in xr_doc.layers:
                            xln = str(xlyr.dxf.name)
                            xv = (not bool(xlyr.is_off())) and (not bool(xlyr.is_frozen()))
                            xp = xv and (int(xlyr.dxf.get("plot", 1) if xlyr.dxf.hasattr("plot") else 1) != 0) and (
                                xln.strip().upper() != "DEFPOINTS"
                            )
                            xr_vis_ci[xln.casefold()] = xv
                            xr_plot_ci[xln.casefold()] = xp

                    def _xr_vis(ln_raw: str) -> bool:
                        base_ln = ln_raw.split("|")[-1]
                        return xr_vis_ci.get(base_ln.casefold(), True)

                    def _xr_plot(ln_raw: str) -> bool:
                        base_ln = ln_raw.split("|")[-1].strip()
                        if base_ln.upper() == "DEFPOINTS":
                            return False
                        if base_ln == "0" and not _host_layer_plottable(root_layer):
                            return False
                        return xr_plot_ci.get(base_ln.casefold(), True)

                    ins_pt = root_ent.dxf.insert
                    ix, iy = float(ins_pt.x), float(ins_pt.y)
                    sx = float(root_ent.dxf.get("xscale", 1.0) or 1.0)
                    sy = float(root_ent.dxf.get("yscale", 1.0) or 1.0)
                    rot_deg = float(root_ent.dxf.get("rotation", 0.0) or 0.0)
                    b_len = len(ms_primitives)
                    xr_min_text_h = _min_text_height_for_units(int(xr_doc.header.get("$INSUNITS", doc_insunits)))
                    xr_prefix = f"XREF|{xr_file.stem}"
                    for xlyr in xr_doc.layers:
                        xln = str(xlyr.dxf.name)
                        full_xln = f"{xr_prefix}|{xln}"
                        if full_xln not in layer_defs:
                            xaci = int(xlyr.color)
                            xdh, xlh = _aci_colors(xaci)
                            xltype = str(xlyr.dxf.get("linetype", "CONTINUOUS")).upper()
                            xraw_lw = int(xlyr.dxf.get("lineweight", -3) if xlyr.dxf.hasattr("lineweight") else -3)
                            x_is_off = bool(xlyr.is_off())
                            x_is_frozen = bool(xlyr.is_frozen())
                            x_raw_plot = int(xlyr.dxf.get("plot", 1) if xlyr.dxf.hasattr("plot") else 1)
                            x_plot = (not x_is_off) and (not x_is_frozen) and (x_raw_plot != 0) and (
                                xln.strip().upper() != "DEFPOINTS"
                            )
                            layer_defs[full_xln] = {
                                "name": full_xln,
                                "aci": xaci,
                                "aci_color": xaci,
                                "hex_dark": xdh,
                                "hex_light": xlh,
                                "linetype": xltype,
                                "lineweight_mm": _resolve_layer_lineweight_mm(xln, xraw_lw),
                                "is_off": x_is_off,
                                "is_frozen": x_is_frozen,
                                "plot": x_plot,
                                "plottable": x_plot,
                                "count": 0,
                            }
                    for xe in xr_doc.modelspace():
                        if xe.dxftype() == "MESH":
                            continue
                        remaining = ms_extract_limit - len(ms_primitives)
                        if remaining <= 0:
                            probe_out: list[dict[str, Any]] = []
                            _extract_primitive_items(
                                xe,
                                root_handle,
                                f"{xr_prefix}|{xe.dxf.get('layer', '0')}",
                                probe_out,
                                limit=1,
                                is_layer_visible=_xr_vis if plot_only else None,
                                is_layer_plottable=_xr_plot if plot_only else None,
                                min_text_h=xr_min_text_h,
                            )
                            if probe_out:
                                ms_preview_truncated = True
                                break
                            continue
                        sub_out: list[dict[str, Any]] = []
                        _extract_primitive_items(
                            xe,
                            root_handle,
                            f"{xr_prefix}|{xe.dxf.get('layer', '0')}",
                            sub_out,
                            limit=remaining + 1,
                            is_layer_visible=_xr_vis if plot_only else None,
                            is_layer_plottable=_xr_plot if plot_only else None,
                            min_text_h=xr_min_text_h,
                        )
                        if len(sub_out) > remaining:
                            ms_preview_truncated = True
                            sub_out = sub_out[:remaining]
                        xe_default_layer = str(xe.dxf.get("layer", "0") or "0")
                        for sp in sub_out:
                            raw_sp_l = str(sp.get("l") or xe_default_layer)
                            if not raw_sp_l.startswith(f"{xr_prefix}|"):
                                sp["l"] = f"{xr_prefix}|{raw_sp_l}"
                            _transform_xref_primitive(sp, ix, iy, sx, sy, rot_deg)
                            ms_primitives.append(sp)
                            xref_primitives.append(sp)
                        if ms_preview_truncated:
                            break
                    if len(ms_primitives) > b_len and root_handle:
                        entities_meta[root_handle] = {
                            "t": "XREF",
                            "l": root_layer,
                            "ro": True,
                            "desc": f"外部参照「{xr_file.name}」(只读挂载)",
                        }
                    if ms_preview_truncated:
                        break
            continue

        before_len = len(ms_primitives)
        _extract_primitive_items(
            root_ent,
            root_handle,
            root_layer,
            ms_primitives,
            limit=ms_extract_limit + 1,
            is_layer_visible=vis_fn,
            is_layer_plottable=plot_fn,
            min_text_h=min_text_h,
        )
        if len(ms_primitives) > ms_extract_limit:
            ms_preview_truncated = True
            ms_primitives.pop()
        added = len(ms_primitives) - before_len
        if include_entity_meta and added > 0 and root_handle:
            entities_meta[root_handle] = _build_entity_meta(root_ent, root_layer)

        if ms_preview_truncated:
            break

    paper_setup = resolve_layout_paper_setup_mm(doc, target_layout)
    if target_layout == "Model":
        preview_truncated = ms_preview_truncated
        primitives = ms_primitives
        _record_layer_usage(primitives)
        truncated_bounds = _primitive_bounds(primitives) if preview_truncated else None
        if truncated_bounds is not None:
            bounds_mm = truncated_bounds
        elif preview_truncated:
            bounds_mm = [0.0, 0.0, 420.0, 297.0]
        elif all_msp_simple_lines and not xref_primitives:
            prim_b = _primitive_bounds(primitives)
            bounds_mm = prim_b if prim_b is not None else [0.0, 0.0, 420.0, 297.0]
        elif plot_only:
            msp_plot_ents = [
                e
                for e in msp
                if e.dxftype() not in {"MESH", "INSERT"}
                and int(e.dxf.get("invisible", 0) or 0) == 0
                and _host_layer_plottable(str(e.dxf.get("layer", "0") or "0"))
            ]
            ext = bbox.extents(msp_plot_ents)
            prim_b = _primitive_bounds(primitives)
            cand_boxes: list[list[float]] = []
            if ext.has_data and ext.extmax.x > ext.extmin.x - 1e-6:
                cand_boxes.append(
                    [
                        round(float(ext.extmin.x), 3),
                        round(float(ext.extmin.y), 3),
                        round(float(ext.extmax.x), 3),
                        round(float(ext.extmax.y), 3),
                    ]
                )
            if prim_b is not None:
                cand_boxes.append(prim_b)
            if cand_boxes:
                bounds_mm = [
                    round(min(b[0] for b in cand_boxes), 3),
                    round(min(b[1] for b in cand_boxes), 3),
                    round(max(b[2] for b in cand_boxes), 3),
                    round(max(b[3] for b in cand_boxes), 3),
                ]
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]
        else:
            ext = bbox.extents(msp)
            xr_bounds = _primitive_bounds(xref_primitives) if xref_primitives else None
            if ext.has_data and ext.extmax.x > ext.extmin.x - 1e-6:
                bounds_mm = [
                    round(float(ext.extmin.x), 3),
                    round(float(ext.extmin.y), 3),
                    round(float(ext.extmax.x), 3),
                    round(float(ext.extmax.y), 3),
                ]
                if xr_bounds is not None:
                    bounds_mm = [
                        round(min(bounds_mm[0], xr_bounds[0]), 3),
                        round(min(bounds_mm[1], xr_bounds[1]), 3),
                        round(max(bounds_mm[2], xr_bounds[2]), 3),
                        round(max(bounds_mm[3], xr_bounds[3]), 3),
                    ]
            elif xr_bounds is not None:
                bounds_mm = xr_bounds
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]
    else:
        preview_truncated = False
        ps_layout = doc.layouts.get(target_layout)
        primitives = []
        for ps_ent in ps_layout:
            if ps_ent.dxftype() in {"VIEWPORT", "MESH"}:
                continue
            ph = str(ps_ent.dxf.get("handle", "")).upper()
            pl = str(ps_ent.dxf.get("layer", "0") or "0")
            before_ps = len(primitives)
            _extract_primitive_items(
                ps_ent,
                ph,
                pl,
                primitives,
                limit=primitive_limit + 1,
                is_layer_visible=vis_fn,
                is_layer_plottable=plot_fn,
                min_text_h=0.05,
            )
            if len(primitives) > primitive_limit:
                preview_truncated = True
                primitives.pop()
            if include_entity_meta and len(primitives) > before_ps and ph:
                entities_meta[ph] = _build_entity_meta(ps_ent, pl)
            if preview_truncated:
                break
        vps = extract_paperspace_viewports(doc, target_layout)
        if vps and ms_preview_truncated:
            preview_truncated = True
        for vp_info in vps:
            if len(primitives) >= primitive_limit:
                preview_truncated = True
                break
            cx0, cy0, cx1, cy1 = vp_info["paper_clip_box"]
            vp_layer_name = str(vp_info.get("layer", "0") or "0")
            if not plot_only or _host_layer_plottable(vp_layer_name):
                primitives.append(
                    {
                        "k": "poly",
                        "h": vp_info["handle"],
                        "l": vp_layer_name,
                        "vp_border": True,
                        "pts": [
                            [round(cx0, 3), round(cy0, 3)],
                            [round(cx1, 3), round(cy0, 3)],
                            [round(cx1, 3), round(cy1, 3)],
                            [round(cx0, 3), round(cy1, 3)],
                        ],
                        "c": True,
                    }
                )
            vp_frozen_ci = {str(fl).casefold() for fl in vp_info.get("frozen_layers", ())}
            vp_ms_source = (
                [p for p in ms_primitives if str(p.get("l", "0")).split("|")[-1].casefold() not in vp_frozen_ci]
                if vp_frozen_ci
                else ms_primitives
            )
            remaining = primitive_limit - len(primitives)
            if remaining <= 0:
                if project_modelspace_primitives_through_viewport(vp_ms_source, vp_info, limit=1):
                    preview_truncated = True
                break
            proj = project_modelspace_primitives_through_viewport(vp_ms_source, vp_info, limit=remaining + 1)
            if len(proj) > remaining:
                preview_truncated = True
                primitives.extend(proj[:remaining])
                break
            primitives.extend(proj)
        _record_layer_usage(primitives)
        if preview_truncated:
            tb = _primitive_bounds(primitives)
            if tb is not None:
                xs_b = [tb[0], tb[2]] + [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_b = [tb[1], tb[3]] + [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [round(min(xs_b), 3), round(min(ys_b), 3), round(max(xs_b), 3), round(max(ys_b), 3)]
            elif vps:
                xs_v = [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_v = [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [
                    round(min(xs_v) - 10.0, 3),
                    round(min(ys_v) - 10.0, 3),
                    round(max(xs_v) + 10.0, 3),
                    round(max(ys_v) + 10.0, 3),
                ]
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]
        else:
            ps_ents_for_ext = [
                e
                for e in ps_layout
                if e.dxftype() != "VIEWPORT"
                and (
                    not plot_only
                    or (
                        int(e.dxf.get("invisible", 0) or 0) == 0
                        and _host_layer_plottable(str(e.dxf.get("layer", "0") or "0"))
                    )
                )
            ]
            ps_ext = bbox.extents(ps_ents_for_ext)
            if ps_ext.has_data and ps_ext.extmax.x > ps_ext.extmin.x - 1e-6:
                xs_all = [float(ps_ext.extmin.x), float(ps_ext.extmax.x)]
                ys_all = [float(ps_ext.extmin.y), float(ps_ext.extmax.y)]
                for v in vps:
                    xs_all.extend([v["paper_clip_box"][0], v["paper_clip_box"][2]])
                    ys_all.extend([v["paper_clip_box"][1], v["paper_clip_box"][3]])
                bounds_mm = [
                    round(min(xs_all), 3),
                    round(min(ys_all), 3),
                    round(max(xs_all), 3),
                    round(max(ys_all), 3),
                ]
            elif vps:
                xs_v = [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_v = [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [
                    round(min(xs_v) - 10.0, 3),
                    round(min(ys_v) - 10.0, 3),
                    round(max(xs_v) + 10.0, 3),
                    round(max(ys_v) + 10.0, 3),
                ]
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]

    used_layers = [info for info in layer_defs.values() if info["count"] > 0]
    used_layers.sort(key=lambda item: (item["name"] == "FRAME", item["name"]))

    resolved_sha = file_sha or sha256_file(resolved)
    result_scene: dict[str, Any] = {
        "schema_version": VECTOR_SCENE_V1_SCHEMA,
        "dxf_name": resolved.name,
        "dxf_path": str(resolved),
        "sha256": resolved_sha,
        "units": int(doc.header.get("$INSUNITS", 4)),
        "active_layout": target_layout,
        "available_layouts": available_layouts,
        "paper_setup": paper_setup,
        "layouts": eco_info["layouts"],
        "ecosystem": eco_info,
        "bounds_mm": bounds_mm,
        "layers": used_layers,
        "entity_count": len(entities_meta),
        "entities_meta": entities_meta,
        "primitive_count": len(primitives),
        "preview_truncated": preview_truncated,
        "primitives": primitives,
    }
    packed_scene = pack_columnar_vector_scene(result_scene) if encoding == "columnar" else None
    if cacheable:
        # Ensure any remaining XREF specs (e.g. if ms_preview_truncated stopped early) are recorded
        for extra_ent in msp:
            if extra_ent.dxftype() == "INSERT":
                ex_xr, ex_p = is_xref_insert(doc, extra_ent)
                if ex_xr and ex_p:
                    s_ex = str(ex_p)
                    host_xref_raw_paths.add(s_ex)
                    if s_ex not in xref_digest_by_raw:
                        xr_extra = resolve_safe_xref_dxf_path(s_ex, resolved, allowed_xref_roots)
                        if xr_extra is not None and depth_guard_ok(resolved, xr_extra):
                            _validate_xref_safety(xr_extra, xref_validator=xref_validator)
                            try:
                                xref_digest_by_raw[s_ex] = sha256_file(xr_extra)
                            except Exception:
                                xref_digest_by_raw[s_ex] = "<unreadable>"
                        else:
                            xref_digest_by_raw[s_ex] = "<unresolved>"
        sorted_xref_specs = tuple(sorted(host_xref_raw_paths))
        xref_digests_tuple = tuple((s, xref_digest_by_raw.get(s, "<unresolved>")) for s in sorted_xref_specs)
        active_cache.set_host_xref_specs(resolved_sha, sorted_xref_specs)
        active_cache.put(
            (resolved_sha, xref_digests_tuple, req_layout_norm, eff_plot_style_key),
            result_scene,
            columnar_scene=packed_scene,
        )
        if target_layout != req_layout_norm:
            active_cache.put(
                (resolved_sha, xref_digests_tuple, target_layout, eff_plot_style_key),
                result_scene,
                columnar_scene=packed_scene,
            )
    if packed_scene is not None:
        return packed_scene
    return result_scene


def try_get_cached_dxf_vector_scene_json(
    dxf_path: Path,
    *,
    sha256: str | None = None,
    layout_name: str | None = None,
    allowed_xref_roots: tuple[Path, ...] = (),
    xref_validator: Callable[[Path], Any] | None = None,
    encoding: Literal["object", "columnar"] = "object",
    plot_style: str = "default",
    scene_cache: SceneCache | None = None,
) -> str | None:
    """Fast composite-XREF content-addressed hot-hit lookup returning pre-serialized JSON string (`< 0.3 ms`)."""
    if encoding not in {"object", "columnar"}:
        raise ValueError(f"Unsupported vector scene encoding: {encoding!r}")
    from cad_skill_core.revision.dwg_ecosystem import resolve_safe_xref_dxf_path

    resolved = Path(dxf_path).resolve(strict=True)
    file_sha = sha256 or sha256_file(resolved)
    active_cache = scene_cache if scene_cache is not None else DEFAULT_SCENE_CACHE
    known_xref_specs = active_cache.get_host_xref_specs(file_sha)
    if known_xref_specs is None:
        return None
    xref_digests_pre: list[tuple[str, str]] = []
    for xr_raw in known_xref_specs:
        xr_cand = resolve_safe_xref_dxf_path(xr_raw, resolved, allowed_xref_roots)
        if xr_cand is not None and depth_guard_ok(resolved, xr_cand):
            _validate_xref_safety(xr_cand, xref_validator=xref_validator)
            try:
                xr_sha_c = sha256_file(xr_cand)
            except Exception:
                xr_sha_c = "<unreadable>"
            xref_digests_pre.append((xr_raw, xr_sha_c))
        else:
            xref_digests_pre.append((xr_raw, "<unresolved>"))
    req_layout_norm = (layout_name or "Model").strip() or "Model"
    eff_plot_style_key = str(plot_style or "default")
    return active_cache.get_raw_json(
        (file_sha, tuple(xref_digests_pre), req_layout_norm, eff_plot_style_key),
        dxf_path=resolved,
        encoding=encoding,
    )


def _snapshot_block_tree(
    doc: ezdxf.document.Drawing,
    block_name: str,
    cache: dict[str, list[Any]],
    seen: set[str] | None = None,
) -> list[Any]:
    """Recursively snapshot entity tags of a referenced block definition (excluding volatile handles)."""
    if not block_name:
        return []
    key = block_name.casefold()
    if key in cache:
        return cache[key]
    visited = set(seen or ())
    if key in visited or block_name not in doc.blocks:
        return []
    visited.add(key)
    blk = doc.blocks.get(block_name)
    if blk is None:
        return []
    items: list[Any] = []
    for child in blk:
        if not child.is_alive:
            continue
        tags = [
            [tag.code, _plain(tag.value)]
            for tag in TagCollector.dxftags(child)
            if tag.code not in {5, 330}
        ]
        nested: list[Any] = []
        if child.dxftype() == "INSERT":
            nested = _snapshot_block_tree(doc, str(child.dxf.get("name", "")), cache, visited)
        elif child.dxftype() == "DIMENSION":
            nested = _snapshot_block_tree(doc, str(child.dxf.get("geometry", "")), cache, visited)
        items.append([child.dxftype(), tags, nested])
    cache[key] = items
    return items


def _referenced_block_signature(
    doc: ezdxf.document.Drawing,
    ent: Any,
    cache: dict[str, list[Any]],
) -> list[Any]:
    dt = ent.dxftype()
    if dt == "INSERT":
        return _snapshot_block_tree(doc, str(ent.dxf.get("name", "")), cache)
    if dt == "DIMENSION":
        return _snapshot_block_tree(doc, str(ent.dxf.get("geometry", "")), cache)
    return []


def compute_dxf_vector_diff(
    before_dxf_path: Path | str,
    after_dxf_path: Path | str,
    *,
    tolerance: float = 1e-4,
) -> dict[str, Any]:
    """Compute handle-level & vector-primitive red/green overlay diff between two DXF files (including referenced block edits)."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    before_resolved = Path(before_dxf_path).expanduser().resolve(strict=True)
    after_resolved = Path(after_dxf_path).expanduser().resolve(strict=True)

    before_doc = read_dxf_readonly_cached(before_resolved)
    after_doc = read_dxf_readonly_cached(after_resolved)

    before_snap = {k.upper(): v for k, v in snapshot_modelspace(before_doc).items()}
    after_snap = {k.upper(): v for k, v in snapshot_modelspace(after_doc).items()}

    before_ents = {str(e.dxf.handle).upper(): e for e in before_doc.modelspace() if e.is_alive}
    after_ents = {str(e.dxf.handle).upper(): e for e in after_doc.modelspace() if e.is_alive}

    before_blk_cache: dict[str, list[Any]] = {}
    after_blk_cache: dict[str, list[Any]] = {}

    added_handles = sorted(h for h in after_snap if h not in before_snap)
    deleted_handles = sorted(h for h in before_snap if h not in after_snap)
    modified_handles = sorted(
        h
        for h in (before_snap.keys() & after_snap.keys())
        if (
            not values_close(before_snap[h], after_snap[h], tolerance)
            or not values_close(
                _referenced_block_signature(before_doc, before_ents[h], before_blk_cache),
                _referenced_block_signature(after_doc, after_ents[h], after_blk_cache),
                tolerance,
            )
        )
    )
    untouched_count = len(before_snap.keys() & after_snap.keys()) - len(modified_handles)

    before_min_h = _min_text_height_for_units(int(before_doc.header.get("$INSUNITS", 4)))
    after_min_h = _min_text_height_for_units(int(after_doc.header.get("$INSUNITS", 4)))
    ghost_before_primitives: list[dict[str, Any]] = []
    for h in (*deleted_handles, *modified_handles):
        ent = before_ents.get(h)
        if ent is None or ent.dxftype() == "MESH":
            continue
        _extract_primitive_items(
            ent, h, str(ent.dxf.get("layer", "0") or "0"), ghost_before_primitives, min_text_h=before_min_h
        )

    preview_after_primitives: list[dict[str, Any]] = []
    for h in (*added_handles, *modified_handles):
        ent = after_ents.get(h)
        if ent is None or ent.dxftype() == "MESH":
            continue
        _extract_primitive_items(
            ent, h, str(ent.dxf.get("layer", "0") or "0"), preview_after_primitives, min_text_h=after_min_h
        )

    impact_bounds_mm = _primitive_bounds([*ghost_before_primitives, *preview_after_primitives])

    change_items: list[dict[str, Any]] = []
    for h in modified_handles:
        b_ent, a_ent = before_ents.get(h), after_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "modified",
                "dxftype": a_ent.dxftype() if a_ent is not None else (b_ent.dxftype() if b_ent is not None else ""),
                "layer": str(a_ent.dxf.get("layer", "0")) if a_ent is not None else "0",
                "before_desc": _describe_root_entity(b_ent) if b_ent is not None else "",
                "after_desc": _describe_root_entity(a_ent) if a_ent is not None else "",
            }
        )
    for h in added_handles:
        a_ent = after_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "added",
                "dxftype": a_ent.dxftype() if a_ent is not None else "",
                "layer": str(a_ent.dxf.get("layer", "0")) if a_ent is not None else "0",
                "before_desc": "",
                "after_desc": _describe_root_entity(a_ent) if a_ent is not None else "",
            }
        )
    for h in deleted_handles:
        b_ent = before_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "deleted",
                "dxftype": b_ent.dxftype() if b_ent is not None else "",
                "layer": str(b_ent.dxf.get("layer", "0")) if b_ent is not None else "0",
                "before_desc": _describe_root_entity(b_ent) if b_ent is not None else "",
                "after_desc": "",
            }
        )

    return {
        "before_dxf": str(before_resolved),
        "after_dxf": str(after_resolved),
        "before_sha256": sha256_file(before_resolved),
        "after_sha256": sha256_file(after_resolved),
        "summary": {
            "added": len(added_handles),
            "deleted": len(deleted_handles),
            "modified": len(modified_handles),
            "untouched": untouched_count,
            "total_changed": len(added_handles) + len(deleted_handles) + len(modified_handles),
        },
        "added_handles": added_handles,
        "deleted_handles": deleted_handles,
        "modified_handles": modified_handles,
        "ghost_before_primitives": ghost_before_primitives,
        "preview_after_primitives": preview_after_primitives,
        "impact_bounds_mm": impact_bounds_mm,
        "changes": change_items,
    }


SCENE_PATCH_SCHEMA = "cad-scene-patch/v1"


def compute_vector_scene_patch(
    before_scene: dict[str, Any],
    after_scene: dict[str, Any],
) -> dict[str, Any]:
    """Compute a compact handle-level incremental delta (`cad-scene-patch/v1`) between two Studio 2D vector scenes.

    Only emits `upserted_primitives` (all primitives of added or modified handles), `deleted_handles`,
    updated `bounds` / `bounds_mm`, and `entity_count` delta (>90% smaller than full scene payloads).
    """
    before_scene = unpack_columnar_vector_scene(before_scene)
    after_scene = unpack_columnar_vector_scene(after_scene)
    before_prims: list[dict[str, Any]] = list(before_scene.get("primitives") or [])
    after_prims: list[dict[str, Any]] = list(after_scene.get("primitives") or [])
    before_meta: dict[str, Any] = dict(before_scene.get("entities_meta") or {})
    after_meta: dict[str, Any] = dict(after_scene.get("entities_meta") or {})

    before_by_h: dict[str, list[dict[str, Any]]] = {}
    for p in before_prims:
        h = str(p.get("h") or "")
        before_by_h.setdefault(h, []).append(p)

    after_by_h: dict[str, list[dict[str, Any]]] = {}
    after_handle_order: list[str] = []
    for p in after_prims:
        h = str(p.get("h") or "")
        if h not in after_by_h:
            after_by_h[h] = []
            if h:
                after_handle_order.append(h)
        after_by_h[h].append(p)
    for h in after_meta:
        if h and h not in after_by_h:
            after_handle_order.append(h)

    all_before_handles = {h for h in before_by_h if h} | {str(h) for h in before_meta if h}
    all_after_handles = {h for h in after_by_h if h} | {str(h) for h in after_meta if h}

    deleted_handles = sorted(all_before_handles - all_after_handles)
    upserted_handles: list[str] = []
    for h in after_handle_order:
        if (
            h not in all_before_handles
            or before_by_h.get(h) != after_by_h.get(h)
            or before_meta.get(h) != after_meta.get(h)
        ):
            upserted_handles.append(h)

    upserted_set = set(upserted_handles)
    upserted_primitives = [p for p in after_prims if str(p.get("h") or "") in upserted_set]
    upserted_entities_meta = {h: after_meta[h] for h in upserted_handles if h in after_meta}

    before_layers_by_name = {str(l.get("name")): l for l in (before_scene.get("layers") or []) if isinstance(l, dict)}
    upserted_layers = [
        lyr
        for lyr in (after_scene.get("layers") or [])
        if isinstance(lyr, dict) and before_layers_by_name.get(str(lyr.get("name"))) != lyr
    ]

    after_bounds = list(after_scene.get("bounds_mm") or [0.0, 0.0, 420.0, 297.0])
    before_ent_cnt = int(before_scene.get("entity_count", len(before_meta)))
    after_ent_cnt = int(after_scene.get("entity_count", len(after_meta)))
    before_prim_cnt = int(before_scene.get("primitive_count", len(before_prims)))
    after_prim_cnt = int(after_scene.get("primitive_count", len(after_prims)))

    return {
        "schema": SCENE_PATCH_SCHEMA,
        "base_sha256": before_scene.get("sha256"),
        "target_sha256": after_scene.get("sha256"),
        "dxf_path": after_scene.get("dxf_path"),
        "dxf_name": after_scene.get("dxf_name"),
        "active_layout": after_scene.get("active_layout", "Model"),
        "upserted_handles": upserted_handles,
        "upserted_primitives": upserted_primitives,
        "deleted_handles": deleted_handles,
        "upserted_entities_meta": upserted_entities_meta,
        "upserted_layers": upserted_layers,
        "bounds": after_bounds,
        "bounds_mm": after_bounds,
        "entity_count": after_ent_cnt,
        "entity_count_delta": after_ent_cnt - before_ent_cnt,
        "primitive_count": after_prim_cnt,
        "primitive_count_delta": after_prim_cnt - before_prim_cnt,
    }


def compute_inverse_scene_patch(
    before_scene: dict[str, Any],
    after_scene: dict[str, Any],
) -> dict[str, Any]:
    """Compute the exact inverse `cad-scene-patch/v1` (`after_scene -> before_scene`) for `<30 ms` delta undo/rollback."""
    return compute_vector_scene_patch(after_scene, before_scene)


def apply_vector_scene_patch(
    base_scene: dict[str, Any],
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Apply a `cad-scene-patch/v1` handle delta to `base_scene`, returning a new scene dict."""
    if not isinstance(patch, dict) or patch.get("schema") != SCENE_PATCH_SCHEMA:
        raise ValueError(f"Invalid scene patch schema: {patch.get('schema') if isinstance(patch, dict) else None!r}")
    base = unpack_columnar_vector_scene(base_scene)
    base_sha = base.get("sha256")
    patch_base_sha = patch.get("base_sha256")
    if base_sha and patch_base_sha and str(base_sha) != str(patch_base_sha):
        raise ValueError(f"Scene patch base_sha256 mismatch ({patch_base_sha} != {base_sha})")
    base_layout_raw = base.get("active_layout")
    patch_layout_raw = patch.get("active_layout")
    if base_layout_raw is not None and patch_layout_raw is not None:
        base_l = str(base_layout_raw).strip() or "Model"
        patch_l = str(patch_layout_raw).strip() or "Model"
        if base_l != patch_l:
            raise ValueError(f"Scene patch active_layout mismatch ({patch_l!r} != {base_l!r})")

    del_set = {str(h) for h in (patch.get("deleted_handles") or []) if h}
    ups_set = {str(h) for h in (patch.get("upserted_handles") or []) if h}
    upserted_prims: list[dict[str, Any]] = list(patch.get("upserted_primitives") or [])
    ups_by_h: dict[str, list[dict[str, Any]]] = {}
    for up in upserted_prims:
        h = str(up.get("h") or "")
        if h:
            ups_set.add(h)
            ups_by_h.setdefault(h, []).append(up)

    next_prims: list[dict[str, Any]] = []
    inserted: set[str] = set()
    for prim in base.get("primitives") or []:
        h = str(prim.get("h") or "")
        if h and h in del_set:
            continue
        if h and h in ups_set:
            if h not in inserted:
                inserted.add(h)
                next_prims.extend(ups_by_h.get(h, ()))
            continue
        next_prims.append(prim)

    for up in upserted_prims:
        h = str(up.get("h") or "")
        if not h:
            next_prims.append(up)
        elif h not in inserted:
            inserted.add(h)
            next_prims.extend(ups_by_h.get(h, ()))

    next_meta = dict(base.get("entities_meta") or {})
    for dh in del_set:
        next_meta.pop(dh, None)
    if isinstance(patch.get("upserted_entities_meta"), dict):
        next_meta.update(patch["upserted_entities_meta"])

    next_layers = [dict(l) for l in (base.get("layers") or []) if isinstance(l, dict)]
    lyr_idx = {str(l.get("name")): i for i, l in enumerate(next_layers)}
    for ul in patch.get("upserted_layers") or []:
        if isinstance(ul, dict) and ul.get("name") is not None:
            nm = str(ul["name"])
            if nm in lyr_idx:
                next_layers[lyr_idx[nm]] = dict(ul)
            else:
                lyr_idx[nm] = len(next_layers)
                next_layers.append(dict(ul))

    out = dict(base)
    out["primitives"] = next_prims
    out["entities_meta"] = next_meta
    out["layers"] = next_layers
    if patch.get("target_sha256"):
        out["sha256"] = patch["target_sha256"]
    if patch.get("dxf_path"):
        out["dxf_path"] = patch["dxf_path"]
    if patch.get("dxf_name"):
        out["dxf_name"] = patch["dxf_name"]
    if isinstance(patch.get("bounds_mm"), list) and len(patch["bounds_mm"]) == 4:
        out["bounds_mm"] = list(patch["bounds_mm"])
    out["entity_count"] = int(patch.get("entity_count", len(next_meta)))
    out["primitive_count"] = int(patch.get("primitive_count", len(next_prims)))
    return out

