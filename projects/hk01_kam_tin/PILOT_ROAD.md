# Kam Tin checkpoint 1–2 road

Open the local `blender/HK01_KamTin_PILOT_ROAD.blend` in Blender 5.1.
One unit is one metre and the scene shares the building review origin at
E826000/N833000. The checkpoint spacing is about 431 m in the old test loop.
The corresponding section on the source centreline is 429.88 m.

- The road follows Lands Department iB1000 `RM` margins at approximately
  1 m intervals. Width varies between 5.90 m and 7.05 m across the section.
- Short missing edges are interpolated at 21 of 431 sections. The overlay
  marks these in amber and the CSV records the iB1000 IDs for observed edges.
- The road profile and crossfall are estimates from 0.5 m CEDD LiDAR.
  The fitted surface has a maximum centre grade of 0.52% and crossfall of 2.25%.
- The road has 3,440 upward-facing triangles. Preparation checks the outline
  for gaps and overlapping triangles. Blender reopens the saved scene and
  checks support at 1,287 points along the centre and both lanes.
- The local terrain is cut to the road outline and its new edge follows the
  fitted road elevation. The backdrop uses Lands Department orthophotography.

Review `previews/pilot_road/road_margins.jpg` for alignment against aerial
imagery and `driver_forward.png` and `driver_reverse.png` in the same folder
for the view at 1.2 m. The Blender scene uses the clean building candidates
from the [building review](BUILDING_REVIEW.md). Side-road junctions, kerbs,
drainage, road markings, building materials and roadside detail are pending.
Game export and driving validation are also pending.

## Rebuild

Use the full-loop data and building review scene from the
[source preparation guide](FULL_HONG_KONG.md#detailed-kam-tin-loop-inputs)
and [building review instructions](BUILDING_REVIEW.md#rebuild-and-verify).
From the repository root, run the following in PowerShell.

```powershell
python projects/hk01_kam_tin/scripts/prepare_pilot_road.py
& 'C:\Program Files\Blender Foundation\Blender 5.1\blender.exe' --background --factory-startup --python-exit-code 1 --python projects/hk01_kam_tin/scripts/build_pilot_road.py
```

Local meshes, cross sections and checksums are saved under `gis/pilot_road/`.
The sources are credited in [ATTRIBUTION.md](ATTRIBUTION.md).
