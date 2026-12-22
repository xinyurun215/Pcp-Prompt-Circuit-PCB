"""Model-directed routing of the accepted P2 lamp copy, with no editor permissions."""

import argparse
from collections import Counter
from hashlib import sha256
from itertools import permutations
from pathlib import Path

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import live_client, restore, run, store
from .constraints import compile_rules
from .lamp_routing import terminals, route
from .pin_review import require
from .placement_review import review
from .registry import OBJECT, RegisteredTask, Registry, Tool, obj
from .schematic_review import freeze


TEXT = dict(type="string", pattern=r"\S")


def load_task(qualified, dynamic, schematic, rules, sources, placement):
    frozen = freeze(qualified, read_json(dynamic), schematic)
    layout = read_json(placement / "layout.json")
    spec = read_json(rules)
    report, _, ready = compile_rules(qualified, spec, sources)
    verified = read_json(placement / "verified.json")
    require(frozen == read_json(schematic / "frozen.json") and ready and report["status"] == "READY"
            and layout["constraints_sha256"] == fingerprint(spec)
            and verified["placement_passed"] and verified["layout_sha256"] ==
            sha256((placement / "layout.json").read_bytes()).hexdigest(), "stale placement")
    folder = placement / "reopen"
    project = read_json(folder / "project.json")
    pcb = project["pcbs"][0]["uuid"]
    disk = (placement / project["name"] / "pcb/PCB1.epcb2").read_bytes()
    require(sha256(disk).hexdigest() == verified["board_sha256"], "changed P2 source")
    parts = read_json(folder / "parts.json")
    check = review(layout, layout["selected"], read_json(schematic / "netlist.json"), frozen, pcb,
                   disk.decode(), (folder / "doc.txt").read_text(encoding="utf8"),
                   parts, read_json(folder / "drc.json"))
    require(check["issues"] == verified["issues"] == {"No Connection": 51}
            and "connector_sha256" in layout and (layout["width"], layout["height"]) == (40, 30),
            "unexpected lamp input")
    binding = dict(pcb=verified["board_sha256"], layout=verified["layout_sha256"],
                   netlist=frozen["netlist_sha256"], constraints=fingerprint(spec))
    pads, holes = terminals(disk.decode(), pcb, parts, frozen["pins"])
    return RoutingTask(pads, holes, binding)


def score(result):
    metrics = result["metrics"].values()
    return [len(result["failed"]), sum(v[0] != "GND" for v in result["vias"]),
            round(sum(m["bottom_mm"] for m in metrics), 4), len(result["vias"]),
            round(sum(m["mm"] for m in metrics), 4), len(result["lines"])]


def trial(task, strategy):
    result = route(task.pads, task.holes, strategy)
    return dict(strategy=strategy, score=score(result), route=result)


def reroute(task, args, memory):
    original = memory[0]["result"]["strategy"]
    order = args["order"]
    require(sorted(order) == sorted(original["order"]), "net mismatch")
    trials = []
    for perm in permutations(args["reorder"]):
        it = iter(perm)
        edited = [next(it) if n in perm else n for n in order]
        strategy = dict(original, order=edited, via_cost_mm=args["via_cost_mm"])
        trials.append(trial(task, strategy))
    best = min(trials, key=lambda t:t["score"])
    return dict(best, attempts=[dict(order=t["strategy"]["order"], score=t["score"]) for t in trials]), None


def submit(task, args, memory):
    best = min(range(2), key=lambda i:memory[i]["result"]["score"])
    result = memory[best]["result"]
    if result["route"]["failed"]:
        return dict(failed=result["route"]["failed"], release=False), "HOLD"
    if args["selected"] != best:
        return dict(expected=best, release=False), None
    return dict(selected=best, route_sha256=fingerprint(result["route"]), release=False), "candidate_submitted"


