"""Two-layer lamp routing on a 0.05 mm grid. Bottom copper is reserved for GND where possible."""

from collections import defaultdict
from heapq import heappop, heappush
from math import ceil, dist, floor
import json

import numpy as np
from shapely import LineString, Point, box, intersects_xy

from .lamp_layout import turn
from .pin_review import require
from .placement_review import extract
from .usb4105 import geometry, MIL


def terminals(source, pcb, parts, pins):
    rows, footprints = extract(source, pcb)
    pads, cutouts = {}, []
    for part in parts["rows"]:
        uid, ref, foot = part["id"], part["ref"], part["footprint"]["uuid"]
        c = rows["COMPONENT", uid]

        def position(x, y):
            dx, dy = turn(x, y, c["angle"])
            return (c["x"] + dx) * MIL, (c["y"] + dy) * MIL

        for key, p in footprints[foot].items():
            if key == "META":
                continue
            num = p["num"]
            link = json.dumps(["PAD_NET", uid, num, key], separators=(",", ":"))
            require(rows["PAD_NET", link]["padNet"] == dict(part["pins"])[num], "changed net")
            shape = p["defaultPad"]
            x, y = position(p["centerX"], p["centerY"])
            a, b = turn(shape["width"], shape["height"], (c["angle"] + p["padAngle"]) % 360)
            w, h = abs(a)*MIL, abs(b)*MIL
            require(p["layerId"] in (1, 12) and shape["padType"] in ("RECT", "OVAL", "ELLIPSE"),
                    "unsupported lamp pad")
            # Conservative routing obstacles. Final copper is checked from the actual CAM export.
            pads[ref+"."+num] = dict(net=pins[ref][num], x=x, y=y, through=p["layerId"] == 12,
                                     bounds=(x-w/2, y-h/2, x+w/2, y+h/2))
        if ref == "J1":
            for record in geometry(source, foot).values():
                if record.get("layerId") == 12 and "path" in record:
                    ((kind, x, y, r),) = record["path"]
                    require(kind == "CIRCLE", "unexpected locator")
                    cutouts.append((*position(x, y), r*MIL))
    require(len(cutouts) == 2 and len(pads) == sum(map(len, pins.values())), "incomplete footprint")
    return pads, cutouts


def mark(mask, shape, margin):
    obstacle = shape.buffer(margin)
    x, y, u, v = obstacle.bounds
    i, j = max(0, floor(x*20)), max(0, floor(y*20))
    a, b = min(mask.shape[-2], ceil(u*20)+1), min(mask.shape[-1], ceil(v*20)+1)
    mask[..., i:a, j:b] |= intersects_xy(obstacle, np.arange(i, a)[:, None]/20, np.arange(j, b)/20)


def obstacles(pads, holes, lines, vias, net, width):
    blocked = np.zeros((2, 801, 601), dtype=bool)
    drill = np.zeros((801, 601), dtype=bool)
    for mask, inset in ((blocked, 14), (drill, 16)):
        mask[..., :inset, :] = mask[..., -inset:, :] = True
        mask[..., :, :inset] = mask[..., :, -inset:] = True

    def avoid(shape, other, layers, pad=False):
        # Includes grid chord and native rounding margin above 6 mil clearance.
        if other != net:
            gap = .32 if other is None else .18
            if {net, other} in ({"COMP_OUT", "LIGHT_SENSE"}, {"COMP_OUT", "V_REF"}):
                gap = .85
            mark(blocked[layers], shape, gap+width/2)
            mark(drill, shape, gap+.3)
        elif pad:
            mark(drill, shape, .38)

    for p in pads.values():
        avoid(box(*p["bounds"]), p["net"], slice(None) if p["through"] else 0, True)
    for x, y, r in holes:
        avoid(Point(x, y).buffer(r), None, slice(None))
    for n, layer, x, y, u, v, w in lines:
        avoid(LineString([(x, y), (u, v)]).buffer(w/2), n, layer-1)
    for n, x, y, _, diameter in vias:
        avoid(Point(x, y).buffer(diameter/2), n, slice(None), True)
    return blocked, drill


STEPS = [(dx, dy, 14 if dx and dy else 10) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]


def parallel_exclusions(lines, net):
    """Prohibit even partial parallel projections between comparator output and inputs."""
    forbidden = defaultdict(set)
    for other, _, x, y, u, v, _ in lines:
        if {net, other} not in ({"COMP_OUT", "LIGHT_SENSE"}, {"COMP_OUT", "V_REF"}):
            continue
        dx = (u > x) - (u < x)
        dy = (v > y) - (v < y)
        for a, b in ((dx,dy), (-dx,-dy)):
            low, high = sorted([round((a*x+b*y)*20), round((a*u+b*v)*20)])
            forbidden[a,b].update(range(low-a*a-b*b+1, high))
    return forbidden


