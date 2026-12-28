"""Deterministic compiler from extracted SourceFragments to validated DrawingSpec."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
from math import cos, isclose, isfinite, radians, sin
from pathlib import Path
import re
from typing import Any, Literal

from cad_skill_core.geometry.entities import (
    CircularEntity,
    DrawingEntity,
    LineEntity,
    PolylineEntity,
)
from cad_skill_core.geometry.feature_graph import (
    FeatureGraphSpec,
    build_feature_graph_geometry,
    compile_nl_to_feature_graph,
)
from cad_skill_core.geometry.parametric import (
    BearingCapParameters,
    FlangeParameters,
    GearSectionParameters,
    ParametricPartResult,
    RibbedBracketParameters,
    RoundedRectangleParameters,
    SlottedBracketParameters,
    SpurGearParameters,
    SteppedShaftParameters,
    build_bearing_cap_geometry,
    build_flange_geometry,
    build_gear_geometry,
    build_ribbed_bracket_geometry,
    build_slotted_bracket_geometry,
    build_stepped_shaft_geometry,
    rounded_rectangle,
)
from cad_skill_core.schema.io import save_spec
from cad_skill_core.schema.models import DrawingSpec

from .extract import OCRCallable, extract_sources
from .models import SourceFragment

PartFamily = Literal[
    "auto",
    "flange",
    "stepped-shaft",
    "slotted-bracket",
    "rounded-rect",
    "spur-gear",
    "gear-section",
    "bearing-cap",
    "ribbed-bracket",
    "compound-plate",
    "compound_plate",
    "custom-profile",
]

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_DIA_CHARS = "\u2300\u2205\u00d8\u00f8\u03a6\u03c6\u0424\u0444"  # ⌀ ∅ Ø ø Φ φ Ф ф
_DIA_SYM = f"[{_DIA_CHARS}]"
_INLINE_ISO_ZONE_FRAG = (
    r"(?:(?:[A-Za-z]{1,2})(?:01|1[0-8]|[1-9])(?![A-Za-z0-9])"
    r"|\s+(?:[EFGHJKNPS-Zefghjknps-z]|JS|js)(?:01|1[0-2]|[5-9])(?![A-Za-z0-9]))"
)
_INLINE_DEV_FRAG = (
    r"(?:±\s*\d+(?:\.\d+)?"
    r"|\(\s*[+-]?\d+(?:\.\d+)?\s*/\s*[+-]?\d+(?:\.\d+)?\s*\)"
    r"|(?:[+-]\d+(?:\.\d+)?\s*/\s*[+-]?\d+(?:\.\d+)?|0(?:\.0+)?\s*/\s*[+-]\d+(?:\.\d+)?))"
)
_INLINE_TOL_FRAG = rf"(?:{_INLINE_ISO_ZONE_FRAG})?\s*(?:{_INLINE_DEV_FRAG})?"
_NUMBER_TOL_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)"
    r"(?:"
    r"(?P<zone>(?:[A-Za-z]{1,2})(?:01|1[0-8]|[1-9])(?![A-Za-z0-9])|\s+(?:[EFGHJKNPS-Zefghjknps-z]|JS|js)(?:01|1[0-2]|[5-9])(?![A-Za-z0-9]))"
    r")?\s*(?:mm|MM|毫米)?\s*"
    r"(?:±\s*(?P<sym>\d+(?:\.\d+)?)"
    r"|\(\s*\+?(?P<up>[+-]?\d+(?:\.\d+)?)\s*/\s*(?P<lo>[+-]?\d+(?:\.\d+)?)\s*\)"
    r"|(?P<u_up>[+-]\d+(?:\.\d+)?|0(?:\.0+)?)\s*/\s*(?P<u_lo>[+-]?\d+(?:\.\d+)?)"
    r")?\s*(?:mm|MM|毫米)?"
)
_BOLT_PATTERN_RE = re.compile(
    rf"(?<![A-Za-z0-9{_DIA_CHARS}-])(?P<count>\d+)\s*[×xX*-]\s*{_DIA_SYM}\s*(?P<dia>\d+(?:\.\d+)?)(?P<dia_tol>{_INLINE_TOL_FRAG})"
)
_HOLE_KV_PATTERN_RE = re.compile(
    rf"(?:螺栓孔|安装孔|均布孔|mounting\s*holes?|bolt\s*holes?)\s*[:：=|]\s*(?P<count>\d+)\s*[×xX*-]\s*(?:{_DIA_SYM}|[Dd])?\s*(?P<dia>\d+(?:\.\d+)?)(?P<dia_tol>{_INLINE_TOL_FRAG})",
    re.IGNORECASE,
)
_CONV_HOLES_RE = re.compile(
    rf"(?:(?P<center>中心|中间|中央)\s*)?(?:均布|打|开|带|分布|钻|掏)?\s*"
    rf"(?<![A-Za-z0-9.+-])(?P<count>\d+)\s*个\s*(?:直径\s*|(?:{_DIA_SYM}|[Dd])\s*)?"
    rf"(?P<dia>\d+(?:\.\d+)?)(?P<dia_tol>{_INLINE_TOL_FRAG})\s*(?:mm|毫米)?\s*的?\s*(?:螺栓|安装|通)?孔"
)
_CBORE_KW = r"(?:锪平?|沉头?孔|阶梯孔|\u2334|c[-'\s]?bore|counter[-'\s]?bore)"
_COUNTERBORE_PAIR_RE = re.compile(
    rf"{_CBORE_KW}\s*[:：=]?\s*"
    rf"(?:(?P<cb_count>\d+)\s*(?:个|处)?\s*[×xX*-]\s*)?"
    rf"(?:{_DIA_SYM}|[Dd])?\s*(?P<cb_dia>\d+(?:\.\d+)?)\s*(?:mm|MM|毫米)?\s*"
    rf"(?:[,，\s]*(?:深(?:度)?|depth|↓|↧)\s*[:：=]?\s*(?P<cb_depth>\d+(?:\.\d+)?)"
    rf"|[×xX*]\s*(?!(?:{_DIA_SYM}|[DdMm])\s*\d)(?P<cb_depth_x>\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_SLASH_COUNTERBORE_RE = re.compile(
    rf"(?<![A-Za-z0-9{_DIA_CHARS}-])(?P<th_count>\d+)\s*[×xX*-]\s*{_DIA_SYM}\s*(?P<th_dia>\d+(?:\.\d+)?)(?P<th_tol>{_INLINE_TOL_FRAG})\s*(?:mm|MM|毫米)?\s*"
    rf"/\s*(?:(?P<cb_count>\d+)\s*(?:个|处)?\s*[×xX*-]\s*)?(?:{_DIA_SYM}|[Dd])\s*(?P<cb_dia>\d+(?:\.\d+)?)\s*(?:mm|MM|毫米)?\s*"
    rf"(?:(?:深(?:度)?|depth|↓|↧)\s*[:：=]?\s*|[×xX*]\s*)(?P<cb_depth>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_COUNTERBORE_COUNT_DIA_RE = re.compile(
    rf"(?:锪平?(?:直径|外径)?|沉头?孔(?:直径|外径)?|阶梯孔|\u2334|c[-'\s]?bore(?:\s*diameter)?|counter[-'\s]?bore(?:\s*diameter)?)\s*(?:为|是)?\s*[:：=]?\s*"
    rf"(?P<cb_count>\d+)\s*(?:个|处)?\s*[×xX*-]\s*(?:{_DIA_SYM}|[Dd])?\s*(?P<cb_dia>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_BASE_TRIPLE_RE = re.compile(
    r"(?:底板|底座|base(?:\s*plate)?)\s*[:：=]?\s*"
    r"(?P<bw>\d+(?:\.\d+)?)(?![.\d])\s*(?:mm|MM|毫米)?\s*[×xX*]\s*"
    r"(?P<bd>\d+(?:\.\d+)?)(?![.\d])\s*(?:mm|MM|毫米)?\s*[×xX*]\s*"
    r"(?P<bt>\d+(?:\.\d+)?)(?![.\d])\s*(?:mm|MM|毫米)?(?!\s*[×xX*]\s*\d)",
    re.IGNORECASE,
)
_BASE_PAIR_RE = re.compile(
    r"(?:底板|底座|base(?:\s*plate)?)\s*[:：=]?\s*(?P<bw>\d+(?:\.\d+)?)(?![.\d])\s*(?:mm|MM|毫米)?\s*[×xX*]\s*(?P<bd>\d+(?:\.\d+)?)(?![.\d])\s*(?:mm|MM|毫米)?(?!\s*[×xX*]\s*\d)",
    re.IGNORECASE,
)
# In "4-Φ12 分布圆直径 104" the explicit value after the label wins.
# In "Φ104 分布圆 4-Φ12" the following count belongs to the holes.
_BCD_VALUE_PREFIX = rf"\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*"
_FOLLOWING_HOLES = rf"{_BCD_VALUE_PREFIX}\d+\s*[×xX*-]\s*{_DIA_SYM}"
_BCD_LABEL_END = rf"(?!{_FOLLOWING_HOLES}){_BCD_VALUE_PREFIX}"
_REV_BCD_RE = re.compile(
    rf"(?:在\s*)?{_DIA_SYM}?\s*(?P<val>\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*的?\s*(?:节圆|孔距圆|分布圆)"
    rf"(?!(?:直径)?{_BCD_LABEL_END}\d)"
)
_SHAFT_STEP_RE = re.compile(
    rf"(?:轴段|台阶|阶梯段|[Ss][Tt][Ee][Pp])\s*\d*\s*[:：]?\s*(?:{_DIA_SYM}|[Dd])?\s*(?P<dia>\d+(?:\.\d+)?)(?P<dia_tol>{_INLINE_TOL_FRAG})\s*(?:mm|MM|毫米)?\s*[×xX*]\s*[Ll]?\s*(?P<len>\d+(?:\.\d+)?)(?P<len_tol>{_INLINE_TOL_FRAG})\s*(?:mm|MM|毫米)?"
)
_CONV_SHAFT_STEP_RE = re.compile(
    rf"(?:第[一二三四五六1-9]段|(?:轴|阶梯)段\s*[1-9])\s*[:：]?\s*(?:外径|直径|{_DIA_SYM}|[Dd])?\s*(?P<dia>\d+(?:\.\d+)?)(?P<dia_tol>{_INLINE_TOL_FRAG})\s*(?:mm|MM|毫米)?\s*[,，\s]*?(?:长(?:度)?|[Ll])\s*[:：]?\s*(?P<len>\d+(?:\.\d+)?)(?P<len_tol>{_INLINE_TOL_FRAG})\s*(?:mm|MM|毫米)?"
)
_CONV_SLOT_PAIR_RE = re.compile(
    r"(?P<slen>\d+(?:\.\d+)?)\s*[×xX*]\s*(?P<swid>\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*的?\s*(?:腰形槽|长圆槽|长槽)"
)
# Bare 孔径 / 孔数 may describe a bolt pattern, but not when part of a
# center, blind, threaded or counterbored hole label.
_PLAIN_HOLE_PREFIX = r"(?<![轴内沉锪盲螺])(?<!中心)(?<!中心通)(?<!轴承)(?<!立板)(?<!沉头)(?<!螺纹)(?<!螺纹通)"
_MOUNTING_HOLE_MENTION_RE = re.compile(
    r"(?:螺栓孔|安装孔|均布[^\n]{0,12}孔|节圆|孔距圆|分布圆|bolt\s*holes?|mounting\s*holes?|bolt\s*circle|\bBCD\b|\bPCD\b)",
    re.IGNORECASE,
)
# Check the original flange request before trusting a plain through-hole
# pattern. Both shorthand and colloquial extraction can drop qualifiers.
_COUNT_NUMBER = r"[\d一二两三四五六七八九十百零]{1,6}"
_COUNT_CHOICE = rf"{_COUNT_NUMBER}\s*(?:个|处)?\s*(?:或者?|至|到|[~～±/—-])\s*{_COUNT_NUMBER}"
_COUNT_BOUND = r"(?:至少|至多|不少于|不超过|最多|约|[≈≤≥])"
_UNCERTAIN_FLANGE_COUNT_RE = re.compile(
    rf"(?:{_COUNT_CHOICE}|{_COUNT_BOUND}\s*(?:均布|均匀分布)?\s*{_COUNT_NUMBER})"
    rf"\s*(?:[×xX*-]\s*(?:{_DIA_SYM}|[Dd])|(?:个|处)\s*"
    rf"(?:(?:直径\s*(?:为|是)?\s*{_DIA_SYM}?|{_DIA_SYM})\s*(?P<diameter>\d+(?:\.\d+)?)"
    r"\s*(?:mm|毫米)?\s*的?\s*(?:均布|均匀分布)?通孔|[^，,。；;\n]{0,32}?孔)|孔)"
    rf"|孔数(?:量)?\s*(?:为|是)?\s*[:：=|]?\s*(?:{_COUNT_CHOICE}|{_COUNT_BOUND})"
    rf"|\d+\.\d+\s*[×xX*-]\s*{_DIA_SYM}"
)
_UNCERTAIN_FLANGE_DIAMETER_RE = re.compile(
    rf"(?:{_PLAIN_HOLE_PREFIX}孔(?:直)?径\s*(?:为|是)?\s*[:：=|]?|"
    rf"\d+\s*[×xX*-]|(?P<count>\d+)\s*(?:个|处)\s*(?:直径(?:为|是)?)?)"
    rf"\s*{_DIA_SYM}?\s*\d+(?:\.\d+)?\s*(?:mm|毫米)?\s*"
    rf"(?:或者?|至|到|[~～/])\s*{_DIA_SYM}?\s*\d",
    re.IGNORECASE,
)
_EXTRA_FLANGE_HOLES_RE = re.compile(
    r"(?<![无不免])(?<!无需)(?<!不设)(?<!不加工)(?:定位销?孔|圆柱销孔|圆锥销孔|(?<!定位)(?<!圆柱)(?<!圆锥)销钉?孔)"
    rf"|[+＋另]\s*\d+\s*[×xX*-]\s*{_DIA_SYM}"
    r"|(?:另(?:外)?(?:有|加|开|钻|设|打)|再(?:加|开|钻|打)|新增|增设|附加|第[二2][圈组排]|另一[圈组排])"
    rf"\s*(?![^，,。；;\n]{{0,16}}(?:中心|内孔))(?:[^，,。；;\n]{{0,32}}?孔(?!径|数)|\d+\s*[×xX*-]\s*{_DIA_SYM})"
    r"|(?:内外两圈|内外圈各|双排孔|双孔圈|[两二2](?:圈|组|排)(?:均布|各|螺栓孔|安装孔|通孔))"
)
_FLANGE_START_RE = re.compile(
    r"(?:首孔|第[一1]个?孔|起始孔|起始角|起始方位角|孔[系组](?:偏转|旋转)角)"
    r"(?P<orientation>[^，,。；;\n]*)"
)
_SPECIAL_FLANGE_HOLE_RE = re.compile(
    rf"(?<![无不免])(?<!无需)(?<!不加工)(?:{_CBORE_KW}|盲孔|螺纹通?孔|螺孔"
    r"|螺纹\s*[:：]?\s*M\s*\d|攻(?:丝|牙|螺纹|\s*M\s*\d))"
    rf"|\d+\s*[×xX*-]\s*M\s*\d"
    rf"|(?:通孔|孔径\s*{_DIA_SYM}?\s*\d+(?:\.\d+)?|[×xX*-]\s*{_DIA_SYM}\s*\d+(?:\.\d+)?)"
    r"\s*(?:mm|毫米)?\s*(?:均布|均匀分布)?\s*[,，(（]?\s*"
    r"(?:孔?深(?:度)?|M\s*\d+(?!\d|\s*螺[栓钉母])|↧)",
    re.IGNORECASE,
)
_INLINE_MATERIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(304不锈钢|316L?不锈钢|45#?钢|40Cr|20CrMnTi|Q235[AB]?|Q345[AB]?|6061(?:-T6)?铝合金|HT200|HT250|QT450|黄铜)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_PARAM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("counterbore_diameter", re.compile(rf"(?:锪平?(?:直径|外径)?|沉头?孔(?:直径|外径)?|\u2334|c[-'\s]?bore(?:\s*diameter)?|counter[-'\s]?bore(?:\s*diameter)?)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("counterbore_depth", re.compile(r"(?:锪平?深(?:度)?|沉头?孔深(?:度)?|c[-'\s]?bore\s*depth|counter[-'\s]?bore\s*depth)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("spigot_diameter", re.compile(rf"(?:止口(?:外径|直径)?|嵌入式外径|spigot(?:\s*diameter)?)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("boss_hole_diameter", re.compile(rf"(?:轴承孔(?:径)?|立板孔(?:径)?|boss\s*hole)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("outer_diameter", re.compile(rf"(?<!止口)(?<!凸台)(?<!法兰颈)(?<!沉孔)(?<!锪孔)(?:外径|outer\s*diameter|OD)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("bore_diameter", re.compile(rf"(?:内径|内孔(?:直径)?|中心(?:通)?孔|轴孔(?:径)?|(?<![Cc][-'\s])(?<![Cc])(?<!counter)(?<!counter-)(?<!counter )(?<!counter')bore(?:\s*diameter)?|ID)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("bolt_circle_diameter", re.compile(
        rf"(?<!沉孔)(?<!沉头孔)(?<!锪孔)(?:(?:节圆|孔距圆|分布圆)(?:直径)?|bolt\s*circle(?:\s*diameter)?|BCD|PCD)"
        rf"{_BCD_LABEL_END}", re.IGNORECASE,
    )),
    ("hole_diameter", re.compile(rf"(?:安装孔径|螺栓孔径|{_PLAIN_HOLE_PREFIX}孔径|hole\s*diameter)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("hole_count", re.compile(rf"(?:螺栓孔数|安装孔数|{_PLAIN_HOLE_PREFIX}孔数|hole\s*count)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("hub_diameter", re.compile(rf"(?:颈径|法兰颈(?:外)?径|凸台(?:外)?径|hub\s*diameter)\s*(?:为|是)?\s*[:：=]?\s*{_DIA_SYM}?\s*", re.IGNORECASE)),
    ("hub_height", re.compile(r"(?:颈高|法兰颈高|凸台高(?:度)?|hub\s*height)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("module_mm", re.compile(r"(?:法向模数|模数|module)\s*(?:[mM]\s*)?(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("teeth", re.compile(r"(?:齿数|teeth)\s*(?:[zZ]\s*)?(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("face_width", re.compile(r"(?:齿宽|齿轮宽(?:度)?|face\s*width)\s*(?:[bB]\s*)?(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("rib_thickness", re.compile(r"(?:肋板厚(?:度)?|加强筋厚(?:度)?|筋厚|rib\s*thickness)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("wall_thickness", re.compile(r"(?:立板厚(?:度)?|竖板厚|壁厚|wall\s*thickness)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("slot_length", re.compile(r"(?:腰形槽长|槽长|长槽长度|slot\s*length)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("slot_width", re.compile(r"(?:腰形槽宽|槽宽|slot\s*width)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("hole_inset", re.compile(r"(?:安装孔边距|孔边距|距边|边距|hole\s*inset)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("depth", re.compile(r"(?<!沉孔)(?<!沉头孔)(?<!锪孔)(?<!锪平)(?<!盲孔)(?<!螺孔)(?<!螺纹)(?:底板宽(?:度)?|底座宽(?:度)?|进深|(?<!孔)(?<!槽)深度|(?<!孔)(?<!槽)(?<!钻)深|depth)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("corner_radius", re.compile(r"(?:(?:四角)?\s*(?:倒圆|圆角(?:半径)?)|四角(?=\s*[Rr]\s*\d)|corner\s*radius|fillet\s*radius)\s*(?:为|是)?\s*[:：=]?\s*[Rr]?\s*", re.IGNORECASE)),
    ("thickness", re.compile(r"(?<!筋)(?<!肋板)(?<!立板)(?<!竖板)(?<!壁)(?:底盘厚(?:度)?|法兰厚(?:度)?|底板厚(?:度)?|底座厚(?:度)?|板厚|厚度|厚|thickness)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("width", re.compile(r"(?<!底)(?<!齿)(?<!齿轮)(?<!槽)(?<!顶)(?<!头部)(?<!腹板)(?<!立柱)(?<!上)(?<!下)(?<!柄)(?:底板长(?:度)?|底座长(?:度)?|总长|总宽|(?<!底)板宽|(?<!底板)(?<!底座)(?<!齿轮)宽度|(?<!底板)(?<!底座)(?<!齿)(?<!槽)(?<!顶)(?<!腹板)(?<!立柱)(?<!柄)宽|(?<!槽)长|width)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
    ("height", re.compile(r"(?<!颈)(?<!凸台)(?<!翼缘)(?<!头部)(?<!横梁)(?<!上)(?<!下)(?:总高|板高|高度|(?<!翼缘)(?<!头部)(?<!横梁)高|height)\s*(?:为|是)?\s*[:：=]?\s*", re.IGNORECASE)),
)


@dataclass(frozen=True, slots=True)
class _SourcedParam:
    value: float
    tol_upper: float | None
    tol_lower: float | None
    source_id: str
    locator: str
    raw_label: str = ""
    iso_zone: str | None = None


# A rim ID is not a shaft bore. Reserve compound gear labels before the generic
# diameter, width and thickness expressions can consume just their suffixes.
# A gearbox flange and a gear shaft are not standalone wheels. Mask only the
# compound noun so a later explicit wheel (齿轮箱内的低速大齿轮) still wins.
_GEAR_COMPONENT = re.compile(
    r"齿轮\s*(?:箱|泵|端盖|法兰|轴承座|(?:传动|输入|输出|中间)?轴(?!孔|线|向))"
    r"|\bgear[ -]*(?:box|pump|housing|flange|bearing|(?:drive\s+)?shaft(?!\s+bore))\b",
    re.I,
)
_GEAR_CUE = re.compile(
    r"齿轮|\b(?:spur|helical|webbed|shifted)[ -]?gear\b"
    r"|\bgear\s+(?:assembly|section|tip|pitch|root|pair)\b",
    re.I,
)
_GEAR_DIMENSIONS = re.compile(
    r"齿数|模数|齿顶圆|齿根圆|\b(?:module(?:_mm)?|teeth|tip_diameter(?:_mm)?)\s*[:=|]?\s*\d",
    re.I,
)
_GEARBOX_ASSEMBLY = re.compile(
    r"(?:齿轮箱|减速器|减速机)\s*的?\s*(?:整机)?(?:总装|装配|总成)|\bgear[ -]*box\s+assembly\b",
    re.I,
)
_GEAR_ASSEMBLY = re.compile(
    r"总装|装配图|总成|(?:齿轮箱?|减速器|减速机)的?装配(?:$|[\s，,。；;])|齿轮[副组]|啮合图|\bgear(?:box)?\s*(?:pair|assembly)\b",
    re.I,
)
_GEAR_FROM_ASSEMBLY = re.compile(
    r"(?:按|从|根据|参考|对照|从中提取)[^。\n]{0,30}(?:总装图|装配图)[\s，,、：:]*"
    r"(?:中|上|里|的|提取|单独|请|画|拆|重绘|拆绘|绘制)[^。\n]{0,26}零件图"
)
_GEAR_MEASURED_ONLY = re.compile(
    r"斜齿|法向模数|螺旋齿|螺旋角|(?<!不)(?<!无)变位|非标准齿|短齿|"
    r"\bhelical\b|\bprofile[ _-]*shift|\bnormal\s*module|(?<![a-z])m_?n\s*=|β\s*[:：=]",
    re.I,
)
_GEAR_ZERO_MODIFIER = re.compile(
    r"(?:螺旋角\s*β?|β|变位系数\s*x?)\s*(?:为|是|[=：:])?\s*[+-]?0+(?:\.0+)?(?![\d.])", re.I,
)
_GEAR_DIAMETERS = {
    "tip_diameter": ("齿顶圆直径", "Tip diameter"),
    "pitch_diameter": ("分度圆直径", "Pitch diameter"),
    "root_diameter": ("齿根圆直径", "Root diameter"),
}
_WEB_HOLE = r"(?:(?:腹板|辐板|减重|减轻)(?:圆|通)?孔|(?:lightening|web)[ _-]*holes?)"
_GEAR_COUNT_BEFORE_HOLE = re.compile(rf"(?<![\d.])(\d+)\s*(?:个|处)\s*(?:均布的?)?{_WEB_HOLE}", re.I)
_GEAR_NONE = r"(?:无|不设|不带|没有|不打|不开|不加工|不画|no\s+)\s*"
_GEAR_AXIS = re.compile(
    r"(?:首孔|起始孔|第一孔)\s*(?:在|位于|相对|从)?\s*(?:端视图)?\s*"
    r"(?P<sign>[+-]?)\s*(?P<axis>[XY])\s*轴?\s*(?P<direction>正向|负向)?"
    r"(?:\s*(?P<rotation>逆时针|顺时针)\s*(?P<number>\d+(?:\.\d+)?)\s*(?:°|度))?"
    r"(?!\s*(?:逆时针|顺时针|偏转|偏移))", re.I,
)
_GEAR_WEB_LABELS = {
    "hub_diameter": ("轮毂直径", "Hub diameter"),
    "hub_width": ("轮毂宽度", "Hub width"),
    "rim_inner_diameter": ("轮缘内径", "Rim inner diameter"),
    "web_thickness": ("腹板厚度", "Web thickness"),
}
_GEAR_HOLE_LABELS = {
    "web_hole_count": ("腹板孔数", "Web hole count"),
    "web_hole_diameter": ("腹板孔径", "Web hole diameter"),
    "web_hole_pcd": ("腹板孔分布圆直径", "Web hole pitch circle diameter"),
    "web_hole_angle_deg": ("腹板首孔角", "Web hole start angle"),
}
_GEAR_KEY_LABELS = {"keyway_width": ("键槽宽度", "Keyway width"), "keyway_depth": ("键槽深度", "Keyway depth")}
_GEAR_LABELS = {**_GEAR_WEB_LABELS, **_GEAR_HOLE_LABELS, **_GEAR_KEY_LABELS}
_GEAR_ASSIGN = r"\s*(?:为|是)?\s*[:：=|]?\s*"
_GEAR_INPUT_PATTERNS = tuple(
    (name, re.compile(rf"(?:{name}(?:_mm)?|{label}){_GEAR_ASSIGN}{_DIA_SYM}?\s*(?=[+-]?\d)", re.I))
    for name, label in (
        ("tip_diameter", r"齿顶(?:圆(?:直径)?|直径)|(?:tip|addendum)\s*diameter|(?<![A-Za-z])d_?a(?=\s*=)"),
        ("pitch_diameter", r"分度圆(?:直径)?|pitch\s*(?:circle\s*)?diameter|(?<![A-Za-z])d(?=\s*=)"),
        ("root_diameter", r"齿根(?:圆(?:直径)?|直径)|(?:root|dedendum)\s*diameter|(?<![A-Za-z])d_?f(?=\s*=)"),
        ("hub_diameter", rf"(?:轮毂|毂)(?:外径|直径|外圆直径|径|(?=\s*{_DIA_SYM}))|hub\s*(?:diameter|OD)"),
        ("hub_width", r"(?:轮毂|毂)(?:宽|长|厚)(?:度)?|hub\s*(?:width|length)"),
        ("rim_inner_diameter", r"(?:轮缘|齿圈)内(?:圆直径|直径|径)|rim\s*(?:inner\s*diameter|ID)"),
        ("web_thickness", r"(?:腹板|辐板)厚度?|web\s*thickness"),
        ("web_hole_count", rf"{_WEB_HOLE}\s*(?:数量?|个数|count)|{_WEB_HOLE}(?=\s*\d+\s*个)"),
        ("web_hole_diameter", rf"{_WEB_HOLE}\s*(?:直径|径|diameter|(?={_GEAR_ASSIGN}{_DIA_SYM}))"),
        ("web_hole_pcd", rf"(?:{_WEB_HOLE}\s*)?(?:分布圆|均布圆|孔距圆|孔中心圆)(?:直径)?|{_WEB_HOLE}\s*PCD"),
        ("web_hole_angle_deg", r"(?:首孔|起始孔|第一孔)(?:(?:方位|位置|起始)?角度?)?|起始(?:方位)?角度?|(?:hole\s*)?start\s*angle"),
        ("keyway_width", r"键槽宽度?|keyway\s*width"),
        ("keyway_depth", r"键槽深度?|keyway\s*depth"),
        ("bore_diameter", r"轴孔直径|轴孔|shaft\s*bore"),
        ("face_width", r"齿宽度?|轮缘宽度?|(?<![A-Za-z])b(?=\s*=)"),
        ("module_mm", r"(?<![A-Za-z])m(?:_?n)?(?=\s*=)"),
        ("teeth", r"(?<![A-Za-z])z(?=\s*=)"),
    )
)
_GEAR_PAIRS = (
    ("hub_diameter", "hub_width", re.compile(
        rf"轮毂(?:外径|直径)?{_GEAR_ASSIGN}{_DIA_SYM}?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?"
        rf"(?:\s*[×xX*]\s*|[,，\s]*宽度?{_GEAR_ASSIGN})(\d+(?:\.\d+)?)"
    )),
    ("keyway_width", "keyway_depth", re.compile(
        rf"键槽(?:宽(?:度)?(?:[×xX*]深)?)?{_GEAR_ASSIGN}(\d+(?:\.\d+)?)\s*(?:mm|毫米)?"
        rf"(?:\s*[×xX*]\s*|[,，\s]*深度?{_GEAR_ASSIGN})(\d+(?:\.\d+)?)"
    )),
    ("web_hole_count", "web_hole_diameter", re.compile(
        rf"{_WEB_HOLE}{_GEAR_ASSIGN}(?:均布)?\s*(\d+)\s*(?:[×xX*-]|个\s*(?:直径)?)\s*{_DIA_SYM}?\s*(\d+(?:\.\d+)?)", re.I
    )),
    ("web_hole_count", "web_hole_diameter", re.compile(
        rf"(?<![\d.])(\d+)\s*(?:个|处)\s*(?:直径)?\s*{_DIA_SYM}?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*的?\s*{_WEB_HOLE}", re.I
    )),
)


def _is_gear_input(requested: PartFamily, text: str, confirmed: Mapping[str, float | int] | None) -> bool:
    """Use one decision for reserving numeric spans and selecting the generator."""
    if requested != "auto":
        return requested in {"spur-gear", "gear-section"}
    if _GEARBOX_ASSEMBLY.search(text) and not _GEAR_FROM_ASSEMBLY.search(text):
        return True
    remaining, other = _GEAR_COMPONENT.subn(" ", text)
    if other:
        remaining = re.sub(r"(?:配套|配合|匹配|所配)的?齿轮(?=\s*(?:模数|齿数|参数|[:：]))", "", remaining)
    if _GEAR_CUE.search(remaining):
        return True
    if other and not re.search(r"(?:低速|高速|从动|主动)[大小]轮", remaining):
        return False
    return bool(
        _GEAR_DIMENSIONS.search(text)
        or (re.search(r"(?<![A-Za-z])m(?:_?n)?\s*=\s*\d", text, re.I)
            and re.search(r"(?<![A-Za-z])z\s*=\s*\d", text, re.I))
        or {"module_mm", "teeth", "tip_diameter", "tip_diameter_mm"} & (confirmed or {}).keys()
    )


def _record_gear_parameters(
    params: dict[str, list[_SourcedParam]], line: str, source_id: str, locator: str,
) -> list[tuple[int, int]]:
    """Reserve gear-specific numeric spans in both the brief and the one-shot reply."""
    claimed: list[tuple[int, int]] = []
    for count in _GEAR_COUNT_BEFORE_HOLE.finditer(line):
        _record_param(params, "web_hole_count", float(count[1]), None, None, source_id, locator)
        claimed.append(count.span(1))
    # In the right-hand end view, phase zero is the upper half of the axial cut.
    for orient in _GEAR_AXIS.finditer(line):
        if not (orient["sign"] or orient["direction"] or orient["rotation"]):
            continue
        angle = 270 if orient["axis"].upper() == "X" else 0
        if orient["direction"] == "负向" or orient["sign"] == "-":
            angle += 180
        delta = float(orient["number"] or 0)
        angle += -delta if orient["rotation"] == "顺时针" else delta
        _record_param(params, "web_hole_angle_deg", angle % 360, None, None, source_id, locator, raw_label=orient[0])
        claimed.append(orient.span())
    for first, second, pattern in _GEAR_PAIRS:
        for pair in pattern.finditer(line):
            for index, key in enumerate((first, second), start=1):
                number = _NUMBER_TOL_RE.match(line, pair.start(index))
                upper, lower, zone = (
                    _parse_tolerances_and_zone(number, param_name=key)
                    if number and index == 2 else (None, None, None)
                )
                _record_param(params, key, float(pair[index]), upper, lower, source_id, locator, iso_zone=zone)
                claimed.append(pair.span(index))
    for key, pattern in _GEAR_INPUT_PATTERNS:
        for label in pattern.finditer(line):
            start = label.end()
            if any(low <= start < high for low, high in claimed):
                continue
            sign = line[start] if line[start] in "+-" else ""
            number = _NUMBER_TOL_RE.match(line, start + len(sign))
            if number is None:
                continue
            val = float(sign + number["val"])
            upper, lower, zone = _parse_tolerances_and_zone(
                number, nominal_val=val, has_dia_prefix=key.endswith("diameter"), param_name=key,
            )
            _record_param(params, key, val, upper, lower, source_id, locator, raw_label=label[0], iso_zone=zone)
            claimed.append((start, number.end()))
    return claimed


def _merge_gear_hole_names(params: dict[str, list[_SourcedParam]]) -> None:
    """Canonicalise generic hole notations before resolving conflicts and replacements."""
    for name in ("hole_count", "hole_diameter"):
        if name in params:
            params.setdefault("web_" + name, []).extend(params.pop(name))
    for row in params.pop("bolt_circle_diameter", ()):
        # The gear pitch circle (节圆) is not the bolt circle of the web holes.
        if "节圆" not in row.raw_label and (row.raw_label or "web_hole_count" in params):
            params.setdefault("web_hole_pcd", []).append(row)


def _gear_section_options(
    text: str, params: dict[str, _SourcedParam], missing: list[str], conflicts: list[str],
    *, measured: bool,
) -> dict[str, float | int]:
    """Require actual section dimensions whenever the brief describes a recessed gear."""
    def require(key: str, label: str) -> None:
        if key not in params:
            missing.append(f"齿轮剖视缺少{label} ({key})")

    options = {key: params[key].value for key in _GEAR_LABELS if key in params}
    hole_count = options.get("web_hole_count")
    no_holes = re.search(rf"{_GEAR_NONE}{_WEB_HOLE}", text, re.I)
    positive = re.sub(rf"{_GEAR_NONE}(?:{_WEB_HOLE}|腹板|辐板|轮毂|键槽|keyway)", "", text, flags=re.I)
    holes = bool(hole_count or (set(options) & _GEAR_HOLE_LABELS.keys()) - {"web_hole_count"}
                 or re.search(_WEB_HOLE, positive, re.I))
    if no_holes and (hole_count or any(k in options for k in ("web_hole_pcd", "web_hole_diameter"))):
        conflicts.append("无减重孔的要求与腹板孔参数冲突 (web_hole_count)")
    for feature, key in (("腹板|辐板", "web_thickness"), ("轮毂", "hub_diameter"), ("键槽|keyway", "keyway_width")):
        if options.get(key) and re.search(rf"{_GEAR_NONE}(?:{feature})(?!(?:圆|通)?孔)", text, re.I):
            conflicts.append(f"已排除的结构与{_GEAR_LABELS[key][0]}参数冲突 ({key})")
    if not no_holes and holes and hole_count != 0:
        for key in ("web_hole_count", "web_hole_diameter", "web_hole_pcd"):
            require(key, _GEAR_HOLE_LABELS[key][0])
    if hole_count is not None:
        if not float(hole_count).is_integer() or hole_count < 0:
            conflicts.append("腹板孔数应为非负整数 (web_hole_count)")
        else:
            options["web_hole_count"] = int(hole_count)

    web = (holes or bool(set(options) & _GEAR_WEB_LABELS.keys())
           or bool(re.search(r"轮毂|腹板|辐板|轮缘(?:内|(?:径向)?厚)|webbed\s+gear", positive, re.I)))
    if web or measured:
        require("face_width", "齿宽")
        require("bore_diameter", "轴孔直径")
    if web:
        for key, (label, _) in _GEAR_WEB_LABELS.items():
            require(key, label)

    if set(options) & _GEAR_KEY_LABELS.keys() or re.search(r"键槽|\bkeyway\b", positive, re.I):
        for key, (label, _) in _GEAR_KEY_LABELS.items():
            require(key, label)
    return options


def compile_spec_from_files(
    paths: Sequence[Path],
    *,
    part_family: PartFamily = "auto",
    title_block_language: Literal["auto", "en", "zh"] = "auto",
    include_pro_symbols: bool = True,
    preference_memory_path: Path | None = None,
    enable_preferences: bool = True,
    feature_graph: FeatureGraphSpec | dict[str, Any] | None = None,
    supplemental_text: str | None = None,
    confirmed_parameters: Mapping[str, float | int] | None = None,
    ocr: OCRCallable | None = None,
    output_path: Path | None = None,
) -> DrawingSpec:
    """Extract fragments from source files and compile into a validated DrawingSpec."""

    resolved_mem = preference_memory_path if enable_preferences else None
    if enable_preferences and resolved_mem is None and paths:
        first_p = Path(paths[0]).expanduser().resolve()
        for anc in (first_p.parent, first_p.parent.parent, first_p.parent.parent.parent):
            cand_mem = anc / ".cad-memory" / "project-preferences.json"
            if cand_mem.is_file():
                resolved_mem = cand_mem
                break

    fragments = extract_sources(paths, ocr=ocr)
    spec = compile_spec_from_fragments(
        fragments,
        part_family=part_family,
        title_block_language=title_block_language,
        include_pro_symbols=include_pro_symbols,
        preference_memory_path=resolved_mem,
        feature_graph=feature_graph,
        supplemental_text=supplemental_text,
        confirmed_parameters=confirmed_parameters,
    )
    if output_path is not None:
        save_spec(spec, output_path)
    return spec


def compile_spec_from_feature_graph(
    graph: FeatureGraphSpec | dict[str, Any],
    *,
    project_name: str | None = None,
    drawing_number: str | None = None,
    material: str | None = "Q235B",
    title_block_language: Literal["en", "zh"] = "zh",
    include_pro_symbols: bool = True,
    preference_memory_path: Path | None = None,
) -> DrawingSpec:
    """Compile a non-template `FeatureGraphSpec` directly into a validated GB/T `DrawingSpec`."""
    fg = graph if isinstance(graph, FeatureGraphSpec) else FeatureGraphSpec.model_validate(graph)
    title = project_name or fg.name or ("非标异形结构件" if title_block_language == "zh" else "Custom Profile Part")
    lines = [
        f"# {title}",
        *([f"图号：{drawing_number}"] if drawing_number else []),
        *([f"材料：{material}"] if material else []),
    ]
    frags = [
        SourceFragment(
            id=f"fg-src-{idx:04d}",
            file="feature-graph.json",
            locator=f"line {idx}",
            media_type="text/markdown",
            text=ln,
            confidence=1.0,
        )
        for idx, ln in enumerate(lines, start=1)
    ]
    return compile_spec_from_fragments(
        frags,
        part_family="custom-profile",
        title_block_language=title_block_language,
        include_pro_symbols=include_pro_symbols,
        preference_memory_path=preference_memory_path,
        feature_graph=fg,
    )


def compile_spec_from_fragments(
    fragments: Sequence[SourceFragment],
    *,
    part_family: PartFamily = "auto",
    title_block_language: Literal["auto", "en", "zh"] = "auto",
    include_pro_symbols: bool = True,
    preference_memory_path: Path | None = None,
    feature_graph: FeatureGraphSpec | dict[str, Any] | None = None,
    supplemental_text: str | None = None,
    confirmed_parameters: Mapping[str, float | int] | None = None,
) -> DrawingSpec:
    """Analyze extracted SourceFragments, detect conflicts/missing dims, and emit DrawingSpec."""

    if not fragments:
        raise ValueError("cannot compile DrawingSpec from empty source fragments")

    from .semantic_parser import (
        normalize_chinese_numerals_in_text,
        normalize_colloquial_mechanical_clauses,
        normalize_fragments_for_semantic_compilation,
        try_llm_semantic_brief_supplement,
    )

    original_fragments = fragments
    fragments = normalize_fragments_for_semantic_compilation(fragments)

    provenance_map: dict[str, dict[str, Any]] = {}
    for frag in fragments:
        fid = frag.id[:16]
        if fid not in provenance_map:
            provenance_map[fid] = {
                "id": fid,
                "file": Path(frag.file).name,
                "locator": frag.locator,
                "confidence": frag.confidence,
            }

    first_source_id = fragments[0].id[:16]
    all_text = "\n".join(frag.text for frag in fragments)
    gear_input = _is_gear_input(part_family, all_text + "\n" + (supplemental_text or ""), confirmed_parameters)
    has_cjk = bool(_CJK_RE.search(all_text))
    resolved_lang: Literal["en", "zh"] = (
        ("zh" if has_cjk else "en") if title_block_language == "auto" else title_block_language
    )

    project_name: str | None = None
    drawing_number: str | None = None
    drawing_type: Literal["part", "assembly"] = "part"
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] | None = None
    orientation: Literal["landscape", "portrait"] = "landscape"
    explicit_scale: str | None = None
    requested_views: list[str] = []

    materials: list[tuple[str, str, str]] = []
    technical_notes: list[dict[str, str]] = []
    parts_list: list[dict[str, Any]] = []
    params: dict[str, list[_SourcedParam]] = {}
    shaft_steps: list[tuple[float, float, str]] = []
    shaft_step_meta: list[
        tuple[
            tuple[float | None, float | None, str | None],
            tuple[float | None, float | None, str | None],
        ]
    ] = []
    assumptions: list[str] = []
    conflicts: list[str] = []
    missing: list[str] = []

    requirement_dispositions: list[dict[str, Any]] = []
    bom_header_seen = False

    for frag in fragments:
        sid = frag.id[:16]
        line = re.sub(r"^(?:[-*+•]\s+)+", "", frag.text.strip())
        if not line:
            continue

        # Heading or explicit title
        if line.startswith("#") and project_name is None:
            heading = line.lstrip("#").strip()
            if heading:
                project_name = heading
        m_title = re.search(r"^(?:项目名称|图名|零件名称|名称|title|project(?:\s*name)?)\s*[:：|]\s*(.+)$", line, re.IGNORECASE)
        if m_title and project_name is None:
            candidate_title = m_title.group(1).split("|")[0].strip()
            if candidate_title:
                project_name = candidate_title

        m_dno = re.search(r"(?:图号|drawing\s*(?:no|number))\s*[:：|]\s*([A-Za-z0-9_.-]+)", line, re.IGNORECASE)
        if m_dno and drawing_number is None:
            drawing_number = m_dno.group(1).strip()

        if re.search(r"装配图|总成|assembly", line, re.IGNORECASE):
            drawing_type = "assembly"

        m_sheet = re.search(r"\b(A[0-4])\b", line)
        if m_sheet and sheet_size is None:
            sheet_size = m_sheet.group(1)  # type: ignore[assignment]
        if re.search(r"竖排|纵向|portrait", line, re.IGNORECASE):
            orientation = "portrait"

        m_scale = re.search(r"(?:比例|scale)\s*[:：|]?\s*(\d+\s*:\s*\d+)", line, re.IGNORECASE)
        if m_scale and explicit_scale is None:
            explicit_scale = m_scale.group(1).replace(" ", "")

        # Views detection
        for token, vname in (
            ("主视图", "front"),
            ("front", "front"),
            ("俯视图", "top"),
            ("top", "top"),
            ("右视图", "right"),
            ("right", "right"),
            ("左视图", "left"),
            ("left", "left"),
            ("剖视图", "section-A"),
            ("section", "section-A"),
        ):
            if re.search(rf"(?:视图|views?).*{re.escape(token)}", line, re.IGNORECASE):
                if vname not in requested_views:
                    requested_views.append(vname)

        # Material extraction
        m_mat = re.search(r"^(?:材料|材质|material)\s*[:：|]\s*(.+)$", line, re.IGNORECASE)
        if m_mat:
            mat_val = m_mat.group(1).split("|")[0].strip().rstrip("。；;")
            if mat_val:
                materials.append((mat_val, sid, frag.locator))
        elif "|" not in line:
            m_inl_mat = _INLINE_MATERIAL_RE.search(line)
            if m_inl_mat and not materials:
                materials.append((m_inl_mat.group(1), sid, frag.locator))

        # Technical notes extraction
        if re.search(r"^(?:技术要求|制造要求|注\s*[:：]|note\s*[:：]|\d+[.、]\s*(?:未注|去毛刺|热处理|表面|公差|调质|倒角|粗糙度|锐边))", line, re.IGNORECASE):
            cleaned_note = re.sub(r"^(?:(?:技术要求|制造要求)\s*[:：]?\s*)", "", line).strip()
            if cleaned_note:
                already_added = any(n["text"] == cleaned_note for n in technical_notes)
                if not already_added:
                    technical_notes.append({"text": cleaned_note, "source_id": sid})
                requirement_dispositions.append(
                    {
                        "source_id": sid,
                        "locator": frag.locator,
                        "raw_text": frag.text.strip(),
                        "normalized_text": cleaned_note,
                        "disposition": "deduplicated_technical_note" if already_added else "emitted_technical_note",
                    }
                )

        claimed_num_spans = _record_gear_parameters(params, line, sid, frag.locator) if gear_input else []

        # Table row parsing ("col1 | col2 | ...")
        if "|" in line:
            cols = [c.strip() for c in line.split("|") if c.strip()]
            joined_lower = " ".join(cols).lower()
            if any(h in joined_lower for h in ("序号", "零件名称", "数量", "qty", "part name")) and len(cols) >= 2:
                bom_header_seen = True
                continue
            if bom_header_seen and len(cols) >= 2:
                # Try parsing BOM row: [item_no?, name, qty, material?]
                qty_match = re.search(r"^(\d+)\s*(?:件|个|套|pcs)?$", cols[-1], re.IGNORECASE)
                mat_col: str | None = None
                if not qty_match and len(cols) >= 3:
                    qty_match = re.search(r"^(\d+)\s*(?:件|个|套|pcs)?$", cols[-2], re.IGNORECASE)
                    if qty_match:
                        mat_col = cols[-1].strip() or None
                if qty_match:
                    item_name = cols[1] if len(cols) >= 3 and cols[0].isdigit() else cols[0]
                    if item_name and not any(k in item_name for k in ("参数", "外径", "内径", "宽度", "高度", "厚度")):
                        part_entry: dict[str, Any] = {
                            "item": item_name,
                            "quantity": int(qty_match.group(1)),
                            "source_id": sid,
                        }
                        if mat_col:
                            part_entry["material"] = mat_col
                        parts_list.append(part_entry)
                        drawing_type = "assembly"
                        continue
            if len(cols) >= 2 and not claimed_num_spans:
                key_col, val_col = cols[0], " ".join(cols[1:])
                _extract_parameters_from_pair(key_col, val_col, sid, frag.locator, params)

        # Inline counterbore extraction first ("沉孔Φ18深6", "4×Φ12 / 4×Φ18深6", "⌴Φ18深6", "C-BORE Φ18x6")
        for m_slcb in _SLASH_COUNTERBORE_RE.finditer(line):
            th_c = float(m_slcb.group("th_count"))
            th_d = float(m_slcb.group("th_dia"))
            thtu, thtl, thz = _parse_inline_tol_suffix(th_d, m_slcb.group("th_tol"), has_dia_prefix=True)
            _record_param(params, "hole_count", th_c, None, None, sid, frag.locator)
            _record_param(params, "hole_diameter", th_d, thtu, thtl, sid, frag.locator, iso_zone=thz)
            if m_slcb.group("cb_count") is not None:
                _record_param(params, "hole_count", float(m_slcb.group("cb_count")), None, None, sid, frag.locator, raw_label="沉孔数量")
            _record_param(params, "counterbore_diameter", float(m_slcb.group("cb_dia")), None, None, sid, frag.locator, raw_label="沉孔直径")
            _record_param(params, "counterbore_depth", float(m_slcb.group("cb_depth")), None, None, sid, frag.locator, raw_label="沉孔深度")
            claimed_num_spans.append(m_slcb.span())

        for m_cb in _COUNTERBORE_PAIR_RE.finditer(line):
            sp_cb = m_cb.span()
            if any(not (sp_cb[1] <= c0 or sp_cb[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            cb_d_val = float(m_cb.group("cb_dia"))
            cb_dep_raw = m_cb.group("cb_depth") or m_cb.group("cb_depth_x")
            cb_dep_val = float(cb_dep_raw)
            if m_cb.group("cb_count") is not None:
                _record_param(params, "hole_count", float(m_cb.group("cb_count")), None, None, sid, frag.locator, raw_label="沉孔数量")
            _record_param(params, "counterbore_diameter", cb_d_val, None, None, sid, frag.locator, raw_label="沉孔直径")
            _record_param(params, "counterbore_depth", cb_dep_val, None, None, sid, frag.locator, raw_label="沉孔深度")
            claimed_num_spans.append(sp_cb)

        for m_cbd in _COUNTERBORE_COUNT_DIA_RE.finditer(line):
            sp_cbd = m_cbd.span()
            if any(not (sp_cbd[1] <= c0 or sp_cbd[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            _record_param(params, "hole_count", float(m_cbd.group("cb_count")), None, None, sid, frag.locator, raw_label="沉孔数量")
            _record_param(params, "counterbore_diameter", float(m_cbd.group("cb_dia")), None, None, sid, frag.locator, raw_label="沉孔直径")
            claimed_num_spans.append(sp_cbd)

        for m_bt in _BASE_TRIPLE_RE.finditer(line):
            sp_bt = m_bt.span()
            if any(not (sp_bt[1] <= c0 or sp_bt[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            _record_param(params, "width", float(m_bt.group("bw")), None, None, sid, frag.locator, raw_label="底板长")
            _record_param(params, "depth", float(m_bt.group("bd")), None, None, sid, frag.locator, raw_label="底板宽")
            _record_param(params, "thickness", float(m_bt.group("bt")), None, None, sid, frag.locator, raw_label="底板厚")
            claimed_num_spans.append(sp_bt)

        for m_bp in _BASE_PAIR_RE.finditer(line):
            sp_bp = m_bp.span()
            if any(not (sp_bp[1] <= c0 or sp_bp[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            _record_param(params, "width", float(m_bp.group("bw")), None, None, sid, frag.locator, raw_label="底板长")
            _record_param(params, "depth", float(m_bp.group("bd")), None, None, sid, frag.locator, raw_label="底板宽")
            claimed_num_spans.append(sp_bp)

        # Inline parameter & bolt pattern extraction
        for m_bolt in _BOLT_PATTERN_RE.finditer(line):
            sp_b = m_bolt.span()
            if any(not (sp_b[1] <= c0 or sp_b[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            cnt = float(m_bolt.group("count"))
            hdia = float(m_bolt.group("dia"))
            btu, btl, bzone = _parse_inline_tol_suffix(hdia, m_bolt.group("dia_tol"), has_dia_prefix=True)
            _record_param(params, "hole_count", cnt, None, None, sid, frag.locator)
            _record_param(params, "hole_diameter", hdia, btu, btl, sid, frag.locator, iso_zone=bzone)

        for m_hkv in _HOLE_KV_PATTERN_RE.finditer(line):
            sp_hkv = m_hkv.span()
            if any(not (sp_hkv[1] <= c0 or sp_hkv[0] >= c1) for c0, c1 in claimed_num_spans):
                continue
            hdia_kv = float(m_hkv.group("dia"))
            ktu, ktl, kzone = _parse_inline_tol_suffix(hdia_kv, m_hkv.group("dia_tol"), has_dia_prefix=True)
            _record_param(params, "hole_count", float(m_hkv.group("count")), None, None, sid, frag.locator)
            _record_param(params, "hole_diameter", hdia_kv, ktu, ktl, sid, frag.locator, iso_zone=kzone)

        _record_conversational_holes(params, line, claimed_num_spans, sid, frag.locator)

        for m_rbcd in _REV_BCD_RE.finditer(line):
            if "bolt_circle_diameter" not in params:
                _record_param(params, "bolt_circle_diameter", float(m_rbcd.group("val")), None, None, sid, frag.locator)

        for m_slp in _CONV_SLOT_PAIR_RE.finditer(line):
            _record_param(params, "slot_length", float(m_slp.group("slen")), None, None, sid, frag.locator)
            _record_param(params, "slot_width", float(m_slp.group("swid")), None, None, sid, frag.locator)

        step_matched_spans: list[tuple[int, int]] = []
        for m_step in _SHAFT_STEP_RE.finditer(line):
            dia = float(m_step.group("dia"))
            length = float(m_step.group("len"))
            dtu, dtl, dzone = _parse_inline_tol_suffix(dia, m_step.group("dia_tol"), has_dia_prefix=True)
            ltu, ltl, lzone = _parse_inline_tol_suffix(length, m_step.group("len_tol"), has_dia_prefix=False)
            shaft_steps.append((length, dia, sid))
            shaft_step_meta.append(((dtu, dtl, dzone), (ltu, ltl, lzone)))
            step_matched_spans.append(m_step.span())
            claimed_num_spans.append(m_step.span())

        for m_cstep in _CONV_SHAFT_STEP_RE.finditer(line):
            sp = m_cstep.span()
            if not any(not (sp[1] <= s0 or sp[0] >= s1) for s0, s1 in step_matched_spans):
                dia_c = float(m_cstep.group("dia"))
                len_c = float(m_cstep.group("len"))
                dtu_c, dtl_c, dzone_c = _parse_inline_tol_suffix(dia_c, m_cstep.group("dia_tol"), has_dia_prefix=True)
                ltu_c, ltl_c, lzone_c = _parse_inline_tol_suffix(len_c, m_cstep.group("len_tol"), has_dia_prefix=False)
                shaft_steps.append((len_c, dia_c, sid))
                shaft_step_meta.append(((dtu_c, dtl_c, dzone_c), (ltu_c, ltl_c, lzone_c)))
                step_matched_spans.append(sp)
                claimed_num_spans.append(sp)

        for pname, pattern in _PARAM_PATTERNS:
            for match in pattern.finditer(line):
                if step_matched_spans and pname in {"width", "height"} and any(
                    not (match.end() <= s0 or match.start() >= s1) for s0, s1 in step_matched_spans
                ):
                    continue
                tail = line[match.end() :]
                num_m = _NUMBER_TOL_RE.match(tail)
                if num_m:
                    abs_span = (match.end() + num_m.start(), match.end() + num_m.end())
                    if any(not (abs_span[1] <= c0 or abs_span[0] >= c1) for c0, c1 in claimed_num_spans):
                        continue
                    claimed_num_spans.append(abs_span)
                    val = float(num_m.group("val"))
                    has_dia = bool(re.search(_DIA_SYM, match.group(0)))
                    tol_u, tol_l, iso_z = _parse_tolerances_and_zone(
                        num_m, nominal_val=val, has_dia_prefix=has_dia, param_name=pname
                    )
                    _record_param(
                        params,
                        pname,
                        val,
                        tol_u,
                        tol_l,
                        sid,
                        frag.locator,
                        raw_label=match.group(0).strip(),
                        iso_zone=iso_z,
                    )

    # Detect conflicts across materials & numeric parameters
    selected_material: dict[str, str] | None = None
    if materials:
        first_mat, first_sid, first_loc = materials[0]
        selected_material = {"text": first_mat, "source_id": first_sid}
        for other_mat, _, other_loc in materials[1:]:
            if other_mat.casefold() != first_mat.casefold():
                conflicts.append(
                    f"material conflict: '{first_mat}' ({first_loc}) vs '{other_mat}' ({other_loc})"
                )
        # Ensure material is echoed in technical_notes with matching source_id for semantic audit
        if not any(
            n["source_id"] == first_sid and first_mat.casefold() in n["text"].casefold()
            for n in technical_notes
        ):
            mat_prefix = "材料：" if resolved_lang == "zh" else "Material: "
            technical_notes.append({"text": f"{mat_prefix}{first_mat}", "source_id": first_sid})

    # Disambiguate orthogonal Chinese planar "长 (length) + 宽 (width)" pairs so they map to
    # planar X (width) + Y (height) instead of colliding as duplicate `width` entries.
    if len(params.get("width", [])) == 2:
        w0, w1 = params["width"]
        is_len0 = bool(re.search(r"长|length", w0.raw_label, re.IGNORECASE))
        is_wid0 = bool(re.search(r"宽|width", w0.raw_label, re.IGNORECASE))
        is_len1 = bool(re.search(r"长|length", w1.raw_label, re.IGNORECASE))
        is_wid1 = bool(re.search(r"宽|width", w1.raw_label, re.IGNORECASE))
        if (is_len0 and not is_wid0 and is_wid1 and not is_len1) or (
            is_len1 and not is_wid1 and is_wid0 and not is_len0
        ):
            len_entry, wid_entry = (w0, w1) if is_len0 else (w1, w0)
            if "height" not in params:
                params["width"] = [len_entry]
                params["height"] = [wid_entry]
            elif "depth" not in params:
                params["width"] = [len_entry]
                params["depth"] = [wid_entry]

    def resolve_parameter(pname: str, entries: list[_SourcedParam]) -> _SourcedParam:
        primary = entries[0]
        chosen = primary
        for extra in entries[1:]:
            if not isclose(primary.value, extra.value, rel_tol=1e-6, abs_tol=1e-6):
                conflicts.append(
                    f"parameter '{pname}' conflict: {primary.value:g} ({primary.locator}) vs {extra.value:g} ({extra.locator})"
                )
            elif (
                chosen.tol_upper is None
                and chosen.tol_lower is None
                and chosen.iso_zone is None
                and (extra.tol_upper is not None or extra.tol_lower is not None or extra.iso_zone is not None)
            ):
                chosen = extra
        return chosen

    if gear_input:
        _merge_gear_hole_names(params)
    resolved_params = {name: resolve_parameter(name, entries) for name, entries in sorted(params.items())}

    # Apply one-shot supplemental follow-up reply / confirmed parameters with full provenance
    supp_params: dict[str, list[_SourcedParam]] = {}
    supp_sources: list[tuple[str, str, str]] = []
    if supplemental_text and supplemental_text.strip():
        supp_lines = [
            ln.strip()
            for raw_ln in re.split(r"(?:\r?\n|\\P)+", supplemental_text)
            for ln in (raw_ln,)
            if ln.strip()
        ]
        for s_idx, raw_s_line in enumerate(supp_lines, start=1):
            s_line = normalize_colloquial_mechanical_clauses(raw_s_line)
            s_loc = f"supplement line {s_idx}"
            s_id = hashlib.sha256(f"user-supplement:{s_idx}:{raw_s_line}".encode("utf-8")).hexdigest()[:16]
            supp_sources.append((raw_s_line, s_id, s_loc))
            provenance_map[s_id] = {
                "id": s_id,
                "file": "user-supplement.md",
                "locator": s_loc,
                "confidence": 1.0,
            }
            all_text = f"{all_text}\n{s_line}"
            if re.search(r"[\u4e00-\u9fff]", s_line) and title_block_language == "auto":
                resolved_lang = "zh"
            m_inl = _INLINE_MATERIAL_RE.search(s_line)
            if m_inl and selected_material is None:
                mat_txt = m_inl.group(1)
                selected_material = {"text": mat_txt, "source_id": s_id}
                mat_prefix = "材料：" if resolved_lang == "zh" else "Material: "
                technical_notes.append({"text": f"{mat_prefix}{mat_txt}", "source_id": s_id})
            s_claimed = _record_gear_parameters(supp_params, s_line, s_id, s_loc) if gear_input else []
            for m_slcb in _SLASH_COUNTERBORE_RE.finditer(s_line):
                th_c_s = float(m_slcb.group("th_count"))
                th_d_s = float(m_slcb.group("th_dia"))
                thtu_s, thtl_s, thz_s = _parse_inline_tol_suffix(th_d_s, m_slcb.group("th_tol"), has_dia_prefix=True)
                _record_param(supp_params, "hole_count", th_c_s, None, None, s_id, s_loc)
                _record_param(supp_params, "hole_diameter", th_d_s, thtu_s, thtl_s, s_id, s_loc, iso_zone=thz_s)
                if m_slcb.group("cb_count") is not None:
                    _record_param(supp_params, "hole_count", float(m_slcb.group("cb_count")), None, None, s_id, s_loc, raw_label="沉孔数量")
                _record_param(supp_params, "counterbore_diameter", float(m_slcb.group("cb_dia")), None, None, s_id, s_loc, raw_label="沉孔直径")
                _record_param(supp_params, "counterbore_depth", float(m_slcb.group("cb_depth")), None, None, s_id, s_loc, raw_label="沉孔深度")
                s_claimed.append(m_slcb.span())
            for m_scb in _COUNTERBORE_PAIR_RE.finditer(s_line):
                sp_scb = m_scb.span()
                if any(not (sp_scb[1] <= a or sp_scb[0] >= b) for a, b in s_claimed):
                    continue
                if m_scb.group("cb_count") is not None:
                    _record_param(supp_params, "hole_count", float(m_scb.group("cb_count")), None, None, s_id, s_loc, raw_label="沉孔数量")
                cb_dep_s = float(m_scb.group("cb_depth") or m_scb.group("cb_depth_x"))
                _record_param(supp_params, "counterbore_diameter", float(m_scb.group("cb_dia")), None, None, s_id, s_loc, raw_label="沉孔直径")
                _record_param(supp_params, "counterbore_depth", cb_dep_s, None, None, s_id, s_loc, raw_label="沉孔深度")
                s_claimed.append(sp_scb)
            for m_scbd in _COUNTERBORE_COUNT_DIA_RE.finditer(s_line):
                sp_scbd = m_scbd.span()
                if any(not (sp_scbd[1] <= a or sp_scbd[0] >= b) for a, b in s_claimed):
                    continue
                _record_param(supp_params, "hole_count", float(m_scbd.group("cb_count")), None, None, s_id, s_loc, raw_label="沉孔数量")
                _record_param(supp_params, "counterbore_diameter", float(m_scbd.group("cb_dia")), None, None, s_id, s_loc, raw_label="沉孔直径")
                s_claimed.append(sp_scbd)
            for m_sbt in _BASE_TRIPLE_RE.finditer(s_line):
                sp_sbt = m_sbt.span()
                if any(not (sp_sbt[1] <= a or sp_sbt[0] >= b) for a, b in s_claimed):
                    continue
                _record_param(supp_params, "width", float(m_sbt.group("bw")), None, None, s_id, s_loc, raw_label="底板长")
                _record_param(supp_params, "depth", float(m_sbt.group("bd")), None, None, s_id, s_loc, raw_label="底板宽")
                _record_param(supp_params, "thickness", float(m_sbt.group("bt")), None, None, s_id, s_loc, raw_label="底板厚")
                s_claimed.append(sp_sbt)
            for m_sbp in _BASE_PAIR_RE.finditer(s_line):
                sp_sbp = m_sbp.span()
                if any(not (sp_sbp[1] <= a or sp_sbp[0] >= b) for a, b in s_claimed):
                    continue
                _record_param(supp_params, "width", float(m_sbp.group("bw")), None, None, s_id, s_loc, raw_label="底板长")
                _record_param(supp_params, "depth", float(m_sbp.group("bd")), None, None, s_id, s_loc, raw_label="底板宽")
                s_claimed.append(sp_sbp)
            for m_b in _BOLT_PATTERN_RE.finditer(s_line):
                sp_sb = m_b.span()
                if any(not (sp_sb[1] <= a or sp_sb[0] >= b) for a, b in s_claimed):
                    continue
                hd_b = float(m_b.group("dia"))
                btu, btl, bz = _parse_inline_tol_suffix(hd_b, m_b.group("dia_tol"), has_dia_prefix=True)
                _record_param(supp_params, "hole_count", float(m_b.group("count")), None, None, s_id, s_loc)
                _record_param(supp_params, "hole_diameter", hd_b, btu, btl, s_id, s_loc, iso_zone=bz)
            for m_hkv in _HOLE_KV_PATTERN_RE.finditer(s_line):
                sp_shkv = m_hkv.span()
                if any(not (sp_shkv[1] <= a or sp_shkv[0] >= b) for a, b in s_claimed):
                    continue
                hd_kv = float(m_hkv.group("dia"))
                ktu, ktl, kz = _parse_inline_tol_suffix(hd_kv, m_hkv.group("dia_tol"), has_dia_prefix=True)
                _record_param(supp_params, "hole_count", float(m_hkv.group("count")), None, None, s_id, s_loc)
                _record_param(supp_params, "hole_diameter", hd_kv, ktu, ktl, s_id, s_loc, iso_zone=kz)
            _record_conversational_holes(supp_params, s_line, s_claimed, s_id, s_loc)
            for m_rbcd in _REV_BCD_RE.finditer(s_line):
                _record_param(supp_params, "bolt_circle_diameter", float(m_rbcd.group("val")), None, None, s_id, s_loc)
            for m_slp in _CONV_SLOT_PAIR_RE.finditer(s_line):
                _record_param(supp_params, "slot_length", float(m_slp.group("slen")), None, None, s_id, s_loc)
                _record_param(supp_params, "slot_width", float(m_slp.group("swid")), None, None, s_id, s_loc)
            s_step_spans: list[tuple[int, int]] = []
            for m_st in _SHAFT_STEP_RE.finditer(s_line):
                sd = float(m_st.group("dia"))
                sl = float(m_st.group("len"))
                dtu, dtl, dz = _parse_inline_tol_suffix(sd, m_st.group("dia_tol"), has_dia_prefix=True)
                ltu, ltl, lz = _parse_inline_tol_suffix(sl, m_st.group("len_tol"), has_dia_prefix=False)
                shaft_steps.append((sl, sd, s_id))
                shaft_step_meta.append(((dtu, dtl, dz), (ltu, ltl, lz)))
                s_step_spans.append(m_st.span())
                s_claimed.append(m_st.span())
            for m_cst in _CONV_SHAFT_STEP_RE.finditer(s_line):
                sp = m_cst.span()
                if not any(not (sp[1] <= a or sp[0] >= b) for a, b in s_step_spans):
                    sd_c = float(m_cst.group("dia"))
                    sl_c = float(m_cst.group("len"))
                    dtu_c, dtl_c, dz_c = _parse_inline_tol_suffix(sd_c, m_cst.group("dia_tol"), has_dia_prefix=True)
                    ltu_c, ltl_c, lz_c = _parse_inline_tol_suffix(sl_c, m_cst.group("len_tol"), has_dia_prefix=False)
                    shaft_steps.append((sl_c, sd_c, s_id))
                    shaft_step_meta.append(((dtu_c, dtl_c, dz_c), (ltu_c, ltl_c, lz_c)))
                    s_step_spans.append(sp)
                    s_claimed.append(sp)
            for pname, pat in _PARAM_PATTERNS:
                for match in pat.finditer(s_line):
                    if s_step_spans and pname in {"width", "height"} and any(
                        not (match.end() <= a or match.start() >= b) for a, b in s_step_spans
                    ):
                        continue
                    nm = _NUMBER_TOL_RE.match(s_line[match.end() :])
                    if nm:
                        abs_sp = (match.end() + nm.start(), match.end() + nm.end())
                        if any(not (abs_sp[1] <= a or abs_sp[0] >= b) for a, b in s_claimed):
                            continue
                        s_claimed.append(abs_sp)
                        sval = float(nm.group("val"))
                        has_dia_s = bool(re.search(_DIA_SYM, match.group(0)))
                        tu, tl, sz = _parse_tolerances_and_zone(
                            nm, nominal_val=sval, has_dia_prefix=has_dia_s, param_name=pname
                        )
                        _record_param(supp_params, pname, sval, tu, tl, s_id, s_loc,
                                      raw_label=match[0].strip() if gear_input else "", iso_zone=sz)
        if gear_input:
            _merge_gear_hole_names(supp_params)
        for pname, s_entries in supp_params.items():
            # A follow-up may resolve a previous conflict, but its own values
            # must agree before the drawing can be published.
            conflicts = [c for c in conflicts if f"parameter '{pname}' conflict:" not in c]
            resolved_params[pname] = resolve_parameter(pname, s_entries)

    llm_supp = try_llm_semantic_brief_supplement(fragments)
    if llm_supp:
        llm_params = llm_supp.get("parameters", llm_supp) if isinstance(llm_supp.get("parameters"), dict) else llm_supp
        for k_llm, v_llm in llm_params.items():
            if isinstance(v_llm, (int, float)) and not isinstance(v_llm, bool) and k_llm not in resolved_params:
                resolved_params[k_llm] = _SourcedParam(
                    value=float(v_llm),
                    tol_upper=None,
                    tol_lower=None,
                    source_id=first_source_id,
                    locator=fragments[0].locator,
                    raw_label=k_llm,
                )

    if confirmed_parameters:
        for k, raw_val in confirmed_parameters.items():
            if raw_val is None:
                continue
            fval = float(raw_val)
            if gear_input and (isinstance(raw_val, bool) or not isfinite(fval)):
                conflicts.append(f"齿轮参数需要有限数值 ({k})")
                continue
            c_loc = f"confirmed_parameters.{k}"
            c_id = hashlib.sha256(f"confirmed-param:{k}:{fval:g}".encode("utf-8")).hexdigest()[:16]
            provenance_map[c_id] = {
                "id": c_id,
                "file": "confirmed-parameters",
                "locator": c_loc,
                "confidence": 1.0,
            }
            if gear_input:
                k = {"hole_count": "web_hole_count", "hole_diameter": "web_hole_diameter",
                     "bolt_circle_diameter": "web_hole_pcd"}.get(k, k)
                if k.endswith("_mm") and k[:-3] in {*_GEAR_LABELS, *_GEAR_DIAMETERS, "face_width", "bore_diameter"}:
                    k = k[:-3]
            resolved_params[str(k)] = _SourcedParam(fval, None, None, c_id, c_loc)
            conflicts = [c for c in conflicts if f"parameter '{k}' conflict:" not in c]

    # Infer part family if "auto"
    inferred_family = _infer_family(part_family, all_text, resolved_params, shaft_steps, gear_input=gear_input)
    if gear_input and _GEAR_FROM_ASSEMBLY.search(all_text) and not parts_list:
        drawing_type = "part"
    elif gear_input and (drawing_type == "assembly" or _GEAR_ASSEMBLY.search(all_text)):
        # The single-wheel generator has no assembly coordinates or occlusion model.
        drawing_type = "assembly"
        inferred_family = "gear-assembly"
        missing.append(
            "齿轮总装需按轴系布置逐件投影，请提供各齿轮尺寸、轴线位置、轴径、轴向位置和装配遮挡关系"
            " / Gear assembly requires each gear profile, shaft locations and diameters, axial positions and occlusions"
        )

    if inferred_family == "flange":
        # Numeric confirmations can resolve choices but cannot change which
        # features are actually supported by the single-pattern template.
        sources = [(normalize_chinese_numerals_in_text(f.text), f.id[:16], f.locator) for f in original_fragments]
        answers = [(normalize_chinese_numerals_in_text(t), sid, loc) for t, sid, loc in supp_sources]
        hole_lines = [text for text, _, _ in sources + answers]
        undecided: set[str] = set()
        # Keep the definite half of "4 or 6 holes Ø12" / "4 holes Ø12 or
        # Ø14", with its own provenance, for a one-parameter clarification.
        for key, pattern, other, group in (
            ("hole_count", _UNCERTAIN_FLANGE_COUNT_RE, "hole_diameter", "diameter"),
            ("hole_diameter", _UNCERTAIN_FLANGE_DIAMETER_RE, "hole_count", "count"),
        ):
            explicit: list[_SourcedParam] = []
            for text, sid, loc in sources + answers:
                for m in pattern.finditer(text):
                    if (confirmed_parameters or {}).get(key) is None and (key not in supp_params or (text, sid, loc) in answers):
                        undecided.add(key)
                    if (confirmed_parameters or {}).get(other) is not None or other in supp_params:
                        continue
                    if m[group] and (group != "count" or re.match(r"[^，,。；;\n]{0,24}孔", text[m.end():])):
                        explicit.append(_SourcedParam(float(m[group]), None, None, sid, loc))
            if explicit:
                if other in resolved_params:
                    explicit.insert(0, resolved_params[other])
                resolved_params[other] = resolve_parameter(other, explicit)

        count = resolved_params.get("hole_count")
        needs_count = (
            count is not None and (
                not float(count.value).is_integer()
                or (count.value == 1 and re.search(r"均布|均匀分布", all_text) is not None)
            )
        ) or "hole_count" in undecided
        if needs_count:
            resolved_params.pop("hole_count", None)
            missing.append("confirm a single integer hole_count for the flange bolt pattern")
        needs_diameter = "hole_diameter" in undecided
        if needs_diameter:
            resolved_params.pop("hole_diameter", None)
            missing.append("confirm a single hole_diameter for the flange bolt pattern")
        if any(_EXTRA_FLANGE_HOLES_RE.search(line) for line in hole_lines):
            missing.append("additional flange holes require a separate pattern and positions")
        if (
            "counterbore_diameter" in resolved_params or "counterbore_depth" in resolved_params
            or any(_SPECIAL_FLANGE_HOLE_RE.search(line) for line in hole_lines)
        ):
            missing.append("flange hole type requires clarification: only plain through-holes are supported")

    if sheet_size is None:
        sheet_size = "A3"
        assumptions.append("sheet size defaulted to A3")

    entities_dump: list[dict[str, Any]] = []
    view_indices: dict[str, list[int]] = {}
    dimensions_dump: list[dict[str, Any]] = []
    geo_params: dict[str, Any] = {k: v.value for k, v in resolved_params.items()}
    if inferred_family == "gear-assembly":
        geo_params["part_family"] = inferred_family
    param_prov_items: list[dict[str, Any]] = []

    def _prov_fields(sid: str | None, loc_override: str | None = None) -> tuple[str | None, str | None, str | None]:
        if not sid or sid not in provenance_map:
            return None, None, None
        ent_p = provenance_map[sid]
        return sid, str(ent_p["file"]), str(loc_override or ent_p["locator"])

    def _rec_user(
        name: str,
        label_zh: str,
        label_en: str,
        value: float | int | str,
        sp: _SourcedParam,
        *,
        unit: str = "mm",
        affects_mating: bool = True,
    ) -> None:
        sid, sfile, sloc = _prov_fields(sp.source_id, sp.locator)
        clean_v: float | int | str = (
            int(round(value))
            if unit in {"", "个"} and isinstance(value, (int, float)) and float(value).is_integer()
            else (round(value, 4) if isinstance(value, float) else value)
        )
        param_prov_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "user_specified",
                "affects_mating": affects_mating,
                "formula": None,
                "source_id": sid,
                "source_file": sfile,
                "source_locator": sloc,
            }
        )

    def _rec_derived(
        name: str,
        label_zh: str,
        label_en: str,
        value: float | int | str,
        formula: str,
        base_sid: str,
        *,
        unit: str = "mm",
        affects_mating: bool = True,
    ) -> None:
        sid, sfile, sloc = _prov_fields(base_sid)
        clean_v: float | int | str = round(value, 4) if isinstance(value, float) else value
        param_prov_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "derived",
                "affects_mating": affects_mating,
                "formula": formula,
                "source_id": sid,
                "source_file": sfile,
                "source_locator": sloc,
            }
        )

    def _rec_assumed(
        name: str,
        label_zh: str,
        label_en: str,
        value: float | int | str,
        formula: str,
        *,
        unit: str = "mm",
        affects_mating: bool = True,
        assumption_note: str | None = None,
    ) -> None:
        clean_v: float | int | str = (
            int(round(value))
            if unit in {"", "个"} and isinstance(value, (int, float)) and float(value).is_integer()
            else (round(value, 4) if isinstance(value, float) else value)
        )
        param_prov_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "system_assumed",
                "affects_mating": affects_mating,
                "formula": formula,
                "source_id": None,
                "source_file": None,
                "source_locator": None,
            }
        )
        val_disp = f"{clean_v:g} {unit}".strip() if isinstance(clean_v, (int, float)) else str(clean_v)
        note = assumption_note or (
            f"{name} ({label_zh}) unconfirmed; defaulted to {val_disp} ({formula})"
            if affects_mating
            else f"{name} ({label_zh}) defaulted to {val_disp} ({formula})"
        )
        if note not in assumptions:
            assumptions.append(note)

    # Build geometry & validate completeness/feasibility for the chosen family
    if inferred_family == "flange":
        if "outer_diameter" not in resolved_params:
            missing.append("missing required parameter for flange: outer_diameter")
        else:
            od = resolved_params["outer_diameter"]
            bore = resolved_params["bore_diameter"].value if "bore_diameter" in resolved_params else 0.0
            th = resolved_params["thickness"].value if "thickness" in resolved_params else 20.0
            is_explicit_blind = bool(re.search(r"盲板|盲法兰|无内孔|实心|blind\s*flange", all_text, re.IGNORECASE))
            _rec_user("outer_diameter", "外径", "Outer Diameter", od.value, od, unit="mm", affects_mating=True)
            if "bore_diameter" in resolved_params:
                _rec_user("bore_diameter", "内孔", "Bore Diameter", bore, resolved_params["bore_diameter"], unit="mm", affects_mating=True)
            elif is_explicit_blind:
                _rec_derived("bore_diameter", "内孔", "Bore Diameter", 0.0, "盲法兰无中心通孔", od.source_id, unit="mm", affects_mating=True)
            else:
                _rec_assumed(
                    "bore_diameter",
                    "内孔",
                    "Bore Diameter",
                    0.0,
                    "未指定内孔，暂按盲盘 0 mm",
                    unit="mm",
                    affects_mating=True,
                    assumption_note="flange bore_diameter (内孔) unconfirmed; defaulted to 0 mm (solid disk)",
                )
            if "thickness" in resolved_params:
                _rec_user("thickness", "厚度", "Thickness", th, resolved_params["thickness"], unit="mm", affects_mating=True)
            else:
                _rec_assumed(
                    "thickness",
                    "厚度",
                    "Thickness",
                    th,
                    "经验示意厚度 20 mm",
                    unit="mm",
                    affects_mating=True,
                    assumption_note="flange thickness defaulted to 20 mm",
                )
            hc = int(round(resolved_params["hole_count"].value)) if "hole_count" in resolved_params else 0
            bcd = resolved_params["bolt_circle_diameter"].value if "bolt_circle_diameter" in resolved_params else None
            hd = resolved_params["hole_diameter"].value if "hole_diameter" in resolved_params else None
            mentions_holes = bool(_MOUNTING_HOLE_MENTION_RE.search(all_text)) or bcd is not None or hd is not None
            if mentions_holes and hc <= 0 and not needs_count:
                missing.append("missing or unparsed mounting hole_count despite bolt/mounting hole description")
            if (hc > 0 or mentions_holes) and bcd is None:
                missing.append("missing required parameter for flange bolt pattern: bolt_circle_diameter")
            if (hc > 0 or mentions_holes) and hd is None and not needs_diameter:
                missing.append("missing required parameter for flange bolt pattern: hole_diameter")
            if not missing and hc > 0 and bcd is not None and hd is not None:
                _rec_user("bolt_circle_diameter", "节圆直径", "Bolt Circle Diameter", bcd, resolved_params["bolt_circle_diameter"], unit="mm", affects_mating=True)
                _rec_user("hole_count", "螺栓孔数", "Bolt Hole Count", hc, resolved_params["hole_count"], unit="个", affects_mating=True)
                _rec_user("hole_diameter", "螺栓孔径", "Bolt Hole Diameter", hd, resolved_params["hole_diameter"], unit="mm", affects_mating=True)
            if not missing:
                try:
                    built = build_flange_geometry(
                        FlangeParameters(
                            outer_diameter=od.value,
                            bore_diameter=bore,
                            thickness=th,
                            bolt_circle_diameter=bcd,
                            hole_diameter=hd,
                            hole_count=hc,
                        ),
                        source_id=od.source_id,
                        include_right_section=(not requested_views or any(v in requested_views for v in ("left", "right", "top", "section-A"))),
                        three_views=(not requested_views or "top" in requested_views or "left" in requested_views),
                    )
                    if not _flange_start_matches(hole_lines, built, bcd, hd):
                        missing.append("flange first-hole angle requires clarification or a rotated pattern")
                    else:
                        requested_views = built.views
                        entities_dump = [e.model_dump(mode="json") for e in built.entities]
                        view_indices = built.view_entity_indices
                        dimensions_dump = _attach_tolerances(built.dimensions, resolved_params, param_prov_items)
                        geo_params.update(built.parameters)
                except ValueError as exc:
                    conflicts.append(f"flange geometric constraint violation: {exc}")

    elif inferred_family == "stepped-shaft":
        if not shaft_steps:
            missing.append("missing required shaft steps (e.g. '轴段1: Φ30×50')")
        else:
            bore_d_shaft = resolved_params["bore_diameter"].value if "bore_diameter" in resolved_params else 0.0
            sum_step_len = sum(l for l, _, _ in shaft_steps)
            if "width" in resolved_params:
                w_tot = resolved_params["width"]
                if not isclose(w_tot.value, sum_step_len, rel_tol=1e-4, abs_tol=1e-2):
                    conflicts.append(
                        f"stepped-shaft total_length ({w_tot.value:g} mm) conflicts with sum of shaft steps ({sum_step_len:g} mm)"
                    )
                else:
                    _rec_user("width", "轴总长", "Total Length", w_tot.value, w_tot, unit="mm", affects_mating=True)
            if "bore_diameter" in resolved_params:
                _rec_user(
                    "bore_diameter",
                    "中心通孔",
                    "Center Bore",
                    bore_d_shaft,
                    resolved_params["bore_diameter"],
                    unit="mm",
                    affects_mating=True,
                )
            for s_idx, (s_len, s_dia, s_sid) in enumerate(shaft_steps, start=1):
                s_loc = str(provenance_map.get(s_sid, {}).get("locator", "line 1"))
                (dtu, dtl, dzone), (ltu, ltl, lzone) = (
                    shaft_step_meta[s_idx - 1]
                    if s_idx - 1 < len(shaft_step_meta)
                    else ((None, None, None), (None, None, None))
                )
                sp_dia = _SourcedParam(s_dia, dtu, dtl, s_sid, s_loc, raw_label=f"轴段{s_idx}直径", iso_zone=dzone)
                sp_len = _SourcedParam(s_len, ltu, ltl, s_sid, s_loc, raw_label=f"轴段{s_idx}长度", iso_zone=lzone)
                resolved_params[f"step_{s_idx}_dia"] = sp_dia
                resolved_params[f"step_{s_idx}_len"] = sp_len
                _rec_user(
                    f"step_{s_idx}_dia",
                    f"轴段{s_idx}外径",
                    f"Step {s_idx} Diameter",
                    s_dia,
                    sp_dia,
                    unit="mm",
                    affects_mating=True,
                )
                _rec_user(
                    f"step_{s_idx}_len",
                    f"轴段{s_idx}长度",
                    f"Step {s_idx} Length",
                    s_len,
                    sp_len,
                    unit="mm",
                    affects_mating=True,
                )
            if not conflicts:
                try:
                    built = build_stepped_shaft_geometry(
                        SteppedShaftParameters(
                            steps=[(l, d) for l, d, _ in shaft_steps],
                            bore_diameter=bore_d_shaft,
                        ),
                        source_id=shaft_steps[0][2],
                        include_right_view=(not requested_views or any(v in requested_views for v in ("left", "right", "top"))),
                        three_views=(not requested_views or "top" in requested_views or "left" in requested_views),
                    )
                    if "width" not in resolved_params:
                        _rec_derived(
                            "total_length_mm",
                            "轴总长",
                            "Total Length",
                            built.parameters["total_length_mm"],
                            "L = ∑各轴段长度",
                            shaft_steps[0][2],
                            unit="mm",
                            affects_mating=True,
                        )
                    _rec_derived(
                        "max_diameter_mm",
                        "最大外径",
                        "Max Diameter",
                        built.parameters["max_diameter_mm"],
                        "Dmax = max(各轴段直径)",
                        shaft_steps[0][2],
                        unit="mm",
                        affects_mating=False,
                    )
                    shaft_dims = [dict(d) for d in built.dimensions]
                    front_step_indices: list[int] = list(built.parameters.get("front_step_indices", []))
                    if (
                        len(shaft_steps) == 1
                        and "width" not in params
                        and (
                            resolved_params["step_1_len"].tol_upper is not None
                            or resolved_params["step_1_len"].tol_lower is not None
                        )
                    ):
                        for d_item in shaft_dims:
                            if d_item.get("param_key") == "width":
                                d_item["param_key"] = "step_1_len"
                    existing_pkeys = {str(d.get("param_key") or "") for d in shaft_dims}
                    for s_idx, (s_len, s_dia, s_sid) in enumerate(shaft_steps, start=1):
                        if s_idx - 1 >= len(front_step_indices):
                            continue
                        f_box_idx = front_step_indices[s_idx - 1]
                        dia_key = f"step_{s_idx}_dia"
                        len_key = f"step_{s_idx}_len"
                        sp_d = resolved_params[dia_key]
                        sp_l = resolved_params[len_key]
                        if dia_key not in existing_pkeys and (
                            sp_d.tol_upper is not None or sp_d.tol_lower is not None or sp_d.iso_zone is not None
                        ):
                            shaft_dims.append(
                                {
                                    "kind": "diameter",
                                    "value": s_dia,
                                    "source_id": s_sid,
                                    "owner_view": "front",
                                    "target_entity_index": f_box_idx,
                                    "orientation": "vertical",
                                    "prefix": "⌀",
                                    "param_key": dia_key,
                                }
                            )
                            existing_pkeys.add(dia_key)
                        if len_key not in existing_pkeys and (
                            sp_l.tol_upper is not None or sp_l.tol_lower is not None or sp_l.iso_zone is not None
                        ):
                            shaft_dims.append(
                                {
                                    "kind": "linear",
                                    "value": s_len,
                                    "source_id": s_sid,
                                    "owner_view": "front",
                                    "target_entity_index": f_box_idx,
                                    "orientation": "horizontal",
                                    "param_key": len_key,
                                }
                            )
                            existing_pkeys.add(len_key)
                    requested_views = built.views
                    entities_dump = [e.model_dump(mode="json") for e in built.entities]
                    view_indices = built.view_entity_indices
                    dimensions_dump = _attach_tolerances(shaft_dims, resolved_params, param_prov_items)
                    geo_params.update(
                        {k: v for k, v in built.parameters.items() if k != "front_step_indices"}
                    )
                except ValueError as exc:
                    conflicts.append(f"stepped-shaft geometric constraint violation: {exc}")

    elif inferred_family == "slotted-bracket":
        req_keys = ("width", "height", "slot_length", "slot_width")
        absent = [k for k in req_keys if k not in resolved_params]
        if absent:
            for k in absent:
                missing.append(f"missing required parameter for slotted-bracket: {k}")
        else:
            w_p = resolved_params["width"]
            h_p_sb = resolved_params["height"]
            sl_p = resolved_params["slot_length"]
            sw_p = resolved_params["slot_width"]
            th = resolved_params["thickness"].value if "thickness" in resolved_params else 12.0
            cr = resolved_params["corner_radius"].value if "corner_radius" in resolved_params else min(8.0, min(w_p.value, h_p_sb.value) * 0.15)
            hd = resolved_params["hole_diameter"].value if "hole_diameter" in resolved_params else None
            hi = resolved_params["hole_inset"].value if "hole_inset" in resolved_params else 16.0
            _rec_user("width", "板宽", "Plate Width", w_p.value, w_p, unit="mm", affects_mating=True)
            _rec_user("height", "板高", "Plate Height", h_p_sb.value, h_p_sb, unit="mm", affects_mating=True)
            _rec_user("slot_length", "腰形槽长", "Slot Length", sl_p.value, sl_p, unit="mm", affects_mating=True)
            _rec_user("slot_width", "腰形槽宽", "Slot Width", sw_p.value, sw_p, unit="mm", affects_mating=True)
            if "thickness" in resolved_params:
                _rec_user("thickness", "板厚", "Thickness", th, resolved_params["thickness"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("thickness", "板厚", "Thickness", th, "经验示意板厚 12 mm", unit="mm", affects_mating=True)
            if "corner_radius" in resolved_params:
                _rec_user("corner_radius", "圆角半径", "Corner Radius", cr, resolved_params["corner_radius"], unit="mm", affects_mating=False)
            else:
                _rec_assumed("corner_radius", "圆角半径", "Corner Radius", round(cr, 2), "min(8, 0.15×短边) 示意圆角", unit="mm", affects_mating=False)
            if hd is not None:
                _rec_user("hole_diameter", "安装孔径", "Mounting Hole Diameter", hd, resolved_params["hole_diameter"], unit="mm", affects_mating=True)
                if "hole_inset" in resolved_params:
                    _rec_user("hole_inset", "安装孔边距", "Hole Inset", hi, resolved_params["hole_inset"], unit="mm", affects_mating=True)
                else:
                    _rec_assumed("hole_inset", "安装孔边距", "Hole Inset", hi, "经验示意孔边距 16 mm", unit="mm", affects_mating=True)
            try:
                built = build_slotted_bracket_geometry(
                    SlottedBracketParameters(
                        width=w_p.value,
                        height=h_p_sb.value,
                        thickness=th,
                        corner_radius=cr,
                        slot_length=sl_p.value,
                        slot_width=sw_p.value,
                        hole_diameter=hd,
                        hole_inset=hi,
                    ),
                    source_id=w_p.source_id,
                    include_top_view=(not requested_views or any(v in requested_views for v in ("top", "left", "right"))),
                    three_views=(not requested_views or "left" in requested_views or ("top" not in requested_views)),
                    flat_orientation=True,
                )
                requested_views = built.views
                entities_dump = [e.model_dump(mode="json") for e in built.entities]
                view_indices = built.view_entity_indices
                dimensions_dump = _attach_tolerances(built.dimensions, resolved_params, param_prov_items)
                geo_params.update(built.parameters)
            except ValueError as exc:
                conflicts.append(f"slotted-bracket geometric constraint violation: {exc}")

    elif inferred_family in {"spur-gear", "gear-section"}:
        m_p = resolved_params.get("module_mm")
        z_p = resolved_params.get("teeth")
        supplied = {key: resolved_params[key] for key in _GEAR_DIAMETERS if key in resolved_params}
        direct = (
            inferred_family == "gear-section"
            or _GEAR_MEASURED_ONLY.search(_GEAR_ZERO_MODIFIER.sub("", all_text)) is not None
            or any(resolved_params[k].value for k in (
                "helix_angle", "helix_angle_deg", "profile_shift", "profile_shift_coefficient", "normal_module_mm",
            ) if k in resolved_params)
            or len(supplied) == 3
            or (bool(supplied) and (m_p is None or z_p is None))
        )
        if z_p is not None:
            if not z_p.value.is_integer() or z_p.value <= 0:
                conflicts.append("齿数应为正整数 (teeth)")
        if m_p is not None:
            if m_p.value <= 0:
                conflicts.append("模数应为正数 (module_mm)")
            _rec_user("module_mm", "模数", "Module", m_p.value, m_p)
        if z_p is not None and z_p.value.is_integer():
            _rec_user("teeth", "齿数", "Teeth", int(z_p.value), z_p, unit="")
        for key, param in supplied.items():
            _rec_user(key, *_GEAR_DIAMETERS[key], param.value, param)

        if direct:
            for key, (label, _) in _GEAR_DIAMETERS.items():
                if key not in supplied:
                    missing.append(f"请按原图提供{label} ({key})，不套用标准直齿公式")
        else:
            if m_p is None:
                missing.append("missing required parameter for spur-gear: module_mm")
            if z_p is None:
                missing.append("missing required parameter for spur-gear: teeth")
            if m_p and z_p and not conflicts:
                m, z = m_p.value, int(z_p.value)
                for key, label, en, factor, formula in (
                    ("pitch_diameter", "分度圆", "Pitch Diameter", z, "d = m×z"),
                    ("tip_diameter", "齿顶圆", "Tip Diameter", z + 2, "da = m×(z+2)"),
                    ("root_diameter", "齿根圆", "Root Diameter", z - 2.5, "df = m×(z-2.5)"),
                ):
                    if key not in supplied:
                        _rec_derived(key, label, en, round(m * factor, 4), f"{formula} = {m:g}×{factor:g}",
                                     m_p.source_id, affects_mating=key == "pitch_diameter")
                    elif not isclose(supplied[key].value, m * factor, abs_tol=1e-6):
                        conflicts.append(f"{label} ({key}) 与标准直齿参数不符，请提供原图的齿顶圆、分度圆和齿根圆直径")

        gear_options = _gear_section_options(all_text, resolved_params, missing, conflicts, measured=direct)
        for hole_key, pattern in (("web_hole_count", _UNCERTAIN_FLANGE_COUNT_RE),
                                  ("web_hole_diameter", _UNCERTAIN_FLANGE_DIAMETER_RE)):
            entry = resolved_params.get(hole_key)
            if entry and pattern.search(all_text) and provenance_map[entry.source_id]["file"] != "confirmed-parameters":
                if hole_key not in supp_params or pattern.search(supplemental_text or ""):
                    missing.append(f"请明确唯一的{_GEAR_HOLE_LABELS[hole_key][0]} ({hole_key})")
        for key, value in gear_options.items():
            unit = {"web_hole_count": "个", "web_hole_angle_deg": "°"}.get(key, "mm")
            _rec_user(key, *_GEAR_LABELS[key], value, resolved_params[key], unit=unit)
        face = resolved_params.get("face_width") or resolved_params.get("thickness")
        bore = resolved_params.get("bore_diameter")
        if face:
            _rec_user("face_width", "齿宽", "Face Width", face.value, face)
        if bore:
            _rec_user("bore_diameter", "轴孔", "Bore Diameter", bore.value, bore)
        if not missing and not conflicts:
            if gear_options.get("web_hole_count") and "web_hole_angle_deg" not in gear_options:
                _rec_assumed(
                    "web_hole_angle_deg", *_GEAR_HOLE_LABELS["web_hole_angle_deg"], 0,
                    "从主剖上侧对应的端视图 +Y 轴逆时针量取，首孔相位待确认", unit="°", affects_mating=True,
                )
            try:
                if direct:
                    assert face and bore
                    gear = GearSectionParameters(
                        **{key: p.value for key, p in supplied.items()},
                        face_width=face.value, bore_diameter=bore.value, **gear_options,
                    )
                    gear_source = supplied["pitch_diameter"].source_id
                else:
                    assert m_p and z_p
                    fw = face.value if face else round(m_p.value * 9.0, 1)
                    bd = bore.value if bore else round(max(16.0, m_p.value * z_p.value * 0.26), 1)
                    if not face:
                        _rec_assumed("face_width", "齿宽", "Face Width", fw, "9×m 经验示意值")
                    if not bore:
                        _rec_assumed("bore_diameter", "轴孔", "Bore Diameter", bd, "max(16, 0.26×m×z) 经验示意值")
                    gear = SpurGearParameters(
                        module_mm=m_p.value, teeth=int(z_p.value), face_width=fw, bore_diameter=bd, **gear_options,
                    )
                    gear_source = m_p.source_id
                built = build_gear_geometry(gear, source_id=gear_source)
                requested_views = built.views
                entities_dump = [e.model_dump(mode="json") for e in built.entities]
                view_indices = built.view_entity_indices
                dimensions_dump = _attach_tolerances(built.dimensions, resolved_params, param_prov_items)
                geo_params.update(built.parameters)
                if project_name is None:
                    if direct:
                        project_name = "圆柱齿轮" if resolved_lang == "zh" else "Cylindrical Gear"
                    else:
                        project_name = "直齿圆柱齿轮" if resolved_lang == "zh" else "Spur Gear"
            except ValueError as exc:
                conflicts.append(f"{inferred_family} geometric constraint violation: {exc}")

    elif inferred_family == "bearing-cap":
        od_p = resolved_params.get("outer_diameter")
        if od_p is None:
            missing.append("missing required parameter for bearing-cap: outer_diameter")
        else:
            fd = od_p.value
            spigot = resolved_params["spigot_diameter"].value if "spigot_diameter" in resolved_params else round(fd * 0.68, 1)
            bore = resolved_params["bore_diameter"].value if "bore_diameter" in resolved_params else round(spigot * 0.46, 1)
            th_tot = resolved_params["height"].value if "height" in resolved_params else round(fd * 0.25, 1)
            tf = resolved_params["thickness"].value if "thickness" in resolved_params else round(th_tot * 0.36, 1)
            hc = int(round(resolved_params["hole_count"].value)) if "hole_count" in resolved_params else 6
            hd = resolved_params["hole_diameter"].value if "hole_diameter" in resolved_params else 9.0
            bcd = resolved_params["bolt_circle_diameter"].value if "bolt_circle_diameter" in resolved_params else round((fd + spigot) / 2.0, 1)
            _rec_user("outer_diameter", "凸缘外径", "Flange Diameter", fd, od_p, unit="mm", affects_mating=True)
            if "spigot_diameter" in resolved_params:
                _rec_user("spigot_diameter", "止口直径", "Spigot Diameter", spigot, resolved_params["spigot_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("spigot_diameter", "止口直径", "Spigot Diameter", spigot, "0.68×凸缘外径 经验示意值", unit="mm", affects_mating=True)
            if "bore_diameter" in resolved_params:
                _rec_user("bore_diameter", "轴通孔径", "Bore Diameter", bore, resolved_params["bore_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("bore_diameter", "轴通孔径", "Bore Diameter", bore, "0.46×止口直径 经验示意值", unit="mm", affects_mating=True)
            if "bolt_circle_diameter" in resolved_params:
                _rec_user("bolt_circle_diameter", "螺钉节圆直径", "Bolt Circle Diameter", bcd, resolved_params["bolt_circle_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("bolt_circle_diameter", "螺钉节圆直径", "Bolt Circle Diameter", bcd, "(凸缘外径+止口直径)/2 经验示意值", unit="mm", affects_mating=True)
            if "hole_count" in resolved_params:
                _rec_user("hole_count", "螺钉孔数", "Bolt Hole Count", hc, resolved_params["hole_count"], unit="个", affects_mating=True)
            else:
                _rec_assumed("hole_count", "螺钉孔数", "Bolt Hole Count", hc, "经验示意 6 孔", unit="个", affects_mating=True)
            if "hole_diameter" in resolved_params:
                _rec_user("hole_diameter", "螺钉孔径", "Bolt Hole Diameter", hd, resolved_params["hole_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("hole_diameter", "螺钉孔径", "Bolt Hole Diameter", hd, "经验示意 Φ9 mm", unit="mm", affects_mating=True)
            if "height" in resolved_params:
                _rec_user("height", "总高度", "Total Height", th_tot, resolved_params["height"], unit="mm", affects_mating=False)
            else:
                _rec_assumed("height", "总高度", "Total Height", th_tot, "0.25×凸缘外径 经验示意值", unit="mm", affects_mating=False)
            if "thickness" in resolved_params:
                _rec_user("thickness", "凸缘厚度", "Flange Thickness", tf, resolved_params["thickness"], unit="mm", affects_mating=False)
            else:
                _rec_assumed("thickness", "凸缘厚度", "Flange Thickness", tf, "0.36×总高 经验示意值", unit="mm", affects_mating=False)
            try:
                built = build_bearing_cap_geometry(
                    BearingCapParameters(
                        flange_diameter=fd,
                        spigot_diameter=spigot,
                        bore_diameter=bore,
                        total_height=th_tot,
                        flange_thickness=tf,
                        bolt_circle_diameter=bcd,
                        hole_diameter=hd,
                        hole_count=hc,
                    ),
                    source_id=od_p.source_id,
                )
                requested_views = built.views
                entities_dump = [e.model_dump(mode="json") for e in built.entities]
                view_indices = built.view_entity_indices
                dimensions_dump = _attach_tolerances(built.dimensions, resolved_params, param_prov_items)
                geo_params.update(built.parameters)
                if project_name is None:
                    project_name = "轴承透盖" if resolved_lang == "zh" else "Bearing Cap"
            except ValueError as exc:
                conflicts.append(f"bearing-cap geometric constraint violation: {exc}")

    elif inferred_family == "ribbed-bracket":
        w_p = resolved_params.get("width")
        h_p = resolved_params.get("height")
        if w_p is None:
            missing.append("missing required parameter for ribbed-bracket: width (base_length)")
        if h_p is None:
            missing.append("missing required parameter for ribbed-bracket: height (total_height)")
        if w_p is not None and h_p is not None:
            bw = resolved_params["depth"].value if "depth" in resolved_params else round(w_p.value * 0.65, 1)
            t_base = resolved_params["thickness"].value if "thickness" in resolved_params else 14.0
            t_wall = resolved_params["wall_thickness"].value if "wall_thickness" in resolved_params else t_base
            t_rib = resolved_params["rib_thickness"].value if "rib_thickness" in resolved_params else 10.0
            boss_d = resolved_params["boss_hole_diameter"].value if "boss_hole_diameter" in resolved_params else (resolved_params["bore_diameter"].value if "bore_diameter" in resolved_params else 26.0)
            mnt_d = resolved_params["hole_diameter"].value if "hole_diameter" in resolved_params else 12.0
            _rec_user("width", "底板长", "Base Length", w_p.value, w_p, unit="mm", affects_mating=True)
            _rec_user("height", "总高", "Total Height", h_p.value, h_p, unit="mm", affects_mating=True)
            if "depth" in resolved_params:
                _rec_user("depth", "底板宽", "Base Width", bw, resolved_params["depth"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("depth", "底板宽", "Base Width", bw, "0.65×底板长 经验示意值", unit="mm", affects_mating=True)
            if "boss_hole_diameter" in resolved_params:
                _rec_user("boss_hole_diameter", "立板轴承孔", "Boss Hole Diameter", boss_d, resolved_params["boss_hole_diameter"], unit="mm", affects_mating=True)
            elif "bore_diameter" in resolved_params:
                _rec_user("boss_hole_diameter", "立板轴承孔", "Boss Hole Diameter", boss_d, resolved_params["bore_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("boss_hole_diameter", "立板轴承孔", "Boss Hole Diameter", boss_d, "经验示意 Φ26 mm", unit="mm", affects_mating=True)
            if "hole_diameter" in resolved_params:
                _rec_user("hole_diameter", "底板安装孔径", "Mount Hole Diameter", mnt_d, resolved_params["hole_diameter"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("hole_diameter", "底板安装孔径", "Mount Hole Diameter", mnt_d, "经验示意 Φ12 mm", unit="mm", affects_mating=True)
            if "thickness" in resolved_params:
                _rec_user("thickness", "底板/立板厚", "Base Thickness", t_base, resolved_params["thickness"], unit="mm", affects_mating=False)
            else:
                _rec_assumed("thickness", "底板/立板厚", "Base Thickness", t_base, "经验示意 14 mm", unit="mm", affects_mating=False)
            if "rib_thickness" in resolved_params:
                _rec_user("rib_thickness", "加强筋厚", "Rib Thickness", t_rib, resolved_params["rib_thickness"], unit="mm", affects_mating=False)
            else:
                _rec_assumed("rib_thickness", "加强筋厚", "Rib Thickness", t_rib, "经验示意 10 mm", unit="mm", affects_mating=False)
            try:
                built = build_ribbed_bracket_geometry(
                    RibbedBracketParameters(
                        base_length=w_p.value,
                        base_width=bw,
                        total_height=h_p.value,
                        base_thickness=t_base,
                        wall_thickness=t_wall,
                        rib_thickness=t_rib,
                        boss_hole_diameter=boss_d,
                        mount_hole_diameter=mnt_d,
                    ),
                    source_id=w_p.source_id,
                )
                requested_views = built.views
                entities_dump = [e.model_dump(mode="json") for e in built.entities]
                view_indices = built.view_entity_indices
                dimensions_dump = _attach_tolerances(built.dimensions, resolved_params, param_prov_items)
                geo_params.update(built.parameters)
                if project_name is None:
                    project_name = "带筋直角支座" if resolved_lang == "zh" else "Ribbed L-Bracket"
            except ValueError as exc:
                conflicts.append(f"ribbed-bracket geometric constraint violation: {exc}")

    elif inferred_family == "compound-plate":
        w_p = resolved_params.get("width")
        d_p = resolved_params.get("depth")
        h_p = resolved_params.get("height")
        if w_p is None:
            missing.append("missing required parameter for compound-plate: width (底板长)")
        if d_p is None and h_p is None:
            missing.append("missing required parameter for compound-plate: depth (底板宽) or height")
        if w_p is not None and (d_p is not None or h_p is not None):
            base_w = w_p.value
            if d_p is not None and h_p is not None:
                base_d = d_p.value
                total_h = h_p.value
                base_t = resolved_params["thickness"].value if "thickness" in resolved_params else round(max(14.0, total_h * 0.24), 1)
                _rec_user("width", "底板长", "Base Length", base_w, w_p, unit="mm", affects_mating=True)
                _rec_user("depth", "底板宽", "Base Width", base_d, d_p, unit="mm", affects_mating=True)
                _rec_user("height", "总高", "Total Height", total_h, h_p, unit="mm", affects_mating=True)
            else:
                span_sp = d_p if d_p is not None else h_p
                assert span_sp is not None
                span_key = "depth" if d_p is not None else "height"
                base_d = span_sp.value
                base_t = resolved_params["thickness"].value if "thickness" in resolved_params else 18.0
                total_h = base_t
                _rec_user("width", "底板长", "Base Length", base_w, w_p, unit="mm", affects_mating=True)
                _rec_user(span_key, "底板宽", "Base Width", base_d, span_sp, unit="mm", affects_mating=True)
            if "thickness" in resolved_params:
                _rec_user("thickness", "底板厚", "Base Thickness", base_t, resolved_params["thickness"], unit="mm", affects_mating=True)
            else:
                _rec_assumed("thickness", "底板厚", "Base Thickness", base_t, "经验示意底板厚", unit="mm", affects_mating=False)
            bore_key = "boss_hole_diameter" if "boss_hole_diameter" in resolved_params else ("bore_diameter" if "bore_diameter" in resolved_params else None)
            bore_d_cp = resolved_params[bore_key].value if bore_key else 0.0
            if bore_key:
                _rec_user(bore_key, "轴承孔", "Bearing Bore", bore_d_cp, resolved_params[bore_key], unit="mm", affects_mating=True)
            hc_cp = int(round(resolved_params["hole_count"].value)) if "hole_count" in resolved_params else (4 if "hole_diameter" in resolved_params else 0)
            hd_cp = resolved_params["hole_diameter"].value if "hole_diameter" in resolved_params else None
            cb_d_cp = resolved_params["counterbore_diameter"].value if "counterbore_diameter" in resolved_params else None
            cb_dep_cp = resolved_params["counterbore_depth"].value if "counterbore_depth" in resolved_params else None
            if hd_cp is not None:
                if "hole_count" in resolved_params:
                    _rec_user("hole_count", "安装孔数", "Mounting Hole Count", hc_cp, resolved_params["hole_count"], unit="个", affects_mating=True)
                _rec_user("hole_diameter", "安装孔径", "Mounting Hole Diameter", hd_cp, resolved_params["hole_diameter"], unit="mm", affects_mating=True)
            if cb_d_cp is not None:
                _rec_user("counterbore_diameter", "沉孔直径", "Counterbore Diameter", cb_d_cp, resolved_params["counterbore_diameter"], unit="mm", affects_mating=True)
            if cb_dep_cp is not None:
                _rec_user("counterbore_depth", "沉孔深度", "Counterbore Depth", cb_dep_cp, resolved_params["counterbore_depth"], unit="mm", affects_mating=True)
            try:
                built_cp = _build_compound_plate_geometry(
                    base_w=base_w,
                    base_d=base_d,
                    total_h=total_h,
                    base_t=base_t,
                    bore_d=bore_d_cp,
                    bore_param_key=bore_key or "bore_diameter",
                    span_param_key=("depth" if d_p is not None else "height"),
                    height_param_key=("height" if (d_p is not None and h_p is not None) else "thickness"),
                    hole_count=hc_cp,
                    hole_d=hd_cp,
                    cbore_d=cb_d_cp,
                    cbore_depth=cb_dep_cp,
                    source_id=w_p.source_id,
                )
                requested_views = built_cp.views
                entities_dump = [e.model_dump(mode="json") for e in built_cp.entities]
                view_indices = built_cp.view_entity_indices
                dimensions_dump = _attach_tolerances(built_cp.dimensions, resolved_params, param_prov_items)
                geo_params.update(built_cp.parameters)
                if project_name is None:
                    project_name = "轴承座零件图" if resolved_lang == "zh" else "Bearing Housing"
            except ValueError as exc:
                conflicts.append(f"compound-plate geometric constraint violation: {exc}")

    elif inferred_family == "custom-profile" or feature_graph is not None:
        inferred_family = "custom-profile"
        try:
            fg_text = all_text
            if confirmed_parameters:
                extra_kv = []
                if "stem_width" in confirmed_parameters and confirmed_parameters["stem_width"] is not None:
                    extra_kv.append(f"腹板宽：{float(confirmed_parameters['stem_width']):g}")
                if "flange_height" in confirmed_parameters and confirmed_parameters["flange_height"] is not None:
                    extra_kv.append(f"翼缘高：{float(confirmed_parameters['flange_height']):g}")
                if extra_kv:
                    fg_text = f"{fg_text}\n" + "，".join(extra_kv)
            fg_obj = (
                (feature_graph if isinstance(feature_graph, FeatureGraphSpec) else FeatureGraphSpec.model_validate(feature_graph))
                if feature_graph is not None
                else compile_nl_to_feature_graph(fg_text, allow_general_plate=True)
            )
            if fg_obj is None:
                missing.append("missing base_profile or polygon/plate dimensions for custom-profile")
            else:
                if feature_graph is None and "thickness" in resolved_params:
                    fg_obj = fg_obj.model_copy(update={"thickness_mm": resolved_params["thickness"].value})
                built_fg = build_feature_graph_geometry(fg_obj, source_id=first_source_id)
                if feature_graph is None:
                    first_loc = str(provenance_map.get(first_source_id, {}).get("locator", "line 1"))
                    base_sp = _SourcedParam(built_fg.parameters["width_mm"], None, None, first_source_id, first_loc)
                    _rec_user(
                        "width",
                        "总宽",
                        "Overall Width",
                        built_fg.parameters["width_mm"],
                        resolved_params.get("width", base_sp),
                        unit="mm",
                        affects_mating=True,
                    )
                    _rec_user(
                        "height",
                        "总高",
                        "Overall Height",
                        built_fg.parameters["height_mm"],
                        resolved_params.get("height", base_sp),
                        unit="mm",
                        affects_mating=True,
                    )
                    has_3dim_thick = bool(
                        re.search(r"\d+(?:\.\d+)?\s*[×xX*]\s*\d+(?:\.\d+)?\s*[×xX*]\s*\d+(?:\.\d+)?", all_text)
                    )
                    if "thickness" in resolved_params:
                        _rec_user(
                            "thickness",
                            "板厚",
                            "Plate Thickness",
                            fg_obj.thickness_mm,
                            resolved_params["thickness"],
                            unit="mm",
                            affects_mating=True,
                        )
                    elif has_3dim_thick:
                        _rec_user(
                            "thickness",
                            "板厚",
                            "Plate Thickness",
                            fg_obj.thickness_mm,
                            base_sp,
                            unit="mm",
                            affects_mating=True,
                        )
                    else:
                        _rec_assumed(
                            "thickness",
                            "板厚",
                            "Plate Thickness",
                            fg_obj.thickness_mm,
                            "经验示意板厚 12 mm",
                            unit="mm",
                            affects_mating=True,
                        )
                    if re.search(r"T[型形][^\n，。]{0,8}?(?:板|滑块|垫块|块|座)", all_text, re.IGNORECASE):
                        m_sw = re.search(r"(?:腹板宽|立柱宽|下宽|柄宽)\s*[:：=]?\s*(\d+(?:\.\d+)?)", fg_text)
                        m_fh = re.search(r"(?:翼缘高|头部高|上高|横梁高)\s*[:：=]?\s*(\d+(?:\.\d+)?)", fg_text)
                        if m_sw:
                            sw_sp = resolved_params.get("stem_width", base_sp)
                            _rec_user("stem_width", "腹板宽", "Stem Width", float(m_sw.group(1)), sw_sp, unit="mm", affects_mating=True)
                        else:
                            _rec_assumed(
                                "stem_width",
                                "腹板宽",
                                "Stem Width",
                                round(built_fg.parameters["width_mm"] * 0.4, 1),
                                "0.4×顶宽 经验示意值",
                                unit="mm",
                                affects_mating=True,
                            )
                        if m_fh:
                            fh_sp = resolved_params.get("flange_height", base_sp)
                            _rec_user("flange_height", "翼缘高", "Flange Height", float(m_fh.group(1)), fh_sp, unit="mm", affects_mating=True)
                        else:
                            _rec_assumed(
                                "flange_height",
                                "翼缘高",
                                "Flange Height",
                                round(built_fg.parameters["height_mm"] * 0.35, 1),
                                "0.35×总高 经验示意值",
                                unit="mm",
                                affects_mating=True,
                            )
                requested_views = built_fg.views
                entities_dump = [e.model_dump(mode="json") for e in built_fg.entities]
                view_indices = built_fg.view_entity_indices
                dimensions_dump = _attach_tolerances(built_fg.dimensions, resolved_params, param_prov_items)
                geo_params.update(built_fg.parameters)
                if project_name is None:
                    project_name = fg_obj.name or ("异形结构板" if resolved_lang == "zh" else "Custom Profile Plate")
        except Exception as exc:
            conflicts.append(f"custom-profile feature graph violation: {exc}")

    elif inferred_family == "rounded-rect":
        req_keys = ("width", "height", "corner_radius")
        absent = [k for k in req_keys if k not in resolved_params]
        if absent:
            for k in absent:
                missing.append(f"missing required parameter for rounded-rect: {k}")
        else:
            w_p = resolved_params["width"]
            h_p = resolved_params["height"]
            r_p = resolved_params["corner_radius"]
            _rec_user("width", "板宽", "Width", w_p.value, w_p, unit="mm", affects_mating=True)
            _rec_user("height", "板高", "Height", h_p.value, h_p, unit="mm", affects_mating=True)
            _rec_user("corner_radius", "圆角半径", "Corner Radius", r_p.value, r_p, unit="mm", affects_mating=False)
            try:
                ent = rounded_rectangle(
                    RoundedRectangleParameters(
                        width=w_p.value,
                        height=h_p.value,
                        radius=r_p.value,
                        origin=(-w_p.value / 2.0, -h_p.value / 2.0),
                    ),
                    layer="OUTLINE",
                    source_id=w_p.source_id,
                )
                requested_views = ["front"]
                entities_dump = [ent.model_dump(mode="json")]
                view_indices = {"front": [0]}
                dimensions_dump = [
                    {
                        "kind": "linear",
                        "value": w_p.value,
                        "source_id": w_p.source_id,
                        "owner_view": "front",
                        "target_entity_index": 0,
                        "orientation": "horizontal",
                        "tolerance_upper": w_p.tol_upper,
                        "tolerance_lower": w_p.tol_lower,
                        "param_key": "width",
                        "origin": "user_specified",
                    },
                    {
                        "kind": "linear",
                        "value": h_p.value,
                        "source_id": h_p.source_id,
                        "owner_view": "front",
                        "target_entity_index": 0,
                        "orientation": "vertical",
                        "tolerance_upper": h_p.tol_upper,
                        "tolerance_lower": h_p.tol_lower,
                        "param_key": "height",
                        "origin": "user_specified",
                    },
                ]
            except ValueError as exc:
                conflicts.append(f"rounded-rect geometric constraint violation: {exc}")

    elif inferred_family == "generic" and not entities_dump and not (drawing_type == "assembly" and parts_list):
        missing.append("missing recognizable part family or required base dimensions")

    if not requested_views:
        requested_views = ["front"]

    scale_was_auto = explicit_scale is None
    if explicit_scale is None:
        explicit_scale = "1:1"

    surface_finishes_dump, datums_dump, gdt_frames_dump = _build_pro_engineering_symbols(
        fragments=fragments,
        drawing_type=drawing_type,
        requested_views=requested_views,
        enabled=include_pro_symbols,
        missing_out=missing,
        assumptions_out=assumptions,
    )
    iso_zones_map = {k: sp.iso_zone for k, sp in resolved_params.items() if sp.iso_zone}
    if iso_zones_map:
        geo_params["iso_tolerance_zones"] = iso_zones_map
    if requirement_dispositions:
        geo_params["requirement_dispositions"] = requirement_dispositions
    if missing or conflicts:
        surface_finishes_dump, datums_dump, gdt_frames_dump = [], [], []

    readiness, preflight_zh, preflight_en, unconfirmed_mating = _build_preflight_summary(
        param_prov_items=param_prov_items,
        missing=missing,
        conflicts=conflicts,
    )
    geo_params["drawing_readiness"] = readiness
    if unconfirmed_mating:
        geo_params["unconfirmed_mating_params"] = list(unconfirmed_mating)
        mating_assumed_items = [
            p for p in param_prov_items if p["origin"] == "system_assumed" and p["affects_mating"]
        ]
        if resolved_lang == "zh":
            short_pairs = "、".join(
                f"{p['label_zh']}{p['value']:g}" if isinstance(p["value"], (int, float)) else f"{p['label_zh']}{p['value']}"
                for p in mating_assumed_items[:3]
            )
            schem_note = f"示意图：{short_pairs}待确认"
        else:
            short_en = ", ".join(
                f"{p['name']}={p['value']:g}" if isinstance(p["value"], (int, float)) else f"{p['name']}={p['value']}"
                for p in mating_assumed_items[:3]
            )
            schem_note = f"Schematic: confirm {short_en}"
        if not any(schem_note in n["text"] for n in technical_notes):
            technical_notes.append({"text": schem_note, "source_id": first_source_id})

    spec_dict: dict[str, Any] = {
        "schema_version": "1.0",
        "project": {
            "name": project_name or ("工程零件图" if resolved_lang == "zh" else "Compiled Part"),
            "drawing_number": drawing_number,
            "drawing_type": drawing_type,
        },
        "standard": {
            "family": "GB/T",
            "units": "mm",
            "projection": "first-angle",
        },
        "sheet": {
            "size": sheet_size,
            "orientation": orientation,
            "scale": explicit_scale,
            "title_block_language": resolved_lang,
        },
        "requirements": {
            "material": selected_material,
            "views": requested_views,
            "technical_notes": technical_notes,
        },
        "geometry": {
            "parameters": geo_params,
            "entities": entities_dump,
            "view_entity_indices": view_indices,
        },
        "dimensions": dimensions_dump,
        "annotations": [],
        "parts_list": parts_list if drawing_type == "assembly" else [],
        "surface_finishes": surface_finishes_dump,
        "datums": datums_dump,
        "gdt_frames": gdt_frames_dump,
        "provenance": list(provenance_map.values()) or [
            {"id": first_source_id, "file": "input", "locator": "line 1", "confidence": 1.0}
        ],
        "validation": {
            "missing": missing,
            "conflicts": conflicts,
            "assumptions": assumptions,
            "readiness": readiness,
            "preflight_message_zh": preflight_zh,
            "preflight_message_en": preflight_en,
            "unconfirmed_mating_params": unconfirmed_mating,
            "parameter_provenance": param_prov_items,
        },
    }
    validated_spec = DrawingSpec.model_validate(spec_dict)
    from cad_skill_core.standards.preference_memory import (
        apply_project_preferences_to_spec,
        parse_task_preference_overrides,
    )

    task_overrides = parse_task_preference_overrides(all_text)
    has_exp_gen_ra = bool(
        "default_general_roughness" in task_overrides
        or (_GENERAL_SURFACE_RE.search(all_text) and _RA_TOKEN_RE.search(all_text))
    )
    if preference_memory_path is not None or task_overrides:
        validated_spec, _, _ = apply_project_preferences_to_spec(
            validated_spec,
            preference_memory_path,
            family=inferred_family,
            explicit_flags={"explicit_general_ra": has_exp_gen_ra},
            task_overrides=task_overrides,
        )
    if scale_was_auto:
        from cad_skill_core.layout.models import LayoutOverflowError
        from cad_skill_core.layout.plan import plan_layout
        from cad_skill_core.standards.profile import load_standard
        from cad_skill_core.web_assets import resolve_knowledge_dir

        std_path = resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml"
        std_loaded = load_standard(std_path)
        try:
            planned = plan_layout(validated_spec, std_loaded)
            v_map = {v.name: v for v in planned.views}
            if (
                "front" in v_map
                and "left" in v_map
                and abs(v_map["left"].bounds.min_y - v_map["front"].bounds.min_y) > 1.0
            ):
                trial_spec = validated_spec.model_copy(deep=True)
                trial_spec.sheet.scale = "1:2"
                trial_plan = plan_layout(trial_spec, std_loaded)
                tv_map = {v.name: v for v in trial_plan.views}
                if (
                    "front" in tv_map
                    and "left" in tv_map
                    and abs(tv_map["left"].bounds.min_y - tv_map["front"].bounds.min_y) <= 1.0
                ):
                    validated_spec.sheet.scale = "1:2"
        except LayoutOverflowError as err:
            if ":" in err.suggested_scale:
                validated_spec.sheet.scale = err.suggested_scale
        validated_spec.validation.assumptions.append(
            f"drawing scale auto-selected as {validated_spec.sheet.scale}"
        )
    return validated_spec


def _parse_tolerances_and_zone(
    match: re.Match[str],
    *,
    nominal_val: float | None = None,
    has_dia_prefix: bool = True,
    param_name: str = "",
) -> tuple[float | None, float | None, str | None]:
    nom = nominal_val if nominal_val is not None else float(match.group("val"))
    exp_u: float | None = None
    exp_l: float | None = None
    sym = match.group("sym")
    if sym is not None:
        v = float(sym)
        exp_u, exp_l = v, -v
    else:
        up = match.group("up")
        lo = match.group("lo")
        if up is not None and lo is not None:
            exp_u, exp_l = float(up), float(lo)
        elif "u_up" in match.groupdict() and match.group("u_up") is not None and match.group("u_lo") is not None:
            exp_u, exp_l = float(match.group("u_up")), float(match.group("u_lo"))

    raw_zone = (match.group("zone") or "").strip() if "zone" in match.groupdict() else ""
    is_internal_bore = param_name in {"bore_diameter", "hole_diameter", "counterbore_diameter", "boss_hole_diameter"}
    reject_mult_x = (raw_zone[:1] in {"x", "X"} and not has_dia_prefix) or (raw_zone[:1] == "x" and is_internal_bore)
    if raw_zone and not reject_mult_x:
        from cad_skill_core.inspection.tolerance_and_dfm import solve_single_zone_um

        try:
            solved = solve_single_zone_um(nom, raw_zone)
            canon_zone = str(solved["zone"])
            if exp_u is not None and exp_l is not None:
                return exp_u, exp_l, canon_zone
            return float(solved["upper_mm"]), float(solved["lower_mm"]), canon_zone
        except ValueError:
            pass
    return exp_u, exp_l, None


def _parse_tolerances(match: re.Match[str]) -> tuple[float | None, float | None]:
    tu, tl, _ = _parse_tolerances_and_zone(match)
    return tu, tl


def _parse_inline_tol_suffix(
    nominal_val: float,
    tol_text: str | None,
    *,
    has_dia_prefix: bool = True,
) -> tuple[float | None, float | None, str | None]:
    if not tol_text or not tol_text.strip():
        return None, None, None
    nm = _NUMBER_TOL_RE.match(f"{nominal_val:g}{tol_text}")
    if nm is None:
        return None, None, None
    return _parse_tolerances_and_zone(nm, nominal_val=nominal_val, has_dia_prefix=has_dia_prefix)


def _flange_start_matches(
    lines: Sequence[str],
    built: ParametricPartResult,
    pitch: float | None,
    diameter: float | None,
) -> bool:
    """Check the requested start against actual hole centres in the local circular view."""
    for line in lines:
        for match in _FLANGE_START_RE.finditer(line):
            text = re.sub(r"\s+", "", match["orientation"])
            if text.startswith(("直径", "孔径", "倒角")):
                continue
            if pitch is None or diameter is None:
                return False
            # An unlabelled, uniform pattern may already have a hole at the
            # requested angle. Never assume a datum or rotate just one view.
            angle = re.fullmatch(
                r"(?:与|相对|从|自|位于|在)?(?P<axis>水平|竖直|垂直|[XYxy])?(?:中心)?(?:轴|线)?(?:正向|上)?"
                r"(?:的)?(?P<label>夹角|角度|位置角|角|偏转|偏移|旋转)?(?:为|是|[:：=])?"
                r"(?P<value>[+-]?\d+(?:\.\d+)?)?(?:°|度)?(?:开始|起|均布)?", text,
            )
            if not angle or (not angle["value"] and (not angle["axis"] or angle["label"])):
                return False
            offset = 90 if angle["axis"] in {"竖直", "垂直", "Y", "y"} else 0
            theta = radians(offset + float(angle["value"] or 0))
            x, y = pitch / 2 * cos(theta), pitch / 2 * sin(theta)
            if not any(
                isinstance(entity, CircularEntity) and entity.layer == "OUTLINE"
                and isclose(entity.radius, diameter / 2)
                and isclose(entity.center[0], x, abs_tol=1e-6)
                and isclose(entity.center[1], y, abs_tol=1e-6)
                for entity in built.entities
            ):
                return False
    return True


def _record_conversational_holes(
    params: dict[str, list[_SourcedParam]],
    line: str,
    claimed: Sequence[tuple[int, int]],
    source_id: str,
    locator: str,
) -> None:
    # Keep the original center/location wording for other consumers such as
    # the plate feature graph. Only parameter extraction distinguishes a bore.
    for match in _CONV_HOLES_RE.finditer(line):
        if any(match.start() < end and match.end() > start for start, end in claimed):
            continue
        count = int(match.group("count"))
        diameter = float(match.group("dia"))
        upper, lower, zone = _parse_inline_tol_suffix(diameter, match.group("dia_tol"), has_dia_prefix=True)
        if match.group("center"):
            if count == 1:
                _record_param(params, "bore_diameter", diameter, upper, lower, source_id, locator, iso_zone=zone)
            continue
        _record_param(params, "hole_count", count, None, None, source_id, locator)
        _record_param(params, "hole_diameter", diameter, upper, lower, source_id, locator, iso_zone=zone)


def _record_param(
    params: dict[str, list[_SourcedParam]],
    name: str,
    value: float,
    tol_u: float | None,
    tol_l: float | None,
    source_id: str,
    locator: str,
    *,
    raw_label: str = "",
    iso_zone: str | None = None,
) -> None:
    entries = params.setdefault(name, [])
    for idx, e in enumerate(entries):
        if e.source_id == source_id and isclose(e.value, value, rel_tol=1e-9, abs_tol=1e-9):
            if (
                (tol_u is not None or tol_l is not None or iso_zone is not None)
                and e.tol_upper is None
                and e.tol_lower is None
                and e.iso_zone is None
            ):
                entries[idx] = _SourcedParam(
                    value,
                    tol_u,
                    tol_l,
                    source_id,
                    locator,
                    raw_label=raw_label or e.raw_label,
                    iso_zone=iso_zone,
                )
            return
    entries.append(
        _SourcedParam(
            value,
            tol_u,
            tol_l,
            source_id,
            locator,
            raw_label=raw_label,
            iso_zone=iso_zone,
        )
    )


def _extract_parameters_from_pair(
    key_text: str,
    val_text: str,
    source_id: str,
    locator: str,
    params: dict[str, list[_SourcedParam]],
) -> None:
    probe = f"{key_text}: {val_text}"
    m_cb = _COUNTERBORE_PAIR_RE.search(probe)
    if m_cb:
        cb_dep_pair = m_cb.group("cb_depth") or m_cb.group("cb_depth_x")
        _record_param(params, "counterbore_diameter", float(m_cb.group("cb_dia")), None, None, source_id, locator, raw_label="沉孔直径")
        if cb_dep_pair is not None:
            _record_param(params, "counterbore_depth", float(cb_dep_pair), None, None, source_id, locator, raw_label="沉孔深度")
        return
    for pname, pattern in _PARAM_PATTERNS:
        m = pattern.search(probe)
        if m:
            num_m = _NUMBER_TOL_RE.search(val_text)
            if num_m:
                val = float(num_m.group("val"))
                has_dia = bool(re.search(_DIA_SYM, probe))
                tol_u, tol_l, iso_z = _parse_tolerances_and_zone(
                    num_m, nominal_val=val, has_dia_prefix=has_dia, param_name=pname
                )
                _record_param(
                    params,
                    pname,
                    val,
                    tol_u,
                    tol_l,
                    source_id,
                    locator,
                    raw_label=m.group(0).strip(),
                    iso_zone=iso_z,
                )
                return


def _infer_family(
    requested: PartFamily,
    all_text: str,
    params: dict[str, _SourcedParam],
    shaft_steps: list[tuple[float, float, str]],
    *,
    gear_input: bool,
) -> str:
    if requested != "auto":
        return "compound-plate" if requested == "compound_plate" else requested
    if gear_input:
        return "spur-gear"
    if "spigot_diameter" in params or re.search(r"轴承(?:透|闷|端)?盖|端盖|bearing\s*cap", all_text, re.IGNORECASE):
        return "bearing-cap"
    if "rib_thickness" in params or re.search(r"加强筋|肋板|直角支座|L型支座|ribbed\s*bracket", all_text, re.IGNORECASE):
        return "ribbed-bracket"
    if shaft_steps or re.search(
        r"阶梯轴|传动轴|转轴|主轴|轴类零件|齿轮(?:输入|输出|中间)?轴(?!承|孔|线|向)|stepped\s*shaft|\bshaft\b",
        all_text, re.IGNORECASE,
    ):
        return "stepped-shaft"
    if "outer_diameter" in params or re.search(r"法兰|flange", all_text, re.IGNORECASE):
        return "flange"
    if re.search(
        r"箱体|轴承座|底座|机座|bearing\s*(?:housing|block|pedestal)|\bhousing\b|\bbase\s*plate\b",
        all_text,
        re.IGNORECASE,
    ) or (
        ("counterbore_diameter" in params or "counterbore_depth" in params)
        and "width" in params
        and ("depth" in params or "height" in params)
        and not re.search(r"多边形|顶点|[TL][型形]|凹形", all_text)
    ):
        return "compound-plate"
    if re.search(
        r"多边形|顶点|异形|连接板|多孔.*(?:底板|安装板)|[TL][型形][^\n，。]{0,8}?(?:板|滑块|垫块|块|座)|凹形板|方槽|矩形槽|阵列.*孔|盲孔"
        r"|(?:在\s*)?[（(]\s*-?\d+(?:\.\d+)?\s*(?:毫米|厘米|公分|分米|mm|cm|dm|米)?\s*[,，]\s*-?\d+(?:\.\d+)?\s*(?:毫米|厘米|公分|分米|mm|cm|dm|米)?\s*[）)][^。\n]{0,32}(?:孔|槽)",
        all_text,
        re.IGNORECASE,
    ):
        return "custom-profile"
    if "slot_length" in params or "slot_width" in params or re.search(r"腰形槽|长槽支架|安装支架|支架|slotted\s*bracket|\bbracket\b", all_text, re.IGNORECASE):
        return "slotted-bracket"
    if "width" in params and "height" in params and "corner_radius" in params:
        return "rounded-rect"
    return "generic"


def _build_compound_plate_geometry(
    *,
    base_w: float,
    base_d: float,
    total_h: float,
    base_t: float,
    bore_d: float,
    bore_param_key: str,
    span_param_key: str,
    height_param_key: str,
    hole_count: int,
    hole_d: float | None,
    cbore_d: float | None,
    cbore_depth: float | None,
    source_id: str,
) -> ParametricPartResult:
    """Build standard GB/T three views (front, top, left) for a bearing housing / baseplate with counterbores."""
    if base_w <= 20.0 or base_d <= 20.0 or total_h <= 2.0 or base_t <= 2.0:
        raise ValueError("compound-plate envelope dimensions must exceed minimum thresholds")
    if base_t > total_h + 1e-6:
        raise ValueError(f"base thickness ({base_t:g} mm) cannot exceed total height ({total_h:g} mm)")
    if cbore_d is not None and hole_d is not None and cbore_d <= hole_d:
        raise ValueError(f"counterbore_diameter ({cbore_d:g} mm) must exceed hole_diameter ({hole_d:g} mm)")
    if cbore_depth is not None and cbore_depth >= base_t:
        raise ValueError(f"counterbore_depth ({cbore_depth:g} mm) must be strictly less than base thickness ({base_t:g} mm)")

    has_boss = total_h > base_t + 4.0
    r_bore = bore_d / 2.0 if bore_d > 0 else 0.0
    boss_w = min(base_w - 28.0, max(bore_d + 22.0, base_w * 0.46)) if has_boss else 0.0
    if has_boss and bore_d > 0:
        if bore_d >= boss_w - 6.0:
            raise ValueError(f"bore_diameter ({bore_d:g} mm) exceeds housing boss width ({boss_w:g} mm)")
        z_bore = round(
            min(
                total_h - r_bore - 4.5,
                max(r_bore + 5.0, base_t + (total_h - base_t) * 0.50),
            ),
            2,
        )
        if z_bore - r_bore < 4.0 or z_bore + r_bore > total_h - 3.5:
            raise ValueError(f"bore_diameter ({bore_d:g} mm) exceeds housing vertical boss height")
    else:
        z_bore = total_h / 2.0
        if bore_d > 0 and bore_d >= min(base_w, base_d) - 10.0:
            raise ValueError(f"bore_diameter ({bore_d:g} mm) exceeds compound-plate envelope")

    entities: list[DrawingEntity] = []
    front_indices: list[int] = []
    top_indices: list[int] = []
    left_indices: list[int] = []

    def add_f(ent: DrawingEntity) -> int:
        idx = len(entities); entities.append(ent); front_indices.append(idx); return idx

    def add_t(ent: DrawingEntity) -> int:
        idx = len(entities); entities.append(ent); top_indices.append(idx); return idx

    def add_l(ent: DrawingEntity) -> int:
        idx = len(entities); entities.append(ent); left_indices.append(idx); return idx

    hw = base_w / 2.0
    hd_half = base_d / 2.0
    outer_hole_r = (cbore_d / 2.0) if cbore_d is not None else ((hole_d / 2.0) if hole_d is not None else 0.0)
    x_mnt = round(hw - max(18.0, outer_hole_r + 10.0), 2)
    y_mnt = round(hd_half - max(16.0, outer_hole_r + 9.0), 2)
    if hole_d is not None and hole_count > 0:
        if x_mnt <= outer_hole_r + 2.0 or y_mnt <= outer_hole_r + 2.0:
            raise ValueError("mounting/counterbore holes interfere with compound-plate center or edges")
        if has_boss and x_mnt - outer_hole_r < boss_w / 2.0 + 2.0:
            raise ValueError("mounting/counterbore holes overlap central housing boss")

    # 1. Front View (width = base_w, height = total_h)
    if has_boss:
        hb = boss_w / 2.0
        f_outline_idx = add_f(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(-hw, 0.0), (hw, 0.0), (hw, base_t), (hb, base_t), (hb, total_h), (-hb, total_h), (-hb, base_t), (-hw, base_t)],
                closed=True,
                source_id=source_id,
            )
        )
        add_f(LineEntity(kind="line", layer="OUTLINE", start=(-hb, base_t), end=(hb, base_t), source_id=source_id))
    else:
        f_outline_idx = add_f(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(-hw, 0.0), (hw, 0.0), (hw, total_h), (-hw, total_h)],
                closed=True,
                source_id=source_id,
            )
        )
    add_f(LineEntity(kind="line", layer="CENTER", start=(0.0, 0.0), end=(0.0, total_h), source_id=source_id))
    front_bore_idx: int | None = None
    if bore_d > 0 and has_boss:
        front_bore_idx = add_f(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, z_bore), radius=r_bore, source_id=source_id))
        add_f(LineEntity(kind="line", layer="CENTER", start=(-boss_w / 2.0, z_bore), end=(boss_w / 2.0, z_bore), source_id=source_id))
    elif bore_d > 0:
        for sx_b in (-r_bore, r_bore):
            add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_b, 0.0), end=(sx_b, total_h), source_id=source_id))

    if hole_d is not None and hole_count > 0:
        r_h = hole_d / 2.0
        r_cb = cbore_d / 2.0 if cbore_d is not None else 0.0
        z_cb_floor = base_t - (cbore_depth if cbore_depth is not None else min(4.0, base_t * 0.35))
        for sx_m in (-x_mnt, x_mnt):
            top_through = z_cb_floor if cbore_d is not None else base_t
            add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_m - r_h, 0.0), end=(sx_m - r_h, top_through), source_id=source_id))
            add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_m + r_h, 0.0), end=(sx_m + r_h, top_through), source_id=source_id))
            if cbore_d is not None:
                add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_m - r_cb, z_cb_floor), end=(sx_m + r_cb, z_cb_floor), source_id=source_id))
                add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_m - r_cb, z_cb_floor), end=(sx_m - r_cb, base_t), source_id=source_id))
                add_f(LineEntity(kind="line", layer="HIDDEN", start=(sx_m + r_cb, z_cb_floor), end=(sx_m + r_cb, base_t), source_id=source_id))

    # 2. Top View (width = base_w 长对正, height = base_d 宽相等)
    t_outline_idx = add_t(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-hw, -hd_half), (hw, -hd_half), (hw, hd_half), (-hw, hd_half)],
            closed=True,
            source_id=source_id,
        )
    )
    add_t(LineEntity(kind="line", layer="CENTER", start=(-hw, 0.0), end=(hw, 0.0), source_id=source_id))
    add_t(LineEntity(kind="line", layer="CENTER", start=(0.0, -hd_half), end=(0.0, hd_half), source_id=source_id))
    if has_boss:
        hb = boss_w / 2.0
        add_t(LineEntity(kind="line", layer="OUTLINE", start=(-hb, -hd_half), end=(-hb, hd_half), source_id=source_id))
        add_t(LineEntity(kind="line", layer="OUTLINE", start=(hb, -hd_half), end=(hb, hd_half), source_id=source_id))
        if bore_d > 0:
            add_t(LineEntity(kind="line", layer="HIDDEN", start=(-r_bore, -hd_half), end=(-r_bore, hd_half), source_id=source_id))
            add_t(LineEntity(kind="line", layer="HIDDEN", start=(r_bore, -hd_half), end=(r_bore, hd_half), source_id=source_id))
    elif bore_d > 0:
        front_bore_idx = add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bore, source_id=source_id))

    first_hole_idx: int | None = None
    first_cb_idx: int | None = None
    if hole_d is not None and hole_count > 0:
        r_h = hole_d / 2.0
        r_cb = cbore_d / 2.0 if cbore_d is not None else 0.0
        pts_m = (
            [(x_mnt, y_mnt), (-x_mnt, y_mnt), (-x_mnt, -y_mnt), (x_mnt, -y_mnt)]
            if hole_count >= 4
            else [(x_mnt, 0.0), (-x_mnt, 0.0)][:hole_count]
        )
        for hx, hy in pts_m:
            hi = add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(hx, hy), radius=r_h, source_id=source_id))
            if first_hole_idx is None:
                first_hole_idx = hi
            if cbore_d is not None:
                cbi = add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(hx, hy), radius=r_cb, source_id=source_id))
                if first_cb_idx is None:
                    first_cb_idx = cbi

    # 3. Left View (width = base_d 宽相等, height = total_h 高平齐)
    l_outline_idx = add_l(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-hd_half, 0.0), (hd_half, 0.0), (hd_half, total_h), (-hd_half, total_h)],
            closed=True,
            source_id=source_id,
        )
    )
    if has_boss:
        add_l(LineEntity(kind="line", layer="OUTLINE", start=(-hd_half, base_t), end=(hd_half, base_t), source_id=source_id))
        if bore_d > 0:
            add_l(LineEntity(kind="line", layer="CENTER", start=(-hd_half, z_bore), end=(hd_half, z_bore), source_id=source_id))
            add_l(LineEntity(kind="line", layer="HIDDEN", start=(-hd_half, z_bore - r_bore), end=(hd_half, z_bore - r_bore), source_id=source_id))
            add_l(LineEntity(kind="line", layer="HIDDEN", start=(-hd_half, z_bore + r_bore), end=(hd_half, z_bore + r_bore), source_id=source_id))
    elif bore_d > 0:
        add_l(LineEntity(kind="line", layer="HIDDEN", start=(-r_bore, 0.0), end=(-r_bore, total_h), source_id=source_id))
        add_l(LineEntity(kind="line", layer="HIDDEN", start=(r_bore, 0.0), end=(r_bore, total_h), source_id=source_id))
    add_l(LineEntity(kind="line", layer="CENTER", start=(0.0, 0.0), end=(0.0, total_h), source_id=source_id))

    if hole_d is not None and hole_count > 0:
        r_h = hole_d / 2.0
        r_cb = cbore_d / 2.0 if cbore_d is not None else 0.0
        z_cb_floor = base_t - (cbore_depth if cbore_depth is not None else min(4.0, base_t * 0.35))
        ys_l = (-y_mnt, y_mnt) if hole_count >= 4 else (0.0,)
        for sy_l in ys_l:
            top_through = z_cb_floor if cbore_d is not None else base_t
            add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy_l - r_h, 0.0), end=(sy_l - r_h, top_through), source_id=source_id))
            add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy_l + r_h, 0.0), end=(sy_l + r_h, top_through), source_id=source_id))
            if cbore_d is not None:
                add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy_l - r_cb, z_cb_floor), end=(sy_l + r_cb, z_cb_floor), source_id=source_id))
                add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy_l - r_cb, z_cb_floor), end=(sy_l - r_cb, base_t), source_id=source_id))
                add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy_l + r_cb, z_cb_floor), end=(sy_l + r_cb, base_t), source_id=source_id))

    dims: list[dict[str, Any]] = [
        {"kind": "linear", "value": base_w, "source_id": source_id, "owner_view": "front", "target_entity_index": f_outline_idx, "orientation": "horizontal", "param_key": "width"},
        {"kind": "linear", "value": total_h, "source_id": source_id, "owner_view": "front", "target_entity_index": f_outline_idx, "orientation": "vertical", "param_key": height_param_key},
        {"kind": "linear", "value": base_d, "source_id": source_id, "owner_view": "left", "target_entity_index": l_outline_idx, "orientation": "horizontal", "param_key": span_param_key},
    ]
    if front_bore_idx is not None and bore_d > 0:
        bore_view = "front" if has_boss else "top"
        dims.append(
            {
                "kind": "diameter",
                "value": bore_d,
                "source_id": source_id,
                "owner_view": bore_view,
                "target_entity_index": front_bore_idx,
                "orientation": "diameter",
                "prefix": "⌀",
                "param_key": bore_param_key,
            }
        )
    if first_hole_idx is not None and hole_d is not None:
        h_pref = f"{hole_count}×⌀" if hole_count > 1 else "⌀"
        dims.append(
            {
                "kind": "diameter",
                "value": hole_d,
                "source_id": source_id,
                "owner_view": "top",
                "target_entity_index": first_hole_idx,
                "orientation": "diameter",
                "prefix": h_pref,
                "param_key": "hole_diameter",
            }
        )
    if first_cb_idx is not None and cbore_d is not None:
        dims.append(
            {
                "kind": "diameter",
                "value": cbore_d,
                "source_id": source_id,
                "owner_view": "top",
                "target_entity_index": first_cb_idx,
                "orientation": "diameter",
                "prefix": "沉孔⌀",
                "suffix": f"深{cbore_depth:g}" if cbore_depth is not None else None,
                "param_key": "counterbore_diameter",
            }
        )
    del t_outline_idx
    return ParametricPartResult(
        views=["front", "top", "left"],
        entities=entities,
        view_entity_indices={"front": front_indices, "top": top_indices, "left": left_indices},
        dimensions=dims,
        parameters={
            "part_family": "compound-plate",
            "base_length_mm": base_w,
            "base_width_mm": base_d,
            "total_height_mm": total_h,
            "base_thickness_mm": base_t,
            **({"hole_count": hole_count} if hole_count > 0 else {}),
            **({"hole_diameter_mm": hole_d} if hole_d is not None else {}),
            **({"counterbore_diameter_mm": cbore_d} if cbore_d is not None else {}),
            **({"counterbore_depth_mm": cbore_depth} if cbore_depth is not None else {}),
        },
    )


def _format_value_with_unit(val: float | int | str, unit: str, *, name: str = "", lang: Literal["zh", "en"] = "zh") -> str:
    if isinstance(val, (int, float)):
        num_str = f"{val:g}"
        if not unit or name == "module_mm":
            return num_str
        if unit == "个":
            return f"{num_str} 个" if lang == "zh" else num_str
        return f"{num_str} {unit}"
    return str(val)


def _join_zh_labels(labels: Sequence[str]) -> str:
    if not labels:
        return ""
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]}和{labels[1]}"
    return "、".join(labels[:-1]) + f"和{labels[-1]}"


def _build_preflight_summary(
    *,
    param_prov_items: Sequence[Mapping[str, Any]],
    missing: Sequence[str],
    conflicts: Sequence[str],
) -> tuple[Literal["fit_ready", "schematic_only", "incomplete"], str, str, list[str]]:
    """Classify drawing readiness and build crystal-clear pre-drafting provenance feedback."""
    if missing or conflicts:
        parts_zh: list[str] = []
        parts_en: list[str] = []
        if missing:
            parts_zh.append(f"缺少基础必填参数：{'；'.join(missing)}")
            parts_en.append(f"Missing required base parameters: {'; '.join(missing)}")
        if conflicts:
            parts_zh.append(f"检测到尺寸或材料冲突：{'；'.join(conflicts)}")
            parts_en.append(f"Detected parameter/material conflicts: {'; '.join(conflicts)}")
        return (
            "incomplete",
            "无法直接出图：" + "；".join(parts_zh),
            "Cannot draft yet: " + "; ".join(parts_en),
            [],
        )

    spec_items = [p for p in param_prov_items if p["origin"] == "user_specified"]
    drv_items = [p for p in param_prov_items if p["origin"] == "derived"]
    mating_assumed = [
        p for p in param_prov_items if p["origin"] == "system_assumed" and bool(p.get("affects_mating"))
    ]
    unconfirmed_names = [str(p["name"]) for p in mating_assumed]

    spec_zh = "、".join(
        f"{p['label_zh']} {_format_value_with_unit(p['value'], str(p['unit']), name=str(p['name']), lang='zh')}"
        for p in spec_items
    )
    spec_en = ", ".join(
        f"{p['label_en']} {_format_value_with_unit(p['value'], str(p['unit']), name=str(p['name']), lang='en')}"
        for p in spec_items
    )

    primary_drv = [p for p in drv_items if p.get("affects_mating")] or list(drv_items[:1])
    drv_zh = (
        "，已算得"
        + "、".join(
            f"{p['label_zh']} {_format_value_with_unit(p['value'], str(p['unit']), lang='zh')}"
            for p in primary_drv
        )
        if primary_drv
        else ""
    )
    drv_en = (
        "; derived "
        + ", ".join(
            f"{p['label_en']} {_format_value_with_unit(p['value'], str(p['unit']), lang='en')}"
            for p in primary_drv
        )
        if primary_drv
        else ""
    )

    if mating_assumed:
        missing_names_zh = _join_zh_labels([str(p["label_zh"]) for p in mating_assumed])
        defaults_zh = "、".join(
            f"{p['label_zh']}暂按 {_format_value_with_unit(p['value'], str(p['unit']), lang='zh')}"
            for p in mating_assumed
        )
        cnt = len(mating_assumed)
        cnt_phrase_zh = "这个尺寸" if cnt == 1 else ("这两个尺寸" if cnt == 2 else f"这 {cnt} 个尺寸")
        lead_zh = f"{spec_zh}{drv_zh}。" if (spec_zh or drv_zh) else ""
        msg_zh = (
            f"{lead_zh}{missing_names_zh}还未指定（示意图{defaults_zh}）。"
            f"可以先出示意图；如果要出配合图，请补{cnt_phrase_zh}。"
        )

        missing_names_en = ", ".join(str(p["label_en"]) for p in mating_assumed)
        defaults_en = ", ".join(
            f"{p['label_en']}={_format_value_with_unit(p['value'], str(p['unit']), lang='en')}"
            for p in mating_assumed
        )
        lead_en = f"Confirmed: {spec_en}{drv_en}. " if (spec_en or drv_en) else ""
        msg_en = (
            f"{lead_en}{missing_names_en} not yet specified (schematic defaults: {defaults_en}). "
            f"You can generate a schematic drawing now, or supply {'this dimension' if cnt == 1 else f'these {cnt} dimensions'} once for a fit-ready drawing."
        )
        return ("schematic_only", msg_zh, msg_en, unconfirmed_names)

    has_supp = any(
        str(p.get("source_file") or "") in {"user-supplement.md", "confirmed-parameters"}
        for p in spec_items
    )
    supp_tag_zh = "（含补答确认尺寸）" if has_supp else ""
    lead_ok_zh = f"已确认输入{supp_tag_zh}：{spec_zh}{drv_zh}。" if (spec_zh or drv_zh) else ""
    msg_ok_zh = f"{lead_ok_zh}影响装配配合的关键尺寸已齐备，可直接出配合图。"
    lead_ok_en = f"Confirmed inputs: {spec_en}{drv_en}. " if (spec_en or drv_en) else ""
    msg_ok_en = f"{lead_ok_en}All mating-critical dimensions are specified; ready for a fit-ready part drawing."
    return ("fit_ready", msg_ok_zh, msg_ok_en, [])


def _attach_tolerances(
    dimensions: list[dict[str, Any]],
    params: dict[str, _SourcedParam],
    param_prov_items: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Bind tolerances, source_id & dimension origin strictly by semantic `param_key`."""
    key_by_value: list[_SourcedParam] = list(params.values())
    prov_by_key = {str(p["name"]): p for p in param_prov_items}
    enriched: list[dict[str, Any]] = []
    for dim in dimensions:
        copy_dim = dict(dim)
        pkey = copy_dim.get("param_key")
        if pkey is not None:
            p_str = str(pkey)
            p_meta = prov_by_key.get(p_str)
            if p_meta is not None:
                copy_dim["origin"] = str(p_meta["origin"])
                if p_meta.get("source_id"):
                    copy_dim["source_id"] = str(p_meta["source_id"])
            matched = params.get(p_str)
            if matched is not None:
                copy_dim["source_id"] = matched.source_id
                copy_dim["tolerance_upper"] = matched.tol_upper
                copy_dim["tolerance_lower"] = matched.tol_lower
            enriched.append(copy_dim)
            continue
        matched = next(
            (
                p
                for p in key_by_value
                if isclose(p.value, float(copy_dim["value"]), rel_tol=1e-6, abs_tol=1e-6)
                and (p.tol_upper is not None or p.tol_lower is not None)
            ),
            None,
        )
        if matched is not None:
            copy_dim["source_id"] = matched.source_id
            copy_dim["tolerance_upper"] = matched.tol_upper
            copy_dim["tolerance_lower"] = matched.tol_lower
        enriched.append(copy_dim)
    return enriched


