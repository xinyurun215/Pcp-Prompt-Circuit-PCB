"""Local work orders. Launching, saving and opening never send a request."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter.scrolledtext import ScrolledText
from uuid import uuid4

import local_key
from queue import SimpleQueue
from order_preview import assess_desktop, preview, version_binding
from pcp_requirements.chat_producer import ChatProducer, ChatError
from pcp_requirements.order import work_order

ROOT = Path(__file__).resolve().parent / "orders"
NAVY, TEAL, MUTED = "#172e40", "#006e62", "#486172"
FONT = "Microsoft YaHei UI"


def save_order(identity, goal, extra):
    order = work_order(identity, goal, [("notes", extra)] if extra.strip() else [])
    folder = ROOT / identity / ("v-" + order["source_sha256"][:20])
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "order.json"
    if path.exists():
        if json.loads(path.read_text(encoding="utf8")) != order:
            raise ValueError("order mismatch")
    else:
        with path.open("x", encoding="utf8") as f:
            json.dump(order, f, ensure_ascii=False, indent=2)
    return order, folder


def generate(order, folder, progress):
    key = local_key.ENV
    temporary = not os.environ.get(key)
    if temporary:
        os.environ[key] = local_key.load()
    try:
        producer = ChatProducer("https://api.deepseek.com/chat/completions",
                                "deepseek-flash", key, 120)
        report, reviewed = assess_desktop(order, producer, progress)
        token = uuid4().hex
        with (folder / f"requirements-{token}.json").open("x", encoding="utf8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        draft = preview(report, producer, progress, reviewed=reviewed)
        with (folder / f"preview-{token}.json").open("x", encoding="utf8") as f:
            json.dump(draft, f, ensure_ascii=False, indent=2)
        return report, draft
    finally:
        if temporary:
            os.environ.pop(key, None)


def plan_text(draft):
    if not draft:
        return ["旧报告未生成排序，请重新提交。"]
    if draft.get("error"):
        stage = "需求复核" if draft["stage"]=="review" else "模块规划"
        labels = {"invalid_resource":"资源提供方、用途或供电声明无效。",
                  "invalid_runtime":"固件需要唯一的硬件运行平台。","invalid_io":"硬件输入输出方向不完整。","invalid_link":"连接端点或关系类型无效。","invalid_decision":"工程建议缺少依据或引用无效。",
                  "plan_candidate_shape":"模块、工程建议或连接记录不完整。","incomplete_review":"复核未覆盖全部需求。"}
        return [stage + "未完成。",labels.get(draft["error"],draft["error"])]
    if draft.get("findings"):
        return ["需补充或修正，暂不排序。"] + ["• " + f for f in draft["findings"]]
    if draft.get("blockers"):
        labels = {"undeclared_host":"硬件未声明平台职责","missing_runtime":"未声明固件运行平台","missing_power":"供电路径缺失或成环",
                  "signal_path":"缺少平台与外设接线","unknown_resource":"资源端点无效",
                  "unknown_decision_owner":"工程决策没有负责模块","io_signal_mismatch":"硬件方向和固件信号不匹配","missing_hw_signal":"缺少软硬件信号路径","undeclared_parameter":"未单列的工程参数",
                  "dependency_cycle":"循环依赖", "unknown_dependency_module":"前置模块不存在",
                  "unresolved_dependency":"依赖待确认", "uncovered_requirement":"需求未覆盖",
                  "duplicate_module":"模块重复", "module_shape":"模块格式无效"}
        lines = ["工程缺项仍未解决，已停止补全。" if "initial_blockers" in draft else "检查未通过，暂不排序。"]
        if draft.get("repair_error"):
            lines.append("补全失败 · " + draft["repair_error"])
        for b in draft["blockers"]:
            detail = " → ".join(b.get("cycle",[])) or " ".join(
                b.get(k,"") for k in ("module_id","prerequisite","basis","requirement_id")).strip()
            lines.append(labels.get(b["code"],b["code"]) + "  " + detail)
        return lines
    modules = {m["id"]:m for m in draft["modules"]}
    batches = draft["draft_batches"]
    lines = [f"排序草案   ·   {len(batches)} 批   /   {len(modules)} 个模块",
             "批次仅按开发前置关系排列，同批可并行规划。"]
    if "initial_blockers" in draft:
        lines.append(f"已局部补全并复查，初次发现 {len(draft['initial_blockers'])} 项缺口。")
    if "resources" not in draft:
        lines.append("历史草案未检查工程资源，重新提交后可检查。")
    for i,batch in enumerate(batches,1):
        lines.append(f"\n第 {i} 批")
        for key in batch:
            m = modules[key]
            lines.append(f"• {m['description']}  ({key})")
            for edge in m["dependencies"]:
                lines.append(f"   依赖 {edge['module']} · {edge['basis']}")
    return lines


def summary(report, draft=None):
    structure = report["validation"]["structure"]
    if not structure["passed"]:
        if structure["findings"] and all(e["code"] == "hard_inference_requires_question"
                                         for e in structure["findings"]):
            names = "、".join(e["at"] for e in structure["findings"])
            return f"旧报告缺少推导项的确认问题（{names}）。原工单已保留，请核对左侧补充条件后重新提交。"
        return "结构校验未通过，已停止。\n\n" + "\n".join(
            f"{e['at']}   {e['code']}" for e in structure["findings"])
    lines = []
    if report["issues"]:
        lines.append("请在左侧补充回答，再重新提交。")
        for issue in report["issues"]:
            lines.append("• " + (issue.get("question") or issue["explanation"]))
        lines.append("")
    else:
        if report["handoff"]["ready"]:
            lines.append("需求复核通过，已可交给规划层。")
        lines.extend(plan_text(draft))
    if draft and draft.get("blockers"):
        return "\n".join(lines)
    if draft and "decisions" in draft:
        lines.append(f"\n工程建议 {len(draft['decisions'])} 项  ·  模块关系 {len(draft['links'])} 条")
    return "\n".join(lines)


def requirements_text(report):
    groups = {n["id"]:n["label"] for n in report["nodes"] if n["kind"]=="group"}
    sections = {}
    lines = []
    for n in report["nodes"]:
        if n["kind"] == "requirement":
            label = "硬要求" if n["priority"] == "hard" else "偏好"
            if n["classification"] == "inferred":
                label += " · 待确认"
            sections.setdefault(n["parent_id"], []).append(f"【{label}】{n['statement']}")
    for parent, items in sections.items():
        lines.extend([f"{groups[parent]}  ·  {len(items)} 条", *items, ""])
    return "\n".join(lines)


def context_text(draft):
    if not draft or "decisions" not in draft or draft.get("blockers"):
        return "本次没有可用的工程建议和连接记录。"
    kinds = {"default":"建议默认值","assumption":"待核实假设","design":"工程选型",
             "physical":"硬件连接","signal":"信号传递","functional":"功能依赖"}
    labels = {"runtime":"运行平台","power":"供电","passive":"无源","gpio":"GPIO",
              "timer":"定时器","pwm":"PWM","clock":"时钟","other":"其他"}
    lines = []
    if draft.get("resources"):
        for m in draft["modules"]:
            if m.get("platform"):
                lines.extend([f"平台职责  ·  {m['id']}", str(m["platform"]), ""])
        lines.append("资源分配  ·  提供方 → 使用方")
        for item in draft["resources"]:
            lines.extend([f"【{labels[item['kind']]}】{item['provider']} → {item['consumer']}", item["basis"]])
        lines.append("")
    lines.extend(["工程建议  ·  不计入用户硬要求", "如需指定或修改，请写入左侧补充条件。"])
    for d in draft["decisions"]:
        lines.extend([f"\n【{kinds[d['kind']]}】{d['choice']}", f"{d['module']} · {d['reason']}"])
    if not draft["decisions"]:
        lines.append("暂无额外建议。")
    lines.append("\n模块关系  ·  不决定开发顺序")
    for link in draft["links"]:
        lines.extend([f"\n【{kinds[link['kind']]}】{link['source']} → {link['target']}",link["basis"]])
    if not draft["links"]:
        lines.append("暂无连接记录。")
    return "\n".join(lines)


class Window:
    def __init__(self, root):
        self.root = root
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        root.title("PCP  ·  需求与排序")
        root.geometry("1000x620")
        root.minsize(850, 540)
        root.configure(bg="#eef3f5")
        root.protocol("WM_DELETE_WINDOW", self.close)
        header = tk.Frame(root, bg=NAVY, padx=25, pady=16)
        header.pack(fill="x")
        tk.Label(header, text="PCP   /   需求工作台", font=(FONT,16,"bold"),
                 fg="white", bg=NAVY).pack(side="left")
        self.buttons = []
        def button(parent, text, command, primary=False):
            b = tk.Button(parent, text=text, command=command, font=(FONT,11),
                          bg=TEAL if primary else "white", fg="white" if primary else NAVY,
                          relief="flat", padx=15, pady=6, cursor="hand2")
            b.pack(side="right", padx=5)
            self.buttons.append(b)
            return b
        button(header, "新建工单", self.new)
        button(header, "打开工单", self.open)
        button(header, "工单目录", self.folder)
        footer = tk.Frame(root, bg="#eef3f5", padx=20, pady=16)
        footer.pack(side="bottom", fill="x")
        self.send = button(footer, "提交并排序", self.submit, True)
        button(footer, "仅保存", self.save)
        self.status = tk.Label(footer, bg="#eef3f5", fg=TEAL, font=(FONT,10))
        self.status.pack(side="left")
        body = tk.Frame(root, bg="#eef3f5")
        body.pack(fill="both", expand=True, padx=20, pady=(18,0))
        body.columnconfigure((0,1), weight=1, uniform="columns")
        body.rowconfigure(0, weight=1)
        left = tk.Frame(body, bg="white", padx=18, pady=15)
        right = tk.Frame(body, bg="white", padx=18, pady=15)
        left.grid(row=0,column=0,sticky="nsew",padx=(0,8))
        right.grid(row=0,column=1,sticky="nsew",padx=(8,0))
        def field(parent,title,hint):
            heading = tk.Label(parent,text=title,font=(FONT,13,"bold"),fg=NAVY,bg="white")
            heading.pack(anchor="w")
            if parent is right:
                self.result_title = heading
            tk.Label(parent,text=hint,font=(FONT,10),fg=MUTED,bg="white").pack(anchor="w",pady=(3,9))
            if parent is right:
                tabs = tk.Frame(parent,bg="white")
                tabs.pack(fill="x",pady=(0,8))
                self.tabs = []
                for i, name in enumerate(("追问与排序","用户需求","工程与连接")):
                    tab = tk.Button(tabs,text=name,relief="flat",font=(FONT,10),padx=10,pady=4,
                                    command=lambda i=i:self.switch(i))
                    tab.pack(side="left",padx=(0,5))
                    self.tabs.append(tab)
            t = ScrolledText(parent,height=4,width=24,wrap="char",font=(FONT,11),
                             relief="flat",bg="#f2f6f8",fg=NAVY,padx=12,pady=10,undo=True)
            t.pack(fill="both",expand=True,pady=(0,10))
            return t
        self.goal = field(left,"你想做什么？","直接写用途、操作方式和期望效果，支持多行粘贴。")
        self.extra = field(left,"补充条件或追问回答  ·  选填","例如供电、尺寸、时序和验收条件。")
        self.result = field(right,"需求与依赖排序","DeepSeek 最多 4 次调用，含按需补全 1 次。")
        self.new()
        for t in (self.goal,self.extra):
            t.bind("<<Modified>>", self.edited)

    def edited(self, event):
        if event.widget.edit_modified() and not self.busy:
            self.status.config(text="内容已修改   /   尚未发送")
            if self.current:
                self.result_title.config(text="上次结果（修改后需重新提交）")

    def show(self, text, report=None, draft=None):
        self.result_title.config(text="需求与依赖排序")
        self.pages = [text]
        if report and report["validation"]["structure"]["passed"]:
            self.pages.extend([requirements_text(report), context_text(draft)])
        self.switch(0)

    def switch(self, index):
        for i,tab in enumerate(self.tabs):
            tab.config(state="normal" if i<len(self.pages) else "disabled",
                       bg=TEAL if i==index else "#eef3f5",fg="white" if i==index else NAVY)
        text = self.pages[index]
        self.result.config(state="normal")
        self.result.delete("1.0","end")
        self.result.insert("1.0",text)
        self.result.config(state="disabled")

    def close(self):
        if not self.busy and self.keep():
            self.pool.shutdown(wait=False)
            self.root.destroy()

    def keep(self):
        if not hasattr(self,"identity") or not any(t.edit_modified() for t in (self.goal,self.extra)):
            return True
        answer = messagebox.askyesnocancel("未保存的修改","保存当前工单吗？")
        return bool(self.save()) if answer else answer is False

    def reset(self, identity, goal="", notes=""):
        self.identity = identity
        self.current = None
        for t, value in ((self.goal,goal),(self.extra,notes)):
            t.delete("1.0","end")
            t.insert("1.0",value)
            t.edit_reset()
            t.edit_modified(False)
        self.show("填写左侧需求后，可以先保存到本机。\n\n提交后，这里会列出需要你回答的问题。需求明确后会显示模块和排序批次。")
        self.goal.focus_set()
        self.status.config(text="本机草稿   /   未发送")

    def new(self):
        if self.keep():
            self.reset("order_" + uuid4().hex)

    def folder(self):
        ROOT.mkdir(exist_ok=True)
        os.startfile(self.current or ROOT)

    def open(self, path=None):
        if not self.keep():
            return
        ROOT.mkdir(exist_ok=True)
        path = path or filedialog.askopenfilename(initialdir=ROOT,filetypes=[("PCP 工单","order.json")])
        if not path:
            return
        try:
            order = json.loads(Path(path).read_text(encoding="utf8"))
            sources = order["sources"]
            goal, notes = sources["goal"]["text"], sources.get("notes",{}).get("text","")
            if order != work_order(order["order_id"],goal,[("notes",notes)] if notes.strip() else []):
                raise ValueError
            self.reset(order["order_id"],goal,notes)
            self.current = Path(path).parent
            self.status.config(text="已打开本机工单   /   未发送")
            reports = list(self.current.glob("requirements-*.json"))
            if reports:
                report = json.loads(max(reports,key=lambda p:p.stat().st_mtime_ns).read_text(encoding="utf8"))
                if report["work_order"] == order:
                    saved = max(reports,key=lambda p:p.stat().st_mtime_ns)
                    path = saved.with_name(saved.name.replace("requirements-", "preview-"))
                    draft = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
                    if draft and any(draft.get(k)!=v for k,v in version_binding(order,report).items()):
                        draft = None
                    self.show(summary(report,draft),report,draft)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.status.config(text="无法读取工单或报告，请选择本机生成的 order.json。")

    def save(self):
        if not self.goal.get("1.0","end-1c").strip():
            self.status.config(text="请先填写你想做什么。")
            return
        try:
            order, self.current = save_order(self.identity, self.goal.get("1.0","end-1c"),
                                             self.extra.get("1.0","end-1c"))
        except (OSError, ValueError):
            self.status.config(text="本机保存失败，请检查工单目录。")
            return
        for t in (self.goal,self.extra):
            t.edit_modified(False)
        self.status.config(text="已保存到本机   /   版本 " + order["source_sha256"][:8])
        return order

    def submit(self):
        if self.busy:
            return
        order = self.save()
        if not order:
            return
        self.busy = True
        for widget in [*self.buttons,self.goal,self.extra]:
            widget.config(state="disabled")
        self.status.config(text="已保存，正在等待 DeepSeek 返回…")
        self.show("正在拆解本次工单…")
        messages = SimpleQueue()
        future = self.pool.submit(generate,order,self.current,messages.put)
        def poll():
            while not messages.empty():
                self.show(messages.get())
            if not future.done():
                self.root.after(100,poll)
                return
            self.busy = False
            for widget in [*self.buttons,self.goal,self.extra]:
                widget.config(state="normal")
            try:
                report, draft = future.result()
                self.show(summary(report,draft),report,draft)
                self.status.config(text="报告已保存   /   版本 " + order["source_sha256"][:8] + ("   /   已排序" if draft["draft_batches"] else "   /   暂未排序"))
            except Exception as exc:
                code = str(exc) if isinstance(exc,ChatError) else type(exc).__name__
                self.show("未获得可用报告。请检查密钥、网络或工单目录。\n\n" + code)
                self.status.config(text="草稿已保存，未自动重试。")
        self.root.after(250, poll)


def launch():
    root = tk.Tk()
    Window(root)
    root.mainloop()
    return 0
