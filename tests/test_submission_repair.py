"""A failed submission is a draft, never a source of tool evidence."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from order_design import prepare, save_approved
from pcp_execution.design import generate, read_history
from pcp_execution.revision import audit_submission, read_candidate
from test_agent import response
from test_design import BOARD, LOOKUP, MATCH, desktop


class SubmissionRepair(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.plan = save_approved(self.root, *prepare(self.root, *desktop(self.root)))
        self.enterContext(patch("pcp_execution.eda_library.lookup", return_value=MATCH))
        self.out = self.root / "trial"
        self.good = deepcopy(BOARD)
        self.good["blockers"][0]["kind"] = "manual"

    def run_drafts(self, *drafts, budget):
        self.answers = [LOOKUP] + [response("submit_design", d) for d in drafts]
        self.send = Mock(side_effect=self.answers)
        return generate(self.plan, self.out, send=self.send, budget=budget)

    def test_review_fields_retry_with_original_short_ids_and_exact_coverage(self):
        bad = deepcopy(self.good)
        bad["states"][0]["requirement_ids"] = ["Q1", "21"]
        bad["bench"][0]["requirement_ids"] = ["Q1", "Q2"]
        result = self.run_drafts(bad, self.good, budget=3)
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual((result["calls"], result["release"]), (3, False))
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["remaining_calls"], 1)
        self.assertEqual(ctx["rejected_design"], bad)
        self.assertEqual(set(ctx["submission_issues"]), {"states", "bench"})
        self.assertEqual(ctx["coverage_errors"]["states"]["unknown"], ["21"])
        self.assertEqual(ctx["coverage_errors"]["bench"]["missing"], ["Q3"])
        self.assertEqual(json.loads((self.out/"02/response.json").read_bytes()), self.answers[1])
        self.assertTrue(json.loads((self.out/"02/metrics.json").read_bytes())["retry"])
        self.assertEqual(len(read_candidate(self.plan, self.out)[2]), 1)

    def test_missing_kind_is_actionable_and_not_a_manual_confirmation(self):
        bad = deepcopy(self.good)
        bad["blockers"] = [dict(refs=["X1", "X2"], reason="手册引脚页待查，不能确认")]
        result = self.run_drafts(bad, self.good, budget=3)
        self.assertEqual(result["status"], "candidate_submitted")
        request = self.send.call_args.args[0]
        ctx = json.loads(request["messages"][1]["content"])
        self.assertEqual(ctx["submission_issues"], ["blockers.0.kind"])
        raw = json.loads((self.out/"02/metrics.json").read_bytes())
        self.assertEqual(raw["submission_issues"], ["parts.0.sources", "parts.1.sources"])
        tool = next(t["function"] for t in request["tools"] if t["function"]["name"] == "submit_design")
        self.assertIn("kind", tool["parameters"]["properties"]["blockers"]["items"]["required"])
        self.assertFalse(audit_submission(self.plan, self.out)["release"])

    def test_orphan_pin_cannot_pass_by_changing_its_label(self):
        bad = deepcopy(self.good)
        bad["parts"][0]["pins"][0]["net"] = "LED+"
        result = self.run_drafts(bad, self.good, budget=3)
        self.assertEqual(result["calls"], 3)
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertIn("circuit.X1.1.dangling", ctx["submission_issues"])
        self.assertEqual(json.loads(read_candidate(self.plan, self.out)[0]), self.good)

    def test_missing_required_field_retries_but_unchanged_rejection_stops(self):
        bad = deepcopy(self.good)
        del bad["parts"][0]["sources"]
        result = self.run_drafts(bad, bad, budget=8)
        self.assertEqual((result["status"], result["calls"]), ("blocked", 3))
        self.assertEqual(result["submission_issues"], ["parts.0.sources"])
        self.assertFalse((self.out/"design.json").exists())
        self.assertEqual(len(read_history(self.plan, self.out)[1]), 1)

    def test_unverified_source_never_becomes_evidence_at_budget_limit(self):
        bad = deepcopy(self.good)
        bad["parts"][0]["sources"] = [dict(url="https://example.org", section="1", claim="pin")]
        result = self.run_drafts(bad, budget=2)
        self.assertEqual((result["status"], result["calls"]), ("blocked", 2))
        self.assertFalse((self.out/"design.json").exists())
        self.assertEqual(len(read_history(self.plan, self.out)[1]), 1)

    def test_timeout_preserves_repair_request_and_budget(self):
        bad = deepcopy(self.good)
        bad["states"].pop()
        send = Mock(side_effect=[LOOKUP, response("submit_design", bad), TimeoutError()])
        result = generate(self.plan, self.out, send=send, budget=4)
        self.assertEqual(result["stop_reason"], "TimeoutError")
        send = Mock(return_value=response("submit_design", self.good))
        retry = generate(self.plan, self.root/"retry", send=send, resume=self.out, budget=4)
        self.assertEqual((retry["calls"], retry["prior_calls"]), (1, 3))
        ctx = json.loads(send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["remaining_calls"], 1)
        self.assertEqual(ctx["rejected_design"], bad)
        self.assertEqual(ctx["submission_issues"], ["states"])

    def test_no_retry_for_foreign_order_or_approval_attempt(self):
        for i, draft in enumerate([dict(self.good, work_order_id="other"), dict(self.good, release=True)]):
            self.out = self.root/f"unauthorized-{i}"
            result = self.run_drafts(draft, self.good, budget=4)
            self.assertEqual((result["status"], result["calls"]), ("blocked", 2))
            self.assertFalse((self.out/"design.json").exists())
