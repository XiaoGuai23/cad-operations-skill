"""Context-aware semantic preprocessor & optional anti-hallucination LLM adapter.

Bridges non-standard engineering documents (transposed multi-column tables, unit-in-header grids,
"同上" continuation cells, Chinese numerals, colloquial workshop phrasing) and live-canvas spatial/delta
references ("把最左边最大的孔扩大 4 毫米") into deterministic, provenance-linked CAD specifications & revisions.
"""

from __future__ import annotations

import json
from math import hypot
import os
import re
from typing import Any, Sequence
import urllib.request

from .models import SourceFragment

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000}

_CN_COUNT_TOKEN_RE = re.compile(
    r"(?<![一二三四五六七八九十百零IⅠⅡⅢ#第图])"
    r"(?P<cn>[一二两俩三四五六七八九十百零]{1,6})"
    r"(?=\s*(?:个|处|孔|眼|齿|段|阶|排|组|只|均布|×|x|X|毫米|厘米|公分|mm|cm))"
)

_UNIT_IN_HEADER_RE = re.compile(r"[（(\[/]\s*(mm|cm|m|毫米|厘米|公分|米)\s*[）)\]]?", re.IGNORECASE)

_PARAM_HEADER_KEYWORDS = (
    "外径",
    "内径",
    "通径",
    "通孔",
    "中孔",
    "孔径",
    "内孔",
    "壁厚",
    "厚度",
    "法兰厚",
    "总高",
    "高度",
    "长度",
    "总长",
    "宽度",
    "深度",
    "中心圆",
    "分布圆",
    "节圆",
    "孔距",
    "孔数",
    "螺栓孔",
    "安装孔",
    "模数",
    "齿数",
    "齿宽",
    "圆角",
    "倒角",
    "槽长",
    "槽宽",
    "粗糙度",
    "材料",
    "材质",
    "outer diameter",
    "bore",
    "thickness",
    "width",
    "height",
    "depth",
    "pcd",
    "bcd",
    "holes",
    "module",
    "teeth",
)


def parse_chinese_int(text: str) -> int | None:
    """Convert a Chinese integer token (`六` -> 6, `十二` -> 12, `二十四` -> 24, `一百二十` -> 120)."""
    s = text.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    cur = 0
    for ch in s:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            u = _CN_UNITS[ch]
            total += (cur if cur > 0 else 1) * u
            cur = 0
        else:
            return None
    return total + cur


def normalize_chinese_numerals_in_text(text: str) -> str:
    """Normalize Chinese quantity/dimension numerals (`六个` -> `6个`, `二十四齿` -> `24齿`) safely."""

    def _repl(m: re.Match[str]) -> str:
        val = parse_chinese_int(m.group("cn"))
        return str(val) if val is not None and val > 0 else m.group(0)

    out = _CN_COUNT_TOKEN_RE.sub(_repl, text)
    # Normalize explicit `cm` / `厘米` / `公分` inline measurements to `mm` while preserving text meaning
    def _unit_to_mm(mu: re.Match[str]) -> str:
        num = float(mu.group("num"))
        unit = mu.group("u").lower()
        mm_val = num * 10.0 if unit in {"cm", "厘米", "公分"} else num * 1000.0
        mm_str = f"{int(round(mm_val))}" if abs(mm_val - round(mm_val)) < 1e-6 else f"{mm_val:g}"
        return f"{mm_str}mm"

    out = re.sub(
        r"(?<![A-Za-z0-9.])(?P<num>\d+(?:\.\d+)?)\s*(?P<u>厘米|公分|cm)(?![A-Za-z])",
        _unit_to_mm,
        out,
        flags=re.IGNORECASE,
    )
    return out


