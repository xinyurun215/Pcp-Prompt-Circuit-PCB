"""Single-writer, sequential execution over a freshly verified planning snapshot."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pcp_planning.__main__ import read_json
from pcp_planning.service import plan
from pcp_requirements.order import fingerprint


OUTCOMES = {
    "success": {"status": "succeeded"},
    "failure": {"status": "failed", "reason": "executor_reported_failure"},
    "unconfirmed": {"status": "unknown", "reason": "no_durable_result"},
    "exception": {"status": "unknown", "reason": "executor_exception"},
    "invalid": {"status": "unknown", "reason": "invalid_executor_result"},
}


def save(path, binding, attempts, *, create=False):
    data = {"schema": "pcp.checkpoint.v1", "binding": binding, "attempts": attempts}
    data["checksum"] = fingerprint(data)
    # Exclusive creation protects an earlier run. Never truncate a live checkpoint.
    stream = (path.open("x", encoding="utf-8") if create else
              NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False))
    with stream:
        json.dump(data, stream, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    if not create:
        os.replace(stream.name, path)


def missing(parents, attempts):
    return [key for key in parents if attempts.get(key) != "success"]


def restore(path, binding, dependencies):
    data = read_json(path)
    if not isinstance(data, dict) or set(data) != {"schema", "binding", "attempts", "checksum"}:
        return {}, "invalid_checkpoint"
    checksum = data.pop("checksum")
    if data["schema"] != "pcp.checkpoint.v1" or checksum != fingerprint(data):
        return {}, "invalid_checkpoint"
    if data["binding"] != binding:
        return {}, "checkpoint_mismatch"
    attempts = data["attempts"]
    if not isinstance(attempts, dict) or not attempts.keys() <= dependencies.keys():
        return {}, "invalid_checkpoint"
    # An attempted module must be reachable, with no earlier runnable gaps.
    gap = False
    for key, parents in dependencies.items():
        blocked = missing(parents, attempts)
        if key in attempts:
            outcome = attempts[key]
            if gap or blocked or not isinstance(outcome, str) or outcome not in OUTCOMES:
                return {}, "invalid_checkpoint"
        elif not blocked:
            gap = True
    return attempts, None


def invoke(executor, key):
    try:
        result = executor(key)
    except Exception:
        return "exception"
    if result is True:
        return "success"
    if result is False:
        return "failure"
    return "invalid"


def execution_context(order, requirements, candidate, *, report, current_review=None, approval=None):
    """Revalidate the live approval before either scheduling modules or designing the board."""
    checked = plan(order, requirements, candidate, current_review=current_review, approval=approval)
    result = {"schema": "pcp.execution.v1", "order_id": checked["work_order_id"],
              "status": "rejected", "blockers": checked["blockers"], "calls": [], "modules": {}}
    if not checked["executable"]:
        return result
    digest = fingerprint(checked)
    if fingerprint(report) != digest:
        result["blockers"].append({"code": "plan_mismatch"})
        return result

    binding = {name: checked[name] for name in ("work_order_id", "source_sha256",
               "requirements_sha256", "review_sha256", "candidate_sha256")}
    binding.update(plan_sha256=digest, approval_sha256=fingerprint(approval))
    result.update(binding=binding, status="ready")
    return result


def execute(order, requirements, candidate, *, report, executor, checkpoint,
            current_review=None, approval=None, resume=False, verify=None):
    """Only pass a module ID to the injected local executor. Artifact mode also verifies files before reuse or release."""
    result = execution_context(order, requirements, candidate, report=report,
                               current_review=current_review, approval=approval)
    if result["blockers"]:
        return result
    binding = result["binding"]
    checked = report
    dependencies = {key: [] for batch in checked["batches"] for key in batch}
    for edge in checked["edges"]:
        dependencies[edge["dependent"]].append(edge["prerequisite"])

    path = Path(checkpoint)
    if resume:
        attempts, error = restore(path, binding, dependencies)
        if error:
            result["status"] = "rejected"
            result["blockers"].append({"code": error})
            return result
    else:
        attempts = {}
        save(path, binding, attempts, create=True)

    modules = result["modules"]
    for key, parents in dependencies.items():
        blocked = missing(parents, attempts)
        if blocked:
            modules[key] = {"status": "not_run", "reason": "prerequisite_not_succeeded",
                            "blocked_by": blocked}
            continue
        if verify is not None:
            # Only retry explicit failures or lost artifacts for idempotent file tasks.
            if attempts.get(key) == "failure" or (
                    attempts.get(key) == "success" and not verify(key)):
                del attempts[key]
                # A replaced file invalidates receipts of consumers, including across crashes.
                dirty = {key}
                for child, sources in dependencies.items():
                    if dirty.intersection(sources):
                        dirty.add(child)
                        attempts.pop(child, None)
        if key not in attempts:
            attempts[key] = "unconfirmed"
            save(path, binding, attempts)
            result["calls"].append(key)
            attempts[key] = invoke(executor, key)
            if verify is not None and attempts[key] == "success" and not verify(key):
                attempts[key] = "failure"
            save(path, binding, attempts)
        modules[key] = OUTCOMES[attempts[key]].copy()

    complete = all(item["status"] == "succeeded" for item in modules.values())
    result["status"] = "completed" if complete else "incomplete"
    return result
