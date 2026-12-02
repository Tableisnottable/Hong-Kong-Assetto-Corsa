"""Build selected Hong Kong street vehicles from local Assetto Corsa models."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from hashlib import file_digest
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

from build_hk_crown_comfort import write_json
from build_kmb_bus_lods import ensure_closed
from kn5_tools import Kn5
from repair_omsi_bus_physics import AC, ini, save


@dataclass(frozen=True)
class Profile:
    model: str
    name: str
    year: int
    kerb_kg: int
    traction: str
    ratios: tuple[float, ...]
    reverse_ratio: float
    final_drive: float
    idle: int
    limit: int
    shifts: tuple[int, int]
    torque: tuple[tuple[int, int], ...]
    efficiency: float
    coast_nm: int
    driver_eyes: str = ""
    mirrors: tuple[str, ...] = ()
    donor_id: str = ""
    main_model: str = ""

    @property
    def donor(self):
        return self.donor_id or f"hk51_traffic_{self.model}"


ROOT = Path(__file__).resolve().parents[1]
PROFILES = {
    "hiace": Profile(
        "toyota_hiace", "Toyota HiAce H200 3.0 D-4D", 2013, 1900, "RWD",
        (2.804, 1.531, 1.0, .705), 2.393, 4.10, 750, 4400, (3700, 1700),
        ((0, 0), (750, 113), (1000, 160), (1400, 255), (1800, 300), (2600, 300),
         (3000, 285), (3400, 276), (3800, 251), (4200, 205), (4400, 155)), .86, 100,
    ),
    "model3": Profile(
        "tesla_model3", "Tesla Model 3 RWD", 2021, 1760, "RWD",
        (1.0,), 1.0, 9.0, 0, 15500, (15400, 1),
        ((0, 340), (3000, 340), (5500, 340), (6000, 330), (8000, 248),
         (10000, 198), (12000, 155), (14000, 118), (15500, 90)), .94, 35,
    ),
    "coaster": Profile(
        "toyota_coaster", "Toyota Coaster 4.0 Diesel Green Minibus", 2014, 3550, "RWD",
        (2.95, 1.53, 1.0, .765), 2.68, 5.125, 700, 3600, (3150, 1450),
        ((0, 0), (700, 153), (1100, 235), (1500, 365), (1800, 397),
         (2200, 394), (2600, 380), (3000, 348), (3200, 328), (3600, 220)), .85, 120,
        driver_eyes="-0.65,1.70,2.86",
        mirrors=("Toyota_Coaster_front_mirror_glass2.002", "Toyota_Coaster__rearview_mirror_glass",
                 "Toyota_Coaster_front_mirror_glass2.003"),
    ),
    "aqua": Profile(
        "toyota_aqua", "Toyota Aqua S 1.5 Hybrid", 2011, 1080, "FWD",
        (1.0,), 1.7, 3.32, 850, 5400, (5250, 950),
        ((0, 0), (850, 96), (1200, 140), (2000, 175), (2800, 181), (3500, 179),
         (4300, 163), (4800, 146), (5200, 123), (5400, 108)), .88, 50,
        donor_id="toyota_aqua_s", main_model="aqua.kn5",
    ),
}
PROFILES["hiace_police"] = replace(PROFILES["hiace"], model="toyota_hiace_popo", kerb_kg=2000,
                                  name="Toyota HiAce H200 Hong Kong Police")


def configure_powertrain(data, profile):
    engine_path = data / "engine.ini"
    engine = ini(engine_path)
    engine["HEADER"].update(POWER_CURVE="power.lut", COAST_CURVE="FROM_COAST_REF")
    engine["ENGINE_DATA"].update(MINIMUM=str(profile.idle), LIMITER=str(profile.limit))
    engine["COAST_REF"].update(RPM=str(profile.limit), TORQUE=str(profile.coast_nm))
    # The road torque curve already includes boost. Remove the donor's extra boost.
    for section in engine.sections():
        if section.startswith("TURBO_") or section == "COAST_CURVE":
            engine.remove_section(section)
    if "DAMAGE" in engine:
        engine["DAMAGE"]["RPM_THRESHOLD"] = str(profile.limit + 300)
    save(engine, engine_path)
    (data / "power.lut").write_text(
        "".join(f"{rpm}|{torque * profile.efficiency:.2f}\n" for rpm, torque in profile.torque), encoding="ascii"
    )

    path = data / "drivetrain.ini"
    drive = ini(path)
    drive["TRACTION"]["TYPE"] = profile.traction
    for section in ("AWD", "AWD2"):
        drive.remove_section(section)
    gears = drive["GEARS"]
    for key in list(gears):
        if re.fullmatch(r"GEAR_\d+", key):
            del gears[key]
    gears.update(COUNT=str(len(profile.ratios)), GEAR_R=str(-profile.reverse_ratio), FINAL=str(profile.final_drive))
    for index, ratio in enumerate(profile.ratios, 1):
        gears[f"GEAR_{index}"] = str(ratio)
    drive["DIFFERENTIAL"].update(POWER=".08", COAST=".06", PRELOAD="0")
    drive["GEARBOX"]["SUPPORTS_SHIFTER"] = "0"
    drive["CLUTCH"]["MAX_TORQUE"] = str(round(max(tq for _, tq in profile.torque) * 1.3))
    if "AUTOCLUTCH" not in drive:
        drive.add_section("AUTOCLUTCH")
    drive["AUTOCLUTCH"].update(FORCED_ON="1", USE_ON_CHANGES="1",
                               MIN_RPM=str(profile.idle + 80), MAX_RPM=str(profile.idle + 500))
    if "AUTO_SHIFTER" not in drive:
        drive.add_section("AUTO_SHIFTER")
    up, down = map(str, profile.shifts)
    drive["AUTO_SHIFTER"].update(UP=up, DOWN=down, SLIP_THRESHOLD="1.0", GAS_CUTOFF_TIME=".20")
    save(drive, path)
    ai_path = data / "ai.ini"
    ai = ini(ai_path)
    ai["GEARS"].update(UP=up, DOWN=down, SLIP_THRESHOLD="1.0")
    save(ai, ai_path)


def configure_car(car, profile, donor_id, car_id):
    data = car / "data"
    name = f"HK Road | {profile.name}"
    car_ini = ini(data / "car.ini")
    donor_mass = car_ini.getfloat("BASIC", "TOTALMASS")
    total_mass = profile.kerb_kg + 75
    car_ini["BASIC"]["TOTALMASS"] = str(total_mass)
    car_ini["INFO"].update(SCREEN_NAME=name, SHORT_NAME=profile.name)
    if profile.driver_eyes:
        car_ini["GRAPHICS"]["DRIVEREYES"] = profile.driver_eyes
        car_ini["GRAPHICS"].update(BUMPER_CAMERA_POS="0,0.64,3.30", BONNET_CAMERA_POS="0,1.63,3.10")
    save(car_ini, data / "car.ini")

    # Retain the wheel geometry, scaling spring and damper rates with sprung mass.
    susp_path = data / "suspensions.ini"
    susp = ini(susp_path)
    unsprung = 2 * sum(susp.getfloat(axle, "HUB_MASS") for axle in ("FRONT", "REAR"))
    scale = (total_mass - unsprung) / (donor_mass - unsprung)
    for axle in ("FRONT", "REAR"):
        for key in ("SPRING_RATE", "PROGRESSIVE_SPRING_RATE", "BUMP_STOP_RATE",
                    "DAMP_BUMP", "DAMP_REBOUND", "DAMP_FAST_BUMP", "DAMP_FAST_REBOUND"):
            if key in susp[axle]:
                susp[axle][key] = str(round(susp.getfloat(axle, key) * scale))
    save(susp, susp_path)
    configure_powertrain(data, profile)

    if profile.mirrors:
        (data / "mirrors.ini").write_text(
            "\n".join(f"[MIRROR_{index}]\nNAME={mesh}\n" for index, mesh in enumerate(profile.mirrors)),
            encoding="ascii",
        )
    electronics_path = data / "electronics.ini"
    electronics = ini(electronics_path)
    if electronics.get("TRACTION_CONTROL", "PRESENT", fallback="") == "0":
        electronics["TRACTION_CONTROL"]["CURVE"] = ""
        save(electronics, electronics_path)
    analog_path = data / "analog_instruments.ini"
    if analog_path.is_file():
        analog = ini(analog_path)
        analog.remove_section("TURBO_INDICATOR")
        if profile.model == "toyota_coaster":
            analog.remove_section("RPM_INDICATOR")
        save(analog, analog_path)

    if profile.model == "toyota_aqua":
        tyres_path = data / "tyres.ini"
        tyres = ini(tyres_path)
        for section in tyres.sections():
            if section.startswith("__CM_"):
                tyres.remove_section(section)
        save(tyres, tyres_path)
        instruments_path = data / "digital_instruments.ini"
        instruments = ini(instruments_path)
        for section in instruments.sections():
            if instruments[section].get("TYPE") == "SPEED":
                instruments[section]["UNITS"] = "KMH"
        save(instruments, instruments_path)

    lods = data / "lods.ini"
    lod_config = ini(lods)
    for section in lod_config.sections():
        if section.startswith("LOD_"):
            filename = lod_config[section]["FILE"]
            lod_config[section]["FILE"] = f"{car_id}.kn5" if section == "LOD_0" else filename.replace(donor_id, car_id, 1)
    save(lod_config, lods)
    guids = car / "sfx/GUIDs.txt"
    guids.write_text(guids.read_text(encoding="utf-8-sig").replace(f"/cars/{donor_id}/", f"/cars/{car_id}/"),
                     encoding="utf-8")
    ui_file = car / "ui/ui_car.json"
    ui = json.loads(ui_file.read_text(encoding="utf-8-sig"))
    power = [(rpm, round(tq * rpm / 7121, 1)) for rpm, tq in profile.torque]
    bhp = round(max(hp for _, hp in power))
    ui.update(name=name, brand=profile.name.split()[0], year=profile.year, version="0.1", tags=["Hong Kong", "street"],
              description="Hong Kong road calibration. Estimated powertrain figures.<br>" + ui.get("description", ""),
              torqueCurve=profile.torque, powerCurve=power)
    ui["class"] = "street"
    ui["specs"] = dict(bhp=f"{bhp} bhp", torque=f"{max(tq for _, tq in profile.torque)} Nm",
                       weight=f"{profile.kerb_kg} kg", pwratio=f"{profile.kerb_kg / bhp:.2f} kg/hp",
                       topspeed=None, acceleration=None)
    write_json(ui_file, ui)


def verify(car, car_id, profile):
    data = car / "data"
    main_path = car / f"{car_id}.kn5"
    model = Kn5(main_path)
    nodes = {n.name for _, n in model.root.walk()}
    meshes = {n.name for _, n in model.root.walk() if n.kind == 2}
    expected = {"STEER_HR", "WHEEL_LF", "WHEEL_RF", "WHEEL_LR", "WHEEL_RR"}
    if expected - nodes:
        raise ValueError(f"Missing model bindings: {sorted(expected - nodes)}")
    pivots = {node.name: node for _, node in model.root.walk() if node.kind == 1 and node.name in expected}
    camera_x = float(ini(data / "car.ini")["GRAPHICS"]["DRIVEREYES"].split(",")[0])
    if camera_x >= 0 or abs(camera_x - pivots["STEER_HR"].matrix[3, 0]) > .08:
        raise ValueError("Cockpit camera does not match the right-hand-drive wheel")
    model_wheelbase = float(pivots["WHEEL_LF"].matrix[3, 2] - pivots["WHEEL_LR"].matrix[3, 2])
    physics_wheelbase = ini(data / "suspensions.ini").getfloat("BASIC", "WHEELBASE")
    if abs(model_wheelbase - physics_wheelbase) > .03:
        raise ValueError("Model and suspension wheelbases disagree")
    lods = ini(data / "lods.ini")
    if lods["LOD_0"]["FILE"] != main_path.name:
        raise ValueError("Main LOD points to a different model")
    for section in lods.sections():
        if section.startswith("LOD_") and section != "LOD_0":
            Kn5(car / lods[section]["FILE"])
    Kn5(car / "collider.kn5")
    for file, key, valid in (("mirrors", "NAME", meshes), ("analog_instruments", "OBJECT_NAME", nodes),
                             ("digital_instruments", "PARENT", nodes)):
        bindings = ini(data / f"{file}.ini")
        for section in bindings.sections():
            name = bindings[section].get(key)
            if name and name not in valid:
                raise ValueError(f"Missing {file} node {name}")
    for file in data.glob("*.ini"):
        for name in re.findall(r"(?im)=[ \t]*([^\r\n;=]+?\.lut)[ \t]*(?:;|$)", file.read_text(encoding="utf-8-sig")):
            if not (data / name.strip()).is_file():
                raise ValueError(f"Missing {file.name} lookup table: {name}")
    setup = (data / "setup.ini").read_text(encoding="utf-8-sig")
    for ratios in re.findall(r"(?im)^RATIOS=([^\s;]+)", setup):
        if not (data / ratios).is_file():
            raise ValueError(f"Missing setup ratios file: {ratios}")
    if not any((car / "skins").glob("*/preview.jpg")):
        raise ValueError("No preview for any skin")
    bank = car / "sfx" / f"{car_id}.bank"
    events = (bank.parent / "GUIDs.txt").read_text(encoding="utf-8")
    if bank.stat().st_size < 1024 or not all(f"event:/cars/{car_id}/engine_{view}" in events for view in ("int", "ext")):
        raise ValueError("Missing FMOD bank or engine bindings")
    drive = ini(data / "drivetrain.ini")
    count = drive.getint("GEARS", "COUNT")
    ratios = [drive.getfloat("GEARS", f"GEAR_{index}") for index in range(1, count + 1)]
    up, down = profile.shifts
    if (tuple(ratios) != profile.ratios or not all(value > 0 for value in ratios)
            or not profile.idle <= down < up < profile.limit
            or any(up * b / a <= down for a, b in zip(ratios, ratios[1:]))):
        raise ValueError("Invalid gear or shift thresholds")
    radius = ini(data / "tyres.ini").getfloat("REAR", "RADIUS")
    with main_path.open("rb") as file:
        digest = file_digest(file, "sha256").hexdigest()
    return dict(car=car_id, donor=profile.donor, gears=ratios,
                model_wheelbase_m=round(model_wheelbase, 3),
                first_gear_limit_kmh=round(profile.limit * math.tau * radius * .06 / (profile.final_drive * ratios[0]), 1),
                model_sha256=digest, size_bytes=sum(p.stat().st_size for p in car.rglob("*") if p.is_file()))


def build(profile, ac, output, install):
    donor_id = profile.donor
    car_id = f"hk_road_{profile.model}"
    cars = ac / "content/cars"
    target = (cars if install else output) / car_id
    if target.exists():
        raise FileExistsError(f"Build already exists: {target}")
    if install:
        ensure_closed()
    ignored = ["data.acd", "*.bak", "*-backup.ini"]
    if profile.model == "toyota_aqua":
        # This single-speed approximation uses combined system power in power.lut.
        ignored.extend(("ers.ini", "ctrl_ers_*.ini", "kers_*.lut"))
    with tempfile.TemporaryDirectory(prefix=f"{car_id}_", dir=target.parent) as work:
        car = Path(work) / car_id
        shutil.copytree(cars / donor_id, car, ignore=shutil.ignore_patterns(*ignored))
        main_file = car / (profile.main_model or f"{donor_id}.kn5")
        main_file.rename(car / f"{car_id}.kn5")
        for file in (*car.glob(f"{donor_id}*.kn5"), car / "sfx" / f"{donor_id}.bank"):
            file.rename(file.with_name(file.name.replace(donor_id, car_id, 1)))
        configure_car(car, profile, donor_id, car_id)
        report = verify(car, car_id, profile)
        if install:
            ensure_closed()
        car.rename(target)
    write_json(output / f"{car_id}.json", dict(report, path=str(target), installed=install))
    print(f"{target} ({report['size_bytes'] / 1e6:.1f} MB)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cars", nargs="*", metavar="CAR",
                        help=f"select from {', '.join(PROFILES)}. Defaults to all.")
    parser.add_argument("--ac", type=Path, default=AC)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/HK_ROAD_CARS")
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    unknown = set(args.cars) - PROFILES.keys()
    if unknown:
        parser.error(f"Unknown cars: {', '.join(sorted(unknown))}")
    args.output.mkdir(parents=True, exist_ok=True)
    for key in dict.fromkeys(args.cars or PROFILES):
        build(PROFILES[key], args.ac, args.output, args.install)


if __name__ == "__main__":
    main()
