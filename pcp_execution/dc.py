"""Host-sourced DC operating points. No component, net or application name lookup."""

import json
import math
import re
from collections import Counter
import numpy as np
from pcp_requirements.order import fingerprint
from .pin_review import norm, require


# Each pin list is in role order, never in the order of the candidate's pins.
ROLES = {
    "supply": "positive return",
    "usb_c_sink": "VBUS GND EH CC1 CC2",
    "resistor": "a b",
    "rheostat": "a b wiper",
    "potentiometer": "a b wiper",
    "capacitor": "a b",
    "comparator": "V+ V- IN+ IN- OUT",
    "dual_open_collector": "V+ V- IN+ IN- OUT IN+2 IN-2 OUT2",
    "nmos": "G S D",
    "led": "A K",
}
UNITS = {
    "supply": dict(voltage="V", current_max="A"),
    "resistor": dict(resistance="ohm", power_max="W"),
    "capacitor": dict(voltage_max="V"),
    "comparator": dict(
        supply_min="V",
        supply_max="V",
        cm_min="V",
        cm_max="V",
        offset_max="V",
        high_drop="V",
        low="V",
        output_max="A",
        iq="A",
    ),
    "nmos": dict(
        drive_min="V",
        off_max="V",
        vgs_max="V",
        vds_max="V",
        ron="ohm",
        current_max="A",
        power_max="W",
    ),
    "led": dict(vf="V", current_min="A", current_max="A", power_max="W"),
}
UNITS["rheostat"] = UNITS["resistor"]
UNITS["usb_c_sink"] = UNITS["supply"]
UNITS["potentiometer"] = dict(UNITS["resistor"], fraction="1")
UNITS["dual_open_collector"] = dict(UNITS["comparator"], leakage_max="A")
del UNITS["dual_open_collector"]["high_drop"]
COMPARATORS = {"comparator", "dual_open_collector"}


def validate_sources(sources):
    require(isinstance(sources, dict) and sources, "missing DC sources")
    for key, src in sources.items():
        require(
            key.strip()
            and isinstance(src.get("condition"), str)
            and src["condition"].strip(),
            "missing source condition",
        )
        if "supply_range_V" in src:
            bounds = src["supply_range_V"]
            require(isinstance(bounds, list) and len(bounds) == 2
                    and all(type(x) in (int, float) and math.isfinite(x) for x in bounds)
                    and 0 <= bounds[0] <= bounds[1], "invalid source supply_range_V")
        if src["kind"] in ("datasheet", "reference"):
            require(
                src["url"].startswith("https://")
                and (src["kind"] != "reference" or isinstance(src.get("component"), dict))
                and type(src["page"]) is int
                and src["page"] > 0
                and re.fullmatch("[0-9a-f]{64}", src["sha256"]),
                "incomplete datasheet reference",
            )
        else:
            require(src["kind"] == "assumption", "unknown DC source")


def parameters(models, sources, overrides):
    require(
        isinstance(overrides, dict) and overrides.keys() <= models.keys(),
        "unknown override",
    )
    values = {}
    for ref, model in models.items():
        fields = UNITS[model["kind"]]
        base = model["params"]
        if model["kind"] in COMPARATORS and "input_bias_max" in base:
            fields = dict(fields, input_bias_max="A")
        changes = overrides.get(ref, {})
        require(
            base.keys() == fields.keys() and changes.keys() <= fields.keys(),
            ref + " missing or unknown DC parameter",
        )
        values[ref] = {}
        for key, unit in fields.items():
            value, actual, source = changes.get(key, base[key])
            require(
                actual == unit
                and source in sources
                and type(value) in (float, int)
                and math.isfinite(value)
                and value >= 0,
                f"{ref}.{key} invalid unit, value or source",
            )
            values[ref][key] = float(value)
        v = values[ref]
        require(v.get("fraction", 0) <= 1, ref + " invalid wiper fraction")
        for key in ("resistance", "ron", "voltage", "vf", "power_max", "current_max"):
            require(v.get(key, 1) > 0, f"{ref}.{key} must be positive")
        for a, b in (
            ("supply_min", "supply_max"),
            ("cm_min", "cm_max"),
            ("current_min", "current_max"),
        ):
            if a in v:
                require(v[a] <= v[b], ref + " inverted limits")
        if "drive_min" in v:
            require(
                v["off_max"] < v["drive_min"] <= v["vgs_max"],
                ref + " invalid drive limits",
            )
    return values


