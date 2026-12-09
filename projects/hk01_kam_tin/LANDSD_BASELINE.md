# Lands Department scenery baseline

The accepted base level for the Hong Kong map is the Lands Department's 3D
Visualisation Map. Its Individualised models provide textured buildings,
infrastructure, vegetation, water, terrain and other ground objects across
Hong Kong. The project converts these source layers into one metre-scale
Assetto Corsa free-roam track, `hk_full_hong_kong`.
[Lands Department 3D mapping](https://www.landsd.gov.hk/en/survey-mapping/mapping/3d-mapping.html)
· [Individualised models dataset](https://portal.csdi.gov.hk/geoportal/?datasetId=landsd_rcd_1671676915450_88604)

## First conversion area

Sheets `11-NW-20B` and `11-NW-20D` cover a 750 × 1,200 m area in Kowloon,
including the full map's current starting position. The local source archives
pass ZIP CRC checks and have retained SHA-256 hashes. The building conversion
uses the original positions, heights, façade textures, roof textures and UVs.
It exports BC1/DXT1 textures with complete mip chains and a 1,024-pixel
building-texture limit. Scenery outside these sheets continues through the
existing territory-wide regional models.

The building pass accepts 5,529 official models across the cached
Kowloon and Kam Tin sources. It textures 895 of them, including 869 in the
main Kowloon region, and replaces 2,444 OSM footprints. Connected official
pieces are matched collectively. Secondary footprint matches must cover at
least 5% of a source piece so a small incidental overlap cannot reject an
otherwise complete building group. Projected triangles preserve courtyards
during road-clearance checks. Alignment conflicts are recorded in the
preparation report.
Official buildings can represent several parts of one mapped OSM footprint,
so these counts describe source models.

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

The latest roadside pass exports 353 authored trees and retains approximately
433,000 triangles of nearby native vegetation. It also includes 1.14 million
generic-object triangles, 201,000 infrastructure triangles and 29 waterbody
triangles. The combined roadside model contains 2,189,844 triangles, 1,847
mesh nodes and about 475 MiB of mipmapped GPU texture payload. This improves
the street-level silhouettes in Blender previews while distant scanned
vegetation remains visibly uneven. Some large plain fallback buildings,
stretched source meshes, wall detail and night lighting also need further
work. Blender previews do not establish the appearance inside Assetto Corsa.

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
python projects/hk01_kam_tin/scripts/collect_visualisation_tiles.py --sheet 11-NW-20B --sheet 11-NW-20D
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

The December 10 local road conversion contains 120,858 road triangles.
All 13,683 lane-support probes pass. All 822 outer-boundary probes pass,
with a maximum height difference below 0.1 mm and a maximum coordinate snap
below 0.5 mm for float32 polygon cuts. No road triangles exceed 25 degrees.
The interior maximum is approximately 17.55 degrees. These checks cover the
converted Kowloon area and its transition extensions.

The local street-level vegetation pass contains 353 source-positioned authored
trees within 35 m of mapped roads and replaces more than 1.8 million nearby
source canopy faces. The complete roadside layer has 2,189,844 triangles,
1,847 mesh nodes and approximately 475 MiB of embedded texture payload.
Roadside tree silhouettes look substantially cleaner in the driver-height
Blender preview. Distant scanned vegetation, some plain fallback buildings,
stretched ground objects, walls, kerbs, lamp emitters and night lighting still
need production work.

The latest 61-model combined package contains 20,407,042 triangles and
3,522,733,134 bytes of KN5 data. All 76 installed manifest entries passed
hash checks. It reached Assetto Corsa's physics engine and received session
information in approximately 23.7 seconds with CSP 0.2.11. On-screen visual
review, driving and frame-rate measurements remain pending.
The installation and launch checks are retained
in the [verification report](reports/landsd_baseline_verification.json).
On-screen driving and actual frame-rate measurements remain pending.

Select **Hong Kong 1:1 - Full Territory** in solo Practice with one car and
a pit start. Test starting, steering, braking, junction turns, the two source
sheet boundaries and Return to pits. Review façades, terrain seams and
vegetation from the driver's seat in both directions.

The provisional performance target is 60 FPS at 2560 × 1440 on an RTX 4060
Laptop with high-detail settings. Record car, CSP version, weather, graphics
settings, frame times, GPU memory and load time for each comparison. The
installed Hong Kong Full Map and Route Twisk references guide further road,
scenery and lighting refinement.

Map from Lands Department. Source data © Government of the Hong Kong SAR.
Road reference © OpenStreetMap contributors. Preserve the applicable source
terms and the project's [attribution](ATTRIBUTION.md).
