"""Evidence-scoped pin review; no writes to the candidate."""

import argparse
import hashlib
import json
from pathlib import Path
from datetime import datetime
from pcp_planning.__main__ import read_json
from pcp_planning.service import plan
from pcp_requirements.order import fingerprint
from .agent_runtime import run, live_client
from .pin_review import require
from .vendor import TABLE
from .registry import RegisteredTask, legacy_registry


def load_project(folder, design):
    inputs = {
        k: read_json(folder / (k + ".json"))
        for k in ("order", "current_review", "candidate", "approval")
    }
    (req,) = [*folder.glob("requirements-*.json"), *folder.glob("requirements.json")]
    inputs["requirements"] = read_json(req)
    verified = plan(**inputs)
    require(
        verified["executable"] and verified == read_json(folder / "plan.json"),
        "plan mismatch",
    )
    d = read_json(design)
    require(d["schema"] == "pcp.design.v1", "schema mismatch")
    return inputs, verified, d


class PinTask(RegisteredTask):
    permissions = {"catalog", "extract", "pins"}

    def __init__(self, project, ref, *, direct=False):
        self.direct = direct
        self.registry = legacy_registry(direct)
        inputs, verified, d = project
        (self.part,) = [p for p in d["parts"] if p["ref"] == ref]
        self.mpn = self.part["mpn"]
        self.contract = {k: v["text"] for k, v in inputs["order"]["sources"].items()}
        self.binding = dict(
            task="pin_review",
            ref=ref,
            order=fingerprint(inputs["order"]),
            plan=fingerprint(verified),
            design=fingerprint(d),
            catalog=fingerprint(TABLE),
        )
        if direct:
            self.binding["direct"] = True
        self.identity = {
            k: self.part[k] for k in ("ref", "mpn", "manufacturer", "package")
        }
        self.pins = {a["number"]: a["name"] for a in self.part["pins"]}
        require(
            len(self.pins) == len(self.part["pins"]) and self.pins,
            "duplicate or missing pins",
        )

    def context(self, memory):
        ctx = dict(constraints=self.contract, component=self.identity)
        if not memory:
            ctx["action"] = (
                "读取指定料号与封装对应的厂家手册引脚表。"
                if self.direct
                else "按完整料号检索器件，不猜测引脚。"
            )
        else:
            ctx["evidence"] = memory[-1]["result"]
            if memory[-1]["tool"] == "search_components":
                ctx["action"] = "读取匹配器件的厂家引脚表。"
            else:
                ctx.update(
                    declared=self.pins,
                    action="比较物理脚功能。仅提交错误脚号的字符串数组。IN+与+IN等价，G/S/D是缩写。",
                )
        return ctx


