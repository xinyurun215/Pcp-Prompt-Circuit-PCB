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
    result = {"schema": "pcp.requirements.v1", "work_order": order, "root_id": None,
              "nodes": [], "issues": [], "handoff": {"ready": False, "blockers": []},
              "validation": {"structure": {"passed": False, "findings": []},
                             "semantic": {"status": "not_run", "findings": []}}}
    blockers = result["handoff"]["blockers"]
    try:
        candidate = producer.propose(deepcopy(order))
    except ProducerUnavailable as exc:
        blockers.append("producer_unavailable")
        result["producer_error"] = str(exc)
        return result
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
    for issue in sorted(candidate["issues"], key=lambda row: row["key"]):
        identity = stable_id(order["order_id"], "I", issue["key"])
        result["issues"].append(dict(issue, id=identity, affects=[node_id(key) for key in issue["affects"]]))
        blockers.append(identity)
    semantic = (reviewer(deepcopy(order), deepcopy(candidate)) if reviewer is not None
                else review.check(order, candidate, annotation))
    if semantic["status"] != "passed":
        blockers.append("semantic_" + semantic["status"])
    result["validation"]["semantic"] = semantic
    result["handoff"]["ready"] = not blockers
    return result
