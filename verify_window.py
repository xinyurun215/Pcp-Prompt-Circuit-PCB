import json, os, tempfile, time
from pathlib import Path
from unittest.mock import patch
import order_window as ui
from PIL import ImageGrab
Path("evidence/integrity").mkdir(parents=True, exist_ok=True)
goal="做一个桌面温度提醒器。\n室温超过 30 ℃ 时，蜂鸣器响。"
def reply(self, body, key):
    order=json.loads(json.loads(body)["messages"][1]["content"])
    if "order" in order:
        assert order["order"]["sources"]["notes"]["text"]=="蜂鸣器响 5 秒后停止。"
        if "blockers" in order:
            assert any(b["code"]=="missing_runtime" for b in order["blockers"])
            return answer(dict(modules=[dict(id="core",kind="hardware",description="主控与系统时基",platform="主控、时钟、复位、去耦与引脚分配",io="none",requirements=["alarm"],dependencies=[])],
                resources=[dict(provider="external",consumer="core",kind="power",basis="外部供电入口"),
                           dict(provider="core",consumer="timer",kind="runtime",basis="提供处理器及运行时基"),
                           dict(provider="core",consumer="temp",kind="power",basis="传感器供电"),
                           dict(provider="core",consumer="sound",kind="power",basis="蜂鸣器供电")],
                links=[dict(source="core",target="temp",kind="physical",basis="传感器总线"),
                       dict(source="core",target="sound",kind="physical",basis="蜂鸣器控制线")]))
        if "需求复核员" in json.loads(body)["messages"][0]["content"]:
            return answer(dict(checked=["alarm"],findings=[]))
        def mod(key,label,parents):
            return dict(id=key,description=label,**({} if key=="timer" else {"io":"input" if key=="temp" else "output"}),kind="firmware" if key=="timer" else "hardware",requirements=["alarm"],
                        dependencies=[dict(module=k,basis=b,status="confirmed") for k,b in parents])
        return answer(dict(
            decisions=[dict(module="temp",kind="design",choice="采用数字温度传感器",reason="便于读取温度，型号待核实。"),
                       dict(module="timer",kind="default",choice="每秒采样一次",reason="兼顾室温变化速度和响应时间。")],
            links=[dict(source="temp",target="timer",kind="signal",basis="温度采样值"),
                   dict(source="timer",target="sound",kind="signal",basis="启停控制信号")],
            modules=[
            mod("sound","蜂鸣器驱动",[("timer","按定时信号控制鸣响")]),
            mod("temp","温度采集",[]),
            mod("timer","超温判断与 5 秒定时",[("temp","需要实时温度值")])]))
    assert order["sources"]["goal"]["text"]==goal and order["order_id"]!="hold"
    notes=order["sources"].get("notes",{}).get("text")
    sources=[dict(source="goal",start=0,end=len(goal),quote=goal)]
    if notes:
        sources.append(dict(source="notes",start=0,end=len(notes),quote=notes))
    data=dict(schema="pcp.proposal.v1",order_id=order["order_id"],source_sha256=order["source_sha256"],
        nodes=[dict(key="root",kind="group",parent=None,label="提醒器"),
               dict(key="alarm",parent="root",kind="requirement",priority="hard",classification="explicit",
                    statement="室温超过 30 ℃ 时，蜂鸣器响。"+(notes or ""),sources=sources,
                    acceptance=[dict(given="设备正常工作",when="室温超过 30 ℃",then=notes or "蜂鸣器响")])],
        issues=[] if notes else [dict(key="timing",kind="question",classification="unknown",scope="acceptance",
              question="蜂鸣器需要响多久？",affects=["alarm"],sources=sources)])
    return answer(data)
def answer(data):
    return json.dumps(dict(choices=[dict(finish_reason="stop",message=dict(role="assistant",content=json.dumps(data)))])).encode()
with tempfile.TemporaryDirectory() as temp,patch.object(ui,"ROOT",Path(temp)),patch.dict(os.environ,{ui.local_key.ENV:"offline-only-key"}),patch.object(ui.ChatProducer,"_post",autospec=True,side_effect=reply) as mock:
    r=ui.tk.Tk()
    r.attributes("-topmost",True)
    w=ui.Window(r)
    def update():
        start=time.time()
        while True:
            r.update()
            time.sleep(.02)
            if not w.busy and time.time()-start>.45: return
            assert time.time()-start<5
    def snap(name):
        update()
        x,y=r.winfo_rootx(),r.winfo_rooty()
        ImageGrab.grab((x,y,x+r.winfo_width(),y+r.winfo_height())).save("evidence/"+name+".png")
    snap("integrity/order-window")
    w.send.invoke()
    assert not w.current
    w.goal.insert("1.0",goal)
    w.save()
    assert not mock.called
    first=w.current
    w.send.invoke()
    w.send.invoke()
    update()
    print(mock.call_count,w.result.get("1.0","end")); assert mock.call_count==1 and "多久" in w.result.get("1.0","end")
    w.status.config(text="离线测试   /   模拟响应   /   未放行")
    snap("integrity/order-question")
    w.extra.insert("1.0","蜂鸣器响 5 秒后停止。")
    w.send.invoke()
    update()
    assert mock.call_count==5 and w.current!=first
    assert "5 秒" in w.result.get("1.0","end") and "多久" not in w.result.get("1.0","end")
    assert "第 3 批" in w.result.get("1.0","end")
    assert not any(word in w.result.get("1.0","end") for word in ("执行","验收"))
    second=w.current
    w.status.config(text="离线模拟   /   3 批   /   无真实调用")
    snap("integrity/order-sorted")
    w.tabs[2].invoke()
    assert "运行平台" in w.result.get("1.0","end")
    assert "数字温度" in w.result.get("1.0","end")
    snap("integrity/order-decisions")
    w.tabs[1].invoke()
    assert "数字温度" not in w.result.get("1.0","end")
    assert "5 秒" in w.result.get("1.0","end")
    snap("integrity/order-requirements")
    w.new()
    with patch.object(ui.filedialog,'askopenfilename',return_value=str(second/'order.json')):
        w.open()
    assert "第 3 批" in w.result.get("1.0","end")
    w.new()
    with patch.object(ui.filedialog,'askopenfilename',return_value=str(first/'order.json')):
        w.open()
    assert w.current==first and "多久" in w.result.get("1.0","end") and mock.call_count==5
    for f in Path(temp).rglob("requirements-*.json"):
        data=json.loads(f.read_text(encoding="utf8"))
        if f.parent == first:
            assert not data['handoff']['ready'] and 'semantic_unreviewed' in data['handoff']['blockers']
        else:
            assert f.parent == second and data['handoff'] == dict(ready=True, blockers=[])
            assert data['validation']['semantic'] == dict(status="passed", findings=[])
    w.close()
    print("PASS empty, draft, duplicate click, follow-up, versioning, reopen, reviewed handoff. Zero real requests.")
