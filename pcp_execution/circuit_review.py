"""Host checks on the submitted pin graph. These do not grant electrical approval."""
from collections import defaultdict
from math import isclose
import re

from pcp_requirements.order import fingerprint
from .pin_review import norm


def _rs485_peer(parts, positive, negative):
    # MAX3483/5/6, Analog Devices datasheet p.7: 6/A noninverting, 7/B inverting.
    # A/B labels alone are not a polarity convention for arbitrary devices.
    for part in parts:
        if not re.match(r"MAX348[356](?!\d)", part["mpn"].upper()):
            continue
        pins = {(p["number"], p["name"]): p["net"] for p in part["pins"]}
        if (pins.get(("6", "A")), pins.get(("7", "B"))) == (positive, negative):
            return dict(ref=part["ref"], noninverting="6", inverting="7")


def _wire_topology(part, signals, sources, parts):
    """Prove supported supply and low-side LED endpoints in the submitted graph."""
    if len(signals) != 2 or not parts:
        return None
    by_ref = {p["ref"]: p for p in parts}
    if len(by_ref) != len(parts) or by_ref.get(part["ref"]) != part:
        return None
    nets = {signal: next(p["net"] for p in part["pins"] if p["number"] == str(i+1))
            for i, signal in enumerate(signals)}
    if len(set(nets.values())) != 2 or any(n.upper().startswith("NC_") for n in nets.values()):
        return None

    def endpoint(p, pin):
        return dict(ref=p["ref"], number=pin["number"], name=pin["name"], net=pin["net"])

    def supply(rail, ground):
        if rail == ground or ground.upper() != "GND":
            return
        endpoints = []
        for p in parts:
            if p["ref"] == part["ref"] or not re.fullmatch(r"U\d+", p["ref"]):
                continue
            power = [pin for pin in p["pins"] if pin["net"] == rail
                     and pin.get("direction") not in ("output", "input")
                     and (pin["name"].upper() in ("VDD", "VCC", "VCC+", "VIN")
                          or pin["name"].upper() == "IN" and pin.get("direction") == "power_in")]
            returns = [pin for pin in p["pins"] if pin["net"] == ground
                       and pin["name"].upper() in ("GND", "VSS", "VEE")]
            if power and returns:
                endpoints.extend([endpoint(p, power[0]), endpoint(p, returns[0])])
        return endpoints or None

    def resistor(a, b):
        for p in parts:
            if not re.fullmatch(r"R\d+", p["ref"]) or len(p["pins"]) != 2:
                continue
            value = re.match(r"\s*(\d+(?:\.\d+)?)", p.get("value", ""))
            if value and float(value[1]) > 0 and {pin["net"] for pin in p["pins"]} == {a, b} and a != b:
                return [endpoint(p, pin) for pin in p["pins"]]

    proof = None
    source_keys = []
    if signals in (["BAT+", "GND"], ["VIN", "GND"]):
        proof = supply(*[nets[s] for s in signals])
        kind = "supply"
    elif signals == ["LED+", "LED-"]:
        rail, sink = nets["LED+"], nets["LED-"]
        for source in parts:
            if source["ref"] == part["ref"] or source.get("manufacturer") != "CUSTOM":
                continue
            # Resolve the input's numbered pads from its own public pin order.
            rows = [(k, p.split("、")) for k, text in sources.items()
                    for p in re.findall(rf"(?<![A-Za-z0-9_]){re.escape(source['ref'])}\s*[（(]([^）)]+)[）)]", text)]
            if len(rows) != 1 or [s.strip() for s in rows[0][1]] not in (["VIN", "GND"], ["BAT+", "GND"]):
                continue
            sp = {p["number"]: p for p in source["pins"]}
            if (len(source["pins"]) != 2 or set(sp) != {"1", "2"} or source.get("mpn") != "WIRE2"
                    or source.get("package") != "WIRE2" or source.get("lcsc_id") != "C000000002"
                    or any(p["name"] != n for n, p in sp.items()) or sp["1"]["net"] != rail):
                continue
            ground = sp["2"]["net"]
            power = supply(rail, ground)
            if not power or sink in (rail, ground):
                continue
            for q in parts:
                qp = {p["name"].upper(): p for p in q["pins"]}
                if not re.fullmatch(r"Q\d+", q["ref"]) or not {"D", "G", "S"} <= qp.keys():
                    continue
                drain, gate, sense = [qp[n]["net"] for n in ("D", "G", "S")]
                sense_path = resistor(sense, ground)
                if (drain != sink or len({rail, sink, gate, sense, ground}) != 5
                        or any(n.upper().startswith("NC_") for n in (gate, sense)) or not sense_path):
                    continue
                for amp in parts:
                    if not re.fullmatch(r"U\d+", amp["ref"]):
                        continue
                    ap = {p["name"].upper(): p for p in amp["pins"]}
                    feedback = ap.get("VIN-", ap.get("IN-"))
                    output = ap.get("OUT", ap.get("VOUT"))
                    if not feedback or not output or feedback["net"] != sense:
                        continue
                    drive = [] if output["net"] == gate else resistor(output["net"], gate)
                    if drive is None or output["net"] in (rail, sink, sense, ground):
                        continue
                    proof = (power + [endpoint(source, p) for p in source["pins"]]
                             + [endpoint(q, qp[n]) for n in ("D", "G", "S")]
                             + sense_path + [endpoint(amp, feedback), endpoint(amp, output)] + drive)
                    source_keys = [rows[0][0]]
                    break
                if proof:
                    break
            if proof:
                break
        kind = "low_side_led"
    if proof:
        return dict(kind=kind, endpoints=proof, parts={
            ref: fingerprint(by_ref[ref]) for ref in sorted({p["ref"] for p in proof})},
                    sources={key: fingerprint(sources[key]) for key in source_keys})


