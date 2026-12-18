"""Read-only manufacturer PDF / JLCEDA cross-check for one orderable part."""

import argparse
import http.client
import json
import re
from pathlib import Path
from types import SimpleNamespace

from .documents import Documents, maker, ordering_row
from .eda_library import PROPERTIES, OUTPUT, library_tool
from .ordering import ordering
from .pin_review import norm, require
from .registry import Registry, Tool, obj, OBJECT, STRINGS

INPUT = obj(**PROPERTIES["properties"])
FIELDS = ("manufacturer", "mpn", "package", "pins")
STATUS = dict(enum=["matched", "unverified", "mismatch"])
REPORT = obj(
    state=STATUS,
    requested=INPUT,
    library=OUTPUT,
    checks=obj(**{k: STATUS for k in FIELDS}),
    documents=dict(type="array", items=OBJECT),
    ordering=OBJECT,
    pin_checks=dict(type="array", items=OBJECT),
    reasons=STRINGS,
    release=dict(const=False),
)
ALIASES = {
    "ti(德州仪器)": "ti",
    "nexperia(安世)": "nexperia",
    "onsemi(安森美)": "onsemi",
    "st(意法半导体)": "st",
}
BRANDS = {
    "ti": r"Texas Instruments|www\.ti\.com",
    "nexperia": r"Nexperia",
    "onsemi": r"onsemi|ON Semiconductor",
    "st": r"STMicroelectronics|www\.st\.com",
}


def brand(part):
    value = maker(part)
    return ALIASES.get(value, value)


def package(value):
    # JLC may display both family and lead count, e.g. SOT-23(SOT-23-3).
    text = value.strip().upper()
    pair = re.fullmatch(r"([A-Z0-9-]+)\((\1-\d+)\)", text)
    return pair[2] if pair else text


def fits(value, order):
    text = package(value)
    suffix = "-" + str(order["count"])
    base = order["package"]
    variants = {base, re.sub(r"(?<=[A-Z])(?=\d)", "-", base, count=1)}
    return text in variants or (
        text.endswith(suffix) and text[: -len(suffix)] in variants
    )


def compare_pins(pins, expected, report):
    by_number = {}
    for pin in pins:
        by_number.setdefault(pin["number"], []).append(pin["name"])
    symbols = {norm(s) for s in expected.values()}
    for num in sorted(expected.keys() | by_number.keys()):
        names = by_number.get(num, [])
        target = expected.get(num)
        if not target or not names or len(names) != 1:
            state = "mismatch"
        elif norm(names[0]) == norm(target):
            state = "matched"
        elif norm(names[0]) in symbols:
            state = "mismatch"
        else:
            # Unrecognized shorthand does not prove an electrical conflict.
            state = "unverified"
        report["pin_checks"].append(
            dict(number=num, library=names, manual=target, state=state)
        )
        if state != "matched":
            report["reasons"].append(f"pin_{state}:{num}")
    report["checks"]["pins"] = overall(c["state"] for c in report["pin_checks"])


def overall(states):
    states = set(states)
    if "mismatch" in states:
        return "mismatch"
    return "matched" if states == {"matched"} else "unverified"


