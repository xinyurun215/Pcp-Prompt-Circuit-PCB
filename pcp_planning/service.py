"""Validate a supplied scheme and compute dependency batches without executing it."""
from collections import Counter
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter

from .deferred import supported_assumptions
from pcp_requirements import review, structure
from pcp_requirements.order import fingerprint, is_key, nonempty, stable_id, work_order

CANDIDATE_SCHEMA = "pcp.plan-candidate.v1"
MODULE_FIELDS = {
    "id", "kind", "description", "requirement_ids", "provides", "requires",
    "dependencies", "acceptance",
}


def version_binding(order, requirements):
    return {
        "order_id": order["order_id"],
        "source_sha256": order["source_sha256"],
        "requirements_sha256": fingerprint(requirements),
    }


def current_order_is_valid(order):
    try:
        sources = order["sources"]
        rebuilt = work_order(order["order_id"], sources["goal"]["text"], (
            (key, source["text"]) for key, source in sources.items() if key != "goal"
        ))
        return order == rebuilt
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def released_leaves(order, report, blockers):
    if not isinstance(report, dict) or report.get("schema") != "pcp.requirements.v1":
        blockers.append({"code": "requirements_report_shape"})
        return None
    if report.get("work_order") != order:
        blockers.append({"code": "requirements_work_order_mismatch"})
        return None

    validation = report.get("validation")
    expected = {
        "structure": {"passed": True, "findings": []},
        "semantic": {"status": "passed", "findings": []},
    }
    handoff = report.get("handoff")
    if (handoff != {"ready": True, "blockers": []} or handoff["ready"] is not True
            or validation != expected or validation["structure"]["passed"] is not True
            or report.get("issues") != []):
        blockers.append({"code": "requirements_not_ready", "handoff": handoff})
        return None
    keys_by_id = {}
    proposal_nodes = []
    leaves = {}
    try:
        if not isinstance(report["nodes"], list):
            raise ValueError("requirement nodes must be a list")
        for node in report["nodes"]:
            key, identity = node["key"], node["id"]
            if (not is_key(key) or identity != stable_id(order["order_id"], "R", key)
                    or identity in keys_by_id):
                raise ValueError("invalid or duplicate requirement node ID")
            keys_by_id[identity] = key
        for node in report["nodes"]:
            identity, parent = node["id"], node["parent_id"]
            payload = {k: v for k, v in node.items() if k not in {"id", "parent_id"}}
            if node["kind"] == "requirement":
                stated = node.get("classification") == "explicit"
                if payload.pop("commitment") != ("stated" if stated else "pending_confirmation"):
                    raise ValueError("invalid requirement commitment")
                leaves[identity] = stated
            payload["parent"] = keys_by_id[parent] if parent is not None else None
            if parent is None and identity != report["root_id"]:
                raise ValueError("mismatched root ID")
            proposal_nodes.append(payload)
        proposal = {"schema": "pcp.proposal.v1", "nodes": proposal_nodes, "issues": [],
                    "order_id": order["order_id"], "source_sha256": order["source_sha256"]}
        findings = structure.validate(order, proposal)
    except (KeyError, TypeError, ValueError) as exc:
        blockers.append({"code": "requirements_report_structure", "detail": str(exc)})
        return None
    if findings:
        blockers.append({"code": "requirements_report_structure", "findings": findings})
        return None
    if not any(node.get("classification") == "explicit" and node.get("priority") == "hard"
               for node in proposal_nodes):
        blockers.append({"code": "requirements_no_explicit_hard_leaf"})
        return None
    return leaves


def rows_match(rows, fields, required=False, optional=()):
    return (isinstance(rows, list) and (bool(rows) or not required)
            and all(isinstance(row, dict) and fields <= row.keys() <= fields.union(optional)
                    and all(nonempty(row[field]) for field in fields) for row in rows))


def valid_module(module):
    if (not isinstance(module, dict) or set(module) != MODULE_FIELDS
            or not is_key(module["id"]) or module["kind"] not in ("hardware", "firmware", "integration", "inverter")
            or not nonempty(module["description"])):
        return False
    refs = module["requirement_ids"]
    return (isinstance(refs, list) and bool(refs) and all(nonempty(ref) for ref in refs)
            and rows_match(module["provides"], {"id", "contract"}, optional=("signal", "active_level"))
            and all(is_key(port["id"]) for port in module["provides"])
            and rows_match(module["requires"], {"provider", "interface"}, optional=("signal", "active_level"))
            and all(is_key(port["provider"]) and is_key(port["interface"]) for port in module["requires"])
            and isinstance(module["dependencies"], list)
            and all(valid_dependency(edge) for edge in module["dependencies"])
            and rows_match(module["acceptance"], {"given", "when", "then"}, required=True,
                           optional=("requirement_id",)))


