# Street-level quality for Hong Kong 1:1

Use the existing regional tracks for geographic coverage. Build the scenery
visible from each driving corridor as a detailed local layer. Chung Ngai
Street (忠義街, also mapped as Chung Yee Street) is the dense urban sample.
Route Twisk RWE / Repack Test remains the driver-height comparison.

## Chung Ngai Street sample

The 520 × 430 m review area includes Chung Yee Street and its hillside context.
The first local Blender comparison uses the 20 m regional terrain and a
5 m mesh from the same Lands Department grid. Both views use the January 2025
orthophoto. The detailed view also includes 79 clean official building
models matched by geographic reference across 89 building footprints. The
image is a placement reference. Flat shadows, roof images and tree crowns
visible in it still need to be replaced by authored surfaces and objects.

The iB1000 extract provides road and pedestrian linework, spot heights and
utility features as placement references. Preserve the identity and height
of buildings and road decks throughout editing. Use the 0.5 m LiDAR crop
when available to recover finer ground shape around the streets.

## Produce the driving corridor

1. **Ground and streets.** Build pavement and walkways to the mapped road
   margins. Fit the profile to LiDAR and spot heights where they support the
   road. Model deck, tunnel and retaining-wall geometry separately. Put
   the terrain boundary at the actual base of a wall or kerb and preserve
   the level on each side. Join crossroads and run collision checks through
   both lanes and turns.
2. **Materials and landmarks.** Use the official clean building geometry as
   a starting point. Give roadside façades real window, door and balcony
   depth, then use appropriately licensed material atlases for repetition
   and surface detail. Place high-detail geometry where it changes the
   silhouette. Use the aerial image to place sports courts, rooftops and
   paths. Author asphalt, paint, concrete and wall materials at a physical
   scale so they hold up when viewed from the car.
3. **Vegetation and street furniture.** Add trunks, varied crowns and
   undergrowth at source-supported locations. If a reconstructed reference
   surface includes baked canopy geometry, replace it only after separating
   it from roofs and terrain. Add local kerbs, gullies, railings, lamps
   and signs where the mapped and street-level references support them.
4. **Levels of detail and review.** Concentrate full geometry and texture
   density close to the road. Use shared materials, simpler building meshes,
   and tree billboards in the distance. Compare at driver height in both
   directions in Assetto Corsa with the same car, time, weather and CSP
   settings as Route Twisk. Check how the level changes look in motion
   and measure frame time on the user's PC before applying the same scale
   of detail elsewhere.

## Argyle Street Flyover

The Kowloon bridge candidate contains two continuous road decks of about
554 m each, aligned to six OpenStreetMap ways. The deck heights come from
upward-facing pavement in the LandsD infrastructure model
`I361262015407063A0.gltf`. The two ends of each deck transition to heights
sampled from the current detailed ground, with up to 31 m of interpolation
where the source deck is incomplete or needs to meet the existing approaches.
Six westbound checks against iB1000 elevated spot heights agree within
0.16 m. Those points do not provide an equivalent eastbound check.

The KN5 passed structural checks and 3,369 wheel-position probes on the
candidate mesh. All four deck ends now meet the connected at-grade road
geometry across seven probes each. The maximum sampled height difference at
these joins is 5.4 mm. The eastbound outer edge follows iB1000 flyover and
road-margin linework. The westbound approach tapers from 3.2 m to 6.4 m, and
the eastbound candidate width is 3.19–5.68 m.

The at-grade refit uses LandsD terrain from `11-NW-20A` and `11-NW-15C`
and blends into the surrounding roads and terrain. Seven
checks on the lower road agree with iB1000 spot heights within 0.32 m,
compared with a worst error of 7.08 m before the refit. The resulting
Kowloon surfaces passed 24,831 lane probes and 844 checks at the joins to
regional terrain.

The refit and survey margin removed the sampled lower-road intrusions through
the deck. Aligning both bridge carriageways to the surveyed inner parapet
walls of `I361262015407063A0` (constant 10.74 m interior span, 8 cm parapet
clearance and 10 cm central split, blending to the mapped approach caps) kept
all six westbound iB1000 elevated spot heights within 0.16 m and all four
approach joins within 5.5 mm, with a minimum eastbound lower-road separation
of 5.91 m. The westbound ramp edge stays clear of crossing roads beyond the
approach transition.

That alignment eliminated all 107 parapet and lamp-post intersections inside
the inner 75% wheel corridor without removing bridge barriers or poles.
The remaining 50 corridor intersections were all upward-facing faces from
two `INFRASTRUCTURE(TB)` ground-sheet patches (`TB_I360001980001062A1`).
Clipping only those upward deck overlaps removed 263.71 m² on the eastern
approach and 4.67 m² on the western approach while preserving vertical and
downward geometry. The cleaned scenery KN5 now reports **0 wheel-corridor
intersections** across the twin-deck flyover (and only 0.001 m² of sub-mm
float32 edge slivers plus 4 outer western-ramp flare faces outside the wheel
corridor at 100% width). The terrain-clearance pass lowers 73 faces in
`11-NW-20A` and 1 face in `transitions` with an 8 cm design gap and zero
remaining overlaps above the deck. Lower-road headroom and in-game driving
still need review.

With the LandsD `11-NW-20A` individualised models, Hong Kong master, and
Kowloon detailed surfaces prepared, run from the repository root.

