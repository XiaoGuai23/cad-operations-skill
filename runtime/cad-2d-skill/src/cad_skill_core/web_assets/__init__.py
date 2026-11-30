"""Packaged web assets & documentation resolver for standalone and wheel-installed deployments."""

from __future__ import annotations

from pathlib import Path
import re

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")

PACKAGE_WEB_ASSETS_ROOT = Path(__file__).resolve().parent


def _candidate_repo_root() -> Path | None:
    resolved_self = Path(__file__).resolve()
    for depth in (5, 4):
        if len(resolved_self.parents) > depth:
            cand = resolved_self.parents[depth]
            if (cand / "SKILL.md").is_file() and (cand / "assets").is_dir():
                return cand
    return None


def resolve_knowledge_dir() -> Path:
    """Resolve `knowledge/` from repo runtime checkout or packaged wheel `web_assets/knowledge`."""
    checkout_know = Path(__file__).resolve().parents[3] / "knowledge"
    if checkout_know.is_dir():
        return checkout_know
    bundled_know = PACKAGE_WEB_ASSETS_ROOT / "knowledge"
    if bundled_know.is_dir():
        return bundled_know
    return checkout_know


def validate_safe_rel_segments(rel_path: str) -> list[str]:
    parts = [seg for seg in rel_path.split("/") if seg]
    if not parts or any(seg in {".", ".."} or not _SAFE_SEGMENT_RE.fullmatch(seg) for seg in parts):
        raise ValueError(f"invalid relative path: {rel_path!r}")
    return parts


def resolve_public_asset_file(asset_rel_path: str) -> Path | None:
    """Resolve `/assets/<asset_rel_path>` from repo checkout or packaged `web_assets/assets`."""
    parts = validate_safe_rel_segments(asset_rel_path)
    roots: list[Path] = []
    repo_root = _candidate_repo_root()
    if repo_root is not None:
        roots.append((repo_root / "assets").resolve())
    roots.append((PACKAGE_WEB_ASSETS_ROOT / "assets").resolve())

    for root in roots:
        if not root.is_dir():
            continue
        target = root.joinpath(*parts).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            continue
        if target.is_file():
            return target
    return None


_ALLOWED_DOC_EXTS = {".md", ".json", ".svg", ".png", ".gif"}


def resolve_public_doc_or_example_file(prefix: str, rel_path: str) -> Path | None:
    """Resolve read-only `/references/*`, `/companion-skills/*`, or `/examples/*` files."""
    if prefix not in {"references", "companion-skills", "examples"}:
        raise ValueError(f"unsupported public doc prefix: {prefix!r}")
    parts = validate_safe_rel_segments(rel_path)
    if Path(parts[-1]).suffix.lower() not in _ALLOWED_DOC_EXTS:
        return None

    roots: list[Path] = []
    repo_root = _candidate_repo_root()
    if repo_root is not None:
        roots.append((repo_root / prefix).resolve())
    roots.append((PACKAGE_WEB_ASSETS_ROOT / "docs_bundle" / prefix).resolve())

    for root in roots:
        if not root.is_dir():
            continue
        target = root.joinpath(*parts).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            continue
        if target.is_file():
            return target
    return None
