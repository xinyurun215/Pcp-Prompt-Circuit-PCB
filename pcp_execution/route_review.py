"""Independent copper audit for JLCEDA Pro CAM exports (metric 4.5 format)."""

from collections import defaultdict
from heapq import heappop, heappush
import json
import math
import re
from zipfile import ZipFile

from shapely import LineString, Point, Polygon, box, get_parts, make_valid, union_all

from .pin_review import require
from .placement_review import extract


def buffer(shape, radius):
    return shape.buffer(radius, quad_segs=64)


def flash(point, kind, dims):
    x, y = point
    if kind == "polygon":
        return Polygon([(x+u,y+v) for u,v in dims])
    w, h = dims[0], dims[-1]
    if kind == "R":
        return box(x-w/2, y-h/2, x+w/2, y+h/2)
    if kind == "C" or w == h:
        return buffer(Point(point), w/2)
    a, b = max(0,w-h)/2, max(0,h-w)/2
    return buffer(LineString([(x-a,y-b), (x+a,y+b)]), min(w,h)/2)


def copper(data):
    rows = data.decode().strip().splitlines()
    require("%FSLAX45Y45*%" in rows and "%MOMM*%" in rows and rows[-1] == "M02*", "CAM format")
    tools, shapes, flashes, tracks = {}, [], [], []
    macros = {}
    region = previous = None
    drawing_tracks = False
    for line in rows:
        if line in ("G04 Track Start*", "G04 Track End*"):
            drawing_tracks = line == "G04 Track Start*"
        if not line or line.startswith("G04") or line in ("G75*", "M02*", "%FSLAX45Y45*%", "%MOMM*%"):
            continue
        macro = re.fullmatch(r"%AM(PolygonMacro\d+)\*4,1,(\d+),([0-9.,-]+),0\*%", line)
        if macro:
            coords = list(map(float,macro[3].split(",")))
            require(len(coords) == 2*(int(macro[2])+1) and coords[:2] == coords[-2:]
                    and len(coords) >= 8 and macro[1] not in macros, "invalid polygon macro")
            points = list(zip(coords[::2],coords[1::2]))
            require(Polygon(points).is_valid, "invalid polygon contour")
            macros[macro[1]] = points
            continue
        aperture = re.fullmatch(r"%ADD(\d+)(PolygonMacro\d+)\*%",line)
        if aperture:
            require(aperture[2] in macros, "undefined polygon macro")
            tools[aperture[1]] = "polygon", macros[aperture[2]]
            continue
        tool = re.fullmatch(r"%ADD(\d+)([CRO]),([\d.X]+)\*%", line)
        if tool:
            tools[tool[1]] = tool[2], list(map(float, tool[3].split("X")))
            continue
        if line.startswith("G54D"):
            kind, dims = tools[line[4:-1]]
            continue
        if line == "G36*":
            require(region is None, "nested region")
            region = []
            continue
        if line == "G37*":
            require(region and region[0] == region[-1], "open copper region")
            shapes.extend(p for p in get_parts(make_valid(Polygon(region))) if p.area)
            region = None
            continue
        m = re.fullmatch(r"G0([13])X(-?\d+)Y(-?\d+)(?:I(-?\d+)J(-?\d+))?D0([123])\*", line)
        require(m, "unsupported CAM instruction " + line)
        x, y = point = int(m[2])/1e5, int(m[3])/1e5
        if region is not None:
            require(m[1] == "1" and m[6] == ("1" if region else "2"), "unsupported contour")
            region.append(point)
        elif m[6] == "3":
            pad = flash(point, kind, dims)
            flashes.append((point, pad))
            shapes.append(pad)
        elif m[6] == "1":
            require(kind == "C" and previous is not None, "invalid trace")
            path = [previous]
            if m[1] == "3":
                cx, cy = previous[0]+int(m[4])/1e5, previous[1]+int(m[5])/1e5
                a = math.atan2(previous[1]-cy, previous[0]-cx)
                span = (math.atan2(y-cy,x-cx)-a) % math.tau
                r = math.dist(previous, (cx,cy))
                require(abs(math.dist(point,(cx,cy))-r) < .00005 and span > 0, "arc")
                for i in range(1,257):
                    angle = a+span*i/257
                    path.append((cx+r*math.cos(angle), cy+r*math.sin(angle)))
            else:
                if drawing_tracks:
                    tracks.append((*previous, *point, dims[0]))
            shapes.append(buffer(LineString([*path, point]), dims[0]/2))
        previous = point
    require(region is None, "incomplete CAM")
    return union_all(shapes), flashes, tracks


