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
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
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
    return "2.18.2"


def _win_long_path(p: Path, *, tree: bool = False) -> Path:
    if os.name == "nt":
        s = str(p)
        # copytree, rglob and temporary-directory cleanup create their own child paths.
        # Extend the absolute root before recursion so those paths also work past MAX_PATH.
        if not s.startswith("\\\\?\\") and (tree or len(s) >= 220):
            if s.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + s[2:])
            return Path("\\\\?\\" + s)
    return p


def _temporary_tree():
    root = _win_long_path(Path(tempfile.gettempdir()).resolve(), tree=True)
    return tempfile.TemporaryDirectory(dir=root)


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
    display_root = skill_root
    if skill_root.is_absolute():
        skill_root = _win_long_path(skill_root, tree=True)
    md_files = [skill_root] if skill_root.is_file() else sorted(skill_root.rglob("*.md"))
    for md_file in md_files:
        if not md_file.is_file():
            continue
        try:
            txt = md_file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            broken.append(f"{md_file}: cannot validate links in non-UTF-8 Markdown")
            continue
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
    if display_root != skill_root:
        return [msg.replace(str(skill_root.parent), str(display_root.parent)) for msg in broken]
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


def _stage_router_skill(stage_root: Path, *, source: Path = REPO_ROOT, copy_function: CopyFn = shutil.copy2) -> Path:
    """Build `cad-operations` inside `stage_root` WITHOUT nested duplicate `companion-skills/*/SKILL.md`."""
    router_dst = stage_root / "cad-operations"
    router_dst.mkdir(parents=True, exist_ok=True)
    copy_function(source / "SKILL.md", router_dst / "SKILL.md")
    _rewrite_installed_router_paths(router_dst / "SKILL.md")
    if (source / "agents").is_dir():
        _copy_tree_clean(
            source / "agents",
            router_dst / "agents",
            include_agents_meta=True,
            copy_function=copy_function,
        )
    _copy_tree_clean(source / "references", router_dst / "references", copy_function=copy_function)
    if (source / "examples").is_dir():
        _copy_tree_clean(source / "examples", router_dst / "examples", copy_function=copy_function)
    showcase_src = source / "assets" / "showcase"
    if showcase_src.is_dir():
        showcase_stage = router_dst / "assets" / "showcase"
        showcase_stage.parent.mkdir(parents=True, exist_ok=True)
        _copy_tree_clean(showcase_src, showcase_stage, copy_function=copy_function)
    version = _read_runtime_version(source)
    (router_dst / "skill-version.json").write_text(
        json.dumps(
            {
                "name": "cad-operations",
                "version": version,
                "mcp_service_version": version,
                "source_repository": str(REPO_ROOT),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return router_dst


MANIFEST = ".cad-operations-manifest.json"
DIR = "directory"


def _stage_skills(source: Path, stage: Path, copy_function: CopyFn = shutil.copy2) -> list[str]:
    _stage_router_skill(stage, source=source, copy_function=copy_function)
    names = ["cad-operations"]
    for comp in sorted((source / "companion-skills").iterdir()):
        if comp.is_dir() and (comp / "SKILL.md").is_file():
            _copy_tree_clean(comp, stage / comp.name, include_agents_meta=True, copy_function=copy_function)
            _rewrite_flat_companion_paths(stage / comp.name)
            names.append(comp.name)
    return names


def _is_link(path: Path) -> bool:
    mode = path.lstat()
    return stat.S_ISLNK(mode.st_mode) or bool(getattr(mode, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _inventory(root: Path, names: list[str]) -> dict[str, str]:
    """Snapshot the managed trees, including untracked local data and empty directories."""
    entries = {}

    def visit(path: Path) -> None:
        key = path.relative_to(root).as_posix()
        if _is_link(path):
            # Top-level skill links have always been swapped as opaque entries.
            if key in names:
                return
            raise RuntimeError(f"Linked entry inside skill, leaving destination untouched: {path}")
        if path.is_dir():
            entries[key] = DIR
            for child in path.iterdir():
                visit(child)
        elif path.is_file():
            with path.open("rb") as stream:
                entries[key] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise RuntimeError(f"Unsupported file type inside skill: {path}")

    for name in names:
        if os.path.lexists(root / name):
            visit(root / name)
    return entries


def _legacy_service_version(version: str) -> str | None:
    """Only trust a literal service version from the installed release's local tag."""
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"refs/tags/v{version}:scripts/sync_agent_skills.py"],
            capture_output=True, check=True,
        )
        tree = ast.parse(result.stdout)
    except (OSError, subprocess.CalledProcessError, SyntaxError, ValueError):
        return None
    values = {
        value.value for node in ast.walk(tree) if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant) and key.value == "mcp_service_version"
        and isinstance(value, ast.Constant) and isinstance(value.value, str)
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", value.value)
    }
    return values.pop() if len(values) == 1 else None


def _legacy_baseline(version: str, live: Path, current: dict[str, str]) -> dict[str, str] | None:
    """Reconstruct the pre-manifest flat layout from local tagged data, without executing tagged code."""
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version):
        return None
    paths = ["SKILL.md", "agents", "references", "examples", "assets/showcase", "companion-skills",
             "runtime/cad-2d-skill/src/cad_skill_core/__init__.py"]
    try:
        archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=zip",
                                  f"refs/tags/v{version}", *paths], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    with _temporary_tree() as temp:
        source, flat = Path(temp) / "source", Path(temp) / "flat"
        with zipfile.ZipFile(io.BytesIO(archive.stdout)) as snapshot:
            snapshot.extractall(source)
        if _read_runtime_version(source) != version:
            return None
        names = _stage_skills(source, flat)
        baseline = _inventory(flat, names)
        # Git archives contain canonical LF, while installations may have used a CRLF checkout.
        for key in baseline.keys() & current.keys():
            if baseline[key] == current[key] or DIR in (baseline[key], current[key]):
                continue
            original = (flat / key).read_bytes()
            if key == "cad-operations/skill-version.json":
                # Previous installers may have emitted a fixed MCP version.
                # All other bytes still have to match, including the repository.
                service = _legacy_service_version(version)
                if service:
                    fields = json.loads(original)
                    fields["mcp_service_version"] = service
                    original = json.dumps(fields, ensure_ascii=False, indent=2).encode("utf-8")
            if b"\x00" not in original:
                try:
                    original.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if original.replace(b"\r\n", b"\n") == (live / key).read_bytes().replace(b"\r\n", b"\n"):
                    baseline[key] = current[key]
        return baseline