def normalize_colloquial_mechanical_clauses(text: str) -> str:
    """Translate common workshop colloquialisms into explicit engineering phrases without inventing values."""
    s = normalize_chinese_numerals_in_text(text)
    # e.g. "外圈180" -> "外径 180", "里圈80" / "中间掏个80的通孔" -> "内孔径 80"
    s = re.sub(r"外圈(?:直径)?\s*(?:为|是)?\s*(⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)", r"外径 \2", s)
    s = re.sub(
        r"(?:里圈|内圈|中间掏个?|中心开个?)\s*(?:直径)?\s*(⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)(?!\s*(?:个|处|×|x|X|\*))\s*(?:的)?(?:通孔|内孔|圆孔|孔)?",
        r"内径 \2",
        s,
    )
    # e.g. "一圈打6个14的眼儿" / "盘面均布6个直径14毫米沉头眼" -> "螺栓孔 6×⌀14" (strictly count >= 2, never single center hole!)
    s = re.sub(
        r"(?<!中间)(?<!中心)(?<!中央)(?:盘面|法兰面|四周|一圈|圆周|周向)(?:均匀|均布|打|开|钻)?\s*([2-9]|\d{2,})\s*(?:个|处)\s*(?:直径|⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*(?:的)?(?:沉头孔|沉头眼|通孔|螺栓孔|安装孔|眼儿|眼|圆孔|孔)",
        r"螺栓孔 \1×⌀\2",
        s,
    )
    s = re.sub(
        r"(?<!中间)(?<!中心)(?<!中央)(?:均匀|均布)\s*([2-9]|\d{2,})\s*(?:个|处)\s*(?:直径|⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*(?:的)?(?:沉头孔|沉头眼|通孔|螺栓孔|安装孔|眼儿|眼|圆孔|孔)",
        r"螺栓孔 \1×⌀\2",
        s,
    )
    # e.g. "板厚12" / "盘厚22"
    s = re.sub(r"(?:板厚|盘厚|片厚)\s*(?:为|是)?\s*(\d+(?:\.\d+)?)", r"厚度 \1", s)
    return s


def _unit_scale_from_header(header_cell: str) -> float:
    m = _UNIT_IN_HEADER_RE.search(header_cell)
    if not m:
        return 1.0
    u = m.group(1).lower()
    if u in {"cm", "厘米", "公分"}:
        return 10.0
    if u in {"m", "米"}:
        return 1000.0
    return 1.0


def _scale_cell_value_if_unit_in_header(raw_val: str, scale: float) -> str:
    if abs(scale - 1.0) < 1e-9:
        return raw_val
    # Only scale bare numeric tokens when cell does not already specify its own unit
    if re.search(r"(?:mm|cm|m|毫米|厘米|米)", raw_val, re.IGNORECASE):
        return raw_val
    m_num = re.fullmatch(r"([⌀Φφ]?\s*)([+-]?\d+(?:\.\d+)?)(\s*(?:±\s*\d+(?:\.\d+)?)?)", raw_val.strip())
    if not m_num:
        return raw_val
    scaled = float(m_num.group(2)) * scale
    s_txt = f"{int(round(scaled))}" if abs(scaled - round(scaled)) < 1e-6 else f"{scaled:g}"
    return f"{m_num.group(1)}{s_txt} mm{m_num.group(3)}"


