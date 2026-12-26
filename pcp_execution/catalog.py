"""Local, source-linked supplier facts. Import is explicit, design and review are offline."""
import argparse
import json
import re
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from urllib import request
from http.client import HTTPException

from pcp_planning.__main__ import read_json
from .documents import atomic, sha, parse_pdf, identify, pin_rows, sources
from .ordering import Rows
from .pin_review import require
from .vendor import NoRedirect

ROOT = Path(__file__).resolve().parents[1] / "v2-evidence" / "catalog"
BRANDS = {
    "uni-royal(uniroyal elec)": "uni-royal", "uni-royal(厚声)": "uni-royal",
    "texas instruments": "ti", "ti(德州仪器)": "ti",
    "global connector technology": "gct", "senba sensing tech": "森霸",
    "stmicroelectronics": "st", "st(意法半导体)": "st",
    "alpha & omega semicon": "aos", "hubei kento elec": "kento",
    "samsung(三星)": "samsung electro-mechanics", "xfcn(兴飞)": "xfcn",
    "yxc(扬兴晶振)": "yxc crystal oscillators", "韩国韩荣": "korean hroparts elec",
}


def brand(name):
    key = name.strip().casefold()
    return BRANDS.get(key, key)


def origin(code):
    require(re.fullmatch(r"C[0-9]{1,16}", code), "invalid_supplier_id")
    return "https://jlcpcb.com/partdetail/" + code


def parse(data, component):
    require(0 < len(data) <= 3000000, "invalid_catalog_size")
    text = data.decode("utf8")
    products = []
    for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', text, re.S):
        item = json.loads(raw)
        if isinstance(item, dict) and item.get("@type") == "Product":
            products.append(item)
    require(len(products) == 1, "ambiguous_product")
    item = products[0]
    require(item["sku"] == component["lcsc_id"] and item["mpn"] == component["mpn"],
            "catalog_identity_mismatch")
    parser = Rows()
    parser.feed(text)
    facts = {}
    for row in parser.rows:
        if len(row) != 3 or row[0] or row[1:] == ["Attributes", "Value"]:
            continue
        _, label, value = row
        require(0 < len(label) <= 100 and 0 < len(value) <= 160, "invalid_attribute")
        require(facts.setdefault(label, value) == value, "conflicting_attributes")
    require(brand(facts["Manufacturer"]) == brand(item["brand"]["name"]) == brand(component["manufacturer"])
            and facts["Package"].replace("Plugin,", "插件,") == component["package"],
            "catalog_identity_mismatch")
    require(3 < len(facts) <= 100 and "Category" in facts, "missing_catalog_attributes")
    return facts


def fetch(url):
    with request.build_opener(NoRedirect()).open(url, timeout=15) as response:
        require(response.code == 200 and response.headers.get_content_type() == "text/html",
                "invalid_catalog_response")
        return response.read(3000001)


def import_part(component):
    return archive(component, fetch(origin(component["lcsc_id"])))


def archive(component, data):
    code = component["lcsc_id"]
    url = origin(code)
    record = dict(component=component, url=url, sha256=sha(data), attributes=parse(data, component),
                  retrieved_at=datetime.now(timezone.utc).isoformat(), scope="catalog_only")
    ROOT.mkdir(parents=True, exist_ok=True)
    if (ROOT/"reviewed"/(code+".json")).exists():
        old = lookup(component, [])
        require(old and old.get("attributes") == record["attributes"], "catalog_changed_needs_review")
        return read_json(ROOT/(code+".json"))
    atomic(ROOT / (record["sha256"] + ".bin"), data)
    atomic(ROOT / (code + ".json"), json.dumps(record, ensure_ascii=False, indent=2).encode())
    return record