def input_gaps(dc):
    """Check effective sources separately from the reproducible DC calculation."""
    models = dc["models"]
    comp = next((r for r, m in models.items() if m["kind"] in COMPARATORS), None)
    supply = next(r for r, m in models.items() if m["kind"] in ("supply", "usb_c_sink"))
    gaps = {}
    for case in dc["cases"]:
        overrides = case.get("overrides", {})
        voltage = overrides.get(supply, {}).get("voltage", models[supply]["params"]["voltage"])[0]
        for ref, model in models.items():
            params = model["params"] | overrides.get(ref, {})
            for key, (_, _, source) in params.items():
                src = dc["sources"][source]
                bounds = src.get("supply_range_V")
                required = ref == comp and key in ("offset_max", "input_bias_max")
                if not required and (not bounds or src["kind"] == "assumption"):
                    continue
                if bounds and bounds[0] <= voltage <= bounds[1]:
                    continue
                reason = "outside_supply_range" if bounds else "missing_supply_range"
                gaps.setdefault((ref, key, source, voltage, reason), []).append(case["id"])
            if ref == comp and "input_bias_max" not in params:
                missing = (ref, "input_bias_max", None, voltage, "missing_input_bias_max")
                gaps.setdefault(missing, []).append(case["id"])
    return [dict(parameter=f"{ref}.{key}", source=source, supply_V=voltage, reason=reason, cases=ids)
            for (ref, key, source, voltage, reason), ids in gaps.items()]


class WiringError(ValueError):
    """A contradiction in a supported circuit, distinct from missing evidence."""


def connected(ok, reason):
    if not ok:
        raise WiringError(reason)


