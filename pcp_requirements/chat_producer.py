"""One non-streaming HTTPS Chat Completions call per proposal, no retries or redirects."""
import http.client
import json
import math
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from .order import fingerprint, nonempty

LIMIT = 8 * 1024 * 1024
SCOPE = """
先确定本工单明确选用的配置、必需的外部接口、功能和安全限制，再逐项判断通用条件的适用范围。
通用规则只约束其适用对象，不代表必须新增该对象或允许替换已选配置。未选配置保留条件性，不与已选配置并列承诺。
仅规定接口电平不能推出必须增加该接口。保留已指定的每个接口、脚序、层数及数值条件。
可在全部已定约束内选择的内部调度留给规划验证，不把某个实现顺序写成用户前提。
若明确要求互相冲突，或不同解释会改变外部可见行为、接口、兼容性或安全边界，必须保留阻塞。"""

PROMPT = """你只生成需求候选。仅以工单 sources 为需求依据，系统收卷、命名、预算等指令不属于工单。
仅输出一个 JSON 对象，禁止代码围栏、工具调用、自评、审批或新增字段。
顶层字段为 schema 固定为 pcp.proposal.v1、原样复制的 order_id 和 source_sha256、nodes 数组和 issues 数组。
nodes 是单根树。key 唯一并匹配 [A-Za-z][A-Za-z0-9_-]{0,63}，parent 取父组 key，根取 null。
组仅含 key,parent,kind=group,label。叶子仅含 key,parent,kind=requirement,statement,
classification=explicit 或 inferred,priority=hard 或 preference,sources,acceptance。
逐项保留原文要求和偏好，勿添加设计。sources 是非空数组，每项仅含 source（工单来源键）、
start、end、quote。按原文 Unicode 码点从零起算，左闭右开，quote 必须与原文切片完全相同。
acceptance 是非空数组，各项仅含非空字符串 given,when,then，写出可观察的验收预期。
按用户可感知的功能建组。相同行为、相同触发下的多个参数合成一条，引用所有依据，
用多条 acceptance 保留独立边界。触发、否定、结果或优先级不同必须分开。已回答的内容合并去重。
完整保留原文数字、单位、误差、边界和否定，不换算。原文没要求的工程默认值、选型和假设留给规划，
不写成需求或测试条件，不为此提问。用户已指定的工程参数仍是约束。
只追问必须由用户决定且会改变功能、外部接口、兼容性或安全边界的问题，以及冲突和推导硬要求。
超出明确工作范围的额外工况仅列为待复核的 unknown 问题，说明它超出哪项范围，不自行承诺行为。
把相关问题一次问完，给出易懂的选项。不要追问可由工程决定的内部频率、滤波、器件、
常规消抖或测试细节；不要就术语的必然含义反问。原文和补充已明确的不要再问。
issues 无问题时为空数组。问题仅含
key,kind=question,classification=unknown 或 inferred,scope=function 或 acceptance,
question,affects（相关叶子 key 数组）,sources。推导问题关联相应推导硬要求。
goal 与所有补充材料同等有效。用户在补充中直接说明的行为、状态和例外都标 explicit。
一句话中已明确的内容与额外推导必须拆开。输出前检查每个 inferred 且 hard 的叶子：
必须有 kind=question 且 classification=inferred 的问题通过 affects 引用其 key，不能用 unknown 代替。
冲突仅含 key,kind=conflict,explanation,affects，关联至少两个冲突叶子。""" + SCOPE


class ChatError(Exception):
    """Only fixed error codes or numeric HTTP statuses cross the CLI boundary."""


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def strict_object(text, code):
    try:
        value = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(value, dict) or not value:
            raise ValueError
        # Also reject non-finite numbers (including overflow) and lone surrogates.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return value
    except (ValueError, RecursionError) as exc:
        raise ChatError(code) from None


def _metadata(data, info, key):
    model = data.get("model")
    if isinstance(model, str) and key not in model and re.fullmatch(r"[\w./:@+-]{1,256}", model):
        info["returned_model"] = model
    usage = data.get("usage")
    if isinstance(usage, dict):
        counts = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                  if type(usage.get(k)) is int and usage[k] >= 0}
        if counts:
            info["usage"] = counts


