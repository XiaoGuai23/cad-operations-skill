"""Optional OpenCASCADE STEP transfer and checked solid boolean operations."""

from __future__ import annotations

import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def read_step(source: Path):
    from .step_integrity import validate_step_placement_axes

    try:
        from OCP.STEPControl import STEPControl_Reader
        from OCP.IFSelect import IFSelect_RetDone
    except ImportError as exc:
        raise RuntimeError("OpenCASCADE is unavailable. Install the step-hlr extra for this package.") from exc

    if source.suffix.lower() not in {".step", ".stp"} or not source.is_file():
        raise ValueError(f"Expected a .step or .stp input file: {source}")
    validate_step_placement_axes(source)
    reader = STEPControl_Reader()
    if reader.ReadFile(str(source)) != IFSelect_RetDone:
        raise ValueError(f"OpenCASCADE could not read {source.name}")
    reader.SetSystemLengthUnit(1.0)
    roots = reader.NbRootsForTransfer()
    if roots == 0 or reader.TransferRoots() != roots:
        raise ValueError(f"OpenCASCADE could not transfer all {roots} STEP roots")
    shape = reader.OneShape()
    if shape.IsNull():
        raise ValueError("STEP contains no transferable geometry")
    return shape


def _solid_volumes(shape, label):
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_SOLID, TopAbs_COMPOUND, TopAbs_COMPSOLID
    from OCP.TopoDS import TopoDS_Iterator

    if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
        raise ValueError(f"{label} is empty or has invalid topology")
    volumes = []
    pending = [shape]
    while pending:
        item = pending.pop()
        if item.ShapeType() in (TopAbs_COMPOUND, TopAbs_COMPSOLID):
            children = TopoDS_Iterator(item)
            while children.More():
                pending.append(children.Value())
                children.Next()
            continue
        if item.ShapeType() != TopAbs_SOLID:
            raise ValueError(f"{label} contains non-solid geometry")
        properties = GProp_GProps()
        BRepGProp.VolumeProperties_s(item, properties, True)
        volume = properties.Mass()
        if not math.isfinite(volume) or volume <= 0:
            raise ValueError(f"{label} contains a solid without positive volume")
        volumes.append(volume)
    if not volumes:
        raise ValueError(f"{label} contains no solids")
    return sorted(volumes)


def boolean_step(base: Path, tool: Path, operation: str, output: Path) -> dict:
    """Operate on both STEP operands in their original model coordinates."""
    base = Path(base).expanduser().resolve(strict=True)
    tool = Path(tool).expanduser().resolve(strict=True)
    output = Path(output).expanduser().absolute()
    if output.suffix.lower() not in {".step", ".stp"}:
        raise ValueError("boolean-step output must use a .step or .stp extension")
    if output.exists() and (output.samefile(base) or output.samefile(tool)):
        raise ValueError("boolean-step output must be separate from both input files")
    if os.path.lexists(output):
        raise ValueError("boolean-step output already exists. Choose a new STEP path.")
    if operation not in {"cut", "fuse", "common"}:
        raise ValueError(f"unsupported boolean operation: {operation}")

    base_shape, tool_shape = read_step(base), read_step(tool)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse, BRepAlgoAPI_Common
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Messenger, Message_PrinterOStream, Message_Fail
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs

    _solid_volumes(base_shape, "Base operand")
    _solid_volumes(tool_shape, "Tool operand")
    operators = {"cut": BRepAlgoAPI_Cut, "fuse": BRepAlgoAPI_Fuse, "common": BRepAlgoAPI_Common}
    algorithm = operators[operation](base_shape, tool_shape)
    if not algorithm.IsDone():
        raise ValueError(f"OpenCASCADE could not complete {operation}")
    result = algorithm.Shape()
    volumes = _solid_volumes(result, "Boolean result")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".step-boolean-", dir=output.parent) as temporary:
        staged = Path(temporary) / "result.step"
        writer = STEPControl_Writer()
        # Keep native transfer statistics off the CLI's JSON stream.
        process = writer.WS().TransferWriter().FinderProcess()
        process.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
        if writer.Transfer(result, STEPControl_AsIs) != IFSelect_RetDone:
            raise ValueError("OpenCASCADE could not transfer the boolean result to STEP")
        with staged.open("wb") as stream:
            if writer.WriteStream(stream) != IFSelect_RetDone:
                raise OSError("Could not write the boolean result to STEP")
        readback = _solid_volumes(read_step(staged), "STEP readback")
        if len(readback) != len(volumes) or not all(
            math.isclose(before, after, rel_tol=1e-6, abs_tol=1e-12)
            for before, after in zip(volumes, readback)
        ):
            raise ValueError("STEP readback changed the resulting solids or their volumes")
        # Publish only to the exact new name requested. Do not replace a
        # previous drawing, including one created during kernel processing.
        if os.name == "nt":
            staged.rename(output)
        else:
            os.link(staged, output)
    return {
        "status": "passed",
        "backend": "OpenCASCADE",
        "operation": operation,
        "output": str(output),
        "solid_count": len(volumes),
        "volume_mm3": sum(volumes),
        "readback_volume_mm3": sum(readback),
    }
