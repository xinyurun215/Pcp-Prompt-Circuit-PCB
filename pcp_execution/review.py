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


def read_evidence(path):
    previous = read_json(path)
    require(
        isinstance(previous, dict)
        and previous.get("schema") == "pcp.design-review.v1"
        and isinstance(previous.get("component_evidence"), dict),
        "invalid component evidence report",
    )
    return previous["component_evidence"]


def review(data, order, report, *, cache=None, evidence=None, dc=None, **inputs):
    verified = plan(order=order, **inputs)
    require(verified["executable"] and verified == report, "unapproved or changed plan")
    require(evidence is None or cache is not None, "component evidence requires cache")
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
        require(
            d.get("work_order_id", order["order_id"]) == order["order_id"],
            "work order mismatch",
        )
        parts = inspect(d, r, cache=cache, evidence=evidence)
        r["sources"] = {
            p["mpn"]: TABLE[p["mpn"]]
            for p, _ in parts
            if "lcsc_id" not in p and p["mpn"] in TABLE
        }
        if dc is not None:
            from .dc import calculate, input_gaps, WiringError

            r["dc_sha256"] = fingerprint(dc)
            try:
                r["dc"] = calculate(d, parts, dc)
            except WiringError as exc:
                r["errors"].append(str(exc))
            else:
                if gaps := input_gaps(dc):
                    r["dc_pending"] = gaps
                r["errors"].extend(
                    f"{row['id']} {issue}"
                    for row in r["dc"]["rows"]
                    for issue in row["issues"]
                )
        elif not r["errors"]:
            modules = {m["id"] for m in verified["modules"]}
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
    parser.add_argument(
        "--dc", type=Path, help="Host-supplied pcp.dc.v1 operating points"
    )
    parser.add_argument(
        "--cache",
        type=Path,
        help="Enable live library checks with cached vendor sources",
    )
    parser.add_argument(
        "--evidence", type=Path, help="Recheck component records from a previous review"
    )
    args = vars(parser.parse_args())
    out = args.pop("out")
    cache = args.pop("cache")
    previous = args.pop("evidence")
    try:
        data = args.pop("design").read_bytes()
        args["report"] = args.pop("plan")
        evidence = read_evidence(previous) if previous else None
        result = review(
            data,
            cache=cache,
            evidence=evidence,
            **{k: read_json(p) for k, p in args.items() if p is not None},
        )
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
