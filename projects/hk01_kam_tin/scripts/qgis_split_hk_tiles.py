"""One-click QGIS 3.x Python Console script: Translate + Create Grid + Intersection + Split.

Paste or open in QGIS: Plugins -> Python Console -> Show Editor -> Run Script.
Adjust INPUT_PATH, OUTPUT_DIR, and OUTPUT_EXT ('dxf' or 'gpkg') below as needed.
"""
from pathlib import Path
import processing
from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsVectorLayer

# ===== User settings =====
INPUT_PATH = r"C:\path\to\hk_roads.geojson"   # .gdb (add |layername=...), .shp, or .geojson
OUTPUT_DIR = r"C:\path\to\hk_tiles_1km"
TILE_SIZE_M = 1000.0
ORIGIN_X = 835000.0   # Subtracted for Blender anti-jitter
ORIGIN_Y = 819000.0
OUTPUT_EXT = "dxf"    # "dxf" (for Blender) or "gpkg"
# =========================

Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
crs = QgsCoordinateReferenceSystem("EPSG:2326")
QgsProject.instance().setCrs(crs)

src = QgsVectorLayer(INPUT_PATH, "hk_roads_src", "ogr")
if not src.isValid():
    raise RuntimeError(f"Failed to load layer: {INPUT_PATH}")

# 1. Translate (subtract HK1980 origin -> local metres near 0,0)
translated = processing.run("native:translategeometry", {
    "INPUT": src,
    "DELTA_X": -ORIGIN_X,
    "DELTA_Y": -ORIGIN_Y,
    "DELTA_Z": 0.0,
    "DELTA_M": 0.0,
    "OUTPUT": "TEMPORARY_OUTPUT",
})["OUTPUT"]

# 2. Create 1 km x 1 km polygon grid matching translated extent
grid = processing.run("native:creategrid", {
    "TYPE": 2,  # Rectangle (Polygon)
    "EXTENT": translated.extent(),
    "HSPACING": TILE_SIZE_M,
    "VSPACING": TILE_SIZE_M,
    "HOVERLAY": 0.0,
    "VOVERLAY": 0.0,
    "CRS": crs,
    "OUTPUT": "TEMPORARY_OUTPUT",
})["OUTPUT"]

# 3. Intersect roads with grid (adds grid `id` field to every clipped segment)
inter = processing.run("native:intersection", {
    "INPUT": translated,
    "OVERLAY": grid,
    "INPUT_FIELDS": [],
    "OVERLAY_FIELDS": ["id"],
    "OVERLAY_FIELDS_PREFIX": "",
    "OUTPUT": "TEMPORARY_OUTPUT",
})["OUTPUT"]

# 4. Split Vector Layer into one DXF or GPKG file per tile `id`
ext_map = {"dxf": 2, "gpkg": 0}  # QGIS splitvectorlayer FILE_TYPE: 0=GPKG, 2=DXF
if OUTPUT_EXT.lower() not in ext_map:
    raise ValueError("OUTPUT_EXT must be 'dxf' or 'gpkg'")

processing.run("native:splitvectorlayer", {
    "INPUT": inter,
    "FIELD": "id",
    "PREFIX_FIELD": True,
    "FILE_TYPE": ext_map[OUTPUT_EXT.lower()],
    "OUTPUT": OUTPUT_DIR,
})
print(f"Done! Split 1 km x 1 km tiles written to: {OUTPUT_DIR}")
