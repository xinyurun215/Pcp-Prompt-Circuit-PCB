"""Propose a controller board profile from an approved order and reopened schematic."""

import argparse
from collections import defaultdict
import json
from math import ceil, dist, exp, isclose, isfinite
from pathlib import Path
import re

from shapely import LineString, Point

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .agent_runtime import store
from .board_profile import BoardProfile, check_mounting_holes
from .controller import magnitude, passive_value
from .design import identity, load_plan
from .documents import sha
from .integrity import controller_nets, microstrip
from .layout import Board, box, center, footprint, gap, turn
from .pin_review import require
from .revision import audit, read_candidate
from .routing import polygon_land, route, usb_escape
from .schematic_review import _freeze_export
from .usb4105 import MIL


def mechanical_limits(sources, limits, pending):
    """Accept explicit centre-on-edge and absolute circular NPTH instructions only."""
    sentences = [(name, s.strip()) for name, row in sorted(sources.items())
                 for s in re.split(r"[。；;\n]", row["text"]) if s.strip()]
    edges = {"左":"left", "右":"right", "上":"top", "下":"bottom"}
    requests = defaultdict(list)
    for name, sentence in sentences:
        if not re.search(r"电源(?:输入|座|接口|连接器)|供电(?:座|接口)|USB[- ]?C", sentence, re.I):
            continue
        if not re.search(r"边缘|板边|[左右上下](?:边|侧|[上下]角)|居中", sentence):
            continue
        side = re.findall(r"([左右上下])(?:边缘|边|侧)(?:的)?\s*(?:居中|正中|中点|中央)", sentence)
        if len(side) != 1 or re.search(r"不要|不得|禁止|改为|或|不在|不能", sentence):
            pending["supply_edge"] = dict(reason="unsupported", evidence=[name,sentence])
        else:
            requests[edges[side[0]]].append([name,sentence])
    if len(requests) > 1:
        pending["supply_edge"] = dict(reason="ambiguous", matches=list(requests.values()))
    elif requests and "supply_edge" not in pending:
        edge, evidence = next(iter(requests.items()))
        limits["supply_edge"] = dict(value=edge, evidence=evidence)

    holes = [[n,s] for n,s in sentences if re.search(r"安装孔|固定孔|NPTH",s,re.I)]
    if not holes:
        return
    frame = [[n,s] for n,s in sentences if re.search(r"原点|正向|[XY]轴?向",s,re.I)]
    axes = re.sub(r"\s+", "", "".join(s for _,s in frame)).upper()
    evidence = frame + holes
    number = r"\d+(?:\.\d+)?"
    point = rf"[（(]\s*({number})\s*[,，]\s*({number})\s*[)）]\s*mm"
    try:
        require("左下角为原点" in axes and re.search("向右为X正向|X轴?向右",axes)
                and re.search("向上为Y正向|Y轴?向上",axes)
                and not re.search("右[上下]角|左上角|向左|向下|反向|改为|不以",axes),
                "unsupported coordinate frame")
        rows = []
        for _, sentence in holes:
            points = re.findall(point,sentence,re.I)
            rest = re.sub(point,"@",sentence,flags=re.I)
            spec = re.fullmatch(rf"在?\s*@(?:\s*(?:和|及|、|，|,)\s*@)*\s*(?:各)?(?:开|设|设置)?(?:一个)?"
                                rf"\s*(?:直径|[ØΦ])\s*({number})\s*mm\s*的?\s*(?:非金属化(?:安装孔|固定孔)|NPTH)", rest,re.I)
            require(spec and points, "unsupported mounting hole description")
            rows.extend([float(x),float(y),float(spec[1])] for x,y in points)
        require("size_mm" in limits, "missing board size")
        check_mounting_holes(limits["size_mm"]["value"], rows)
        limits["mounting_holes_mm"] = dict(value=rows, evidence=evidence)
    except ValueError as exc:
        pending["mounting_holes_mm"] = dict(reason=str(exc), evidence=evidence)