def drills(data, plated=True):
    rows = data.decode().strip().splitlines()
    require((";TYPE=PLATED" if plated else ";TYPE=NON_PLATED") in rows and "METRIC,LZ,0000.00000" in rows and rows[-1] == "M30", "drill file")
    holes, tools = [], {}
    for line in rows:
        if line.startswith("T"):
            if "C" in line:
                key, diameter = line.split("C")
                tools[key] = float(diameter)
            else:
                size = tools[line]
        elif line.startswith("X"):
            points = [tuple(map(float,p[1:].split("Y"))) for p in line.split("G85")]
            holes.append(buffer(Point(points[0]) if len(points)==1 else LineString(points), size/2))
        else:
            require(line.startswith(";") or line in ("M48","METRIC,LZ,0000.00000","%","G05","G90","M30"),
                    "unsupported drill operation")
    return holes


def native(source, pcb, document, reference, args, *, profile, move=None):
    # The editor leaves empty records for discarded line IDs when splitting tees.
    source = "\n".join(l for l in source.splitlines()
                        if not (l.startswith('{"type":"LINE",') and l.endswith("|||")))
    saved, footprints = extract(source, pcb)
    opened, _ = extract(document, pcb)
    require(saved == opened, "file and opened document differ")
    original, old_footprints = extract(reference, pcb)
    if move:
        tag, = [p for (k,_),p in original.items() if k == "ATTR" and p["key"] == "Designator"
                and p["value"] == move["ref"]]
        uid = tag["parentId"]
        x,y,angle = move["position"]
        original["COMPONENT",uid].update(x=round(x/.0254,4), y=round(y/.0254,4), angle=angle)
        tag["x"],tag["y"] = [round(v,4) for v in move["label"]]
        for (kind,_), p in original.items():
            if kind == "ATTR" and p["parentId"] == uid and p["key"] in ("Device","Footprint"):
                p["angle"] = angle
    require(footprints == old_footprints and
            {k:v for k,v in saved.items() if k[0] not in ("LINE","VIA","POUR")} == original,
            "placement or pad change")

    def rules(text):
        return {json.loads(h)["id"]:json.loads(v) for line in text.splitlines()
                if line.startswith('{"type":"RULE",') for h,v in [line.removesuffix("|").split("||",1)]}

    original_rules = rules(reference)
    require(original_rules and rules(source) == original_rules, "changed rules")
    lines, vias, pours = [], [], []
    for (kind, _), p in saved.items():
        if kind == "LINE":
            lines.append([p[k] for k in ("netName","layerId","startX","startY","endX","endY","width")])
        if kind == "VIA":
            require(p["viaType"] == "NORMAL", "via type")
            vias.append([p[k] for k in ("netName","centerX","centerY","holeDiameter","viaDiameter")])
        if kind == "POUR":
            pours.append((p["netName"], p["layerId"], p["path"]))
    def paths(records):
        result = defaultdict(list)
        for net,layer,x,y,u,v,width in records:
            # Compare in native 0.0001 mil units so merged diagonal tees stay collinear.
            require(all(round(coord,4) == coord for coord in (x,y,u,v)), "off-grid centerline")
            result[net,layer,width].append(LineString([(round(x*10000),round(y*10000)),
                                                       (round(u*10000),round(v*10000))]))
        return result

    actual, expected = paths(lines), paths(args["lines"])
    require(actual.keys() == expected.keys(), "changed net, layer or width")
    for key, pieces in actual.items():
        merged = union_all(pieces)
        planned = union_all(expected[key])
        if not merged.equals(planned):
            # A tee splits a diagonal at a separately rounded, already planned endpoint.
            # Only split the plan at these exact nodes. Never snap the readback.
            nodes = {pt for line in expected[key] for pt in line.coords}
            split = []
            for line in expected[key]:
                a,b = line.coords
                hits = [pt for pt in nodes if pt not in (a,b) and line.distance(Point(pt)) <= .5]
                split.append(LineString([a,*sorted(hits,key=lambda pt:math.dist(a,pt)),b]))
            planned = union_all(split)
        require(merged.equals(planned) and
                math.isclose(merged.length,sum(p.length for p in pieces)), "changed centerlines")
    expected_pours = []
    if profile.plane:
        width,height = profile.size_mm
        inset = profile.pour_inset_mm
        a,w,h = (round(mm/.0254,4) for mm in (inset,width-inset,height-inset))
        expected_pours = [(profile.plane,layer,[[a,a,"L",a,h,w,h,w,a,a,a]]) for layer in profile.plane_layers]
    require(sorted(vias) == sorted(args["vias"]) and sorted(pours) == expected_pours, "native copper mismatch")
    return dict(lines=len(lines), vias=len(vias), rules=len(original_rules),
                bottom=profile.plane if 2 in profile.plane_layers else None,
                traces_mm=[[n,l,*(x*.0254 for x in coords)] for n,l,*coords in lines])


