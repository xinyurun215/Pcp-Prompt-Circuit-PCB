"""Run the offline controller with a local fake executor only."""
import argparse
import json
from pathlib import Path
import sys

from pcp_planning.__main__ import read_json
from .service import execute


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("work-order", "requirements", "candidate", "plan", "checkpoint", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--current-review", type=Path)
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--resume", action="store_true", help="Require a matching checkpoint")
    faults = parser.add_mutually_exclusive_group()
    faults.add_argument("--fail", metavar="ID", help="Fake a negative result")
    faults.add_argument("--interrupt", metavar="ID", help="Interrupt before returning a result")
    args = parser.parse_args(argv)
    calls = []

    def fake(key):
        calls.append(key)
        print(f"fake call {key}", flush=True)
        if key == args.interrupt:
            raise KeyboardInterrupt
        return key != args.fail

    try:
        if args.checkpoint.resolve() == args.out.resolve():
            raise ValueError("checkpoint and report must be separate files")
        inputs = dict(order=read_json(args.work_order), requirements=read_json(args.requirements),
                      candidate=read_json(args.candidate), report=read_json(args.plan),
                      current_review=read_json(args.current_review) if args.current_review else None,
                      approval=read_json(args.approval) if args.approval else None)
        with args.out.open("x", encoding="utf-8") as stream:
            try:
                result = execute(**inputs, executor=fake, checkpoint=args.checkpoint,
                                 resume=args.resume)
                code = 0 if result["status"] == "completed" else 1
            except KeyboardInterrupt:
                result = {"schema": "pcp.execution.v1", "status": "interrupted",
                          "calls": calls, "blockers": [{"code": "interrupted"}]}
                code = 130
            json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        print(json.dumps({"status": result["status"], "calls": calls,
                          "blockers": [b["code"] for b in result["blockers"]]}))
        return code
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "calls": calls}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
