import unittest
from hashlib import sha256

from shapely import LineString, Point, Polygon, box, union_all

from pcp_execution.lamp_routing import obstacles, parallel_exclusions, pathfind, route, segments
from pcp_execution.route_review import copper, parallel_mm, topology, verdict
from pcp_execution.routing_agent import RoutingTask, submit
from pcp_execution.board_profile import BoardProfile
from pcp_execution.routing_io import routing_call
from pcp_requirements.order import fingerprint


class LampRoutingTests(unittest.TestCase):
    def test_local_repair_preserves_clock_and_unrelated_copper(self):
        from copy import deepcopy
        from pcp_execution.routing import _route
        pads = {}
        points = {"first":[(1,5.55),(9,5.55)],"block":[(1,4.45),(9,4.45)],
                  "data":[(5,5),(5,8)],"spare":[(1,2),(9,2)]}
        for n, ends in points.items():
            for i,(x,y) in enumerate(ends):
                pads[n+str(i)] = dict(net=n,x=x,y=y,through=False,bounds=(x-.15,y-.15,x+.15,y+.15))
        task = RoutingTask(pads,[],{},BoardProfile([10,10],None))
        order = list(points)
        nets = {n:dict(width_mm=.2,role="signal") for n in order}
        nets["first"]["role"] = "clock"
        strategy = dict(order=order,nets=nets,via_cost_mm=4,reason="test")
        old = _route(pads,[],strategy,task.profile)
        self.assertEqual(old["failed"],["data1"])
        baseline = deepcopy(old)
        args = dict(order=order[::-1],reorder=["first","spare","block"],via_cost_mm=4,reason="test")
        history = [dict(result=dict(strategy=strategy,route=old,score=[1]))]
        result,_ = task.execute("rip_up",args,history)
        self.assertEqual(result["route"]["failed"],[])
        self.assertEqual(old,baseline)
        self.assertEqual(result["parent_route_sha256"],fingerprint(old))
        self.assertEqual(result["attempts"][-1]["repaired"],["data"])
        self.assertEqual(result["attempts"][-1]["new_open"],[])
        self.assertEqual(result["attempts"][-1]["remaining"],[])
        self.assertEqual(set(result["attempts"][-1]["order"]),{"data","block"})
        self.assertEqual(result["route"]["repair"],args)
        self.assertEqual(task.execute("submit_route",dict(selected=1,analysis="ok"),
                                      history+[dict(result=result)])[1],"candidate_submitted")
        unchanged,_ = task.execute("rip_up",args,[dict(result=result)])
        self.assertEqual(unchanged["route"],result["route"])
        self.assertEqual(unchanged["attempts"],[])
        for n in ("first","spare"):
            self.assertEqual([l for l in old["lines"] if l[0]==n],
                             [l for l in result["route"]["lines"] if l[0]==n])
        nets["block"]["role"] = "锁存"
        blocked,_ = task.execute("rip_up",args,history)
        self.assertEqual(blocked["route"],old)
        self.assertEqual(blocked["attempts"][-1]["remaining"],["data"])
        self.assertEqual(task.context(history+[dict(result=blocked)])["trials"][1]["attempts"],
                         blocked["attempts"])

    def test_local_repair_rejects_a_better_count_with_a_new_open_net(self):
        from unittest.mock import patch
        pads = {n+str(i):dict(net=n,x=2+i,y=4,through=False,bounds=(1.9+i,3.9,2.1+i,4.1))
                for n in ["A","B"] for i in range(3)}
        task = RoutingTask(pads,[],{},BoardProfile([10,10],None))
        order = ["A","B"]
        strategy = dict(order=order,nets={n:dict(role="data",width_mm=.2) for n in order},
                        reason="test",via_cost_mm=4)
        old = dict(lines=[],vias=[],failed=["A1","A2"],metrics={})
        history = [dict(result=dict(strategy=strategy,route=old))]
        args = dict(order=order,reorder=order,via_cost_mm=4,reason="test")
        with patch("pcp_execution.routing_agent.blockers",return_value=({"B"},True)), \
             patch("pcp_execution.routing_agent._route",return_value=dict(old,failed=["B1"])):
            result,_ = task.execute("rip_up",args,history)
        self.assertEqual(result["route"],old)
        self.assertEqual(result["attempts"][0]["new_open"],["B"])
        self.assertFalse(result["attempts"][0]["accepted"])
        self.assertEqual(result["changes"],dict(repaired=[],new_open=[],remaining=["A"]))
        self.assertEqual(submit(task,dict(selected=0),[dict(result=result)]*2)[1],"HOLD")

    def test_early_escape_preserves_a_pad_between_two_crossing_tracks(self):
        from pcp_execution.routing import route as route_board
        pads = {}
        for net, points in {"upper":[(1,5.55),(9,5.55)], "lower":[(1,4.45),(9,4.45)],
                            "signal":[(5,5),(5,8)]}.items():
            for i,(x,y) in enumerate(points):
                pads[net+str(i)] = dict(net=net, x=x, y=y, through=False,
                                        bounds=(x-.15,y-.15,x+.15,y+.15))
        strategy = dict(order=["upper","lower","signal"], via_cost_mm=4,
                        nets={p["net"]:dict(width_mm=.2) for p in pads.values()})
        out = route_board(pads, [], strategy, BoardProfile([10,10],None))
        self.assertFalse(out["failed"])
        loss = out["escape_losses"]["signal0"]
        self.assertEqual(loss["closed_by"], "lower")
        self.assertTrue(loss["lines"])
        via = out["escapes"]["signal0"]["via"]
        self.assertIn(["signal",*via,.3,.6], out["vias"])
        self.assertTrue(any(n == "signal" and layer == 2 and via in (line[:2],line[2:4])
                            for n,layer,*line in out["lines"]))
        for net,layer,x,y,u,v,width in out["lines"]:
            if net != "signal":
                self.assertGreaterEqual(LineString([(x,y),(u,v)]).distance(Point(via)),
                                        width/2 + .3 + .1524)

    def test_exit_requires_access_to_every_peer_or_a_clear_layer_change(self):
        import numpy as np
        from pcp_execution.routing import trapped
        blocked = np.ones((2,7,7),dtype=bool)
        blocked[0,1:4,2] = False
        drill = np.ones((7,7),dtype=bool)
        start = (0,1,2)
        peers = [(0,3,2)]
        self.assertFalse(trapped(start,peers,blocked,drill,{}))
        peers.append((0,5,2))
        drill[2,2] = False
        self.assertTrue(trapped(start,peers,blocked,drill,{}))
        blocked[1,2,2] = False
        self.assertFalse(trapped(start,peers,blocked,drill,{}))

    def test_bottom_escape_reservation_only_restricts_foreign_copper(self):
        from pcp_execution.routing import obstacles as masks
        profile = BoardProfile([10,10], None)
        def check(net, count, widen=()):
            return masks({}, [], [], [["A",5,5,.3,.6]], net, .2, profile,
                         escape_count=count, widen=widen)
        normal, _ = check("B",0)
        protected, drill = check("B",1)
        wider, _ = check("B",1,{"A"})
        own, _ = check("A",1,{"A"})
        self.assertFalse(normal[1,116,100])
        self.assertFalse(protected[0,116,100])
        self.assertTrue(protected[1,116,100] and drill[116,100])
        self.assertFalse(protected[1,124,100])
        self.assertTrue(wider[1,124,100])
        self.assertFalse(own[1,116,100])

    def test_slot_clearance_is_distinct_from_pad_clearance(self):
        blocked, drill = obstacles({}, [(10,10,.325)], [], [], "+5V", .30)
        self.assertTrue(blocked[:,215,200].all())
        self.assertFalse(blocked[:,217,200].any())
        self.assertTrue(drill[218,200])

    def test_escape_changes_layers_only_outside_obstacles(self):
        blocked, drill = obstacles({}, [], [], [], "A", .20)
        blocked[0,60,:] = True
        drill[58:63,:] = True
        path = pathfind((0,50,80), {(0,70,80)}, blocked, drill, 100, False, {})
        transitions = [(a,b) for a,b in segments(path) if a[0] != b[0]]
        self.assertEqual(len(transitions), 2)
        self.assertTrue(all(a[1:] == b[1:] and not drill[a[1:]] for a,b in transitions))
        drill[:] = True
        blocked[0,:45,:] = blocked[0,:,90:] = blocked[0,:,:70] = True
        self.assertEqual(pathfind((0,50,80), {(0,70,80)}, blocked, drill, 100, False, {}), [])

    def test_unguarded_diagonal_both_directions(self):
        line = ["COMP_OUT",1,4,5,6,7,.25]
        avoid = parallel_exclusions([line],"V_REF")
        self.assertIn(180,avoid[1,1])
        self.assertIn(-181,avoid[-1,-1])
        self.assertNotIn(260,avoid[1,1])
        self.assertFalse(parallel_exclusions([line],"GND"))
        a = LineString([(4,5),(6,7)])
        self.assertAlmostEqual(parallel_mm(a,LineString([(5,8),(4,7)])),2**.5)
        self.assertEqual(parallel_mm(a,LineString([(5,8),(4,9)])),0)

    def test_full_net_set_and_isolated_pad(self):
        pads = {str(i):dict(x=x, y=4, through=False, bounds=(x-.3,3.7,x+.3,4.3),net=net)
                for i,(x,net) in enumerate([(2,"A"),(4,"NC"),(6,"A")])}
        plan = dict(order=["A"],nets={"A":dict(width_mm=.2)},via_cost_mm=4)
        out = route(pads,[],plan)
        self.assertFalse(out["failed"])
        self.assertGreater(len(out["lines"]),1)
        for net,layer,x,y,u,v,width in out["lines"]:
            self.assertEqual((net,layer),("A",1))
            self.assertGreater(LineString([(x,y),(u,v)]).distance(box(*pads["1"]["bounds"])),width/2+.15)
        with self.assertRaisesRegex(ValueError,"net order"):
            route(pads,[],dict(plan,order=[]))

    def test_model_cannot_write_or_submit_open_board(self):
        task = RoutingTask({"a":dict(net="A"),"b":dict(net="A")},[],{},BoardProfile([16,12],None))
        self.assertEqual(list(task.registry.allowed(task,[])),["route_board"])
        with self.assertRaisesRegex(ValueError,"tool_not_allowed"):
            task.execute("write",{},[])
        bad = dict(score=[1],route=dict(failed=["A"]))
        _,state = submit(task,dict(selected=0),[dict(result=bad)]*2)
        self.assertEqual(state,"HOLD")

    def test_only_replayed_copy(self):
        source = b"original"
        digest = sha256(source).hexdigest()
        approval = dict(project="copy",parent_project="parent",pcb="pcb",source_pcb=digest)
        plan = dict(binding=dict(pcb=digest),failed=[],lines=[["A",1,0,0,2.54,0,.254]],vias=[])
        approval["route_sha256"] = fingerprint(plan)
        def build(board=source, replay=plan, target=approval):
            return routing_call(target,board,plan,replay,"copy","pcb")
        code,args = build()
        self.assertEqual(args["lines"],[["A",1,0,0,100,0,10]])
        self.assertNotIn("autorout",code.lower())
        with self.assertRaisesRegex(ValueError,"stale PCB"):
            build(board=b"changed")
        with self.assertRaisesRegex(ValueError,"wrong copy"):
            build(target=dict(approval,parent_project="copy"))
        with self.assertRaisesRegex(ValueError,"unverified route"):
            build(replay=dict(plan,lines=[]))

    def test_copper_open_and_short_even_with_clean_native_report(self):
        pieces = [box(x,0,x+.5,.5) for x in (1,2,3)]
        pads = {str(i):dict(x=x+.25,y=.25,through=False,net=net)
                for i,(x,net) in enumerate([(1,"A"),(2,"A"),(3,"NC")])}
        def inspect(extra):
            result,_ = topology([union_all(pieces+extra),Polygon()],[],pads,[])
            return result
        bridge = box(1.25,.15,2.25,.35)
        self.assertEqual(inspect([bridge])["errors"],[])
        cut = inspect([])
        self.assertEqual(cut["errors"],[["OPEN","A",[["0"],["1"]]]])
        self.assertEqual(inspect([bridge,box(2.25,.15,3.25,.35)])["errors"],[["SHORT",["A","NC"]]])
        result = verdict(dict(cut,ground_plane_parts=1,track_locator_gap_mm=.4),
                         dict(state="passed",totalCount=0,failedItems=0,violations=[]),
                         dict(total=0,hasMore=False,items=[]),dict(status="FEASIBLE"))
        self.assertEqual(result["status"],"REJECT")
        self.assertFalse(result["release"])

    def test_unknown_cam_operation_stops_review(self):
        with self.assertRaisesRegex(ValueError,"unsupported CAM"):
            copper(b"%FSLAX45Y45*%\n%MOMM*%\n%LPC*%\nM02*\n")
