"""Top-side orthogonal placement for the two-layer lamp proposal, in mm."""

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
    return 0 <= x < u <= width and (port or y >= 0) and 0 < v <= height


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
    return min((gap(a, b), i, j) for (i, (a, n, s)), (j, (b, m, t)) in combinations(sorted(pads.items()), 2)
               if n != m and s and t)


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


WEIGHTS = dict(bypass_mm=7, loop_mm2=.35, estimated_mm=.22, congestion=15,
               blocked_pads=8, optical_separation_mm=-1.2)
ROUTING = {"track_width_min", "track_gap_min", "pad_track_gap_min", "U1_unguarded_parallel"}


class LampBoard:
    def __init__(self, frozen, design, library, bounds):
        self.frozen = frozen
        self.bounds = bounds
        require(set(bounds) == ROUTING | {"board_width", "board_height", "J1_center_x", "J1_left_slot_y",
                                         "J1_right_slot_y", "smd_pad_gap_min"}, "incomplete placement rules")
        self.width = self.limit("board_width")
        self.height = self.limit("board_height")
        self.clearance = self.limit("smd_pad_gap_min")
        self.modules = {p["ref"]: p["modules"][0] for p in design["parts"]}
        self.shapes = {}
        for ref, pins in sorted(frozen["pins"].items()):
            d = frozen["devices"][ref]
            f = d["footprint"]
            require(library["items"][d["uuid"]] == [d["uuid"], d["libraryUuid"], f["uuid"], f["libraryUuid"]],
                    "wrong library " + ref)
            g = library["geometry"][f["uuid"]]
            require(g["uuid"] == f["uuid"], "wrong footprint " + ref)
            self.shapes[ref] = {angle: footprint(g, angle, pins) for angle in range(0, 360, 90)}
        slots = self.shapes["J1"][0][1]
        # On this library revision 4 is the left front slot and 3 the right front slot.
        left, right = (center(slots[i][0]) for i in ("4", "3"))
        require(left[0] < 0 < right[0] and left[1] == right[1] < center(slots["1"][0])[1],
                "unexpected connector orientation")
        low = max(self.limit("J1_"+side+"_slot_y") for side in ("left", "right"))
        high = min(self.limit("J1_"+side+"_slot_y", "max") for side in ("left", "right"))
        require(low <= high, "incompatible slot limits")
        self.port = (self.limit("J1_center_x"), round((low+high)/2-left[1], 8), 0)

    def limit(self, key, side="min"):
        return float(self.bounds[key][side]["value"])

    def positioned(self, positions):
        return {k: place(self.shapes[k][p[2]], p) for k, p in sorted(positions.items())}

    def check(self, positions):
        require(positions.keys() == self.shapes.keys(), "incomplete placement")
        placed = self.positioned(positions)
        errors = []
        for k, (body, pins) in placed.items():
            if not inside(body, self.width, self.height, k == "J1"):
                errors.append("outline:" + k)
            for pin, (rect, _, _) in pins.items():
                if not inside(rect, self.width, self.height):
                    errors.append("pad_outside:" + k + "." + pin)
        for a, b in combinations(placed, 2):
            if gap(placed[a][0], placed[b][0]) == 0:
                errors.append("overlap:" + a + "/" + b)
        if positions["J1"][2] != 0:
            errors.append("port_direction")
        pads = {k+"."+i: row for k, (_, pins) in placed.items() for i, row in pins.items()}
        distance, a, b = pad_gap(pads)
        values = dict(board_width=self.width, board_height=self.height, J1_center_x=positions["J1"][0],
                      J1_left_slot_y=center(pads["J1.4"][0])[1], J1_right_slot_y=center(pads["J1.3"][0])[1],
                      smd_pad_gap_min=distance)
        for name, interval in self.bounds.items():
            if name in ROUTING:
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
        loop = [points[p] for p in ("U1.8", "C2.1", "C2.2", "U1.4")]
        xs, ys = zip(*loop)
        metrics = dict(bypass_mm=dist(*loop[:2]), loop_mm2=(max(xs)-min(xs))*(max(ys)-min(ys)),
                       estimated_mm=sum(lengths.values()), congestion=peak, blocked_pads=len(blocked),
                       optical_separation_mm=dist(positions["R2"][:2], positions["D1"][:2]))
        cost = sum(v*WEIGHTS[k] for k,v in metrics.items())
        connected = sum(map(len,nets.values()))
        routability = 100*(1-len(blocked)/connected)/(1+peak)
        return dict(report, status="PLACEMENT_FEASIBLE", cost=cost, metrics=metrics, net_mm=lengths,
                    breakout_blocked=blocked, hotspots=hot, routability=routability,
                    positions=positions, pads=pads, boxes={k:v[0] for k,v in self.positioned(positions).items()})

    def zones(self, variant):
        # Mirror the optical ends and vary which side of the logic holds the reference.
        w,h = self.width, self.height
        left = .14 if variant%2 == 0 else .86
        return {"ambient_light_sensor": (w*left, h*.78),
                "onboard_led_driver": (w*(1-left), h*.73),
                "threshold_reference": (w*(.27 if variant<2 else .73), h*.36),
                "comparator_logic": (w*.5,h*.64),
                "usb_power_input": (w*.5,h*.3)}

    def fits(self, k, position, placed):
        rect = place(self.shapes[k][position[2]],position)[0]
        return inside(rect,self.width,self.height) and all(
            gap(rect, body) >= self.clearance for other,(body,_) in placed.items() if k != other)

    def search(self, variant, *, zones=None):
        rng = Random(variant)
        if zones is None:
            zones = self.zones(variant)
        positions = {"J1":self.port}
        def area(ref):
            a,b,c,d = self.shapes[ref][0][0]
            return (c-a)*(d-b)
        order = sorted(self.shapes.keys()-{"J1"}, key=lambda k:(-area(k),k))
        for ref in order:
            placed = self.positioned(positions)
            x,y = zones[self.modules[ref]]
            options = []
            for _ in range(120):
                ox,oy = round(rng.gauss(x,4)*2)/2,round(rng.gauss(y,4)*2)/2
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
    require(ready and compiled["status"]=="READY" and rules["profile"]["J1_edge"]=="bottom",
            "unresolved constraints")
    board = LampBoard(frozen, read_json(qualified/"design.json"), library, compiled["bounds_mm"])
    candidates = {str(i):board.search(i) for i in range(4)}
    trials = {k:{m:[v,"mm"] for m,v in row["measurements_mm"].items()}
              for k,row in candidates.items() if "measurements_mm" in row}
    check = evaluate(qualified,rules,sources,dict(constraints_sha256=fingerprint(rules),candidates=trials))
    for k,row in check["candidates"].items():
        candidates[k]["p1"] = row
        require(candidates[k]["status"]=="REJECT" or
                (not row["violations"] and set(row["missing"]) == ROUTING), "inconsistent P1 result")
    ranking = sorted((k for k,v in candidates.items() if v["status"]=="PLACEMENT_FEASIBLE"),
                     key=lambda k:candidates[k]["cost"])
    return dict(design_sha256=frozen["design_sha256"],netlist_sha256=frozen["netlist_sha256"],
                library_sha256=fingerprint(library),constraints_sha256=fingerprint(rules),
                width=board.width,height=board.height,modules=board.modules,weights=WEIGHTS,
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
