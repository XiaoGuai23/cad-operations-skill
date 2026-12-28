"""Context-aware semantic preprocessor & optional anti-hallucination LLM adapter.

Bridges non-standard engineering documents (transposed multi-column tables, unit-in-header grids,
"同上" continuation cells, Chinese numerals, colloquial workshop phrasing) and live-canvas spatial/delta
references ("把最左边最大的孔扩大 4 毫米") into deterministic, provenance-linked CAD specifications & revisions.
"""

from __future__ import annotations

import ipaddress
import json
from math import hypot, isfinite
import os
import re
from typing import Any, Sequence
import urllib.parse
import urllib.request

from cad_skill_core.revision.common import RevisionError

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

_UNIT_IN_HEADER_RE = re.compile(
    r"(?:[（(\[]\s*(mm|cm|m|毫米|厘米|公分|米)\s*[）)\]]|/\s*(mm|cm|m|毫米|厘米|公分|米)(?![A-Za-z0-9\u4e00-\u9fff²³^]))",
    re.IGNORECASE,
)

_ALLOWED_LLM_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "spigot_diameter",
        "boss_hole_diameter",
        "outer_diameter",
        "bore_diameter",
        "bolt_circle_diameter",
        "hole_diameter",
        "hole_count",
        "hub_diameter",
        "hub_height",
        "module_mm",
        "teeth",
        "face_width",
        "rib_thickness",
        "wall_thickness",
        "slot_length",
        "slot_width",
        "hole_inset",
        "depth",
        "corner_radius",
        "thickness",
        "width",
        "height",
        "stem_width",
        "flange_height",
    }
)

_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "metadata.aws.internal",
        "metadata",
        "instance-data",
    }
)

_DOC_UNITS_TO_MM: dict[int, float] = {
    1: 25.4,    # Inches
    2: 304.8,   # Feet
    4: 1.0,     # Millimetres
    5: 10.0,    # Centimetres
    6: 1000.0,  # Metres
}

_DOC_UNITS_LABEL: dict[int, str] = {
    0: "",
    1: "in",
    2: "ft",
    4: "mm",
    5: "cm",
    6: "m",
}

_DELTA_UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "毫米": 1.0,
    "cm": 10.0,
    "厘米": 10.0,
    "公分": 10.0,
    "m": 1000.0,
    "米": 1000.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    "英寸": 25.4,
    "ft": 304.8,
    "feet": 304.8,
    "foot": 304.8,
    "英尺": 304.8,
}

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
    "齿顶圆",
    "分度圆",
    "齿根圆",
    "轴孔",
    "轮毂",
    "轮缘内",
    "腹板厚",
    "辐板厚",
    "减重孔",
    "减轻孔",
    "首孔角",
    "tip diameter",
    "pitch diameter",
    "root diameter",
    "hub diameter",
    "rim inner diameter",
    "web hole",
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


def _fmt_scaled_number(val: float, *, keep_plus: bool = False) -> str:
    r = round(float(val), 6)
    if abs(r) < 1e-9:
        return "0"
    txt = f"{int(round(r))}" if abs(r - round(r)) < 1e-6 else f"{r:g}"
    if keep_plus and r > 0:
        return f"+{txt}"
    return txt


