import math
import re
from .vendor import TABLE


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def norm(name):
    s = name.upper().strip().replace("−", "-")
    return {"IN+": "+IN", "IN-": "-IN", "G": "GATE", "D": "DRAIN", "S": "SOURCE"}.get(
        s, s
    )


def inspect(d, r, *, cache=None, evidence=None):
    require(d["schema"] == "pcp.design.v1" and d["parts"], "invalid parts")
    parts = {}
    for p in d["parts"]:
        ref = p["ref"]
        require(
            isinstance(ref, str) and ref.strip() and ref not in parts,
            "duplicate or invalid reference",
        )
        pins = {}
        for a in p["pins"]:
            n = a["number"]
            require(
                isinstance(n, str)
                and n
                and n not in pins
                and isinstance(a["net"], str)
                and a["net"].strip(),
                ref + " invalid pin",
            )
            pins[n] = a
        parts[ref] = (p, pins)
        require(pins, ref + " missing pins")
    dynamic = {}
    if cache is not None:
        from .component_evidence import verify_components

        dynamic = verify_components(d["parts"], r, cache, evidence)
    for ref, (p, pins) in parts.items():
        mpn = p["mpn"]
        if "lcsc_id" in p:
            if ref not in dynamic:
                r["pending"].append(ref)
                continue
            expected_pins = dynamic[ref]
        elif mpn in TABLE:
            row = TABLE[mpn]
            maker = p["manufacturer"].casefold().replace("on semiconductor", "onsemi")
            if (
                maker != row["manufacturer"].casefold()
                or p["package"] != row["package"]
            ):
                r["errors"].append(ref + " vendor/package mismatch")
                continue
            expected_pins = row["pins"]
        else:
            r["pending"].append(ref)
            continue
        defects = []
        for n, expected in expected_pins.items():
            actual = pins.get(n, {}).get("name")
            if not isinstance(actual, str) or norm(expected) != norm(actual):
                defects.append(f"{ref}.{n} expected {expected}, found {actual}")
        for n in sorted(pins.keys() - expected_pins.keys()):
            defects.append(ref + "." + n + " outside package")
        if not defects:
            r["matched"][ref] = mpn
        r["errors"].extend(defects)
        if (
            mpn == "TL431AIDBZR"
            and "1" in pins
            and "3" in pins
            and pins["1"]["net"] == pins["3"]["net"]
        ):
            r["errors"].append(ref + " cathode and anode shorted")
    return [(p, {n: a["net"] for n, a in pins.items()}) for p, pins in parts.values()]


def ohms(part):
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kKM]?)(?:Ω|ohm|\s|$)", part["value"])
    require(m, "unreadable resistance")
    r = float(m[1]) * {"": 1, "k": 1000, "K": 1000, "M": 1e6}[m[2]]
    require(math.isfinite(r) and r > 0, "bad resistance")
    return r


def one(items):
    require(len(items) == 1, "missing or ambiguous component/parameter")
    return items[0]
