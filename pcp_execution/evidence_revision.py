"""Explicit same-model revision after acquiring new component evidence."""
import argparse
from pathlib import Path
import json
from copy import deepcopy

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from . import catalog
from .agent_runtime import store
from .design import DesignTask, SYSTEM, identity, read_history, run_design
from .lamp_review import ohms
from .pin_review import require
from .revision import audit, read_candidate


def bind_profiles(design, profiles, sources, cases):
    """Bind host-rated parts by full identity. Never import model-supplied component ratings."""
    dc = dict(schema="pcp.dc.v1", design=fingerprint(design), models={},
              sources=deepcopy(sources), cases=deepcopy(cases))
    for part in design["parts"]:
        ref, code = part["ref"], part["lcsc_id"]
        if code in profiles:
            profile = profiles[code]
            require(profile["component"] == identity(part), ref+" profile mismatch")
            model = deepcopy(profile["model"])
        else:
            entry = catalog.lookup(identity(part), part["pins"])
            require(entry and entry.get("scope") == "catalog_only" and not entry["conflicts"],
                    ref+" missing profile")
            attrs = entry["attributes"]
            require(attrs["Category"] == "Resistors/Chip Resistor - Surface Mount"
                    and attrs["Power(Watts)"].endswith("mW")
                    and {p["number"] for p in part["pins"]} == {"1","2"}, ref+" unsupported profile")
            dc["sources"][code] = dict(kind="reference", component=identity(part), page=1,
                url=entry["url"], sha256=entry["sha256"], catalog_sha256=entry["sha256"],
                condition="Supplier resistance and rated power, without temperature derating.")
            model = dict(kind="resistor", pins=dict(a="1",b="2"), params=dict(
                resistance=[ohms(dict(value=attrs["Resistance"])),"ohm",code],
                power_max=[float(attrs["Power(Watts)"][:-2])/1000,"W",code]))
        if model["kind"] == "potentiometer":
            values = [c["result"] for c in design["calculations"]
                      if c["unit"] == "1" and c["refs"] == [ref]]
            require(len(values) == 1, ref+" missing unique trim setting")
            key = "trim_"+ref
            dc["sources"][key] = dict(kind="assumption", condition="Submitted nominal trim, not measured")
            model["params"]["fraction"] = [values[0],"1",key]
        dc["models"][ref] = model
    return dc


def revise_evidence(folder, run, out, dc, references, lookups=(), *, cli=None, send=None, resume=None):
    folder, run, out = map(Path, (folder, run, out))
    raw, source, events = read_candidate(folder, run)
    require(source["mode"] == "live" or send is not None, "fixture_requires_replay")
    report = audit(folder, raw, events, dc=dc)
    require(report["status"] == "HOLD" and "dc" in report and not report["submission_issues"],
            "invalid_parent")
    task = DesignTask(folder, cli=cli, model=source["model"])
    task.long_submission = True
    require(task.binding["plan_sha256"] == report["plan_sha256"], "changed_plan")
    for e in lookups:
        require(e["tool"] == "lookup_eda_component" and e["result"]["state"] == "matched"
                and e["scope"] == fingerprint(task.binding)
                and e["id"] == fingerprint({k:v for k,v in e.items() if k != "id"}), "invalid_evidence")
        events.append(e)
    origin = dict(parent_sha256=report["design_sha256"], review_sha256=fingerprint(report),
                  references_sha256=fingerprint(references), dc_sha256=report["dc_sha256"])
    if resume:
        previous, history = read_history(folder, resume/"candidate")
        earlier = read_json(resume/"parent.json")
        require(earlier["parent_sha256"] == origin["parent_sha256"]
                and earlier["dc_sha256"] == origin["dc_sha256"]
                and previous["mode"] == source["mode"] and previous["model"] == source["model"]
                and previous["status"] == "blocked" and history[:len(events)] == events
                and all(e["tool"] in task.batch_tools for e in history), "invalid_resume")
        last = resume/"candidate"/f"{previous['reused']+previous['calls']:02d}"
        response = read_json(last/"response.json")
        require(response["choices"][0]["finish_reason"] == "length", "invalid_resume")
        events = history
        origin.update(continued_from=fingerprint(previous), truncated_response=fingerprint(response))
        task.contract["continuation"] = "上次提交被截断。只沿用已核实的工具结果，简明重新提交完整稿，避免重复查库。"
    task.system = SYSTEM + """
当前是新增器件资料后的整板复审。parent 仅是本工单原模型的待核稿，不是正确答案。保留已满足的功能。
依据新增资料处理风险，必要时可换件、调整局部接线或增减无源件。仅选择有真实库记录的器件，
不得把第三方目录或附注当作已核实的厂家引脚证据。仅缺原厂手册、待实测与真正设计阻塞分别记录。
检查三档供电下的两种状态和调节误差。慢变信号要评估比较器反复翻转及反馈对两个方向的影响。
若用电位器，每个电位器单列一条 calculations，refs 仅该位号、unit 为 1，result 是从接地端起的标称比例。
不得声称试算为实测。查齐后一次提交完整修订，不抄录过期问题或过期计算。"""
    task.contract.update(origin=origin, parent=json.loads(raw), references=references,
                         pending=report["pending"], dc_pending=report.get("dc_pending", []),
                         trial_sources=dc["sources"])
    out.mkdir(parents=True, exist_ok=False)
    store(out/"parent.json", origin)
    store(out/"review.json", report)
    store(out/"references.json", references)
    result = run_design(task, out/"candidate", send=send, initial=events, progress=print)
    require((run/"design.json").read_bytes() == raw, "changed_candidate")
    return result


def main():
    from .eda_cli import configured_profile, local_editor

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "run", "dc", "out"):
        parser.add_argument("--"+name, required=True, type=Path)
    parser.add_argument("--references", type=Path, help="Supplemental source notes for this review")
    parser.add_argument("--lookup", type=Path, action="append", default=[], help="Approved lookup receipt")
    parser.add_argument("--resume", type=Path, help="Earlier revision directory with a truncated reply")
    args = parser.parse_args()
    profile = configured_profile()
    require(profile is not None, "missing_local_editor")
    with local_editor(profile) as cli:
        result = revise_evidence(args.inputs, args.run, args.out, read_json(args.dc),
                                 read_json(args.references) if args.references else {},
                                 [read_json(p) for p in args.lookup], cli=cli, resume=args.resume)
    print(result["stop_reason"], result["calls"], result["totals"])
    return 0 if result["status"] == "candidate_submitted" else 2


if __name__ == "__main__":
    raise SystemExit(main())
