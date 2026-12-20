"""Screen same-role replacements after a verified re-selection decision; never release a board."""
import argparse
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from . import codex_design
from .agent import CircuitTask
from .agent_runtime import parse, store
from .design import (DesignTask, SYSTEM, compact, identity, load_plan, read_history,
                     run_design, submit)
from .eda_library import LABEL
from .pin_review import require
from .registry import OBJECT, Tool, obj
from .revision import audit, dc_feedback, read_candidate


def selection_limits(report):
    """Necessary sampled bounds for the original single-rail, fixed-input network."""
    groups = {}
    gates, signed = [], []
    for row in report["dc"]["rows"]:
        if "gate_high_V" in row:
            gates.append(row["gate_high_V"])
        if "delta_V" in row:
            bias = row.get("bias_error_V", 0)
            edge = row["delta_V"] - bias if row["expect_high"] else row["delta_V"] + bias
            signed.append(edge if row["expect_high"] else -edge)
            # The passive DC solver includes both rails in nodes_V.
            rail = max(row["nodes_V"].values())
            high, low = groups.setdefault(rail, ([], []))
            (high if row["expect_high"] else low).append((edge, row["id"]))
    result = {}
    if gates:
        result["original_min_gate_high_V"] = min(gates)
    if signed:
        result["fixed_input_offset_ceiling_V"] = min(signed) or 0.0
    bounds = []
    for high, low in groups.values():
        if high and low:
            h, l = min(high), max(low)
            bounds.append(((h[0] - l[0]) / 2, h[1], l[1]))
    if bounds:
        limit, above, below = min(bounds)
        result.update(offset_ceiling_V=limit, critical_cases=[above, below])
    return result


def read_decision(folder, run, previous):
    """Bind the rejected parent, its DC run, and the terminal tool receipt."""
    raw, source, events = read_candidate(folder, run)
    plan_id = read_json(run / "binding.json")["plan_sha256"]
    summary = read_json(previous / "summary.json")
    require(summary["source"] == run.name and summary["model"] == source["model"]
            and summary["stop_reason"] == "needs_reselection" and summary["reviews"],
            "invalid_reselection")
    for i, entry in enumerate(summary["reviews"]):
        if i:
            raw, revision, _ = read_candidate(folder, previous / f"revision-{i:02d}")
            require(revision["model"] == source["model"] and revision["mode"] == source["mode"]
                    and read_json(previous / f"revision-{i:02d}/parent.json") == summary["reviews"][i-1],
                    "invalid_parent")
        report = read_json(previous / f"review-{i:02d}.json")
        require(entry["review_sha256"] == fingerprint(report)
                and entry["design_sha256"] == report["design_sha256"] == sha256(raw).hexdigest()
                and report["plan_sha256"] == plan_id
                and report["parent_sha256"] == (summary["reviews"][i-1]["design_sha256"] if i else None),
                "invalid_parent")
    attempt = previous / f"revision-{i+1:02d}"
    status, receipts = read_history(folder, attempt)
    require(status["status"] == "needs_reselection" and status["model"] == source["model"]
            and status["mode"] == source["mode"] and len(receipts) == 1
            and read_json(attempt / "parent.json") == entry, "invalid_reselection")
    receipt = receipts[0]
    request = read_json(attempt / "01/request.json")
    response = read_json(attempt / "01/response.json")
    if source["model"] == codex_design.MODEL:
        response = codex_design.tool_reply(response)
    ctx = json.loads(request["messages"][1]["content"])
    decision = summary["reselection"]
    parent = json.loads(raw)
    require(parse(response, {"request_reselection"}, source["model"]) == ("request_reselection", decision)
            and receipt["tool"] == "request_reselection" and receipt["args"] == receipt["result"] == decision
            and ctx["parent"] == parent and ctx["review_sha256"] == entry["review_sha256"]
            and ctx["errors"] == report["errors"] and request["model"] == source["model"]
            and ctx["parent_sha256"] == entry["design_sha256"]
            and fingerprint(request) == read_json(attempt / "01/metrics.json")["request_sha256"]
            and report["status"] == "REJECT" and decision["refs"] and decision["error_numbers"]
            and all(1 <= n <= len(report["errors"]) for n in decision["error_numbers"])
            and set(decision["refs"]) <= {p["ref"] for p in parent["parts"]}, "invalid_reselection")
    require("dc" in report, "missing_parent_dc")
    dc = report["dc"]["inputs"]
    require(fingerprint(dc) == report["dc_sha256"] and
            audit(folder, raw, events, dc=dc).get("dc") == report["dc"], "changed_dc")
    binding = dict(entry, decision_id=receipt["id"], source=run.name, plan_sha256=plan_id, model=source["model"],
                   mode=source["mode"], dc_sha256=report["dc_sha256"])
    # Discard failed and exploratory queries so they cannot suppress fresh replacement lookups.
    used = {p["lcsc_id"] for p in parent["parts"]}
    events = [e for e in events if e["tool"] in DesignTask.batch_tools
              and compact(e).get("component", {}).get("lcsc_id") in used]
    return binding, parent, events, report, decision


