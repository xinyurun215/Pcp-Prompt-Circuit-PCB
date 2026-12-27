"""Top-side orthogonal placement for a rectangular board, in mm."""

import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
from math import dist, floor, hypot, isfinite
from pathlib import Path
from random import Random

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import store
from .constraints import compile_rules, evaluate
from .pin_review import require
from .board_profile import BoardProfile


def turn(x, y, angle):
    return {0: (x, y), 90: (-y, x), 180: (-x, -y), 270: (y, -x)}[angle]


def box(data, angle):
    a, b = turn(data["minX"], data["minY"], angle)
    c, d = turn(data["maxX"], data["maxY"], angle)
    values = (min(a, c), min(b, d), max(a, c), max(b, d))
    require(all(isfinite(x) for x in values) and a != c and b != d, "invalid bounds")
    return tuple(x * .0254 for x in values)


def shift(rect, x, y):
    a, b, c, d = rect
    return a + x, b + y, c + x, d + y


def gap(a, b):
    return hypot(max(0, a[0] - b[2], b[0] - a[2]), max(0, a[1] - b[3], b[1] - a[3]))


def inside(rect, width, height, port=False):
    x, y, u, v = rect
    edge = "bottom" if port is True else port
    return (x < u and y < v and (x >= 0 or edge=="left") and (u <= width or edge=="right")
            and (y >= 0 or edge=="bottom") and (v <= height or edge=="top")
            and u > 0 and v > 0 and x < width and y < height)


def footprint(g, angle, nets):
    body = box(g["fullBBox"], angle)
    pads = {}
    for p in g["pads"]:
        k = p["padNumber"]
        require(k in nets and k not in pads and 1 in p["layerIds"], "unexpected pad " + k)
        rect = box(p["bbox"], angle)
        require(body[0] <= rect[0] and body[1] <= rect[1] and body[2] >= rect[2]
                and body[3] >= rect[3], "pad outside footprint")
        pads[k] = (rect, nets[k], p["layerIds"] == [1])
    require(pads.keys() == nets.keys(), "missing pads")
    return body, pads


def place(shape, position):
    x, y, _ = position
    body, pads = shape
    return shift(body, x, y), {k: (shift(r, x, y), net, smd) for k, (r, net, smd) in pads.items()}


