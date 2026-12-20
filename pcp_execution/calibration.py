"""Conditional tolerance sweep for an unloaded, rail-to-rail reference potentiometer."""

from copy import deepcopy
from itertools import product

from pcp_requirements.order import fingerprint
from .dc import operating_point, parameters, topology
from .pin_review import inspect, require


def divider_bound(design, dc, sensor, tolerance, trim_tolerance):
    """A sufficient static bound for a grounded photoresistor and high-side fixed resistor."""
    require(dc["design"] == fingerprint(design) and 0 <= tolerance < 1 and 0 <= trim_tolerance < 1,
            "invalid bound input")
    models, sources = dc["models"], dc["sources"]
    network = topology(inspect(design, dict(errors=[], pending=[], matched={})), models)
    supply, hi, lo, branches, _, comp = network[:6]
    feedback, pot = network[-3:-1]
    require(feedback and pot and len(branches) == 2 and sensor in branches, "unsupported sensor network")
    u, _, _, plus, minus, _ = comp
    top, = branches.keys() - {sensor}
    require(set(branches[sensor]) == {plus,lo} and set(branches[top]) == {hi,plus}
            and pot[3] == minus, "unsupported sensor orientation")
    source = sources[models[sensor]["params"]["resistance"][2]]
    rmin, rmax = source["r10_ohm"]
    gmin, gmax = source["gamma"]
    on = max(c["illuminance_lx"] for c in dc["cases"] if c["expect_high"])
    off = min(c["illuminance_lx"] for c in dc["cases"] if not c["expect_high"])
    require(10 <= on < off and 0 < rmin <= rmax and 0 < gmin <= gmax, "unsupported light range")
    fixed = {top, *feedback, pot[0]}
    require(not any("resistance" in case.get("overrides", {}).get(r, {})
                    for r in fixed for case in dc["cases"]), "variable divider components")
    values = [parameters(models, sources, c.get("overrides", {})) for c in dc["cases"]]
    vmin = min(p[supply]["voltage"] for p in values)
    r = values[0][top]["resistance"]
    rf = sum(values[0][ref]["resistance"] for ref in feedback)
    # For x = Rtop/Rphoto, y = Rtop/Rfeedback, Vlow/Vs = 1/(1+x+y).
    # The magnitude of its slope is gamma*x/(lux*(1+x+y)^2). Its sole
    # stationary point in x is a maximum, so endpoint minima suffice.
    xmin = r*(1-tolerance)/rmax * (on/10)**gmin
    xmax = r*(1+tolerance)/rmin * (off/10)**gmax
    ymax = r*(1+tolerance)/(rf*(1-tolerance))
    slope = gmin/off * min(x/(1+x+ymax)**2 for x in (xmin,xmax))
    feedback_span = ymax/(1+xmin+ymax)
    impedance = r*(1+tolerance) + values[0][pot[0]]["resistance"]*(1+trim_tolerance)/4
    error = max(p[u]["offset_max"] + p[u]["input_bias_max"]*impedance for p in values)
    margin = vmin * (slope*(off-on)-feedback_span)/2 - error
    return dict(on_lx=on, off_lx=off, min_slope_per_lx=slope, max_feedback_fraction=feedback_span,
                input_error_bound_V=error, margin_V=margin, sufficient=margin > 1e-12,
                scope="Per-board centered reference under a monotone power law and stated input limits. "
                      "No assertion of actual sensor response, trim accuracy or dynamic stability.")


def photoresistor_sweep(design, dc, sensor, tolerance):
    """One independent calibration per sensor/resistor corner, shared across all cases."""
    source = dc["sources"][dc["models"][sensor]["params"]["resistance"][2]]
    ranges = [source[key] for key in ("r10_ohm", "gamma")]
    require(all(len(pair) == 2 and 0 < pair[0] <= pair[1] for pair in ranges),
            "invalid photosensor interval")
    results = []
    for r10, gamma in product(*ranges):
        trial = deepcopy(dc)
        for case in trial["cases"]:
            lux = case["illuminance_lx"]
            require(type(lux) in (float, int) and lux > 0, "invalid illuminance")
            case["overrides"][sensor]["resistance"][0] = r10 * (10/lux)**gamma
        sweep = screen(design, trial, tolerance)
        results.append(dict(r10_ohm=r10, gamma=gamma, sweep=sweep, budget=stability_budget(sweep)))
    return dict(corners=results, cases=sum(r["sweep"]["cases"] for r in results),
                infeasible=sum(r["sweep"]["infeasible"] for r in results),
                samples_passed=all(r["sweep"]["trimmed_failed"] == 0 for r in results),
                scope="R10*(10/lux)^gamma sensitivity model, discrete endpoints only. No measured response.",
                release=False)


