"""Evidence shared by validation, staged generation and final drawing review."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import unicodedata

from .reference_review import checklist_scope, parse_checklist, review_reference

_CHECKLIST = "reconstruction.json"
_SOURCE_TYPES = {".pdf", ".pptx", ".dxf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}


def _pages(location: str) -> list[int]:
    """Read one-based page/slide lists, including 'p. 2', '第 2 页' and ranges."""
    text = unicodedata.normalize("NFKC", location).strip().lower()
    result = set()
    for item in re.split(r"[,、;]", text):
        match = re.fullmatch(
            r"\s*(?:(?:pp?|pages?|slides?)\.?|第|幻灯片)?\s*([1-9]\d*)"
            r"(?:\s*[-–—至]\s*([1-9]\d*))?\s*(?:页|张)?\s*", item)
        if not match:
            raise ValueError("清单页码须从 1 开始，例如 p. 2 或 1,3-5")
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first or last - first >= 256 or len(result) >= 256:
            raise ValueError("清单页码范围无效或需分批核验")
        result.update(range(first, last + 1))
    return sorted(result)


def _verify_content(source: Path, data: bytes, pages: list[int]) -> dict[int, int]:
    from .source_detail import page_detail
    counts = {}
    suffix = source.suffix.lower()
    if suffix in (".pdf", ".pptx"):
        # Check the actual visible diagram, including embedded scans. A valid
        # file hash alone does not establish that the requested page exists.
        from .mechanical_trace import Sheet
        if suffix == ".pdf":
            from .sheet_pdf import extract
        else:
            from .sheet_pptx import extract
        for number in pages:
            sheet = Sheet()
            extract(BytesIO(data), number, sheet)
            if not len(sheet.space):
                raise ValueError(f"第 {number} 页未识别出可核实的图形")
            counts[number] = page_detail(sheet.space)
    elif suffix != ".dxf":
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            image.verify()
    return counts


def _snapshot(path: Path) -> bytes:
    from .inspection.workflow_records import regular

    if not regular(path):
        raise ValueError("须使用同目录里的本地原件和清单")
    initial = path.stat()
    with path.open("rb") as stream:
        data = stream.read(initial.st_size + 1)
    final = path.stat()
    if (not os.path.samestat(initial, final) or len(data) != initial.st_size
            or initial.st_mtime_ns != final.st_mtime_ns):
        raise ValueError("原件或清单读取过程中发生变化")
    return data


def source_directory(spec_path: Path, marker: str = _CHECKLIST) -> Path:
    """An extracted work/drawing-spec.json still uses the task's original input/."""
    folder = spec_path.parent
    if folder.name.casefold() == "work":
        inputs = folder.parent / "input"
        if os.path.lexists(inputs / marker):
            if os.path.lexists(folder / marker):
                raise ValueError("input 和 work 中的复核依据冲突")
            return inputs
        if not os.path.lexists(folder / marker) and inputs.is_dir():
            return inputs
    return folder


@dataclass
class Redraw:
    errors: list[str] = field(default_factory=list)
    bindings: dict = field(default_factory=dict)
    scope: dict = field(default_factory=dict)

    def public(self) -> dict:
        return {"status": "failed" if self.errors else "passed",
                "inputs": {k: v["sha256"] for k, v in self.bindings.items()},
                "constraints": self.scope}

    def apply(self, gate: dict, key: str = "reconstruction") -> None:
        if self.scope:
            gate[key] = self.public()
        if self.errors:
            gate["issues"].extend({"code": "REFERENCE_INCOMPLETE", "severity": "error", "message": msg}
                                  for msg in self.errors)
            gate.update(status="failed", draft_allowed=False, delivery_allowed=False)


def check_reconstruction(folder: Path, spec, drawing=None, *, snapshot=_snapshot) -> Redraw:
    """Never search outside the supplied folder. MCP supplies its own bounded reader."""
    result = Redraw()
    checklist = folder / _CHECKLIST
    params = spec.geometry.parameters if spec is not None else {}
    if not params.get("reference_redraw") and not os.path.lexists(checklist):
        return result
    result.scope["required"] = True

    def read(path, role, limit):
        if not os.path.lexists(path) or path.lstat().st_size > limit:
            raise ValueError(f"缺失或超限的输入文件 {path.name}")
        data = snapshot(path)
        if len(data) > limit:
            raise ValueError("输入文件过大")
        result.bindings[role] = {"path": str(path), "sha256": sha256(data).hexdigest()}
        return data

    try:
        if spec is None:
            raise ValueError("整图重建须先提供绘图规约")
        payload = read(checklist, "redraw_checklist", 1024**2)
        ref = parse_checklist(payload)
        result.scope = checklist_scope(ref)
        if (any(c in ref.source for c in "/\\:\x00") or Path(ref.source).name != ref.source
                or Path(ref.source).suffix.lower() not in _SOURCE_TYPES):
            raise ValueError("清单须指向同目录下的原始样图")
        source = folder / ref.source
        data = read(source, "redraw_source", 128*1024**2)
        if result.bindings["redraw_source"]["sha256"] != ref.sha256:
            raise ValueError("原件 SHA-256 与清单不符")
        pages = _pages(ref.location) if source.suffix.lower() in (".pdf", ".pptx") else []
        counts = _verify_content(source, data, pages)
        result.scope = checklist_scope(ref, pages)

        from .source_detail import review_detail
        result.errors.extend(review_detail(counts, ref, spec, drawing))

        def original_dxf(path):
            from .dxf_safety import inspect_dxf_bytes, read_dxf_readonly_cached
            inspect_dxf_bytes(path, data)
            return read_dxf_readonly_cached(path, _expected_sha256=ref.sha256)

        result.errors.extend(review_reference(payload, {ref.source: (ref.sha256, source)},
                                              spec, drawing, read_dxf=original_dxf))
    except Exception as error:
        # Keep parser diagnostics and private paths out of a public task report.
        if type(error) is ValueError and str(error).startswith((
            "缺失", "原件", "清单", "须使用", "第 ", "整图", "输入文件", "Duplicate checklist",
        )):
            result.errors.append(str(error))
        else:
            result.errors.append(f"原件、页码或 reconstruction.json 无法核实 ({type(error).__name__})")
    return result


def prepare_redraw_inputs(spec_path: Path, destination: Path, spec, write_new) -> Redraw:
    """Two-argument run_task must bring along the original, not just the spec."""
    folder = source_directory(spec_path)
    if folder in (destination, destination.parent / "work"):
        return check_reconstruction(folder, spec)
    captured = {}

    def collect(path):
        data = _snapshot(path)
        captured[path.name] = data
        return data

    redraw = check_reconstruction(folder, spec, snapshot=collect)
    if redraw.errors:
        return redraw
    if not redraw.scope:
        return check_reconstruction(destination, spec)
    for name, data in captured.items():
        target = destination / name
        if os.path.lexists(target) and _snapshot(target) != data:
            redraw.errors.append("转绘原件或清单与目标任务已有文件冲突")
            return redraw
    for name, data in captured.items():
        target = destination / name
        if not os.path.lexists(target):
            write_new(target, data)
        if _snapshot(target) != data:
            raise ValueError("转绘输入复制后内容不一致")
    return redraw
