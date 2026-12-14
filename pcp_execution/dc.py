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
    "resistor": "a b",
    "rheostat": "a b wiper",
    "capacitor": "a b",
    "comparator": "V+ V- IN+ IN- OUT",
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


def validate_sources(sources):
    require(isinstance(sources, dict) and sources, "missing DC sources")
    for key, src in sources.items():
        require(
            key.strip()
            and isinstance(src.get("condition"), str)
            and src["condition"].strip(),
            "missing source condition",
        )
        if src["kind"] == "datasheet":
            require(
                src["url"].startswith("https://")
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


class WiringError(ValueError):
    """A contradiction in a supported circuit, distinct from missing evidence."""


def connected(ok, reason):
    if not ok:
        raise WiringError(reason)


def topology(parts, models):
    require({p["ref"] for p, _ in parts} == models.keys(), "DC component set mismatch")
    active, resistors, caps = {}, {}, {}
    unused, used = [], set()
    for p, pins in sorted(parts, key=lambda item: item[0]["ref"]):
        ref = p["ref"]
        m = models[ref]
        kind, roles = m["kind"], m["pins"]
        require(
            kind in ROLES and roles.keys() == set(ROLES[kind].split()),
            ref + " unsupported roles",
        )
        numbers = list(roles.values()) + m.get("nc", [])
        require(
            len(numbers) == len(set(numbers)) and set(numbers) == pins.keys(),
            ref + " physical pin mismatch",
        )
        if kind in ("nmos", "comparator"):
            names = {a["number"]: a["name"] for a in p["pins"]}
            require(
                all(norm(names[n]) == norm(k) for k, n in roles.items()),
                ref + " pin role conflict",
            )
        unused.extend(pins[n] for n in m.get("nc", []))
        nets = [pins[roles[k]] for k in ROLES[kind].split()]
        used.update(nets)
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
    if comp:
        _, pos, neg, plus, minus, out = comp
        connected((pos, neg) == (hi, lo), "comparator supply or return broken")
        connected(
            plus != minus and out not in {hi, lo, plus, minus}, "comparator pin short"
        )
        isolated.add(out)

    def take(a, b):
        refs = [ref for ref, ends in resistors.items() if set(ends) == {a, b}]
        connected(refs, f"missing resistor between {a} and {b}")
        require(len(refs) == 1, "parallel stage resistors unsupported")
        del resistors[refs[0]]
        return refs[0]

    gate_r = pull = series = None
    if fet:
        require(comp and led, "expected comparator and LED for low-side stage")
        _, gate, source, drain = fet
        connected(
            source == lo and len({hi, lo, gate, drain}) == 4 and drain != out,
            "NMOS wiring",
        )
        if gate != out:
            gate_r = take(out, gate)
        if gate_r or any(set(e) == {gate, lo} for e in resistors.values()):
            pull = take(gate, lo)
        isolated.update((gate, drain))
    if led:
        _, anode, cathode = led
        connected(
            cathode == (drain if fet else lo) and anode not in isolated | rails,
            "LED polarity, return or limiter",
        )
        series = take(hi, anode)
        isolated.add(anode)
    degree = Counter(n for ends in resistors.values() for n in ends)
    bias = set(degree)
    connected(all(degree[n] >= 2 for n in bias - rails), "open DC branch")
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
    return supply, hi, lo, resistors, caps, comp, fet, led, gate_r, pull, series


def solve(hi, lo, voltage, resistors, params):
    known = {hi: voltage, lo: 0.0}
    nodes = sorted({n for pair in resistors.values() for n in pair} - known.keys())
    if not nodes:
        return known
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
    return known


def operating_point(network, p, case):
    supply, hi, lo, resistors, caps, comp, fet, led, gate_r, pull, series = network
    vs = p[supply]["voltage"]
    v = solve(hi, lo, vs, resistors, p)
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
    for ref, (a, b) in resistors.items():
        drop = v[a] - v[b]
        dissipate(ref, drop**2 / ohms(ref))
        if hi in (a, b):
            total += abs(drop) / ohms(ref)
    for ref, (a, b) in caps.items():
        check(ref + ".voltage_V", p[ref]["voltage_max"] - abs(v[a] - v[b]))
    if comp:
        u, _, _, plus, minus, out = comp
        c = p[u]
        check(u + ".supply_min_V", vs - c["supply_min"])
        check(u + ".supply_max_V", c["supply_max"] - vs)
        check(u + ".cm_min_V", min(v[plus], v[minus]) - c["cm_min"])
        check(u + ".cm_max_V", c["cm_max"] - max(v[plus], v[minus]))
        delta = v[plus] - v[minus]
        expect = case["expect_high"]
        require(type(expect) is bool, "missing comparator target")
        row.update(delta_V=delta, expect_high=expect)
        margin = (delta if expect else -delta) - c["offset_max"]
        margins[u + ".polarity_V"] = margin
        if margin <= 1e-12:
            issues.append(
                u + ".indeterminate"
                if abs(delta) <= c["offset_max"] + 1e-12
                else u + ".polarity"
            )
        # Both output states are characterised even when this input is ambiguous.
        high, low = vs - c["high_drop"], c["low"]
        require(high > low, "inconsistent output swing")
        total += c["iq"]
        if fet:
            q, gate, _, _ = fet
            f = p[q]
            path = ohms(pull) + (ohms(gate_r) if gate_r else 0) if pull else None
            ratio = ohms(pull) / path if path else 1.0
            # high_drop bounds the minimum gate voltage. Full rail bounds the load.
            ig = vs / path if path else 0.0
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
    return dict(
        inputs=dc,
        rows=rows,
        assumptions=[
            "DC only; capacitors open, comparator inputs and gate unloaded, push-pull drive.",
            "On-state load envelope for every case; fixed Vf, Ron range 0..ron only with adequate drive, off leakage ignored.",
            "Sampled inputs only; source applicability and continuous boundaries unverified.",
        ],
    )
