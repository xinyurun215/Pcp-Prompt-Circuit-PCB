"""Local, trusted tool definitions. Only input schemas are exposed to the model."""

from dataclasses import dataclass
from typing import Callable
from jsonschema import Draft202012Validator as Validator
from .pin_review import require


def obj(**fields):
    return dict(
        type="object",
        properties=fields,
        required=list(fields),
        additionalProperties=False,
    )


STRING = dict(type="string")
STRINGS = dict(type="array", items=STRING)
OBJECT = dict(type="object")
PART = dict(mpn=dict(type="string", description="完整制造商料号"))


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    inputs: dict
    outputs: dict
    handler: Callable
    permission: str
    ready: Callable
    source: str
    errors: str = "block"
    terminal: tuple = ()

    def spec(self):
        return dict(
            type="function",
            function=dict(
                name=self.name, description=self.description, parameters=self.inputs
            ),
        )


class Registry:
    def __init__(self, *tools):
        self.tools = {}
        for t in tools:
            self.register(t)

    def register(self, t):
        require(
            t.name not in self.tools and t.name not in {"approve", "release", "order"},
            "invalid_registration",
        )
        require(
            t.errors in ("block", "unverified") and t.source and t.permission,
            "invalid_registration",
        )
        require(
            set(t.terminal)
            <= {
                "HOLD",
                "REJECT",
                "pin_match",
                "pin_mismatch",
                "documented",
                "unverified",
                "candidate_submitted",
                "needs_clarification",
                "needs_reselection",
                "reselection_blocked",
                "redesign_reviewed",
                "redesign_blocked",
                "no_progress",
            },
            "invalid_terminal",
        )
        Validator.check_schema(t.inputs)
        Validator.check_schema(t.outputs)
        self.tools[t.name] = t

    def allowed(self, task, memory):
        return {
            n: t
            for n, t in self.tools.items()
            if t.permission in task.permissions and t.ready(task, memory)
        }

    def invoke(self, task, name, args, memory):
        tool = self.allowed(task, memory).get(name)
        require(tool is not None, "tool_not_allowed")
        require(Validator(tool.inputs).is_valid(args), "argument_mismatch")
        try:
            value, status = tool.handler(task, args, memory)
        except OSError as exc:
            if tool.errors != "unverified":
                raise
            value, status = (
                dict(state="unverified", reason=type(exc).__name__, errno=exc.errno),
                None,
            )
        require(Validator(tool.outputs).is_valid(value), "invalid_tool_output")
        require(status is None or status in tool.terminal, "invalid_terminal")
        return value, status


class RegisteredTask:
    def project(self, memory):
        tools = self.registry.allowed(self, memory)
        return self.context(memory), [t.spec() for t in tools.values()]

    def execute(self, name, args, memory):
        return self.registry.invoke(self, name, args, memory)


def catalog(task, args, memory):
    from .vendor import TABLE

    require(args["mpn"] == task.mpn, "argument_mismatch")
    row = TABLE.get(task.mpn)
    require(
        row
        and row["package"] == task.identity["package"]
        and task.identity["manufacturer"]
        .casefold()
        .replace("on semiconductor", "onsemi")
        == row["manufacturer"].casefold(),
        "unsupported_part",
    )
    return (
        dict(mpn=task.mpn, manufacturer=row["manufacturer"], package=row["package"]),
        None,
    )


def local_read(task, args, memory):
    from .vendor import TABLE

    catalog(task, args, memory)
    return dict(mpn=task.mpn, origin="local_vendor_extract", **TABLE[task.mpn]), None


def check_pins(task, args, memory):
    from .pin_review import norm

    expected = memory[-1]["result"]["pins"]
    bad = sorted(
        k
        for k in task.pins.keys() | expected.keys()
        if norm(task.pins.get(k, "")) != norm(expected.get(k, ""))
    )
    require(sorted(args["mismatches"]) == bad, "unverified_claim")
    return dict(mismatches=bad, source_id=memory[-1]["id"]), (
        "pin_mismatch" if bad else "pin_match"
    )


def record(task, args, memory):
    status = memory[-1]["result"]["status"]
    require(args == dict(status=status), "unverified_claim")
    return dict(status=status, source_id=memory[-1]["id"]), status


def component_tool(ready):
    return Tool(
        "search_components",
        "查本地厂家索引",
        obj(**PART),
        obj(mpn=STRING, manufacturer=STRING, package=STRING),
        catalog,
        "catalog",
        ready,
        "evidence.json",
    )


def legacy_registry(direct=False):
    # Replay retains historical request bytes and evidence IDs.
    identity = dict(mpn=STRING, manufacturer=STRING, package=STRING)
    circuit = dict(
        type="object",
        required=[
            "status",
            "report_sha256",
            "pending_count",
            "errors",
            "clarification",
            "unsupported",
        ],
        properties=dict(
            status=STRING,
            report_sha256=STRING,
            pending_count=dict(type="integer"),
            errors=STRINGS,
            unsupported={},
            clarification={},
            trip_lx=dict(type="array"),
            failed_lx=dict(type="array"),
            dc=OBJECT,
        ),
        additionalProperties=False,
    )
    return Registry(
        component_tool(lambda t, m: not m and not direct),
        Tool(
            "read_datasheet",
            "读取指定器件的手册引脚章节" if direct else "读取与封装匹配的手册引脚章节",
            obj(**PART),
            obj(
                **identity,
                origin=STRING,
                source=STRING,
                page=dict(type="integer"),
                pins=OBJECT
            ),
            local_read,
            "extract",
            lambda t, m: (not m and direct)
            or (m and m[-1]["tool"] == "search_components"),
            "evidence.json",
        ),
        Tool(
            "verify_pins",
            "独立确认不一致脚号，完全匹配用空数组",
            obj(mismatches=STRINGS),
            obj(mismatches=STRINGS, source_id=STRING),
            check_pins,
            "pins",
            lambda t, m: m and m[-1]["tool"] == "read_datasheet",
            "local_vendor_extract",
            terminal=("pin_match", "pin_mismatch"),
        ),
        Tool(
            "calculate_circuit",
            "只读检查当前候选，按实际网络计算；不接受自拟参数",
            obj(target=dict(type="string", enum=["current_design"])),
            circuit,
            lambda t, a, m: t.calculate(),
            "calculate",
            lambda t, m: not m,
            "review.report",
        ),
        Tool(
            "screen_calibration",
            "按同一假设公差遍历输入固定电阻的上下限，比较原设定与逐板一次调节。不改原稿。",
            obj(tolerance=dict(type="number", exclusiveMinimum=0, exclusiveMaximum=1),
                basis=dict(type="string", pattern=r"\S")),
            OBJECT,
            lambda t, a, m: t.calibrate(a, m),
            "calculate",
            lambda t, m: t.needs_calibration(m),
            "host / DC tolerance sweep",
        ),
        Tool(
            "screen_stability",
            "根据逐板试算余量计算对称迟滞与峰值噪声的条件上限，不作动态保证。",
            obj(target=dict(enum=["calibrated_corners"])),
            OBJECT,
            lambda t, a, m: t.stability(m),
            "calculate",
            lambda t, m: t.needs_stability(m),
            "host / sampled comparator margins",
        ),
        Tool(
            "record_review",
            "只允许记录与检查结果一致的状态",
            obj(status=dict(type="string", enum=["HOLD", "REJECT"])),
            obj(status=STRING, source_id=STRING),
            record,
            "record",
            lambda t, m: m and m[-1]["tool"] in {"calculate_circuit", "screen_calibration", "screen_stability"},
            "review.report",
            terminal=("HOLD", "REJECT"),
        ),
    )
