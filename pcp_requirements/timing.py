"""Check a held state followed by a bounded transition on the same time base."""
from decimal import Decimal
import re


# Only adjacent clauses in a hard citation. A state required throughout an
# interval (e.g. 始终关闭) is not a transition to complete inside it.
_VALUE = r"\d+(?:\.\d+)?"
_TRANSITION = re.compile(
    rf"(?<!不)(?<!无需)(?<!不要求)保持(?:原输出|输出|原状态|原有状态|导通|开启|高电平|低电平)?"
    rf"(?:至|到)\s*(?P<hold>{_VALUE})\s*ms"
    rf"\s*[,，]\s*(?:并)?(?:须|应)?在\s*(?:(?P<start>{_VALUE})\s*(?:ms)?\s*[~～至]\s*)?"
    rf"(?P<end>{_VALUE})\s*ms\s*(?P<limit>内|前)(?:须|应)?(?P<state>始终|一直|持续)?"
    rf"(?:完成)?(?:全关|关闭|关断|断开|切换)"
    rf"(?:\s*[,，]\s*(?:时钟|计时)误差\s*(?:±|≤|<=)\s*(?P<clock>{_VALUE})\s*ms)?"
    rf"(?:\s*[,，]\s*执行延迟\s*(?:≤|<=|不超过)\s*(?P<delay>{_VALUE})\s*ms)?"
)


def check_window(hold, start, end, *, before=False, clock=None, delay=None):
    """Milliseconds. Trigger at T ± C, then take between 0 and D to finish.

    Require T-C > hold, T-C >= start and T+C+D <= end (strict for 前).
    Unknown bounds remain obligations. Their nonnegative lower bounds can
    disprove feasibility, but cannot prove a concrete implementation safe.
    """
    hold, start, end = map(Decimal, (hold, start, end))
    result = dict(hold_through_ms=str(hold), window_start_ms=str(start),
                  deadline_ms=str(end), before=before)
    if clock is not None:
        result["clock_ms"] = str(clock)
    if delay is not None:
        result["delay_ms"] = str(delay)
    result["missing_bounds"] = [k for k in ("clock_ms", "delay_ms") if k not in result]
    c, d = Decimal(clock or 0), Decimal(delay or 0)
    # The strict hold constraint wins a tie with the inclusive window start.
    first = max(hold, start)
    lower = first + c
    upper = end - c - d
    left = ">" if hold >= start else ">="
    right = "<" if before else "<="
    if upper < lower or (upper == lower and (before or hold >= start)):
        reason = f"必要条件 T{left}{lower} 与 T{right}{upper} 无交集（ms）。"
        return dict(result, status="infeasible", budget_proof=dict(derivation=reason))
    target = (lower + upper) / 2
    result.update(target_ms=str(target), clock_lt_ms=str(target - hold),
                  clock_lte_ms=str(target - start))
    result["clock_plus_delay_lt_ms" if before else "clock_plus_delay_max_ms"] = str(end - target)
    limit = target - first
    operator = "<" if hold >= start else "<="
    result["budget_proof"] = dict(
        clock_operator=operator, clock_limit_ms=str(limit), clock_limit_included=start > hold,
        derivation=(f"候选 T={target}（ms），以下为约束，非实测值。"
                    f"C{operator}{limit} 推出 T-C{left}{first}，"
                    f"C+D{right}{end - target} 推出 T+C+D{right}{end}。"))
    if clock is None or delay is None:
        return dict(result, status="pending_budget")
    return dict(result, status="feasible", earliest_ms=str(target - c),
                latest_ms=str(target + c + d))


def timing_checks(leaves):
    checks = []
    for key, leaf in leaves.items():
        if leaf["priority"] != "hard":
            continue
        for ref in leaf["sources"]:
            for m in _TRANSITION.finditer(ref["quote"]):
                if m["start"] and m["limit"] == "前":
                    continue
                start, end = m["start"] or "0", m["end"]
                if m["state"]:
                    # Already off throughout [a,b] requires completion by a.
                    if not m["start"] or not m[0].startswith(("保持导通", "保持开启")):
                        continue
                    start, end = "0", start
                check = check_window(m["hold"], start, end,
                                     before=m["limit"] == "前", clock=m["clock"], delay=m["delay"])
                checks.append(dict(key=key, source=ref["source"], quote=m[0], **check))
    return checks
