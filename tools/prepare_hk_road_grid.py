"""Prepare a small Content Manager grid for the local Hong Kong road cars."""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path

from build_hk_crown_comfort import CAR as TAXI_ID, verify as verify_taxi
from build_hk_road_cars import PROFILES, verify
from kn5_tools import Kn5
from prepare_kmb_ai_grid import write_backed_up
from repair_omsi_bus_physics import AC


ROOT = Path(__file__).resolve().parents[1]
MAZDA_ID = "bsk_mazda3_fastback"
PRESET = "Hong Kong - Everyday Vehicles.cmpreset"
SKINS = {
    TAXI_ID: "Urban",
    "hk_road_toyota_aqua": "white",
    "hk_road_toyota_hiace": "off_white",
    "hk_road_tesla_model3": "White",
    MAZDA_ID: "00_soul_red_crystal_metallic",
    "hk_road_toyota_coaster": "Green",
    "hk_road_toyota_hiace_popo": "HK51_POPO",
}


def names_for_grid(cars):
    verify_taxi(cars / TAXI_ID)
    for profile in PROFILES.values():
        car_id = f"hk_road_{profile.model}"
        verify(cars / car_id, car_id, profile)
    mazda = cars / MAZDA_ID
    if not (mazda / "data.acd").is_file() or not (mazda / "sfx" / f"{MAZDA_ID}.bank").is_file():
        raise ValueError("Install the Mazda 3 Fastback 20S with its original physics and sound")
    model = Kn5(mazda / "BPFP.kn5")
    steer = next(node for _, node in model.root.walk() if node.name == "STEER_HR" and node.kind == 1)
    if steer.matrix[3, 0] >= 0:
        raise ValueError("Expected a right-hand-drive Mazda 3")
    names = []
    for car_id, skin in SKINS.items():
        car = cars / car_id
        if not (car / "skins" / skin).is_dir():
            raise ValueError(f"Missing skin {skin} for {car_id}")
        names.append(json.loads((car / "ui/ui_car.json").read_text(encoding="utf-8-sig"))["name"])
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ac", type=Path, default=AC)
    parser.add_argument("--cm", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "AcTools Content Manager")
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/HK_ROAD_CARS")
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    names = names_for_grid(args.ac / "content/cars")
    count = len(names)
    grid = dict(ModeId="custom", FilterValue=None, CarIds=list(SKINS), SkinIds=list(SKINS.values()),
                Names=names, Nationalities=["Hong Kong"] * count, OpponentsNumber=count,
                StartingPosition=count + 1, ShuffleCandidates=False, AiLevel=90, AiLevelMin=90,
                AiLevelArrangeRandom=0, AiAggression=0, AiAggressionMin=0, AiAggressionArrangeRandom=0)
    payload = (json.dumps(grid, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / PRESET).write_bytes(payload)
    if args.install:
        target = args.cm / "Presets/Race Grids" / PRESET
        backup = args.output / "backups" / datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        write_backed_up(target, payload, backup)
        if target.read_bytes() != payload:
            raise ValueError("Installed grid differs from the staged preset")
        print(target)
    print(f"{count} vehicles checked", flush=True)


if __name__ == "__main__":
    main()
