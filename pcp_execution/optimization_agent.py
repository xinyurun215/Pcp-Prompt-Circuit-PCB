"""Model-directed local search. Only the host can write the selected copy."""

from .agent_runtime import restore
from .lamp_optimization import SENSE, FEEDBACK, OUTPUT, score
from .pin_review import require
from .registry import OBJECT, RegisteredTask, Registry, Tool, obj
from .routing_agent import TEXT


def summarize(row):
    return {k:v for k,v in row.items() if k != "route"}


def fixed_trials(task, args, memory):
    rows = [task.trials.attempt([SENSE], pin) for pin in args["roots"]]
    if args["joint_output"]:
        rows.extend(task.trials.attempt(order) for order in ([SENSE,OUTPUT],[OUTPUT,SENSE]))
    return dict(rows=rows), None


def adjust(task, args, memory):
    t = task.trials
    x,y,angle = t.positions["R10"]
    order = [FEEDBACK,SENSE] if args["feedback_first"] else [SENSE,FEEDBACK]
    positions = []
    if len(memory) == 1:
        positions = [[x,y,a] for a in (0,90,180,270) if a != angle]
        for step in range(1,args["radius_mm"]+1):
            positions.append([x,y+step,angle])
    # Search along the upper escape of the comparator input, on the placement grid.
    if args.get("zone") == "input_edge" or len(memory) == 2:
        u = round(t.task.pads["U1.3"]["x"]*2)/2
        top = t.board.positioned(t.positions)["U1"][0][3]
        for a in args["angles"]:
            low = t.board.shapes["R10"][a][0][1]
            start = (int((top-low)*2)+1)/2
            for i in range(int((u-x)*2)+1):
                for j in range(2):
                    positions.append([x+i/2,start+j/2,a])
    rows = [t.attempt(order, position=p) for p in positions]
    return dict(rows=rows), None


def choices(task, memory):
    base = task.trials.base
    rows = [dict(quality=base,score=score(base,base),position=None,order=[])]
    for event in memory:
        rows.extend(event["result"].get("rows", []))
    return rows


def expand(task, memory):
    return (len(memory) == 2 and memory[1]["args"]["zone"] == "nearby"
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
    system = ("负责夜灯布局布线联合优化。每轮只调用一个工具。先选光敏网起点和是否联动输出重布，"
              "再据失败与绕行选择R10局部搜索区域、角度与顺序，最后从基线及两轮实算中选方案。"
              "不可放宽约束。按score数组从左到右最小化，平分取最小编号，null淘汰。"
              "解释相对基线的取舍，特别是高阻反馈中点变长、回流与未验证风险。不能审批、写板、放行。")

    def __init__(self, trials):
        self.trials, self.binding = trials, trials.binding
        pins = sorted(k for k,p in trials.task.pads.items() if p["net"] == SENSE)
        roots = dict(type="array",items=dict(enum=pins),uniqueItems=True,minItems=2,maxItems=len(pins))
        angles = dict(type="array",items=dict(enum=[0,90,180,270]),uniqueItems=True,minItems=2,maxItems=4)
        self.registry = Registry(
            Tool("reroute", "固定布局换根重布，可联动比较器输出试两种顺序。",
                 obj(roots=roots,joint_output=dict(type="boolean"),reason=TEXT), OBJECT, fixed_trials,
                 "optimize",lambda t,m:not m,"optimization_agent.fixed_trials"),
            Tool("adjust_feedback", "仅试算R10原地旋转及沿+y平移。input_edge还按angles沿U1.3上方出口搜索。"
                 "feedback_first表示先布FB_MID再布LIGHT_SENSE。",
                 obj(zone=dict(enum=["nearby","input_edge"]),radius_mm=dict(enum=[2,4,6]),angles=angles,
                     feedback_first=dict(type="boolean"),reason=TEXT), OBJECT, adjust,
                 "optimize",lambda t,m:len(m)==1,"optimization_agent.adjust"),
            Tool("expand_search","小范围未缩短总线长。选角度和布线顺序扩搜U1.3上方出口。"
                 "0度时R10.2在右，90度在上。布局试算统一从光敏网字典序首脚R1.2起布。",
                 obj(angles=angles,feedback_first=dict(type="boolean"),reason=TEXT), OBJECT, adjust,
                 "optimize",expand,"optimization_agent.adjust"),
            Tool("select_copy","选择最优编号，0保留P3。简述异常、收益及复核项。",
                 obj(selected=dict(type="integer",minimum=0),analysis=TEXT),OBJECT,submit,
                 "optimize",lambda t,m:len(m)>=2 and not expand(t,m),"optimization_agent.submit",
                 terminal=("candidate_submitted","no_progress")))

    def context(self, memory):
        t = self.trials
        rows = choices(self,memory)
        return dict(board="40×30双层，J1仅供电。冻结底层地铜、8个地孔、+5V和去耦回路。"
                    "U1.8到C2.1路径mm见bypass。输入输出禁止平行投影，局部只走顶层。"
                    "R10.2与U1.3同光敏网，R10.1与R9.2构成高阻反馈中点。"
                    "sense_excess为比焊盘中心欧氏最小生成树多出的长度，可能有共线分支。"
                    "拥塞按2mm方格内顶层线长乘线宽/面积，非实测。off_plane为下方缺地长度。"
                    "score依次为总线长、光敏线长、局部峰值拥塞、段数。标量长度均为mm。",
                    positions={k:t.positions[k] for k in ("R9","R10","U1","R2","R1")},
                    pads={k:[p["net"],round(p["x"],3),round(p["y"],3)] for k,p in t.task.pads.items()
                          if p["net"] in (SENSE,FEEDBACK,OUTPUT)},
                    bypass=t.check["copper"]["measurements"]["U1.8_C2.1_path"],
                    rows=[dict(index=i,**summarize(row)) for i,row in enumerate(rows)],
                    feedback=[e["result"] for e in memory if e["tool"]=="select_copy"])


def replay(task, folder):
    history,status = restore(task,folder)
    require(status == "candidate_submitted", "retain P3")
    return choices(task,history)[history[-1]["result"]["selected"]]
