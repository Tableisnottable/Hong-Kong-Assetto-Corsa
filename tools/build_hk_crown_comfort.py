"""Build a local Crown Comfort LPG taxi for Assetto Corsa from the HK51 model."""
from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

import numpy as np

from build_kmb_bus_lods import ensure_closed
from kn5_tools import Kn5
from prepare_kmb_displays import mesh
from repair_omsi_bus_physics import AC, ini, save


ROOT = Path(__file__).resolve().parents[1]
DONOR = "hk51_traffic_toyota_crown_comfort"
CAR = "hk_crown_comfort_lpg"
NAME = "Toyota Crown Comfort | Hong Kong LPG Taxi"
SKINS = ("Urban", "New Territories", "Lantau")
MIRRORS = ("desirefx_me_059", "HK_TAXI_MIRROR_LEFT", "HK_TAXI_MIRROR_RIGHT")
GEARS = (2.45, 1.45, 1.0, 0.70)
FINAL_DRIVE = 3.90
LIMIT = 5600
KERB_MASS = 1400
DRIVER_MASS = 75

# Estimate an LPG torque curve around the project catalogue's 114 hp rating.
ENGINE_TORQUE = [(0, 0), (750, 95), (1200, 129), (1800, 156), (2500, 177),
                 (3500, 189), (4000, 183), (4500, 174), (4800, 169),
                 (5200, 149), (LIMIT, 120)]
DRIVELINE_EFFICIENCY = .86


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def configure_mirrors(car):
    path = car / f"{CAR}.kn5"
    model = Kn5(path)
    parent = next(node for _, node in model.root.walk()
                  if any(child.kind == 2 and child.name == "desirefx_me_092" for child in node.children))
    combined = next(child for child in parent.children if child.kind == 2 and child.name == "desirefx_me_092")
    offset = combined.vertex_offset + combined.vertex_count * combined.vertex_stride + 4
    indices = np.frombuffer(combined.payload, dtype="<u2", count=combined.index_count, offset=offset).reshape(-1, 3)
    triangles = combined.vertices[indices]
    left = triangles[:, :, 0] > 0
    if np.any(left.any(axis=1) != left.all(axis=1)) or not left.any() or left.all():
        raise ValueError("Side mirror mesh does not contain two separate surfaces")
    left = left.all(axis=1)
    at = parent.children.index(combined)
    parent.children[at:at + 1] = [
        mesh(name, triangles[mask].reshape(-1, combined.vertices.shape[1]), combined.material_id)
        for name, mask in zip(MIRRORS[1:], (left, ~left), strict=True)
    ]
    model.write(path)
    (car / "data/mirrors.ini").write_text(
        "\n".join(f"[MIRROR_{index}]\nNAME={name}\n" for index, name in enumerate(MIRRORS)), encoding="ascii"
    )


def configure(car):
    data = car / "data"
    configure_mirrors(car)
    car_ini = ini(data / "car.ini")
    car_ini["INFO"].update(SCREEN_NAME=NAME, SHORT_NAME="Crown Comfort LPG")
    car_ini["BASIC"]["TOTALMASS"] = str(KERB_MASS + DRIVER_MASS)
    save(car_ini, data / "car.ini")

    drivetrain = ini(data / "drivetrain.ini")
    gears = drivetrain["GEARS"]
    for key in list(gears):
        if re.fullmatch(r"GEAR_\d+", key):
            del gears[key]
    gears.update(COUNT=str(len(GEARS)), GEAR_R="-2.70", FINAL=str(FINAL_DRIVE))
    for index, ratio in enumerate(GEARS, 1):
        gears[f"GEAR_{index}"] = str(ratio)
    drivetrain["GEARBOX"]["SUPPORTS_SHIFTER"] = "0"
    drivetrain["CLUTCH"]["MAX_TORQUE"] = "220"
    drivetrain["AUTOCLUTCH"].update(MIN_RPM="950", MAX_RPM="1450", FORCED_ON="1")
    drivetrain["AUTO_SHIFTER"].update(UP="4850", DOWN="1850")
    save(drivetrain, data / "drivetrain.ini")

    engine = ini(data / "engine.ini")
    engine["ENGINE_DATA"].update(LIMITER=str(LIMIT), MINIMUM="750")
    engine["COAST_REF"].update(RPM=str(LIMIT), TORQUE="85")
    save(engine, data / "engine.ini")
    (data / "power.lut").write_text(
        "".join(f"{rpm}|{torque * DRIVELINE_EFFICIENCY:.2f}\n" for rpm, torque in ENGINE_TORQUE),
        encoding="ascii",
    )
    ai = ini(data / "ai.ini")
    ai["GEARS"].update(UP="4750", DOWN="1800")
    save(ai, data / "ai.ini")

    lods = data / "lods.ini"
    lods.write_text(lods.read_text(encoding="utf-8-sig").replace(DONOR, CAR), encoding="utf-8")
    guid_file = car / "sfx/GUIDs.txt"
    guid_file.write_text(guid_file.read_text(encoding="utf-8-sig").replace(f"/cars/{DONOR}/", f"/cars/{CAR}/"),
                         encoding="utf-8")

    ui_path = car / "ui/ui_car.json"
    ui = json.loads(ui_path.read_text(encoding="utf-8-sig"))
    ui.update(name=NAME, brand="Toyota", country="Japan", version="0.1", year=2015, tags=["street", "Hong Kong", "taxi"],
              description=("Hong Kong LPG road calibration for the HK51 / DanielDi model.<br>" +
                           ui.get("description", "")))
    ui["class"] = "street"
    ui["specs"].update(bhp="114 bhp", torque="189 Nm (estimated)", weight=f"{KERB_MASS} kg",
                       topspeed=None, acceleration=None, pwratio=f"{KERB_MASS / 114:.2f} kg/hp")
    ui["torqueCurve"] = ENGINE_TORQUE
    ui["powerCurve"] = [(rpm, round(torque * rpm / 7121, 1)) for rpm, torque in ENGINE_TORQUE]
    write_json(ui_path, ui)


