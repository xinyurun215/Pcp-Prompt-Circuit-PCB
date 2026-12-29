"""Offline SI and PI screening of verified controller boards."""

import argparse
from hashlib import sha256
import json
from math import cosh, dist, exp, isfinite, log, log1p, pi, sqrt, tanh
from pathlib import Path
from zipfile import ZipFile

from shapely import LineString, Point, box, get_parts, union_all

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from . import controller
from .agent_runtime import store
from .pin_review import require
from .route_review import copper, drills, parallel_mm, review_copy
from .routing_agent import load_task
from .routing_io import routing_call


def stackup(text, count=2):
    layers = {}
    pcb = False
    for line in text.splitlines():
        if not line.startswith(('{"type":"DOCHEAD"', '{"type":"LAYER_PHYS"')):
            continue
        header, raw = line.removesuffix("|").split("||",1)
        head, data = json.loads(header), json.loads(raw)
        if head["type"] == "DOCHEAD":
            pcb = data["docType"] == "PCB"
        elif pcb:
            key = json.loads(head["id"])[1]
            require(key not in layers, "duplicate physical layer")
            layers[key] = data
    if count == 4:
        order = [1,361,15,362,16,363,2]
        require(set(order) <= layers.keys() <= set(order) | {3,4,5,6,7,8} and
                sorted(order,key=lambda k:layers[k]["zIndex"]) == order, "invalid four-layer stack")
        mm = {k:layers[k]["thickness"]*.0254 for k in order}
        require(all(isfinite(v) and v>0 for v in mm.values()) and
                all(1 < layers[k]["permittivity"] < 128 for k in (361,362,363)), "invalid stack dimensions")
        return dict(top_mm=mm[1],bottom_mm=mm[2],height_mm=sum(mm.values()),
                    core_mm=mm[361],er=layers[361]["permittivity"],
                    bottom_reference=dict(top_mm=mm[2],core_mm=mm[363],er=layers[363]["permittivity"]),
                    physical=[dict(id=k,**layers[k]) for k in order])
    require(count==2 and {1,2,361} <= layers.keys() <= {1,2,3,4,5,6,7,8,361}, "expected a two-layer stack")
    top, bottom, core = (layers[k]["thickness"]*.0254 for k in (1,2,361))
    er = layers[361]["permittivity"]
    require(all(isfinite(x) and x>0 for x in (top,bottom,core)) and er and 1 < er < 128,
            "incomplete stack dimensions or permittivity")
    return dict(top_mm=top,bottom_mm=bottom,core_mm=core,er=er,material=layers[361]["material"])


def microstrip(width, stack):
    """Hammerstad–Jensen, finite thickness. Isolated trace over an intact plane."""
    h, er = stack["core_mm"], stack["er"]
    u, t = width/h, stack["top_mm"]/h
    require(.01 <= u <= 100, "outside microstrip model")
    delta = t/pi * log1p(4*exp(1)*tanh(sqrt(6.517*u))**2/t)
    u += delta*(1+1/cosh(sqrt(er-1)))/2
    a = 1 + log((u**4+(u/52)**2)/(u**4+.432))/49 + log1p((u/18.1)**3)/18.7
    b = .564*((er-.9)/(er+3))**.053
    effective = (er+1)/2 + (er-1)/2*(1+10/u)**(-a*b)
    f = 6+(2*pi-6)*exp(-(30.666/u)**.7528)
    return 376.73/(2*pi*sqrt(effective))*log(f/u+sqrt(1+(2/u)**2))


