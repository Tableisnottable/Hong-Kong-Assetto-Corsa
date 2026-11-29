"""Choose a destination for any of the six KMB buses from installed OMSI data."""
from __future__ import annotations

import argparse
import datetime
import re
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

OMSI = Path(r"A:\SteamLibrary\steamapps\common\OMSI 2")
AC_CARS = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa\content\cars")
VEHICLES = OMSI / "Vehicles"


def decode_hof(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp950", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.decode("cp1252", errors="replace")


def read_hof(path: Path) -> list[dict[str, str]]:
    lines = decode_hof(path).splitlines()
    entries: list[dict[str, str]] = []
    i = 0
    while i < len(lines):
        if lines[i].strip().lower() != "[addterminus]":
            i += 1
            continue
        i += 1
        fields: list[str] = []
        while i < len(lines) and not re.fullmatch(r"\s*\[[^]]+\]\s*", lines[i]):
            value = lines[i].strip()
            if value and not value.startswith("#"):
                fields.append(value)
            i += 1
        if len(fields) < 2:
            continue
        route, destination = fields[:2]
        bitmaps = [Path(x.replace("\\", "/")).name for x in fields[2:]
                   if x.lower().endswith(".bmp") and ".." not in Path(x).parts]
        if (destination.casefold().startswith("vers date ") or route.upper() == "VERS"):
            continue
        if route.isdigit() or re.fullmatch(r"[A-Za-z0-9-]{1,8}", route):
            entries.append({"route": route, "destination": destination, "bitmaps": bitmaps})
    return entries


def route_label(destination, fallback):
    match = re.match(r"^([A-Za-z0-9]+)\s+(.+)$", destination.strip())
    if not match:
        return fallback, destination
    token, text = match.groups()
    # The installed full HOF uses Y/Z/V as direction markers (51Y/51Z).
    if re.fullmatch(r"[A-Za-z]?\d+[A-UW-X]?[VYZ]", token):
        token = token[:-1]
    return token, text


def find_destinations(indexed_entries, query):
    query = query.strip().casefold()
    if not query:
        return []
    exact, partial = [], []
    for index, entry in indexed_entries:
        route, destination = route_label(entry["destination"], entry["route"])
        label = f"{route} {destination}".casefold()
        if query in (route.casefold(), entry["route"].casefold(), label):
            exact.append((index, entry))
        elif query in label:
            partial.append((index, entry))
    return exact or partial


def print_destinations(indexed_entries):
    for index, item in indexed_entries:
        route, destination = route_label(item["destination"], item["route"])
        print(f"{index}\t{route}\t{destination}\t{';'.join(item['bitmaps'])}")


def choose(items):
    while True:
        print_destinations(items)
        value = input("Enter a displayed HOF entry number or narrow the search: ").strip()
        if value.isdecimal() and (selected := dict(items).get(int(value))) is not None:
            return selected
        matches = find_destinations(items, value)
        if len(matches) == 1:
            return matches[0][1]
        if matches:
            items = matches
        else:
            print("No matching route or destination.")


def main() -> int:
    from prepare_kmb_displays import PROFILES, prepare

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bus", nargs="?", choices=["all", *PROFILES])
    parser.add_argument("--hof", type=Path, help="OMSI destination file")
    parser.add_argument("--list", action="store_true", help="list HOF destinations without installation")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--query", "--route", dest="query",
                           help="select one route or destination without an interactive prompt")
    selection.add_argument("--entry", type=int,
                           help="select the exact one-based entry shown by --list")
    parser.add_argument("--output", type=Path, help="local generated files and backups")
    args = parser.parse_args()
    if args.bus is None and (args.list or args.query is not None or args.entry is not None):
        args.bus = "all"
    if args.bus is None:
        choices = ["all", *PROFILES]
        for i, family in enumerate(choices, 1):
            print(f"{i}. {family}")
        while True:
            value = input("Choose bus (number or name): ").strip().lower()
            if value.isdigit() and 1 <= int(value) <= len(choices):
                args.bus = choices[int(value) - 1]
                break
            if value in choices:
                args.bus = value
                break
    # One shared full KMB HOF; each family still selects its own display artwork.
    hof = args.hof or VEHICLES / "ADL_E200_KMB_AAU_with_OrangePai/KMB_AllRoutes_Full.hof"
    if not hof.is_file():
        print(f"HOF file not found: {hof}", file=sys.stderr)
        return 2
    entries = read_hof(hof)
    if not entries:
        print(f"No destination entries found in {hof}", file=sys.stderr)
        return 2
    indexed_entries = list(enumerate(entries, 1))
    if args.list:
        if args.entry is not None:
            parser.error("--list can be filtered with --query")
        matches = indexed_entries if args.query is None else find_destinations(indexed_entries, args.query)
        print_destinations(matches)
        return 0
    if args.entry is not None:
        if not 1 <= args.entry <= len(entries):
            print(f"HOF entry must be between 1 and {len(entries)}.", file=sys.stderr)
            return 2
        selected = entries[args.entry - 1]
    else:
        query = (args.query if args.query is not None else
                 input("Route number (or part of a destination): ").strip()).strip()
        matches = find_destinations(indexed_entries, query)
        if not matches:
            print("No matching route found.", file=sys.stderr)
            return 2
        if len(matches) == 1:
            selected = matches[0][1]
        elif args.query is not None:
            print_destinations(matches)
            print("Several destinations match. Run again with --entry NUMBER.", file=sys.stderr)
            return 2
        else:
            selected = choose(matches)
    running = subprocess.run(["tasklist", "/FI", "IMAGENAME eq acs.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, check=True)
    if '"acs.exe"' in running.stdout.lower():
        print("Close Assetto Corsa before changing destination skins.", file=sys.stderr)
        return 2
    route, destination = route_label(selected["destination"], selected["route"])
    filename = selected["bitmaps"][0] if selected["bitmaps"] else "__render_from_hof__.bmp"
    routes = [("kmb_custom_route", route, destination, filename)]
    families = list(PROFILES) if args.bus == "all" else [args.bus]
    for family in families:
        car = AC_CARS / PROFILES[family]["id"]
        if not (car / (car.name + ".kn5")).is_file():
            print(f"Converted bus is not installed: {car}", file=sys.stderr)
            return 4
    output = args.output or (Path.home() / "Documents/Assetto Corsa/kmb_tools/displays" /
                            datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    output.mkdir(parents=True, exist_ok=True)
    for family in families:
        car = AC_CARS / PROFILES[family]["id"]
        report = prepare(car, family, routes, output, True)
        warnings = sorted({x["warning"] for x in report["entries"] if x.get("warning")})
        print(f"Updated {car.name}: {route} | {destination} ({report['colour']})")
        for warning in warnings:
            print("  " + warning)
    print("In Content Manager, refresh skins and choose KMB CUSTOM before driving.")
    print("Traffic Planner: rebuild with --skin kmb_custom_route to bake this destination.")
    print(f"Backups and source records: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
