"""LibreDWG input compatibility and native dimension readback."""

from __future__ import annotations

import json
from math import isclose
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import ezdxf
from ezdxf.math import Vec3

_BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
# LibreDWG 0.15 writes this exact DXF trailer for an empty 5-byte preview.
# Feeding it back drops the empty stream until a subsequent ByLayer write.
_EMPTY_PREVIEW = b"  0\r\nSECTION\r\n  2\r\nTHUMBNAILIMAGE\r\n 90\r\n        5\r\n310\r\n\r\n  0\r\nENDSEC\r\n"
_EOF = b"  0\r\nEOF\r\n"


def _encoder_bytes(raw: bytes) -> bytes:
    from ..writer_copy import clean_dxf_bytes

    if raw.startswith(_BINARY_DXF_SENTINEL):
        return raw
    cleaned, _ = clean_dxf_bytes(raw)
    if cleaned.endswith(b"\r\n" + _EMPTY_PREVIEW + _EOF):
        return cleaned[:-len(_EMPTY_PREVIEW + _EOF)] + _EOF
    return cleaned


def nonplot_layers_for_writer(doc, writer: Path) -> tuple[str, ...]:
    """Only the pinned Windows encoder is known to force the DWG plot bit."""
    names = tuple(layer.dxf.name for layer in doc.layers
                  if layer.dxf.name.casefold() != "defpoints" and layer.dxf.get("plot", 1) == 0)
    if names:
        from ._libredwg_plot import supported

        if supported(writer):
            return names
    return ()


def _cli_path(path: Path, cwd: Path) -> str:
    # The Win64 converter parses narrow argv. Keep Unicode parent directories
    # in CreateProcessW's working directory and pass ASCII staging names.
    if os.name == "nt" and not str(path).isascii():
        try:
            relative = path.relative_to(cwd)
        except ValueError:
            return str(path)
        if str(relative).isascii():
            return str(relative)
    return str(path)


def encode_dwg(writer: Path, source: Path, target: Path, *, env: dict[str, str],
               timeout: float, nonplot: tuple[str, ...]) -> None:
    """Use the same delivery policy for Studio, cad-cn and formal plotting.

    The input can be the original drawing, even for an export with no dimensions.
    Keep that file and all evidence bound to it unchanged.
    """
    raw = source.read_bytes()
    cleaned = _encoder_bytes(raw)
    if cleaned is raw:
        _encode_private(writer, source, target, env=env, timeout=timeout, nonplot=nonplot)
        return
    with tempfile.TemporaryDirectory(prefix="drawing-copy-", dir=target.parent) as folder:
        private = Path(folder) / "input.dxf"
        private.write_bytes(cleaned)
        _encode_private(writer, private, target, env=env, timeout=timeout, nonplot=nonplot)


def _encode_private(writer: Path, source: Path, target: Path, *, env: dict[str, str],
                    timeout: float, nonplot: tuple[str, ...]) -> None:
    """Encode a private candidate. The caller must still reopen and verify it."""
    def convert(destination: Path) -> None:
        subprocess.run(
            [str(writer), "-y", "-o", _cli_path(destination, target.parent), _cli_path(source, target.parent)],
            cwd=str(target.parent), env=env, capture_output=True, timeout=timeout, check=True,
        )

    if not nonplot:
        convert(target)
        return

    # LibreDWG 0.15 forces plotflag=1 on DXF input. Only alter this bit on
    # the intermediate DWG. Do not edit the drawing returned by dwg2dxf.
    worker = Path(__file__).with_name("_libredwg_plot.py").resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="layer-plot-", dir=target.parent) as folder:
        stage = Path(folder)
        convert(stage / "input.dwg")
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(worker), str(writer.resolve(strict=True))],
            cwd=stage, env=env, capture_output=True, timeout=timeout, check=False,
            input=json.dumps(nonplot, ensure_ascii=True).encode("ascii"),
        )
        corrected = stage / "output.dwg"
        if result.returncode or corrected.is_symlink() or not corrected.is_file() or not corrected.stat().st_size:
            raise ValueError("LibreDWG 禁打图层写入或对象核对失败，未采用该 DWG")
        with corrected.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)


def prepare_converter_input(doc) -> bool:
    """Adapt a private, independently loaded drawing for LibreDWG encoding."""
    legacy = doc.dxfversion == ezdxf.DXF12
    if legacy:
        # The R12 loader can retain the record handle in the pattern tags.
        # Modern export already writes it in the record header. A second 5
        # can produce duplicate ByLayer records on DWG readback.
        for linetype in doc.linetypes:
            tags = linetype.pattern_tags.tags
            handles = [tag.value for tag in tags if tag.code == 5]
            if handles:
                if handles != [linetype.dxf.handle]:
                    raise ValueError(f"ambiguous R12 linetype handle for {linetype.dxf.name}")
                tags.remove_tags({5})
        # LibreDWG 0.15 reads legacy GBK as UTF-8 and assigns a zero line
        # weight to layers without group 370. Preserve the reader's decoded
        # text, units and defaults by writing a modern private input.
        doc.dxfversion = ezdxf.DXF2010
    return prepare_paper_views(doc) or legacy