def stability_budget(result):
    """Necessary headroom for a hypothetical symmetric input-referred hysteresis window."""
    budget = dict(stability="unverified", release=False,
                  scope="Static samples only. No measured noise, hysteresis, drift, or optical feedback.")
    if result.get("trimmed_failed") != 0:
        return dict(budget, unsupported="no complete passing trim sweep")
    corners = result["corners"]
    lower = max(c["lower"] for c in corners)
    upper = min(c["upper"] for c in corners)
    worst = min(corners, key=lambda c: c["min_margin_V"])
    margin = worst["min_margin_V"]
    if "hysteresis_min_V" in worst:
        # Endpoint margins already include the opposite (pre-switch) output state.
        width = min(c["hysteresis_min_V"] for c in corners)
        return dict(budget, shared_interval=[lower, upper] if lower < upper else None,
                    limiting_ohms=worst["ohms"], min_margin_V=margin, hysteresis_min_V=width,
                    noise_peak_ceiling_V=min(margin, width/2),
                    condition="N < min(endpoint margin, minimum sampled hysteresis / 2)")
    # For peak disturbance N and half-width h, require N < h and N+h < M.
    return dict(budget, shared_interval=[lower, upper] if lower < upper else None,
                fraction_range=[min(c["fraction"] for c in corners), max(c["fraction"] for c in corners)],
                limiting_ohms=worst["ohms"], min_margin_V=margin, noise_peak_ceiling_V=margin/2,
                condition="N < H/2 < min_margin_V - N, N = peak input noise, H = full hysteresis width")


def screen(design, dc, tolerance):
    require(dc["design"] == fingerprint(design), "DC design binding mismatch")
    models, cases = dc["models"], dc["cases"]
    parts = inspect(design, dict(errors=[], pending=[], matched={}))
    network = topology(parts, models)
    supply, hi, lo, resistors, _, comp = network[:6]
    feedback, pot = network[-3:-1]
    require(pot and comp, "missing reference potentiometer")
    trim, a, _, wiper = pot
    u, _, _, plus, minus, _ = comp
    require({c["expect_high"] for c in cases} == {True, False}, "need both comparator states")
    require(not any("fraction" in c.get("overrides", {}).get(trim, {}) for c in cases),
            "case-specific wiper fraction")

    # Follow only the passive input network. Do not vary the swept stimulus or output loads.
    nodes = {minus if plus == wiper else plus} - {hi, lo}
    while True:
        adjacent = {n for ends in resistors.values() if nodes.intersection(ends) for n in ends}
        more = adjacent - nodes - {hi, lo}
        if not more:
            break
        nodes.update(more)
    refs = sorted(r for r, ends in resistors.items() if nodes.intersection(ends)
                  and models[r]["kind"] == "resistor"
                  and not any("resistance" in c.get("overrides", {}).get(r, {}) for c in cases))
    if feedback:
        require(not any("resistance" in c.get("overrides", {}).get(r, {}) for c in cases for r in feedback),
                "case-specific feedback resistance")
        refs.extend(feedback)
    require(refs, "no fixed input resistors")
    require(len(cases) * 2**len(refs) <= 65536, "too many tolerance samples")
    points = [parameters(models, dc["sources"], c.get("overrides", {})) for c in cases]
    original = points[0][trim]["fraction"]
    direction = (1 if a == hi else -1) * (1 if plus == wiper else -1)
    corners = []
    for signs in product((-1, 1), repeat=len(refs)):
        ohms = {ref: models[ref]["params"]["resistance"][0] * (1 + sign*tolerance)
                for ref, sign in zip(refs, signs)}
        lower, upper = 0.0, 1.0
        failed = []
        for case, p in zip(cases, points):
            for ref, value in ohms.items():
                p[ref]["resistance"] = value
            p[trim]["fraction"] = original
            row = operating_point(network, p, case)
            if row["issues"]:
                failed.append(case["id"])
            # Bound wiper source resistance over the full travel by R/4.
            voltage = p[supply]["voltage"]
            bias = p[u].get("input_bias_max", 0)
            resistance = p[trim]["resistance"]
            pad = bias * resistance * (0.5-original)**2
            error = row.get("input_error_V", p[u]["offset_max"]) + pad + 1e-12
            sign = 1 if case["expect_high"] else -1
            edge = original + (sign*error-row["delta_V"]) / (direction*voltage)
            if sign == direction:
                lower = max(lower, edge)
            else:
                upper = min(upper, edge)
            low = (p[u]["cm_min"] + bias*resistance/4) / voltage
            high = (p[u]["cm_max"] - bias*resistance/4) / voltage
            if a != hi:
                low, high = 1-high, 1-low
            lower, upper = max(lower, low), min(upper, high)
        corner = dict(ohms=ohms, fixed_failed=failed, lower=lower, upper=upper, fraction=None)
        corners.append(corner)
        if lower >= upper:
            continue
        # Recheck every operating point at ONE shared setting for this board.
        corner["fraction"] = (lower+upper)/2
        margins, faults, widths = [], [], []
        for case, p in zip(cases, points):
            p[trim]["fraction"] = corner["fraction"]
            row = operating_point(network, p, case)
            margins.append(row["margins"][u+".polarity_V"])
            if feedback:
                widths.append(row["hysteresis_min_V"])
            if row["issues"]:
                faults.append(dict(id=case["id"], issues=row["issues"]))
        corner.update(min_margin_V=min(margins), trimmed_failed=faults)
        if widths:
            corner["hysteresis_min_V"] = min(widths)
    infeasible = sum(c["fraction"] is None for c in corners)
    return dict(trim=trim, original_fraction=original, resistors=refs, cases=len(points)*len(corners),
                fixed_failed=sum(len(c["fixed_failed"]) for c in corners), infeasible=infeasible,
                trimmed_failed=None if infeasible else sum(len(c["trimmed_failed"]) for c in corners),
                corners=corners)
