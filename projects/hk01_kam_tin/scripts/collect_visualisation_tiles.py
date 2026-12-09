"""Download retained LandsD Individualised model tiles for full-map scenery."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import time
import urllib.request

from collect_build_data import ROOT, checked_url, digest, inspect_archive
from prepare_collected_data import unpack
from research_quality_sources import public, save


def ranged_archive(url, destination):
    """Retain independently retriable chunks when the source stalls on whole-file requests."""
    checked_url(url)
    headers = {"User-Agent": "HK1to1-MapData/1.0", "Range": "bytes=0-0"}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=45) as response:
        checked_url(response.url)
        content_range = response.headers.get("Content-Range", "")
        size = int(content_range.rsplit("/", 1)[1])
        if content_range != f"bytes 0-0/{size}" or len(response.read()) != 1:
            raise ValueError("Source does not support validated byte ranges")
    parts = destination.with_suffix(".parts")
    parts.mkdir(parents=True, exist_ok=True)
    chunk_size = 8 * 1024**2

    def download(start):
        end = min(start + chunk_size, size) - 1
        path = parts / str(start)
        if path.is_file() and path.stat().st_size == end - start + 1:
            return path
        for attempt in range(3):
            try:
                request = urllib.request.Request(url, headers=headers | {"Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(request, timeout=60) as response:
                    checked_url(response.url)
                    if response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                        raise ValueError("Byte range differs from the requested archive chunk")
                    data = response.read(end - start + 2)
                    if len(data) != end - start + 1:
                        raise ValueError("Incomplete archive chunk")
                temporary = path.with_suffix(".partial")
                temporary.write_bytes(data)
                temporary.replace(path)
                return path
            except (OSError, ValueError):
                if attempt == 2:
                    raise
                time.sleep(2)

    starts = list(range(0, size, chunk_size))
    with ThreadPoolExecutor(max_workers=8) as pool:
        chunks = []
        for count, path in enumerate(pool.map(download, starts), 1):
            chunks.append(path)
            if count % 20 == 0 or count == len(starts):
                print(f"{destination.name}: {count}/{len(starts)} chunks", flush=True)
    temporary = destination.with_suffix(".zip.partial")
    with temporary.open("wb") as output:
        for path in chunks:
            with path.open("rb") as source:
                shutil.copyfileobj(source, output, 1024**2)
    inspect_archive(temporary)
    temporary.replace(destination)
    # Validated chunks remain reusable if later source preparation is interrupted.
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sheet", action="append", required=True,
                        help="Official sheet identifier, for example 11-NW-20B. Repeat for adjacent tiles.")
    args = parser.parse_args()
    raw = ROOT / "source/full_map_visualisation"
    index = ROOT / "source/hong_kong_master/index/individualised_models_features.json"
    features = json.loads(index.read_text(encoding="utf-8"))["features"]
    by_sheet = {row["attributes"]["SHEETNO"]: row for row in features}
    sheets = sorted(set(args.sheet))
    if any(sheet not in by_sheet for sheet in sheets):
        parser.error("Each --sheet must match the retained official tile index")
    previous = raw / "local_manifest.json"
    old = json.loads(previous.read_text(encoding="utf-8"))["files"] if previous.exists() else []
    retained = {row["name"]: row for row in old}
    prepared_path = raw / "prepared_sources.json"
    prepared = json.loads(prepared_path.read_text(encoding="utf-8"))["tiles"] if prepared_path.exists() else []
    extracted = {row["sheet"]: row for row in prepared}
    for sheet in sheets:
        destination = raw / "archives" / f"{sheet}.zip"
        url = by_sheet[sheet]["attributes"]["Format_glTF"]
        if not destination.is_file():
            ranged_archive(url, destination)
        record = {"name": destination.name, "role": "individualised_models", "status": "PASS",
                  "source_url": public(url), "bytes": destination.stat().st_size,
                  "sha256": digest(destination), "archive": inspect_archive(destination),
                  "local_path": str(destination.resolve())}
        retained[record["name"]] = record
        save(previous, {"dataset_id": "landsd_rcd_1671676915450_88604",
                        "files": list(retained.values())})
        print(f"Validated {sheet} archive", flush=True)
        folder = unpack(Path(record["local_path"]), raw / "extracted" / sheet, record["sha256"])
        extracted[sheet] = {"sheet": sheet, "folder": folder.relative_to(ROOT).as_posix(),
                            "archive_sha256": record["sha256"],
                            "bounds_epsg2326": by_sheet[sheet]["geometry"]["rings"][0]}
        save(prepared_path, {"tiles": [extracted[key] for key in sorted(extracted)],
                             "files": public(list(retained.values()))})
        print(f"Extracted {sheet}", flush=True)


if __name__ == "__main__":
    main()
