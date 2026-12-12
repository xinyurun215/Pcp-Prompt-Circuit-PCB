"""CLI for checking one planning candidate against a released requirements report."""
import argparse
import json
from pathlib import Path
import sys

from .service import plan


def unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON field: {key}")
        obj[key] = value
    return obj


def reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields,
                      parse_constant=reject_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description="PCP scheme and dependency planning (offline)")
    parser.add_argument("--work-order", type=Path, required=True, help="Current work-order JSON")
    parser.add_argument("--requirements", type=Path, required=True, help="Trusted requirements report")
    parser.add_argument("--candidate", type=Path, required=True, help="Structured plan candidate")
    parser.add_argument("--current-review", type=Path, help="Trusted current independent pcp.review.v1")
    parser.add_argument("--approval", type=Path, help="Trusted current approval of this exact plan and review")
    parser.add_argument("--out", type=Path, required=True, help="New report file; cannot overwrite")
    args = parser.parse_args(argv)
    try:
        result = plan(read_json(args.work_order), read_json(args.requirements),
                      read_json(args.candidate),
                      current_review=read_json(args.current_review) if args.current_review else None,
                      approval=read_json(args.approval) if args.approval else None)
        with args.out.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        print(json.dumps({"order": result["work_order_id"], "ready": result["ready"],
                          "sortable": result["sortable"], "executable": result["executable"],
                          "batches": result["batches"], "draft_batches": result["draft_batches"],
                          "blockers": result["blockers"],
                          "report": str(args.out)}, ensure_ascii=False))
        return 0 if result["ready"] else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
