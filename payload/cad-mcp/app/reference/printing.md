# Designing for FDM 3D printing (0.4 mm nozzle)

## Geometry rules
- **Sit the part on z = 0** with its largest flat face down. The tool result warns when the lowest Z is not 0.
- **Walls**: >= 1.2 mm (3 perimeters ~ 1.2-1.6 mm); structural parts 2-3 mm. Use multiples of 0.4.
- **Floors/roofs**: >= 0.8-1.2 mm (several layers at 0.2 mm).
- **Overhangs**: up to ~45° print without supports. Use 45° chamfers instead of flat ceilings; round holes in vertical
  walls can be teardrop-shaped (`rotate([90,0,0]) hull(){cylinder(d=d); rotate(45) cube(d/2)}` idea, or BOSL2 `teardrop()`).
- **Bridges**: flat spans up to ~20 mm are fine.
- **Fillets** on the bed edge cause elephant-foot problems - prefer a small **chamfer** (0.4-0.6 mm) on bottom edges,
  fillets elsewhere.
- **Minimum feature**: ~0.8 mm wide, ~0.4 mm tall details; text >= 4 mm high.

## Clearances (for parts that fit together)
| Fit | Gap per side |
|---|---|
| Press fit | 0.05-0.1 mm |
| Snug / sliding | 0.15-0.2 mm |
| Loose / lid | 0.3-0.4 mm |
| Print-in-place hinge | 0.4-0.5 mm |
- Holes print slightly small: add +0.2-0.3 mm to the diameter (or use the tables in `threads_screws`).
- Lid that drops into a box: inner lip = box inner size - 2 × 0.3 mm.

## Strength
- Layers are weakest when pulled apart (Z direction) - orient so loads run along the layers.
- Add ribs / gussets rather than thick solid blocks; round internal corners (r >= 1 mm) to avoid cracks.
- Screw bosses: outer diameter >= 2.2 × screw diameter.

## Snap fits and lids
- Cantilever snap: length >= 5 × thickness, hook depth 0.5-1 mm, thickness 1.2-1.6 mm.
- Living hinges do not work well in PLA; use PETG/TPU or a pin hinge.

## Mesh quality
- Use `$fn = 64` (or `$fa = 2; $fs = 0.4`) for round parts; 128+ only for large circles.
- Overlap boolean cutters by 0.01-1 mm so no zero-thickness skins remain; the tool reports when a mesh is not manifold.
- Very high `$fn` with `minkowski()` is slow - prefer BOSL2 rounding options or `hull()`.

## Weight estimate
The tool reports volume and PLA weight at 100 % infill. A typical 15-20 % infill print with 3 walls weighs about
35-50 % of that for chunky parts, 70-100 % for thin-walled parts.
