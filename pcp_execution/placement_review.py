"""Independently compare a saved native placement and a reopened document to the approved candidate."""

from collections import Counter
import json
from math import isclose

from pcp_requirements.order import fingerprint
from .pin_review import require
from .usb4105 import geometry


def extract(text, pcb):
    section = None
    rows, footprints = {}, {}
    found = False
    for line in text.splitlines():
        if not line:
            continue
        header, payload = line.removesuffix("|").split("||", 1)
        head = json.loads(header)
        kind, key = head["type"], head.get("id")
        if kind == "DOCHEAD":
            doc = json.loads(payload)
            section = doc["docType"]
            if section == "PCB":
                require(not found and doc["uuid"] == pcb, "wrong PCB document")
                found = True
            elif section == "FOOTPRINT":
                footprint = doc["uuid"]
                require(footprint not in footprints, "repeated footprint")
                footprints[footprint] = {}
        elif section == "FOOTPRINT" and kind in ("META", "PAD"):
            require(key not in footprints[footprint], "duplicate footprint record")
            footprints[footprint][key] = json.loads(payload)
        elif section == "PCB" and kind in ("COMPONENT", "ATTR", "PAD_NET", "POLY", "LINE", "VIA", "ARC", "POUR"):
            require((kind,key) not in rows and payload, "invalid placement record")
            value = json.loads(payload)
            if kind == "COMPONENT":
                # The editor may serialize a saved 270° rotation as -90° on reopen.
                value["angle"] %= 360
            rows[kind,key] = value
    require(found, "missing board")
    return rows, footprints


def review(layout, candidate, netlist, frozen, pcb, disk, document, readback, drc):
    require(layout["netlist_sha256"] == frozen["netlist_sha256"] and
            netlist["projectId"] == frozen["project"], "stale placement")
    approved = layout["candidates"][candidate]
    require(approved["status"] == "PLACEMENT_FEASIBLE", "rejected candidate")
    expected = approved["positions"]
    saved, footprints = extract(disk, pcb)
    current, _ = extract(document, pcb)
    if "connector_sha256" in layout:
        # Older archives bind the local revision by its geometry fingerprint.
        matches = [c for c in netlist["components"].values() if
                   fingerprint(geometry(disk,c["props"]["Footprint"])) == layout["connector_sha256"]]
        require(len(matches) == 1, "missing or ambiguous connector")
        connector = matches[0]
        require(fingerprint(geometry(disk, connector["props"]["Footprint"])) == layout["connector_sha256"],
                "changed connector geometry")
    require(current == saved, "reopened geometry differs from file")
    if "copper_layers" in layout:
        layers = [json.loads(line.split("||",1)[1].removesuffix("|")) for line in document.splitlines()
                  if line.startswith('{"type":"LAYER",')]
        active = {p["layerId"] for p in layers if p.get("use") and p["layerType"] in ("TOP","BOTTOM","SIGNAL")}
        require(active == {1,2,*range(15,13+layout["copper_layers"])}, "wrong reopened stack")
    require(not readback["lines"] and not readback["vias"], "unexpected routing")
    attrs, parts, pads, outline = {}, {}, {}, []
    for (kind, key), v in saved.items():
        if kind == "ATTR":
            attr = v["parentId"], v["key"]
            require(attr not in attrs, "duplicate attribute")
            attrs[attr] = v["value"]
        elif kind == "COMPONENT":
            parts[key] = v
        elif kind == "PAD_NET":
            tag, parent, number, pad_id = json.loads(key)
            require(tag == kind and (parent,number) not in pads, "duplicate pad network")
            pads[parent,number] = pad_id, v["padNet"]
        elif kind == "POLY" and v["layerId"] == 11:
            outline.append(v["path"])
        else:
            raise ValueError("unexpected board primitive " + kind)
    # Native coordinates are saved on a 0.0001 mil grid.
    w,h = (round(layout[k]/.0254,4) for k in ("width","height"))
    require(outline == [[0,0,"L",0,h,w,h,w,0,0,0]], "board outline mismatch")
    observed = {row["id"]:row for row in readback["rows"]}
    require(len(observed) == len(readback["rows"]) == len(expected) == len(netlist["components"])
            and parts.keys() == observed.keys(), "component set mismatch")
    seen, max_error = set(), 0
    for key, v in parts.items():
        ref = attrs[key,"Designator"]
        row = observed[key]
        require(ref not in seen and ref in expected and row["ref"] == ref, "wrong reference " + ref)
        seen.add(ref)
        uid = v["attrs"]["Unique ID"]
        component = netlist["components"][uid]
        props = component["props"]
        foot = attrs[key,"Footprint"]
        require(props["Designator"] == ref and uid == row["unique"] and props["Device"] == attrs[key,"Device"]
                and foot == props["Footprint"] == row["footprint"]["uuid"], "identity mismatch " + ref)
        lib = frozen["devices"][ref]["footprint"]
        local = footprints[foot]
        require(local["META"]["source"] == lib["uuid"]+"|"+lib["libraryUuid"], "wrong footprint " + ref)
        x,y,angle = expected[ref]
        require(v["layerId"] == row["layer"] == 1 and v["angle"]%360 == angle
                and isclose(row["angle"]%360,angle,abs_tol=1e-8), "orientation " + ref)
        for axis, value in (("x",x), ("y",y)):
            require(round(value/.0254,4) == v[axis] == round(row[axis],4), "position " + ref)
            max_error = max(max_error,abs(v[axis]*.0254-value))
        nets = {k:pin["net"] for k,pin in component["pinInfoMap"].items()}
        require(len(local)-1 == len(nets) == len(row["pins"]) and dict(row["pins"]) == nets, "pads " + ref)
        for number, net in nets.items():
            pad, actual = pads.pop((key,number))
            require(actual == net and local[pad]["num"] == number, "pad mismatch " + ref+"."+number)
    require(not pads, "extra pad")
    counts = Counter(item["errorType"] for item in drc["violations"])
    require(drc["failedItems"] == 0 and drc["totalCount"] == sum(counts.values()), "incomplete DRC")
    return dict(placement_matches=True, parts=len(seen), pads=sum(len(r["pins"]) for r in observed.values()),
                max_axis_error_mm=max_error, board_mm=[w*.0254,h*.0254],
                drc_state=drc["state"], issues=dict(counts), release=False)