def _manifest_bytes(root: Path) -> bytes | None:
    path = root / MANIFEST
    if not os.path.lexists(path):
        return None
    if _is_link(path) or not path.is_file():
        raise RuntimeError(f"Invalid skill manifest: {path}")
    return path.read_bytes()


def _parse_manifest(data: bytes, path: Path) -> dict:
    def unique(items):
        out = dict(items)
        if len(items) != len(out):
            raise ValueError("duplicate key")
        return out

    try:
        obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique)
        if (not isinstance(obj, dict) or type(obj.get("schema")) is not int or obj["schema"] != 1
                or not isinstance(obj.get("version"), str) or not obj["version"].strip()
                or not isinstance(obj.get("entries"), dict) or obj["entries"].get("cad-operations") != DIR
                or not isinstance(obj.get("local_overrides", {}), dict)):
            raise ValueError("invalid schema, version or inventory")
        for field in ("entries", "local_overrides"):
            inventory = obj.get(field, {})
            seen = set()
            for key, value in inventory.items():
                parts = key.split("/")
                if ("\\" in key or ":" in key or "\x00" in key
                        or any(p in ("", ".", "..") for p in parts) or os.path.normcase(key) in seen):
                    raise ValueError(f"invalid inventory path {key!r}")
                seen.add(os.path.normcase(key))
                if field == "entries" and len(parts) > 1 and inventory.get(key.rpartition("/")[0]) != DIR:
                    raise ValueError(f"missing parent directory for {key!r}")
                if field == "local_overrides" and value is None:
                    continue
                if value != DIR and (not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value)):
                    raise ValueError(f"invalid inventory digest for {key!r}")
        return obj
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"Invalid skill manifest {path}: {exc}") from exc