def wire_binding(part, record, sources, parts=()):
    """Resolve public-spec single-row WIRE pads from the approved source, never a blocker."""
    count = len(part["pins"])
    name = f"WIRE{count}"
    link = dict(uuid=name, name=name, libraryUuid="public-spec")
    identity = dict(manufacturer="CUSTOM", mpn=name, package=name, lcsc_id=f"C00000000{count}")
    if (record.get("state") != "matched" or record.get("version") != "public-spec" or count < 2 or not re.fullmatch(r"J\d+", part["ref"])
            or record.get("component") != dict(**identity, uuid=name, libraryUuid="public-spec",
                                                symbol=link, footprint=link)
            or any(part[k] != v for k, v in identity.items())):
        return None
    ref = part["ref"]
    pinouts = [(key, pins.split("、")) for key, text in sources.items()
               for pins in re.findall(rf"(?<![A-Za-z0-9_]){ref}\s*[（(]([^）)]+)[）)]", text)]
    specs = [key for key, text in sources.items() if re.search(
        r"J\s*编号表示顶面焊线口，按括号顺序从\s*1\s*脚起单排排列。相邻中心距\s*2\.540*，"
        r"每个矩形焊盘沿排列方向宽\s*1\.40*、垂直方向长\s*2\.40*(?![\d.])", text)]
    if len(pinouts) != 1 or len(specs) != 1 or len(pinouts[0][1]) != count:
        return None
    key, signals = pinouts[0]
    signals = [s.strip().replace("−", "-") for s in signals]
    topology_required = bool(parts) and signals in (["BAT+", "GND"], ["VIN", "GND"], ["LED+", "LED-"])
    # A pin table and its protocol declaration may be separate order sources.
    # Bind the exact connector reference, never a substring such as J8 in J80.
    differential = {"D+", "D-"} <= set(signals)
    pair_sources = []
    rs485 = conflict = False
    if differential:
        for source, text in sources.items():
            if set(re.findall(r"(?<![A-Za-z0-9_])J\d+(?![A-Za-z0-9_])", text)) != {ref}:
                continue
            protocol = re.search(r"RS\s*[-‑–－]?\s*485(?!\d)", text, re.I)
            polarity = re.findall(r"逻辑\s*1\s*时\s*D([+-])\s*电位(高|低)于\s*D([+-])",
                                  text.replace("−", "-"))
            if protocol or polarity:
                pair_sources.append(source)
            rs485 |= bool(protocol)
            conflict |= any(row not in (("+", "高", "-"), ("-", "低", "+")) for row in polarity)
    aliases = {"调试数据": "SWDIO", "调试时钟": "SWCLK", "复位": "NRST", "BAT+": "BAT_PLUS"}
    pins, pads = {}, {}
    unnamed_pair = False
    numbers = {str(i+1) for i in range(count)}
    if len(record["pins"]) != count or {p["number"] for p in record["pins"] if p["number"] == p["name"]} != numbers:
        return None
    for pin in part["pins"]:
        number = pin["number"]
        if number in pins or number not in numbers or pin["name"] != number:
            return None
        index = int(number) - 1
        signal = signals[index]
        net = pin["net"].upper().replace("−", "-")
        expected = aliases.get(signal, signal).upper()
        if net != signal.upper() and not re.fullmatch(
                rf"(?:{re.escape(ref)}_|UART_)?{re.escape(expected)}(?:_PAD|_DET|_\d+V)?", net):
            if not topology_required and (not differential or signal not in ("D+", "D-")):
                return None
            unnamed_pair = True
        pins[number] = dict(signal=signal, net=pin["net"])
        x = (index - (count - 1) / 2) * 2.54
        pads[number] = [round(x - .7, 8), -1.2, round(x + .7, 8), 1.2]
    binding = dict(sources={k: fingerprint(sources[k]) for k in (key, specs[0], *pair_sources)},
                   pins=pins, pads=pads, box=[pads["1"][0], -1.2, pads[str(count)][2], 1.2])
    if topology_required:
        topology = _wire_topology(part, signals, sources, parts)
        if not topology:
            return None
        topology["parts"][part["ref"]] = fingerprint(part)
        topology["connector_record"] = fingerprint(record)
        binding["topology"] = topology
        binding["sources"].update(topology["sources"])
    if differential:
        nets = {p["signal"]: p["net"] for p in pins.values()}
        pair = (nets["D+"], nets["D-"])
        # This pin map supports logic 1 driving D+ above D-. Do not silently
        # apply it to conflicting polarity declarations.
        valid = (len(set(pair)) == 2 and len(nets) == count and nets.get("GND") not in pair
                 and not conflict and not any(n.startswith("NC_") for n in pair))
        peer = _rs485_peer(parts, *pair)
        # An identifiable transceiver still constrains polarity when a second
        # document omits the connector identifier. Never infer it for USB.
        if rs485 or peer or _rs485_peer(parts, *reversed(pair)):
            binding["rs485_peer"] = peer if valid else None
        elif unnamed_pair:
            return None
    return binding


