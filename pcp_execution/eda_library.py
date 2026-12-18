"""Read-only JLCEDA library lookup through the existing execution registry."""

import argparse
import json
import re
from types import SimpleNamespace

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
PROPERTIES = dict(
    type="object",
    additionalProperties=False,
    properties=dict(
        lcsc_id=dict(type="string", pattern="^C[0-9]{1,16}$"),
        manufacturer=TEXT,
        mpn=TEXT,
        package=TEXT,
    ),
    anyOf=[dict(required=["lcsc_id"]), dict(required=["mpn"])],
)
QUERY = dict(type="object", oneOf=[obj(keyword=TEXT), obj(properties=PROPERTIES)])
LABEL = dict(type="string", minLength=1, pattern=r"\S")
REF = obj(uuid=LABEL, libraryUuid=LABEL, name=LABEL)
ROW = obj(
    uuid=LABEL,
    libraryUuid=LABEL,
    manufacturer=LABEL,
    mpn=LABEL,
    lcsc_id=PROPERTIES["properties"]["lcsc_id"],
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


def lookup(cli, query):
    query = canonical_query(query)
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


def library_tool(cli=None):
    client = cli or EdaCli()
    return Tool(
        "lookup_eda_component",
        "只读查询嘉立创器件库。传 keyword 或 properties（lcsc_id 或完整 mpn，可附 manufacturer 和 package）。多候选须缩小范围。",
        QUERY,
        OUTPUT,
        lambda t, args, m: (lookup(client, args), None),
        "eda_library_read",
        lambda t, m: True,
        "JLCEDA Pro / lib_Device + lib_Symbol",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keyword")
    parser.add_argument("--lcsc-id")
    parser.add_argument("--mpn")
    parser.add_argument("--manufacturer")
    parser.add_argument("--package")
    args = vars(parser.parse_args())
    keyword = args.pop("keyword")
    props = {k: v for k, v in args.items() if v is not None}
    if (keyword is not None and props) or (
        keyword is None and not {"mpn", "lcsc_id"} & props.keys()
    ):
        parser.error("use --keyword alone, or supply --mpn and/or --lcsc-id with optional filters")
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