def _make_plan(root: Path, stage: Path, names: list[str]) -> tuple[dict, dict, dict, dict]:
    current = _inventory(root, names)
    new = _inventory(stage, names)
    metadata = "cad-operations/skill-version.json"
    installed_version = None
    if metadata in current:
        try:
            installed_version = json.loads((root / metadata).read_text(encoding="utf-8")).get("version")
        except (ValueError, AttributeError, OSError):
            pass
    manifest_data = _manifest_bytes(root)
    deleted: set[str] = set()
    baseline = {}
    baseline_version = None
    origin = "unmanaged" if current else "empty"
    if manifest_data is not None:
        for name in names:
            entry = root / name
            if os.path.lexists(entry) and _is_link(entry):
                raise RuntimeError(f"Managed skill replaced by a link, leaving destination untouched: {entry}")
        manifest = _parse_manifest(manifest_data, root / MANIFEST)
        baseline = manifest["entries"]
        baseline_version = manifest["version"]
        deleted = {k for k, v in manifest.get("local_overrides", {}).items() if v is None}
        origin = "manifest"
    elif installed_version:
        baseline = _legacy_baseline(installed_version, root, current)
        if baseline is None:
            # Unknown historical bytes: preserve all collisions and possible deletions.
            baseline = {key: new[key] for key in new if key not in current}
            origin = "unverified_legacy"
        else:
            baseline_version = installed_version
            origin = f"git_tag_v{installed_version}"

    keep, updates, conflicts = [], [], []
    merged = dict(new)
    for key in sorted(new.keys() | baseline.keys() | current.keys() | deleted):
        old, local, proposed = baseline.get(key), current.get(key), new.get(key)
        # A previous local deletion survives a release that also removed this file.
        # Recreating it locally (including restoring upstream bytes) clears this override.
        if local is None and (key in deleted or (old is not None and proposed is None)):
            keep.append(key)
            merged.pop(key, None)
            if proposed is not None and proposed != old:
                conflicts.append(key)
            continue
        if proposed == local:
            continue
        if old == local:
            updates.append(key)
            continue
        keep.append(key)
        if proposed != old:
            conflicts.append(key)
        if local is None:
            merged.pop(key, None)
        else:
            merged[key] = local
    # A local directory deletion also covers any newly added upstream descendants.
    # Never allow a staged file to displace local descendants or overwrite a local parent file.
    for key in sorted(list(merged), key=lambda key: (key.count("/"), key)):
        parent = key.rpartition("/")[0]
        if not parent or merged.get(parent) == DIR:
            continue
        if parent in current and current[parent] == DIR and key in current:
            # An upstream file or deletion would hide a locally preserved descendant.
            for ancestor in Path(key).parents:
                path = ancestor.as_posix()
                if path != "." and current.get(path) == DIR and merged.get(path) != DIR:
                    merged[path] = DIR
                    keep.append(path)
                    conflicts.append(path)
        else:
            merged.pop(key)
            keep.append(key)
            conflicts.append(key)
    preserved = sorted(set(keep))
    report = {"installed_version": installed_version, "source_version": _read_runtime_version(REPO_ROOT),
              "baseline_version": baseline_version, "baseline": origin, "updates": sorted(set(updates) - set(preserved)),
              "preserved": preserved, "local_deletions": [key for key in preserved if key not in current],
              "conflicts": sorted(set(conflicts))}
    return report, current, new, merged


def _overlay_local(root: Path, stage: Path, new: dict, merged: dict) -> None:
    for key in sorted(new, key=lambda key: -key.count("/")):
        if new[key] != merged.get(key) and (key not in merged or DIR in (new[key], merged[key])):
            _remove_entry(stage / key)
    for key in sorted(merged, key=lambda key: (key.count("/"), key)):
        if merged[key] == new.get(key):
            continue
        target = stage / key
        if merged[key] == DIR:
            target.mkdir(exist_ok=True)
        else:
            _ensure_writable(target)
            shutil.copy2(root / key, target)