def prepare_paper_views(doc) -> bool:
    """Keep floating views and their layer names intact on a private converter input."""
    from .roundtrip import _implicit_main_viewport

    changed = False
    for layout in doc.layouts:
        if not layout.is_any_paperspace:
            continue
        if _implicit_main_viewport(layout) is not None:
            main = layout.add_new_main_viewport()
            main.dxf.layer = "0"
            changed = True
        # page_setup() can reference VIEWPORTS without declaring it.
        for viewport in layout.viewports():
            name = viewport.dxf.layer
            if name not in doc.layers:
                doc.layers.add(name)
                changed = True
    return changed


def stage_dxf(source: Path, destination: Path) -> None:
    """Give LibreDWG 0.15 the rotation in the subclass its DXF reader consumes."""
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=dest.parent,
        prefix=f".{dest.stem}-stage-",
        suffix=".dxf",
        delete=False,
    ) as dst:
        tmp_path = Path(dst.name)
        try:
            with Path(source).open("rb") as src:
                header = src.read(len(_BINARY_DXF_SENTINEL))
                binary = header == _BINARY_DXF_SENTINEL or header.startswith(b"AutoCAD Binary DXF")
                src.seek(0)
                if binary:
                    shutil.copyfileobj(src, dst)
                else:
                    in_dimension = False
                    aligned = False
                    rotation = b""
                    for code in src:
                        value = src.readline()
                        if not value:
                            dst.write(code)
                            break
                        tag = code.strip()
                        if tag == b"0":
                            in_dimension = value.strip() == b"DIMENSION"
                            aligned = False
                            rotation = b""
                        dst.write(code)
                        dst.write(value)
                        if in_dimension and tag == b"100":
                            subclass = value.strip()
                            if subclass == b"AcDbRotatedDimension" and rotation:
                                # Keep the original tag for other readers. Only this private
                                # encoder input gets the duplicate under the rotated subclass.
                                dst.write(rotation)
                            aligned = subclass == b"AcDbAlignedDimension"
                        elif aligned and tag == b"50":
                            rotation = code + value
            dst.flush()
        except Exception:
            dst.close()
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _dimensions(path: Path) -> dict:
    doc = ezdxf.readfile(path)
    result = {}
    for block in doc.blocks:
        for dim in block.query("DIMENSION"):
            value = dim.get_measurement()
            values = tuple(value) if isinstance(value, Vec3) else (float(value),)
            result[dim.dxf.handle] = (dim.dimtype, dim.dxf.get("text", ""), values)
    return result


def check_native_dimensions(source: Path, dwg: Path, reader: Path | None, timeout: float) -> int:
    expected = _dimensions(source)
    if reader is None:
        if expected:
            raise ValueError("需要 dwg2dxf 回读并核对原生尺寸")
        return 0
    dwg_resolved = Path(dwg).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="cad-libredwg-readback-") as tmp_dir:
        readback = Path(tmp_dir) / "readback.dxf"
        if os.name == "nt" and not str(dwg_resolved).isascii():
            import shutil
            staged = Path(tmp_dir) / "input.dwg"
            shutil.copyfile(dwg_resolved, staged)
            dwg_resolved = staged
        try:
            process = subprocess.run(
                [str(reader), "-y", "-o", _cli_path(readback, Path(tmp_dir)), _cli_path(dwg_resolved, Path(tmp_dir))],
                cwd=tmp_dir,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("DWG 回读失败") from exc
        if not 0 <= process.returncode < 128 or not readback.is_file():
            raise ValueError("DWG 回读失败")
        try:
            actual = _dimensions(readback)
        except (OSError, ezdxf.DXFError) as exc:
            raise ValueError("DWG 回读失败") from exc
    if actual.keys() != expected.keys():
        raise ValueError("DWG 回读后原生尺寸句柄集合发生变化")
    for handle, (kind, text, values) in expected.items():
        new_kind, new_text, new_values = actual[handle]
        if (
            kind != new_kind
            or text != new_text
            or len(values) != len(new_values)
            or not all(isclose(a, b, abs_tol=1e-7) for a, b in zip(values, new_values))
        ):
            raise ValueError(f"DWG 回读尺寸 #{handle} 的类型、标注或测量值发生变化（{values} → {new_values}）")
    return len(expected)
