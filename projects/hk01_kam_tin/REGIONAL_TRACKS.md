# Hong Kong 1:1 regional free roam

The regional builder exports separate 6 × 6 km tracks from the shared
Hong Kong 1980 Grid source master. Each metre in the source is one metre in
the track. Use the in-game track selector to move between regions.

The November 29 build installed 55 of the 61 source regions, with about
4,648 km of mapped road lines and 114,557 simplified building meshes.
Six regions had no supported starting point. Four had no eligible road
surface and two had short road fragments. The installed regions cover the
catalogued locations of all 13 exam centres.

## Drive a region

Open Content Manager, select **Practice** with one car and search for
**Hong Kong 1:1** in the track list. Select **Kam Tin** to start in the
New Territories or **E834 N816** for the Kowloon region containing Chung Ngai
Street, Tin Kwong Road and Pui Ching Road. The start uses a supported road
near a catalogue centre or the middle of the region. The outline map in
each track entry shows the mapped road network for that region.

## Build locally

Prepare the [source master and regional extracts](FULL_HONG_KONG.md#rebuild-the-master)
first. From the repository root, run:

```powershell
python projects/hk01_kam_tin/scripts/build_hong_kong_tracks.py
```

Omit `--region` to process all 61 source cores. To build one region, use
`--region HK_E834_N816`. Add `--install-root 'A:/SteamLibrary/steamapps/common/assettocorsa'`
to copy the verified packages into the local game installation. The
`hk_full_*` track IDs are dedicated to this build. Existing folders must
match their package manifests before the install step will accept them.

Packages and `coverage.json` are under `release_full_hk/`. All generated
models, textures, geographic data and reports under that directory are local.
Offline checks parse each KN5 and check model data, textures, spawn
transforms and road support around the starting car. Driving behaviour,
appearance and FPS await in-game testing.

## Roads and scenery in this build

- At-grade public-road candidates use the OSM centreline and tagged or
  estimated widths. Their paved areas are joined where they meet and cut
  into the same terrain triangles used for the surroundings.
- The territory-wide 5 m Lands Department DTM is meshed at 20 m. Regional
  boundaries share the same grid for horizontal and vertical alignment.
  Flat zero-height terrain is used as an approximate water surface.
- Buildings are simple footprint meshes with tagged or estimated heights.
  The detailed scenery target includes modelled retaining walls, terrain
  steps, façades and vegetation like the Chung Ngai Street reference.
- Bridge decks, tunnels and other grade-separated sections require their
  own elevations. This build leaves those road records out and counts them
  in the coverage report along with roads that need access review.
- The 13 exam centres are catalogue references. The 31 route descriptions,
  exact test-centre gates and lane-level turns still need verification.

[Source attribution](ATTRIBUTION.md)