_GENERAL_SURFACE_RE = re.compile(
    r"(?:其余(?:表面)?|未注(?:表面)?|非加工(?:表面)?|\b(?:rest|general|other\s*surfaces?)\b)",
    re.IGNORECASE,
)
_RA_TOKEN_RE = re.compile(r"Ra\s*(?P<val>\d+(?:\.\d+)?)", re.IGNORECASE)
_GDT_CLAUSE_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("coaxiality", re.compile(r"(?:同轴度|同心度|\bcoaxiality\b|\bconcentricity\b)", re.IGNORECASE)),
    ("perpendicularity", re.compile(r"(?:垂直度|\bperpendicularity\b)", re.IGNORECASE)),
    ("parallelism", re.compile(r"(?:平行度|\bparallelism\b)", re.IGNORECASE)),
    ("runout", re.compile(r"(?:全跳动|圆跳动|跳动|\brunout\b)", re.IGNORECASE)),
    ("flatness", re.compile(r"(?:平面度|\bflatness\b)", re.IGNORECASE)),
)
_DATUM_REF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:相对(?:于)?|对|以)?\s*基准\s*(?P<refs>[A-Z](?:\s*[-、,/]\s*[A-Z])*)", re.IGNORECASE),
    re.compile(r"(?:相对(?:于)?|对)\s*(?P<refs>[A-Z])(?![A-Za-z0-9])\s*(?:基准|面|轴)?"),
    re.compile(r"\bdatum\s*(?P<refs>[A-Z](?:\s*[-,/]\s*[A-Z])*)\b", re.IGNORECASE),
)
_STANDALONE_DATUM_DECL_RE = re.compile(
    r"以\s*(?P<feat>[^，,；;。!\n]{1,18}?)\s*为基准\s*(?P<let>[A-Z])(?![A-Za-z0-9])"
)


