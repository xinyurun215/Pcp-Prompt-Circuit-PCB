"""Host-bound checks for a single-rail controller, UART, SWD and optional USB FS."""

import argparse
from http.client import HTTPException
import json
import math
import re
from collections import defaultdict
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from . import catalog
from .design import identity
from .documents import sha
from .pin_review import require

SCHEMA = "pcp.controller.v1"
USB_INPUT_LIMIT_F = 10e-6  # USB Type-C Release 2.0, sink VBUS capacitance, p.142
ROLES = {
    "mcu": "supply gnd reset boot xin xout tx rx swdio swclk",
    "supply": "vin gnd",
    "usb_sink": "vin gnd cc1 cc2",
    "ldo": "vin gnd supply",
    "uart": "tx rx gnd",
    "debug": "swdio swclk gnd reset supply",
    "crystal": "xin xout",
}
USB_ROLES = {
    **ROLES,
    "mcu": "supply gnd reset boot tx rx swdio swclk dp dm",
    "usb_sink": "vin gnd cc1 cc2 dp dm",
    "usb_esd": "vin gnd dp dm",
}
FIELDS = {
    "mcu": "min_V max_V max_Hz",
    "ldo": "output_V max_input_V dropout_V max_A iq_A max_C min_output_F",
    "crystal": "frequency_Hz load_pF",
    "usb_sink": "max_input_V max_A",
    "usb_esd": "max_input_V max_pF",
    "capacitor": "F V tolerance",
    "resistor": "ohm W",
}


