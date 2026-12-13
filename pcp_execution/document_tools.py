"""Read-only document tools. The model only sees integer IDs scoped to the active part."""

from .registry import Tool, STRING, OBJECT, obj
from .pin_review import require

POSITIVE = dict(type="integer", minimum=1)
ROWS = dict(type="array", items=OBJECT)


def current(memory):
    return next(
        (
            e["result"]
            for e in reversed(memory)
            if e["tool"] == "fetch_datasheet" and e["result"]["state"] == "identified"
        ),
        None,
    )


def remaining(task, memory):
    seen = {e["args"]["candidate"] for e in memory if e["tool"] == "fetch_datasheet"}
    return {i: url for i, url in enumerate(task.docs.urls, 1) if i not in seen}


def discover(task, args, memory):
    require(args["mpn"] == task.identity["mpn"], "argument_mismatch")
    candidates = [
        dict(candidate=i, url=url) for i, url in remaining(task, memory).items()
    ]
    return (
        dict(
            part=task.identity,
            candidates=candidates,
            state="candidates" if candidates else "unverified",
        ),
        None,
    )


def fetch(task, args, memory):
    require(args["candidate"] in remaining(task, memory), "argument_mismatch")
    url = remaining(task, memory)[args["candidate"]]
    return (
        task.docs.safe_fetch(
            url, refresh=task.refresh and not task.restoring, offline=task.restoring
        ),
        None,
    )


def search(task, args, memory):
    return task.docs.search(current(memory), args["keyword"]), None


def read(task, args, memory):
    return task.docs.read(current(memory), args["page"], args.get("offset", 0)), None


def document_tools():
    source = dict(url=STRING, sha256=STRING)
    fetched = dict(
        type="object",
        required=["state", "url"],
        properties=dict(
            **source,
            state=dict(enum=["unverified", "identified"]),
            order=OBJECT,
            pages=POSITIVE,
            reason=STRING,
            errno={}
        ),
        additionalProperties=False,
        **{
            "if": {"properties": {"state": {"const": "identified"}}},
            "then": {"required": ["sha256", "pages", "order"]},
            "else": {"required": ["reason"]},
        }
    )
    return [
        Tool(
            "search_datasheet",
            "按当前厂家、封装和完整料号解析官方候选链接，候选不等于证据。",
            obj(mpn=STRING),
            obj(part=OBJECT, candidates=ROWS, state=STRING),
            discover,
            "discover",
            lambda t, m: not current(m)
            and not any(e["tool"] == "search_datasheet" for e in m),
            "vendor URL resolver",
        ),
        Tool(
            "fetch_datasheet",
            "下载或复用候选编号对应的厂家 PDF，核实完整订货号、封装与脚数。",
            obj(candidate=POSITIVE),
            fetched,
            fetch,
            "fetch",
            lambda t, m: not current(m) and remaining(t, m),
            "vendor HTTPS and SHA-256",
            "unverified",
        ),
        Tool(
            "search_document",
            "按一个原文关键词定位手册页，例如 Pin、Electrical。",
            obj(keyword=dict(type="string", minLength=1, maxLength=48, pattern=r"\S")),
            obj(**source, hits=ROWS, total=dict(type="integer")),
            search,
            "read",
            lambda t, m: current(m),
            "PDF full-text index",
        ),
        Tool(
            "read_document_section",
            "按物理页码读取原文、引脚和参数。offset 可选，默认 0，续读加 900。",
            dict(
                obj(page=POSITIVE),
                properties=dict(page=POSITIVE, offset=dict(type="integer", minimum=0)),
            ),
            obj(
                **source,
                page=POSITIVE,
                offset=dict(type="integer"),
                quote=STRING,
                more=dict(type="boolean"),
                pins=OBJECT,
                parameters=ROWS
            ),
            read,
            "read",
            lambda t, m: current(m),
            "PDF page and table",
        ),
    ]