def check_manual(args, record, cache, offline, report):
    checks = report["checks"]
    reasons = report["reasons"]
    row = record["component"]
    vendor = brand(args)
    mpn = args["mpn"]
    for field, ok in (
        ("manufacturer", brand(row) == vendor),
        ("mpn", row["mpn"] == mpn),
    ):
        if not ok:
            checks[field] = "mismatch"
            reasons.append("library_" + field + "_mismatch")
    if "mismatch" in checks.values():
        return
    require(vendor in BRANDS, "unsupported_manufacturer")
    opn_package = None
    if vendor == "nexperia" and "," in mpn:
        mpn, opn_package = ordering(mpn, cache / "opn", offline, report["ordering"])
    part = dict(manufacturer=vendor, mpn=mpn, package=package(row["package"]))
    docs = Documents(cache / "cache", part)
    require(docs.urls, "unsupported_order_code")
    for url in docs.urls:
        doc = docs.safe_fetch(url, offline=offline)
        report["documents"].append(doc)
        if doc.get("reason") == "package_mismatch":
            checks["package"] = "mismatch"
            reasons.append("manual_package_mismatch")
            doc["order"] = ordering_row(part, docs.load(url, doc["sha256"]))
            return
        if doc["state"] == "identified":
            break
    else:
        reasons.extend(d["reason"] for d in report["documents"])
        return
    pages = docs.load(url, doc["sha256"])
    brand_hit = next(
        (
            (n, m[0])
            for n, text in pages.items()
            if (m := re.search(r"\b(?:" + BRANDS[vendor] + r")\b", text, re.I))
        ),
        None,
    )
    require(brand_hit, "missing_manufacturer")
    doc["manufacturer"] = dict(page=brand_hit[0], quote=brand_hit[1])
    checks["manufacturer"] = checks["mpn"] = "matched"
    order = doc["order"]
    packages = {
        "requested": args["package"],
        "library": row["package"],
        "footprint": row["footprint"]["name"].split("_", 1)[0],
    }
    if opn_package:
        packages["ordering"] = opn_package
    bad = [k for k, v in packages.items() if not fits(v, order)]
    checks["package"] = "mismatch" if bad else "matched"
    reasons.extend(k + "_package_mismatch" for k in bad)
    for page, text in pages.items():
        table = docs.table(doc, page, text, order)
        if table:
            doc.update(pin_page=page, pins=table)
            expected = docs.verify_table(doc, page)
            compare_pins(record["pins"], expected, report)
            return
    reasons.append("missing_pin_table")


def crosscheck_tool(cache, *, cli=None, offline=False):
    library = Registry(library_tool(cli))

    def check(task, args, memory):
        record, _ = library.invoke(
            task,
            "lookup_eda_component",
            dict(properties=dict(lcsc_id=args["lcsc_id"])),
            [],
        )
        # Some supplier-ID search results omit symbol/footprint fields even
        # when the full order code returns a complete, readable device.
        if record.get("reason") == "missing_fields" and not record["candidates"]:
            alternate, _ = library.invoke(
                task, "lookup_eda_component", dict(properties=dict(mpn=args["mpn"])), []
            )
            if (alternate["state"] == "matched"
                    and alternate["component"]["lcsc_id"] == args["lcsc_id"]
                    and alternate["component"]["mpn"] == args["mpn"]):
                record = alternate
        report = dict(
            requested=args,
            library=record,
            checks=dict.fromkeys(FIELDS, "unverified"),
            documents=[],
            ordering={},
            pin_checks=[],
            reasons=[],
            release=False,
        )
        if record["state"] != "matched":
            report["reasons"].append(record["reason"])
        else:
            try:
                check_manual(args, record, Path(cache), offline, report)
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                IndexError,
            ) as e:
                reason = (
                    str(e)
                    if isinstance(e, ValueError) and re.fullmatch("[a-z_]+", str(e))
                    else type(e).__name__
                )
                report["reasons"].append(reason)
                if reason in {"opn_type_mismatch", "conflicting_order_codes"}:
                    report["checks"]["mpn"] = "mismatch"
                if reason == "conflicting_evidence":
                    report["checks"]["pins"] = "mismatch"
        report["state"] = overall(report["checks"].values())
        return report, None

    return Tool(
        "crosscheck_component",
        "只读核对嘉立创编号、厂家、完整订货号、封装与逐脚手册证据。",
        INPUT,
        REPORT,
        check,
        "verify",
        lambda task, m: {"eda_library_read", "discover", "read"} <= task.permissions
        and (offline or "fetch" in task.permissions),
        "JLCEDA Pro / manufacturer ordering and V2 PDF",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in INPUT["required"]:
        parser.add_argument("--" + field.replace("_", "-"), required=True)
    parser.add_argument("--cache", default="v2-evidence")
    parser.add_argument(
        "--offline", action="store_true", help="Use only cached manufacturer evidence"
    )
    args = vars(parser.parse_args())
    offline = args.pop("offline")
    tool = crosscheck_tool(args.pop("cache"), offline=offline)
    task = SimpleNamespace(
        permissions={"eda_library_read", "discover", "read", "verify"}
        | (set() if offline else {"fetch"})
    )
    try:
        result, _ = Registry(tool).invoke(task, tool.name, args, [])
    except ValueError as e:
        parser.error(str(e))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["state"] == "matched" else 1


if __name__ == "__main__":
    raise SystemExit(main())
