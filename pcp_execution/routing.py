"""Outer-layer routing on a 0.05 mm grid with board-defined reference planes."""

from collections import defaultdict, deque
from heapq import heappop, heappush
from math import ceil, dist, floor
import json

import numpy as np
from shapely import LineString, MultiPoint, Point, Polygon, box, intersects_xy

from .layout import center, turn
from .pin_review import require
from .placement_review import extract
from .usb4105 import geometry, MIL


def locators(source, footprint, position):
    for record in geometry(source, footprint).values():
        if record.get("layerId") == 12 and "path" in record:
            ((kind, x, y, r),) = record["path"]
            require(kind == "CIRCLE", "unexpected locator")
            yield (*position(x, y), r*MIL)


def trial_terminals(board, positions, source, netlist):
    """Derive search obstacles before any PCB is written. Native readback uses terminals()."""
    check, lands = board.check(positions)
    require(not check["violations"], "invalid placement")
    pads = {pin:dict(net=net, x=center(rect)[0], y=center(rect)[1], bounds=rect, through=not smd)
            for pin,(rect,net,smd) in lands.items()}
    footprints = {c["props"]["Designator"]:c["props"]["Footprint"]
                  for c in netlist["components"].values()}
    require(footprints.keys() == positions.keys(), "different footprint set")
    holes = []
    for ref,foot in footprints.items():
        x,y,angle = positions[ref]

        def position(u, v):
            dx,dy = turn(u,v,angle)
            return x+dx*MIL, y+dy*MIL

        holes.extend(locators(source,foot,position))
    return pads,holes


def polygon_land(path, position):
    require(len(path) >= 9 and path[2] == "L" and len(path)%2 == 1
            and path[:2] == path[-2:] and all(type(x) in (int,float) for x in path[3:]),
            "unsupported pad polygon")
    coords = path[:2]+path[3:]
    shape = Polygon([position(x,y) for x,y in zip(coords[::2],coords[1::2])])
    require(shape.is_valid and shape.contains(shape.centroid), "invalid pad polygon")
    return shape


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
            if shape["padType"] == "POLYGON":
                require(p["layerId"] == 1 and p["padAngle"] == 0, "unsupported polygon orientation")
                land = polygon_land(shape["path"],position)
                require(land.contains(Point(position(p["centerX"],p["centerY"]))), "pad center outside polygon")
                pads[ref+"."+num] = dict(net=pins[ref][num],x=land.centroid.x,y=land.centroid.y,
                                         through=False,bounds=land.bounds,polygon=list(land.exterior.coords))
                continue
            x, y = position(p["centerX"], p["centerY"])
            a, b = turn(shape["width"], shape["height"], (c["angle"] + p["padAngle"]) % 360)
            w, h = abs(a)*MIL, abs(b)*MIL
            require(p["layerId"] in (1, 12) and shape["padType"] in ("RECT", "OVAL", "ELLIPSE"),
                    "unsupported pad")
            # Conservative routing obstacles. Final copper is checked from the actual CAM export.
            pads[ref+"."+num] = dict(net=pins[ref][num], x=x, y=y, through=p["layerId"] == 12,
                                     bounds=(x-w/2, y-h/2, x+w/2, y+h/2))
        cutouts.extend(locators(source,foot,position))
    require(len(pads) == sum(map(len, pins.values())), "incomplete footprint")
    return pads, cutouts


def mark(mask, shape, margin):
    obstacle = shape.buffer(margin)
    x, y, u, v = obstacle.bounds
    i, j = max(0, floor(x*20)), max(0, floor(y*20))
    a, b = min(mask.shape[-2], ceil(u*20)+1), min(mask.shape[-1], ceil(v*20)+1)
    mask[..., i:a, j:b] |= intersects_xy(obstacle, np.arange(i, a)[:, None]/20, np.arange(j, b)/20)


