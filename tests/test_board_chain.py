import json
import unittest
from dataclasses import replace
from hashlib import sha256

from shapely import Point, Polygon, box

from pcp_execution.agent_runtime import encode
from pcp_execution.board_profile import BoardProfile
from pcp_execution.layout import Board, gap, inside
from pcp_execution.layout_agent import LayoutTask, available
from pcp_execution.optimization import Trials
from pcp_execution.optimization_agent import OptimizationTask, choices
from pcp_execution.placement_io import check_stack, label_positions, placement_call
from pcp_execution.placement_review import review
from pcp_execution.route_review import copper, measurements, native, topology
from pcp_execution.routing import polygon_land, terminals
from pcp_execution.routing_agent import RoutingTask
from pcp_execution.routing_io import routing_call
from pcp_requirements.order import fingerprint


def fixture(profile):
    refs = ("X7", "Z9")
    pins = {ref: {"1": "PULSE", "2": "RETURN"} for ref in refs}
    foot = dict(uuid="f", libraryUuid="lib")
    device = dict(uuid="d", libraryUuid="lib", footprint=foot)
    frozen = dict(pins=pins, devices=dict.fromkeys(refs, device), project="test")
    design = dict(parts=[dict(ref=ref, modules=["io"]) for ref in refs])
    shape = dict(uuid="f", fullBBox=dict(minX=-60, maxX=60, minY=-40, maxY=40),
                 pads=[dict(padNumber=n, layerIds=[1],
                            bbox=dict(minX=x-10, maxX=x+10, minY=-10, maxY=10))
                       for n,x in [("1",-40), ("2",40)]])
    lib = dict(items={"d":["d","lib","f","lib"]}, geometry={"f":shape})
    limits = {name:dict(min=dict(value=.15,rule=name))
              for name in ("track_width_min","track_gap_min","pad_track_gap_min")}
    return Board(frozen, design, lib, limits, profile)


def native_fixture(args):
    records = []
    def add(kind, uid, **value):
        records.append(json.dumps(dict(type=kind,id=uid))+"||"+json.dumps(value)+"|")
    add("DOCHEAD", "", docType="FOOTPRINT", uuid="foot")
    add("META", "META", source="f|lib")
    for n,x in [("1",-40),("2",40)]:
        add("PAD", n, num=n, layerId=1, centerX=x, centerY=0, padAngle=0,
            defaultPad=dict(width=20,height=20,padType="RECT"))
    add("DOCHEAD", "", docType="PCB", uuid="pcb")
    w,h = round(args["w"],4), round(args["h"],4)
    add("POLY", "outline", layerId=11, path=[0,0,"L",0,h,w,h,w,0,0,0])
    rows = []
    for part in args["rows"]:
        ref = part["ref"]
        add("COMPONENT", ref, x=round(part["x"],4), y=round(part["y"],4), angle=part["angle"],
            layerId=1, attrs={"Unique ID":part["unique"]})
        for key,value in [("Device","d"),("Footprint","foot"),("Designator",ref)]:
            add("ATTR", ref+key, parentId=ref, key=key, value=value)
        for n,net in part["pins"].items():
            add("PAD_NET", json.dumps(["PAD_NET",ref,n,n],separators=(",",":")), padNet=net)
        rows.append(dict(part,id=ref,layer=1,footprint=dict(uuid="foot")))
    return "\n".join(records), dict(rows=rows,lines=0,vias=0)


