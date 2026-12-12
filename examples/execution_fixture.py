"""Materialize local fixture inputs. Only this demo simulates the independent approval."""
import argparse
from pathlib import Path

from examples.fixture_io import annotation, input_for, write
from examples.proposals import proposal
from pcp_planning.service import CANDIDATE_SCHEMA, plan, version_binding
from pcp_requirements.order import fingerprint
from pcp_requirements.service import assess


class Hold:
    def propose(self, order):
        return proposal("hold")


def board():
    order, _, _ = input_for("hold")
    review = annotation("hold", order)
    requirements = assess(order, Hold(), review)
    leaves = {n["key"]: n for n in requirements["nodes"] if n["kind"] == "requirement"}

    def module(identity, kind, description, keys, *parents):
        return {"id": identity, "kind": kind, "description": description,
                "requirement_ids": [leaves[key]["id"] for key in keys],
                "acceptance": [dict(check, requirement_id=leaves[key]["id"])
                               for key in keys for check in leaves[key]["acceptance"]],
                "provides": [], "requires": [],
                "dependencies": [{"module": parent, "status": "confirmed",
                                  "basis": f"须先完成 {parent} 再检查 {identity}。"}
                                 for parent in parents]}

    button = module("button", "hardware", "3.3 V 按钮输入", ["press_on"])
    led = module("led", "firmware", "按住亮，松开灭", ["press_on", "release_off"], "button")
    panel = module("panel", "hardware", "面板开窗", ["front_visible"])
    visible = module("visible", "hardware", "面板独立光源可见性", ["front_visible"], "panel")
    system = module("system", "integration", "指示灯联调", ["release_off"], "led", "visible")
    signal = {"signal": "pressed", "active_level": "high"}
    button["provides"] = [dict(signal, id="state", contract="按住为高电平")]
    led["requires"] = [dict(signal, provider="button", interface="state")]
    candidate = {"schema": CANDIDATE_SCHEMA, **version_binding(order, requirements),
                 "modules": [system, visible, led, panel, button]}
    return {"order": order, "requirements": requirements, "candidate": candidate,
            "current_review": review}


def approve(inputs):
    inputs["approval"] = {"schema": "pcp.plan-approval.v1", "status": "approved",
                          "requirements_sha256": fingerprint(inputs["requirements"]),
                          "review_sha256": fingerprint(inputs["current_review"]),
                          "candidate_sha256": fingerprint(inputs["candidate"])}
    return plan(**inputs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    folder = parser.parse_args().directory
    folder.mkdir()
    inputs = board()
    write(folder / "draft.json", plan(**inputs))
    write(folder / "plan.json", approve(inputs))
    for name, data in inputs.items():
        write(folder / f"{name}.json", data)
    write(folder / "stale.json", dict(inputs["current_review"], source_sha256="0" * 64))
