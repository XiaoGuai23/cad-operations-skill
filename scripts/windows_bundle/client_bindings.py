"""Plan narrowly scoped, byte-preserving MCP command repairs. Never touch the filesystem."""
from __future__ import annotations

from codecs import BOM_UTF8
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import tomllib

MAX_CONFIG_BYTES = 4 * 1024 * 1024
_CLIENTS = {"codex", "claude_code", "claude_desktop", "cursor"}
_NAMES = {"cad", "cad-skill", "cad-operations", "cad-operations-skill", "cad-2d-skill"}
_BINS = {"cad-skill", "cad-skill.exe"}
_WRAPPERS = {"cad-skill.bat", "cad-skill.cmd", "cad-skill.ps1", "cad-skill.py"}
_FIELDS = {
    "command", "args", "type", "env", "enabled", "disabled",
    "startup_timeout_sec", "startup_timeout_ms", "tool_timeout_sec", "timeout",
}
_FLAG = {"--read-only", "--compact-tools"}
_OPTION = {"--workspace", "--allow-tool", "--domain"}
_EOL = re.compile(r"[\r\n]")
_BAD_INPUT = (ValueError, KeyError, TypeError, IndexError, RecursionError, OverflowError)
_INVALID_PLAN = "客户端入口已变化或备份不匹配，未还原"


def client_targets(home: Path, codex: Path, roaming: Path) -> dict[str, Path]:
    """Existing per-user files only. The installer checks path ownership and file safety."""
    return {
        "codex": codex / "config.toml",
        "claude_code": home / ".claude.json",
        "claude_desktop": roaming / "Claude" / "claude_desktop_config.json",
        "cursor": home / ".cursor" / "mcp.json",
    }


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_constant(_):
    raise ValueError("invalid JSON constant")


def _cursor_json(text: str) -> str:
    """Mask JSONC comments and trailing commas while keeping source offsets intact."""
    out = list(text)
    decoder = json.JSONDecoder()
    pos = 0
    previous = ""
    comma = None
    while pos < len(text):
        char = text[pos]
        if char in " \r\n\t":
            pos += 1
            continue
        if text.startswith("//", pos) or text.startswith("/*", pos):
            if text[pos + 1] == "/":
                newline = _EOL.search(text, pos + 2)
                end = len(text) if newline is None else newline.start()
            else:
                end = text.index("*/", pos + 2) + 2
            out[pos:end] = " " * (end - pos)
            pos = end
            continue
        if comma is not None and char in "]}":
            out[comma] = " "
        comma = pos if char == "," and previous not in "[{,:" else None
        previous = char
        if char == '"':
            _, pos = decoder.raw_decode(text, pos)
        else:
            pos += 1
    return "".join(out)


def _parse(key, text):
    if key == "codex":
        return tomllib.loads(text)
    if key == "cursor":
        text = _cursor_json(text)
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _plain_args(args):
    if not isinstance(args, list) or not args or args[0] != "mcp-stdio":
        return False
    if not all(isinstance(a, str) and a and "\0" not in a for a in args):
        return False
    tokens = iter(args[1:])
    for arg in tokens:
        if arg in _FLAG:
            continue
        name, eq, value = arg.partition("=")
        if name not in _OPTION:
            return False
        if not eq:
            value = next(tokens, "")
        if not value or value.startswith("-"):
            return False
    return True


def _ordinary_path(cmd: str) -> bool:
    """Accept a direct Windows executable. Preserve project interpreters and wrappers."""
    if cmd.lower() in _BINS:
        return True
    if not re.fullmatch(r'[A-Za-z]:[\\/][^\x00-\x1f<>:"|?*%$]+', cmd):
        return False
    parts = re.split(r"[\\/]", cmd[3:].lower())
    if parts[-1] not in _BINS or any(not p or p.endswith((".", " ")) for p in parts):
        return False
    if any(re.search(r"(?:venv|virtualenv|conda|pyenv|mamba)|^\.?(envs?|tox|pixi|poetry)$", p)
           for p in parts[:-1]):
        return False
    # An arbitrary project name followed by Scripts may be a custom virtual environment.
    if len(parts) > 1 and parts[-2] == "scripts":
        return len(parts) > 2 and bool(re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)?)?", parts[-3]))
    return True


