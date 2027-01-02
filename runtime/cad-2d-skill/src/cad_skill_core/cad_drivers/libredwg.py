"""LibreDWG input compatibility and native dimension readback."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import json
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import ezdxf
from ezdxf.math import Vec3

from ._libredwg_plot import _private_folder, verified_cli

_BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
# LibreDWG 0.15 writes this exact DXF trailer for an empty 5-byte preview.
# Feeding it back drops the empty stream until a subsequent ByLayer write.
_EMPTY_PREVIEW = b"  0\r\nSECTION\r\n  2\r\nTHUMBNAILIMAGE\r\n 90\r\n        5\r\n310\r\n\r\n  0\r\nENDSEC\r\n"
_EOF = b"  0\r\nEOF\r\n"
_ALTERNATES = {"dwg2dxf": "dwgread.exe", "dxf2dwg": "dwgwrite.exe"}


def alt_tool(primary: str, folder: Path) -> Path | None:
    """Only consider the pinned 0.15 sibling. Never search PATH for an alternate."""
    name = _ALTERNATES.get(primary.lower().removesuffix(".exe"))
    private = _private_folder()
    if name is None or not folder.is_absolute() or (private is not None and folder != private):
        return None
    tool = folder / name
    return tool if verified_cli(tool) else None


def _check_tool(tool: Path, primary: str) -> None:
    """Recheck packaged and alternate tools at use time, including the DLLs."""
    private = _private_folder()
    name = tool.name.lower()
    if private is not None and (tool.parent != private or name not in {primary + ".exe", _ALTERNATES[primary]}):
        raise ValueError("整合包转换工具路径不匹配")
    if private is not None or name in _ALTERNATES.values():
        if name not in {primary + ".exe", _ALTERNATES[primary]} or not verified_cli(tool):
            raise ValueError(f"LibreDWG 转换程序或依赖校验失败，请修复整合包：{tool.name}")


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


def _needs_local_copy(source: Path, cwd: Path) -> bool:
    # The PDF fast path can supply an original DXF or a DWG from another
    # staging directory. Neither can be addressed by a local ASCII basename.
    return os.name == "nt" and source.parent != cwd and not _cli_path(source, cwd).isascii()


def reader_command(exe: Path, src: Path, dst: Path) -> list[str]:
    """Build a full (never minimal) editable DXF export."""
    args = ["-O", "DXF"] if exe.name.lower() == "dwgread.exe" else ["-y"]
    return [str(exe), *args, "-o", _cli_path(dst, dst.parent), _cli_path(src, dst.parent)]


def finish_reader(exe: Path, dst: Path) -> None:
    """Undo the single Win64 CRT text-mode expansion on a private dwgread DXF.

    0.15 dwgread writes the exporter's CRLF through a Windows text stream.
    Only remove the extra CR if every line has that framing. Never modify
    drawing values, repair partial output or apply this to a normal dwg2dxf.
    """
    if exe.name.lower() != "dwgread.exe":
        return
    if dst.is_symlink() or not dst.is_file() or dst.resolve(strict=True) != dst.absolute():
        raise ValueError("备用读取器没有生成独立的 DXF 文件")
    # One short sibling keeps deeply nested Win64 workspaces under MAX_PATH.
    fd, filename = tempfile.mkstemp(prefix="r", dir=dst.parent)
    normalized = Path(filename)
    try:
        with os.fdopen(fd, "wb") as out, dst.open("rb") as src:
            if src.readline() != b"999\r\r\n" or src.readline() != b"LibreDWG 0.15\r\r\n":
                raise ValueError("备用读取器的 DXF 文件头不符合预期")
            src.seek(0)
            for line in src:
                if not line.endswith(b"\r\r\n"):
                    raise ValueError("备用读取器的 DXF 行结束符不一致")
                out.write(line[:-3] + b"\r\n")
        normalized.replace(dst)
    finally:
        normalized.unlink(missing_ok=True)


def _run_checked(command: list[str], *, cwd: str, env: dict[str, str], timeout: float,
                 ready: Callable[[], None] | None) -> None:
    """Signal only after launch and preserve the converter's output and errors."""
    if ready is None:
        subprocess.run(command, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=True)
        return
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            ready()
            out, err = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            child.kill()
            error.output, error.stderr = child.communicate()
            raise
        except BaseException:
            child.kill()
            child.wait()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, out, err)


def read_dwg(exe: Path, src: Path, dst: Path, *, env: dict[str, str], timeout: float,
             ready: Callable[[], None] | None = None) -> None:
    """Produce a private readback for the caller's normal full validation."""
    _check_tool(exe, "dwg2dxf")
    with ExitStack() as cleanup:
        if _needs_local_copy(src, dst.parent):
            folder = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="r", dir=dst.parent))
            src = Path(shutil.copyfile(src, Path(folder) / "input.dwg"))
        _run_checked(
            reader_command(exe, src, dst), cwd=str(dst.parent), env=env,
            timeout=timeout, ready=ready,
        )
    _check_tool(exe, "dwg2dxf")
    finish_reader(exe, dst)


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