def geometry(route, pads, ground, measured, stack):
    inner = "bottom_reference" in stack
    refs = [(x,y) for net,x,y,_,_ in route["vias"] if net==ground]
    refs.extend((p["x"],p["y"]) for p in pads.values() if p["through"] and p["net"]==ground)
    tracks = [(n,l,LineString([(x,y),(u,v)]),w) for n,l,x,y,u,v,w in sorted(route["lines"])]
    rows = {}
    for net,m in sorted(measured.items()):
        own = [(l,s,w) for n,l,s,w in tracks if n==net]
        bottom = sum(s.length for l,s,w in own if l==2)
        require(abs(sum(s.length for l,s,w in own)-m["length"]) < .001 and
                (0 if inner else bottom)-.001 <= m["off_plane"] <= m["length"]+.001,
                "trace and CAM lengths differ")
        gaps = max(0,m["off_plane"]-(0 if inner else bottom))
        transitions, crossings = [], []
        if net != ground:
            for n,x,y,_,_ in sorted(route["vias"]):
                if n == net:
                    nearest = min((dist((x,y),p) for p in refs),default=None)
                    transitions.append(dict(x=x,y=y,nearest_ground_mm=nearest))
            for l,s,_ in own:
                if l != 1 or inner:
                    continue
                for n,k,other,_ in tracks:
                    if k == 2 and n not in (net,ground) and s.intersects(other):
                        crossings.append(dict(net=n,bounds_mm=list(s.intersection(other).bounds)))
        widths = sorted({w for l,s,w in own if l==1 and net!=ground})
        rows[net] = dict(length_mm=m["length"],bottom_mm=bottom,uncovered_top_mm=gaps,
                         gaps_mm=m["interruptions"],transitions=transitions,crossings=crossings,
                         reference_ohm=[dict(width_mm=w,ohm=microstrip(w,stack)) for w in widths])
        if inner:
            rows[net]["uncovered_mm"] = rows[net].pop("uncovered_top_mm")
            rows[net]["bottom_reference_ohm"] = [
                dict(width_mm=w,ohm=microstrip(w,stack["bottom_reference"]))
                for w in sorted({w for l,s,w in own if l==2 and net!=ground})]
    return rows


def copper_loss(route, net, stack, amps, copper_C, plating_mm):
    """Stress estimate: sum branch resistances at full load, excluding plane spreading."""
    require(isfinite(plating_mm) and plating_mm>0 and amps>=0, "invalid copper assumptions")
    # mΩ mm, annealed copper. Use the same temperature for traces and via barrels.
    rho = .017241*(1+.00393*(copper_C-20))
    require(isfinite(rho) and rho>0, "invalid copper temperature")
    thickness = {1:stack["top_mm"],2:stack["bottom_mm"]}
    height = stack.get("height_mm",sum(thickness.values())+stack["core_mm"])
    lines = [(dist((x,y),(u,v)),w*thickness[l]) for n,l,x,y,u,v,w in route["lines"] if n==net]
    require(lines and all(a>0 for _,a in lines), "missing supply conductor")
    trace = rho*sum(length/area for length,area in lines)
    via = rho*sum(height/(pi*d*plating_mm) for n,x,y,d,_ in route["vias"] if n==net)
    # IPC-2221 external trace estimate for a 10 K rise, area in square mils.
    area = min(a for _,a in lines)
    capacity = .048*10**.44*(area/.0254**2)**.725
    return dict(net=net,current_A=amps,trace_mohm=trace,via_mohm=via,drop_mV=(trace+via)*amps,
                loss_mW=(trace+via)*amps**2,min_section_mm2=area,external_A_at_10K=capacity)


