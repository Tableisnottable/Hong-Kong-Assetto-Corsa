# Lands Department scenery baseline

The accepted base level for the Hong Kong map is the Lands Department's 3D
Visualisation Map. Its Individualised models provide textured buildings,
infrastructure, vegetation, water, terrain and other ground objects across
Hong Kong. The project converts these source layers into one metre-scale
Assetto Corsa free-roam track, `hk_full_hong_kong`.
[Lands Department 3D mapping](https://www.landsd.gov.hk/en/survey-mapping/mapping/3d-mapping.html)
· [Individualised models dataset](https://portal.csdi.gov.hk/geoportal/?datasetId=landsd_rcd_1671676915450_88604)

## First conversion area

Sheets `11-NW-20A` through `11-NW-20D` cover a 1,500 × 1,200 m area in Kowloon,
including the full map's current starting position. The local source archives
pass ZIP CRC checks and have retained SHA-256 hashes. The building conversion
uses the original positions, heights, façade textures, roof textures and UVs.
It exports BC1/DXT1 textures with complete mip chains. Within 230 m of the
Practice starting point, source atlases larger than 1,024 pixels can use
up to 2,048 pixels. Other buildings use the 1,024-pixel cap. The converter
keeps the original UVs and uses separate cache entries for the two sizes.
Scenery outside these sheets continues through the regional models.

The building pass accepts 5,894 official models across the cached
Kowloon and Kam Tin sources. It textures 1,498 of them, including 1,472 in the
main Kowloon region, and replaces 2,698 OSM footprints. Connected official
pieces are matched collectively. Secondary footprint matches must cover at
least 5% of a source piece so a small incidental overlap cannot reject an
otherwise complete building group. Projected triangles preserve courtyards
during road-clearance checks. Alignment conflicts are recorded in the
preparation report. For a one-to-one textured match with at least 35% overlap
of both outlines, the importer also checks whether their centres are at most
5 m apart and their aligned overlap is at least 80% of their combined area.
The exported model keeps its native LandsD coordinates. This check also
requires the native outline to clear the mapped road.
Official buildings can represent several parts of one mapped OSM footprint,
so these counts describe source models.

The local Individualised-model archive set now contains 22 validated sheets.
Textured LandsD building layers are prepared in ten regions: Kowloon and Kam
Tin, plus Yuen Long, Shek Yam, Tsuen Wan, Happy Valley, Sha Tin, So Kon Po,
Sheung On Street and Yau Tong areas. A further 18 sheets were selected around
those road clusters. For Wing Hau Street, source coverage follows its mapped
Kwai Chung location rather than the conflicting legacy test-centre coordinate.
This expands building geometry and facades. It does not extend the detailed
road-surface conversion beyond the four adjoining Kowloon sheets.

## Roads and terrain

The terrain conversion retains the photographed source ground and UVs.
Driving surfaces use a shared 2 m grid fitted to smoothed profiles from the
Lands Department 5 m terrain raster and the mapped at-grade road network.
The grid supplies a common surface through junctions and road edges.
An eight-metre roadside blend joins the photographed ground to that surface.
A 35 m transition band connects it to the surrounding regional terrain.
The replacement footprint extends by approximately 0.373 km² where the old
terrain has excessive road grades. Those extensions use the shared road grid
and the regional ground texture. The builder selects moderate-grade boundary
anchors, constrains the road grid between them, and fits elevations again at
the exact float32 positions exported to the game.

The packager removes the superseded road and ground triangles in the detailed
footprint, adds the new collision, and fits all three Practice start positions
to the exported road. Its regression checks cover clipping area, UV
interpolation, triangle orientation, start support and serialized transforms.
Bridge decks, tunnel interiors, retaining walls and the remaining road
connections need dedicated authoring and driving checks.

## Vegetation and roadside objects

The scenery conversion imports the original vegetation, infrastructure,
waterbody and generic-object categories. It groups geometry into 100 m
spatial batches and uses Blender's UV-preserving mesh decimation. The original
canopy geometry remains across the wider photographed landscape. Within 35 m
of mapped roads, elevated source canopy faces are replaced by individually
placed, alpha-tested trees. Placement follows one-metre LandsD canopy maxima,
with five-metre spacing and mapped building and road exclusions. Trunk height
uses the nearby terrain model. The local Poly Haven leaf and bark textures are
CC0 and source details are retained in `source/finish_library`.

The four-sheet pass exports 916 individually placed trees and retains about
651,000 triangles of native vegetation. The complete roadside model contains
4,404,414 triangles, 5,211 mesh nodes and about 1.10 GiB of mipmapped texture
payload. Distant scanned vegetation, plain fallback buildings, stretched
ground objects, walls and kerbs still need production work.

Roadside textures use BC1/DXT1 mipmaps at up to 2,048 pixels. Draw distances
start at 700 m for vegetation, 1,000 m for generic objects and 2,000 m for
infrastructure and water. These are provisional conversion settings for
profiling. Road-overlapping source faces below the overhead-clearance band
are excluded from the visual layer. Solid-object collision, lamp emitters,
night lighting and interactive water effects need further production work.

## Rebuild

Prepare the [territory source master](FULL_HONG_KONG.md#rebuild-the-master)
and [regional packages](REGIONAL_TRACKS.md#build-locally) first. Install the
Python dependencies in `scripts/requirements.txt` and Blender 5.1. Run from
the repository root. The commands use the retained official tile index.

```powershell
python projects/hk01_kam_tin/scripts/collect_visualisation_tiles.py --sheet 11-NW-20A --sheet 11-NW-20B --sheet 11-NW-20C --sheet 11-NW-20D
python projects/hk01_kam_tin/scripts/build_official_buildings.py --textured-root projects/hk01_kam_tin/source/full_map_visualisation/extracted --output projects/hk01_kam_tin/gis/official_textured_buildings
python projects/hk01_kam_tin/scripts/build_landsd_surfaces.py
python projects/hk01_kam_tin/scripts/fetch_finish_assets.py
python projects/hk01_kam_tin/scripts/prepare_finish_pass.py
python projects/hk01_kam_tin/scripts/prepare_landsd_scenery.py
$acRoot = 'C:/Program Files (x86)/Steam/steamapps/common/assettocorsa'
python projects/hk01_kam_tin/scripts/package_hong_kong_map.py --photographed-surfaces --official-buildings projects/hk01_kam_tin/gis/official_textured_buildings --landsd-surfaces projects/hk01_kam_tin/gis/landsd_surfaces --landsd-scenery projects/hk01_kam_tin/gis/landsd_scenery --install-root $acRoot
```

Download chunks, source archives, extracted data, Blender intermediates,
textures, KN5 models and game packages stay local. The finish asset collector
downloads the cited Poly Haven sources before producing the foliage textures.
The visualisation download collector
retains previously prepared sheets when adding another sheet. Scenery
preparation retains per-source checkpoints under `gis/landsd_scenery_work`
for retries, with source hashes and conversion settings checked before reuse.

## Acceptance checks

The December 10 local road conversion contains 217,688 road triangles.
All 24,831 lane-support probes pass. All 844 outer-boundary probes pass,
with a maximum height difference below 0.1 mm and a maximum coordinate snap
below 0.5 mm for float32 polygon cuts. No road triangles exceed 25 degrees.
The interior maximum is approximately 18.21 degrees. These checks cover the
converted Kowloon area and its transition extensions.

The December 26 installed **109-model** combined package contains 41,750,129
triangles and about 10.37 GB of KN5 data
(`0.3.1-single-map-photographed-surfaces-official-buildings-landsd-surfaces-4flyovers-scenery9`),
and all 125 installed manifest entries passed hash checks.
It covers all 23 downloaded Hong Kong sheets across 9 connected clusters plus 8
transition collars (31 surface models, 1,326,904 road collision triangles
across 11 affected regional models), 8,987 official LandsD buildings across ten
local regions (4,591 textured, replacing 4,564 OSM footprints, 85 near-start
2,048 px atlases) plus tiled 256 × 256 window façade textures with
box-projected vertical wall UVs on fallback and native-grey buildings. It
installs four surveyed flyovers (9 decks total): Argyle Street Flyover
(`argyle_flyover_road_candidate.kn5`, 4,500 triangles), Princess Margaret Road
Flyover (`pmr_flyover_road_candidate.kn5`, 10,524 triangles, 6.13–6.87 m above
lower roads and 6.84–7.19 m below Argyle), four-deck Waterloo Road Flyover
(`waterloo_flyover_road_candidate.kn5`, 13,356 triangles, 7.93–8.08 m above
Prince Edward Road West and 7.51–7.69 m above Boundary Street, 0.000 m² deck
overlap), and Chai Wan Wing Tai Road Flyover
(`wing_tai_flyover_road_candidate.kn5`, 2,124 triangles, 7.49 m interior
lower-road clearance) over refitted native LandsD ground (`103,117` Kowloon +
`16,786` Chai Wan vertices corrected) and an 8 cm deck-clearance gap (38 faces
lowered in `11-NW-15C`, 106 in `11-NW-20A`, 7 in `11-SE-19B`). It installs all
**9 VRAM-safe LandsD scenery clusters** (`landsd_scenery_cluster_01..09.kn5`,
16,825,806 triangles, 21,856 mesh nodes, `2.15 GB` total GPU texture payload;
2,048 px cap on `cluster_01` and 1,024 / 512 px vegetation cap on
`cluster_02`–`09`, with `1,922 m²` cleared on `cluster_01` and `581.16 m²`
cleared on `cluster_03` leaving 0 wheel-corridor overlaps on Wing Tai Road)
and the 16,384 × 16,384 territory minimap (3.66 m/px). Earlier December 10
four-sheet probe results and launch timing (20.8 s on CSP 0.2.11) remain
retained in the
[verification report](reports/landsd_baseline_verification.json). Remaining
flyovers and tunnels, conditional-tag public road recovery (`5,613` ways /
`559.64 km` audited for `v0.4` in `prepare_geodata.py`), on-screen visual
review, driving and RTX 4060 Laptop FPS benchmarking remain pending.

Select **Hong Kong 1:1 - Full Territory** in solo Practice with one car and
a pit start. Test starting, steering, braking, junction turns, the source-sheet
boundaries and Return to pits. Review façades, terrain seams and
vegetation from the driver's seat in both directions.

The provisional performance target is 60 FPS at 2560 × 1440 on an RTX 4060
Laptop with high-detail settings. Record car, CSP version, weather, graphics
settings, frame times, GPU memory and load time for each comparison. The
installed Hong Kong Full Map and Route Twisk references guide further road,
scenery and lighting refinement.

Map from Lands Department. Source data © Government of the Hong Kong SAR.
Road reference © OpenStreetMap contributors. Preserve the applicable source
terms and the project's [attribution](ATTRIBUTION.md).
