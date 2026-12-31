"""Design-stage evidence decisions. No engineering or manufacturing approval."""

import math
import re

from .design import identity


def passive_rating(part, model, dc, errors):
    ref = part["ref"]
    names = {p["name"].casefold() for p in part["pins"]}
    if len(part["pins"]) != 2 or names not in ({"1", "2"}, {"a", "b"}):
        return False
    value = part["value"].strip()
    if model["kind"] == "capacitor":
        cap = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[pnuµμm]?F", value)
        return bool(cap and float(cap[1]) > 0 and model["params"]["voltage_max"][0] > 0)
    if model["kind"] != "resistor" or any(
        "resistance" in case.get("overrides", {}).get(ref, {}) for case in dc["cases"]
    ):
        return False
    resistor = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kKM]?)(?:Ω|[Oo]hms?|R)", value)
    if not resistor:
        return False
    ohms = float(resistor[1]) * {"": 1, "k": 1000, "K": 1000, "M": 1e6}[resistor[2]]
    if not math.isclose(ohms, model["params"]["resistance"][0]):
        errors.append(ref + " resistance mismatch")
        return False
    return True


def referenced_parameters(part, model, dc, report):
    """Only host-supplied, identity-bound ratings can replace the original manual."""
    expected = identity(part)
    covered = model["kind"] in {"led", "nmos", "comparator", "dual_open_collector", "usb_c_sink"}
    entry = report.get("catalog", {}).get(part["ref"], {})
    facts = entry.get("attributes", {})
    if model["kind"] == "potentiometer":
        source = dc["sources"][model["params"]["resistance"][2]]
        covered = (facts.get("Category", "").endswith("Potentiometers, Variable Resistors")
                   and source.get("wiper") == model["pins"]["wiper"])
    if model["kind"] == "resistor" and facts.get("Category") == "Sensors/Photoresistors":
        covered = all("resistance" in case.get("overrides", {}).get(part["ref"], {})
                      for case in dc["cases"])
    for case in dc["cases"]:
        effective = model["params"] | case.get("overrides", {}).get(part["ref"], {})
        for name, (_, _, key) in effective.items():
            source = dc["sources"][key]
            if name == "fraction" and model["kind"] == "potentiometer":
                # The trim setting is a design variable, not a manufacturer rating.
                continue
            if "component" in source and source["component"] != expected:
                report["errors"].append(f"{part['ref']} parameter source identity mismatch: {key}")
                return False
            if source["kind"] not in {"datasheet", "reference"} or source.get("component") != expected:
                covered = False
            if source.get("catalog_sha256") and source["catalog_sha256"] != entry.get("sha256"):
                covered = False
            if source.get("artifact") and not entry.get("reviewed"):
                covered = False
            if source.get("artifact") and any(source.get(k) != v for k, v in entry.get("reviewed", {}).items()):
                covered = False
            for conflict in entry.get("conflicts", []):
                doc = entry.get("reviewed", {})
                if (doc.get("resolved", {}).get(conflict["field"]) != conflict["library"]
                        or doc.get("url") == entry["url"] or doc.get("sha256") != source.get("sha256")):
                    covered = False
    return covered


def assess_design(design, report):
    dc = report.get("dc", {}).get("inputs")
    controller = report.get("controller")
    errors = report["errors"]
    basis = report["component_basis"] = {}
    report["manual_pending"] = report["pending"].copy()
    report["pending"] = []
    for part in design["parts"]:
        ref = part["ref"]
        method = "manual" if ref in report["matched"] else "pending"
        if ref in report.get("wire_ports", {}) and ref in report["library_checked"]:
            method = "public_spec"
        entry = report.get("catalog", {}).get(ref, {})
        if any(c["field"] == "pin_table" for c in entry.get("conflicts", [])):
            errors.append(ref + " catalog pin table mismatch")
        if entry.get("pin_table") and ref in report["library_checked"]:
            method = "verified_pin_table"
        if controller and ref in report["library_checked"] and ref in controller["sources"]:
            source = controller["sources"][ref]
            method = "library_rated" if source["method"] == "catalog" else "parameter_reference"
        if dc and ref in report["library_checked"]:
            model = dc["models"][ref]
            rated = passive_rating(part, model, dc, errors)
            referenced = referenced_parameters(part, model, dc, report)
            if method == "pending":
                if rated:
                    method = "library_rated"
                elif referenced:
                    method = "parameter_reference"
        basis[ref] = method
        if method == "pending":
            report["pending"].append(ref)

    report["design_blockers"] = []
    report["deferred_checks"] = []
    for item in design.get("blockers", []):
        kind = item.get("kind")
        # Old submissions used free text. Only unambiguous manual-only notes can be deferred.
        if not kind and item["reason"].strip().casefold() in {
            "manual unavailable", "manual not verified", "missing manual", "缺厂家手册", "缺少厂家手册"
        }:
            kind = "manual"
        if kind == "bench" or (kind == "manual" and all(
            basis.get(ref, "pending") != "pending" for ref in item["refs"]
        )):
            report["deferred_checks"].append(dict(item, kind=kind))
        else:
            report["design_blockers"].append(item)
    report["bench"] = design.get("bench", [])
    report["checks_passed"] = bool(dc or controller) and not any((
        controller and controller["pending"],
        errors, report["pending"], report.get("dc_pending"), report.get("unsupported"),
        report["unmapped"], report.get("clarification"), "polarity_unverified" in report,
        report["submission_issues"], report["design_blockers"], report.get("pending_artifacts"),
    ))
    report["status"] = "REJECT" if errors else "DESIGN_PASS" if report["checks_passed"] else "HOLD"
    report["stages"] = dict(design=report["status"], engineering="NOT_REVIEWED", physical="NOT_TESTED")