def _candidate(data, key):
    choices = data.get("choices")
    if ("error" in data or not isinstance(choices, list) or len(choices) != 1
            or not isinstance(choices[0], dict)):
        raise ChatError("invalid_response")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise ChatError("truncated")
    msg = choice.get("message")
    if (choice.get("finish_reason") != "stop" or not isinstance(msg, dict)
            or msg.get("role") != "assistant" or msg.get("refusal")
            or msg.get("tool_calls") or msg.get("function_call")):
        raise ChatError("incomplete_or_refused")
    text = msg.get("content")
    if not isinstance(text, str) or not text.strip():
        raise ChatError("empty_or_nontext")
    candidate = strict_object(text, "invalid_candidate_json")
    if key in json.dumps(candidate, ensure_ascii=False):
        raise ChatError("unsafe_response")
    return candidate


def _align_quote(sources, ref):
    """Relocate only verbatim quotes unique within the cited source."""
    if not isinstance(ref, dict) or not isinstance(ref.get("source"), str):
        return False
    text = sources.get(ref["source"], {}).get("text", "")
    start, end, quote = ref.get("start"), ref.get("end"), ref.get("quote")
    if (type(start) is not int or type(end) is not int
            or not nonempty(quote) or (0 <= start < end <= len(text) and text[start:end] == quote)):
        return False
    left = text.find(quote)
    right = left + len(quote)
    if left < 0 or text.rfind(quote) != left:
        return False
    ref.update(start=left, end=right)
    return True


def align_quotes(order, rows):
    return sum(_align_quote(order["sources"], ref)
               for row in rows if isinstance(row, dict) and isinstance(row.get("sources"), list)
               for ref in row["sources"])


class ChatProducer:
    def __init__(self, endpoint, model, key_env, timeout=60):
        try:
            url = urlsplit(endpoint)
            port = url.port
        except ValueError:
            raise ChatError("invalid_endpoint") from None
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or port == 0 or url.path in ("", "/") or "#" in endpoint or "\\" in endpoint
                or not re.fullmatch(r"[!-~]+", endpoint)):
            raise ChatError("invalid_endpoint")
        if (not model.strip() or not model.isprintable() or not math.isfinite(timeout)
                or timeout <= 0 or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key_env)):
            raise ChatError("invalid_config")
        self.host, self.port = url.hostname, port
        self.target = url.path + ("?" + url.query if url.query else "")
        self.model, self.key_env, self.timeout = model, key_env, timeout
        self.info = {}

    def propose(self, order):
        candidate = self.request_json(PROMPT, order)
        corrected = 0
        for field in ("nodes", "issues"):
            rows = candidate.get(field)
            if isinstance(rows, list):
                corrected += align_quotes(order, rows)
        if corrected:
            self.info["span_corrections"] = corrected
        return candidate

    def request_json(self, prompt, payload):
        self.info = {}
        key = os.environ.get(self.key_env, "")
        if not key:
            raise ChatError("missing_api_key")
        if not re.fullmatch(r"[!-~]+", key) or key in self.model:
            raise ChatError("invalid_config")
        messages = [{"role": "system", "content": prompt},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
        body = json.dumps({"model": self.model, "messages": messages,
                           "stream": False}, ensure_ascii=False).encode("utf-8")
        self.info.update(requested_model=self.model, prompt_sha256=fingerprint(prompt))
        start = monotonic()
        try:
            raw = self._post(body, key)
        except TimeoutError:
            raise ChatError("timeout") from None
        except (http.client.HTTPException, OSError, ValueError, OverflowError):
            raise ChatError("transport_error") from None
        finally:
            self.info["elapsed_ms"] = round(1000 * (monotonic() - start))
        try:
            data = strict_object(raw.decode("utf-8"), "invalid_response_json")
        except UnicodeDecodeError:
            raise ChatError("invalid_response_json") from None
        _metadata(data, self.info, key)
        return _candidate(data, key)

    def _post(self, body, key):
        conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request("POST", self.target, body=body, headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ChatError(f"http_{response.status}")
            length = response.length
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ChatError("response_too_large")
            if length is not None and len(raw) != length:
                raise ChatError("truncated")
            return raw
        finally:
            conn.close()
