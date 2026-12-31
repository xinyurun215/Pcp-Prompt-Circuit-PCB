"""Tolerate missing confirmation without promoting reviewer comments to evidence."""
import unittest
from unittest.mock import Mock

from examples.fixture_io import hold_inputs
from examples.proposals import proposal
from order_preview import assess_desktop, preview
from pcp_requirements.order import work_order


class ReviewTolerance(unittest.TestCase):
    def setUp(self):
        self.order = hold_inputs()["order"]
        self.doc = proposal("hold")
        self.chat = Mock()
        self.chat.propose.return_value = self.doc

    def assess(self, *answers, budget=8):
        replies = iter(answers)

        def respond(prompt, payload):
            answer = next(replies)
            return answer(payload) if callable(answer) else answer

        self.chat.request_json.side_effect = respond
        return assess_desktop(self.order, self.chat, lambda _: None,
                              remaining=lambda: budget - self.chat.request_json.call_count)

    @staticmethod
    def review(p, *findings, **extra):
        return dict(checked=[r["key"] for r in p["requirements"]], findings=list(findings), **extra)

    def test_pending_identifier_cannot_be_resolved_in_the_same_reply(self):
        refs = self.doc["nodes"][2]["sources"]
        self.doc["issues"] = [dict(key="pin", kind="question", classification="unknown",
                                   scope="function", affects=["press_on"], sources=refs,
                                   question="单脚悬空时应输出什么？")]
        answer = dict(key="pin", source=refs[0]["source"], quote=refs[0]["quote"], reason="已处理")
        report, result = self.assess(lambda p: self.review(
            p, verified=p["review_id"], pending_questions=["pin"], resolutions=[answer]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual([q["key"] for q in report["issues"]], ["pin"])
        self.assertNotIn("risks", result)
        self.assertEqual(result["repair_stop"], "clarification_required")
        self.assertIn("单脚悬空", str(result["findings"]))

    def test_blank_confirmation_retains_only_the_real_repair_and_forces_full_review(self):
        note = "[front_visible] 属于未选配置的条件条款，无需补入。"
        defect = "[press_on] 验收把允许的按键缩窄为单一型号。"
        for blank in (None, ""):
            with self.subTest(blank=blank):
                fixed = dict(self.doc["nodes"][2], statement="按住时持续亮灯")
                report, result = self.assess(
                    lambda p: self.review(p, note, defect, verified=blank),
                    dict(rows=[fixed]), lambda p: self.review(p, verified=p["review_id"]))
                self.assertTrue(report["handoff"]["ready"])
                entry, = result["requirement_repairs"]
                self.assertEqual(entry["errors"], [defect])
                self.assertNotIn("verified", entry)
                self.assertEqual(len(self.chat.request_json.call_args.args[1]["requirements"]), 3)
                self.assertEqual(result["review_notes"][0]["finding"], note)

    def test_structured_notes_need_independent_confirmation_and_cannot_hide_findings(self):
        note = dict(key="press_on", kind="unselected_configuration")
        report, result = self.assess(lambda p: self.review(p, review_notes=[note]), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["review_notes"], [note])
        self.assertNotIn("verified", result)
        report, result = self.assess(lambda p: self.review(
            p, review_notes=[note], verified=p["review_id"]))
        self.assertTrue(report["handoff"]["ready"])
        problem = "[press_on] 未选配置无需补入，但实际安全保护有矛盾，需用户确认。"
        report, result = self.assess(lambda p: self.review(
            p, problem, review_notes=[note], verified=p["review_id"]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["clarifications"], [problem])

    def test_structured_notes_reject_unbound_unknown_and_mixed_content(self):
        note = dict(key="press_on", kind="unselected_configuration")
        for invalid in (dict(note, key="other"), dict(note, kind="design_verification"),
                        dict(note, kind="pass"), dict(note, reason="安全冲突，必须补正"), "已经通过"):
            with self.subTest(invalid=invalid):
                report, result = self.assess(lambda p: self.review(
                    p, review_notes=[invalid], verified=p["review_id"]))
                self.assertFalse(report["handoff"]["ready"])
                self.assertEqual(result["error"], "incomplete_review")

    def test_invalid_or_stale_metadata_is_not_blank(self):
        for meta in ({"verified": "old"}, {"verified": False}, {"verified": " "},
                     {"pending_questions": "safe"}, {"pending_questions": ["unknown"]},
                     {"pending_questions": [{}]}, {"approved": True}):
            with self.subTest(meta=meta):
                report, result = self.assess(lambda p: self.review(
                    p, **{"verified": p["review_id"], **meta}))
                self.assertFalse(report["handoff"]["ready"])
                self.assertEqual(result["error"], "incomplete_review")

    def test_note_alone_cannot_confirm_or_clear_a_safety_dispute(self):
        note = "[press_on] 未选配置无需补入。"
        report, result = self.assess(lambda p: self.review(p, note, verified=None), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertNotIn("annotation", result)
        self.assertNotIn("requirement_repairs", result)
        problem = "接口安全边界待核"
        report, result = self.assess(lambda p: self.review(p, problem),
                                     lambda p: self.review(p, note, verified=p["review_id"]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["pending_review"], [problem])

    def test_mixed_safety_objection_is_not_a_note(self):
        conflict = "[press_on] 接口安全冲突需用户确认，未选配置无需补入。"
        report, result = self.assess(lambda p: self.review(p, conflict, verified=p["review_id"]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["clarifications"], [conflict])
        conflict = "[press_on] 过流保护未定义，未选配置无需补入。"
        report, result = self.assess(lambda p: self.review(p, conflict, verified=p["review_id"]), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["findings"], [conflict])

    def test_no_host_budget_no_design_deferral(self):
        finding = "[press_on] timing_checks 仍为 pending_budget，交设计核实。"
        report, result = self.assess(lambda p: self.review(p, finding, verified=p["review_id"]), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["findings"], [finding])

    def test_blank_supplement_cannot_confirm(self):
        report, result = self.assess(lambda p: self.review(p, verified=None), {"verified": ""})
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["error"], "incomplete_review")
        self.assertNotIn("verified", result)

    def test_budget_note_requires_matching_host_check_and_preserves_narrowing(self):
        source = "保持导通至 9 ms，在 9～12 ms 内关闭。"
        self.order = work_order("switch", source)
        row = dict(key="timeout", kind="requirement", parent="root", priority="hard",
                   classification="explicit", statement=source,
                   sources=[dict(source="goal", quote=source, start=0, end=len(source))],
                   acceptance=[dict(given="通电", when="计时", then=source)])
        self.doc.update(order_id="switch", source_sha256=self.order["source_sha256"],
                        nodes=[dict(key="root", kind="group", parent=None, label="开关"), row])
        note = "[timeout] timing_checks 仍为 pending_budget，缺少时钟误差界，交设计核实。"
        error = "[timeout] 验收限定了额外工况，应删除限定。"
        report, result = self.assess(lambda p: self.review(p, note, error, verified=""), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        view = preview(report, self.chat, lambda _: None, reviewed=result)
        self.assertEqual(view["findings"], [error])
        self.assertEqual(view["review_notes"][0]["finding"], note)
        self.assertNotIn("pending_review", view)
        self.assertEqual(view["timing_checks"][0]["status"], "pending_budget")
        reminder = dict(key="timeout", kind="design_verification")
        report, result = self.assess(lambda p: self.review(
            p, error, review_notes=[reminder], verified=p["review_id"]), budget=3)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["findings"], [error])
        self.assertEqual(result["review_notes"], [reminder])
        for message in ("过流保护需补正", "接口电平待核", "关断条件未覆盖"):
            objection = f"[timeout] timing_checks 仍为 pending_budget，{message}，交设计核实。"
            report, result = self.assess(lambda p: self.review(p, objection, verified=p["review_id"]), budget=3)
            self.assertFalse(report["handoff"]["ready"])
            self.assertIn(objection, result["findings"])
        combined = note.rstrip("。") + "；但验收限定了额外工况，应删除限定。"
        report, result = self.assess(lambda p: self.review(p, combined, verified=""), budget=3)
        self.assertEqual(result["findings"], [combined])
        self.assertNotIn("pending_review", result)
        mixed = note + "但复位接口安全问题需用户确认。"
        report, result = self.assess(lambda p: self.review(p, mixed, verified=p["review_id"]))
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["clarifications"], [mixed])