def order_limits(order, usb, pending):
    """Read explicit values only. Conflicting or absent values cannot select a board."""
    sources = order["sources"]
    require(order["source_sha256"] == fingerprint(sources), "stale work order")
    limits = {}
    for key, pattern in {
        "size_mm": r"板框\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*[×xX*]\s*(\d+(?:\.\d+)?)\s*mm",
        "layers": r"(双|二|四|六|\d+)\s*层(?!铜|介质|均)",
        "thickness_mm": r"(?:板厚度?\s*(?:为|=)?\s*|(?:嘉立创|采用)\s*(?=[\d.]+\s*mm\s*FR-?4))(\d+(?:\.\d+)?)\s*mm",
        "outer_copper_oz": r"外层(?:铜厚度?)?\s*(?:为|=)?\s*(\d+(?:\.\d+)?)\s*oz",
        "target_ohm": r"差分阻抗(?:目标)?(?:为|是|=)?\s*(\d+(?:\.\d+)?)\s*(?:Ω|欧姆)",
    }.items():
        if key == "target_ohm" and not usb:
            continue
        found = defaultdict(list)
        for name, row in sorted(sources.items()):
            for m in re.finditer(pattern, row["text"], re.I):
                if key == "layers":
                    val = int({"双":"2", "二":"2", "四":"4", "六":"6"}.get(m[1], m[1]))
                else:
                    val = tuple(map(float, m.groups())) if key == "size_mm" else float(m[1])
                found[val].append([name, m[0]])
        if key in ("thickness_mm","outer_copper_oz"):
            label = "板厚" if key == "thickness_mm" else "铜厚"
            unknown = [[n,row["text"]] for n,row in sources.items()
                       if label in re.sub(pattern,"",row["text"],flags=re.I)]
            if unknown:
                pending[key] = dict(reason="unsupported",matches=unknown)
                continue
            if not found:
                continue
        if len(found) != 1:
            pending[key] = dict(reason="ambiguous" if found else "missing", matches=list(found.values()))
        else:
            value, evidence = next(iter(found.items()))
            require(all(isfinite(v) and v > 0 for v in (value if isinstance(value, tuple) else [value])), "invalid "+key)
            limits[key] = dict(value=value, evidence=evidence)
    if limits.get("outer_copper_oz",{}).get("value",1) != 1:
        pending["outer_copper_oz"] = dict(reason="only 1 oz fabrication rules available",
                                          evidence=limits["outer_copper_oz"]["evidence"])
    mechanical_limits(sources, limits, pending)
    return limits


def fab_limits(snapshot, layers):
    """Read ordinary 1 oz dimensions from a JLC capabilities snapshot, in mm."""
    text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", snapshot.decode("utf8")))
    row = text.partition("Min. track width and spacing (1 oz)")[2].partition("Min. track width and spacing (2 oz)")[0]
    layer = "1- and 2-layer" if layers == 2 else "Multilayer"
    trace = re.search(layer + r": ([\d.]+) / ([\d.]+) mm", row)
    pad = re.search(r"Pad to track clearance \(1oz\) ([\d.]+)mm", text)
    smd = re.search(r"SMD pad to pad clearance \(different nets\) ([\d.]+)mm", text)
    require(trace and pad and smd, "missing fabrication limits")
    values = [trace[1], trace[2], pad[1], smd[1]]
    names = ["track_width_min", "track_gap_min", "pad_track_gap_min", "smd_pad_gap_min"]
    require(all(float(v) > 0 for v in values), "invalid fabrication limits")
    return dict(sha256=sha(snapshot), section="Traces / 1 oz / "+layer,
                bounds_mm={k: {"min": dict(value=v, rule="fab:"+k)} for k, v in zip(names, values)})


def pair_geometry(stack, snapshot, layers, target, thickness_mm=None):
    """The existing escape supports one geometry. Do not silently retarget it."""
    require(sha(snapshot) == stack["sha256"], "unbound stack snapshot")
    require(thickness_mm is None or stack.get("nominal_mm") == thickness_mm,
            "stack thickness differs from order")
    text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", snapshot.decode("utf8")))
    row = text.partition(stack["name"]+" Stackup ")[2].partition("Bottom Layer Copper ")
    require(row[1] and " Stackup " not in row[0], "missing stack table")
    values = [float(v) for v in re.findall(r"(\d+\.\d+)mm", row[0])]
    bottom = re.match(r"(\d+\.\d+)mm", row[2])
    require(len(values) >= 6 and bottom and
            [values[0], values[2], values[4], float(bottom[1])] == stack["copper_mm"] and
            [values[1], values[3], values[-1]] == stack["dielectric_mm"] and
            row[0].count("Prepreg ") == 2 and values[-1] == values[1],
            "stack dimensions differ from snapshot")
    require(layers == 4 and stack["layers"] == ["signal", "GND", "GND", "signal"]
            and stack["target_ohm"] == target and stack["width_mm"] == .3
            and stack["spacing_mm"] == .2, "unsupported USB stack or geometry")
    h, er, t = stack["dielectric_mm"][0], stack["prepreg_er"], stack["copper_mm"][0]
    require(h > 0 and t > 0 and er > 1, "invalid stack")
    z = microstrip(stack["width_mm"], dict(core_mm=h, er=er, top_mm=t))
    return dict(stack_sha256=fingerprint(stack), snapshot_sha256=stack["sha256"], name=stack["name"],
                width_mm=.3, spacing_mm=.2, target_ohm=target, assumed_er=er,
                estimated_ohm=2*z*(1-.48*exp(-.96*.2/h)), verified=False)


