"""Drawing process journal (``cad-process-journal/v1``).

A journal lists the ordered drafting stages of one DXF deliverable. Each stage keeps
its human title, the parameters it was derived from (``basis``), the DXF handles it
created, its extents and elapsed time. Replays, live streams, stage snapshots and
COM re-drawing all read this one structure.

Generators that know their own stages (e.g. the electrical SLD generator) record a
journal while drawing (``inferred: false``). For any other DXF a journal can be
*inferred* from layers in conventional drafting order (``inferred: true``); UIs must
label inferred journals as such because the order is a reconstruction, not a record.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Iterable

import ezdxf
from ezdxf import bbox as ezbbox

from cad_skill_core.revision.common import atomic_write_text, sha256_file

JOURNAL_SCHEMA = "cad-process-journal/v1"
JOURNAL_SUFFIX = ".journal.json"
CHECKS_SUFFIX = ".checks.json"

# Conventional drafting order for layer-inferred journals (lower first). Unknown
# layers keep their first-appearance order after the known ones of equal rank.
_LAYER_ORDER: tuple[tuple[tuple[str, ...], int, str], ...] = (
    (("BORDER", "FRAME", "图框", "TK"), 0, "图框"),
    (("AXIS", "CENTER", "CENTRE", "中心线", "轴线"), 10, "中心线 / 轴线"),
    (("BUS", "母线"), 15, "母线"),
    (("OUTLINE", "VISIBLE", "THICK", "轮廓", "粗实线", "STRUCT", "STRUCTURE"), 20, "轮廓线"),
    (("WIRE", "连接线"), 25, "连接线"),
    (("EQUIP", "SYMBOL", "设备"), 28, "设备符号"),
    (("THIN", "细实线"), 30, "细实线"),
    (("HIDDEN", "DASHED", "虚线"), 35, "虚线"),
    (("HATCH", "SECTION", "剖面", "填充"), 40, "剖面填充"),
    (("DIM", "DIMS", "DIMENSION", "标注", "尺寸"), 60, "尺寸标注"),
    (("LEADER", "引线"), 65, "引线"),
    (("TEXT", "NOTE", "NOTES", "ANNO", "文字", "注释"), 70, "文字注释"),
    (("TABLE", "BOM", "明细"), 80, "明细表"),
    (("TITLE", "TITLEBLOCK", "标题栏"), 90, "标题栏"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json_atomic(payload: dict[str, Any], path: Path) -> Path:
    target = Path(path)
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    atomic_write_text(target, body, encoding="utf-8")
    return target


def _norm_handle(h: Any) -> str:
    return str(h or "").strip().upper()


def _union_bbox(entities: Iterable[Any]) -> list[float] | None:
    ents = list(entities)
    if not ents:
        return None
    try:
        ext = ezbbox.extents(ents, fast=True)
    except Exception:
        return None
    if not ext.has_data:
        return None
    return [
        round(float(ext.extmin.x), 3),
        round(float(ext.extmin.y), 3),
        round(float(ext.extmax.x), 3),
        round(float(ext.extmax.y), 3),
    ]


def build_process_journal(
    dxf_path: Path | str,
    stages: list[dict[str, Any]],
    *,
    domain: str,
    generator: str,
    inferred: bool = False,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate stage handles against the saved DXF and return a complete journal.

    ``stages`` items need ``key``, ``title`` and ``handles``; ``group``, ``basis`` and
    ``elapsed_ms`` are optional. Handles missing from the DXF are dropped and counted;
    modelspace entities no stage claimed are collected into a trailing
    ``uncovered`` stage so a replay never silently hides geometry.
    """

    resolved = Path(dxf_path).resolve(strict=True)
    doc = ezdxf.readfile(resolved)
    msp = doc.modelspace()
    order: list[str] = []
    by_handle: dict[str, Any] = {}
    for ent in msp:
        h = _norm_handle(ent.dxf.get("handle"))
        if h:
            order.append(h)
            by_handle[h] = ent

    covered: set[str] = set()
    dropped = 0
    out_stages: list[dict[str, Any]] = []
    for st in stages:
        handles: list[str] = []
        for raw in st.get("handles", []):
            h = _norm_handle(raw)
            if h in by_handle and h not in covered:
                handles.append(h)
                covered.add(h)
            elif h not in by_handle:
                dropped += 1
        if not handles:
            continue
        out_stages.append(
            {
                "key": str(st.get("key") or f"stage-{len(out_stages) + 1}"),
                "title": str(st.get("title") or st.get("key") or "阶段"),
                "group": str(st.get("group") or ""),
                "basis": dict(st.get("basis") or {}),
                "handles": handles,
                "entity_count": len(handles),
                "bbox": _union_bbox(by_handle[h] for h in handles),
                "elapsed_ms": st.get("elapsed_ms"),
            }
        )

    uncovered = [h for h in order if h not in covered]
    if uncovered:
        out_stages.append(
            {
                "key": "uncovered",
                "title": "未归入阶段的图元",
                "group": "",
                "basis": {"note": "生成器未声明这些图元所属阶段；为避免回放遗漏，统一放在最后"},
                "handles": uncovered,
                "entity_count": len(uncovered),
                "bbox": _union_bbox(by_handle[h] for h in uncovered),
                "elapsed_ms": None,
                "uncovered": True,
            }
        )

    for idx, st in enumerate(out_stages):
        st["index"] = idx
        st["id"] = f"s{idx + 1:02d}"

    total_ms = sum(float(s["elapsed_ms"]) for s in out_stages if isinstance(s.get("elapsed_ms"), (int, float)))
    return {
        "schema": JOURNAL_SCHEMA,
        "domain": domain,
        "generator": generator,
        "inferred": bool(inferred),
        "created_at": _utc_now(),
        "dxf_name": resolved.name,
        "dxf_sha256": sha256_file(resolved),
        "entity_count": len(order),
        "stage_count": len(out_stages),
        "coverage": {
            "declared": len(covered),
            "total": len(order),
            "uncovered": len(uncovered),
            "dropped_handles": dropped,
        },
        "total_elapsed_ms": round(total_ms, 3) if total_ms else None,
        "meta": dict(meta or {}),
        "stages": out_stages,
    }


