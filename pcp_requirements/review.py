"""Independent semantic comparison against separately authored review labels.

No source keywords or natural-language equivalence algorithm. A trusted reviewer
sets these labels before evaluation; a producer cannot enable readiness itself.
"""
from .order import fingerprint, is_key, nonempty

LEAF_FIELDS = ("classification", "priority", "statement", "acceptance", "sources")
ISSUE_FIELDS = {
    "question": ("kind", "classification", "scope", "question", "affects", "sources"),
    "conflict": ("kind", "explanation", "affects"),
}


def contract(row, fields):
    # List order carries no semantics for these collections.
    return {field: sorted(row[field], key=lambda i: repr(sorted(i.items())) if isinstance(i, dict) else i)
            if field in ("acceptance", "sources", "affects") else row[field] for field in fields}


def align(actual, expected, variants, findings):
    """Group by full source evidence. Keys only identify rows within each side."""
    groups = {}
    for side, rows in enumerate((actual, expected)):
        for key, row in sorted(rows.items()):
            anchor = fingerprint(row["sources"])
            groups.setdefault(anchor, ([], []))[side].append(key)

    mapping = {}
    for candidates, labels in groups.values():
        # Shared quotes can support distinct behaviors. Require mutual uniqueness.
        matches = {a: [b for b in labels if actual[a] in variants[b]] for a in candidates}
        for a, options in matches.items():
            if len(options) == 1 and sum(options[0] in v for v in matches.values()) == 1:
                mapping[a] = options[0]
        left = [a for a in candidates if a not in mapping]
        right = [b for b in labels if b not in mapping.values()]
        if not left:
            for b in right:
                findings.append({"code": "missing_requirement", "key": b, "expected": expected[b]})
        elif not right:
            for a in left:
                findings.append({"code": "unreviewed_requirement", "key": a, "actual": actual[a]})
        elif len(left) == len(right) == 1:
            a, b = left[0], right[0]
            fields = sorted(f for f in LEAF_FIELDS if actual[a][f] != expected[b][f])
            findings.append({"code": "requirement_mismatch", "key": b, "candidate_key": a,
                             "fields": fields, "expected": {f: expected[b][f] for f in fields},
                             "actual": {f: actual[a][f] for f in fields}})
        else:
            findings.append({"code": "ambiguous_requirement", "candidate_keys": left,
                             "review_keys": right, "sources": actual[left[0]]["sources"]})
    return mapping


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
        variants = {}
        for key, spec in annotation["expected_leaves"].items():
            if not is_key(key) or set(spec) - {"alternatives"} != set(LEAF_FIELDS):
                raise ValueError("invalid review leaf")
            reviewed[key] = contract(spec, LEAF_FIELDS)
            variants[key] = [reviewed[key]]
            alternatives = spec.get("alternatives", [])
            if not isinstance(alternatives, list):
                raise ValueError("invalid review alternatives")
            for alt in alternatives:
                if not isinstance(alt, dict) or set(alt) != {"statement", "acceptance"}:
                    raise ValueError("expected complete reviewed behavior")
                checks = alt["acceptance"]
                if not (nonempty(alt["statement"]) and isinstance(checks, list) and checks
                        and all(isinstance(c, dict) and set(c) == {"given", "when", "then"}
                                and all(nonempty(v) for v in c.values()) for c in checks)):
                    raise ValueError("invalid alternative behavior")
                variants[key].append(contract({**spec, **alt}, LEAF_FIELDS))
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
    mapping = align(selected, reviewed, variants, findings)
    for issue in issues.values():
        issue["affects"] = sorted(mapping.get(key, key) for key in issue["affects"])
    compare(issues, reviewed_issues, "issue")
    return {"status": "failed" if findings else "passed", "findings": findings}