def pathfind(start, tree, blocked, drill, via_cost, ground, forbidden, *, smooth=False):
    """A* to the routed tree. Ground stubs may also terminate on a free plane via."""
    if blocked[start]:
        return []
    if not ground:
        xs, ys = zip(*[(x, y) for _, x, y in tree])
        left, right, low, high = min(xs), max(xs), min(ys), max(ys)

    def estimate(x, y):
        if ground:
            return 0
        a, b = max(left-x, x-right, 0), max(low-y, y-high, 0)
        return 10*max(a, b)+4*min(a, b)

    return_cost = 0 if ground or any(z == 1 for z,_,_ in tree) else via_cost
    queue, scores, parent = [(0, 0, start)], {start: 0}, {start: None}
    while queue:
        _, cost, node = heappop(queue)
        if cost != scores[node]:
            continue
        layer, x, y = node
        if node in tree or (ground and layer == 1):
            path = []
            while node is not None:
                path.append(node)
                node = parent[node]
            return path[::-1]
        prev = parent[node]
        for dx, dy, step in STEPS:
            target = layer, x+dx, y+dy
            if blocked[target]:
                continue
            if forbidden and dx*x+dy*y in forbidden[dx,dy]:
                continue
            bend = 36 if prev and prev[0] == layer and (x-prev[1], y-prev[2]) != (dx, dy) else 0
            if smooth and bend and dx*(x-prev[1])+dy*(y-prev[2]) < 0:
                continue
            new = cost + step + bend + (6 if layer else 0)
            if new < scores.get(target, float("inf")):
                scores[target], parent[target] = new, node
                heappush(queue, (new+estimate(x+dx, y+dy)+layer*return_cost, new, target))
        if not drill[x, y]:
            target = 1-layer, x, y
            new = cost + (130 if ground else via_cost)
            if new < scores.get(target, float("inf")):
                scores[target], parent[target] = new, node
                heappush(queue, (new+estimate(x, y)+(1-layer)*return_cost, new, target))
    return []


def segments(path):
    i = 0
    for j in range(1, len(path)):
        if j+1 < len(path) and all(a+c == 2*b for a,b,c in zip(path[j-1], path[j], path[j+1])):
            continue
        yield path[i], path[j]
        i = j


def route(pads, holes, strategy, *, fixed=None, roots=None):
    lines, vias, log, failed = [], [], [], []
    nets = defaultdict(dict)
    for pin, p in pads.items():
        nets[p["net"]][pin] = (0, round(p["x"]*20), round(p["y"]*20))
    order = strategy["order"]
    active = [n for n in nets if len(nets[n]) > 1]
    if fixed is not None:
        lines = [l for l in fixed["lines"] if l[0] not in order]
        vias = [v for v in fixed["vias"] if v[0] not in order]
        log = [b for b in fixed["branches"] if b["net"] not in order]
        require(order and not fixed["failed"] and {l[0] for l in lines} == set(active) - set(order)
                and vias == fixed["vias"] and "GND" not in order,
                "incomplete fixed copper")
    require(sorted(order + list({l[0] for l in lines})) == sorted(active), "incomplete net order")
    for net in order:
        config = strategy["nets"][net]
        width = config["width_mm"]
        ground = net == "GND"
        remaining = nets[net].copy()
        blocked, drill = obstacles(pads, holes, lines, vias, net, width)
        if fixed is not None:
            # Local trials preserve the accepted ground plane and all drilled holes.
            drill[:] = True
        for pin, node in remaining.items():
            if blocked[node]:
                _, x, y = node
                a, b, u, v = pads[pin]["bounds"]
                options = [(0, i, j) for i in range(x-2, x+3) for j in range(y-2, y+3)
                           if a < i/20 < u and b < j/20 < v and not blocked[0, i, j]]
                if options:
                    remaining[pin] = min(options, key=lambda p:dist(p, node))
        tree = set()
        if ground:
            for pin in list(remaining):
                if pads[pin]["through"]:
                    tree.add(remaining.pop(pin))
        else:
            root = "U1.8" if net == "+5V" else (roots or {}).get(net, min(remaining))
            if blocked[remaining[root]]:
                failed.append(root)
                continue
            tree.add(remaining.pop(root))
        forbidden = parallel_exclusions(lines, net)
        while remaining:
            pin = min(remaining, key=lambda k:(min((dist(remaining[k], p) for p in tree), default=0), k))
            if net == "+5V" and "C2.1" in remaining:
                pin = "C2.1"
            path = pathfind(remaining.pop(pin), tree, blocked, drill, strategy["via_cost_mm"]*200,
                            ground, forbidden, smooth=fixed is not None)
            if not path:
                failed.append(pin)
                continue
            tree.update(path)
            log.append(dict(net=net, pin=pin, target_mm=[path[-1][0]+1, path[-1][1]/20, path[-1][2]/20], steps=len(path)-1))
            for (z,x,y), (t,u,v) in segments(path):
                if z == t:
                    lines.append([net, z+1, x/20, y/20, u/20, v/20, width])
                else:
                    vias.append([net, x/20, y/20, .3, .6])
                    mark(drill, Point(x/20, y/20), .68)
    metrics = {}
    for net in (active if fixed is not None else order):
        traces = [l for l in lines if l[0] == net]
        metrics[net] = dict(mm=round(sum(dist(l[2:4], l[4:6]) for l in traces), 4),
                            bottom_mm=round(sum(dist(l[2:4], l[4:6]) for l in traces if l[1] == 2), 4),
                            vias=sum(v[0] == net for v in vias), segments=len(traces))
    return dict(lines=lines, vias=vias, branches=log, failed=failed, metrics=metrics, release=False)