def topology(layers, holes, pads, vias, plane_net=None):
    """Flood copper by physical contact only. Assign expected net labels afterwards."""
    require(len(layers) >= 2 and len(layers)%2 == 0 and (len(layers)==2 or plane_net), "invalid copper stack")
    islands = {}
    for side, layer in enumerate(layers):
        for i, p in enumerate(get_parts(layer.difference(union_all(holes)))):
            if p.area > 1e-8:
                islands[side,i] = p
    group = {k:k for k in islands}

    def hit(side, shape):
        matches = [k for k,p in islands.items() if k[0] == side and p.intersection(shape).area > 1e-7]
        require(len(matches) == 1, "missing or ambiguous copper")
        return matches[0]

    drilled = []
    for hole in holes:
        ring = buffer(hole,.02).difference(hole)
        contacts = [hit(side,ring) for side in range(len(layers))]
        require(all(ring.difference(islands[k]).area < 1e-6 for k in contacts), "missing plated annulus")
        drilled.append(contacts)
        old = {group[k] for k in contacts}
        group = {k:group[contacts[0]] if v in old else v for k,v in group.items()}

    labels, members = defaultdict(set), defaultdict(lambda:defaultdict(list))
    pending = list(holes)
    for pin, p in pads.items():
        point = Point(p["x"], p["y"])
        if p["through"]:
            match, = [h for h in pending if h.contains(point)]
            pending.remove(match)
            shape = buffer(match,.02)
        else:
            shape = buffer(point, .06)
        key = group[hit(0, shape)]
        labels[key].add(p["net"])
        members[p["net"]][key].append(pin)
    errors = []
    for net, x, y, drill, _ in vias:
        match, = [h for h in pending if h.contains(Point(x,y))]
        require(abs(match.bounds[2]-match.bounds[0]-drill)<.0001, "via drill")
        pending.remove(match)
        key = group[hit(0, buffer(match,.02))]
        labels[key].add(net)
        if key not in members[net]:
            errors.append(["FLOATING_VIA",net,x,y])
    require(not pending, "surplus holes")
    for key in sorted(set(group.values())):
        if len(labels[key]) != 1:
            errors.append(["SHORT" if labels[key] else "ORPHAN",sorted(labels[key])])
    for net, groups in members.items():
        if len(groups) != 1:
            errors.append(["OPEN",net,list(groups.values())])
    planes = []
    reference_sides = [1] if len(layers) == 2 else range(1,len(layers)-1)
    for side in reference_sides:
        ground = {k:p for k,p in islands.items() if k[0] == side and group[k] in members.get(plane_net,{})}
        if len(layers) > 2:
            if len(ground) != 1:
                errors.append(["GROUND_PLANE",side,len(ground)])
            # A signal annulus may touch its barrel, never a second barrel or an inner route.
            counts = defaultdict(int)
            for contacts in drilled:
                counts[contacts[side]] += 1
            for k,count in counts.items():
                if k not in ground and count != 1:
                    errors.append(["INNER_BRIDGE",side,count])
        planes.append(union_all(list(ground.values())))
    gap = min((p.distance(islands[j]) for k,p in islands.items() for j in islands
               if k[0] == j[0] and labels[group[k]] != labels[group[j]]), default=None)
    result = dict(errors=errors, groups=len(set(group.values())), gap_mm=gap, ground_mm2=planes[0].area,
                  pins={net:list(g.values()) for net,g in members.items()})
    if len(layers) > 2:
        result["inner_ground_mm2"] = [p.area for p in planes]
        return result, (planes[0],planes[-1])
    return result, planes[0]


