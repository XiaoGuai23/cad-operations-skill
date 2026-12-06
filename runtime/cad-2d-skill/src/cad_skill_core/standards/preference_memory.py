"""Project-Level Drafting Preference Memory (`cad-preference-memory/v1`).

Learns, stores, promotes (`candidate` -> `confirmed`), and safely applies recurring
drafting habits within a project without ever overwriting current part dimensions:
- `hole_callout_style`: `"count_x_dia_separate_pcd"` ("6×⌀10" + separate PCD "⌀80")
                        | `"combined_with_pcd"` ("6×⌀10 均布于⌀80" merged callout)
                        | `"single_hole_only"` ("⌀10")
- `leader_side`: `"right"` | `"left"` (preferred side for datum/leader callouts)
- `default_general_roughness`: e.g. `"Ra 3.2"`, `"Ra 6.3"` (when prompt omits general Ra)
- `preferred_views`: e.g. `["front", "left"]` | `["front", "top", "left"]`
- `default_technical_notes`: list of project-standard technical note strings

Every entry carries full provenance (`evidence` listing which sample DXF / revision /
user instruction taught the habit) and records transparent attribution in `DrawingSpec`.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

import ezdxf
from ezdxf import bbox
from pydantic import BaseModel, ConfigDict, Field

from cad_skill_core.revision.common import _stable_lock_key, get_path_rlock
from cad_skill_core.schema.models import Dimension, DrawingSpec, Provenance, SourcedText, SurfaceFinish

PreferenceKey = Literal[
    "hole_callout_style",
    "hole_revision_scope",
    "leader_side",
    "default_general_roughness",
    "preferred_views",
    "default_technical_notes",
    "linear_dimension_decimals",
    "civil_text_font",
    "civil_layer_colors",
    "civil_dim_stack_step_mm",
    "civil_schedule_dock",
    "wwtp_water_level_decimals",
]

PreferenceStatus = Literal["candidate", "confirmed", "rejected"]


class PreferenceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_drawing: str
    source_sha256: str | None = None
    note: str = ""
    recorded_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


class PreferenceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pref_id: str
    part_family: str = "*"
    key: PreferenceKey
    value: Any
    status: PreferenceStatus = "candidate"
    occurrences: int = 1
    evidence: list[PreferenceEvidence] = Field(default_factory=list)


class ProjectPreferenceStore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["cad-preference-memory/v1"] = "cad-preference-memory/v1"
    entries: list[PreferenceEntry] = Field(default_factory=list)


def default_preference_memory_path(workspace_root: Path | str) -> Path:
    return Path(workspace_root).expanduser().resolve() / ".cad-memory" / "project-preferences.json"


_PREF_LOCK_TLS = threading.local()


@contextmanager
def _preference_store_lock(memory_path: Path | str, *, create_parent: bool = False) -> Iterator[Path]:
    """Acquire both a reentrant cross-thread RLock and an OS advisory file lock for `memory_path`."""
    lock_key = _stable_lock_key(memory_path)
    with get_path_rlock(memory_path):
        p = Path(os.path.abspath(os.path.expanduser(str(memory_path))))
        if create_parent:
            p.parent.mkdir(parents=True, exist_ok=True)
        held: dict[str, tuple[Any, int]] = getattr(_PREF_LOCK_TLS, "held", None) or {}
        _PREF_LOCK_TLS.held = held
        if lock_key in held:
            fh_existing, depth = held[lock_key]
            held[lock_key] = (fh_existing, depth + 1)
            try:
                yield p
            finally:
                fh_cur, cur_depth = held[lock_key]
                if cur_depth <= 1:
                    held.pop(lock_key, None)
                else:
                    held[lock_key] = (fh_cur, cur_depth - 1)
            return

        lock_dir = Path(tempfile.gettempdir()) / "cad_skill_locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_digest = hashlib.sha256(lock_key.encode("utf-8")).hexdigest()[:24]
        lock_file = lock_dir / f"pref-{lock_digest}.lock"
        fh = lock_file.open("a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        held[lock_key] = (fh, 1)
        try:
            yield p
        finally:
            held.pop(lock_key, None)
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def _atomic_write_preference_json(dest: Path, content: str) -> Path:
    """Atomically write preference store JSON via unique same-dir NamedTemporaryFile + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=dest.parent,
        prefix=f".{dest.stem}-",
        suffix=".tmp",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)
        tf.write(content)
        tf.flush()
        try:
            os.fsync(tf.fileno())
        except OSError:
            pass
    try:
        for attempt in range(10):
            try:
                os.replace(tmp_path, dest)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.008 * (attempt + 1))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


def load_preference_store(memory_path: Path | str) -> ProjectPreferenceStore:
    with _preference_store_lock(memory_path, create_parent=False) as p:
        if not p.is_file():
            return ProjectPreferenceStore()
        data = json.loads(p.read_text(encoding="utf-8"))
        return ProjectPreferenceStore.model_validate(data)