def topology(parts, models):
    require({p["ref"] for p, _ in parts} == models.keys(), "DC component set mismatch")
    active, resistors, caps = {}, {}, {}
    unused, used = [], set()
    cc = spare = pot = None
    for p, pins in sorted(parts, key=lambda item: item[0]["ref"]):
        ref = p["ref"]
        m = models[ref]
        kind, roles = m["kind"], m["pins"]
        require(
            kind in ROLES and roles.keys() == set(ROLES[kind].split()),
            ref + " unsupported roles",
        )
        names = {a["number"]: a["name"] for a in p["pins"]}
        if kind == "usb_c_sink":
            groups = {k: roles[k] for k in ("VBUS", "GND", "EH")}
            require(all(isinstance(g, list) and g for g in groups.values()), ref + " missing USB pins")
            groups.update(CC1=[roles["CC1"]], CC2=[roles["CC2"]])
            numbers = [n for group in groups.values() for n in group]
            require(all(names.get(n) == k for k, group in groups.items() for n in group)
                    and all(names[n] not in groups for n in m.get("nc", [])), ref + " USB role conflict")
        else:
            numbers = list(roles.values())
        numbers += m.get("nc", [])
        require(
            len(numbers) == len(set(numbers)) and set(numbers) == pins.keys(),
            ref + " physical pin mismatch",
        )
        if kind == "dual_open_collector":
            for role, number in roles.items():
                symbol = norm(names[number])
                base = role.removesuffix("2")
                channel = "2" if role.endswith("2") else "1"
                allowed = {norm(base)}
                if base in ("IN+", "IN-", "OUT"):
                    allowed.add(base[:2]+channel+base[2:] if base != "OUT" else "OUT"+channel)
                elif base == "V-":
                    allowed.add("GND")
                require(symbol in allowed, ref + " pin role conflict")
        elif kind in ("nmos", "comparator", "led"):
            require(
                all(norm(names[n]) == norm(k) for k, n in roles.items()),
                ref + " pin role conflict",
            )
        unused.extend(pins[n] for n in m.get("nc", []))
        if kind == "usb_c_sink":
            positive, negative = pins[groups["VBUS"][0]], pins[groups["GND"][0]]
            connected(all(pins[n] == positive for n in groups["VBUS"]) and
                      all(pins[n] == negative for n in groups["GND"] + groups["EH"]),
                      ref + " USB rail or shield mismatch")
            cc = (pins[roles["CC1"]], pins[roles["CC2"]])
            connected(len({positive, negative, *cc}) == 4, ref + " USB CC short")
            used.update(cc)
            kind, nets = "supply", [positive, negative]
        else:
            nets = [pins[roles[k]] for k in ROLES[kind].split()]
        if kind == "dual_open_collector":
            spare = nets[5:7]
            unused.append(nets.pop())
            used.update(spare)
            kind, nets = "comparator", nets[:5]
        used.update(nets)
        if kind == "potentiometer":
            require(pot is None, "multiple potentiometers unsupported")
            connected(len(set(nets)) == 3, ref + " shorted potentiometer")
            pot = (ref, *nets)
            continue
        if kind == "rheostat":
            require(nets.pop() == nets[1], ref + " requires wiper tied to b")
        if kind in ("resistor", "rheostat", "capacitor"):
            connected(nets[0] != nets[1], ref + " shorted")
            (caps if kind == "capacitor" else resistors)[ref] = nets
        else:
            require(kind not in active, "multiple " + kind + " stages unsupported")
            active[kind] = (ref, *nets)
    connected(
        not used.intersection(unused) and len(set(unused)) == len(unused),
        "NC connected",
    )
    supply, hi, lo = active["supply"]
    connected(hi != lo, "supply short")
    comp, fet, led = (active.get(k) for k in ("comparator", "nmos", "led"))
    rails = {hi, lo}
    isolated = set()
    if spare:
        connected(set(spare) == rails, "unused comparator requires opposite rails")
        require(fet and led, "open collector requires a low-side MOS stage")
    if comp:
        _, pos, neg, plus, minus, out = comp
        connected((pos, neg) == (hi, lo), "comparator supply or return broken")
        connected(
            plus != minus and out not in {hi, lo, plus, minus}, "comparator pin short"
        )
        isolated.add(out)

    def take(a, b, *, parallel=False):
        refs = [ref for ref, ends in resistors.items() if set(ends) == {a, b}]
        connected(refs, f"missing resistor between {a} and {b}")
        require(parallel or len(refs) == 1, "parallel stage resistors unsupported")
        for ref in refs:
            del resistors[ref]
        return refs if parallel else refs[0]

    cc_loads = []
    if cc:
        for node in cc:
            connected(sum(net == node for _, pins in parts for net in pins.values()) == 2,
                      "USB CC branch must be independent")
            cc_loads.append(take(node, lo))
    gate_r = pull = series = pull_up = feedback = None
    if fet:
        require(comp and led, "expected comparator and LED for low-side stage")
        _, gate, source, drain = fet
        connected(
            source == lo and len({hi, lo, gate, drain}) == 4 and drain != out,
            "NMOS wiring",
        )
        if spare:
            connected(gate == out, "open collector must drive the gate directly")
            pull_up = take(hi, out, parallel=True)
            if any(out in pair for pair in resistors.values()):
                node, feedback = out, []
                while node not in (plus, minus):
                    choices = [r for r, pair in resistors.items() if node in pair]
                    require(len(choices) == 1 and node not in rails, "branched feedback path")
                    feedback.append(choices[0])
                    ends = resistors.pop(choices[0])
                    node = ends[1] if ends[0] == node else ends[0]
                    if node not in (plus, minus):
                        require(sum(net == node for _, pins in parts for net in pins.values()) == 2,
                                "loaded feedback path")
                connected(node != minus, comp[0] + ".polarity: feedback to inverting input")
                require(pot and pot[3] == minus and plus not in rails, "unsupported feedback reference")
        elif gate != out:
            gate_r = take(out, gate)
        if not spare and (gate_r or any(set(e) == {gate, lo} for e in resistors.values())):
            pull = take(gate, lo)
        isolated.update((gate, drain))
    if led:
        _, anode, cathode = led
        end = drain if fet else lo
        if anode == hi:
            connected(cathode not in isolated | rails, "LED return or limiter short")
            series = take(cathode, end)
            isolated.add(cathode)
        else:
            connected(cathode == end and anode not in isolated | rails,
                      "LED polarity, return or limiter")
            series = take(hi, anode)
            isolated.add(anode)
    degree = Counter(n for ends in resistors.values() for n in ends)
    bias = set(degree)
    connected(all(degree[n] >= 2 for n in bias - rails), "open DC branch")
    if pot:
        ref, a, b, wiper = pot
        connected({a, b} == rails and comp and wiper in (plus, minus), ref + " potentiometer wiring")
        require(wiper not in bias, "loaded wiper unsupported")
        bias.add(wiper)
    if comp:
        connected({plus, minus} <= bias | rails, "floating comparator input")
        bias.update((plus, minus))
    require(not isolated & bias, "coupled stages unsupported")
    require(
        all(set(ends) <= bias | rails for ends in caps.values()),
        "unsupported capacitor connection",
    )
    connected(hi in bias or led or comp, "open supply")
    connected(lo in bias or led or comp, "open return")
    return supply, hi, lo, resistors, caps, comp, fet, led, gate_r, pull, series, pull_up, feedback, pot, cc_loads


