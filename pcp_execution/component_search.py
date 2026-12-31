"""Exact engineering filters over frozen descriptions and the local standard library."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from fractions import Fraction
from pathlib import Path


# Keep the dimensions separate. DCR, overload voltage and peak dissipation
# are not substitutes for the nominal value or rating.
FIELDS = {
    "resistance": ("Ω", "阻值", "Resistance"),
    "capacitance": ("F", "容值", "Capacitance"),
    "tolerance": ("%", "精度", "Tolerance"),
    "rated_voltage": ("V", "额定电压", "Voltage Rated", "Rated Voltage", "Voltage - Rated"),
    "rated_current": ("A", "额定电流", "Rated Current", "Current Rating"),
    "rated_power": ("W", "功率", "额定功率", "Power(Watts)", "Power (Watts)", "Power Rating"),
}
SCALE = {"p": -12, "n": -9, "u": -6, "m": -3, "": 0, "k": 3, "K": 3, "M": 6}


def quantity(field, text):
    unit = FIELDS[field][0]
    text = text.strip().replace("µ", "u").replace("μ", "u").replace("Ω", "Ω")
    if unit == "%":
        text = text.removeprefix("±").removeprefix("+/-").strip()
    if unit == "Ω":
        text = re.sub(r"(?i:ohms?|r|欧姆|欧)$", "Ω", text)
        if text.endswith(("k", "K", "M")):
            text += "Ω"
    match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+|\d+/\d+)\s*([pnumkKM]?)" + unit, text)
    if not match or (unit == "%" and match[2]):
        return None
    try:
        return Fraction(match[1]) * Fraction(10) ** SCALE[match[2]]
    except ZeroDivisionError:
        return None


def keyword_properties(keyword):
    # Only convert an unambiguous value/package/tolerance triplet. Leave
    # part numbers and free-form keyword searches on their existing path.
    parts = re.split(r"[\s,，、;；]+", keyword)
    if len(parts) == 4:
        parts = [parts[0] + parts[1], *parts[2:]]
    if len(parts) != 3 or not re.fullmatch(r"\d{4}", parts[1]) or quantity("tolerance", parts[2]) is None:
        return None
    for field in ("resistance", "capacitance"):
        if quantity(field, parts[0]) is not None:
            return {field: parts[0], "package": parts[1], "tolerance": parts[2]}


def check_specs(wanted, description, attributes, *, identified=False):
    """True for documented matches, None for a relevant but incomplete record."""
    values = defaultdict(list)
    for pair in description.split(";"):
        key, _, value = pair.partition(":")
        if value:
            values[key.strip()].append(value)
    missing = documented = False
    for field, target in wanted.items():
        names = FIELDS[field][1:]
        raw = [v.strip() for name in names for v in values.get(name, ())]
        raw.extend(attributes[k].strip() for k in names if attributes.get(k))
        if field in ("resistance", "capacitance"):
            value = attributes.get("Value")
            if value and quantity(field, value) is not None:
                raw.append(value)
            if not identified and not any(v not in ("", "-") for v in raw):
                return False  # No nominal value of this dimension in the index.
        if any(v not in ("", "-") for v in raw):
            documented = True
        parsed = {quantity(field, v) for v in raw}
        if len(parsed) != 1 or None in parsed:
            missing = True
        elif target not in parsed:
            return False
    if not documented and not identified:
        return False
    return None if missing else True


def local_records(cli):
    """Read the configured client's bundled database. Never open a project."""
    if not getattr(cli, "profile", None):
        raise FileNotFoundError("local_library_unavailable")
    app = Path(cli.executable).parent / "resources/app"
    version = json.loads((app / "package.json").read_bytes())["version"]
    database = app / "assets/db/lceda-std.elib"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        props = defaultdict(dict)
        keys = {"Manufacturer", "Manufacturer Part", "Supplier Part", "Supplier Footprint",
                "Value", "Footprint", "Symbol"}
        for fields in FIELDS.values():
            keys.update(fields[1:])
        for device, key, value in db.execute("SELECT device_uuid,key,value FROM attributes"):
            if key in keys:
                props[device][key] = value
        refs = {u: dict(uuid=u, libraryUuid=owner, name=name) for u, owner, name in
                db.execute("SELECT uuid,owner_uuid,display_title FROM components")}
        records = []
        for uid, owner, description in db.execute("SELECT uuid,owner_uuid,description FROM devices ORDER BY uuid"):
            attrs = props[uid]
            if not re.fullmatch(r"C[1-9]\d*", attrs.get("Supplier Part") or ""):
                continue
            component = dict(uuid=uid, libraryUuid=owner, manufacturer=attrs.get("Manufacturer"),
                             mpn=attrs.get("Manufacturer Part"), lcsc_id=attrs["Supplier Part"],
                             package=attrs.get("Supplier Footprint"), symbol=refs.get(attrs.get("Symbol")),
                             footprint=refs.get(attrs.get("Footprint")))
            records.append((component, description or "", attrs))
    return version, records
