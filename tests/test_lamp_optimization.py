from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
import unittest

from shapely import LineString

from pcp_execution.lamp_optimization import SENSE, FEEDBACK, congestion, score
from pcp_execution.lamp_routing import route
from pcp_execution.lamp_layout import EXAMPLE
from pcp_execution.optimization_agent import OptimizationTask, expand, submit
from pcp_execution.optimization_io import optimization_call
from pcp_requirements.order import fingerprint


def baseline():
    return dict(total_mm=20,mm={SENSE:10},off_plane_mm={SENSE:1},track_gap_mm=.2,
                pad_gap_mm=.18,parallel_mm=0,congestion=dict(peak=.4),
                local_congestion=dict(peak=.3),segments=8)


class OptimizationTests(unittest.TestCase):
    def test_local_route_preserves_other_copper_and_does_not_mutate_parent(self):
        pads = {str(i):dict(net=n,x=x,y=y,through=False,bounds=(x-.2,y-.2,x+.2,y+.2))
                for i,(x,y,n) in enumerate([(2,4,SENSE),(6,4,SENSE),(4,4,"B"),(4,5,"B")])}
        fixed = dict(lines=[["B",1,4,4,4,5,.25],[SENSE,1,2,4,6,4,.25]],
                     vias=[],branches=[],failed=[])
        original = deepcopy(fixed)
        strategy = dict(order=[SENSE],nets={SENSE:dict(width_mm=.25)},via_cost_mm=8)
        result = route(pads,[],strategy,fixed=fixed,roots={SENSE:"1"})
        self.assertEqual(fixed,original)
        self.assertEqual(result["failed"],[])
        self.assertEqual(result["vias"],[])
        self.assertEqual(result["lines"][0],fixed["lines"][0])
        self.assertGreater(result["metrics"][SENSE]["mm"],4)
        with self.assertRaisesRegex(ValueError,"fixed copper"):
            route(pads,[],strategy,fixed=dict(fixed,lines=[]))

    def test_congestion_is_invariant_to_segment_split(self):
        def traces(nodes):
            return [(SENSE,1,LineString([(x,1),(y,1)]),.25) for x,y in zip(nodes,nodes[1:])]
        self.assertEqual(congestion(traces([0,2,3])),congestion(traces([0,1,3])))
        self.assertEqual(congestion(traces([0,2,3])),dict(peak=.125,cells_mm=[[0,0]]))

    def test_shorter_does_not_override_clearance_return_or_congestion(self):
        base = baseline()
        for change in (dict(track_gap_mm=.15), dict(pad_gap_mm=.15), dict(parallel_mm=.01),
                       dict(off_plane_mm={SENSE:1.2}), dict(local_congestion=dict(peak=.4)),
                       dict(congestion=dict(peak=.41)),dict(mm={SENSE:12})):
            self.assertIsNone(score(dict(base,total_mm=18,**change),base))

    def test_stagnation_expands_then_ties_keep_parent(self):
        task = OptimizationTask(SimpleNamespace(base=baseline(),binding={},target=SENSE,profile=EXAMPLE,movable="R10",task=SimpleNamespace(
            pads={k:dict(net=SENSE) for k in ("A","B")})))
        row = dict(score=score(baseline(),baseline()))
        event = dict(result=dict(rows=[row]),args=dict(zone="nearby"))
        history = [event,event]
        self.assertTrue(expand(task,history))
        self.assertEqual(list(task.registry.allowed(task,history)),["expand_search"])
        history.append(event)
        self.assertEqual(submit(task,dict(selected=0),history)[1],"no_progress")
        history[-1] = dict(result=dict(rows=[dict(score=None),dict(score=[19,9,.3,8])]))
        self.assertIsNone(submit(task,dict(selected=3),history)[1])
        self.assertEqual(submit(task,dict(selected=4),history)[1],"candidate_submitted")
        with self.assertRaisesRegex(ValueError,"tool_not_allowed"):
            task.execute("write",{},history)

    def test_replay_and_movement_approval_are_separate(self):
        source = b"p3"
        digest = sha256(source).hexdigest()
        trials = SimpleNamespace(binding=EXAMPLE.bind(dict(parent_pcb=digest)), profile=EXAMPLE)
        choice = dict(score=[1],route=dict(failed=[]),position=[1,2,90],order=[SENSE,FEEDBACK])
        approval = dict(project="copy",parent_project="parent",pcb="board",move_R10=False,
                        source_pcb=digest,choice=fingerprint(choice),board_sha256=EXAMPLE.digest)
        def call(a=approval, replay=choice):
            return optimization_call(a,source,trials,choice,replay,"copy","board")
        with self.assertRaisesRegex(ValueError,"movement not approved"):
            call()
        with self.assertRaisesRegex(ValueError,"unapproved board profile"):
            call(dict(approval,board_sha256="another board"))
        with self.assertRaisesRegex(ValueError,"unverified selection"):
            call(replay=dict(choice,position=[1,3,90]))
        with self.assertRaisesRegex(ValueError,"wrong copy"):
            call(dict(approval,parent_project="copy"))