def connections(parts, models, nets, roles, *, shared_storage=None):
    """Bind passives through actual nets, including swapped nonpolar pad numbers."""
    kinds = {m["kind"]: ref for ref, m in models.items() if m["kind"] not in ("capacitor", "resistor")}
    anchors, priority = [], {}
    used = defaultdict(int)

    def pins(ref, role):
        return sorted(n for n, r in models[ref]["pins"].items() if r == role)

    def anchor(ref, parent, role):
        net = roles[role]
        candidates = pins(parent, role)
        if models[parent]["kind"] == "crystal":
            candidates = [n for n,r in models[parent]["pins"].items()
                          if r in ("xin","xout") and nets[parent][n] == net]
        require(candidates, "missing parent pin "+ref)
        pad, = [n for n, label in nets[ref].items() if label == net]
        if role == "supply" and len(candidates) > 1:
            # A pin hint in the proposed circuit can only select a same-rail physical pin.
            hint = parts[ref]["role"]
            explicit = re.findall(r"(?:\bpin\s*|引脚\s*|\bV\w*\()(\d+)", hint, re.I)
            names = {p["number"]: p["name"] for p in parts[parent]["pins"]}
            matches = [n for n in candidates if n in explicit]
            named = [n for n in candidates if names[n] and re.search(
                r"(?<![A-Za-z0-9_])"+re.escape(names[n])+r"(?![A-Za-z0-9_])", hint)]
            require(not explicit or matches, "unmatched supply pin hint "+ref)
            candidates = matches or named or candidates
        if "local_to" in models[ref]:
            candidates = [n for n in candidates if parent+"."+n == models[ref]["local_to"]]
            require(candidates, "conflicting local capacitor target "+ref)
        number = min(candidates, key=lambda n: (used[parent, n], n))
        used[parent, number] += 1
        anchors.append([ref+"."+pad, parent+"."+number])
        return ref+"."+pad

    reg, cpu = kinds["ldo"], kinds["mcu"]
    for role in ("vin", "supply"):
        priority[roles[role]] = [reg+"."+n for n in pins(reg, role)]
    if "crystal" in kinds:
        anchor(kinds["crystal"], cpu, "xin")
    local, shared = defaultdict(list), []
    for ref, m in sorted(models.items()):
        if m["kind"] not in ("capacitor", "resistor"):
            continue
        active = set(m["pins"].values()) - {"gnd"}
        role = "reset" if "reset" in active else next(iter(active))
        if role in ("cc1", "cc2"):
            parent = kinds["usb_sink"]
        elif role in ("xin", "xout"):
            parent = kinds["crystal"]
        elif role == "vin":
            parent = reg
        elif role == "supply":
            owners = [r for r in (reg,cpu) if set(parts[ref]["modules"]) & set(parts[r]["modules"])]
            if m["kind"] == "capacitor" and set(m["pins"].values()) == {"supply","gnd"}:
                if len(owners) == 2:
                    shared.append(ref)
                    continue
                if len(owners) == 1:
                    local[owners[0]].append(ref)
            require(len(owners) == 1, "ambiguous supply owner "+ref)
            parent, = owners
        else:
            parent = cpu
        target = anchor(ref, parent, role)
        if parent == reg:
            priority[roles[role]].append(target)

    # Reserve the nearest sites for dedicated bypasses. Only treat a larger
    # capacitor as shared storage when both endpoints have their own bypass.
    def capacitance(ref):
        require(set(nets[ref].values()) == {roles["supply"],roles["gnd"]}, "wrong supply rail "+ref)
        return magnitude(passive_value(parts[ref]).partition("/")[0], "F")

    for ref in shared:
        bulk = capacitance(ref)
        bypasses = {}
        for owner in (reg,cpu):
            rail = {nets[owner][n] for n in pins(owner,"supply")}
            bypasses[owner] = [cap for cap in local[owner]
                               if 0 < (v := capacitance(cap)) < bulk and not isclose(v,bulk)]
            require(rail == {roles["supply"]} and bypasses[owner], "ambiguous supply owner "+ref)
        priority[roles["supply"]].append(anchor(ref,reg,"supply"))
        if shared_storage is not None:
            shared_storage[ref] = dict(local_capacitors=bypasses, trial_target=anchors[-1][1],
                                       method="larger shared capacitor near regulator after local bypasses")
    return kinds, anchors, priority


