# Hong Kong 1:1 visual quality references

## Full-map target

- Deliver one selectable, 1:1 free-roam track for Hong Kong, with connected
  public motor roads and the driving-test areas. Verify pit starts, respawns
  and continuous collision through junctions, bridges, tunnels and region seams.
- Author a representative 300–500 m waterside road and an urban street as
  reusable examples for extending the visual standard across the map. Check them at
  driver height against **Hong Kong Full Map** for road markings, barriers,
  pavement, façades, tree cover, water edges and lighting at day and dusk.
- Aim for 60 FPS at 2560 × 1440 on the RTX 4060 Laptop GPU with high-detail
  settings in solo Practice. Record the settings, frame times, VRAM use and
  loading time during an in-game drive. Use distance-based detail for scenery.

## Hong Kong Full Map

The local **Hong Kong Full Map** layout (`Hong Kong`, layout `HK`) matches
the reference screenshot of a curved waterside road at dusk. Its layout
loads 34 KN5 files totalling 7.64 GB. Its CSP configuration includes 199
light series, water materials, grass and rain effects, and mesh adjustments.
The preview shows double white centre lines, a textured concrete parapet,
small barrier lights, water reflections and layered tree cover. The local
installation was inspected read-only.

The current one-map development build applies photographed asphalt and
ground textures across the 55 regional models and includes source façade
atlases on reviewed buildings in Kam Tin. A comparable waterside section
needs a smooth road profile, individually placed markings and barriers,
water edges, hillside vegetation and in-game lighting review. The 34-model
layout confirms that a single selectable track can refer to many KN5 files.
Its layout and preview give no performance benchmark for the current build.

## Route Twisk RWE / Repack Test

The earlier benchmark informed the Kam Tin comparison build.

## Current result

**The gap is not closed.** Version 0.5 is a comparison build. It improves specific materials, foliage silhouettes and visual safety rails, but it is not accepted as matching the reference. Blender previews are geometry/material-authoring evidence; they cannot establish Assetto Corsa lighting or gameplay performance.

The read-only reference audit found separate actual-tree and billboard-tree models, multiple leaf and bark materials, alpha-tested foliage/markings, multiple named road/ground textures, and dedicated barrier/roadside models. Its inspected main and roadside material setup mostly uses `ksPerPixel` and `ksPerPixelAT`; a complex shader alone is not the missing ingredient. The project instead needs coherent modelling and placement of the components visible from a car.

## Acceptance requirements

- **Road and markings:** believable aggregate scale, restrained repeating patterns, flush paint, realistic width/profile/camber, joined junction surfaces and correctly placed lane/edge markings. A generic seven-metre strip is provisional.
- **Roadside modelling:** real kerbs, drainage, pavement transitions, appropriate railings/guardrails, posts, lamps, signs and small fixtures. Their positions and dimensions must be checked against permitted geographic/reference data. Generic rails following test bounds do not satisfy surveyed roadside fidelity.
- **Vegetation:** convincing leaf scale/cutout edges, varied crown architecture, trunks and undergrowth. Avoid both angular photo blobs and repeated round hedge-like crowns. Generic replacement foliage needs further botanical and placement work.
- **Buildings and ground:** readable nearby facades; no source-photo stumps, melted ground fragments, gaps or obvious image boundaries; consistent local colour and scale. Flattening a photo mesh is an interim cleanup.
- **Driving:** continuous pavement in both lanes, stable junctions, safe pit entry/respawn, and collision that matches the visible roadside geometry. The retained coarse test-wall collider behind v0.5 rails is provisional.
- **Engine comparison:** same car, time/weather, resolution and graphics/CSP settings when comparing with the installed reference. No clipped-white surfaces, alpha foliage defects or intrusive scenery. Record a complete-lap frame-time/FPS result; 60 FPS remains a planning target.

## Version 0.5 changes and limits

New photographed asphalt and generic grass/rock texture, worn alpha-cut paint, composed leaf-spray atlas, eight authored tree-shape variants, photographed bark, welded/smoothed visual terrain, and authored folded W-beam visual rails with posts/bolts/reflectors. Original collision payloads and spawn/timing matrices are retained. Road/pit clearance and alpha-texture checks complement the earlier surface tests.

These changes do not finish junctions, kerbs, drainage, local streetscape or source-ground/near-building cleanup. Accurate roadside collision also remains to be modelled. The next focused production milestone should finish a representative 300–500 m section against this checklist before treating the whole loop as reference-quality or expanding the region. That milestone is not claimed as complete in v0.5.