def valid_dependency(edge):
    if (not isinstance(edge, dict) or not {"module", "status", "basis"} <= edge.keys()
            or not is_key(edge["module"]) or not nonempty(edge["basis"])):
        return False
    if edge["status"] == "deferred":
        return (set(edge) == {"module", "status", "basis", "assumptions"}
                and supported_assumptions(edge["module"], edge["basis"], edge["assumptions"]))
    return set(edge) == {"module", "status", "basis"} and edge["status"] in ("confirmed", "unresolved")


def report_duplicates(values, code, module_id, blockers):
    for value, count in sorted(Counter(values).items()):
        if count > 1:
            blockers.append({"code": code, "module_id": module_id, "value": value})


def read_modules(raw_modules, blockers):
    modules = {}
    for index, module in enumerate(raw_modules):
        if not valid_module(module):
            blockers.append({"code": "module_shape", "index": index})
        elif module["id"] in modules:
            blockers.append({"code": "duplicate_module", "module_id": module["id"]})
        else:
            modules[module["id"]] = deepcopy(module)
    return dict(sorted(modules.items()))


def validate_modules(modules, leaves, blockers):
    provided = {key: {port["id"] for port in mod["provides"]} for key, mod in modules.items()}
    covered = set()
    edges = []
    for key, module in modules.items():
        refs = module["requirement_ids"]
        requirements = set(refs)
        report_duplicates(refs, "duplicate_requirement_reference", key, blockers)
        for identity in sorted(requirements):
            if identity not in leaves:
                blockers.append({"code": "unknown_requirement", "module_id": key,
                                 "requirement_id": identity})
            elif not leaves[identity]:
                blockers.append({"code": "unconfirmed_requirement", "module_id": key,
                                 "requirement_id": identity})
            else:
                covered.add(identity)

        ports = [port["id"] for port in module["provides"]]
        report_duplicates(ports, "duplicate_provided_interface", key, blockers)
        dependencies = module["dependencies"]
        prerequisite_ids = [dependency["module"] for dependency in dependencies]
        report_duplicates(prerequisite_ids, "duplicate_dependency", key, blockers)
        needs = [(port["provider"], port["interface"]) for port in module["requires"]]
        report_duplicates(needs, "duplicate_required_interface", key, blockers)

        interfaces_by_provider = {}
        for provider, interface in sorted(set(needs)):
            interfaces_by_provider.setdefault(provider, []).append(interface)
            location = {"module_id": key, "provider": provider, "interface": interface}
            if provider not in modules:
                blockers.append({"code": "unknown_interface_provider", **location})
            elif interface not in provided[provider]:
                blockers.append({"code": "missing_required_interface", **location})
            if provider not in prerequisite_ids:
                blockers.append({"code": "missing_interface_dependency", **location})

        for dependency in sorted(dependencies, key=lambda item: item["module"]):
            prerequisite = dependency["module"]
            if prerequisite not in modules:
                blockers.append({"code": "unknown_dependency_module", "module_id": key,
                                 "prerequisite": prerequisite})
                continue
            if dependency["status"] == "unresolved":
                blockers.append({"code": "unresolved_dependency", "module_id": key,
                                 "prerequisite": prerequisite, "basis": dependency["basis"]})
            edges.append({"prerequisite": prerequisite, "dependent": key,
                          "status": dependency["status"], "basis": dependency["basis"],
                          "interfaces": interfaces_by_provider.get(prerequisite, []),
                          **({"assumptions": deepcopy(dependency["assumptions"])}
                             if dependency["status"] == "deferred" else {})})

    for identity in sorted({identity for identity, stated in leaves.items() if stated} - covered):
        blockers.append({"code": "uncovered_requirement", "requirement_id": identity})
    return sorted(edges, key=lambda edge: (edge["prerequisite"], edge["dependent"]))


def dependency_batches(modules, edges, blockers):
    graph = TopologicalSorter()
    for module_id in modules:
        graph.add(module_id)
    for edge in edges:
        if edge["status"] in ("confirmed", "deferred"):
            graph.add(edge["dependent"], edge["prerequisite"])
    try:
        graph.prepare()
    except CycleError as exc:
        blockers.append({"code": "dependency_cycle", "cycle": exc.args[1]})
        return []
    batches = []
    while graph.is_active():
        batch = sorted(graph.get_ready())
        batches.append(batch)
        graph.done(*batch)
    return batches


def digital_contract(port):
    signal, level = port.get("signal"), port.get("active_level")
    if is_key(signal) and level in ("high", "low"):
        return signal, level
    return None


