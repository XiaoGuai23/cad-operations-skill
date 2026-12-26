"""Preserve explicit ByLayer requests before reading, hashing or publishing a DWG."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from ._libredwg_bylayer import supported
from ..inspection.sheet_integrity import DIM_COLORS, default_mechanical_sheet, follows_layer


@dataclass(frozen=True)
class ByLayerSelection:
    header: tuple[str, ...]
    styles: dict[str, tuple[str, ...]]

    @classmethod
    def from_drawing(cls, doc, *, include_default: bool = False) -> ByLayerSelection:
        keys = tuple(key.upper() for key in DIM_COLORS)
        header = tuple(key for key in ("CECOLOR", *keys) if follows_layer(doc.header.get("$" + key)))
        styles = {}
        for style in doc.dimstyles:
            fields = tuple(key for key in keys if follows_layer(style.dxf.get(key.lower())))
            if fields:
                styles[style.dxf.name] = fields
        # CECOLOR alone is also present in blank DXFs. Do not force a Win64
        # rewrite of unrelated project sheets without a drawing-specific request.
        if (not include_default and not styles and header == ("CECOLOR",)
                and not default_mechanical_sheet(doc)):
            header = ()
        return cls(header, styles)

    def preserve_candidate(self, candidate: Path, writer: Path, *, timeout: float = 150.0) -> None:
        """Touch only a private conversion candidate. Never alter a published file."""
        if not (self.header or self.styles) or not supported(writer):
            return  # Other versions must pass the same readback checks on their own.
        from .native_ops import _minimal_cli_tool_env

        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError("随层颜色写入要求独立的 DWG 候选文件")
        writer = writer.resolve(strict=True)
        helper = Path(__file__).with_name("_libredwg_bylayer.py").resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="bylayer-", dir=candidate.parent) as temp:
            stage = Path(temp)
            shutil.copyfile(candidate, stage / "input.dwg")
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(helper), str(writer)],
                cwd=stage, env=_minimal_cli_tool_env(stage, writer), capture_output=True, timeout=timeout,
                input=json.dumps({"header": self.header, "styles": self.styles}).encode("ascii"),
            )
            output = stage / "output.dwg"
            if (result.returncode or output.is_symlink() or not output.is_file()
                    or not output.stat().st_size):
                detail = (result.stderr or b"").decode("utf8", "replace").strip().splitlines()
                message = detail[-1][:240] if detail else str(result.returncode)
                raise ValueError(f"无法验证随层设置及其他 DWG 对象未变化，停止发布。{message}")
            output.replace(candidate)

    def verify_readback(self, doc) -> None:
        for key in self.header:
            if not follows_layer(doc.header.get("$" + key)):
                raise ValueError(f"DWG 回读 {key} 未保留随层颜色")
        for name, fields in self.styles.items():
            if name not in doc.dimstyles:
                raise ValueError(f"DWG 回读缺少标注样式 {name}")
            for key in fields:
                if not follows_layer(doc.dimstyles.get(name).dxf.get(key.lower())):
                    raise ValueError(f"DWG 回读标注样式 {name} 的 {key} 未保留随层颜色")
