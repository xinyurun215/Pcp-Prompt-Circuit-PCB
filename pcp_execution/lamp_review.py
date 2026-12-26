import re
import numpy as np
from .pin_review import require, ohms, one


def evaluate(design, parts, plan, report):
    """Explicit evaluator for the historical illuminance fixture."""
    from .lamp import specification

    analyze(design, parts, specification(plan), report)
    runs = report.get("runs", [])
    return dict(trip_lx=[x["trip_lx"] for x in runs],
                failed_lx=sorted({a["lx"] for x in runs for a in x["rows"] if not a["passed"]}))


def network(parts):
    def select(m):
        return one([a for p, a in parts if p["mpn"] == m])

    usb = select("105017-0001")
    hi, lo = usb["1"], usb["5"]
    u = select("TLV333IDBVR")
    q = select("2N7002")
    led = select("WP7113SWC")
    require(hi != lo and (u["5"], u["2"], q["2"]) == (hi, lo, lo), "power path broken")
    require(len(set(u.values())) == 5 and len(set(q.values())) == 3, "active pin short")
    require(led["2"] == q["3"] and led["1"] != led["2"], "LED polarity or return")
    resistors = []
    trims = []
    ldrs = []
    for p, a in parts:
        m = p["mpn"]
        if m.startswith("RC") and p["manufacturer"] == "Yageo":
            require(set(a) == {"1", "2"} and a["1"] != a["2"], "invalid resistor")
            resistors.append((a["1"], a["2"], ohms(p)))
        elif m == "3296W-1-203LF":
            require(a["2"] == a["3"] and a["1"] != a["2"], "trimmer wiper unsupported")
            trims.append((a["1"], a["2"], ohms(p)))
        elif m == "GL5528":
            ldrs.append((a["1"], a["2"]))
        elif m.startswith("GRM") and p["manufacturer"] == "Murata":
            continue
        elif m not in ("105017-0001", "TLV333IDBVR", "2N7002", "WP7113SWC"):
            raise ValueError("unsupported DC component " + m)

    def take(a, b):
        item = one([e for e in resistors if set(e[:2]) == {a, b}])
        resistors.remove(item)
        return item[2]

    series = take(led["1"], hi)
    gate = take(u["1"], q["1"])
    pull = take(q["1"], lo)
    ta, tb, limit = one(trims)
    la, lb = one(ldrs)
    nodes = sorted(
        ({x for e in resistors for x in e[:2]} | {ta, tb, la, lb}) - {hi, lo}
    )
    require({u["3"], u["4"]} <= set(nodes), "floating input")
    require(
        not set(nodes) & {q["1"], q["3"], led["1"], u["1"]},
        "feedback or coupled stage unsupported",
    )
    require(2 <= len(nodes) <= 64 and la != lb, "unsupported graph")
    ix = {n: i for i, n in enumerate(nodes)}

    def delta(supply, trim, ldr):
        known = {hi: supply, lo: 0.0}
        A = np.zeros((len(ix), len(ix)))
        b = np.zeros(len(ix))
        for x, y, res in resistors + [(ta, tb, trim), (la, lb, ldr)]:
            for i, j in [(x, y), (y, x)]:
                if i in known:
                    continue
                A[ix[i], ix[i]] += 1 / res
                if j in known:
                    b[ix[i]] += known[j] / res
                else:
                    A[ix[i], ix[j]] -= 1 / res
        v = np.linalg.solve(A, b)
        require(np.isfinite(v).all(), "unstable network")
        return float(v[ix[u["3"]]] - v[ix[u["4"]]])

    return (
        delta,
        limit,
        dict(
            series_ohm=series, ideal_gate_ratio=pull / (pull + gate), nodes=len(nodes)
        ),
    )


def root(fn, a, b):
    fa, fb = fn(a), fn(b)
    require(fa * fb <= 0 and fa != fb, "no unique bracket")
    for _ in range(55):
        mid = (a + b) / 2
        if fn(mid) * fa > 0:
            a = mid
        else:
            b = mid
    return (a + b) / 2


def analyze(d, parts, spec, r):
    require(
        spec["states"] == {"低于": "亮", "等于": "灭", "高于": "灭"},
        "unsupported boundary",
    )
    threshold = spec["threshold_lx"]
    delta, limit, r["network"] = network(parts)
    require(threshold > 1, "threshold out of range")
    formulas = " ".join(c["formula"] for c in d["calculations"])
    margin = (
        float(
            one(
                sorted(
                    set(
                        re.findall(
                            r"V_SENS\s*=\s*VREF\s*-\s*(\d+(?:\.\d+)?)\s*mV", formulas
                        )
                    )
                )
            )
        )
        / 1000
    )
    ldr = one([p for p in d["parts"] if p["mpn"] == "GL5528"])
    gamma = float(
        one(re.findall(r"gamma\s*(?:approx|=|≈)\s*(\d+(?:\.\d+)?)", ldr["value"]))
    )
    require(0 < gamma < 5 and 0 < margin < 1, "invalid calibration")
    require(
        f"{threshold:g}.0 lx" in formulas or f"{threshold:g} lx" in formulas,
        "calibration lux not found",
    )
    require(
        "4.75" in formulas and "5.25" in formulas and "5.00V" in formulas,
        "supply assumptions missing",
    )
    for lx in (threshold - 1, threshold, threshold + 1):
        if [s["led"] for s in d["states"] if s["lx"] == lx] != [
            "on" if lx < threshold else "off"
        ]:
            r["errors"].append(f"{lx:g} lx declared state mismatch")
    r["assumptions"] = dict(
        gamma=gamma,
        margin_V=margin,
        calibration_V=5,
        ideal_comparator=True,
        nominal=True,
    )
    runs = []
    for resistance in (5000, 10000):

        def diff(lx, trim, supply=5):
            return delta(supply, trim, resistance * (threshold / lx) ** gamma)

        if diff(threshold - 1, limit / 2) < diff(threshold + 1, limit / 2):
            r["errors"].append("inverted light to LED polarity")
            return
        trim = root(lambda t: diff(threshold, t) + margin, 0.01, limit)
        trip = root(lambda lx: diff(lx, trim), threshold / 2, threshold * 2)
        rows = []
        for usb in (4.75, 5, 5.25):
            for lx in (
                threshold - 1,
                threshold - 0.1,
                threshold - 0.01,
                threshold,
                threshold + 1,
            ):
                v = diff(lx, trim, usb)
                rows.append(
                    dict(
                        usb=usb,
                        lx=lx,
                        delta_mV=v * 1000,
                        expected_on=lx < threshold,
                        predicted_on=v > 0,
                        passed=abs(v) > 1e-10 and (v > 0) == (lx < threshold),
                    )
                )
        runs.append(
            dict(
                ldr_at_threshold_ohm=resistance, trim_ohm=trim, trip_lx=trip, rows=rows
            )
        )
    r["runs"] = runs
    if any(not row["passed"] for run in runs for row in run["rows"]) or any(
        abs(x["trip_lx"] - threshold) > 1e-8 for x in runs
    ):
        r["errors"].append("strict threshold violated")
        r["clarification"] = dict(
            status="pending",
            order_sha256=r["order_sha256"],
            design_sha256=r["design_sha256"],
            question=f"原工单要求低于 {threshold:g} lx 亮、等于时灭。候选标称动作点约 {runs[0]['trip_lx']:.4f} lx。是否保留原要求继续退回，或明确允许的动作区间与边界状态？",
            default_change=None,
            requires_new_approval=True,
        )
