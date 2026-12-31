"""Desktop bridge. Preparing a proposal never approves it or calls the design model."""

from pathlib import Path
from uuid import uuid4

from order_preview import module_rows, sort_modules
from pcp_execution.agent_runtime import store
from pcp_execution.pin_review import require
from pcp_planning.__main__ import read_json
from pcp_planning.service import CANDIDATE_SCHEMA, plan, version_binding
from pcp_requirements.order import fingerprint


def proposal(order, requirements, draft, current_review):
    binding = version_binding(order, requirements)
    leaves = {n["key"]: n for n in requirements["nodes"] if n["kind"] == "requirement"}
    require(
        requirements["work_order"] == order
        and draft
        and all(draft.get(k) == v for k, v in binding.items())
        and draft.get("stage") == "modules"
        and not (draft.get("error") or draft.get("repair_error"))
        and draft["findings"] == draft["blockers"] == []
        and sorted(draft["checked"]) == sorted(leaves),
        "invalid_preview",
    )
    data = {k: draft[k] for k in ("modules", "resources", "links", "decisions")}
    checked = sort_modules(data, leaves)
    require(
        not checked["blockers"] and checked["draft_batches"] == draft["draft_batches"],
        "invalid_preview",
    )
    rows = module_rows(data, leaves)
    # Operational connections are not additional scheduling edges. Include them
    # in the approved description so changes invalidate the plan fingerprint.
    for row, raw in zip(rows, data["modules"]):
        key = row["id"]
        details = [row["description"]]
        if raw.get("platform"):
            details.append(f"平台 {raw['platform']}")
        if raw.get("io"):
            details.append(f"IO {raw['io']}")
        for link in data["links"]:
            if link["target"] == key:
                details.append(f"{link['kind']} ← {link['source']} · {link['basis']}")
        for res in data["resources"]:
            if res["consumer"] == key:
                details.append(f"{res['kind']} ← {res['provider']} · {res['basis']}")
        for item in data["decisions"]:
            if item["module"] == key:
                details.append(
                    f"建议 {item['kind']} · {item['choice']} · {item['reason']}"
                )
        row["description"] = "\n".join(details)
    candidate = dict(schema=CANDIDATE_SCHEMA, **binding, modules=rows)
    inputs = dict(
        order=order,
        requirements=requirements,
        candidate=candidate,
        current_review=current_review,
    )
    report = plan(**inputs)
    require(
        report["blockers"] == [{"code": "approval_missing"}]
        and report["draft_batches"] == draft["draft_batches"],
        "plan_not_ready",
    )
    require(any(m["kind"] in ("hardware", "inverter") for m in rows), "no_hardware")
    return inputs, report


def prepare(folder, order, requirements, draft):
    require(read_json(folder / "order.json") == order, "changed_order")
    path = max(folder.glob("requirements-*.json"), key=lambda p: p.stat().st_mtime_ns)

    def paired(prefix):
        return path.with_name(path.name.replace("requirements-", prefix + "-"))

    require(
        read_json(path) == requirements and read_json(paired("preview")) == draft,
        "changed_preview",
    )
    review = paired("review")
    return proposal(
        order,
        requirements,
        draft,
        read_json(review if review.exists() else folder / "current_review.json"),
    )


def approval_text(inputs, report):
    lines = [
        f"工单 {report['work_order_id']}    需求 {report['requirements_sha256'][:12]}    复核 {report['review_sha256'][:12]}",
        f"方案 {report['candidate_sha256'][:12]}    仅批准生成候选，工程建议可调整。",
    ]
    lines += [s["text"] for s in inputs["order"]["sources"].values()]
    for risk in inputs["requirements"].get("risks", []):
        lines.append(f"额外工况（未承诺） · {risk['question']}\n{risk['reason']}")
    leaves = {
        n["id"]: n
        for n in inputs["requirements"]["nodes"]
        if n["kind"] == "requirement"
    }
    for node in leaves.values():
        lines.append(f"\n{node['key']} · {node['priority']} · {node['statement']}")
        for a in node["acceptance"]:
            lines.append(f"  {a['given']} → {a['when']} → {a['then']}")
    modules = {m["id"]: m for m in report["modules"]}
    for idx, batch in enumerate(report["draft_batches"] or report["batches"], 1):
        lines.append(f"\n第 {idx} 批")
        for key in batch:
            m = modules[key]
            lines += [
                f"{key}  /  {m['kind']}  /  "
                + ", ".join(leaves[k]["key"] for k in m["requirement_ids"]),
                m["description"],
            ]
            for edge in m["dependencies"]:
                label = "依赖（产物待核）" if edge["status"] == "deferred" else "依赖"
                lines.append(f"{label} {edge['module']} · {edge['basis']}")
    return "\n".join(lines)


def save_approved(folder, inputs, reviewed):
    """Host only, after explicit user approval of the displayed report."""
    require(
        fingerprint(plan(**inputs)) == fingerprint(reviewed)
        and reviewed["blockers"] == [{"code": "approval_missing"}],
        "changed_plan",
    )
    approval = dict(
        schema="pcp.plan-approval.v1",
        status="approved",
        **{
            k: reviewed[k]
            for k in ("requirements_sha256", "review_sha256", "candidate_sha256")
        },
    )
    report = plan(**inputs, approval=approval)
    require(report["executable"], "plan_not_ready")
    dest = Path(folder) / ("plan-" + uuid4().hex)
    dest.mkdir()
    for k, v in dict(inputs, approval=approval, plan=report).items():
        store(dest / (k + ".json"), v)
    return dest
