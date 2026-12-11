"""Handwritten candidate fixtures, independent of review_labels.json."""
from .fixture_io import citations, input_for


def proposal(case):
    order, _, _ = input_for(case)
    nodes = [{"key": "root", "parent": None, "kind": "group", "label": "用户目标"},
             {"key": "behavior", "parent": "root", "kind": "group", "label": "按键与指示行为"}]
    issues = []

    def leaf(key, statement, quote, given, when, then, source="goal",
             classification="explicit", priority="hard", parent="behavior"):
        nodes.append({"key": key, "kind": "requirement", "parent": parent, "statement": statement,
                      "classification": classification, "priority": priority,
                      "sources": citations(order, [(source, quote)]),
                      "acceptance": [{"given": given, "when": when, "then": then}]})

    def question(key, scope, text, affects, quote, classification="unknown"):
        issues.append({"key": key, "kind": "question", "scope": scope, "question": text,
                       "affects": affects, "classification": classification,
                       "sources": citations(order, [("goal", quote)])})

    if case in ("hold", "missing", "conflict"):
        leaf("press_on", "按钮保持按下时，指示灯应亮。", "按住按钮时灯亮",
             "按钮可操作", "持续按住按钮", "在按住期间观察到指示灯保持亮")
    if case in ("hold", "conflict"):
        leaf("release_off", "松开按钮后，指示灯应灭。", "松开按钮时灯灭",
             "按钮处于按下且灯亮", "松开按钮", "观察到指示灯熄灭")
    if case == "hold":
        leaf("front_visible", "优先让指示灯在正面可见。", "如果可行，希望从正面能看见指示灯。",
             "指示灯处于亮态", "从使用者正面观察", "能够看到指示灯发光",
             source="visibility", priority="preference", parent="root")
    if case == "missing":
        leaf("delayed_off", "松开按钮后，指示灯延时熄灭。", "松开按钮后延时熄灭",
             "按钮处于按下且灯亮", "松开按钮并记录熄灭时刻", "灯保持亮一段时间后熄灭；具体时长待确定")
        question("off_delay", "acceptance", "从松开按钮到灯灭，可接受的时长或范围是多少？",
                 ["delayed_off"], "松开按钮后延时熄灭")
    if case == "conflict":
        leaf("release_stays_on", "同一模式下松开同一按钮后，指示灯应保持亮。",
             "同一个按钮在同一工作模式下，松开后灯必须保持亮。",
             "同一工作模式下，按钮处于按下且灯亮", "松开同一按钮", "观察到指示灯仍亮", source="release")
        issues.append({"key": "release_outcome", "kind": "conflict",
                       "explanation": "同一动作在同一模式要求灯既灭又保持亮。请确认松开后应保持亮还是熄灭。",
                       "affects": ["release_off", "release_stays_on"]})
    if case in ("toggle", "inference"):
        toggle = case == "toggle"
        leaf("first_press_on", "第一次按下按钮后灯亮。", "按一下按钮灯亮" if toggle else "按一下灯亮",
             "还未执行第一次按下", "按下按钮一次", "观察到灯亮")
        leaf("second_press_off", "第二次按下按钮后灯灭。", "再按一下灯灭",
             "第一次按下后已松开且灯亮", "再次按下按钮一次", "观察到灯灭")
        if toggle:
            leaf("hold_state_on_release", "两次按下之间松开按钮不改变灯的状态。",
                 "两次按下之间松开按钮时，灯保持原状态", "两次按下之间且灯亮",
                 "松开按钮并在再次按下前观察", "灯保持亮态")
            leaf("off_at_startup", "上电后首次按下前灯灭。", "上电后，在第一次按下前，灯必须灭。",
                 "按钮未按下", "上电并在第一次按下前观察", "灯为灭态", source="startup")
        else:
            leaf("off_at_startup", "候选解释：首次按下前灯为灭态。", "按一下灯亮",
                 "按钮未按下", "上电并在第一次按下前观察", "确认该解释后，观察到灯为灭态",
                 classification="inferred")
            question("confirm_power_on", "function", "上电后、第一次按下前，灯是否应为灭态？",
                     ["off_at_startup"], "按一下灯亮", classification="inferred")
    return {"schema": "pcp.proposal.v1", "order_id": case, "source_sha256": order["source_sha256"],
            "nodes": nodes, "issues": issues}


def select(candidate, key):
    return next(node for node in candidate["nodes"] if node["key"] == key)


def omitted_state(candidate):
    candidate["nodes"] = [node for node in candidate["nodes"] if node["key"] != "hold_state_on_release"]


def invented_mcu(candidate):
    node = dict(select(candidate, "press_on"), key="mandate_mcu", statement="必须使用 MCU 实现。")
    node["acceptance"] = [{"given": "可检查工程", "when": "查看器件", "then": "存在 MCU"}]
    candidate["nodes"].append(node)


def substituted_behavior(candidate):
    leaf = select(candidate, "release_off")
    leaf.update(statement="松开按钮后仍保持亮。")
    leaf["acceptance"] = [{"given": "灯已亮", "when": "松开按钮", "then": "观察到灯仍亮"}]
