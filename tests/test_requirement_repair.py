from copy import deepcopy
import unittest
from unittest.mock import Mock

from examples.fixture_io import hold_inputs, input_for
from examples.proposals import proposal
from order_preview import _reversed_supply, assess_desktop, preview
from pcp_requirements.chat_producer import align_quotes
from pcp_requirements.order import work_order
from pcp_requirements.quantities import boundary_error, dimension_unit, quantities


class Boundaries(unittest.TestCase):
    def test_consumer_and_supply_are_not_interchangeable(self):
        quotes = ["主机独立供电，不由此口取电"]
        node = dict(statement=quotes[0], acceptance=[dict(then="板卡不通过 J5 从主机取电")])
        self.assertIn("取电主体", _reversed_supply(quotes, node))
        node["acceptance"][0]["then"] = "主机不从 J5 取电"
        self.assertIsNone(_reversed_supply(quotes, node))

    def test_units_are_scoped(self):
        order = work_order("board", "32 × 24", [("notes", "尺寸单位为 mm")])
        unit = dimension_unit(order)
        self.assertEqual(quantities("32 × 24，板厚 1.6，安装孔直径 3.2，铜厚 35 µm，8 路", unit),
                         {"32mm", "24mm", "1.6mm", "3.2mm", "35µm"})
        self.assertEqual(quantities("32 × 24 mm，2.70～4.20 V，−10～55 °C"),
                         {"32mm", "24mm", "2.7V", "4.2V", "-10°C", "55°C"})
        self.assertFalse(quantities("32 × 24"))
        self.assertTrue(boundary_error(["32 × 24"], dict(statement="24 × 32 mm")))
        self.assertIsNone(boundary_error(["32 × 24"], dict(statement="32 × 24 mm")))
        self.assertFalse(quantities("主机具有 24 个输入，电流 32 mA", unit) & {"24mm", "32mm"})
        self.assertIsNone(dimension_unit(work_order("a", "尺寸单位为 cm，尺寸单位为 mm")))

    def test_endpoints_and_gaps(self):
        quote = ["端电压 2.70～4.20 V"]
        for text in ("[2.7,4.2] V", "2.70 V ≤ U ≤ 4.2 V"):
            self.assertIsNone(boundary_error(quote, dict(statement=text, acceptance=[])))
        for text in ("(2.7,4.2] V", "2.7 V ≤ U < 4.20 V", "4.20～2.70 V"):
            self.assertTrue(boundary_error(quote, dict(statement=text, acceptance=[])))
        quote = ["0～5 V 报 0，15～26.4 V 报 1，中间允许任一值"]
        for text in ("5～15 V", "5 V ≤ U < 15 V", "5 V < U ≤ 15 V"):
            self.assertTrue(boundary_error(quote, dict(statement=quote[0], acceptance=[dict(when=text)])))
        for text in ("(5,15) V", "5 V < U < 15 V"):
            self.assertIsNone(boundary_error(quote, dict(statement=quote[0], acceptance=[dict(when=text)])))


