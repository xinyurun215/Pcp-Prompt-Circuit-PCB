"""Review-protocol and scoped-repair tests using the existing desktop bridge."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from examples.fixture_io import hold_inputs
from examples.proposals import proposal
from order_preview import assess_desktop, preview


class ReviewFlow(unittest.TestCase):
    def setUp(self):
        self.order = hold_inputs()["order"]
        self.doc = proposal("hold")
        self.keys = ["press_on", "release_off", "front_visible"]
        self.chat = Mock()
        self.chat.propose.return_value = self.doc

    def run_flow(self, *answers, budget=10):
        replies = iter(answers)

        def reply(prompt, payload):
            answer = next(replies)
            return answer(payload) if callable(answer) else answer

        self.chat.request_json.side_effect = reply
        return assess_desktop(self.order, self.chat, lambda _: None,
                              remaining=lambda: budget - self.chat.request_json.call_count)

    @staticmethod
    def confirm(payload, *errors):
        return dict(checked=[r["key"] for r in payload["requirements"]],
                    findings=list(errors), verified=payload["review_id"])

    def test_missing_confirmation_can_only_be_supplied_by_reviewer(self):
        initial = dict(checked=self.keys, findings=[], edits=[], resolutions=[])
        report, result = self.run_flow(initial, lambda p: {"verified": p["review_id"]})
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(self.chat.request_json.call_count, 2)
        self.assertIn("verified", self.chat.request_json.call_args.args[0])
        self.assertEqual(result["annotation"]["expected_leaves"],
                         hold_inputs()["current_review"]["expected_leaves"])

    def test_missing_confirmation_cannot_borrow_planning_calls(self):
        report, result = self.run_flow(dict(checked=self.keys, findings=[]), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(self.chat.request_json.call_count, 1)
        self.assertNotIn("annotation", result)

    def test_repair_rechecks_related_rows_and_keeps_other_confirmations(self):
        good = deepcopy(self.doc["nodes"][2])
        self.doc["nodes"][2]["statement"] = "按住时灯灭"
        report, result = self.run_flow(lambda p: self.confirm(p, "[press_on] 结果相反"),
                                       dict(rows=[good]), self.confirm)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual({r["key"] for r in self.chat.request_json.call_args.args[1]["requirements"]},
                         {"press_on", "release_off"})
        self.assertCountEqual(result["checked"], self.keys)
        self.assertEqual(result["annotation"]["expected_leaves"],
                         hold_inputs()["current_review"]["expected_leaves"])

    def test_stale_confirmation_is_not_reusable(self):
        report, result = self.run_flow(dict(checked=self.keys, findings=[], verified="old"))
        self.assertFalse(report["handoff"]["ready"])
        self.assertNotIn("annotation", result)

    def test_multiple_keys_in_one_objection_force_full_recheck(self):
        fixed = dict(self.doc["nodes"][2], statement="按下时灯亮")
        report, result = self.run_flow(
            lambda p: self.confirm(p, "[press_on] 正文需改。[front_visible] 正面可见性未核实。"),
            dict(rows=[fixed]), self.confirm)
        self.assertTrue(report["handoff"]["ready"])
        self.assertCountEqual([r["key"] for r in self.chat.request_json.call_args.args[1]["requirements"]],
                              self.keys)

    def test_duplicate_answer_does_not_clear_safety_question(self):
        problems = ["按键动作是否包含单击？", "外接供电接口的安全电压尚未确定"]
        answer = dict(source="goal", quote="按住按钮时灯亮", reason="原文仅说按键行为")
        report, result = self.run_flow(lambda p: self.confirm(p, *problems),
                                       lambda p: dict(self.confirm(p), resolutions=[answer, answer]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["pending_review"], problems)
        self.assertNotIn("annotation", result)

    def test_cross_group_merge_preserves_other_issues(self):
        edit = dict(action="merge", keys=["press_on", "front_visible"], source="goal",
                    quote="按住按钮时灯亮", reason="合并")
        finding = "[press_on] 接口行为需要用户确认"
        report, result = self.run_flow(dict(checked=self.keys, findings=[finding], edits=[edit]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["findings"], [finding])
        self.assertEqual(result["repair_stop"], "clarification_required")
        self.assertTrue(result["rejected_edits"])
        self.assertNotIn("annotation", result)

    def test_repeat_with_different_wording_and_new_issue_stops(self):
        row = dict(self.doc["nodes"][2], statement="按下时灯亮")
        report, result = self.run_flow(
            dict(checked=self.keys, findings=["[press_on] 验收结果错误"]),
            dict(rows=[row]), dict(checked=self.keys, findings=[
                "[press_on] 验收结果仍有误", "[release_off] 遗漏释放条件"]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "repeated_findings")
        self.assertEqual(len(result["findings"]), 2)

    def test_criticism_of_a_previous_question_is_repairable(self):
        wrong = dict(self.doc["nodes"][2], statement="按键行为必须由用户消解")
        report, result = self.run_flow(
            lambda p: self.confirm(p, "[press_on] acceptance 与原文冲突"),
            dict(rows=[wrong]),
            lambda p: self.confirm(p, "[press_on] acceptance 第2条称必须由用户确认，这过度阻塞"),
            dict(rows=[dict(self.doc["nodes"][2], statement="按住按钮时持续亮灯")]), self.confirm)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(len(result["requirement_repairs"]), 2)

    def test_clarification_has_no_automatic_rewrite(self):
        problem = "[press_on] 用户需要决定外部接口电平"
        report, result = self.run_flow(dict(checked=self.keys, findings=[], clarifications=[problem]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "clarification_required")
        view = preview(report, self.chat, lambda _: None, reviewed=result)
        self.assertIn(problem, view["findings"])
        self.assertEqual(self.chat.request_json.call_count, 1)
