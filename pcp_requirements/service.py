"""Coordinate preparation, independent checks, and the requirements handoff gate."""
from copy import deepcopy
from .order import stable_id
from .producer import Producer, ProducerUnavailable
from . import review, structure


def _ask_missing(candidate, errors):
    """Only fill omitted questions. Keep inferred requirements unconfirmed."""
    nodes = {n["key"]: n for n in candidate["nodes"]}
    issues = list(candidate["issues"])
    keys = {i["key"] for i in issues} | nodes.keys()
    number = 0
    for error in errors:
        node = nodes[error["at"]]
        while f"confirm_{number}" in keys:
            number += 1
        key = f"confirm_{number}"
        keys.add(key)
        issues.append(dict(key=key, kind="question", classification="inferred",
                           scope="function", affects=[node["key"]], sources=node["sources"],
                           question=f"模型推测「{node['statement']}」。请确认或说明需要修改的地方。"))
    return dict(candidate, issues=issues)


def assess(order, producer: Producer, annotation=None, *, reviewer=None, ask_missing=False):
    try:
        candidate = producer.propose(deepcopy(order))
    except ProducerUnavailable as exc:
        result = _empty_report(order)
        result["handoff"]["blockers"].append("producer_unavailable")
        result["producer_error"] = str(exc)
        return result
    return assess_candidate(order, candidate, annotation, reviewer=reviewer, ask_missing=ask_missing)


def _empty_report(order):
    return {"schema": "pcp.requirements.v1", "work_order": order, "root_id": None,
              "nodes": [], "issues": [], "handoff": {"ready": False, "blockers": []},
              "validation": {"structure": {"passed": False, "findings": []},
                             "semantic": {"status": "not_run", "findings": []}}}


def assess_candidate(order, candidate, annotation=None, *, reviewer=None, ask_missing=False):
    result = _empty_report(order)
    blockers = result["handoff"]["blockers"]
    errors = structure.validate(order, candidate)
    if ask_missing and errors and all(e["code"] == "hard_inference_requires_question" for e in errors):
        candidate = _ask_missing(candidate, errors)
        errors = structure.validate(order, candidate)
    result["validation"]["structure"] = {"passed": not errors, "findings": errors}
    if errors:
        blockers.append("invalid_structure")
        return result

    def node_id(key):
        return stable_id(order["order_id"], "R", key)

    for node in sorted(candidate["nodes"], key=lambda row: row["key"]):
        parent = node["parent"]
        record = {field: value for field, value in node.items() if field != "parent"}
        record.update(id=node_id(node["key"]), parent_id=node_id(parent) if parent else None)
        if node["kind"] == "requirement":
            record["commitment"] = "stated" if node["classification"] == "explicit" else "pending_confirmation"
        if parent is None:
            result["root_id"] = record["id"]
        result["nodes"].append(record)
    has_hard = any(node.get("priority") == "hard" and node.get("classification") == "explicit"
                   for node in candidate["nodes"])
    if not has_hard:
        blockers.append("no_explicit_hard_requirement")
    semantic = (reviewer(deepcopy(order), deepcopy(candidate)) if reviewer is not None
                else review.check(order, candidate, annotation))
    risks = semantic.pop("risks", {})
    for issue in sorted(candidate["issues"], key=lambda row: row["key"]):
        identity = stable_id(order["order_id"], "I", issue["key"])
        row = dict(issue, id=identity, affects=[node_id(key) for key in issue["affects"]])
        risk = risks.get(issue["key"])
        if (issue["kind"] == "question" and issue["classification"] == "unknown"
                and isinstance(risk, dict)):
            row["evidence"] = {field: risk[field] for field in ("source", "quote")}
            result.setdefault("risks", []).append(dict(row, reason=risk["reason"]))
            continue
        result["issues"].append(row)
        blockers.append(identity)
    if semantic["status"] != "passed":
        blockers.append("semantic_" + semantic["status"])
    result["validation"]["semantic"] = semantic
    result["handoff"]["ready"] = not blockers
    return result