def _indicator_paths(ref, a, k, resistors, parts, nodes, rails):
    """Yield external anode/cathode nets after tracing one series resistor."""
    if a == k or not all(nodes[net] - {ref} for net in (a, k)):
        return
    for r, pair in resistors.items():
        if len(pair) != 2 or len(pair & {a, k}) != 1:
            continue
        if re.match(r"^\s*0+(?:\.0+)?\s*(?:Ω|R0*|ohm)?(?:\s|$)", parts[r].get("value", ""), re.I):
            continue
        inner, = pair & {a, k}
        outer, = pair - {a, k}
        if inner in rails or nodes[inner] != {ref, r} or not nodes[outer] - {r}:
            continue
        if not any(net.startswith("NC_") for net in (a, k, outer)):
            yield (outer, k) if inner == a else (a, outer)


def inspect_circuit(design, requirements):
    """Check supported circuit motifs independently of self-reported coverage and blockers."""
    parts = {p["ref"]: p for p in design["parts"]}
    pins = {ref: {norm(a["name"]): a["net"] for a in p["pins"]} for ref, p in parts.items()}
    nodes = defaultdict(set)
    for ref, p in parts.items():
        for a in p["pins"]:
            nodes[a["net"]].add(ref)
    issues, recalculated, minimum = {}, {}, {}

    def related(pattern):
        return [rid for rid, text in requirements.items() if re.search(pattern, text, re.I)]

    def issue(code, refs, ids):
        issues["circuit." + code] = dict(requirements=ids, pins={
            ref: {a["number"]: a["net"] for a in parts[ref]["pins"]} for ref in sorted(refs)
        })

    def links(prefix):
        return {ref: {a["net"] for a in p["pins"]} for ref, p in parts.items()
                if re.fullmatch(prefix + r"\d+", ref, re.I)}

    resistors = links("R")
    caps = links("C")
    grounds = {"GND"} | {net for row in pins.values() for name, net in row.items()
                         if name in ("GND", "VSS")}
    supplies = {net for row in pins.values() for name, net in row.items()
                if name in ("VCC+", "VCC", "VDD", "VIN")}
    led_ids = related(r"发光二极管|指示灯|运行灯|红灯|(?<![A-Z])LED(?![A-Z])")
    run_ids = [rid for rid in led_ids if re.search("运行(?:状态|指示灯|灯)", requirements[rid])]
    reset_ids = related("手动复位|复位按键|复位按钮")
    threshold_ids = related("门限|迟滞|欠压")
    power_ids = related("取电|供电|稳压|电流")
    resets = {net for row in pins.values() for name, net in row.items()
              if name in ("NRST", "RESET", "#RESET", "RST", "RST#") and not net.startswith("NC_")}
    if reset_ids and not any(pair & resets and pair & grounds for pair in links("(?:SW|S|K)").values()):
        issue("manual_reset", [r for r, row in pins.items() if resets.intersection(row.values())], reset_ids)

    # Legacy submissions omit direction. Only infer it for GPIO-style pins.
    rails = grounds | supplies
    outputs = {a["net"] for r, p in parts.items() if r.upper().startswith("U") for a in p["pins"]
               if a["net"] not in rails and (
                   a.get("direction", "").lower() in ("output", "bidirectional")
                   or "direction" not in a and re.match(r"^(?:P[A-Z]|GPIO)\d+", norm(a["name"])))}
    indicators = set()
    driven = False
    regulators = set()
    for ref, row in pins.items():
        mpn = parts[ref]["mpn"].upper()
        if {"+IN", "-IN", "OUT"} <= row.keys() and threshold_ids:
            inputs = {row["+IN"], row["-IN"]}
            if any(not nodes[net] - {ref} for net in inputs):
                issue(ref + ".floating_input", [ref], threshold_ids)
            if related("迟滞|两门限|回差") and mpn.startswith(("LMV331", "LM393", "LM339")):
                if not any(row["OUT"] in pair and pair & inputs for pair in resistors.values()):
                    issue(ref + ".feedback", [ref], threshold_ids)
                if not any(any({net, g} in resistors.values() for g in grounds)
                           and any({net, v} in resistors.values() for v in supplies) for net in inputs):
                    issue(ref + ".divider", [ref], threshold_ids)
        if {"CATHODE", "REF", "ANODE"} <= row.keys():
            if not any(row["CATHODE"] in pair and any(nodes[other] - {r}
                       for other in pair - {row["CATHODE"], row["ANODE"]})
                       for r, pair in resistors.items()):
                issue(ref + ".shunt_bias", [ref], threshold_ids or power_ids)
        label = " ".join((mpn, parts[ref].get("value", ""), parts[ref].get("role", "")))
        if ("GND" in row and ({"IN", "OUT"} <= row.keys() or {"VIN", "VOUT"} <= row.keys())
                and (mpn.startswith(("TLV700", "AMS1117")) or re.search(r"\bLDO\b|线性稳压", label, re.I))):
            regulators.add(ref)
            if mpn.startswith("TLV700") and {row.get("OUT", row.get("VOUT")), row["GND"]} not in caps.values():
                issue(ref + ".output_cap", [ref], power_ids)
        if row.keys() in ({"A", "K"}, {"ANODE", "CATHODE"}) and (
                ref.upper().startswith("LED") or re.search("LED|发光二极管|指示灯|运行灯|红灯", label, re.I)
                or re.search(r"(?:^|\s)[深浅亮翠暖冷]?[红橙黄绿青蓝紫白]色?(?:\s|$)", label)):
            indicators.add(ref)
            ends = (row["A"], row["K"]) if "A" in row else (row["ANODE"], row["CATHODE"])
            paths = list(_indicator_paths(ref, *ends, resistors, parts, nodes, rails))
            # Polarity is a property of each connected device, even when the
            # order does not call for a lamp or another indicator works.
            if any((a in grounds and k in outputs) or (a in outputs and k in supplies)
                   for a, k in paths or [ends]):
                issue(ref + ".polarity", [ref], led_ids)
            if not paths and led_ids:
                issue(ref + ".current_limit", [ref], led_ids)
            if any((a in outputs and k in grounds) or (a in supplies and k in outputs) for a, k in paths):
                driven = True
    if run_ids and not driven:
        issue("run_led", indicators or [r for r, row in pins.items() if any(
            "LED" in net.upper() for net in row.values())], run_ids)

    unaccounted = regulators.copy()
    for i, calc in enumerate(design.get("calculations", [])):
        refs = regulators.intersection(calc["refs"])
        formula = calc["formula"]
        if not refs or not re.search(r"I_?(?:VIN|IN)\b|输入电流", formula, re.I):
            continue
        unaccounted -= refs
        # A linear regulator draws the load current plus its ground current.
        # Never evaluate model-supplied expressions as code.
        terms = re.match(r"[^=≈]+[=≈]\s*(\d+(?:\.\d+)?)\s*mA", formula)
        if terms:
            load = minimum[str(i)] = float(terms[1])
            ground = re.fullmatch(r"\s*\+\s*(\d+(?:\.\d+)?)\s*mA"
                                  r"(?:\s*[=≈]\s*(\d+(?:\.\d+)?)\s*mA)?\s*", formula[terms.end():])
            if ground:
                expected = load + float(ground[1])
                recalculated[str(i)] = expected
                if (calc["unit"] == "mA" and isclose(expected, calc["result"], abs_tol=1e-9)
                        and (ground[2] is None or isclose(expected, float(ground[2]), abs_tol=1e-9))):
                    continue
        issue(f"ldo_input.{i}", refs, power_ids)
    if unaccounted and related("整板持续取电|整板总取电|输入电流"):
        issue("ldo_input.missing", unaccounted, power_ids)
    return dict(issues=issues, recalculated_mA=recalculated, input_lower_bound_mA=minimum)
