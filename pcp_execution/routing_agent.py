"""Model-directed routing of a verified placement, with no editor permissions."""

import argparse
from collections import Counter
from hashlib import sha256
from math import ceil
from pathlib import Path
import re

from shapely import LineString, MultiPoint, Point, box, union_all

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import live_client, restore, run, store
from .constraints import compile_rules
from .routing import _route, obstacles, parallel_exclusions, terminals, trapped, route
from .board_profile import BoardProfile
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
    profile = BoardProfile(**spec["board"])
    require(check["issues"] == verified["issues"] and set(check["issues"]) <= {"No Connection"}
            and layout.get("copper_layers",2) == profile.copper_layers
            and [layout["width"],layout["height"]] == list(profile.size_mm)
            and layout["board_sha256"] == profile.digest, "unexpected placement input")
    binding = dict(pcb=verified["board_sha256"], layout=verified["layout_sha256"],
                   netlist=frozen["netlist_sha256"], constraints=fingerprint(spec))
    pads, holes = terminals(disk.decode(), pcb, parts, frozen["pins"])
    return RoutingTask(pads, holes, binding, profile)


def score(result, plane):
    metrics = result["metrics"].values()
    return [len(result["failed"]), sum(v[0] != plane for v in result["vias"]),
            round(sum(m["bottom_mm"] for m in metrics), 4), len(result["vias"]),
            round(sum(m["mm"] for m in metrics), 4), len(result["lines"])]


def trial(task, strategy):
    result = route(task.pads, task.holes, strategy, task.profile)
    return dict(strategy=strategy, score=score(result, task.profile.plane), route=result)


def protected_nets(task, strategy):
    p = task.profile
    protected = {p.plane, *p.priority, *(net for net,_,_ in p.paths.values())}
    protected.update(task.pads[k]["net"] for channel in p.usb_channels for k in channel)
    for n, spec in strategy["nets"].items():
        if re.search(r"时钟|锁存|电源|供电|接地|参考地|地平面|clock|latch|power|supply|ground|"
                     r"clk|gnd|vcc|vdd|vss|vbus|(?:^|\W)v\d+(?:\W|$)", n+" "+spec["role"], re.I):
            protected.add(n)
    return protected


def blockers(task, base, net, width):
    """Find copper bordering a trapped pad, including routes laid after the initial blockage."""
    p = task.profile
    lines, vias = base["lines"], base["vias"]
    blocked, drill = obstacles(task.pads,task.holes,lines,vias,net,width,p)
    forbidden = parallel_exclusions(lines,net,p)
    nodes = [(0,round(v["x"]*20),round(v["y"]*20)) for v in task.pads.values() if v["net"] == net]
    region = set()
    for node in nodes:
        if node[1:] not in region:
            region.update(trapped(node,nodes,blocked,drill,forbidden))
    if region:
        area = MultiPoint([(x/20,y/20) for x,y in region])
    else:
        # A pad can reach a barrel while its bottom exit is blocked.
        lands = [box(*v["bounds"]) for v in task.pads.values() if v["net"] == net]
        lands.extend(Point(x,y).buffer(d/2) for n,x,y,_,d in vias if n == net)
        area = union_all(lands)
    def reach(n):
        gap = max(p.gap_mm,p.sensitive_gap_mm) if p.paired(net,n) else p.gap_mm
        return gap+.025+max(width/2+.05*2**.5,p.via_mm[1]/2)
    hits = {n for n,_,x,y,u,v,w in lines if n != net and
            area.distance(LineString([(x,y),(u,v)])) <= reach(n)+w/2}
    hits.update(n for n,x,y,_,d in vias if n != net and area.distance(Point(x,y)) <= reach(n)+d/2)
    return hits, bool(region)


def repair_bounds(task, base, order):
    points = [(p["x"],p["y"]) for p in task.pads.values() if p["net"] in order]
    points.extend(pt for n,_,x,y,u,v,_ in base["lines"] if n in order for pt in ((x,y),(u,v)))
    points.extend((x,y) for n,x,y,_,_ in base["vias"] if n in order)
    xs,ys = zip(*points)
    margin = ceil((task.profile.via_mm[1]+task.profile.gap_mm)*20)
    return [max(0,round(min(xs)*20)-margin),max(0,round(min(ys)*20)-margin),
            round(max(xs)*20)+margin,round(max(ys)*20)+margin]


