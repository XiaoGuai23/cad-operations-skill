"""LibreDWG input compatibility and native dimension readback."""

from __future__ import annotations

from math import isclose
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import ezdxf
from ezdxf.math import Vec3

_BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"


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
        try:
            process = subprocess.run(
                [str(reader), "-y", "-o", str(readback), str(dwg_resolved)],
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
