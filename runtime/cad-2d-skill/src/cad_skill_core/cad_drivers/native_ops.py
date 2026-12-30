"""Hardened headless execution runner for multi-version AutoCAD, ZWCAD, GstarCAD, and ODA."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.autocad.models import _reject_reparse_components, _safe_filename_stem
from cad_skill_core.autocad.system_tools import trusted_system_directory

from .models import (
    NativeCADInstallation,
    NativeJobRequest,
    NativeJobResult,
    format_scr_plot_layout,
)
from .registry import select_preferred_installation
from . import offline_engines as offline
from .vendors import build_console_command, build_oda_command

if TYPE_CHECKING:
    from ezdxf.document import Drawing
    from .bylayer import ByLayerSelection


def _get_base_exec():
    from cad_skill_core.autocad import executor as _base_exec

    return _base_exec

_DXFOUT_SENTINEL = "CAD_SKILL_DXFOUT_VERIFIED"
_SOLID3D_SENTINEL = "CAD_SKILL_SOLID3D_VERIFIED"
_ASSOC_SENTINEL = "CAD_SKILL_NATIVE_ASSOC_VERIFIED"

_SOLID3D_ALLOWED_HEADS = frozenset(
    {
        "FILEDIA",
        "CMDDIA",
        "INSUNITS",
        "SETVAR",
        "_UNITS",
        "_.UNITS",
        "-LAYER",
        "_-LAYER",
        "_PLINE",
        "_.PLINE",
        "_BOX",
        "_.BOX",
        "_WEDGE",
        "_.WEDGE",
        "_CYLINDER",
        "_.CYLINDER",
        "_EXTRUDE",
        "_.EXTRUDE",
        "_REVOLVE",
        "_.REVOLVE",
        "_UNION",
        "_.UNION",
        "_SUBTRACT",
        "_.SUBTRACT",
        "_SETVAR",
        "_.SETVAR",
        "_VPOINT",
        "_.VPOINT",
        "_ZOOM",
        "_.ZOOM",
        "_SAVEAS",
        "_.SAVEAS",
        "_DXFOUT",
        "_.DXFOUT",
        "_QSAVE",
        "_.QSAVE",
        "_QUIT",
        "_.QUIT",
    }
)

_SOLID3D_CREATOR_HEADS = frozenset(
    {
        "_BOX",
        "_.BOX",
        "_WEDGE",
        "_.WEDGE",
        "_CYLINDER",
        "_.CYLINDER",
        "_EXTRUDE",
        "_.EXTRUDE",
        "_REVOLVE",
        "_.REVOLVE",
    }
)

_SOLID3D_SAFE_SETVARS = frozenset(
    {
        "FILEDIA",
        "CMDDIA",
        "INSUNITS",
        "DELOBJ",
        "ISOLINES",
        "FACETRES",
        "DISPSILH",
        "SURFTAB1",
        "SURFTAB2",
        "USERS1",
        "USERS2",
        "USERS3",
        "USERS4",
        "USERS5",
        "USERI1",
        "USERI2",
        "USERI3",
        "USERI4",
        "USERI5",
        "USERR1",
        "USERR2",
        "USERR3",
        "USERR4",
        "USERR5",
    }
)

_FORBIDDEN_SCR_COMMAND_STEMS = frozenset(
    {
        "SCRIPT",
        "SCR",
        "RSCRIPT",
        "APPLOAD",
        "AP",
        "NETLOAD",
        "WEBLOAD",
        "ARX",
        "LOAD",
        "SECURELOAD",
        "TRUSTEDPATHS",
        "TRUSTEDDOMAINS",
        "LEGACYCODESEARCH",
        "ACADLSPASDOC",
        "LISPINIT",
        "DEMANDLOAD",
        "CUILOAD",
        "CUIUNLOAD",
        "CUI",
        "MENULOAD",
        "MENUUNLOAD",
        "MENU",
        "DELAY",
        "WBLOCK",
        "W",
        "SAVEAS",
        "SAVE",
        "DXFOUT",
        "DXFIN",
        "ACISIN",
        "ACISOUT",
        "STLOUT",
        "EXPORT",
        "EXPORTPDF",
        "EXPORTDWF",
        "EXPORTDWFX",
        "ETRANSMIT",
        "IMPORT",
        "PLOT",
        "PUBLISH",
        "SHELL",
        "SH",
        "START",
        "STARTAPP",
        "BROWSER",
        "OPENURL",
        "HYPERLINK",
        "AI_EDITCUSTFILE",
        "AI_EDIT",
        "AI_STARTAPP",
        "VLISP",
        "VLIDE",
        "VBAMAN",
        "VBARUN",
        "VBASTMT",
        "VBALOAD",
        "EXECUTETOOL",
        "INSERT",
        "XATTACH",
        "XREF",
        "IMAGEATTACH",
        "PDFATTACH",
        "OLELINKS",
        "ERASE",
        "EXPLODE",
        "OPEN",
        "NEW",
        "RECOVER",
        "SETENV",
        "GETENV",
        "UNDEFINE",
        "REDEFINE",
        "SYSWINDOWS",
        "LOGFILEON",
        "LOGFILENAME",
        "ACTRECORD",
        "ACTUSERMESSAGE",
    }
)

_FORBIDDEN_SCRIPT_TOKENS = re.compile(
    r"\b(?:STARTAPP|SHELL|SH|AI_EDIT|AI_EDITCUSTFILE|NETLOAD|APPLOAD|WEBLOAD|ARX|VL-LOAD|VLAX-|COMMAND-S|LOAD|OPENURL|BROWSER|SCRIPT|RSCRIPT|WBLOCK|SECURELOAD|TRUSTEDPATHS|TRUSTEDDOMAINS|CUILOAD|CUIUNLOAD|MENULOAD|MENUUNLOAD|DELAY|EXPORTPDF|ETRANSMIT|VBALOAD|VBARUN|VBAMAN|VBASTMT|UNDEFINE|REDEFINE)\b",
    re.IGNORECASE,
)
_SAFE_SCR_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_DISCARDED_SAVEAS_LINE_RE = re.compile(
    r'^_\.?SAVEAS(?:\s+20\d\d)?(?:\s+(?:"[^"\r\n]+"|[^\s"();]+))?\s*$',
    re.IGNORECASE,
)
_SAVEAS_VER_RE = re.compile(r"^20\d\d$")
_SAVEAS_PATH_ARG_RE = re.compile(r'^(?:"[^"\r\n]+"|[^\s"();]+)$')
_SCR_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_SCR_COORD_RE = re.compile(
    r"^@?[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?,[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?:,[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)?$"
)
_SCR_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SCR_OPTION_TOKEN_RE = re.compile(r"^_?[A-Za-z0-9]{1,16}$")
_DISALLOWED_CLI_SCRIPT_EXTS = frozenset({".cmd", ".bat", ".ps1", ".vbs", ".js"})


def _tokenize_scr_line(line: str) -> list[str]:
    """Tokenize a single `.scr` line with AutoCAD double-quote awareness (spaces outside quotes = Enter)."""
    tokens: list[str] = []
    n = len(line)
    i = 0
    while i < n:
        while i < n and line[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        ch = line[i]
        if ch in ("(", ")"):
            raise ValueError(f"AutoLISP expressions are disallowed in caller 3DSOLID script: {line!r}")
        if ch == ";":
            raise ValueError(f"inline comment character ';' is disallowed in 3DSOLID command line: {line!r}")
        if ch == '"':
            end = line.find('"', i + 1)
            if end == -1:
                raise ValueError(f"unclosed double quote in 3DSOLID script line: {line!r}")
            tokens.append(line[i : end + 1])
            i = end + 1
            if i < n and line[i] not in (" ", "\t"):
                raise ValueError(f"malformed adjacent token after quoted literal in 3DSOLID script: {line!r}")
        else:
            start = i
            while i < n and line[i] not in (" ", "\t"):
                if line[i] in ('"', "(", ")", ";"):
                    raise ValueError(
                        f"disallowed AutoLISP/quote/comment character in 3DSOLID command line: {line!r}"
                    )
                i += 1
            tokens.append(line[start:i])
    return tokens


def _normalize_scr_cmd_stem(token: str) -> str:
    s = token.strip().strip('"').upper()
    while s and s[0] in ("_", ".", "-", "'"):
        s = s[1:]
    return s


def _validate_scr_inline_tokens(head: str, tokens: list[str], raw_line: str) -> None:
    """Validate every space-delimited argument token on a `.scr` line so inline commands can never smuggle past `parts[0]`."""
    args = tokens[1:]
    for tok in args:
        if tok.startswith('"'):
            raise ValueError(f"quoted argument is disallowed in controlled 3DSOLID command {head!r}: {raw_line!r}")
        if any(sep in tok for sep in ("\\", "/", ":")):
            raise ValueError(f"file path or URI token {tok!r} is disallowed in 3DSOLID command {head!r}")
        stem = _normalize_scr_cmd_stem(tok)
        if stem in _FORBIDDEN_SCR_COMMAND_STEMS or stem in {
            _normalize_scr_cmd_stem(h) for h in _SOLID3D_CREATOR_HEADS
        } or stem in {"SETVAR", "FILEDIA", "CMDDIA", "INSUNITS", "UNITS", "LAYER", "PLINE", "UNION", "SUBTRACT", "VPOINT", "ZOOM", "QSAVE", "QUIT"}:
            raise ValueError(f"inline command token {tok!r} is disallowed on {head!r} line: {raw_line!r}")

    if head in {"FILEDIA", "CMDDIA"}:
        if len(args) != 1 or args[0] not in {"0", "1"}:
            raise ValueError(f"{head} requires exactly one 0/1 argument: {raw_line!r}")
    elif head == "INSUNITS":
        if len(args) != 1 or not args[0].isdigit() or not (0 <= int(args[0]) <= 20):
            raise ValueError(f"INSUNITS requires a single integer unit code (0..20): {raw_line!r}")
    elif head in {"SETVAR", "_SETVAR", "_.SETVAR"}:
        if len(args) != 2:
            raise ValueError(f"{head} requires exactly <varname> <value>: {raw_line!r}")
        var_name = args[0].upper()
        if var_name not in _SOLID3D_SAFE_SETVARS:
            raise ValueError(f"system variable {var_name!r} is not in the 3DSOLID safe SETVAR allowlist")
        val_tok = args[1]
        if not (_SCR_NUM_RE.fullmatch(val_tok) or _SCR_SAFE_IDENT_RE.fullmatch(val_tok)):
            raise ValueError(f"unsafe value {val_tok!r} for SETVAR {var_name}")
    elif head in {"_UNITS", "_.UNITS"}:
        if not (1 <= len(args) <= 7) or not all(
            _SCR_NUM_RE.fullmatch(a) or _SCR_OPTION_TOKEN_RE.fullmatch(a) for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"-LAYER", "_-LAYER"}:
        if not (2 <= len(args) <= 16) or not all(_SCR_SAFE_IDENT_RE.fullmatch(a) for a in args):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
        _layer_1arg_opts = {"_M", "M", "_S", "S", "_N", "N", "_ON", "ON", "_OFF", "OFF", "_F", "F", "_T", "T", "_LO", "LO", "_U", "U"}
        _layer_2arg_opts = {"_C", "C", "_LT", "LT", "_LW", "LW", "_P", "P"}
        _layer_all_opts = _layer_1arg_opts | _layer_2arg_opts
        idx_l = 0
        while idx_l < len(args):
            opt_u = args[idx_l].upper()
            if opt_u not in _layer_all_opts or idx_l + 1 >= len(args):
                raise ValueError(f"invalid -LAYER option sequence at {args[idx_l]!r}: {raw_line!r}")
            if opt_u in _layer_1arg_opts:
                idx_l += 2
            else:
                idx_l += 2
                if idx_l < len(args) and args[idx_l].upper() not in _layer_all_opts:
                    idx_l += 1
    elif head in {"_BOX", "_.BOX", "_WEDGE", "_.WEDGE"}:
        if not (2 <= len(args) <= 6) or not all(
            _SCR_COORD_RE.fullmatch(a)
            or _SCR_NUM_RE.fullmatch(a)
            or a.upper() in {"_C", "_L", "C", "L"}
            for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_CYLINDER", "_.CYLINDER"}:
        if not (3 <= len(args) <= 6) or not all(
            _SCR_COORD_RE.fullmatch(a)
            or _SCR_NUM_RE.fullmatch(a)
            or a.upper() in {"_A", "_C", "_D", "_2P", "_3P", "_TTR", "_E", "A", "C", "D", "2P", "3P", "TTR", "E"}
            for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_PLINE", "_.PLINE"}:
        if not args or not all(
            _SCR_COORD_RE.fullmatch(a)
            or _SCR_NUM_RE.fullmatch(a)
            or a.upper() in {"_A", "_C", "_H", "_L", "_U", "_W", "A", "C", "H", "L", "U", "W"}
            for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_EXTRUDE", "_.EXTRUDE", "_REVOLVE", "_.REVOLVE"}:
        if not (1 <= len(args) <= 8) or not all(
            _SCR_COORD_RE.fullmatch(a)
            or _SCR_NUM_RE.fullmatch(a)
            or _SCR_OPTION_TOKEN_RE.fullmatch(a)
            for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_UNION", "_.UNION", "_SUBTRACT", "_.SUBTRACT"}:
        if not (1 <= len(args) <= 10) or not all(
            a.upper() in {"_ALL", "_L", "_P", "_R", "_A", "_LAST", "_PREVIOUS", "ALL", "L", "P", "R", "A"}
            for a in args
        ):
            raise ValueError(f"invalid selection arguments for {head}: {raw_line!r}")
    elif head in {"_VPOINT", "_.VPOINT"}:
        if not (1 <= len(args) <= 3) or not all(
            _SCR_COORD_RE.fullmatch(a) or _SCR_NUM_RE.fullmatch(a) or a.upper() in {"_R", "R"} for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_ZOOM", "_.ZOOM"}:
        if not (1 <= len(args) <= 2) or not all(
            _SCR_COORD_RE.fullmatch(a)
            or _SCR_NUM_RE.fullmatch(a)
            or a.upper() in {"_E", "_A", "_W", "_P", "E", "A", "W", "P"}
            for a in args
        ):
            raise ValueError(f"invalid arguments for {head}: {raw_line!r}")
    elif head in {"_QSAVE", "_.QSAVE"}:
        if args:
            raise ValueError(f"{head} takes no inline arguments: {raw_line!r}")


def validate_3dsolid_script_allowlist(
    script_text: str,
    *,
    staged_dwg_name: str = "model3d.dwg",
    verify_dxf_name: str = "verify3d.dxf",
) -> str:
    """Validate every line & token of a 3DSOLID script against strict allowlist, require >=1 solid creator, & rewrite save/verify targets."""

    if not _SAFE_SCR_ARTIFACT_RE.fullmatch(staged_dwg_name) or not _SAFE_SCR_ARTIFACT_RE.fullmatch(verify_dxf_name):
        raise ValueError("unsafe staged artifact filename for 3DSOLID script")
    cleaned_script = (script_text or "").lstrip("\ufeff")
    if not cleaned_script or not cleaned_script.strip():
        raise ValueError("3DSOLID script must not be empty")
    if any(
        (ord(ch) < 32 and ch not in ("\n", "\r", "\t"))
        or ord(ch) == 127
        or ch in ("\x85", "\u2028", "\u2029")
        for ch in cleaned_script
    ):
        raise ValueError("3DSOLID script contains control characters")

    raw_lines = cleaned_script.splitlines()
    sanitized_lines: list[str] = []
    command_lines_for_token_scan: list[str] = []
    saw_save = False
    saw_solid_creator = False
    line_idx = 0
    while line_idx < len(raw_lines):
        raw_line = raw_lines[line_idx]
        line_idx += 1
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(";"):
            sanitized_lines.append("; comment")
            continue
        if stripped.startswith("("):
            raise ValueError(f"AutoLISP expressions are disallowed in caller 3DSOLID script: {stripped!r}")
        tokens = _tokenize_scr_line(stripped)
        if not tokens:
            continue
        head = tokens[0].upper()
        if head not in _SOLID3D_ALLOWED_HEADS:
            raise ValueError(f"command {head!r} is not in the 3DSOLID script allowlist")
        if head in _SOLID3D_CREATOR_HEADS:
            saw_solid_creator = True
        if head in {"_SAVEAS", "_.SAVEAS"}:
            if len(tokens) == 1 and line_idx < len(raw_lines) and _SAVEAS_VER_RE.fullmatch(raw_lines[line_idx].strip()):
                # Multiline `_SAVEAS\n2018\n"<path>"` prompt sequence: validate & discard path before token scan
                line_idx += 1  # consume `2018`
                if line_idx >= len(raw_lines):
                    raise ValueError("incomplete multiline 3DSOLID _SAVEAS sequence (missing target path)")
                path_line = raw_lines[line_idx].strip()
                line_idx += 1
                path_tokens = _tokenize_scr_line(path_line)
                if len(path_tokens) != 1 or not _SAVEAS_PATH_ARG_RE.fullmatch(path_line):
                    raise ValueError(f"disallowed tokens in 3DSOLID SAVEAS target line: {path_line!r}")
                if _normalize_scr_cmd_stem(path_tokens[0]) in _FORBIDDEN_SCR_COMMAND_STEMS:
                    raise ValueError(f"disallowed command token in 3DSOLID SAVEAS target line: {path_line!r}")
            else:
                if not _DISCARDED_SAVEAS_LINE_RE.fullmatch(stripped) or len(tokens) > 3:
                    raise ValueError(f"disallowed tokens in 3DSOLID SAVEAS line: {stripped!r}")
                for extra_tok in tokens[1:]:
                    if not _SAVEAS_VER_RE.fullmatch(extra_tok) and _normalize_scr_cmd_stem(extra_tok) in _FORBIDDEN_SCR_COMMAND_STEMS:
                        raise ValueError(f"disallowed command token in 3DSOLID SAVEAS line: {stripped!r}")
            sanitized_lines.append(f"_.SAVEAS\n2018\n{staged_dwg_name}")
            command_lines_for_token_scan.append(f"_.SAVEAS 2018 {staged_dwg_name}")
            saw_save = True
        elif head in {"_DXFOUT", "_.DXFOUT"}:
            if any(ch in stripped for ch in ("(", ")", ";")) or len(tokens) > 5:
                raise ValueError(f"disallowed tokens in 3DSOLID DXFOUT line: {stripped!r}")
            for extra_tok in tokens[1:]:
                if _normalize_scr_cmd_stem(extra_tok) in _FORBIDDEN_SCR_COMMAND_STEMS:
                    raise ValueError(f"disallowed inline command in 3DSOLID DXFOUT line: {stripped!r}")
            continue
        elif head in {"_QUIT", "_.QUIT"}:
            if any(ch in stripped for ch in ("(", ")", '"', ";")) or len(tokens) > 2:
                raise ValueError(f"disallowed tokens in 3DSOLID QUIT line: {stripped!r}")
            if len(tokens) == 2 and tokens[1].upper() not in {"_Y", "_N", "_YES", "_NO", "Y", "N", "YES", "NO"}:
                raise ValueError(f"disallowed argument in 3DSOLID QUIT line: {stripped!r}")
            command_lines_for_token_scan.append(stripped)
            continue
        else:
            if not stripped.isascii():
                raise ValueError(f"non-ASCII token in controlled 3DSOLID command line: {stripped!r}")
            if "\t" in raw_line:
                raise ValueError(f"tab delimiter is disallowed in controlled 3DSOLID command line: {raw_line!r}")
            if any(ch in raw_line for ch in ("(", ")", '"', ";")):
                raise ValueError(f"disallowed AutoLISP/quote/comment character in 3DSOLID command line: {stripped!r}")
            if head not in {
                "-LAYER",
                "_-LAYER",
                "_UNION",
                "_.UNION",
                "_SUBTRACT",
                "_.SUBTRACT",
                "_EXTRUDE",
                "_.EXTRUDE",
                "_REVOLVE",
                "_.REVOLVE",
            } and "  " in raw_line.rstrip("\r\n"):
                raise ValueError(
                    f"consecutive spaces (extra <Enter> prompt breakout) are disallowed in {head}: {raw_line!r}"
                )
            _validate_scr_inline_tokens(head, tokens, raw_line)
            clean_cmd = " ".join(tokens)
            sanitized_lines.append(clean_cmd)
            command_lines_for_token_scan.append(clean_cmd)

    if _FORBIDDEN_SCRIPT_TOKENS.search("\n".join(command_lines_for_token_scan)):
        raise ValueError("3DSOLID script contains forbidden external/LISP/system command token")

    if not saw_solid_creator:
        raise ValueError("3DSOLID script does not create or import any 3D solid entity")
    if not saw_save:
        sanitized_lines.append(f"_.SAVEAS\n2018\n{staged_dwg_name}")
    sanitized_lines.append(f"_.DXFOUT\n{verify_dxf_name}\n_Version\n2010\n16")
    sanitized_lines.append(f'(princ "\\n{_SOLID3D_SENTINEL}\\n")')
    sanitized_lines.append("_.QUIT\n_Yes")
    return "\n".join(sanitized_lines) + "\n"


def verify_3dsolid_dxf_entities(path: Path) -> int:
    """Reopen native CAD DXF export and verify >= 1 real 3DSOLID/BODY/REGION entity exists."""
    from cad_skill_core.dxf_safety import read_dxf_private

    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"3DSOLID verification DXF is missing or empty: {path}")
    doc = read_dxf_private(path)
    audit = doc.audit()
    if audit.has_errors:
        raise ValueError(f"3DSOLID verification DXF failed audit ({len(audit.errors)} errors): {path}")
    solid_count = sum(1 for e in doc.modelspace() if e.dxftype() in {"3DSOLID", "BODY", "REGION"})
    if solid_count < 1:
        raise ValueError(f"native DWG modelspace contains 0 3DSOLID entities ({path})")
    return solid_count


def _validate_dwg_header(path: Path) -> str:
    if not path.is_file() or path.stat().st_size < 64:
        raise ValueError(f"DWG file is missing or truncated (<64 bytes): {path}")
    with path.open("rb") as stream:
        magic = stream.read(6)
    if not magic.startswith(b"AC10") or not magic[4:6].isdigit():
        raise ValueError(f"invalid DWG magic header {magic!r} in {path}")
    return magic.decode("ascii")


def _validate_dxf_file(path: Path) -> Drawing:
    from cad_skill_core.dxf_safety import read_dxf_private

    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"DXF file is missing or empty: {path}")
    doc = read_dxf_private(path)
    audit = doc.audit()
    if audit.has_errors:
        raise ValueError(f"DXF audit reported {len(audit.errors)} error(s): {path}")
    return doc


def _minimal_driver_env(stage: Path, installation: NativeCADInstallation) -> dict[str, str]:
    base_exec = _get_base_exec()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in base_exec._PRESERVED_ENVIRONMENT
        or k.upper().startswith(("ADSKFLEX_", "ADLM_"))
        or k.upper() == "FLEXLM_TIMEOUT"
    }
    if os.name != "nt":
        dirs = ["/usr/bin", "/bin", str(installation.primary_exe.parent)]
        if installation.console_exe is not None:
            c_dir = str(installation.console_exe.parent)
            if c_dir not in dirs:
                dirs.append(c_dir)
        env["PATH"] = os.pathsep.join(dirs)
        env["TEMP"] = str(stage)
        env["TMP"] = str(stage)
        return env

    sys_dir = trusted_system_directory()
    sys_root = sys_dir.parent
    dirs = [str(sys_dir), str(installation.primary_exe.parent)]
    if installation.console_exe is not None:
        c_dir = str(installation.console_exe.parent)
        if c_dir.casefold() not in {d.casefold() for d in dirs}:
            dirs.append(c_dir)
    env["PATH"] = os.pathsep.join(dirs)
    env["SystemRoot"] = str(sys_root)
    env["WINDIR"] = str(sys_root)
    env["COMSPEC"] = str(sys_dir / "cmd.exe")
    env["TEMP"] = str(stage)
    env["TMP"] = str(stage)
    return env


def _minimal_cli_tool_env(stage: Path, tool_exe: Path) -> dict[str, str]:
    """Build a secret-stripped minimal environment for standalone CLI converters (LibreDWG)."""
    base_exec = _get_base_exec()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in base_exec._PRESERVED_ENVIRONMENT
    }
    if os.name != "nt":
        dirs = [str(tool_exe.parent), "/usr/bin", "/bin"]
        env["PATH"] = os.pathsep.join(dict.fromkeys(dirs))
        env["TEMP"] = str(stage)
        env["TMP"] = str(stage)
        for loc_key in ("LANG", "LC_ALL", "LC_CTYPE"):
            if loc_key in os.environ:
                env[loc_key] = os.environ[loc_key]
        return env

    sys_dir = trusted_system_directory()
    sys_root = sys_dir.parent
    dirs = [str(sys_dir)]
    if str(tool_exe.parent).casefold() != str(sys_dir).casefold():
        dirs.append(str(tool_exe.parent))
    env["PATH"] = os.pathsep.join(dirs)
    env["SystemRoot"] = str(sys_root)
    env["WINDIR"] = str(sys_root)
    env["COMSPEC"] = str(sys_dir / "cmd.exe")
    env["TEMP"] = str(stage)
    env["TMP"] = str(stage)
    return env


@contextmanager
def _hold_installation_binaries(installation: NativeCADInstallation):
    paths = [installation.primary_exe]
    if installation.console_exe is not None and installation.console_exe != installation.primary_exe:
        paths.append(installation.console_exe)
    if os.name != "nt":
        streams = [p.open("rb") for p in paths]
        try:
            yield
        finally:
            for s in streams:
                s.close()
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    invalid = ctypes.c_void_p(-1).value
    handles: list[int] = []
    try:
        for p in paths:
            h = create_file(str(p), 0x80000000, 0x00000001, None, 3, 0x00000080, None)
            if h in {None, invalid}:
                raise OSError(ctypes.get_last_error(), f"could not read-lock CAD binary: {p}")
            handles.append(h)
        yield
    finally:
        for h in reversed(handles):
            close_handle(h)


def _checked_output_stem(value: str) -> str:
    if not _safe_filename_stem(value):
        raise ValueError(f"unsafe output_stem: {value!r}")
    return value


def _publish_output_safe(
    staged_file: Path, destination: Path, *, expected_sha256: str | None = None,
) -> Path:
    """Publish a complete staged file without replacing a competing writer's output."""
    from cad_skill_core.revision.common import sha256_file

    _reject_reparse_components(destination.parent, "output_dir")
    checksum = expected_sha256 if expected_sha256 is not None else sha256_file(staged_file)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".drv-", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(staged_file, tmp_path)
        if sha256_file(tmp_path) != checksum:
            raise ValueError(f"File changed during publication: {destination.name}")
        final_dest = destination
        ver = 1
        while True:
            # A preflight exists() followed by replace() could destroy another job's drawing.
            if not os.path.lexists(final_dest):
                try:
                    if os.name == "nt":
                        os.rename(tmp_path, final_dest)
                    else:
                        os.link(tmp_path, final_dest)
                    return final_dest
                except FileExistsError:
                    pass
            final_dest = destination.with_name(f"{destination.stem}-v{ver:02d}{destination.suffix}")
            ver += 1
    finally:
        tmp_path.unlink(missing_ok=True)


