# OpenSCAD language essentials

Units: millimetres. Z is up. Everything is a value or a module; variables are set once per scope (last assignment wins).

## Customizer variables (put these at the top)
```openscad
/* [Size] */
width  = 60;    // [20:1:200]   slider min:step:max
depth  = 40;    // [20:200]
height = 25;
wall   = 2;     // [0.8:0.2:5]
/* [Options] */
lid    = true;                  // checkbox
style  = "round"; // [round, square]   dropdown
label  = "TOOLS";               // text
/* [Hidden] */
$fn = 64;       // circle resolution (or: $fa = 2; $fs = 0.4;)
eps = 0.01;     // overlap for clean booleans
```
Everything after `/* [Hidden] */` is not offered as a parameter. Only literal values are customizable
(not expressions like `w = d*2`).

## 3D primitives
```openscad
cube([x, y, z]);                 // corner at origin
cube([x, y, z], center = true);
cube(10);                        // 10x10x10
sphere(r = 5);                   // or d = 10
cylinder(h = 10, r = 5);         // or d = 10; cone: r1 = 5, r2 = 2 (or d1/d2); center = true
polyhedron(points = [...], faces = [...]);   // faces listed clockwise seen from outside
```

## 2D primitives (for extrusion or laser/CNC)
```openscad
square([x, y]); square(10, center = true);
circle(r = 5);  circle(d = 10);
polygon([[0,0], [20,0], [10,15]]);
text("Hi", size = 10, font = "Liberation Sans:style=Bold", halign = "center", valign = "center");
offset(r = 2) square(10);        // round outward; offset(delta = -1) shrinks with sharp corners
```

## 2D -> 3D
```openscad
linear_extrude(height = 5) square(10);
linear_extrude(height = 20, twist = 90, scale = 0.5, slices = 40) square(10, center = true);
rotate_extrude($fn = 96) translate([20, 0]) circle(r = 4);         // torus; 2D shape must be at x >= 0
rotate_extrude(angle = 180) translate([10, 0]) square([2, 5]);
```

## Transforms (apply to the child that follows)
```openscad
translate([x, y, z]) ...
rotate([ax, ay, az]) ...         // degrees, applied X then Y then Z
rotate(a = 30, v = [0, 0, 1]) ...
scale([sx, sy, sz]) ...
mirror([1, 0, 0]) ...            // mirror across the YZ plane
resize([60, 0, 0], auto = true) ...
multmatrix(m) ...
color("steelblue") ...           // or color([r, g, b, a]) or "#4682b4" - kept in 3MF export
```

## Booleans
```openscad
union()        { a(); b(); }
difference()   { body(); hole1(); hole2(); }     // first child minus all others
intersection() { a(); b(); }
hull()         { translate([0,0,0]) sphere(2); translate([20,0,0]) sphere(2); }   // convex hull
minkowski()    { cube([20, 20, 5]); sphere(1); }  // rounds edges, adds 2*r to size; slow on big meshes
```
Make cutting tools a little longer than the part (e.g. `translate([0,0,-1]) cylinder(h = height + 2, ...)`)
so there are no zero-thickness skins.

## Control flow, lists, functions, modules
```openscad
for (i = [0 : 5])          translate([i * 12, 0, 0]) cube(10);    // 0..5 inclusive
for (i = [0 : 2 : 10])     ...                                     // start:step:end
for (p = [[0,0], [10,5]])  translate(p) circle(2);
for (a = [0 : 60 : 359])   rotate(a) translate([15, 0]) circle(3);
if (lid) { ... } else { ... }
x = cond ? 1 : 2;
pts = [for (i = [0 : 10]) [i, i * i]];       // list comprehension
let (r = d / 2) ...
function area(r) = PI * r * r;
module rounded_box(size, r = 2) {
    hull() for (x = [r, size.x - r], y = [r, size.y - r])
        translate([x, y, 0]) cylinder(h = size.z, r = r);
}
module ring(od, id, h) { difference() { cylinder(h = h, d = od); translate([0, 0, -1]) cylinder(h = h + 2, d = id); } }
module place() { for (i = [0 : $children - 1]) translate([i * 20, 0, 0]) children(i); }
echo(str("volume = ", w * d * h));           // shown in the tool result
assert(wall > 0, "wall must be positive");
```
Built-ins: `len, concat, norm, cross, max, min, abs, round, floor, ceil, sqrt, pow, sin, cos, tan (degrees),
atan2, lookup, search, str, chr, ord, is_num, is_list, is_undef, PI`.

## Useful patterns
- Rounded box: `hull()` of 4 cylinders (above), or BOSL2 `cuboid([x,y,z], rounding = r)`.
- Shell / hollow: `difference() { outer(); translate([wall, wall, wall]) inner(); }`
- Counterbored hole: two cylinders - narrow full depth + wide shallow.
- Fillet along a 2D outline: `linear_extrude` of `offset(r = +r) offset(delta = -r)` of the outline.
- Arrays: `for (x = [0 : n - 1], y = [0 : m - 1]) translate([x * pitch, y * pitch, 0]) peg();`
- `%` prefix = ghost (shown in preview only, not exported); `*` = disable; `!` = show only this; `#` = highlight.

## Libraries available here
- `include <BOSL2/std.scad>` - the big one (rounded shapes, attachments, sweeps). See topic `bosl2`.
- `include <BOSL2/threading.scad>`, `include <BOSL2/screws.scad>` - see topic `threads_screws`.
- MCAD: `use <MCAD/involute_gears.scad>` (`gear(...)`), `use <MCAD/boxes.scad>` (`roundedBox(size, radius, sidesonly)`),
  `include <MCAD/nuts_and_bolts.scad>`.