def check_signals(modules, blockers):
    outputs = {(key, port["id"]): digital_contract(port)
               for key, module in modules.items() for port in module["provides"]}
    for key, module in modules.items():
        for port in module["requires"]:
            link = (port["provider"], port["interface"])
            supplied, required = outputs[link], digital_contract(port)
            if supplied is None or required is None:
                code = "digital_contract_incomplete"
            elif supplied != required:
                code = "digital_contract_mismatch"
            else:
                continue
            blockers.append({"code": code, "module_id": key, "provider": link[0],
                             "interface": link[1], "supplied": supplied, "required": required})

        inputs = [digital_contract(port) for port in module["requires"]]
        supplied_ports = [digital_contract(port) for port in module["provides"]]
        if module["kind"] == "inverter":
            if len(inputs) == len(supplied_ports) == 1 and inputs[0] and supplied_ports[0]:
                signal, level = inputs[0]
                opposite = "low" if level == "high" else "high"
                if supplied_ports[0] == (signal, opposite):
                    continue
            blockers.append({"code": "invalid_inversion", "module_id": key})
        elif any(source and target and source[0] == target[0] and source[1] != target[1]
                 for source in inputs for target in supplied_ports):
            blockers.append({"code": "undeclared_inversion", "module_id": key})


def check_acceptance(modules, requirements, blockers):
    # The current independent review has already verified each leaf's exact G/W/T values.
    expected = {node["id"]: node["acceptance"] for node in requirements["nodes"]
                if node["kind"] == "requirement"}
    for key, module in modules.items():
        pending = {ref: list(expected[ref]) for ref in module["requirement_ids"]}
        for index, check in enumerate(module["acceptance"]):
            ref = check.get("requirement_id")
            values = {field: check[field] for field in ("given", "when", "then")}
            if not is_key(ref) or ref not in pending:
                blockers.append({"code": "acceptance_unverified", "module_id": key, "index": index})
            elif values not in pending[ref]:
                blockers.append({"code": "acceptance_mismatch", "module_id": key,
                                 "requirement_id": ref, "index": index})
            else:
                pending[ref].remove(values)
        missing = sorted(ref for ref, checks in pending.items() if checks)
        if missing:
            blockers.append({"code": "acceptance_missing", "module_id": key, "requirement_ids": missing})


def check_execution(order, requirements, candidate, modules, current_review, approval, result):
    blockers = result["blockers"]
    if current_review is None:
        blockers.append({"code": "current_review_missing"})
    else:
        result["review_sha256"] = fingerprint(current_review)
        semantic = review.check(order, requirements, current_review)
        if semantic["status"] != "passed":
            blockers.append({"code": "current_review_failed", "findings": semantic["findings"]})
        else:
            check_acceptance(modules, requirements, blockers)

    check_signals(modules, blockers)
    result["candidate_sha256"] = fingerprint(candidate)
    if approval is None:
        blockers.append({"code": "approval_missing"})
    else:
        expected = {"schema": "pcp.plan-approval.v1", "status": "approved",
                    "requirements_sha256": result["requirements_sha256"],
                    "review_sha256": result.get("review_sha256"),
                    "candidate_sha256": result["candidate_sha256"]}
        if approval != expected:
            blockers.append({"code": "approval_mismatch"})


def plan(order, requirements, candidate, *, current_review=None, approval=None):
    """Sort structurally sound plans. Execution also requires independent current inputs."""
    blockers = []
    result = {"schema": "pcp.plan.v1", "work_order_id": None, "source_sha256": None,
              "requirements_sha256": None, "modules": [], "edges": [], "batches": [],
              "ready": False, "executable": False, "sortable": False,
              "draft_batches": [], "blockers": blockers}
    if not current_order_is_valid(order):
        blockers.append({"code": "invalid_work_order"})
        return result
    result.update(work_order_id=order["order_id"], source_sha256=order["source_sha256"])
    leaves = released_leaves(order, requirements, blockers)
    if leaves is None:
        return result
    binding = version_binding(order, requirements)
    result["requirements_sha256"] = binding["requirements_sha256"]
    if (not isinstance(candidate, dict) or set(candidate) != set(binding) | {"schema", "modules"}
            or candidate.get("schema") != CANDIDATE_SCHEMA
            or not isinstance(candidate["modules"], list) or not candidate["modules"]):
        blockers.append({"code": "plan_candidate_shape"})
        return result
    for field, expected in binding.items():
        if candidate[field] != expected:
            blockers.append({"code": "candidate_version_mismatch", "field": field})
    if blockers:
        return result

    modules = read_modules(candidate["modules"], blockers)
    edges = validate_modules(modules, leaves, blockers)
    batches = dependency_batches(modules, edges, blockers)
    result.update(modules=list(modules.values()), edges=edges)
    if blockers:
        return result

    result["sortable"] = True
    check_execution(order, requirements, candidate, modules, current_review, approval, result)
    if blockers:
        result["draft_batches"] = batches
    else:
        result.update(ready=True, executable=True, batches=batches)
    return result