def encode_dwg(writer: Path, source: Path, target: Path, *, env: dict[str, str],
               timeout: float, nonplot: tuple[str, ...], ready: Callable[[], None] | None = None) -> None:
    """Use the same delivery policy for Studio, cad-cn and formal plotting.

    The input can be the original drawing, even for an export with no dimensions.
    Keep that file and all evidence bound to it unchanged.
    """
    raw = source.read_bytes()
    if writer.name.lower() == "dwgwrite.exe" and raw.startswith(_BINARY_DXF_SENTINEL):
        # Both 0.15 CLIs can return success after dropping binary DXF entities.
        # Try a text copy only for the alternate. The caller still compares
        # the reopened DWG to the original binary source, never this copy.
        from ..dxf_metadata import save_dxf
        from ..dxf_safety import read_dxf_private

        with tempfile.TemporaryDirectory(prefix="binary-copy-", dir=target.parent) as folder:
            document = read_dxf_private(source)
            prepare_converter_input(document)
            text = Path(folder) / "converted.dxf"
            staged = Path(folder) / "rotations.dxf"
            save_dxf(document, text)
            stage_dxf(text, staged)
            cleaned = _encoder_bytes(staged.read_bytes())
    else:
        cleaned = _encoder_bytes(raw)
    if cleaned is raw and not _needs_local_copy(source, target.parent):
        _encode_private(writer, source, target, env=env, timeout=timeout, nonplot=nonplot, ready=ready)
        return
    with tempfile.TemporaryDirectory(prefix="drawing-copy-", dir=target.parent) as folder:
        private = Path(folder) / "input.dxf"
        private.write_bytes(cleaned)
        _encode_private(writer, private, target, env=env, timeout=timeout, nonplot=nonplot, ready=ready)


def _encode_private(writer: Path, source: Path, target: Path, *, env: dict[str, str],
                    timeout: float, nonplot: tuple[str, ...], ready: Callable[[], None] | None = None) -> None:
    """Encode a private candidate. The caller must still reopen and verify it."""
    def convert(destination: Path) -> None:
        _check_tool(writer, "dxf2dwg")
        options = ["-I", "DXF", "--as", "r2018"] if writer.name.lower() == "dwgwrite.exe" else []
        _run_checked(
            [str(writer), *options, "-y", "-o", _cli_path(destination, target.parent),
             _cli_path(source, target.parent)],
            cwd=str(target.parent), env=env, timeout=timeout, ready=ready,
        )
        _check_tool(writer, "dxf2dwg")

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
    return _document_dimensions(ezdxf.readfile(path))


def _document_dimensions(doc) -> dict:
    result = {}
    for block in doc.blocks:
        for dim in block.query("DIMENSION"):
            value = dim.get_measurement()
            values = tuple(value) if isinstance(value, Vec3) else (float(value),)
            result[dim.dxf.handle] = (dim.dimtype, dim.dxf.get("text", ""), values)
    return result


def check_native_dimensions(source: Path, dwg: Path, reader: Path | None, timeout: float) -> int:
    from .native_ops import _minimal_cli_tool_env

    expected = _dimensions(source)
    if reader is None:
        if expected:
            raise ValueError("需要 dwg2dxf 回读并核对原生尺寸")
        return 0
    dwg_resolved = Path(dwg).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="cad-libredwg-readback-") as tmp_dir:
        readback = Path(tmp_dir) / "readback.dxf"
        try:
            read_dwg(
                reader, dwg_resolved, readback, env=_minimal_cli_tool_env(Path(tmp_dir), reader),
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("DWG 回读失败") from exc
        if readback.is_symlink() or not readback.is_file():
            raise ValueError("DWG 回读失败")
        try:
            actual = _dimensions(readback)
        except (OSError, ezdxf.DXFError) as exc:
            raise ValueError("DWG 回读失败") from exc
    return _compare_dimensions(expected, actual)


def compare_native_dimensions(source: Path, readback: Path) -> int:
    """Compare the reopened drawing to the input independently of the conversion engine."""
    return _compare_dimensions(_dimensions(source), _dimensions(readback))


def _compare_dimensions(expected: dict, actual: dict, *, rel_tol: float = 1e-9) -> int:
    if actual.keys() != expected.keys():
        raise ValueError("DWG 回读后原生尺寸句柄集合发生变化")
    for handle, (kind, text, values) in expected.items():
        new_kind, new_text, new_values = actual[handle]
        if (
            kind != new_kind
            or text != new_text
            or len(values) != len(new_values)
            or not all(isfinite(a) and isfinite(b) and isclose(a, b, rel_tol=rel_tol, abs_tol=1e-7)
                       for a, b in zip(values, new_values))
        ):
            raise ValueError(f"DWG 回读尺寸 #{handle} 的类型、标注或测量值发生变化（{values} → {new_values}）")
    return len(expected)