def route_strategy(roles, profile):
    if "xin" in roles:
        groups = ("cc1 cc2", "xin xout", "gnd reset", "vin supply", "swclk swdio", "tx rx boot")
    else:
        groups = ("dm_conn dp_conn dm dp", "cc1 cc2", "swdio swclk", "tx rx", "gnd", "vin supply", "reset boot")
    order = [roles[k] for group in groups for k in group.split() if k in roles]
    require(set(order) == set(roles.values()), "unknown signal class")
    return dict(order=order, via_cost_mm=8,
                nets={n: dict(role=k, width_mm=min(profile.widths(n))) for k,n in roles.items()})


def read_locators(source, netlist, frozen, library):
    """Bind native cutouts to the project-local footprint and the catalog pad geometry."""
    refs = {c["props"]["Designator"]: c["props"]["Footprint"] for c in netlist["components"].values()}
    require(refs.keys() == frozen["devices"].keys(), "different footprint set")
    used = set(refs.values())
    docs = {}
    doc = None
    for line in source.splitlines():
        if not line:
            continue
        header, raw = line.removesuffix("|").split("||", 1)
        kind = json.loads(header)["type"]
        if kind == "DOCHEAD":
            head = json.loads(raw)
            uid = head["uuid"]
            doc = None
            if head["docType"] == "FOOTPRINT" and uid in used:
                require(uid not in docs, "duplicate native footprint "+uid)
                doc = docs[uid] = dict(pads={}, holes=[])
        elif doc is not None and kind == "META":
            require("source" not in doc, "duplicate footprint source")
            doc["source"] = json.loads(raw)["source"]
        elif doc is not None and kind == "PAD":
            p = json.loads(raw)
            number, layer, shape = p["num"], p["layerId"], p["defaultPad"]
            require(number not in doc["pads"] and layer in (1, 12) and not p.get("specialPad"),
                    "unsupported native pad "+number)
            if shape["padType"] == "POLYGON":
                require(layer == 1 and p["padAngle"] == 0, "unsupported polygon orientation")
                bounds = polygon_land(shape["path"], lambda x,y: (x*MIL, y*MIL)).bounds
            else:
                require(shape["padType"] in ("RECT", "OVAL", "ELLIPSE") and p["padAngle"] % 90 == 0,
                        "unsupported native pad shape "+number)
                w, h = turn(shape["width"], shape["height"], p["padAngle"] % 360)
                x, y = p["centerX"], p["centerY"]
                bounds = tuple(v*MIL for v in (x-abs(w)/2, y-abs(h)/2, x+abs(w)/2, y+abs(h)/2))
            doc["pads"][number] = (bounds, layer == 1)
        elif doc is not None and (raw or kind in ("FILL", "POLY")):
            row = json.loads(raw)
            if row.get("layerId") == 12:
                require(kind in ("FILL", "POLY"), "unsupported mechanical primitive "+kind)
                path = row.get("path")
                require(isinstance(path, list) and len(path) == 1 and isinstance(path[0], list)
                        and len(path[0]) == 4, "unsupported locator path "+kind)
                shape, x, y, radius = path[0]
                require(shape == "CIRCLE" and all(isfinite(v) for v in (x,y,radius)) and radius > 0,
                        "unsupported locator "+kind)
                doc["holes"].append((x, y, radius))

    result = {}
    for ref, uid in sorted(refs.items()):
        foot = frozen["devices"][ref]["footprint"]
        require(uid in docs and docs[uid].get("source") == foot["uuid"]+"|"+foot["libraryUuid"],
                "wrong native footprint "+ref)
        pads = docs[uid]["pads"]
        expected = library["geometry"][foot["uuid"]]["pads"]
        require(len(pads) == len(expected), "different native pad count "+ref)
        for p in expected:
            number = p["padNumber"]
            require(number in pads and pads[number][1] == (p["layerIds"] == [1])
                    and dist(pads[number][0], box(p["bbox"], 0)) < 1e-6, "changed native pad "+ref+"."+number)
        result[ref] = docs[uid]["holes"]
    return result


def placed_locators(local, positions, pins, profile):
    require(local.keys() == positions.keys(), "incomplete locator evidence")
    holes = []
    w, h = profile.size_mm
    for ref, rows in local.items():
        x, y, angle = positions[ref]
        for u, v, radius in rows:
            dx, dy = turn(u, v, angle)
            a, b, r = x+dx*MIL, y+dy*MIL, radius*MIL
            require(r <= a <= w-r and r <= b <= h-r, "locator outside outline "+ref)
            for pin, p in pins.items():
                require(gap((a,b,a,b), p["bounds"]) >= r+profile.hole_gap_mm, "locator near pad "+pin)
            require(all(dist((a,b), (i,j)) >= r+s for i,j,s in holes), "overlapping locators "+ref)
            holes.append((a,b,r))
    return holes


