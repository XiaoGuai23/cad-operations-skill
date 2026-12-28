"""Offline Windows deployment checks. No GUI, COM, user profile or network access."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "The installer uses Windows locking")
class InstallationTests(unittest.TestCase):
    def setUp(self):
        recipe = Path(__file__).resolve().parents[1] / "install.py"
        spec = importlib.util.spec_from_file_location("cad_install_test", recipe)
        self.m = m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        temp = tempfile.TemporaryDirectory(prefix="cad-setup-test-")
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        m.APP = home / "CAD-Skill"
        m.ID = "r123456789abc"
        m.BUNDLE = m.APP / "v" / m.ID
        m.BUNDLE.mkdir(parents=True)
        (m.BUNDLE / "launcher.exe").write_bytes(b"new launcher placeholder")
        (m.BUNDLE / "Welcome.txt").write_text("Welcome", encoding="utf8")
        self.root = home / ".codex/skills"
        (self.root / "cad-operations").mkdir(parents=True)
        self.roots = {"app": m.APP, "codex": self.root}
        self.guide = "cad-operations/SKILL.md"
        self.file = self.root / self.guide
        packaged = m.BUNDLE / "skills" / self.guide
        packaged.parent.mkdir(parents=True)
        packaged.write_bytes(b"New guide")
        self.new = {"schema": 1, "version": "2.17.3", "bundle_id": "CAD-Skill-2.17.3-Win64",
                    "entries": {"cad-operations": "directory", self.guide: m.sha(b"New guide")},
                    "local_overrides": {}}
        self.old = {"schema": 1, "version": "2.16.1", "entries": {
            "cad-operations": "directory", self.guide: m.sha(b"Old guide")}}
        self.file.write_bytes(b"Old guide")
        self.write_old()
        self.conflicts = []

    def write_old(self):
        (self.root / self.m.MANIFEST).write_bytes(self.m.encoded(self.old))

    def changes(self, legacy=None):
        return self.m.changes_for_skills("codex", self.root, self.new, legacy or {}, self.conflicts)

    def fake_old_runtime(self, version="2.16.1"):
        m = self.m
        previous = "r111111111111"
        settings = {"product": m.LEGACY_PRODUCT, "version": version, "active": previous,
                    "files": {"cad-skill.exe": m.sha(b"previous"), "mcp-example.json": m.sha(b"example")}}
        (m.APP / "cad-skill.exe").write_bytes(b"previous")
        (m.APP / "active.txt").write_bytes((previous+"\n").encode())
        (m.APP / m.STATE).write_bytes(m.encoded(settings))

    def test_upgrade_and_explicit_restore_keep_unmanaged_files(self):
        m = self.m
        self.fake_old_runtime()
        custom = m.APP / "mcp-example.json"
        custom.write_bytes(b"private routing")
        untouched = self.root / "cad-operations/notes.txt"
        untouched.write_bytes(b"personal")
        changes = self.changes() + m.program_changes(self.new, self.conflicts)
        hist = m.make_backup(self.roots, changes, self.conflicts)
        m.commit(self.roots, changes)
        self.assertEqual(self.file.read_bytes(), b"New guide")
        self.assertNotEqual(m.load(m.APP / m.STATE)["product"], m.LEGACY_PRODUCT)
        self.assertIn(("app", "mcp-example.json"), self.conflicts)
        self.assertEqual(custom.read_bytes(), b"private routing")
        m.restore(self.roots, self.new["entries"], hist.name, ask=False)
        self.assertEqual(m.load(m.APP / m.STATE)["product"], m.LEGACY_PRODUCT)
        self.assertEqual(self.file.read_bytes(), b"Old guide")
        self.assertEqual(untouched.read_bytes(), b"personal")
        self.assertEqual(custom.read_bytes(), b"private routing")

    def test_preserve_local_router_across_two_updates(self):
        m = self.m
        self.file.write_bytes(b"Custom guidance")
        m.commit(self.roots, self.changes())
        self.assertEqual(self.file.read_bytes(), b"Custom guidance")
        self.assertIn(("codex", self.guide), self.conflicts)
        self.conflicts.clear()
        # An explicitly preserved override takes precedence over migration fingerprints.
        self.assertEqual(self.changes({self.guide: [m.sha(b"Custom guidance")]}), [])
        self.assertIn(("codex", self.guide), self.conflicts)

    def test_upgrade_from_2172_preserves_preexisting_gear_guide_and_warns(self):
        m = self.m
        self.old["version"] = "2.17.2"
        self.write_old()
        folder = "cad-operations/references"
        name = folder + "/gear-sections.md"
        local = self.root / name
        source = m.BUNDLE / "skills" / name
        local.parent.mkdir()
        source.parent.mkdir()
        local.write_bytes(b"Workshop gear notes")
        source.write_bytes(b"New gear rules")
        self.new["entries"].update({folder: "directory", name: m.sha(source.read_bytes())})
        with patch("builtins.print") as log:
            changes = self.changes()
        self.assertIn(("codex", name), self.conflicts)
        log.assert_any_call("MERGE", "齿轮剖视", local, "参考新版", source, flush=True)
        history = m.make_backup(self.roots, changes, self.conflicts)
        m.commit(self.roots, changes)
        self.assertEqual(local.read_bytes(), b"Workshop gear notes")
        self.assertEqual(m.load(self.root/m.MANIFEST)["local_overrides"][name], m.sha(local.read_bytes()))
        m.restore(self.roots, self.new["entries"], history.name, ask=False)
        self.assertEqual(m.load(self.root/m.MANIFEST), self.old)
        self.assertEqual(local.read_bytes(), b"Workshop gear notes")

    def test_legacy_no_manifest_updates_only_known_content(self):
        m = self.m
        (self.root / m.MANIFEST).unlink()
        expected = {self.guide: [m.sha(b"Old guide")]}
        self.assertTrue(any(c[1] == self.guide for c in self.changes(expected)))
        self.file.write_bytes(b"Old guide plus manual changes")
        self.assertFalse(any(c[1] == self.guide for c in self.changes(expected)))

    def test_no_downgrade_of_newer_skill_or_runtime(self):
        self.old["version"] = "2.100.0"
        self.write_old()
        with self.assertRaisesRegex(RuntimeError, "未降级"):
            self.changes()
        self.fake_old_runtime("3.0.0")
        with self.assertRaisesRegex(RuntimeError, "未降级"):
            self.m.program_changes(self.new, [])
        self.assertEqual(self.file.read_bytes(), b"Old guide")

    def test_no_downgrade_of_unmanaged_newer_skill(self):
        m = self.m
        (self.root / m.MANIFEST).unlink()
        (self.root / "cad-operations/skill-version.json").write_bytes(
            m.encoded({"name": "cad-operations", "version": "3.0.0"}))
        with self.assertRaisesRegex(RuntimeError, "未降级"):
            self.changes()
        self.assertEqual(self.file.read_bytes(), b"Old guide")

    def test_newer_metadata_with_stale_manifest_prevents_downgrade(self):
        m = self.m
        version = self.root / "cad-operations/skill-version.json"
        version.write_bytes(m.encoded({"name":"cad-operations", "version":"2.20.0"}))
        with self.assertRaisesRegex(RuntimeError, "未降级"):
            self.changes()
        self.assertEqual(self.file.read_bytes(), b"Old guide")
        self.assertEqual(m.load(version)["version"],"2.20.0")

    def test_nested_host_roots_are_rejected_before_installing(self):
        m = self.m
        home = self.root.parents[1]
        with patch.object(Path,"home",return_value=home):
            with patch.dict(os.environ,CODEX_HOME=str(home/".agents/skills/nested")):
                with self.assertRaisesRegex(RuntimeError,"不能相互嵌套"):
                    m.get_roots()
            with patch.dict(os.environ,CODEX_HOME=str(home/".agents")):
                self.assertEqual(set(m.get_roots()),{"app","codex"})
            with patch.dict(os.environ,CODEX_HOME=str(home/"alternate")):
                self.assertEqual(m.get_roots()["codex"],home/"alternate/skills")

    def test_preserved_companion_is_also_a_guide(self):
        rel="cad-2d-geometry/SKILL.md"
        routes=self.m.guides({**self.new["entries"],rel:"digest","cad-operations/notes.md":"digest"})
        self.assertEqual(routes[rel],"cad-2d-geometry")
        self.assertEqual(routes[self.guide],"主技能")
        self.assertNotIn("cad-operations/notes.md",routes)

    def test_program_collision_is_not_overwritten(self):
        m = self.m
        target = m.APP / "cad-skill.exe"
        target.write_bytes(b"other program")
        with self.assertRaisesRegex(RuntimeError, "同名文件"):
            m.program_changes(self.new, [])
        self.assertEqual(target.read_bytes(), b"other program")
        self.fake_old_runtime()
        target.write_bytes(b"changed after installation")
        with self.assertRaisesRegex(RuntimeError, "未覆盖"):
            m.program_changes(self.new, [])
        self.assertEqual(target.read_bytes(), b"changed after installation")

    def test_different_app_state_is_not_adopted(self):
        m = self.m
        (m.APP / m.STATE).write_text('{"product":"Unrelated"}', encoding="ascii")
        with self.assertRaisesRegex(RuntimeError, "其他软件"):
            m.program_changes(self.new, [])

    def test_incomplete_manifest_is_rejected_before_changing_skills(self):
        (self.root / self.m.MANIFEST).write_text('{"schema":1,"entries":{}}', encoding="ascii")
        with self.assertRaisesRegex(RuntimeError, "清单格式"):
            self.changes()
        self.assertEqual(self.file.read_bytes(), b"Old guide")

    def test_bad_and_ambiguous_manifest_entries_do_not_overwrite_custom_files(self):
        m = self.m
        manifest=self.root / m.MANIFEST
        self.file.write_bytes(b"Local instructions")
        for name,value in [(self.guide,"invalid"),("cad-operations/../escape","directory"),
                           ("cad-operations/skill.md",m.sha(b"Other case"))]:
            with self.subTest(name=name):
                index={**self.old,"entries":{**self.old["entries"],name:value}}
                manifest.write_bytes(m.encoded(index))
                with self.assertRaisesRegex(RuntimeError, "清单格式"):
                    self.changes()
        duplicate=m.encoded(self.old).replace(b'"schema": 1',b'"schema": 1, "schema": 1')
        manifest.write_bytes(duplicate)
        with self.assertRaisesRegex(RuntimeError, "清单格式"):
            self.changes()
        self.assertEqual(self.file.read_bytes(), b"Local instructions")

    def test_explicit_deletion_is_preserved_while_missing_managed_file_can_be_repaired(self):
        self.file.unlink()
        changes=self.changes()
        self.assertTrue(any(item[1]==self.guide for item in changes))
        self.old["local_overrides"]={self.guide:None}
        self.write_old()
        changes=self.changes()
        self.assertFalse(any(item[1]==self.guide for item in changes))
        self.assertIn(("codex", self.guide),self.conflicts)
        self.m.commit(self.roots,changes)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.m.load(self.root/self.m.MANIFEST)["local_overrides"],{self.guide:None})

    def test_commit_rolls_back_on_concurrent_edit(self):
        m = self.m
        changes = self.changes()
        other = self.root / m.MANIFEST
        other.write_bytes(b"saved by another process")
        with self.assertRaisesRegex(RuntimeError, "其他程序修改"):
            m.commit(self.roots, changes)
        self.assertEqual(self.file.read_bytes(), b"Old guide")
        self.assertEqual(other.read_bytes(), b"saved by another process")

    def test_restore_refuses_post_install_edits(self):
        m = self.m
        changes = self.changes()
        history = m.make_backup(self.roots, changes, [])
        m.commit(self.roots, changes)
        self.file.write_bytes(b"personal change after installation")
        with self.assertRaisesRegex(RuntimeError, "文件有变化"):
            m.restore(self.roots, self.new["entries"], history.name, ask=False)
        self.assertEqual(self.file.read_bytes(), b"personal change after installation")
        self.assertEqual(json.loads((self.root / m.MANIFEST).read_bytes()), self.new)


    def test_repair_global_preserves_user_and_override(self):
        m=self.m
        home=self.root.parent
        base=home/"AGENTS.md"
        base.write_bytes(b"normal")
        override=home/"AGENTS.override.md"
        original=b"\xef\xbb\xbfworkshop\r\n"
        override.write_bytes(original)
        changes=m.global_change(home)
        roots={**self.roots,"global":home}
        hist=m.make_backup(roots,changes,[])
        m.commit(roots,changes)
        self.assertTrue(override.read_bytes().startswith(original))
        self.assertEqual(base.read_bytes(),b"normal")
        self.assertEqual(m.global_change(home),[])
        m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual(override.read_bytes(),original)

    def test_repair_global_invalid_markers(self):
        m=self.m
        guide=self.root.parent/"AGENTS.md"
        guide.write_text(m.BEGIN+"\nkeep",encoding="utf8")
        with self.assertRaises(RuntimeError):
            m.global_change(guide.parent)

    def test_repair_retire_verified_entries_only(self):
        m=self.m
        data=b"---\nname: cad-operations\n---\nold guide"
        for alias,version in (("copy", "2.16.1"),("future","99.0.0"),("unknown",None)):
            folder=self.root/alias
            folder.mkdir()
            (folder/"SKILL.md").write_bytes(data)
            if version:
                (folder/"skill-version.json").write_bytes(m.encoded(dict(name="cad-operations",
                    version=version,source_repository="https://github.com/XiaoGuai23/cad-operations-skill")))
        notes=[]
        changes=m.duplicate_changes("codex",self.root,self.new,{},notes)
        self.assertEqual(changes,[("codex","copy/SKILL.md",data,None)])
        self.assertEqual(len(notes),2)
        hist=m.make_backup(self.roots,changes,[])
        m.commit(self.roots,changes)
        self.assertFalse((self.root/"copy/SKILL.md").exists())
        m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual((self.root/"copy/SKILL.md").read_bytes(),data)

    def test_repair_path_boundaries(self):
        for rel in ("../SKILL.md","C:/SKILL.md","cad-operations/SKILL.md",
                    "nested/a/SKILL.md","NUL/SKILL.md","copy/.env"):
            self.assertFalse(self.m.duplicate_rel(rel,self.new["entries"]))

    def test_repair_conflict_rolls_back_both(self):
        m=self.m
        folder=self.root/"old"
        folder.mkdir()
        entry=folder/"SKILL.md"
        entry.write_bytes(b"original")
        roots={**self.roots,"global":self.root.parent}
        changes=[("codex","old/SKILL.md",b"original",None)]+m.global_change(roots["global"])
        (roots["global"]/"AGENTS.md").write_bytes(b"concurrent changes")
        with self.assertRaises(RuntimeError):
            m.commit(roots,changes)
        self.assertEqual(entry.read_bytes(),b"original")
        self.assertEqual((roots["global"]/"AGENTS.md").read_bytes(),b"concurrent changes")

if __name__ == "__main__":
    unittest.main()
