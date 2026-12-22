"""P4 trials on the verified lamp. Keep the supply, holes and return plane fixed."""

from hashlib import sha256
from math import dist, floor
from zipfile import ZipFile

from shapely import LineString, Point, box, union_all

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .constraints import compile_rules
from .lamp_layout import LampBoard, center
from .lamp_routing import route
from .pin_review import require
from .route_review import copper, drills, measurements, review_copy, topology
from .routing_agent import load_task
from .usb4105 import geometry, revised_footprint


SENSE, FEEDBACK, OUTPUT = "LIGHT_SENSE", "FB_MID", "COMP_OUT"
LOCAL = (SENSE, FEEDBACK, OUTPUT)


def load_baseline(qualified, dynamic, schematic, rules, sources, placement, library, routing, expected):
    task = load_task(qualified, dynamic, schematic, rules, sources, placement)
    folder = routing / "reopen"
    project = routing / read_json(folder / "project.json")["name"]
    disk = (project / "pcb/PCB1.epcb2").read_bytes()
    plan = read_json(routing / "model/route.json")
    record = read_json(routing / "verified.json")
    cam = folder / "cam.zip"
    require(sha256(disk).hexdigest() == expected == record["good"]["pcb_sha256"]
            and sha256(cam.read_bytes()).hexdigest() == record["good"]["cam_sha256"]
            and fingerprint(plan) == record["route"], "stale P3")
    args = read_json(routing / "write/args.json")
    require(args["lines"] == [[n,l,*(round(x/.0254,4) for x in coords)]
                               for n,l,*coords in plan["lines"]], "P3 route mismatch")
    check = review_copy(task, placement, qualified, rules, sources, project, folder, args, plan)
    require(check["status"] == "ROUTING_PASS" and all(l[1] == 1 for l in plan["lines"])
            and all(v[0] == "GND" for v in plan["vias"]), "unsupported baseline")
    layout = read_json(placement / "layout.json")
    frozen = read_json(schematic / "frozen.json")
    lib = read_json(library)
    key = frozen["devices"]["J1"]["footprint"]["uuid"]
    port, = [p for p in read_json(folder / "parts.json")["rows"] if p["ref"] == "J1"]
    records = geometry(disk.decode(), port["footprint"]["uuid"])
    lib["geometry"][key] = revised_footprint(lib["geometry"][key], records)
    require(fingerprint(records) == layout["connector_sha256"]
            and fingerprint(lib) == layout["library_sha256"], "changed footprint")
    report, _, _ = compile_rules(qualified, read_json(rules), sources)
    board = LampBoard(frozen, read_json(qualified / "design.json"), lib, report["bounds_mm"])
    with ZipFile(cam) as z:
        layers = [copper(z.read("Gerber_"+side+"Layer."+ext))[0]
                  for side,ext in (("Top","GTL"), ("Bottom","GBL"))]
        holes = drills(z.read("Drill_PTH_Through.DRL"))
    _, plane = topology(layers, holes, task.pads, plan["vias"])
    binding = dict(task.binding, parent_pcb=expected, parent_route=fingerprint(plan),
                   parent_cam=record["good"]["cam_sha256"])
    return LampTrials(task, board, layout["candidates"][layout["selected"]]["positions"],
                      plan, plane, binding, check)


def congestion(traces):
    """Peak top track area estimate in a 2 mm cell and its location, ignoring pads."""
    cells = {}
    for _, layer, path, width in traces:
        require(layer == 1, "bottom route")
        x,y,u,v = [floor(t/2) for t in path.bounds]
        for i in range(x,u+1):
            for j in range(y,v+1):
                cell = box(2*i,2*j,2*i+2,2*j+2)
                cells[i,j] = cells.get((i,j),0) + path.intersection(cell).length * width / 4
    peak = max(cells.values())
    return dict(peak=round(peak,6), cells_mm=[[2*i,2*j] for (i,j),a in sorted(cells.items())
                                              if abs(a-peak)<1e-8])


def quality(lines, pads, plane):
    traces = [(n,l,LineString([(x,y),(u,v)]),w) for n,l,x,y,u,v,w in lines]
    lands = [(p["net"],1,box(*p["bounds"])) for p in pads.values()]
    m = measurements(traces, lands, plane)
    points = {k:(p["x"],p["y"]) for k,p in pads.items() if p["net"] == SENSE}
    # A geometric reference, not a lower bound for a tree with shared branches.
    connected = {points.pop(min(points))}
    span = 0
    while points:
        length, pin = min((dist(a,b),k) for a in connected for k,b in points.items())
        span += length
        connected.add(points.pop(pin))
    lengths = {k:round(m["per_net"][k]["length"],5) for k in LOCAL}
    return dict(mm=lengths, total_mm=round(sum(t.length for _,_,t,_ in traces),5),
                sense_excess_mm=round(lengths[SENSE]-span,5),
                off_plane_mm={k:round(m["per_net"][k]["off_plane"],5) for k in LOCAL},
                congestion=congestion(traces), local_congestion=congestion([t for t in traces if t[0] in LOCAL]),
                parallel_mm=m["U1_unguarded_parallel"], track_gap_mm=round(m["track_gap_min"],6),
                pad_gap_mm=round(m["pad_track_gap_min"],6), segments=len(lines))


def score(q, base):
    if (q["parallel_mm"] or q["track_gap_mm"] < .1524 or q["pad_gap_mm"] < .1524
            or any(v > base["off_plane_mm"][k] + .0001 for k,v in q["off_plane_mm"].items())
            or q["congestion"]["peak"] > base["congestion"]["peak"]
            or q["local_congestion"]["peak"] > base["local_congestion"]["peak"]
            or q["mm"][SENSE] > base["mm"][SENSE] or q["total_mm"] > base["total_mm"]):
        return None
    return [q["total_mm"], q["mm"][SENSE], q["local_congestion"]["peak"], q["segments"]]


class LampTrials:
    def __init__(self, task, board, positions, parent, plane, binding, check):
        self.task, self.board, self.positions = task, board, positions
        self.parent, self.plane, self.binding, self.check = parent, plane, binding, check
        self.base = quality(parent["lines"], task.pads, plane)
        require(score(self.base, self.base), "baseline geometry")

    def placement(self, position):
        report, lands = self.board.check(dict(self.positions, R10=position))
        pads = self.task.pads.copy()
        for pin in ("R10.1","R10.2"):
            bounds, net, smd = lands[pin]
            require(smd and pads[pin]["net"] == net and net in (SENSE, FEEDBACK), "changed R10")
            x,y = center(bounds)
            pads[pin] = dict(pads[pin], x=x, y=y, bounds=bounds)
            if any(box(*bounds).distance(Point(i,j)) < d/2 + .18 for _,i,j,_,d in self.parent["vias"]):
                report["violations"].append("via:" + pin)
        return report, pads

    def attempt(self, order, root=None, position=None):
        require(set(order) <= set(LOCAL) and SENSE in order, "outside local scope")
        pads = self.task.pads
        spec = dict(order=order, root=root, position=position)
        if position:
            require(FEEDBACK in order, "missing affected net")
            report, pads = self.placement(position)
            if report["violations"]:
                return dict(spec, failed=report["violations"], score=None)
        strategy = dict(self.parent["strategy"], order=order)
        result = route(pads, self.task.holes, strategy, fixed=self.parent,
                       roots={SENSE:root} if root else None)
        if result["failed"]:
            return dict(spec, failed=result["failed"], score=None)
        q = quality(result["lines"], pads, self.plane)
        return dict(spec, quality=q, score=score(q,self.base), route=result)
