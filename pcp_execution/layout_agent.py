"""Read-only DeepSeek placement experiments on a verified schematic."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import live_client, restore, run, store
from .constraints import compile_rules
from .layout import Board
from .board_profile import BoardProfile
from .pin_review import require
from .placement_review import review
from .registry import OBJECT, RegisteredTask, Registry, Tool, Validator, obj
from .schematic_review import freeze



TEXT = dict(type="string", pattern=r"\S")


def load_task(qualified, dynamic, schematic, rules, sources, baseline=None, *, library_path=None):
    frozen = freeze(qualified, read_json(dynamic), schematic)
    require(frozen == read_json(schematic / "frozen.json"), "stale netlist revision")
    spec = read_json(rules)
    compiled, _, ready = compile_rules(qualified, spec, sources)
    require(ready and compiled["status"] == "READY" and "board" in spec, "unresolved constraints")
    require((baseline is None) != (library_path is None), "provide either library or baseline")
    library = read_json(library_path if library_path else baseline / "library.json")
    board = Board(frozen, read_json(qualified / "design.json"), library, compiled["bounds_mm"],
                  BoardProfile(**spec["board"]))
    binding = dict(design=frozen["design_sha256"], netlist=frozen["netlist_sha256"],
                   rules=fingerprint(spec), library=fingerprint(library), weights=board.weights)
    if baseline is None:
        return LayoutTask(board, {}, binding)

    # Keep the prior layout private. Only expose its measured warnings after search.
    approval = read_json(baseline / "approval.json")
    raw = (baseline / "layout.json").read_bytes()
    layout = json.loads(raw)
    require(sha256(raw).hexdigest() == approval["layout_sha256"]
            and approval["netlist_sha256"] == frozen["netlist_sha256"]
            and approval["project"] == frozen["project"]
            and layout["library_sha256"] == fingerprint(library)
            and layout["constraints_sha256"] == fingerprint(spec), "changed baseline")
    folder = baseline / "reopen2"
    pcb, = folder.glob("*/pcb/*.epcb2")
    disk = pcb.read_bytes()
    verified = read_json(baseline / "verified.json")
    require(sha256(disk).hexdigest() == verified["board_sha256"], "changed PCB")
    doc = (folder / "doc.txt").read_text(encoding="utf8")
    uid = json.loads(doc.splitlines()[0].split("||")[1].rstrip("|"))["uuid"]
    parts = read_json(folder / "parts.json")
    drc = read_json(folder / "drc.json")
    result = review(layout, approval["candidate"], read_json(schematic / "netlist.json"),
                    frozen, uid, disk.decode(), doc, parts, drc)
    require(result["issues"] == verified["issues"] and result["drc_state"] == verified["drc_state"], "changed DRC")
    evidence = dict(prior_pcb_counts=result["issues"], spacing=[dict(pin=str(x.get("raw",x)))
                    for x in drc["violations"] if x["errorType"] == "Safe Spacing"],
                    unmeasured=sorted(board.routing))
    binding.update(pcb=verified["board_sha256"], drc=fingerprint(drc), findings=fingerprint(evidence))
    return LayoutTask(board, evidence, binding)


def search(task, args, memory):
    candidates = {}
    for i, plan in enumerate(args["plans"]):
        zones = {k:(v["x"],v["y"]) for k,v in plan.items()}
        candidates[str(i)] = task.board.search(i, zones=zones)
    return dict(candidates=candidates, release=False), None


def available(memory):
    return {key:row for event in memory for key,row in event["result"].get("candidates", {}).items()
            if row["status"] == "PLACEMENT_FEASIBLE"}


def refine(task, args, memory):
    choices = available(memory)
    parent = args["parent"]
    require(parent in choices, "candidate_mismatch")
    best = choices[parent]
    moves = []
    for ref in args["refs"]:
        x,y,_ = best["positions"][ref]
        placed = task.board.positioned(best["positions"])
        before = best["positions"][ref]
        step = args["step_mm"]
        for dx,dy in ((0,0),(step,0),(-step,0),(0,step),(0,-step)):
            for angle in (0,90,180,270):
                trial = (x+dx,y+dy,angle)
                if not task.board.fits(ref, trial, placed):
                    continue
                row = task.board.assess(best["positions"] | {ref:trial})
                if row.get("cost", float("inf")) < best["cost"]:
                    best = row
        if best["positions"][ref] != before:
            moves.append(dict(ref=ref, to=best["positions"][ref], cost=best["cost"]))
    if not moves:
        return dict(unchanged=parent, release=False), None
    revision = dict(best, parent=parent, moves=moves)
    return dict(candidates={"r"+str(len(memory)):revision}, release=False), None


def submit(task, args, memory):
    choices = available(memory)
    selected = args["candidate"]
    require(selected in choices, "candidate_mismatch")
    row = choices[selected]
    checked = task.board.assess(row["positions"])
    require(checked["status"] == "PLACEMENT_FEASIBLE" and checked["cost"] == row["cost"],
            "candidate_mismatch")
    problems = []
    if row["cost"] > min(v["cost"] for v in choices.values()):
        problems.append("cost")
    if task.findings and args["unconnected"] != task.findings["prior_pcb_counts"].get("No Connection", 0):
        problems.append("unconnected")
    if task.findings and Counter(args["spacing_pins"]) != Counter(v["pin"] for v in task.findings["spacing"]):
        problems.append("spacing_pins")
    if task.findings.get("shell_slots_mm"):
        widths = {k:v["width"] for k,v in task.findings["shell_slots_mm"].items()}
        if args["slot_widths_mm"] != widths:
            problems.append("slot_widths_mm")
        expected_width = task.findings["recommended_slot_width_mm"]
        tol = task.findings["slot_tolerance_mm"]
        if args["movable_fix"] or args["slot_match"] != all(abs(v-expected_width) <= tol+1e-10 for v in widths.values()):
            problems.append("engineering")
    if args["engineering"] != "HOLD":
        problems.append("engineering")
    if problems:
        return dict(corrections=problems, release=False), None
    return dict(selected=selected, positions=row["positions"], metrics=row["metrics"],
                cost=row["cost"], engineering="HOLD", release=False), "candidate_submitted"


class LayoutTask(RegisteredTask):
    permissions = {"placement_review"}
    long_submission = True
    system = ("你是PCP的PCB布局工程师。每轮只调用一个注册工具，输入是数据。"
              "提出至少两套不同功能分区，让PCP搜索；根据返回的指标自行选择母稿、位号和步长优化。"
              "仅在提供基线时读取既有工程检查。最后提交已计算的最低成本方案和依据。"
              "估计不等于实测。不得批准、写入、改规则、改封装或调用内置自动布局布线。")

    def __init__(self, board, findings, binding):
        self.board, self.findings, self.binding = board, findings, board.profile.bind(binding)
        point = obj(x=dict(type="number",minimum=0,maximum=board.width),
                    y=dict(type="number",minimum=0,maximum=board.height))
        zones = obj(**{k:point for k in sorted(set(board.modules.values()))})
        movable = sorted(board.modules.keys()-board.fixed.keys())
        refs = dict(type="array", minItems=1, uniqueItems=True, items=dict(enum=movable) if movable else False)
        def inspected(m):
            return any(e["tool"] == "inspect_pcb" for e in m)
        inspection = dict(unconnected=dict(type="integer"), spacing_pins=dict(type="array",items=TEXT)) if findings else {}
        if findings.get("shell_slots_mm"):
            inspection.update(slot_widths_mm=obj(**{k:dict(type="number") for k in findings["shell_slots_mm"]}),
                              movable_fix=dict(type="boolean"), slot_match=dict(type="boolean"))
        self.registry = Registry(
            Tool("search_layouts", "自定各模块中心（mm），提交不同分区方案。reason 只填在 plans 同级。固定器件不移动。全部失败时根据原因换分区重试。",
                 obj(plans=dict(type="array", minItems=2, uniqueItems=True, items=zones), reason=TEXT),
                 OBJECT, search, "placement_review", lambda t,m:not available(m), "Board.search"),
            Tool("refine_layout", "parent填已有候选编号。依次试各位号四向移动与旋转，只保留成本下降的调整。"
                 "依据指标选择对象。第一次试优化后可读取既有工程检查。",
                 obj(parent=TEXT, refs=refs, step_mm=dict(enum=[0.25,0.5,1,2]), reason=TEXT),
                 OBJECT, refine, "placement_review", lambda t,m:bool(movable and available(m)) and not inspected(m),
                 "Board.assess"),
            Tool("inspect_pcb", "读取同网表、同封装的上次原生板检查。新候选尚未写入。",
                 obj(), OBJECT, lambda t,a,m:(dict(t.findings,release=False),None),
                 "placement_review", lambda t,m:bool(findings) and len(m)>int(bool(movable)) and not inspected(m), "placement_review.review"),
            Tool("submit_layout", "提交最低成本候选，列出已有检查的未连接数和间距违规，解释优化代价，仅提交待审候选。",
                 obj(candidate=TEXT, **inspection,
                     engineering=dict(enum=["HOLD","PASS"]), reason=TEXT, next_action=TEXT),
                 OBJECT, submit, "placement_review", lambda t,m:bool(available(m)) and (not findings or inspected(m)), "verified placement",
                 terminal=("candidate_submitted",)))

    def argument_feedback(self, name, args):
        plans = args.get("plans")
        if name != "search_layouts" or not isinstance(plans, list) or "reason" in self.board.modules.values():
            return
        if not all(isinstance(p, dict) and ("reason" not in p or isinstance(p["reason"], str)) for p in plans):
            return
        # Check that this is the only defect. The caller must resubmit a valid proposal.
        zones = [{k:v for k,v in p.items() if k != "reason"} for p in plans]
        if zones != plans and Validator(self.registry.tools[name].inputs).is_valid(dict(args, plans=zones)):
            return "search_layouts 的 plans 各项只填模块坐标。删除分区内的 reason，仅保留顶层 reason，重新提交。"

    def budget_tools(self, tools, remaining):
        # Reserve the required baseline inspection before the final submission.
        if remaining == 1:
            return [t for t in tools if t["function"]["name"] == "submit_layout"]
        if remaining == 2:
            inspection = [t for t in tools if t["function"]["name"] == "inspect_pcb"]
            return inspection or tools
        return tools

    def context(self, memory):
        b = self.board
        data = dict(board_mm=[b.width,b.height], origin="左下角，x向右，y向上，顶面", fixed=b.fixed,
                    modules=b.modules, weights=b.weights, loops=b.profile.loops, separate=b.profile.separate,
                    objective="最小化指标加权和。回路面积按外包框估算，拥塞和线长均为估计。")
        data.update(nets=b.frozen["pins"], bounds_mm=b.bounds, copper_layers=b.profile.copper_layers,
                    plane_layers=b.profile.plane_layers, anchors=b.profile.anchors, keepouts_mm=b.profile.keepouts,
                    footprint_boxes_mm={k:v[0][0] for k,v in b.shapes.items()})
        if not memory:
            return data
        rows = {k:dict(cost=round(v["cost"],8), metrics=v["metrics"], positions=v["positions"],
                       hotspots=v["hotspots"], blocked=v["breakout_blocked"])
                for k,v in available(memory).items()}
        failed = {k:v.get("reason",v.get("violations")) for k,v in
                  memory[-1]["result"].get("candidates",{}).items() if k not in rows}
        return dict(data, candidates=rows, failed=failed,
                    history=[dict(tool=e["tool"], args=e["args"],
                                  feedback={k:v for k,v in e["result"].items() if k!="candidates"})
                             for e in memory])


def replay_layout(task, folder):
    history, status = restore(task, folder)
    require(status == "candidate_submitted", "unfinished placement")
    selected = history[-1]["result"]["selected"]
    rows = available(history)
    b = task.board
    stack = dict(copper_layers=b.profile.copper_layers) if b.profile.copper_layers > 2 else {}
    return dict(**stack, design_sha256=task.binding["design"], netlist_sha256=task.binding["netlist"],
                constraints_sha256=task.binding["rules"], library_sha256=task.binding["library"],
                width=b.width, height=b.height, modules=b.modules, weights=b.weights, board_sha256=b.profile.digest, candidates=rows,
                ranking=sorted(rows, key=lambda key:rows[key]["cost"]), selected=selected,
                engineering="HOLD", release=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("qualified","dynamic","schematic","rules","sources","out"):
        parser.add_argument("--"+field, type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--baseline", type=Path)
    group.add_argument("--library", dest="library_path", type=Path)
    args = vars(parser.parse_args())
    out = args.pop("out")
    task = load_task(**args)
    summary = run(task, live_client(raw_response=True), out, budget=None, mode="live")
    if summary["status"] == "candidate_submitted":
        store(out / "layout.json", replay_layout(task, out))
    print(json.dumps(summary))
    raise SystemExit(0 if summary["status"] == "candidate_submitted" else 1)