def execute_native_cad_job(request: NativeJobRequest) -> NativeJobResult:
    """Execute one allowlisted headless CAD job across AutoCAD (2021-2026), ZWCAD, GstarCAD, or ODA."""

    started = time.monotonic()
    assert request.task_work_dir is not None
    boundary = request.task_work_dir / "cad_driver"
    script_path = boundary / "job.scr"
    stdout_path = boundary / "stdout.log"
    stderr_path = boundary / "stderr.log"

    try:
        _reject_reparse_components(request.output_dir, "output_dir")
        _reject_reparse_components(request.task_work_dir, "task_work_dir")
        boundary.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return NativeJobResult(
            status="failed",
            job_kind=request.job_kind,
            driver_id=None,
            driver_version=None,
            return_code=None,
            outputs=(),
            script_path=None,
            stdout_path=None,
            stderr_path=None,
            duration_seconds=time.monotonic() - started,
            error_code="workdir-failed",
            error_message=str(exc),
        )

    # Validate inputs BEFORE driver discovery so malformed scripts/files fail deterministically
    try:
        if request.job_kind in {"convert-and-plot", "dxf-to-dwg", "probe-native-associativity"}:
            if request.input_path is None:
                raise ValueError(f"{request.job_kind} requires input_path (.dxf)")
            _validate_dxf_file(request.input_path)
        elif request.job_kind == "dwg-to-dxf":
            if request.input_path is None:
                raise ValueError("dwg-to-dxf requires input_path (.dwg)")
            _validate_dwg_header(request.input_path)
        elif request.job_kind == "build-3dsolid":
            if not request.script_text:
                raise ValueError("build-3dsolid requires script_text")
            validate_3dsolid_script_allowlist(request.script_text)
    except Exception as exc:
        return NativeJobResult(
            status="failed",
            job_kind=request.job_kind,
            driver_id=None,
            driver_version=None,
            return_code=None,
            outputs=(),
            script_path=None,
            stdout_path=None,
            stderr_path=None,
            duration_seconds=time.monotonic() - started,
            error_code="invalid-request",
            error_message=str(exc),
        )

    installation, skip_reason, err_code = select_preferred_installation(
        driver_preference=request.driver_preference,
        allowed_versions=request.allowed_versions,
        configured_path=request.configured_path,
        require_3dsolid=(request.job_kind == "build-3dsolid"),
        allow_oda=(request.job_kind in {"dwg-to-dxf", "dxf-to-dwg"}),
    )
    if installation is None:
        status = "skipped" if err_code == "not-installed" else "failed"
        return NativeJobResult(
            status=status,
            job_kind=request.job_kind,
            driver_id=None,
            driver_version=None,
            return_code=None,
            outputs=(),
            script_path=None,
            stdout_path=None,
            stderr_path=None,
            duration_seconds=time.monotonic() - started,
            error_code=err_code or "not-installed",
            error_message=skip_reason,
            evidence=(skip_reason,),
        )

    stage = Path(tempfile.mkdtemp(prefix="run-", dir=boundary))
    env = _minimal_driver_env(stage, installation)

    try:
        if installation.driver_id == "oda" and request.job_kind in {"dwg-to-dxf", "dxf-to-dwg"}:
            assert request.input_path is not None
            oda_in = stage / "in"
            oda_out = stage / "out"
            oda_in.mkdir()
            oda_out.mkdir()
            is_to_dxf = request.job_kind == "dwg-to-dxf"
            in_name = "input.dwg" if is_to_dxf else "input.dxf"
            shutil.copyfile(request.input_path, oda_in / in_name)
            argv = build_oda_command(
                installation.primary_exe,
                oda_in,
                oda_out,
                output_version="ACAD2018",
                output_format="DXF" if is_to_dxf else "DWG",
                audit=True,
                file_filter=in_name,
            )
            with _hold_installation_binaries(installation):
                outcome = _get_base_exec()._run_process(
                    argv,
                    cwd=stage,
                    env=env,
                    timeout_seconds=request.timeout_seconds,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                )
            if outcome.timed_out or outcome.return_code != 0:
                return NativeJobResult(
                    status="failed",
                    job_kind=request.job_kind,
                    driver_id=installation.driver_id,
                    driver_version=installation.version,
                    return_code=outcome.return_code,
                    outputs=(),
                    script_path=None,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                    duration_seconds=time.monotonic() - started,
                    error_code="timeout" if outcome.timed_out else "process-failed",
                    error_message="ODA File Converter failed or timed out",
                )
            if is_to_dxf:
                staged_out = oda_out / "input.dxf"
                _validate_dxf_file(staged_out)
                published_out = _publish_output_safe(staged_out, request.output_dir / f"{request.output_stem}.dxf")
                ev_msg = "DWG converted via ODA File Converter and passed ezdxf audit."
            else:
                staged_out = oda_out / "input.dwg"
                _validate_dwg_header(staged_out)
                published_out = _publish_output_safe(staged_out, request.output_dir / f"{request.output_stem}.dwg")
                ev_msg = "DXF converted to DWG via ODA File Converter and magic header verified."
            return NativeJobResult(
                status="succeeded",
                job_kind=request.job_kind,
                driver_id=installation.driver_id,
                driver_version=installation.version,
                return_code=0,
                outputs=(published_out,),
                script_path=None,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                duration_seconds=time.monotonic() - started,
                evidence=(ev_msg,),
            )

        # Console / script-driven CAD execution (AutoCAD 2021-2026, ZWCAD, GstarCAD)
        sentinel: str | None = None
        if request.job_kind in {"convert-and-plot", "dxf-to-dwg"}:
            assert request.input_path is not None
            staged_in = stage / "input.dxf"
            shutil.copyfile(request.input_path, staged_in)
            want_pdf = request.job_kind == "convert-and-plot" and request.include_pdf
            safe_scr_layout = format_scr_plot_layout(request.plot_layout) if want_pdf else ""
            plot_block = (
                f"_.-PLOT\n_No\n{safe_scr_layout}\n\nDWG To PDF.pc3\n_Yes\ndrawing.pdf\n_No\n_Yes\n"
                if want_pdf
                else ""
            )
            scr = (
                "_.AUDIT\n_Yes\n_.QSAVE\n"
                "_.SAVEAS\n2018\ndrawing.dwg\n"
                + plot_block
                + '(princ "\\nCAD_SKILL_DWG_VERIFIED\\n")\n'
                + "_.QUIT\n"
            )
            sentinel = "CAD_SKILL_DWG_VERIFIED"
        elif request.job_kind == "dwg-to-dxf":
            assert request.input_path is not None
            staged_in = stage / "input.dwg"
            shutil.copyfile(request.input_path, staged_in)
            scr = (
                "_.AUDIT\n_Yes\n"
                "_.DXFOUT\noutput.dxf\n_Version\n2018\n16\n"
                f'(princ "\\n{_DXFOUT_SENTINEL}\\n")\n'
                "_.QUIT\n_Yes\n"
            )
            sentinel = _DXFOUT_SENTINEL
        elif request.job_kind == "build-3dsolid":
            assert request.script_text is not None
            import ezdxf

            seed_dxf = stage / "seed.dxf"
            doc = ezdxf.new("R2018")
            doc.header["$INSUNITS"] = 4
            save_dxf(doc, seed_dxf)
            staged_in = seed_dxf
            scr = validate_3dsolid_script_allowlist(request.script_text, staged_dwg_name="model3d.dwg")
            sentinel = _SOLID3D_SENTINEL
        else:  # probe-native-associativity
            assert request.input_path is not None
            staged_in = stage / "probe.dxf"
            shutil.copyfile(request.input_path, staged_in)
            scr = (
                "_.AUDIT\n_Yes\n"
                "_.REGENALL\n"
                f'(princ "\\n{_ASSOC_SENTINEL}\\n")\n'
                "_.QUIT\n_No\n"
            )
            sentinel = _ASSOC_SENTINEL

        script_path.write_text(scr, encoding="ascii")
        argv = build_console_command(installation, staged_in, script_path)
        base_exec = _get_base_exec()
        with _hold_installation_binaries(installation):
            outcome = base_exec._run_process(
                argv,
                cwd=stage,
                env=env,
                timeout_seconds=request.timeout_seconds,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
            )

        if outcome.timed_out:
            return NativeJobResult(
                status="failed",
                job_kind=request.job_kind,
                driver_id=installation.driver_id,
                driver_version=installation.version,
                return_code=outcome.return_code,
                outputs=(),
                script_path=script_path,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                duration_seconds=time.monotonic() - started,
                error_code="timeout",
                error_message=f"{installation.product_name} exceeded {request.timeout_seconds}s timeout",
            )
        if outcome.return_code != 0:
            return NativeJobResult(
                status="failed",
                job_kind=request.job_kind,
                driver_id=installation.driver_id,
                driver_version=installation.version,
                return_code=outcome.return_code,
                outputs=(),
                script_path=script_path,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                duration_seconds=time.monotonic() - started,
                error_code="process-failed",
                error_message=f"{installation.product_name} exited with code {outcome.return_code}",
            )

        base_exec._validate_process_logs(stdout_path, stderr_path, required_sentinel=sentinel)

        published_outputs: list[Path] = []
        evidence_items = [f"Executed via {installation.product_name} ({installation.release_code})."]

        if request.job_kind in {"convert-and-plot", "dxf-to-dwg"}:
            dwg_cand = stage / "drawing.dwg"
            _validate_dwg_header(dwg_cand)
            published_outputs.append(
                _publish_output_safe(dwg_cand, request.output_dir / f"{request.output_stem}.dwg")
            )
            if request.job_kind == "convert-and-plot" and request.include_pdf:
                pdf_cand = stage / "drawing.pdf"
                base_exec._validate_pdf(pdf_cand)
                published_outputs.append(
                    _publish_output_safe(pdf_cand, request.output_dir / f"{request.output_stem}.pdf")
                )
            evidence_items.append("DWG magic header verified.")

        elif request.job_kind == "dwg-to-dxf":
            dxf_cand = stage / "output.dxf"
            _validate_dxf_file(dxf_cand)
            published_outputs.append(
                _publish_output_safe(dxf_cand, request.output_dir / f"{request.output_stem}.dxf")
            )
            evidence_items.append("Extracted DXF reopened and passed ezdxf audit.")

        elif request.job_kind == "build-3dsolid":
            dwg_3d = stage / "model3d.dwg"
            hdr = _validate_dwg_header(dwg_3d)
            solid_count = verify_3dsolid_dxf_entities(stage / "verify3d.dxf")
            published_outputs.append(
                _publish_output_safe(dwg_3d, request.output_dir / f"{request.output_stem}.dwg")
            )
            evidence_items.append(f"Native 3DSOLID DWG ({hdr}) created and verified ({solid_count} 3DSOLID(s) reopened).")

        else:
            evidence_items.append("Disposable native CAD audit + regenall probe succeeded cleanly.")

        return NativeJobResult(
            status="succeeded",
            job_kind=request.job_kind,
            driver_id=installation.driver_id,
            driver_version=installation.version,
            return_code=0,
            outputs=tuple(published_outputs),
            script_path=script_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            duration_seconds=time.monotonic() - started,
            evidence=tuple(evidence_items),
        )
    except Exception as exc:
        return NativeJobResult(
            status="failed",
            job_kind=request.job_kind,
            driver_id=installation.driver_id,
            driver_version=installation.version,
            return_code=None,
            outputs=(),
            script_path=script_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            duration_seconds=time.monotonic() - started,
            error_code="output-invalid",
            error_message=str(exc),
        )