def locator_gaps(holes, lines, vias, minimum):
    track = min((Point(x,y).distance(LineString([(a,b),(c,d)]))-r-w/2
                 for x,y,r in holes for _,_,a,b,c,d,w in lines), default=None)
    via = min((dist((x,y),(a,b))-r-d/2 for x,y,r in holes for _,a,b,_,d in vias), default=None)
    require(track is None or track >= minimum, "locator too close to track")
    require(via is None or via >= minimum, "locator too close to via")
    return dict(track_mm=track, via_mm=via, required_mm=minimum)


def propose(design, frozen, models, library, size, layers, bounds, *, try_route=False, sources=None,
            locators=None, limits=None):
    require(not try_route or locators is not None, "missing locator evidence")
    limits = limits or {}
    require(limits.get("outer_copper_oz",{}).get("value",1) == 1, "unsupported outer copper weight")
    parts = {p["ref"]: p for p in design["parts"]}
    nets = frozen["pins"]
    pads = {r+"."+n: dict(net=v) for r, row in nets.items() for n, v in row.items()}
    roles = controller_nets(models, pads)
    shared_storage = {}
    kinds, anchors, priority = connections(parts, models, nets, roles, shared_storage=shared_storage)
    w, h = size
    gap = max(.1524, *(float(bounds[k]["min"]["value"]) for k in ("track_gap_min", "pad_track_gap_min")))
    width = max(.2, float(bounds["track_width_min"]["min"]["value"]))
    fixed, overhang, keepouts, channels = {}, {}, [], []
    widths = {roles[k]: [max(.3, width)] for k in ("vin", "supply", "gnd")}

    def shape(ref, angle):
        uid = frozen["devices"][ref]["footprint"]["uuid"]
        require(uid in library["geometry"], "missing footprint geometry "+ref)
        return footprint(library["geometry"][uid], angle, nets[ref])

    def fix(ref, x, y, angle):
        fixed[ref] = [round(x, 4), round(y, 4), angle]

    def centered(ref, edge):
        angle = {"bottom":0, "right":90, "top":180, "left":270}[edge]
        a,b,c,d = shape(ref,angle)[0]
        x = 1-a if edge == "left" else w-1-c if edge == "right" else (w-a-c)/2
        y = 1-b if edge == "bottom" else h-1-d if edge == "top" else (h-b-d)/2
        fix(ref, x, y, angle)

    # The 1 mm setback is a trial assumption. Centre the body, not its library origin.
    inlet = kinds.get("usb_sink", kinds.get("supply"))
    cpu, reg = kinds["mcu"], kinds["ldo"]
    edge = limits.get("supply_edge",{}).get("value","bottom")
    if "usb_sink" in kinds:
        require(edge == "bottom", "unsupported USB inlet edge "+edge)
        body, lands = shape(inlet, 0)
        bottom = min(r[1] for r, _, _ in lands.values())
        y = ceil((.75-bottom)*10)/10
        fix(inlet, w/2, y, 0)
        overhang[inlet] = "bottom"
    else:
        centered(inlet,edge)
    for kind, side, angle in [("debug", 1, 90), ("uart", -1, 270)]:
        ref = kinds[kind]
        if "supply_edge" in limits or "mounting_holes_mm" in limits:
            preferred = "right" if side > 0 else "left"
            centered(ref, "bottom" if preferred == edge else preferred)
            continue
        a, b, c, d = shape(ref, angle)[0]
        fix(ref, w-1-c if side > 0 else 1-a, min(h*2/3, h-1-d), angle)
    fix(reg, w/5, h/4, 270)
    if "usb_esd" in kinds:
        esd = kinds["usb_esd"]
        def contacts(ref, role):
            return [n for n, r in models[ref]["pins"].items() if r == role]

        def midpoint(ref, angle, labels):
            lands = shape(ref, angle)[1]
            points = [center(lands[n][0]) for n in labels]
            return tuple(sum(v)/len(points) for v in zip(*points))

        def align(ref, labels, height):
            delta, _, angle = min((*midpoint(ref, a, labels)[::-1], a) for a in range(0, 360, 90))
            require(delta < 0, "unsupported differential orientation")
            fix(ref, w/2-midpoint(ref, angle, labels)[0], height, angle)

        for role in ("dm", "dp"):
            conn, data = roles[role+"_conn"], roles[role]
            widths[conn] = widths[data] = [.3]
            pair = sorted(contacts(inlet, role), key=lambda n: -abs(center(lands[n][0])[0]))
            for net in (conn, data):
                pin, = [n for n in contacts(esd, role) if nets[esd][n] == net]
                pair.append(pin)
            end, = contacts(cpu, role)
            channels.append([r+"."+n for r, n in zip([inlet, inlet, esd, esd, cpu], [*pair, end])])
        entry = [c[2].split(".")[1] for c in channels]
        align(esd, entry, y+body[3]+1+max(abs(v) for v in shape(esd, 0)[0]))
        align(cpu, contacts(cpu, "dm")+contacts(cpu, "dp"), h*2/3)
        extent = max(abs(center(r)[0]) for r, net, _ in shape(esd, fixed[esd][2])[1].values()
                     if net in (roles["dm"], roles["dp"])) + .15 + gap
        keepouts.append([w/2-extent, y+body[3], w/2+extent, fixed[cpu][1]+shape(cpu, fixed[cpu][2])[0][1]])
    else:
        def header_cost(angle):
            total = 0
            for rect, net, _ in shape(cpu, angle)[1].values():
                target = None
                if net in (roles["swclk"], roles["swdio"]):
                    target = kinds["debug"]
                elif net in (roles["rx"], roles["tx"]):
                    target = kinds["uart"]
                if target:
                    x, y = center(rect)
                    total += dist((w/2+x, h*2/3+y), fixed[target][:2])
            return total
        fix(cpu, w/2, h*2/3, min(range(0, 360, 90), key=header_cost))

    config = dict(size_mm=list(size), plane=roles["gnd"], copper_layers=layers, fixed=fixed,
                  overhang=overhang, anchors=anchors, keepouts=keepouts, priority=priority,
                  widths_mm=[width], net_widths_mm=widths, gap_mm=gap, usb_channels=channels)
    for key in ("mounting_holes_mm","thickness_mm","outer_copper_oz"):
        if key in limits:
            config[key] = limits[key]["value"]
    def attempt(candidate):
        board = Board(frozen, design, library, bounds, BoardProfile(**candidate))
        trial = preview_board(board, roles, try_route, locators)
        if shared_storage:
            trial["shared_storage"] = shared_storage
        return trial

    preview = attempt(config)
    if not try_route or not preview["routing"]["failed"] or not sources:
        return config, preview

    # Keep the crystal before its loads. Try small bypass parts before bulk
    # storage and resistors, without changing any pin, width or clearance.
    def rank(row):
        ref = row[0].split(".")[0]
        kind = models[ref]["kind"]
        if kind == "crystal":
            return -1
        if kind == "capacitor":
            return sources[ref]["attributes"]["F"]
        return float("inf")

    revised = dict(config, anchors=sorted(anchors, key=rank))
    if revised == config:
        return config, preview
    try:
        retry = attempt(revised)
    except ValueError as exc:
        preview["retry"] = dict(reason=str(exc), selected=False)
        return config, preview
    if len(retry["routing"]["failed"]) < len(preview["routing"]["failed"]):
        retry["original"] = dict(board=config, trial=preview)
        return revised, retry
    preview["retry"] = dict(board=revised, trial=retry, selected=False)
    return config, preview


