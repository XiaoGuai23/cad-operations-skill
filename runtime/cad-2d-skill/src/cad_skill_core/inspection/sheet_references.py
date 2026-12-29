"""Check this job's frame and approved dimension drawing against the saved files."""
from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any

from cad_skill_core.autocad.models import _reject_reparse_components
from cad_skill_core.revision.common import sha256_file


class SheetReferences:
    """Read reference drawings privately once. Each check records the exact bytes used."""

    def __init__(
        self, target: Path, target_hash: str, *,
        frame: Path | str | None, dimension_baseline: Path | str | None,
    ) -> None:
        from cad_skill_core.cad_cn import load

        self.bindings: dict[str, dict[str, str]] = {}
        self.drawings: dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="cad-sheet-references-") as root:
            for role, value in (("sheet_frame", frame), ("dimension_baseline", dimension_baseline)):
                if value is None:
                    continue
                raw = Path(value).expanduser()
                _reject_reparse_components(raw, role)
                path = raw.resolve(strict=True)
                if not path.is_file() or path.suffix.casefold() not in {".dxf", ".dwg"}:
                    raise ValueError(f"{role} must be a DXF or DWG file")
                if path.samefile(target):
                    raise ValueError(f"{role} must be independent of the drawing being checked")
                digest = sha256_file(path)
                if role == "sheet_frame" and digest == target_hash:
                    raise ValueError("图框与成图完全一致，请指定本次原始图框。")
                self.drawings[role] = load(path, Path(root) / role)
                if sha256_file(path) != digest:
                    raise ValueError(f"{role} changed while loading")
                self.bindings[role] = {"path": str(path), "sha256": digest}

    def check(self, document: Any, digest: str, *, readback: bool = False) -> dict[str, Any]:
        from cad_skill_core.cad_cn import compare_dimensions, frame_check

        errors: list[str] = []
        pending: list[str] = []
        metrics = {}
        if "sheet_frame" in self.drawings:
            metrics["template_objects"] = frame_check(
                document, self.drawings["sheet_frame"], errors, pending,
            )
        if "dimension_baseline" in self.drawings:
            metrics["baseline_dimensions"] = compare_dimensions(
                document, self.drawings["dimension_baseline"], errors,
            )
        stage = "交付 DWG" if readback else "源 DXF"
        return {
            "id": "delivered_sheet_references" if readback else "sheet_references",
            "title_zh": stage + " 与当次图框、尺寸基准核对",
            "category": "drawing_integrity",
            "required_for_tier": True,
            "applicable": True,
            "status": "failed" if errors else "pending_confirmation" if pending else "passed",
            "summary_zh": stage + " " + ("、".join((errors + pending)[:3]) or "与指定参考图一致。"),
            "evidence": {
                "drawing_sha256": digest, "references": self.bindings,
                "errors": errors, "pending": pending, **metrics,
            },
            "missing_evidence": ["sheet_reference_match"] if errors or pending else [],
        }

    def readback(self, delivery: dict[str, Any], *, live_native: bool = False) -> dict[str, Any]:
        """Accept only the DWG in verified, fresh evidence or the just-produced delivery."""
        from cad_skill_core.cad_cn import load

        ref = ((delivery.get("bound_files") or {}).get("delivered_dwg") or {})
        if not ref.get("path") or not ref.get("sha256"):
            raise ValueError("交付记录缺少可核实的 DWG 文件。")
        raw = Path(ref["path"])
        _reject_reparse_components(raw, "delivered_dwg")
        path = raw.resolve(strict=True)
        if path.suffix.lower() != ".dwg" or sha256_file(path) != ref["sha256"]:
            raise ValueError("交付 DWG 与本次验收记录不一致。")
        with tempfile.TemporaryDirectory(prefix="cad-sheet-readback-") as root:
            driver = delivery.get("driver") or {}
            scratch = Path(root) / "readback"
            if live_native:
                from cad_skill_core.cad_drivers.delivery_evidence import readback_via_selected_console

                result = readback_via_selected_console(path, scratch, driver)
                if (result.get("status") != "succeeded" or result.get("driver_id") != driver.get("driver_id")
                        or result.get("readback_dwg_sha256") != ref["sha256"]):
                    raise ValueError("指定原生控制台未能核实 DWG 图框或尺寸。")
                dxf = Path(result["dxf_path"])
                if sha256_file(dxf) != result["readback_dxf_sha256"]:
                    raise ValueError("原生控制台的回读结果已更改。")
                document = load(dxf, scratch)
            else:
                # Saved records can never authorize executing a desktop CAD program.
                reader = driver.get("readback_engine_id")
                document = load(path, scratch, **({"reader": reader} if reader else {}))
            result = self.check(document, ref["sha256"], readback=True)
        if sha256_file(path) != ref["sha256"]:
            raise ValueError("图框和尺寸核对期间交付 DWG 有变化。")
        return result
