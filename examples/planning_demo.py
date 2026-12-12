"""Replay the published requirements gate and run positive and negative planning cases."""
import argparse
from copy import deepcopy
from pathlib import Path
from shlex import join
import subprocess
import sys

from examples.fixture_io import read, write
from examples.planning_scheme import scheme
from pcp_requirements.order import work_order


def invoke(folder, name, args):
    argv = [sys.executable, "-B", "-m", *map(str, args)]
    run = subprocess.run(argv, capture_output=True, check=False)
    (folder / f"{name}.stdout.log").write_bytes(run.stdout)
    (folder / f"{name}.stderr.log").write_bytes(run.stderr)
    write(folder / f"{name}.command.json", {"argv": argv, "exit_code": run.returncode})
    print(f"$ {join(argv)}", flush=True)
    sys.stdout.buffer.write(run.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(run.stderr)
    sys.stderr.buffer.flush()
    print(f"exit_code={run.returncode}", flush=True)
    return run.returncode


def requirement_report(fixture, out, with_review):
    order_id = read(fixture / "proposal.json")["order_id"]
    name = "requirements" if with_review else "requirements-unreviewed"
    path = out / f"{name}.json"
    args = ["pcp_requirements", "--order-id", order_id, "--goal-file", fixture / "goal.txt",
            "--proposal", fixture / "proposal.json", "--out", path]
    if with_review:
        args.extend(("--review", fixture / "review.json"))
    if invoke(out, name, args) != (0 if with_review else 1):
        raise ValueError(f"unexpected gate outcome: {name}")
    return path


def modules_by_id(candidate):
    return {module["id"]: module for module in candidate["modules"]}


def cases(candidate):
    yield "draft", candidate, None

    cycle = deepcopy(candidate)
    modules_by_id(cycle)["sensor-input"]["dependencies"].append(
        {"module": "fw-count", "status": "confirmed", "basis": "故障注入，模拟反向依赖。"})
    yield "cycle", cycle, "dependency_cycle"

    uncovered = deepcopy(candidate)
    modules_by_id(uncovered)["board-envelope"]["requirement_ids"].pop(0)
    yield "uncovered", uncovered, "uncovered_requirement"

    unknown = deepcopy(candidate)
    modules_by_id(unknown)["fw-count"]["dependencies"].append(
        {"module": "not-in-plan", "status": "confirmed", "basis": "故障注入，模块不存在。"})
    yield "unknown-module", unknown, "unknown_dependency_module"

    missing = deepcopy(candidate)
    modules_by_id(missing)["sensor-input"]["provides"].clear()
    yield "missing-interface", missing, "missing_required_interface"

    pending = deepcopy(candidate)
    modules_by_id(pending)["fw-count"]["dependencies"][0].update(
        status="unresolved", basis="待确认传感器连接状态能否独立提供。")
    yield "unresolved", pending, "unresolved_dependency"

    duplicate = deepcopy(candidate)
    duplicate["modules"].append(deepcopy(duplicate["modules"][0]))
    yield "duplicate-module", duplicate, "duplicate_module"

    yield "unreviewed", candidate, "requirements_not_ready"
    yield "stale-work-order", candidate, "requirements_work_order_mismatch"
    yield "stale-requirements", candidate, "candidate_version_mismatch"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.mkdir()
    good = requirement_report(args.fixture_dir, args.out, True)
    unreviewed = requirement_report(args.fixture_dir, args.out, False)
    released = read(good)
    order = released["work_order"]
    order_file = args.out / "work-order.json"
    write(order_file, order)
    stale_order = args.out / "revised-work-order.json"
    write(stale_order, work_order(order["order_id"], order["sources"]["goal"]["text"] + "\n另行复核。"))
    changed_report = deepcopy(released)
    next(node for node in changed_report["nodes"] if node["id"] == changed_report["root_id"])[
        "label"] += "（另一报告版本）"
    changed_report_file = args.out / "revised-requirements.json"
    write(changed_report_file, changed_report)

    candidate = scheme(order, released)
    summary = {}
    for name, proposal, expected in cases(candidate):
        scenario = args.out / name
        scenario.mkdir()
        candidate_file = scenario / "candidate.json"
        report_file = scenario / "plan.json"
        write(candidate_file, proposal)
        order_input = stale_order if name == "stale-work-order" else order_file
        report_input = {"unreviewed": unreviewed, "stale-requirements": changed_report_file}.get(name, good)
        code = invoke(scenario, "planning", [
            "pcp_planning", "--work-order", order_input, "--requirements", report_input,
            "--candidate", candidate_file, "--current-review", args.fixture_dir / "review.json",
            "--out", report_file,
        ])
        report = read(report_file)
        findings = {entry["code"] for entry in report["blockers"]}
        if expected is None:
            wanted = [
                ["board-envelope", "operator-panel", "power-input", "sensor-input", "service-port"],
                ["fw-snapshot"], ["fw-count"], ["fw-alert", "fw-debug", "fw-store"],
                ["fw-display"], ["system-check"],
            ]
            if (code != 1 or report["ready"] or report["executable"] or report["batches"]
                    or not report["sortable"] or report["draft_batches"] != wanted
                    or "approval_missing" not in findings):
                raise ValueError(f"unexpected positive result: {report}")
        elif (code != 1 or report["ready"] or report["batches"] or report["sortable"]
              or report["draft_batches"] or expected not in findings):
            raise ValueError(f"expected {expected}: {report}")
        summary[name] = {"exit_code": code, "ready": report["ready"],
                         "sortable": report["sortable"], "executable": report["executable"],
                         "batches": report["batches"], "draft_batches": report["draft_batches"],
                         "blockers": report["blockers"]}

    write(args.out / "summary.json", summary)
    print(f"{len(summary)} planning cases matched expected outcomes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