def solve(hi, lo, voltage, resistors, params, inputs):
    known = {hi: voltage, lo: 0.0}
    response = np.zeros((2, 2))
    nodes = sorted({n for pair in resistors.values() for n in pair} - known.keys())
    if not nodes:
        return known, response
    index = {n: i for i, n in enumerate(nodes)}
    A = np.zeros((len(nodes), len(nodes)))
    b = np.zeros(len(nodes))
    for ref, (a, c) in resistors.items():
        g = 1 / params[ref]["resistance"]
        for x, y in ((a, c), (c, a)):
            if x in known:
                continue
            i = index[x]
            A[i, i] += g
            if y in known:
                b[i] += g * known[y]
            else:
                A[i, index[y]] -= g
    require(np.linalg.cond(A) < 1e12, "floating or ill-conditioned DC network")
    known.update(zip(nodes, np.linalg.solve(A, b).tolist()))
    if inputs:
        # Unit currents into each input. Rails are stiff, the wiper is handled separately.
        ports = np.zeros((len(nodes), 2))
        for i, node in enumerate(inputs):
            if node in index:
                ports[index[node], i] = 1
        response = ports.T @ np.linalg.solve(A, ports)
    return known, response


def operating_point(network, p, case):
    (supply, hi, lo, resistors, caps, comp, fet, led, gate_r, pull, series,
     pull_up, feedback, pot, cc_loads) = network
    vs = p[supply]["voltage"]
    inputs = comp[3:5] if comp and (feedback or "input_bias_max" in p[comp[0]]) else None
    v, response = solve(hi, lo, vs, resistors, p, inputs)
    issues, power, margins = [], {}, {}
    row = dict(id=case["id"], nodes_V=v, power_W=power, margins=margins, issues=issues)

    def check(label, margin):
        margins[label] = margin
        if margin < 0:
            issues.append(label)

    def dissipate(ref, watts):
        power[ref] = watts
        check(ref + ".power_W", p[ref]["power_max"] - watts)

    def ohms(ref):
        return p[ref]["resistance"]

    total = 0.0
    if pot:
        ref, a, b, wiper = pot
        v[wiper] = v[b] + (v[a] - v[b]) * p[ref]["fraction"]
        if inputs:
            i = inputs.index(wiper)
            fraction = p[ref]["fraction"]
            response[i, i] = ohms(ref) * fraction * (1 - fraction)
        dissipate(ref, vs**2 / ohms(ref))
        total += vs / ohms(ref)
    feedback_current = 0.0
    if feedback:
        # A passive input divider has a Thevenin equivalent. Bound the two possible
        # output states by the rails, including the worst state before each transition.
        plus = comp[3]
        z = float(response[0, 0])
        resistance = math.fsum(ohms(r) for r in feedback)
        gain = z / (resistance + z)
        lower = v[plus] * (1 - gain)
        upper = lower + vs * gain
        feedback_current = vs / resistance
        for ref in feedback:
            dissipate(ref, feedback_current**2 * ohms(ref))
        row.update(feedback_low_V=lower, feedback_high_V=upper, feedback_ohm=resistance)
    for ref in cc_loads:
        # External CC source, screened at a full-rail drop, not a VBUS load.
        dissipate(ref, vs**2 / ohms(ref))
    for ref, (a, b) in resistors.items():
        drop = v[a] - v[b]
        dissipate(ref, vs**2 / ohms(ref) if feedback else drop**2 / ohms(ref))
        if hi in (a, b):
            total += abs(drop) / ohms(ref)
    for ref, (a, b) in caps.items():
        check(ref + ".voltage_V", p[ref]["voltage_max"] - (vs if feedback else abs(v[a] - v[b])))
    if comp:
        u, _, _, plus, minus, out = comp
        c = p[u]
        check(u + ".supply_min_V", vs - c["supply_min"])
        check(u + ".supply_max_V", c["supply_max"] - vs)
        error = c["offset_max"]
        ep = em = 0.0
        if "input_bias_max" in c:
            # Independent signed current bounds. Shared voltage shifts cancel in the difference.
            bias = c["input_bias_max"]
            ep, em = (np.abs(response).sum(axis=1) * bias).tolist()
            extra = float(np.abs(response[0] - response[1]).sum()) * bias
            error += extra
            row.update(bias_error_V=extra, input_error_V=error)
        expect = case["expect_high"]
        require(type(expect) is bool, "missing comparator target")
        if not feedback:
            lower = upper = v[plus]
        check(u + ".cm_min_V", min(lower-ep, v[minus]-em) - c["cm_min"])
        check(u + ".cm_max_V", c["cm_max"] - max(upper+ep, v[minus]+em))
        delta = (lower if expect else upper) - v[minus]
        row.update(delta_V=delta, expect_high=expect)
        margin = (delta if expect else -delta) - error
        margins[u + ".polarity_V"] = margin
        if margin <= 1e-12:
            issues.append(
                u + ".indeterminate"
                if abs(delta) <= error + 1e-12
                else u + ".polarity"
            )
        # Both output states are characterised even when this input is ambiguous.
        low = c["low"]
        if pull_up:
            equivalent = (ohms(pull_up[0]) if len(pull_up) == 1 else
                          1 / math.fsum(1 / ohms(ref) for ref in pull_up))
            high = max(0.0, vs - (c["leakage_max"] + feedback_current) * equivalent)
            if feedback:
                row["hysteresis_min_V"] = max(0.0, high-low) * gain
            for ref in pull_up:
                dissipate(ref, vs**2 / ohms(ref))
        else:
            high = vs - c["high_drop"]
            require(high > low, "inconsistent output swing")
        total += c["iq"]
        if fet:
            q, gate, _, _ = fet
            f = p[q]
            path = ohms(pull) + (ohms(gate_r) if gate_r else 0) if pull else None
            ratio = ohms(pull) / path if path else 1.0
            # Full rail bounds the sourcing (push-pull) or sinking (pull-up) load.
            ig = vs / path if path else 0.0
            if pull_up:
                ig = vs / equivalent + feedback_current
            row.update(gate_high_V=high * ratio, gate_low_V=low * ratio, output_A=ig)
            check(u + ".output_A", c["output_max"] - ig)
            check(q + ".drive_V", high * ratio - f["drive_min"])
            check(q + ".off_V", f["off_max"] - low * ratio)
            check(q + ".vgs_V", f["vgs_max"] - vs)
            check(q + ".vds_V", f["vds_max"] - vs)
            total += ig
            for ref in (gate_r, pull):
                if ref:
                    dissipate(ref, ig**2 * ohms(ref))
    if led:
        diode = led[0]
        d = p[diode]
        headroom = max(vs - d["vf"], 0.0)
        ron = p[fet[0]]["ron"] if fet else 0.0
        current = headroom / (ohms(series) + ron)
        limit = headroom / ohms(series)
        row.update(on_A=current, limit_A=limit)
        if current <= 0:
            issues.append(diode + ".no_headroom")
        check(diode + ".min_A", current - d["current_min"])
        check(diode + ".max_A", d["current_max"] - limit)
        dissipate(series, limit**2 * ohms(series))
        dissipate(diode, limit * d["vf"])
        if fet:
            check(q + ".max_A", f["current_max"] - limit)
            dissipate(q, limit**2 * ron)
        total += limit
    row["supply_A"] = total
    check(supply + ".max_A", p[supply]["current_max"] - total)
    if pull_up:
        command = None if lower-error-1e-12 <= v[minus] <= upper+error+1e-12 else delta > 0
        row["command_high"] = command
        # A weak high level cannot invalidate an otherwise established low state.
        ignored = {u + ".polarity"}
        if command is False:
            ignored.add(q + ".drive_V")
        row["led_on"] = None if set(issues) - ignored else command
    return row