@contextmanager
def _install_lock(root: Path):
    """Advisory process lock, released by the OS even if the installer exits abruptly."""
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".cad-operations-sync.lock"
    if os.path.lexists(lock_path) and (_is_link(lock_path) or not lock_path.is_file()):
        raise RuntimeError(f"Invalid install lock: {lock_path}")
    with lock_path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Another skill sync is running for {root}") from exc
        yield


def _destination_roots(roots: list[Path]) -> list[Path]:
    source = REPO_ROOT.resolve()
    staged_sources = [source / folder for folder in (
        "companion-skills", "references", "agents", "examples", "assets/showcase",
        "runtime/cad-2d-skill/src/cad_skill_core/web_assets",
    )]
    targets = []
    for path in roots:
        raw = Path(path).expanduser().absolute()
        # Inspect the original path before resolve() erases links and Windows junctions.
        for part in (*reversed(raw.parents), raw):
            if os.path.lexists(part) and _is_link(part):
                raise ValueError(f"Linked skill destination component: {part}")
        resolved = raw.resolve()
        if resolved not in targets:
            targets.append(resolved)
    for root in targets:
        if (source.is_relative_to(root) or any(root.is_relative_to(p) for p in staged_sources)
                or any(ancestor in targets or os.path.lexists(ancestor / MANIFEST) for ancestor in root.parents)):
            raise ValueError(f"Skill destination overlaps a source or installed tree: {root}")
    return targets


def _broken_links(root: Path, names: list[str]) -> dict[str, set[str]]:
    return {
        name: {message.replace(str(root), "<root>") for message in verify_no_broken_markdown_links(root / name)}
        for name in names if (root / name).is_dir() and not _is_link(root / name)
    }


def _prepare_upgrade(root: Path, stage: Path, names: list[str]):
    for name, broken in _broken_links(stage, names).items():
        if broken:
            raise RuntimeError(f"Broken links in staged skill {name}: {sorted(broken)}")
    staged_skill_mds = [p for p in stage.rglob("SKILL.md") if p.is_file()]
    if len(staged_skill_mds) != len(names):
        raise RuntimeError(f"Expected {len(names)} SKILL.md files in staging, got {len(staged_skill_mds)}")
    plan, current, new, merged = _make_plan(root, stage, names)
    _overlay_local(root, stage, new, merged)
    if _inventory(stage, names) != merged:
        raise RuntimeError("Local skill files changed while staging; retry sync.")
    staged_broken = _broken_links(stage, names) if plan["preserved"] else {}
    if any(staged_broken.values()):
        previous = _broken_links(root, names)
        for name, broken in staged_broken.items():
            introduced = broken - previous.get(name, set())
            if introduced:
                raise RuntimeError(f"Upgrade would introduce a broken link in {name}: {sorted(introduced)}")
        plan["preserved_link_issues"] = sorted(msg for problems in staged_broken.values() for msg in problems)
    return plan, current, new, merged, staged_broken


def report_skill_roots(roots: list[Path]) -> dict:
    """Compute a plan using temporary source staging only; never create or modify a destination."""
    reports = {}
    for root in _destination_roots(roots):
        with _temporary_tree() as temp:
            stage = Path(temp)
            names = _stage_skills(REPO_ROOT, stage)
            reports[str(root)] = _prepare_upgrade(_win_long_path(root, tree=True), stage, names)[0]
    return reports


def sync_global_skill_roots(
    roots: list[Path],
    *,
    copy_function: CopyFn = shutil.copy2,
    post_swap_validator: Callable[[Path], None] | None = None,
    plans: dict | None = None,
) -> dict[str, list[str]]:
    """Atomically stage, link-verify, and swap the 10 CAD skills into each target host root."""
    installed: dict[str, list[str]] = {}
    for root in _destination_roots(roots):
        fs_root = _win_long_path(root, tree=True)
        with _install_lock(fs_root):
            names, plan = _install_root(root, copy_function, post_swap_validator)
            installed[str(root)] = names
            if plans is not None:
                plans[str(root)] = plan
    return installed