```powershell
python projects/hk01_kam_tin/scripts/build_argyle_flyover.py --fetch-survey
python projects/hk01_kam_tin/scripts/collect_visualisation_tiles.py --sheet 11-NW-15C
python projects/hk01_kam_tin/scripts/refit_argyle_ground.py --full-approaches
python projects/hk01_kam_tin/scripts/build_argyle_flyover.py --ground projects/hk01_kam_tin/gis/argyle_flyover/full_approach_surfaces --output projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_road_candidate
python projects/hk01_kam_tin/scripts/clear_argyle_deck.py --source projects/hk01_kam_tin/gis/argyle_flyover/full_approach_surfaces --candidate projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_road_candidate --output projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_clearance_surfaces
python projects/hk01_kam_tin/scripts/clear_argyle_scenery.py --source projects/hk01_kam_tin/gis/landsd_scenery --candidate projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_road_candidate --output projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_scenery
python projects/hk01_kam_tin/scripts/audit_argyle_scenery.py projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_scenery/landsd_kowloon_scenery.kn5 --candidate projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_road_candidate
```

The updated candidate KN5, clearance surfaces and cleared scenery are written
locally under `projects/hk01_kam_tin/gis/argyle_flyover/parapet_aligned_*`.
Pass `--flyover` (repeatable), `--landsd-surfaces` and `--landsd-scenery`
pointing at those folders when packaging `hk_full_hong_kong`. The survey
download can be omitted after the iB1000 extracts have been prepared.

## Princess Margaret Road & Waterloo Road Flyovers

Princess Margaret Road Flyover (`I363752000807063A0`, `11-NW-20A`,
`build_pmr_flyover.py`) adds two 7-column curved decks aligned to
`I363752000807063A0_005.jpg` (SB 416.77 m, NB 417.51 m, 10,524 triangles,
max grade 6.68–8.07%, joins 2.4–7.2 mm, `0.000 m²` overlap). Refitting only
the viaduct span (leaving the northern Waterloo ramp embankment intact) gives
6.13–6.87 m lower-road separation and 6.84–7.19 m headroom under Argyle Street
Flyover.

Waterloo Road Flyover (`I364102062607063A0`, `11-NW-15C`,
`build_waterloo_flyover.py`) adds four guardrail-aligned decks (13,356
triangles, `0.000 m²` overlap):

- `NORTHBOUND` (378.26 m, 4.67–7.09 m wide, max grade 14.55%, joins 11.3–11.7 mm)
- `SOUTHBOUND` (374.85 m, 3.50–9.66 m wide, max grade 16.23%, joins 6.4–14.0 mm)
- `RAMP_SB_ON` (OSM `99701939`, 166.52 m, 2.21–5.37 m wide, max grade 16.33%, join 10.3 mm)
- `RAMP_SB_OFF` (OSM `98547386`, 154.61 m, 0.26–4.90 m wide, max grade 8.75%, join 8.0 mm)

North end caps (`767525156`, `767525161`) sit 56 m outside `11-NW-15C` and are
verified directly against regional `hk_full_e834_n816.kn5` `1ROAD` collision.
Refitting the viaduct ground span (`--include-waterloo`, `103,117` total
vertices across Argyle, PMR and Waterloo) clears the 7.2–7.8 m DTM bump so
Prince Edward Road West has 7.93–8.08 m headroom and Boundary Street has
7.51–7.69 m headroom (note: 2 `< 2 cm` hairline clipping slivers curved by
the blend smoothstep were explicitly dropped from `1ROAD_LANDSD_11-NW-15C_0_006`).
Clearing `I364102062607063A0_3_` and `_4_` upward faces from
`landsd_scenery_cluster_01.kn5` removed `606.10 m²` of baked-deck
photogrammetry; only a `1.64 m²` outer north kerb/sign patch
(`I364102062607063A0_7_84_-10`) and sub-millimetre edge slivers remain.

## Wing Tai Road Flyover (Chai Wan)

Wing Tai Road Flyover (`I429821409606063A0`, `11-SE-19B`, OSM `73380026`,
`build_wing_tai_flyover.py`) adds a 167.71 m, 6.4 m single-deck flyover
(max grade 16.29%, joins 10.4 mm / 9.5 mm, 880 collision probes OK). Refitting
the central viaduct span via `refit_cluster_ground.py --preset wing_tai`
(`16,786` vertices corrected, `7` terrain faces cleared in `11-SE-19B`) lifts
interior lower-road headroom from `1.832 m` to `7.492 m` (up to `7.851 m` over
way `243675325`). Packaging waits for the active `cluster_02`–`09` scenery
build so `cluster_03` deck overlaps can be cleared in the same pass.

## Rebuild the local review

Run from the repository root after preparing the
[Hong Kong source master](FULL_HONG_KONG.md#rebuild-the-master).

```powershell
python projects/hk01_kam_tin/scripts/prepare_chung_ngai_detail.py --without-lidar
& 'C:\Program Files\Blender Foundation\Blender 5.1\blender.exe' --background --factory-startup --python-exit-code 1 --python projects/hk01_kam_tin/scripts/build_chung_ngai_review.py
```

Omit `--without-lidar` to collect and prepare the four CEDD terrain sheets.
On success the scene builder uses a 1 m mesh sampled from the native
0.5 m crop. The review scene and two renders are saved locally under
`blender/` and `previews/chung_ngai_detail/`. The authoring sample still
needs game materials, road geometry, collision and a KN5 export.

[Attribution](ATTRIBUTION.md) · [In-game quality reference](REFERENCE_QUALITY.md)