def preview_board(board, roles, try_route, locators):
    trial = board.search(0)
    require(trial["status"] == "PLACEMENT_FEASIBLE", str(trial.get("violations") or trial.get("reason")))
    pins = {pin: dict(net=net, bounds=rect, x=center(rect)[0], y=center(rect)[1], through=not smd)
            for pin, (rect, net, smd) in trial["pads"].items()}
    holes = placed_locators(locators, trial["positions"], pins, board.profile) if locators is not None else None
    mounts = board.profile.mounting_cutouts
    require(all(dist((x,y),(a,b)) > r+s for x,y,r in mounts for a,b,s in holes or []),
            "mounting hole overlaps footprint locator")
    if board.profile.usb_channels and not try_route:
        usb_escape(pins, board.profile, holes or [])
    preview = dict(positions=trial["positions"], measurements_mm=trial["measurements_mm"],
                   pads=pins, boxes=trial["boxes"], locators_mm=holes,
                   blocked_pads=trial["breakout_blocked"], profile_sha256=board.profile.digest,
                   strategy=route_strategy(roles, board.profile))
    if try_route:
        routed = route(pins, holes, preview["strategy"], board.profile)
        gaps = locator_gaps(holes, routed["lines"], routed["vias"], board.profile.hole_gap_mm)
        preview["routing"] = dict(scope="pad bounds, circular locators and mounting holes, excludes copper pours",
                                  locator_gaps=gaps,
                                  failed=routed["failed"], metrics=routed["metrics"],
                                  lines=routed["lines"], vias=routed["vias"], release=False)
        if mounts:
            preview["routing"]["mounting_gaps"] = locator_gaps(
                mounts, routed["lines"], routed["vias"], board.profile.hole_gap_mm)
    return preview


