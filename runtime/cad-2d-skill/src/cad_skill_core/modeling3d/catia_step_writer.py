"""Write one flat STEP assembly from already verified part files and rigid poses."""

from __future__ import annotations

from io import BytesIO
import math
from pathlib import Path

import numpy as np

from .step_brep import read_step


def _name(value: object) -> str:
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise ValueError("Expected a non-empty printable STEP name without surrounding spaces")
    return value


def _inputs(part_steps: dict[str, Path], occurrences: list[dict]):
    definitions = {}
    placements = {}
    for row in occurrences:
        key = row.get("reference_document_id")
        if not isinstance(key, str) or not key or key not in part_steps:
            raise ValueError("Every STEP occurrence requires a known reference document ID")
        name = _name(row.get("reference_name"))
        instance = _name(row.get("instance_name"))
        if definitions.setdefault(key, name) != name or instance in placements:
            raise ValueError("Inconsistent STEP reference name or duplicate instance name")
        matrix = np.asarray(row.get("world_transform_4x4"))
        if (matrix.shape != (4, 4) or matrix.dtype.kind not in "iuf" or not np.isfinite(matrix).all()
                or not np.array_equal(matrix[3], [0, 0, 0, 1])):
            raise ValueError("Expected a finite homogeneous STEP placement matrix")
        matrix = matrix.astype(float)
        rotation = matrix[:3, :3]
        if (not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-9, rtol=0)
                or not math.isclose(np.linalg.det(rotation), 1.0, abs_tol=1e-9)):
            raise ValueError("STEP placement must be a proper rigid transform")
        placements[instance] = (key, matrix)
    if not definitions or definitions.keys() != part_steps.keys() or len(set(definitions.values())) != len(definitions):
        raise ValueError("Expected one uniquely named STEP definition per referenced document")
    return definitions, placements


def _volumes(shape) -> list[float]:
    """Keep auxiliary curves in the exported part, measuring only solid bodies."""
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    if shape.IsNull() or TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More():
        raise ValueError("STEP assembly part contains a loose surface or null shape")
    bodies = TopExp_Explorer(shape, TopAbs_SOLID)
    volumes = []
    while bodies.More():
        solid = bodies.Current()
        if not BRepCheck_Analyzer(solid).IsValid():
            raise ValueError("STEP assembly part contains an invalid solid")
        properties = GProp_GProps()
        BRepGProp.VolumeProperties_s(solid, properties, 1e-7, True)
        value = properties.Mass()
        if not math.isfinite(value) or value <= 0:
            raise ValueError("STEP assembly solid must have finite positive volume")
        volumes.append(value)
        bodies.Next()
    if not volumes:
        raise ValueError("STEP assembly part contains no solids")
    return sorted(volumes)


def _readback(stream, root_name, definitions, placements, volumes):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label, TDF_LabelSequence
    from OCP.TDocStd import TDocStd_Document
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    from .step_xcaf import _label_entry_key, _ocp_instance_names

    def name(label):
        attr = TDataStd_Name()
        if not label.FindAttribute(TDataStd_Name.GetID_s(), attr):
            raise ValueError("STEP assembly readback lost a label")
        return attr.Get().ToExtString()

    stream.seek(0)
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    if reader.ReadStream("assembly.step", stream) != IFSelect_RetDone or not reader.Transfer(doc):
        raise ValueError("OpenCASCADE could not read the exported STEP assembly")
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    roots = TDF_LabelSequence()
    tool.GetFreeShapes(roots)
    if roots.Length() != 1 or name(roots.Value(1)) != root_name:
        raise ValueError("STEP readback changed the assembly root")
    components = TDF_LabelSequence()
    tool.GetComponents_s(roots.Value(1), components, False)
    if components.Length() != len(placements):
        raise ValueError("STEP readback changed the assembly occurrence count")
    names = _ocp_instance_names(reader, tool)
    if len(names) != len(placements):
        raise ValueError("STEP readback could not uniquely identify every instance name")
    remaining = placements.copy()
    labels = {}
    error = 0.0
    total = 0.0
    measured = {}
    for index in range(1, components.Length() + 1):
        component = components.Value(index)
        instance = names.get(_label_entry_key(component))
        target = TDF_Label()
        if instance not in remaining or not tool.GetReferredShape_s(component, target):
            raise ValueError("STEP readback changed an instance name or reference")
        key, expected = remaining.pop(instance)
        if (tool.IsAssembly_s(target) or name(target) != definitions[key]
                or not target.IsEqual(labels.setdefault(key, target))):
            raise ValueError("STEP readback changed a shared part definition")
        pose = tool.GetLocation_s(component).Transformation()
        matrix = np.array([[pose.Value(i, j) for j in range(1, 5)] for i in range(1, 4)])
        if not np.allclose(matrix, expected[:3], atol=1e-7, rtol=0):
            raise ValueError(f"STEP readback changed the placement of {instance}")
        error = max(error, float(np.max(np.abs(matrix - expected[:3]))))
        if key not in measured:
            actual = _volumes(tool.GetShape_s(target))
            before = volumes[key]
            if len(actual) != len(before) or not np.allclose(before, actual, atol=1e-12, rtol=1e-6):
                raise ValueError("STEP readback changed the part's solid count or volume")
            measured[key] = sum(actual)
        total += measured[key]
    return error, total


