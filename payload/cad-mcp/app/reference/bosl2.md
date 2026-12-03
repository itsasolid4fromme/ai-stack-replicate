# BOSL2 essentials

```
include <BOSL2/std.scad>
```
BOSL2 shapes are **centered by default** (anchor = CENTER). Use `anchor = BOTTOM` to sit a shape on z = 0.
Direction constants: `TOP BOTTOM LEFT RIGHT FRONT BACK CENTER` (FRONT = -Y, BACK = +Y), combine with `+`,
e.g. `TOP + LEFT`, `BOTTOM + FRONT + LEFT`.

## Shapes with rounding / chamfers
```openscad
include <BOSL2/std.scad>
cuboid([60, 40, 20], rounding = 3, anchor = BOTTOM);                 // all edges rounded
cuboid([60, 40, 20], rounding = 3, edges = "Z", anchor = BOTTOM);    // only the vertical edges
cuboid([60, 40, 20], rounding = 3, except = BOTTOM, anchor = BOTTOM);// flat bottom edges (prints well)
cuboid([60, 40, 20], chamfer = 1, anchor = BOTTOM);
cyl(h = 20, d = 30, rounding = 2, anchor = BOTTOM);                  // rounding1 / rounding2 for one end
cyl(h = 20, d1 = 30, d2 = 20, chamfer2 = 1, anchor = BOTTOM);
tube(h = 20, od = 30, id = 26, anchor = BOTTOM);                     // or wall = 2
prismoid(size1 = [40, 40], size2 = [20, 20], h = 15, anchor = BOTTOM);
rect_tube(size = [40, 30], wall = 2, h = 20, rounding = 3, anchor = BOTTOM);
spheroid(d = 20);  torus(r_maj = 20, r_min = 4);
text3d("BOSL2", h = 2, size = 8, anchor = BOTTOM);
```

## Placing things: position / attach
```openscad
include <BOSL2/std.scad>
cuboid([50, 50, 10], anchor = BOTTOM)
    position(TOP) cyl(h = 20, d = 10, anchor = BOTTOM);             // child placed on the top face, not rotated
cuboid([50, 50, 10], anchor = BOTTOM)
    attach(RIGHT, BOTTOM) cyl(h = 15, d = 8);                       // child's BOTTOM glued to parent's RIGHT face (rotated)
```
`up(z) down(z) left(x) right(x) fwd(y) back(y)` are shortcuts for translate; `xrot() yrot() zrot()` for rotate.

## Holes and cut-outs: diff() + tag("remove")
```openscad
include <BOSL2/std.scad>
diff()
cuboid([60, 40, 10], rounding = 2, edges = "Z", anchor = BOTTOM) {
    tag("remove") position(TOP) cyl(h = 30, d = 5, anchor = CENTER);   // through hole in the middle
    tag("remove") position(TOP) up(0.01) cuboid([40, 20, 4], rounding = 1, edges = "Z", anchor = TOP); // pocket
}
```
Everything tagged "remove" (at any depth under `diff()`) is subtracted from the rest.
`tag("keep")` children survive the subtraction.

## Copies / patterns
```openscad
include <BOSL2/std.scad>
xcopies(spacing = 15, n = 4) cyl(h = 5, d = 8);                    // in a row along X, centered
back(30) ycopies(spacing = 12, n = 3) cuboid([8, 8, 4]);
back(80) grid_copies(spacing = 12, n = [4, 3]) cyl(h = 5, d = 4);  // 4 x 3 grid
fwd(60) grid_copies(spacing = [30, 20], size = [60, 40]) cyl(h = 3, d = 6);  // fills a 60 x 40 rectangle (3 x 3)
right(90) zrot_copies(n = 6, r = 25) cyl(h = 5, d = 6);            // around a circle
left(90) mirror_copy(LEFT) right(10) cuboid(5);                    // original + mirrored copy
```

## Paths and sweeps
```openscad
include <BOSL2/std.scad>
// 2D path FUNCTIONS (return point lists): rect([w,h], rounding=r), circle(d=), hexagon(d=), ellipse(d=[a,b]),
// arc(r=, angle=, n=), round_corners(path, radius=r), offset(path, r=)
p = [[0, 0], [30, 0], [30, 20]];
linear_sweep(rect([20, 10], rounding = 2), h = 15);                                  // extrude a 2D path
right(40) offset_sweep(rect([40, 30], rounding = 5), height = 10,
                       bottom = os_circle(r = 2), top = os_circle(r = 2));          // rounded top + bottom edges
fwd(50) path_sweep(circle(d = 4, $fn = 24), arc(r = 30, angle = 120, n = 30));       // tube along a path
back(40) linear_extrude(2) stroke(p, width = 2);                                     // stroke() = 2D line
back(70) linear_extrude(3) polygon(round_corners(square(30), radius = 5));           // rounded polygon
```

## Common mistakes
- Forgetting `anchor = BOTTOM` -> the part floats half below z = 0.
- `cyl()` uses `h`/`l` and `d`/`r`; it is BOSL2's centered cylinder (OpenSCAD `cylinder()` is not centered).
- `diff()` must be the parent of the shape with the `tag("remove")` children, not a sibling.
- `rounding` must be less than half of the smallest edge length.