def save_preference_store(store: ProjectPreferenceStore, memory_path: Path | str) -> Path:
    with _preference_store_lock(memory_path, create_parent=True) as p:
        _atomic_write_preference_json(
            p,
            json.dumps(store.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
        return p


def _make_pref_id(part_family: str, key: str, value_slug: str | None = None) -> str:
    fam_slug = "all" if part_family in {"*", "auto", ""} else re.sub(r"[^a-z0-9_-]", "-", part_family.lower())
    base = f"pref-{fam_slug}-{key}"
    return f"{base}-{value_slug}" if value_slug else base


def _slugify_pref_value(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (list, dict)) else str(value)
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if ascii_slug and len(ascii_slug) <= 24:
        return ascii_slug
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{ascii_slug[:14]}-{digest}".strip("-")


def record_preference_observation(
    memory_path: Path | str,
    *,
    part_family: str = "*",
    key: PreferenceKey,
    value: Any,
    source_drawing: str = "manual",
    source_sha256: str | None = None,
    note: str = "",
    confirm: bool = False,
    reject: bool = False,
    auto_confirm_threshold: int | None = None,
) -> PreferenceEntry:
    """Record or update a drafting preference observation without clobbering confirmed conflicting entries."""
    norm_fam = "*" if part_family in {"*", "auto", ""} else part_family.strip().lower()
    with _preference_store_lock(memory_path) as mem_p:
        store = load_preference_store(mem_p)

        ev = PreferenceEvidence(
            source_drawing=str(source_drawing),
            source_sha256=source_sha256,
            note=note,
        )

        siblings = [e for e in store.entries if e.part_family == norm_fam and e.key == key]
        same_val_entry = next((e for e in siblings if e.value == value), None)
        conflicting_siblings = [e for e in siblings if e.value != value]
        has_confirmed_conflict = any(s.status == "confirmed" for s in conflicting_siblings)

        if reject:
            if same_val_entry is not None:
                same_val_entry.status = "rejected"
                same_val_entry.evidence.append(ev)
                entry = same_val_entry
            else:
                pid = (
                    _make_pref_id(norm_fam, key)
                    if not siblings
                    else _make_pref_id(norm_fam, key, _slugify_pref_value(value))
                )
                entry = PreferenceEntry(
                    pref_id=pid,
                    part_family=norm_fam,
                    key=key,
                    value=value,
                    status="rejected",
                    occurrences=1,
                    evidence=[ev],
                )
                store.entries.append(entry)
            save_preference_store(store, mem_p)
            return entry

        if same_val_entry is not None:
            already_same_hash = bool(
                ev.source_sha256 is not None
                and any(item.source_sha256 == ev.source_sha256 for item in same_val_entry.evidence)
            )
            already_same_name_no_hash = bool(
                ev.source_sha256 is None
                and any(
                    item.source_drawing == ev.source_drawing
                    and item.source_sha256 is None
                    and (
                        ev.source_drawing != "user-instruction"
                        or not ev.note
                        or not item.note
                        or item.note == ev.note
                    )
                    for item in same_val_entry.evidence
                )
            )
            already_same_src = already_same_hash or already_same_name_no_hash
            if not already_same_src:
                same_val_entry.occurrences += 1
                same_val_entry.evidence.append(ev)
            elif confirm and same_val_entry.status != "confirmed":
                same_val_entry.evidence.append(ev)

            if confirm:
                same_val_entry.status = "confirmed"
                for sib in conflicting_siblings:
                    if sib.status == "confirmed":
                        sib.status = "candidate"
            elif (
                auto_confirm_threshold is not None
                and same_val_entry.occurrences >= auto_confirm_threshold
                and same_val_entry.status == "candidate"
                and not has_confirmed_conflict
            ):
                same_val_entry.status = "confirmed"
            entry = same_val_entry
        else:
            # Keep existing conflicting entries intact; allocate a disambiguated pref_id when siblings exist
            base_pid = _make_pref_id(norm_fam, key)
            if not any(e.pref_id == base_pid for e in store.entries):
                pid = base_pid
            else:
                val_slug = _slugify_pref_value(value)
                pid = _make_pref_id(norm_fam, key, val_slug)
                suffix_idx = 2
                while any(e.pref_id == pid for e in store.entries):
                    pid = _make_pref_id(norm_fam, key, f"{val_slug}-{suffix_idx}")
                    suffix_idx += 1

            if confirm:
                status: PreferenceStatus = "confirmed"
                for sib in conflicting_siblings:
                    if sib.status == "confirmed":
                        sib.status = "candidate"
            elif auto_confirm_threshold is not None and 1 >= auto_confirm_threshold and not has_confirmed_conflict:
                status = "confirmed"
            else:
                status = "candidate"

            entry = PreferenceEntry(
                pref_id=pid,
                part_family=norm_fam,
                key=key,
                value=value,
                status=status,
                occurrences=1,
                evidence=[ev],
            )
            store.entries.append(entry)

        save_preference_store(store, mem_p)
        return entry


def set_preference_status(
    memory_path: Path | str,
    pref_id: str,
    status: PreferenceStatus,
) -> PreferenceEntry:
    with _preference_store_lock(memory_path) as mem_p:
        store = load_preference_store(mem_p)
        target = next((e for e in store.entries if e.pref_id == pref_id), None)
        if target is None:
            raise KeyError(f"preference id not found: {pref_id}")
        target.status = status
        if status == "confirmed":
            for other in store.entries:
                if (
                    other.pref_id != target.pref_id
                    and other.part_family == target.part_family
                    and other.key == target.key
                    and other.status == "confirmed"
                ):
                    other.status = "candidate"
        save_preference_store(store, mem_p)
        return target


_CLAUSE_NEGATION_RE = re.compile(
    r"(?:不要|别|禁止|严禁|切勿|不得|不可|不能|避免|取消|停用|禁用|不用|不采用|不按|不设|莫|勿|"
    r"\bdo\s+not\b|\bdon'?t\b|\bnever\b|\bavoid\b|\bforbid\b|\bno\s+longer\b|\bnot\b)",
    re.IGNORECASE,
)

FeedbackScope = Literal["single_drawing", "project", "candidate"]

_SINGLE_DRAWING_SCOPE_RE = re.compile(
    r"(?:这张|本图|当前图|当前这张|这次|本次|临时|仅这张|仅本图|仅本次|单图|单张|"
    r"\bthis\s+(?:drawing|sheet|part|task)\b|\bthis\s+time(?:\s+only)?\b|\btemporar(?:y|ily)\b|\bone-off\b)",
    re.IGNORECASE,
)

_PROJECT_SCOPE_RE = re.compile(
    r"(?:以后|今后|后续|沿用|记住|默认|统一|确认|均采用|本项目|这个项目|该项目的?|项目习惯|"
    r"\balways\b|\bremember\b|\bconfirm\b|\bfrom\s+now\s+on\b|\bproject\s+default\b)",
    re.IGNORECASE,
)

_SEPARATE_PCD_STYLE_RE = re.compile(
    r"(?:(?:数量\s*[×xX*]\s*孔径).*?(?:另标|单独标|分开标).*?节圆)"
    r"|(?:(?:分开|单独|另行|分别)标(?:注)?\s*节圆)"
    r"|(?:节圆\s*(?:分开|单独|另行|独立)标(?:注)?)"
    r"|(?:孔组[^\n，,。；;]{0,8}(?:分开|单独)标(?:注)?)"
    r"|(?:\bseparate\s+(?:pcd|bolt\s+circle)\b)",
    re.IGNORECASE,
)

_COMBINED_PCD_STYLE_RE = re.compile(
    r"(?:合并标注|合标|孔组[^\n，,。；;]{0,8}合并|合并[^\n，,。；;]{0,8}孔组"
    r"|(?:标注|写法|格式|尺寸)[^\n，,。；;]{0,8}均布于"
    r"|按\s*均布于[^\n，,。；;]{0,8}标(?:注)?"
    r"|同一条标注.*节圆|孔数和孔径合并"
    r"|\b(?:combined|merged)\s+(?:hole\s+)?callout\b|\bcombined\s+with\s+pcd\b)",
    re.IGNORECASE,
)

_LEADER_CONTEXT_RE = re.compile(r"引线|引出线|基准|标注引出|\bleader\b", re.IGNORECASE)
_RIGHT_SIDE_RE = re.compile(r"(?:右侧|右边侧?|右置|放右|改到右|移到右|\bright\b)", re.IGNORECASE)
_LEFT_SIDE_RE = re.compile(r"(?:左侧|左边侧?|左置|放左|改到左|移到左|\bleft\b)", re.IGNORECASE)

_SINGLE_HOLE_HABIT_RE = re.compile(
    r"(?:点(?:选)?一个(?:安装|螺栓)?孔?[^\n，,。；;]{0,10}只改(?:这)?一个"
    r"|点一个只改一个"
    r"|默认只改(?:所点的?|单个|当前|选中)孔"
    r"|(?:安装孔|螺栓孔|选孔)[^\n，,。；;]{0,8}不(?:自动)?连带(?:其他|其余|同组)?"
    r"|\bclick\s+one\s+edit\s+one\b|\bpicked\s+hole\s+only\b)",
    re.IGNORECASE,
)
_GROUP_HOLE_HABIT_RE = re.compile(
    r"(?:点(?:选)?一个(?:安装|螺栓)?孔[^\n，,。；;]{0,10}(?:整组|同组|全部|一起)改"
    r"|默认(?:整组|同组)(?:安装孔|螺栓孔)?(?:一起|同时|连带)?改"
    r"|\bwhole\s+bolt\s+circle\s+by\s+default\b)",
    re.IGNORECASE,
)
_WWTP_WL_DECIMALS_RE = re.compile(
    r"(?:水位|标高)(?:标注|数值|数字)?[^\n，,。；;]{0,12}保留\s*(?P<dec>[123一二两三])\s*位小数"
    r"|\bwater\s*level[^\n,.;]{0,20}(?P<dec_en>[123])\s*decimal",
    re.IGNORECASE,
)
_CN_DEC_MAP = {"0": 0, "零": 0, "1": 1, "一": 1, "2": 2, "二": 2, "两": 2, "3": 3, "三": 3, "4": 4, "四": 4}

_LINEAR_DIM_DECIMALS_RE = re.compile(
    r"(?:线性尺寸|尺寸(?:标注)?|标注)(?:精度|数值|小数位(?:数)?)?[^\n，,。；;]{0,14}(?:保留|取|设为|统一为?)\s*(?P<dec>[01234零一二两三四])\s*位小数"
    r"|(?:线性尺寸|尺寸(?:标注)?|标注)\s*(?:小数位(?:数)?)\s*(?:[:：=为]?\s*)(?P<dec_places>[01234零一二两三四])\s*位?"
    r"|\b(?:linear\s+)?dimension(?:\s+precision)?[^\n,.;]{0,20}(?P<dec_en>[01234])\s*decimal",
    re.IGNORECASE,
)
_LINEAR_DIM_STEP_RE = re.compile(
    r"(?:线性尺寸|尺寸(?:标注)?|标注)\s*精度\s*(?:[:：=为保留取]|\s)\s*(?P<step>1(?:\.0+)?|0\.1|0\.01|0\.001|0\.0001)(?!\d)\s*(?:mm|毫米)?"
    r"|\b(?:linear\s+)?dimension\s+precision\s*(?:[:=is]|\s)\s*(?P<step_en>1(?:\.0+)?|0\.1|0\.01|0\.001|0\.0001)(?!\d)",
    re.IGNORECASE,
)


def _extract_linear_dim_decimals(clause: str) -> int | None:
    """Extract linear dimension decimal precision (`0..4`) from explicit precision/decimal statements."""
    if re.search(r"水位|标高|\bwater\s*level\b", clause, re.IGNORECASE):
        return None
    m_dec = _LINEAR_DIM_DECIMALS_RE.search(clause)
    if m_dec:
        tok = m_dec.group("dec") or m_dec.group("dec_places") or m_dec.group("dec_en")
        if tok in _CN_DEC_MAP:
            return _CN_DEC_MAP[tok]
    m_step = _LINEAR_DIM_STEP_RE.search(clause)
    if m_step:
        raw_step = (m_step.group("step") or m_step.group("step_en") or "").strip()
        if raw_step.startswith("1"):
            return 0
        if "." in raw_step:
            frac = raw_step.split(".", 1)[1].rstrip("0")
            return min(4, max(0, len(frac)))
    return None


def classify_feedback_scope(text: str) -> dict[str, Any]:
    """Classify whether a natural-language drafting instruction applies to one drawing or the project."""
    raw = (text or "").strip()
    if not raw:
        return {"scope": "candidate", "is_ephemeral": False, "project_markers": [], "single_markers": []}
    proj_hits = list(dict.fromkeys(m.group(0) for m in _PROJECT_SCOPE_RE.finditer(raw)))
    single_hits = list(dict.fromkeys(m.group(0) for m in _SINGLE_DRAWING_SCOPE_RE.finditer(raw)))
    if single_hits and not proj_hits:
        scope: FeedbackScope = "single_drawing"
    elif proj_hits:
        scope = "project"
    else:
        scope = "candidate"
    return {
        "scope": scope,
        "is_ephemeral": scope == "single_drawing",
        "project_markers": proj_hits,
        "single_markers": single_hits,
    }


def parse_task_preference_overrides(text: str) -> dict[str, dict[str, Any]]:
    """Extract explicit per-task style directives from a drawing brief (`hole_callout_style`, `leader_side`, `default_general_roughness`).

    Pure geometric descriptions (e.g. '8×Φ14 均布在 Φ130 节圆上') do NOT trigger callout-style overrides,
    while explicit callout or placement instructions (e.g. '这张合并标注', '孔组分开标节圆', '这张法兰引线放左边') do.
    """
    raw = (text or "").strip()
    if not raw:
        return {}
    topic_has_leader = bool(_LEADER_CONTEXT_RE.search(raw))
    clauses = [c.strip() for c in re.split(r"[，,。；;\n]+", raw) if c.strip()]
    overrides: dict[str, dict[str, Any]] = {}

    for clause in clauses:
        directive_head = re.split(r"[:：]", clause, maxsplit=1)[0]
        if _CLAUSE_NEGATION_RE.search(directive_head):
            continue
        cl_scope = classify_feedback_scope(clause)["scope"]

        if _SEPARATE_PCD_STYLE_RE.search(clause):
            overrides["hole_callout_style"] = {
                "value": "count_x_dia_separate_pcd",
                "scope": cl_scope,
                "clause": clause[:120],
            }
        elif _COMBINED_PCD_STYLE_RE.search(clause):
            overrides["hole_callout_style"] = {
                "value": "combined_with_pcd",
                "scope": cl_scope,
                "clause": clause[:120],
            }

        has_leader_ctx = bool(_LEADER_CONTEXT_RE.search(clause)) or (
            topic_has_leader and bool(_SINGLE_DRAWING_SCOPE_RE.search(clause) or _PROJECT_SCOPE_RE.search(clause))
        )
        if has_leader_ctx and _RIGHT_SIDE_RE.search(clause):
            overrides["leader_side"] = {
                "value": "right",
                "scope": cl_scope,
                "clause": clause[:120],
            }
        elif has_leader_ctx and _LEFT_SIDE_RE.search(clause):
            overrides["leader_side"] = {
                "value": "left",
                "scope": cl_scope,
                "clause": clause[:120],
            }

        m_ra = re.search(
            r"(?:其余(?:表面)?|未注(?:表面)?粗糙度|默认粗糙度|\b(?:rest|general)\b)[^0-9]{0,16}Ra\s*(\d+(?:\.\d+)?)",
            clause,
            re.IGNORECASE,
        )
        if m_ra:
            overrides["default_general_roughness"] = {
                "value": f"Ra {m_ra.group(1)}",
                "scope": cl_scope,
                "clause": clause[:120],
            }

        m_wl_dec = _WWTP_WL_DECIMALS_RE.search(clause)
        if m_wl_dec:
            raw_d = m_wl_dec.group("dec") or m_wl_dec.group("dec_en")
            overrides["wwtp_water_level_decimals"] = {
                "value": _CN_DEC_MAP[raw_d],
                "scope": cl_scope,
                "clause": clause[:120],
            }

        lin_dec = _extract_linear_dim_decimals(clause)
        if lin_dec is not None:
            overrides["linear_dimension_decimals"] = {
                "value": lin_dec,
                "scope": cl_scope,
                "clause": clause[:120],
            }

        if _SINGLE_HOLE_HABIT_RE.search(clause):
            overrides["hole_revision_scope"] = {
                "value": "picked_only",
                "scope": cl_scope,
                "clause": clause[:120],
            }
        elif _GROUP_HOLE_HABIT_RE.search(clause):
            overrides["hole_revision_scope"] = {
                "value": "same_bolt_circle",
                "scope": cl_scope,
                "clause": clause[:120],
            }

    return overrides


def _infer_part_family_from_text(txt: str, part_family: str = "auto") -> str:
    if part_family not in {"auto", ""}:
        return part_family
    if re.search(r"污水厂|污水处理|水力高程|二沉池|生化池|沉砂池|wwtp", txt, re.IGNORECASE):
        return "environmental_wwtp"
    if re.search(r"法兰|flange", txt, re.IGNORECASE):
        return "flange"
    if re.search(r"齿轮|gear", txt, re.IGNORECASE):
        return "spur-gear"
    if re.search(r"端盖|透盖|bearing\s*cap", txt, re.IGNORECASE):
        return "bearing-cap"
    if re.search(r"阶梯轴|轴|shaft", txt, re.IGNORECASE):
        return "stepped-shaft"
    if re.search(r"桥梁|T梁|盖梁|桥墩|桥台|横断面|bridge|girder", txt, re.IGNORECASE):
        return "civil_bridge"
    if re.search(r"支座|支架|bracket", txt, re.IGNORECASE):
        return "ribbed-bracket"
    if re.search(r"安装孔|螺栓孔|点一个孔|点选单孔|点一个只改一个", txt, re.IGNORECASE):
        return "flange"
    return "*"


def teach_preferences_with_scope_report(
    memory_path: Path | str,
    instruction_text: str,
    *,
    part_family: str = "auto",
    source_drawing: str = "user-instruction",
    force_confirm: bool | None = None,
) -> dict[str, Any]:
    """Parse feedback with scope awareness: single-drawing edits stay ephemeral while project habits persist."""
    txt = (instruction_text or "").strip()
    overall_scope = classify_feedback_scope(txt)
    if not txt:
        return {
            "scope": overall_scope["scope"],
            "persisted_to_project_memory": False,
            "entries": [],
            "ephemeral_overrides": [],
        }

    inferred_fam = _infer_part_family_from_text(txt, part_family)
    sentence_has_project_scope = bool(_PROJECT_SCOPE_RE.search(txt))
    sentence_is_single_only = bool(_SINGLE_DRAWING_SCOPE_RE.search(txt)) and not sentence_has_project_scope
    topic_has_leader = bool(_LEADER_CONTEXT_RE.search(txt))
    topic_has_ra = bool(re.search(r"其余|默认粗糙度|未注粗糙度|roughness", txt, re.IGNORECASE))

    clauses = [c.strip() for c in re.split(r"[，,。；;\n]+", txt) if c.strip()]
    recorded: list[PreferenceEntry] = []
    ephemeral: list[dict[str, Any]] = []

    def _emit_or_skip(
        *,
        clause: str,
        key: PreferenceKey,
        value: Any,
        is_negated: bool,
        clause_is_ephemeral: bool,
        clause_confirm: bool,
    ) -> None:
        if clause_is_ephemeral and force_confirm is not True:
            ephemeral.append(
                {
                    "part_family": inferred_fam,
                    "key": key,
                    "value": value,
                    "scope": "single_drawing",
                    "negated": is_negated,
                    "note": clause[:120],
                }
            )
            return
        recorded.append(
            record_preference_observation(
                memory_path,
                part_family=inferred_fam,
                key=key,
                value=value,
                source_drawing=source_drawing,
                note=clause[:120],
                confirm=clause_confirm,
                reject=is_negated,
            )
        )

    for clause in clauses:
        directive_head = re.split(r"[:：]", clause, maxsplit=1)[0]
        is_negated = bool(_CLAUSE_NEGATION_RE.search(directive_head))
        clause_has_project = bool(_PROJECT_SCOPE_RE.search(clause))
        clause_has_single = bool(_SINGLE_DRAWING_SCOPE_RE.search(clause))
        clause_is_ephemeral = (clause_has_single and not clause_has_project) or (
            sentence_is_single_only and not clause_has_project
        )
        clause_confirm = (
            False
            if is_negated
            else (
                force_confirm
                if force_confirm is not None
                else (clause_has_project or (sentence_has_project_scope and not clause_has_single))
            )
        )

        # 1. Hole callout style
        if _SEPARATE_PCD_STYLE_RE.search(clause):
            _emit_or_skip(
                clause=clause,
                key="hole_callout_style",
                value="count_x_dia_separate_pcd",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )
        elif _COMBINED_PCD_STYLE_RE.search(clause) or re.search(r"均布于", clause):
            _emit_or_skip(
                clause=clause,
                key="hole_callout_style",
                value="combined_with_pcd",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 2. Leader / datum side preference
        has_leader_ctx = bool(_LEADER_CONTEXT_RE.search(clause)) or topic_has_leader
        if has_leader_ctx and _RIGHT_SIDE_RE.search(clause):
            _emit_or_skip(
                clause=clause,
                key="leader_side",
                value="right",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )
        elif has_leader_ctx and _LEFT_SIDE_RE.search(clause):
            _emit_or_skip(
                clause=clause,
                key="leader_side",
                value="left",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 3. General surface roughness habit
        m_ra = re.search(
            r"(?:其余(?:表面)?|默认(?:粗糙度)?|未注粗糙度)[^0-9]{0,16}Ra\s*(\d+(?:\.\d+)?)",
            clause,
            re.IGNORECASE,
        )
        if not m_ra and topic_has_ra:
            m_ra = re.search(r"Ra\s*(\d+(?:\.\d+)?)", clause, re.IGNORECASE)
        if m_ra:
            _emit_or_skip(
                clause=clause,
                key="default_general_roughness",
                value=f"Ra {m_ra.group(1)}",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 3b. Civil/Bridge font, dim-stack step & schedule dock habits
        m_font = re.search(r"字体[^a-zA-Z0-9]{0,8}([a-zA-Z0-9_-]+\.(?:ttf|shx|otf))", clause, re.IGNORECASE)
        if m_font:
            _emit_or_skip(
                clause=clause,
                key="civil_text_font",
                value=m_font.group(1),
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )
        m_step = re.search(r"(?:尺寸链(?:层距|间距)|标注层距)[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(?:mm)?", clause, re.IGNORECASE)
        if m_step:
            _emit_or_skip(
                clause=clause,
                key="civil_dim_stack_step_mm",
                value=round(float(m_step.group(1)), 2),
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 3c. Hole revision selection scope habit (never records specific hole diameters like Ø18!)
        if _SINGLE_HOLE_HABIT_RE.search(clause):
            _emit_or_skip(
                clause=clause,
                key="hole_revision_scope",
                value="picked_only",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )
        elif _GROUP_HOLE_HABIT_RE.search(clause):
            _emit_or_skip(
                clause=clause,
                key="hole_revision_scope",
                value="same_bolt_circle",
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 3d. Environmental WWTP water-level decimal formatting habit (never records basin water levels!)
        m_wl_dec = _WWTP_WL_DECIMALS_RE.search(clause)
        if m_wl_dec:
            raw_d = m_wl_dec.group("dec") or m_wl_dec.group("dec_en")
            _emit_or_skip(
                clause=clause,
                key="wwtp_water_level_decimals",
                value=_CN_DEC_MAP[raw_d],
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 3e. Linear dimension decimal precision habit (e.g. '本项目所有法兰线性尺寸精度保留1位小数' / '尺寸精度 0.01')
        lin_dec = _extract_linear_dim_decimals(clause)
        if lin_dec is not None:
            _emit_or_skip(
                clause=clause,
                key="linear_dimension_decimals",
                value=lin_dec,
                is_negated=is_negated,
                clause_is_ephemeral=clause_is_ephemeral,
                clause_confirm=clause_confirm,
            )

        # 4. Default technical note (handled after clause loop to preserve commas inside note text)

    for m_note in re.finditer(r"([^。；;\n]*?(?:默认技术要求|固定技术要求|统一加注)\s*[:：]?\s*)([^。；;\n]+)", txt):
        note_prefix = m_note.group(1)
        note_body = m_note.group(2).strip()
        local_head = re.split(r"[，,]", note_prefix)[-1]
        note_neg = bool(_CLAUSE_NEGATION_RE.search(local_head))
        note_single = bool(_SINGLE_DRAWING_SCOPE_RE.search(local_head)) and not bool(_PROJECT_SCOPE_RE.search(local_head))
        if note_single and force_confirm is not True:
            ephemeral.append(
                {
                    "part_family": inferred_fam,
                    "key": "default_technical_notes",
                    "value": [note_body],
                    "scope": "single_drawing",
                    "negated": note_neg,
                    "note": m_note.group(0)[:120],
                }
            )
            continue
        note_conf = False if note_neg else (force_confirm if force_confirm is not None else True)
        recorded.append(
            record_preference_observation(
                memory_path,
                part_family=inferred_fam,
                key="default_technical_notes",
                value=[note_body],
                source_drawing=source_drawing,
                note=m_note.group(0)[:120],
                confirm=note_conf,
                reject=note_neg,
            )
        )

    eff_scope: FeedbackScope = (
        "single_drawing"
        if (ephemeral and not recorded)
        else ("project" if any(e.status == "confirmed" for e in recorded) else overall_scope["scope"])
    )
    return {
        "scope": eff_scope,
        "persisted_to_project_memory": bool(recorded),
        "entries": recorded,
        "ephemeral_overrides": ephemeral,
    }


def teach_preferences_from_text(
    memory_path: Path | str,
    instruction_text: str,
    *,
    part_family: str = "auto",
    source_drawing: str = "user-instruction",
    force_confirm: bool | None = None,
) -> list[PreferenceEntry]:
    """Parse natural-language drafting preference statements (respecting scope & negation) and persist project habits."""
    report = teach_preferences_with_scope_report(
        memory_path,
        instruction_text,
        part_family=part_family,
        source_drawing=source_drawing,
        force_confirm=force_confirm,
    )
    return list(report["entries"])


def resolve_wwtp_preferences(
    spec: dict[str, Any] | Any,
    memory_path: Path | str | None = None,
    instruction_text: str = "",
) -> dict[str, Any]:
    """Resolve WWTP water-level decimal formatting (`1..3` or `None`) without altering basin water levels."""
    if spec and spec.get("water_level_decimals") is not None:
        return {
            "water_level_decimals": int(spec["water_level_decimals"]),
            "source": "explicit_spec",
            "applied_pref_id": None,
        }

    merged_note = "；".join(
        str(x).strip()
        for x in (instruction_text, (spec or {}).get("preference_note", ""), (spec or {}).get("notes_text", ""))
        if str(x).strip()
    )
    if merged_note:
        task_ov = parse_task_preference_overrides(merged_note)
        if "wwtp_water_level_decimals" in task_ov:
            ov = task_ov["wwtp_water_level_decimals"]
            return {
                "water_level_decimals": int(ov["value"]),
                "source": f"task_override:{ov['scope']}",
                "applied_pref_id": None,
            }

    if memory_path is not None:
        mem_p = Path(memory_path).expanduser().resolve()
        if mem_p.is_file():
            store = load_preference_store(mem_p)
            for fam in ("environmental_wwtp", "*"):
                for entry in store.entries:
                    if (
                        entry.part_family == fam
                        and entry.key == "wwtp_water_level_decimals"
                        and entry.status == "confirmed"
                    ):
                        return {
                            "water_level_decimals": int(entry.value),
                            "source": "project_preference",
                            "applied_pref_id": entry.pref_id,
                        }

    return {
        "water_level_decimals": None,
        "source": "default_compact",
        "applied_pref_id": None,
    }


def extract_habits_from_sample_dxf(
    dxf_path: Path | str,
    *,
    part_family: str = "auto",
) -> dict[str, Any]:
    """Inspect a sample DXF read-only and extract drafting habit signals (callouts, leader side, Ra, notes)."""
    p = Path(dxf_path).expanduser().resolve(strict=True)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    doc = ezdxf.readfile(p)
    msp = doc.modelspace()

    outline_ents = [
        e for e in msp
        if e.is_alive and str(e.dxf.get("layer", "")).upper() in {"OUTLINE", "STRUCT", "VISIBLE", "0"}
        and e.dxftype() in {"LINE", "CIRCLE", "ARC", "LWPOLYLINE"}
    ]
    cluster_cxs = _outline_view_x_centers(outline_ents)

    texts: list[tuple[str, float, float]] = []
    dim_texts: list[str] = []
    leader_votes: list[tuple[float, float]] = []  # (feature_or_text_x, reference_cx)

    for ent in msp:
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt == "TEXT":
            ins = ent.get_placement()[1] or ent.dxf.insert
            texts.append((str(ent.dxf.get("text", "")).strip(), float(ins.x), float(ins.y)))
        elif dt == "MTEXT":
            ins = ent.dxf.insert
            texts.append((ent.plain_text().strip(), float(ins.x), float(ins.y)))
        elif dt == "DIMENSION":
            raw_t = str(ent.dxf.get("text", "")).strip()
            if raw_t:
                dim_texts.append(raw_t)
            if ent.dxf.hasattr("text_midpoint"):
                tm = ent.dxf.text_midpoint
                dtype = int(ent.dxf.get("dimtype", 0)) & 7
                if dtype in {3, 4}:  # radial/diameter leader
                    anchor_x = float(tm.x)
                    if ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4") and dtype == 3:
                        anchor_x = 0.5 * (float(ent.dxf.defpoint.x) + float(ent.dxf.defpoint4.x))
                    elif ent.dxf.hasattr("defpoint") and dtype == 4:
                        anchor_x = float(ent.dxf.defpoint.x)
                    ref_cx = _nearest_cluster_cx(anchor_x, cluster_cxs)
                    if ref_cx is not None and abs(float(tm.x) - ref_cx) > 1.5:
                        leader_votes.append((float(tm.x), ref_cx))
        elif dt == "LEADER":
            verts = list(ent.vertices)
            if verts:
                start_x = float(verts[0][0])
                end_x = float(verts[-1][0])
                ref_cx = _nearest_cluster_cx(start_x, cluster_cxs)
                if ref_cx is not None:
                    leader_votes.append((end_x, ref_cx))

    all_callouts = [*dim_texts, *(t[0] for t in texts)]
    habits: dict[str, Any] = {}

    # Detect hole callout habit
    if any(re.search(r"\d+\s*[×xX*-]\s*[⌀∅ØøΦφ]?\s*\d+.*(?:均布|PCD|BCD|节圆)", s, re.IGNORECASE) for s in all_callouts):
        habits["hole_callout_style"] = "combined_with_pcd"
    elif any(re.search(r"\d+\s*[×xX*-]\s*[⌀∅ØøΦφ]\s*\d+", s) for s in all_callouts):
        habits["hole_callout_style"] = "count_x_dia_separate_pcd"

    # Detect leader / datum side relative to each view's outline centroid
    if leader_votes:
        right_votes = sum(1 for lx, rcx in leader_votes if lx >= rcx)
        left_votes = len(leader_votes) - right_votes
        if right_votes > left_votes:
            habits["leader_side"] = "right"
        elif left_votes > right_votes:
            habits["leader_side"] = "left"

    # Detect general surface roughness ("其余" + nearby "Ra X.X")
    joined_txt = " | ".join(t[0] for t in texts if t[0])
    m_gen_ra = re.search(r"其余[^|]{0,16}?Ra\s*(\d+(?:\.\d+)?)", joined_txt, re.IGNORECASE)
    if not m_gen_ra and any(t[0] in {"其余", "REST"} for t in texts):
        # In our GB/T sheet layout, "其余" and "Ra X.X" are two adjacent TEXT entities at top-right
        rest_pts = [(x, y) for s, x, y in texts if s in {"其余", "REST"}]
        if rest_pts:
            rx0, ry0 = rest_pts[0]
            near_ra = [
                s for s, x, y in texts
                if re.match(r"^Ra\s*\d", s, re.IGNORECASE) and abs(x - rx0) < 35.0 and abs(y - ry0) < 20.0
            ]
            if near_ra:
                habits["default_general_roughness"] = near_ra[0]
    elif m_gen_ra:
        habits["default_general_roughness"] = f"Ra {m_gen_ra.group(1)}"

    inferred_fam = part_family
    layer_names_up = {str(lyr.dxf.name).upper() for lyr in doc.layers}
    is_civil_sample = (
        inferred_fam == "civil_bridge"
        or bool(layer_names_up & {"REBAR", "TENDON", "TERRAIN"})
        or ("CIVIL_TEXT" in doc.styles)
        or any(any(k in s for k in ("T梁", "桥面", "横断面", "桥墩", "盖梁")) for s, _, _ in texts)
    )
    if inferred_fam in {"auto", ""}:
        if is_civil_sample:
            inferred_fam = "civil_bridge"
        elif any("法兰" in s or "flange" in s.lower() for s, _, _ in texts):
            inferred_fam = "flange"
        elif any("齿轮" in s or "gear" in s.lower() for s, _, _ in texts):
            inferred_fam = "spur-gear"
        elif any("透盖" in s or "端盖" in s for s, _, _ in texts):
            inferred_fam = "bearing-cap"
        else:
            inferred_fam = "*"

    if is_civil_sample:
        if "CIVIL_TEXT" in doc.styles:
            f_name = str(doc.styles.get("CIVIL_TEXT").dxf.get("font", "")).strip()
            if f_name:
                habits["civil_text_font"] = f_name
        palette: dict[str, int] = {}
        for lname in ("OUTLINE", "DIM", "REBAR", "TENDON"):
            if lname in doc.layers:
                palette[lname] = int(doc.layers.get(lname).dxf.get("color", 7))
        if palette:
            habits["civil_layer_colors"] = palette
        # Measure stacked horizontal DIMENSION chain vertical spacing if >=2 rows exist
        horiz_dim_ys = sorted(
            {
                round(float(e.dxf.defpoint.y), 1)
                for e in msp
                if e.is_alive and e.dxftype() == "DIMENSION" and abs(float(e.dxf.get("angle", 0.0))) < 1.0
            }
        )
        diffs = [round(horiz_dim_ys[i + 1] - horiz_dim_ys[i], 2) for i in range(len(horiz_dim_ys) - 1) if 5.0 <= (horiz_dim_ys[i + 1] - horiz_dim_ys[i]) <= 18.0]
        if diffs:
            habits["civil_dim_stack_step_mm"] = diffs[0]

    return {
        "source_drawing": p.name,
        "source_sha256": digest,
        "part_family": inferred_fam,
        "habits": habits,
    }


def learn_preferences_from_sample_dxf(
    dxf_path: Path | str,
    memory_path: Path | str,
    *,
    part_family: str = "auto",
    confirm: bool = False,
    auto_confirm_threshold: int | None = 2,
) -> list[PreferenceEntry]:
    """Extract drafting habits from `dxf_path` and record them into `memory_path`.

    When `auto_confirm_threshold=2` (default), observing the exact same habit across 2+ distinct
    sample drawings in the same project automatically promotes it from `candidate` to `confirmed`
    (or keeps it `candidate` on the 1st sample until a 2nd sample or user confirmation).
    """
    extracted = extract_habits_from_sample_dxf(dxf_path, part_family=part_family)
    entries: list[PreferenceEntry] = []
    for k, v in extracted["habits"].items():
        entries.append(
            record_preference_observation(
                memory_path,
                part_family=extracted["part_family"],
                key=k,  # type: ignore[arg-type]
                value=v,
                source_drawing=extracted["source_drawing"],
                source_sha256=extracted["source_sha256"],
                note=f"learned from sample DXF {extracted['source_drawing']}",
                confirm=confirm,
                auto_confirm_threshold=auto_confirm_threshold,
            )
        )
    return entries


def _outline_view_x_centers(outline_ents: list[Any], merge_gap_mm: float = 12.0) -> list[float]:
    """Cluster OUTLINE entities along X into orthographic view columns and return their X midpoints."""
    spans: list[tuple[float, float]] = []
    for ent in outline_ents:
        try:
            eb = bbox.extents([ent])
        except Exception:
            continue
        if eb.has_data:
            spans.append((float(eb.extmin.x), float(eb.extmax.x)))
    if not spans:
        return []
    spans.sort(key=lambda item: item[0])
    merged: list[list[float]] = [[spans[0][0], spans[0][1]]]
    for x0, x1 in spans[1:]:
        if x0 <= merged[-1][1] + merge_gap_mm:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    return [0.5 * (m[0] + m[1]) for m in merged]


def _nearest_cluster_cx(x_val: float, cluster_cxs: list[float]) -> float | None:
    if not cluster_cxs:
        return None
    return min(cluster_cxs, key=lambda c: abs(x_val - c))


def _apply_hole_callout_style_to_spec(updated: DrawingSpec, style_val: str, primary_src_id: str) -> bool:
    """Format hole-group callout on `updated` without ever altering hole_count, hole_diameter, or PCD values."""
    hc = int(updated.geometry.parameters.get("hole_count", 0) or 0)
    bcd = updated.geometry.parameters.get("bolt_circle_diameter")
    hole_dims = [
        d for d in updated.dimensions
        if d.param_key == "hole_diameter" or (d.prefix and "×" in d.prefix)
    ]
    if not hole_dims or hc < 2:
        return False
    hd_dim = hole_dims[0]
    if style_val == "combined_with_pcd" and bcd:
        hd_dim.prefix = f"{hc}×⌀"
        hd_dim.suffix = f" 均布于⌀{float(bcd):g}"
        updated.dimensions = [
            d for d in updated.dimensions
            if not (d.param_key == "bolt_circle_diameter" and d is not hd_dim)
        ]
        return True
    if style_val == "count_x_dia_separate_pcd":
        hd_dim.prefix = f"{hc}×⌀"
        hd_dim.suffix = None
        if bcd and not any(d.param_key == "bolt_circle_diameter" for d in updated.dimensions):
            r_bcd = float(bcd) / 2.0
            pitch_idx: int | None = None
            pitch_view = "front" if "front" in updated.requirements.views else (hd_dim.owner_view or "front")
            for v_name, indices in updated.geometry.view_entity_indices.items():
                for idx in indices:
                    ent = updated.geometry.entities[idx]
                    if ent.layer == "CENTER" and getattr(ent, "kind", "") == "line":
                        sx, ex = float(ent.start[0]), float(ent.end[0])
                        if abs(abs(ex - sx) - 2.0 * r_bcd) < 1e-3:
                            pitch_idx = idx
                            pitch_view = v_name
                            break
                if pitch_idx is not None:
                    break
            if pitch_idx is None:
                for v_name, indices in updated.geometry.view_entity_indices.items():
                    for idx in indices:
                        ent = updated.geometry.entities[idx]
                        if ent.layer == "CENTER" and getattr(ent, "kind", "") in {"circle", "circular"}:
                            if abs(float(ent.radius) - r_bcd) < 1e-3:
                                pitch_idx = idx
                                pitch_view = v_name
                                break
                    if pitch_idx is not None:
                        break
            updated.dimensions.insert(
                0,
                Dimension(
                    kind="diameter",
                    value=float(bcd),
                    source_id=hd_dim.source_id or primary_src_id,
                    owner_view=pitch_view,
                    target_entity_index=pitch_idx,
                    orientation="diameter" if (pitch_idx is not None and getattr(updated.geometry.entities[pitch_idx], "kind", "") in {"circle", "circular"}) else "horizontal",
                    prefix="⌀",
                    param_key="bolt_circle_diameter",
                ),
            )
        return True
    if style_val == "single_hole_only":
        hd_dim.prefix = "⌀"
        hd_dim.suffix = None
        return True
    return False


def _apply_leader_side_to_spec(updated: DrawingSpec, side_val: str) -> bool:
    """Steer datum symbols, shelf roughness, and bolt-hole radial callout target onto `side_val` ('left' | 'right')."""
    if side_val not in {"left", "right"}:
        return False
    updated.geometry.parameters["preferred_leader_side"] = side_val
    for dat in updated.datums:
        dat.placement = "right-center" if side_val == "right" else "left-center"
    for sf in updated.surface_finishes:
        if not sf.is_general and sf.placement in {"left-upper", "right-upper"}:
            sf.placement = "right-upper" if side_val == "right" else "left-upper"

    # Also point off-center bolt-hole callout to the leftmost / rightmost hole in that view
    for d in updated.dimensions:
        if d.param_key == "hole_diameter" and d.target_entity_index is not None and d.owner_view:
            target_ent = updated.geometry.entities[d.target_entity_index]
            target_r = getattr(target_ent, "radius", None)
            view_indices = updated.geometry.view_entity_indices.get(d.owner_view, [])
            if target_r is not None and view_indices:
                same_holes = [
                    (idx, updated.geometry.entities[idx])
                    for idx in view_indices
                    if updated.geometry.entities[idx].layer == "OUTLINE"
                    and getattr(updated.geometry.entities[idx], "radius", None) is not None
                    and abs(float(updated.geometry.entities[idx].radius) - float(target_r)) <= 1e-4
                ]
                if len(same_holes) >= 2:
                    chosen_idx = (
                        max(same_holes, key=lambda item: (round(float(item[1].center[0]), 4), -abs(float(item[1].center[1]))))[0]
                        if side_val == "right"
                        else min(same_holes, key=lambda item: (round(float(item[1].center[0]), 4), abs(float(item[1].center[1]))))[0]
                    )
                    d.target_entity_index = chosen_idx
    return True


def apply_project_preferences_to_spec(
    spec: DrawingSpec,
    memory_path: Path | str | None,
    *,
    family: str,
    explicit_flags: dict[str, bool] | None = None,
    task_overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[DrawingSpec, list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply `confirmed` project preferences and explicit per-task overrides, preserving all part dimensions!

    Explicit per-task requirements (`task_overrides`) take precedence over project memory without mutating
    `.cad-memory`, and every adopted or overridden preference is transparently attributed in `spec`.
    Returns `(updated_spec, applied_preferences, candidate_preferences)`.
    """
    store = ProjectPreferenceStore()
    if memory_path is not None:
        p = Path(memory_path).expanduser().resolve()
        if p.is_file():
            store = load_preference_store(p)

    flags = explicit_flags or {}
    ovr_map = task_overrides or {}
    norm_fam = family.strip().lower()

    # Family-specific entries take precedence over wildcard "*"
    matching = [e for e in store.entries if e.part_family in {norm_fam, "*"} and e.status != "rejected"]
    rejected_matching = [e for e in store.entries if e.part_family in {norm_fam, "*"} and e.status == "rejected"]
    matching.sort(key=lambda e: (0 if e.part_family == norm_fam else 1, e.pref_id))

    by_key_confirmed: dict[str, PreferenceEntry] = {}
    candidates_out: list[dict[str, Any]] = []
    for entry in matching:
        if entry.status == "confirmed" and entry.key not in by_key_confirmed:
            by_key_confirmed[entry.key] = entry
        elif entry.status == "candidate":
            candidates_out.append(
                {
                    "pref_id": entry.pref_id,
                    "part_family": entry.part_family,
                    "key": entry.key,
                    "value": entry.value,
                    "occurrences": entry.occurrences,
                    "sources": [ev.source_drawing for ev in entry.evidence],
                }
            )

    if not by_key_confirmed and not rejected_matching and not ovr_map:
        return spec, [], candidates_out

    updated = spec.model_copy(deep=True)
    applied_out: list[dict[str, Any]] = []
    overridden_out: list[dict[str, Any]] = []
    task_applied_out: list[dict[str, Any]] = []
    primary_src_id = updated.provenance[0].id if updated.provenance else "src-pref"

    has_exp_ra = bool(flags.get("explicit_general_ra", False) or "default_general_roughness" in ovr_map)

    # Enforce rejected prohibitions against auto-synthesized defaults when no positive override or task directive exists
    if "default_general_roughness" not in by_key_confirmed and not has_exp_ra:
        forbidden_ras = {str(e.value) for e in rejected_matching if e.key == "default_general_roughness"}
        if forbidden_ras:
            updated.surface_finishes = [
                sf for sf in updated.surface_finishes
                if not (sf.is_general and str(sf.value) in forbidden_ras)
            ]
    if "leader_side" not in by_key_confirmed and "leader_side" not in ovr_map:
        forbidden_sides = {str(e.value) for e in rejected_matching if e.key == "leader_side"}
        if "right" in forbidden_sides and "left" not in forbidden_sides:
            _apply_leader_side_to_spec(updated, "left")
        elif "left" in forbidden_sides and "right" not in forbidden_sides:
            _apply_leader_side_to_spec(updated, "right")

    # 1. Apply confirmed project preferences unless overridden by an explicit current-task directive
    for key, entry in by_key_confirmed.items():
        srcs_str = ", ".join(dict.fromkeys(ev.source_drawing for ev in entry.evidence)) or "project-memory"
        if key in ovr_map or (key == "default_general_roughness" and has_exp_ra):
            ovr_info = ovr_map.get(key)
            ovr_val = ovr_info["value"] if ovr_info else next((sf.value for sf in updated.surface_finishes if sf.is_general), "explicit")
            ovr_clause = ovr_info.get("clause", "") if ovr_info else "explicit brief Ra"
            overridden_record = {
                "pref_id": entry.pref_id,
                "key": entry.key,
                "project_value": entry.value,
                "task_value": ovr_val,
                "clause": ovr_clause,
                "referenced_drawings": list(dict.fromkeys(ev.source_drawing for ev in entry.evidence)),
            }
            overridden_out.append(overridden_record)
            ovr_msg = (
                f"current task requirement {key}={ovr_val!r} overrode project preference "
                f"{entry.pref_id}={entry.value!r} (project memory unchanged)"
            )
            if ovr_msg not in updated.validation.assumptions:
                updated.validation.assumptions.append(ovr_msg)
            continue

        applied_flag = False
        if key == "hole_callout_style":
            applied_flag = _apply_hole_callout_style_to_spec(updated, str(entry.value), primary_src_id)
        elif key == "leader_side" and entry.value in {"right", "left"}:
            applied_flag = _apply_leader_side_to_spec(updated, str(entry.value))
        elif key == "default_general_roughness" and not has_exp_ra:
            pref_source = f"preference:{entry.pref_id}"
            if not any(source.id == pref_source for source in updated.provenance):
                updated.provenance.append(Provenance(
                    id=pref_source, file=str(memory_path), locator=entry.pref_id, confidence=1.0
                ))
            general = next((sf for sf in updated.surface_finishes if sf.is_general), None)
            if general is None:
                updated.surface_finishes.insert(0, SurfaceFinish(
                    value=str(entry.value), source_id=pref_source, is_general=True, target_surface="其余表面"
                ))
            else:
                general.value = str(entry.value)
                general.source_id = pref_source
            applied_flag = True
        elif key == "default_technical_notes" and isinstance(entry.value, list):
            existing_txts = {n.text.strip() for n in updated.requirements.technical_notes}
            for note_s in entry.value:
                clean_n = str(note_s).strip()
                if clean_n and clean_n not in existing_txts:
                    updated.requirements.technical_notes.append(SourcedText(text=clean_n, source_id=primary_src_id))
                    existing_txts.add(clean_n)
                    applied_flag = True
        elif key == "linear_dimension_decimals" and isinstance(entry.value, int):
            updated.geometry.parameters["linear_dimension_decimals"] = int(entry.value)
            applied_flag = True

        if applied_flag:
            prov_msg = f"applied project preference {entry.pref_id}={entry.value!r} (referenced from: {srcs_str})"
            if prov_msg not in updated.validation.assumptions:
                updated.validation.assumptions.append(prov_msg)
            applied_out.append(
                {
                    "pref_id": entry.pref_id,
                    "key": entry.key,
                    "value": entry.value,
                    "referenced_drawings": list(dict.fromkeys(ev.source_drawing for ev in entry.evidence)),
                }
            )

    # 2. Apply explicit current-task style overrides (works both with and without prior project memory)
    for key, ovr_info in ovr_map.items():
        val = ovr_info["value"]
        did_apply = False
        if key == "hole_callout_style":
            did_apply = _apply_hole_callout_style_to_spec(updated, str(val), primary_src_id)
        elif key == "leader_side":
            did_apply = _apply_leader_side_to_spec(updated, str(val))
        elif key == "default_general_roughness":
            general_ovr = next((sf for sf in updated.surface_finishes if sf.is_general), None)
            if general_ovr is None:
                updated.surface_finishes.insert(
                    0,
                    SurfaceFinish(
                        value=str(val),
                        source_id=primary_src_id,
                        is_general=True,
                        target_surface="其余表面",
                    ),
                )
            else:
                general_ovr.value = str(val)
            did_apply = True
        elif key == "linear_dimension_decimals" and isinstance(val, int):
            updated.geometry.parameters["linear_dimension_decimals"] = int(val)
            did_apply = True
        if did_apply:
            task_applied_out.append(
                {
                    "key": key,
                    "value": val,
                    "scope": ovr_info.get("scope", "single_drawing"),
                    "clause": ovr_info.get("clause", ""),
                }
            )
            if key not in by_key_confirmed:
                task_msg = f"applied current task requirement {key}={val!r}"
                if task_msg not in updated.validation.assumptions:
                    updated.validation.assumptions.append(task_msg)

    if applied_out or overridden_out or task_applied_out:
        updated.geometry.parameters["preference_resolution"] = {
            "applied_preferences": applied_out,
            "overridden_preferences": overridden_out,
            "explicit_task_requirements": task_applied_out,
        }

    return updated, applied_out, candidates_out


def resolve_civil_preferences(
    memory_path: Path | str | None,
    *,
    part_family: str = "civil_bridge",
) -> dict[str, Any]:
    """Return ONLY `confirmed` reusable civil drafting habits without ever altering project dimensions."""
    if memory_path is None:
        return {}
    p = Path(memory_path).expanduser().resolve()
    if not p.is_file():
        return {}
    store = load_preference_store(p)
    norm_fam = part_family.strip().lower() or "civil_bridge"
    matching = [e for e in store.entries if e.part_family in {norm_fam, "*"} and e.status == "confirmed"]
    matching.sort(key=lambda e: (0 if e.part_family == norm_fam else 1, e.pref_id))

    by_key: dict[str, PreferenceEntry] = {}
    for entry in matching:
        if entry.key not in by_key:
            by_key[entry.key] = entry

    out: dict[str, Any] = {}
    if "civil_text_font" in by_key:
        out["font"] = str(by_key["civil_text_font"].value)
    if "civil_layer_colors" in by_key and isinstance(by_key["civil_layer_colors"].value, dict):
        out["layer_colors"] = dict(by_key["civil_layer_colors"].value)
    if "civil_dim_stack_step_mm" in by_key:
        out["dim_stack_step_mm"] = float(by_key["civil_dim_stack_step_mm"].value)
    if "civil_schedule_dock" in by_key:
        out["schedule_dock"] = str(by_key["civil_schedule_dock"].value)
    return out