def write_verified_step_assembly(
    output: Path, *, root_name: str, part_steps: dict[str, Path], occurrences: list[dict],
) -> dict:
    """Publish only a verified new STEP. Poses map local mm to world mm using column vectors."""
    output = Path(output)
    if output.suffix.casefold() not in {".stp", ".step"}:
        raise ValueError("Expected a .step or .stp assembly output")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    _name(root_name)
    definitions, placements = _inputs(part_steps, occurrences)
    try:
        from OCP.gp import gp_Trsf
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
        from OCP.STEPCAFControl import STEPCAFControl_Writer
        from OCP.STEPControl import STEPControl_AsIs
        from OCP.TCollection import TCollection_ExtendedString as Text
        from OCP.TDataStd import TDataStd_Name
        from OCP.TDocStd import TDocStd_Document
        from OCP.TopLoc import TopLoc_Location
        from OCP.XCAFDoc import XCAFDoc_DocumentTool
    except ImportError as exc:
        raise RuntimeError("STEP assembly output requires OpenCASCADE with STEPCAF support") from exc

    doc = TDocStd_Document(Text("MDTV-XCAF"))
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    root = tool.NewShape()
    TDataStd_Name.Set_s(root, Text(root_name, True))
    labels = {}
    volumes = {}
    for key, name in definitions.items():
        shape = read_step(Path(part_steps[key]))
        volumes[key] = _volumes(shape)
        labels[key] = tool.AddShape(shape, False)
        TDataStd_Name.Set_s(labels[key], Text(name, True))
    for instance, (key, matrix) in placements.items():
        pose = gp_Trsf()
        pose.SetValues(*matrix[:3].ravel().tolist())
        component = tool.AddComponent(root, labels[key], TopLoc_Location(pose))
        TDataStd_Name.Set_s(component, Text(instance, True))
    tool.UpdateAssemblies()
    writer = STEPCAFControl_Writer()
    writer.SetNameMode(True)
    process = writer.ChangeWriter().WS().TransferWriter().FinderProcess()
    process.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
    with BytesIO() as stream:
        if not writer.Transfer(doc, STEPControl_AsIs) or writer.WriteStream(stream) != IFSelect_RetDone:
            raise ValueError("OpenCASCADE could not export the STEP assembly")
        error, readback = _readback(stream, root_name, definitions, placements, volumes)
        with output.open("xb") as target:
            target.write(stream.getbuffer())
    return {
        "status": "passed", "backend": "OpenCASCADE STEPCAF", "output": str(output),
        "root_name": root_name, "reference_count": len(definitions), "occurrence_count": len(placements),
        "solid_count": sum(len(volumes[key]) for key, _ in placements.values()),
        "volume_mm3": sum(sum(volumes[key]) for key, _ in placements.values()),
        "readback_volume_mm3": readback, "max_transform_error": error,
    }
