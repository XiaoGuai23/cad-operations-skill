# Reducer housing delivery regression

This synthetic control part was reconstructed from three projections of a purpose-built FreeCAD solid. The original incident report and customer drawing were unavailable. The fixture contains no private CAD data. Its dimensions are for regression testing only.

The control is 176 × 72 × 112 mm. It has a hollow wall, two bearing seats, four mounting holes, 94 source entities and nine native dimensions. The negative cases preserve the underlying requirements and deliberately change the output or evidence. The tests check frame overflow, overlapping and misaligned views, degenerate geometry, missing and displaced holes, deleted or altered dimensions, collisions, readiness and forged records. Related tests include non-mechanical exemptions, readback and source provenance.

Run from `runtime/cad-2d-skill` with the development dependencies installed.

```sh
python -m pytest tests/integration/test_reducer_housing_release.py tests/integration/test_drawing_baseline.py tests/integration/test_workflow_entrypoints.py tests/unit/test_sheet_review_structure.py
```

Generate the task via the test fixture to create the companion `project.md` and its hash. Keep the generated audit and manifest with the DXF. A score or successful file conversion alone cannot approve a release.
