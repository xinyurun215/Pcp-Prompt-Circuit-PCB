from .vendor import TABLE


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def norm(name):
    s = name.upper().strip().replace("−", "-")
    return {"IN+": "+IN", "IN-": "-IN", "G": "GATE", "D": "DRAIN", "S": "SOURCE"}.get(
        s, s
    )


def inspect(d, r):
    require(d["schema"] == "pcp.design.v1" and d["parts"], "invalid parts")
    parts = {}
    for p in d["parts"]:
        ref = p["ref"]
        require(ref and ref not in parts, "duplicate reference")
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
        parts[ref] = (p, {n: a["net"] for n, a in pins.items()})
        require(pins, ref + " missing pins")
        mpn = p["mpn"]
        if mpn not in TABLE:
            r["pending"].append(ref)
            continue
        row = TABLE[mpn]
        maker = p["manufacturer"].casefold().replace("on semiconductor", "onsemi")
        if maker != row["manufacturer"].casefold() or p["package"] != row["package"]:
            r["errors"].append(ref + " vendor/package mismatch")
            continue
        defects = []
        for n, expected in row["pins"].items():
            actual = pins.get(n, {}).get("name", "missing")
            if norm(expected) != norm(actual):
                defects.append(f"{ref}.{n} expected {expected}, found {actual}")
        for n in pins.keys() - row["pins"].keys():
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
    return list(parts.values())
