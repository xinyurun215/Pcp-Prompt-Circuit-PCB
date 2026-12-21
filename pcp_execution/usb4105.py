"""GCT USB4105 B4, page 1. Local J1 geometry uses mil, drawing dimensions use mm."""

from copy import deepcopy
import json
from math import hypot, isclose

from .pin_review import require


MIL = .0254
DRAWING_SHA256 = "fb331fbabee8392ed2937ed757c1610cb0f174b84625147c0b580a18eea8c0e5"
# From the near pair of shell slot centres, positive Y points into the board.
B4 = dict(locator_pitch=5.78, locator_diameter=.65, locator_y=3.68,
          shell_pitch=8.64, rear_y=4.18, slot_width=.60, land_width=1.00,
          rear_slot=1.70, front_slot=1.40, rear_land=2.10, front_land=1.80, tolerance=.05)


def geometry(source, footprint):
    """Read just the specified definition, including the cutouts omitted by getGeometry."""
    active = False
    result = {}
    for line in source.splitlines():
        if not line:
            continue
        header, raw = line.removesuffix("|").split("||", 1)
        head = json.loads(header)
        kind = head["type"]
        if kind == "DOCHEAD":
            doc = json.loads(raw)
            active = doc["docType"] == "FOOTPRINT" and doc["uuid"] == footprint
        elif active and kind in ("PAD", "FILL", "POLY"):
            item = json.loads(raw)
            if kind == "PAD" or (item["layerId"] in (12, 13) and "CIRCLE" in raw):
                require(head["id"] not in result, "duplicate primitive")
                result[head["id"]] = item
    require(result, "missing connector footprint")
    return result


def gap_mm(pad, circle):
    rect = pad["defaultPad"]
    require(pad["layerId"] == 1 and pad["padAngle"] == 0 and rect["padType"] == "RECT"
            and rect["radius"] == 0 and circle["layerId"] == 12, "unsupported clearance geometry")
    (path,) = circle["path"]
    kind, x, y, radius = path
    require(kind == "CIRCLE" and radius > 0, "invalid cutout")
    dx = max(abs(pad["centerX"] - x) - rect["width"]/2, 0)
    dy = max(abs(pad["centerY"] - y) - rect["height"]/2, 0)
    return (hypot(dx, dy) - radius) * MIL


def spacing(records, connector, violations):
    rows = []
    for v in violations:
        require(v["obj1"].startswith(connector) and v["obj2"].startswith(connector)
                and v["obj1Type"] == "SMD Pad" and v["obj2Type"] == "Slot Region", "unbound clearance")
        pad, circle = (records[v[key][len(connector):]] for key in ("obj1", "obj2"))
        mm = gap_mm(pad, circle)
        # 4.1.128 reports these two DRC lengths in 10-mil units. Cross-check
        # against geometry before interpreting the rule threshold on that scale.
        require(isclose(mm, v["minDistance"] * 10 * MIL, abs_tol=1e-7)
                and 0 <= mm < v["clearance"] * 10 * MIL, "inconsistent native clearance")
        rows.append(dict(pin=pad["num"], other=v["obj2Type"], approx_mm=mm))
    return rows


def shell(records):
    slots = {r["num"]:r for r in records.values() if (r.get("hole") or {}).get("holeType") == "SLOT"}
    require(set(slots) == set("1234"), "unexpected shell")
    return slots


def dimensions(records):
    slots = shell(records)
    return {k:dict(width=round(v["hole"]["height"]*MIL, 4), length=round(v["hole"]["width"]*MIL, 4),
                   land_width=round(v["defaultPad"]["width"]*MIL, 4),
                   land_length=round(v["defaultPad"]["height"]*MIL, 4))
            for k, v in slots.items()}


