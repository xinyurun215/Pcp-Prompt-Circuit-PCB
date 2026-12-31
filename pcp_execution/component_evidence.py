"""Host-only component records. Recompute from current design fields, never from a claim."""

import time
from types import SimpleNamespace

from pcp_requirements.order import fingerprint
from .component_check import INPUT, crosscheck_tool
from .registry import Registry, Validator


def verify_components(parts, report, cache, evidence):
    records = report["component_evidence"] = {}
    # Public wire pads have no vendor record. The plan-bound audit checks
    # their source, ordered pins and geometry independently.
    dynamic = {p["ref"]: p for p in parts if "lcsc_id" in p and p.get("manufacturer") != "CUSTOM"}
    errors = report["errors"]
    if evidence is not None:
        report["evidence_sha256"] = fingerprint(evidence)
        if not isinstance(evidence, dict) or evidence.keys() != dynamic.keys():
            errors.append("component evidence reference set mismatch")
            return {}
    registry = Registry(crosscheck_tool(cache, offline=True))
    task = SimpleNamespace(
        permissions={"verify", "eda_library_read", "discover", "read"}
    )
    verified = {}
    for ref, part in dynamic.items():
        query = {key: part.get(key) for key in INPUT["required"]}
        if not Validator(INPUT).is_valid(query):
            errors.append(ref + " invalid component identity")
            continue
        binding = dict(
            order_sha256=report["order_sha256"],
            plan_sha256=report["plan_sha256"],
            design_sha256=report["design_sha256"],
            ref=ref,
            part_sha256=fingerprint(part),
        )
        now = time.time()
        issued = now
        if evidence is not None:
            old = evidence[ref]
            if not isinstance(old, dict) or old.get("binding") != binding:
                errors.append(ref + " component evidence binding mismatch")
                continue
            issued = old.get("issued_at")
            if type(issued) not in (float, int) or not now - 86400 < issued <= now:
                errors.append(ref + " expired or invalid component evidence")
                continue

        # The cache root and read-only permissions are supplied by the host.
        # Re-query JLCEDA and re-parse the PDF and ordering snapshots on every review.
        result, _ = registry.invoke(task, "crosscheck_component", query, [])
        record = dict(binding=binding, issued_at=issued, result=result)
        record["id"] = fingerprint(record)
        if (
            evidence is not None
            and result["state"] == "matched"
            and fingerprint(record) != fingerprint(old)
        ):
            errors.append(ref + " component evidence replay mismatch")
            continue
        records[ref] = record
        if result["state"] == "unverified":
            continue  # Missing source, ambiguous pins or unavailable client: pending.
        if result["state"] == "mismatch":
            errors.append(ref + " " + ", ".join(result["reasons"]))
            continue
        verified[ref] = {c["number"]: c["manual"] for c in result["pin_checks"]}
    return verified
