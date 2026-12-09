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
  simple footprint meshes with tagged or estimated heights.
- The source inventory includes 13 driving-test centres and 31 route records.
  Exact gates and full exam itineraries still need verification.
- Offline checks cover KN5 structure, collision support at the Kowloon spawn,
  and the installed file hashes. Game loading, cross-region driving, and
  frame rates still need an in-game test.

[Source attribution](ATTRIBUTION.md)
