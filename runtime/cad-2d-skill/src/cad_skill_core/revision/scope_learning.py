"""Selection Scope Proposal, User Scope-Correction Telemetry, and Undo-Aware Preference Learning.

Implements the closed-loop learning workflow for CAD local revisions:
1. `detect_hole_groups_and_propose_scope`:
   Identifies peer mounting holes on the same bolt circle (`PCD`) vs. same-diameter distractor holes
   at other radii/purposes, and combines explicit prompt scope cues ('这个孔' vs '同组安装孔') with
   confirmed project preferences (`hole_revision_scope`: `'picked_only'` | `'same_bolt_circle'`).
2. `record_selection_feedback`:
   Persists the full scope-review tuple — `original_prompt`, `picked_handles`, `proposed_handles`,
   `confirmed_handles`, `added_handles`, `removed_handles`, `manual_adjustment_count`, and `undone` —
   into `.cad-memory/selection-feedback.jsonl`.
   - One-off manual deselections stay `single_drawing` decisions (never polluting project memory or
     carrying over one-off hole diameters like `Ø18`).
   - Explicit project-habit statements ('以后我点一个孔就只改一个') promote `hole_revision_scope` cleanly.
3. `mark_selection_feedback_undone`:
   Marks a revision's selection feedback record as `undone=True` when the user reverts/undoes it,
   and rolls back any preference observation tied solely to that undone action.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
from math import hypot, isclose
from pathlib import Path
import re
import uuid
from typing import Any, Literal

import ezdxf

from .common import sha256_file

_DOC_UNIT_MM: dict[int, float] = {
    1: 25.4,
    2: 304.8,
    4: 1.0,
    5: 10.0,
    6: 1000.0,
}

_EXPLICIT_SINGLE_SCOPE_RE = re.compile(
    r"(?:这个孔|这一个孔|此孔|该孔|当前孔|所点的?孔|选中的?这一个|单孔|只改这一个|仅改这一个|只改此孔|"
    r"\bthis\s+(?:one\s+)?hole\b|\bsingle\s+hole\b|\bonly\s+this\s+hole\b)",
    re.IGNORECASE,
)

_EXPLICIT_GROUP_SCOPE_RE = re.compile(
    r"(?:(?:这|全部|所有)\s*(?:\d+|两|二|三|四|五|六|七|八|十|十二)\s*个(?:安装孔|螺栓孔|孔)?|"
    r"(?:全部|所有|整组|同组|一圈|整圈)\s*(?:安装孔|螺栓孔|孔)|"
    r"(?:安装孔|螺栓孔|这些孔|同组孔)[^\n，,。；;]{0,8}(?:都|全部|统一|一起)|"
    r"这次[^\n，,。；;]{0,6}(?:整组|同组|全部|都)改|"
    r"\ball\s+(?:mounting\s+|bolt\s+)?holes\b|\bwhole\s+group\b|\bsame\s+group\b)",
    re.IGNORECASE,
)

_GROUP_NOUN_RE = re.compile(r"(?:安装孔|螺栓孔|法兰孔|孔组|\bmounting\s+holes?\b|\bbolt\s+holes?\b)", re.IGNORECASE)

_TARGET_DIAM_RE = re.compile(
    r"(?:改到|改为|改成|扩到|扩大到|缩到|设为|调整为|变成)\s*[⌀∅ØøΦφ]?\s*(?P<d1>\d+(?:\.\d+)?)"
    r"|[⌀∅ØøΦφ]\s*(?P<d2>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def default_selection_feedback_path(workspace_root: Path | str) -> Path:
    return Path(workspace_root).expanduser().resolve() / ".cad-memory" / "selection-feedback.jsonl"


def extract_target_diameter_from_prompt(prompt_text: str) -> float | None:
    txt = (prompt_text or "").strip()
    if not txt:
        return None
    for m in _TARGET_DIAM_RE.finditer(txt):
        raw = m.group("d1") or m.group("d2")
        if raw:
            val = float(raw)
            if val > 0:
                return val
    return None


def _estimate_concentric_center_mm(
    circles_mm: list[dict[str, Any]],
    center_layer_circles_mm: list[dict[str, Any]],
) -> tuple[float, float] | None:
    """Estimate primary flange/part center `(cx, cy)` in mm from concentric outer/bore or CENTER pitch circles."""
    if center_layer_circles_mm:
        largest_pc = max(center_layer_circles_mm, key=lambda c: c["diameter_mm"])
        return largest_pc["cx_mm"], largest_pc["cy_mm"]
    if not circles_mm:
        return None
    sorted_by_d = sorted(circles_mm, key=lambda c: c["diameter_mm"], reverse=True)
    largest = sorted_by_d[0]
    # Check if top circles are concentric (typical flange OD + ID)
    concentric = [
        c
        for c in sorted_by_d[:4]
        if hypot(c["cx_mm"] - largest["cx_mm"], c["cy_mm"] - largest["cy_mm"]) <= 1.0
    ]
    if concentric:
        return largest["cx_mm"], largest["cy_mm"]
    avg_x = sum(c["cx_mm"] for c in circles_mm) / len(circles_mm)
    avg_y = sum(c["cy_mm"] for c in circles_mm) / len(circles_mm)
    return avg_x, avg_y


def detect_hole_groups_and_propose_scope(
    dxf_source: Path | str | ezdxf.document.Drawing,
    *,
    picked_handles: Sequence[str],
    prompt_text: str = "",
    preference_memory_path: Path | str | None = None,
) -> dict[str, Any]:
    """Identify same-PCD peer mounting holes vs distractor holes and propose initial selection handles."""
    doc = ezdxf.readfile(Path(dxf_source)) if isinstance(dxf_source, (str, Path)) else dxf_source
    units_code = int(getattr(doc, "units", 4) or 4)
    scale_mm = _DOC_UNIT_MM.get(units_code, 1.0)
    msp = doc.modelspace()

    solid_circles: list[dict[str, Any]] = []
    center_circles: list[dict[str, Any]] = []
    for ent in msp:
        if not ent.is_alive or ent.dxftype() != "CIRCLE":
            continue
        lyr = str(ent.dxf.get("layer", "")).upper()
        item = {
            "handle": str(ent.dxf.handle).upper(),
            "layer": lyr,
            "cx_mm": float(ent.dxf.center.x) * scale_mm,
            "cy_mm": float(ent.dxf.center.y) * scale_mm,
            "radius_mm": float(ent.dxf.radius) * scale_mm,
            "diameter_mm": round(2.0 * float(ent.dxf.radius) * scale_mm, 4),
        }
        if lyr == "CENTER" or "CENTER" in lyr:
            center_circles.append(item)
        elif lyr not in {"FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"}:
            solid_circles.append(item)

    by_h = {c["handle"]: c for c in solid_circles}
    picked_norm = [str(h).strip().upper() for h in picked_handles if str(h).strip().upper() in by_h]
    part_ctr = _estimate_concentric_center_mm(solid_circles, center_circles)
    max_outer_d = max((c["diameter_mm"] for c in solid_circles), default=0.0)

    # Candidate non-rim/non-central-bore holes
    candidate_holes: list[dict[str, Any]] = []
    for c in solid_circles:
        if part_ctr is not None:
            r_polar = hypot(c["cx_mm"] - part_ctr[0], c["cy_mm"] - part_ctr[1])
        else:
            r_polar = 0.0
        is_concentric_rim_or_bore = (
            part_ctr is not None
            and r_polar <= 1.0
            and c["diameter_mm"] >= max_outer_d * 0.22
            and len(solid_circles) > 2
        )
        if is_concentric_rim_or_bore:
            continue
        candidate_holes.append({**c, "pcd_radius_mm": round(r_polar, 4)})

    cand_by_h = {c["handle"]: c for c in candidate_holes}
    picked_holes = [h for h in picked_norm if h in cand_by_h] or picked_norm

    peer_bolt_handles: list[str] = []
    distractor_hole_handles: list[str] = []
    if picked_holes and part_ctr is not None:
        anchor = cand_by_h.get(picked_holes[0]) or by_h[picked_holes[0]]
        anchor_r = hypot(anchor["cx_mm"] - part_ctr[0], anchor["cy_mm"] - part_ctr[1])
        r_tol = max(0.65, anchor_r * 0.025)
        if anchor_r > 1.5:
            same_ring = [
                c["handle"]
                for c in candidate_holes
                if abs(c["pcd_radius_mm"] - anchor_r) <= r_tol
                and (
                    c["layer"] == anchor["layer"]
                    or anchor["layer"] in {"OUTLINE", "0", "FLANGE_BOLTS"}
                )
            ]
            has_matching_pitch_circle = any(
                hypot(pc["cx_mm"] - part_ctr[0], pc["cy_mm"] - part_ctr[1]) <= 1.0
                and abs(pc["radius_mm"] - anchor_r) <= r_tol
                for pc in center_circles
            )
            if len(same_ring) >= 3 or has_matching_pitch_circle or anchor["layer"] == "FLANGE_BOLTS":
                peer_bolt_handles = same_ring
            else:
                peer_bolt_handles = list(picked_holes)
        else:
            peer_bolt_handles = list(picked_holes)

        peer_set = set(peer_bolt_handles)
        distractor_hole_handles = [c["handle"] for c in candidate_holes if c["handle"] not in peer_set]
    else:
        peer_bolt_handles = list(picked_holes)

    # Read confirmed `hole_revision_scope` from `.cad-memory/project-preferences.json` if available
    learned_scope: str | None = None
    if preference_memory_path is not None:
        from cad_skill_core.standards.preference_memory import load_preference_store

        mem_p = Path(preference_memory_path).expanduser().resolve()
        if mem_p.is_file():
            store = load_preference_store(mem_p)
            for entry in store.entries:
                if (
                    entry.key == "hole_revision_scope"
                    and entry.status == "confirmed"
                    and entry.part_family in {"flange", "*"}
                ):
                    learned_scope = str(entry.value)
                    if entry.part_family == "flange":
                        break

    # Strip meta-teaching clauses ("以后我点一个孔就只改一个") before inspecting current-turn scope intent!
    clauses = [c.strip() for c in re.split(r"[，,。；;\n]+", prompt_text or "") if c.strip()]
    action_clauses = [
        c
        for c in clauses
        if not re.search(r"(?:以后|今后|默认|记住|本项目).*?(?:点一个|只改一个|整组)", c)
    ]
    turn_text = "，".join(action_clauses) if action_clauses else (prompt_text or "")

    scope_intent: Literal["explicit_single", "explicit_group", "ambiguous"]
    if _EXPLICIT_SINGLE_SCOPE_RE.search(turn_text):
        scope_intent = "explicit_single"
        proposed = list(picked_holes)
        scope_source = "prompt_explicit_single"
    elif _EXPLICIT_GROUP_SCOPE_RE.search(turn_text):
        scope_intent = "explicit_group"
        proposed = list(peer_bolt_handles) if peer_bolt_handles else list(picked_holes)
        scope_source = "prompt_explicit_group"
    else:
        scope_intent = "ambiguous"
        if len(picked_holes) > 1:
            proposed = list(picked_holes)
            scope_source = "multi_picked_explicit"
        elif learned_scope == "picked_only":
            proposed = list(picked_holes)
            scope_source = "project_preference:picked_only"
        elif learned_scope == "same_bolt_circle" and len(peer_bolt_handles) > 1:
            proposed = list(peer_bolt_handles)
            scope_source = "project_preference:same_bolt_circle"
        elif _GROUP_NOUN_RE.search(turn_text) and len(peer_bolt_handles) > 1:
            proposed = list(peer_bolt_handles)
            scope_source = "default_bolt_group"
        else:
            proposed = list(picked_holes)
            scope_source = "default_picked_only"

    return {
        "picked_handles": picked_holes,
        "peer_bolt_handles": peer_bolt_handles,
        "distractor_hole_handles": distractor_hole_handles,
        "proposed_handles": proposed,
        "scope_intent": scope_intent,
        "scope_source": scope_source,
        "learned_hole_revision_scope": learned_scope,
        "target_diameter_mm": extract_target_diameter_from_prompt(prompt_text),
        "holes_detail": candidate_holes,
    }


def read_selection_feedback_ledger(ledger_path: Path | str) -> list[dict[str, Any]]:
    p = Path(ledger_path).expanduser().resolve()
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            rows.append(json.loads(s))
    return rows


def _write_selection_feedback_ledger(ledger_path: Path | str, rows: list[dict[str, Any]]) -> Path:
    p = Path(ledger_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(p)
    return p


def record_selection_feedback(
    ledger_path: Path | str,
    *,
    original_prompt: str,
    dxf_path: Path | str,
    baseline_sha256: str,
    part_family: str = "flange",
    picked_handles: Sequence[str] | None = None,
    proposed_handles: Sequence[str] | None = None,
    confirmed_handles: Sequence[str] | None = None,
    preference_memory_path: Path | str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Record original utterance + proposed scope + user-confirmed scope, and persist only explicit project habits."""
    from cad_skill_core.standards.preference_memory import (
        classify_feedback_scope,
        teach_preferences_with_scope_report,
    )

    picked = [str(h).strip().upper() for h in (picked_handles or []) if str(h).strip()]
    confirmed = [str(h).strip().upper() for h in (confirmed_handles or []) if str(h).strip()]
    proposed = (
        [str(h).strip().upper() for h in proposed_handles if str(h).strip()]
        if proposed_handles is not None
        else (picked or confirmed)
    )

    prop_set = set(proposed)
    conf_set = set(confirmed)
    added = sorted(conf_set - prop_set)
    removed = sorted(prop_set - conf_set)
    adjustments = len(added) + len(removed)
    first_try_exact = prop_set == conf_set and len(conf_set) > 0

    scope_cls = classify_feedback_scope(original_prompt)
    recorded_pref_ids: list[str] = []
    persisted_project_habit = False

    # Only persist to `.cad-memory/project-preferences.json` when user explicitly states a project convention!
    # One-off deselections (e.g. unchecking 3 of 4 holes) stay `single_drawing` decisions and NEVER store diameters.
    if preference_memory_path is not None and scope_cls["scope"] == "project":
        teach_rep = teach_preferences_with_scope_report(
            preference_memory_path,
            original_prompt,
            part_family=part_family or "flange",
            source_drawing=Path(dxf_path).name,
        )
        persisted_project_habit = bool(teach_rep["persisted_to_project_memory"])
        recorded_pref_ids = [e.pref_id for e in teach_rep["entries"]]

    decision_scope: Literal["single_drawing", "project"] = (
        "project" if persisted_project_habit else "single_drawing"
    )
    feedback_id = f"sfb-{datetime.now(timezone.utc).strftime('%y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    entry: dict[str, Any] = {
        "schema": "cad-selection-feedback/v1",
        "feedback_id": feedback_id,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_id": task_id,
        "dxf_path": str(Path(dxf_path).expanduser().resolve()),
        "baseline_sha256": baseline_sha256,
        "part_family": part_family,
        "original_prompt": original_prompt,
        "picked_handles": picked,
        "proposed_handles": proposed,
        "confirmed_handles": confirmed,
        "added_handles": added,
        "removed_handles": removed,
        "manual_adjustment_count": adjustments,
        "first_try_exact": first_try_exact,
        "decision_scope": decision_scope,
        "persisted_project_habit": persisted_project_habit,
        "recorded_pref_ids": recorded_pref_ids,
        "undone": False,
        "undone_at": None,
    }
    rows = read_selection_feedback_ledger(ledger_path)
    rows.append(entry)
    _write_selection_feedback_ledger(ledger_path, rows)
    return entry


