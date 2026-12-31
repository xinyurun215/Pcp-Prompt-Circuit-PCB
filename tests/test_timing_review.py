"""Timing diagnostics must not replace the independent semantic review."""
import unittest
from unittest.mock import Mock, patch

from order_preview import assess_desktop, preview
from pcp_requirements.order import work_order
from pcp_requirements.timing import check_window


class TimingReview(unittest.TestCase):
    def assess(self, text, findings=()):
        order = work_order("relay", text)
        ref = dict(source="goal", start=0, end=len(text), quote=text)
        leaf = dict(statement=text, priority="hard", classification="explicit", sources=[ref],
                    acceptance=[dict(given="计时开始", when="未复位", then=text)])
        chat = Mock()
        chat.propose.return_value = dict(schema="pcp.proposal.v1", order_id="relay",
            source_sha256=order["source_sha256"], issues=[], nodes=[
                dict(kind="group", key="root", parent=None, label="继电器"),
                dict(kind="requirement", key="timeout", parent="root", **leaf)])
        chat.request_json.return_value = dict(checked=["timeout"], findings=list(findings),
                                              expected_leaves={"timeout": leaf})
        report, result = assess_desktop(order, chat, lambda _: None)
        return report, result, chat

    def test_unknown_budget_is_an_obligation_not_a_measured_guarantee(self):
        report, result, chat = self.assess("保持导通至 40 ms，并在 40～47 ms 内关闭。")
        self.assertTrue(report["handoff"]["ready"])
        check, = result["timing_checks"]
        self.assertEqual(check["status"], "pending_budget")
        self.assertEqual(check["target_ms"], "43.5")
        self.assertEqual(check["clock_lt_ms"], "3.5")
        self.assertEqual(check["clock_plus_delay_max_ms"], "3.5")
        self.assertNotIn("earliest_ms", check)
        self.assertEqual(chat.request_json.call_args.args[1]["timing_checks"], [check])
        chat.request_json.return_value = {}
        preview(report, chat, lambda _: None, reviewed=result)
        self.assertEqual(chat.request_json.call_args.args[1]["timing_checks"], [check])

    def test_strict_clock_limit_is_not_a_supplied_error(self):
        _, result, _ = self.assess("保持原输出至 18 ms，在 18～23 ms 内全关。")
        check, = result["timing_checks"]
        proof = check["budget_proof"]
        self.assertEqual(check["missing_bounds"], ["clock_ms", "delay_ms"])
        self.assertFalse({"clock_ms", "delay_ms", "earliest_ms", "latest_ms"} & check.keys())
        self.assertEqual(check["clock_lte_ms"], check["clock_lt_ms"])
        self.assertEqual((proof["clock_operator"], proof["clock_limit_ms"]), ("<", "2.5"))
        self.assertFalse(proof["clock_limit_included"])
        self.assertIn("C<2.5", proof["derivation"])
        self.assertIn("T-C>18", proof["derivation"])
        self.assertIn("T+C+D<=23", proof["derivation"])

    def test_substituting_excluded_limit_fails_even_without_delay(self):
        check = check_window(18, 18, 23, clock="2.5")
        self.assertEqual(check["status"], "infeasible")
        self.assertEqual(check["missing_bounds"], ["delay_ms"])
        self.assertIn("T>20.5", check["budget_proof"]["derivation"])
        self.assertIn("T<=20.5", check["budget_proof"]["derivation"])
        self.assertNotIn("target_ms", check)
        inside = check_window(18, 18, 23, clock="2.499", delay=0)
        self.assertEqual(inside["status"], "feasible")
        self.assertEqual(inside["missing_bounds"], [])
        self.assertEqual((inside["earliest_ms"], inside["latest_ms"]), ("18.001", "22.999"))

    def test_empty_window_blocks_even_with_an_approving_reviewer(self):
        for text in ("保持导通至 12 ms，在 9～12 ms 内全关。",
                     "保持导通至 9 ms，在 9～12 ms 内全关，时钟误差 ±1 ms，执行延迟 ≤1 ms。"):
            with self.subTest(text=text):
                report, result, chat = self.assess(text)
                self.assertFalse(report["handoff"]["ready"])
                self.assertEqual(result["timing_checks"][0]["status"], "infeasible")
                self.assertIn("无可行", result["findings"][0])
                chat.request_json.assert_not_called()

    def test_later_window_start_and_inclusive_deadline_allow_one_target(self):
        text = "保持导通至 7 ms，在 9～12 ms 内全关，时钟误差 ±1 ms，执行延迟 ≤1 ms。"
        report, result, _ = self.assess(text)
        self.assertTrue(report["handoff"]["ready"])
        check, = result["timing_checks"]
        self.assertEqual(check["status"], "feasible")
        self.assertEqual((check["target_ms"], check["earliest_ms"], check["latest_ms"]),
                         ("10", "9", "12"))
        proof = check["budget_proof"]
        self.assertEqual((proof["clock_operator"], proof["clock_limit_ms"]), ("<=", "1"))
        self.assertTrue(proof["clock_limit_included"])

    def test_strict_deadline_and_partial_evidence(self):
        report, result, _ = self.assess("保持导通至 7 ms，在 12 ms 前完成关闭，时钟误差 ±0.5 ms。")
        self.assertTrue(report["handoff"]["ready"])
        check, = result["timing_checks"]
        self.assertTrue(check["before"])
        self.assertEqual(check["status"], "pending_budget")
        self.assertNotIn("delay_ms", check)
        self.assertEqual(check["clock_plus_delay_lt_ms"], "2.5")
        self.assertEqual(check["missing_bounds"], ["delay_ms"])
        self.assertIn("T+C+D<12", check["budget_proof"]["derivation"])

    def test_known_bounds_combine_worst_cases_without_rounding(self):
        text = "保持导通至 7 ms，在 8.2 ms 前完成关闭，计时误差 ±0.4 ms，执行延迟 ≤0.2 ms。"
        report, result, _ = self.assess(text)
        self.assertTrue(report["handoff"]["ready"])
        check, = result["timing_checks"]
        self.assertEqual((check["target_ms"], check["earliest_ms"], check["latest_ms"]),
                         ("7.5", "7.1", "8.1"))

    def test_independent_ambiguity_survives_and_diagnosis_reaches_preview(self):
        finding = "复位期间是否允许外部强制导通仍待确认"
        report, result, chat = self.assess("保持原输出至 20 ms，在 20～25 ms 内全关。", [finding])
        self.assertFalse(report["handoff"]["ready"])
        view = preview(report, chat, lambda _: None, reviewed=result)
        self.assertEqual(view["pending_review"], [finding])
        self.assertEqual(view["timing_checks"][0]["status"], "pending_budget")

    def test_disputed_trial_bound_is_not_a_requirement_patch(self):
        finding = "[timeout] timing_checks 候选触发时刻扣除误差上限后等于保持端点"
        report, result, chat = self.assess("保持原输出至 20 ms，在 20～25 ms 内全关。", [finding])
        self.assertFalse(report["handoff"]["ready"])
        self.assertNotIn("requirement_repairs", result)
        self.assertEqual(chat.request_json.call_count, 2)
        payload = chat.request_json.call_args.args[1]
        self.assertEqual(payload["pending"], [finding])
        self.assertFalse(payload["timing_checks"][0]["budget_proof"]["clock_limit_included"])

    def test_design_receives_pending_budget_with_its_own_requirement_id(self):
        from pcp_execution.design import DesignTask
        report, _, _ = self.assess("保持原输出至 20 ms，在 20～25 ms 内全关。")
        rid = next(r["id"] for r in report["nodes"] if r["kind"] == "requirement")
        inputs = dict(order=report["work_order"], requirements=report)
        plan = dict(modules=[dict(id="control", kind="hardware", requirement_ids=[rid])], batches=[["control"]])
        with patch("pcp_execution.design.load_plan", return_value=(inputs, plan, dict(work_order_id="relay"))):
            task = DesignTask(".")
        context, _ = task.project([])
        check, = context["timing_checks"]
        self.assertEqual(check["key"], context["requirements"][0]["id"])
        self.assertEqual(check["status"], "pending_budget")
        self.assertEqual(task.contract["timing_checks"][0]["key"], rid)

    def test_continuous_off_state_is_not_a_completion_window(self):
        report, result, _ = self.assess("保持导通至 8 ms，在 8～10 ms 内始终关闭。")
        self.assertFalse(report["handoff"]["ready"])
        check, = result["timing_checks"]
        self.assertEqual(check["deadline_ms"], "8")
        self.assertEqual(check["status"], "infeasible")