def inner_copper(z, profile):
    names = [f"Gerber_InnerLayer{i}.G{i}" for i in range(1,profile.copper_layers-1)]
    require(sorted(n for n in z.namelist() if n.startswith("Gerber_Inner")) == sorted(names),
            "CAM layer mismatch")
    layers = []
    for name in names:
        inner, _, tracks = copper(z.read(name))
        require(not tracks, "routed reference layer")
        layers.append(inner)
    return layers


def cam(archive, pads, cutouts, route, profile):
    require(route.get("plane_layers",profile.plane_layers) == profile.plane_layers, "wrong reference layers")
    with ZipFile(archive) as z:
        top, front, top_tracks = copper(z.read("Gerber_TopLayer.GTL"))
        bottom, back, bottom_tracks = copper(z.read("Gerber_BottomLayer.GBL"))
        layers = [top,*inner_copper(z,profile),bottom]
        holes = drills(z.read("Drill_PTH_Through.DRL")) if "Drill_PTH_Through.DRL" in z.namelist() else []
        unplated = drills(z.read("Drill_NPTH_Through.DRL"), plated=False) if "Drill_NPTH_Through.DRL" in z.namelist() else []
    locators = union_all(unplated)
    require(len(unplated) == len(cutouts) and
            (not cutouts or locators.hausdorff_distance(union_all([buffer(Point(x,y),r) for x,y,r in cutouts])) < .0001),
            "locator drill mismatch")
    report, plane = topology([layer.difference(locators) for layer in layers], holes, pads, route["vias"], profile.plane)
    pad_copper = []

    def take(flashes, point):
        item = min(flashes, key=lambda row:math.dist(row[0],point))
        require(math.dist(item[0],point) < .001, "CAM flash position")
        flashes.remove(item)
        return item[1]

    for p in pads.values():
        point = p["x"],p["y"]
        land = take(front,point)
        if "polygon" in p:
            require(land.exterior.hausdorff_distance(Polygon(p["polygon"]).exterior) < .001,
                    "changed polygon pad")
        pad_copper.append((p["net"],1,land))
        if p["through"]:
            pad_copper.append((p["net"],2,take(back,point)))
    for net,x,y,_,d in route["vias"]:
        for flashes in (front,back):
            shape = take(flashes,(x,y))
            require(abs(shape.bounds[2]-shape.bounds[0]-d) < .001, "CAM via diameter")
    require(not front and not back, "unaccounted flashes")
    traces = []
    for net,layer,x,y,u,v,w in route["lines"]:
        candidates = top_tracks if layer == 1 else bottom_tracks
        match = min(candidates, key=lambda t:math.dist(t,(x,y,u,v,w)))
        require(math.dist(match,(x,y,u,v,w)) < .001, "missing CAM trace")
        candidates.remove(match)
        traces.append((net,layer,LineString([match[:2],match[2:4]]),match[4]))
    require(not top_tracks and not bottom_tracks, "unaccounted traces")
    report["track_locator_gap_mm"] = min(t.distance(locators)-w/2 for _,_,t,w in traces) if cutouts else None
    report["measurements"] = measurements(traces,pad_copper,plane,profile)
    for metric,(net,start,end) in profile.paths.items():
        report["measurements"][metric] = bypass(traces,pads,net,start,end)
    report["ground_plane_parts"] = len(list(get_parts(plane[0] if isinstance(plane,tuple) else plane)))
    if profile.usb_channels:
        paths = []
        for outer,inner,entry,exit_pin,mcu in profile.usb_channels:
            conn, signal = pads[entry]["net"], pads[mcu]["net"]
            for net in (conn,signal):
                require(not any(v[0] == net for v in route["vias"]) and
                        all(l == 1 and abs(w-.3)<.0001 for n,l,t,w in traces if n == net), "USB layer or width")
                for n,l,t,w in traces:
                    if n == net and t.buffer(w/2).difference(plane[0] if isinstance(plane,tuple) else plane).area > 1e-6:
                        report["errors"].append(["USB_REFERENCE",net,list(t.bounds)])
            tail = bypass(traces,pads,signal,exit_pin,mcu)
            paths.append(dict(signal=signal, tail_mm=tail, **{p:tail+bypass(traces,pads,conn,p,entry)
                                                            for p in (inner,outer)}))
        report["usb_paths_mm"] = paths
    return report