def _install_root(root: Path, copy_function: CopyFn, post_swap_validator: Callable[[Path], None] | None):
    # Keep the public, normalized destination for validators and reporting. Only the
    # filesystem operations need a Windows extended path prefix.
    public_root = root
    root = _win_long_path(root, tree=True)
    token = uuid.uuid4().hex[:6]
    stage_dir = root / f".stg-{token}"
    backup_dir = root / f".bak-{token}"
    published_ok = False
    rollback_verified = False

    # Never clean up an unrelated directory when a staging name already exists.
    stage_dir.mkdir(parents=True, exist_ok=False)
    try:
        # 1. Stage router + 9 flat companions in same-volume temporary directory first
        expected_names = _stage_skills(REPO_ROOT, stage_dir, copy_function)

        # 2. Use exactly the same validation as the read-only report.
        previous_manifest = _manifest_bytes(root)
        plan, current, new, merged, staged_broken = _prepare_upgrade(root, stage_dir, expected_names)
        (stage_dir / MANIFEST).write_text(json.dumps({
            "schema": 1, "version": plan["source_version"], "entries": new,
            "local_overrides": {key: merged.get(key) for key in plan["preserved"]},
        }, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        staged_manifest = _manifest_bytes(stage_dir)
        if _inventory(root, expected_names) != current or _manifest_bytes(root) != previous_manifest:
            raise RuntimeError("Local skill files changed while staging; retry sync.")
        if merged == current and staged_manifest == previous_manifest:
            if post_swap_validator is not None:
                post_swap_validator(public_root)
            return expected_names, plan
        swap_names = [*expected_names, MANIFEST]

        # 3. Record pre-existing live entries BEFORE touching disk so rollback is 100% disk-driven
        #    (zero interrupt window between `os.replace(live_fs, bak_fs)` and in-memory bookkeeping!)
        backup_dir.mkdir(parents=True, exist_ok=False)
        preexisting_modes: dict[str, int | None] = {}
        for name in swap_names:
            live_fs_pre = _entry_fs_path(root / name)
            if os.path.lexists(live_fs_pre):
                mode_pre: int | None = None
                if not live_fs_pre.is_symlink() and live_fs_pre.is_dir():
                    try:
                        mode_pre = live_fs_pre.stat().st_mode
                    except OSError:
                        mode_pre = None
                preexisting_modes[name] = mode_pre

        try:
            for name in swap_names:
                live_path = root / name
                bak_path = backup_dir / name
                staged_path = stage_dir / name
                live_fs = _entry_fs_path(live_path)
                bak_fs = _entry_fs_path(bak_path)
                staged_fs = _entry_fs_path(staged_path)
                if os.path.lexists(live_fs):
                    try:
                        os.replace(live_fs, bak_fs)
                    except PermissionError:
                        if not live_fs.is_symlink() and live_fs.is_dir():
                            cur_mode = preexisting_modes.get(name) or live_fs.stat().st_mode
                            preexisting_modes[name] = cur_mode
                            os.chmod(live_fs, cur_mode | 0o700)
                            os.replace(live_fs, bak_fs)
                        else:
                            raise
                if os.path.lexists(staged_fs):
                    os.replace(staged_fs, live_fs)

            if _inventory(backup_dir, expected_names) != current or _manifest_bytes(backup_dir) != previous_manifest:
                raise RuntimeError("Local skill files changed before publication; restoring them.")
            # Validate published bytes, allowing pre-existing local deletions and custom Markdown.
            if _inventory(root, expected_names) != merged or _manifest_bytes(root) != staged_manifest:
                raise RuntimeError("Installed files differ from the verified staging tree.")
            for name in expected_names:
                broken_live = {
                    message.replace(str(public_root), "<root>")
                    for message in verify_no_broken_markdown_links(public_root / name)
                } - staged_broken.get(name, set())
                if broken_live:
                    raise RuntimeError(f"Broken links in installed skill {root / name}: {broken_live}")
            if post_swap_validator is not None:
                post_swap_validator(public_root)
            published_ok = True
        except BaseException:
            all_restored = True
            # Inspect actual disk state in `backup_dir` and `root` across all `expected_names` + any backup entries
            bak_on_disk = (
                {p.name for p in backup_dir.iterdir()}
                if os.path.lexists(_entry_fs_path(backup_dir)) and backup_dir.is_dir()
                else set()
            )
            rollback_names = list(dict.fromkeys([*reversed(swap_names), *sorted(bak_on_disk)]))
            for name in rollback_names:
                live_path = root / name
                bak_path = backup_dir / name
                live_fs = _entry_fs_path(live_path)
                bak_fs = _entry_fs_path(bak_path)
                if os.path.lexists(bak_fs):
                    if os.path.lexists(live_fs):
                        try:
                            _remove_entry(live_path)
                        except OSError:
                            all_restored = False
                    if not os.path.lexists(live_fs):
                        try:
                            os.replace(bak_fs, live_fs)
                            saved_mode = preexisting_modes.get(name)
                            if saved_mode is not None and not live_fs.is_symlink():
                                os.chmod(live_fs, saved_mode)
                        except OSError:
                            all_restored = False
                elif preexisting_modes.get(name) is not None and os.path.lexists(live_fs) and not _is_link(live_fs):
                    # Permission retry may have changed the mode before the backup move failed.
                    try:
                        os.chmod(live_fs, preexisting_modes[name])
                    except OSError:
                        all_restored = False
                elif name not in preexisting_modes:
                    # Newly staged skill that did not exist prior to sync -> remove cleanly
                    if os.path.lexists(live_fs):
                        try:
                            _remove_entry(live_path)
                        except OSError:
                            all_restored = False
                        if os.path.lexists(live_fs):
                            all_restored = False

            # Strict post-rollback verification: every pre-existing entry must exist in `root` and `backup_dir` must be empty
            for orig_name in preexisting_modes:
                if not os.path.lexists(_entry_fs_path(root / orig_name)):
                    all_restored = False
            try:
                if os.path.lexists(_entry_fs_path(backup_dir)) and any(backup_dir.iterdir()):
                    all_restored = False
            except OSError:
                all_restored = False
            rollback_verified = all_restored
            raise
        return expected_names, plan
    finally:
        _rmtree_readonly_safe(stage_dir, ignore_errors=True)
        if published_ok or rollback_verified:
            _rmtree_readonly_safe(backup_dir, ignore_errors=True)




def default_skill_roots(home: Path, configured: str = "") -> list[Path]:
    """Use the same two effective host roots as the per-user Windows installer."""
    codex = Path(configured) if configured.strip() else home / ".codex"
    if not codex.is_absolute() or ".." in codex.parts or (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", codex.drive)):
        raise ValueError("CODEX_HOME must be an absolute local directory")
    roots = list(dict.fromkeys((home / ".agents" / "skills", codex / "skills")))
    if len(roots) == 2 and (roots[0].is_relative_to(roots[1]) or roots[1].is_relative_to(roots[0])):
        raise ValueError("Host skill roots cannot be nested")
    return roots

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
        help="Install the ten skills into ~/.agents/skills and CODEX_HOME/skills (default ~/.codex/skills).",
    )
    parser.add_argument(
        "--dest",
        dest="dest_roots",
        action="append",
        type=Path,
        default=None,
        help="Install flat-rewritten cad-operations + 9 companion skills into one or more custom directories (e.g. .agents/skills).",
    )
    parser.add_argument("--report", "--dry-run", action="store_true",
                        help="Report installed/source versions, pending upgrades and preserved paths without writing to destinations.")
    args = parser.parse_args(argv)
    target_roots = []
    if args.sync_global or (args.report and not args.dest_roots):
        target_roots = default_skill_roots(Path.home(), os.environ.get("CODEX_HOME", ""))
    if args.report:
        roots = list(args.dest_roots or [])
        if args.sync_global or not roots:
            roots.extend(target_roots)
        print(json.dumps({"roots": report_skill_roots(roots)}, ensure_ascii=False, indent=2))
        return 0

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

    plans = {}
    if args.sync_global:
        report["global_synced"] = sync_global_skill_roots(target_roots, plans=plans)
    if args.dest_roots:
        report["dest_synced"] = sync_global_skill_roots(list(args.dest_roots), plans=plans)
    if plans:
        report["roots"] = plans

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
