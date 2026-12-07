"""Unified Semantic Intent Compiler (`cad-revision-intent-ast/v1`).

Provides a single typed AST (`RevisionIntentAST`), shared modality/negation/conditional/advisory
gate, shared `$INSUNITS` + `$DIMLFAC` anti-double-scaling `UnitContext`, and automatic
deterministic geometric post-condition derivation (`derived_post_checks` -> `post_verify.py`)
across all three CAD revision pipelines:
  1. `nl_revise.py` (`source_modality="nl"`)
  2. `redline_pdf.py` (`source_modality="redline_pdf"`)
  3. `ir_engine.py` (`source_modality="feature_ir"`)
"""

from __future__ import annotations

from collections.abc import Sequence
from math import isclose
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .common import RevisionError
from .post_verify import resolve_document_dimlfac

INSUNITS_TO_MM: dict[int, float] = {
    1: 25.4,    # Inches
    2: 304.8,   # Feet
    4: 1.0,     # Millimetres
    5: 10.0,    # Centimetres
    6: 1000.0,  # Metres
}

DOC_UNIT_LABELS: dict[int, str] = {
    0: "",
    1: "in",
    2: "ft",
    4: "mm",
    5: "cm",
    6: "m",
}

UNIT_TOKEN_PATTERN = (
    r"(?:millimet(?:er|re)s?|centimet(?:er|re)s?|inch(?:es)?|feet|foot|met(?:er|re)s?|"
    r"毫米|厘米|公分|英寸|英尺|米|mm|cm|in|ft|m|\"|')"
)

_UNIT_PATTERNS_MM: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"^(?:mm|millimet(?:er|re)s?|毫米)$", re.IGNORECASE), 1.0),
    (re.compile(r"^(?:cm|centimet(?:er|re)s?|厘米|公分)$", re.IGNORECASE), 10.0),
    (re.compile(r"^(?:in|inch(?:es)?|英寸|\")$", re.IGNORECASE), 25.4),
    (re.compile(r"^(?:ft|feet|foot|英尺|')$", re.IGNORECASE), 304.8),
    (re.compile(r"^(?:m|met(?:er|re)s?|米)$", re.IGNORECASE), 1000.0),
)

SourceModality = Literal["nl", "redline_pdf", "feature_ir"]
RejectedReason = Literal["NEGATED", "CONDITIONAL", "ADVISORY"]


def resolve_prompt_unit_mm(raw_unit: str | None) -> float | None:
    """Return physical millimetre multiplier for `raw_unit`, or `None` if unitless/`doc`."""
    if not raw_unit:
        return None
    tok = raw_unit.strip()
    if not tok or tok.lower() == "doc":
        return None
    for pat, factor_mm in _UNIT_PATTERNS_MM:
        if pat.fullmatch(tok):
            return factor_mm
    return None


def dimlfac_embeds_mm_factor(doc_units: int, dimlfac: float) -> bool:
    """Return True when `$DIMLFAC` on a non-mm drawing already embeds `INSUNITS_TO_MM[doc_units]`.

    Covers both 1:1 non-mm drawings displaying mm (e.g. `$INSUNITS=5(cm), $DIMLFAC=10.0`)
    and scaled non-mm drawings displaying mm (e.g. 1:2 cm sheet `$INSUNITS=5, $DIMLFAC=20.0`).
    """
    if doc_units in (0, 4) or doc_units not in INSUNITS_TO_MM:
        return False
    doc_mm = INSUNITS_TO_MM[doc_units]
    if doc_mm <= 1.0 or dimlfac < doc_mm * (1.0 - 1e-3):
        return False
    ratio = dimlfac / doc_mm
    return isclose(ratio, round(ratio * 4.0) / 4.0, rel_tol=1e-3)


def unwrap_quoted_numbers(text: str) -> str:
    """Unwrap balanced quote marks around bare numbers (`"18"`, `'18'`, `“18”`) so `"` / `'` are not misread as in/ft."""
    if not text:
        return text
    s = re.sub(r'(["“「『])\s*([⌀∅ØøΦφФфRrCc]?\s*-?\d+(?:\.\d+)?)\s*(["”」』])', r"\2", text)
    s = re.sub(r"(['‘])\s*([⌀∅ØøΦφФфRrCc]?\s*-?\d+(?:\.\d+)?)\s*(['’])", r"\2", s)
    return s


def _num_or_zero(val: Any) -> float:
    return 0.0 if val is None else float(val)


class UnitContext(BaseModel):
    """Unified `$INSUNITS` + `$DIMLFAC` normalizer preventing double-scaling on non-mm sheets."""

    model_config = ConfigDict(extra="forbid")

    doc_units: int = 4
    dimlfac: float = Field(default=1.0, gt=0.0)
    to_model_scale: float = Field(default=1.0, gt=0.0)
    doc_unit_label: str = "mm"

    @classmethod
    def from_doc(
        cls,
        doc: Any | None = None,
        *,
        doc_units: int | None = None,
        dimlfac: float | None = None,
    ) -> UnitContext:
        eff_units = int(doc_units if doc_units is not None else (getattr(doc, "units", 4) if doc is not None else 4) or 0)
        if dimlfac is not None:
            eff_lfac = max(1e-6, abs(float(dimlfac)))
        elif doc is not None:
            eff_lfac = max(1e-6, abs(float(resolve_document_dimlfac(doc))))
        else:
            eff_lfac = 1.0

        doc_mm = INSUNITS_TO_MM.get(eff_units)
        if eff_units == 0 or doc_mm is None:
            to_model = 1.0 / eff_lfac
        elif dimlfac_embeds_mm_factor(eff_units, eff_lfac):
            # Anti-double-scaling: `$DIMLFAC` already includes `doc_mm` (e.g. `cm` + `dimlfac=10` or 1:2 `cm` + `dimlfac=20`).
            to_model = 1.0 / eff_lfac
        else:
            to_model = 1.0 / (doc_mm * eff_lfac)

        return cls(
            doc_units=eff_units,
            dimlfac=round(eff_lfac, 9),
            to_model_scale=round(to_model, 9),
            doc_unit_label=DOC_UNIT_LABELS.get(eff_units, f"unit({eff_units})"),
        )

    @classmethod
    def from_header(cls, doc_units: int = 4, dimlfac: float = 1.0) -> UnitContext:
        return cls.from_doc(None, doc_units=doc_units, dimlfac=dimlfac)

    def scale_to_doc_units(self, val: float, raw_unit: str | None = None) -> tuple[float, str]:
        """Convert explicit physical `raw_unit` into `$INSUNITS` (without dividing by `$DIMLFAC`)."""
        lbl = self.doc_unit_label
        u_tok = (raw_unit or "").strip()
        if not u_tok or u_tok.lower() == "doc":
            return float(val), lbl
        prompt_mm = resolve_prompt_unit_mm(u_tok)
        if prompt_mm is None:
            raise RevisionError(f"不支持的物理长度单位后缀: {raw_unit!r}")
        if self.doc_units == 0:
            raise RevisionError(
                "当前 DXF 未声明物理单位 ($INSUNITS=0)，拒绝隐式跨单位换算；请去掉单位后缀直接按图纸单位输入或先声明图纸单位。"
            )
        doc_mm = INSUNITS_TO_MM.get(self.doc_units)
        if doc_mm is None:
            raise RevisionError(f"不支持将「{raw_unit}」自动换算至当前 DXF 单位代码 ($INSUNITS={self.doc_units})。")
        return float(val) * (prompt_mm / doc_mm), lbl

    def scale_to_model(self, val: float, raw_unit: str | None = None) -> float:
        """Convert nominal/explicit `val` into exact modelspace units honoring `$INSUNITS` and `$DIMLFAC`."""
        scaled_doc, _ = self.scale_to_doc_units(val, raw_unit)
        u_norm = (raw_unit or "doc").strip().lower() or "doc"
        if u_norm != "doc" and dimlfac_embeds_mm_factor(self.doc_units, self.dimlfac):
            prompt_mm = resolve_prompt_unit_mm(raw_unit) or 1.0
            return (float(val) * prompt_mm) / self.dimlfac
        return scaled_doc / self.dimlfac

    def model_to_nominal(self, model_val: float) -> float:
        """Convert modelspace geometry length to displayed nominal dimension value."""
        return float(model_val) * self.dimlfac


class RejectedIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clause: str
    reason: RejectedReason
    matched_cue: str = ""


class IntentOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: str
    raw_clause: str = ""
    target_handles: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    scaled_params: dict[str, Any] = Field(default_factory=dict)


class _CompatibleVersionTag(str):
    """Canonical `str` version tag (`'intent-ir/v2.1'`) with backward-equality alias for pre-WP-13M Wave 12 checks."""

    _compat_aliases: frozenset[str]

    def __new__(cls, value: str, *, compat_aliases: Sequence[str] = ()) -> _CompatibleVersionTag:
        obj = super().__new__(cls, value)
        obj._compat_aliases = frozenset(compat_aliases)
        return obj

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return str.__eq__(self, other) or other in self._compat_aliases
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        if isinstance(other, str):
            return not self.__eq__(other)
        return super().__ne__(other)

    def __hash__(self) -> int:
        return str.__hash__(self)


INTENT_AST_SCHEMA_VERSION = "cad-revision-intent-ast/v1"
INTENT_SCOPE_PROPAGATOR_VERSION: str = _CompatibleVersionTag(
    "intent-ir/v2.1",
    compat_aliases=("intent-ir/v2",),
)


