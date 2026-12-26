"""Model-directed local search. Only the host can write the selected copy."""

from math import floor

from .agent_runtime import restore
from .optimization import score
from .pin_review import require
from .registry import OBJECT, RegisteredTask, Registry, Tool, obj
from .routing_agent import TEXT


def summarize(row):
    return {k:v for k,v in row.items() if k != "route"}


def fixed_trials(task, args, memory):
    t = task.trials
    rows = [t.attempt([t.target], pin) for pin in args["roots"]]
    if args["joint"] and len(t.local)>1:
        rows.extend(t.attempt(list(order)) for order in (t.local, reversed(t.local)))
    return dict(rows=rows), None


def adjust(task, args, memory):
    t = task.trials
    ref = t.movable
    x,y,angle = t.positions[ref]
    order = list(dict.fromkeys([t.target, *t.affected]))
    if args["reverse"]:
        order.reverse()
    positions = []
    if len(memory) == 1:
        positions.extend([x,y,a] for a in args["angles"] if a != angle)
        for step in range(1,args["radius_mm"]+1):
            positions.extend([x+dx,y+dy,angle] for dx,dy in ((step,0),(-step,0),(0,step),(0,-step)))
    if args.get("zone") == "anchor" or len(memory) == 2:
        anchor = t.profile.optimization["anchor"]
        pin = t.task.pads[anchor]
        u, v = (round(pin[k]*2)/2 for k in ("x","y"))
        body = t.board.positioned(t.positions)[anchor.split(".",1)[0]][0]
        side = min(range(4), key=lambda i:abs(body[i] - (u,v)[i%2]))
        for a in args["angles"]:
            left,bottom,right,top = t.board.shapes[ref][a][0]
            for gap in (t.board.clearance+.5, t.board.clearance+1.5):
                positions.extend([[u-left+gap,v,a],[u-right-gap,v,a],[u,v-bottom+gap,a],[u,v-top-gap,a]])
            # A pad can sit well inside its package. Also sample just outside its nearest edge.
            boundary = body[side] - (right,top,left,bottom)[side]
            sign = -1 if side < 2 else 1
            edge = sign * (floor(sign*boundary*2)+1)/2
            for offset in (-.5,0,.5):
                positions.append([u+offset,edge,a] if side%2 else [edge,v+offset,a])
    rows = [t.attempt(order, position=p) for p in positions]
    return dict(rows=rows), None


def choices(task, memory):
    base = task.trials.base
    rows = [dict(quality=base,score=score(base,base,task.trials.profile),position=None,order=[])]
    for event in memory:
        rows.extend(event["result"].get("rows", []))
    return rows


def expand(task, memory):
    return (bool(task.trials.profile.optimization.get("anchor")) and len(memory) == 2 and memory[1]["args"]["zone"] == "nearby"
            and all(r["score"] is None or r["score"][0] >= task.trials.base["total_mm"]
                    for r in choices(task,memory)))


def submit(task, args, memory):
    rows = choices(task,memory)
    best = min((i for i,row in enumerate(rows) if row["score"] is not None), key=lambda i:rows[i]["score"])
    if args["selected"] != best:
        return dict(error="review_scores",release=False), None
    return dict(selected=best,release=False), "candidate_submitted" if best else "no_progress"


class OptimizationTask(RegisteredTask):
    permissions = {"optimize"}
    long_submission = True
    system = ("负责双层板局部优化。每轮只调用一个工具。先试目标网络的不同起点，可联动局部网络重布。"
              "如允许移动，选择局部搜索范围和顺序。按评分从左到右最小化，平分取最小编号，null淘汰。"
              "说明相对基线的取舍、回流与未验证风险。不能审批、写板、放行。")

    def __init__(self, trials):
        self.trials, self.binding = trials, trials.profile.bind(trials.binding)
        pins = sorted(k for k,p in trials.task.pads.items() if p["net"] == trials.target)
        roots = dict(type="array",items=dict(enum=pins),uniqueItems=True,minItems=2,maxItems=len(pins))
        angles = dict(type="array",items=dict(enum=[0,90,180,270]),uniqueItems=True,minItems=2,maxItems=4)
        self.registry = Registry(
            Tool("reroute", "固定布局，按目标网不同根节点重布，joint 同时尝试局部网络正序和倒序。",
                 obj(roots=roots,joint=dict(type="boolean"),reason=TEXT), OBJECT, fixed_trials,
                 "optimize",lambda t,m:not m,"optimization_agent.fixed_trials"),
            Tool("adjust_placement", "仅试算允许的器件，原地旋转和四向移动，可选择锚点附近的位置。",
                 obj(zone=dict(enum=["nearby","anchor"] if trials.profile.optimization.get("anchor") else ["nearby"]),
                     radius_mm=dict(enum=[2,4,6]),angles=angles,reverse=dict(type="boolean"),reason=TEXT),
                 OBJECT, adjust, "optimize",lambda t,m:bool(t.trials.movable) and len(m)==1,"optimization_agent.adjust"),
            Tool("expand_search","未改善总线长时搜索指定锚点附近。",
                 obj(angles=angles,reverse=dict(type="boolean"),reason=TEXT), OBJECT, adjust,
                 "optimize",expand,"optimization_agent.adjust"),
            Tool("select_copy","选择最优编号，0保留原版。说明收益和待核项。",
                 obj(selected=dict(type="integer",minimum=0),analysis=TEXT),OBJECT,submit,
                 "optimize",lambda t,m:len(m)>=(2 if t.trials.movable else 1) and not expand(t,m),
                 "optimization_agent.submit", terminal=("candidate_submitted","no_progress")))

    def context(self, memory):
        t = self.trials
        return dict(size_mm=t.profile.size_mm, plane=t.profile.plane, scope=t.profile.optimization,
                    protected_paths=t.profile.paths, fixed=t.profile.fixed,
                    score="总线长mm、目标线长mm、局部峰值拥塞、段数。局部仅顶层，保留过孔与其他铜。",
                    positions=t.positions,
                    pads={k:[p["net"],round(p["x"],3),round(p["y"],3)] for k,p in t.task.pads.items()
                          if p["net"] in t.local},
                    rows=[dict(index=i,**summarize(row)) for i,row in enumerate(choices(self,memory))],
                    feedback=[e["result"] for e in memory if e["tool"]=="select_copy"])


def replay(task, folder):
    history,status = restore(task,folder)
    require(status == "candidate_submitted", "retain P3")
    return choices(task,history)[history[-1]["result"]["selected"]]
