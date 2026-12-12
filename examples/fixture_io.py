"""Materialize offline reviewed cases into the JSON exchanged by the CLI.

This file is fixture tooling only. The CLI/service never import examples.
"""
import json
from pathlib import Path
from pcp_requirements.order import work_order

HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write("\n")


def input_for(case):
    raw = read(HERE / "cases.json")[case]
    supplements = list(raw["supplements"].items())
    return work_order(case, raw["goal"], supplements), raw["goal"], supplements


def citations(order, spec):
    result = []
    for source, quote in spec:
        start = order["sources"][source]["text"].index(quote)
        result.append({"source": source, "start": start, "end": start + len(quote), "quote": quote})
    return result


def leaf_contract(order, spec):
    classification, priority, statement, sources, checks = spec
    return {"classification": classification, "priority": priority, "statement": statement,
            "sources": citations(order, sources),
            "acceptance": [dict(zip(("given", "when", "then"), check)) for check in checks]}


def issue_contract(order, spec):
    if spec[0] == "conflict":
        kind, explanation, affects = spec
        return {"kind": kind, "explanation": explanation, "affects": affects}
    kind, classification, scope, question, affects, sources = spec
    return {"kind": kind, "classification": classification, "scope": scope, "question": question,
            "affects": affects, "sources": citations(order, sources)}


def annotation(case, order):
    # Hand-authored review labels are read independently of the producer fixture.
    spec = read(HERE / "review_labels.json")[case]
    return {"schema": "pcp.review.v1", "order_id": case, "source_sha256": order["source_sha256"],
            "expected_leaves": {key: leaf_contract(order, value) for key, value in spec["leaves"].items()},
            "expected_issues": {key: issue_contract(order, value) for key, value in spec["issues"].items()}}


def command_arguments(case, goal, supplements, proposal, review, report):
    argv = ["--order-id", case, "--goal", goal]
    for key, text in supplements:
        argv += ["--supplement", key + "=" + text]
    argv += ["--proposal", str(proposal), "--out", str(report)]
    if review is not None:
        argv += ["--review", str(review)]
    return argv


def hold_inputs():
    """Shared requirements-only inputs for offline tests."""
    from .proposals import proposal
    from pcp_requirements.service import assess

    class Hold:
        def propose(self, order):
            return proposal("hold")

    order, _, _ = input_for("hold")
    review = annotation("hold", order)
    return {"order": order, "current_review": review,
            "requirements": assess(order, Hold(), review)}
