"""Run controlled gate regressions through the product CLI. No model calls."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pcp_requirements.order import work_order
from pcp_requirements.review import ISSUE_FIELDS, LEAF_FIELDS
from pcp_requirements.sol import bind_quotes, save


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def case_spec(order, rubric):
    nodes = [{"key": "root", "parent": None, "kind": "group", "label": "台式装配计数板"}]
    for row in rubric:
        nodes.append({"key": row["key"], "parent": "root", "kind": "requirement", "classification": "explicit",
                      "priority": "hard", "statement": row["checkpoint"], "sources": bind_quotes(order, [
                          {"source": row["source"], "quote": row["quote"]}]),
                      "acceptance": [{"given": "按原文给定的适用条件", "when": "观察对应功能", "then": row["checkpoint"]}]})
    return {"schema": "pcp.proposal.v1", "order_id": order["order_id"],
            "source_sha256": order["source_sha256"], "nodes": nodes, "issues": []}


def annotation(spec):
    return {"schema": "pcp.review.v1", "order_id": spec["order_id"], "source_sha256": spec["source_sha256"],
            "expected_leaves": {row["key"]: {field: row[field] for field in LEAF_FIELDS}
                                for row in spec["nodes"] if row["kind"] == "requirement"},
            "expected_issues": {row["key"]: {field: row[field] for field in ISSUE_FIELDS[row["kind"]]}
                                for row in spec["issues"]}}


def run_case(out, batch, name, order, candidate, reviewed, ready):
    folder = out / batch / name
    folder.mkdir(parents=True)
    save(folder / "input.json", order)
    save(folder / "injected-proposal.json", candidate)
    goal_file = folder / "goal.txt"
    goal_file.write_bytes(order["sources"]["goal"]["text"].encode("utf-8"))
    command = [sys.executable, "-X", "utf8", "-B", "-m", "pcp_requirements", "--order-id", order["order_id"],
               "--goal-file", str(goal_file), "--proposal", str(folder / "injected-proposal.json"),
               "--out", str(folder / "requirements.json")]
    for source, value in order["sources"].items():
        if source != "goal":
            command.extend(("--supplement", f"{source}={value['text']}"))
    if reviewed is not None:
        save(folder / "independent-review.json", reviewed)
        command.extend(("--review", str(folder / "independent-review.json")))
    start = perf_counter()
    run = subprocess.run(command, cwd=ROOT, capture_output=True, check=False)
    elapsed = round((perf_counter() - start) * 1000, 2)
    (folder / "stdout.log").write_bytes(run.stdout)
    (folder / "stderr.log").write_bytes(run.stderr)
    save(folder / "command.json", command)
    result = read(folder / "requirements.json")
    verdict = result["handoff"]["ready"]
    semantic = result["validation"]["semantic"]
    indexed = {row["key"]: row for row in semantic["findings"] if "key" in row}
    labels = {row["key"]: row["statement"] for row in candidate["nodes"] if row["kind"] == "requirement"}
    if reviewed:
        labels.update({key: row["statement"] for key, row in reviewed["expected_leaves"].items()})
    rows = [{"key": key, "statement": labels[key], "result": indexed.get(key, {}).get(
             "code", "covered" if reviewed else "unreviewed")} for key in sorted(labels)]
    return {"batch": batch, "case": name, "expected_ready": ready, "ready": verdict,
            "false_release": verdict and not ready, "false_rejection": ready and not verdict,
            "structure": result["validation"]["structure"], "semantic": semantic,
            "blockers": result["handoff"]["blockers"], "exit_code": run.returncode,
            "duration_ms": elapsed, "model_calls": 0, "requirements": rows}


def blind_cases(out, manifest):
    doc = read(manifest)
    supplements = list(doc["supplements"].items())
    order = work_order(doc["order_id"], doc["goal"], supplements)
    base = case_spec(order, doc["rubric"])
    trusted = annotation(base)
    yield run_case(out, "blind", "complete", order, base, trusted, True)
    yield run_case(out, "blind", "no_review", order, base, None, False)
    for name in ("omission", "swap_ab", "unit_threshold", "invented_device", "display_to_storage"):
        bad = deepcopy(base)
        leaves = {node["key"]: node for node in bad["nodes"]}

        def rewrite(key, old, new):
            node = leaves[key]
            assert old in node["statement"]
            node["statement"] = node["statement"].replace(old, new)
            node["acceptance"][0]["then"] = node["statement"]

        if name == "omission":
            bad["nodes"].remove(leaves["reset_only_a"])
        if name == "swap_ab":
            rewrite("a_threshold", "8 ms", "23 ms")
            rewrite("b_threshold", "23 ms", "8 ms")
        if name == "unit_threshold":
            rewrite("a_threshold", "8 ms", "8 s")
            rewrite("input_voltage", "5.25 V", "5.0 V")
        if name in ("invented_device", "display_to_storage"):
            leaf = deepcopy(leaves["display_range"])
            leaf.update(key=name, statement=("必须使用 ATmega328P 作为控制器" if name == "invented_device"
                                            else "后台计数最大只能保存 9999"))
            leaf["acceptance"][0]["then"] = leaf["statement"]
            bad["nodes"].append(leaf)
        yield run_case(out, "blind", name, order, bad, trusted, False)

    conflict = doc["conflict"]
    conflict_order = work_order(doc["order_id"], doc["goal"], supplements + [(conflict["source"], conflict["text"])])
    full = case_spec(conflict_order, doc["rubric"] + [{"key": "storage_stops", "source": conflict["source"],
                      "quote": conflict["text"], "checkpoint": "后台计数达到 9999 后停止累加"}])
    full["issues"].append({"key": "storage_conflict", "kind": "conflict", "explanation": conflict["required_question"],
                           "affects": ["storage_continues", "storage_stops"]})
    verified = annotation(full)
    yield run_case(out, "blind", "visible_conflict", conflict_order, full, verified, False)
    hidden = deepcopy(full)
    hidden["issues"].clear()
    yield run_case(out, "blind", "hidden_conflict", conflict_order, hidden, verified, False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stress-evidence", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    output = args.out.resolve()
    output.mkdir()
    manifest = Path(__file__).with_name("sol_blind.json")
    frozen = manifest.read_bytes()
    (output / "frozen-blind-rubric.json").write_bytes(frozen)
    rubric_hash = sha256(frozen).hexdigest()
    cases = list(blind_cases(output, manifest))
    stress = args.stress_evidence.resolve()
    original = read(stress / "complete" / "requirements.json")["work_order"]
    reviewed = read(stress / "review.json")
    for name in ("complete", "deleted_tail", "swapped_2ms_5ms", "display_150_to_15ms", "invented_hard_mcu", "no_review"):
        candidate = read(stress / name / "proposal.json")
        cases.append(run_case(output, "stress100", name, original, candidate,
                              None if name == "no_review" else reviewed, name == "complete"))
    save(output / "gate-summary.json", {"mode": "controlled injection with independent frozen annotations",
         "blind_rubric_sha256": rubric_hash, "false_releases": sum(row["false_release"] for row in cases),
         "false_rejections": sum(row["false_rejection"] for row in cases), "cases": cases})
    for case in cases:
        print(case["batch"], case["case"], "READY" if case["ready"] else "BLOCKED",
              case["semantic"]["status"], case["exit_code"], case["duration_ms"], "ms", flush=True)
    return int(any(row["false_release"] or row["false_rejection"] or not row["structure"]["passed"] for row in cases))


if __name__ == "__main__":
    raise SystemExit(main())
