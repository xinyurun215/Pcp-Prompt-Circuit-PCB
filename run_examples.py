"""Run the public CLI against independently reviewed offline examples."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from examples.fixture_io import annotation, command_arguments, input_for, read, write
from examples.proposals import invented_mcu, omitted_state, proposal, substituted_behavior

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True, help="new evidence directory")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    cases = [
        ("clear_hold", "hold", None, True, 0, True, "passed", []),
        ("clear_toggle", "toggle", None, True, 0, True, "passed", []),
        ("missing_delay", "missing", None, True, 1, True, "passed", []),
        ("inferred_startup", "inference", None, True, 1, True, "passed", []),
        ("declared_conflict", "conflict", None, True, 1, True, "passed", []),
        ("hidden_conflict", "conflict", lambda row: row["issues"].clear(), True, 1, True,
         "failed", ["missing_conflict"]),
        ("omitted_hold_state", "toggle", omitted_state, True, 1, True, "failed", ["missing_requirement"]),
        ("invented_mcu", "hold", invented_mcu, True, 1, True, "failed", ["unreviewed_requirement"]),
        ("substituted_behavior", "hold", substituted_behavior, True, 1, True, "failed", ["requirement_mismatch"]),
        ("omitted_question", "missing", lambda row: row["issues"].clear(), True, 1, True,
         "failed", ["missing_issue"]),
        ("without_review", "hold", None, False, 1, True, "unreviewed", []),
    ]
    rows = []
    for name, case, mutate, reviewed, exit_expected, structure_expected, semantic_expected, findings_expected in cases:
        folder = out / name
        folder.mkdir()
        order, goal, supplements = input_for(case)
        candidate_file, review_file, report_file = [folder / path for path in
                                                   ("proposal.json", "review.json", "requirements.json")]
        candidate = proposal(case)
        if mutate:
            mutate(candidate)
        write(candidate_file, candidate)
        if reviewed:
            write(review_file, annotation(case, order))
        cli = [sys.executable, "-B", "-m", "pcp_requirements",
               *command_arguments(case, goal, supplements, candidate_file,
                                  review_file if reviewed else None, report_file)]
        result = subprocess.run(cli, cwd=ROOT, capture_output=True, check=False,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8",
                                         PYTHONDONTWRITEBYTECODE="1"))
        (folder / "stdout.log").write_bytes(result.stdout)
        (folder / "stderr.log").write_bytes(result.stderr)
        write(folder / "command.json", {"argv": cli, "cwd": str(ROOT), "exit_code": result.returncode,
                                        "expected_exit_code": exit_expected})
        if result.returncode != exit_expected:
            raise RuntimeError(f"{name}: exit {result.returncode}, expected {exit_expected}; see raw logs")
        report = read(report_file)
        semantic = report["validation"]["semantic"]
        codes = [finding["code"] for finding in semantic["findings"]]
        if (report["validation"]["structure"]["passed"] != structure_expected
                or semantic["status"] != semantic_expected or codes != findings_expected
                or report["handoff"]["ready"] != (exit_expected == 0)):
            raise RuntimeError(f"{name}: unexpected validation result; see {report_file}")
        leaves = [n["key"] for n in report["nodes"] if n["kind"] == "requirement"]
        rows.append({"case": name, "exit_code": result.returncode, "structure": structure_expected,
                     "semantic": semantic["status"], "ready": report["handoff"]["ready"],
                     "findings": semantic["findings"], "leaves": leaves, "issues": report["issues"]})
        print(f"{name:24} exit={result.returncode}  structure={structure_expected}  "
              f"semantic={semantic['status']:<10} ready={report['handoff']['ready']}", flush=True)
    write(out / "summary.json", {"producer": "offline-fixture",
                                  "real_model_evaluated": False, "cases": rows})


if __name__ == "__main__":
    main()