def power_screen(reg, cpu, c, loss):
    violations, warnings = [], []
    v, load = reg["output_V"], c["load_A"]
    power = (c["max_V"]-v)*load+c["max_V"]*reg["iq_A"]
    junction = c["ambient_C"]+c["theta_C_W"]*power
    margin = c["min_V"]-v-reg["dropout_V"]
    headroom = 1000*margin-loss["vin"]["drop_mV"]-loss["gnd"]["drop_mV"]
    supply = v-(loss["supply"]["drop_mV"]+loss["gnd"]["drop_mV"])/1000
    for bad,code in [(load>reg["max_A"],"ldo_current"),(c["max_V"]>reg["max_input_V"],"ldo_input"),
                     (junction>reg["max_C"],"ldo_temperature"),(margin < -1e-12,"ldo_dropout"),
                     (not cpu["min_V"]<=v<=cpu["max_V"],"mcu_supply")]:
        if bad:
            violations.append(code)
    if headroom < 0:
        warnings.append("input_drop_budget")
    if supply < cpu["min_V"]:
        warnings.append("output_drop_budget")
    for role,row in loss.items():
        amps = load if role=="supply" else load+reg["iq_A"]
        if amps > row["external_A_at_10K"]:
            warnings.append("trace_temperature:"+role)
    return dict(violations=violations,warnings=warnings,conductors=loss,dissipation_W=power,
                junction_C=junction,thermal_margin_C=reg["max_C"]-junction,
                theta_limit_C_W=(reg["max_C"]-c["ambient_C"])/power if power>0 else None,
                dropout_margin_V=margin,headroom_mV=headroom,screened_supply_V=supply)


def crystal_screen(signal, crystal, conditions):
    target, tol = crystal["load_pF"], conditions["load_error_pF"]
    stray = conditions["stray_pF"]
    low = target-tol-(signal["load_low_pF"]-stray)
    high = target+tol-(signal["load_high_pF"]-stray)
    return dict(frequency_Hz=crystal["frequency_Hz"],target_pF=target,nominal_pF=signal["load_pF"],
                stray_min_pF=max(0,low),stray_max_pF=high,
                violations=[] if low-1e-10 <= stray <= high+1e-10 else ["crystal_load"])


def controller_nets(models, pads):
    # The qualified MCU and regulator determine net roles, not reference or net names.
    roles = {}
    for ref,model in models.items():
        if model["kind"] not in ("mcu","ldo","usb_sink","supply"):
            continue
        for number,role in model["pins"].items():
            if role == "nc":
                continue
            net = pads[ref+"."+number]["net"]
            if model["kind"] == "usb_sink" and role in ("dm","dp"):
                role += "_conn"
            require(roles.setdefault(role,net)==net, "split controller role "+role)
    require(len(set(roles.values()))==len(roles), "shorted controller roles")
    return roles


def differential_sections(route, pads, roles, stack):
    """Straight MCU-side parallel sections, excluding pad landings and bends."""
    def pieces(net):
        lands = union_all([box(*p["bounds"]) for p in pads.values() if p["net"]==net])
        for n,layer,x,y,u,v,width in route["lines"]:
            if n != net:
                continue
            require(layer==1, "USB changes layer")
            for line in get_parts(LineString([(x,y),(u,v)]).difference(lands)):
                if line.length > .0001:
                    yield line,width

    sections = []
    for a,w in pieces(roles["dm"]):
        for b,v in pieces(roles["dp"]):
            length = parallel_mm(a,b)
            if not length:
                continue
            gap = a.distance(b)-(w+v)/2
            require(abs(w-v)<.0001 and gap>0, "invalid differential geometry")
            z = microstrip(w,stack)
            sections.append(dict(length_mm=length,width_mm=w,gap_mm=gap,single_ohm=z,
                                 estimated_ohm=2*z*(1-.48*exp(-.96*gap/stack["core_mm"]))))
    require(sections, "no parallel USB section")
    return sections


def output_copper(archive, models, pads):
    """Connected top area per output pin. Shared areas must not be added together."""
    with ZipFile(archive) as z:
        top = copper(z.read("Gerber_TopLayer.GTL"))[0]
        holes = [hole for name,plated in (("Drill_PTH_Through.DRL",True),("Drill_NPTH_Through.DRL",False))
                 if name in z.namelist() for hole in drills(z.read(name),plated)]
    islands = get_parts(top.difference(union_all(holes)))
    areas = {}
    for ref,model in models.items():
        if model["kind"] != "ldo":
            continue
        for num,role in model["pins"].items():
            key = ref+"."+num
            p = pads[key]
            if role=="supply" and not p["through"]:
                island, = [s for s in islands if s.contains(Point(p["x"],p["y"]))]
                areas[key] = island.area
    return areas


