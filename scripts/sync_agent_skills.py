"""Synchronize CAD Operations router & 9 companion skills from this single Git source of truth.

1. Mirrors `SKILL.md`, `agents/`, `references/`, `companion-skills/` (with `agents/openai.yaml`),
   `examples/`, `runtime/cad-2d-skill/knowledge/`, `runtime/cad-2d-skill/templates/`, `assets/showcase/`,
   and standalone CLI wrapper scripts (`make_main_sld.py`, `audit_sld.py`, `generate_pavement_cad_ezdxf.py`)
   into `runtime/cad-2d-skill/src/cad_skill_core/web_assets/` so isolated wheel builds and HTTP
   `/references/*`, `/companion-skills/*`, `/examples/*`, and `/assets/showcase/*` stay 100% aligned with source.
2. When `--check` is passed, verifies in-repo `web_assets/` mirrors and source Markdown/`<img src>` links
   without modifying disk, exiting `1` if any drift or broken link is detected.
3. When `--global` is passed, atomically stages and validates a single deduplicated set of 10 skills
   (`cad-operations` + 9 flat sibling companion skills — never duplicating nested `SKILL.md` files)
   in a same-volume temporary directory before swapping into `~/.agents/skills` and `~/.codex/skills`,
   preserving and rolling back any pre-existing installation if an I/O or validation error occurs.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Callable
from urllib.parse import unquote
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANIONS_SRC = REPO_ROOT / "companion-skills"
KNOWLEDGE_SRC = REPO_ROOT / "runtime" / "cad-2d-skill" / "knowledge"
TEMPLATES_SRC = REPO_ROOT / "runtime" / "cad-2d-skill" / "templates"
SHOWCASE_SRC = REPO_ROOT / "assets" / "showcase"
WEB_ASSETS_ROOT = REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets"
BUNDLED_SCRIPTS = (
    "make_main_sld.py",
    "audit_sld.py",
    "generate_pavement_cad_ezdxf.py",
)

_MD_REL_LINK_RE = re.compile(r"\]\((?P<target>[^)#\s]+)(?:#[^)]*)?\)")
_HTML_IMG_SRC_RE = re.compile(
    r"""<img\b[^>]*?\bsrc=["'](?P<target>[^"'#?]+)(?:[?#][^"']*)?["']""",
    re.IGNORECASE,
)
_IGNORED_NAMES = frozenset({"__pycache__", ".DS_Store"})
CopyFn = Callable[[str | os.PathLike[str], str | os.PathLike[str]], object]


def _read_runtime_version(repo_root: Path = REPO_ROOT) -> str:
    """Read `cad_skill_core.__version__` dynamically from source without importing heavy dependencies."""
    init_py = repo_root / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "__init__.py"
    if init_py.is_file():
        tree = ast.parse(init_py.read_text(encoding="utf-8"), filename=str(init_py))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__version__" and isinstance(node.value, ast.Constant):
                        return str(node.value.value)
    return "2.15.0"


def _win_long_path(p: Path) -> Path:
    if os.name == "nt":
        s = str(p)
        if not s.startswith("\\\\?\\") and len(s) >= 220:
            return Path("\\\\?\\" + s)
    return p


def _fs_path(p: Path) -> Path:
    return _win_long_path(p.resolve())


def _entry_fs_path(p: Path) -> Path:
    """Resolve ancestor directories without dereferencing a symlink at `p`'s final component."""
    return _win_long_path(p.parent.resolve() / p.name)


def _ensure_writable(p: Path) -> None:
    """Ensure a non-symlink file (`| 0o200`) or directory (`| 0o700`) is writable without touching symlink targets."""
    entry = _entry_fs_path(p)
    if not os.path.lexists(entry) or entry.is_symlink():
        return
    try:
        mode = entry.stat().st_mode
        need = 0o700 if entry.is_dir() else 0o200
        if (mode & need) != need:
            os.chmod(entry, mode | need)
    except OSError:
        pass