class Correction(unittest.TestCase):
    def setUp(self):
        source = hold_inputs()
        self.order = source["order"]
        self.doc = proposal("hold")
        self.good = deepcopy(self.doc["nodes"][2])
        self.chat = Mock()
        self.chat.propose.return_value = self.doc
        labels = source["current_review"]["expected_leaves"]
        self.review = dict(checked=list(labels), findings=[], expected_leaves=labels)

    def assess(self, *responses, remaining=None):
        self.chat.request_json.side_effect = responses
        return assess_desktop(self.order, self.chat, lambda _: None, remaining=remaining)

    def test_repair_resumes_full_review_and_does_not_change_other_rows(self):
        self.doc["nodes"][2]["statement"] += "延迟 20ms"
        initial = deepcopy(self.doc)
        report, result = self.assess(dict(rows=[self.good]), self.review)
        self.assertTrue(report["handoff"]["ready"])
        request, review = [call.args[1] for call in self.chat.request_json.call_args_list]
        self.assertEqual(request["rows"], [initial["nodes"][2]])
        self.assertIn("20ms", str(request["errors"]))
        self.assertEqual(len(review["requirements"]), 3)
        self.assertEqual(self.doc, initial)
        self.assertEqual(result["requirement_repairs"][0]["patch"]["rows"], [self.good])

    def test_can_correct_more_than_twice_with_shared_budget(self):
        self.doc["nodes"][2]["statement"] += "20ms"
        patches = [dict(rows=[dict(self.good, statement=f"延迟 {t}ms")]) for t in (12, 11)]
        report, result = self.assess(*patches, dict(rows=[self.good]), self.review,
                                     remaining=lambda: 6 - self.chat.request_json.call_count)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(len(result["requirement_repairs"]), 3)

    def test_reserve_module_review_and_final_submission(self):
        self.doc["nodes"][2]["statement"] += "20ms"
        report, result = self.assess(remaining=lambda: 3)
        self.assertEqual(result["repair_stop"], "budget_reserved")
        self.assertFalse(report["handoff"]["ready"])
        self.chat.request_json.assert_not_called()

    def test_reject_out_of_scope_edits_and_unchanged_patch(self):
        row = self.doc["nodes"][2]
        row["statement"] += "20ms"
        for rows in ([self.good, self.doc["nodes"][3]], [self.good, self.good],
                     [dict(self.good, priority="preference")], [row]):
            report, result = self.assess(dict(rows=rows), dict(rows=rows))
            self.assertFalse(report["handoff"]["ready"])
            self.assertEqual(len(result["requirement_repairs"]), 2)
            self.assertIn(result["requirement_repairs"][0]["error"], ("invalid_requirement_patch", "no_progress"))
            self.assertNotIn("annotation", result)

    def test_position_is_owned_by_validator_and_semantics_still_checked(self):
        disputed = dict(checked=self.review["checked"], findings=["[press_on] 引文位置错误，end=6"])
        answer = dict(source="goal", quote="按住按钮时灯亮", reason="引文与要求的行为相符")
        reviewed = deepcopy(self.review)
        for row in reviewed["expected_leaves"].values():
            for src in row["sources"]:
                del src["start"], src["end"]
        report, result = self.assess(disputed, dict(reviewed, resolutions=[answer]))
        self.assertTrue(report["handoff"]["ready"])
        self.assertNotIn("requirement_repairs", result)
        self.assertEqual(result["annotation"]["expected_leaves"], self.review["expected_leaves"])
        for call in self.chat.request_json.call_args_list:
            for row in call.args[1]["requirements"]:
                self.assertEqual(set(row["sources"][0]), {"source", "quote"})
        reviewed["expected_leaves"]["press_on"]["sources"][0]["quote"] = "松开按钮时灯灭"
        report, result = self.assess(reviewed)
        self.assertFalse(report["handoff"]["ready"])

    def test_mixed_findings_only_send_keyed_row_and_keep_unresolved_question(self):
        self.doc["nodes"][2]["statement"] = "按下时灯灭"
        problem = "需要确认外接接口的安全边界"
        mixed = dict(checked=self.review["checked"], findings=[problem, "[press_on] 结果颠倒"])
        report, result = self.assess(mixed, dict(rows=[self.good]), self.review)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["findings"], [problem])
        requests = [c.args[1] for c in self.chat.request_json.call_args_list]
        self.assertEqual(requests[1]["errors"], ["[press_on] 结果颠倒"])
        self.assertEqual(requests[2]["pending"], [problem])
        self.assertEqual(len(requests[2]["requirements"]), 3)

    def test_shared_conditions_need_evidence_to_clear(self):
        issue = dict(checked=self.review["checked"], findings=["另一种配置的规则是否适用？"])
        answer = dict(source="goal", quote="没有这段话", reason="本工单已指定按键行为")
        report, _ = self.assess(issue, dict(self.review, resolutions=[answer]))
        self.assertFalse(report["handoff"]["ready"])
        answer["quote"] = "按住按钮时灯亮"
        report, result = self.assess(issue, dict(self.review, resolutions=[answer]))
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(result["resolutions"], [answer])

    def test_one_no_op_can_recover_but_never_borrow_reserved_calls(self):
        row = self.doc["nodes"][2]
        row["statement"] += "20ms"
        report, result = self.assess(dict(rows=[row]), dict(rows=[self.good]), self.review)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(result["requirement_repairs"][1]["previous_error"], "no_progress")
        self.chat.reset_mock()
        report, _ = self.assess(dict(rows=[row]), remaining=lambda: 4-self.chat.request_json.call_count)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(self.chat.request_json.call_count, 1)

    def test_semantic_finding_requires_fresh_review(self):
        self.doc["nodes"][2]["acceptance"][0]["then"] = "按下时熄灭"
        bad = dict(checked=self.review["checked"], findings=["[press_on] 结果颠倒"])
        report, result = self.assess(bad, dict(rows=[self.good]), dict(checked=[], findings=[]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["error"], "incomplete_review")

    def test_new_requirement_error_on_same_key_can_be_repaired(self):
        self.doc["nodes"][2]["statement"] += "不超过 20ms"
        partial = dict(self.good, statement="按下时熄灭")
        bad = dict(checked=self.review["checked"], findings=["[press_on] 结果颠倒"])
        report, result = self.assess(dict(rows=[partial]), bad, dict(rows=[self.good]), self.review)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(len(result["requirement_repairs"]), 2)

    def test_unresolved_review_cannot_spend_final_two_calls(self):
        bad = dict(checked=self.review["checked"], findings=["需明确外部接口"])
        report, result = self.assess(bad, remaining=lambda: 2)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "budget_reserved")
        self.assertEqual(self.chat.request_json.call_count, 1)

    def test_structure_error_and_patch_are_revalidated(self):
        self.doc["nodes"][2]["sources"][0]["quote"] = "不存在"
        fixed = deepcopy(self.good)
        fixed["sources"][0].update(start=2, end=9)
        report, result = self.assess(dict(rows=[fixed]), self.review)
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(result["requirement_repairs"][0]["errors"][0]["code"], "source_span_mismatch")
        self.assertEqual(result["requirement_repairs"][0]["patch"]["rows"][0]["sources"][0]["start"], 2)

    def test_missing_review_evidence_does_not_release(self):
        report, result = self.assess(dict(checked=self.review["checked"], findings=[]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["error"], "incomplete_review")

    def test_repeated_quote_cannot_be_relocated(self):
        self.doc["nodes"][2]["sources"][0].update(quote="按钮", start=0, end=2)
        self.assertEqual(align_quotes(self.order, self.doc["nodes"]), 0)
        report, _ = self.assess(remaining=lambda: 3)
        self.assertEqual(report["validation"]["structure"]["findings"][0]["code"], "source_span_mismatch")
        self.chat.request_json.assert_not_called()

    def test_extra_case_needs_independent_reason_and_matching_review(self):
        self.doc["issues"] = [dict(kind="question", key="extra", classification="unknown",
                                   scope="function", affects=["press_on"], sources=self.good["sources"],
                                   question="若改接其他按键如何处理？")]
        report, reviewed = self.assess(dict(self.review, risks={"extra": "工单仅要求原按键行为"}))
        self.assertEqual(report["risks"][0]["key"], "extra")
        self.assertEqual(report["issues"], [])
        self.assertTrue(report["handoff"]["ready"])
        self.assertIn("annotation", reviewed)
        for review in (self.review, dict(self.review, risks={"extra": ""}),
                       dict(checked=self.review["checked"], findings=[], risks={"extra": "未覆盖"})):
            report, reviewed = self.assess(review)
            self.assertTrue(report["issues"])
            self.assertFalse(report["handoff"]["ready"])
            self.assertFalse(preview(report, self.chat, lambda _: None, reviewed=reviewed)["draft_batches"])

    def test_inference_and_conflict_still_block(self):
        for case in ("inference", "conflict"):
            self.doc = proposal(case)
            self.order = input_for(case)[0]
            self.chat.propose.return_value = self.doc
            report, _ = self.assess()
            self.assertTrue(report["issues"])
            self.assertFalse(report["handoff"]["ready"])
        self.chat.request_json.assert_not_called()
