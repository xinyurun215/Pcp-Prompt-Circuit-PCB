"""Re-audit an approved candidate and verify negative controls before handoff."""
import argparse
import json
import re
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import parse, store
from .calibration import divider_bound, photoresistor_sweep
from .design import DesignTask, compact, read_history
from .documents import sha
from .pin_review import require
from .redesign import controls
from .revision import audit, read_candidate


def review_input(folder, run):
    """Revalidate an intact DeepSeek tool submission previously rejected for missing evidence."""
    summary = read_json(run/"summary.json")
    if summary["status"] == "candidate_submitted":
        return read_candidate(folder, run)
    summary, events = read_history(folder, run, rejected_submission=True)
    last = run/f"{summary['reused']+summary['calls']:02d}"
    metrics = read_json(last/"metrics.json")
    request = read_json(last/"request.json")
    reply = read_json(last/"response.json")
    require(metrics["tool"] == "submit_design" and metrics["error"] == "incomplete_submission"
            and metrics["submission_issues"] and reply["usage"] == metrics["usage"]
            and metrics["submission_issues"] == summary["submission_issues"]
            and all(re.fullmatch(r"parts\.\d+\.sources", issue) for issue in metrics["submission_issues"])
            and metrics["request_sha256"] == fingerprint(request)
            and request["model"] == summary["model"] == metrics["model"]
            and all(e["tool"] in DesignTask.batch_tools for e in events), "invalid_submission_receipt")
    ctx = json.loads(request["messages"][1]["content"])
    task = DesignTask(folder, model=summary["model"])
    history = [compact(e) for e in events]
    for row in history[:-1]:
        row.pop("candidates", None)
    origin = read_json(run.parent/"parent.json")
    parent = read_json(run.parent/"review.json")
    require(ctx["history"] == history and ctx["origin"] == origin
            and origin["review_sha256"] == fingerprint(parent)
            and origin["parent_sha256"] == parent["design_sha256"]
            and origin["dc_sha256"] == parent["dc_sha256"]
            and fingerprint(ctx["parent"]) == parent["dc"]["inputs"]["design"]
            and origin["references_sha256"] == fingerprint(ctx["references"])
            and parent["plan_sha256"] == task.binding["plan_sha256"]
            and all(ctx[k] == value for k,value in task.contract.items()), "invalid_parent")
    name, args = parse(reply, {"submit_design"}, task.model)
    _, state = task.execute(name, args, events)
    raw = reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"].encode()
    require(state == "candidate_submitted" and args == json.loads(raw), "invalid_submission")
    return raw, dict(summary, receipt_sha256=sha((last/"response.json").read_bytes())), events


def check_band(requirements, dc, bound):
    bands = [n["statement"] for n in requirements["nodes"] if n.get("key") == "transition_band"]
    require(len(bands) == 1, "missing approved transition band")
    limits = [float(v) for v in re.findall(r"(\d+(?:\.\d+)?)\s*lx\b", bands[0], re.I)]
    require(limits == [bound["on_lx"], bound["off_lx"]], "approved band mismatch")
    supply, = [r for r,m in dc["models"].items() if m["kind"] in ("usb_c_sink","supply")]
    coverage = {}
    voltages = set()
    for case in dc["cases"]:
        params = dc["models"][supply]["params"] | case.get("overrides", {}).get(supply, {})
        voltages.add(params["voltage"][0])
        if case["illuminance_lx"] in limits:
            key = params["voltage"][0], case["illuminance_lx"]
            coverage.setdefault(key, set()).add(case["direction"])
    for v in voltages:
        require(all(coverage.get((v, lx)) == {"up", "down"} for lx in limits), "missing sweep direction")