_DWG_MAGIC_LABELS: dict[str, str] = {
    "AC1015": "AutoCAD 2000/2002",
    "AC1018": "AutoCAD 2004/2006",
    "AC1021": "AutoCAD 2007/2009",
    "AC1024": "AutoCAD 2010/2012",
    "AC1027": "AutoCAD 2013/2017",
    "AC1032": "AutoCAD 2018+",
}

_LIBREDWG_RELEASE_VERSION = "0.15"
_LIBREDWG_WIN64_URL = "https://github.com/LibreDWG/libredwg/releases/download/0.15/libredwg-0.15-win64.zip"
_LIBREDWG_WIN64_SHA256 = "d1470a554df855d6adc6423e6e6dc564ff1ac64506d552c34816ce6b454e23da"


def probe_dwg_converter_status(
    *, prefer_libredwg: bool = False, libredwg_only: bool = False,
) -> dict[str, object]:
    """A selected bundle owns file conversion. Desktop diagnostics are separate."""
    if libredwg_only or offline.bundle_selected():
        return _libredwg_converter_status()
    libre = _libredwg_converter_status() if prefer_libredwg else None
    if libre and libre["ready"]:
        return libre
    inst, skip_reason, _err_code = select_preferred_installation(allow_oda=True)
    if inst is not None:
        return {
            "ready": True,
            "import_ready": True,
            "export_ready": True,
            "active_driver": inst.driver_id,
            "driver_version": inst.version,
            "dwg2dxf_path": str(inst.console_exe or inst.primary_exe),
            "dxf2dwg_path": str(inst.console_exe or inst.primary_exe),
            "can_auto_install": os.name == "nt",
            "hint_zh": f"DWG 双向转译已就绪（{inst.product_name} {inst.version}）",
        }

    try:
        from ezdxf.addons import odafc

        if odafc.is_installed():
            return {
                "ready": True,
                "import_ready": True,
                "export_ready": True,
                "active_driver": "odafc",
                "driver_version": None,
                "dwg2dxf_path": "odafc",
                "dxf2dwg_path": "odafc",
                "can_auto_install": os.name == "nt",
                "hint_zh": "DWG 双向转译已就绪（ODA File Converter）",
            }
    except Exception:
        pass

    status = libre or _libredwg_converter_status()
    status["native_skip_reason"] = skip_reason
    return status


