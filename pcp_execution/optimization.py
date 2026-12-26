"""Local trials on a verified board. Preserve nonlocal copper and all drills."""

from hashlib import sha256
from math import dist, floor
from zipfile import ZipFile

from shapely import LineString, Point, box, union_all

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .constraints import compile_rules
from .layout import Board, center
from .routing import route
from .pin_review import require
from .route_review import copper, drills, inner_copper, measurements, review_copy, topology
from .routing_agent import load_task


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
    require(check["status"] == "ROUTING_PASS" and not plan["failed"], "unsupported baseline")
    layout = read_json(placement / "layout.json")
    frozen = read_json(schematic / "frozen.json")
    lib = read_json(library)
    require(fingerprint(lib) == layout["library_sha256"], "changed footprint")
    report, _, ready = compile_rules(qualified, read_json(rules), sources)
    require(ready and report["status"] == "READY", "unresolved constraints")
    board = Board(frozen, read_json(qualified / "design.json"), lib, report["bounds_mm"], task.profile)
    with ZipFile(cam) as z:
        layers = [copper(z.read("Gerber_TopLayer.GTL"))[0], *inner_copper(z,task.profile),
                  copper(z.read("Gerber_BottomLayer.GBL"))[0]]
        holes = drills(z.read("Drill_PTH_Through.DRL")) if "Drill_PTH_Through.DRL" in z.namelist() else []
    _, plane = topology(layers, holes, task.pads, plan["vias"],task.profile.plane)
    binding = dict(task.binding, parent_pcb=expected, parent_route=fingerprint(plan),
                   parent_cam=record["good"]["cam_sha256"])
    return Trials(task, board, layout["candidates"][layout["selected"]]["positions"],
                      plan, plane, binding, check)


def congestion(traces):
    """Peak top track area estimate in a 2 mm cell and its location, ignoring pads."""
    cells = {}
    for _, layer, path, width in traces:
        if layer != 1:
            continue
        x,y,u,v = [floor(t/2) for t in path.bounds]
        for i in range(x,u+1):
            for j in range(y,v+1):
                cell = box(2*i,2*j,2*i+2,2*j+2)
                cells[i,j] = cells.get((i,j),0) + path.intersection(cell).length * width / 4
    peak = max(cells.values(),default=0)
    return dict(peak=round(peak,6), cells_mm=[[2*i,2*j] for (i,j),a in sorted(cells.items())
                                              if abs(a-peak)<1e-8])


def quality(lines, pads, plane, profile):
    local = profile.optimization["local"]
    target = profile.optimization["target"]
    traces = [(n,l,LineString([(x,y),(u,v)]),w) for n,l,x,y,u,v,w in lines]
    lands = [(p["net"],1,box(*p["bounds"])) for p in pads.values()]
    lands.extend((p["net"],2,box(*p["bounds"])) for p in pads.values() if p["through"])
    m = measurements(traces, lands, plane, profile)
    points = {k:(p["x"],p["y"]) for k,p in pads.items() if p["net"] == target}
    # A geometric reference, not a lower bound for a tree with shared branches.
    connected = {points.pop(min(points))}
    span = 0
    while points:
        length, pin = min((dist(a,b),k) for a in connected for k,b in points.items())
        span += length
        connected.add(points.pop(pin))
    lengths = {k:round(m["per_net"][k]["length"],5) for k in local}
    return dict(mm=lengths, total_mm=round(sum(t.length for _,_,t,_ in traces),5),
                excess_mm=round(lengths[target]-span,5),
                off_plane_mm={k:round(m["per_net"][k]["off_plane"],5) for k in local},
                congestion=congestion(traces), local_congestion=congestion([t for t in traces if t[0] in local]),
                parallel_mm=m[profile.parallel_metric], track_gap_mm=m["track_gap_min"],
                pad_gap_mm=m["pad_track_gap_min"], segments=len(lines))


def score(q, base, profile):
    target = profile.optimization["target"]
    if (q["parallel_mm"] or any(v is not None and v < profile.gap_mm for v in (q["track_gap_mm"],q["pad_gap_mm"]))
            or any(v > base["off_plane_mm"][k] + .0001 for k,v in q["off_plane_mm"].items())
            or q["congestion"]["peak"] > base["congestion"]["peak"]
            or q["local_congestion"]["peak"] > base["local_congestion"]["peak"]
            or q["mm"][target] > base["mm"][target] or q["total_mm"] > base["total_mm"]):
        return None
    return [q["total_mm"], q["mm"][target], q["local_congestion"]["peak"], q["segments"]]


class Trials:
    def __init__(self, task, board, positions, parent, plane, binding, check):
        self.task, self.board, self.positions = task, board, positions
        self.parent, self.plane, self.binding, self.check = parent, plane, board.profile.bind(binding), check
        self.profile = board.profile
        require(task.profile == self.profile and self.profile.optimization, "missing optimization profile")
        config = self.profile.optimization
        self.local, self.target = config["local"], config["target"]
        self.movable = config.get("movable")
        self.affected = sorted({v["net"] for k,v in task.pads.items() if self.movable
                               and k.startswith(self.movable+".") and not v["net"].startswith("NC_")})
        require(not parent["failed"] and all(v[0] not in self.local for v in parent["vias"])
                and all(l[1] == 1 for l in parent["lines"] if l[0] in self.local)
                and set(self.local) <= {l[0] for l in parent["lines"]}, "unsupported local copper")
        self.base = quality(parent["lines"], task.pads, plane, self.profile)
        require(score(self.base, self.base, self.profile), "baseline geometry")

    def placement(self, position):
        ref = self.movable
        require(ref and ref not in self.profile.fixed, "fixed movement")
        report, lands = self.board.check(self.positions | {ref:position})
        pads = self.task.pads.copy()
        for number in self.board.frozen["pins"][ref]:
            pin = ref+"."+number
            bounds, net, smd = lands[pin]
            require(smd and pads[pin]["net"] == net, "changed pin "+pin)
            x,y = center(bounds)
            pads[pin] = dict(pads[pin], x=x, y=y, bounds=bounds)
            if any(box(*bounds).distance(Point(i,j)) < d/2 + self.profile.gap_mm + .025 for _,i,j,_,d in self.parent["vias"]):
                report["violations"].append("via:" + pin)
        return report, pads

    def attempt(self, order, root=None, position=None):
        require(set(order) <= set(self.local) and self.target in order, "outside local scope")
        pads = self.task.pads
        spec = dict(order=order, root=root, position=position)
        if position:
            require(set(self.affected) <= set(order), "missing affected net")
            report, pads = self.placement(position)
            if report["violations"]:
                return dict(spec, failed=report["violations"], score=None)
        strategy = dict(self.parent["strategy"], order=order)
        result = route(pads, self.task.holes, strategy, self.profile, fixed=self.parent,
                       roots={self.target:root} if root else None)
        if result["failed"]:
            return dict(spec, failed=result["failed"], score=None)
        q = quality(result["lines"], pads, self.plane, self.profile)
        return dict(spec, quality=q, score=score(q,self.base,self.profile), route=result)