class BoardChainTests(unittest.TestCase):
    def setUp(self):
        self.profile = BoardProfile([28,18], "RETURN", fixed={"X7":[5,9,90]},
                                    zones={"io":[16,9]}, optimization=dict(target="PULSE",local=["PULSE"]))

    def test_new_board_from_search_to_reopened_pads_and_local_search(self):
        board = fixture(self.profile)
        task = LayoutTask(board, {}, {})
        plans = [dict(io=dict(x=x,y=9)) for x in (15,21)]
        result,_ = task.execute("search_layouts",dict(plans=plans,reason="compare"),[])
        history = [dict(tool="search_layouts",result=result)]
        self.assertNotIn("inspect_pcb", task.registry.allowed(task,history))
        rows = available(history)
        selected = min(rows,key=lambda k:rows[k]["cost"])
        decision,status = task.execute("submit_layout",dict(candidate=selected,engineering="HOLD",
                                      reason="minimum",next_action="review"),history)
        self.assertEqual(status,"candidate_submitted")
        self.assertEqual(decision["positions"]["X7"],(5,9,90))
        netlist = dict(projectId="test",components={
            ref:dict(props=dict(Device="d",Designator=ref,Footprint="foot"),
                     pinInfoMap={n:dict(net=net) for n,net in pins.items()})
            for ref,pins in board.frozen["pins"].items()})
        raw = encode(netlist)
        digest = sha256(raw).hexdigest()
        board.frozen["netlist_sha256"] = digest
        layout = dict(candidates=rows,selected=selected,width=28,height=18,
                      netlist_sha256=digest,board_sha256=task.binding["board"])
        approval = dict(layout_sha256=sha256(encode(layout)).hexdigest(),candidate=selected,
                        project="test",pcb="pcb",netlist_sha256=digest)
        def build(pcb="pcb",replay=layout):
            return placement_call(approval,encode(layout),raw,replay,pcb)[1]
        args = build()
        copy = dict(approval,parent_project="test",project="copy")
        self.assertEqual(placement_call(copy,encode(layout),raw,layout,"pcb")[1]["project"],"copy")
        for bad in (dict(copy,parent_project="other"),dict(copy,project="test")):
            with self.assertRaisesRegex(ValueError,"wrong project"):
                placement_call(bad,encode(layout),raw,layout,"pcb")
        with self.assertRaisesRegex(ValueError,"wrong project"):
            build("other")
        with self.assertRaisesRegex(ValueError,"changed layout"):
            build(replay=dict(layout,board_sha256=replace(self.profile,size_mm=[29,18]).digest))
        source,parts = native_fixture(args)
        def check(doc):
            return review(layout,selected,netlist,board.frozen,"pcb",source,doc,parts,
                          dict(violations=[],failedItems=0,totalCount=0,state="passed"))
        self.assertEqual(check(source)["pads"],4)
        with self.assertRaisesRegex(ValueError,"differs"):
            check(source.replace('"padNet": "PULSE"', '"padNet": "RETURN"'))
        pads,holes = terminals(source,"pcb",parts,board.frozen["pins"])
        binding = dict(pcb=sha256(source.encode()).hexdigest())
        routing = RoutingTask(pads,holes,binding,self.profile)
        order = ["PULSE","RETURN"]
        strategy = dict(order=order,nets={n:dict(role=n,width_mm=.2) for n in order},
                        via_cost_mm=4,reason="signal first")
        result,_ = routing.execute("route_board",strategy,[])
        self.assertEqual(result["route"]["failed"],[])
        plan = dict(result["route"],binding=routing.binding,strategy=strategy,plane="RETURN",
                    size_mm=[28,18],pour_inset_mm=self.profile.pour_inset_mm)
        target = dict(project="copy",parent_project="test",pcb="pcb",source_pcb=binding["pcb"],
                      route_sha256=fingerprint(plan))
        def route_args(candidate):
            return routing_call(target,source.encode(),candidate,candidate,"copy","pcb")[1]
        self.assertEqual(route_args(plan)["pour"],["RETURN",.45/.0254,27.55/.0254,17.55/.0254])
        with self.assertRaisesRegex(ValueError,"unapproved route"):
            route_args(dict(plan,plane="other"))
        trials = Trials(routing,board,decision["positions"],plan,Polygon(),routing.binding,{})
        optimizer = OptimizationTask(trials)
        result,_ = optimizer.execute("reroute",dict(roots=["X7.1","Z9.1"],joint=False,reason="both"),[])
        history = [dict(tool="reroute",result=result)]
        options = choices(optimizer,history)
        best = min((i for i,r in enumerate(options) if r["score"]),key=lambda i:options[i]["score"])
        _,status = optimizer.execute("select_copy",dict(selected=best,analysis="compare"),history)
        self.assertEqual(status,"candidate_submitted" if best else "no_progress")

    def test_invalid_board_settings_fail_before_search(self):
        for change in [dict(plane="GND"),dict(fixed={"J1":[1,2,0]}),dict(zones={"old":[5,5]}),
                       dict(zones={"io":[29,2]}),dict(weights={"old":1}),
                       dict(measure={"board_width":["X7","x"]}),dict(parallel_metric="track_gap_min"),
                       dict(paths={"board_height":["PULSE","X7.1","Z9.1"]}),
                       dict(optimization=dict(target="PULSE",local=["PULSE"],movable="X7")),
                       dict(net_widths_mm={"PULSE":[.1]})]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture(replace(self.profile,**change))

    def test_dense_labels_keep_clearance(self):
        boxes = {"A1":(8,8,10,10),"B2":(4,4,7.9,14),"C3":(10.1,4,14,14),
                 "D4":(8,4,10,7.9),"E5":(8,10.1,10,14)}
        used = list(boxes.values())
        for ref,(x,y) in label_positions(boxes,18,18).items():
            x,y = x*.0254,y*.0254
            rect = (x-.88,y-.66,x+.88,y+.66)
            self.assertTrue(inside(rect,18,18),ref)
            self.assertGreater(min(gap(rect,other) for other in used),.19)
            used.append(rect)
        with self.assertRaisesRegex(ValueError,"no free label"):
            label_positions({"X7":(0,0,4,4)},4,4)

    def test_nonstandard_via_drill_connects_both_layers(self):
        pads = {"X7.2":dict(net="RETURN",through=False,x=1,y=1)}
        hole = Point(2,1).buffer(.25)
        report,_ = topology([box(.5,.5,2.5,1.5)]*2,[hole],pads,[["RETURN",2,1,.5,.9]],"RETURN")
        self.assertEqual(report["errors"],[])

    def test_layer_count_changes_planes_without_changing_the_task(self):
        for count, planes in [(2,[2]),(4,[15,16]),(6,[15,16,17,18])]:
            profile = replace(self.profile,copper_layers=count,anchors=[["Z9.1","X7.1"]])
            result = fixture(profile).search(0)
            self.assertEqual(result["status"],"PLACEMENT_FEASIBLE")
            pads = {pin:dict(net=net,x=(a+c)/2,y=(b+d)/2,bounds=(a,b,c,d),through=False)
                    for pin,((a,b,c,d),net,_) in result["pads"].items()}
            task = RoutingTask(pads,[],{},profile)
            order = ["PULSE","RETURN"]
            trial,_ = task.execute("route_board",dict(order=order,via_cost_mm=4,reason="test",
                nets={n:dict(role=n,width_mm=.2) for n in order}),[])
            self.assertFalse(trial["route"]["failed"])
            self.assertEqual(trial["route"].get("plane_layers",[2]),planes)
            self.assertEqual(task.context([])["board"]["plane_layers"],planes)
        for count in (1,3,4.0,34):
            with self.assertRaisesRegex(ValueError,"stack"):
                replace(self.profile,copper_layers=count)

    def test_inner_plane_split_and_barrel_short(self):
        outer = box(0,0,1,1).union(box(3,0,4,1))
        ground = box(0,0,2,1)
        inner = ground.union(box(3,0,4,1))
        pads = {n:dict(net=n,x=x,y=.5,through=True) for n,x in [("RETURN",.5),("PULSE",3.5)]}
        holes = [Point(p["x"],p["y"]).buffer(.1) for p in pads.values()]
        def check(layer):
            return topology([outer,inner,layer,outer],holes,pads,[],"RETURN")[0]["errors"]
        self.assertFalse(check(inner))
        self.assertIn("SHORT",[e[0] for e in check(box(0,0,4,1))])
        self.assertIn("ORPHAN",[e[0] for e in check(inner.difference(box(1,0,1.2,1)))])
        with self.assertRaisesRegex(ValueError,"missing"):
            check(ground)

    def test_four_active_layers_do_not_prove_physical_stack(self):
        profile = replace(self.profile,copper_layers=4)
        spec = dict(copper_mm=[.035,.0152,.0152,.035],dielectric_mm=[.2104,1.065,.2104],
                    materials=[["PP",4.4],["FR4",4.5],["PP",4.4]])
        layers = [dict(layerId=i,kind="copper",thickness=t/.0254)
                  for i,t in zip([1,15,16,2],spec["copper_mm"])]
        for i,(thickness,(material,er)) in enumerate(zip(spec["dielectric_mm"],spec["materials"])):
            layers.insert(2*i+1,dict(layerId=361+i,kind="dielectric",thickness=thickness/.0254,
                                     material=material,permittivity=er))
        state = dict(count=4,stack=dict(unit="mil",layers=layers))
        check_stack(state,profile,spec)
        layers[1]["thickness"] = 59.449
        with self.assertRaisesRegex(ValueError,"dielectric"):
            check_stack(state,profile,spec)

    def test_usb_mapping_rejects_swapped_plug_contact(self):
        channels = [list("abcde"),list("fghij")]
        profile = BoardProfile([40,30],"GND",copper_layers=4,usb_channels=channels,widths_mm=[.3])
        pins = dict(zip("abcdefghij","MMMmmPPPpp"),ground="GND")
        profile.validate_nets(pins)
        with self.assertRaisesRegex(ValueError,"USB"):
            profile.validate_nets(dict(pins,b="P",g="M"))

    def test_return_projection_uses_the_adjacent_plane(self):
        from shapely import LineString
        track = LineString([(1,1),(3,1)])
        traces = [("A",1,track,.2),("B",2,track,.2)]
        planes = (box(0,0,4,2),box(0,0,2,2))
        metrics = measurements(traces,[],planes,replace(self.profile,copper_layers=4))["per_net"]
        self.assertEqual([metrics[n]["off_plane"] for n in ("A","B")],[0,1])

    def test_polygon_pad_uses_footprint_coordinates_and_component_rotation(self):
        path = [1,2,"L",4,2,4,3,1,3,1,2]
        transform = lambda x,y: (10-y,20+x)
        self.assertEqual(polygon_land(path,transform).bounds,(7,21,8,24))
        for invalid in (path[:-2],path[:2]+["ARC"]+path[3:]):
            with self.assertRaisesRegex(ValueError,"polygon"):
                polygon_land(invalid,transform)

    def test_polygon_macro_flash_and_invalid_contours(self):
        data = (b"%FSLAX45Y45*%\n%MOMM*%\n%AMPolygonMacro1*4,1,3,-1,0,1,0,0,2,-1,0,0*%\n"
                b"%ADD15PolygonMacro1*%\nG54D15*\nG01X400000Y200000D03*\nM02*")
        shape,flashes,_ = copper(data)
        self.assertEqual(shape.bounds,(3,2,5,4))
        self.assertEqual(flashes[0][1].area,2)
        for bad in (data.replace(b"4,1,3",b"4,1,4"),data.replace(b"2,-1,0,0",b"2,0,0,0"),
                    data.replace(b"4,1,3",b"4,0,3")):
            with self.assertRaises(ValueError):
                copper(bad)

    def test_native_pour_bounds_must_match_profile_even_when_file_and_reopen_agree(self):
        ref = ('{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"pcb"}|\n'
               '{"type":"RULE","id":"rule"}||{}|\n')
        def inspect(width):
            path = [[17.7165,17.7165,"L",17.7165,690.9449,width,690.9449,width,17.7165,17.7165,17.7165]]
            doc = ref+'{"type":"POUR","id":"p"}||'+json.dumps(dict(netName="RETURN",layerId=2,path=path))+'|'
            return native(doc,"pcb",doc,ref,dict(lines=[],vias=[]),profile=self.profile)
        self.assertEqual(inspect(1084.6457)["bottom"],"RETURN")
        with self.assertRaisesRegex(ValueError,"native copper"):
            inspect(1080)