class RevisionIntentAST(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["cad-revision-intent-ast/v1"] = "cad-revision-intent-ast/v1"
    source_modality: SourceModality
    raw_input: str = ""
    affirmative_text: str = ""
    unit_context: UnitContext
    operations: list[IntentOp] = Field(default_factory=list)
    rejected_clauses: list[RejectedIntent] = Field(default_factory=list)
    derived_post_checks: list[dict[str, Any]] = Field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


# ======================================================================
# Shared Modality / Negation / Conditional / Advisory Gate (`intent-ir/v2.1`)
# ======================================================================

# Sentence-level conditional / pending-approval cues (`CONDITIONAL`).
# Note: `(?<!倘)若(?!干)` avoids matching `若干` ("several"), and `[^...注]` avoids matching `未注` ("unspecified").
_CONDITIONAL_RE = re.compile(
    r"(?:"
    r"如果|假如|假若|倘若|(?<!倘)若(?!干)|除非|万一|一旦|视情况|视现场|"
    r"如(?:无异议|有异议|无不妥|无问题|无误|可行|属实|有?需要|有?必要|遇|有(?!关\b)|不符|同意|获批|通过|发现|出现|发生|存在)|"
    r"前提是|在[^，,。！？；;\n]{1,20}前提下|(?:仅|只有)在[^，,。！？；;\n]{1,24}(?:时|情况下)|仅当[^，,。！？；;\n]{1,24}时|"
    r"(?<![对优款招接期])待[^。！？；;\n（）()]{1,28}(?:再|后|之后)|等[^。！？；;\n]{0,30}再|"
    r"等(?:确认|核实|审批|复核|审定|校核|会签|签字|同意|批复|通知|答复|实测)(?:之)?后|"
    r"(?:经|待|获)(?:业主|甲方|设计|监理|现场|有关方|相关方|总工|审核人)?(?:核实|确认|审批|复核|审定|校核|会签|签字|同意|批准|批复|认可)(?:无误)?(?:之)?后|"
    r"未经[^。！？；;\n]{0,24}(?:批准|审批|确认|同意|核实|许可|签字|复核|审定|会签|授权)|"
    r"(?:在)?未(?:获|经|得)?[^，,。！？；;\n注]{1,16}(?:前|之前)|"
    r"只要[^。！？；;\n]{1,30}就|当[^。！？；;\n]{1,30}时(?:才|再|则)|"
    r"\bif\b|\bunless\b|\bin\s+case\b|\bin\s+the\s+event\s+(?:that|of)\b|"
    r"\bprovided\s+(?:that\b|(?:clearance|approval|approved|confirmed|verified|checked)\b)|"
    r"\bas\s+long\s+as\b|\bon\s+condition\s+that\b|"
    r"\bassuming\b|\bsupposing\b|"
    r"(?:^|[.!?;,，。！？；\n（(\[]\s*)should\s+(?!not\b|n't\b|be\b)[a-zA-Z0-9_]|"
    r"\bshould\s+(?:any\s+|the\s+|a\s+|an\s+|site\s+|field\s+|client\s+|structural\s+)?[a-zA-Z0-9_-]+"
    r"(?:\s+[a-zA-Z0-9_-]+)?\s+(?:occur|arise|happen|fail|pass|interfere|clash|collide|conflict|exceed|"
    r"fall|drop|object|disagree|approve|agree|confirm|require|permit|allow|prove|"
    r"be\s+(?:found|needed|required|necessary|detected|encountered|approved|confirmed))\b|"
    r"\bwait\s+(?:until|till|for)\b|\bhold\s+until\b|"
    r"\bcontingent\s+on\b|\bdepending\s+on\b|"
    r"\bpending\b|\bonce\s+(?:approved|confirmed|verified|checked|reviewed|signed|cleared|authorized|granted)\b|"
    r"\bsubject\s+to\b|"
    r"\bwhen\b[^.!?;。！？；\n]{1,40}\bthen\b"
    r")",
    re.IGNORECASE,
)

# Whole-sentence revocation / rejection / deferral cues that invalidate the entire instruction
_WHOLE_REVOCATION_RE = re.compile(
    r"(?:"
    r"暂缓执行|暂缓修改|暂缓变更|暂缓处理|已驳回|已否决|不予执行|不予采纳|已作废|"
    r"\bhold\s+off(?:\s+on)?\b|\bpostpone(?:d)?\b|\bdefer(?:red)?\b|\bon\s+hold\b"
    r")",
    re.IGNORECASE,
)

# Whole-prompt advisory / tentative / question / ambiguous-alternative cues
_ADVISORY_RE = re.compile(
    r"(?:"
    r"[?？]|"
    r"是否|能否|可否|要不要|需不需要|对不对|对吗|是吗|行吗|好吗|妥否|"
    r"待定|(?:待确认|待核实|待商榷|待审批|待复核|待审定|待校核|待签字|待会签|待批复)(?!无误后|之后|后|再)|"
    r"请确认|请核实|请复核|请评估|请审批|疑问|"
    r"拟改为|拟改成|拟将|拟把|拟删|拟移|拟增|拟调|拟修|"
    r"建议(?:改为|改成|改|调整|修改|变动|将|把|删|删除|去掉|移|移动|平移|增|新增|添加|扩|设|倒|采用|使用|按|先|暂|不)|仅供参考|"
    r"\bwhether\b|\btbd\b|\bto\s+be\s+confirmed\b|\bto\s+be\s+determined\b|"
    r"\bplease\s+(?:verify|confirm|check|review)\b|\bverify\s+(?:if|that|whether)\b|"
    r"\bsuggest(?:ed|s|ing)?\b|\bpropose(?:d|s|ing)?\b|\brecommend(?:ed|s)?\b|"
    r"\bconsider\s+(?:changing|resizing|moving|deleting|removing|adding|modifying)\b|"
    r"\bmay\s+need\s+to\b|\bmight\s+need\s+to\b"
    r")",
    re.IGNORECASE,
)

_ALTERNATIVE_NUM_RE = re.compile(
    rf"\d+(?:\.\d+)?\s*{UNIT_TOKEN_PATTERN}?\s*(?:或|或者|\bor\b)\s*[⌀∅ΦφØøRr]?\s*\d+",
    re.IGNORECASE,
)

# Clause-level negation / preservation cues.
# Carefully excludes benign engineering & confirmation words:
#   - `识别` / `特别` / `分别` / `区别` / `判别` / `类别` / `级别` / `个别` / `甄别` / `鉴别` / `别墅` / `别人`
#   - `不可忽视` / `不容忽视` / `必不可少` / `不可或缺`
#   - `304不锈钢` / `不锈钢` / `不等距` / `不对称` / `不同` / `未注`
#   - Mirror's explicit `保留原图` / `不保留原图` continuation parameter
_CLAUSE_NEGATION_RE = re.compile(
    r"(?:"
    r"不要|不用|不必|暂不|暂勿|暂时不|先不|先别|"
    r"(?<![识类级特个分判区甄鉴国性阔告辞派])别(?![墅人名号字致])|"
    r"莫(?![氏斯科])|"
    r"不应|不宜|不许|不准|不得|"
    r"切忌|切勿|请勿|慎勿|毋|(?<![切请暂慎])勿|"
    r"(?<![顾无])忌(?:把|将|予|改|修改|变动?|更动|删|删除|去掉|移除|动|移动|平移|调|调整|扩|开|钻|打|加|新增|添加|倒|镜像|设|换|替换|用|使用|采用)|"
    r"禁止|严禁|绝不|决不|"
    r"(?<!必)不可(?!忽视|少|缺)|"
    r"不能(?!忽视)|"
    r"无需|无须|"
    r"不(?:把|将|予|再|作|改|修改|变动?|更动|删|删除|去掉|移除|动|移动|平移|调|调整|扩孔?|开孔?|钻孔?|打孔?|加|新增|添加|倒角|倒圆角?|镜像|执行|做|处理|设|换|替换)|"
    r"暂缓(?:执行|修改|处理|变更)?|已驳回|已否决|已取消|已作废|(?:先|暂时?)?取消|(?:本条|此项|该项)?作废|搁置|撤回|撤销|"
    r"保留(?!原图)|维持原|保持(?:原|不变|现状|现有)|原地不动|"
    r"\bdo\s*not\b|\bdon'?t\b|\bdoes\s*not\b|\bdoesn'?t\b|"
    r"\bshould\s*not\b|\bshouldn'?t\b|\bmust\s*not\b|\bmustn'?t\b|"
    r"\bcannot\b|\bcan'?t\b|\bnever\b|\bavoid\b|\brefrain(?:\s+from)?\b|"
    r"\bunder\s+no\s+circumstances\b|\bin\s+no\s+(?:case|event|way)\b|\bby\s+no\s+means\b|\bon\s+no\s+account\b|"
    r"\bprohibit(?:ed)?\b|\bforbid(?:den)?\b|\bno\s+need\s+to\b|\bhands\s+off\b|"
    r"\bhold\s+off(?:\s+on)?\b|\bpostpone(?:d)?\b|\bdefer(?:red)?\b|\bon\s+hold\b|\bcancel(?:led|ed)?\b|\brejected\b|\bvoid(?:ed)?\b|\bdisregard\b|"
    r"\bwithout\s+(?:deleting|removing|changing|modifying|moving|shifting|resizing|adding)\b|"
    r"\bleave\b[^,.;\n]{0,25}\b(?:unchanged|alone|as[- ]is|intact)\b|"
    r"^\s*(?:please\s+)?(?:keep|preserve|maintain)\b(?!\s+original)"
    r")",
    re.IGNORECASE,
)

# CAD action verbs that mark a complete predicate inside a negated clause (`不要删除这个孔`, `不要动Ø8孔`, `Ø12孔暂不修改`).
# Deliberately excludes prepositions `把` / `将` so split clauses like `切勿把Ø12孔，...，改为Ø18` stay unconsumed!
_CLAUSE_HAS_CAD_VERB_RE = re.compile(
    r"(?:\b(?:change|modify|resize|scale|delete|remove|erase|clear|move|shift|translate|offset|"
    r"add|create|insert|drill|bore|fillet|chamfer|round|bevel|mirror|flip|replace|update|set|"
    r"enlarge|expand|shrink|reduce|stretch|rotate|array|copy|touch|alter|keep|preserve|maintain|leave)\b|"
    r"改为|改成|改到|设为|设成|调整为?|修改为?|改动?|变动?|更动|换为|换成|替换为?|更新为|"
    r"删除?|删掉|删去|去掉|移除|清除|平移|移动|偏移|(?<![自手启联浮振松])动|往[左右上下]|向[左右上下]|"
    r"新增|添加|增加|扩孔?|开孔?|钻孔?|打孔?|扩大|加大|倒角|倒圆角?|镜像|对称复制|旋转|阵列|"
    r"保留(?!原图)|维持原|保持(?:原|不变|现状|现有)|原地不动)",
    re.IGNORECASE,
)

# Specific CAD geometric / annotation target nouns required for a negated clause to be considered self-contained
_CLAUSE_HAS_SPECIFIC_TARGET_RE = re.compile(
    r"(?:孔|圆|直径|孔径|半径|线|边|宽|高|长|厚|角|槽|轴|法兰|板|框|标注|尺寸|文字|文本|材料|材质|标题|图名|粗糙度|公差|引线|图层|"
    r"[⌀∅ØøΦφRrCc]\s*\d|"
    r"\b(?:holes?|circles?|diameters?|radii|radius|lines?|edges?|widths?|heights?|lengths?|corners?|fillets?|chamfers?|"
    r"slots?|shafts?|flanges?|plates?|dims?|dimensions?|texts?|materials?|titles?|notes?|layers?|entities|entity|it|this|that)\b)",
    re.IGNORECASE,
)

# Emphatic universal / cataphoric negation modifiers that force sentence-wide negation unless explicitly reset by true contrast (`but instead` / `但是把`)
_UNIVERSAL_NEGATION_SCOPE_RE = re.compile(
    r"(?:\bunder\s+(?:no|any)\s+(?:circumstances?|conditions?)\b|\bin\s+(?:no|any)\s+(?:case|event|way)\b|"
    r"\bby\s+no\s+means\b|\bon\s+no\s+account\b|\bfor\s+any\s+reason\b|\bwhatsoever\b|"
    r"\b(?:do\s*not|don'?t|never|must\s*not|prohibit(?:ed)?|forbid(?:den)?)\b[^.!?\n:]{0,36}\b(?:following|below)\b|"
    r"(?:严禁|禁止|切勿|请勿|不要|不得|暂不)[^，,。！？；;\n：:]{0,16}(?:以下|如下|下列)|"
    r"任何情况下|无论如何|决不允许|绝不允许|一律不)",
    re.IGNORECASE,
)

# True adversative conjunctions (`但是`, `而是`, `but instead`, `however`) vs scope-limiting adverbs (`只把`, `仅把`, `只需把`).
# In `intent-ir/v2.1`, scope limiters (`只把`/`仅把`/`只需把`/`only`) NEVER reset `CONDITIONAL` or block-list scopes!
_TRUE_ADVERSATIVE_RESET_RE = re.compile(
    r"^\s*(?:"
    r"(?P<strip_zh>但是|但(?=\s*(?:请|把|将|改|只|仅|先|对|往|向|新|增|删|移|倒|以下|如下|立即))|不过|然而|相反|而是)\s*|"
    r"(?P<strip_en>but\s+instead|but\s+rather|instead|however(?:\s*,\s*please|\s+please)?|rather|on\s+the\s+contrary|"
    r"but\s+(?=(?:please\s+|kindly\s+|only\s+|just\s+)?(?:change|modify|resize|scale|delete|remove|move|shift|translate|offset|add|create|insert|drill|fillet|chamfer|mirror|replace|update|set|enlarge)))\b[\s,]*"
    r")",
    re.IGNORECASE,
)

_SCOPE_LIMITER_RESET_RE = re.compile(
    r"^\s*(?P<keep_zh>(?:只|仅|只是|只需)\s*(?:把|将|改|设|调|换|删|移))",
    re.IGNORECASE,
)

# Numbered / bulleted list item prefixes (`1. `, `2) `, `- `, `• `, `(1) `, `①`)
_LIST_ITEM_MARKER_RE = re.compile(
    r"^\s*(?:"
    r"[-*•·▪▸‣⁃]\s+|"
    r"[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]\s*|"
    r"\(\s*(?:\d+|[a-zA-Z]|[一二三四五六七八九十]+)\s*\)\s*|"
    r"（\s*(?:\d+|[a-zA-Z]|[一二三四五六七八九十]+)\s*）\s*|"
    r"\d+\s*(?:[)）、]\s*|\.(?=\s|[^\x00-\x7f])\s*)|"
    r"[a-zA-Z]\s*(?:[)）、]\s+|\.\s+)"
    r")"
)

# Affirmative independent clause starter required when following a self-contained negated clause without `但是`/`but`
# (e.g., `"不要删除这个孔，把它的直径改为 18"`)
_INDEPENDENT_AFFIRMATIVE_STARTER_RE = re.compile(
    r"^\s*(?:请\s*)?(?:"
    r"(?:把|将|对|仅|只)\s*[^\s，,；;。!！\n]+|"
    r"(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|直径|孔径|半径|宽度|高度|长度|倒角|圆角|倒圆角)\s*(?:改为|改成|设为|调整为|替换成|换成)|"
    r"(?:please\s+|kindly\s+|only\s+|just\s+)?(?:change|modify|resize|set|update|replace|move|shift|translate|add|fillet|chamfer)\s+"
    r"(?:its|the|this|that|[⌀∅ØøΦφ]?\d|[a-z0-9_]+\s+(?:hole|circle|diameter|radius|width|height|length|material|text|title|chamfer|fillet))"
    r")",
    re.IGNORECASE,
)

# Coordinating / disjunctive continuations that inherit preceding negation (`or ...`, `nor ...`, `或者...`)
_NEGATED_COORD_CONTINUATION_RE = re.compile(
    r"^\s*(?:或者?|以及|及|甚至|也|亦|\bor\b|\bnor\b|\band\s+also\b|\bas\s+well\s+as\b)",
    re.IGNORECASE,
)

# Target-less trailing revocation clause (e.g. "将Ø12孔改为Ø18，先取消" or "将Ø12孔改为Ø18，作废")
_TRAILING_REVOCATION_CLAUSE_RE = re.compile(
    r"^\s*(?:先|暂时?|已|本条|此项|该项|上述)?\s*"
    r"(?:取消|作废|撤回|撤销|搁置|暂缓(?:执行|修改|变更|处理)?|驳回|否决|不予?(?:执行|采纳|修改)|算了|"
    r"\bcancel(?:led|ed)?\b|\babort(?:ed)?\b|\bwithdraw(?:n)?\b|\bdisregard\b|"
    r"\bon\s+hold\b|\bpostpone(?:d)?\b|\bdefer(?:red)?\b|\brejected\b|\bvoid(?:ed)?\b)"
    r"\s*(?:修改|变更|执行|处理|该项|此项|本条)?\s*$",
    re.IGNORECASE,
)

# Dangling single-word cross-line cues WITHOUT colon-list headers (e.g. "不要\n将Ø12孔改为Ø18")
_DANGLING_CROSSLINE_CUE_RE = re.compile(
    r"((?:不要|不用|不必|请勿|切忌|切勿|慎勿|严禁|禁止|暂不|暂勿|暂时不|先不|先别|"
    r"不应|不宜|不许|不准|不得|无需|无须|暂缓|不|待|等|把|将|忌|"
    r"\bdo\s*not|\bdon'?t|\bdoes\s*not|\bdoesn'?t|\bshould\s*not|\bshouldn'?t|"
    r"\bmust\s*not|\bmustn'?t|\bcannot|\bcan'?t|\bnever|\bavoid|\bhold\s+off(?:\s+on)?|"
    r"\bpostpone|\bdefer))\s*[\r\n]+(?![ \t]*(?:[-*•·▪▸‣⁃]\s|[①-⑳]|\(?\d+[.)、）]|\([a-zA-Z]\)|[a-zA-Z][.)]\s))\s*",
    re.IGNORECASE,
)

# Benign framing prefixes such as "这是不可忽视的已确认修改：把孔径改为 18" or "识别该圆孔并改为Ø18"
_BENIGN_CONFIRM_HEADER_RE = re.compile(
    r"^\s*(?:这是|此项为|属于|以下为)?\s*(?:不可忽视|不容忽视|必不可少|明确|已确认|正式确认)的?"
    r"(?:已确认|确认)?(?:修改|变更|调整|指令|要求|项)?\s*[:：]?\s*",
    re.IGNORECASE,
)

_BENIGN_RECOGNIZE_CONJ_RE = re.compile(
    r"^\s*(?:请)?(?:先)?识别(?P<obj>[^，,；;。!！\n0-9]{1,16}?)\s*(?:并(?:且)?|然后|再)\s*(?=(?:把|将|改|设|调整|删|去掉|移除|往|向|移|倒|扩|缩))",
    re.IGNORECASE,
)

_ABBREV_DOT_SUFFIXES = ("e.g.", "i.e.", "fig.", "dwg.", "eg.", "ie.", "no.", "vs.", "mr.", "dr.")


def _is_sentence_dot(text: str, idx: int) -> bool:
    """Return True when `text[idx] == '.'` is a hard sentence boundary rather than a decimal (`12.5`) or list item (`1.`)."""
    n = len(text)
    if idx > 0 and idx + 1 < n and text[idx - 1].isdigit() and text[idx + 1].isdigit():
        return False
    if (idx > 0 and text[idx - 1] == ".") or (idx + 1 < n and text[idx + 1] == "."):
        return False
    # Protect numbered / lettered list item prefixes at start of text or after newline (`1. `, `2.删除`, `a. `)
    line_start = max(text.rfind("\n", 0, idx), text.rfind("\r", 0, idx)) + 1
    line_prefix = text[line_start:idx]
    if re.fullmatch(r"\s*(?:\d+|[a-zA-Z])", line_prefix):
        return False
    prefix_cf = text[max(0, idx - 4) : idx + 1].lower()
    if any(prefix_cf.endswith(ab) for ab in _ABBREV_DOT_SUFFIXES):
        return False
    if idx + 1 >= n:
        return True
    nxt = text[idx + 1]
    return nxt.isspace() or ord(nxt) > 127


def _split_top_level_sentences(text: str) -> list[str]:
    """Split text into complete sentences on hard boundaries (`。`, `；`, `!`, `?`, `.`, `;`, `\\n`), protecting decimals & list prefixes."""
    sentences: list[str] = []
    buf: list[str] = []
    depth = 0
    in_dquote = False
    for i, ch in enumerate(text):
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_dquote = not in_dquote
            buf.append(ch)
        elif not in_dquote and ch in "（([【":
            depth += 1
            buf.append(ch)
        elif not in_dquote and ch in "）)]】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_dquote and depth == 0 and (ch in "。；;!！?？\r\n" or (ch == "." and _is_sentence_dot(text, i))):
            if ch in "?？":
                buf.append(ch)
            seg = "".join(buf).strip()
            if seg:
                sentences.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        sentences.append(tail)
    return sentences


def _split_hard_sentences_without_semicolon(line_text: str) -> list[str]:
    """Split a single line on hard sentence boundaries (`。`, `!`, `?`, `.`) WITHOUT splitting on `;` / `；`."""
    sentences: list[str] = []
    buf: list[str] = []
    depth = 0
    in_dquote = False
    for i, ch in enumerate(line_text):
        if ch == '"' and (i == 0 or line_text[i - 1] != "\\"):
            in_dquote = not in_dquote
            buf.append(ch)
        elif not in_dquote and ch in "（([【":
            depth += 1
            buf.append(ch)
        elif not in_dquote and ch in "）)]】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_dquote and depth == 0 and (ch in "。!！?？" or (ch == "." and _is_sentence_dot(line_text, i))):
            if ch in "?？":
                buf.append(ch)
            seg = "".join(buf).strip()
            if seg:
                sentences.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        sentences.append(tail)
    return sentences


def _split_top_level_semicolons(sentence: str) -> list[str]:
    """Split `sentence` on top-level `;` / `；` outside quotes and parentheses."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_dquote = False
    for i, ch in enumerate(sentence):
        if ch == '"' and (i == 0 or sentence[i - 1] != "\\"):
            in_dquote = not in_dquote
            buf.append(ch)
        elif not in_dquote and ch in "（([【":
            depth += 1
            buf.append(ch)
        elif not in_dquote and ch in "）)]】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_dquote and depth == 0 and ch in "；;":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_sentence_comma_clauses(sentence: str) -> list[str]:
    """Split a single sentence on top-level commas (`，` / `,`) outside parentheses/brackets/quotes."""
    chunks: list[str] = []
    buf: list[str] = []
    depth = 0
    in_dquote = False
    for i, ch in enumerate(sentence):
        if ch == '"' and (i == 0 or sentence[i - 1] != "\\"):
            in_dquote = not in_dquote
            buf.append(ch)
        elif not in_dquote and ch in "（([【":
            depth += 1
            buf.append(ch)
        elif not in_dquote and ch in "）)]】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_dquote and depth == 0 and ch in "，,":
            seg = "".join(buf).strip()
            if seg:
                chunks.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        chunks.append(tail)
    return chunks


def _split_top_level_clauses(text: str) -> list[str]:
    """Split text on sentence and comma clause boundaries outside parentheses, protecting decimals like `12.5`."""
    clauses: list[str] = []
    for sent in _split_top_level_sentences(text):
        for cl in _split_sentence_comma_clauses(sent):
            m_li = _LIST_ITEM_MARKER_RE.match(cl)
            cleaned_cl = cl[m_li.end() :].strip() if m_li is not None else cl.strip()
            if cleaned_cl:
                clauses.append(cleaned_cl)
    return clauses


def normalize_benign_framing(clause: str) -> str:
    """Normalize benign confirmation/recognition framing while preserving target nouns."""
    cleaned = _BENIGN_CONFIRM_HEADER_RE.sub("", clause).strip()
    m_rec = _BENIGN_RECOGNIZE_CONJ_RE.match(cleaned)
    if m_rec:
        obj = (m_rec.group("obj") or "").strip()
        rest = cleaned[m_rec.end() :].strip()
        if obj and not re.match(r"^(?:把|将)\b", rest):
            cleaned = f"把{obj}{rest}" if not rest.startswith(obj) else rest
        else:
            cleaned = rest
    elif re.match(r"^\s*(?:请)?识别(?:框内|区域内|此处|该|这个)?", cleaned) and re.search(
        r"(?:改为|改成|设为|调整为|删除|删掉|去掉|移除|平移|移动|往[左右上下]|向[左右上下]|倒角|倒圆角)",
        cleaned,
    ):
        cleaned = re.sub(r"^\s*(?:请)?识别", "把", cleaned, count=1).strip()
    return cleaned


def _strip_contrastive_reset_prefix(
    clause: str,
    *,
    allow_scope_limiter: bool = True,
) -> tuple[bool, bool, str]:
    """Check whether `clause` begins with a contrastive reset.

    Returns `(has_reset, is_true_adversative, remaining_clause)`:
    - True adversative conjunctions (`但是`, `而是`, `but instead`, `however`) set `is_true_adversative=True`.
    - Scope-limiting adverbs (`只把`, `仅把`, `只需把`) match ONLY when `allow_scope_limiter=True`
      (i.e. after a self-contained `NEGATED` clause, NEVER inside `CONDITIONAL` or block-list scope!).
    """
    m_adv = _TRUE_ADVERSATIVE_RESET_RE.match(clause)
    if m_adv:
        rest = clause[m_adv.end() :].strip(" ，,")
        return (bool(rest), True, rest or clause)
    if allow_scope_limiter:
        m_lim = _SCOPE_LIMITER_RESET_RE.match(clause)
        if m_lim:
            return (True, False, clause.strip())
    return (False, False, clause)


def _is_self_contained_negated_clause(norm_cl: str) -> bool:
    """Return True iff `norm_cl` consumes its negation on its own complete CAD verb + specific target."""
    if _UNIVERSAL_NEGATION_SCOPE_RE.search(norm_cl):
        return False
    if not _CLAUSE_HAS_CAD_VERB_RE.search(norm_cl):
        return False
    if not _CLAUSE_HAS_SPECIFIC_TARGET_RE.search(norm_cl):
        return False
    return True


def _has_independent_main_clause_alongside_conditional(seg: str) -> bool:
    """Return True when `seg` has a separate non-conditional CAD action clause alongside its conditional subclause."""
    subclauses = _split_sentence_comma_clauses(seg)
    if len(subclauses) <= 1:
        return False
    return any(
        _CLAUSE_HAS_CAD_VERB_RE.search(sc) and not _CONDITIONAL_RE.search(sc)
        for sc in subclauses
    )


def _split_line_preserving_semicolon_scope(line_text: str) -> list[str]:
    """Split `line_text` into sentence units without severing `;`/`；`-connected conditionals or unconsumed negations."""
    units: list[str] = []
    for hard_sent in _split_hard_sentences_without_semicolon(line_text):
        semi_parts = _split_top_level_semicolons(hard_sent)
        if len(semi_parts) <= 1:
            units.append(hard_sent)
            continue
        merged: list[str] = [semi_parts[0]]
        for nxt in semi_parts[1:]:
            cur = merged[-1]
            cur_norm = normalize_benign_framing(cur)
            nxt_norm = normalize_benign_framing(nxt)
            unclosed_left_cond = bool(
                _CONDITIONAL_RE.search(cur_norm)
                and (
                    not _CLAUSE_HAS_CAD_VERB_RE.search(cur_norm)
                    or re.match(
                        r"^\s*(?:则|就|再|才|便|那(?:么)?|并(?:且)?|同时|(?:只|仅|只是|只需)\s*(?:把|将|改)|"
                        r"\bthen\b|\bonly\b|\bjust\b|\band\b)",
                        nxt_norm,
                        re.IGNORECASE,
                    )
                )
            )
            unclosed_left_neg = bool(
                _CLAUSE_NEGATION_RE.search(cur_norm)
                and not _is_self_contained_negated_clause(cur_norm)
            )
            postposed_right_cond = bool(
                _CONDITIONAL_RE.search(nxt_norm)
                and not _has_independent_main_clause_alongside_conditional(nxt_norm)
            )
            trailing_right_rev = bool(_TRAILING_REVOCATION_CLAUSE_RE.match(nxt_norm))
            if unclosed_left_cond or unclosed_left_neg or postposed_right_cond or trailing_right_rev:
                merged[-1] = f"{cur}，{nxt}"
            else:
                merged.append(nxt)
        units.extend(merged)
    return units


def gate_prompt_modality(
    raw_text: str,
    *,
    allow_question_pin: bool = False,
) -> tuple[str, list[RejectedIntent]]:
    """Evaluate bilingual Clause Scope Stack (`intent-ir/v2.1`) on `raw_text`.

    Returns `(affirmative_text, rejected_clauses)`:
    - Block-level colon headers (`严禁以下修改：\\n1. ...\\n2. ...`, `Do not perform any of the following:\\n- ...`,
      `如果甲方同意，执行以下修改：\\n1. ...`) push a persistent block scope across numbered/bulleted list lines.
    - Semicolon-joined conditional protases (`如果甲方审批通过；把Ø12孔改为Ø18`) and postposed conditionals
      (`...，如果甲方同意`, `... if approved`, `... provided that clearance passes`, `... should interference occur`,
      `... unless confirmed`) stay bound to the same clause scope stack and back-propagate `CONDITIONAL` onto
      preceding affirmative clauses in the same sentence even when an earlier negated clause appeared first.
    - Scope-limiting adverbs (`只把`, `仅把`, `只需把`, `only`) NEVER reset `CONDITIONAL` or block-list scopes,
      while preserving explicit post-negation scope resets (`不要动Ø8孔，只把Ø12孔改为Ø18`) and self-contained
      negated + independent affirmative pairs (`不要删除这个孔，把它的直径改为 18`).
    """
    clean = re.sub(r"[\u2018\u2019\u02bc\uff07]", "'", (raw_text or "").strip())
    if not clean:
        return "", []

    # Collapse bare single-word cross-line cues (e.g. "不要\n将Ø12孔改为Ø18") when NOT introducing a list block
    while _DANGLING_CROSSLINE_CUE_RE.search(clean):
        clean = _DANGLING_CROSSLINE_CUE_RE.sub(r"\1 ", clean)

    # 1. Whole-prompt revocation / deferral gate (`NEGATED`)
    m_rev = _WHOLE_REVOCATION_RE.search(clean)
    if m_rev:
        return "", [RejectedIntent(clause=clean, reason="NEGATED", matched_cue=m_rev.group(0))]

    # 2. Whole-prompt advisory / uncertain / question gate (`ADVISORY`)
    if not allow_question_pin:
        m_adv = _ADVISORY_RE.search(clean) or _ALTERNATIVE_NUM_RE.search(clean)
        if m_adv:
            return "", [RejectedIntent(clause=clean, reason="ADVISORY", matched_cue=m_adv.group(0))]

    has_mirror_context = bool(re.search(r"(?:镜像|对称复制|\bmirror\b)", clean, re.IGNORECASE))
    kept: list[str] = []
    rejected: list[RejectedIntent] = []

    # 3. Line / Colon-Header Block Scope Stack -> builds `(sentence_text, inherited_block_scope)` units
    # `block_scope`: `(reason, matched_cue, covers_plain_lines)`
    block_scope: tuple[RejectedReason, str, bool] | None = None
    sentence_units: list[tuple[str, tuple[RejectedReason, str, str] | None]] = []

    for raw_ln in clean.splitlines():
        ln_stripped = raw_ln.strip()
        if not ln_stripped:
            if block_scope is not None:
                # After a blank line, block scope continues ONLY for explicit bulleted/numbered list items
                block_scope = (block_scope[0], block_scope[1], False)
            continue

        m_list = _LIST_ITEM_MARKER_RE.match(ln_stripped)
        is_list_item = m_list is not None
        ln_body = ln_stripped[m_list.end() :].strip() if m_list is not None else ln_stripped
        if not ln_body:
            continue

        if block_scope is not None and not is_list_item:
            if not block_scope[2]:
                block_scope = None
            else:
                has_adv_hdr, is_true_adv_hdr, _ = _strip_contrastive_reset_prefix(
                    normalize_benign_framing(ln_body),
                    allow_scope_limiter=False,
                )
                if has_adv_hdr and is_true_adv_hdr:
                    block_scope = None

        # Detect colon-ending block headers (`严禁以下修改：`, `Do not perform any of the following:`, `如果甲方同意：`)
        if not is_list_item and ln_stripped.endswith((":", "：")):
            hdr_core = normalize_benign_framing(ln_stripped[:-1].strip())
            if not hdr_core:
                block_scope = None
                continue
            m_hdr_neg = _CLAUSE_NEGATION_RE.search(hdr_core)
            if m_hdr_neg:
                covers_plain = not _is_self_contained_negated_clause(hdr_core)
                block_scope = ("NEGATED", m_hdr_neg.group(0), covers_plain)
                rejected.append(RejectedIntent(clause=ln_stripped, reason="NEGATED", matched_cue=m_hdr_neg.group(0)))
                continue
            m_hdr_cond = _CONDITIONAL_RE.search(hdr_core)
            if m_hdr_cond:
                block_scope = ("CONDITIONAL", m_hdr_cond.group(0), True)
                rejected.append(
                    RejectedIntent(clause=ln_stripped, reason="CONDITIONAL", matched_cue=m_hdr_cond.group(0))
                )
                continue
            block_scope = None
            if not _CLAUSE_HAS_SPECIFIC_TARGET_RE.search(hdr_core):
                continue

        inherited: tuple[RejectedReason, str, str] | None = (
            (block_scope[0], block_scope[1], "block")
            if (block_scope is not None and (is_list_item or block_scope[2]))
            else None
        )
        for sent_seg in _split_line_preserving_semicolon_scope(ln_body):
            sentence_units.append((sent_seg, inherited))

    # 4. Unified Intra-Sentence Clause Scope Stack + Postposed Conditional Back-Propagation
    for sent, inherited_scope in sentence_units:
        sent_clauses = _split_sentence_comma_clauses(sent)
        if not sent_clauses:
            continue

        active_scope: tuple[RejectedReason, str, str] | None = inherited_scope
        # `mode` in `active_scope`:
        #   - `"block"`: inherited from colon-introduced prohibited/conditional header (blocks entire item)
        #   - `"universal"`: emphatic/cataphoric negation (`under no circumstances`, `严禁以下...`)
        #   - `"open"`: open `CONDITIONAL` or unconsumed `NEGATED` (`切勿把Ø12孔，...`)
        #   - `"self_contained"`: `NEGATED` consumed on own verb+target (`不要删除这个孔`, `不要动Ø8孔`)
        sent_records: list[dict[str, Any]] = []

        for cl in sent_clauses:
            m_li_cl = _LIST_ITEM_MARKER_RE.match(cl)
            cl_unmarked = cl[m_li_cl.end() :].strip() if m_li_cl is not None else cl
            norm_cl = normalize_benign_framing(cl_unmarked)
            if not norm_cl:
                continue

            # Preserve mirror continuation parameter `(不)?保留原图(元)?` when prior clause was kept
            if has_mirror_context and re.fullmatch(r"(?:不)?保留原图(?:元)?", norm_cl) and active_scope is None:
                sent_records.append({"kind": "KEPT", "raw": cl, "norm": norm_cl})
                continue

            # Target-less trailing revocation clause (e.g. "将Ø12孔改为Ø18，先取消") revokes all preceding kept clauses
            m_trail_rev = _TRAILING_REVOCATION_CLAUSE_RE.match(norm_cl)
            if m_trail_rev:
                cue_str = m_trail_rev.group(0).strip()
                for prev_kept in kept:
                    rejected.append(RejectedIntent(clause=prev_kept, reason="NEGATED", matched_cue=cue_str))
                kept.clear()
                for rec in sent_records:
                    if rec["kind"] == "KEPT":
                        rec["kind"] = "REJECTED"
                        rec["reason"] = "NEGATED"
                        rec["cue"] = cue_str
                active_scope = ("NEGATED", cue_str, "open")
                sent_records.append({"kind": "REJECTED", "raw": cl, "reason": "NEGATED", "cue": cue_str})
                continue

            # Check explicit contrastive reset (`但是把...`, `but instead ...`, or post-self-contained-negation `只把...`)
            if active_scope is not None and active_scope[2] != "block":
                allow_limiter = active_scope[0] == "NEGATED" and active_scope[2] == "self_contained"
                has_reset, _is_true_adv, candidate_cl = _strip_contrastive_reset_prefix(
                    norm_cl,
                    allow_scope_limiter=allow_limiter,
                )
                if has_reset:
                    active_scope = None
                    norm_cl = candidate_cl

            cl_for_neg_check = (
                re.sub(r"(?:不)?保留原图(?:元)?", "", norm_cl) if has_mirror_context else norm_cl
            )
            m_neg = _CLAUSE_NEGATION_RE.search(cl_for_neg_check)
            if m_neg:
                cue_val = m_neg.group(0)
                if active_scope is not None and active_scope[2] == "block":
                    sent_records.append(
                        {"kind": "REJECTED", "raw": cl, "reason": active_scope[0], "cue": active_scope[1]}
                    )
                    continue
                if _UNIVERSAL_NEGATION_SCOPE_RE.search(cl_for_neg_check):
                    neg_mode = "universal"
                elif active_scope is None and _is_self_contained_negated_clause(cl_for_neg_check):
                    neg_mode = "self_contained"
                else:
                    neg_mode = "open"
                active_scope = ("NEGATED", cue_val, neg_mode)
                sent_records.append({"kind": "REJECTED", "raw": cl, "reason": "NEGATED", "cue": cue_val})
                continue

            m_cond_sub = _CONDITIONAL_RE.search(norm_cl)
            if m_cond_sub:
                if active_scope is not None and active_scope[0] == "NEGATED" and active_scope[2] in {
                    "open",
                    "universal",
                    "block",
                }:
                    # Parenthetical conditional inside an already-open unconsumed negation (`切勿把Ø12孔，未经总工批准，改为Ø18`)
                    sent_records.append(
                        {"kind": "REJECTED", "raw": cl, "reason": "NEGATED", "cue": active_scope[1]}
                    )
                    continue
                cond_cue = (
                    active_scope[1]
                    if (active_scope is not None and active_scope[0] == "CONDITIONAL")
                    else m_cond_sub.group(0)
                )
                # Postposed conditional back-propagation: retroactively mark unlocked affirmative clauses in `sent`
                for rec in sent_records:
                    if rec["kind"] == "KEPT":
                        rec["kind"] = "REJECTED"
                        rec["reason"] = "CONDITIONAL"
                        rec["cue"] = cond_cue
                next_mode = "block" if (active_scope is not None and active_scope[2] == "block") else "open"
                active_scope = ("CONDITIONAL", cond_cue, next_mode)
                sent_records.append({"kind": "REJECTED", "raw": cl, "reason": "CONDITIONAL", "cue": cond_cue})
                continue

            if active_scope is not None:
                sc_reason, sc_cue, sc_mode = active_scope
                if (
                    sc_mode == "self_contained"
                    and not _NEGATED_COORD_CONTINUATION_RE.search(norm_cl)
                    and _INDEPENDENT_AFFIRMATIVE_STARTER_RE.match(norm_cl)
                    and _CLAUSE_HAS_CAD_VERB_RE.search(norm_cl)
                ):
                    active_scope = None
                    sent_records.append({"kind": "KEPT", "raw": cl, "norm": norm_cl})
                    continue
                sent_records.append({"kind": "REJECTED", "raw": cl, "reason": sc_reason, "cue": sc_cue})
                continue

            sent_records.append({"kind": "KEPT", "raw": cl, "norm": norm_cl})

        for rec in sent_records:
            if rec["kind"] == "KEPT":
                kept.append(rec["norm"])
            else:
                rejected.append(
                    RejectedIntent(clause=rec["raw"], reason=rec["reason"], matched_cue=rec["cue"])
                )

    return "，".join(kept), rejected


# ======================================================================
# Deterministic Post-Condition Derivation (`derived_post_checks`)
# ======================================================================


def derive_post_checks_from_ast(ops: Sequence[IntentOp], unit_ctx: UnitContext) -> list[dict[str, Any]]:
    """Derive machine-verifiable `PostConditionSpec` dicts from executed/compiled `IntentOp`s."""
    checks: list[dict[str, Any]] = []
    for op_item in ops:
        kind = op_item.op
        sp = op_item.scaled_params
        p = op_item.params
        hs = [str(h).upper() for h in op_item.target_handles if h]

        if kind == "add_circle_hole":
            center = sp.get("center") or p.get("center")
            diameter = sp.get("diameter")
            if diameter is None and p.get("diameter") is not None:
                diameter = unit_ctx.scale_to_model(float(p["diameter"]), p.get("diameter_unit") or p.get("unit"))
            if center is not None and diameter is not None and float(diameter) > 0:
                checks.append(
                    {
                        "check": "circle_exists_at",
                        "center": [float(center[0]), float(center[1])],
                        "diameter": float(diameter),
                        "layer": p.get("layer"),
                        "label": f"AST新增圆孔核验 ⌀{unit_ctx.model_to_nominal(float(diameter)):g}",
                    }
                )

        elif kind == "add_bolt_circle":
            center = sp.get("center") or p.get("center") or [0.0, 0.0]
            hd = sp.get("hole_diameter")
            pcd = sp.get("bolt_circle_diameter")
            cnt = int(p.get("count", 0) or 0)
            if hd is None and p.get("hole_diameter") is not None:
                hd = unit_ctx.scale_to_model(float(p["hole_diameter"]), p.get("hole_unit") or p.get("unit"))
            if pcd is None and p.get("bolt_circle_diameter") is not None:
                pcd = unit_ctx.scale_to_model(float(p["bolt_circle_diameter"]), p.get("pcd_unit") or p.get("unit"))
            if cnt >= 2 and hd and pcd:
                checks.append(
                    {
                        "check": "bolt_circle_exists",
                        "center": [float(center[0]), float(center[1])],
                        "count": cnt,
                        "hole_diameter": float(hd),
                        "bolt_circle_diameter": float(pcd),
                        "start_angle_deg": float(p.get("start_angle_deg", 0.0)),
                        "label": f"AST均布孔核验 {cnt}×⌀{unit_ctx.model_to_nominal(float(hd)):g}",
                    }
                )

        elif kind == "fillet_corner":
            rad = sp.get("radius")
            if rad is None and p.get("radius") is not None:
                rad = unit_ctx.scale_to_model(float(p["radius"]), p.get("unit"))
            if rad is not None and float(rad) > 0:
                checks.append(
                    {
                        "check": "corner_fillet_exists",
                        "radius": float(rad),
                        "min_count": int(sp.get("min_count", 1) or 1),
                        "label": f"AST圆角核验 R{unit_ctx.model_to_nominal(float(rad)):g}",
                    }
                )

        elif kind == "chamfer_corner":
            d1 = sp.get("distance1")
            d2 = sp.get("distance2")
            if d1 is None and p.get("distance1") is not None:
                d1 = unit_ctx.scale_to_model(float(p["distance1"]), p.get("distance1_unit") or p.get("unit"))
            if d2 is None and p.get("distance2") is not None:
                d2 = unit_ctx.scale_to_model(float(p["distance2"]), p.get("distance2_unit") or p.get("unit"))
            if d1 is not None and float(d1) > 0:
                chk_c: dict[str, Any] = {
                    "check": "corner_chamfer_exists",
                    "distance1": float(d1),
                    "min_count": int(sp.get("min_count", 1) or 1),
                    "label": f"AST倒角核验 C{unit_ctx.model_to_nominal(float(d1)):g}",
                }
                if d2 is not None and float(d2) > 0:
                    chk_c["distance2"] = float(d2)
                checks.append(chk_c)

        elif kind == "mirror_entities":
            added_h = [str(h).upper() for h in (sp.get("added_handles") or ()) if h]
            if added_h:
                checks.append(
                    {
                        "check": "mirrored_handles_exist",
                        "added_handles": added_h,
                        "min_count": len(added_h),
                        "label": "AST镜像新增图元核验",
                    }
                )
            if p.get("keep_original") is False and hs:
                checks.append({"check": "handles_absent", "handles": hs, "label": "AST镜像移除原图元核验"})

        elif kind in {"delete_entities", "delete"}:
            del_h = [str(h).upper() for h in (sp.get("deleted_handles") or hs) if h]
            if del_h:
                checks.append({"check": "handles_absent", "handles": del_h, "label": "AST删除句柄缺席核验"})

        elif kind in {"move_entities", "translate"}:
            dx = sp.get("dx")
            dy = sp.get("dy")
            if dx is None and p.get("dx") is not None:
                dx = unit_ctx.scale_to_model(float(p["dx"]), p.get("dx_unit") or p.get("unit"))
            if dy is None and p.get("dy") is not None:
                dy = unit_ctx.scale_to_model(float(p["dy"]), p.get("dy_unit") or p.get("unit"))
            if hs and (dx is not None or dy is not None):
                checks.append(
                    {
                        "check": "handles_translated",
                        "handles": hs,
                        "dx": float(dx or 0.0),
                        "dy": float(dy or 0.0),
                        "label": "AST图元平移核验",
                    }
                )

        elif kind in {"resize_hole", "resize_circle", "resize_block_circle", "resize_single_insert_circle"}:
            diam = sp.get("new_diameter") or sp.get("diameter")
            if diam is None and p.get("new_diameter") is not None:
                diam = unit_ctx.scale_to_model(float(p["new_diameter"]), p.get("new_diameter_unit") or p.get("unit"))
            if hs and diam is not None and float(diam) > 0:
                checks.append(
                    {
                        "check": "circle_diameter_equals",
                        "handles": hs,
                        "diameter": float(diam),
                        "label": f"AST孔径核验 ⌀{unit_ctx.model_to_nominal(float(diam)):g}",
                    }
                )
                checks.append({"check": "resized_circle_dimensions_synced", "label": "AST关联孔径尺寸同步核验"})

        elif kind in {"resize_linear", "stretch_linear"}:
            length = sp.get("new_length") or sp.get("length")
            if length is None and p.get("new_length") is not None:
                length = unit_ctx.scale_to_model(float(p["new_length"]), p.get("new_length_unit") or p.get("unit"))
            if hs and length is not None and float(length) > 0:
                checks.append(
                    {
                        "check": "linear_span_equals",
                        "handles": hs,
                        "length": float(length),
                        "axis": str(p.get("axis") or sp.get("axis") or "auto"),
                        "label": f"AST线性跨度核验 {unit_ctx.model_to_nominal(float(length)):g}",
                    }
                )

        elif kind in {"update_text", "edit_text"}:
            exp_sub = str(sp.get("expected_substring") or p.get("new_text") or "")
            if hs and exp_sub:
                checks.append(
                    {
                        "check": "text_contains",
                        "handles": hs,
                        "expected_substring": exp_sub,
                        "label": f"AST文字核验「{exp_sub}」",
                    }
                )

        elif kind == "modify_where":
            if p.get("delete") and hs:
                checks.append({"check": "handles_absent", "handles": hs, "label": "AST条件批量删除核验"})
            else:
                if hs and sp.get("set_diameter") is not None and float(sp["set_diameter"]) > 0:
                    checks.append(
                        {
                            "check": "circle_diameter_equals",
                            "handles": hs,
                            "diameter": float(sp["set_diameter"]),
                            "label": "AST条件批量孔径核验",
                        }
                    )
                if hs and (abs(float(sp.get("translate_dx", 0.0))) > 1e-9 or abs(float(sp.get("translate_dy", 0.0))) > 1e-9):
                    checks.append(
                        {
                            "check": "handles_translated",
                            "handles": hs,
                            "dx": float(sp.get("translate_dx", 0.0)),
                            "dy": float(sp.get("translate_dy", 0.0)),
                            "label": "AST条件批量位移核验",
                        }
                    )
                txt_rep = p.get("text_replace")
                if hs and isinstance(txt_rep, (list, tuple)) and len(txt_rep) == 2 and str(txt_rep[1]):
                    checks.append(
                        {
                            "check": "text_contains",
                            "handles": hs,
                            "expected_substring": str(txt_rep[1]),
                            "label": f"AST条件文字替换核验「{txt_rep[1]}」",
                        }
                    )
                if hs and (p.get("set_layer") or p.get("set_color") is not None or p.get("set_linetype")):
                    checks.append(
                        {
                            "check": "entity_property_equals",
                            "handles": hs,
                            "layer": p.get("set_layer"),
                            "color": int(p["set_color"]) if p.get("set_color") is not None else None,
                            "linetype": p.get("set_linetype"),
                            "label": "AST条件图层/颜色/线型属性核验",
                        }
                    )

        elif kind in {"merge_hole_pcd_callout", "split_hole_pcd_callout"}:
            checks.append({"check": "no_duplicate_pcd_dimension", "label": "AST孔组节圆无重标核验"})
            checks.append({"check": "pitch_circle_geometry_preserved", "label": "AST节圆几何完好核验"})

        elif kind == "reposition_leader":
            side = p.get("expected_side") or sp.get("expected_side")
            if side in {"left", "right"}:
                checks.append(
                    {
                        "check": "leader_side_matches",
                        "expected_side": side,
                        "handles": hs,
                        "label": f"AST引线方位核验({side})",
                    }
                )

    return checks


# ======================================================================
# Lightweight Clause -> IntentOp Analyzer & Unified Compiler Entrypoints
# ======================================================================


def _infer_nl_clause_intent_op(
    clause: str,
    unit_ctx: UnitContext,
    candidate_handles: Sequence[str] = (),
) -> IntentOp | None:
    """Parse an affirmative NL/Redline clause into a normalized `IntentOp`."""
    cl = clause.strip()
    if not cl:
        return None
    cands = [str(h).upper() for h in candidate_handles if h]

    # 1. Bolt circle
    m_bcd = re.search(
        rf"(?:新增|添加|增加|加(?:一圈)?|打|开|钻|\badd\b)\s*(?P<cnt>\d+)\s*(?:[xX×\-]|个)?\s*(?:[⌀∅ØøΦφMm])?\s*"
        rf"(?P<hd>\d+(?:\.\d+)?)\s*(?P<u1>{UNIT_TOKEN_PATTERN})?(?:[^0-9]*?)"
        rf"(?:节圆(?:直径)?|分布圆(?:直径)?|PCD|pcd|圆周)\s*(?:直径|为|:|：|=)?\s*(?:[⌀∅ØøΦφ])?\s*"
        rf"(?P<pcd>\d+(?:\.\d+)?)\s*(?P<u2>{UNIT_TOKEN_PATTERN})?",
        cl,
        re.IGNORECASE,
    )
    if m_bcd:
        cnt = int(m_bcd.group("cnt"))
        hd_raw = float(m_bcd.group("hd"))
        pcd_raw = float(m_bcd.group("pcd"))
        u1 = m_bcd.group("u1")
        u2 = m_bcd.group("u2")
        return IntentOp(
            op="add_bolt_circle",
            raw_clause=cl,
            target_handles=cands,
            params={"count": cnt, "hole_diameter": hd_raw, "bolt_circle_diameter": pcd_raw, "hole_unit": u1, "pcd_unit": u2},
            scaled_params={
                "hole_diameter": unit_ctx.scale_to_model(hd_raw, u1),
                "bolt_circle_diameter": unit_ctx.scale_to_model(pcd_raw, u2),
            },
        )

    # 2. Add single hole
    if re.search(r"(?:新增|添加|增加|新开|开一个|打一个|加一个|钻一个|(?<!不)开|(?<!不)钻|\badd\b)", cl, re.IGNORECASE) and re.search(
        r"(?:孔|圆|\bhole\b|\bcircle\b)", cl, re.IGNORECASE
    ) and not re.search(r"(?:改成|改为|设为|调整为|变成|\bchange\b|\bresize\b)", cl, re.IGNORECASE):
        m_ctr = re.search(
            rf"[\(（]\s*(?P<x>-?\d+(?:\.\d+)?)\s*(?P<ux>{UNIT_TOKEN_PATTERN})?\s*[,，]\s*"
            rf"(?P<y>-?\d+(?:\.\d+)?)\s*(?P<uy>{UNIT_TOKEN_PATTERN})?\s*[\)）]\s*(?P<ua>{UNIT_TOKEN_PATTERN})?",
            cl,
            re.IGNORECASE,
        )
        cl_rest = (cl[: m_ctr.start()] + " " + cl[m_ctr.end() :]) if m_ctr else cl
        m_hd = re.search(
            rf"(?:直径|孔径|[⌀∅ØøΦφ])\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
            cl_rest,
            re.IGNORECASE,
        ) or re.search(
            rf"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?\s*的?\s*(?:圆孔|通孔|定位孔|孔|\bhole\b)",
            cl_rest,
            re.IGNORECASE,
        )
        if m_hd:
            d_raw = float(m_hd.group("val"))
            d_u = m_hd.group("unit")
            scaled: dict[str, Any] = {"diameter": unit_ctx.scale_to_model(d_raw, d_u)}
            params: dict[str, Any] = {"diameter": d_raw, "diameter_unit": d_u}
            if m_ctr:
                cu = m_ctr.group("ux") or m_ctr.group("uy") or m_ctr.group("ua")
                cx_r, cy_r = float(m_ctr.group("x")), float(m_ctr.group("y"))
                params["center"] = [cx_r, cy_r]
                params["center_unit"] = cu
                scaled["center"] = [unit_ctx.scale_to_model(cx_r, cu), unit_ctx.scale_to_model(cy_r, cu)]
            return IntentOp(
                op="add_circle_hole",
                raw_clause=cl,
                target_handles=cands,
                params=params,
                scaled_params=scaled,
            )

    # 3. Fillet / Chamfer / Mirror
    cl_unquoted = unwrap_quoted_numbers(cl)
    _corner_cnt_re = re.compile(
        r"(?:(?:全部|所有|各个)\s*(?:(?:\d+|[一二两三四五六七八九十]+)\s*个?\s*)?(?:拐角|直角|折角|内角|外角|角)?|"
        r"(?:\d+|[一二两三四五六七八九十]+)\s*个?\s*(?:拐角|直角|折角|内角|外角|角))",
        re.IGNORECASE,
    )
    if re.search(r"(?:倒圆角|导圆角|圆角|\bfillet\b)", cl_unquoted, re.IGNORECASE):
        cl_for_r = _corner_cnt_re.sub(" ", cl_unquoted)
        m_r = (
            re.search(
                rf"(?:[Rr]|半径|圆角(?:半径)?\s*(?:改为|改成|设为|为)?)\s*(?P<r>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
                cl_for_r,
                re.IGNORECASE,
            )
            or re.search(
                rf"(?:倒圆角|导圆角|\bfillet\b)\s*(?P<r>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
                cl_for_r,
                re.IGNORECASE,
            )
            or re.search(rf"(?P<r>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?", cl_for_r, re.IGNORECASE)
        )
        if m_r:
            rv = float(m_r.group("r"))
            ru = m_r.group("unit")
            return IntentOp(
                op="fillet_corner",
                raw_clause=cl,
                target_handles=cands,
                params={"radius": rv, "unit": ru},
                scaled_params={"radius": unit_ctx.scale_to_model(rv, ru)},
            )

    if re.search(r"(?:倒角|倒斜角|斜角|\bchamfer\b)", cl_unquoted, re.IGNORECASE) and "圆角" not in cl_unquoted:
        cl_for_c = _corner_cnt_re.sub(" ", cl_unquoted)
        m_c = (
            re.search(rf"[Cc]\s*(?P<d>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?", cl_for_c, re.IGNORECASE)
            or re.search(
                rf"(?:倒角|倒斜角|斜角|\bchamfer\b)\s*(?P<d>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
                cl_for_c,
                re.IGNORECASE,
            )
            or re.search(rf"(?P<d>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?", cl_for_c, re.IGNORECASE)
        )
        if m_c:
            dv = float(m_c.group("d"))
            du = m_c.group("unit")
            return IntentOp(
                op="chamfer_corner",
                raw_clause=cl,
                target_handles=cands,
                params={"distance1": dv, "distance1_unit": du},
                scaled_params={"distance1": unit_ctx.scale_to_model(dv, du)},
            )

    if re.search(r"(?:镜像|对称复制|\bmirror\b)", cl_unquoted, re.IGNORECASE):
        is_h = bool(re.search(r"(?:上下|水平|X\s*轴|y\s*=|\bhorizontal\b)", cl_unquoted, re.IGNORECASE))
        m_ax = re.search(rf"(?:[xXyY]\s*=\s*|轴线?\s*)(?P<c>-?\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?", cl_unquoted)
        cv = float(m_ax.group("c")) if m_ax else 0.0
        cu = m_ax.group("unit") if m_ax else None
        keep_orig = not bool(re.search(r"(?:不保留原图|删除原图|替换原图)", cl_unquoted))
        return IntentOp(
            op="mirror_entities",
            raw_clause=cl,
            target_handles=cands,
            params={"axis": "horizontal" if is_h else "vertical", "axis_coord": cv, "unit": cu, "keep_original": keep_orig},
            scaled_params={"axis_coord": unit_ctx.scale_to_model(cv, cu)},
        )

    # 4. Delete
    if re.search(r"(?:删除|删掉|删去|去掉|移除|清除|\bdelete\b|\bremove\b)", cl_unquoted, re.IGNORECASE):
        return IntentOp(op="delete_entities", raw_clause=cl, target_handles=cands, params={"clause": cl})

    # 5. Move / Translate
    m_mv = re.search(
        rf"(?:往|向)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*"
        rf"(?:平移|移动|移|偏(?:移)?|\b(?:move|shift|translate|offset)\b)\s*"
        rf"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
        cl_unquoted,
        re.IGNORECASE,
    ) or re.search(
        rf"(?:平移|移动|偏移|\b(?:move|shift|translate|offset)\b)(?:[^,;\n]*?\s+)?(?:往|向|to(?:\s+the)?)?\s*"
        rf"(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:by\s+)?"
        rf"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?",
        cl_unquoted,
        re.IGNORECASE,
    )
    if m_mv:
        d_tok = m_mv.group("dir").lower()
        mag = float(m_mv.group("val"))
        ut = m_mv.group("unit")
        dx_r = -mag if d_tok in {"左", "left"} else (mag if d_tok in {"右", "right"} else 0.0)
        dy_r = mag if d_tok in {"上", "up"} else (-mag if d_tok in {"下", "down"} else 0.0)
        return IntentOp(
            op="move_entities",
            raw_clause=cl,
            target_handles=cands,
            params={"dx": dx_r, "dy": dy_r, "dx_unit": ut, "dy_unit": ut},
            scaled_params={
                "dx": unit_ctx.scale_to_model(dx_r, ut),
                "dy": unit_ctx.scale_to_model(dy_r, ut),
            },
        )

    # 6. Linear span
    if re.search(r"(?:线长|长度|边长|总长|总宽|总高|底板长|底板宽|宽度|高度|跨度|\blength\b|\bwidth\b|\bheight\b|\bspan\b)", cl_unquoted, re.IGNORECASE):
        m_ln = re.search(
            rf"(?:改成|改为|改到|设为|调整为|变成|=|:|：|\bto\b)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
            cl_unquoted,
            re.IGNORECASE,
        )
        if m_ln:
            lv = float(m_ln.group("val"))
            lu = m_ln.group("unit")
            ax = "vertical" if re.search(r"高|竖|\bheight\b", cl_unquoted, re.IGNORECASE) else (
                "horizontal" if re.search(r"宽|\bwidth\b", cl_unquoted, re.IGNORECASE) else "auto"
            )
            return IntentOp(
                op="resize_linear",
                raw_clause=cl,
                target_handles=cands,
                params={"new_length": lv, "new_length_unit": lu, "axis": ax},
                scaled_params={"new_length": unit_ctx.scale_to_model(lv, lu), "axis": ax},
            )

    # 7. Explicit text/material update (must precede bare-handle numeric fallback so `40Cr` / `Q235B` is never hijacked as hole diameter!)
    has_explicit_text_prop = bool(
        re.search(r"(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|热处理|表面处理|\bmaterial\b|\btext\b|\btitle\b)", cl, re.IGNORECASE)
    )
    has_explicit_circle_prop = bool(
        re.search(r"(?:孔|圆|直径|孔径|半径|[⌀∅ØøΦφ]|\bhole\b|\bdiameter\b|\bradius\b|\bcircle\b)", cl_unquoted, re.IGNORECASE)
    )
    if has_explicit_text_prop and not has_explicit_circle_prop:
        m_txt_explicit = (
            re.search(
                r"(?:把|将)\s*(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|热处理|表面处理)\s*(?:改成|改为|替换成|换成|设为|更新为|调整为|变成)\s*[:：]?\s*(?P<new>.+)$",
                cl,
            )
            or re.search(
                r"(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|热处理|表面处理)\s*(?:改成|改为|替换成|换成|设为|更新为|调整为|变成|为)\s*[:：]?\s*(?P<new>.+)$",
                cl,
            )
            or re.search(
                r"(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|热处理|表面处理)\s*[:：]\s*(?P<new>.+)$",
                cl,
            )
        )
        if m_txt_explicit:
            return IntentOp(
                op="update_text",
                raw_clause=cl,
                target_handles=cands,
                params={"new_text": m_txt_explicit.group("new").strip()},
            )

    # 8. Hole / Circle resize (absolute or delta)
    m_delta = re.search(
        rf"(?:扩大|加大|增加|扩孔|\benlarge(?:\s+by)?\b)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
        cl_unquoted,
        re.IGNORECASE,
    )
    if m_delta and not re.search(r"(?:移|平移|\bmove\b|\bshift\b)", cl_unquoted, re.IGNORECASE):
        dv = float(m_delta.group("val"))
        du = m_delta.group("unit")
        return IntentOp(
            op="resize_hole",
            raw_clause=cl,
            target_handles=cands,
            params={"delta_diameter": dv, "delta_unit": du},
            scaled_params={"delta_diameter": unit_ctx.scale_to_model(dv, du)},
        )

    m_cir = re.search(
        rf"(?:改成|改为|改到|扩到|扩至|扩孔至|设为|调整为|变成|->|→|=>|⇒|\bto\b)\s*"
        rf"(?P<rad>[Rr]|半径|\bradius\b)?\s*[⌀∅ØøΦφ]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
        cl_unquoted,
        re.IGNORECASE,
    ) or re.search(
        rf"[⌀∅ØøΦφ]\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
        cl_unquoted,
        re.IGNORECASE,
    )
    if m_cir and (has_explicit_circle_prop or (cands and not has_explicit_text_prop)):
        raw_v = float(m_cir.group("val"))
        if m_cir.groupdict().get("rad"):
            raw_v *= 2.0
        cu = m_cir.group("unit")
        return IntentOp(
            op="resize_hole",
            raw_clause=cl,
            target_handles=cands,
            params={"new_diameter": raw_v, "new_diameter_unit": cu},
            scaled_params={"new_diameter": unit_ctx.scale_to_model(raw_v, cu)},
        )

    # 9. General Text update
    m_txt = (
        re.search(r"(?:把|将)\s*.+?\s*(?:改成|改为|替换成|换成|设为|更新为)\s*[:：]?\s*(?P<new>.+)$", cl)
        or re.search(r"(?:材料|材质|文字|文本|标题|图名|粗糙度)\s*(?:改成|改为|替换成|换成|设为|更新为|为)?\s*[:：]?\s*(?P<new>.+)$", cl)
    )
    if m_txt:
        return IntentOp(
            op="update_text",
            raw_clause=cl,
            target_handles=cands,
            params={"new_text": m_txt.group("new").strip()},
        )

    return None


class IntentCompiler:
    """Unified compiler producing `RevisionIntentAST` across NL, Redline PDF, and Feature IR."""

    def __init__(
        self,
        doc: Any | None = None,
        *,
        doc_units: int | None = None,
        dimlfac: float | None = None,
    ) -> None:
        self.unit_context = UnitContext.from_doc(doc, doc_units=doc_units, dimlfac=dimlfac)

    def compile_text(
        self,
        raw_text: str,
        *,
        source_modality: Literal["nl", "redline_pdf"] = "nl",
        candidate_handles: Sequence[str] | None = None,
        allow_question_pin: bool = False,
    ) -> RevisionIntentAST:
        affirmative, rejected = gate_prompt_modality(raw_text, allow_question_pin=allow_question_pin)
        cands = [str(h).upper() for h in (candidate_handles or ()) if h]
        ops: list[IntentOp] = []
        if affirmative:
            for cl in _split_top_level_clauses(affirmative):
                inferred = _infer_nl_clause_intent_op(cl, self.unit_context, cands)
                if inferred is not None:
                    ops.append(inferred)
        derived = derive_post_checks_from_ast(ops, self.unit_context)
        return RevisionIntentAST(
            source_modality=source_modality,
            raw_input=raw_text or "",
            affirmative_text=affirmative,
            unit_context=self.unit_context,
            operations=ops,
            rejected_clauses=rejected,
            derived_post_checks=derived,
        )

    def compile_ir(
        self,
        ir_obj: Any,
        *,
        candidate_handles: Sequence[str] | None = None,
    ) -> RevisionIntentAST:
        raw_ops = getattr(ir_obj, "operations", None)
        if raw_ops is None and isinstance(ir_obj, dict):
            raw_ops = ir_obj.get("operations", [])
        cands = [str(h).upper() for h in (candidate_handles or ()) if h]
        ops: list[IntentOp] = []
        for step in raw_ops or ():
            d = step.model_dump(mode="json") if hasattr(step, "model_dump") else dict(step)
            op_name = str(d.get("op") or "unknown")
            hs = [str(h).upper() for h in (d.get("handles") or d.get("target_handles") or cands) if h]
            params = {k: v for k, v in d.items() if k != "op"}
            scaled: dict[str, Any] = {}
            unit_default = d.get("unit")
            if op_name == "add_circle_hole":
                scaled["diameter"] = self.unit_context.scale_to_model(
                    float(d["diameter"]), d.get("diameter_unit") or unit_default
                )
                if d.get("center") is not None:
                    cu = d.get("center_unit") or unit_default
                    ou = d.get("offset_unit") or unit_default
                    ox, oy = d.get("offset") or (0.0, 0.0)
                    scaled["center"] = [
                        self.unit_context.scale_to_model(float(d["center"][0]), cu)
                        + self.unit_context.scale_to_model(float(ox), ou),
                        self.unit_context.scale_to_model(float(d["center"][1]), cu)
                        + self.unit_context.scale_to_model(float(oy), ou),
                    ]
            elif op_name == "add_bolt_circle":
                scaled["hole_diameter"] = self.unit_context.scale_to_model(
                    float(d["hole_diameter"]), d.get("hole_unit") or unit_default
                )
                scaled["bolt_circle_diameter"] = self.unit_context.scale_to_model(
                    float(d["bolt_circle_diameter"]), d.get("pcd_unit") or unit_default
                )
                if d.get("center") is not None:
                    cu = d.get("center_unit") or unit_default
                    scaled["center"] = [
                        self.unit_context.scale_to_model(float(d["center"][0]), cu),
                        self.unit_context.scale_to_model(float(d["center"][1]), cu),
                    ]
            elif op_name == "fillet_corner":
                scaled["radius"] = self.unit_context.scale_to_model(float(d["radius"]), unit_default)
            elif op_name == "chamfer_corner":
                u1 = d.get("distance1_unit") or unit_default
                u2 = d.get("distance2_unit") or (u1 if d.get("distance2") is None else unit_default)
                scaled["distance1"] = self.unit_context.scale_to_model(float(d["distance1"]), u1)
                if d.get("distance2") is not None:
                    scaled["distance2"] = self.unit_context.scale_to_model(float(d["distance2"]), u2)
            elif op_name == "mirror_entities":
                scaled["axis_coord"] = self.unit_context.scale_to_model(_num_or_zero(d.get("axis_coord")), unit_default)
            elif op_name == "move_entities":
                scaled["dx"] = self.unit_context.scale_to_model(_num_or_zero(d.get("dx")), d.get("dx_unit") or unit_default)
                scaled["dy"] = self.unit_context.scale_to_model(_num_or_zero(d.get("dy")), d.get("dy_unit") or unit_default)
            elif op_name == "resize_hole":
                if d.get("new_diameter") is not None:
                    scaled["new_diameter"] = self.unit_context.scale_to_model(
                        float(d["new_diameter"]), d.get("new_diameter_unit") or unit_default
                    )
            elif op_name == "resize_linear":
                if d.get("new_length") is not None:
                    scaled["new_length"] = self.unit_context.scale_to_model(
                        float(d["new_length"]), d.get("new_length_unit") or unit_default
                    )
            elif op_name == "modify_where":
                if d.get("set_diameter") is not None:
                    scaled["set_diameter"] = self.unit_context.scale_to_model(float(d["set_diameter"]), unit_default)
                scaled["translate_dx"] = self.unit_context.scale_to_model(_num_or_zero(d.get("translate_dx")), unit_default)
                scaled["translate_dy"] = self.unit_context.scale_to_model(_num_or_zero(d.get("translate_dy")), unit_default)

            ops.append(IntentOp(op=op_name, target_handles=hs, params=params, scaled_params=scaled))

        derived = derive_post_checks_from_ast(ops, self.unit_context)
        return RevisionIntentAST(
            source_modality="feature_ir",
            raw_input=str(getattr(ir_obj, "rationale_zh", "") or ""),
            affirmative_text="feature_ir",
            unit_context=self.unit_context,
            operations=ops,
            rejected_clauses=[],
            derived_post_checks=derived,
        )


def compile_nl_intent(
    prompt_text: str,
    *,
    doc: Any | None = None,
    doc_units: int | None = None,
    dimlfac: float | None = None,
    candidate_handles: Sequence[str] | None = None,
    allow_question_pin: bool = False,
) -> RevisionIntentAST:
    return IntentCompiler(doc, doc_units=doc_units, dimlfac=dimlfac).compile_text(
        prompt_text,
        source_modality="nl",
        candidate_handles=candidate_handles,
        allow_question_pin=allow_question_pin,
    )


def compile_redline_intent(
    markup_text: str,
    *,
    doc: Any | None = None,
    doc_units: int | None = None,
    dimlfac: float | None = None,
    candidate_handles: Sequence[str] | None = None,
) -> RevisionIntentAST:
    return IntentCompiler(doc, doc_units=doc_units, dimlfac=dimlfac).compile_text(
        markup_text,
        source_modality="redline_pdf",
        candidate_handles=candidate_handles,
        allow_question_pin=False,
    )


def compile_feature_ir_intent(
    ir_obj: Any,
    *,
    doc: Any | None = None,
    doc_units: int | None = None,
    dimlfac: float | None = None,
    candidate_handles: Sequence[str] | None = None,
) -> RevisionIntentAST:
    return IntentCompiler(doc, doc_units=doc_units, dimlfac=dimlfac).compile_ir(
        ir_obj,
        candidate_handles=candidate_handles,
    )


def compile_revision_intent(
    payload: str | Any,
    *,
    source_modality: SourceModality = "nl",
    doc: Any | None = None,
    doc_units: int | None = None,
    dimlfac: float | None = None,
    candidate_handles: Sequence[str] | None = None,
) -> RevisionIntentAST:
    compiler = IntentCompiler(doc, doc_units=doc_units, dimlfac=dimlfac)
    if source_modality == "feature_ir" or not isinstance(payload, str):
        return compiler.compile_ir(payload, candidate_handles=candidate_handles)
    return compiler.compile_text(
        payload,
        source_modality=source_modality,
        candidate_handles=candidate_handles,
    )
