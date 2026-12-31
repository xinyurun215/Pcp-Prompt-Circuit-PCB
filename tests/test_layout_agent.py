import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from pcp_execution.layout_agent import LayoutTask
from pcp_execution.board_profile import BoardProfile
from test_agent import response, run, restore


class Board:
    width, height = 40, 30
    port = (20, 5, 0)
    fixed = {"J1":port}
    profile = BoardProfile([width,height],None,fixed=fixed)
    weights = profile.weights
    modules = {"J1": "supply", "C2": "logic"}
    frozen = {"pins": {"C2": {"1": "V"}}}
    bounds, shapes = {}, {}

    def search(self, variant, *, zones):
        return self.assess({"J1": self.port, "C2": (*zones["logic"], 0)})

    def positioned(self, positions):
        return positions

    def fits(self, ref, trial, placed):
        return trial[0] >= 1

    def assess(self, positions):
        return dict(status="PLACEMENT_FEASIBLE", cost=positions["C2"][0], positions=positions,
                    metrics={}, hotspots=[], breakout_blocked=[])


class LayoutAgentTests(unittest.TestCase):
    def setUp(self):
        findings = dict(prior_pcb_counts={"No Connection": 4}, spacing=[dict(pin="B1")],
                        shell_slots_mm={"1":dict(length=1.5, width=.5)}, recommended_slot_width_mm=.6,slot_tolerance_mm=.05)
        self.task = LayoutTask(Board(), findings, dict(source="fixture"))
        self.events = []
        self.plans = [dict(supply=dict(x=20, y=8), logic=dict(x=x,y=12)) for x in (2,6)]
        self.claims = dict(candidate="r1", unconnected=4, spacing_pins=["B1"], movable_fix=False,
                           slot_widths_mm={"1":.5}, slot_match=False, engineering="HOLD",
                           reason="lower cost", next_action="review")

    def call(self, name, **args):
        result, state = self.task.execute(name, args, self.events)
        self.events.append(dict(tool=name, args=args, result=result))
        self.assertFalse(result["release"])
        return result, state

    def search(self):
        self.call("search_layouts", plans=self.plans, reason="compare")

    def inspect(self):
        self.search()
        self.call("refine_layout", parent="0", refs=["C2"], step_mm=1, reason="shorten")
        self.call("inspect_pcb")

    def test_no_prior_answer_or_write_access(self):
        context, tools = self.task.project([])
        self.assertNotIn("candidates", context)
        self.assertNotIn("prior_pcb_counts", context)
        self.assertEqual([t["function"]["name"] for t in tools], ["search_layouts"])
        for name in ("submit_layout", "inspect_pcb", "write_pcb"):
            with self.assertRaisesRegex(ValueError, "tool_not_allowed"):
                self.call(name)
        with self.assertRaisesRegex(ValueError, "argument_mismatch"):
            self.call("search_layouts", plans=self.plans[:1]*2, reason="duplicate")

    def test_nested_reason_can_be_corrected_without_a_phantom_candidate(self):
        task = LayoutTask(Board(), {}, {})
        invalid = response("search_layouts", dict(plans=[dict(p, reason="zone") for p in self.plans],
                                                  reason="compare"))
        send = Mock(side_effect=[
            invalid,
            response("search_layouts", dict(plans=self.plans, reason="compare")),
            response("submit_layout", dict(candidate="0", engineering="HOLD", reason="best", next_action="review")),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/"run"
            result = run(task, send, out, budget=3, mode="fixture")
            self.assertEqual((result["status"], result["calls"]), ("candidate_submitted", 3))
            self.assertEqual(json.loads((out/"01/response.json").read_bytes()), invalid)
            events, status = restore(task, out)
            self.assertEqual((len(events), status), (2, "candidate_submitted"))
            self.assertEqual(events[0]["args"]["plans"], self.plans)
            (out/"02/evidence.json").unlink()
            with self.assertRaisesRegex(ValueError, "invalid_history"):
                restore(task, out)
        contexts = [json.loads(c.args[0]["messages"][1]["content"]) for c in send.call_args_list]
        self.assertEqual([c["remaining_calls"] for c in contexts], [3, 2, 1])
        self.assertIn("reason", contexts[1]["tool_feedback"])
        self.assertNotIn("history", contexts[1])
        self.assertNotIn("tool_feedback", contexts[2])

    def test_reason_does_not_hide_invalid_coordinates_or_writes(self):
        for extra in (dict(logic=dict(x=41, y=1)), dict(write_pcb=True)):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                plans = [dict(self.plans[0], reason="zone", **extra), self.plans[1]]
                send = Mock(side_effect=[response("search_layouts", dict(plans=plans, reason="why"))])
                result = run(self.task, send, Path(tmp)/"run", budget=4, mode="fixture")
                self.assertEqual((result["stop_reason"], result["calls"], result["evidence"]),
                                 ("argument_mismatch", 1, []))

    def test_timeout_counts_and_last_request_is_reserved_for_submission(self):
        task = LayoutTask(Board(), {}, {})
        send = Mock(side_effect=[
            TimeoutError(),
            response("search_layouts", dict(plans=self.plans, reason="compare")),
            response("refine_layout", dict(parent="0", refs=["C2"], step_mm=1, reason="move")),
            response("submit_layout", dict(candidate="r1", engineering="HOLD", reason="best", next_action="review")),
        ])
        with tempfile.TemporaryDirectory() as folder:
            first, retry = Path(folder)/"first", Path(folder)/"retry"
            failed = run(task, send, first, budget=4, mode="fixture")
            self.assertEqual((failed["calls"], failed["tool_calls"]), (1, 0))
            result = run(task, send, retry, budget=4, mode="fixture", resume=first)
            self.assertEqual((result["calls"], result["status"]), (3, "candidate_submitted"))
            self.assertEqual(restore(task, retry)[1], "candidate_submitted")
        requests = [c.args[0] for c in send.call_args_list]
        self.assertEqual([json.loads(r["messages"][1]["content"])["remaining_calls"]
                          for r in requests], [4, 3, 2, 1])
        self.assertEqual([t["function"]["name"] for t in requests[-1]["tools"]], ["submit_layout"])

    def test_repeated_resume_cannot_spend_submission_on_another_refinement(self):
        task = LayoutTask(Board(), {}, {})
        send = Mock(side_effect=[
            response("search_layouts", dict(plans=self.plans, reason="compare")),
            TimeoutError(), TimeoutError(),
            response("refine_layout", dict(parent="0", refs=["C2"], step_mm=1, reason="move")),
        ])
        with tempfile.TemporaryDirectory() as folder:
            prior = None
            for i in range(4):
                out = Path(folder)/str(i)
                result = run(task, send, out, budget=4, mode="fixture", resume=prior)
                prior = out
                if i == 2:
                    self.assertEqual((result["stop_reason"], result["tool_calls"]), ("tool_not_allowed", 0))
            self.assertEqual((result["status"], result["calls"]), ("budget_exhausted", 0))
            self.assertEqual(send.call_count, 4)

    def test_budget_keeps_required_inspection_before_submission(self):
        send = Mock(side_effect=[
            response("search_layouts", dict(plans=self.plans, reason="compare")),
            response("refine_layout", dict(parent="0", refs=["C2"], step_mm=1, reason="move")),
            response("inspect_pcb", {}),
            response("submit_layout", self.claims),
        ])
        with tempfile.TemporaryDirectory() as folder:
            result = run(self.task, send, Path(folder)/"run", budget=4, mode="fixture")
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual([[t["function"]["name"] for t in c.args[0]["tools"]]
                          for c in send.call_args_list[-2:]], [["inspect_pcb"], ["submit_layout"]])

    def test_all_failed_partitions_can_retry_without_history_or_inspection(self):
        task = LayoutTask(Board(), {}, {})
        failure = dict(status="HOLD",reason="no placement found for C2")
        memory = [dict(tool="search_layouts",args={},result=dict(candidates={"0":failure}))]
        context,tools = task.project(memory)
        self.assertEqual(context["failed"],{"0":failure["reason"]})
        self.assertEqual([t["function"]["name"] for t in tools],["search_layouts"])
        result,_ = task.execute("search_layouts",dict(plans=self.plans,reason="retry"),memory)
        memory.append(dict(tool="search_layouts",args={},result=result))
        self.assertNotIn("search_layouts",task.registry.allowed(task,memory))
        self.assertNotIn("inspect_pcb",task.registry.allowed(task,memory))

    def test_revisions_preserve_parent_and_do_not_move_port(self):
        self.search()
        with self.assertRaisesRegex(ValueError, "argument_mismatch"):
            self.call("refine_layout", parent="0", refs=["J1"], step_mm=1, reason="move")
        with self.assertRaisesRegex(ValueError, "candidate_mismatch"):
            self.call("refine_layout", parent="unknown", refs=["C2"], step_mm=1, reason="move")
        result, _ = self.call("refine_layout", parent="0", refs=["C2"], step_mm=1, reason="move")
        self.assertEqual(result["candidates"]["r1"]["parent"], "0")
        self.assertEqual(result["candidates"]["r1"]["cost"], 1)
        self.assertEqual(self.task.context(self.events)["candidates"]["0"]["cost"], 2)
        unchanged, _ = self.call("refine_layout", parent="r1", refs=["C2"], step_mm=1, reason="try")
        self.assertEqual(unchanged["unchanged"], "r1")

    def test_slot_width_at_drawing_tolerance_does_not_block_submission(self):
        self.task.findings["shell_slots_mm"]["1"]["width"] = .55
        self.inspect()
        _, state = self.call("submit_layout", **(self.claims | dict(slot_widths_mm={"1":.55}, slot_match=True)))
        self.assertEqual(state, "candidate_submitted")

    def test_reject_incorrect_claims_and_recheck_selected_coordinates(self):
        self.inspect()
        for field, value in [("candidate","0"),("unconnected",3),("spacing_pins",[]),
                             ("slot_widths_mm",{"1":1.5}),
                             ("movable_fix",True),("slot_match",True),("engineering","PASS")]:
            result, status = self.call("submit_layout", **(self.claims | {field:value}))
            self.assertIsNone(status)
            self.assertTrue(result["corrections"])
        result, status = self.call("submit_layout", **self.claims)
        self.assertEqual(status, "candidate_submitted")
        self.assertEqual(result["engineering"], "HOLD")
        self.events[1]["result"]["candidates"]["r1"]["cost"] = 0
        with self.assertRaisesRegex(ValueError, "candidate_mismatch"):
            self.call("submit_layout", **self.claims)