def revised_footprint(original, records):
    """Refresh placement bounds for an approved local revision of the four shell pads."""
    shape = deepcopy(original)
    slots = shell(records)
    bounds = shape["fullBBox"]
    updated = set()
    for pad in shape["pads"]:
        number = pad["padNumber"]
        if number not in slots:
            continue
        item = slots[number]
        x, y = item["centerX"], item["centerY"]
        require(item == records[pad["padId"]] and pad["holeType"] == "SLOT"
                and pad["rotation"] == item["padAngle"] == 0 and item["relativeAngle"] == 90
                and (x, y) == (pad["x"], pad["y"]), "unexpected shell revision")
        w, h = item["defaultPad"]["width"], item["defaultPad"]["height"]
        rect = dict(minX=x-w/2, maxX=x+w/2, minY=y-h/2, maxY=y+h/2)
        pad.update(width=w, height=h, bbox=rect,
                   slotSize=dict(length=item["hole"]["width"], width=item["hole"]["height"]))
        for key, value in rect.items():
            bounds[key] = (min if key.startswith("min") else max)(bounds[key], value)
        updated.add(number)
    require(updated == slots.keys(), "missing shell pad")
    return shape


def within(actual, nominal):
    """Inclusive B4 drawing tolerance in mm. Never apply it to copper clearances."""
    return abs(actual - nominal) <= B4["tolerance"] + 1e-12


def assess(records, drc):
    """Separate drawing deviations from native violations on an unrouted board."""
    slots = shell(records)
    front = slots["4"]["centerY"]
    checks = {}

    def measure(name, actual, nominal):
        checks[name] = dict(mm=actual, nominal=nominal, within=within(actual, nominal))

    for number, pad in slots.items():
        row = "rear" if number in ("1", "2") else "front"
        hole, land = pad["hole"], pad["defaultPad"]
        measure(number+".slot_width", hole["height"]*MIL, B4["slot_width"])
        measure(number+".slot_length", hole["width"]*MIL, B4[row+"_slot"])
        measure(number+".land_width", land["width"]*MIL, B4["land_width"])
        measure(number+".land_length", land["height"]*MIL, B4[row+"_land"])
    holes = sorted(v["path"][0] for v in records.values() if v["layerId"] == 12 and "path" in v)
    require(len(holes) == 2 and holes[0][1] < 0 < holes[1][1], "missing locator pair")
    measure("locator_pitch", (holes[1][1]-holes[0][1])*MIL, B4["locator_pitch"])
    for side, (kind, x, y, radius) in zip(("left", "right"), holes):
        require(kind == "CIRCLE", "invalid locator")
        measure(side+".diameter", 2*radius*MIL, B4["locator_diameter"])
        measure(side+".locator_y", (y-front)*MIL, B4["locator_y"])
    require(drc["failedItems"] == 0 and drc["totalCount"] == len(drc["violations"])
            and drc["state"] in ("passed", "failed"), "incomplete DRC")
    outside = sorted(k for k, v in checks.items() if not v["within"])
    violations = [v["errorType"] for v in drc["violations"] if v["errorType"] != "No Connection"]
    return dict(measurements=checks, outside=outside, violations=violations,
                connector_ready=not outside and not violations, release=False)


def corrected(records, *, locators=True):
    """Make a detached trial geometry. No project or library access."""
    revised = deepcopy(records)
    slots = shell(revised)
    front = slots["4"]["centerY"]
    for k, pad in slots.items():
        row = "rear" if k in ("1", "2") else "front"
        expected_y = B4["rear_y"] if row == "rear" else 0
        require(within((pad["centerY"] - front)*MIL, expected_y)
                and within(abs(pad["centerX"])*MIL, B4["shell_pitch"]/2)
                and pad["relativeAngle"] == 90 and pad["defaultPad"]["padType"] == "OVAL",
                "unexpected shell orientation")
        pad["hole"].update(width=round(B4[row+"_slot"]/MIL, 4), height=round(B4["slot_width"]/MIL, 4))
        pad["defaultPad"].update(width=round(B4["land_width"]/MIL, 4), height=round(B4[row+"_land"]/MIL, 4))
    if locators:
        seen = set()
        for r in revised.values():
            if r["layerId"] in (12, 13) and "path" in r:
                path = r["path"][0] if r["layerId"] == 12 else r["path"]
                require(path[0] == "CIRCLE" and within(abs(path[1])*MIL, B4["locator_pitch"]/2)
                        and (r["layerId"] == 13 or within(2*path[3]*MIL, B4["locator_diameter"])),
                        "unexpected locator")
                seen.add((r["layerId"], path[1] > 0))
                path[2] = round(front + B4["locator_y"]/MIL, 4)
        require(len(seen) == 4, "missing locator")
    return revised
