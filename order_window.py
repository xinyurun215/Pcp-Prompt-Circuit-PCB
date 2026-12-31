"""Local work orders. Launching, saving and opening never send a request."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from threading import Event
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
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
        if report["handoff"]["ready"] and "annotation" in reviewed:
            with (folder / f"review-{token}.json").open("x", encoding="utf8") as f:
                json.dump(reviewed["annotation"], f, ensure_ascii=False, indent=2)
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
                  "plan_candidate_shape":"模块、工程建议或连接记录不完整。","incomplete_review":"复核证据缺失、格式不符或版本不一致。"}
        return [stage + "未完成。",labels.get(draft["error"],draft["error"])]
    if draft.get("findings"):
        stop = draft.get("repair_stop")
        reasons = {"budget_reserved":"剩余额度已留给复核、规划和提交。",
                   "repeated_findings":"同一需求修订后仍有相同异议，已停止重复改写。",
                   "clarification_required":"请集中确认下列未决问题，程序不会代选。",
                   "timing_infeasible":"给定误差下没有可行的动作窗口。",
                   "no_progress":"连续修订未产生新版本。"}
        lines = ["需补充或修正，暂不排序。"]
        if stop:
            lines.append(reasons.get(stop, "局部修订停止 · " + stop))
        findings = draft["findings"] + draft.get("pending_review", [])
        return lines + ["• " + f for f in dict.fromkeys(findings)]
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
    for fix in draft.get("io_corrections", []):
        lines.append(f"已按信号连接校正 {fix['module']} 的方向 · {fix['before']} → {fix['after']}")
    if "resources" not in draft:
        lines.append("历史草案未检查工程资源，重新提交后可检查。")
    for i,batch in enumerate(batches,1):
        lines.append(f"\n第 {i} 批")
        for key in batch:
            m = modules[key]
            lines.append(f"• {m['description']}  ({key})")
            for edge in m["dependencies"]:
                label = "依赖（产物待核）" if edge["status"] == "deferred" else "依赖"
                lines.append(f"   {label} {edge['module']} · {edge['basis']}")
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
    for risk in report.get("risks", []):
        lines.append(f"额外工况（未承诺） · [{risk['key']}] {risk['question']}\n{risk['reason']}")
    if report["issues"]:
        lines.append("请在左侧补充回答，再重新提交。")
        for issue in report["issues"]:
            lines.append(f"• [{issue['key']}] " + (issue.get("question") or issue["explanation"]))
        if draft and draft.get("findings"):
            lines.extend(plan_text(draft))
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


def audit_text(report):
    decision = {"DESIGN_PASS": "设计通过", "HOLD": "设计待核", "REJECT": "设计退回"}[report["status"]]
    lines = [f"{decision} · 工程未验收 · 实物未测试 · 未授权写入",
             f"库记录核对 {len(report['library_checked'])} 件，器件依据待核 {len(report['pending'])} 件"]
    for method, label in (("library_rated", "库记录与规格核算"), ("parameter_reference", "独立参数资料"),
                          ("pending", "仍需核对器件依据")):
        refs = [ref for ref, value in report["component_basis"].items() if value == method]
        if refs:
            lines.append(label + " · " + "、".join(refs))
    for gap in report.get("dc_pending", []):
        lines.append(f"参数待核 · {gap['parameter']} · {gap['supply_V']} V · {gap['reason']}")
    if checks := report.get("controller"):
        labels = dict(dissipation_W="稳压损耗 W", junction_C="结温 ℃", dropout_margin_V="压差余量 V",
                      ic_only_margin_W="单器件耗散余量 W", rating_C="额定条件 ℃",
                      input_upper_F="输入电容上限 F", reset_s="复位时间常数 s", load_pF="晶体负载 pF",
                      load_low_pF="负载下限 pF", load_high_pF="负载上限 pF", clock_Hz="时钟 Hz",
                      divider="串口分频", baud="波特率", baud_error_pct="波特率误差 %")
        for label, section in (("电源估算", "power"), ("时钟与接口估算", "signal")):
            values = checks[section]
            if values:
                lines.append(label + " · " + "，".join(
                    f"{labels.get(k,k)}=" + ("待核" if v is None else f"{v:.6g}") for k,v in values.items()))
        for pin,row in checks.get("pin_bypass",{}).items():
            missing = "、".join(f"{v*1e9:g} nF" for v in row["missing_F"])
            detail = "缺少 "+missing if missing else "匹配 "+"、".join(row["matched"])
            lines.append(f"本地去耦 · {pin} · {detail}")
        for role,row in checks.get("stability",{}).items():
            label = "稳压输入" if role=="vin" else "稳压输出"
            if "primary" in row:
                lines.append(f"{label} · {row['primary']} · 仅计容差下限 {row['tolerance_floor_F']*1e6:g} µF")
        lines.extend("工况假设 · " + note for note in checks["conditions"]["assumptions"])
        if usb := checks.get("usb_input"):
            lines.append(f"USB 直连电容余量 {usb['margin_F']*1e6:.3g} µF，稳压后标称总电容 "
                         f"{usb['downstream_nominal_F']*1e6:.4g} µF，热插拔浪涌待实测")
        for key,reason in checks["pending"].items():
            lines.append(f"待核 · {key} · " + ("，".join(reason) if isinstance(reason,list) else reason))
    if report.get("integration_pending"):
        lines.append(f"待整板集成验证 · {len(report['integration_pending'])} 项")
    for item in report["deferred_checks"]:
        label = "待实测" if item["kind"] == "bench" else "资料提醒"
        lines.append(label + " · " + "、".join(item["refs"]) + " · " + item["reason"])
    return lines


class Window:
    def __init__(self, root, *, eda_local=None):
        self.root = root
        self.eda_local = eda_local
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        root.title("PCP  ·  需求与电路设计")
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
        self.design = button(footer, "审阅规划", self.review_plan, True)
        self.send = button(footer, "提交并排序", self.submit)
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
        self.model_row = tk.Frame(left, bg="white")
        tk.Label(self.model_row,text="设计模型",font=(FONT,10),bg="white",fg=NAVY).pack(side="left")
        self.model = ttk.Combobox(self.model_row,state="readonly",font=(FONT,10),
                                  values=("DeepSeek Flash", "Codex · ChatGPT / GPT-6.2 Sol"))
        self.model.current(0)
        self.resume = button(self.model_row, "继续上次", lambda: self.start_design(resume=True))
        self.audit = button(self.model_row, "审核候选", self.audit_candidate)
        self.model.pack(side="left",fill="x",expand=True,padx=(10,0))
        self.result = field(right,"需求与依赖排序","拆解与排序最多 4 次调用，设计需另行批准。")
        self.new()
        for t in (self.goal,self.extra):
            t.bind("<<Modified>>", self.edited)

    def edited(self, event):
        if event.widget.edit_modified() and not self.busy:
            self.status.config(text="内容已修改   /   尚未发送")
            if self.current:
                self.result_title.config(text="上次结果（修改后需重新提交）")

    def show(self, text, report=None, draft=None):
        self.report, self.draft = report, draft
        self.approved = None
        self.model_row.pack_forget()
        self.model.current(0)
        self.design.config(text="审阅规划",command=self.review_plan)
        self.tabs[0].config(text="追问与排序")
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
            elif (self.current/"plan.json").is_file():
                from order_design import approval_text
                from pcp_execution.design import load_plan
                inputs, plan, _ = load_plan(self.current)
                if inputs["order"] != order:
                    raise ValueError
                self.show(approval_text(inputs,plan),inputs["requirements"])
                self.tabs[0].config(text="已批规划")
                self.set_approval(self.current,plan)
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
        self.status.config(text="已保存，正在等待 DeepSeek 返回…")
        self.show("正在拆解本次工单…")
        def done(result):
            report, draft = result
            self.show(summary(report,draft),report,draft)
            self.status.config(text="报告已保存   /   版本 " + order["source_sha256"][:8] + ("   /   已排序" if draft["draft_batches"] else "   /   暂未排序"))
        self.background(lambda progress:generate(order,self.current,progress),done)

    def current_order(self):
        notes = self.extra.get("1.0","end-1c")
        return work_order(self.identity,self.goal.get("1.0","end-1c"),
                          [("notes",notes)] if notes.strip() else [])

    def current_plan(self):
        from order_design import prepare
        if self.busy or not self.current or not self.report or not self.draft:
            raise ValueError("missing_preview")
        return prepare(self.current,self.current_order(),self.report,self.draft)

    def set_approval(self, folder, report):
        self.approved = (folder,report)
        self.model_row.pack(fill="x",pady=(0,5))
        self.design.config(text="生成候选",command=self.start_design)
        self.status.config(text=f"已批准 {report['candidate_sha256'][:12]}  /  设计不限轮数，可手动停止")

    def review_plan(self):
        from order_design import approval_text, save_approved
        try:
            inputs, report = self.current_plan()
        except (OSError,ValueError,LookupError,TypeError,AttributeError,ChatError):
            self.status.config(text="缺少同版完整复核或有效规划，请重新提交并排序。")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("核对规划与验收条件  /  仅批准生成电路候选")
        dialog.geometry("820x640")
        dialog.transient(self.root)
        dialog.grab_set()
        body = ScrolledText(dialog,wrap="char",font=(FONT,11),fg=NAVY,padx=16,pady=12)
        body.insert("1.0",approval_text(inputs,report))
        body.config(state="disabled")
        body.pack(fill="both",expand=True)
        def approve():
            dialog.destroy()
            try:
                current,_ = self.current_plan()
                dest = save_approved(self.current,current,report)
            except (OSError,ValueError,LookupError,TypeError,AttributeError,ChatError):
                self.status.config(text="版本变化或保存失败，未启动设计。")
                return
            self.set_approval(dest,report)
        tk.Button(dialog,text="退回",command=dialog.destroy,padx=20,pady=8).pack(side="left",padx=12,pady=10)
        tk.Button(dialog,text="批准本版规划",command=approve,bg=TEAL,fg="white",
                  padx=20,pady=8).pack(side="right",padx=12,pady=10)

    def audit_candidate(self):
        from pcp_execution import controller
        from pcp_execution.revision import revise
        from pcp_execution.design import load_plan
        from pcp_planning.__main__ import read_json
        if self.busy or not self.approved:
            return
        folder, approved = self.approved
        path = filedialog.askopenfilename(initialdir=folder, filetypes=[("电路候选", "design.json")])
        if not path:
            return
        run = Path(path).parent
        inputs, plan, _ = load_plan(folder)
        if (not run.resolve().is_relative_to(folder.resolve()) or Path(path).name != "design.json" or
                plan != approved or inputs["order"] != self.current_order()):
            self.status.config(text="请选当前已批准规划下的候选 design.json。")
            return
        out = folder/("audit-"+uuid4().hex)
        stop = Event()
        parameters = run/"parameters.json"
        def work(progress):
            dc = read_json(parameters) if parameters.is_file() else None
            extra = {}
            if dc and dc.get("schema") == controller.SCHEMA:
                if (run/"stress.json").is_file():
                    extra["stress"] = read_json(run/"stress.json")
                if repairs and (run/"references").is_dir():
                    extra["profiles"] = run/"references"
            return revise(folder,run,out,repairs=repairs,progress=progress,stop=stop,dc=dc,**extra)
        def done(result):
            report = read_json(out / f"review-{len(result['reviews']) - 1:02d}.json")
            lines = [*audit_text(report), run.name,
                     f"修订请求 {result['calls']} 次，已审核 {len(result['reviews'])} 版",
                     *report["errors"]]
            if "stress_status" in result["reviews"][-1]:
                stress = read_json(out / f"stress-review-{len(result['reviews']) - 1:02d}.json")
                lines[0] = "标称工况 " + lines[0]
                lines.extend(["压力工况", *audit_text(stress), *stress["errors"]])
                if stress.get("unsupported"):
                    lines.append(stress["unsupported"])
            if report["submission_issues"]:
                lines.append("待审材料缺项或引用错误 · " + "、".join(report["submission_issues"]))
            for blocker in report["design_blockers"]:
                lines.append("待解决 · " + "、".join(blocker["refs"]) + " · " + blocker["reason"])
            if "polarity" in report:
                for case in report["polarity"]["cases"]:
                    lines.append(("低于阈值" if case["light"] == "below" else "高于阈值")
                                 + (" · 亮" if case["led_on"] else " · 灭"))
                lines.append("仅推算极性，校准和等号行为待验证。")
            if report.get("unsupported"):
                lines.append("整板计算未完成 · " + report["unsupported"])
            if result.get("question"):
                lines.append(result["question"])
            if result.get("reselection"):
                item = result["reselection"]
                lines[1:1] = ["模型建议重新选型 · " + "、".join(item["refs"]) + " · 未换件",
                              item["reason"], "模型提出的复验条件（未经独立验证） · " + item["criteria"]]
            self.pages[0] = "\n".join([*lines, result["stop_reason"], str(out)])
            self.tabs[0].config(text="审核结果")
            self.switch(0)
            title = lines[0].split(" · ")[0]
            if "stress_status" in result["reviews"][-1]:
                title += " / 压力工况 " + audit_text(stress)[0].split(" · ")[0]
            self.result_title.config(text="独立审核  /  " + title)
            self.status.config(text="审核已另存，原稿未修改。")
        model = read_json(run/"binding.json")["model"]
        choice = messagebox.askyesnocancel("审核方式",
            f"允许 {model} 依据审核结果修订并复审吗？控制器可只读查库、换料及增减无源件。\n"
            "是 · 最多额外请求 2 次，修订另存\n否 · 仅本地审核，不调用模型")
        if choice is not None:
            repairs = 2 if choice else 0
            self.background(work,done,stop=stop)

    def start_design(self, *, resume=False):
        from pcp_execution.design import generate as design, load_plan, MODELS
        from pcp_execution.codex_design import ERRORS, PASSIVE_ITEMS
        from pcp_planning.__main__ import read_json
        from pcp_requirements.order import fingerprint
        if self.busy or not self.approved:
            return
        folder, approved = self.approved
        try:
            inputs, plan, _ = load_plan(folder)
            if self.draft:
                _, report = self.current_plan()
                if fingerprint(report) != fingerprint(approved):
                    raise ValueError
            if (inputs["order"] != self.current_order() or
                    any(plan[k] != approved[k] for k in ("candidate_sha256","requirements_sha256","review_sha256"))):
                raise ValueError
        except (OSError,ValueError,LookupError,TypeError,AttributeError,ChatError):
            self.status.config(text="工单或规划已变化，请重新提交并审批。")
            return
        index = self.model.current()
        if index < 0:
            self.status.config(text="请选择设计模型。")
            return
        model = MODELS[index]
        previous = None
        if resume:
            for path in sorted(folder.glob("run-*/summary.json"), key=lambda p:p.stat().st_mtime_ns,
                               reverse=True):
                info = read_json(path)
                if info["mode"] != "live" or info["model"] != model or not info["evidence"]:
                    continue
                if info["status"] != "candidate_submitted":
                    previous = path.parent
                break
            if previous is None:
                self.status.config(text="所选模型没有可继续的未完成记录。")
                return
        stop = Event()
        out = folder/("run-"+uuid4().hex)
        self.status.config(text="正在生成电路候选，未授权写入工程。")
        def work(progress):
            from pcp_execution.eda_cli import CliError, configured_profile, local_editor
            from contextlib import nullcontext
            result = None
            try:
                profile = self.eda_local or configured_profile()
                if profile:
                    progress("正在连接嘉立创半离线器件库…")
                with local_editor(profile) if profile else nullcontext() as cli:
                    result = design(folder,out,stop=stop,progress=progress,model=model,cli=cli,resume=previous)
            except (CliError,OSError) as exc:
                if isinstance(exc,OSError) and out.exists():
                    raise
                detail = f"{exc.stage} / {exc.reason}" if isinstance(exc,CliError) else type(exc).__name__
                return result, detail
            return result, None
        def done(response):
            result,warning = response
            if result is None:
                self.pages[0] = "独立嘉立创客户端连接失败，未请求设计模型。\n" + warning
                self.switch(0)
                self.status.config(text="请检查独立客户端目录、版本和半离线模式。")
                return
            ok = result["status"] == "candidate_submitted"
            reason = ERRORS.get(result["stop_reason"],result["stop_reason"])
            if reason == "gaierror":
                reason = f"无法解析 DeepSeek 域名（DNS {result.get('errno', '未知')}）"
            if reason == "eda_session_failed":
                reason = "嘉立创器件库调用失败，请检查运行模式、网络和本轮 evidence.json。"
            if reason == "require_single_tool":
                reason = "本轮回复未提供唯一有效的工具动作，未执行本轮请求。"
            if reason == "budget_exhausted":
                reason = f"已达到本次设定的 {result['budget']} 轮上限。"
            if reason == "user_stopped":
                reason = "已按你的要求停止，未发起下一轮请求。"
            if reason == "no_progress":
                reason = "连续多轮只提出已查过的请求。记录已保存，可点「继续上次」。"
            if reason == "incomplete_submission":
                reason = "待审材料缺项或引用错误 · " + "、".join(result["submission_issues"])
            if reason == "TimeoutError":
                reason = "模型请求超时，已保存此前的工具记录，可点「继续上次」。"
            last_step = result["reused"] + result["calls"]
            if result["stop_reason"] in ("codex_activity","codex_model_mismatch","codex_fallback"):
                status_file = out / f"{last_step:02d}" / "codex-status.json"
                if status_file.is_file():
                    status = read_json(status_file)
                    details = [t for t in status["items"] if t not in PASSIVE_ITEMS]
                    details.extend(m for m in status["reported_models"] if m != result["model"])
                    reason += " " + (", ".join(dict.fromkeys(details)) or "详见 codex-status.json")
            tokens = (result["totals"] or {}).get("total_tokens", "未知")
            lines = ["已保存电路候选，待独立审核。" if ok else "设计停止，未生成候选。",
                     f"方案 {approved['candidate_sha256'][:12]}  /  {result['model']}",
                     f"请求 {result['calls']} 次，响应 {result['responses']} 次，工具调用 {result['tool_calls']} 次",
                     f"耗时 {result['wall_ms']} ms，Token {tokens}",
                     f"停止原因  {reason}","",str(out)]
            if previous:
                lines.insert(1,f"沿用 {result['reused']} 条证据 · 以下用量仅计本次续跑")
            if result["mode"] == "fixture":
                lines.insert(0,"模型响应回放 · 未发起模型请求")
            if result["calls"]:
                last = out / f"{last_step:02d}"
                metrics = read_json(last/"metrics.json")
                if metrics.get("proposed"):
                    lines.insert(4,f"本轮提出 {metrics['proposed']} 项，选中第 {metrics['selected_index']+1} 项。")
                if (last/"evidence.json").is_file():
                    value = read_json(last/"evidence.json")["result"]
                    library = value.get("library", value)
                    if library.get("state") == "session_failed":
                        lines.insert(-2,f"查库失败  {library['stage']} / {library['reason']}")
            if warning:
                lines.append("独立客户端未确认关闭：" + warning)
            if ok:
                d = read_json(out/"design.json")
                lines += ["",d["rationale"],*d["assumptions"],*d["pending"]]
                for p in d["parts"]:
                    lines += ["", f"{p['ref']}  {p['mpn']}  {p['value']}"]
                    lines += [f"  {a['number']}  {a['name']} → {a['net']}" for a in p["pins"]]
            self.pages[0]="\n".join(lines)
            self.tabs[0].config(text="设计结果")
            self.switch(0)
            self.result_title.config(text="电路设计  /  未放行")
            self.status.config(text="记录已保存   /   " + out.name[:14] + "…")
        self.background(work,done,stop=stop)

    def background(self, job, done, *, stop=None):
        self.busy = True
        self.model.config(state="disabled")
        for widget in [*self.buttons,self.goal,self.extra]:
            widget.config(state="disabled")
        if stop is not None:
            def request_stop():
                stop.set()
                self.design.config(text="等待本轮结束",state="disabled")
            self.design.config(text="本轮后停止",command=request_stop,state="normal")
        messages = SimpleQueue()
        future = self.pool.submit(job,messages.put)
        def poll():
            while not messages.empty():
                self.status.config(text=messages.get())
            if not future.done():
                self.root.after(100,poll)
                return
            self.busy = False
            if stop is not None:
                self.design.config(text="生成候选",command=self.start_design)
            self.model.config(state="readonly")
            for widget in [*self.buttons,self.goal,self.extra]:
                widget.config(state="normal")
            try:
                done(future.result())
            except Exception as exc:
                code = str(exc) if isinstance(exc,ChatError) else type(exc).__name__
                self.show("未获得可用报告。请检查密钥、网络或工单目录。\n\n" + code)
                self.status.config(text="草稿已保存，未自动重试。")
        self.root.after(250, poll)


def launch(path=None, *, codex=False, eda_local=None):
    root = tk.Tk()
    window = Window(root,eda_local=eda_local)
    if path:
        window.open(path)
        if codex and window.approved:
            window.model.current(1)
    root.mainloop()
    return 0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("order", nargs="?", type=Path)
    parser.add_argument("--codex", action="store_true", help="Preselect Codex for an approved plan")
    parser.add_argument("--eda-local", type=Path, help="Trusted isolated JLCEDA client and profile directory")
    args = parser.parse_args()
    launch(args.order, codex=args.codex, eda_local=args.eda_local)