def parallel_mm(a, b):
    """Projected common length for parallel centerlines. Allow CAM coordinate rounding only."""
    (x,y),(u,v) = a.coords
    (i,j),(r,s) = b.coords
    dx, dy = (u-x)/a.length, (v-y)/a.length
    if abs(dx*(s-j)-dy*(r-i)) > .00004:
        return 0
    start, end = sorted([(i-x)*dx+(j-y)*dy, (r-x)*dx+(s-y)*dy])
    overlap = min(end,a.length)-max(0,start)
    return overlap if overlap > .00004 else 0


def measurements(traces, pad_copper, plane, profile):
    metrics = {}
    def missing(layer, trace):
        if isinstance(plane,tuple):
            return trace.difference(plane[layer-1])
        return trace.difference(plane) if layer == 1 else trace
    for net in sorted({n for n,_,_,_ in traces}):
        own = [(l,t,w) for n,l,t,w in traces if n == net]
        metrics[net] = dict(
            width_min=min(w for _,_,w in own),
            length=sum(t.length for _,t,_ in own),
            gap=min((t.distance(s)-(w+z)/2 for l,t,w in own for n,k,s,z in traces if n!=net and l==k), default=None),
            pad_gap=min((t.distance(p)-w/2 for l,t,w in own for n,k,p in pad_copper if n!=net and l==k), default=None),
            off_plane=sum(missing(l,t).length for l,t,_ in own),
            interruptions=[list(part.bounds) for l,t,_ in own for part in get_parts(missing(l,t))
                           if (l==1 or isinstance(plane,tuple)) and part.length > 1e-5])
    parallel = sum(parallel_mm(t,s) for i,(n,l,t,_) in enumerate(traces)
                   for m,k,s,_ in traces[i+1:] if l == k and profile.paired(n,m))
    def smallest(key):
        return min((m[key] for m in metrics.values() if m[key] is not None), default=None)
    return dict(per_net=metrics, track_width_min=smallest("width_min"),
                track_gap_min=smallest("gap"),pad_track_gap_min=smallest("pad_gap"),
                **{profile.parallel_metric:parallel})