def _classify(name: str, server, target: PureWindowsPath):
    if not isinstance(server, dict):
        return "SKIP"
    command = server.get("command")
    args = server.get("args")
    if not isinstance(command, str):
        return "SKIP"
    cmd = command
    if len(cmd) > 1 and cmd[0] == cmd[-1] and cmd[0] in "\"'":
        cmd = cmd[1:-1]
    known = name.isascii() and name.lower().replace("_", "-") in _NAMES
    basename = PureWindowsPath(cmd).name.lower()
    stdio = isinstance(args, list) and "mcp-stdio" in args
    if basename not in _BINS:
        # Report launchers used by old source/uv examples without changing their semantics.
        if known and stdio and (basename in _WRAPPERS or any(
            isinstance(a, str) and (a.startswith("cad_skill_core") or PureWindowsPath(a).name.lower() in _BINS)
            for a in args
        )):
            return "REVIEW 保留脚本或第三方启动器"
        return "SKIP"
    if not known:
        return "REVIEW 保留自定义 CAD 服务名称" if stdio else "SKIP"
    if not _plain_args(args):
        return "REVIEW 保留自定义 CAD 启动参数"
    if server.get("enabled", True) is not True or server.get("disabled", False) is not False:
        return "REVIEW 保留已停用或启用状态不明确的 CAD 服务"
    if set(server) - _FIELDS or server.get("type", "stdio") != "stdio" or server.get("env", {}) != {}:
        return "REVIEW 保留自定义环境、权限或连接设置"
    if command == cmd and PureWindowsPath(cmd) == target:
        return "CURRENT"
    return "UPDATED" if _ordinary_path(cmd) else "REVIEW 保留虚拟环境或不明确的命令路径"


# The regex only proposes editable string spans. Determine the owner of each
# candidate with the actual parser, never with adjacency or the preceding header.
_TOKEN = r'''(?P<token>'[^'\r\n]*'|"(?:[^"\\\r\n]|\\.)*")'''
_TOML = re.compile(r'''(?<![\w-])(?:command|'command'|"command")[ \t]*=[ \t]*''' + _TOKEN)
_JSON = re.compile(r'"command"\s*:\s*(?P<token>"(?:[^"\\\r\n]|\\.)*")')


def _locations(key, text, field, names):
    scan = _cursor_json(text) if key == "cursor" else text
    pattern = _TOML if key == "codex" else _JSON
    spans = {}
    chunks = []
    last = 0
    for match in pattern.finditer(scan):
        start, end = match.span("token")
        marker = "cad_probe_" + str(len(spans))
        quote = text[start]
        spans[marker] = start, end
        chunks.extend((text[last:start], quote + marker + quote))
        last = end
    chunks.append(text[last:])
    marked = _parse(key, "".join(chunks))[field]
    return {name: spans[marked[name]["command"]] for name in names}


def _splice(text, locations, values):
    chunks = []
    last = 0
    for name, (start, end) in sorted(locations.items(), key=lambda item: item[1]):
        if start < last:
            raise ValueError("overlapping edits")
        chunks.extend((text[last:start], values[name]))
        last = end
    chunks.append(text[last:])
    return "".join(chunks)


def _replace(key, text, doc, field, names, target, previous):
    locations = _locations(key, text, field, names)
    values = {}
    for name, (start, end) in locations.items():
        previous[name] = text[start:end]
        value = json.dumps(str(target), ensure_ascii=False)
        if text[start] == "'" and "'" not in str(target):
            value = "'" + str(target) + "'"
        values[name] = value
        doc[field][name]["command"] = str(target)
    text = _splice(text, locations, values)
    if _parse(key, text) != doc:
        raise ValueError("unrelated configuration changed")
    return text


def _project_review(doc, target):
    projects = doc.get("projects")
    if not isinstance(projects, dict):
        return False
    for value in projects.values():
        servers = value.get("mcpServers") if isinstance(value, dict) else None
        if isinstance(servers, dict) and any(
            _classify(name, server, target).startswith(("UPDATED", "REVIEW")) for name, server in servers.items()
        ):
            return True
    return False


def plan_client(key: str, original: bytes, app: Path) -> tuple[bytes, str]:
    """Return replacement bytes and a log-safe status, without registering or enabling a server."""
    return _plan(key, original, app, {})


