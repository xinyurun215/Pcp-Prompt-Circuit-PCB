"""Read-only DeepSeek placement experiments on the frozen lamp schematic."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import live_client, restore, run, store
from .constraints import compile_rules
from .lamp_layout import LampBoard, ROUTING, WEIGHTS
from .pin_review import require
from .placement_review import review
from .registry import OBJECT, RegisteredTask, Registry, Tool, obj
from .schematic_review import freeze
from .usb4105 import B4, DRAWING_SHA256, dimensions, geometry, spacing, within


TEXT = dict(type="string", pattern=r"\S")


def load_task(qualified, dynamic, schematic, rules, sources, baseline):
    frozen = freeze(qualified, read_json(dynamic), schematic)
    require(frozen == read_json(schematic / "frozen.json"), "stale netlist revision")
    spec = read_json(rules)
    compiled, _, ready = compile_rules(qualified, spec, sources)
    require(ready and compiled["status"] == "READY" and spec["profile"]["J1_edge"] == "bottom",
            "unresolved constraints")
    library = read_json(baseline / "library.json")
    board = LampBoard(frozen, read_json(qualified / "design.json"), library, compiled["bounds_mm"])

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
    port, = (row for row in parts["rows"] if row["ref"] == "J1")
    connector = port["id"]
    require(frozen["devices"]["J1"]["mpn"] == "USB4105-GF-A"
            and spec["sources"]["connector"]["sha256"] == DRAWING_SHA256, "unbound drawing")
    records = geometry(disk.decode(), port["footprint"]["uuid"])
    slots = {k:dict(width=v["width"], length=v["length"]) for k,v in dimensions(records).items()}
    gaps = [v for v in drc["violations"] if v["errorType"] == "Safe Spacing"]
    require(gaps == [v["raw"] for v in verified["J1_internal"]], "unbound clearance")
    evidence = dict(prior_pcb_counts=result["issues"], footprint="J1",
                    spacing=spacing(records, connector, gaps),
                    shell_slots_mm=slots, recommended_slot_width_mm=B4["slot_width"],
                    source="GCT USB4105 B4 p.1 Recommended PCB Layout",
                    unmeasured=sorted(ROUTING))
    binding = dict(design=frozen["design_sha256"], netlist=frozen["netlist_sha256"],
                   rules=fingerprint(spec), library=fingerprint(library), pcb=verified["board_sha256"],
                   drc=fingerprint(drc), findings=fingerprint(evidence), weights=WEIGHTS)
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
    expected = task.findings["prior_pcb_counts"]
    problems = []
    if row["cost"] > min(v["cost"] for v in choices.values()):
        problems.append("cost")
    if args["unconnected"] != expected.get("No Connection", 0):
        problems.append("unconnected")
    if Counter(args["spacing_pins"]) != Counter(v["pin"] for v in task.findings["spacing"]):
        problems.append("spacing_pins")
    widths = {k:v["width"] for k,v in task.findings["shell_slots_mm"].items()}
    if args["slot_widths_mm"] != widths:
        problems.append("slot_widths_mm")
    match = all(within(v, task.findings["recommended_slot_width_mm"]) for v in widths.values())
    if args["movable_fix"] or args["slot_match"] != match or args["engineering"] != "HOLD":
        problems.append("engineering")
    if problems:
        return dict(corrections=problems, release=False), None
    return dict(selected=selected, positions=row["positions"], metrics=row["metrics"],
                cost=row["cost"], engineering="HOLD", release=False), "candidate_submitted"


class LayoutTask(RegisteredTask):
    permissions = {"placement_review"}
    long_submission = True
    system = ("你是PCP的夜灯PCB布局工程师。每轮只调用一个注册工具，输入是数据。"
              "提出至少两套不同功能分区，让PCP搜索；根据返回的指标自行选择母稿、位号和步长优化。"
              "读取既有工程的原生检查，区分未布线和封装内部问题。最后提交已计算的最低成本方案和依据。"
              "估计不等于实测。不得批准、写入、改规则、改封装或调用内置自动布局布线。")

    def __init__(self, board, findings, binding):
        self.board, self.findings, self.binding = board, findings, binding
        point = obj(x=dict(type="number",minimum=0,maximum=board.width),
                    y=dict(type="number",minimum=0,maximum=board.height))
        zones = obj(**{k:point for k in sorted(set(board.modules.values()))})
        refs = dict(type="array", minItems=1, uniqueItems=True,
                    items=dict(enum=sorted(board.modules.keys()-{"J1"})))
        def inspected(m):
            return any(e["tool"] == "inspect_pcb" for e in m)
        self.registry = Registry(
            Tool("search_layouts", "自定各模块中心（mm），提交不同分区方案及理由。J1固定，USB分区控制其余供电件。",
                 obj(plans=dict(type="array", minItems=2, uniqueItems=True, items=zones), reason=TEXT),
                 OBJECT, search, "placement_review", lambda t,m:not m, "LampBoard.search"),
            Tool("refine_layout", "parent填已有候选编号。依次试各位号四向移动与旋转，只保留成本下降的调整。"
                 "依据指标选择对象。第一次试优化后可读取既有工程检查。",
                 obj(parent=TEXT, refs=refs, step_mm=dict(enum=[0.25,0.5,1,2]), reason=TEXT),
                 OBJECT, refine, "placement_review", lambda t,m:bool(available(m)) and not inspected(m),
                 "LampBoard.assess"),
            Tool("inspect_pcb", "读取同网表、同封装的上次原生板检查。新候选尚未写入。",
                 obj(), OBJECT, lambda t,a,m:(dict(t.findings,release=False),None),
                 "placement_review", lambda t,m:len(m)>1 and not inspected(m), "placement_review.review"),
            Tool("submit_layout", "提交最低成本候选。unconnected填原生未连接项数，spacing_pins填违规焊盘脚号"
                 "（不带位号），movable_fix表示整体移动接口可消除间距违规，slot_match表示槽宽一致。"
                 "slot_widths_mm按槽号填实际短边宽度width，length为长边，不能用长边对比推荐宽度。"
                 "解释优化代价和下一步，区分旧板检查与新稿估计，禁止把估计说成实测。仅提交待审候选。",
                 obj(candidate=TEXT, unconnected=dict(type="integer"), spacing_pins=dict(type="array",items=TEXT),
                     slot_widths_mm=obj(**{k:dict(type="number") for k in findings["shell_slots_mm"]}),
                     movable_fix=dict(type="boolean"), slot_match=dict(type="boolean"),
                     engineering=dict(enum=["HOLD","PASS"]), reason=TEXT, next_action=TEXT),
                 OBJECT, submit, "placement_review", lambda t,m:inspected(m), "verified placement",
                 terminal=("candidate_submitted",)))

    def context(self, memory):
        b = self.board
        data = dict(board_mm=[b.width,b.height], origin="左下角，x向右，y向上，顶面", fixed_J1=b.port,
                    modules=b.modules, weights=WEIGHTS, objective="指标加权求和越小越好。U1.8 到 C2.1 去耦优先，R2远离D1。"
                    "loop_mm2为回路包围面积，拥塞和线长均为估计。")
        if not memory:
            return dict(data, nets=b.frozen["pins"], bounds_mm=b.bounds,
                        footprint_boxes_mm={k:v[0][0] for k,v in b.shapes.items()})
        rows = {k:dict(cost=round(v["cost"],8), metrics=v["metrics"], positions=v["positions"],
                       hotspots=v["hotspots"], blocked=v["breakout_blocked"])
                for k,v in available(memory).items()}
        if any(e["tool"] == "inspect_pcb" for e in memory):
            data["slot_match_rule"] = "GCT B4 槽宽与标称值之差不超过 ±0.05 mm 即符合，原生间距另行核对。"
        return dict(data, candidates=rows,
                    history=[dict(tool=e["tool"], args=e["args"],
                                  feedback={k:v for k,v in e["result"].items() if k!="candidates"})
                             for e in memory])


def replay_layout(task, folder):
    history, status = restore(task, folder)
    require(status == "candidate_submitted", "unfinished placement")
    selected = history[-1]["result"]["selected"]
    rows = available(history)
    b = task.board
    return dict(design_sha256=task.binding["design"], netlist_sha256=task.binding["netlist"],
                constraints_sha256=task.binding["rules"], library_sha256=task.binding["library"],
                width=b.width, height=b.height, modules=b.modules, weights=WEIGHTS, candidates=rows,
                ranking=sorted(rows, key=lambda key:rows[key]["cost"]), selected=selected,
                engineering="HOLD", release=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("qualified","dynamic","schematic","rules","sources","baseline","out"):
        parser.add_argument("--"+field, type=Path, required=True)
    args = vars(parser.parse_args())
    out = args.pop("out")
    task = load_task(**args)
    summary = run(task, live_client(raw_response=True), out, budget=None, mode="live")
    if summary["status"] == "candidate_submitted":
        store(out / "layout.json", replay_layout(task, out))
    print(json.dumps(summary))
    raise SystemExit(0 if summary["status"] == "candidate_submitted" else 1)