class RoutingTask(RegisteredTask):
    permissions = {"routing"}
    long_submission = True
    system = ("你负责双层光敏夜灯自主布线策略，每轮仅调用一个工具。先分类、定线宽与全网顺序，再根据失败、绕行和"
              "底层割裂情况调整顺序、换层代价，选择三个互相阻挡的网做拆线重布，最后按score字典序最小提交，"
              "平分取首稿。说明关键回路、参考平面、回流、阻抗和等长适用性、剩余风险。不得审批、写板或放行。")

    def __init__(self, pads, holes, binding):
        self.pads, self.holes, self.binding = pads, holes, binding
        counts = Counter(p["net"] for p in pads.values())
        names = sorted(n for n in counts if counts[n] > 1)
        order = dict(type="array", items=dict(enum=names), uniqueItems=True,
                     minItems=len(names), maxItems=len(names))
        nets = obj(**{n:obj(role=TEXT, width_mm=dict(enum=[.25,.3] if n in ("GND","+5V") else [.2,.25,.3]))
                      for n in names})
        cost = dict(enum=[4, 8, 12])
        self.registry = Registry(
            Tool("route_board", "全网策略，order为先后顺序，via_cost_mm为信号换层等效长度惩罚。"
                 "地线就近接底层平面，其他网络优先顶层，可自动换层。", obj(order=order, nets=nets,
                 via_cost_mm=cost, reason=TEXT), OBJECT, lambda t,a,m:(trial(t,a), None),
                 "routing", lambda t,m:not m, "lamp_routing.route"),
            Tool("rip_up", "给出新全网顺序，选三个网络在各自顺序位置上穷举排列，重布后保留最优。",
                 obj(order=order, reorder=dict(order, minItems=3, maxItems=3), via_cost_mm=cost, reason=TEXT),
                 OBJECT, reroute, "routing", lambda t,m:len(m)==1, "routing_agent.reroute"),
            Tool("submit_route", "按指标选首稿0或修订1。解释异常与尚待重开验证的项目。",
                 obj(selected=dict(enum=[0,1]), analysis=TEXT), OBJECT, submit,
                 "routing", lambda t,m:len(m)>=2, "routing_agent.submit", terminal=("HOLD","candidate_submitted")))

    def context(self, memory):
        return dict(board="40×30 mm, 1 oz, 5V, J1仅供电，NC独立。顶面器件，底面GND铺铜。"
                    "U1=TLV9022DR，优先U1.8-C2.1，避免输入输出无隔离并行。0.05mm网格，过孔0.3/0.6mm。"
                    "引擎禁止U1输入输出平行投影。若CC配置线需换层，重点考虑与电源线的逃线竞争。所有分支均由引擎选路径，不要假定方向；简短作答。",
                    score="未完成分支数、非地过孔数、底层走线mm、总过孔、总长mm、线段数，依次最小化。",
                    pads_mm={k:[v["net"],round(v["x"],3),round(v["y"],3)] for k,v in self.pads.items()},
                    trials=[dict(index=i, strategy=e["result"]["strategy"], score=e["result"]["score"],
                                 failed=e["result"]["route"]["failed"], metrics=e["result"]["route"]["metrics"])
                            for i,e in enumerate(memory[:2])], feedback=[e["result"] for e in memory[2:]])


def replay_route(task, folder):
    history, status = restore(task, folder)
    require(status == "candidate_submitted", "unfinished routing")
    result = history[history[-1]["result"]["selected"]]["result"]
    return dict(binding=task.binding, strategy=result["strategy"], **result["route"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("qualified","dynamic","schematic","rules","sources","placement","out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = vars(parser.parse_args())
    out = args.pop("out")
    task = load_task(**args)
    summary = run(task, live_client(raw_response=True), out, budget=None, mode="live")
    print(summary)
    if summary["status"] == "candidate_submitted":
        store(out / "route.json", replay_route(task, out))
    else:
        raise SystemExit(1)
