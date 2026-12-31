"""Keep known prerequisite edges while their engineering artifacts are pending."""
from copy import deepcopy
import re


ARTIFACT = r"保证值|误差界|误差|数据|数值|计算结论|核算|测试计划|待核项"
SUBJECT = ARTIFACT + r"|电流|漏电|阈值|钳位|导通电阻|切换时间|隔离|失调|摆幅|压摆率|漂移|压降"
PENDING = r"尚未提供|未提供|尚未核实|待[^。；;]*核算|列为待核|待核假设"
UNDECIDED = (
    r"是否|不确定|无法确定|不能确定|未知|不明确|待定|待选择|待选型|尚未选择|未选择|二选一|或者|"
    r"安全|兼容|冲突|用户|拓扑|依赖关系|依赖方向|接口定义|脚序|协议"
)
DECISION_FIELDS = {"module", "kind", "choice", "reason"}


def artifact_basis(basis):
    return (isinstance(basis, str) and re.search(r"需要[^。；;]*提供", basis)
            and re.search(ARTIFACT, basis) and re.search(PENDING, basis)
            and not re.search(UNDECIDED, basis))


def supported_assumptions(provider, basis, assumptions):
    if not artifact_basis(basis) or not isinstance(assumptions, list) or not assumptions:
        return False
    def subjects(text):
        return {s.replace("误差界", "误差") for s in re.findall(SUBJECT, text)}

    required = subjects(basis)
    return all(isinstance(a, dict) and set(a) == DECISION_FIELDS
               and all(isinstance(v, str) and v.strip() for v in a.values())
               and a["module"] == provider and a["kind"] == "assumption"
               and re.search(PENDING, a["choice"])
               and required.intersection(subjects(a["choice"]))
               for a in assumptions)


def defer_artifact_dependencies(candidate):
    """Copy a desktop module proposal and annotate only supported artifact waits."""
    result = deepcopy(candidate)
    if (not isinstance(result, dict) or not isinstance(result.get("modules"), list)
            or not isinstance(result.get("decisions"), list)):
        return result
    if any(not isinstance(m, dict) or not isinstance(m.get("id"), str)
           or not isinstance(m.get("dependencies"), list)
           or any(not isinstance(e, dict) or not {"module", "status", "basis"} <= e.keys()
                  or not isinstance(e["module"], str) for e in m["dependencies"])
           for m in result["modules"]):
        return result  # Leave malformed proposals to the existing shape validator.
    providers = {m["id"] for m in result["modules"]}
    for module in result["modules"]:
        for edge in module["dependencies"]:
            provider = edge["module"]
            if edge["status"] != "unresolved" or provider not in providers:
                continue
            assumptions = [a for a in result["decisions"]
                           if supported_assumptions(provider, edge["basis"], [a])]
            if assumptions:
                edge.update(status="deferred", assumptions=assumptions)
    return result