def mark_selection_feedback_undone(
    ledger_path: Path | str,
    *,
    feedback_id: str | None = None,
    task_id: str | None = None,
    preference_memory_path: Path | str | None = None,
) -> dict[str, Any]:
    """Mark a selection feedback record as `undone=True` and downgrade any preference taught in that undone turn."""
    rows = read_selection_feedback_ledger(ledger_path)
    if not rows:
        raise KeyError("selection feedback ledger is empty")

    target: dict[str, Any] | None = None
    for row in reversed(rows):
        if feedback_id and row.get("feedback_id") == feedback_id:
            target = row
            break
        if task_id and row.get("task_id") == task_id:
            target = row
            break
    if target is None and feedback_id is None and task_id is None:
        target = rows[-1]
    if target is None:
        raise KeyError(f"selection feedback entry not found (feedback_id={feedback_id!r}, task_id={task_id!r})")

    target["undone"] = True
    target["undone_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_selection_feedback_ledger(ledger_path, rows)

    downgraded_prefs: list[str] = []
    if preference_memory_path is not None and target.get("recorded_pref_ids"):
        from cad_skill_core.standards.preference_memory import set_preference_status

        mem_p = Path(preference_memory_path).expanduser().resolve()
        if mem_p.is_file():
            for pid in target["recorded_pref_ids"]:
                try:
                    set_preference_status(mem_p, pid, "candidate")
                    downgraded_prefs.append(pid)
                except KeyError:
                    pass

    return {
        "status": "marked_undone",
        "feedback_id": target["feedback_id"],
        "task_id": target.get("task_id"),
        "undone": True,
        "downgraded_pref_ids": downgraded_prefs,
        "entry": target,
    }