class CircuitTask(RegisteredTask):
    """The caller supplies the design; the model cannot supply numerical results."""

    def __init__(self, project, *, cache=None, evidence=None, data=None, dc=None, evaluator=None):
        self.inputs, self.report, self.d = project
        require(
            (cache is None) == (evidence is None), "cache and evidence must be paired"
        )
        self.cache, self.evidence, self.data = cache, evidence, data
        self.dc = dc
        self.evaluator = evaluator
        self.registry = legacy_registry()
        self.permissions = {"calculate", "record"}
        self.contract = {
            k: v["text"] for k, v in self.inputs["order"]["sources"].items()
        }
        self.binding = dict(
            task="circuit_review",
            order=fingerprint(self.inputs["order"]),
            plan=fingerprint(self.report),
            design=fingerprint(self.d),
            catalog=fingerprint(TABLE),
        )
        if evaluator is not None:
            require(dc is None, "conflicting electrical models")
            self.binding["evaluator"] = evaluator.__module__ + "." + evaluator.__qualname__
        if dc is not None:
            self.binding["dc_sha256"] = fingerprint(dc)
        if evidence is not None:
            require(
                data is not None
                and fingerprint(json.loads(data)) == self.binding["design"],
                "design mismatch",
            )
            self.binding.update(
                design_sha256=hashlib.sha256(data).hexdigest(),
                evidence_sha256=fingerprint(evidence),
            )

    def context(self, memory):
        ctx = dict(constraints=self.contract)
        if not memory:
            ctx.update(
                action="调用核对器，按获批规划核对当前候选并计算可支持的电气边界。"
            )
        elif self.needs_calibration(memory):
            ctx.update(evidence=memory[-1]["result"], blockers=self.d.get("blockers", []),
                       action="用 screen_calibration 检查输入固定电阻公差。优先沿用设计中声明的公差，"
                              "无声明时明确标为灵敏度假设。用小数表示相对偏差，不能视为器件证据。")
        elif self.needs_stability(memory):
            result = memory[-1]["result"]
            ctx.update(evidence={k: v for k, v in result.items() if k != "corners"},
                       action="请先调用 screen_stability 核对逐板调节后的静态噪声与迟滞预算。不得把预算当实测。")
        else:
            ctx.update(
                evidence=memory[-1]["result"], action="记录程序返回的状态，不能批准。"
            )
        return ctx

    def needs_calibration(self, memory):
        return (memory and memory[-1]["tool"] == "calculate_circuit"
                and memory[-1]["result"]["status"] == "HOLD" and "dc" in memory[-1]["result"]
                and any(m["kind"] == "potentiometer" for m in self.dc["models"].values()))

    def needs_stability(self, memory):
        return memory and memory[-1]["tool"] == "screen_calibration" and "corners" in memory[-1]["result"]

    def stability(self, memory):
        from .calibration import stability_budget

        previous = memory[-1]["result"]
        return dict(stability_budget(previous), status=previous["status"], source_id=memory[-1]["id"],
                    pending=previous["pending"], assumption=previous["assumption"]), None

    def calibrate(self, args, memory):
        from .calibration import screen

        previous = memory[-1]["result"]
        require(previous["dc"]["inputs_sha256"] == fingerprint(self.dc) == self.binding["dc_sha256"]
                and fingerprint(self.d) == self.binding["design"], "candidate_mismatch")
        try:
            result = screen(self.d, self.dc, args["tolerance"])
        except ValueError as exc:
            result = dict(unsupported=str(exc))
        return dict(result, status=previous["status"], source_id=memory[-1]["id"],
                    assumption=args, pending=previous["dc"]["pending"], release=False,
                    scope="Static corner samples only. No calibration measurement or stability proof."), None

    def calculate(self):
        from .review import review

        r = review(
            self.data
            if self.evidence is not None
            else json.dumps(self.d, ensure_ascii=False).encode(),
            report=self.report,
            cache=self.cache,
            evidence=self.evidence,
            dc=self.dc,
            evaluator=self.evaluator,
            **self.inputs,
        )
        result = dict(
            status=r["status"],
            errors=r["errors"][:6],
            pending_count=len(r["pending"]),
            unsupported=r.get("unsupported"),
            clarification=r["clarification"],
            report_sha256=fingerprint(r),
        )
        if "metrics" in r:
            result["metrics"] = r["metrics"]
        if "dc" in r:
            rows = r["dc"]["rows"]
            result["dc"] = dict(
                cases=len(rows),
                pending=r.get("dc_pending", []),
                failed=sum(bool(row["issues"]) for row in rows),
                peak_supply_A=max(row["supply_A"] for row in rows),
                minimum_margins={
                    k: min(row["margins"][k] for row in rows)
                    for k in rows[0]["margins"]
                },
                assumptions=r["dc"]["assumptions"],
                inputs_sha256=r["dc_sha256"],
            )
        return result, None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("inputs", "design", "out"):
        parser.add_argument("--" + k, type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ref")
    group.add_argument("--circuit", action="store_true")
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--dc", type=Path)
    parser.add_argument(
        "--direct", action="store_true", help="Known part: skip catalog decision"
    )
    a = parser.parse_args()
    project = load_project(a.inputs, a.design)
    if a.dc and not a.circuit:
        parser.error("--dc requires --circuit")
    dc = read_json(a.dc) if a.dc else None
    if a.cache or a.evidence:
        if not (a.circuit and a.cache and a.evidence):
            parser.error("component replay requires --circuit, --cache and --evidence")
        from .review import read_evidence

        task = CircuitTask(
            project,
            cache=a.cache,
            evidence=read_evidence(a.evidence),
            data=a.design.read_bytes(),
            dc=dc,
        )
    else:
        task = (
            CircuitTask(project, dc=dc)
            if a.circuit
            else PinTask(project, a.ref, direct=a.direct)
        )
    dest = a.out / datetime.now().strftime("live-%Y%m%d-%H%M%S-%f")
    print(dest, flush=True)
    summary = run(task, live_client(raw_response=a.circuit), dest, budget=None if a.circuit else 3,
                  mode="live", resume=a.resume)
    print(summary)
    if summary["status"] in ("blocked", "budget_exhausted"):
        raise SystemExit(2)