def reviewed(component, digest):
    """Load a separately maintained source, never turn supplier attributes into guarantees."""
    path = ROOT / "reviewed" / (component["lcsc_id"] + ".json")
    if not path.exists():
        return None
    doc = read_json(path)
    key = doc["sha256"]
    require(doc["component"] == component and doc["catalog_sha256"] == digest
            and re.fullmatch("[a-f0-9]{64}", key) and doc["url"].startswith("https://")
            and doc["artifact"] in ("pdf", "web_extract"), "invalid_reference")
    suffix = ".pdf" if doc["artifact"] == "pdf" else ".json"
    data = (path.parent / (key+suffix)).read_bytes()
    require(sha(data) == key, "invalid_reference")
    if suffix == ".json":
        require(json.loads(data) == {k: v for k, v in doc.items() if k != "sha256"}, "invalid_reference")
    else:
        require(data.startswith(b"%PDF"), "invalid_reference")
    return doc


@lru_cache(maxsize=3)
def _numbered_table(data, mpn, package, url):
    part = dict(manufacturer="ti", mpn=mpn, package=package)
    require(url in sources(part), "unknown_origin")
    pages = parse_pdf(data)
    order = identify(part, pages)
    tables = [(n, {k: v["symbol"] for k, v in rows.items()}) for n, text in pages.items()
              if (rows := pin_rows(text, order, part))]
    require(tables and all(pins == tables[0][1] for _, pins in tables), "ambiguous_pin_table")
    return dict(order_page=order["page"], pin_page=tables[0][0], pins=tables[0][1])


def lookup(component, pins):
    code = component["lcsc_id"]
    url = origin(code)
    path = ROOT / (code + ".json")
    if not path.exists():
        return None
    try:
        record = read_json(path)
        digest = record["sha256"]
        require(record["component"] == component and record["url"] == url
                and re.fullmatch("[a-f0-9]{64}", digest), "catalog_binding_mismatch")
        data = (ROOT / (digest + ".bin")).read_bytes()
        require(sha(data) == digest and parse(data, component) == record["attributes"],
                "invalid_catalog_snapshot")
        facts = record["attributes"]
        conflicts = []
        count = re.fullmatch(r"(\d+)P", facts.get("Number of Contacts", ""))
        contacts = {p["number"] for p in pins if re.fullmatch(r"[AB](?:[1-9]|1[0-2])", p["number"])}
        if count and facts.get("Connector Type") == "Type-C" and contacts and int(count[1]) != len(contacts):
            conflicts.append(dict(field="Number of Contacts", catalog=int(count[1]), library=len(contacts)))
        result = dict(component=component, url=url, sha256=digest, retrieved_at=record["retrieved_at"],
                      attributes=facts, conflicts=conflicts, scope="catalog_only")
        if doc := reviewed(component, digest):
            result["reviewed"] = doc
            if doc["artifact"] == "pdf" and brand(component["manufacturer"]) == "ti":
                data = (ROOT/"reviewed"/(doc["sha256"]+".pdf")).read_bytes()
                require(sha(data) == doc["sha256"], "invalid_reference")
                table = _numbered_table(data, component["mpn"], component["package"], doc["url"])
                if table["pins"] == {pin["number"]:pin["name"] for pin in pins} and len(pins) == len(table["pins"]):
                    result["pin_table"] = table
                elif pins:
                    conflicts.append(dict(field="pin_table", catalog=table["pins"],
                                          library={p["number"]:p["name"] for p in pins}))
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return dict(scope="unverified", reason="invalid_catalog_snapshot")


def main():
    from .design import identity
    from .revision import audit, read_candidate

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "run", "dc"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--fetch", action="store_true", help="Fetch the pending supplier IDs from JLCPCB")
    args = parser.parse_args()
    raw, _, events = read_candidate(args.inputs, args.run)
    report = audit(args.inputs, raw, events, dc=read_json(args.dc))
    require("dc" in report and not report["submission_issues"], "incomplete_inputs")
    seen = set()
    for part in json.loads(raw)["parts"]:
        code = part["lcsc_id"]
        if part["ref"] not in report["library_checked"] or code in seen:
            continue
        seen.add(code)
        component = identity(part)
        if args.fetch and part["ref"] in report["pending"]:
            try:
                import_part(component)
            except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError) as exc:
                print(code, "unverified", type(exc).__name__, getattr(exc, "code", ""))
                continue
        result = lookup(component, part["pins"])
        if result or part["ref"] in report["pending"]:
            print(code, part["mpn"], json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