def qualify(folder, run, dc, out, *, source_dir=None):
    """Host-selected electrical model plus a pin fault and a connectivity fault."""
    data, source, events = read_candidate(folder, run)
    design = json.loads(data)
    require(dc["design"] == fingerprint(design), "stale electrical model")

    def check(raw):
        params = dict(dc, design=fingerprint(json.loads(raw)))
        return audit(folder, raw, events, dc=params, source_dir=source_dir or run/"controller-evidence")

    report = check(data)
    out.mkdir(parents=True, exist_ok=False)
    store(out/"review.json", report)
    passed = False
    if report["checks_passed"]:
        faults = {}
        for kind in ("pin", "open"):
            bad = json.loads(data)
            pin = next(p for part in bad["parts"] for p in part["pins"] if not p["net"].startswith("NC_"))
            if kind == "pin":
                pin["number"] += "_INVALID"
            else:
                pin["net"] = "OPEN_" + fingerprint(design)
            result = check(json.dumps(bad,ensure_ascii=False).encode())
            faults[kind] = dict(status=result["status"], errors=result["errors"])
        restored = check(data) == report
        passed = restored and all(v["status"] == "REJECT" and v["errors"] for v in faults.values())
        store(out/"controls.json", dict(faults=faults, restored=restored))
    require(read_candidate(folder,run)[0] == data, "changed_candidate")
    libraries = {}
    for part in design["parts"]:
        event = events[part["library"]["evidence"]-1]["result"]
        libraries[part["ref"]] = event.get("library", event)
    store(out/"libraries.json", libraries)
    (out/"design.json").write_bytes(data)
    summary = dict(design_sha256=report["design_sha256"],plan_sha256=report["plan_sha256"],
                   review_sha256=fingerprint(report), libraries_sha256=fingerprint(libraries),
                   source_mode=source["mode"], model=source["model"], status=report["status"],
                   controls_passed=passed, qualified=passed and report["checks_passed"], release=False)
    store(out/"summary.json", summary)
    return summary


def qualify_sensor(folder, run, dc, out, tolerance, trim_tolerance):
    data, source, events = review_input(folder, run)
    report = audit(folder, data, events, dc=dc)
    design = json.loads(data)
    # This entry explicitly qualifies a dark-on sensor; normal design review
    # must not infer that application from requirement names.
    from .polarity import dark_on
    from .risk import assess_design
    try:
        polarity = report["polarity"] = dark_on(design["parts"])
    except (ValueError, KeyError, IndexError) as exc:
        report["polarity_unverified"] = str(exc)
    else:
        for case in polarity["cases"]:
            if case["led_on"] != case["expected_on"]:
                report["errors"].append(f"{polarity['comparator']} {case['light']} wrong polarity")
    report["pending"] = report["manual_pending"]
    assess_design(design, report)
    out.mkdir(parents=True, exist_ok=False)
    store(out/"review.json", report)
    result = dict(design_sha256=report["design_sha256"], plan_sha256=report["plan_sha256"],
                  review_sha256=fingerprint(report), source_mode=source["mode"], model=source["model"],
                  mode="offline_reassessment", receipt_sha256=source.get("receipt_sha256"),
                  status=report["status"], controls_passed=False, qualified=False, release=False)
    if report["checks_passed"]:
        sensors = [r for r, m in dc["models"].items() if m["kind"] == "resistor"
                   and "r10_ohm" in dc["sources"][m["params"]["resistance"][2]]]
        require(len(sensors) == 1, "expected one characterized photoresistor")
        sensor = sensors[0]
        bound = divider_bound(design, dc, sensor, tolerance, trim_tolerance)
        check_band(read_json(folder/"requirements.json"), dc, bound)
        endpoints = [case for case in dc["cases"]
                     if case["illuminance_lx"] in (bound["on_lx"], bound["off_lx"])]
        trial = photoresistor_sweep(design, dict(dc, cases=endpoints), sensor, tolerance)
        store(out/"corners.json", trial)
        result.update(resistor_tolerance=tolerance, trim_tolerance=trim_tolerance,
                      bound=bound, corner_cases=trial["cases"], samples_passed=trial["samples_passed"],
                      controls_passed=controls(folder, data, events, dc, report, out, None))
        result["qualified"] = (bound["sufficient"] and trial["samples_passed"] and result["controls_passed"])
    require(review_input(folder, run)[0] == data, "changed_candidate")
    with (out/"design.json").open("xb") as f:
        f.write(data)
    store(out/"summary.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("inputs", "run", "dc", "out"):
        parser.add_argument("--"+field, type=Path, required=True)
    parser.add_argument("--tolerance", type=float)
    parser.add_argument("--trim-tolerance", type=float)
    args = parser.parse_args()
    if (args.tolerance is None) != (args.trim_tolerance is None):
        parser.error("sensor calibration requires both tolerances")
    if args.tolerance is not None:
        result = qualify_sensor(args.inputs, args.run, read_json(args.dc), args.out, args.tolerance, args.trim_tolerance)
    else:
        result = qualify(args.inputs, args.run, read_json(args.dc), args.out,
                         source_dir=args.dc.parent / "controller-evidence")
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["qualified"] else 1)