def bypass(traces, pads, supply, start, end):
    """Length of a specified top-side path between pad landings, in mm."""
    graph = defaultdict(list)
    for net, layer, path, _ in traces:
        if net == supply and layer == 1:
            a,b = path.coords
            graph[a].append((path.length,b))
            graph[b].append((path.length,a))

    def landing(pin):
        p = pads[pin]
        center = p["x"], p["y"]
        node = min(graph, key=lambda point:math.dist(point,center))
        require(box(*p["bounds"]).contains(Point(node)), "missing bypass landing")
        return node

    queue, seen = [(0,landing(start))], set()
    target = landing(end)
    while queue:
        length, node = heappop(queue)
        if node == target:
            return length
        if node not in seen:
            seen.add(node)
            for weight, next_node in graph[node]:
                heappush(queue,(length+weight,next_node))
    raise ValueError("no direct bypass path")


def verdict(report, drc, rats, p1, profile=None):
    failures = list(report["errors"])
    if (drc["state"] != "passed" or drc["failedItems"] or drc["totalCount"] or drc["violations"]):
        failures.append(["DRC",drc["state"],drc["totalCount"]])
    if rats["total"] or rats["hasMore"] or rats["items"]:
        failures.append(["RATLINES",rats["total"]])
    if (profile is None or profile.plane) and report["ground_plane_parts"] != 1:
        failures.append(["GROUND_PLANE",report["ground_plane_parts"]])
    if ((report["track_locator_gap_mm"] is not None and
         report["track_locator_gap_mm"] < (profile.hole_gap_mm if profile else .3))
            or (report["gap_mm"] is not None and report["gap_mm"] < (profile.gap_mm if profile else .1524))):
        failures.append(["CLEARANCE"])
    if p1["status"] != "FEASIBLE":
        failures.append(["P1",p1["status"]])
    return dict(status="REJECT" if failures else "ROUTING_PASS", failures=failures, release=False)


def review_copy(task, placement, qualified, rules, sources, project, folder, args, route, *,
                move=None, placement_check=None):
    """Compare a reopened copy with its frozen placement, host primitives and actual exported copper."""
    from pcp_planning.__main__ import read_json
    from .constraints import evaluate

    base = placement / "reopen"
    info = read_json(folder / "project.json")
    require(info["uuid"] == args["project"] and info["name"] == project.name
            and info["pcbs"][0]["uuid"] == args["pcb"], "wrong reopened copy")
    require(read_json(folder / "schematic-drc.json") == [], "schematic DRC")
    for name in ("netlist.json", "pcbnet.json"):
        original = read_json(base / name)
        require(info["uuid"] != original["projectId"] and read_json(folder / name) ==
                dict(original, projectId=info["uuid"]), "netlist or rule change")
    reference = placement / read_json(base / "project.json")["name"] / "pcb/PCB1.epcb2"
    require(route["binding"] == task.binding and not route["failed"], "unbound route")
    saved = native((project / "pcb/PCB1.epcb2").read_text(encoding="utf8"), args["pcb"],
                   (folder / "doc.txt").read_text(encoding="utf8"), reference.read_text(encoding="utf8"),
                   args, profile=task.profile, move=move)
    counts = read_json(folder / "parts.json")
    require(all(counts[k] == saved[k] for k in ("lines","vias")), "readback count mismatch")
    report = cam(folder / "cam.zip",task.pads,task.holes,dict(route,lines=saved.pop("traces_mm")),task.profile)
    layout = read_json(placement / "layout.json")
    values = layout["candidates"][layout["selected"]]["measurements_mm"].copy()
    if move:
        require(placement_check and not placement_check["violations"], "invalid placement")
        values = placement_check["measurements_mm"].copy()
    values.update({k:v for k,v in report["measurements"].items() if k != "per_net" and v is not None})
    trials = dict(constraints_sha256=task.binding["constraints"],
                  candidates=dict(routed={k:[v,"mm"] for k,v in values.items()}))
    p1 = evaluate(qualified,read_json(rules),sources,trials)["candidates"]["routed"]
    drc, rats = read_json(folder / "drc.json"), read_json(folder / "rats.json")
    return dict(verdict(report,drc,rats,p1,task.profile), native=saved, copper=report, p1=p1,
                drc=drc["totalCount"], ratlines=rats["total"])