def obstacles(pads, holes, lines, vias, net, width, profile, *, prewired=(), escape_count=0, widen=()):
    shape = tuple(floor(x*20)+1 for x in profile.size_mm)
    blocked = np.zeros((2,*shape), dtype=bool)
    drill = np.zeros(shape, dtype=bool)
    radius = profile.via_mm[1]/2
    for mask, r in ((blocked,width/2),(drill,radius)):
        inset = ceil((profile.edge_mm+r)*20)
        mask[..., :inset, :] = mask[..., -inset:, :] = True
        mask[..., :, :inset] = mask[..., :, -inset:] = True

    def avoid(shape, other, layers, pad=False):
        # Includes grid chord and native rounding margin above 6 mil clearance.
        if other != net:
            gap = profile.hole_gap_mm if other is None else profile.gap_mm
            if profile.paired(net, other):
                gap = max(gap, profile.sensitive_gap_mm)
            # Extra grid/chord margin over the host's physical clearance.
            mark(blocked[layers], shape, gap+.025+width/2)
            mark(drill, shape, gap+.025+radius)
        elif pad:
            mark(drill, shape, radius+.08)

    for p in pads.values():
        avoid(box(*p["bounds"]), p["net"], slice(None) if p["through"] else 0, True)
    for x, y, r in (*holes, *profile.mounting_cutouts):
        avoid(Point(x, y).buffer(r), None, slice(None))
    for n, layer, x, y, u, v, w in lines:
        avoid(LineString([(x, y), (u, v)]).buffer(w/2), n, layer-1)
    for n, x, y, _, diameter in vias:
        avoid(Point(x, y).buffer(diameter/2), n, slice(None), True)
    for _, _, x, y, u, v, w in prewired:
        # Keep plane antipads outside the full trace width.
        mark(drill, LineString([(x,y),(u,v)]), w/2+radius+profile.gap_mm+.1)
    # Leave a trace and its two clearances at the bottom of each early escape.
    for n,x,y,_,diameter in vias[:escape_count]:
        if n != net:
            corridor = (max(diameter,width) if n in widen else width) + 2*(profile.gap_mm+.025)
            mark(drill, Point(x,y), diameter/2+radius+corridor)
            mark(blocked[1], Point(x,y), diameter/2+width/2+corridor)
    return blocked, drill


STEPS = [(dx, dy, 14 if dx and dy else 10) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]


def parallel_exclusions(lines, net, profile):
    """Prohibit even partial parallel projections for declared net pairs."""
    forbidden = defaultdict(set)
    for other, _, x, y, u, v, _ in lines:
        if not profile.paired(net,other):
            continue
        dx = (u > x) - (u < x)
        dy = (v > y) - (v < y)
        for a, b in ((dx,dy), (-dx,-dy)):
            low, high = sorted([round((a*x+b*y)*20), round((a*u+b*v)*20)])
            forbidden[a,b].update(range(low-a*a-b*b+1, high))
    return forbidden


def pathfind(start, tree, blocked, drill, via_cost, ground, forbidden, *, smooth=False):
    """A* to the routed tree. Ground stubs may also terminate on a free plane via."""
    if any(i < 0 or i >= n for i,n in zip(start,blocked.shape)) or blocked[start]:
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
            if not (0 <= x+dx < blocked.shape[1] and 0 <= y+dy < blocked.shape[2]) or blocked[target]:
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


def usb_escape(pads, profile, holes=()):
    """Route both plug orientations around opposite sides of the contact row."""
    lines = []
    def path(net, *points):
        for a,b in zip(points,points[1:]):
            lines.append([net,1,*a,*b,.3])

    def xy(pin):
        p = pads[pin]
        return tuple(round(p[k],2) for k in ("x","y"))

    negative, positive = profile.usb_channels
    left, right = xy(negative[0]), xy(positive[0])
    x, y = (left[0]+right[0])/2, left[1]
    for sign, pins in [(-1,negative),(1,positive)]:
        conn, channel = pads[pins[0]]["net"], pads[pins[3]]["net"]
        outer,inner,esd = map(xy,pins[:3])
        start,end = map(xy,pins[3:])
        require(outer == (x+sign*.75,y) and inner == (x-sign*.25,y)
                and esd[0] == start[0] == x+sign*.95 and end[0] == x+sign*.25
                and y+1.6 < esd[1] < start[1] < end[1]-2, "unaligned USB escape")
        bridge = y+sign*1.15
        path(conn,inner,(inner[0],y+sign*.85),(inner[0]+sign*.3,bridge),
             (outer[0]-sign*.3,bridge),(outer[0],y+sign*.85))
        path(conn,(outer[0],min(y,y+sign*.85)),(outer[0],y+1.25),(esd[0],y+1.45),esd)
        path(channel,start,(start[0],start[1]+.8),(end[0],start[1]+1.5),end)
    for i,(net,_,a,b,c,d,w) in enumerate(lines):
        trace = LineString([(a,b),(c,d)])
        for x, y, radius in (*holes, *profile.mounting_cutouts):
            require(trace.distance(Point(x,y)) >= profile.hole_gap_mm+radius+w/2, "USB locator clearance")
        for pin,p in pads.items():
            if p["net"] != net:
                require(trace.distance(box(*p["bounds"])) >= profile.gap_mm+w/2, "USB clearance "+pin)
        for other,_,u,v,r,s,width in lines[:i]:
            if net != other:
                require(trace.distance(LineString([(u,v),(r,s)])) >= profile.gap_mm+(width+w)/2,
                        "USB short or spacing")
    return lines


