# Hong Kong 1:1 free roam

**Hong Kong 1:1 - Full Territory** is one Assetto Corsa Practice track. The
December development build places 55 regional models in the same Hong Kong
1980 Grid coordinate frame at one metre per game unit.

## Drive the map

In Content Manager, choose **Drive > Single > Practice**, select **Hong Kong
1:1 - Full Territory**, and start from the pits with one car. The start is
in Kowloon. Check steering and braking, then try **Return to pits**. If you
find a gap, send the nearest street name and a screenshot. For a loading
failure, include Assetto Corsa's session log.

## Build locally

Install the [Python dependencies](scripts/requirements.txt) and prepare the
[source master and regional extracts](FULL_HONG_KONG.md#rebuild-the-master).
Run the commands from the repository root on Windows. Replace the Steam
path with your installation folder and close the game before installation.

~~~powershell
python -m pip install -r projects/hk01_kam_tin/scripts/requirements.txt
python projects/hk01_kam_tin/scripts/build_hong_kong_tracks.py
$acRoot = 'C:/Program Files (x86)/Steam/steamapps/common/assettocorsa'
python projects/hk01_kam_tin/scripts/package_hong_kong_map.py --install-root $acRoot
~~~

The regional builder processes 61 source regions. The November source build
produced 55 packages with a supported starting point. Four regions contained
no eligible road surface and two contained short road fragments. You can also
pass `--source-root` pointing at a folder containing the generated regional
packages, including an existing game's `content/tracks` folder.

The combined package is generated under
`projects/hk01_kam_tin/release_hong_kong_map/content/tracks/hk_full_hong_kong`.
Omit `--install-root` to build the package locally without installing it.
Keep all KN5 model files, `models.ini`, `data`, and `ui` together. The game
loads the regional model files together in one track session.

## Coverage and test status

- About 4,648 km of mapped at-grade road lines use OSM centrelines and tagged
  or estimated widths. The figure counts individual mapped carriageways.
  Bridge decks, tunnels and some connections still need to be built.
- The 5 m Lands Department terrain raster is meshed at 20 m. Buildings are
  footprint meshes with tagged or estimated heights, supplemented by the
  optional official building pass in locally sourced areas.
- The source inventory includes 13 driving-test centres and 31 route records.
  Exact gates and full exam itineraries still need verification.
- Offline checks cover KN5 structure, collision support at the Kowloon spawn,
  and the installed file hashes. Game loading, cross-region driving, and
  frame rates still need an in-game test.

## Official building geometry

The December 9 local integration accepted 3,990 of 5,382 cached official
models, replacing 1,523 OSM blockout footprints. It adds 612 native models
around Ho Man Tin and 3,378 around Kam Tin. The report records 1,192 partial
OSM overlaps and 200 road-alignment conflicts for review. The combined
package contains 17,318,413 triangles across 57 model files, totalling about
1.74 GB. All 70 package files passed their installed hash checks.
[Integration report](reports/official_buildings_integration.json)

The building pass imports the Lands Department non-textured 3D Visualisation
Map's `BUILDING` objects. Native positions, heights and complete triangle
geometry supply the building shapes. The current importer retains the
source's uniform grey material through a diffuse texture and batches nearby
models into 200 m groups for culling.

Prepare the regional packages first. Download and extract the official
non-textured model tiles using the [map data guide](MAP_DATA.md). The existing
Chung Ngai preparation command also fetches a local urban source sample.
Its prerequisites are in the [street detail guide](STREET_DETAIL.md#rebuild-the-local-review).

~~~powershell
python projects/hk01_kam_tin/scripts/prepare_chung_ngai_detail.py --without-lidar
python projects/hk01_kam_tin/scripts/build_official_buildings.py
python projects/hk01_kam_tin/scripts/package_hong_kong_map.py --official-buildings projects/hk01_kam_tin/gis/official_buildings --install-root $acRoot
~~~

The builder searches the local Chung Ngai and Kam Tin full-loop extracted
source folders. For another collection, pass `--model-root` pointing at a
folder containing `nontextured_models_<sheet>/BUILDING/<model>/<model>.gltf`.
Repeat the option to include several collections. The regional source folder
can be set with `--source-root` on both build commands.

An OSM building is replaced as a whole when the official model covers at
least 60% of its footprint. Partial overlaps, road alignment conflicts,
region-boundary cases and unsupported source materials are recorded for
review in `gis/official_buildings/prepared.json`. Those checks use convex
footprints, which can conservatively flag courtyards and overhangs.
Accepted official models and remaining footprint buildings are exported as
regional scenery layers inside the same combined track. The packager checks
that each layer matches the exact regional source model used to prepare it.

Keep `--official-buildings` on subsequent packaging commands to include this
pass. Generated scenery models, source files and detailed provenance stay
local. Installed coverage and per-building source hashes are recorded in
`official_buildings_report.json` inside the track folder. Buildings still
need façade materials, ground-level seam work and in-game visual review.

[Source attribution](ATTRIBUTION.md)