def verify(car):
    data = car / "data"
    main = Kn5(car / f"{CAR}.kn5")
    nodes = {node.name for _, node in main.root.walk()}
    required = {"STEER_HR", "WHEEL_LF", "WHEEL_RF", "WHEEL_LR", "WHEEL_RR", "ARROW_SPEED", "ARROW_RPM"}
    if required - nodes:
        raise ValueError(f"Missing taxi model nodes: {sorted(required - nodes)}")
    lods = ini(data / "lods.ini")
    if lods["LOD_0"]["FILE"] != f"{CAR}.kn5":
        raise ValueError("The first LOD must use the new car ID")
    for index in range(1, 4):
        Kn5(car / lods[f"LOD_{index}"]["FILE"])
    Kn5(car / "collider.kn5")
    mirrors = ini(data / "mirrors.ini")
    mirror_nodes = {node.name for _, node in main.root.walk()
                    if node.kind == 2 and main.materials[node.material_id]["name"] == "mirror"}
    if tuple(mirrors[section]["NAME"] for section in mirrors.sections()) != MIRRORS or set(MIRRORS) != mirror_nodes:
        raise ValueError("Taxi mirror bindings do not match the KN5")
    for file in data.glob("*.ini"):
        for name in re.findall(r"(?im)=\s*([^\r\n;=]+?\.lut)\s*(?:;|$)", file.read_text(encoding="utf-8-sig")):
            if not (data / name).is_file():
                raise ValueError(f"Missing {file.name} lookup table: {name}")
    if any(not (car / "skins" / skin / "ui_skin.json").is_file() for skin in SKINS):
        raise ValueError("Missing a regional taxi livery")
    bank = car / "sfx" / f"{CAR}.bank"
    events = (bank.parent / "GUIDs.txt").read_text(encoding="utf-8")
    if bank.stat().st_size < 1024 or not all(f"event:/cars/{CAR}/engine_{view}" in events for view in ("int", "ext")):
        raise ValueError("Missing taxi audio bank or engine event")
    drive = ini(data / "drivetrain.ini")
    limit = ini(data / "engine.ini").getint("ENGINE_DATA", "LIMITER")
    radius = ini(data / "tyres.ini").getfloat("REAR", "RADIUS")
    # Check that an upshift can still pull the next gear at the new engine speed.
    gear_count = drive.getint("GEARS", "COUNT")
    ratios = [drive.getfloat("GEARS", f"GEAR_{n}") for n in range(1, gear_count + 1)]
    up = drive.getint("AUTO_SHIFTER", "UP")
    down = drive.getint("AUTO_SHIFTER", "DOWN")
    if gear_count != 4 or not 0 < down < up < limit or any(up * b / a <= down for a, b in zip(ratios, ratios[1:])):
        raise ValueError("Invalid automatic shift configuration")
    final = drive.getfloat("GEARS", "FINAL")
    speeds = [round(up * math.tau * radius * .06 / (ratio * final), 1) for ratio in ratios[:-1]]
    with (car / f"{CAR}.kn5").open("rb") as model_file:
        digest = file_digest(model_file, "sha256").hexdigest()
    return dict(name=NAME, donor=DONOR, gears=ratios, speed_at_upshift_kmh=speeds, model_sha256=digest,
                size_bytes=sum(path.stat().st_size for path in car.rglob("*") if path.is_file()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ac", type=Path, default=AC)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/HK_ROAD_CARS")
    parser.add_argument("--install", action="store_true", help="install a new car in the local Assetto Corsa folder")
    args = parser.parse_args()
    cars = args.ac / "content/cars"
    donor = cars / DONOR
    target = (cars if args.install else args.output) / CAR
    if target.exists():
        parser.error(f"Build already exists at {target}")
    if args.install:
        ensure_closed()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{CAR}_", dir=target.parent) as workspace:
        car = Path(workspace) / CAR
        shutil.copytree(donor, car, ignore=shutil.ignore_patterns("data.acd"))
        for file in (*car.glob(f"{DONOR}*.kn5"), car / "sfx" / f"{DONOR}.bank"):
            file.rename(file.with_name(file.name.replace(DONOR, CAR, 1)))
        configure(car)
        report = verify(car)
        if args.install:
            ensure_closed()
        car.rename(target)
    write_json(args.output / f"{CAR}.json", dict(report, path=str(target), installed=args.install))
    print(f"{NAME}\n{target}\n{report['size_bytes'] / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
