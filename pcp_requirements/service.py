"""Coordinate preparation, independent checks, and the requirements handoff gate."""
from copy import deepcopy
from .order import stable_id
from .producer import Producer
from . import review, structure


def assess(order, producer: Producer, annotation=None):
    candidate = producer.propose(deepcopy(order))
    errors = structure.validate(order, candidate)
    result = {"schema": "pcp.requirements.v1", "work_order": order, "root_id": None,
              "nodes": [], "issues": [], "handoff": {"ready": False, "blockers": []},
              "validation": {"structure": {"passed": not errors, "findings": errors},
                             "semantic": {"status": "not_run", "findings": []}}}
    blockers = result["handoff"]["blockers"]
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
    semantic = review.check(order, candidate, annotation)
    if semantic["status"] != "passed":
        blockers.append("semantic_" + semantic["status"])
    result["validation"]["semantic"] = semantic
    result["handoff"]["ready"] = not blockers
    return result
