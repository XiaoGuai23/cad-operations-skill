"""Resolve a LibreDWG 0.15 AC1032 DXF omission from the same DWG's object data.

dwg2dxf skips DIMSTYLE group 271 when its value is zero. The DXF default
used by ezdxf is two. Never infer precision from a source DXF, a header,
cached dimension text or a style name alone.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess

from ezdxf.lldxf.encoding import decode_dxf_unicode

from cad_skill_core.dxf_safety import read_dxf_private
from cad_skill_core.revision.common import sha256_file

from ._libredwg_plot import _BUNDLE, _fields, verified_cli
from .roundtrip import _duplicate_handle_issue


def supported(tool: Path) -> bool:
    """A pinned Win64 tool and its companion object reader must be intact."""
    return verified_cli(tool, require_json=True)


def _omissions(path: Path) -> list[tuple[str, str, int]]:
    """Locate missing groups in the original ASCII table, before DXF defaults or repairs."""
    missing = []
    names: set[str] = set()
    with path.open("rb") as stream:
        record = None
        while True:
            offset = stream.tell()
            group = stream.readline()
            if not group:
                break
            value = stream.readline().rstrip(b"\r\n")
            code = int(group)
            if code == 0:
                if record is not None:
                    name, = [decode_dxf_unicode(v.decode("utf8")) for c, v, _ in record if c == 2]
                    handle, = [v.strip().decode("ascii").upper() for c, v, _ in record if c == 105]
                    if not name or name.casefold() in names or int(handle, 16) <= 0:
                        raise ValueError(f"标注样式 {name} #{handle} 不唯一或无效，请复核 DIMDEC")
                    names.add(name.casefold())
                    values = [v for c, v, _ in record if c == 271]
                    if len(values) > 1:
                        raise ValueError(f"标注样式 {name} #{handle} 的 DIMDEC 组码 271 重复")
                    if not values:
                        position = next((pos for c, _, pos in record if 272 <= c <= 289), offset)
                        missing.append((name, handle, position))
                marker = value.strip().upper()
                if marker == b"ENDTAB" and names and not missing:
                    break  # Normal case. Do not scan the ENTITIES section.
                record = [] if marker == b"DIMSTYLE" else None
            elif record is not None:
                record.append((code, value, offset))
    return missing


def _verify_zeroes(payload: bytes, missing: list[tuple[str, str, int]]) -> None:
    def unique_fields(items):
        data = _fields(items)
        # LibreDWG legitimately emits two 'type' keys for some classes.
        if any(isinstance(k, tuple) and k[0] in {
            "FILEHEADER", "version", "OBJECTS", "object", "handle", "name", "DIMDEC"
        } for k in data):
            raise ValueError("DWG 对象字段不唯一")
        return data

    drawing = json.loads(payload, object_pairs_hook=unique_fields)
    if drawing["FILEHEADER"]["version"] != "AC1032":
        raise ValueError("DWG 版本不一致")
    styles = {}
    handles = set()
    for obj in drawing["OBJECTS"]:
        if obj.get("object") != "DIMSTYLE":
            continue
        name = obj["name"]
        code, size, number = obj["handle"]
        if (not isinstance(name, str) or not name or name.casefold() in styles
                or any(type(n) is not int for n in (code, size, number))
                or code != 0 or number <= 0 or number in handles or not 1 <= size <= 8
                or number.bit_length() > 8 * size):
            raise ValueError("DWG 标注样式名称或句柄不唯一或无效")
        handles.add(number)
        styles[name.casefold()] = (name, f"{number:X}", obj.get("DIMDEC"))
    for name, handle, _ in missing:
        actual = styles.get(name.casefold())
        if actual is None or actual[:2] != (name, handle):
            raise ValueError(f"DWG 缺少同名同句柄标注样式 {name} #{handle}")
        if type(actual[2]) is not int or actual[2] != 0:
            raise ValueError(f"DWG 标注样式 {name} #{handle} 的 DIMDEC={actual[2]!r}，未证实为整数 0")


def resolve_dimdec(
    dwg: Path, raw: Path, reader: Path, *, dwg_sha256: str, raw_sha256: str, timeout: float,
) -> tuple[Path, dict | None]:
    """Return a separate byte-preserving interpretation only for independently proven zeros."""
    from .native_ops import _minimal_cli_tool_env

    if reader.name.lower() not in {"dwg2dxf.exe", "dwg2dxf", "dwgread.exe", "dwgread"}:
        return raw, None
    if dwg.is_symlink() or raw.is_symlink():
        raise ValueError("DIMDEC 核对要求独立的 DWG 及回读 DXF 副本")
    with dwg.open("rb") as stream:
        if stream.read(6) != b"AC1032":
            return raw, None
    missing = _omissions(raw)
    if not missing:
        return raw, None
    dwgread = reader.with_name("dwgread.exe")
    name, handle, _ = missing[0]
    try:
        if sha256_file(dwg) != dwg_sha256 or sha256_file(raw) != raw_sha256:
            raise ValueError("DWG 或回读 DXF 已变化")
        doc = read_dxf_private(raw)
        if not supported(reader):
            # Other readers can omit properties of an unused Standard style.
            # Do not require a supplemental reader unless an actual dimension
            # inherits an ambiguous precision, including in blocks or layouts.
            affected = {n.casefold(): (n, h) for n, h, _ in missing}
            for block in doc.blocks:
                for dim in block.query("DIMENSION"):
                    style = dim.override()
                    key = style.dimstyle.dxf.name.casefold()
                    if key in affected and "dimdec" not in style.dimstyle_attribs:
                        name, handle = affected[key]
                        raise ValueError("当前读取器不属于已核验的 LibreDWG 0.15 Win64 工具包")
            return raw, None
        if _duplicate_handle_issue(raw) is not None or doc.dxfversion != "AC1032" or doc.audit().has_errors:
            raise ValueError("原始回读 DXF 校验失败")
        for style_name, style_handle, _ in missing:
            style = doc.dimstyles.get(style_name).dxf
            if style.name != style_name or style.handle != style_handle or style.hasattr("dimdec"):
                raise ValueError(f"回读样式 {style_name} #{style_handle} 与原始组码不一致")
        result = subprocess.run(
            [str(dwgread), "-O", "JSON", dwg.name], cwd=dwg.parent,
            env=_minimal_cli_tool_env(dwg.parent, dwgread), capture_output=True, timeout=timeout, check=True,
        )
        _verify_zeroes(result.stdout, missing)
        if not supported(reader) or sha256_file(dwg) != dwg_sha256:
            raise ValueError("读取器或 DWG 已变化")
        data = raw.read_bytes()
        if hashlib.sha256(data).hexdigest() != raw_sha256:
            raise ValueError("原始回读 DXF 已变化")
        output = raw.with_name(raw.stem + ".dimdec.dxf")
        with output.open("xb") as stream:
            start = 0
            for _, _, position in missing:
                stream.write(data[start:position])
                stream.write(b"271\r\n     0\r\n")
                start = position
            stream.write(data[start:])
        return output, {
            "reader": "dwgread.exe -O JSON", "reader_sha256": sha256_file(dwgread),
            "dwg_sha256": dwg_sha256, "raw_dxf_sha256": raw_sha256,
            "json_sha256": hashlib.sha256(result.stdout).hexdigest(),
            "decoded_dxf_sha256": sha256_file(output),
            "fields": [{"style": n, "handle": h, "field": "DIMDEC", "group_code": 271,
                        "raw_value": None, "dwg_value": 0} for n, h, _ in missing],
        }
    except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"标注样式 {name} #{handle} 的 DIMDEC 缺组码 271（DXF 默认值 2），无法确认 DWG 精度，请复核。{exc}"
        ) from exc


def evidence_digest(proof: dict) -> str:
    """Bind the complete field record to the separate DWG reopen audit."""
    return hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def valid_saved_evidence(precision: dict, reopened: dict, dwg: dict) -> bool:
    """Check the original conversion receipt without following paths or invoking a reader."""
    proof = precision.get("dwg_evidence")
    if not isinstance(proof, dict) or not isinstance(dwg, dict) or set(proof) != {
        "reader", "reader_sha256", "dwg_sha256", "raw_dxf_sha256", "decoded_dxf_sha256", "json_sha256", "fields",
    }:
        return False
    if (proof["reader"] != "dwgread.exe -O JSON" or proof["reader_sha256"] != _BUNDLE["dwgread.exe"]
            or reopened.get("conversion_reused") is not False
            or proof["dwg_sha256"] != dwg.get("sha256") or proof["dwg_sha256"] != reopened.get("readback_dwg_sha256")
            or proof["decoded_dxf_sha256"] != reopened.get("readback_dxf_sha256")
            or proof["raw_dxf_sha256"] == proof["decoded_dxf_sha256"]):
        return False
    for key in ("dwg_sha256", "raw_dxf_sha256", "decoded_dxf_sha256", "json_sha256"):
        if not isinstance(proof[key], str) or not re.fullmatch(r"[0-9a-f]{64}", proof[key]):
            return False
    fields = proof["fields"]
    if not isinstance(fields, list) or not fields:
        return False
    names, handles = set(), set()
    for item in fields:
        if not isinstance(item, dict) or set(item) != {
            "style", "handle", "field", "group_code", "raw_value", "dwg_value",
        }:
            return False
        name, handle = item["style"], item["handle"]
        if (not isinstance(name, str) or not name.strip() or name.casefold() in names
                or not isinstance(handle, str) or not re.fullmatch(r"[1-9A-F][0-9A-F]{0,15}", handle)
                or handle in handles or item["field"] != "DIMDEC" or item["raw_value"] is not None
                or type(item["group_code"]) is not int or item["group_code"] != 271
                or type(item["dwg_value"]) is not int or item["dwg_value"] != 0):
            return False
        names.add(name.casefold())
        handles.add(handle)
    return reopened.get("dimdec_evidence_sha256") == evidence_digest(proof)