def generate(run, parameters, reopen, library, fab, stack=None, *, try_route=False, schematic=None, intent=None):
    """Offline review only. A proposal is never a new approval or a qualified design."""
    raw, _, events = read_candidate(run.parent, run)
    inputs, plan, _ = load_plan(run.parent)
    order = inputs["order"]
    design, spec = json.loads(raw), read_json(parameters)
    review = audit(run.parent, raw, events, dc=spec, source_dir=parameters.parent/"controller-evidence")
    pending = {}
    result = dict(schema="pcp.board_proposal.v1", status="HOLD", release=False, pending=pending,
                  order_sha256=order["source_sha256"], plan_sha256=fingerprint(plan),
                  design_sha256=sha(raw), parameters_sha256=fingerprint(spec),
                  design_status=review["status"], review_sha256=fingerprint(review))
    usb = "usb_fs" in review.get("controller", {})
    if intent is None:
        limits = order_limits(order, usb, pending)
        ground_text = [name for name, row in order["sources"].items() if re.search(
            r"(?:两|2)个?内层(?:均为|都为|为|均作)(?:地参考平面|地平面|GND)", row["text"], re.I)]
        jlc = any("嘉立创" in item["text"] for item in order["sources"].values())
    else:
        from .board_intent import read_intent
        try:
            verified = read_intent(order, intent)
            require(verified["mode"] == "live", "not a live board intent")
        except (OSError, ValueError, LookupError, TypeError) as exc:
            pending["intent"] = str(exc)
            return result
        result["intent_sha256"] = fingerprint(verified)
        result["unquoted_order_text"] = verified["unquoted"]
        if verified["status"] != "candidate_submitted":
            pending["intent"] = verified["pending"]
            return result
        limits = verified["order_limits"]
        ground_text = [name for name,_ in limits.get("inner_ground",{}).get("evidence",[])]
        jlc = limits["fabricator"]["value"] == "JLCPCB"
        if usb and "target_ohm" not in limits:
            pending["target_ohm"] = "missing USB impedance target"
    result["order_limits"] = limits
    blocked = bool(pending)
    if review["errors"]:
        return dict(result, status="REJECT", errors=review["errors"])
    if "controller" not in review:
        pending["controller"] = review.get("unsupported", "missing controller evidence")
        return result
    checked = review["controller"]
    result["sources"] = checked["sources"]
    pending.update(checked["pending"])
    if review["status"] != "DESIGN_PASS":
        pending["design_review"] = review["status"]
    if checked["pending"] or blocked:
        return result
    layers = limits["layers"]["value"]
    if layers not in (2, 4) or (layers == 4 and not ground_text):
        pending["stack"] = "unsupported or unspecified reference planes"
        return result
    if not jlc:
        pending["fabrication"] = "confirm fabrication process"
        return result

    parts = {p["ref"]:p for p in design["parts"]}
    libs = {}
    for ref, part in parts.items():
        event = events[part["library"]["evidence"]-1]["result"]
        lib = event.get("library", event)
        require(lib["state"] == "matched" and identity(lib["component"]) == identity(part)
                and sorted((p["number"],p["name"]) for p in lib["pins"])
                == sorted((p["number"],p["name"]) for p in part["pins"]), "changed library "+ref)
        libs[ref] = lib
    drawing, approval = read_json(reopen/"drawing-plan.json"), read_json(reopen/"approval.json")
    require(approval["design_sha256"] == drawing["design_sha256"] == sha(raw)
            and approval["plan_sha256"] == fingerprint(plan)
            and approval["drawing_sha256"] == fingerprint(drawing)
            and approval["review_sha256"] == fingerprint(review), "stale schematic")
    frozen = _freeze_export(parts, libs, drawing, approval, reopen)
    result["netlist_sha256"] = frozen["netlist_sha256"]
    geometry = read_json(library)
    result["library_sha256"] = fingerprint(geometry)
    for ref, device in frozen["devices"].items():
        if device["uuid"] not in geometry["items"] or device["footprint"]["uuid"] not in geometry["geometry"]:
            pending["library"] = "missing device or footprint for "+ref
            return result
    pending["mechanical"] = "confirm connector setback, access and enclosure keepouts"
    if result.get("unquoted_order_text"):
        pending["unquoted"] = "review unquoted_order_text for requirements outside the extracted fields"
    if "supply_edge" not in limits:
        pending["mechanical"] += ", confirm inlet edge"
    if "mounting_holes_mm" in limits:
        pending["mounting"] = "trial only, confirm drill tolerances, fastener clearance and native holes"
    pending["process"] = "confirm finished thickness, 1 oz fabrication, via and edge rules"
    locators = None
    if schematic is None:
        pending["locators"] = "provide native schematic for mechanical cutouts"
        if try_route:
            return result
    else:
        try:
            native = schematic.read_bytes()
            result["schematic_sha256"] = sha(native)
            locators = read_locators(native.decode("utf8"), read_json(reopen/"netlist.json"), frozen, geometry)
            result["footprint_locators_mil"] = {ref: rows for ref, rows in locators.items() if rows}
        except (OSError, ValueError, LookupError, TypeError) as exc:
            pending["locators"] = str(exc)
            return result
    try:
        fab_report = result["fabrication"] = fab_limits(fab.read_bytes(), layers)
    except (OSError, ValueError) as exc:
        pending["fabrication"] = str(exc)
        return result
    if usb:
        if not stack or "target_ohm" not in limits:
            pending["differential"] = "missing stack or impedance target"
            return result
        try:
            result["differential"] = pair_geometry(read_json(stack), (stack.parent/"stackup.bin").read_bytes(),
                                                   layers, limits["target_ohm"]["value"],
                                                   limits.get("thickness_mm",{}).get("value"))
        except (OSError, ValueError, LookupError, TypeError, ArithmeticError) as exc:
            pending["differential"] = str(exc)
            return result
        pending["differential"] = "confirm finished stack, impedance tolerance and skew budget"
    try:
        profile, trial = propose(design, frozen, spec["models"], geometry, limits["size_mm"]["value"],
                                 layers, fab_report["bounds_mm"], try_route=try_route, sources=checked["sources"],
                                 locators=locators, limits=limits)
    except ValueError as exc:
        pending["placement"] = str(exc)
        return result
    result["board"], result["trial"] = profile, trial
    if trial.get("shared_storage"):
        pending["shared_storage"] = "confirm shared capacitor placement, regulator stability and local bypasses"
    if try_route and trial["routing"]["failed"]:
        pending["unrouted"] = trial["routing"]["failed"]
    result["derivation"] = {
        "size_mm": "order_limits.size_mm", "copper_layers": "order_limits.layers",
        "plane": dict(method="controller ground pins and reopened netlist", order_sources=ground_text),
        "fixed": {ref: dict(kind=spec["models"][ref]["kind"], footprint=frozen["devices"][ref]["footprint"]["uuid"],
                            method="trial edge placement or functional placement from board dimensions")
                  for ref in profile["fixed"]},
        "overhang": "bottom USB only, pending mechanical review",
        "anchors": [dict(pins=row, refs=[p.split(".")[0] for p in row],
                         net=trial["pads"][row[0]]["net"], hint=parts[row[0].split(".")[0]]["role"],
                         method="common net, controller roles, circuit modules and pin hints")
                    for row in profile["anchors"]],
        "priority": {net: dict(pins=row, method="regulator pins then local capacitors")
                     for net, row in profile["priority"].items()},
        "trial.strategy": "controller roles, prioritize USB or external crystal and local return paths",
        "anchor_order": "crystal first, then increasing capacitance and resistors" if "original" in trial
                        else "crystal first, then designator order",
        "keepouts": "trial USB corridor from aligned pads, half trace width and gap",
        "usb_channels": "dm/dp contact, protection and MCU pins matched by net and geometry",
        "gap_mm": "max of fabrication clearances and 6 mil search floor",
        "widths_mm": "max of fabrication minimum and 0.2 mm trial width",
        "net_widths_mm": "power and ground trial width >=0.3 mm, USB from differential geometry",
    }
    for key in ("mounting_holes_mm","thickness_mm","outer_copper_oz"):
        if key in profile:
            result["derivation"][key] = "order_limits."+key
    if "supply_edge" in limits:
        for item in result["derivation"]["fixed"].values():
            if item["kind"] in ("supply","usb_sink"):
                item["method"] = "order_limits.supply_edge, centered with trial setback"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--try-route", action="store_true", help="dry-run with native locators, requires --schematic")
    parser.add_argument("--schematic", type=Path, help="native .esch2 with embedded footprints")
    parser.add_argument("--intent", type=Path, help="replay the model's board_intent evidence directory")
    for name in ("run", "parameters", "reopen", "library", "fab", "stack", "out"):
        parser.add_argument("--"+name, type=Path, required=name != "stack")
    args = vars(parser.parse_args())
    out = args.pop("out")
    try:
        report = generate(**args)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError) as exc:
        report = dict(schema="pcp.board_proposal.v1", status="HOLD", release=False,
                      pending={"inputs": str(exc)})
    store(out, report)
    print(json.dumps(dict(status=report["status"], pending=report["pending"], proposal="board" in report)))
    return 0 if "board" in report else 1


if __name__ == "__main__":
    raise SystemExit(main())