def normalize_fragments_for_semantic_compilation(
    fragments: Sequence[SourceFragment],
) -> list[SourceFragment]:
    """Expand multi-column horizontal tables, `"同上"` continuation cells, units-in-headers, and colloquialisms.

    Preserves every original fragment's `id`, `file`, `locator`, and `confidence` so provenance links remain
    100% verifiable against the source files.
    """
    expanded: list[SourceFragment] = []
    active_table_headers: list[str] | None = None
    prev_row_cells: list[str] | None = None

    for frag in fragments:
        norm_txt = normalize_colloquial_mechanical_clauses(frag.text)
        stripped = norm_txt.strip()
        if "|" in stripped:
            raw_cols = [c.strip() for c in stripped.split("|")]
            # Drop leading/trailing empty cells from Markdown `| a | b |` syntax
            if raw_cols and raw_cols[0] == "":
                raw_cols = raw_cols[1:]
            if raw_cols and raw_cols[-1] == "":
                raw_cols = raw_cols[:-1]

            # Skip Markdown separator rows like `|---|---|`
            if raw_cols and all(re.fullmatch(r"[:\-]+", c) for c in raw_cols if c):
                continue

            # Detect horizontal multi-column parameter table header (`>= 3` parameter columns without digits)
            param_hits = sum(
                1
                for c in raw_cols
                if any(k in c.lower() for k in _PARAM_HEADER_KEYWORDS) and not re.search(r"\d", _UNIT_IN_HEADER_RE.sub("", c))
            )
            is_bom_hdr = any(h in " ".join(raw_cols).lower() for h in ("序号", "零件名称", "数量", "qty", "part name"))
            if not is_bom_hdr and len(raw_cols) >= 3 and param_hits >= 2:
                active_table_headers = raw_cols
                prev_row_cells = None
                expanded.append(
                    SourceFragment(
                        id=frag.id,
                        file=frag.file,
                        locator=frag.locator,
                        media_type=frag.media_type,
                        text=norm_txt,
                        confidence=frag.confidence,
                    )
                )
                continue

            if active_table_headers is not None and len(raw_cols) == len(active_table_headers):
                resolved_cols: list[str] = []
                for idx_c, cell in enumerate(raw_cols):
                    if cell in {"同上", "〃", '"', "ditto"} and prev_row_cells is not None:
                        resolved_cols.append(prev_row_cells[idx_c])
                    else:
                        resolved_cols.append(cell)
                prev_row_cells = resolved_cols

                # Emit one normalized `header | value` fragment per column sharing exact source provenance `frag.id`
                for h_cell, v_cell in zip(active_table_headers, resolved_cols):
                    if not h_cell or not v_cell:
                        continue
                    sc = _unit_scale_from_header(h_cell)
                    clean_h = _UNIT_IN_HEADER_RE.sub("", h_cell).strip()
                    if clean_h in {"通孔", "中孔", "通径"}:
                        clean_h = "内孔"
                    scaled_v = _scale_cell_value_if_unit_in_header(v_cell, sc)
                    expanded.append(
                        SourceFragment(
                            id=frag.id,
                            file=frag.file,
                            locator=frag.locator,
                            media_type=frag.media_type,
                            text=f"{clean_h} | {scaled_v}",
                            confidence=frag.confidence,
                        )
                    )
                continue

            # 2-column vertical table row with unit in column 0, e.g. `外径 (cm) | 18`
            if len(raw_cols) == 2:
                sc2 = _unit_scale_from_header(raw_cols[0])
                if abs(sc2 - 1.0) > 1e-9:
                    clean_h2 = _UNIT_IN_HEADER_RE.sub("", raw_cols[0]).strip()
                    scaled_v2 = _scale_cell_value_if_unit_in_header(raw_cols[1], sc2)
                    expanded.append(
                        SourceFragment(
                            id=frag.id,
                            file=frag.file,
                            locator=frag.locator,
                            media_type=frag.media_type,
                            text=f"{clean_h2} | {scaled_v2}",
                            confidence=frag.confidence,
                        )
                    )
                    continue
        else:
            active_table_headers = None
            prev_row_cells = None

        expanded.append(
            SourceFragment(
                id=frag.id,
                file=frag.file,
                locator=frag.locator,
                media_type=frag.media_type,
                text=norm_txt,
                confidence=frag.confidence,
            )
        )

    return expanded


