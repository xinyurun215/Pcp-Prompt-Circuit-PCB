"""CLI for one work order; natural-language input and an injected offline producer."""
import argparse
import json
from pathlib import Path
import sys
from .order import work_order
from .producer import OfflineFixture
from .service import assess


def json_read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="PCP requirements tree (offline fixture producer)")
    parser.add_argument("--order-id", required=True)
    goal = parser.add_mutually_exclusive_group(required=True)
    goal.add_argument("--goal", help="Natural-language user objective")
    goal.add_argument("--goal-file", type=Path, metavar="UTF8_FILE")
    parser.add_argument("--supplement", action="append", default=[], metavar="ID=TEXT")
    parser.add_argument("--proposal", type=Path, required=True, help="Offline producer fixture")
    parser.add_argument("--review", type=Path, help="Separate trusted semantic annotation for the exact input")
    parser.add_argument("--out", type=Path, required=True, help="New report file; cannot overwrite")
    args = parser.parse_args(argv)
    try:
        text = args.goal if args.goal is not None else args.goal_file.read_bytes().decode("utf-8")
        supplements = []
        for item in args.supplement:
            identity, separator, value = item.partition("=")
            if not separator:
                raise ValueError("supplement must use ID=TEXT")
            supplements.append((identity, value))
        order = work_order(args.order_id, text, supplements)
        annotation = json_read(args.review) if args.review else None
        result = assess(order, OfflineFixture(args.proposal), annotation)
        with args.out.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        print(json.dumps({"order": args.order_id, "ready": result["handoff"]["ready"],
                          "structure": result["validation"]["structure"]["passed"],
                          "semantic": result["validation"]["semantic"]["status"],
                          "blockers": result["handoff"]["blockers"], "report": str(args.out)},
                         ensure_ascii=False))
        if (not result["validation"]["structure"]["passed"]
                or result["validation"]["semantic"]["status"] == "invalid_review"):
            return 2
        return 0 if result["handoff"]["ready"] else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