def trapped(start, peers, blocked, drill, forbidden):
    """Return the enclosed top region only if it lacks both a via and a route to all peers."""
    if blocked[start]:
        return {start[1:]}
    todo = deque([start[1:]])
    seen = set(todo)
    while todo:
        x, y = todo.popleft()
        if not drill[x,y] and not blocked[1,x,y]:
            return set()
        for dx,dy,_ in STEPS:
            pos = x+dx, y+dy
            if pos in seen or not (0 <= pos[0] < drill.shape[0] and 0 <= pos[1] < drill.shape[1]) or blocked[0,pos[0],pos[1]]:
                continue
            if forbidden and dx*x+dy*y in forbidden[dx,dy]:
                continue
            seen.add(pos)
            todo.append(pos)
    return set() if all(node[1:] in seen for node in peers) else seen


def escape_losses(pads, holes, strategy, profile, result):
    """Replay copper prefixes to identify the net which closed each previously viable exit."""
    prewired = usb_escape(pads,profile,holes) if profile.usb_channels else []
    locked = {l[0] for l in prewired}
    order = [n for n in strategy["order"] if n not in locked]
    escapes = result.get("escapes",{})
    offset = len(prewired)
    stages = []
    for pin,entry in escapes.items():
        end = offset + entry["segments"]
        stages.append((pads[pin]["net"],result["lines"][offset:end],[result["vias"][len(stages)]]))
        offset = end
    for n in order:
        stages.append((n,[l for l in result["lines"][offset:] if l[0] == n],
                         [v for v in result["vias"][len(escapes):] if v[0] == n]))
    losses = {}
    for net in sorted({pads[pin]["net"] for pin in result["failed"]}):
        width = strategy["nets"][net]["width_mm"]
        nodes = {pin:(0,round(p["x"]*20),round(p["y"]*20))
                 for pin,p in pads.items() if p["net"] == net}
        cache = {}
        def enclosed(count):
            if count in cache:
                return cache[count]
            lines = prewired + [l for _,ls,_ in stages[:count] for l in ls]
            vias = [v for _,_,vs in stages[:count] for v in vs]
            blocked, drill = obstacles(pads,holes,lines,vias,net,width,profile,
                                       prewired=prewired,escape_count=len(escapes),widen=result.get("widened",()))
            forbidden = parallel_exclusions(lines,net,profile)
            for pin in list(escapes)[:count]:
                if pin in nodes:
                    x,y = escapes[pin]["via"]
                    drill[round(x*20),round(y*20)] = False  # Existing barrel, no new drill.
            cache[count] = {pin:region for pin,start in nodes.items()
                            if pin not in escapes and not pads[pin]["through"]
                            and (region := trapped(start,nodes.values(),blocked,drill,forbidden))}
            return cache[count]
        end = len(escapes) + order.index(net)
        for pin in enclosed(end):
            low, high = 0,end
            if pin in enclosed(0):
                continue
            while high-low > 1:
                mid = (low+high)//2
                if pin in enclosed(mid):
                    high = mid
                else:
                    low = mid
            closing, lines, vias = stages[high-1]
            region = MultiPoint([(x/20,y/20) for x,y in enclosed(high)[pin]])
            gap = max(profile.gap_mm,profile.sensitive_gap_mm) if profile.paired(net,closing) else profile.gap_mm
            reach = gap+.025+max(width/2+.05*2**.5,profile.via_mm[1]/2)
            if high <= len(escapes):
                reach += profile.via_mm[1] + gap + .025
            losses[pin] = dict(net=net,closed_by=closing,step=high,
                               lines=[l for l in lines if region.distance(LineString([l[2:4],l[4:6]])) <= reach+l[6]/2],
                               vias=[v for v in vias if region.distance(Point(v[1:3])) <= reach+v[4]/2])
    return losses


