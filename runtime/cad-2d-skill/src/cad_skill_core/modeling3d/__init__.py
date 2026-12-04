"""Parametric 3D solid/mesh modeling, 3D->2D projection, and manifold verification."""

from .adapters import generate_autocad_3d_script, probe_3d_capabilities
from .compiler3d import (
    Part3DFamily,
    compile_model3d_from_files,
    compile_model3d_from_fragments,
    compile_model3d_from_text,
)
from .exporters import (
    export_3d_dxf,
    export_binary_stl,
    export_glb,
    export_obj,
    export_step,
    render_isometric_png,
)
from .brep_kernel import (
    build_boolean_csg_3d_mesh,
    build_loft_3d_mesh,
    build_shell_3d_mesh,
    build_sweep_3d_mesh,
    probe_brep_backend,
)
from .hlr_projector import (
    build_hlr_multi_view_entities,
    extract_3d_mesh_from_dxf,
    load_3d_mesh_from_file,
    project_external_3d_file_to_2d,
    project_mesh_view_hlr,
    slice_mesh_section_front,
)
from .mesh_kernel import SolidMesh3D, build_solid_mesh
from .models import (
    BearingCap3D,
    Body3D,
    BooleanCSG3D,
    Box3D,
    BoxBoss3D,
    CSGPrimitive3D,
    CompoundSolid3D,
    CounterboreHole3D,
    Cylinder3D,
    CylinderBoss3D,
    ExtrudePolygon3D,
    Flange3D,
    Loft3D,
    LoftSection3D,
    Model3DSpec,
    RibbedBracket3D,
    ShellSolid3D,
    SlottedBracket3D,
    SpurGear3D,
    SteppedShaft3D,
    Sweep3D,
)
from .assembly_mates import (
    AssemblyFamily,
    AssemblyMateSpec,
    BearingCapAssemblyConfig,
    DAGStepSpec,
    FastenerStackRule,
    FlangeBoltedJointConfig,
    MateConstraintSpec,
    compute_dag_dirty_closure,
    propagate_generalized_assembly_change,
    solve_fastener_stack,
    validate_and_sort_dag,
    verify_fastener_stack_independently,
    verify_mates_from_exported_3d,
)
from .fixture_change_engine import (
    FEATURE_DEPENDENCY_DAG,
    DrillingJigConfig,
    propagate_fixture_engineering_change,
    run_three_round_fixture_change_acceptance,
    solve_fixture_mates_and_derived_state,
)
from .pipeline3d import load_model3d_spec, run_3d_task
from .projection import project_model3d_to_drawing_spec
from .verify import Audit3DIssue, Audit3DReport, verify_3d_artifacts

__all__ = [
    "Audit3DIssue",
    "Audit3DReport",
    "BearingCap3D",
    "Body3D",
    "Box3D",
    "BoxBoss3D",
    "CompoundSolid3D",
    "CounterboreHole3D",
    "Cylinder3D",
    "CylinderBoss3D",
    "ExtrudePolygon3D",
    "Flange3D",
    "Model3DSpec",
    "Part3DFamily",
    "RibbedBracket3D",
    "SlottedBracket3D",
    "SolidMesh3D",
    "SpurGear3D",
    "SteppedShaft3D",
    "build_solid_mesh",
    "compile_model3d_from_files",
    "compile_model3d_from_fragments",
    "compile_model3d_from_text",
    "export_3d_dxf",
    "export_binary_stl",
    "export_glb",
    "export_obj",
    "export_step",
    "generate_autocad_3d_script",
    "load_model3d_spec",
    "probe_3d_capabilities",
    "project_model3d_to_drawing_spec",
    "render_isometric_png",
    "run_3d_task",
    "verify_3d_artifacts",
]