def manifest_export_ready() -> bool:
    """Live availability only. No converter is opened to sign a DXF/PDF pair.

    An omitted file needs only the availability bit. A verified bidirectional
    worker alone proves that bit, without opening the much larger LibreDWG
    libraries. This does not change engine priority for actual conversions.
    """
    if os.name == "nt":
        root = offline.bundle_root()
        if root is not None and offline.sharp_inventory_ready(root):
            return True
        if root is None and not offline.bundle_needs_repair() and _find_libredwg_cli("dwg2dxf") is None:
            return False
    return bool(probe_dwg_converter_status(libredwg_only=True)["export_ready"])


def _libredwg_converter_status() -> dict[str, object]:
    private_clis = None
    root = offline.bundle_root()
    needs_repair = root is None and offline.bundle_needs_repair()
    if root is not None or needs_repair:
        from ._libredwg_plot import probe_private_clis

        private_clis = {} if needs_repair else probe_private_clis()
        dwg2dxf_exe = private_clis.get("dwg2dxf.exe")
        dxf2dwg_exe = private_clis.get("dxf2dwg.exe")
    else:
        dwg2dxf_exe = _find_libredwg_cli("dwg2dxf")
        dxf2dwg_exe = _find_libredwg_cli("dxf2dwg")
    if private_clis is not None:
        install_hint = ""
    elif os.name == "nt":
        install_hint = "可使用 Windows 离线整合包，或按需运行 `cad-skill setup-dwg` 配置独立 LibreDWG。"
    elif shutil.which("brew"):
        install_hint = "运行 `cad-skill setup-dwg`（或 `brew install libredwg`）一键安装 DWG 转换器。"
    elif os.uname().sysname.lower() == "darwin":
        install_hint = "请提供 DXF，或将 LibreDWG（dwg2dxf/dxf2dwg）置于 `~/.cad-operations/tools/libredwg/`。"
    else:
        install_hint = "请提供 DXF，或配置 LibreDWG（dwg2dxf/dxf2dwg）。"

    import_ready = dwg2dxf_exe is not None
    export_ready = dxf2dwg_exe is not None
    if import_ready and export_ready:
        hint = f"DWG 双向转译已就绪（LibreDWG · {dwg2dxf_exe.parent}）"
    elif import_ready:
        hint = f"仅可导入 DWG，缺少 dxf2dwg。{install_hint}"
    elif export_ready:
        hint = f"缺少 dwg2dxf，无法导入或回读验证导出的 DWG。{install_hint}"
    else:
        hint = install_hint
    available = []
    if import_ready or export_ready:
        available.append(offline.PRIMARY)
    driver = "libredwg" if available else None
    secondary_read = secondary_write = sharp = False
    if private_clis is not None:
        secondary_read = "dwgread.exe" in private_clis
        secondary_write = "dwgwrite.exe" in private_clis
        sharp = not needs_repair and offline.sharp_worker() is not None
        if secondary_read or secondary_write:
            available.append(offline.ALTERNATE)
        if sharp:
            available.append(offline.SHARP)
        libre_pair = (import_ready or secondary_read) and (export_ready or secondary_write)
        driver = "libredwg" if libre_pair else ("acadsharp" if sharp else ("libredwg" if available else None))
        import_ready = import_ready or secondary_read or sharp
        export_ready = export_ready or secondary_write or sharp
        missing = [label for label, present in (
            ("主读取器 dwg2dxf", dwg2dxf_exe), ("主写入器 dxf2dwg", dxf2dwg_exe),
            ("备用读取器 dwgread", secondary_read), ("备用写入器 dwgwrite", secondary_write),
            ("独立引擎 ACadSharp", sharp),
        ) if not present]
        if needs_repair:
            hint = "整合包的版本或启动入口不一致，请运行整合包修复后重启当前程序。"
        elif not missing:
            hint = "整合包已就绪。优先使用内置 LibreDWG，失败自动切换备用程序或 ACadSharp，导出后回读校验。"
        else:
            if libre_pair:
                capability = "仍可通过 LibreDWG 读写并回读验证。"
            elif sharp:
                capability = "仍可通过 ACadSharp 读写并回读验证。"
            elif import_ready:
                capability = "目前仅可导入 DWG。"
            elif export_ready:
                capability = "缺少读取器，无法导入或回读验证导出的 DWG。"
            else:
                capability = "目前无法导入或导出 DWG。"
            action = "已自动选用可用组件，可稍后修复整合包。" if import_ready and export_ready else "请运行整合包修复。"
            hint = "离线转换已降级，" + "、".join(missing) + " 不可用。" + capability + action
    return {
        "bundled": private_clis is not None,
        "ready": import_ready and export_ready,
        "available_engines": available,
        "offline_engines": {"libredwg": {"read": bool(dwg2dxf_exe), "write": bool(dxf2dwg_exe)},
                            "libredwg-alt": {"read": secondary_read, "write": secondary_write},
                            "acadsharp": {"read": sharp, "write": sharp}},
        "import_ready": import_ready,
        "export_ready": import_ready and export_ready,  # A verified export needs a reader as well.
        "active_driver": driver,
        "driver_version": None,
        "dwg2dxf_path": str(dwg2dxf_exe) if dwg2dxf_exe else None,
        "dxf2dwg_path": str(dxf2dwg_exe) if dxf2dwg_exe else None,
        "can_auto_install": private_clis is None and (os.name == "nt" or bool(shutil.which("brew"))),
        "native_skip_reason": None,
        "hint_zh": hint,
    }