def replacement_dc(original, design, changes, profiles):
    """The host owns ratings. Never inherit an old part's per-case overrides."""
    dc = deepcopy(original)
    dc["design"] = fingerprint(design)
    for part in changes:
        ref = part["ref"]
        profile = profiles[part["lcsc_id"]]
        model = profile["model"]
        require(profile["component"] == identity(part) and profile["value"] == part["value"]
                and model["kind"] == original["models"][ref]["kind"], "candidate_mismatch")
        sources = profile["sources"]
        overrides = profile.get("overrides", {})
        require(overrides.keys() <= {c["id"] for c in dc["cases"]}, "invalid_arguments")
        for params in [model["params"], *overrides.values()]:
            require(all(v[2] in sources for v in params.values()), "missing_evidence")
        for key, src in sources.items():
            require(key not in dc["sources"] or dc["sources"][key] == src, "conflicting_evidence")
            dc["sources"][key] = src
        dc["models"][ref] = model
        for case in dc["cases"]:
            case.get("overrides", {}).pop(ref, None)
            if case["id"] in overrides:
                case.setdefault("overrides", {})[ref] = overrides[case["id"]]
    return dc


class ReselectionTask(DesignTask):
    system = SYSTEM + """
当前只处理重新选型。仅替换 decision.refs 中全部位号，保持模块分配，其他位号的物料、值及接线不变。
原建议尚未验证。limits 中 fixed_input_offset_ceiling_V 是原输入不变时的失调严格上界，
offset_ceiling_V 是允许每档电源分别调参考时的必要上界。非正上界表示仅减小失调仍不可行。
采样通过也不能保证连续边界。按新查到的库证据，用 evaluate_replacements 一次试算整组替代件。
试算通过后用 submit_design 提交与试算一致的完整整板。缺少参数时可另查，无法满足要求时用
stop_reselection 报告阻塞，禁止改需求、不许编造参数或宣称实测。"""

    def __init__(self, folder, binding, parent, events, report, decision, profiles, cli, budget):
        super().__init__(folder, model=binding["model"], cli=cli,
                         budget=None if budget is None else len(events) + budget)
        self.permissions = self.permissions | {"calculate"}
        self.contract.update(parent=parent, parent_binding=binding, decision=decision, inherited=len(events),
                             limits=selection_limits(report), dc=dc_feedback(report), errors=report["errors"])
        target = set(decision["refs"])
        original = {p["ref"]: p for p in parent["parts"]}
        submission = self.registry.tools["submit_design"]

        def evaluate(task, args, memory):
            changes = {p["ref"]: p for p in args["parts"]}
            require(changes.keys() == target and len(changes) == len(args["parts"]), "candidate_mismatch")
            for ref, p in changes.items():
                index = int(p["library"]["evidence"])
                require(len(events) < index <= len(memory)
                        and compact(memory[index-1]).get("component") == identity(p)
                        and original[ref]["lcsc_id"] != p["lcsc_id"]
                        and sorted(original[ref]["modules"]) == sorted(p["modules"]), "candidate_mismatch")
            trial = dict(parent, parts=[changes.get(ref, p) for ref, p in original.items()])
            submit(task, trial, memory)
            missing = [ref for ref, p in changes.items() if p["lcsc_id"] not in profiles]
            if missing:
                return dict(state="missing_parameters", refs=missing), None
            params = replacement_dc(report["dc"]["inputs"], trial, changes.values(), profiles)
            inputs, plan, _ = load_plan(folder)
            checker = CircuitTask((inputs, plan, trial), dc=params)
            check, _ = checker.execute("calculate_circuit", dict(target="current_design"), [])
            passed = ("dc" in check and not check["dc"]["pending"]
                      and not check["errors"] and not check["unsupported"])
            return dict(state="screened" if passed else "failed", check=check), None

        def screened(memory):
            return next((e for e in reversed(memory) if e["tool"] == "evaluate_replacements"), None)

        def ready(task, memory):
            event = screened(memory)
            return event is not None and event["result"]["state"] == "screened"

        def finish(task, design, memory):
            changes = {p["ref"]: p for p in screened(memory)["args"]["parts"]}
            parts = {p["ref"]: p for p in design["parts"]}
            require(parts.keys() == original.keys() and len(parts) == len(design["parts"]), "candidate_mismatch")
            for ref, part in parts.items():
                if ref in changes:
                    require(part == changes[ref], "candidate_mismatch")
                else:
                    old = original[ref]
                    require(identity(part) == identity(old) and part["value"] == old["value"]
                            and sorted(part["modules"]) == sorted(old["modules"])
                            and pin_map(part) == pin_map(old), "candidate_mismatch")
            return submission.handler(task, design, memory)

        check = Tool("evaluate_replacements", "只提交需换件的位号及其完整器件对象，宿主试算原工况。",
                     obj(parts=submission.inputs["properties"]["parts"]), OBJECT, evaluate,
                     "calculate", lambda t, m: any("component" in compact(e) for e in m[len(events):]),
                     "host / pcp.dc.v1")
        stop = Tool("stop_reselection", "无法继续时记录具体阻塞。", obj(reason=LABEL), obj(reason=LABEL),
                    lambda t, a, m: (a, "reselection_blocked"), "submit", lambda t, m: True,
                    "model", terminal=("reselection_blocked",))
        self.registry.tools["submit_design"] = replace(
            submission, ready=ready, handler=finish, description="按最近通过的试算提交完整整板修订，待复审。")
        self.registry.register(check)
        self.registry.register(stop)

    def context(self, memory):
        ctx = super().context(memory)
        if "design_progress" in ctx:
            ctx["design_progress"]["guidance"] = (
                "沿用件按当前 history 重新引用序号。替代件只可引用 inherited 以后的新匹配。"
                "试算通过才可提交整板，无法继续时报告具体阻塞。"
            )
        return ctx


