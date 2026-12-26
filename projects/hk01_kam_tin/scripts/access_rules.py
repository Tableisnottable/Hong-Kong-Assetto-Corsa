"""Shared OSM road access classification for Hong Kong 1:1 free-roam builds."""
import re


RESTRICTED_VALUES = frozenset((
    "no", "private", "agricultural", "forestry", "delivery",
    "customers", "permit", "military", "emergency",
))
REVIEW_HIGHWAYS = frozenset(("track", "road", "pedestrian", "footway", "path"))
# Conditionals that do not close the road to ordinary private passenger cars.
NON_BLOCKING_COND_PREFIXES = (
    "toll:", "charge:", "maxspeed:", "maxheight:", "maxweight:", "maxlength:",
    "bus:", "psv:", "hgv:", "goods:", "taxi:", "share_taxi:", "minibus:",
    "coach:", "motorcycle:", "bicycle:", "foot:", "hgv_articulated:",
    "lanes:", "oneway:", "overtaking:", "change:", "parking:",
    "motor_vehicle:lanes:", "bus:lanes:",
)
BLOCKING_COND_KEYS = frozenset((
    "motorcar:conditional", "motor_vehicle:conditional",
    "vehicle:conditional", "access:conditional",
    "motor_vehicle:forward:conditional", "motor_vehicle:backward:conditional",
))
SAFE_HAZMAT_LEARNER_RE = re.compile(
    r"^(?:hazmat[^;]*|learner(?:\s+and\s+mo-sa\s+[0-9:\s-]+(?:\s*;\s*ph\s+off)?)?)"
    r"(?:\s*;\s*(?:hazmat[^;]*|learner(?:\s+and\s+mo-sa\s+[0-9:\s-]+(?:\s*;\s*ph\s+off)?)?))*$"
)


def split_top_level_semicolons(value):
    """Split OSM conditional expressions on semicolons outside parentheses."""
    parts, buf, depth = [], [], 0
    for ch in value:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        if ch == ";" and depth == 0:
            if buf:
                parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [part for part in parts if part]


def is_private_car_safe_clause(clause):
    """Return True when one conditional clause never closes a road to normal cars."""
    text = clause.strip().lower()
    if not text:
        return True
    match = re.match(r"^(no|yes|designated|private|permissive)\s*@\s*\((.+)\)\s*$", text)
    if not match:
        return False
    value, condition = match.group(1), match.group(2).strip()
    if value in ("yes", "permissive") and (
        condition in ("ph", "public holiday")
        or any(token in condition for token in ("learner", "hazmat", "franchised"))
    ):
        return True
    if value in ("no", "private", "designated"):
        if SAFE_HAZMAT_LEARNER_RE.fullmatch(condition):
            return True
        # Normal-weather driving keeps wind-speed bridge closures open while
        # still rejecting emergency, permit, event or resident-only conditions.
        if "wind_speed" in condition and not any(
            bad in condition for bad in ("emergency", "permit", "resident", "event")
        ):
            return True
    return False


def classify_access_state(tags):
    """Classify an OSM highway tag dictionary for solo free-roam road inclusion."""
    val = next((tags[k] for k in ("motorcar", "motor_vehicle", "vehicle", "access") if k in tags), "")
    if val in RESTRICTED_VALUES:
        return "restricted_review"
    if tags.get("highway") in REVIEW_HIGHWAYS:
        return "review"
    for key, raw_value in tags.items():
        if ":conditional" not in key:
            continue
        if key.startswith(NON_BLOCKING_COND_PREFIXES):
            continue
        if key in BLOCKING_COND_KEYS:
            clauses = split_top_level_semicolons(str(raw_value))
            if not clauses or not all(is_private_car_safe_clause(c) for c in clauses):
                return "review"
        else:
            return "review"
    return "public_candidate"
