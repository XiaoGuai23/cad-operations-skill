"""Three-way upgrade and read-only reporting for flat agent skills."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
FONT = "cad-font-annotation/SKILL.md"


@pytest.fixture
def installer(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cad_test_sync", REPO_ROOT / "scripts/sync_agent_skills.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "source"
    files = {
        "SKILL.md": "# Router\n[Font](companion-skills/cad-font-annotation/SKILL.md)\n",
        "companion-skills/" + FONT: "# Font\n",
        "references/obsolete.md": "Old\n",
        "references/upgrade.md": "First\n",
        "references/deleted.md": "First\n",
        "runtime/cad-2d-skill/src/cad_skill_core/__init__.py": '__version__ = "1.0.0"\n',
    }
    for name, contents in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(module, "REPO_ROOT", source)
    return module, source, tmp_path / "skills"


def test_service_metadata_tracks_the_staged_runtime_on_upgrade(installer):
    sync, source, root = installer
    for version in ("1.0.0", "1.1.0"):
        init = source / "runtime/cad-2d-skill/src/cad_skill_core/__init__.py"
        init.write_text(f'__version__ = "{version}"\n', encoding="utf-8")
        sync.sync_global_skill_roots([root])
        metadata = json.loads((root / "cad-operations/skill-version.json").read_text(encoding="utf-8"))
        assert metadata["version"] == metadata["mcp_service_version"] == version


def test_clean_upgrades_conflicts_local_additions_and_deletions(installer):
    sync, source, root = installer
    assert sync.main(["--report", "--dest", str(root)]) == 0
    assert not root.exists()
    sync.sync_global_skill_roots([root])
    (root / FONT).write_bytes(b"local font rules")
    extra = root / "cad-font-annotation/custom/extra.md"
    extra.parent.mkdir()
    extra.write_bytes(b"\xff local non-UTF8 markdown")
    (root / "cad-operations/references/deleted.md").unlink()
    (source / "companion-skills" / FONT).write_bytes(b"updated upstream font")
    (source / "references/upgrade.md").write_bytes(b"updated")
    (source / "references/obsolete.md").unlink()
    (source / "references/new.md").write_bytes(b"new")
    (source / "runtime/cad-2d-skill/src/cad_skill_core/__init__.py").write_text('__version__ = "1.0.1"')
    plan = sync.report_skill_roots([root])[str(root)]
    assert (plan["installed_version"], plan["source_version"]) == ("1.0.0", "1.0.1")
    assert plan["conflicts"] == [FONT]
    assert plan["local_deletions"] == ["cad-operations/references/deleted.md"]
    assert (root / "cad-operations/references/upgrade.md").read_bytes() != b"updated"
    plans = {}
    sync.sync_global_skill_roots([root], plans=plans)
    assert plans[str(root)] == plan
    assert (root / FONT).read_bytes() == b"local font rules"
    assert extra.read_bytes() == b"\xff local non-UTF8 markdown"
    refs = root / "cad-operations/references"
    assert {p.name for p in refs.iterdir()} == {"upgrade.md", "new.md"}
    assert (refs / "upgrade.md").read_bytes() == b"updated"
    manifest_bytes = (root / sync.MANIFEST).read_bytes()
    manifest_mtime = (root / sync.MANIFEST).stat().st_mtime_ns
    for _ in range(2):
        sync.sync_global_skill_roots([root], plans=plans)
        assert plans[str(root)]["updates"] == []
        assert FONT in plans[str(root)]["preserved"]
        assert (root / sync.MANIFEST).read_bytes() == manifest_bytes
        assert (root / sync.MANIFEST).stat().st_mtime_ns == manifest_mtime
        assert not (refs / "deleted.md").exists()


def test_deleted_skill_remains_deleted_through_upstream_additions(installer):
    import shutil
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    shutil.rmtree(root / "cad-font-annotation")
    (source / "companion-skills/cad-font-annotation/new.md").write_bytes(b"new")
    sync.sync_global_skill_roots([root])
    assert not (root / "cad-font-annotation").exists()
    assert "cad-font-annotation" in sync.report_skill_roots([root])[str(root)]["local_deletions"]


def test_interrupted_manifest_publish_restores_previous_version(installer, monkeypatch):
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    (root / FONT).write_bytes(b"keep this version")
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    (source / "references/upgrade.md").write_bytes(b"changed upstream")
    replace = sync.os.replace
    def fail_after_manifest_publish(src, dst):
        replace(src, dst)
        if Path(src).parent.name.startswith(".stg-") and Path(dst).name == sync.MANIFEST:
            raise KeyboardInterrupt()
    monkeypatch.setattr(sync.os, "replace", fail_after_manifest_publish)
    with pytest.raises(KeyboardInterrupt):
        sync.sync_global_skill_roots([root])
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_concurrent_installer_is_rejected(installer):
    sync, _, root = installer
    with sync._install_lock(root):
        with pytest.raises(RuntimeError, match="Another skill sync"):
            sync.sync_global_skill_roots([root])
    sync.sync_global_skill_roots([root])
    assert (root / FONT).exists()


def test_upstream_remove_and_readd_does_not_erase_local_deletion(installer):
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    rel = "cad-operations/references/deleted.md"
    (root / rel).unlink()
    sync.sync_global_skill_roots([root])
    upstream = source / "references/deleted.md"
    upstream.unlink()
    sync.sync_global_skill_roots([root])
    upstream.write_bytes(b"reintroduced")
    plan = sync.report_skill_roots([root])[str(root)]
    assert rel in plan["local_deletions"] and rel in plan["conflicts"]
    sync.sync_global_skill_roots([root])
    assert not (root / rel).exists()
    (root / rel).write_bytes(b"reintroduced")
    sync.sync_global_skill_roots([root])
    assert rel not in sync.report_skill_roots([root])[str(root)]["preserved"]


def test_keep_nested_changes_on_directory_to_file_and_reverse(installer):
    sync, source, root = installer
    nested = source / "references/deep/nested"
    nested.mkdir(parents=True)
    (nested / "local.md").write_bytes(b"upstream")
    sync.sync_global_skill_roots([root])
    refs = root / "cad-operations/references"
    (refs / "deep/nested/local.md").write_bytes(b"locally edited")
    (nested / "local.md").unlink()
    nested.rmdir()
    nested.parent.rmdir()
    nested.parent.write_bytes(b"new upstream file")
    (refs / "upgrade.md").write_bytes(b"keep my file")
    (source / "references/upgrade.md").unlink()
    (source / "references/upgrade.md/inner").mkdir(parents=True)
    (source / "references/upgrade.md/inner/doc").write_bytes(b"new")
    for _ in range(2):
        sync.sync_global_skill_roots([root])
        assert (refs / "deep/nested/local.md").read_bytes() == b"locally edited"
        assert (refs / "upgrade.md").read_bytes() == b"keep my file"


@pytest.mark.parametrize("invalid", ["shape", "version", "schema", "parent", "alias", "hash", "overrides", "partial"])
def test_invalid_manifest_never_replaces_live_entries(installer, invalid):
    sync, _, root = installer
    sync.sync_global_skill_roots([root])
    path = root / sync.MANIFEST
    data = json.loads(path.read_bytes())
    if invalid == "shape":
        data = []
    elif invalid == "version":
        data.pop("version")
    elif invalid == "schema":
        data["schema"] = True
    elif invalid == "parent":
        data["entries"]["../user"] = "directory"
    elif invalid == "alias":
        data["entries"]["cad-operations\\..\\user"] = "directory"
    elif invalid == "hash":
        data["entries"][FONT] = "unverifiable"
    elif invalid == "overrides":
        data["local_overrides"] = []
    else:
        data["entries"] = {}
    path.write_text(json.dumps(data), encoding="utf-8")
    orig = path.read_bytes()
    (root / FONT).write_bytes(b"do not replace")
    for func in (sync.report_skill_roots, sync.sync_global_skill_roots):
        with pytest.raises(RuntimeError, match="manifest"):
            func([root])
    assert path.read_bytes() == orig and (root / FONT).read_bytes() == b"do not replace"


def test_manifest_race_aborts_before_publication(installer, monkeypatch):
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    original = (root / FONT).read_bytes()
    (source / "companion-skills" / FONT).write_bytes(b"changed upstream")
    overlay = sync._overlay_local

    def concurrent_edit(*args):
        overlay(*args)
        (root / sync.MANIFEST).write_bytes(b"concurrent manifest change")

    monkeypatch.setattr(sync, "_overlay_local", concurrent_edit)
    with pytest.raises(RuntimeError, match="changed"):
        sync.sync_global_skill_roots([root])
    assert (root / sync.MANIFEST).read_bytes() == b"concurrent manifest change"
    assert (root / FONT).read_bytes() == original


def test_install_cannot_target_source_or_an_installed_subtree(installer):
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    for path in [source, source / "companion-skills", source / "references/install",
                 root / "cad-operations/references/skills", root / "cad-font-annotation"]:
        with pytest.raises(ValueError, match="destination"):
            sync.sync_global_skill_roots([path])
        assert not (path / sync.MANIFEST).exists()
        assert not (path / ".cad-operations-sync.lock").exists()


@pytest.mark.parametrize("nested", [False, True])
def test_linked_destination_cannot_redirect_an_upgrade(installer, nested):
    sync, _, root = installer
    existing = root.parent / "external"
    existing.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(existing), str(root))
    else:
        root.symlink_to(existing, target_is_directory=True)
    dest = root / "plugins" if nested else root
    for action in (sync.report_skill_roots, sync.sync_global_skill_roots):
        with pytest.raises(ValueError, match="destination"):
            action([dest])
    assert list(existing.iterdir()) == []


def test_existing_staging_directory_is_never_cleaned_on_name_collision(installer, monkeypatch):
    from types import SimpleNamespace

    sync, _, root = installer
    monkeypatch.setattr(sync.uuid, "uuid4", lambda: SimpleNamespace(hex="123456" + "0" * 26))
    collision = root / ".stg-123456"
    collision.mkdir(parents=True)
    evidence = collision / "user.txt"
    evidence.write_bytes(b"pre-existing")
    try:
        sync.sync_global_skill_roots([root])
    except FileExistsError:
        pass
    assert evidence.read_bytes() == b"pre-existing"


@pytest.mark.skipif(os.name != "nt", reason="Windows long path handling")
@pytest.mark.parametrize("long_destination", [True, False])
def test_long_windows_staging_root_preserves_full_example_tree(installer, monkeypatch, long_destination):
    sync, source, root = installer
    sample = Path("examples/public-regressions/case-03-stale-acceptance-after-edit/inputs/legacy.dxf")
    (source / sample).parent.mkdir(parents=True)
    (source / sample).write_bytes(b"sample drawing")
    deep = root.parent / ("d" * (182 - len(str(root.parent))))
    deep.mkdir()
    if long_destination:
        root = deep / "skills"
    else:
        monkeypatch.setattr(sync.tempfile, "tempdir", str(deep))
    plan = sync.report_skill_roots([root])
    assert "cad-operations/" + sample.as_posix() in plan[str(root)]["updates"]
    assert not root.exists()
    sync.sync_global_skill_roots([root])
    assert sync._fs_path(root / "cad-operations" / sample).read_bytes() == b"sample drawing"
    assert not sync.report_skill_roots([root])[str(root)]["updates"]


def test_local_deletion_cannot_silently_break_new_managed_link(installer):
    sync, source, root = installer
    sync.sync_global_skill_roots([root])
    (root / "cad-operations/references/deleted.md").unlink()
    (source / "references/upgrade.md").write_text("[new reference](deleted.md)", encoding="utf-8")
    old = (root / "cad-operations/references/upgrade.md").read_bytes()
    for func in (sync.report_skill_roots, sync.sync_global_skill_roots):
        with pytest.raises(RuntimeError, match="broken link"):
            func([root])
    assert (root / "cad-operations/references/upgrade.md").read_bytes() == old


def test_unverified_legacy_preserves_unknown_bytes_and_missing_files(installer):
    sync, _, root = installer
    (root / "cad-operations").mkdir(parents=True)
    (root / "cad-operations/skill-version.json").write_text(json.dumps({"version": "unknown"}))
    (root / "cad-font-annotation").mkdir()
    (root / FONT).write_bytes(b"legacy local edit")
    plan = sync.report_skill_roots([root])[str(root)]
    assert plan["baseline"] == "unverified_legacy"
    sync.sync_global_skill_roots([root])
    assert (root / FONT).read_bytes() == b"legacy local edit"
    assert not (root / "cad-operations/references/deleted.md").exists()

@pytest.mark.parametrize("legacy_service", [None, "2.1.0", "1.9.1"])
def test_tagged_legacy_upgrade_proves_managed_bytes_before_replacing(installer, legacy_service):
    import subprocess
    sync, source, root = installer
    for name in ("agents", "assets/showcase", "examples"):
        folder = source / name
        folder.mkdir(parents=True)
        (folder / "sample.txt").write_text("sample", encoding="utf-8")
    def git(*args):
        subprocess.run(["git", "-C", str(source), *args], capture_output=True, check=True)
    if legacy_service:
        (source / "scripts").mkdir()
        (source / "scripts/sync_agent_skills.py").write_text(
            'meta = {"mcp_service_version": "2.1.0"}\nraise RuntimeError("never execute tagged code")\n',
            encoding="utf-8",
        )
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", "release")
    git("tag", "v1.0.0")
    sync._stage_skills(source, root)
    meta = "cad-operations/skill-version.json"
    if legacy_service:
        original = json.loads((root / meta).read_text(encoding="utf-8"))
        original["mcp_service_version"] = legacy_service
        (root / meta).write_text(json.dumps(original, indent=2, ensure_ascii=False), encoding="utf-8")
    (source / "runtime/cad-2d-skill/src/cad_skill_core/__init__.py").write_text(
        '__version__ = "1.1.0"\n', encoding="utf-8",
    )
    (root / FONT).write_bytes(b"my local font")
    (root / "cad-operations/references/deleted.md").unlink()
    (source / "companion-skills" / FONT).write_bytes(b"upstream font")
    (source / "references/upgrade.md").write_bytes(b"next release")
    plan = sync.report_skill_roots([root])[str(root)]
    assert plan["baseline"] == "git_tag_v1.0.0"
    local_edit = legacy_service == "1.9.1"
    assert set(plan["conflicts"]) == ({FONT, meta} if local_edit else {FONT})
    sync.sync_global_skill_roots([root])
    installed = json.loads((root / meta).read_text(encoding="utf-8"))
    assert installed["mcp_service_version"] == (legacy_service if local_edit else "1.1.0")
    assert (root / FONT).read_bytes() == b"my local font"
    assert (root / "cad-operations/references/upgrade.md").read_bytes() == b"next release"
    assert not (root / "cad-operations/references/deleted.md").exists()
