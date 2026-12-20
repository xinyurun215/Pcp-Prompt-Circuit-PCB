"""Compile sourced PCB length limits and compare host-provided measurements offline."""

import argparse
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint, nonempty
from .agent_runtime import store
from .pin_review import require


MM = {"mm": Decimal(1), "um": Decimal("0.001"), "mil": Decimal("0.0254")}


def length(value, unit):
    require(type(value) in (int, float) and unit in MM, "invalid length or unit")
    number = Decimal(str(value))
    require(number.is_finite() and number >= 0, "invalid length")
    return number * MM[unit]


def qualified_design(folder):
    summary = read_json(folder / "summary.json")
    review = read_json(folder / "review.json")
    raw = (folder / "design.json").read_bytes()
    digest = sha256(raw).hexdigest()
    require(summary["qualified"] is True and summary["controls_passed"] is True
            and summary["status"] == review["status"] == "DESIGN_PASS"
            and review["checks_passed"] is True and fingerprint(review) == summary["review_sha256"]
            and summary["plan_sha256"] == review["plan_sha256"]
            and summary["design_sha256"] == review["design_sha256"] == digest, "unqualified design")
    design = json.loads(raw)
    require(design["schema"] == "pcp.design.v1", "invalid design")
    return digest, {"part:" + part["ref"]: part["mpn"] for part in design["parts"]}


def source_issue(source, context, evidence):
    fields = ("kind", "origin", "section", "file", "sha256")
    if not isinstance(source, dict) or not all(nonempty(source.get(key)) for key in fields):
        return "missing_source"
    when = source.get("when")
    if not isinstance(when, dict) or not when:
        return "missing_condition"
    for key, expected in when.items():
        if key not in context or type(expected) is not type(context[key]) or expected != context[key]:
            return "condition_mismatch:" + key
    name = source["file"]
    path = evidence / name
    if Path(name).name != name or not path.is_file():
        return "missing_snapshot"
    if sha256(path.read_bytes()).hexdigest() != source["sha256"]:
        return "snapshot_mismatch"
    return None


def compile_rules(folder, spec, evidence):
    digest, parts = qualified_design(folder)
    require(spec["design_sha256"] == digest, "stale constraints")
    require(spec["rules"] and not any(k.startswith("part:") for k in spec["profile"]), "invalid profile")
    context = spec["profile"] | parts
    issues = {key: source_issue(s, context, evidence) for key, s in spec.get("sources", {}).items()}
    pending, conflicts, hard, goals = [], [], [], []
    bounds, ids = {}, set()
    hard_count = 0
    for rule in spec["rules"]:
        key, metric, op = rule["id"], rule["metric"], rule["op"]
        source = rule.get("source")
        require(nonempty(key) and key not in ids and nonempty(metric), "invalid rule identity")
        ids.add(key)
        require(op in ("min", "max", "eq", "minimize"), "invalid rule " + key)
        if op != "minimize":
            hard_count += 1
        issue = issues.get(source, "missing_source")
        if not issue and not nonempty(rule.get("unit")):
            issue = "missing_unit"
        if not issue and op != "minimize" and rule.get("value") is None:
            issue = "missing_limit"
        if issue:
            pending.append(dict(rule=key, source=source, reason=issue))
            continue
        require(rule["unit"] in MM, "invalid unit " + key)
        if op == "minimize":
            require("value" not in rule and metric not in goals, "invalid objective " + key)
            goals.append(metric)
            continue
        limit = length(rule["value"], rule["unit"])
        hard.append((key, metric, op, limit))
        interval = bounds.setdefault(metric, {})
        for side in (("min", "max") if op == "eq" else (op,)):
            tightest = max if side == "min" else min
            interval[side] = tightest(interval.get(side, (limit, key)), (limit, key))
    require(hard_count, "no hard constraints")
    for metric, interval in bounds.items():
        if len(interval) == 2 and interval["min"][0] > interval["max"][0]:
            conflicts.append(dict(metric=metric, lower=interval["min"][1], upper=interval["max"][1]))

    status = "CONFLICT" if conflicts else "HOLD" if pending else "READY"
    bounds_mm = {metric: {side: dict(value=str(value), rule=key) for side, (value, key) in limits.items()}
                 for metric, limits in bounds.items()}
    report = dict(status=status, release=False, constraints_sha256=fingerprint(spec), constraints=spec,
                  bounds_mm=bounds_mm, minimize=goals,
                  pending=pending, conflicts=conflicts, candidates={}, ranking=[])
    return report, hard, len(hard) == hard_count and not conflicts


def evaluate(folder, spec, evidence, trials=None):
    report, hard, hard_ready = compile_rules(folder, spec, evidence)
    if trials is None:
        return report
    require(trials["constraints_sha256"] == report["constraints_sha256"], "stale measurements")
    goals = report["minimize"]
    scores = []
    for name, row in trials["candidates"].items():
        values = {}
        for metric, pair in row.items():
            require(isinstance(pair, list) and len(pair) == 2, "invalid measurement " + metric)
            values[metric] = length(*pair)
        violations = []
        for key, metric, op, limit in hard:
            if metric in values:
                x = values[metric]
                if (op != "max" and x < limit) or (op != "min" and x > limit):
                    violations.append(key)
        missing = sorted(report["bounds_mm"].keys() - values.keys())
        unscored = sorted(set(goals) - values.keys())
        if violations:
            state = "REJECT"
        elif missing or not hard_ready:
            state = "HOLD"
        else:
            state = "FEASIBLE"
            if goals and not unscored and report["status"] == "READY":
                scores.append(([values[m] for m in goals], name))
        report["candidates"][name] = dict(status=state, measurements=row, violations=violations,
                                          missing=missing, unscored=unscored)
    report["ranking"] = [name for _, name in sorted(scores)]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("qualified", "rules", "evidence", "out", "trials"):
        parser.add_argument("--" + name, type=Path, required=name != "trials")
    args = parser.parse_args()
    report = evaluate(args.qualified, read_json(args.rules), args.evidence,
                      read_json(args.trials) if args.trials else None)
    store(args.out, report)
    states = {name: row["status"] for name, row in report["candidates"].items()}
    summary = {k: report[k] for k in ("status", "constraints_sha256", "pending", "conflicts", "ranking")}
    print(json.dumps(dict(summary, candidates=states)))
    return 0 if report["status"] == "READY" and (not args.trials or "FEASIBLE" in states.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