def setup_libredwg_converter(
    *,
    force: bool = False,
    install_root: Path | None = None,
    download_url: str | None = None,
    expected_sha256: str | None = None,
) -> dict[str, object]:
    """Download & verify standalone GNU LibreDWG CLI into `~/.cad-operations/tools/libredwg` (subprocess-isolated)."""
    import hashlib
    import platform
    import urllib.request
    import zipfile

    if offline.bundle_selected():
        current = _libredwg_converter_status()
        # The embedded runtime must never silently install a second, unbound
        # converter into the user's Python or home directory.
        return {"status": "already_ready" if current["ready"] else "manual_action_required",
                **current, "message_zh": current["hint_zh"]}
    if not force and install_root is None:
        existing = probe_dwg_converter_status(libredwg_only=True)
        if existing.get("ready"):
            return {
                "status": "already_ready",
                **existing,
                "message_zh": str(existing.get("hint_zh") or "DWG 转换器已就绪"),
            }

    if os.name != "nt":
        brew = shutil.which("brew")
        proc = None
        if brew:
            proc = subprocess.run([brew, "install", "libredwg"], capture_output=True, text=True, timeout=300, check=False)
        after = probe_dwg_converter_status(libredwg_only=True)
        if proc is not None and proc.returncode == 0 and after["ready"]:
            return {
                "status": "installed",
                **after,
                "license_note": "GNU LibreDWG (GPLv3 standalone external CLI invoked via subprocess)",
                "message_zh": "已通过 Homebrew 自动安装并启用 LibreDWG（dwg2dxf / dxf2dwg）！",
            }
        return {
            "status": "manual_action_required",
            **after,
            "message_zh": "非 Windows 平台请执行 `brew install libredwg`（macOS）或 `sudo apt-get install -y libredwg-tools`（Ubuntu/Debian），或安装 ODA File Converter。",
        }

    arch = platform.machine().lower()
    if "64" not in arch and "amd64" not in arch and "arm64" not in arch:
        raise RuntimeError(f"unsupported Windows architecture for prebuilt win64 LibreDWG: {arch}")

    tools_dir = (Path(install_root).expanduser().resolve() if install_root is not None else (Path.home() / ".cad-operations" / "tools").resolve())
    tools_dir.mkdir(parents=True, exist_ok=True)
    zip_url = download_url or _LIBREDWG_WIN64_URL
    pin_sha = expected_sha256 if expected_sha256 is not None else (_LIBREDWG_WIN64_SHA256 if download_url is None else "")
    zip_path = tools_dir / f"libredwg-{_LIBREDWG_RELEASE_VERSION}-win64.zip"

    need_download = force or not zip_path.is_file()
    if not need_download and pin_sha:
        cur_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
        need_download = cur_sha != pin_sha.lower()

    if need_download:
        req = urllib.request.Request(zip_url, headers={"User-Agent": "cad-operations-skill/2.15"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
        actual_sha = hashlib.sha256(data).hexdigest().lower()
        if pin_sha and actual_sha != pin_sha.lower():
            raise ValueError(f"LibreDWG archive SHA-256 mismatch: expected {pin_sha}, got {actual_sha}")
        tmp_zip = tools_dir / f".dl-{os.getpid()}.zip"
        tmp_zip.write_bytes(data)
        os.replace(tmp_zip, zip_path)

    extract_dir = (tools_dir / "libredwg").resolve()
    stage_extract = (tools_dir / f".extract-libredwg-{os.getpid()}").resolve()
    shutil.rmtree(stage_extract, ignore_errors=True)
    stage_extract.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                target_p = (stage_extract / member.filename).resolve()
                if not target_p.is_relative_to(stage_extract):
                    raise ValueError(f"unsafe zip path entry rejected: {member.filename!r}")
                zf.extract(member, stage_extract)

        dwg2dxf_cand = stage_extract / "dwg2dxf.exe"
        dxf2dwg_cand = stage_extract / "dxf2dwg.exe"
        if not dwg2dxf_cand.is_file() or not dxf2dwg_cand.is_file():
            raise RuntimeError("downloaded LibreDWG archive did not contain dwg2dxf.exe and dxf2dwg.exe")
        for tool in (dwg2dxf_cand, dxf2dwg_cand):
            ver_chk = subprocess.run(
                [str(tool), "--version"],
                env=_minimal_cli_tool_env(stage_extract, tool),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if ver_chk.returncode != 0:
                raise RuntimeError(f"{tool.name} self-check failed (rc={ver_chk.returncode})")

        shutil.rmtree(extract_dir, ignore_errors=True)
        os.replace(stage_extract, extract_dir)
    finally:
        shutil.rmtree(stage_extract, ignore_errors=True)

    return {
        "status": "installed",
        "ready": True,
        "import_ready": True,
        "export_ready": True,
        "active_driver": "libredwg",
        "driver_version": _LIBREDWG_RELEASE_VERSION,
        "install_dir": str(extract_dir),
        "dwg2dxf_path": str(extract_dir / "dwg2dxf.exe"),
        "dxf2dwg_path": str(extract_dir / "dxf2dwg.exe"),
        "license_note": "GNU LibreDWG 0.15 (GPLv3 standalone external CLI invoked via subprocess; not bundled in MIT package)",
        "message_zh": f"已自动下载并校验启用 LibreDWG {_LIBREDWG_RELEASE_VERSION}（安装目录：{extract_dir}），现在可直接导入与导出各版本 .dwg 图纸！",
    }


@lru_cache(maxsize=4)
def _windows_cli_candidates(tool_name: str, entries: tuple[str, ...]) -> tuple[str, ...]:
    """Expand PATH strings only. File existence and link targets can change at any time."""
    seen: set[str] = set()
    candidates: list[str] = []
    for entry in entries:
        entry = entry.strip('"')
        key = os.path.normcase(entry)
        if not os.path.isabs(entry) or key in seen:
            continue
        seen.add(key)
        candidates.append(os.path.join(entry, tool_name + ".exe"))
    return tuple(candidates)


def _find_libredwg_cli(tool_name: str) -> Path | None:
    if offline.bundle_root() is not None:
        return offline.packaged_tool(tool_name)
    if offline.bundle_needs_repair():
        return None
    env_dir = os.environ.get("LIBREDWG_BIN_DIR", "").strip()
    if env_dir:
        base = Path(env_dir).expanduser()
        for suffix in (".exe", "") if os.name == "nt" else ("", ".exe"):
            cand = base / f"{tool_name}{suffix}"
            if cand.is_file() and cand.suffix.lower() not in _DISALLOWED_CLI_SCRIPT_EXTS:
                return cand.resolve()
    # On Windows only the native executable is usable. Looking up a bare
    # command probes every PATHEXT entry (including scripts) in every folder.
    # Recheck the live filesystem each time; a converter can be replaced
    # without PATH changing. Never implicitly search the working directory.
    if os.name == "nt":
        candidates = _windows_cli_candidates(tool_name, tuple(os.get_exec_path()))
        found = next(filter(os.path.isfile, candidates), None)
    else:
        found = shutil.which(tool_name, path=None)
    if found:
        found_p = Path(found)
        if found_p.is_file() and found_p.suffix.lower() not in _DISALLOWED_CLI_SCRIPT_EXTS:
            return found_p.resolve()
    if os.environ.get("CAD_DISABLE_USER_TOOLS", "").strip() != "1":
        user_tools = Path.home() / ".cad-operations" / "tools"
        for sub in ("libredwg", "libredwg-win64"):
            base = user_tools / sub
            for cand_dir in (base, base / "bin"):
                for suffix in (".exe", ""):
                    cand = cand_dir / f"{tool_name}{suffix}"
                    if cand.is_file() and cand.suffix.lower() not in _DISALLOWED_CLI_SCRIPT_EXTS:
                        return cand.resolve()
    return None


def _normalize_or_validate_converted_dxf(cand_dxf: Path) -> Path:
    """Validate `cand_dxf` directly, or normalize via `ezdxf.recover` when wild DWG dictionaries emit fixable quirks."""
    offline.check_dxf_boundary(cand_dxf)
    try:
        _validate_dxf_file(cand_dxf)
        return cand_dxf
    except Exception:
        from ezdxf import recover

        doc, audit = recover.readfile(cand_dxf)
        if audit.has_errors:
            raise ValueError("转换器的 DXF 输出存在未修复的错误")
        repaired = cand_dxf.with_name(f"{cand_dxf.stem}.repaired.dxf")
        save_dxf(doc, repaired)
        _validate_dxf_file(repaired)
        return repaired


def has_offline_fallback() -> bool:
    return offline.bundle_root() is not None and bool(
        offline.sharp_worker() or offline.packaged_tool("dwgread") or offline.packaged_tool("dwgwrite"))


def convert_dwg_to_dxf_verified(
    input_dwg: Path, output_dir: Path, *, output_stem: str = "converted", work_dir: Path | None = None,
    timeout_seconds: float = 120.0, libredwg_only: bool = True, allow_dxf_passthrough: bool = False,
    _required_reader: str | None = None,
) -> dict[str, object]:
    """Try only verified private alternatives in a package. Never invoke native CAD by default."""
    from ..revision.common import sha256_file

    _checked_output_stem(output_stem)
    offline.timeout_value(timeout_seconds)
    src = Path(input_dwg).expanduser().resolve()
    if not src.is_file() or not src.stat().st_size:
        raise ValueError("上传的 DWG 文件为空或不存在")
    with src.open("rb") as stream:
        head = stream.read(6)
    if not re.fullmatch(rb"AC10[0-9]{2}", head):
        if _required_reader is not None:
            raise ValueError("DWG binary input required")
        return _read_dwg_candidate(src, output_dir, output_stem=output_stem, work_dir=work_dir,
                                   timeout_seconds=timeout_seconds, libredwg_only=libredwg_only,
                                   allow_dxf_passthrough=allow_dxf_passthrough)
    _validate_dwg_header(src)
    original = sha256_file(src)
    out = Path(output_dir).expanduser().resolve()
    work = Path(work_dir).resolve() if work_dir is not None else out/".dwg_work"
    work.mkdir(parents=True, exist_ok=True)
    attempts, failures = [], []
    for engine in offline.views(required=_required_reader):
        with tempfile.TemporaryDirectory(prefix="r", dir=work) as temp:
            folder = Path(temp)
            try:
                if engine == offline.SHARP:
                    result = offline.sharp_convert(src, folder, "r", reading=True, timeout=timeout_seconds)
                else:
                    result = _read_dwg_candidate(
                        src, folder, output_stem="r", work_dir=folder, timeout_seconds=timeout_seconds,
                        libredwg_only=libredwg_only or _required_reader is not None or engine != offline.PRIMARY,
                        _alternate=engine == offline.ALTERNATE)
                if result.get("status") == "succeeded":
                    converted, checksum = offline.checked_candidate(result, folder, "dxf")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                result = offline.error_result(exc, "读取 DWG ")
            if sha256_file(src) != original:
                raise ValueError("DWG changed during conversion")
            selected = engine if result.get("driver_id") in {None,"libredwg","acadsharp"} else result["driver_id"]
            attempts.append(offline.attempt(selected, "read", result))
            if result.get("status") != "succeeded":
                failures.append((selected,result))
                continue
            published = _publish_output_safe(converted, out/(output_stem+".dxf"), expected_sha256=checksum)
            return offline.identified({**result, "dxf_path":str(published)}, selected, attempts)
    return offline.failure(attempts, failures)


def _read_dwg_candidate(
    input_dwg: Path,
    output_dir: Path,
    *,
    output_stem: str = "converted",
    work_dir: Path | None = None,
    timeout_seconds: float = 120.0,
    libredwg_only: bool = True,
    allow_dxf_passthrough: bool = False,
    _alternate: bool = False,
) -> dict[str, object]:
    """Use LibreDWG by default. Only an importer may accept a mislabeled text DXF."""

    _checked_output_stem(output_stem)
    src = Path(input_dwg).expanduser().resolve()
    if not src.is_file() or src.stat().st_size == 0:
        raise ValueError("上传的 DWG 文件为空或不存在")

    with src.open("rb") as stream:
        head_bytes = stream.read(64)
    if not (len(head_bytes) >= 6 and head_bytes[:4] == b"AC10" and head_bytes[4:6].isdigit()):
        # Handle ASCII/UTF-8 DXF accidentally saved with `.dwg` extension
        if (allow_dxf_passthrough or not libredwg_only) and (
            b"SECTION" in head_bytes or head_bytes.lstrip().startswith((b"0\r", b"0\n", b"999"))
        ):
            _validate_dxf_file(src)
            published = _publish_output_safe(src, Path(output_dir) / f"{output_stem}.dxf")
            return {
                "status": "succeeded",
                "dxf_path": str(published),
                "driver_id": "dxf-passthrough",
                "dwg_version": "DXF-TEXT",
            }
        raise ValueError(
            f"文件头不是有效的 DWG 二进制格式（检测到前 6 字节: {head_bytes[:6]!r}，标准 DWG 应以 AC10xx 开头）"
        )

    dwg_magic = _validate_dwg_header(src)
    dwg_label = _DWG_MAGIC_LABELS.get(dwg_magic, dwg_magic)

    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    w_root = Path(work_dir).expanduser().resolve() if work_dir is not None else (out_root / ".dwg_work")
    w_root.mkdir(parents=True, exist_ok=True)

    native_res = None
    failure = None
    if not libredwg_only and not offline.bundle_selected():
        # 1. Native CAD (AutoCAD / ZWCAD / GstarCAD) or verified ODA File Converter
        native_res = execute_native_cad_job(
            NativeJobRequest(
                job_kind="dwg-to-dxf",
                input_path=src,
                output_dir=out_root,
                task_work_dir=w_root,
                output_stem=output_stem,
                timeout_seconds=timeout_seconds,
            )
        )
        if native_res.status == "succeeded" and native_res.outputs:
            return {
                "status": "succeeded",
                "dxf_path": str(native_res.outputs[0]),
                "driver_id": native_res.driver_id or "native",
                "driver_version": native_res.driver_version,
                "dwg_version": dwg_magic,
            }

        failure = str(native_res.error_message or "原生转换失败") if native_res.driver_id else None
        # 2. ezdxf.addons.odafc (if configured on custom path)
        try:
            from ezdxf.addons import odafc

            if odafc.is_installed():
                with tempfile.TemporaryDirectory(prefix="odafc-", dir=w_root) as stg:
                    cand_dxf = Path(stg) / "converted.dxf"
                    odafc.convert(str(src), str(cand_dxf), version="R2018", replace=True)
                    _validate_dxf_file(cand_dxf)
                    published = _publish_output_safe(cand_dxf, out_root / f"{output_stem}.dxf")
                    return {
                        "status": "succeeded",
                        "dxf_path": str(published),
                        "driver_id": "odafc",
                        "dwg_version": dwg_magic,
                    }
        except Exception as exc:
            failure = str(exc)

    # 3. LibreDWG `dwg2dxf` CLI (open-source fallback on PATH / LIBREDWG_BIN_DIR / ~/.cad-operations/tools/libredwg)
    dwg2dxf_exe = offline.packaged_tool("dwgread") if _alternate else _find_libredwg_cli("dwg2dxf")
    if dwg2dxf_exe is not None:
        from .libredwg import read_dwg
        from cad_skill_core.revision.common import sha256_file
        from ._libredwg_dimdec import resolve_dimdec

        with tempfile.TemporaryDirectory(prefix="l", dir=w_root) as stg:
            stg_p = Path(stg)
            staged_in = stg_p / "input.dwg"
            shutil.copyfile(src, staged_in)
            staged_sha = sha256_file(staged_in)
            cand_dxf = stg_p / "converted.dxf"
            # The minimal output omits block definitions, layouts and tables. It is not an edit baseline.
            try:
                read_dwg(dwg2dxf_exe, staged_in, cand_dxf, env=_minimal_cli_tool_env(stg_p, dwg2dxf_exe),
                         timeout=timeout_seconds)
                verified_dxf, dimdec = resolve_dimdec(
                    staged_in, cand_dxf, dwg2dxf_exe, dwg_sha256=staged_sha,
                    raw_sha256=sha256_file(cand_dxf), timeout=timeout_seconds,
                )
                if dimdec:
                    _validate_dxf_file(verified_dxf)
                    if sha256_file(src) != staged_sha or sha256_file(cand_dxf) != dimdec["raw_dxf_sha256"]:
                        raise ValueError("DWG 或原始回读 DXF 在 DIMDEC 核对期间发生变化")
                else:
                    verified_dxf = _normalize_or_validate_converted_dxf(cand_dxf)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                raise
            except Exception as exc:
                failure = str(exc)
            else:
                published = _publish_output_safe(
                    verified_dxf, out_root / f"{output_stem}.dxf",
                    expected_sha256=dimdec["decoded_dxf_sha256"] if dimdec else None,
                )
                return {
                    "status": "succeeded",
                    "dxf_path": str(published),
                    "driver_id": "libredwg",
                    "dwg_version": dwg_magic,
                    **({"dimension_precision": dimdec} if dimdec else {}),
                }

    if failure is not None:
        return {
            "status": "failed", "error_code": "conversion-failed", "dwg_version": dwg_magic,
            "message_zh": f"生成完整可编辑 DXF 失败。请提供原始 DXF。转换详情：{failure}",
        }
    if native_res is None:
        return {
            "status": "unavailable", "error_code": "not-installed", "driver_id": "libredwg",
            "dwg_version": dwg_magic, "message_zh": "缺少 LibreDWG 的 dwg2dxf，无法读取 DWG。可直接提供 DXF。",
        }
    reason = native_res.error_message or "未检测到可用的受信任 DWG 转换驱动"
    return {
        "status": "unavailable",
        "dwg_version": dwg_magic,
        "error_code": native_res.error_code or "not-installed",
        "native_reason": reason,
        "message_zh": (
            f"已识别 {dwg_magic}（{dwg_label}）DWG 图纸，但当前主机暂无可用的受信任 DWG→DXF 转换器（{reason}）。"
            "请安装免费的官方 ODA File Converter 或 LibreDWG（dwg2dxf），或在 CAD 软件中另存为 .dxf 后直接导入。"
        ),
    }


def _write_dwg_candidate(
    input_dxf: Path,
    output_dir: Path,
    *,
    output_stem: str = "exported",
    work_dir: Path | None = None,
    timeout_seconds: float = 120.0,
    libredwg_only: bool = True,
    bylayer: ByLayerSelection | None = None,
    _alternate: bool = False,
    _defer_readback: bool = False,
) -> dict[str, object]:
    """Write a DWG candidate into a private staging directory."""

    _checked_output_stem(output_stem)
    src = Path(input_dxf).expanduser().resolve()

    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    w_root = Path(work_dir).expanduser().resolve() if work_dir is not None else (out_root / ".dwg_work")
    w_root.mkdir(parents=True, exist_ok=True)

    native_res = None
    failure = None
    libredwg_only = libredwg_only or offline.bundle_selected()
    if not libredwg_only:
        native_res = execute_native_cad_job(
            NativeJobRequest(
                job_kind="dxf-to-dwg",
                input_path=src,
                output_dir=out_root,
                task_work_dir=w_root,
                output_stem=output_stem,
                include_pdf=False,
                timeout_seconds=timeout_seconds,
            )
        )
        if native_res.status == "succeeded" and native_res.outputs:
            hdr = _validate_dwg_header(native_res.outputs[0])
            return {
                "status": "succeeded",
                "dwg_path": str(native_res.outputs[0]),
                "driver_id": native_res.driver_id or "native",
                "driver_version": native_res.driver_version,
                "dwg_version": hdr,
            }

        failure = str(native_res.error_message or "原生转换失败") if native_res.driver_id else None
        try:
            from ezdxf.addons import odafc

            if odafc.is_installed():
                with tempfile.TemporaryDirectory(prefix="odafc-", dir=w_root) as stg:
                    cand_dwg = Path(stg) / "exported.dwg"
                    odafc.convert(str(src), str(cand_dwg), version="R2018", replace=True)
                    hdr = _validate_dwg_header(cand_dwg)
                    published = _publish_output_safe(cand_dwg, out_root / f"{output_stem}.dwg")
                    return {
                        "status": "succeeded",
                        "dwg_path": str(published),
                        "driver_id": "odafc",
                        "dwg_version": hdr,
                    }
        except Exception as exc:
            failure = str(exc)

    dxf2dwg_exe = offline.packaged_tool("dwgwrite") if _alternate else _find_libredwg_cli("dxf2dwg")
    if libredwg_only and (dxf2dwg_exe is None or (not _defer_readback and _find_libredwg_cli("dwg2dxf") is None)):
        return {
            "status": "unavailable", "error_code": "not-installed", "driver_id": "libredwg",
            "message_zh": "导出和回读 DWG 需要 LibreDWG 的 dxf2dwg 和 dwg2dxf。可先下载 DXF。",
        }
    if dxf2dwg_exe is not None:
        import ezdxf
        from .libredwg import (
            check_native_dimensions, encode_dwg, nonplot_layers_for_writer, prepare_converter_input, stage_dxf,
        )

        with tempfile.TemporaryDirectory(prefix="l", dir=w_root) as stg:
            stg_p = Path(stg)
            staged_in = stg_p / "input.dxf"
            cand_dwg = stg_p / "exported.dwg"
            try:
                from cad_skill_core.dxf_safety import read_dxf_private

                candidate = read_dxf_private(src)
                stage_src = src
                if prepare_converter_input(candidate):
                    stage_src = stg_p / "normalized.dxf"
                    save_dxf(candidate, stage_src)
                stage_dxf(stage_src, staged_in)
                encode_dwg(
                    dxf2dwg_exe, staged_in, cand_dwg, env=_minimal_cli_tool_env(stg_p, dxf2dwg_exe),
                    timeout=timeout_seconds, nonplot=nonplot_layers_for_writer(candidate, dxf2dwg_exe),
                )
                if bylayer is not None:
                    bylayer.preserve_candidate(cand_dwg, dxf2dwg_exe, timeout=timeout_seconds)
                hdr = _validate_dwg_header(cand_dwg)
                dimension_count = None if _defer_readback else check_native_dimensions(
                    src, cand_dwg, _find_libredwg_cli("dwg2dxf"), timeout_seconds
                )
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                raise
            except (ValueError, TypeError, ezdxf.DXFError, OSError, subprocess.SubprocessError) as exc:
                failure = str(exc)
            else:
                published = _publish_output_safe(cand_dwg, out_root / f"{output_stem}.dwg")
                return {
                    "status": "succeeded",
                    "dwg_path": str(published),
                    "driver_id": "libredwg",
                    "dwg_version": hdr,
                    "checked_native_dimensions": dimension_count,
                }

    if failure is not None or native_res is None:
        return {
            "status": "failed", "error_code": "conversion-failed",
            "message_zh": f"DWG 写入失败：{failure or '转换未生成有效文件'}",
        }
    reason = native_res.error_message or "未检测到可用的受信任 DWG 转换驱动"
    return {
        "status": "unavailable",
        "error_code": native_res.error_code or "not-installed",
        "native_reason": reason,
        "message_zh": (
            f"当前主机暂无可用的受信任 DXF→DWG 转换器（{reason}）。"
            "请先下载 .dxf（所有 AutoCAD / 中望 / 浩辰均可直接无损打开并另存为 DWG），或安装官方免费 ODA File Converter / LibreDWG。"
        ),
    }


def convert_dxf_to_dwg_verified(
    input_dxf: Path,
    output_dir: Path,
    *,
    output_stem: str = "exported",
    work_dir: Path | None = None,
    timeout_seconds: float = 120.0,
    libredwg_only: bool = True,
    preserve_default_color: bool = False,
    expected_gear_sections: int | None = None,
    _verified_readback_dir: Path | None = None,
    _skip_primary_pair: bool = False,
    _skip_primary_writer: bool = False,
) -> dict[str, object]:
    """Validate the source once. Publish only a candidate that passes the entire readback."""
    from ..dxf_safety import read_dxf_private
    from ..revision.common import sha256_file
    from ..dimension_labels import dimension_summary
    from ..inspection.gear_review import can_deliver, gear_summary, review_gears, verify_gear_readback
    from ..writer_copy import check_writer_fields
    from .bylayer import ByLayerSelection
    from .libredwg import compare_native_dimensions
    from .roundtrip import verify_dxf_structural_equivalence

    _checked_output_stem(output_stem)
    offline.timeout_value(timeout_seconds)
    src = Path(input_dxf).resolve(strict=True)
    source_sha = sha256_file(src)
    doc = _validate_dxf_file(src)
    contours = review_gears(doc, name=src.name, expected_count=expected_gear_sections)
    if not can_deliver(contours):
        return {"status": "failed", "error_code": "gear-contour-review",
                "message_zh": gear_summary(contours), "gear_contours": contours,
                "engine_attempts": [], "fallback_used": False}
    bylayer = ByLayerSelection.from_drawing(doc, include_default=preserve_default_color)
    original_dimensions = dimension_summary(doc)
    del doc
    out = Path(output_dir).resolve()
    work = Path(work_dir).resolve() if work_dir is not None else out / ".dwg_work"
    work.mkdir(parents=True, exist_ok=True)
    private = offline.bundle_root() is not None
    attempts, failures = [], []

    def changed(message):
        return {"status": "failed", "error_code": "verification-failed", "message_zh": message,
                "engine_attempts": attempts, "fallback_used": offline.used_fallback(attempts)}

    for engine in offline.views():
        if private and _skip_primary_writer and engine == offline.PRIMARY:
            continue
        with tempfile.TemporaryDirectory(prefix="w", dir=work) as temporary:
            stage = Path(temporary)
            if sha256_file(src) != source_sha:
                return changed("DXF changed during conversion")
            try:
                if engine == offline.SHARP:
                    candidate = offline.sharp_convert(src, stage, "w", reading=False, timeout=timeout_seconds)
                else:
                    candidate = _write_dwg_candidate(
                        src, stage, output_stem="w", work_dir=stage, timeout_seconds=timeout_seconds,
                        libredwg_only=libredwg_only or engine != offline.PRIMARY, bylayer=bylayer,
                        _alternate=engine == offline.ALTERNATE, _defer_readback=private)
                if candidate.get("status") == "succeeded":
                    dwg, dwg_sha = offline.checked_candidate(candidate, stage, "dwg")
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                candidate = offline.error_result(exc, "写入 DWG ")
            writer = engine if candidate.get("driver_id") in {None,"libredwg","acadsharp"} else candidate["driver_id"]
            attempts.append(offline.attempt(writer, "write", candidate))
            if sha256_file(src) != source_sha:
                return changed("DXF changed during conversion")
            if candidate["status"] != "succeeded":
                failures.append((writer,candidate))
                continue
            for index, reader in enumerate(offline.views(prefer=engine)):
                if private and _skip_primary_pair and reader == engine == offline.PRIMARY:
                    continue
                rb_dir = stage/f"r{index}"
                try:
                    reopened = convert_dwg_to_dxf_verified(
                        dwg, rb_dir, work_dir=rb_dir, timeout_seconds=timeout_seconds, libredwg_only=libredwg_only,
                        **({"_required_reader":reader} if private else {}))
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    reopened = offline.error_result(exc,"回读 DWG ")
                actual_reader = reopened.get("engine_id", reopened.get("driver_id",reader))
                attempts.append(offline.attempt(actual_reader, "readback", reopened))
                if sha256_file(src) != source_sha or sha256_file(dwg) != dwg_sha:
                    return changed("Source or DWG changed during verification")
                if reopened["status"] != "succeeded":
                    problem = changed("导出 DWG 回读失败：" + str(reopened.get("message_zh","")))
                    if reopened["status"] == "unavailable" and any(
                            failure["status"] == "failed" for _, failure in failures):
                        # A missing reader must not hide an earlier diagnostic.
                        continue
                    failures.append((writer, problem))
                    continue
                try:
                    readback = Path(str(reopened["dxf_path"]))
                    rb_sha = sha256_file(readback)
                    reopened_doc = read_dxf_private(readback)
                    checked_gears = verify_gear_readback(reopened_doc, contours)
                    if not can_deliver(checked_gears):
                        bad = {"status":"failed","error_code":"gear-contour-readback",
                               "message_zh":"DWG 回读  "+gear_summary(checked_gears), "gear_contours":checked_gears}
                        attempts.append(offline.attempt(actual_reader,"verify",bad))
                        failures.append((writer,bad))
                        continue
                    checked_dimensions = dimension_summary(reopened_doc)
                    if checked_dimensions != original_dimensions:
                        raise ValueError("DWG 回读后的原生标注类型、数量或读数方式发生变化")
                    if bylayer.header or bylayer.styles:
                        bylayer.verify_readback(reopened_doc)
                    del reopened_doc
                    report = verify_dxf_structural_equivalence(src, readback, compare_edit_geometry=True)
                    if report.status != "passed":
                        raise ValueError("; ".join(f"{i.code} ({i.message})" for i in report.issues if i.severity == "error"))
                    if private:
                        candidate["checked_native_dimensions"] = compare_native_dimensions(src, readback)
                    if candidate.get("driver_id") in {"libredwg","acadsharp"}:
                        check_writer_fields(readback)
                    if sha256_file(readback) != rb_sha:
                        return changed("Readback changed during verification")
                except Exception as exc:
                    bad = changed(f"导出 DWG 的回读或图纸一致性校验失败：{exc}")
                    attempts.append(offline.attempt(actual_reader,"verify",bad))
                    failures.append((writer,bad))
                    continue
                if sha256_file(src) != source_sha or sha256_file(dwg) != dwg_sha:
                    return changed("Source or DWG changed during verification")
                attempts.append(offline.attempt(actual_reader,"verify",{"status":"succeeded"}))
                retained = {}
                try:
                    if _verified_readback_dir is not None:
                        copy = _publish_output_safe(readback, Path(_verified_readback_dir)/"readback.dxf",expected_sha256=rb_sha)
                        retained = {"_verified_readback_path":str(copy),"_verified_readback_sha256":rb_sha,
                                    "_verified_dwg_sha256":dwg_sha}
                    published = _publish_output_safe(dwg, out/f"{output_stem}.dwg", expected_sha256=dwg_sha)
                except (OSError,ValueError) as exc:
                    return changed(f"已核对的图纸发布失败：{exc}")
                result = {**candidate, **retained, "dwg_path":str(published), "roundtrip_verified":True,
                          "native_dimensions":checked_dimensions, "gear_contours":checked_gears,
                          "readback_driver_id": reopened.get("driver_id",actual_reader),
                          "readback_engine_id": actual_reader}
                if candidate.get("driver_id") in {"libredwg","acadsharp"}:
                    result["writer_fields_remaining"] = []
                if "dimension_precision" in reopened:
                    result["dimension_precision"] = reopened["dimension_precision"]
                return offline.identified(result, writer, attempts)
    return offline.failure(attempts, failures)