def try_llm_semantic_brief_supplement(
    fragments: Sequence[SourceFragment] | str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout_s: float = 12.0,
    timeout_sec: float | None = None,
) -> dict[str, Any] | None:
    """Optional OpenAI-compatible structured parameter fallback with strict anti-hallucination verification.

    Only runs when `api_key` or `CAD_SKILL_LLM_API_KEY` is configured. Rejects any extracted numeric value
    that cannot be matched (either directly or via `×10`/`×1000` cm/m conversion) to a number in `fragments`.
    """
    key = api_key or os.environ.get("CAD_SKILL_LLM_API_KEY", "").strip()
    if not key:
        return None
    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(timeout_s)
    endpoint = (base_url or os.environ.get("CAD_SKILL_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    mdl = model or os.environ.get("CAD_SKILL_LLM_MODEL") or "gpt-4o-mini"

    joined_source = fragments if isinstance(fragments, str) else "\n".join(f.text for f in fragments)
    allowed_numbers: set[float] = set()
    for m in re.finditer(r"\d+(?:\.\d+)?", normalize_chinese_numerals_in_text(joined_source)):
        v = float(m.group(0))
        allowed_numbers.update({round(v, 4), round(v * 10.0, 4), round(v * 1000.0, 4)})

    sys_prompt = (
        "Extract explicit mechanical dimension parameters in mm as a flat JSON object using keys from: "
        "[outer_diameter, bore_diameter, thickness, width, height, depth, bolt_circle_diameter, "
        "hole_diameter, hole_count, hub_diameter, hub_height, module_mm, teeth, face_width]. "
        "NEVER invent or guess values absent from the user text."
    )
    req_body = json.dumps(
        {
            "model": mdl,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": joined_source[:6000]},
            ],
        }
    ).encode("utf-8")

    try:
        req = urllib.request.Request(
            f"{endpoint}/chat/completions",
            data=req_body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return None
        raw_params = parsed.get("parameters") if isinstance(parsed.get("parameters"), dict) else parsed
        verified: dict[str, float] = {}
        for k, raw_v in raw_params.items():
            if isinstance(raw_v, (int, float)):
                fv = round(float(raw_v), 4)
                if any(abs(fv - a) <= 1e-3 for a in allowed_numbers):
                    verified[str(k)] = float(raw_v)
        if not verified:
            return None
        if "parameters" in parsed and isinstance(parsed.get("parameters"), dict):
            return {"part_family": parsed.get("part_family"), "parameters": verified}
        return verified
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Live-Canvas Spatial Coreference & Relative-Delta Resolver for `nl_revise.py`
# ---------------------------------------------------------------------------

_SPATIAL_SUPERLATIVES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"最左(?:边|侧)?的?(?:那个|这个)?(?:圆|孔|图元|线)?"), "min_x"),
    (re.compile(r"最右(?:边|侧)?的?(?:那个|这个)?(?:圆|孔|图元|线)?"), "max_x"),
    (re.compile(r"最上(?:边|面|方)?的?(?:那个|这个)?(?:圆|孔|图元|线)?"), "max_y"),
    (re.compile(r"最下(?:边|面|方)?的?(?:那个|这个)?(?:圆|孔|图元|线)?"), "min_y"),
    (re.compile(r"最大(?:的)?(?:那个|这个)?(?:圆|孔)"), "max_r"),
    (re.compile(r"最小(?:的)?(?:那个|这个)?(?:圆|孔)"), "min_r"),
    (re.compile(r"最长(?:的)?(?:那条|这条)?(?:线|边)"), "max_len"),
    (re.compile(r"最短(?:的)?(?:那条|这条)?(?:线|边)"), "min_len"),
)

_REL_CIRCLE_DELTA_RE = re.compile(
    r"(?:把|将)?[^，,；;。]*?(?:孔径|直径|内径|外径|圆|孔)[^，,；;。\d]*?"
    r"(?P<op>扩大|加大|增加|增大|扩孔|加宽|缩小|减小|减少|缩孔)\s*"
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>mm|cm|m|毫米|厘米|公分|米)?",
    re.IGNORECASE,
)

_BARE_KUOKONG_DELTA_RE = re.compile(
    r"^(?:再)?(?P<op>扩孔|扩大|缩小)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>mm|cm|m|毫米|厘米|公分|米)?$",
    re.IGNORECASE,
)


def _entity_anchor_and_metric(ent: Any) -> tuple[float, float, float, float]:
    """Return `(cx, cy, radius_or_0, length_or_0)` for spatial/comparative selection."""
    dt = ent.dxftype()
    if dt in {"CIRCLE", "ARC"}:
        c = ent.dxf.center
        r = float(ent.dxf.radius)
        return float(c.x), float(c.y), r, 2.0 * 3.14159265 * r
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return 0.5 * (float(s.x) + float(e.x)), 0.5 * (float(s.y) + float(e.y)), 0.0, hypot(float(e.x) - float(s.x), float(e.y) - float(s.y))
    if dt == "INSERT":
        ins = ent.dxf.insert
        return float(ins.x), float(ins.y), 0.0, 0.0
    if dt in {"TEXT", "MTEXT"}:
        ins = ent.dxf.insert
        return float(ins.x), float(ins.y), 0.0, 0.0
    return 0.0, 0.0, 0.0, 0.0


