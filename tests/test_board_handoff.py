from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from order_design import prepare, save_approved
from pcp_execution.design import DesignTask, run_design
from pcp_execution.revision import audit_submission
from test_agent import response
from test_design import BOARD, MATCH, LOOKUP, desktop


class BoardHandoff(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.plan = save_approved(self.root, *prepare(self.root, *desktop(self.root)))
        self.record = dict(row=MATCH, description="fixture",
                           geometry=dict(box=[-2, -1, 2, 1], pads={"1": [-2, -1, -1, 1], "2": [1, -1, 2, 1]}))
        self.task = DesignTask(self.plan, board_stock={"C123": self.record}, budget=2)

    def test_geometry_checked_before_selection_and_again_at_submission(self):
        self.record["geometry"] = None
        result, _ = self.task.execute("lookup_eda_component", dict(keyword="C123"), [])
        self.assertEqual(result["reason"], "missing_geometry")
        old = dict(tool="lookup_eda_component", args=dict(keyword="C123"), result=MATCH)
        with self.assertRaisesRegex(ValueError, "incomplete_submission"):
            self.task.execute("submit_design", deepcopy(BOARD), [old])
        self.assertIn("circuit.X1.missing_geometry", self.task.submission_issues)

    def test_candidate_is_reopened_and_reviewed_without_release(self):
        folder = self.root / "trial"
        send = Mock(side_effect=[LOOKUP, response("submit_design", BOARD)])
        summary = run_design(self.task, folder, send=send)
        self.assertEqual(summary["status"], "candidate_submitted")
        request = send.call_args.args[0]
        ctx = json.loads(request["messages"][1]["content"])
        self.assertEqual(ctx["stock"]["C123"]["description"], "fixture")
        self.assertNotIn("pads", ctx["stock"]["C123"])
        self.assertEqual(ctx["sources"], self.task.contract["sources"])
        self.assertNotIn("crosscheck_component", [v["function"]["name"] for v in request["tools"]])
        report = audit_submission(self.plan, folder)
        self.assertEqual(report["status"], "HOLD")
        self.assertFalse(report["release"])
        self.assertEqual(report["stages"]["engineering"], "NOT_REVIEWED")
        (folder / "design.json").write_text("{}", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "candidate_mismatch"):
            audit_submission(self.plan, folder)
