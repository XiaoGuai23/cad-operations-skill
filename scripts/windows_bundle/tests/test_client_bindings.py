"""Offline MCP binding checks using synthetic data, no real user files or clients."""
from __future__ import annotations

from codecs import BOM_UTF8
import importlib.util
import json
from pathlib import Path, PureWindowsPath
import tomllib
import unittest
from unittest.mock import patch

module = Path(__file__).resolve().parents[1] / "client_bindings.py"
spec = importlib.util.spec_from_file_location("cad_mcp_bind_test", module)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
APP = PureWindowsPath("C:/Test User/机械 软件/CAD-Skill")
COMMAND = str(APP / "cad-skill.exe")
QUOTED = json.dumps(COMMAND, ensure_ascii=False)
ARGS = ["mcp-stdio", "--workspace", r"C:\车间 A\项目", "--read-only", "--compact-tools"]


def entry(command="cad-skill", args=ARGS, **extra):
    return {"command": command, "args": args, **extra}


def encode(servers, **other):
    return json.dumps({"mcpServers": servers, **other}, ensure_ascii=False, indent=2).encode()


class BindingTests(unittest.TestCase):
    def plan(self, key, data, state, app=APP):
        with patch.object(Path, "open", side_effect=AssertionError("unexpected profile access")):
            result, note = client.plan_client(key, data, app)
        self.assertEqual(note.partition(" ")[0], state, note)
        for secret in ("private-example", "车间", "Test User"):
            self.assertNotIn(secret, note)
        self.assertEqual(result == data, state != "UPDATED")
        return result, note

    def test_fixed_user_scope_uses_selected_codex_home(self):
        home = PureWindowsPath("C:/Demo")
        codex = home / "profiles" / "active"
        roaming = home / "appdata" / "Roaming"
        self.assertEqual(client.client_targets(home, codex, roaming), {
            "codex": codex / "config.toml",
            "claude_code": home / ".claude.json",
            "claude_desktop": roaming / "Claude" / "claude_desktop_config.json",
            "cursor": home / ".cursor" / "mcp.json",
        })

    def test_codex_crlf_bom_comments_workspace_and_identical_values(self):
        old = r"D:\Program Files\CAD-Skill\cad-skill.exe"
        text = "\r\n".join([
            "# command = '" + old + "'",
            '[unrelated]',
            "command = '" + old + "'",
            '[mcp_servers.cad]',
            "command   = '" + old + "'   # ignored",
            "args = [",
            '  "mcp-stdio", "--workspace", \'C:\\车间 A\\项目\',',
            '  "--read-only", "--domain=mechanical", "--allow-tool", "cad_review",',
            ']',
            "startup_timeout_sec = 30",
            '[mcp_servers.external]',
            "command = '" + old + "'",
            'args = ["another-tool"]',
        ])
        result, _ = self.plan("codex", BOM_UTF8 + text.encode(), "UPDATED")
        expected = text.replace("command   = '" + old + "'", "command   = '" + COMMAND + "'")
        self.assertEqual(result, BOM_UTF8 + expected.encode())
        self.assertEqual(tomllib.loads(result.decode("utf-8-sig"))["mcp_servers"]["cad"]["args"][:3], ARGS[:3])
        self.plan("codex", result, "CURRENT")

    def test_codex_inline_dotted_and_embedded_quotes(self):
        forms = [
            '[mcp_servers."cad-operations-skill"]\n"command" = %s\nargs=["mcp-stdio"]',
            "[mcp_servers]\n'cad_operations' = { 'command' = %s, args = ['mcp-stdio'] }",
            "mcp_servers.cad.command=%s\nmcp_servers.cad.args=['mcp-stdio']",
        ]
        for form in forms:
            for cmd in ('"D:\\Old CAD\\cad-skill.exe"', "'cad-skill'", '"' + COMMAND + '"'):
                with self.subTest(form=form, cmd=cmd):
                    patched, _ = self.plan("codex", (form % json.dumps(cmd)).encode(), "UPDATED")
                    self.assertEqual(patched, (form % QUOTED).encode())
                    self.plan("codex", patched, "CURRENT")

    def test_apostrophe_in_target_switches_only_toml_literal(self):
        app = PureWindowsPath("C:/O'Brien/CAD-Skill")
        raw = b"[mcp_servers.cad]\ncommand='cad-skill' # local\nargs=['mcp-stdio']"
        result, _ = self.plan("codex", raw, "UPDATED", app)
        self.assertEqual(tomllib.loads(result.decode())["mcp_servers"]["cad"]["command"],
                         str(app / "cad-skill.exe"))
        self.plan("codex", result, "CURRENT", app)

    def test_claude_and_cursor_change_only_user_command(self):
        old = r'"C:\Program Files\旧版本\cad-skill.exe"'
        for key in ("claude_desktop", "claude_code", "cursor"):
            with self.subTest(key=key):
                server = entry(old, type="stdio", env={})
                original = encode({"cad-skill": server, "external": entry("node")},
                                  auth={"private-example": old},
                                  projects={"project": {"mcpServers": {"cad": server}}})
                original = BOM_UTF8 + original.replace(b"\n", b"\r\n") + b"\r\n"
                result, note = self.plan(key, original, "UPDATED")
                self.assertEqual(result, original.replace(json.dumps(old, ensure_ascii=False).encode(),
                                                          QUOTED.encode(), 1))
                self.assertEqual("项目级" in note, key == "claude_code")
                self.plan(key, result, "REVIEW" if key == "claude_code" else "CURRENT")

    def test_project_and_profile_scopes_are_read_only(self):
        project = {"private-example": {"mcpServers": {"cad": entry()}}}
        only_project = encode({}, projects=project)
        _, note = self.plan("claude_code", only_project, "REVIEW")
        self.assertIn("项目级", note)
        self.plan("claude_code", encode({}, projects={"p": {"mcpServers": {"cad": entry(COMMAND)}}}), "SKIP")
        self.plan("claude_code", encode({}, projects={"p": {"mcpServers": {"cad": entry("foo", ["bar"])}}}), "SKIP")
        self.plan("cursor", only_project, "SKIP")
        self.plan("codex", b'[profiles.work.mcp_servers.cad]\ncommand="cad-skill"\nargs=["mcp-stdio"]', "SKIP")

    def test_cursor_jsonc_whitespace_and_non_comment_string_content(self):
        data = br'''{
            "url": "https://local.example/a/*literal*/a,}b",
            "quoted": "\"command\": \"cad-skill\"",
            // "command":"cad-skill"
            "mcpServers": {
                "cad": {
                    "command" /* note */ : "cad-skill",   // use this
                    "args": ["mcp-stdio","--domain","core",],
                }, /* "command":"cad-skill" */
            },
        }'''
        result, _ = self.plan("cursor", data, "UPDATED")
        self.assertEqual(result, data.replace(b'"cad-skill",   //', QUOTED.encode() + b",   //"))
        self.plan("cursor", result, "CURRENT")

    def test_direct_or_known_python_scripts_command_only(self):
        for cmd in ("cad-skill", "CAD-SKILL.exe", r"D:\Python312\Scripts\cad-skill.exe",
                    r"C:\Python3.12\Scripts\cad-skill.exe", "D:/Old App/CAD-Skill/cad-skill"):
            with self.subTest(cmd=cmd):
                raw = encode({"cad_2d_skill": entry(cmd, ["mcp-stdio", "--workspace=work dir"])})
                result, _ = self.plan("cursor", raw, "UPDATED")
                self.assertEqual(json.loads(result)["mcpServers"]["cad_2d_skill"]["command"], COMMAND)
        self.plan("claude_code", encode({"cad": entry(COMMAND.upper().replace("\\", "/"))}), "CURRENT")

    def test_multiple_entries_and_ambiguity(self):
        raw = encode({"cad": entry(), "cad_skill": entry(), "helper": entry("unrelated", ["version"])})
        result, _ = self.plan("claude_code", raw, "UPDATED")
        self.assertEqual(result, raw.replace(b'"command": "cad-skill"', b'"command": ' + QUOTED.encode()))
        self.plan("claude_code", result, "CURRENT")
        self.plan("claude_code", encode({"cad": entry(), "cad-skill": entry(disabled=True)}), "REVIEW")
        self.plan("claude_code", encode({"another": entry()}), "REVIEW")

    def test_ordinary_unrelated_cad_command_is_not_a_skill(self):
        for data in (entry("cad", ["serve"]), entry("cad.exe", ["mcp-stdio"]),
                     entry("custom-cad-skill.exe", ["mcp-stdio"]), {"url": "http://example.invalid"}):
            with self.subTest(data=data):
                self.plan("claude_desktop", encode({"cad": data}), "SKIP")
        self.plan("codex", b'[mcp_servers.cad]\ncommand="cad"\nargs=["serve"]', "SKIP")

    def test_missing_entry_not_created_or_registered(self):
        for key in ("claude_code", "cursor", "claude_desktop"):
            self.plan(key, b"{}", "SKIP")
            self.plan(key, encode({}), "SKIP")
        self.plan("codex", b"# private-example\n", "SKIP")
        self.plan("arbitrary", encode({"cad": entry()}), "SKIP")

    def test_virtual_env_paths_wrappers_and_custom_policies_preserved(self):
        commands = [
            r"C:\Models\.venv\Scripts\cad-skill.exe", r"C:\Anaconda3\Scripts\cad-skill.exe",
            r"C:\envs\special\cad-skill.exe", r"C:\python\clients\myenv\Scripts\cad-skill.exe",
            r".\cad-skill.exe", r"bin\cad-skill", r"D:cad-skill.exe", r"C:\folder\..\cad-skill.exe",
            r"\\server\share\cad-skill.exe", r"${workspaceFolder}\cad-skill.exe",
            r"%LOCALAPPDATA%\CAD-Skill\cad-skill.exe", r"C:\old\.\cad-skill.exe",
        ]
        configs = [entry(cmd) for cmd in commands]
        configs += [
            entry("uvx", ["--from", "old", "cad-skill", "mcp-stdio"]),
            entry("python", ["-m", "cad_skill_core.cli", "mcp-stdio"]),
            entry("cmd", ["/c", "cad-skill.exe", "mcp-stdio"]),
            entry("cad-skill.cmd"), entry("D:/legacy/cad-skill.ps1"),
            entry(env={"PRIVATE": "private-example"}), entry(autoApprove=["*"]), entry(enabled=False),
            entry(disabled=True), entry(enabled=1), entry(type="http"), entry(cwd="private-example"),
            entry(args=["mcp-stdio", "--unsafe"]), entry(args=["mcp-stdio", "--workspace"]),
            entry(args=["mcp-stdio", "--workspace", None]), entry(args="mcp-stdio"),
            entry(args=["mcp-http"]), entry(args=["other", "mcp-stdio"]),
        ]
        for i, config in enumerate(configs):
            with self.subTest(i=i):
                self.plan("cursor", encode({"cad": config}), "REVIEW")

    def test_malformed_or_duplicate_configuration_preserved_without_leaking_values(self):
        for key, payload in (
            ("claude_code", b'{"private-example":'),
            ("claude_code", b'{"mcpServers":1,"mcpServers":{}}'),
            ("claude_desktop", b'{"private-example":NaN}'),
            ("cursor", b'{"mcpServers":{"cad":{"command":"cad-skill","command":"cad-skill","args":["mcp-stdio"]}}}'),
            ("cursor", b'{"mcpServers": {,}}'),
            ("cursor", b'{"mcpServers": {"cad": {}} /* private-example'),
            ("cursor", b'{"mcpServers": []}'),
            ("cursor", b'[' * 2000 + b']' * 2000),
            ("codex", b'[mcp_servers.cad]\ncommand="private-example"\ncommand="cad-skill"'),
            ("codex", b'[mcp_servers.cad]\ncommand="private-example'),
            ("codex", b"\xff\xfeopaque"),
            ("codex", b" " * (client.MAX_CONFIG_BYTES + 1)),
        ):
            with self.subTest(key=key, start=payload[:20]):
                self.plan(key, payload, "REVIEW")

    def test_invalid_install_target_cannot_write_relative_or_remote_binding(self):
        for path in ("relative", "C:/Apps/../other", "//server/share/other"):
            self.plan("claude_code", encode({"cad": entry()}), "REVIEW", PureWindowsPath(path))

    def rollback_record(self, key, old):
        new, _ = self.plan(key, old, "UPDATED")
        plan = client.revert_plan(key, old, new, APP)
        serialized = json.dumps(plan, ensure_ascii=False)
        for secret in ("private-example", "车间", "workspace", "Test User", "mcp-stdio", "auth", "projects"):
            self.assertNotIn(secret, serialized)
        plan = json.loads(serialized)
        self.assertEqual(client.revert_client(key, new, plan, APP), old)
        return new, plan

    def test_rollback_preserves_later_formatting_and_workspace(self):
        old = r'"C:\Old CAD\cad-skill.exe"'
        for key in ("claude_desktop", "cursor", "claude_code"):
            with self.subTest(key=key):
                data = encode({"cad": entry(old), "cad-skill": entry(), "other": entry("node")},
                              auth="private-example", projects={"p": {"mcpServers": {"cad": entry(old)}}})
                new, plan = self.rollback_record(key, data)
                self.assertEqual(set(plan["commands"]), {"cad", "cad-skill"})
                latest = json.loads(new)
                latest["mcpServers"]["cad"]["args"][2] = "custom work"
                latest["mcpServers"]["other"]["command"] = "custom"
                latest["new"] = {"extra": True}
                # An editor changed the BOM, indentation, order and how Unicode is escaped.
                current = BOM_UTF8 + json.dumps(latest, sort_keys=True).encode() + b"\r\n"
                expected = current.replace(json.dumps(COMMAND).encode(), json.dumps(old).encode(), 1)
                expected = expected.replace(json.dumps(COMMAND).encode(), b'"cad-skill"', 1)
                self.assertEqual(client.revert_client(key, current, plan, APP), expected)

    def test_rollback_toml_commands_are_original_lexemes(self):
        raw = br"""[mcp_servers.cad]
command = 'D:\My CAD\cad-skill.exe'
args = ["mcp-stdio","--read-only"]
[mcp_servers.cad_skill]
command = "\u0063ad-skill"
args = ["mcp-stdio"]
[another]
token = 'private-example'
"""
        new, plan = self.rollback_record("codex", raw)
        self.assertEqual(plan["commands"]["cad_skill"], r'"\u0063ad-skill"')
        latest = new.replace(b"--read-only", b"--compact-tools").replace(b"\n", b" # edited\r\n")
        expected = raw.replace(b"--read-only", b"--compact-tools").replace(b"\n", b" # edited\r\n")
        self.assertEqual(client.revert_client("codex", latest, plan, APP), expected)

    def test_rollback_jsonc_preserves_added_comments_and_project_edits(self):
        old = b'{"mcpServers":{"cad":{"command":"cad-skill","args":["mcp-stdio"],},},}'
        new, plan = self.rollback_record("cursor", old)
        comment = b'// user preference\r\n/*"command":"cad-skill"*/ '
        self.assertEqual(client.revert_client("cursor", comment + new, plan, APP), comment + old)

    def test_rollback_rejects_changed_command_or_scope_in_any_entry(self):
        raw = encode({"cad": entry(), "cad-skill": entry("C:/Old/cad-skill.exe")})
        new, plan = self.rollback_record("claude_code", raw)
        for payload in (
            new.replace(QUOTED.encode(), b'"cad-skill"', 1),
            new.replace(QUOTED.encode(), b'"private-example"', 1),
            new.replace(b'"cad-skill":', b'"cad-operations":'),
            new.replace(b'"args":', b'"autoApprove":["*"],"args":', 1),
            new.replace(b'"args":', b'"env":{"PRIVATE":"private-example"},"args":', 1),
            new.replace(b'"args":', b'"disabled":true,"args":', 1),
            new.replace(b'"mcp-stdio"', b'"mcp-http"', 1),
            new.replace(b'"command":', b'"command":"custom","command":', 1),
            b"not JSON", b"{}", b'{"mcpServers": null}',
        ):
            with self.assertRaisesRegex(ValueError, "未还原"):
                client.revert_client("claude_code", payload, plan, APP)
        with self.assertRaisesRegex(ValueError, "未还原"):
            client.revert_client("cursor", new, plan, APP)
        with self.assertRaisesRegex(ValueError, "未还原"):
            client.revert_client("claude_code", new, plan, APP / "other")

    def test_rollback_rejects_forged_commands_even_with_recomputed_checksums(self):
        raw = encode({"cad": entry()})
        new, plan = self.rollback_record("claude_desktop", raw)
        for bad in (None, [], {}, {**plan, "schema": True}, {**plan, "checksum": "--"},
                    {**plan, "commands": {"cad": '"D:/Old/cad-skill.exe"'}},
                    {**plan, "other": "private-example"}):
            with self.assertRaisesRegex(ValueError, "未还原"):
                client.revert_client("claude_desktop", new, bad, APP)
        for value in ('"python"', '"D:/env/Scripts/cad-skill.exe"', '"private-example"',
                      '"cad-skill","env":{"extra":"private-example"}', '"cad-skill" // private-example',
                      "123", "'cad-skill'", '"cad-skill\\n--extra"', QUOTED):
            bad = client._record("claude_desktop", {"cad": value}, APP)
            with self.assertRaisesRegex(ValueError, "未还原") as caught:
                client.revert_client("claude_desktop", new, bad, APP)
            self.assertNotIn("private-example", str(caught.exception))
        toml = b"[mcp_servers.cad]\ncommand='cad-skill'\nargs=['mcp-stdio']"
        patched, _ = self.rollback_record("codex", toml)
        for value in ("'cad-skill' # private-example", "'cad-skill'\nenabled=true", "'cmd.exe'"):
            bad = client._record("codex", {"cad": value}, APP)
            with self.assertRaisesRegex(ValueError, "未还原"):
                client.revert_client("codex", patched, bad, APP)

    def test_cannot_back_up_unrelated_or_unapproved_changes(self):
        old = encode({"cad": entry()})
        new, _ = self.plan("cursor", old, "UPDATED")
        for before, after in ((old, old), (new, new), (old, new + b" "), (b"{}", new)):
            with self.assertRaisesRegex(ValueError, "未生成备份"):
                client.revert_plan("cursor", before, after, APP)


if __name__ == "__main__":
    unittest.main()
