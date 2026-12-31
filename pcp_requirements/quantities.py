"""Quantity spelling, shared units and explicit range boundaries in work orders."""
import re

DIGITS = str.maketrans("零〇一二两三四五六七八九点","001223456789.")
NUMBER = r"[-−]?\d+(?:\.\d+)?"
UNIT = r"(?:[munpkMµμ]?(?:Hz|V|A|F|W|Ω|s)|秒|毫秒|分钟|小时|位|%|℃|°C|mm|cm|[µμ]m)(?![a-zA-Z])"
START = r"(?<![A-Za-z0-9.零〇一二两三四五六七八九十百千万亿点])"
# Do not restart inside a hyphenated identifier before 位 (e.g. 位时序).
# A blanket ban after a dash would also hide real endpoints such as 3V-5V.
START += rf"(?!(?<=[A-Za-z][-‐‑‒–—−－]){NUMBER}\s*位)"
QUANTITY = re.compile(START + rf"({NUMBER}|[零〇一二两三四五六七八九十百千]+(?:点[零〇一二三四五六七八九]+)?)\s*({UNIT})")
PAIR = re.compile(START + rf"({NUMBER})\s*({UNIT})?\s*([×~～至])\s*({NUMBER})\s*({UNIT})")
BRACKETS = re.compile(rf"([\[(（])\s*({NUMBER})\s*({UNIT})?\s*[,，]\s*({NUMBER})\s*({UNIT})?\s*([\])）])\s*({UNIT})?")
INEQUALITY = re.compile(START + rf"({NUMBER})\s*({UNIT})?\s*(<=|≤|<)\s*[\w.]+\s*(<=|≤|<)\s*({NUMBER})\s*({UNIT})")
DIMENSION = re.compile(rf"(?:板厚|直径|半径|孔距|中心距|间距|线宽|钻孔|距板边|宽|长|高|相邻两边)"
                       rf"(?:至少|均为?|各|为|约)?\s*({NUMBER})(?![\d.a-zA-Zµμ%])")
SIZE = re.compile(START + rf"({NUMBER})\s*×\s*({NUMBER})(?![\d.])")


def number_text(raw):
    if raw.startswith(("-", "−")):
        return "-" + number_text(raw[1:])
    whole, _, fraction = raw.translate(DIGITS).partition(".")
    if not whole.isdigit():
        if not re.fullmatch(r"(?:[1-9]千)?(?:0?[1-9]百)?(?:0?[1-9]?十)?0?[1-9]?", whole):
            return raw
        # Preserve ambiguous shorthand such as 一百二.
        if re.search(r"[千百][1-9]$",whole) or re.search(r"千[1-9]十",whole):
            return raw
        total = digit = 0
        for ch in whole:
            if ch.isdigit():
                digit = int(ch)
            else:
                total += (digit or 1) * {"十":10, "百":100, "千":1000}[ch]
                digit = 0
        whole = str(total + digit)
    fraction = fraction.rstrip("0")
    return (whole.lstrip("0") or "0") + ("." + fraction if fraction else "")


def values(text):
    for value, unit in QUANTITY.findall(text):
        yield number_text(value), unit
    for low, first, _, _, unit in PAIR.findall(text):
        if not first:
            yield number_text(low), unit
    for low, high, unit, _, _ in _explicit_intervals(text):
        yield number_text(low), unit
        yield number_text(high), unit


def quantities(text, dimension_unit=None):
    result = {value + unit for value, unit in values(text)}
    if dimension_unit:
        for pattern in (SIZE, DIMENSION):
            for match in pattern.finditer(text):
                if not re.match(rf"\s*(?:{UNIT}|[~～×至])", text[match.end():]):
                    result.update(number_text(v) + dimension_unit for v in match.groups())
    return result


def dimension_unit(order):
    units = {u for source in order["sources"].values()
             for u in re.findall(r"尺寸单位\s*(?:为|是|[:：])?\s*(mm|cm|[µμ]m)(?![a-zA-Z])", source["text"])}
    return next(iter(units)) if len(units) == 1 else None


def _explicit_intervals(text):
    for left, low, first, high, last, right, shared in BRACKETS.findall(text):
        unit = last or shared
        if unit and (not first or first == unit):
            yield low, high, unit, left == "[", right == "]"
    for low, first, left, right, high, unit in INEQUALITY.findall(text):
        if not first or first == unit:
            yield low, high, unit, left != "<", right != "<"


def intervals(text):
    """Keep open/closed flags separate from the set of numeric values."""
    for low, high, unit, left, right in _explicit_intervals(text):
        yield number_text(low) + unit, number_text(high) + unit, left, right
    for m in PAIR.finditer(text):
        low, first, sep, high, unit = m.groups()
        if sep == "×" or first and first != unit:
            continue
        before, after = text[:m.start()].rstrip(), text[m.end():].lstrip()
        left = not before.endswith(("左开右闭", "开区间")) and not after.startswith("左开右闭")
        right = not before.endswith(("左闭右开", "开区间")) and not after.startswith("左闭右开")
        if after.startswith(("开区间", "不含端点", "（不含端点", "(不含端点")):
            left = right = False
        yield number_text(low) + unit, number_text(high) + unit, left, right


def boundary_error(quotes, node):
    sizes = {(number_text(w), number_text(h)) for q in quotes for w, h in SIZE.findall(q)}
    for w, h in SIZE.findall(node["statement"]):
        if sizes and (number_text(w), number_text(h)) not in sizes:
            return f"{w} × {h} 尺寸或顺序与引文不符"
    ranges = [r for q in quotes for r in intervals(q)]
    if not ranges:
        return None
    fields = [node["statement"]] + [v for test in node["acceptance"] for v in test.values()]
    for i, text in enumerate(fields):
        for lo, hi, left, right in intervals(text):
            same = {(l, r) for a, b, l, r in ranges if (a, b) == (lo, hi)}
            if same and (left, right) not in same:
                return f"{lo}～{hi} 端点包含关系与引文不符"
            if not same:
                lower = [r for _, b, _, r in ranges if b == lo]
                upper = [l for a, _, l, _ in ranges if a == hi]
                if lower and upper:
                    if left == any(lower) or right == any(upper):
                        return f"{lo}～{hi} 与相邻区间的端点归属不符"
                elif i == 0:
                    return f"{lo}～{hi} 区间与引文不符"
    return None
