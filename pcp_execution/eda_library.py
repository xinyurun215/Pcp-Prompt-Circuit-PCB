"""Read-only JLCEDA library lookup through the existing execution registry."""

import argparse
import json
from math import isfinite
import re
import sqlite3
from types import SimpleNamespace

from .component_search import FIELDS, check_specs, keyword_properties, local_records, quantity
from .eda_cli import CliError, EdaCli
from .registry import Registry, Tool, Validator, obj


# The offline client does not reliably index partNumber. Use fuzzy discovery
# for MPNs and check the full Manufacturer Part locally, even on exact searches.
_SEARCH = """
const {keyword, properties: p, limit} = __CLI__.args;
const page = [undefined, undefined, undefined, limit, 1];
if (p?.lcsc_id) {
    return await eda.lib_Device.searchByProperties({supplierId: p.lcsc_id}, ...page);
}
if (p?.mpn) {
    const rows = await eda.lib_Device.searchByProperties({partNumber: p.mpn}, ...page);
    if (!Array.isArray(rows) || rows.length) return rows;
}
return await eda.lib_Device.search(keyword ?? p.mpn, ...page);
"""
_DETAIL = """
const {uuid, libraryUuid} = __CLI__.args;
const d = await eda.lib_Device.get(uuid, libraryUuid);
if (!d?.association?.symbol || !d.association.footprint) return null;
const s = d.association.symbol;
const parts = d.subPartNames?.length ? d.subPartNames : [undefined];
const geometry = [];
for (const part of parts) {
    const g = await eda.lib_Symbol.getGeometry(s.uuid, s.libraryUuid, part);
    if (!g?.pins?.length || g.uuid !== s.uuid) return null;
    geometry.push({part:part ?? "", pins:g.pins.map(p=>[p.pinNumber,p.pinName])});
}
return {uuid:d.uuid, libraryUuid:d.libraryUuid, property:d.property,
        symbol:s, footprint:d.association.footprint, geometry};
"""
LIMIT = 20
TEXT = dict(type="string", minLength=1, maxLength=128, pattern=r"^\S(?:[^\x00-\x1f]*\S)?$")
IDENTITY = dict(
    lcsc_id=dict(type="string", pattern="^C[0-9]{1,16}$"),
    manufacturer=TEXT,
    mpn=TEXT,
    package=TEXT,
)
PROPERTIES = dict(
    type="object",
    additionalProperties=False,
    properties=dict(IDENTITY, **dict.fromkeys(FIELDS, TEXT)),
    anyOf=[dict(required=[key]) for key in ("lcsc_id", "mpn", *FIELDS)],
)
QUERY = dict(type="object", oneOf=[obj(keyword=TEXT), obj(properties=PROPERTIES)])
LABEL = dict(type="string", minLength=1, pattern=r"\S")
REF = obj(uuid=LABEL, libraryUuid=LABEL, name=LABEL)
ROW = obj(
    uuid=LABEL,
    libraryUuid=LABEL,
    manufacturer=LABEL,
    mpn=LABEL,
    lcsc_id=IDENTITY["lcsc_id"],
    package=LABEL,
    symbol=REF,
    footprint=REF,
)
ROW_VALIDATOR = Validator(ROW)
PIN = obj(number=LABEL, name=LABEL, part=dict(type="string"))
OUTPUT = dict(
    oneOf=[
        obj(
            state=dict(const="matched"),
            version=LABEL,
            component=ROW,
            pins=dict(type="array", items=PIN, minItems=1),
        ),
        obj(
            state=dict(enum=["no_match", "ambiguous", "incomplete"]),
            version=LABEL,
            candidates=dict(type="array", items=ROW),
            truncated=dict(type="boolean"),
            reason=LABEL,
        ),
        obj(state=dict(const="session_failed"), stage=LABEL, reason=LABEL),
        obj(state=dict(const="not_queried"), reason=LABEL),
    ]
)


def identity(raw):
    props = raw.get("otherProperty") or {}
    return dict(
        manufacturer=props.get("Manufacturer") or raw.get("manufacturer"),
        mpn=props.get("Manufacturer Part") or raw.get("manufacturerId"),
        lcsc_id=props.get("Supplier Part") or raw.get("supplierId"),
        package=props.get("Supplier Footprint") or raw.get("footprintName"),
    )