def assess(route, pads, copper, stack, spec, checked, plating_um):
    require(fingerprint(spec)==checked["inputs_sha256"] and not checked["errors"] and not checked["pending"],
            "unqualified controller inputs")
    roles = controller_nets(spec["models"],pads)
    require(roles["gnd"]==route["plane"] and copper["ground_plane_parts"]==1 and not copper["errors"]
            and not route["failed"], "unverified reference plane")
    usb = bool(checked.get("usb_fs"))
    require(usb == ("bottom_reference" in stack) == (route.get("plane_layers")==[15,16]),
            "controller and stack mismatch")
    rows = geometry(route,pads,roles["gnd"],copper["measurements"]["per_net"],stack)
    require({p["net"] for p in pads.values() if not p["net"].startswith("NC_")} == rows.keys(),
            "incomplete net measurements")
    for role,net in roles.items():
        rows[net]["role"] = role
    def attributes(kind):
        ref, = [r for r,m in spec["models"].items() if m["kind"]==kind]
        return checked["sources"][ref]["attributes"]

    c = checked["conditions"]
    signals = {k:v for k,v in rows.items() if v["role"] not in ("vin","supply","gnd")}
    if usb:
        require(len(copper["inner_ground_mm2"])==2 and min(copper["inner_ground_mm2"])>0 and
                {p["signal"] for p in copper["usb_paths_mm"]}=={roles["dp"],roles["dm"]},
                "missing reference or USB evidence")
        data = [rows[roles[r]] for r in ("dp","dm","dp_conn","dm_conn")]
        issues = []
        if any(v["bottom_mm"] or v["transitions"] for v in data):
            issues.append("usb_layer_change")
        if any(v["uncovered_mm"] for v in data):
            issues.append("usb_reference_gap")
        si = dict(violations=issues,usb_paths_mm=copper["usb_paths_mm"],
                  differential=differential_sections(route,pads,roles,stack),
                  warnings=dict(reference_gaps=[n for n,v in signals.items() if v["uncovered_mm"]]),
                  pending=["fabricated_stack_and_impedance","connector_esd_and_breakout",
                           "driver_edges_and_crosstalk","return_current_distribution","usb_clock_and_link"])
    else:
        xtal = crystal_screen(checked["signal"],attributes("crystal"),c)
        si = dict(crystal=xtal,violations=xtal["violations"],
                  warnings=dict(crystal_reference=[roles[r] for r in ("xin","xout")
                                if rows[roles[r]]["gaps_mm"] or rows[roles[r]]["bottom_mm"]],
                                uncovered_top=[k for k,v in signals.items() if v["gaps_mm"]],
                                bottom_without_designated_plane=[k for k,v in signals.items() if v["bottom_mm"]]),
                  pending=["fabricated_stack_and_impedance","driver_edges_and_crosstalk",
                           "crystal_parasitics_startup_and_frequency","return_current_distribution"])
    reg = attributes("ldo")
    loss = {}
    for role in ("vin","supply","gnd"):
        amps = c["load_A"] + (0 if role=="supply" else reg["iq_A"])
        loss[role] = copper_loss(route,roles[role],stack,amps,c["ambient_C"]+10,plating_um/1000)
    power = power_screen(reg,attributes("mcu"),c,loss)
    if usb:
        power["usb_supply_margin_mV"] = 1000*(power["screened_supply_V"]-attributes("mcu")["usb_min_V"])
        if power["usb_supply_margin_mV"] < 0:
            power["warnings"].append("usb_supply_budget")
    power.update(pending=["finished_copper_and_hole_plating","plane_spreading_and_contact_resistance",
                          "low_input_regulation_and_transient_load","board_thermal_resistance_and_inrush"])
    for section in (si,power):
        section["status"] = "REJECT" if section["violations"] else "HOLD"
    return dict(schema="pcp.integrity.v1",release=False,stack_design=stack,per_net=rows,si=si,pi=power,
                assumptions=dict(conditions=c,plating_um=plating_um,copper_C=c["ambient_C"]+10,
                                 drop_model="sum_all_traces_and_vias_at_full_current_per_rail",
                                 impedance_model="outer_microstrip_and_edge_coupled_pair" if usb else
                                                 "isolated_top_microstrip_over_solid_ground"),
                sources={k:checked["sources"][k] for k,m in spec["models"].items()
                         if m["kind"] in ("mcu","ldo","crystal","usb_esd")})