def calculate(design, parts, dc):
    require(
        dc["schema"] == "pcp.dc.v1" and dc["design"] == fingerprint(design),
        "DC design binding mismatch",
    )
    sources, models, cases = dc["sources"], dc["models"], dc["cases"]
    validate_sources(sources)
    require(isinstance(cases, list) and cases, "missing DC cases")
    network = topology(parts, models)
    parameters(models, sources, {})
    rows = []
    ids = set()
    for case in cases:
        name = case["id"]
        require(
            isinstance(name, str)
            and name.strip()
            and name not in ids
            and case["source"] in sources,
            "invalid DC case or source",
        )
        ids.add(name)
        values = parameters(models, sources, case.get("overrides", {}))
        rows.append(operating_point(network, values, case))
    json.dumps(rows, allow_nan=False)
    assumptions = [
        "DC only; capacitors open, comparator inputs and potentiometer wiper unloaded.",
        "On-state load envelope for every case; fixed Vf, Ron range 0..ron only with adequate drive, off leakage ignored.",
        "Sampled inputs only; source applicability and continuous boundaries unverified.",
    ]
    kinds = {m["kind"] for m in models.values()}
    if "bias_error_V" in rows[0]:
        assumptions[0] = ("DC only; capacitors open. Input bias bounded independently for differential "
                          "and common-mode checks only. Node voltages, supply and power use unloaded inputs.")
    if "dual_open_collector" in kinds:
        assumptions.append("Open collector: leakage_max includes gate leakage. Pull-up load bounded at full rail.")
    if "hysteresis_min_V" in rows[0]:
        assumptions.append("Positive feedback: nodes_V is the unloaded divider. Input limits include both "
                           "prior output states. Static hysteresis only, not a dynamic stability test.")
    if "usb_c_sink" in kinds:
        assumptions.append("CC power assumes external source bounded by VBUS; no attach or negotiation model.")
    return dict(inputs=dc, rows=rows, assumptions=assumptions)
