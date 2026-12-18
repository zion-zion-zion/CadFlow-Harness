# CadFlow Part API Reference

Use `import cadflow as cad`. Numeric arguments are unitless floats; choose one
consistent unit, normally millimetres, for the whole script.

## Current frontend

```python
with cad.Model() as model:
    box = model.box(width=20.0, depth=30.0, height=10.0)
    cylinder = model.cylinder(radius=3.0, height=14.0)
    profile = model.polyline(
        [(0, 0, 0), (20, 0, 0), (20, 10, 0), (0, 10, 0)],
        closed=True,
    )
    face = model.face(profile)
```

Common constructors include `box`, `cylinder`, `sphere`, `cone`, `polyline`,
`circle_profile`, `face`, `arc`, `interpolate`, `helix`, `bezier_surface`, and
`fit_surface`. Use `model.workplane(...).sketch(...)` for constrained planar
profiles.

## Continuous shells and domes

A hemispherical lid wall is one part. For example, in `build_model(model)`:

```python
r, wall = 120.0, 2.0  # illustrative millimetres, 0 < wall < r
shell = model.cut(model.sphere(r), model.sphere(r - wall))
upper = model.translate(model.box(2*r + 2, 2*r + 2, r + 1), -r - 1, -r - 1, 0)
return model.intersect(shell, upper)
```

The plain shell has two spherical faces and a planar lip. For a shallower
spherical cap of opening radius `a` and rise `h`, use `r=(a*a+h*h)/(2*h)`,
translate the concentric shell by `z=h-r`, and clip above the opening.
For general turned profiles use `sketch.to_native_face(model)` with true arcs
or splines, then one `model.revolve(face)` when `model.closed_wire` is available.
Older wheels only lower circles and straight segments; use exact sphere booleans
for a dome, never a stack of cones. Keep a handle or gasket separate if it
is manufactured separately. A smooth silhouette alone does not prove continuity.

## Point-grid checks

Use `model.fit_surface(points, tolerance=tol, degree_min=3, degree_max=8)`
for a finite rectangular grid of measured samples. Rows and columns must be
ordered consistently. `model.bezier_surface(points)` takes control points,
not interpolation targets. Both return an open surface, not a solid.

Before downstream features or preview, compare finite `bbox` extents and
positive `area` with the design. Stop on implausible scale even when
`validate().ok` is true. On builds with `face.curvature_samples`, inspect
bounded intermediate UV samples for overshoot. Only compare equal UV steps
with input points when their parameterization is known to match. Otherwise
use verified point-to-surface distances or report the error as unmeasured.
Older bundled wheels may lack sampling and automatic fit checks.

For a requested rigid part, close the intended volume and verify the final
solid. Check the runtime's STEP evidence for dimensions and surface types;
do not export artifacts from part source.

## Features and transforms

```python
solid = model.extrude(face, x=0.0, y=0.0, z=10.0)
turned = model.revolve(face, degrees=360.0, axis=(0, 0, 1), origin=(0, 0, 0))
lofted = model.loft((profile_a, profile_b), solid=True, ruled=False)
swept = model.sweep(face, path, solid=True, frenet=False)
rounded = model.fillet(solid, radius=1.0, edges=(0, 1))
beveled = model.chamfer(solid, distance=0.5, edges=(0, 1))
hollow = model.shell(solid, thickness=1.0, faces=(0,), tolerance=1e-3)

cut_part = model.cut(body, tool)
joined = model.union(left, right)
common = model.intersect(left, right)
placed = model.translate(shape, x=dx, y=dy, z=dz)
rotated = model.rotate(shape, degrees=90.0, axis=(0, 0, 1), origin=(0, 0, 0))
mirrored = model.mirror(shape, normal=(1, 0, 0), origin=(0, 0, 0))
scaled = model.scale(shape, factor=2.0, center=(0, 0, 0))
```

## Sketch boundary

```python
with model.workplane(origin=(10, 0, 5), normal=(0, 1, 0)) as plane:
    sketch = plane.sketch("mounting_profile")
    sketch = (sketch.add_point("a", 0, 0)
                    .add_point("b", 20, 0)
                    .add_point("c", 20, 10)
                    .add_point("d", 0, 10))
    sketch = (sketch.add_line("ab", "a", "b")
                    .add_line("bc", "b", "c")
                    .add_line("cd", "c", "d")
                    .add_line("da", "d", "a"))
    sketch = sketch.constrain_fix("a")
    solve = sketch.inspect(strict=False)
    face = sketch.to_native_face(model, strict=False)
```

## Replayable graph boundary

```python
@cad.model(graph_id="drilled_block")
def build_model():
    body = cad.make_box_rsolid(width=10, height=6, depth=2)
    tool = cad.make_cylinder_rsolid(radius=1, height=4, bottom_face_center=(0, 0, -1))
    result = cad.cut_rsolid(body, tool)
    cad.capture_result(value=result)
    return result

result = build_model()
replayed = result.replay()
```

Use `cad.export_model_json`, `cad.import_model_json`, and
`cad.replay_model_json` for explicit interchange. Do not infer final outputs
from arbitrary graph leaves when `capture_result` can declare them.

## Inspection and Harness output

Shape diagnostics are available as `kind`, `volume`, `area`, `length`,
`center_of_mass`, `bbox`, `topology`, `describe()`, `validate()`, and `mesh()`.
Always compare bbox extents (`xmax-xmin`, etc.), not only the origin.

```python
assert final_part.validate().to_dict()["ok"]
assert final_part.topology["solids"] == 1
assert final_part.volume > 0.0
```

Direct scripts can export with `shape.export_step(path)` and
`shape.export_stl(path, binary=True)`. CadFlow Harness source does not call
these methods: return the final Shape and let the runtime generate and verify
the canonical outputs.
