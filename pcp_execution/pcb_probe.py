"""PCP's isolated PCB I/O test pattern. Distances in mil, angles in degrees."""

import argparse
from decimal import Decimal
import json
from pathlib import Path

from .pin_review import require


def pattern():
    # R0603 pads are 29.66 mil either side of the local origin.
    net = "PCP_PROBE"
    return dict(
        parts=[
            dict(ref="R101", layer=1, x=100.125, y=100.25, rotation=0),
            dict(ref="R102", layer=1, x=500.625, y=330.41, rotation=90),
        ],
        pads=[
            dict(ref="R101", number="1", x=70.465, y=100.25, net=""),
            dict(ref="R101", number="2", x=129.785, y=100.25, net=net),
            dict(ref="R102", number="1", x=500.625, y=300.75, net=net),
            dict(ref="R102", number="2", x=500.625, y=360.07, net=""),
        ],
        lines=[
            dict(net=net, layer=1, x1=129.785, y1=100.25, x2=250.125, y2=100.25, width=8.25),
            dict(net=net, layer=2, x1=250.125, y1=100.25, x2=450.625, y2=300.75, width=10.5),
            dict(net=net, layer=1, x1=450.625, y1=300.75, x2=500.625, y2=300.75, width=8.25),
        ],
        vias=[
            dict(net=net, x=250.125, y=100.25, hole=12, diameter=24, type=0),
            dict(net=net, x=450.625, y=300.75, hole=13.5, diameter=27, type=0),
        ],
    )


READ_GEOMETRY = """
const info=await eda.dmt_Pcb.getCurrentPcbInfo();
if (!info || info.parentProjectUuid!==__CLI__.args.project || info.uuid!==__CLI__.args.pcb)
    throw Error('wrong PCB');
const parts=[], pads=[], C=eda.pcb_PrimitiveComponent;
for (const c of await C.getAll()) {
    const ref=c.getState_Designator();
    parts.push({ref,layer:c.getState_Layer(),x:c.getState_X(),y:c.getState_Y(),
                rotation:c.getState_Rotation()});
    for (const p of await C.getAllPinsByPrimitiveId(c.getState_PrimitiveId()))
        pads.push({ref,number:p.getState_PadNumber(),x:p.getState_X(),y:p.getState_Y(),
                   net:p.getState_Net()});
}
const lines=(await eda.pcb_PrimitiveLine.getAll()).map(l=>({
    net:l.getState_Net(),layer:l.getState_Layer(),width:l.getState_LineWidth(),
    x1:l.getState_StartX(),y1:l.getState_StartY(),x2:l.getState_EndX(),y2:l.getState_EndY()
}));
const vias=(await eda.pcb_PrimitiveVia.getAll()).map(v=>({
    net:v.getState_Net(),x:v.getState_X(),y:v.getState_Y(),hole:v.getState_HoleDiameter(),
    diameter:v.getState_Diameter(),type:v.getState_ViaType()
}));
return {parts,pads,lines,vias};
"""


def records(source, pcb, footprints):
    """Read one native PCB. Only the disk file includes the local footprint definitions."""
    rows = {}
    section = None
    found = False
    for line in source.splitlines():
        if not line:
            continue
        head, data = map(json.loads, line.removesuffix("|").split("||", 1))
        kind = head["type"]
        if kind == "DOCHEAD":
            section = data["docType"]
            if section == "PCB":
                require(not found and data["uuid"] == pcb, "wrong PCB")
                found = True
            elif section == "FOOTPRINT":
                footprint = data["uuid"]
                require(footprint not in footprints, "duplicate footprint")
                footprints[footprint] = {}
        elif section == "FOOTPRINT" and kind == "PAD":
            pads = footprints[footprint]
            require(head["id"] not in pads, "duplicate pad")
            pads[head["id"]] = data
        elif section == "PCB" and kind in ("COMPONENT", "ATTR", "PAD_NET", "LINE", "VIA"):
            key = kind, head["id"]
            require(key not in rows, "duplicate primitive")
            rows[key] = data
    require(found, "missing PCB")
    return rows


def geometry(rows, footprints):
    """Resolve the two top-side R0603 placements without using rounded pin getters."""
    result = dict(parts=[], pads=[], lines=[], vias=[])
    attrs = {}
    for (kind, _), v in rows.items():
        if kind == "ATTR" and v["key"] in ("Designator", "Footprint"):
            key = v["parentId"], v["key"]
            require(key not in attrs, "duplicate component attribute")
            attrs[key] = v["value"]
    for (kind, uid), v in rows.items():
        if kind == "COMPONENT":
            require(v["layerId"] == 1 and v["angle"] in (0, 90), "unsupported probe placement")
            ref = attrs[uid, "Designator"]
            result["parts"].append(dict(ref=ref, layer=v["layerId"], x=v["x"], y=v["y"], rotation=v["angle"]))
            for pad_id, pad in footprints[attrs[uid, "Footprint"]].items():
                require(pad["layerId"] == 1, "unexpected pad layer")
                number = pad["num"]
                link = json.dumps(["PAD_NET", uid, number, pad_id], separators=(",", ":"))
                net = rows["PAD_NET", link]["padNet"]
                dx, dy = Decimal(str(pad["centerX"])), Decimal(str(pad["centerY"]))
                if v["angle"] == 90:
                    dx, dy = -dy, dx
                result["pads"].append(dict(ref=ref, number=number, net=net,
                                           x=float(Decimal(str(v["x"])) + dx),
                                           y=float(Decimal(str(v["y"])) + dy)))
        elif kind == "LINE":
            result["lines"].append(dict(net=v["netName"], layer=v["layerId"], width=v["width"],
                                        x1=v["startX"], y1=v["startY"], x2=v["endX"], y2=v["endY"]))
        elif kind == "VIA":
            require(v["viaType"] == "NORMAL", "unexpected via type")
            result["vias"].append(dict(net=v["netName"], x=v["centerX"], y=v["centerY"],
                                       hole=v["holeDiameter"], diameter=v["viaDiameter"], type=0))
    require(len(result["pads"]) == sum(k == "PAD_NET" for k, _ in rows), "unmatched pad nets")
    return result


def differences(actual):
    # Consume matches once so duplicates, missing and surplus primitives remain visible.
    changes = {}
    for group, required in pattern().items():
        extra = list(actual[group])
        missing = []
        for row in required:
            if row in extra:
                extra.remove(row)
            else:
                missing.append(row)
        if missing or extra:
            changes[group] = dict(missing=missing, extra=extra)
    return changes


def verify(pcb, disk, document, getters):
    footprints = {}
    saved = records(disk, pcb, footprints)
    opened = records(document, pcb, footprints)
    disk_diff = differences(geometry(saved, footprints))
    document_diff = differences(geometry(opened, footprints))
    return dict(precise_native_readback=not (disk_diff or document_diff), release=False,
                disk=disk_diff, document=document_diff, getters=differences(getters))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pcb")
    for name in ("disk", "document", "getters"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    report = verify(args.pcb, args.disk.read_text(encoding="utf8"), args.document.read_text(encoding="utf8"),
                    json.loads(args.getters.read_bytes()))
    print(json.dumps(report, indent=2))
    return 0 if report["precise_native_readback"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
