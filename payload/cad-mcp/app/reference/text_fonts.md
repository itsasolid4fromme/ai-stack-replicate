# Text, fonts and labels

```
text(t, size = 10, font = "Liberation Sans", halign = "left", valign = "baseline", spacing = 1, direction = "ltr");
```
- `size` is roughly the cap height in mm. halign: left | center | right. valign: top | center | baseline | bottom.
- Fonts installed: **Liberation Sans**, Liberation Serif, Liberation Mono, DejaVu Sans, DejaVu Serif, DejaVu Sans Mono.
  Styles: `"Liberation Sans:style=Bold"`, `"DejaVu Sans:style=Bold Oblique"`, `"Liberation Mono:style=Regular"`.
- Minimum printable: size >= 4 mm for raised text, stroke width >= 0.8 mm; engrave >= 0.6 mm deep.

## Raised (embossed) label on top of a plate
```openscad
$fn = 48;
plate = [80, 25, 3];
cube(plate);
color("black") translate([plate.x / 2, plate.y / 2, plate.z])
    linear_extrude(1) text("HELLO", size = 10, font = "Liberation Sans:style=Bold", halign = "center", valign = "center");
```

## Engraved (cut-in) label
```openscad
difference() {
    cube([80, 25, 4]);
    translate([40, 12.5, 4 - 0.8])
        linear_extrude(1) text("HELLO", size = 10, halign = "center", valign = "center");
}
```

## Text on a vertical face
```openscad
cube([60, 20, 30]);
translate([30, 0, 15]) rotate([90, 0, 0])
    linear_extrude(0.8) text("FRONT", size = 7, halign = "center", valign = "center");
```

## Text around a cylinder
```openscad
r = 20; h = 20; msg = "PARAMETRIC";
cylinder(r = r, h = h, $fn = 96);
for (i = [0 : len(msg) - 1])
    rotate([0, 0, -i * 360 / 24]) translate([0, -r, h / 2]) rotate([90, 0, 0])
        linear_extrude(1) text(msg[i], size = 5, halign = "center", valign = "center");
```
BOSL2 alternative: `text3d("Hi", h = 2, size = 10, anchor = BOTTOM)`, and `path_text(path, "text", ...)` for text
along a curve.
