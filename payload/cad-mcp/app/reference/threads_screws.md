# Threads, screws, nuts and holes (BOSL2)

Always include std.scad FIRST - threading.scad and screws.scad depend on it:
```
include <BOSL2/std.scad>
include <BOSL2/threading.scad>   // threaded_rod, threaded_nut, acme/buttress threads
include <BOSL2/screws.scad>      // screw, screw_hole, nut, nut traps (also pulls in threading)
$slop = 0.15;   // printer clearance used by threads/screws (0.1-0.2 for most FDM printers)
```

## Threaded rods and nuts (metric-style, any size)
```openscad
include <BOSL2/std.scad>
include <BOSL2/threading.scad>
threaded_rod(d = 10, l = 30, pitch = 1.5, anchor = BOTTOM);
right(25) threaded_nut(nutwidth = 16, id = 10, h = 8, pitch = 1.5, anchor = BOTTOM);
right(50) acme_threaded_rod(d = 12, l = 40, tpi = 4, anchor = BOTTOM);          // trapezoidal
right(75) buttress_threaded_rod(d = 12, l = 30, pitch = 2, anchor = BOTTOM);
// threaded_rod(..., internal = true) is a threaded HOLE shape: subtract it (see below)
```
Threaded hole in a part:
```openscad
include <BOSL2/std.scad>
include <BOSL2/threading.scad>
diff()
cuboid([30, 30, 12], anchor = BOTTOM)
    tag("remove") position(TOP) threaded_rod(d = 10, l = 13, pitch = 1.5, internal = true, anchor = TOP);
```
Bottle / jar style: `threaded_rod(d = 40, l = 10, pitch = 4)` - large pitch prints better. For printed threads
smaller than M6, use a plain hole and a real screw or a heat-set insert instead.

## Standard screws, nuts and clearance holes
```openscad
include <BOSL2/std.scad>
include <BOSL2/screws.scad>
screw("M3", length = 12, head = "socket", anchor = BOTTOM);   // head = "socket" | "button" | "flat" | "pan" | "hex" | "none"
right(20) screw("M5x0.8", length = 20, head = "hex", drive = "none", anchor = BOTTOM);
right(40) nut("M4", thickness = "normal", anchor = BOTTOM);   // "thin" | "normal" | "thick"
// Hole shapes - subtract them (diff() + tag("remove"), or difference()):
//   screw_hole("M3", length = 20, head = "socket", counterbore = 3, anchor = TOP)   clearance + counterbore
//   screw_hole("M3", length = 20, head = "flat", anchor = TOP)                      countersunk
//   screw_hole("M4", length = 15, thread = true, anchor = TOP)                      tapped (threaded) hole
//   nut_trap_side(10, "M3")   nut_trap_inline(5, "M3")                               nut pockets
```
Example plate with four counterbored M3 holes:
```openscad
include <BOSL2/std.scad>
include <BOSL2/screws.scad>
diff()
cuboid([50, 50, 6], rounding = 3, edges = "Z", anchor = BOTTOM)
    position(TOP) grid_copies(spacing = 40, n = [2, 2])
        tag("remove") screw_hole("M3", length = 7, head = "socket", counterbore = 3.5, anchor = TOP);
```

## Plain-OpenSCAD hole sizes (no library)
| Fastener | Clearance hole | Tap / self-tap in plastic | Heat-set insert hole | Head counterbore |
|---|---|---|---|---|
| M2 | 2.4 | 1.7 | 3.2 | 4.0 dia, 2.2 deep |
| M2.5 | 2.9 | 2.1 | 3.6 | 5.0, 2.7 |
| M3 | 3.4 | 2.6 | 4.0-4.2 (5.7 deep) | 6.0, 3.2 |
| M4 | 4.5 | 3.4 | 5.6 | 7.5, 4.2 |
| M5 | 5.5 | 4.3 | 6.4 | 9.0, 5.2 |
Hex nut traps (across flats + 0.3): M3 5.8, M4 7.3, M5 8.3 -> `cylinder(d = af / cos(30), h = t, $fn = 6)`.