def summary(raw):
    row = identity(raw)
    for key in ("symbol", "footprint"):
        row[key] = {k: raw[key][k] for k in ("name", "uuid", "libraryUuid")}
    row.update(uuid=raw["uuid"], libraryUuid=raw["libraryUuid"])
    if not ROW_VALIDATOR.is_valid(row):
        raise ValueError("missing_identity")
    return row


def matches(row, query):
    if "keyword" in query:
        return any(
            query["keyword"].casefold() in field.casefold()
            for field in (
                row["mpn"],
                row["lcsc_id"],
                row["manufacturer"],
                row["package"],
                row["symbol"]["name"],
                row["footprint"]["name"],
            )
        )
    return all(row[k].casefold() == v.casefold() for k, v in query["properties"].items())


def read_pins(cli, sid, row):
    key = {k: row[k] for k in ("uuid", "libraryUuid")}
    detail = cli._read(sid, "detail", _DETAIL, key)
    if any(detail[k] != v for k, v in key.items()):
        raise ValueError("device_mismatch")
    if any(row[k] != v for k, v in identity(detail["property"]).items()):
        raise ValueError("identity_mismatch")
    for ref in ("symbol", "footprint"):
        if any(detail[ref][k] != row[ref][k] for k in key):
            raise ValueError("association_mismatch")
    pins = []
    for group in detail["geometry"]:
        if (
            not isinstance(group["pins"], list)
            or not group["pins"]
            or not isinstance(group["part"], str)
        ):
            raise ValueError("missing_pins")
        for pair in group["pins"]:
            if not isinstance(pair, list):
                raise ValueError("invalid_pin")
            number, name = pair
            if not all(isinstance(v, str) and v.strip() for v in (number, name)):
                raise ValueError("invalid_pin")
            pins.append(dict(number=number, name=name, part=group["part"]))
    if not pins:
        raise ValueError("missing_pins")
    return pins


def canonical_query(query):
    # A complete C number is an identifier, not a fuzzy substring.
    keyword = query.get("keyword")
    if len(query) == 1 and isinstance(keyword, str) and re.fullmatch(r"[cC][0-9]{1,16}", keyword):
        return dict(properties=dict(lcsc_id=keyword.upper()))
    if len(query) == 1 and isinstance(keyword, str) and len(keyword) <= 128:
        if props := keyword_properties(keyword):
            return dict(properties=props)
    return query


def search_rows(cli, sid, query, search, *, limit=LIMIT):
    raw = cli._read(sid, "search", _SEARCH, dict(search, limit=limit + 1))
    if not isinstance(raw, list):
        raise CliError("search", "invalid_result")
    rows, partial = [], []
    for item in raw[:limit]:
        fields = None
        try:
            fields = identity(item)
            # A missing field can only affect uniqueness if this row might match.
            if any(isinstance(fields[k], str) and fields[k].strip()
                   and fields[k].casefold() != v.casefold()
                   for k, v in query.get("properties", {}).items()):
                continue
            row = summary(item)
        except (KeyError, ValueError, TypeError, AttributeError):
            partial.append((item, fields))
            continue
        if matches(row, query):
            rows.append(row)
    return rows, partial, len(raw) > limit


def same_device(item, fields, row):
    if any(row[k] != v for k, v in fields.items()):
        return False
    for key in (None, "symbol", "footprint"):
        old, new = (item, row) if key is None else (item.get(key), row[key])
        if not isinstance(old, dict) or old.get("uuid") != new["uuid"]:
            return False
        if old.get("libraryUuid") and old["libraryUuid"] != new["libraryUuid"]:
            return False
    return True