def _replace_chinese_count_numerals(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        val = parse_chinese_int(m.group("cn"))
        return str(val) if val is not None and val > 0 else m.group(0)

    return _CN_COUNT_TOKEN_RE.sub(_repl, text)


def normalize_chinese_numerals_in_text(text: str) -> str:
    """Normalize Chinese quantity/dimension numerals (`六个` -> `6个`, `二十四齿` -> `24齿`) and explicit units to mm safely."""
    out = _replace_chinese_count_numerals(text)

    # Normalize explicit `cm`/`厘米`/`公分`, `m`/`米`, and `in`/`inch`/`inches`/`英寸` inline measurements to `mm`
    # while preserving `mm`, `M12` thread specs, `m²`/`m³`, and English words (`min`, `max`, `material`, `incomer`).
    def _unit_to_mm(mu: re.Match[str]) -> str:
        num = float(mu.group("num"))
        unit = mu.group("u").lower()
        if unit in {"cm", "厘米", "公分"}:
            mm_val = num * 10.0
        elif unit in {"m", "米"}:
            mm_val = num * 1000.0
        else:
            mm_val = num * 25.4
        return f"{_fmt_scaled_number(mm_val)}mm"

    out = re.sub(
        r"(?<![A-Za-z0-9.])(?P<num>\d+(?:\.\d+)?)\s*"
        r"(?P<u>厘米|公分|cm|inches|inch|英寸|in|米|m)(?![A-Za-z0-9²³^_])",
        _unit_to_mm,
        out,
        flags=re.IGNORECASE,
    )
    return out


def normalize_colloquial_mechanical_clauses(text: str) -> str:
    """Translate common workshop colloquialisms into explicit engineering phrases without inventing values."""
    s = normalize_chinese_numerals_in_text(text)
    # e.g. "外圈180" -> "外径 180", "里圈80" / "中间掏个80的通孔" -> "内径 80"
    s = re.sub(
        r"外圈(?:直径)?\s*(?:为|是)?\s*(⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)(?![0-9.])(?!\s*(?:个|处|孔|眼|×|x|X|\*))",
        r"外径 \2",
        s,
    )
    s = re.sub(
        r"(?:里圈|内圈|中间掏个?|中心开个?)\s*(?:直径)?\s*(⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)(?![0-9.])(?!\s*(?:个|处|孔|眼|×|x|X|\*))\s*(?:的)?(?:通孔|内孔|圆孔|孔)?",
        r"内径 \2",
        s,
    )
    # Keep ranges and alternatives intact for clarification. Converting just
    # the second count in "4 或 6 个直径 12 mm 的均布通孔" would choose a design.
    s = re.sub(
        r"(?P<uncertain>(?:或者?|至少|至多|不少于|不超过|最多|约|至|到|[~～≈±≤≥/—]|(?<=\d)\s*-)\s*)?"
        r"(?<![A-Za-z0-9.+-])(?P<count>[2-9]|[1-9]\d+)\s*(?:个|处)\s*"
        r"(?:直径\s*(?:为|是)?\s*[⌀∅ØøΦφФф]?|[⌀∅ØøΦφФф])\s*(?P<dia>\d+(?:\.\d+)?)\s*"
        r"(?:mm|毫米)?\s*的?\s*(?:均布|均匀分布)\s*通孔"
        r"(?!\s*(?:[，,（(]\s*)?(?:深|攻|螺纹|盲孔|沉孔|沉头|M\s*\d))",
        lambda m: m[0] if m["uncertain"] else f"螺栓孔 {m['count']}×⌀{m['dia']}",
        s,
        flags=re.IGNORECASE,
    )
    # Existing workshop phrasing includes "盘面均布六个直径14毫米沉头眼".
    # The engineering term 沉头孔 must retain its own counterbore semantics.
    s = re.sub(
        r"(?<!中间)(?<!中心)(?<!中央)(?:(?:盘面|法兰面|四周|一圈|圆周|周向)(?:均匀|均布|打|开|钻)?|均匀|均布)"
        r"\s*([2-9]|\d{2,})\s*(?:个|处)\s*(?:直径|⌀|Φ|φ)?\s*(\d+(?:\.\d+)?)\s*"
        r"(?:mm|毫米)?\s*的?\s*(?:沉头眼|通孔|螺栓孔|安装孔|眼儿|眼|圆孔|孔)",
        r"螺栓孔 \1×⌀\2",
        s,
    )
    # e.g. "板厚12" / "盘厚22" (never split compound prefixes like 底板厚/立板厚/肋板厚!)
    s = re.sub(
        r"(?<![底立竖肋腹辐顶侧端翼])(?:板厚|盘厚|片厚)\s*(?:为|是)?\s*(\d+(?:\.\d+)?)",
        r"厚度 \1",
        s,
    )
    return s


def _unit_scale_from_header(header_cell: str) -> float:
    m = _UNIT_IN_HEADER_RE.search(header_cell)
    if not m:
        return 1.0
    u = (m.group(1) or m.group(2) or "").lower()
    if u in {"cm", "厘米", "公分"}:
        return 10.0
    if u in {"m", "米"}:
        return 1000.0
    return 1.0


def _scale_cell_value_if_unit_in_header(raw_val: str, scale: float) -> str:
    if abs(scale - 1.0) < 1e-9:
        return raw_val
    # Only scale bare numeric tokens when cell does not already specify its own unit
    if re.search(r"(?:mm|cm|m|in|inch(?:es)?|毫米|厘米|公分|米|英寸)", raw_val, re.IGNORECASE):
        return raw_val
    m_num = re.fullmatch(
        r"(?P<prefix>[⌀∅ØøΦφ]?\s*)(?P<val>[+-]?\d+(?:\.\d+)?)"
        r"(?:\s*(?:"
        r"±\s*(?P<sym>\d+(?:\.\d+)?)"
        r"|[（(]\s*(?P<up_p>[+-]?\d+(?:\.\d+)?)\s*/\s*(?P<lo_p>[+-]?\d+(?:\.\d+)?)\s*[）)]"
        r"|(?P<up_b>[+-]\d+(?:\.\d+)?|0(?:\.0+)?)\s*/\s*(?P<lo_b>[+-]\d+(?:\.\d+)?|0(?:\.0+)?)"
        r"))?",
        raw_val.strip(),
    )
    if not m_num:
        return raw_val
    prefix = m_num.group("prefix")
    s_txt = _fmt_scaled_number(float(m_num.group("val")) * scale)
    if m_num.group("sym") is not None:
        sym_txt = _fmt_scaled_number(float(m_num.group("sym")) * scale)
        return f"{prefix}{s_txt}±{sym_txt} mm"
    up_raw = m_num.group("up_p") if m_num.group("up_p") is not None else m_num.group("up_b")
    lo_raw = m_num.group("lo_p") if m_num.group("lo_p") is not None else m_num.group("lo_b")
    if up_raw is not None and lo_raw is not None:
        up_txt = _fmt_scaled_number(float(up_raw) * scale, keep_plus=True)
        lo_txt = _fmt_scaled_number(float(lo_raw) * scale, keep_plus=True)
        return f"{prefix}{s_txt} ({up_txt}/{lo_txt}) mm"
    return f"{prefix}{s_txt} mm"


def normalize_fragments_for_semantic_compilation(
    fragments: Sequence[SourceFragment],
) -> list[SourceFragment]:
    """Expand multi-column horizontal tables, `"同上"` continuation cells, units-in-headers, and colloquialisms.

    Preserves every original fragment's `id`, `file`, `locator`, and `confidence` so provenance links remain
    100% verifiable against the source files.
    """
    expanded: list[SourceFragment] = []
    active_table_headers: list[str] | None = None
    table_has_outer_pipes: bool = False
    prev_row_cells: list[str] | None = None

    for frag in fragments:
        norm_txt = normalize_colloquial_mechanical_clauses(frag.text)
        stripped = norm_txt.strip()
        if "|" in stripped:
            split_cols = [c.strip() for c in stripped.split("|")]
            starts_pipe = stripped.startswith("|")
            ends_pipe = stripped.endswith("|")

            # Skip Markdown separator rows like `|---|---|` or `--- | ---`
            non_empty_cells = [c for c in split_cols if c]
            if non_empty_cells and all(re.fullmatch(r"[:\-]+", c) for c in non_empty_cells):
                continue

            # Candidate header columns: strip outer empty cells only when line is wrapped by outer pipes (`| a | b |`)
            hdr_outer = starts_pipe and ends_pipe
            hdr_cols = list(split_cols)
            if hdr_outer:
                if hdr_cols and hdr_cols[0] == "":
                    hdr_cols = hdr_cols[1:]
                if hdr_cols and hdr_cols[-1] == "":
                    hdr_cols = hdr_cols[:-1]

            # Detect horizontal multi-column parameter table header (`>= 3` parameter columns without digits)
            param_hits = sum(
                1
                for c in hdr_cols
                if any(k in c.lower().replace("_", " ") for k in _PARAM_HEADER_KEYWORDS)
                and not re.search(r"\d", _UNIT_IN_HEADER_RE.sub("", c))
            )
            is_bom_hdr = any(h in " ".join(hdr_cols).lower() for h in ("序号", "零件名称", "数量", "qty", "part name"))
            if not is_bom_hdr and len(hdr_cols) >= 3 and param_hits >= 2:
                active_table_headers = hdr_cols
                table_has_outer_pipes = hdr_outer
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

            raw_cols = list(split_cols)
            if active_table_headers is not None:
                # Only strip leading/trailing empty cells when active table uses outer pipes AND line starts/ends with `|`
                if table_has_outer_pipes:
                    if starts_pipe and raw_cols and raw_cols[0] == "":
                        raw_cols = raw_cols[1:]
                    if ends_pipe and raw_cols and raw_cols[-1] == "":
                        raw_cols = raw_cols[:-1]

                if len(raw_cols) == len(active_table_headers):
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
            elif hdr_outer:
                raw_cols = hdr_cols

            # 2-column vertical table row with unit in column 0, e.g. `外径 (cm) | 18` or `| 外径 (cm) | 18 |`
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
            table_has_outer_pipes = False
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


def _is_safe_llm_endpoint(endpoint: str) -> bool:
    """Validate LLM endpoint URL, rejecting non-HTTP(S) schemes and cloud metadata / link-local / unspecified targets."""
    if not endpoint or any(ch.isspace() or ord(ch) < 32 for ch in endpoint):
        return False
    try:
        parsed = urllib.parse.urlparse(endpoint)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        return False
    host_ip_str = host.split("%", 1)[0]
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_obj = ipaddress.ip_address(host_ip_str)
    except ValueError:
        if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", host_ip_str):
            try:
                ip_val = int(host_ip_str, 0)
                if 0 <= ip_val <= 0xFFFFFFFF:
                    ip_obj = ipaddress.IPv4Address(ip_val)
            except ValueError:
                return False
        elif "." in host_ip_str and all(
            re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]+|\d+)", part) for part in host_ip_str.split(".")
        ):
            # Reject non-standard dotted numeric IPv4 encodings (octal / hex / shorthand)
            return False
    if ip_obj is not None:
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        if (
            ip_obj.is_link_local
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
            or ip_obj == ipaddress.ip_address("fd00:ec2::254")
        ):
            return False
    return True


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
    that cannot be matched (either directly or via explicitly present cm/m/in unit conversion) to a number in `fragments`.
    """
    key = api_key or os.environ.get("CAD_SKILL_LLM_API_KEY", "").strip()
    if not key:
        return None
    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(timeout_s)
    endpoint = (base_url or os.environ.get("CAD_SKILL_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    if not _is_safe_llm_endpoint(endpoint):
        return None
    mdl = model or os.environ.get("CAD_SKILL_LLM_MODEL") or "gpt-4o-mini"

    joined_source = fragments if isinstance(fragments, str) else "\n".join(f.text for f in fragments)
    has_cm = bool(re.search(r"(?:厘米|公分|(?<![A-Za-z])cm(?![A-Za-z0-9²³^_]))", joined_source, re.IGNORECASE))
    has_m = bool(
        re.search(
            r"(?:(?<![毫厘分微纳千])米(?![²³^])|(?<![A-Za-z])m(?![A-Za-z0-9²³^_]))",
            joined_source,
            re.IGNORECASE,
        )
    )
    has_in = bool(
        re.search(
            r"(?:英寸|(?<![A-Za-z])(?:inches|inch|in)(?![A-Za-z0-9²³^_]))",
            joined_source,
            re.IGNORECASE,
        )
    )
    allowed_numbers: set[float] = set()
    cn_source = _replace_chinese_count_numerals(joined_source)
    for m in re.finditer(r"\d+(?:\.\d+)?", cn_source):
        v = float(m.group(0))
        allowed_numbers.add(round(v, 4))
        if has_cm:
            allowed_numbers.add(round(v * 10.0, 4))
        if has_m:
            allowed_numbers.add(round(v * 1000.0, 4))
        if has_in:
            allowed_numbers.add(round(v * 25.4, 4))
    for m in re.finditer(r"\d+(?:\.\d+)?", normalize_chinese_numerals_in_text(joined_source)):
        allowed_numbers.add(round(float(m.group(0)), 4))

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
            if not isinstance(k, str) or k not in _ALLOWED_LLM_PARAM_KEYS:
                continue
            if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
                continue
            raw_f = float(raw_v)
            if not isfinite(raw_f):
                continue
            fv = round(raw_f, 4)
            if any(abs(fv - a) <= 1e-3 for a in allowed_numbers):
                verified[k] = raw_f
        if not verified:
            return None
        if "parameters" in parsed and isinstance(parsed.get("parameters"), dict):
            pf = parsed.get("part_family") if isinstance(parsed.get("part_family"), str) else None
            return {"part_family": pf, "parameters": verified}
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
    (re.compile(r"最大(?:的)?(?:那个|这个)?(?:(?:最[左右上下](?:边|侧|面|方)?(?:的)?(?:那个|这个)?)?(?:圆|孔))"), "max_r"),
    (re.compile(r"最小(?:的)?(?:那个|这个)?(?:(?:最[左右上下](?:边|侧|面|方)?(?:的)?(?:那个|这个)?)?(?:圆|孔))"), "min_r"),
    (re.compile(r"最长(?:的)?(?:那条|这条)?(?:线|边)"), "max_len"),
    (re.compile(r"最短(?:的)?(?:那条|这条)?(?:线|边)"), "min_len"),
)

_REL_CIRCLE_DELTA_RE = re.compile(
    r"(?:把|将)?[^，,；;。]*?(?:孔径|直径|内径|外径|圆|孔)[^，,；;。\d]*?"
    r"(?P<op>扩大|加大|增加|增大|扩孔|加宽|缩小|减小|减少|缩孔)(?!\s*(?:到|至|为|成))\s*"
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>inches|inch|feet|foot|mm|cm|in|ft|m|毫米|厘米|公分|英寸|英尺|米)?",
    re.IGNORECASE,
)

_BARE_KUOKONG_DELTA_RE = re.compile(
    r"^(?:再)?(?P<op>扩孔|扩大|缩小|缩孔)(?!\s*(?:到|至|为|成))\s*"
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>inches|inch|feet|foot|mm|cm|in|ft|m|毫米|厘米|公分|英寸|英尺|米)?$",
    re.IGNORECASE,
)


def _ocs_point_to_wcs_2d(ent: Any, pt: Any) -> tuple[float, float]:
    try:
        wc = ent.ocs().to_wcs(pt)
        return float(wc.x), float(wc.y)
    except Exception:
        return float(pt.x), float(pt.y)


def _iter_insert_cells(ent: Any) -> list[Any]:
    if ent.dxftype() == "INSERT":
        rows = max(1, int(ent.dxf.get("row_count", 1) or 1))
        cols = max(1, int(ent.dxf.get("column_count", 1) or 1))
        if rows * cols > 1:
            try:
                cells = list(ent.multi_insert())
                if cells:
                    return cells
            except Exception:
                pass
    return [ent]


def _iter_insert_virtual_circles(ent: Any, depth: int = 0, max_depth: int = 64) -> list[Any]:
    if depth >= max_depth:
        return []
    found: list[Any] = []
    for cell in _iter_insert_cells(ent):
        try:
            v_ents = list(cell.virtual_entities())
        except Exception:
            continue
        for ve in v_ents:
            vt = ve.dxftype()
            if vt == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                found.append(ve)
            elif vt == "INSERT":
                found.extend(_iter_insert_virtual_circles(ve, depth + 1, max_depth))
    return found


def _entity_circle_radii(ent: Any) -> list[float]:
    dt = ent.dxftype()
    if dt == "CIRCLE":
        if str(ent.dxf.get("layer", "")).upper() == "CENTER":
            return []
        return [float(ent.dxf.radius)]
    if dt == "INSERT":
        return [float(vc.dxf.radius) for vc in _iter_insert_virtual_circles(ent)]
    return []


def _entity_wcs_anchors(ent: Any) -> list[tuple[float, float]]:
    dt = ent.dxftype()
    if dt in {"CIRCLE", "ARC"}:
        return [_ocs_point_to_wcs_2d(ent, ent.dxf.center)]
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return [(0.5 * (float(s.x) + float(e.x)), 0.5 * (float(s.y) + float(e.y)))]
    if dt == "INSERT":
        vcs = _iter_insert_virtual_circles(ent)
        if vcs:
            return [_ocs_point_to_wcs_2d(vc, vc.dxf.center) for vc in vcs]
        cells = _iter_insert_cells(ent)
        return [_ocs_point_to_wcs_2d(cell, cell.dxf.insert) for cell in cells]
    if dt in {"TEXT", "MTEXT"}:
        return [_ocs_point_to_wcs_2d(ent, ent.dxf.insert)]
    return [(0.0, 0.0)]


def _entity_anchor_and_metric(ent: Any) -> tuple[float, float, float, float]:
    """Return WCS `(cx, cy, radius_or_0, length_or_0)` for spatial/comparative selection."""
    dt = ent.dxftype()
    if dt in {"CIRCLE", "ARC"}:
        cx, cy = _ocs_point_to_wcs_2d(ent, ent.dxf.center)
        r = float(ent.dxf.radius)
        return cx, cy, r, 2.0 * 3.14159265 * r
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return (
            0.5 * (float(s.x) + float(e.x)),
            0.5 * (float(s.y) + float(e.y)),
            0.0,
            hypot(float(e.x) - float(s.x), float(e.y) - float(s.y)),
        )
    if dt == "INSERT":
        pts = _entity_wcs_anchors(ent)
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        radii = _entity_circle_radii(ent)
        r = max(radii) if radii else 0.0
        return cx, cy, r, 2.0 * 3.14159265 * r if r > 0 else 0.0
    if dt in {"TEXT", "MTEXT"}:
        cx, cy = _ocs_point_to_wcs_2d(ent, ent.dxf.insert)
        return cx, cy, 0.0, 0.0
    return 0.0, 0.0, 0.0, 0.0


def _convert_delta_to_doc_units(raw_delta: float, raw_unit: str | None, doc_units: int) -> float:
    if not raw_unit or not raw_unit.strip():
        return raw_delta
    u = raw_unit.strip().lower()
    prompt_mm = _DELTA_UNIT_TO_MM.get(u)
    if prompt_mm is None:
        return raw_delta
    if doc_units == 0:
        raise RevisionError(
            "当前 DXF 未声明物理单位 ($INSUNITS=0)，拒绝隐式跨单位换算；请去掉单位后缀直接按图纸单位输入或先声明图纸单位。"
        )
    doc_mm = _DOC_UNITS_TO_MM.get(doc_units)
    if doc_mm is None:
        raise RevisionError(f"不支持将「{raw_unit}」自动换算至当前 DXF 单位代码 ($INSUNITS={doc_units})。")
    return raw_delta * (prompt_mm / doc_mm)


def resolve_contextual_nl_revision_prompt(
    prompt_text: str,
    working_handles: Sequence[str],
    by_handle: dict[str, Any],
    *,
    doc_lfac: float = 1.0,
    doc_units: int = 4,
) -> tuple[str, list[str]]:
    """Resolve Chinese numerals, spatial/size superlatives (`最左边的孔`, `最左边最大的孔`), and relative deltas (`扩大 4mm`)."""
    norm_prompt = normalize_chinese_numerals_in_text(prompt_text.strip())
    selected = list(working_handles)

    # 1. Narrow `working_handles` sequentially across all matched spatial / size superlatives (keeping ties within 1e-3)
    if len(selected) > 1:
        matched_superlatives: list[tuple[int, str]] = []
        for pat, mode in _SPATIAL_SUPERLATIVES:
            m_sup = pat.search(norm_prompt)
            if m_sup:
                matched_superlatives.append((m_sup.start(), mode))
        matched_superlatives.sort(key=lambda item: item[0])

        for _pos, mode in matched_superlatives:
            if len(selected) <= 1:
                break
            pool = [h for h in selected if h in by_handle]
            if mode in {"max_r", "min_r"}:
                circle_pool = [h for h in pool if _entity_circle_radii(by_handle[h])]
                if circle_pool:
                    if mode == "max_r":
                        vals = {h: max(_entity_circle_radii(by_handle[h])) for h in circle_pool}
                        best = max(vals.values())
                    else:
                        vals = {h: min(_entity_circle_radii(by_handle[h])) for h in circle_pool}
                        best = min(vals.values())
                    selected = [h for h in circle_pool if abs(vals[h] - best) <= 1e-3]
            elif mode in {"max_len", "min_len"}:
                line_pool = [h for h in pool if by_handle[h].dxftype() == "LINE"]
                if line_pool:
                    vals = {h: _entity_anchor_and_metric(by_handle[h])[3] for h in line_pool}
                    best = max(vals.values()) if mode == "max_len" else min(vals.values())
                    selected = [h for h in line_pool if abs(vals[h] - best) <= 1e-3]
            elif mode in {"min_x", "max_x", "min_y", "max_y"}:
                # Prefer circle-bearing entities if prompt mentions 孔/圆, else all geometric entities
                if any(k in norm_prompt for k in ("孔", "圆")):
                    sub = [h for h in pool if _entity_circle_radii(by_handle[h])]
                    if not sub:
                        sub = [h for h in pool if by_handle[h].dxftype() in {"CIRCLE", "INSERT"}]
                    if sub:
                        pool = sub
                if pool:
                    idx_coord = 0 if "x" in mode else 1
                    if mode.startswith("max"):
                        vals = {
                            h: max(pt[idx_coord] for pt in _entity_wcs_anchors(by_handle[h]))
                            for h in pool
                        }
                        best = max(vals.values())
                    else:
                        vals = {
                            h: min(pt[idx_coord] for pt in _entity_wcs_anchors(by_handle[h]))
                            for h in pool
                        }
                        best = min(vals.values())
                    selected = [h for h in pool if abs(vals[h] - best) <= 1e-3]

    # 2. Relative hole diameter delta ("把这个孔扩大 4mm" / "缩小 2mm" without old/new nominal)
    m_rel = _REL_CIRCLE_DELTA_RE.search(norm_prompt) or _BARE_KUOKONG_DELTA_RE.match(norm_prompt)
    if m_rel and not re.search(r"改为|改成|变为|调整为|\bto\b", m_rel.group(0), re.IGNORECASE):
        handle_radii: list[tuple[str, list[float]]] = []
        for h in selected:
            if h not in by_handle:
                continue
            rs = _entity_circle_radii(by_handle[h])
            if rs:
                handle_radii.append((h, rs))

        if handle_radii:
            # Cluster distinct radii within 1e-3 tolerance
            distinct_radii: list[float] = []
            for _h, rs in handle_radii:
                for r in rs:
                    if not any(abs(r - dr) <= 1e-3 for dr in distinct_radii):
                        distinct_radii.append(r)

            clause_txt = m_rel.group(0)
            chosen_radius: float
            if len(distinct_radii) == 1:
                chosen_radius = distinct_radii[0]
            elif any(k in clause_txt for k in ("小孔", "最小", "小圆")):
                chosen_radius = min(distinct_radii)
                selected = [h for h, rs in handle_radii if any(abs(r - chosen_radius) <= 1e-3 for r in rs)]
            elif any(k in clause_txt for k in ("大孔", "最大", "大圆", "外径", "外圆")):
                chosen_radius = max(distinct_radii)
                selected = [h for h, rs in handle_radii if any(abs(r - chosen_radius) <= 1e-3 for r in rs)]
            else:
                diams_desc = ", ".join(
                    f"⌀{round(2.0 * r * doc_lfac, 4):g}" for r in sorted(distinct_radii)
                )
                raise RevisionError(
                    f"选区内存在多种不同直径的圆孔（{diams_desc}），无法对相对增量指令「{clause_txt.strip()}」自动推断基准孔径；"
                    "请指明目标（如「小孔」「大孔」「最小」「最大」）或框选单一规格圆孔。"
                )

            cur_diam_doc = 2.0 * chosen_radius * doc_lfac
            delta_doc = _convert_delta_to_doc_units(
                float(m_rel.group("val")),
                m_rel.group("unit"),
                doc_units,
            )
            op_word = m_rel.group("op")
            sign = -1.0 if op_word in {"缩小", "减小", "减少", "缩孔"} else 1.0
            target_d = round(cur_diam_doc + sign * delta_doc, 4)
            unit_lbl = _DOC_UNITS_LABEL.get(doc_units, "")
            unit_suffix = f" {unit_lbl}" if unit_lbl else ""
            if target_d <= 0:
                raise RevisionError(
                    f"相对缩放后目标直径为 {target_d:g}{unit_suffix}（当前 ⌀{round(cur_diam_doc, 4):g}{unit_suffix}，"
                    f"变化 {round(sign * delta_doc, 4):+g}{unit_suffix}），必须大于 0。"
                )

            if any(k in clause_txt for k in ("外径", "外圆")):
                noun = "外径"
            elif any(k in clause_txt for k in ("内径", "内孔", "中心孔")):
                noun = "内径"
            else:
                noun = "孔径"
            replacement = f"把{noun}从 ⌀{round(cur_diam_doc, 4):g} 改为 ⌀{target_d:g}{unit_suffix}"
            norm_prompt = norm_prompt[: m_rel.start()] + replacement + norm_prompt[m_rel.end() :]

    return norm_prompt, selected
