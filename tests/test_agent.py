import copy
import json
import unittest
import tempfile
from pathlib import Path
from pcp_execution.agent import PinTask, CircuitTask
from examples.execution_fixture import approve
from pcp_execution.agent_runtime import MODEL, run, encode, restore
from pcp_planning.__main__ import read_json

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIRST = FIXTURES.parents[1] / "examples" / "agent_pins.json"
REV = FIXTURES / "agent_boundary.json"


def fixture_project(design=FIRST):
    # Simulated approval belongs only to this offline test, never to a live run.
    inputs = read_json(FIXTURES / "agent_plan.json")
    inputs["order"] = inputs["requirements"]["work_order"]
    report = approve(inputs)
    assert report["executable"]
    return inputs, report, read_json(design)


def response(name, args):
    call = dict(
        type="function", id="case", function=dict(name=name, arguments=json.dumps(args))
    )
    msg = dict(role="assistant", tool_calls=[call])
    return dict(model=MODEL, choices=[dict(message=msg, finish_reason="tool_calls")])


def steps(mpn="TL431AIDBZR", bad=("1", "2", "3")):
    return [
        response("search_components", dict(mpn=mpn)),
        response("read_datasheet", dict(mpn=mpn)),
        response("verify_pins", dict(mismatches=list(bad))),
    ]


class TestAgent(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.project = fixture_project()
        self.task = PinTask(self.project, "U2")

    def play(self, answers, task=None, dest="run", resume=None, budget=3):
        self.calls = []

        def send(req):
            self.calls.append(req)
            return answers.pop(0)

        return run(
            task or self.task,
            send,
            self.base / dest,
            mode="fixture",
            budget=budget,
            resume=resume,
        )

    def test_wrong_pins_and_minimal_context(self):
        r = self.play(steps())
        self.assertEqual(r["status"], "pin_mismatch")
        self.assertFalse(r["release"])
        for req in self.calls:
            self.assertEqual(len(req["tools"]), 1)
            self.assertEqual(len(req["messages"]), 2)
            self.assertNotIn("TLV333", encode(req).decode())
            self.assertNotIn("reasoning_content", encode(req).decode())
        self.assertNotIn("CATHODE", encode(self.calls[0]).decode())
        self.assertIn("CATHODE", encode(self.calls[-1]).decode())

    def test_correct_component_never_releases_board(self):
        task = PinTask(self.project, "U1")
        r = self.play(steps("TLV333IDBVR", ()), task)
        self.assertEqual(r["status"], "pin_match")
        self.assertFalse(r["release"])

    def test_fail_closed(self):
        for i, kind in enumerate(
            (
                "parallel",
                "foreign",
                "approval",
                "wrong_model",
                "forged",
                "truncated",
                "wrong_mpn",
                "duplicate_key",
            )
        ):
            reply = steps()[0]
            c = reply["choices"][0]
            calls = c["message"]["tool_calls"]
            f = calls[0]["function"]
            if kind == "parallel":
                calls.append(calls[0])
            if kind == "foreign":
                f["name"] = "shell"
            if kind == "approval":
                f["name"] = "approve"
            if kind == "wrong_model":
                reply["model"] = "wrong"
            if kind == "forged":
                f["arguments"] = '{"mpn":"TL431AIDBZR","result":"pass"}'
            if kind == "truncated":
                c["finish_reason"] = "length"
            if kind == "wrong_mpn":
                f["arguments"] = '{"mpn":"2N7002"}'
            if kind == "duplicate_key":
                f["arguments"] = '{"mpn":"x","mpn":"TL431AIDBZR"}'
            r = self.play([reply], dest=str(i))
            self.assertEqual((r["status"], r["evidence"]), ("blocked", []), kind)

    def test_false_claim(self):
        r = self.play(steps(bad=()))
        self.assertEqual(r["status"], "blocked")
        self.assertEqual(len(r["evidence"]), 2)

    def test_unlisted(self):
        r = self.play(steps("GL5528"), PinTask(self.project, "LDR1"))
        self.assertEqual(r["status"], "blocked")
        self.assertEqual(len(self.calls), 1)

    def test_direct(self):
        r = self.play(steps()[1:], PinTask(self.project, "U2", direct=True))
        self.assertEqual((r["calls"], r["status"]), (2, "pin_mismatch"))

    def test_resume(self):
        r = self.play(steps(), budget=2)
        self.assertEqual(r["status"], "budget_exhausted")
        r = self.play(steps()[2:], dest="new", resume=self.base / "run")
        self.assertEqual(
            (r["reused"], len(self.calls), r["status"]), (2, 1, "pin_mismatch")
        )
        r = self.play([], dest="done", resume=self.base / "new")
        self.assertEqual((r["reused"], len(self.calls)), (3, 0))

    def test_scope_and_corruption(self):
        self.play(steps())
        folder = self.base / "run"
        for key in ("order", "design", "plan", "catalog", "ref"):
            task = copy.deepcopy(self.task)
            task.binding[key] = "changed"
            with self.assertRaises(ValueError):
                restore(task, folder)
        f = folder / "02/evidence.json"
        e = read_json(f)
        e["result"]["pins"]["1"] = "REF"
        f.write_bytes(encode(e))
        with self.assertRaises(ValueError):
            restore(self.task, folder)

    def test_repeat(self):
        task = copy.copy(self.task)
        task.project = lambda m: self.task.project([])
        self.assertEqual(self.play([steps()[0]] * 2, task)["status"], "blocked")
        self.assertEqual(
            read_json(self.base / "run/02/metrics.json")["error"], "no_progress"
        )

    def test_module_names_do_not_select_an_evaluator(self):
        task = CircuitTask(fixture_project(REV))
        facts, _ = task.calculate()
        self.assertEqual(facts["status"], "HOLD")
        self.assertNotIn("metrics", facts)
        self.assertIsNone(facts["clarification"])

    def test_electrical(self):
        from pcp_execution.lamp_review import evaluate
        task = CircuitTask(fixture_project(REV), evaluator=evaluate)
        r = self.play(
            [
                response("calculate_circuit", dict(target="current_design")),
                response("record_review", dict(status="REJECT")),
            ],
            task,
        )
        self.assertEqual(r["status"], "REJECT")
        self.assertFalse(r["release"])
        facts = restore(task, self.base / "run")[0][0]["result"]
        self.assertEqual(facts["metrics"]["failed_lx"], [24.9, 24.99])
        self.assertEqual(facts["clarification"]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
