"""LibreDWG input compatibility and native dimension readback."""

from __future__ import annotations

from math import isclose
from pathlib import Path
import shutil
import subprocess

import ezdxf
from ezdxf.math import Vec3


def stage_dxf(source: Path, destination: Path) -> None:
    """Give LibreDWG 0.15 the rotation in the subclass its DXF reader consumes."""
    with source.open("rb") as src, destination.open("wb") as dst:
        binary = src.read(18) == b"AutoCAD Binary DXF"
        src.seek(0)
        if binary:
            shutil.copyfileobj(src, dst)
            return
        in_dimension = False
        aligned = False
        rotation = b""
        for code in src:
            value = src.readline()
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
    readback = dwg.with_suffix(".readback.dxf")
    process = subprocess.run(
        [str(reader), "-y", "-o", str(readback), str(dwg)],
        cwd=dwg.parent, capture_output=True, timeout=timeout, check=False,
    )
    if not 0 <= process.returncode < 128 or not readback.is_file():
        raise ValueError("DWG 回读失败")
    actual = _dimensions(readback)
    if actual.keys() != expected.keys():
        raise ValueError("DWG 回读后原生尺寸句柄集合发生变化")
    for handle, (kind, text, values) in expected.items():
        new_kind, new_text, new_values = actual[handle]
        if (kind != new_kind or text != new_text or len(values) != len(new_values)
                or not all(isclose(a, b, abs_tol=1e-7) for a, b in zip(values, new_values))):
            raise ValueError(f"DWG 回读尺寸 #{handle} 的类型、标注或测量值发生变化（{values} → {new_values}）")
    return len(expected)
