# Worked examples (all render as-is)

## 1. Parametric box with a drop-in lid (plain OpenSCAD)
```openscad
/* [Box] */
inner = [70, 50, 30];   // inside size
wall = 2;               // [1.2:0.4:4]
floor_t = 1.6;
corner_r = 4;           // [1:10]
/* [Lid] */
lid_t = 2;
lip_h = 4;
gap = 0.3;              // fit clearance per side
/* [Hidden] */
$fn = 64;

module rbox(size, r) {
    hull() for (x = [r, size.x - r], y = [r, size.y - r]) translate([x, y, 0]) cylinder(h = size.z, r = r);
}
outer = [inner.x + 2 * wall, inner.y + 2 * wall, inner.z + floor_t];

// box
difference() {
    rbox(outer, corner_r);
    translate([wall, wall, floor_t]) rbox([inner.x, inner.y, inner.z + 1], max(corner_r - wall, 0.5));
}
// lid, printed upside down next to the box
translate([0, outer.y + 10, 0]) {
    rbox([outer.x, outer.y, lid_t], corner_r);
    translate([wall + gap, wall + gap, lid_t])
        difference() {
            rbox([inner.x - 2 * gap, inner.y - 2 * gap, lip_h], max(corner_r - wall - gap, 0.5));
            translate([wall, wall, -1]) rbox([inner.x - 2 * gap - 2 * wall, inner.y - 2 * gap - 2 * wall, lip_h + 2], 0.5);
        }
}
```

## 2. Shelf bracket with countersunk screw holes (BOSL2)
Wall plate lies against the wall at y = 0, the shelf arm sticks out along +Y, screws go in from the arm side.
```openscad
include <BOSL2/std.scad>
include <BOSL2/screws.scad>
width = 30;      // [15:80]
arm = 50;        // [20:120]
height = 60;     // [30:150]
thick = 5;       // [3:10]
rib = 4;         // gusset thickness
$fn = 48;

diff() {
    // wall plate and shelf arm
    cuboid([width, thick, height], rounding = 2, edges = "Y", anchor = BOTTOM + FRONT);
    cuboid([width, thick + arm, thick], rounding = 2, edges = "Z", anchor = BOTTOM + FRONT);
    // gusset on top of the arm: a triangle in the YZ plane, extruded along X
    translate([0, thick - 0.01, thick - 0.01]) rotate([90, 0, 90])
        linear_extrude(rib, center = true) polygon([[0, 0], [arm * 0.8, 0], [0, height * 0.45]]);
    // two countersunk M4 holes above the gusset; heads on the arm side (+Y), through to the wall
    tag("remove") for (z = [height * 0.65, height * 0.88])
        translate([0, thick, z]) xrot(-90) screw_hole("M4", length = thick + 1, head = "flat", anchor = TOP);
}
```
Orientation rule for holes: a hole made with `anchor = TOP` points down (-Z) from its anchor. `xrot(-90)` turns
it to point -Y (head facing +Y), `xrot(90)` to point +Y, `yrot(90)` to point -X.

## 3. Knurled knob for an M5 hex bolt
```openscad
d = 30;          // [15:60]
h = 15;          // [8:30]
ridges = 24;     // [8:48]
bolt_af = 8;     // across flats of the hex head
bolt_head_h = 3.5;
shaft_d = 5.4;
$fn = 64;

difference() {
    union() {
        cylinder(d = d - 2, h = h);
        for (i = [0 : ridges - 1]) rotate(i * 360 / ridges) translate([(d - 2) / 2, 0, 0]) cylinder(d = 2.4, h = h, $fn = 16);
    }
    translate([0, 0, -1]) cylinder(d = shaft_d, h = h + 2);
    translate([0, 0, -0.01]) cylinder(d = (bolt_af + 0.3) / cos(30), h = bolt_head_h + 0.2, $fn = 6);
}
```

## 4. 2D laser-cut plate (exports SVG / DXF / PDF)
```openscad
w = 120; hgt = 80; r = 6; hole = 4;
$fn = 48;
difference() {
    offset(r = r) offset(delta = -r) square([w, hgt]);
    for (x = [10, w - 10], y = [10, hgt - 10]) translate([x, y]) circle(d = hole);
    translate([w / 2, hgt / 2]) text("PANEL", size = 12, halign = "center", valign = "center");
}
```
Note: a 2D design (no linear_extrude) is rendered as a flat shape and exported as SVG/DXF.
