"""Create a non-destructive v0.4 Hong Kong master copy with updated road access states."""
import argparse
import json
import shutil
from collections import Counter
from pathlib import Path

from access_rules import classify_access_state
from collect_build_data import ROOT
from research_quality_sources import save


SOURCE = ROOT / "gis/hong_kong_master"
OUTPUT = ROOT / "gis/hong_kong_master_v04"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("Choose a separate output master directory")
    if args.output.exists():
        shutil.rmtree(args.output)
    (args.output / "regions").mkdir(parents=True)

    # Copy top-level metadata/terrain/footprints without duplicating large unchanged files unnecessarily.
    for item in args.source.iterdir():
        if item.name == "regions":
            continue
        if item.is_file():
            shutil.copy2(item, args.output / item.name)

    unlocked_ways = 0
    changed_regions = []
    by_transition = Counter()
    for reg_dir in sorted((args.source / "regions").iterdir()):
        if not reg_dir.is_dir():
            continue
        dst_dir = args.output / "regions" / reg_dir.name
        dst_dir.mkdir(parents=True)
        for item in reg_dir.iterdir():
            if item.name == "roads_grid.json":
                payload = json.loads(item.read_text(encoding="utf-8"))
                reg_unlocked = 0
                for row in payload["roads"]:
                    old = row["access_state"]
                    new = classify_access_state(row["tags"])
                    if old != new:
                        by_transition[f"{old}->{new}"] += 1
                        row["access_state"] = new
                        if new == "public_candidate":
                            reg_unlocked += 1
                if reg_unlocked:
                    unlocked_ways += reg_unlocked
                    changed_regions.append((reg_dir.name, reg_unlocked))
                save(dst_dir / item.name, payload)
            elif item.is_file():
                shutil.copy2(item, dst_dir / item.name)

    summary = {
        "source_master": str(args.source),
        "output_master": str(args.output),
        "transitions": dict(by_transition),
        "unlocked_public_ways": unlocked_ways,
        "changed_region_count": len(changed_regions),
        "changed_regions": [r for r, _ in changed_regions],
    }
    save(args.output / "v04_access_summary.json", summary)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