def resolve_contextual_nl_revision_prompt(
    prompt_text: str,
    working_handles: Sequence[str],
    by_handle: dict[str, Any],
    *,
    doc_lfac: float = 1.0,
) -> tuple[str, list[str]]:
    """Resolve Chinese numerals, spatial/size superlatives (`最左边的孔`, `最大的圆`), and relative deltas (`扩大 4mm`)."""
    norm_prompt = normalize_chinese_numerals_in_text(prompt_text.strip())
    selected = list(working_handles)

    # 1. Narrow `working_handles` when user specifies an unambiguous spatial or size superlative
    if len(selected) > 1:
        for pat, mode in _SPATIAL_SUPERLATIVES:
            if pat.search(norm_prompt):
                pool = [h for h in selected if h in by_handle]
                if mode in {"max_r", "min_r"}:
                    circle_pool = [h for h in pool if by_handle[h].dxftype() == "CIRCLE"]
                    if circle_pool:
                        key_fn = lambda h: _entity_anchor_and_metric(by_handle[h])[2]
                        chosen = max(circle_pool, key=key_fn) if mode == "max_r" else min(circle_pool, key=key_fn)
                        selected = [chosen]
                elif mode in {"max_len", "min_len"}:
                    line_pool = [h for h in pool if by_handle[h].dxftype() == "LINE"]
                    if line_pool:
                        key_fn = lambda h: _entity_anchor_and_metric(by_handle[h])[3]
                        chosen = max(line_pool, key=key_fn) if mode == "max_len" else min(line_pool, key=key_fn)
                        selected = [chosen]
                elif mode in {"min_x", "max_x", "min_y", "max_y"}:
                    # Prefer circles if prompt mentions 孔/圆, else all geometric entities
                    if any(k in norm_prompt for k in ("孔", "圆")):
                        sub = [h for h in pool if by_handle[h].dxftype() in {"CIRCLE", "INSERT"}]
                        if sub:
                            pool = sub
                    if pool:
                        idx_coord = 0 if "x" in mode else 1
                        key_fn = lambda h: _entity_anchor_and_metric(by_handle[h])[idx_coord]
                        chosen = max(pool, key=key_fn) if mode.startswith("max") else min(pool, key=key_fn)
                        selected = [chosen]
                break

    # 2. Relative hole diameter delta ("把这个孔扩大 4mm" / "缩小 2mm" without old/new nominal)
    if not re.search(r"改为|改成|变为|调整为|\bto\b", norm_prompt, re.IGNORECASE):
        m_rel = _REL_CIRCLE_DELTA_RE.search(norm_prompt) or _BARE_KUOKONG_DELTA_RE.match(norm_prompt)
        if m_rel:
            circles = [h for h in selected if h in by_handle and by_handle[h].dxftype() == "CIRCLE"]
            if circles:
                cur_diam_mm = 2.0 * float(by_handle[circles[0]].dxf.radius) * doc_lfac
                delta = float(m_rel.group("val"))
                u = (m_rel.group("unit") or "mm").lower()
                if u in {"cm", "厘米", "公分"}:
                    delta *= 10.0
                elif u in {"m", "米"}:
                    delta *= 1000.0
                op_word = m_rel.group("op")
                sign = -1.0 if op_word in {"缩小", "减小", "减少", "缩孔"} else 1.0
                target_d = round(cur_diam_mm + sign * delta, 4)
                if target_d > 0:
                    norm_prompt = f"把孔径从 ⌀{cur_diam_mm:g} 改为 ⌀{target_d:g} mm"

    return norm_prompt, selected