def _build_pro_engineering_symbols(
    *,
    fragments: Sequence[SourceFragment],
    drawing_type: str,
    requested_views: list[str],
    enabled: bool,
    missing_out: list[str] | None = None,
    assumptions_out: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract per-surface GB/T 131 roughness, per-letter datum symbols, and multi-clause GD&T frames."""
    if not enabled or not requested_views:
        return [], [], []
    if any(re.search(r"关闭工程符号|不标粗糙度|pro_symbols\s*[:：=]\s*false", f.text, re.IGNORECASE) for f in fragments):
        return [], [], []

    clauses = [
        (clause.strip(), frag.id[:16])
        for frag in fragments
        for clause in re.split(r"[，,；;。!！\n]+", re.sub(r"^\s*(?:[-*+•]\s+)*(?:(?:技术要求|制造要求)\s*[:：]\s*)?(?:\d+[.、]\s+)?", "", frag.text))
        if clause.strip()
    ]
    primary_view = "front" if "front" in requested_views else requested_views[0]

    # ------------------------------------------------------------------
    # 1. Clause-by-clause Surface Roughness Parsing (prevents general Ra from overwriting mating Ra!)
    # ------------------------------------------------------------------
    explicit_gen_ra: str | None = None
    general_source_id: str | None = None
    explicit_gen_machined: bool | None = None
    local_finishes: list[dict[str, Any]] = []
    local_slots: list[tuple[str, str]] = [
        (primary_view, "top-left"),
        (primary_view, "left-upper"),
        *(
            [(v, "top-left") for v in requested_views if v != primary_view]
            + [(v, "left-upper") for v in requested_views if v != primary_view]
        ),
    ]

    for cl, source_id in clauses:
        ra_matches = list(_RA_TOKEN_RE.finditer(cl))
        if not ra_matches:
            if re.search(r"粗糙度", cl) and not re.search(r"不标|关闭|符合|按", cl):
                if missing_out is not None:
                    missing_out.append(f"missing numeric Ra value for surface roughness clause: {cl}")
            continue
        if _GENERAL_SURFACE_RE.search(cl) and len(ra_matches) == 1:
            explicit_gen_ra = f"Ra {ra_matches[0].group('val')}"
            general_source_id = source_id
            explicit_gen_machined = not bool(re.search(r"不去除|非加工|毛坯|铸造", cl))
            continue

        # Clause may have one or more specific surface Ra bindings
        for rm in ra_matches:
            prefix_txt = cl[: rm.start()].strip(" ：:=的为是")
            if _GENERAL_SURFACE_RE.search(prefix_txt):
                explicit_gen_ra = f"Ra {rm.group('val')}"
                general_source_id = source_id
                explicit_gen_machined = not bool(re.search(r"不去除|非加工|毛坯|铸造", prefix_txt))
                continue
            surf_name = re.sub(r"(?:表面)?粗糙度$", "", prefix_txt).strip() or "配合面"
            slot_view, slot_place = local_slots[min(len(local_finishes), len(local_slots) - 1)]
            local_finishes.append(
                {
                    "value": f"Ra {rm.group('val')}",
                    "source_id": source_id,
                    "machining_required": not bool(re.search(r"不去除|非加工", prefix_txt)),
                    "is_general": False,
                    "owner_view": slot_view,
                    "placement": slot_place,
                    "target_surface": surf_name,
                }
            )

    finishes = local_finishes
    if explicit_gen_ra is not None:
        finishes.insert(0,
            {
                "value": explicit_gen_ra,
                "source_id": general_source_id,
                "machining_required": explicit_gen_machined,
                "is_general": True,
                "target_surface": "其余表面",
            }
        )

    if drawing_type == "assembly":
        return finishes, [], []

    # ------------------------------------------------------------------
    # 2. Clause-by-clause GD&T & Datum Feature Parsing (preserves ALL clauses, features & datum letters!)
    # ------------------------------------------------------------------
    explicit_gdt_frames: list[dict[str, Any]] = []
    datum_feature_by_letter: dict[str, str] = {}
    datum_sources: dict[str, str] = {}

    def _register_datum(letter: str, source_id: str, feat: str | None = None) -> None:
        lu = letter.strip().upper()
        if not lu:
            return
        datum_sources.setdefault(lu, source_id)
        if feat and lu not in datum_feature_by_letter:
            datum_feature_by_letter[lu] = feat

    for clause, source_id in clauses:
        for m_decl in _STANDALONE_DATUM_DECL_RE.finditer(clause):
            _register_datum(m_decl.group("let"), source_id, m_decl.group("feat").strip())

    gdt_view_order: list[str] = []
    if "left" in requested_views:
        gdt_view_order.append("left")
    if primary_view not in gdt_view_order:
        gdt_view_order.append(primary_view)
    for rv in requested_views:
        if rv not in gdt_view_order:
            gdt_view_order.append(rv)

    for cl, source_id in clauses:
        matched_specs = [(sym, m_kw) for sym, pat in _GDT_CLAUSE_SPECS if (m_kw := pat.search(cl)) is not None]
        if not matched_specs:
            continue
        # Sort by appearance order inside the clause
        matched_specs.sort(key=lambda item: item[1].start())
        for sym_name, m_kw in matched_specs:
            tail_after_kw = cl[m_kw.end() :]
            m_tol_after = re.search(
                rf"(?:公差)?\s*(?:为|是|<=|≤|:|：)?\s*(?P<dia>{_DIA_SYM})?\s*(?P<val>\d+(?:\.\d+)?)",
                tail_after_kw,
            )
            m_tol_before = (
                re.search(rf"(?P<dia>{_DIA_SYM})?\s*(?P<val>\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*的?$", cl[: m_kw.start()].strip())
                if m_tol_after is None
                else None
            )
            m_tol = m_tol_after or m_tol_before
            if m_tol is None:
                if missing_out is not None:
                    missing_out.append(f"missing numeric tolerance value for {sym_name} requirement: {cl}")
                continue

            raw_tol_num = m_tol.group("val")
            has_dia_tok = bool(m_tol.group("dia")) or sym_name == "coaxiality"
            tol_str = f"⌀{raw_tol_num}" if has_dia_tok else raw_tol_num

            # Extract datum letter(s) specifically referenced in THIS clause
            clause_refs: list[str] = []
            for dpat in _DATUM_REF_PATTERNS:
                md = dpat.search(cl)
                if md:
                    for tok in re.split(r"[-、,/\s]+", md.group("refs")):
                        tu = tok.strip().upper()
                        if re.fullmatch(r"[A-Z]", tu) and tu not in clause_refs:
                            clause_refs.append(tu)
                    if clause_refs:
                        break
            if not clause_refs and sym_name != "flatness":
                clause_refs = ["A"]
                if assumptions_out is not None:
                    assumptions_out.append(f"assumed primary datum A for explicit {sym_name} requirement: {cl}")

            for cref in clause_refs:
                _register_datum(cref, source_id)

            # Extract controlled feature phrase (e.g. "端面", "另一端面", "内孔")
            raw_head = cl[: m_kw.start()].strip()
            feat_clean = re.sub(
                r"(?:相对(?:于)?|对|以)?\s*基准\s*[A-Z](?:\s*[-、,/]\s*[A-Z])*\s*的?$",
                "",
                raw_head,
                flags=re.IGNORECASE,
            )
            feat_clean = re.sub(r"(?:相对(?:于)?|对)\s*[A-Z]\s*(?:基准|面|轴)?\s*的?$", "", feat_clean).strip(" ：:=的")
            target_feat = feat_clean or None

            chosen_view = gdt_view_order[len(explicit_gdt_frames) % len(gdt_view_order)]
            explicit_gdt_frames.append(
                {
                    "symbol": sym_name,
                    "tolerance": tol_str,
                    "datum_refs": clause_refs,
                    "source_id": source_id,
                    "owner_view": chosen_view,
                    "placement": "above-label",
                    "target_feature": target_feat,
                }
            )

    datums: list[dict[str, Any]] = []
    datum_view_pool = [v for v in requested_views if v != "top"] or list(requested_views)
    for index, (letter, source_id) in enumerate(datum_sources.items()):
        view = datum_view_pool[index % len(datum_view_pool)] if len(datum_sources) > 1 else primary_view
        datums.append(
            {
                "letter": letter,
                "source_id": source_id,
                "owner_view": view,
                "placement": "left-center",
                "target_feature": datum_feature_by_letter.get(letter),
            }
        )

    return finishes, datums, explicit_gdt_frames
