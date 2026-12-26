"""Compare a reopened JLCEDA schematic export against a qualified design."""

from hashlib import sha256

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .constraints import qualified_design
from .pin_review import require


def compare(parts, libraries, netlist, symbols):
    observed, flags, errors = {}, {}, []
    for row in netlist["components"].values():
        props = row["props"]
        ref = props["Designator"]
        require(ref not in observed, "duplicate designator " + ref)
        observed[ref] = row
    require(observed.keys() == parts.keys(), "component set mismatch")
    for s in symbols:
        ref = s["ref"]
        d = libraries[ref]["component"]
        require(s["mpn"] == d["mpn"] and s["supplier"] == d["lcsc_id"]
                and s["footprint"]["name"] == d["footprint"]["name"]
                and s["footprint"]["uuid"] == observed[ref]["props"]["Footprint"], "wrong symbol " + ref)
        for number, nc in s["pins"]:
            key = (ref, number)
            require(key not in flags and type(nc) is bool, "invalid symbol pin " + str(key))
            flags[key] = nc
    pins = {}
    for ref, part in sorted(parts.items()):
        d = libraries[ref]["component"]
        row = observed[ref]
        props, mapping = row["props"], row["pinInfoMap"]
        for field, key in (("Manufacturer", "manufacturer"), ("Manufacturer Part", "mpn"),
                           ("Supplier Part", "lcsc_id"), ("Supplier Footprint", "package")):
            require(props[field] == d[key] == part[key], "wrong " + field + " " + ref)
        require(props["FootprintName"] == d["footprint"]["name"] and props["Convert to PCB"] == "yes",
                "wrong footprint " + ref)
        require(sorted(mapping) == sorted(i["number"] for i in part["pins"]), "pin set mismatch " + ref)
        pins[ref] = {}
        for pin in part["pins"]:
            number, net = pin["number"], pin["net"]
            actual = mapping[number]
            nc = net.startswith("NC_")
            flag = flags.pop((ref, number), None)
            if (actual["number"] != number or actual["net"] != ("" if nc else net)
                    or flag is not nc):
                errors.append(dict(pin=ref+"."+number, expected=net, actual=actual))
            pins[ref][number] = net if nc else actual["net"]
    require(not flags, "extra symbol pins")
    return pins, errors


def freeze(qualified, review, folder):
    digest, _ = qualified_design(qualified)
    design = read_json(qualified / "design.json")
    parts = {p["ref"]: p for p in design["parts"]}
    plan = read_json(folder / "drawing-plan.json")
    approval = read_json(folder / "approval.json")
    summary = read_json(qualified / "summary.json")
    if "libraries_sha256" in summary:
        libraries = read_json(qualified / "libraries.json")
        require(summary["libraries_sha256"] == fingerprint(libraries)
                and summary["review_sha256"] == fingerprint(review), "stale evidence")
        return freeze_export((qualified / "design.json").read_bytes(), review, libraries, plan, approval, folder)
    require(approval["drawing_sha256"] == sha256((folder / "drawing-plan.json").read_bytes()).hexdigest()
            and approval["design_sha256"] == plan["design_sha256"] == review["design_sha256"] == digest
            and approval["plan_sha256"] == plan["plan_sha256"] == review["plan_sha256"]
            == read_json(qualified / "summary.json")["plan_sha256"], "stale drawing")
    libraries = {}
    for ref, part in parts.items():
        evidence = review["component_evidence"][ref]
        binding = evidence["binding"]
        lib = evidence["result"]["library"]
        require(binding["design_sha256"] == digest and binding["ref"] == ref
                and binding["part_sha256"] == fingerprint(part) and lib["state"] == "matched",
                "stale component " + ref)
        libraries[ref] = lib
    return _freeze_export(parts, libraries, plan, approval, folder)


def review_schematic_only(design, report, libraries, symbols, sections, formal_plan, approval, folder):
    """Rebuild the scope-limited plan and check a reopened export without qualifying a PCB."""
    import json
    from .schematic_io import schematic_only_plan, write_calls

    plan = schematic_only_plan(design, report, libraries, symbols, sections, formal_plan=formal_plan,
                               authorization=approval["authorization"])
    write_calls(plan, approval)
    parts = {p["ref"]: p for p in json.loads(design)["parts"]}
    export = _freeze_export(parts, libraries, plan, approval, folder)
    return dict(export, scope="schematic_only", design_status=report["status"], review_sha256=fingerprint(report))


def freeze_export(design, report, libraries, plan, approval, folder):
    """Revalidate the drawing and raw candidate before freezing the native export."""
    import json
    from .schematic_io import write_calls

    write_calls(plan, approval)
    require(sha256(design).hexdigest() == plan["design_sha256"] == report["design_sha256"]
            and fingerprint(report) == plan["review_sha256"] and report["status"] == "DESIGN_PASS"
            and report["checks_passed"] and report["plan_sha256"] == plan["plan_sha256"], "stale review")
    parts = {p["ref"]:p for p in json.loads(design)["parts"]}
    require(parts.keys() == libraries.keys() and all(lib["state"] == "matched" for lib in libraries.values()),
            "unverified library")
    return _freeze_export(parts, libraries, plan, approval, folder)


def _freeze_export(parts, libraries, plan, approval, folder):
    netlist = read_json(folder / "netlist.json")
    require(netlist["projectId"] == read_json(folder / "created.json")["id"], "wrong project")
    require(read_json(folder / "passed.json") is True and read_json(folder / "drc.json") == [], "schematic DRC")
    pins, errors = compare(parts, libraries, netlist, read_json(folder / "inspect.json"))
    require(not errors, str(errors))
    nets = {}
    for ref, mapping in pins.items():
        for number, net in mapping.items():
            nets.setdefault(net, []).append(ref + "." + number)
    require({k: sorted(v) for k, v in nets.items()} == {k: sorted(v) for k, v in plan["nets"].items()}
            and all(len(nets[k]) == 1 for k in plan["isolated_nc"]), "drawing net mismatch")
    return dict(design_sha256=plan["design_sha256"], drawing_sha256=approval["drawing_sha256"], project=netlist["projectId"],
                netlist_sha256=sha256((folder / "netlist.json").read_bytes()).hexdigest(), pins=pins,
                devices={ref: lib["component"] for ref, lib in libraries.items()}, release=False)