def indexed_lookup(cli, query, stock):
    props = query.get("properties", {})
    wanted = {k: quantity(k, v) for k, v in props.items() if k in FIELDS}
    if None in wanted.values() or {"resistance", "capacitance"} <= wanted.keys():
        return dict(state="not_queried", reason="invalid_engineering_properties")
    if stock is None:
        try:
            version, records = local_records(cli)
        except (OSError, sqlite3.Error, KeyError, ValueError):
            return dict(state="not_queried", reason="local_library_unavailable")
    else:
        if not stock:
            return dict(state="not_queried", reason="empty_snapshot")
        version = next(iter(stock.values()))["row"]["version"]
        records = ((v["row"]["component"], v["description"], {}) for v in stock.values())

    keyword = query.get("keyword", "").casefold()
    filters = {k: v.casefold() for k, v in props.items() if k in IDENTITY}
    identified = bool({"mpn", "lcsc_id"} & filters.keys())
    rows, exact = [], []
    partial = False
    for row, description, attributes in records:
        if any(row[k] and row[k].casefold() != v for k, v in filters.items()):
            continue
        if keyword:
            if row["mpn"].casefold() == keyword:
                exact.append(row)
            if not matches(row, query) and keyword not in description.casefold():
                continue
        if wanted:
            match = check_specs(wanted, description, attributes, identified=identified)
            if match is False:
                continue
            if match is None or not ROW_VALIDATOR.is_valid(row):
                partial = True
                continue
        rows.append(row)
        if len(rows) > LIMIT and not keyword:
            break
    rows = exact or rows
    result = dict(version=version, candidates=rows[:LIMIT], truncated=len(rows) > LIMIT)
    if len(rows) > 1:
        return dict(result, state="ambiguous", reason="search_limit" if result["truncated"] else "multiple_candidates")
    if partial:
        return dict(result, state="incomplete", reason="missing_or_conflicting_fields")
    if not rows:
        return dict(result, state="no_match", reason="no_matching_record")
    row = rows[0]
    if stock is not None:
        record = stock.get(row["lcsc_id"], {}).get("row")
        if not record or record["component"] != row or not record.get("pins"):
            return dict(result, state="incomplete", reason="invalid_device_detail")
        return record
    # Discovery alone must never supply pin evidence. Confirm the same device
    # in a blank session, including all three UUIDs and its actual symbol pins.
    confirmed = lookup(cli, dict(properties=dict(lcsc_id=row["lcsc_id"])))
    if confirmed["state"] == "session_failed":
        return confirmed
    if (confirmed["state"] != "matched" or confirmed["version"] != version
            or not same_device(row, {k: row[k] for k in IDENTITY}, confirmed["component"])):
        return dict(result, state="incomplete", reason="unconfirmed_library_record")
    return confirmed


def lookup(cli, query, *, stock=None):
    query = canonical_query(query)
    if stock is not None or FIELDS.keys() & query.get("properties", {}).keys():
        return indexed_lookup(cli, query, stock)
    try:
        with cli.blank_session() as (sid, version):
            rows, partial, truncated = search_rows(cli, sid, query, query)
            supplier = query.get("properties", {}).get("lcsc_id")
            if supplier and not truncated and not rows and len(partial) == 1:
                # Supplier searches can omit libraryUuid. Re-read by the returned MPN,
                # but still filter by the original ID and verify all three UUIDs.
                item, fields = partial[0]
                if fields and fields["lcsc_id"] == supplier and Validator(PROPERTIES).is_valid(fields):
                    search = dict(properties=dict(mpn=fields["mpn"]))
                    # A popular MPN can span more than one discovery page. Keep
                    # the exact supplier filter and refuse truncated confirmations.
                    rows, partial, truncated = search_rows(cli, sid, query, search, limit=100)
                    if not truncated and len(rows) <= 1 and (
                        not rows or partial or not same_device(item, fields, rows[0])
                    ):
                        return dict(state="incomplete", version=version, candidates=[],
                                    truncated=False, reason="unconfirmed_supplier_record")
            result = dict(version=version, candidates=rows, truncated=truncated)
            if len(rows) > 1:
                return dict(result, state="ambiguous", reason="multiple_candidates")
            if truncated or partial:
                return dict(
                    result,
                    state="incomplete",
                    reason="search_limit" if truncated else "missing_fields",
                )
            if not rows:
                return dict(result, state="no_match", reason="no_matching_record")
            try:
                pins = read_pins(cli, sid, rows[0])
            except (KeyError, ValueError, TypeError, AttributeError):
                return dict(result, state="incomplete", reason="invalid_device_detail")
            return dict(state="matched", version=version, component=rows[0], pins=pins)
    except CliError as exc:
        return dict(state="session_failed", stage=exc.stage, reason=exc.reason)