def route(pads, holes, strategy, profile, *, fixed=None, roots=None):
    """Keep the requested net order. Only pre-escape pads that lost access during routing."""
    first = _route(pads,holes,strategy,profile,fixed=fixed,roots=roots)
    if fixed is not None or not first["failed"]:
        return first
    best = current = first
    losses = {}
    widen = set()
    while current["failed"]:
        new = escape_losses(pads,holes,strategy,profile,current)
        if new.keys() - losses.keys():
            losses.update(new)
        else:
            # A legal barrel can still be surrounded below. Reserve room for another via once.
            failed = {pads[k]["net"] for k in current["failed"]}
            escaped = {pads[k]["net"] for k in current.get("escapes",{})}
            if not (failed & escaped) - widen:
                break
            widen.update(failed & escaped)
        current = _route(pads,holes,strategy,profile,roots=roots,protect=losses,widen=widen)
        best = min((best,current), key=lambda r:(len({pads[k]["net"] for k in r["failed"]}),len(r["failed"])))
    if losses:
        best["escape_losses"] = losses
    return best


def _route(pads, holes, strategy, profile, *, fixed=None, roots=None, protect=(), widen=(), repair=None):
    """Prewired outer-layer escapes are obstacles, but allow new vias and plane connections."""
    profile.validate_nets({k:p["net"] for k,p in pads.items()})
    prewired = usb_escape(pads,profile,holes) if profile.usb_channels else []
    if fixed is not None and prewired:
        locked = {line[0] for line in prewired}
        require(not locked.intersection(strategy["order"]) and
                [l for l in fixed["lines"] if l[0] in locked] == prewired, "changed USB escape")
        prewired = []
    lines, vias, log, failed = list(prewired), [], [], []
    nets = defaultdict(dict)
    for pin, p in pads.items():
        require(all(0 <= p[k] <= size for k,size in zip(("x","y"),profile.size_mm)), "pad outside board")
        nets[p["net"]][pin] = (0, round(p["x"]*20), round(p["y"]*20))
    order = strategy["order"]
    if prewired and repair is None:
        locked = {line[0] for line in prewired}
        require(all(order.count(n) == 1 and strategy["nets"][n]["width_mm"] == .3 for n in locked),
                "missing USB strategy or wrong width")
        order = [n for n in order if n not in locked]
    active = [n for n in nets if len(nets[n]) > 1]
    if fixed is not None:
        lines = [l for l in fixed["lines"] if l[0] not in order]
        vias = [v for v in fixed["vias"] if v[0] not in order]
        log = [b for b in fixed["branches"] if b["net"] not in order]
        require(order and not fixed["failed"] and {l[0] for l in lines} ==
                {l[0] for l in fixed["lines"]} - set(order)
                and vias == fixed["vias"] and profile.plane not in order,
                "incomplete fixed copper")
    escapes = {}
    if repair is not None:
        # Only the conflict nets are released. Keep unrelated failures, drills and branch records.
        base, bounds, reserve = repair
        require(fixed is None and order and set(order) <= set(active)
                and not set(order).intersection(l[0] for l in prewired), "invalid repair scope")
        lines = [l for l in base["lines"] if l[0] not in order]
        vias = [v for v in base["vias"] if v[0] not in order]
        log = [b for b in base["branches"] if b["net"] not in order]
        failed = [k for k in base["failed"] if pads[k]["net"] not in order]
        escapes = {k:v for k,v in base.get("escapes",{}).items() if pads[k]["net"] not in order}
        widen = sorted(set(base.get("widened",())) - set(order))
    retained = set(active) - set(order) if repair is not None else {l[0] for l in lines}
    if fixed is not None and profile.plane in active and all(
            pads[p]["through"] for p in nets[profile.plane]):
        retained.add(profile.plane)
    require(sorted(order + list(retained)) == sorted(active),
            "incomplete fixed copper" if fixed is not None else "incomplete net order")
    for pin in protect:
        net = pads[pin]["net"]
        width = strategy["nets"][net]["width_mm"]
        blocked, drill = obstacles(pads,holes,lines,vias,net,width,profile,
                                   prewired=prewired,escape_count=len(escapes),widen=widen)
        path = pathfind(nets[net][pin],set(),blocked,drill | blocked[1],0,True,
                        parallel_exclusions(lines,net,profile))
        if not path:
            continue
        before = len(lines)
        for (_,x,y),(_,u,v) in segments(path[:-1]):
            lines.append([net,1,x/20,y/20,u/20,v/20,width])
        _,x,y = path[-1]
        vias.append([net,x/20,y/20,*profile.via_mm])
        nets[net][pin] = path[-1]
        escapes[pin] = dict(via=[x/20,y/20],segments=len(lines)-before)
    for net in order:
        config = strategy["nets"][net]
        width = config["width_mm"]
        require(width in profile.widths(net), "invalid net width")
        ground = net == profile.plane
        remaining = nets[net].copy()
        # Once escaped nets are connected their extra planning corridors can be reused.
        # The physical copper, drill and clearance masks always include every retained via.
        blocked, drill = obstacles(pads,holes,lines,vias,net,width,profile,
                                   prewired=prewired,escape_count=len(escapes) if repair is None or reserve else 0,
                                   widen=widen)
        if fixed is not None:
            # Local trials preserve the accepted ground plane and all drilled holes.
            drill[:] = True
        if repair is not None:
            x,y,u,v = bounds
            blocked[:,:x,:] = blocked[:,u+1:,:] = True
            blocked[:,:,:y] = blocked[:,:,v+1:] = True
        for pin, node in remaining.items():
            if blocked[node]:
                _, x, y = node
                a, b, u, v = pads[pin]["bounds"]
                options = [(0, i, j) for i in range(x-2, x+3) for j in range(y-2, y+3)
                           if 0 <= i < blocked.shape[1] and 0 <= j < blocked.shape[2]
                           and a < i/20 < u and b < j/20 < v and not blocked[0, i, j]]
                if options:
                    remaining[pin] = min(options, key=lambda p:dist(p, node))
        tree = set()
        if ground:
            for pin in list(remaining):
                if pads[pin]["through"]:
                    tree.add(remaining.pop(pin))
        else:
            preferred = profile.priority.get(net, [])
            root = preferred[0] if preferred else (roots or {}).get(net, min(remaining))
            require(root in remaining, "invalid root")
            if blocked[remaining[root]]:
                failed.append(root)
                continue
            tree.add(remaining.pop(root))
        forbidden = parallel_exclusions(lines, net, profile)
        # Avoid exhausting the entire board when the destination itself has no exit.
        enclosed = (trapped(next(iter(tree)),remaining.values(),blocked,drill,forbidden)
                    if not ground and fixed is None and not forbidden and
                    all(node[0] == 0 for node in nets[net].values()) else set())
        while remaining:
            pin = min(remaining, key=lambda k:(min((dist(remaining[k], p) for p in tree), default=0), k))
            pin = next((p for p in profile.priority.get(net, []) if p in remaining),pin)
            start = remaining.pop(pin)
            if enclosed and start[1:] not in enclosed:
                failed.append(pin)
                continue
            path = pathfind(start, tree, blocked, drill, strategy["via_cost_mm"]*200,
                            ground, forbidden, smooth=fixed is not None)
            if not path and pin in escapes:
                # The barrel is already plated. Its top can still reach the tree if the bottom is enclosed.
                path = pathfind((0,*start[1:]),tree,blocked,drill,strategy["via_cost_mm"]*200,ground,forbidden)
            if not path:
                failed.append(pin)
                continue
            tree.update(path)
            log.append(dict(net=net, pin=pin, target_mm=[path[-1][0]+1, path[-1][1]/20, path[-1][2]/20], steps=len(path)-1))
            for (z,x,y), (t,u,v) in segments(path):
                if z == t:
                    lines.append([net, z+1, x/20, y/20, u/20, v/20, width])
                else:
                    vias.append([net, x/20, y/20, *profile.via_mm])
                    mark(drill, Point(x/20, y/20), profile.via_mm[1]+.08)
    metrics = {}
    for net in (active if fixed is not None or repair is not None or prewired else order):
        traces = [l for l in lines if l[0] == net]
        metrics[net] = dict(mm=round(sum(dist(l[2:4], l[4:6]) for l in traces), 4),
                            bottom_mm=round(sum(dist(l[2:4], l[4:6]) for l in traces if l[1] == 2), 4),
                            vias=sum(v[0] == net for v in vias), segments=len(traces))
    result = dict(lines=lines, vias=vias, branches=log, failed=failed, metrics=metrics, release=False)
    if escapes:
        result["escapes"] = escapes
    if widen:
        result["widened"] = sorted(widen)
    if profile.copper_layers > 2:
        result["plane_layers"] = profile.plane_layers
    return result