def reroute(task, args, memory):
    first = memory[0]["result"]
    original, base = first["strategy"], first["route"]
    require(sorted(args["order"]) == sorted(original["order"]), "net mismatch")
    protected = protected_nets(task, original)
    attempts = []
    def opened(result):
        return {task.pads[k]["net"] for k in result["failed"]}
    for net in args["order"]:
        before = opened(base)
        if net not in before:
            continue
        hits, enclosed = blockers(task,base,net,original["nets"][net]["width_mm"])
        movable = hits - protected
        others = [n for n in dict.fromkeys(args["reorder"]+args["order"]) if n in movable]
        groups = [[n] for n in others]
        if not enclosed:
            groups.insert(0,[])
        if len(others) > 1:
            groups.append(others)
        orders = [([net,*group],True) for group in groups] or [([net],True)]
        escaped = {task.pads[k]["net"] for k in base.get("escapes",{})}
        for order, reserve in orders:
            bounds = repair_bounds(task,base,order)
            strategy = dict(original,order=order,via_cost_mm=args["via_cost_mm"])
            candidate = _route(task.pads,task.holes,strategy,task.profile,repair=(base,bounds,reserve))
            after = opened(candidate)
            accept = net not in after and set(candidate["failed"]) <= set(base["failed"])
            attempts.append(dict(order=order,bounds_grid=bounds,reserve_exits=reserve,blockers=sorted(hits),
                                 protected=sorted(hits & protected),repaired=sorted(before-after),
                                 new_open=sorted(after-before),remaining=sorted(before & after),accepted=accept))
            if accept:
                base = candidate
                break
            if not reserve:
                continue
            if order == [net,*others] and after-before:
                # Give displaced nets first access in the same window. Always restart from the retained copper.
                displaced = after-before
                promoted = [n for n in reversed(order) if n in displaced] + [n for n in order if n not in displaced]
                orders.append((promoted,True))
            retained = escaped - set(order)
            if len(order) == 2 and retained and not retained & before and after-before:
                orders.append((order,False))
    if base is not first["route"]:
        base["repair"] = args
    original_open, final_open = opened(first["route"]), opened(base)
    return dict(strategy=original,route=base,score=score(base,task.profile.plane),attempts=attempts,
                changes=dict(repaired=sorted(original_open-final_open),new_open=sorted(final_open-original_open),
                             remaining=sorted(original_open & final_open)),
                parent_route_sha256=fingerprint(first["route"])), None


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
    system = ("你负责自主布线策略，每轮仅调用一个工具。先分类、定线宽与全网顺序，再根据失败、绕行和"
              "底层割裂情况调整顺序、换层代价，选择有竞争的网做拆线重布，最后按score字典序最小提交，"
              "平分取首稿。说明关键回路、参考平面、回流、阻抗和等长适用性、剩余风险。不得审批、写板或放行。")

    def __init__(self, pads, holes, binding, profile):
        profile.validate_nets({k:p["net"] for k,p in pads.items()})
        self.pads, self.holes, self.profile = pads, holes, profile
        self.binding = profile.bind(binding)
        counts = Counter(p["net"] for p in pads.values())
        names = sorted(n for n in counts if counts[n] > 1)
        require(names,"no routable nets")
        count = min(3,len(names))
        order = dict(type="array", items=dict(enum=names), uniqueItems=True,
                     minItems=len(names), maxItems=len(names))
        nets = obj(**{n:obj(role=TEXT, width_mm=dict(enum=profile.widths(n)))
                      for n in names})
        cost = dict(enum=[4, 8, 12])
        self.registry = Registry(
            Tool("route_board", "全网策略，order为先后顺序，via_cost_mm为信号换层等效长度惩罚。"
                 "指定平面网就近接参考平面，已约束的 USB 通道先走顶层，其他网络可换层。", obj(order=order, nets=nets,
                 via_cost_mm=cost, reason=TEXT), OBJECT, lambda t,a,m:(trial(t,a), None),
                 "routing", lambda t,m:not m, "routing.route"),
            Tool("rip_up", "按 order 处理开路网，reorder 指定优先排查的冲突网。只局部重布，保护关键网，有新增断点则回滚。已全通时保留原稿。",
                 obj(order=order, reorder=dict(order, minItems=count, maxItems=count), via_cost_mm=cost, reason=TEXT),
                 OBJECT, reroute, "routing", lambda t,m:len(m)==1, "routing_agent.reroute"),
            Tool("submit_route", "按指标选首稿0或修订1。解释异常与尚待重开验证的项目。",
                 obj(selected=dict(enum=[0,1]), analysis=TEXT), OBJECT, submit,
                 "routing", lambda t,m:len(m)>=2, "routing_agent.submit", terminal=("HOLD","candidate_submitted")))

    def context(self, memory):
        p = self.profile
        return dict(board=dict(size_mm=p.size_mm,plane=p.plane,priority=p.priority,paths=p.paths,
                               copper_layers=p.copper_layers,plane_layers=p.plane_layers,usb_channels=p.usb_channels,
                               avoid_parallel=p.avoid_parallel,via_mm=p.via_mm,gap_mm=p.gap_mm,grid_mm=.05),
                    score="未完成分支数、非地过孔数、底层走线mm、总过孔、总长mm、线段数，依次最小化。",
                    pads_mm={k:[v["net"],round(v["x"],3),round(v["y"],3)] for k,v in self.pads.items()},
                    trials=[dict(index=i, strategy=e["result"]["strategy"], score=e["result"]["score"],
                                 attempts=e["result"].get("attempts",[]), changes=e["result"].get("changes"),
                                 failed=e["result"]["route"]["failed"], metrics=e["result"]["route"]["metrics"])
                            for i,e in enumerate(memory[:2])], feedback=[e["result"] for e in memory[2:]])


def replay_route(task, folder):
    history, status = restore(task, folder)
    require(status == "candidate_submitted", "unfinished routing")
    result = history[history[-1]["result"]["selected"]]["result"]
    return dict(binding=task.binding, plane=task.profile.plane, size_mm=task.profile.size_mm,
                pour_inset_mm=task.profile.pour_inset_mm, strategy=result["strategy"], **result["route"])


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