def geometry_issue(record):
    """Check a frozen footprint against the symbol's physical pin numbers."""
    def rectangle(coords):
        return (isinstance(coords, (list, tuple)) and len(coords) == 4
                and all(type(v) in (int, float) and isfinite(v) for v in coords)
                and coords[0] < coords[2] and coords[1] < coords[3])

    geometry = record.get("geometry") if isinstance(record, dict) else None
    if not isinstance(geometry, dict) or not geometry:
        return "missing_geometry"
    box, pads = geometry.get("box"), geometry.get("pads")
    if not rectangle(box):
        return "invalid_footprint_box"
    if not isinstance(pads, dict) or not pads:
        return "missing_pads"
    row = record.get("row")
    pins = row.get("pins") if isinstance(row, dict) else None
    if not isinstance(pins, list) or len(pins) != len(pads):
        return "pad_pin_mismatch"
    numbers = [p.get("number") if isinstance(p, dict) else None for p in pins]
    if not all(isinstance(n, str) and n.strip() for n in numbers) or set(numbers) != pads.keys():
        return "pad_pin_mismatch"
    for pad in pads.values():
        if not rectangle(pad):
            return "invalid_pad_geometry"
        if not (box[0] <= pad[0] and box[1] <= pad[1] and pad[2] <= box[2] and pad[3] <= box[3]):
            return "pad_outside_footprint"
    return None


def library_tool(cli=None, *, stock=None, require_geometry=False):
    if require_geometry and stock is None:
        raise ValueError("geometry_requires_stock")
    client = (cli or EdaCli()) if stock is None else None

    def search(task, args, memory):
        if stock is None:
            return lookup(client, args), None
        result = lookup(None, args, stock=stock)
        if require_geometry and result["state"] == "matched":
            row = result["component"]
            if issue := geometry_issue(stock[row["lcsc_id"]]):
                result = dict(state="incomplete", reason=issue, version=result["version"],
                              candidates=[row], truncated=False)
        elif require_geometry and result["state"] == "ambiguous":
            # Keep every visible candidate and the original truncation decision.
            for row in result["candidates"]:
                code = row["lcsc_id"]
                if issue := geometry_issue(stock.get(code)):
                    result["reason"] += f"; {code}:{issue}"
        return result, None

    return Tool(
        "lookup_eda_component",
        "只读查库。用 keyword 搜型号，或 properties 按 lcsc_id、完整 mpn 或带单位的工程属性精确组合筛选："
        "resistance 阻值、capacitance 容值、tolerance 精度、rated_power 功率、rated_voltage 电压、"
        "rated_current 电流，可附 manufacturer 和 package。多候选或截断须缩小范围，not_queried 表示未查。"
        + ("整板模式要求封装几何可用且焊盘与引脚一致。reason 中标记几何问题的器件须换型。" if require_geometry else ""),
        QUERY,
        OUTPUT,
        search,
        "eda_library_read",
        lambda t, m: True,
        "JLCEDA Pro / frozen library" if stock is not None else "JLCEDA Pro / local index + lib_Device + lib_Symbol",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keyword")
    parser.add_argument("--lcsc-id")
    parser.add_argument("--mpn")
    parser.add_argument("--manufacturer")
    parser.add_argument("--package")
    for key in FIELDS:
        parser.add_argument("--" + key.replace("_", "-"))
    args = vars(parser.parse_args())
    keyword = args.pop("keyword")
    props = {k: v for k, v in args.items() if v is not None}
    if keyword is not None and props:
        parser.error("use --keyword alone or supply properties")
    query = dict(keyword=keyword) if keyword is not None else dict(properties=props)
    task = SimpleNamespace(permissions={"eda_library_read"})
    try:
        result, _ = Registry(library_tool()).invoke(task, "lookup_eda_component", query, [])
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["state"] == "matched" else 1


if __name__ == "__main__":
    raise SystemExit(main())
