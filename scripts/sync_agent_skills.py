"""Synchronize CAD Operations router & 8 companion skills from this single Git source of truth.

1. Always mirrors `companion-skills/` and `runtime/cad-2d-skill/knowledge/` into
   `runtime/cad-2d-skill/src/cad_skill_core/web_assets/` so wheel builds and HTTP
   `/companion-skills/*` stay 100% aligned.
2. When `--global` is passed, also synchronizes `cad-operations` (with `references/`,
   `companion-skills/`, `examples/`) and all 8 companion skills into `~/.agents/skills`
   (Antigravity / universal agent skills) and `~/.codex/skills` (if `~/.codex` exists),
   eliminating multi-copy version drift and broken `../cad-operations/references/` links.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANIONS_SRC = REPO_ROOT / "companion-skills"
KNOWLEDGE_SRC = REPO_ROOT / "runtime" / "cad-2d-skill" / "knowledge"
WEB_ASSETS_ROOT = REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets"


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


def sync_in_repo_bundles() -> list[str]:
    updated: list[str] = []
    docs_comp_dst = WEB_ASSETS_ROOT / "docs_bundle" / "companion-skills"
    _copy_tree_clean(COMPANIONS_SRC, docs_comp_dst)
    updated.append(str(docs_comp_dst.relative_to(REPO_ROOT)))

    know_dst = WEB_ASSETS_ROOT / "knowledge"
    _copy_tree_clean(KNOWLEDGE_SRC, know_dst)
    updated.append(str(know_dst.relative_to(REPO_ROOT)))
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
    _copy_tree_clean(COMPANIONS_SRC, router_dst / "companion-skills", include_agents_meta=True)
    # Write a lightweight provenance manifest so installed copies declare exact version & repo path
    (router_dst / "skill-version.json").write_text(
        json.dumps(
            {
                "name": "cad-operations",
                "version": "2.16.0",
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
        _install_router_skill(root)
        names.append("cad-operations")
        for comp in companion_dirs:
            _copy_tree_clean(comp, root / comp.name, include_agents_meta=True)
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