def run(qualified, schematic, rules, sources, placement, routing, parameters, plating_um):
    review = read_json(qualified/"review.json")
    task = load_task(qualified,qualified/"review.json",schematic,rules,sources,placement)
    require(read_json(rules)["profile"]["layers"]==2, "expected two-layer rules")
    spec = read_json(parameters)
    require(fingerprint(spec)==review["controller"]["inputs_sha256"] and
            spec["plan_sha256"]==review["plan_sha256"], "changed controller profile")
    checked = controller.evaluate(read_json(qualified/"design.json"),spec,parameters.parent/"controller-evidence")
    require(checked==review["controller"], "controller evidence mismatch")
    folder = routing/"reopen"
    project = routing/read_json(folder/"project.json")["name"]
    pcb = (project/"pcb/PCB1.epcb2").read_bytes()
    record = read_json(routing/"verified.json")
    route = read_json(routing/"route.json")
    binding = dict(pcb_sha256=sha256(pcb).hexdigest(),cam_sha256=sha256((folder/"cam.zip").read_bytes()).hexdigest(),
                   layout_sha256=task.binding["layout"],route=fingerprint(route))
    require(all(record[k]==v for k,v in binding.items()) and record["status"]=="ROUTING_PASS",
            "unverified board revision")
    args = read_json(routing/"write/args.json")
    source = placement/read_json(placement/"reopen/project.json")["name"]/"pcb/PCB1.epcb2"
    trial,_ = task.execute("route_board",route["strategy"],[])
    if "repair" in route:
        trial,_ = task.execute("rip_up",route["repair"],[dict(result=trial)])
    regenerated = dict(trial["route"],binding=task.binding,strategy=trial["strategy"],plane=task.profile.plane,
                       size_mm=task.profile.size_mm,pour_inset_mm=task.profile.pour_inset_mm)
    _,expected = routing_call(read_json(routing/"write/approval.json"),source.read_bytes(),route,regenerated,
                              args["project"],args["pcb"])
    # Earlier two-layer writes implicitly poured the bottom layer.
    if "plane_layers" not in args and expected["plane_layers"] == [2]:
        args = dict(args,plane_layers=[2])
    require(args==expected, "changed routing arguments")
    stack = stackup(pcb.decode())
    require(stack==stackup((folder/"doc.txt").read_text(encoding="utf8")), "changed stackup")
    replay = review_copy(task,placement,qualified,rules,sources,project,folder,args,route)
    require(replay["status"]=="ROUTING_PASS" and replay["copper"]==record["copper"], "copper replay mismatch")
    result = assess(route,task.pads,replay["copper"],stack,spec,checked,plating_um)
    result["pi"]["ldo_output_island_mm2"] = output_copper(folder/"cam.zip",spec["models"],task.pads)
    result["binding"] = dict(binding,controller=checked["inputs_sha256"],design=review["design_sha256"],
                             netlist=task.binding["netlist"],constraints=task.binding["constraints"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("qualified","schematic","rules","sources","placement","routing","parameters","out"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--plating-um",type=float,required=True,help="Assumed plated hole wall thickness")
    args = vars(parser.parse_args())
    output = args.pop("out")
    result = run(**args)
    store(output,result)
    print("SI",result["si"]["status"],"PI",result["pi"]["status"],"release",result["release"])
