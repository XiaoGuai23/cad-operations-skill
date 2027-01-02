"""Offline Windows deployment checks. No GUI, COM, user profile or network access."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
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
        self.new = {"schema": 1, "version": "2.18.1", "bundle_id": "CAD-Skill-2.18.1-Win64",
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

    def fake_old_runtime(self, version="2.16.1", *, sw1=False):
        m = self.m
        previous = "r111111111111"
        legacy = version == "2.16.1"
        dual = m.release(version) >= (2, 17, 6)
        programs = list(m.PROGRAMS[:4])
        if sw1 or not legacy:
            programs.append("CAD SolidWorks.exe")
        if dual:
            programs.append("CAD Shell.exe")
        manifest = {"version": version}
        if not legacy:
            manifest["bundle_id"] = f"CAD-Skill-{version}-Win64"
        settings = {**manifest, "product": m.LEGACY_PRODUCT if legacy else m.PRODUCT, "active": previous,
                    "files": {"mcp-example.json": m.sha(b"example")}}
        for name in programs:
            (m.APP / name).write_bytes(b"previous")
            settings["files"][name] = m.sha(b"previous")
        (m.APP / "active.txt").write_bytes((previous+"\n").encode())
        (m.APP / m.STATE).write_bytes(m.encoded(settings))
        folder=m.APP/"v"/previous
        names = ["py/python.exe", "py/python312.dll", "py/python312.zip", "py/python312._pth",
                 "launcher.exe", "install.py", "studio.py", "py/pkgs/cad_skill_core/__init__.py",
                 "py/pkgs/cad_skill_core/__main__.py", "py/pkgs/cad_skill_core/cli.py",
                 f"py/pkgs/cad_operations_skill-{version}.dist-info/METADATA",
                 "skills/cad-operations/scripts/cad_cn.py" if legacy else "py/pkgs/cad_skill_core/cad_cn.py",
                 "dwg/dwg2dxf.exe", "dwg/dxf2dwg.exe", "dwg/dwgread.exe", "dwg/libredwg-0.dll",
                 "dwg/libiconv-2.dll", "dwg/libpcre2-8-0.dll", "dwg/libpcre2-16-0.dll"]
        if sw1 or not legacy:
            names.append("sw-bridge.exe")
        if dual:
            names.extend(["client_bindings.py", "shortcut_bindings.py", "path_diagnostics.py",
                          "dwg/dwgwrite.exe", "acadsharp/cad-convert.exe"])
        for name in names:
            path=folder/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(b"previous")
        (folder/"skills.json").write_bytes(m.encoded(manifest))
        return folder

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

    def test_wrong_profile_stops_install_and_restore_before_bindings(self):
        m=self.m
        self.runtime_fixture()
        links=m.helper("shortcut_bindings")
        home=m.APP.parent/"current user"
        other=m.APP.parent/"unexpected user"
        expected={links._PROFILE:home,links._LOCAL_APP_DATA:m.APP.parent}
        for action in ([],["--restore","20240101-100000-abcdef12"]):
            for user,local in ((other,m.APP.parent),(home,other)):
                with self.subTest(action=action,user=user,local=local), \
                        patch.dict(os.environ,USERPROFILE=str(user),LOCALAPPDATA=str(local),
                                   CAD_SKILL_SANDBOX="0",CODEX_HOME=""), \
                        patch.object(links,"_known",side_effect=expected.get), \
                        patch.object(m.sys,"argv",["install.py",*action]), \
                        patch.object(m,"binding_targets",side_effect=AssertionError("wrong profile")), \
                        self.assertRaisesRegex(RuntimeError,"USERPROFILE|LOCALAPPDATA"):
                    m.main()
        self.assertFalse(other.exists())
        self.assertFalse((m.APP/".cad-install.lock").exists())

    def test_redirected_local_data_and_custom_codex_home_are_valid(self):
        m=self.m
        links=m.helper("shortcut_bindings")
        home=m.APP.parent/"当前用户"
        custom=m.APP.parent/"other codex"
        expected={links._PROFILE:home,links._LOCAL_APP_DATA:m.APP.parent}
        with patch.dict(os.environ,USERPROFILE=str(home),LOCALAPPDATA=str(m.APP.parent),
                        CODEX_HOME=str(custom),CAD_SKILL_SANDBOX="0"), \
                patch.object(links,"_known",side_effect=expected.get):
            m.validate_write_profile()
            self.assertEqual(m.get_roots(),{"app":m.APP,"codex":custom/"skills","agents":home/".agents/skills"})

    def test_sandbox_writes_require_self_contained_marked_profile(self):
        m=self.m
        links=m.helper("shortcut_bindings")
        home=m.APP.parent
        marker=home/".cad-test"
        with patch.object(m,"APP",home/"LocalAppData/CAD-Skill"), \
                patch.dict(os.environ,USERPROFILE=str(home),LOCALAPPDATA=str(home/"LocalAppData"),
                           APPDATA=str(home/"AppData"),CODEX_HOME=str(home/".codex"),CAD_SKILL_SANDBOX="1"), \
                patch.object(links,"_known",side_effect=AssertionError("accessed Windows profile")):
            with self.assertRaises(RuntimeError):
                m.validate_write_profile()
            marker.write_bytes(b"isolated")
            m.validate_write_profile()
            for key in ("CODEX_HOME","APPDATA","LOCALAPPDATA","USERPROFILE"):
                with self.subTest(key=key),patch.dict(os.environ,{key:str(home/"outside")}), \
                        self.assertRaises(RuntimeError):
                    m.validate_write_profile()

    def test_doctor_reports_partial_converter_even_if_all_names_are_present(self):
        caps={key:{"read":True,"write":True} for key in ("libredwg","libredwg-alt","acadsharp")}
        conversion={"ready":True,"available_engines":list(caps),"offline_engines":caps}
        self.assertIsNone(self.m.conversion_issue(conversion))
        for engine,directions in caps.items():
            for direction in ("read","write"):
                with self.subTest(engine=engine,direction=direction),patch.dict(directions,{direction:False}):
                    self.assertEqual(self.m.conversion_issue(conversion),"CONVERSION_DEGRADED")
        self.assertEqual(self.m.conversion_issue({**conversion,"ready":False}),"CONVERSION_UNAVAILABLE")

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

    def test_reject_damaged_old_runtime_before_switch(self):
        m=self.m
        old=self.fake_old_runtime("2.17.5")
        changes=self.changes()+m.program_changes(self.new,[])
        hist=m.make_backup(self.roots,changes,[])
        m.commit(self.roots,changes)
        for rel in ("py/python312._pth", "dwg/dwg2dxf.exe", "dwg/dxf2dwg.exe", "dwg/libredwg-0.dll",
                    "py/pkgs/cad_skill_core/cli.py", "py/pkgs/cad_skill_core/cad_cn.py", "studio.py"):
            path=old/rel
            original=path.read_bytes()
            for data in (None,b"changed after upgrade"):
                with self.subTest(rel=rel,data=data):
                    if data is None:path.unlink()
                    else:path.write_bytes(data)
                    with self.assertRaisesRegex(RuntimeError,"原运行目录"):
                        m.restore(self.roots,self.new["entries"],hist.name,ask=False)
                    self.assertEqual((m.APP/"active.txt").read_text().strip(),m.ID)
                    self.assertEqual(self.file.read_bytes(),b"New guide")
                    self.assertFalse((hist/"restored.txt").exists())
                    path.write_bytes(original)
        m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual((m.APP/"active.txt").read_text().strip(),old.name)

    def test_repair_missing_activation_never_restores_unusable_installation(self):
        m=self.m
        for rel in ("active.txt", *m.PROGRAMS[:5], "dwg/dwg2dxf.exe", "dwg/dxf2dwg.exe"):
            with self.subTest(rel=rel):
                # Isolate each simulated upgrade without changing the test's skill directory.
                with patch.object(m,"APP",m.APP.parent/("broken-"+Path(rel).name)):
                    m.APP.mkdir()
                    roots={**self.roots,"app":m.APP}
                    old=self.fake_old_runtime("2.17.5")
                    ((old if "/" in rel else m.APP)/rel).unlink()
                    changes=m.program_changes(self.new,[])
                    hist=m.make_backup(roots,changes,[])
                    m.commit(roots,changes)
                    with self.assertRaisesRegex(RuntimeError,"原运行目录"):
                        m.restore(roots,self.new["entries"],hist.name,ask=False)
                    self.assertEqual(m.load(m.APP/m.STATE)["active"],m.ID)
                    self.assertEqual((m.APP/"active.txt").read_text().strip(),m.ID)
                    self.assertTrue(all((m.APP/name).read_bytes()==b"new launcher placeholder" for name in m.PROGRAMS))
                    self.assertFalse((hist/"restored.txt").exists())

    def test_first_install_can_be_undone(self):
        m=self.m
        changes=m.program_changes(self.new,[])
        hist=m.make_backup(self.roots,changes,[])
        m.commit(self.roots,changes)
        m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertFalse(any((m.APP/name).exists() for name in m.OWNED))
        self.assertTrue((hist/"restored.txt").is_file())

    def test_reject_corruption_predating_the_upgrade_of_a_known_release(self):
        m=self.m
        old=self.fake_old_runtime("2.17.5")
        files=sorted(p.relative_to(old).as_posix() for p in old.rglob("*") if p.is_file())
        index="\n".join(m.sha((old/rel).read_bytes())+" "+rel for rel in files)
        m.PRIOR_BOOTSTRAPS[m.sha(b"previous")]=m.sha(index.encode("ascii"))
        self.assertEqual(sorted(m.prior_runtime({})),files)
        (old/"dwg/dxf2dwg.exe").write_bytes(b"corrupt before backup")
        changes=m.program_changes(self.new,[])
        hist=m.make_backup(self.roots,changes,[])
        self.assertIsNone(m.load(hist/"records.json")["prior_runtime"])
        m.commit(self.roots,changes)
        with self.assertRaisesRegex(RuntimeError,"原运行目录"):
            m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual(m.load(m.APP/m.STATE)["active"],m.ID)
        self.assertFalse((hist/"restored.txt").exists())

    def test_dual_engine_cli_damage_before_upgrade_cannot_be_restored(self):
        m=self.m
        old=self.fake_old_runtime("2.18.1")
        hashes=m.prior_runtime({})
        self.assertEqual(len(hashes),17)
        index="\n".join(hashes[name]+" "+name for name in sorted(hashes))
        m.PRIOR_BOOTSTRAPS[m.sha(b"previous")]=m.sha(index.encode("ascii"))
        (old/"dwg/dwg2dxf.exe").unlink()
        self.assertEqual(m.prior_runtime({}),hashes)  # An optional converter may be missing.
        (old/"py/pkgs/cad_skill_core/cli.py").write_bytes(b"damaged before backup")
        with self.assertRaisesRegex(RuntimeError,"与已发布版本不一致"):
            m.prior_runtime({})
        changes=m.program_changes(self.new,[])
        hist=m.make_backup(self.roots,changes,[])
        self.assertIsNone(m.load(hist/"records.json")["prior_runtime"])
        m.commit(self.roots,changes)
        with self.assertRaisesRegex(RuntimeError,"原运行目录"):
            m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual(m.load(m.APP/m.STATE)["active"],m.ID)

    def test_sld_repair_requires_the_launchers_manifest_but_not_kernels(self):
        m=self.m
        old=self.fake_old_runtime("2.18.2")
        record="licenses/SLD/build.json"
        for root in (old,m.BUNDLE):
            (root/record).parent.mkdir(parents=True)
            (root/record).write_bytes(b"manifest from the same build")
        (m.BUNDLE/"launcher.exe").write_bytes((old/"launcher.exe").read_bytes())
        self.assertIn(record,m.prior_runtime({}))
        (old/record).write_bytes(b"corrupt before repair")
        with self.assertRaisesRegex(RuntimeError,"单线图组件清单"):
            m.prior_runtime({})
        (old/record).unlink()
        with self.assertRaises(FileNotFoundError):
            m.prior_runtime({})

    def test_recheck_after_confirmation_and_before_issuing_receipt(self):
        m=self.m
        old=self.fake_old_runtime("2.17.5")
        reader=old/"dwg/dwg2dxf.exe"
        changes=self.changes()+m.program_changes(self.new,[])
        hist=m.make_backup(self.roots,changes,[])
        m.commit(self.roots,changes)
        def confirm(prompt):
            reader.unlink()
            return "YES"
        with patch("builtins.input",side_effect=confirm),patch.object(m,"commit") as commit:
            with self.assertRaisesRegex(RuntimeError,"原运行目录"):
                m.restore(self.roots,self.new["entries"],hist.name)
            commit.assert_not_called()
        reader.write_bytes(b"previous")
        swap=m.swap
        def interrupted(path,data,**kwargs):
            swap(path,data,**kwargs)
            if path==m.APP/"active.txt" and data.strip()==old.name.encode():
                reader.unlink()
        with patch.object(m,"swap",side_effect=interrupted),self.assertRaisesRegex(RuntimeError,"原运行目录"):
            m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertEqual(m.load(m.APP/m.STATE)["active"],m.ID)
        self.assertEqual((m.APP/"active.txt").read_text().strip(),m.ID)
        self.assertEqual(self.file.read_bytes(),b"New guide")
        self.assertFalse((hist/"restored.txt").exists())

    def test_same_release_repair_cannot_delete_the_only_stable_launcher(self):
        m=self.m
        m.commit(self.roots,m.program_changes(self.new,[]))
        path=m.APP/"cad-skill.exe"
        path.unlink()
        changes=m.program_changes(self.new,[])
        self.assertEqual([rel for _,rel,_,_ in changes],["cad-skill.exe"])
        hist=m.make_backup(self.roots,changes,[])
        m.commit(self.roots,changes)
        with self.assertRaisesRegex(RuntimeError,"原运行目录"):
            m.restore(self.roots,self.new["entries"],hist.name,ask=False)
        self.assertTrue(path.is_file())
        self.assertFalse((hist/"restored.txt").exists())

    def test_restore_sw1_and_dual_engine_releases(self):
        m=self.m
        for version in ("2.16.1","2.17.6","2.18.0","2.18.1"):
            with self.subTest(version=version),patch.object(m,"APP",m.APP.parent/version):
                m.APP.mkdir()
                roots={**self.roots,"app":m.APP}
                old=self.fake_old_runtime(version,sw1=True)
                if version in ("2.17.6","2.18.0","2.18.1"):
                    (old/"dwg/dwg2dxf.exe").unlink()  # Alternate reader still works.
                changes=m.program_changes(self.new,[])
                hist=m.make_backup(roots,changes,[])
                m.commit(roots,changes)
                m.restore(roots,self.new["entries"],hist.name,ask=False)
                self.assertEqual((m.APP/"active.txt").read_text().strip(),old.name)
                self.assertEqual((m.APP/"CAD SolidWorks.exe").read_bytes(),b"previous")
                self.assertEqual((m.APP/"CAD Shell.exe").is_file(),version in ("2.17.6","2.18.0","2.18.1"))

    def test_restore_unrelated_desktop_redirection(self):
        m=self.m
        changes=self.changes()
        before=dict(self.roots,**{"bind-desktop_studio":m.APP.parent/"unmodified-old"})
        hist=m.make_backup(before,changes,[])
        self.assertNotIn("bind-desktop_studio",m.load(hist/"records.json")["roots"])
        m.commit(before,changes)
        after=dict(self.roots,**{"bind-desktop_studio":m.APP.parent/"unmodified-new"})
        m.restore(after,self.new["entries"],hist.name,ask=False)
        self.assertEqual(self.file.read_bytes(),b"Old guide")

    def test_read_only_registration_and_unmanaged_delivery(self):
        m=self.m
        m.commit(self.roots,self.changes())
        registrations,diffs=m.registrations(self.roots,self.new)
        self.assertFalse(diffs)
        self.assertTrue(registrations["codex"]["manifest_matches"])
        self.assertEqual(registrations["codex"]["cad-delivery-copy"],"absent")
        other=self.root/m.DELIVERY_GUIDE
        other.parent.mkdir()
        data=b"my old/portable/LocalAppData/CAD-Skill folder"
        other.write_bytes(data)
        self.file.write_bytes(b"modified route")
        self.write_old()
        registrations,diffs=m.registrations(self.roots,self.new)
        self.assertFalse(registrations["codex"]["manifest_matches"])
        self.assertEqual(registrations["codex"]["cad-delivery-copy"],"legacy_fallback")
        self.assertEqual(registrations["codex"]["skills"]["cad-operations"],"different")
        self.assertEqual([p["file"] for p in diffs],[str(self.file)])
        self.assertEqual(other.read_bytes(),data)

    def test_portable_diagnostic_distinguishes_explicit_entry_from_path_fallback(self):
        m=self.m
        other=self.root/m.DELIVERY_GUIDE
        other.parent.mkdir(parents=True,exist_ok=True)
        guide=b'& "E:/portable/CAD-Skill/cad-skill.exe" --runtime-info'
        other.write_bytes(guide)
        self.assertEqual(m.delivery_route(self.root),"review")
        self.assertEqual(other.read_bytes(),guide)
        other.write_bytes(guide+b"\nGet-Command cad-skill")
        self.assertEqual(m.delivery_route(self.root),"legacy_fallback")

    def runtime_fixture(self):
        """A local metadata/launcher snapshot and an in-memory stand-in for private Python."""
        m=self.m
        manifest={**self.new,"entries":{**self.new["entries"],**dict.fromkeys(m.ROUTES,"0"*64)}}
        (m.BUNDLE/"skills.json").write_bytes(m.encoded(manifest))
        m.commit(self.roots,m.program_changes(manifest,[]))
        exe=m.BUNDLE/"py/python.exe"
        pkgs=exe.parent/"pkgs"
        core=pkgs/"cad_skill_core/__init__.py"
        meta=pkgs/"cad_operations_skill-2.18.1.dist-info/METADATA"
        for path,data in ((exe,b"interpreter"),(core,b"# stand-in"),(meta,
                          b"Metadata-Version: 2.1\nName: cad-operations-skill\nVersion: 2.18.1\n")):
            path=m.io_path(path)
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(data)
        process=SimpleNamespace(
            argv=["install.py","--runtime-info"],executable=str(exe),_base_executable=str(exe),
            path=[str(exe.parent),str(pkgs)],flags=SimpleNamespace(isolated=1,no_user_site=1,ignore_environment=1))
        module=SimpleNamespace(__file__=str(core),__version__="2.18.1",__spec__=SimpleNamespace(origin=str(core)))
        return process,module,m.io_path(meta)

    def test_runtime_info_reads_only_this_bundle(self):
        m=self.m
        process,module,_=self.runtime_fixture()
        output=io.StringIO()
        def snapshot():
            return {p:p.read_bytes() for p in m.io_path(m.APP.parent).rglob("*") if p.is_file()}
        before=snapshot()
        blocked=AssertionError("Runtime-only mode consulted a host or started a subprocess")
        with patch.object(m,"sys",process), patch.dict(sys.modules,{"cad_skill_core":module}), \
                patch.object(sys,"stdout",output), patch.object(m,"helper",side_effect=blocked), \
                patch.object(m,"get_roots",side_effect=blocked), patch.object(m,"binding_targets",side_effect=blocked), \
                patch.object(m,"registrations",side_effect=blocked), patch.object(m,"path_resolution",side_effect=blocked), \
                patch.object(m.subprocess,"run",side_effect=blocked), patch.object(Path,"home",side_effect=blocked):
            m.main()
        self.assertEqual(before,snapshot())
        self.assertTrue(output.getvalue().isascii())
        self.assertEqual(len(output.getvalue().splitlines()),1)
        self.assertEqual(json.loads(output.getvalue()),{
            "bundle_id":self.new["bundle_id"],"version":"2.18.1","active":m.ID,"runtime":str(m.BUNDLE),
            "command":str(m.APP/"cad-skill.exe"),"python":process.executable,"python_isolated":True,
            "core":module.__file__})

    def sld_fixture(self):
        m=self.m
        recipe=Path(m.__file__).with_name("build_sld_kernels.py")
        spec=importlib.util.spec_from_file_location("sld_test_builder",recipe)
        builder=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        package=m.BUNDLE/"py/pkgs/cad_skill_core/electrical"
        notices=m.BUNDLE/"licenses/SLD"
        package.mkdir(parents=True)
        notices.mkdir(parents=True)
        files={n+".pyd":package/(n+".pyd") for n in builder.KERNELS}
        files.update({"licenses/"+n+".txt":notices/(n+".txt") for n in builder.NOTICES})
        for key,target in files.items():
            target.write_bytes(key.encode("ascii"))
        metadata={"compiler":builder.WHEEL,"sha256":builder.WHEEL_SHA256,
                  "sources":{n+".cpp":m.sha((builder.SOURCES/(n+".cpp")).read_bytes()) for n in builder.KERNELS},
                  "outputs":{key:m.sha(path.read_bytes()) for key,path in files.items()}}
        record=notices/"build.json"
        record.write_bytes(m.encoded(metadata))
        return files,record,metadata

    def test_sld_diagnostics_recheck_both_optional_modules_and_notices(self):
        m=self.m
        files,_,_=self.sld_fixture()
        with patch.object(m.subprocess,"run",side_effect=AssertionError("diagnostic ran code")):
            good=m.sld_integrity()
            self.assertTrue(good["metadata_valid"] and good["notices_valid"])
            self.assertEqual(good["modules"],{"_sld_ascii":True,"_sld_graph":True})
            self.assertFalse(good["import_checked"])
            for name in good["modules"]:
                path=files[name+".pyd"]
                before=path.read_bytes()
                for damaged in (None,b"x"*len(before)):
                    if damaged is None:
                        path.unlink()
                    else:
                        path.write_bytes(damaged)
                    report=m.sld_integrity()
                    self.assertEqual(report["modules"],{**good["modules"],name:False})
                    self.assertTrue(report["python_fallback_supported"])
                path.write_bytes(before)
                self.assertEqual(m.sld_integrity(),good)
            files["licenses/libcxx.txt"].unlink()
            self.assertFalse(m.sld_integrity()["notices_valid"])

    def test_sld_diagnostics_reject_wrong_or_unreadable_metadata(self):
        m=self.m
        _,record,data=self.sld_fixture()
        bad=[b"{",b" " * 65537,b'{"compiler":0,"compiler":1}',b"null"]
        for field,value in (("sha256","a"*64),("compiler","other"),("sources",{}),
                            ("outputs",{**data["outputs"],"../unsafe":"a"*64}),
                            ("outputs",{**data["outputs"],"_sld_ascii.pyd":None})):
            bad.append(m.encoded({**data,field:value}))
        for raw in bad:
            record.write_bytes(raw)
            info=m.sld_integrity()
            self.assertFalse(info["metadata_valid"])
            self.assertTrue(all(value is None for value in info["modules"].values()))
        record.unlink()
        self.assertFalse(m.sld_integrity()["metadata_valid"])

    def test_sld_smoke_checks_installed_binaries_and_source_before_probe(self):
        m=self.m
        self.runtime_fixture()
        files,record,metadata=self.sld_fixture()
        spec=importlib.util.spec_from_file_location("sld_test_smoke",Path(m.__file__).with_name("smoke.py"))
        smoke=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        self.assertEqual(len(m.PRIOR_BOOTSTRAPS),len(smoke.PREVIOUS))
        exe=m.BUNDLE/"py/python.exe"
        info={"active":m.ID,"runtime":str(m.BUNDLE),"python":str(exe),"sld_acceleration":m.sld_integrity()}
        with patch.object(m.subprocess,"run") as run:
            smoke.check_sld(m.APP,info)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][0],str(exe))
            run.reset_mock()
            with self.assertRaisesRegex(RuntimeError,"another runtime"):
                smoke.check_sld(m.APP,{**info,"python":str(m.APP/"external.exe")})
            for filename in ("_sld_ascii.pyd","_sld_graph.pyd","licenses/Zig.txt"):
                path=files[filename]
                before=path.read_bytes()
                path.write_bytes(b"changed after diagnostic")
                with self.assertRaisesRegex(RuntimeError,"Installed SLD"):
                    smoke.check_sld(m.APP,info)
                path.write_bytes(before)
            key="_sld_graph.cpp"
            metadata["sources"][key]="a"*64
            record.write_bytes(m.encoded(metadata))
            with self.assertRaisesRegex(RuntimeError,"SLD sources"):
                smoke.check_sld(m.APP,info)
            run.assert_not_called()

    def test_runtime_info_rejects_version_path_and_launcher_mismatch(self):
        m=self.m
        process,module,meta=self.runtime_fixture()
        with patch.object(m,"sys",process), patch.dict(sys.modules,{"cad_skill_core":module}), \
                patch.object(m,"get_roots",side_effect=AssertionError("user roots")):
            for target,key,value in ((module,"__version__","2.17.5"),
                                     (module,"__file__",str(m.APP/"other/__init__.py")),
                                     (module.__spec__,"origin",str(m.APP/"other/__init__.py")),
                                     (process,"executable",str(m.APP/"other/python.exe"))):
                with self.subTest(key=key), patch.object(target,key,value), self.assertRaises(RuntimeError):
                    m.main()
            for path in (meta,m.APP/"cad-skill.exe",m.APP/"cad-cn.exe",m.APP/"python-cad.exe",m.APP/"active.txt"):
                with self.subTest(file=path.name):
                    before=path.read_bytes()
                    path.write_bytes(b"Version: 2.17.5\n")
                    try:
                        with self.assertRaises(RuntimeError):
                            m.main()
                    finally:
                        path.write_bytes(before)

    def test_probe_cannot_follow_python_launcher_override(self):
        m=self.m
        exe=m.BUNDLE/"py/python.exe"
        process=SimpleNamespace(
            executable=str(exe),_base_executable=str(exe),path=[str(exe.parent),str(exe.parent/"pkgs")],
            flags=SimpleNamespace(isolated=1,no_user_site=1,ignore_environment=1))
        with patch.object(m,"sys",process):
            self.assertEqual(m.private_python(),exe)
            process.executable=str(m.APP/"obsolete/python.exe")
            with patch.object(m.subprocess,"run") as run, self.assertRaisesRegex(RuntimeError,"解释器"):
                m.probe("2.18.1")
            run.assert_not_called()
            process.executable=str(exe)
            process.path.append(str(m.APP/"obsolete/pkgs"))
            with self.assertRaisesRegex(RuntimeError,"解释器"):
                m.private_python()
        injected=dict.fromkeys(("__PYVENV_LAUNCHER__","PYTHONHOME","VIRTUAL_ENV","VIRTUAL_ENV_PROMPT",
                                "CONDA_PREFIX","CAD_SKILL_PARENT_PATH"),"unused")
        with patch.dict(os.environ,injected,clear=True):
            self.assertEqual(m.isolated_environment(),{})
            self.assertEqual(dict(os.environ),injected)

    def test_source_sync_consults_same_codex_root(self):
        m=self.m
        src=Path(m.__file__).resolve().parents[1]/"sync_agent_skills.py"
        spec=importlib.util.spec_from_file_location("cad_sync_roots",src)
        sync=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        home=self.root.parents[1]
        for configured in ("",str(home/"other codex"),str(home/".agents")):
            with patch.object(Path,"home",return_value=home),patch.dict(os.environ,CODEX_HOME=configured):
                roots=m.get_roots()
                self.assertEqual(set(sync.default_skill_roots(home,configured)),set(roots.values())-{m.APP})
        for configured in ("relative",str(home/".agents/skills/nested")):
            with self.assertRaises(ValueError):sync.default_skill_roots(home,configured)

    def test_long_path_rw_restore_and_compare_before_replace(self):
        m=self.m
        folder=self.root/("深目录"*48)/("y"*98)
        path=folder/"config.toml"
        self.assertGreater(len(str(path)),259)
        self.assertTrue(str(m.io_path(path)).startswith("\\\\?\\"))
        try:
            m.swap(path,b"original")
            m.swap(path,b"new",keep_acl=True,expected=b"original")
            with self.assertRaisesRegex(RuntimeError,"其他程序修改"):
                m.swap(path,b"wrong",keep_acl=True,expected=b"original")
            self.assertEqual(m.get(path),b"new")
            m.swap(path,b"original",keep_acl=True,expected=b"new")
            self.assertEqual(m.get(path),b"original")
        finally:
            m.io_path(path).unlink(missing_ok=True)
            for parent in (folder,folder.parent):
                if m.io_path(parent).exists():m.io_path(parent).rmdir()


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

    def test_user_save_while_flushing_is_not_overwritten(self):
        m = self.m
        guide = self.root.parent/"AGENTS.md"
        guide.write_bytes(b"original")
        changes = m.global_change(guide.parent)
        with patch.object(m.os, "fsync", side_effect=lambda _: guide.write_bytes(b"new user notes")):
            with self.assertRaisesRegex(RuntimeError, "其他程序修改"):
                m.commit({**self.roots, "global":guide.parent}, changes)
        self.assertEqual(guide.read_bytes(), b"new user notes")

    def test_unverified_roaming_does_not_bind_an_unrelated_project(self):
        m = self.m
        home = self.root.parent
        links = m.helper("shortcut_bindings")
        with patch.object(m.Path, "home", return_value=home), \
                patch.object(links, "_known", return_value=home/"Roaming"), \
                patch.object(links, "shortcut_targets", return_value={}), \
                patch.dict(m.os.environ, CAD_SKILL_SANDBOX="0", APPDATA=str(home/"project")):
            targets = m.binding_targets(self.roots)
            self.assertNotIn("claude_desktop", targets)
            self.assertIn("codex", targets)
            with patch.dict(m.os.environ, APPDATA=str(home/"Roaming")):
                self.assertEqual(m.binding_targets(self.roots)["claude_desktop"],
                                 home/"Roaming/Claude/claude_desktop_config.json")

    def test_repair_keeps_custom_text_even_inside_a_marked_paragraph(self):
        m = self.m
        guide = self.root.parent/"AGENTS.md"
        text = m.BEGIN+"\nPersonal shop calibration policy\n"+m.END
        guide.write_text(text, encoding="utf8")
        with self.assertRaises(RuntimeError):
            m.global_change(guide.parent)
        self.assertEqual(guide.read_text(encoding="utf8"), text)

    def test_preserve_customized_duplicate_even_with_version_metadata(self):
        m = self.m
        folder = self.root/"edited-copy"
        folder.mkdir()
        (folder/"SKILL.md").write_bytes(b"---\nname: cad-operations\n---\nmy edits")
        (folder/"skill-version.json").write_bytes(m.encoded(dict(
            name="cad-operations", version="2.17.5", entry_sha256=m.sha(b"unmodified guide"),
            source_repository="https://github.com/XiaoGuai23/cad-operations-skill")))
        notes = []
        self.assertEqual(m.duplicate_changes("codex", self.root, self.new, {}, notes), [])
        self.assertTrue(notes)
        # Original 2.17.5 metadata had no per-entry checksum. An untouched
        # archived template is recognizable, but editing it invalidates that match.
        (folder/"skill-version.json").write_bytes(m.encoded(dict(
            name="cad-operations", version="2.17.5", distribution="Windows x64 offline",
            source_repository="https://github.com/XiaoGuai23/cad-operations-skill")))
        original = b"---\nname: cad-operations\n---\noriginal"
        known = {self.guide: [m.sha(original)]}
        self.assertEqual(m.duplicate_changes("codex", self.root, self.new, known, []), [])
        (folder/"SKILL.md").write_bytes(original)
        self.assertEqual(m.duplicate_changes("codex", self.root, self.new, known, []),
                         [("codex","edited-copy/SKILL.md",original,None)])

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