def _plan(key, original, app, previous):
    if key not in _CLIENTS:
        return original, "SKIP 未识别的客户端"
    if len(original) > MAX_CONFIG_BYTES:
        return original, "REVIEW 配置过大，已保留"
    target = PureWindowsPath(app) / "cad-skill.exe"
    if not re.fullmatch(r'[A-Za-z]:\\[^\x00-\x1f<>:"|?*%$]+', str(target)) or ".." in target.parts:
        return original, "REVIEW 安装路径需要手动核对"
    field = "mcp_servers" if key == "codex" else "mcpServers"
    try:
        text = original.decode("utf-8-sig")
        doc = _parse(key, text)
        if not isinstance(doc, dict) or not isinstance(doc.get(field, {}), dict):
            raise ValueError("unexpected format")
        project = key == "claude_code" and _project_review(doc, target)
        note = "。另有项目级入口待核对，已保留" if project else ""
        states = {name: _classify(name, server, target) for name, server in doc.get(field, {}).items()}
        review = next((s for s in states.values() if s.startswith("REVIEW ")), None)
        if review:
            return original, review + note
        update = [name for name, state in states.items() if state == "UPDATED"]
        if update:
            patched = _replace(key, text, doc, field, update, target, previous)
            bom = BOM_UTF8 if original.startswith(BOM_UTF8) else b""
            data = bom + patched.encode("utf8")
            if len(data) > MAX_CONFIG_BYTES:
                return original, "REVIEW 换绑后配置过大，已保留"
            return data, f"UPDATED 已换绑 {len(update)} 个用户级 CAD 入口" + note
        if project:
            return original, "REVIEW 项目级 CAD 入口待核对，已保留"
        if "CURRENT" in states.values():
            return original, "CURRENT CAD 入口已指向整合包"
        return original, "SKIP 未找到用户级 CAD 入口"
    except _BAD_INPUT:
        # Parser errors can include command text, secrets or project names.
        return original, "REVIEW 配置不明确或无法安全替换，已保留"


def _record(key, commands, app):
    target = str(PureWindowsPath(app) / "cad-skill.exe")
    data = {"schema": 1, "client": key, "commands": commands,
            "target_sha256": hashlib.sha256(target.encode("utf8")).hexdigest()}
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return {**data, "checksum": hashlib.sha256(canonical.encode("ascii")).hexdigest()}


def revert_plan(key: str, old: bytes, new: bytes, app: Path) -> dict:
    """Store only original command tokens, never client settings, environment or project data."""
    commands = {}
    proposed, status = _plan(key, old, app, commands)
    if not status.startswith("UPDATED ") or proposed != new:
        raise ValueError("无法核对客户端换绑内容，未生成备份")
    return _record(key, commands, app)


def revert_client(key: str, current: bytes, plan: dict, app: Path) -> bytes:
    """Undo these command edits in the current document, or reject the entire rollback."""
    try:
        if key not in _CLIENTS or len(current) > MAX_CONFIG_BYTES or not isinstance(plan, dict):
            raise ValueError
        commands = plan["commands"]
        if not isinstance(commands, dict) or not commands or type(plan["schema"]) is not int:
            raise ValueError
        if not all(isinstance(n, str) and isinstance(s, str) for n, s in commands.items()):
            raise ValueError
        if sum(len(n) + len(s) for n, s in commands.items()) > MAX_CONFIG_BYTES:
            raise ValueError
        if not all(re.fullmatch(_TOKEN, s) for s in commands.values()):
            raise ValueError
        if _record(key, commands, app) != plan:
            raise ValueError
        field = "mcp_servers" if key == "codex" else "mcpServers"
        target = str(PureWindowsPath(app) / "cad-skill.exe")
        text = current.decode("utf-8-sig")
        doc = _parse(key, text)
        if any(doc[field][name]["command"] != target for name in commands):
            raise ValueError
        locations = _locations(key, text, field, commands)
        restored = _splice(text, locations, commands)
        result = (BOM_UTF8 if current.startswith(BOM_UTF8) else b"") + restored.encode("utf8")
        # A checksum cannot establish ownership. Reapply the current policy, including the
        # check for unchanged permissions, scopes and argument forms. Clients may have
        # changed quoting or unrelated settings since installation.
        verified = {}
        forward, status = _plan(key, result, app, verified)
        if (not status.startswith("UPDATED ") or verified != commands
                or _parse(key, forward.decode("utf-8-sig")) != doc):
            raise ValueError
        return result
    except _BAD_INPUT:
        raise ValueError(_INVALID_PLAN) from None
