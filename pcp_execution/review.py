"""Read-only candidate review, separate from execution and approval."""

from pathlib import Path
import argparse
import hashlib
import json
import sys
from .pin_review import inspect, require
from .vendor import TABLE
from pcp_planning.__main__ import read_json, unique_fields, reject_constant
from pcp_planning.service import plan
from pcp_requirements.order import fingerprint


def review(data, order, report, **inputs):
    verified = plan(order=order, **inputs)
    require(verified["executable"] and verified == report, "unapproved or changed plan")
    r = dict(
        schema="pcp.design-review.v1",
        order_sha256=order["source_sha256"],
        plan_sha256=fingerprint(verified),
        design_sha256=hashlib.sha256(data).hexdigest(),
        release=False,
        matched={},
        pending=[],
        errors=[],
        clarification=None,
    )
    try:
        d = json.loads(
            data.decode("utf8"),
            object_pairs_hook=unique_fields,
            parse_constant=reject_constant,
        )
        parts = inspect(d, r)
        r["sources"] = {k: TABLE[k] for k in {p["mpn"] for p, _ in parts} if k in TABLE}
        modules = {m["id"] for m in verified["modules"]}
        if not r["errors"]:
            if modules == {"threshold_spec", "boundary_check"}:
                from .lamp import specification
                from .lamp_review import analyze

                analyze(d, parts, specification(verified), r)
            else:
                r["unsupported"] = "no electrical evaluator for this plan"
    except (
        ImportError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
        ZeroDivisionError,
        ArithmeticError,
    ) as e:
        r["unsupported"] = str(e)
    r["status"] = "REJECT" if r["errors"] else "HOLD"
    return r


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in (
        "order",
        "requirements",
        "candidate",
        "current-review",
        "approval",
        "plan",
        "design",
        "out",
    ):
        parser.add_argument("--" + field, type=Path, required=True)
    args = vars(parser.parse_args())
    out = args.pop("out")
    try:
        data = args.pop("design").read_bytes()
        args["report"] = args.pop("plan")
        result = review(data, **{k: read_json(p) for k, p in args.items()})
        with out.open("x", encoding="utf8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)
        print(
            result["status"],
            result["design_sha256"][:12],
            result.get("unsupported", ""),
        )
        return 1
    except (ValueError, OSError) as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