def _rmtree_readonly_safe(path: Path, *, ignore_errors: bool = False) -> None:
    """Remove a directory tree even when subdirs (`0555`) or files (`0444`) are read-only, never following symlinks."""
    entry = _entry_fs_path(path)
    if not os.path.lexists(entry):
        return
    if entry.is_symlink():
        try:
            entry.unlink()
        except OSError:
            if not ignore_errors:
                raise
        return
    if getattr(entry, "is_junction", lambda: False)():
        try:
            entry.rmdir()
        except OSError:
            if not ignore_errors:
                raise
        return
    if not entry.is_dir():
        try:
            entry.unlink()
        except PermissionError:
            try:
                if not entry.parent.is_symlink():
                    os.chmod(entry.parent, entry.parent.stat().st_mode | 0o700)
                os.chmod(entry, entry.stat().st_mode | 0o600)
                entry.unlink()
            except OSError:
                if not ignore_errors:
                    raise
        except OSError:
            if not ignore_errors:
                raise
        return

    def _handle_readonly(func: Callable[..., Any], target: str, exc: Any) -> None:
        del exc
        t_path = Path(target)
        p_path = t_path.parent
        try:
            if os.path.lexists(p_path) and not p_path.is_symlink():
                os.chmod(p_path, p_path.stat().st_mode | 0o700)
            if os.path.lexists(t_path) and not t_path.is_symlink():
                if t_path.is_dir():
                    os.chmod(t_path, t_path.stat().st_mode | 0o700)
                else:
                    os.chmod(t_path, t_path.stat().st_mode | 0o600)
            func(target)
        except OSError:
            if not ignore_errors:
                raise

    try:
        os.chmod(entry, entry.stat().st_mode | 0o700)
    except OSError:
        pass

    for _attempt in range(2):
        if not os.path.lexists(entry):
            break
        if sys.version_info >= (3, 12):
            shutil.rmtree(entry, onexc=_handle_readonly)
        else:
            def _onerror(func: Callable[..., Any], target: str, exc_info: Any) -> None:
                _handle_readonly(func, target, exc_info[1] if exc_info else None)

            shutil.rmtree(entry, onerror=_onerror)


def _remove_entry(p: Path) -> None:
    """Remove a directory, file, symlink, or Windows junction without touching symlink targets."""
    entry = _entry_fs_path(p)
    if not os.path.lexists(entry):
        return
    if entry.is_symlink():
        try:
            entry.unlink()
        except PermissionError:
            if not entry.parent.is_symlink():
                os.chmod(entry.parent, entry.parent.stat().st_mode | 0o700)
            entry.unlink()
    elif getattr(entry, "is_junction", lambda: False)():
        entry.rmdir()
    elif entry.is_dir():
        _rmtree_readonly_safe(entry)
    else:
        try:
            entry.unlink()
        except PermissionError:
            if not entry.parent.is_symlink():
                os.chmod(entry.parent, entry.parent.stat().st_mode | 0o700)
            os.chmod(entry, entry.stat().st_mode | 0o600)
            entry.unlink()


