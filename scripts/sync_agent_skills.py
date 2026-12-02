"""Synchronize CAD Operations router & 8 companion skills from this single Git source of truth.

1. Always mirrors `companion-skills/`, `runtime/cad-2d-skill/knowledge/`, and standalone
   industry generator scripts (`make_main_sld.py`, `audit_sld.py`, `generate_pavement_cad_ezdxf.py`)
   into `runtime/cad-2d-skill/src/cad_skill_core/web_assets/` so wheel builds and HTTP
   `/companion-skills/*` stay 100% aligned and CWD-independent.
2. When `--global` is passed, also synchronizes `cad-operations` (with `references/`,
   `companion-skills/`, `examples/`) and all 8 flat companion skills into `~/.agents/skills`
   (Antigravity / universal agent skills) and `~/.codex/skills` (if `~/.codex` exists),
   automatically rewriting `../../references/` and `../../examples/` in flattened companion
   skills to `../cad-operations/references/` and `../cad-operations/examples/`, and verifying
   zero broken relative Markdown links across all installed skills.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANIONS_SRC = REPO_ROOT / "companion-skills"
KNOWLEDGE_SRC = REPO_ROOT / "runtime" / "cad-2d-skill" / "knowledge"
WEB_ASSETS_ROOT = REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets"
BUNDLED_SCRIPTS = (
    "make_main_sld.py",
    "audit_sld.py",
    "generate_pavement_cad_ezdxf.py",
)

_MD_REL_LINK_RE = re.compile(r"\]\((?P<target>[^)#\s]+)(?:#[^)]*)?\)")


def _copy_tree_clean(src: Path, dst: Path, *, include_agents_meta: bool = False) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    ignored = ["__pycache__", "*.pyc", ".DS_Store"]
    if not include_agents_meta:
        ignored.append("agents")
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(*ignored),
    )


def _rewrite_flat_companion_paths(comp_dst: Path) -> None:
    """Rewrite two-level repo Markdown link targets (`](../../references/`, `](../../examples/`) to sibling `](../cad-operations/...`."""
    for md_file in comp_dst.rglob("*.md"):
        rel_depth = len(md_file.relative_to(comp_dst).parts) - 1
        up_prefix = "../" * (rel_depth + 1) + "cad-operations/"
        repo_up_prefix = "../" * (rel_depth + 2)
        txt = md_file.read_text(encoding="utf-8")
        updated = txt.replace(f"]({repo_up_prefix}references/", f"]({up_prefix}references/")
        updated = updated.replace(f"]({repo_up_prefix}examples/", f"]({up_prefix}examples/")
        if updated != txt:
            md_file.write_text(updated, encoding="utf-8")


def verify_no_broken_markdown_links(skill_root: Path) -> list[str]:
    """Return a list of broken relative Markdown file links under `skill_root`."""
    broken: list[str] = []
    for md_file in sorted(skill_root.rglob("*.md")):
        txt = md_file.read_text(encoding="utf-8")
        # Ignore fenced code blocks so illustrative snippets don't false-trigger
        stripped = re.sub(r"```.*?```", "", txt, flags=re.DOTALL)
        for m in _MD_REL_LINK_RE.finditer(stripped):
            target = m.group("target").strip()
            if not target or "://" in target or target.startswith(("mailto:", "#")):
                continue
            resolved = (md_file.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{md_file}: broken link -> {target} (resolved: {resolved})")
    return broken


def sync_in_repo_bundles() -> list[str]:
    updated: list[str] = []
    docs_comp_dst = WEB_ASSETS_ROOT / "docs_bundle" / "companion-skills"
    _copy_tree_clean(COMPANIONS_SRC, docs_comp_dst)
    updated.append(str(docs_comp_dst.relative_to(REPO_ROOT)))

    know_dst = WEB_ASSETS_ROOT / "knowledge"
    _copy_tree_clean(KNOWLEDGE_SRC, know_dst)
    updated.append(str(know_dst.relative_to(REPO_ROOT)))

    scripts_dst = WEB_ASSETS_ROOT / "scripts_bundle"
    if scripts_dst.exists():
        shutil.rmtree(scripts_dst)
    scripts_dst.mkdir(parents=True, exist_ok=True)
    for sname in BUNDLED_SCRIPTS:
        src_s = REPO_ROOT / "scripts" / sname
        if src_s.is_file():
            shutil.copy2(src_s, scripts_dst / sname)
    updated.append(str(scripts_dst.relative_to(REPO_ROOT)))
    return updated


def _install_router_skill(dst_root: Path) -> Path:
    router_dst = dst_root / "cad-operations"
    if router_dst.exists():
        shutil.rmtree(router_dst)
    router_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "SKILL.md", router_dst / "SKILL.md")
    if (REPO_ROOT / "agents").is_dir():
        _copy_tree_clean(REPO_ROOT / "agents", router_dst / "agents", include_agents_meta=True)
    _copy_tree_clean(REPO_ROOT / "references", router_dst / "references")
    if (REPO_ROOT / "examples").is_dir():
        _copy_tree_clean(REPO_ROOT / "examples", router_dst / "examples")
    _copy_tree_clean(COMPANIONS_SRC, router_dst / "companion-skills", include_agents_meta=True)
    (router_dst / "skill-version.json").write_text(
        json.dumps(
            {
                "name": "cad-operations",
                "version": "2.14.1",
                "source_repository": str(REPO_ROOT),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return router_dst


def sync_global_skill_roots(roots: list[Path]) -> dict[str, list[str]]:
    installed: dict[str, list[str]] = {}
    companion_dirs = sorted(p for p in COMPANIONS_SRC.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
        names: list[str] = []
        router_dir = _install_router_skill(root)
        names.append("cad-operations")
        broken_router = verify_no_broken_markdown_links(router_dir)
        if broken_router:
            raise RuntimeError(f"Broken links in installed router skill {router_dir}: {broken_router}")
        for comp in companion_dirs:
            comp_dst = root / comp.name
            _copy_tree_clean(comp, comp_dst, include_agents_meta=True)
            _rewrite_flat_companion_paths(comp_dst)
            broken_comp = verify_no_broken_markdown_links(comp_dst)
            if broken_comp:
                raise RuntimeError(f"Broken links in installed companion skill {comp_dst}: {broken_comp}")
            names.append(comp.name)
        installed[str(root)] = names
    return installed


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync CAD skills in-repo and optionally into global agent roots.")
    parser.add_argument(
        "--global",
        dest="sync_global",
        action="store_true",
        help="Also install cad-operations + all 8 companion skills into ~/.agents/skills and ~/.codex/skills.",
    )
    args = parser.parse_args()

    repo_synced = sync_in_repo_bundles()
    report: dict[str, object] = {"in_repo_synced": repo_synced}

    if args.sync_global:
        home = Path.home()
        target_roots = [home / ".agents" / "skills"]
        if (home / ".codex").exists():
            target_roots.append(home / ".codex" / "skills")
        report["global_synced"] = sync_global_skill_roots(target_roots)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