def pin_map(part):
    return sorted((a["number"], a["name"], a["net"]) for a in part["pins"])


def reselect(folder, run, previous, out, *, profiles, send=None, cli=None, budget=None, stop=None):
    folder, run, previous, out = map(Path, (folder, run, previous, out))
    require(budget is None or type(budget) is int and budget > 0, "invalid_budget")
    binding, parent, events, report, decision = read_decision(folder, run, previous)
    require(send is not None or binding["mode"] == "live", "fixture_requires_replay")
    profiles = deepcopy(profiles)
    binding["profiles_sha256"] = fingerprint(profiles)
    task = ReselectionTask(folder, binding, parent, events, report, decision, profiles, cli, budget)
    require(task.binding["plan_sha256"] == binding["plan_sha256"], "changed_plan")
    out.mkdir(parents=True, exist_ok=False)
    store(out/"parent.json", binding)
    candidate = out/"candidate"
    result = run_design(task, candidate, send=send, stop=stop, initial=events)
    reason = result["stop_reason"]
    summary = dict(parent=binding, mode=result["mode"], calls=result["calls"], release=False, stop_reason=reason)
    if reason == "reselection_blocked":
        _, facts = read_history(folder, candidate)
        summary["blocker"] = facts[-1]["args"]["reason"]
    elif result["status"] == "candidate_submitted":
        raw, _, facts = read_candidate(folder, candidate)
        design = json.loads(raw)
        changes = [p for p in design["parts"] if p["ref"] in decision["refs"]]
        dc = replacement_dc(report["dc"]["inputs"], design, changes, profiles)
        revised = audit(folder, raw, facts, dc=dc)
        revised["parent_sha256"] = binding["design_sha256"]
        store(out/"review.json", revised)
        reason = "checks_passed" if revised["checks_passed"] else "pending_evidence"
        summary.update(design_sha256=revised["design_sha256"], review_sha256=fingerprint(revised),
                       status=revised["status"], stop_reason="review_rejected" if revised["errors"] else reason)
    store(out/"summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "run", "audit", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--profiles", type=Path, help="宿主提供的替代件直流参数；指定后启动原模型")
    args = parser.parse_args()
    try:
        if args.profiles is None:
            binding, _, _, report, decision = read_decision(args.inputs, args.run, args.audit)
            args.out.mkdir(parents=True, exist_ok=False)
            result = dict(parent=binding, refs=decision["refs"], limits=selection_limits(report),
                          calls=0, release=False)
            store(args.out/"limits.json", result)
        else:
            from .eda_cli import configured_profile, local_editor
            profile = configured_profile()
            require(profile is not None, "missing_local_editor")
            with local_editor(profile) as cli:
                result = reselect(args.inputs, args.run, args.audit, args.out,
                                  profiles=read_json(args.profiles), cli=cli)
    except (ValueError, OSError, TypeError, LookupError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