def center(rect):
    return (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2


def pad_gap(pads):
    return min(((gap(a, b), i, j) for (i, (a, n, s)), (j, (b, m, t)) in combinations(sorted(pads.items()), 2)
                if n != m and s and t), default=(None,None,None))


def tree(points):
    """Rectilinear minimum spanning tree, without obstacles or shared trunks."""
    rest = set(points)
    if not rest:
        return
    seen = {min(rest)}
    rest -= seen
    while rest:
        length, a, b = min((abs(a[0]-b[0])+abs(a[1]-b[1]), a, b) for a in seen for b in rest)
        yield a, b, length
        rest.remove(b)
        seen.add(b)


def escapes(pads, width, height, trace, clearance):
    # A short breakout in any of four directions, including same-footprint neighbours.
    blocked = []
    for name, (rect, net, smd) in pads.items():
        if net.startswith("NC_"):
            continue
        x, y = center(rect)
        r = trace / 2
        for x2, y2 in ((rect[0]-1, y), (rect[2]+1, y), (x, rect[1]-1), (x, rect[3]+1)):
            wire = min(x, x2)-r, min(y, y2)-r, max(x, x2)+r, max(y, y2)+r
            if inside(wire, width, height) and all(gap(wire, p) >= clearance for p, n, _ in pads.values() if n != net):
                break
        else:
            blocked.append(name)
    return sorted(blocked)


def congestion(edges, pitch, cell=2):
    # Split demand equally across both L bends. One preferred layer per direction.
    demand = Counter()
    for a, b in edges:
        x, y = (floor(t / cell) for t in a)
        u, v = (floor(t / cell) for t in b)
        for col in range(min(x, u), max(x, u)):
            demand[col, y, "x"] += .5
            demand[col, v, "x"] += .5
        for row in range(min(y, v), max(y, v)):
            demand[x, row, "y"] += .5
            demand[u, row, "y"] += .5
    peak = max(demand.values(), default=0)
    return peak * pitch / cell, sorted(key for key, value in demand.items() if value == peak)


ROUTING = {"track_width_min", "track_gap_min", "pad_track_gap_min"}


class Board:
    def __init__(self, frozen, design, library, bounds, profile):
        self.frozen, self.bounds, self.profile = frozen, bounds, profile
        self.width, self.height = profile.size_mm
        self.mounting_cutouts = profile.mounting_cutouts
        self.fixed = {ref:tuple(p) for ref,p in profile.fixed.items()}
        self.weights = profile.weights
        self.routing = ROUTING | {profile.parallel_metric, *profile.paths}
        require(ROUTING <= bounds.keys() and
                bounds.keys() <= self.routing | {"board_width","board_height","smd_pad_gap_min",*profile.measure},
                "incomplete placement rules")
        require(min(profile.widths_mm) >= self.limit("track_width_min") and
                all(min(ws) >= self.limit("track_width_min") for ws in profile.net_widths_mm.values()) and
                profile.gap_mm >= max(self.limit("track_gap_min"), self.limit("pad_track_gap_min")),
                "routing profile below constraints")
        profile.validate_nets({ref+"."+pin:net for ref,rows in frozen["pins"].items() for pin,net in rows.items()})
        self.clearance = self.limit("smd_pad_gap_min") if "smd_pad_gap_min" in bounds else profile.gap_mm
        self.modules = {p["ref"]: p["modules"][0] for p in design["parts"]}
        require(profile.zones.keys() <= set(self.modules.values()), "unknown placement zone")
        self.shapes = {}
        for ref, pins in sorted(frozen["pins"].items()):
            d = frozen["devices"][ref]
            f = d["footprint"]
            require(library["items"][d["uuid"]] == [d["uuid"], d["libraryUuid"], f["uuid"], f["libraryUuid"]],
                    "wrong library " + ref)
            g = library["geometry"][f["uuid"]]
            require(g["uuid"] == f["uuid"], "wrong footprint " + ref)
            self.shapes[ref] = {angle: footprint(g, angle, pins) for angle in range(0, 360, 90)}
        require(self.modules.keys() == self.shapes.keys() and self.fixed.keys() <= self.shapes.keys(),
                "invalid placement references")
        if profile.anchors:
            placed = set(self.fixed)
            for target, pin in profile.anchors:
                ref, pad = target.split(".")
                part, number = pin.split(".")
                require(ref not in placed and pad in frozen["pins"].get(ref,{}) and part in placed
                        and number in frozen["pins"][part], "invalid anchor")
                placed.add(ref)
            require(placed == self.shapes.keys(), "incomplete placement anchors")
        for k,(pin,axis) in profile.measure.items():
            require(axis in ("x","y") and (pin in self.shapes or any(
                pin == r+"."+n for r,pins in frozen["pins"].items() for n in pins)), "invalid measurement "+k)

    def limit(self, key, side="min"):
        return float(self.bounds[key][side]["value"])

    def positioned(self, positions):
        return {k: place(self.shapes[k][p[2]], p) for k, p in sorted(positions.items())}

    def clears_holes(self, rect):
        return all(gap(rect,(x,y,x,y)) >= r+self.profile.hole_gap_mm for x,y,r in self.mounting_cutouts)

    def check(self, positions):
        require(positions.keys() == self.shapes.keys(), "incomplete placement")
        placed = self.positioned(positions)
        errors = []
        for k, (body, pins) in placed.items():
            if not inside(body, self.width, self.height, self.profile.overhang.get(k)):
                errors.append("outline:" + k)
            if not self.clears_holes(body):
                errors.append("mounting_hole:"+k)
            if k not in self.fixed and any(gap(body,r) < self.clearance for r in self.profile.keepouts):
                errors.append("keepout:"+k)
            for pin, (rect, _, _) in pins.items():
                if not inside(rect, self.width, self.height):
                    errors.append("pad_outside:" + k + "." + pin)
        for a, b in combinations(placed, 2):
            if gap(placed[a][0], placed[b][0]) == 0:
                errors.append("overlap:" + a + "/" + b)
        for ref,p in self.fixed.items():
            if tuple(positions[ref]) != p:
                errors.append("fixed:" + ref)
        pads = {k+"."+i: row for k, (_, pins) in placed.items() for i, row in pins.items()}
        distance, a, b = pad_gap(pads)
        values = dict(board_width=self.width, board_height=self.height,smd_pad_gap_min=distance)
        if distance is None:
            values.pop("smd_pad_gap_min")
        for name,(pin,axis) in self.profile.measure.items():
            point = positions[pin] if pin in positions else center(pads[pin][0])
            values[name] = point[axis=="y"]
        for name, interval in self.bounds.items():
            if name in self.routing:
                continue
            require(name in values, "unsupported hard constraint " + name)
            for side, limit in interval.items():
                if (values[name]-float(limit["value"])) * (1 if side=="min" else -1) < -1e-10:
                    errors.append(limit["rule"])
        return dict(violations=errors, measurements_mm=values, closest_smd=[a,b]), pads

    def assess(self, positions):
        report, pads = self.check(positions)
        if report["violations"]:
            return dict(report, status="REJECT")
        points = {k: center(v[0]) for k, v in pads.items()}
        nets = defaultdict(list)
        for k, (_, net, _) in pads.items():
            if not net.startswith("NC_"):
                nets[net].append(points[k])
        lengths, edges = {}, []
        for net, nodes in sorted(nets.items()):
            lengths[net] = 0
            for a,b,length in tree(nodes):
                lengths[net] += length
                edges.append((a,b))
        trace = self.limit("track_width_min")
        peak, hot = congestion(edges, trace+self.limit("track_gap_min"))
        blocked = escapes(pads, self.width, self.height, trace, self.limit("pad_track_gap_min"))
        metrics = dict(estimated_mm=sum(lengths.values()), congestion=peak, blocked_pads=len(blocked),
                       bypass_mm=0, loop_mm2=0, separation_mm=0)
        for group in self.profile.loops:
            loop = [points[pin] for pin in group]
            xs,ys = zip(*loop)
            metrics["bypass_mm"] += dist(*loop[:2])
            metrics["loop_mm2"] += (max(xs)-min(xs))*(max(ys)-min(ys))
        for a,b in self.profile.separate:
            metrics["separation_mm"] += dist(positions[a][:2],positions[b][:2])
        cost = sum(metrics[k]*v for k,v in self.weights.items())
        connected = sum(map(len,nets.values()))
        routability = 100*(1-len(blocked)/connected)/(1+peak)
        return dict(report, status="PLACEMENT_FEASIBLE", cost=cost, metrics=metrics, net_mm=lengths,
                    breakout_blocked=blocked, hotspots=hot, routability=routability,
                    positions=positions, pads=pads, boxes={k:v[0] for k,v in self.positioned(positions).items()})

    def zones(self, variant):
        rng = Random(variant)
        return {k:self.profile.zones.get(k, (self.width*rng.uniform(.2,.8),
                                             self.height*rng.uniform(.2,.8)))
                for k in sorted(set(self.modules.values()))}

    def fits(self, k, position, placed):
        if k in self.fixed:
            return False
        rect = place(self.shapes[k][position[2]],position)[0]
        return inside(rect,self.width,self.height) and self.clears_holes(rect) and all(gap(rect,r) >= self.clearance for r in self.profile.keepouts) and all(
            gap(rect, body) >= self.clearance for other,(body,_) in placed.items() if k != other)

    def anchored(self):
        """Fit designated pads to nearby pins in priority order."""
        positions = self.fixed.copy()
        for target, pin in self.profile.anchors:
            ref, pad = target.split(".")
            part, number = pin.split(".")
            placed = self.positioned(positions)
            point = center(placed[part][1][number][0])
            choices = []
            # A large package may have its nearest pad several mm from its origin.
            # Keep the original search first, then try the outer ring if it was empty.
            for steps in (16, 32):
                for i in range(-steps, steps+1):
                    for j in range(-steps, steps+1):
                        if steps > 16 and max(abs(i),abs(j)) <= 16:
                            continue
                        for angle, shape in self.shapes[ref].items():
                            pos = ((round(point[0]*4)+i)/4, (round(point[1]*4)+j)/4, angle)
                            if not self.fits(ref,pos,placed):
                                continue
                            _, lands = place(shape,pos)
                            if any(min(r[0],r[1],self.width-r[2],self.height-r[3]) < self.profile.edge_mm
                                   for r,_,_ in lands.values()):
                                continue
                            choices.append((dist(point,center(lands[pad][0])),pos))
                if choices:
                    break
            if not choices:
                return dict(status="HOLD",reason="no placement found for "+ref)
            positions[ref] = min(choices)[1]
        return self.assess(positions)

    def search(self, variant, *, zones=None):
        if self.profile.anchors:
            return self.anchored()
        rng = Random(variant)
        if zones is None:
            zones = self.zones(variant)
        positions = self.fixed.copy()
        def area(ref):
            a,b,c,d = self.shapes[ref][0][0]
            return (c-a)*(d-b)
        order = sorted(self.shapes.keys()-self.fixed.keys(), key=lambda k:(-area(k),k))
        for ref in order:
            placed = self.positioned(positions)
            x,y = zones[self.modules[ref]]
            options = []
            for _ in range(120):
                ox,oy = round(rng.gauss(x,min(self.width/5,4))*2)/2,round(rng.gauss(y,min(self.height/5,4))*2)/2
                candidate = (ox,oy,rng.randrange(4)*90)
                if self.fits(ref,candidate,placed):
                    options.append((dist((ox,oy),(x,y)),candidate))
            if not options:
                return dict(status="HOLD", reason="no placement found for "+ref)
            positions[ref] = min(options)[1]
        first = best = self.assess(positions)
        if best["status"] == "REJECT":
            return best
        moves = []
        # Swap interchangeable package positions before fine adjustments. The
        # pin networks remain attached to the original designators.
        for step in (3, 2, 1, .5):
            for a,b in combinations(order, 2):
                if self.shapes[a][0][0] != self.shapes[b][0][0] or self.modules[a] != self.modules[b]:
                    continue
                trial = positions | {a:positions[b], b:positions[a]}
                result = self.assess(trial)
                if result.get("cost",float("inf")) < best["cost"]:
                    best, positions = result, trial
                    moves.append(dict(swap=[a,b], cost=best["cost"]))
            for k in order:
                x,y,angle = positions[k]
                placed = self.positioned(positions)
                for dx,dy,da in ((-step,0,0),(step,0,0),(0,-step,0),(0,step,0),(0,0,90),(0,0,180),(0,0,270)):
                    trial = (x+dx,y+dy,(angle+da)%360)
                    if not self.fits(k,trial,placed):
                        continue
                    result = self.assess(positions | {k:trial})
                    if result.get("cost",float("inf")) < best["cost"]:
                        best = result
                if positions[k] != best["positions"][k]:
                    positions = best["positions"]
                    moves.append(dict(ref=k, to=positions[k], cost=best["cost"]))
        return dict(best, initial=first, moves=moves, zones=zones)


def run(qualified, dynamic, schematic, rules, sources, library):
    from .schematic_review import freeze
    frozen = freeze(qualified, dynamic, schematic)
    require(frozen == read_json(schematic / "frozen.json"), "unverified netlist revision")
    compiled, _, ready = compile_rules(qualified, rules, sources)
    require(ready and compiled["status"]=="READY" and "board" in rules,
            "unresolved constraints")
    board = Board(frozen, read_json(qualified/"design.json"), library, compiled["bounds_mm"],BoardProfile(**rules["board"]))
    candidates = {str(i):board.search(i) for i in range(4)}
    trials = {k:{m:[v,"mm"] for m,v in row["measurements_mm"].items()}
              for k,row in candidates.items() if "measurements_mm" in row}
    check = evaluate(qualified,rules,sources,dict(constraints_sha256=fingerprint(rules),candidates=trials))
    for k,row in check["candidates"].items():
        candidates[k]["p1"] = row
        require(candidates[k]["status"]=="REJECT" or
                (not row["violations"] and set(row["missing"]) == board.routing & compiled["bounds_mm"].keys()), "inconsistent P1 result")
    ranking = sorted((k for k,v in candidates.items() if v["status"]=="PLACEMENT_FEASIBLE"),
                     key=lambda k:candidates[k]["cost"])
    return dict(design_sha256=frozen["design_sha256"],netlist_sha256=frozen["netlist_sha256"],
                library_sha256=fingerprint(library),constraints_sha256=fingerprint(rules),
                width=board.width,height=board.height,modules=board.modules,weights=board.weights,board_sha256=board.profile.digest,
                candidates=candidates, ranking=ranking,release=False)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("qualified","dynamic","schematic","rules","sources","library","out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args=parser.parse_args()
    result=run(args.qualified,read_json(args.dynamic),args.schematic,read_json(args.rules),
               args.sources,read_json(args.library))
    store(args.out,result)
    print(json.dumps({k:result["candidates"][k].get("metrics",result["candidates"][k].get("violations"))
                      for k in result["candidates"]}))
    return 0 if result["ranking"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