def _copy_tree_clean(
    src: Path,
    dst: Path,
    *,
    include_agents_meta: bool = False,
    copy_function: CopyFn = shutil.copy2,
) -> None:
    dst_fs = _entry_fs_path(dst)
    if os.path.lexists(dst_fs):
        _remove_entry(dst)
    ignored = ["__pycache__", "*.pyc", ".DS_Store"]
    if not include_agents_meta:
        ignored.append("agents")

    def _safe_copy(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> object:
        return copy_function(_fs_path(Path(s)), _entry_fs_path(Path(d)))

    shutil.copytree(
        _fs_path(src),
        dst_fs,
        ignore=shutil.ignore_patterns(*ignored),
        copy_function=_safe_copy,
    )


def _rewrite_installed_router_paths(router_skill_md: Path) -> None:
    """Rewrite `](companion-skills/<skill>/...)` in installed `cad-operations/SKILL.md` to sibling `](../<skill>/...)`."""
    txt = router_skill_md.read_text(encoding="utf-8")
    updated = txt.replace("](companion-skills/", "](../")
    if updated != txt:
        _ensure_writable(router_skill_md)
        router_skill_md.write_text(updated, encoding="utf-8")


def _rewrite_flat_companion_paths(comp_dst: Path) -> None:
    """Rewrite two-level repo Markdown link targets (`](../../references/`, `](../../examples/`, `](../../assets/`) to sibling `](../cad-operations/...`."""
    for md_file in comp_dst.rglob("*.md"):
        rel_depth = len(md_file.relative_to(comp_dst).parts) - 1
        up_prefix = "../" * (rel_depth + 1) + "cad-operations/"
        repo_up_prefix = "../" * (rel_depth + 2)
        txt = md_file.read_text(encoding="utf-8")
        updated = txt.replace(f"]({repo_up_prefix}references/", f"]({up_prefix}references/")
        updated = updated.replace(f"]({repo_up_prefix}examples/", f"]({up_prefix}examples/")
        updated = updated.replace(f"]({repo_up_prefix}assets/", f"]({up_prefix}assets/")
        if updated != txt:
            _ensure_writable(md_file)
            md_file.write_text(updated, encoding="utf-8")


def _is_external_or_anchor_target(target: str) -> bool:
    return (
        not target
        or "://" in target
        or target.startswith(("mailto:", "data:", "#", "/"))
    )


def verify_no_broken_markdown_links(skill_root: Path) -> list[str]:
    """Return broken relative Markdown links AND HTML `<img src=\"...\">` targets under `skill_root`."""
    broken: list[str] = []
    md_files = [skill_root] if skill_root.is_file() else sorted(skill_root.rglob("*.md"))
    for md_file in md_files:
        txt = md_file.read_text(encoding="utf-8")
        stripped = re.sub(r"```.*?```", "", txt, flags=re.DOTALL)
        for m in _MD_REL_LINK_RE.finditer(stripped):
            target = m.group("target").strip()
            if _is_external_or_anchor_target(target):
                continue
            decoded_target = unquote(target)
            resolved = (md_file.parent / decoded_target).resolve()
            if not resolved.exists():
                broken.append(f"{md_file}: broken link -> {target} (resolved: {resolved})")
        for m_img in _HTML_IMG_SRC_RE.finditer(stripped):
            img_target = m_img.group("target").strip()
            if _is_external_or_anchor_target(img_target):
                continue
            decoded_img = unquote(img_target)
            resolved_img = (md_file.parent / decoded_img).resolve()
            if not resolved_img.exists():
                broken.append(f"{md_file}: broken <img src> -> {img_target} (resolved: {resolved_img})")
    return broken


def sync_in_repo_bundles() -> list[str]:
    """Mirror all public docs, companion skills, agents metadata, templates, showcase assets, knowledge, and scripts into `web_assets/`."""
    updated: list[str] = []
    docs_bundle_root = WEB_ASSETS_ROOT / "docs_bundle"
    docs_bundle_root.mkdir(parents=True, exist_ok=True)

    _remove_entry(docs_bundle_root / "SKILL.md")
    shutil.copy2(REPO_ROOT / "SKILL.md", docs_bundle_root / "SKILL.md")
    updated.append(str((docs_bundle_root / "SKILL.md").relative_to(REPO_ROOT)))

    for folder_name in ("agents", "references", "companion-skills", "examples"):
        src_dir = REPO_ROOT / folder_name
        if src_dir.is_dir():
            dst_dir = docs_bundle_root / folder_name
            _copy_tree_clean(src_dir, dst_dir, include_agents_meta=True)
            updated.append(str(dst_dir.relative_to(REPO_ROOT)))

    know_dst = WEB_ASSETS_ROOT / "knowledge"
    _copy_tree_clean(KNOWLEDGE_SRC, know_dst)
    updated.append(str(know_dst.relative_to(REPO_ROOT)))

    if TEMPLATES_SRC.is_dir():
        tpl_dst = WEB_ASSETS_ROOT / "templates"
        _copy_tree_clean(TEMPLATES_SRC, tpl_dst)
        updated.append(str(tpl_dst.relative_to(REPO_ROOT)))

    if SHOWCASE_SRC.is_dir():
        showcase_dst = WEB_ASSETS_ROOT / "assets" / "showcase"
        showcase_dst.parent.mkdir(parents=True, exist_ok=True)
        _copy_tree_clean(SHOWCASE_SRC, showcase_dst)
        updated.append(str(showcase_dst.relative_to(REPO_ROOT)))

    scripts_dst = WEB_ASSETS_ROOT / "scripts_bundle"
    if os.path.lexists(_entry_fs_path(scripts_dst)):
        _remove_entry(scripts_dst)
    scripts_dst.mkdir(parents=True, exist_ok=True)
    for sname in BUNDLED_SCRIPTS:
        src_s = REPO_ROOT / "scripts" / sname
        if src_s.is_file():
            shutil.copy2(src_s, scripts_dst / sname)
    updated.append(str(scripts_dst.relative_to(REPO_ROOT)))
    return updated


def _iter_clean_files(root: Path, *, include_agents_meta: bool = True) -> dict[str, Path]:
    if not root.is_dir():
        return {}
    found: dict[str, Path] = {}
    for p in sorted(root.rglob("*")):
        rel_parts = p.relative_to(root).parts
        if any(part in _IGNORED_NAMES or part.endswith(".pyc") for part in rel_parts):
            continue
        if not include_agents_meta and "agents" in rel_parts:
            continue
        if p.is_file():
            found[p.relative_to(root).as_posix()] = p
    return found


def check_in_repo_bundles_drift(repo_root: Path = REPO_ROOT) -> list[str]:
    """Check whether `web_assets/` mirrors match `repo_root` sources and verify source Markdown/`<img src>` links."""
    drifts: list[str] = []
    web_root = repo_root / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets"
    docs_bundle_root = web_root / "docs_bundle"

    # 1. Single-file mirrors
    single_pairs: list[tuple[Path, Path]] = [
        (repo_root / "SKILL.md", docs_bundle_root / "SKILL.md"),
    ]
    for sname in BUNDLED_SCRIPTS:
        src_s = repo_root / "scripts" / sname
        if src_s.is_file():
            single_pairs.append((src_s, web_root / "scripts_bundle" / sname))

    for src_f, dst_f in single_pairs:
        rel_dst = dst_f.relative_to(repo_root).as_posix()
        if not dst_f.is_file():
            drifts.append(f"missing_mirror: {rel_dst}")
        elif src_f.read_bytes() != dst_f.read_bytes():
            drifts.append(f"out_of_sync: {rel_dst}")

    scripts_bundle_dir = web_root / "scripts_bundle"
    if scripts_bundle_dir.is_dir():
        expected_scripts = {s for s in BUNDLED_SCRIPTS if (repo_root / "scripts" / s).is_file()}
        for existing_s in _iter_clean_files(scripts_bundle_dir):
            if existing_s not in expected_scripts:
                drifts.append(f"extra_stale_file: {(scripts_bundle_dir / existing_s).relative_to(repo_root).as_posix()}")

    # 2. Directory tree mirrors
    tree_pairs: list[tuple[Path, Path, bool]] = [
        (repo_root / "agents", docs_bundle_root / "agents", True),
        (repo_root / "references", docs_bundle_root / "references", True),
        (repo_root / "companion-skills", docs_bundle_root / "companion-skills", True),
        (repo_root / "examples", docs_bundle_root / "examples", True),
        (repo_root / "runtime" / "cad-2d-skill" / "knowledge", web_root / "knowledge", False),
        (repo_root / "runtime" / "cad-2d-skill" / "templates", web_root / "templates", False),
        (repo_root / "assets" / "showcase", web_root / "assets" / "showcase", False),
    ]
    for src_dir, dst_dir, inc_agents in tree_pairs:
        if not src_dir.is_dir():
            continue
        src_map = _iter_clean_files(src_dir, include_agents_meta=inc_agents)
        dst_map = _iter_clean_files(dst_dir, include_agents_meta=True)
        for rel_k, src_p in src_map.items():
            dst_p = dst_map.get(rel_k)
            rel_report = (dst_dir / rel_k).relative_to(repo_root).as_posix()
            if dst_p is None:
                drifts.append(f"missing_mirror: {rel_report}")
            elif src_p.read_bytes() != dst_p.read_bytes():
                drifts.append(f"out_of_sync: {rel_report}")
        for rel_k, dst_p in dst_map.items():
            if rel_k not in src_map:
                drifts.append(f"extra_stale_file: {dst_p.relative_to(repo_root).as_posix()}")

    # 3. Verify source Markdown & <img src> links
    for check_target in (
        repo_root / "SKILL.md",
        repo_root / "README.md",
        repo_root / "README_ZH.md",
        repo_root / "references",
        repo_root / "companion-skills",
        repo_root / "examples",
        repo_root / "cases",
    ):
        if check_target.exists():
            for brk in verify_no_broken_markdown_links(check_target):
                drifts.append(f"broken_link: {brk}")
    return drifts


def _stage_router_skill(stage_root: Path, *, copy_function: CopyFn = shutil.copy2) -> Path:
    """Build `cad-operations` inside `stage_root` WITHOUT nested duplicate `companion-skills/*/SKILL.md`."""
    router_dst = stage_root / "cad-operations"
    router_dst.mkdir(parents=True, exist_ok=True)
    copy_function(REPO_ROOT / "SKILL.md", router_dst / "SKILL.md")
    _rewrite_installed_router_paths(router_dst / "SKILL.md")
    if (REPO_ROOT / "agents").is_dir():
        _copy_tree_clean(
            REPO_ROOT / "agents",
            router_dst / "agents",
            include_agents_meta=True,
            copy_function=copy_function,
        )
    _copy_tree_clean(REPO_ROOT / "references", router_dst / "references", copy_function=copy_function)
    if (REPO_ROOT / "examples").is_dir():
        _copy_tree_clean(REPO_ROOT / "examples", router_dst / "examples", copy_function=copy_function)
    if SHOWCASE_SRC.is_dir():
        showcase_stage = router_dst / "assets" / "showcase"
        showcase_stage.parent.mkdir(parents=True, exist_ok=True)
        _copy_tree_clean(SHOWCASE_SRC, showcase_stage, copy_function=copy_function)
    (router_dst / "skill-version.json").write_text(
        json.dumps(
            {
                "name": "cad-operations",
                "version": _read_runtime_version(REPO_ROOT),
                "mcp_service_version": "2.1.0",
                "source_repository": str(REPO_ROOT),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return router_dst


def sync_global_skill_roots(
    roots: list[Path],
    *,
    copy_function: CopyFn = shutil.copy2,
    post_swap_validator: Callable[[Path], None] | None = None,
) -> dict[str, list[str]]:
    """Atomically stage, link-verify, and swap the 10 CAD skills into each target host root."""
    installed: dict[str, list[str]] = {}
    companion_dirs = sorted(p for p in COMPANIONS_SRC.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())
    expected_names = ["cad-operations", *[c.name for c in companion_dirs]]

    for root in roots:
        root = Path(root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:6]
        stage_dir = root / f".stg-{token}"
        backup_dir = root / f".bak-{token}"
        published_ok = False
        rollback_verified = False

        try:
            stage_dir.mkdir(parents=True, exist_ok=False)
            # 1. Stage router + 9 flat companions in same-volume temporary directory first
            _stage_router_skill(stage_dir, copy_function=copy_function)
            for comp in companion_dirs:
                comp_dst = stage_dir / comp.name
                _copy_tree_clean(comp, comp_dst, include_agents_meta=True, copy_function=copy_function)
                _rewrite_flat_companion_paths(comp_dst)

            # 2. Verify all relative links (<img src> included) & exact SKILL.md count inside `stage_dir` BEFORE touching `root`
            for name in expected_names:
                broken = verify_no_broken_markdown_links(stage_dir / name)
                if broken:
                    raise RuntimeError(f"Broken links in staged skill {name}: {broken}")
            staged_skill_mds = list(stage_dir.rglob("SKILL.md"))
            if len(staged_skill_mds) != len(expected_names):
                raise RuntimeError(
                    f"Expected {len(expected_names)} SKILL.md files in staging, got {len(staged_skill_mds)}"
                )

            # 3. Swap staged directories into `root` AND run final live verification inside BaseException rollback scope
            backup_dir.mkdir(parents=True, exist_ok=False)
            moved_to_backup: list[tuple[Path, Path, int | None]] = []
            moved_into_place: list[Path] = []
            try:
                for name in expected_names:
                    live_path = root / name
                    bak_path = backup_dir / name
                    staged_path = stage_dir / name
                    live_fs = _entry_fs_path(live_path)
                    bak_fs = _entry_fs_path(bak_path)
                    staged_fs = _entry_fs_path(staged_path)
                    if os.path.lexists(live_fs):
                        saved_mode: int | None = None
                        try:
                            os.replace(live_fs, bak_fs)
                        except PermissionError:
                            if not live_fs.is_symlink() and live_fs.is_dir():
                                saved_mode = live_fs.stat().st_mode
                                os.chmod(live_fs, saved_mode | 0o700)
                                os.replace(live_fs, bak_fs)
                            else:
                                raise
                        moved_to_backup.append((live_path, bak_path, saved_mode))
                    os.replace(staged_fs, live_fs)
                    moved_into_place.append(live_path)

                # 4. Final link & SKILL.md verification in live root (rollback-protected!)
                for name in expected_names:
                    broken_live = verify_no_broken_markdown_links(root / name)
                    if broken_live:
                        raise RuntimeError(f"Broken links in installed skill {root / name}: {broken_live}")
                live_skill_mds = [
                    md for name in expected_names for md in (root / name).rglob("SKILL.md")
                ]
                if len(live_skill_mds) != len(expected_names):
                    raise RuntimeError(
                        f"Expected {len(expected_names)} installed SKILL.md files, got {len(live_skill_mds)}"
                    )
                if post_swap_validator is not None:
                    post_swap_validator(root)
                published_ok = True
            except BaseException:
                all_restored = True
                for placed in reversed(moved_into_place):
                    try:
                        _remove_entry(placed)
                    except OSError:
                        pass
                for live_path, bak_path, saved_mode in reversed(moved_to_backup):
                    live_fs = _entry_fs_path(live_path)
                    bak_fs = _entry_fs_path(bak_path)
                    if os.path.lexists(bak_fs):
                        if os.path.lexists(live_fs):
                            try:
                                _remove_entry(live_path)
                            except OSError:
                                pass
                        try:
                            os.replace(bak_fs, live_fs)
                            if saved_mode is not None and not live_fs.is_symlink():
                                os.chmod(live_fs, saved_mode)
                        except OSError:
                            all_restored = False
                    if not os.path.lexists(live_fs):
                        all_restored = False
                rollback_verified = all_restored
                raise
            installed[str(root)] = list(expected_names)
        finally:
            _rmtree_readonly_safe(stage_dir, ignore_errors=True)
            if published_ok or rollback_verified:
                _rmtree_readonly_safe(backup_dir, ignore_errors=True)

    return installed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync CAD skills in-repo and optionally into global agent roots.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check in-repo web_assets mirrors and Markdown/<img src> links without modifying disk; exit 1 on drift.",
    )
    parser.add_argument(
        "--global",
        dest="sync_global",
        action="store_true",
        help="Also install cad-operations + all 9 companion skills into ~/.agents/skills and ~/.codex/skills.",
    )
    parser.add_argument(
        "--dest",
        dest="dest_roots",
        action="append",
        type=Path,
        default=None,
        help="Install flat-rewritten cad-operations + 9 companion skills into one or more custom directories (e.g. .agents/skills).",
    )
    args = parser.parse_args(argv)

    if args.check:
        drifts = check_in_repo_bundles_drift(REPO_ROOT)
        payload = {
            "status": "clean" if not drifts else "drift_detected",
            "drift_count": len(drifts),
            "drifts": drifts,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not drifts else 1

    report: dict[str, object] = {}
    if not args.dest_roots or args.sync_global:
        report["in_repo_synced"] = sync_in_repo_bundles()

    if args.sync_global:
        home = Path.home()
        target_roots = [home / ".agents" / "skills"]
        if (home / ".codex").exists():
            target_roots.append(home / ".codex" / "skills")
        report["global_synced"] = sync_global_skill_roots(target_roots)

    if args.dest_roots:
        report["dest_synced"] = sync_global_skill_roots(list(args.dest_roots))

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
