"""Reselect one USB input capacitor from the verified BOM and re-audit a new candidate."""
import argparse
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import shutil

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import store
from .controller import SCHEMA, USB_INPUT_LIMIT_F
from .design import DesignTask, identity, run_design
from .pin_review import require
from .registry import Registry
from .revision import audit, read_candidate


def options(parent, params, report):
    """Only supported, same-package ceramic parts with independent rating evidence."""
    review = report.get("controller", {})
    require(params["schema"] == SCHEMA and report["status"] == "HOLD"
            and set(review.get("pending", {})) == {"inrush"} and not report["errors"]
            and not report["pending"] and not report["unmapped"] and not report["submission_issues"]
            and not report["design_blockers"], "not an isolated USB input hold")
    models = params["models"]
    inputs = [ref for ref, m in models.items() if m["kind"] == "capacitor"
              and set(m["pins"].values()) == {"vin","gnd"}]
    require(len(inputs) == 1, "expected one direct input capacitor")
    target = inputs[0]
    parts = {p["ref"]:p for p in parent["parts"]}
    old = parts[target]
    require(review["sources"][target]["attributes"]["technology"] == "ceramic",
            "unsupported input technology")
    choices = {}
    for ref, part in parts.items():
        if models[ref]["kind"] != "capacitor" or part["package"] != old["package"]:
            continue
        source = review["sources"][ref]
        attrs = source["attributes"]
        upper = attrs["F"] * (1 + attrs["tolerance"])
        if (source["method"] == "catalog" and attrs["technology"] == "ceramic"
                and attrs["V"] >= params["conditions"]["max_V"] and upper <= USB_INPUT_LIMIT_F
                and part["lcsc_id"] != old["lcsc_id"]):
            choices[part["lcsc_id"]] = dict(**identity(part), value=part["value"],
                                            library=part["library"], upper_F=upper, rating_V=attrs["V"])
    require(choices, "no verified same-package alternative")
    return target, choices


def rebind(parent, candidate, params, target, choices):
    """Never derive the expected wiring or operating conditions from the revision."""
    old = {p["ref"]:p for p in parent["parts"]}
    new = {p["ref"]:p for p in candidate["parts"]}
    require(old.keys() == new.keys() and len(new) == len(candidate["parts"]), "candidate_mismatch")
    for ref, part in new.items():
        before = old[ref]
        require(part["modules"] == before["modules"] and
                sorted(part["pins"],key=lambda p:p["number"]) ==
                sorted(before["pins"],key=lambda p:p["number"]), "invalid_wiring")
        permitted = choices.get(part["lcsc_id"]) if ref == target else before
        require(permitted and identity(part) == identity(permitted) and part["value"] == permitted["value"]
                and part["library"] == permitted["library"], "candidate_mismatch")
    updated = deepcopy(params)
    updated["design"] = fingerprint(candidate)
    updated["models"][target]["code"] = new[target]["lcsc_id"]
    return updated


def revise_input(folder, run, out, *, send=None):
    raw, summary, events = read_candidate(folder, run)
    require(summary["mode"] == "live" or send is not None, "fixture_requires_replay")
    params = read_json(run / "parameters.json")
    evidence = run / "controller-evidence"
    parent = read_json(run / "design.json")
    before = audit(folder, raw, events, dc=params, source_dir=evidence)
    target, choices = options(parent, params, before)
    task = DesignTask(folder, model=summary["model"])
    task.contract["revision"] = dict(
        parent=parent, parent_sha256=before["design_sha256"], review_sha256=fingerprint(before),
        target=target, choices=choices, conditions=params["conditions"],
        usb_input=before["controller"]["usb_input"],
        guidance="只修订 target 的输入电容。自主从 choices 中选择兼顾输入储能、容差和降额的同封装器件，优先保留较大可用容量。"
        "按 USB Type-C R2.0 第142页，未进入 Attached.SNK 时端口电容上限 10µF。分别说明直连电容上限、"
        "稳压后电容和实际启动浪涌测试，不宣称已实测。更新关联说明、计算、测试与风险，检查所有旧值引用。"
        "保持所有位号、物理脚号、脚名、方向、网络、模块和其他物料、值与库序号逐字不变。"
        "沿用父稿已查证的库记录，sources 不得新增未注册资料。用 submit_design 完整提交。")
    submit = task.registry.tools["submit_design"]

    def checked(task, args, memory):
        rebind(parent,args,params,target,choices)
        return submit.handler(task,args,memory)

    task.registry = Registry(replace(submit, handler=checked))
    attempt = run_design(task, out, initial=events, send=send)
    store(out / "parent.json", dict(run=run.name, design_sha256=before["design_sha256"],
                                   review_sha256=fingerprint(before), summary_sha256=fingerprint(summary)))
    store(out / "parent-review.json", before)
    require(attempt["status"] == "candidate_submitted", attempt["stop_reason"])
    data, _, facts = read_candidate(folder, out)
    require(read_candidate(folder,run)[0] == raw and facts == events, "changed_candidate")
    updated = rebind(parent, read_json(out/"design.json"), params, target, choices)
    dest = out / "controller-evidence"
    dest.mkdir()
    for path in evidence.iterdir():
        if path.is_file() and not path.is_symlink() and path.suffix in (".bin",".json",".pdf"):
            shutil.copyfile(path, dest/path.name)
    store(out / "parameters.json", updated)
    after = audit(folder, data, facts, dc=updated, source_dir=dest)
    store(out / "review.json", after)
    return after


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs","run","out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = parser.parse_args()
    result = revise_input(args.inputs,args.run,args.out)
    print(result["design_sha256"],result["status"],"release=False")
