"""Independent semantic comparison against separately authored review labels.

No source keywords or natural-language equivalence algorithm. A trusted reviewer
sets these labels before evaluation; a producer cannot enable readiness itself.
"""
from .order import is_key

LEAF_FIELDS = ("classification", "priority", "statement", "acceptance", "sources")
ISSUE_FIELDS = {
    "question": ("kind", "classification", "scope", "question", "affects", "sources"),
    "conflict": ("kind", "explanation", "affects"),
}


def contract(row, fields):
    # List order carries no semantics for these collections.
    return {field: sorted(row[field], key=lambda i: repr(sorted(i.items())) if isinstance(i, dict) else i)
            if field in ("acceptance", "sources", "affects") else row[field] for field in fields}


def check(order, candidate, annotation):
    if annotation is None:
        return {"status": "unreviewed", "findings": []}
    try:
        if (not isinstance(annotation, dict) or set(annotation) != {
                "schema", "order_id", "source_sha256", "expected_leaves", "expected_issues"
        } or annotation["schema"] != "pcp.review.v1"
                or annotation["order_id"] != order["order_id"]
                or annotation["source_sha256"] != order["source_sha256"]):
            raise ValueError("missing review metadata or wrong source version")
        if not all(isinstance(annotation[field], dict) for field in ("expected_leaves", "expected_issues")):
            raise ValueError("review mappings required")
        reviewed = {}
        for key, spec in annotation["expected_leaves"].items():
            if not is_key(key) or set(spec) != set(LEAF_FIELDS):
                raise ValueError("invalid review leaf")
            reviewed[key] = contract(spec, LEAF_FIELDS)
        reviewed_issues = {}
        for key, spec in annotation["expected_issues"].items():
            fields = ISSUE_FIELDS[spec["kind"]]
            if not is_key(key) or set(spec) != set(fields):
                raise ValueError("invalid review issue")
            reviewed_issues[key] = contract(spec, fields)
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        return {"status": "invalid_review", "findings": [{"code": "invalid_review", "detail": str(exc)}]}

    findings = []

    def compare(actual, expected, kind):
        for key in sorted(expected.keys() - actual.keys()):
            code = "missing_conflict" if kind == "issue" and expected[key]["kind"] == "conflict" else f"missing_{kind}"
            findings.append({"code": code, "key": key, "expected": expected[key]})
        for key in sorted(actual.keys() - expected.keys()):
            findings.append({"code": f"unreviewed_{kind}", "key": key, "actual": actual[key]})
        for key in sorted(actual.keys() & expected.keys()):
            different = sorted(field for field, expected_value in expected[key].items()
                               if actual[key].get(field) != expected_value)
            if different:
                findings.append({"code": f"{kind}_mismatch", "key": key, "fields": different})

    selected = {node["key"]: contract(node, LEAF_FIELDS)
                for node in candidate["nodes"] if node["kind"] == "requirement"}
    issues = {issue["key"]: contract(issue, ISSUE_FIELDS[issue["kind"]])
              for issue in candidate["issues"]}
    compare(selected, reviewed, "requirement")
    compare(issues, reviewed_issues, "issue")
    return {"status": "failed" if findings else "passed", "findings": findings}