def _layer_rank(layer: str) -> tuple[int, str]:
    up = layer.upper()
    for names, rank, title in _LAYER_ORDER:
        for n in names:
            if up == n or up.startswith(n + "_") or up.startswith(n + "-") or (len(n) > 2 and n in up):
                return rank, title
    return 50, f"图层 {layer}"


def infer_journal_from_dxf(dxf_path: Path | str, *, domain: str = "unknown") -> dict[str, Any]:
    """Infer layer-based drafting stages for a DXF that has no recorded journal."""

    resolved = Path(dxf_path).resolve(strict=True)
    doc = ezdxf.readfile(resolved)
    first_seen: dict[str, int] = {}
    groups: dict[str, list[str]] = {}
    for i, ent in enumerate(doc.modelspace()):
        h = _norm_handle(ent.dxf.get("handle"))
        if not h:
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        first_seen.setdefault(layer, i)
        groups.setdefault(layer, []).append(h)

    ordered = sorted(groups, key=lambda ln: (_layer_rank(ln)[0], first_seen[ln]))
    stages: list[dict[str, Any]] = []
    for ln in ordered:
        rank, title = _layer_rank(ln)
        if not title.endswith(ln) and title != f"图层 {ln}":
            title = f"{title}（{ln}）"
        stages.append(
            {
                "key": f"layer-{ln}",
                "title": title,
                "group": "按图层推断",
                "basis": {"layer": ln, "inferred_rank": rank},
                "handles": groups[ln],
            }
        )
    return build_process_journal(
        resolved,
        stages,
        domain=domain,
        generator="layer-inference",
        inferred=True,
        meta={"note_zh": "该图纸没有生成时记录的步骤日志，阶段顺序按常规制图顺序由图层推断，仅供回放参考。"},
    )