def collect(parts, folder, fetch=catalog.fetch):
    """Keep candidate-specific snapshots separate from the live design tool's memory."""
    folder.mkdir()
    sources = {}
    for part in parts:
        code = part["lcsc_id"]
        component = identity(part)
        if code in sources:
            require(sources[code]["component"] == component, "conflicting component identity")
            continue
        source = sources[code] = dict(component=component)
        try:
            url = catalog.origin(code)
            data = fetch(url)
            catalog.parse(data, component)
        except (ValueError, OSError, HTTPException, TypeError, LookupError, AttributeError) as exc:
            source["pending"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            continue
        (folder / (code + ".bin")).write_bytes(data)
        source["catalog_sha256"] = sha(data)
    return sources


def passive_value(part):
    """Only remove a separated package label matching this exact component."""
    return part["value"].strip().removesuffix(" "+part.get("package","")).rstrip()


def magnitude(text, unit):
    if unit == "ohm":
        text = re.sub(r"(?:Ω|[Oo]hms?|R)$", "", text)
        unit = ""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([pnuµμmkM]?)" + re.escape(unit), text.strip())
    require(match, "invalid value " + text)
    scale = {"":1, "p":1e-12, "n":1e-9, "u":1e-6, "µ":1e-6, "μ":1e-6, "m":1e-3, "k":1e3, "M":1e6}
    return float(match[1]) * scale[match[2]]


def supplier(kind, facts):
    if kind == "resistor":
        return dict(ohm=magnitude(facts["Resistance"], "ohm"), W=magnitude(facts["Power(Watts)"], "W"))
    if kind == "capacitor":
        require("Multilayer Ceramic Capacitors" in facts["Category"], "need technology and polarity")
        return dict(F=magnitude(facts["Capacitance"], "F"), V=magnitude(facts["Voltage Rating"], "V"),
                    tolerance=magnitude(facts["Tolerance"].removeprefix("±"), "%") / 100, technology="ceramic")
    if kind == "crystal":
        return dict(frequency_Hz=magnitude(facts["Frequency"], "Hz"),
                    load_pF=magnitude(facts["Load Capacitance"], "F") * 1e12)
    if kind in ("uart", "debug", "supply"):
        return dict(contacts=int(facts["Number of Pins"].removesuffix("P")))
    raise ValueError("pin and limit reference required")


def evidence(part, model, source, folder):
    """Recheck supplier bytes or a separate, trusted host transcription, never model claims."""
    component = identity(part)
    require(source.get("component") == component, "source identity mismatch")
    code, kind = model["code"], model["kind"]
    if "reference" in source:
        digest = source["reference"]
        require(re.fullmatch("[0-9a-f]{64}", digest), "invalid reference digest")
        path = folder / (digest + ".json")
        require(sha(path.read_bytes()) == digest, "changed reference")
        entry = read_json(path)
        require(entry["component"] == component and entry["pins"] == model["pins"]
                and entry["url"].startswith("https://") and entry["section"].strip(), "reference mismatch")
        require(entry["kind"] == kind, "reference role mismatch")
        if "document" in entry:
            doc = entry["document"]
            require(re.fullmatch("[0-9a-f]{64}", doc) and sha((folder / (doc+".pdf")).read_bytes()) == doc,
                    "changed reference document")
        attrs = entry["attributes"]
        origin = dict(url=entry["url"], section=entry["section"], sha256=digest, method="reference")
    else:
        require("catalog_sha256" in source, source.get("pending", "missing supplier snapshot"))
        url = catalog.origin(code)
        data = (folder / (code + ".bin")).read_bytes()
        require(sha(data) == source["catalog_sha256"], "changed catalog")
        attrs = supplier(kind, catalog.parse(data, component))
        origin = dict(url=url, sha256=source["catalog_sha256"], method="catalog")
    fields = FIELDS.get(kind, "").split()
    if kind == "ldo":
        if "ic_only_W" in attrs:
            fields.append("ic_only_W")
            require(finite(attrs["rating_C"]), "invalid package rating temperature")
            if attrs.get("max_C") is None:
                fields.remove("max_C")
        fields.extend(k for k in ("min_input_F","dropout_at_A") if k in attrs)
    if kind == "mcu" and "dp" in model["pins"].values():
        fields.extend(("hsi48_Hz","usb_fs_Mbps","usb_min_V","usb_max_V"))
    for field in fields:
        number = attrs[field]
        require(type(number) in (int,float) and math.isfinite(number) and number >= 0
                and (number or field in ("iq_A","dropout_V","tolerance")), "invalid " + field)
    if kind == "capacitor":
        require(attrs["tolerance"] < 1 and attrs["technology"] in ("ceramic","tantalum"), "capacitor evidence")
        if attrs["technology"] == "tantalum":
            require(attrs["positive"] in model["pins"], "polarity missing")
    if kind == "ldo":
        require(attrs["output_type"] in ("ceramic","tantalum"), "output type missing")
    if kind in ("debug","uart","supply") and "contacts" in attrs:
        require(attrs["contacts"] == len(model["pins"]), "connector pin count")
    return attrs, dict(origin, component=component, attributes=attrs)


def topology(parts, models, facts, errors, *, usb_fs=False):
    """Compare the partition of physical terminals, independent of the candidate net labels."""
    roles, nets, groups = defaultdict(set), defaultdict(set), defaultdict(list)
    pairs = {}
    valid = set("vin supply gnd reset boot tx rx swclk swdio xin xout cc1 cc2 nc".split())
    required = USB_ROLES if usb_fs else ROLES
    if usb_fs:
        valid = (valid - {"xin","xout"}) | {"dp","dm"}
    channels, endpoints = {}, defaultdict(set)
    for ref, part in sorted(parts.items()):
        model = models[ref]
        kind, expected = model["kind"], model["pins"]
        actual = {pin["number"]: pin["net"] for pin in part["pins"]}
        require(actual.keys() == expected.keys() and len(actual) == len(part["pins"])
                and set(expected.values()) <= valid, ref + " incomplete physical pin map")
        require(part["lcsc_id"] == model["code"], ref + " profile identity mismatch")
        active = set(expected.values()) - {"nc"}
        if kind in required:
            wanted = set(required[kind].split())
            if kind == "debug" and len(expected) == 4:
                wanted.remove("reset")
            if kind == "crystal":
                require(len(expected) in (2,4), ref+" unsupported crystal pin count")
                if len(expected) == 4:
                    require(list(expected.values()).count("gnd") == 2, ref+" expected two case grounds")
                    wanted.add("gnd")
            if kind=="uart" and usb_fs and "supply" in active:
                wanted.add("supply")
            require(active == wanted, ref + " missing or extra role")
            for role in active - {"supply","vin","gnd"}:
                count = 2 if role in ("dp","dm") and kind in ("usb_sink","usb_esd") else 1
                require(list(expected.values()).count(role)==count, ref+" wrong pin count for "+role)
            if kind=="usb_esd":
                for role in ("dp","dm"):
                    channels[role] = {actual[n] for n,r in expected.items() if r==role}
            elif usb_fs and kind in ("mcu","usb_sink"):
                for role in ("dp","dm"):
                    labels = {actual[n] for n,r in expected.items() if r==role}
                    if len(labels)!=1:
                        errors.append(ref+" split USB contacts "+role)
                    endpoints[role].update(labels)
        else:
            require(kind in ("resistor","capacitor") and len(expected) == len(active) == 2,
                    ref + " unsupported passive")
        groups[kind].append(ref)
        if kind == "crystal":
            # Only the resonator terminals can be interchanged. Case pins must
            # join the common ground individually, never the oscillator nets.
            pairs[ref] = {n:actual[n] for n,r in expected.items() if r in ("xin","xout")}
        if kind in ("resistor", "capacitor"):
            pairs[ref] = actual
            continue
        for num, role in sorted(expected.items()):
            if kind == "crystal" and role in ("xin","xout"):
                continue
            net = actual[num]
            if (role == "nc") != net.startswith("NC_"):
                errors.append(f"{ref}.{num} expected {role}, got {net}")
            if role != "nc":
                roles[role].add(net)
                nets[net].add(role)
    for kind in ("mcu","ldo","uart","debug"):
        require(len(groups[kind]) == 1, "expected one " + kind)
    require(len(groups["crystal"]) == (0 if usb_fs else 1), "wrong crystal count")
    if usb_fs:
        require(len(groups["usb_sink"])==1 and len(groups["usb_esd"])==1, "expected protected USB-C")
    require(len(groups["usb_sink"] + groups["supply"]) == 1, "expected one power inlet")
    for role, labels in sorted(roles.items()):
        # A flow-through protection channel can join two different net labels.
        if role in channels:
            if endpoints[role] != channels[role]:
                errors.append("open USB "+role)
            continue
        if len(labels) != 1:
            errors.append(f"open {role}: {sorted(labels)}")
    for net, signals in sorted(nets.items()):
        if len(signals) != 1:
            errors.append(f"short {net}: {sorted(signals)}")
    # Reversing an unpolarized two-terminal part does not change its function.
    for ref, actual in pairs.items():
        wanted = {models[ref]["pins"][n] for n in actual}
        if len(set(actual.values())) != 2 or any(roles[r].isdisjoint(actual.values()) for r in wanted):
            errors.append(f"{ref} expected {sorted(wanted)}, got {actual}")
        positive = facts.get(ref, {}).get("positive")
        if positive and roles["gnd"] == {actual[positive]} and nets[actual[positive]] == {"gnd"}:
            errors.append(ref + " reversed capacitor")
    return groups


def finite(value):
    return type(value) in (int,float) and math.isfinite(value)


def esr_range(values):
    low,high = values
    require(finite(low) and finite(high) and 0 <= low <= high, "invalid ESR range")
    return low,high


def local_capacitors(models, groups, facts, result):
    """Bind each local capacitor to just one physical pin, even on a shared rail."""
    cpu, = groups["mcu"]
    reg, = groups["ldo"]
    by_pin = defaultdict(list)
    for ref in sorted(groups["capacitor"]):
        if "local_to" not in models[ref]:
            continue
        target = models[ref]["local_to"]
        owner,_,number = target.partition(".")
        role = models.get(owner,{}).get("pins",{}).get(number)
        require((owner == cpu and role == "supply" or owner == reg and role in ("vin","supply"))
                and set(models[ref]["pins"].values()) == {role,"gnd"}, "invalid local capacitor "+ref)
        by_pin[target].append(ref)

    required = facts.get(cpu,{}).get("pin_bypass_F",{})
    for number,values in required.items():
        require(models[cpu]["pins"].get(number) == "supply" and isinstance(values,list) and values
                and all(finite(v) and v > 0 for v in values), "invalid bypass pin or value")
        target = cpu+"."+number
        available = list(by_pin[target])
        if any(ref not in facts for ref in available):
            result["pending"][target] = "missing local bypass evidence"
            continue
        matched, missing = [], []
        for value in values:
            match = next((r for r in available if facts[r]["technology"] == "ceramic"
                          and math.isclose(facts[r]["F"],value)),None)
            if match is None:
                missing.append(value)
                result["errors"].append(f"{target} missing local bypass {value:g} F")
            else:
                matched.append(match)
                available.remove(match)
        result.setdefault("pin_bypass",{})[target] = dict(required_F=values,assigned=by_pin[target],
                                                         matched=matched,missing_F=missing)

    ldo = facts.get(reg,{})
    if "min_input_F" not in ldo:
        return
    c = result["conditions"]
    unresolved = []
    for role,limit,voltage in [("vin",ldo["min_input_F"],c["max_V"]),
                               ("supply",ldo["min_output_F"],ldo["output_V"])]:
        assigned = [r for n,k in models[reg]["pins"].items() if k == role for r in by_pin[reg+"."+n]]
        if any(ref not in facts for ref in assigned):
            unresolved.append("missing "+role+" filter evidence")
            continue
        eligible = [r for r in assigned if facts[r]["technology"] == ldo["output_type"]]
        row = result.setdefault("stability",{})[role] = dict(assigned=assigned,required_F=limit)
        if not eligible:
            result["errors"].append("ldo "+role+" local capacitor")
            continue
        # Screen one designated filter. Summing distant or parallel parts would
        # not establish the regulator's local capacitance or ESR.
        primary = max(eligible,key=lambda r:facts[r]["F"])
        cap = facts[primary]
        floor = cap["F"]*(1-cap["tolerance"])
        row.update(primary=primary,nominal_F=cap["F"],tolerance_floor_F=floor)
        if floor < limit and not math.isclose(floor,limit):
            result["errors"].append("ldo "+role+" tolerance floor")
        op = cap.get("operating")
        if not op or not all(finite(op.get(k)) for k in ("max_V","min_C","max_C","min_F")) or not (
                op["max_V"] >= voltage and op["min_C"] <= c["ambient_C"] <= op["max_C"]):
            unresolved.append(primary+" missing effective capacitance at operating conditions")
            continue
        require(0 <= op["min_F"] <= cap["F"], "invalid effective capacitance")
        row["effective_min_F"] = op["min_F"]
        if op["min_F"] < limit:
            result["errors"].append("ldo "+role+" effective capacitance")
        if role == "supply":
            if len(assigned)!=1 or "esr_ohm" not in op or "esr_ohm" not in ldo:
                unresolved.append("output ESR or parallel network unverified")
            else:
                low,high = esr_range(ldo["esr_ohm"])
                a,b = esr_range(op["esr_ohm"])
                row["esr_ohm"] = [a,b]
                if a < low or b > high:
                    result["errors"].append("ldo output ESR")
    if unresolved:
        result["pending"]["stability"] = unresolved


def evaluate(design, spec, folder):
    require(spec["schema"] == SCHEMA and fingerprint(design) == spec["design"], "controller binding mismatch")
    models, sources, c = spec["models"], spec["sources"], spec["conditions"]
    usb_fs = c.get("usb_clock") == "hsi48_crs"
    require(usb_fs or "usb_clock" not in c, "unsupported USB clock")
    parts = {p["ref"]:p for p in design["parts"]}
    require(len(parts) == len(design["parts"]) and parts.keys() == models.keys(), "controller inventory mismatch")
    clock_fields = () if usb_fs else ("stray_pF","load_error_pF","clock_ratio")
    for key in ("min_V","max_V","load_A","ambient_C","theta_C_W",*clock_fields,"baud","baud_error_pct","max_reset_s"):
        x = c[key]
        if key == "theta_C_W" and x is None:
            continue
        require(type(x) in (int,float) and math.isfinite(x) and (x > 0 or key == "ambient_C"
                or (x == 0 and key in ("stray_pF","load_error_pF","load_A"))), "invalid " + key)
    require(c["min_V"] <= c["max_V"] and isinstance(c["bypass_F"],list) and c["bypass_F"]
            and all(type(x) in (int,float) and math.isfinite(x) and x > 0 for x in c["bypass_F"])
            and isinstance(c["assumptions"],list) and all(isinstance(x,str) and x.strip() for x in c["assumptions"]),
            "invalid operating conditions")
    errors, pending, facts, origins = [], {}, {}, {}
    for ref, part in sorted(parts.items()):
        model = models[ref]
        try:
            facts[ref], origins[ref] = evidence(part, model, sources.get(model["code"],{}), folder)
        except (OSError, ValueError, TypeError, LookupError, AttributeError) as exc:
            pending[ref] = "missing snapshot" if isinstance(exc, OSError) else str(exc)
    groups = topology(parts, models, facts, errors, usb_fs=usb_fs)
    result = dict(errors=errors, pending=pending, sources=origins, conditions=c, power={}, signal={},
                  inputs_sha256=fingerprint(spec), release=False)

    def check(ok, message):
        if not ok:
            errors.append(message)

    def one(kind):
        return facts.get(groups[kind][0])

    reg, cpu = one("ldo"), one("mcu")
    xtal = None if usb_fs else one("crystal")
    power, signal = result["power"], result["signal"]
    if reg:
        out = reg["output_V"]
        watts = (c["max_V"]-out)*c["load_A"] + c["max_V"]*reg["iq_A"]
        temp = None if c["theta_C_W"] is None else c["ambient_C"] + watts*c["theta_C_W"]
        power.update(dissipation_W=watts, junction_C=temp, dropout_margin_V=c["min_V"]-out-reg["dropout_V"])
        if c["load_A"] > reg.get("dropout_at_A",reg["max_A"]):
            power["dropout_margin_V"] = None
            pending["dropout"] = "load exceeds characterized dropout current"
        else:
            check(c["min_V"] >= out + reg["dropout_V"], "ldo dropout")
        check(c["max_V"] <= reg["max_input_V"] and c["load_A"] <= reg["max_A"], "ldo input or current rating")
        if temp is None or reg.get("max_C") is None:
            pending["thermal"] = "missing board thermal resistance or junction temperature limit"
        else:
            check(temp <= reg["max_C"], "ldo junction temperature")
        if "ic_only_W" in reg:
            power.update(ic_only_margin_W=reg["ic_only_W"]-watts,rating_C=reg["rating_C"])
            if watts > reg["ic_only_W"] or c["ambient_C"] > reg["rating_C"]:
                pending["package"] = "verify board dissipation and ambient derating"
        if groups["usb_sink"] and (usb := one("usb_sink")):
            check(c["max_V"] <= usb["max_input_V"] and c["load_A"]+reg["iq_A"] <= usb["max_A"],
                  "USB connector rating")
        if cpu:
            check(cpu["min_V"] <= out <= cpu["max_V"], "mcu supply voltage")

    resistors, caps = defaultdict(list), defaultdict(list)
    for ref in groups["resistor"] + groups["capacitor"]:
        m = models[ref]
        pair = frozenset(m["pins"].values())
        if ref not in facts:
            continue
        a, value = facts[ref], passive_value(parts[ref])
        if m["kind"] == "resistor":
            require(pair in ({"reset","supply"}, {"boot","gnd"}, {"cc1","gnd"}, {"cc2","gnd"}),
                    ref + " unsupported resistor topology")
            check(math.isclose(magnitude(value,"ohm"),a["ohm"]), ref + " resistance mismatch")
            resistors[pair].append(a["ohm"])
            if reg:
                voltage = c["max_V"] if pair & {"cc1","cc2","vin"} else reg["output_V"]
                check(voltage**2/a["ohm"] <= a["W"], ref + " resistor power")
        else:
            nominal, _, rating = value.partition("/")
            check(math.isclose(magnitude(nominal,"F"),a["F"]), ref + " capacitance mismatch")
            if rating:
                check(math.isclose(magnitude(rating,"V"),a["V"]), ref + " voltage rating mismatch")
            require("gnd" in pair and pair <= {"gnd","vin","supply","reset","xin","xout"},
                    ref + " unsupported capacitor topology")
            node, = pair - {"gnd"}
            caps[node].append(a)
            if reg:
                check((c["max_V"] if node=="vin" else reg["output_V"]) <= a["V"], ref + " capacitor voltage")
    if not any(ref in pending for ref in groups["resistor"]):
        reset = resistors[frozenset(("reset","supply"))]
        check(len(reset)==1, "reset pull-up")
        check(len(resistors[frozenset(("boot","gnd"))])==1, "boot pull-down")
        if groups["usb_sink"]:
            for cc in ("cc1","cc2"):
                check(resistors[frozenset((cc,"gnd"))] == [5100], cc+" sink termination")
        if reset and caps["reset"]:
            signal["reset_s"] = reset[0]*sum(a["F"] for a in caps["reset"])
            check(signal["reset_s"] <= c["max_reset_s"], "reset time constant")
    local_capacitors(models,groups,facts,result)
    if not any(ref in pending for ref in groups["capacitor"]):
        check(bool(caps["reset"]) and bool(caps["vin"]), "reset or input capacitor missing")
        available = [a["F"] for a in caps["supply"] if a["technology"] == "ceramic"]
        for need in c["bypass_F"]:
            match = next((v for v in available if math.isclose(v,need)),None)
            if match:
                available.remove(match)
            else:
                errors.append(f"missing bypass {need:g} F")
        if reg:
            check(any(a["technology"] == reg["output_type"] and a["F"] >= reg["min_output_F"]
                      for a in caps["supply"]), "ldo output capacitor")
        power["input_upper_F"] = sum(a["F"]*(1+a["tolerance"]) for a in caps["vin"])
        if groups["usb_sink"]:
            # Only direct VBUS capacitors enter the detached-port screen. The
            # regulator's output charge is relevant to startup, not a parallel C.
            result["usb_input"] = dict(
                limit_F=USB_INPUT_LIMIT_F, margin_F=USB_INPUT_LIMIT_F-power["input_upper_F"],
                direct_charge_C=power["input_upper_F"] * c["max_V"],
                downstream_nominal_F=sum(a["F"] for a in caps["supply"]),
                inrush_test="NOT_TESTED",
            )
            if power["input_upper_F"] > USB_INPUT_LIMIT_F:
                pending["inrush"] = "USB 输入电容容差上限超过 10 µF，需复核有效电容及热插拔浪涌"
        if not usb_fs and len(caps["xin"]) == len(caps["xout"]) == 1:
            left,right = caps["xin"][0],caps["xout"][0]
            def effective(sign):
                a, b = (v["F"]*(1+sign*v["tolerance"]) for v in (left,right))
                return a*b/(a+b)*1e12 + c["stray_pF"]

            load = effective(0)
            signal.update(load_pF=load, load_low_pF=effective(-1), load_high_pF=effective(1))
            if xtal:
                check(max(abs(signal[k]-xtal["load_pF"]) for k in ("load_low_pF","load_high_pF"))
                      <= c["load_error_pF"], "crystal load")
        elif not usb_fs:
            errors.append("crystal load capacitors")
    hz = None
    if usb_fs:
        fs = result["usb_fs"] = dict(clock=c["usb_clock"], firmware="NOT_TESTED",
                                      impedance="NOT_ROUTED", enumeration="NOT_TESTED")
        if cpu:
            hz = cpu["hsi48_Hz"]
            check(hz==48e6 and cpu["usb_fs_Mbps"]==12, "USB FS clock or speed")
            if reg:
                check(cpu["usb_min_V"]<=reg["output_V"]<=cpu["usb_max_V"],"USB transceiver supply")
            fs.update(clock_Hz=hz, nominal_Mbps=cpu["usb_fs_Mbps"])
        if esd := one("usb_esd"):
            check(c["max_V"]<=esd["max_input_V"],"USB protection voltage")
            fs["protection_max_pF"]=esd["max_pF"]
    if xtal:
        crystal = groups["crystal"][0]
        check(math.isclose(magnitude(parts[crystal]["value"],"Hz"),xtal["frequency_Hz"]),
              crystal + " crystal frequency mismatch")
        hz = xtal["frequency_Hz"] * c["clock_ratio"]
    if hz is not None:
        divider = max(1,round(hz/c["baud"]))
        error = 100*(hz/divider/c["baud"]-1)
        signal.update(clock_Hz=hz, divider=divider, baud=hz/divider, baud_error_pct=error)
        check(16 <= divider <= 65535 and abs(error) <= c["baud_error_pct"], "uart divider or baud error")
        if cpu:
            check(hz <= cpu["max_Hz"], "mcu clock limit")
    return result


def main():
    from .revision import read_candidate
    parser = argparse.ArgumentParser(description="Collect controller component snapshots for offline review")
    for name in ("inputs", "run", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    raw, _, _ = read_candidate(args.inputs, args.run)
    design = json.loads(raw)
    args.out.mkdir(parents=True)
    sources = collect(design["parts"], args.out / "controller-evidence")
    result = dict(schema=SCHEMA, design=fingerprint(design),
                  plan_sha256=fingerprint(read_json(args.inputs / "plan.json")), sources=sources)
    (args.out / "sources.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print("parts", len(sources), "pending", [k for k,v in sources.items() if "pending" in v])


if __name__ == "__main__":
    main()
