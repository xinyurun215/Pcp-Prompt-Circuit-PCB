"""Conditional polarity check for an analog dark-on lamp, independent of the BOM."""
import re

from .lamp_review import ohms, one
from .pin_review import norm, require


def names(part):
    return {norm(pin["name"]): pin["net"] for pin in part["pins"]}


def nets(part):
    return {pin["net"] for pin in part["pins"]}


def dark_on(parts):
    """Check a separated sensor, reference and LED path under stated assumptions."""
    def group(module):
        return [p for p in parts if module in p["modules"]]

    usb = one([p for p in group("usb_power_input") if "VBUS" in names(p)])
    rail, ground = (one(list({a["net"] for a in usb["pins"] if a["name"] == role}))
                    for role in ("VBUS", "GND"))
    require(rail != ground, "shorted supply")
    sensor = group("ambient_light_sensor")
    reference = group("threshold_reference")
    load = group("onboard_led_driver")
    led = one([names(p) for p in load if {"A", "K"} <= names(p).keys()])
    resistors = []
    for part in parts:
        if not {"onboard_led_driver", "comparator_logic"}.intersection(part["modules"]):
            continue
        if len(part["pins"]) == 2 and re.search(r"Ω|ohm", part["value"], re.I):
            resistors.append((nets(part), ohms(part)))

    def resistance(a, b):
        require(a != b, "shorted branch")
        return one([r for pair, r in resistors if pair == {a, b}])

    channels = []
    assumptions = ["Ideal open collector, no offset or feedback. Inputs straddle the calibrated reference."]
    for part in group("comparator_logic"):
        pins = names(part)
        outputs = [a for a in part["pins"] if norm(a["name"]) == "OUT"]
        if len(outputs) > 1:
            # Duplicate pin names do not identify a physical channel. Never pick by list order.
            require(len(outputs) == 2, "ambiguous comparator outputs")
            rails = []
            for role in ("+IN", "-IN", "OUT"):
                pair = [a["net"] for a in part["pins"] if norm(a["name"]) == role]
                require(len(pair) == 2, "ambiguous comparator pair")
                if role == "OUT":
                    pins[role] = one([n for n in pair if not n.startswith("NC_")])
                else:
                    rails.append(one([n for n in pair if n in (rail, ground)]))
                    pins[role] = one([n for n in pair if n not in (rail, ground)])
            require(set(rails) == {rail, ground}, "unused comparator inputs not parked")
            assumptions.append("Non-rail inputs assumed paired with the connected output; verify by physical pin map.")
        for label, out in pins.items():
            if not label.startswith("OUT") or out.startswith("NC_"):
                continue
            channel = label[3:].strip()
            pos, neg = (f"IN {channel}+", f"IN {channel}-") if channel else ("+IN", "-IN")
            if channel and pos not in pins:
                pos, neg = f"IN{channel}+", f"IN{channel}-"
            if pos in pins and neg in pins:
                channels.append((part["ref"], pins[pos], pins[neg], out, pins))
    ref, plus, minus, out, pins = one(channels)
    require(pins.get("+V", pins.get("V+", pins.get("VCC"))) == rail and
            pins.get("-V", pins.get("V-", pins.get("GND"))) == ground, "comparator rails not established")
    require(len({rail, ground, out, plus, minus}) == 5, "coupled comparator nodes")
    if led["K"] == out:
        series = resistance(rail, led["A"])
        drive = "direct_sink"
    elif any(names(p).get("GATE") == out for p in load):
        fet = one([names(p) for p in load if names(p).get("GATE") == out])
        require(fet["SOURCE"] == ground and fet["DRAIN"] not in {rail, ground, out},
                "unsupported low-side switch")
        require(any(pair == {rail, out} for pair, _ in resistors), "missing output pull-up")
        if led["A"] == rail:
            series = resistance(led["K"], fet["DRAIN"])
        else:
            require(led["K"] == fet["DRAIN"], "missing LED return")
            series = resistance(rail, led["A"])
        drive = "nmos_low_side"
        assumptions.append("Enhancement NMOS with adequate gate drive and a pull-up.")
    else:
        q = one([p for p in load if {"B", "C", "E"} <= names(p).keys()
                 and "PNP" in p["value"].upper()])
        bjt = names(q)
        require(bjt["E"] == rail and led["K"] == ground, "unsupported LED drive")
        resistance(bjt["B"], rail)
        resistance(bjt["B"], out)
        series = resistance(bjt["C"], led["A"])
        drive = "pnp_high_side"
        assumptions.append("PNP switching action as declared, base drive not verified.")

    sense = one(list({plus, minus} & set().union(*(nets(p) for p in sensor))))
    target = one(list({plus, minus} & set().union(*(nets(p) for p in reference))))
    require(sense != target, "sensor/reference not independent")
    photodiodes = [p for p in sensor if names(p).get("OUT") == sense]
    if photodiodes:
        photo = names(one(photodiodes))
        require(photo.get("GROUND", photo.get("GND")) == ground and
                photo.get("VCC") not in (None, ground, sense), "sensor supply not established")
        one([ohms(p) for p in sensor if nets(p) == {sense, ground} and len(p["pins"]) == 2])
        rising = True
        assumptions.append("Sensor sources increasing photocurrent into its grounded load.")
    else:
        ldr = one([p for p in sensor if re.search(r"光敏电阻|\bLDR\b", p["value"], re.I)])
        require(nets(ldr) in ({rail, sense}, {sense, ground}), "unsupported divider")
        rising = rail in nets(ldr)
        other = ground if rising else rail
        one([ohms(p) for p in sensor if nets(p) == {sense, other} and len(p["pins"]) == 2])
        assumptions.append("Photoresistance decreases with increasing light.")

    rows = []
    for light, expected in (("below", True), ("above", False)):
        sense_above = (light == "above") == rising
        sink = (plus == sense) != sense_above
        rows.append(dict(light=light, led_on=not sink if drive == "nmos_low_side" else sink,
                         expected_on=expected))
    return dict(comparator=ref, positive=plus, negative=minus, sensor=sense, reference=target,
                driver=drive, series_ohm=series, cases=rows, assumptions=assumptions,
                equality="unverified", calibration="unverified")