def _dedupe_dirs(dirs: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        try:
            key = str(d.resolve())
        except OSError:
            key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _single_file_fallback_allowed(candidate_file: Path, d: Path, dxf_path: Path, suffix: str) -> bool:
    """Allow non-matching stem fallback ONLY when `d` has a single 2D `.dxf`, a single `*suffix`, and no `dxf_name` conflict."""
    dxf_files = [p for p in d.glob("*.dxf") if p.is_file() and p.name.lower() != "model3d.dxf"]
    if len(dxf_files) != 1 or dxf_files[0].name != dxf_path.name:
        return False
    base_stem = candidate_file.name[: -len(suffix)]
    if base_stem.lower().endswith(".dxf"):
        base_stem = base_stem[:-4]
    if base_stem != dxf_path.stem and (d / f"{base_stem}.dxf").exists():
        return False
    try:
        meta = json.loads(candidate_file.read_text(encoding="utf-8"))
    except Exception:
        return False
    rec_name = str(meta.get("dxf_name") or "").strip()
    if rec_name and rec_name != dxf_path.name:
        return False
    return True


def _discover_companion_in_dirs(
    dxf_path: Path | None,
    candidate_dirs: list[Path],
    suffix: str,
) -> Path | None:
    existing_dirs = [d for d in _dedupe_dirs(candidate_dirs) if d.is_dir()]
    if dxf_path is not None:
        # 1. Exact `<stem><suffix>` or `<dxf_name><suffix>` match first
        for d in existing_dirs:
            for exact_name in (f"{dxf_path.stem}{suffix}", f"{dxf_path.name}{suffix}"):
                cand = d / exact_name
                if cand.is_file():
                    return cand
        # 2. Safe fallback ONLY when directory contains uniquely 1 `.dxf` and 1 `*suffix` with no name conflict
        for d in existing_dirs:
            matches = sorted(p for p in d.glob(f"*{suffix}") if p.is_file())
            if len(matches) == 1 and _single_file_fallback_allowed(matches[0], d, dxf_path, suffix):
                return matches[0]
        return None

    for d in existing_dirs:
        dxf_files = [p for p in d.glob("*.dxf") if p.is_file() and p.name.lower() != "model3d.dxf"]
        matches = sorted(p for p in d.glob(f"*{suffix}") if p.is_file())
        if len(matches) == 1 and len(dxf_files) <= 1:
            return matches[0]
    return None


def discover_process_journal(dxf_path: Path | str, search_dir: Path | str | None = None) -> Path | None:
    """Locate the process journal for `dxf_path` without cross-contaminating multi-DXF directories."""
    target = Path(dxf_path)
    dirs: list[Path] = []
    if search_dir is not None:
        sdir = Path(search_dir)
        dirs.extend([sdir / "output", sdir])
    dirs.append(target.parent)
    return _discover_companion_in_dirs(target, dirs, JOURNAL_SUFFIX)


def find_task_process_files(task_dir: Path, dxf_path: Path | None = None) -> tuple[Path | None, Path | None]:
    """Return `(journal_path, checks_path)` for a task, matching `<stem>.journal.json` strictly in multi-DXF folders."""
    t_dir = Path(task_dir)
    candidates_dirs: list[Path] = [t_dir / "output", t_dir]
    d_target = Path(dxf_path) if dxf_path is not None else None
    if d_target is not None:
        candidates_dirs.insert(0, d_target.parent)
    journal = _discover_companion_in_dirs(d_target, candidates_dirs, JOURNAL_SUFFIX)
    checks = _discover_companion_in_dirs(d_target, candidates_dirs, CHECKS_SUFFIX)
    return journal, checks


def load_task_process(
    task_dir: Path,
    dxf_path: Path,
    *,
    domain: str = "unknown",
    include_checks: bool = True,
) -> dict[str, Any]:
    """Load the recorded journal/checks of a task DXF, inferring them when absent or stale."""

    from .checks import build_check_markers

    journal_path, checks_path = find_task_process_files(task_dir, dxf_path)
    journal: dict[str, Any] | None = None
    current_sha = sha256_file(dxf_path)
    if journal_path is not None:
        try:
            loaded = json.loads(journal_path.read_text(encoding="utf-8"))
            if loaded.get("schema") == JOURNAL_SCHEMA and loaded.get("dxf_sha256") == current_sha:
                journal = loaded
        except Exception:
            journal = None
    stale_recorded = journal_path is not None and journal is None
    if journal is None:
        journal = infer_journal_from_dxf(dxf_path, domain=domain)
        if stale_recorded:
            journal["meta"]["stale_recorded_journal"] = journal_path.name
            journal["meta"]["note_zh"] = (
                "图纸已在生成后被修改，原始步骤日志与当前文件哈希不一致，已改为按图层推断阶段。"
            )

    checks: dict[str, Any] | None = None
    if include_checks:
        if checks_path is not None:
            try:
                loaded_c = json.loads(checks_path.read_text(encoding="utf-8"))
                if loaded_c.get("dxf_sha256") == current_sha:
                    checks = loaded_c
            except Exception:
                checks = None
        if checks is None:
            checks = build_check_markers(dxf_path, journal)
    return {"journal": journal, "checks": checks}
