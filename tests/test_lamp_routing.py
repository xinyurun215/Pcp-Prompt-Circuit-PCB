import unittest
from hashlib import sha256

from shapely import LineString, Polygon, box, union_all

from pcp_execution.lamp_routing import obstacles, parallel_exclusions, pathfind, route, segments
from pcp_execution.route_review import copper, parallel_mm, topology, verdict
from pcp_execution.routing_agent import RoutingTask, submit
from pcp_execution.board_profile import BoardProfile
from pcp_execution.routing_io import routing_call
from pcp_requirements.order import fingerprint


class LampRoutingTests(unittest.TestCase):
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
