"""Conditional review uses fixed archived answers and independent negative cases."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from order_preview import assess_desktop
from pcp_requirements.chat_producer import ChatError
from pcp_requirements.order import work_order


class ReviewDefer(unittest.TestCase):
    def flow(self, order, candidate, responses, budget=16):
        chat = Mock()
        chat.propose.return_value = candidate
        replies = iter(responses)
        calls = []
        def request(prompt, payload):
            calls.append(deepcopy(payload))
            try:
                response = next(replies)
            except StopIteration:
                raise ChatError("archive_exhausted")
            return response(payload) if callable(response) else deepcopy(response)
        chat.request_json.side_effect = request
        report, result = assess_desktop(order, chat, lambda _: None, remaining=lambda: budget-len(calls))
        return report, result, calls

    def archive(self, index):
        folder = Path(__file__).resolve().parents[1]/"evidence/p6/round2-review-t008"/index/"B"
        required = ("order.json", "design/01/response.json", "design/02/response.json")
        if not all((folder/path).is_file() for path in required):
            self.skipTest("local archived answers are unavailable")
        def read(path):
            return json.loads((folder/path).read_text(encoding="utf-8-sig"))
        responses = [json.loads(read(f"design/{i:02}/response.json")["choices"][0]["message"]["content"])
                     for i in (1,2)]
        return read("order.json"), *responses

    @staticmethod
    def independent_resolution(payload):
        answers = []
        for item in payload["conditional_review"]:
            ref = item["sources"][0]
            answer = dict(source=ref["source"], quote=ref["quote"],
                          reason="仅在设计证明保守条件覆盖全部时限后使用，不增加用户验收前提")
            answer["key" if item["question"] else "pending_id"] = item["key" if item["question"] else "pending_id"]
            answers.append(answer)
        return dict(checked=[r["key"] for r in payload["requirements"]], findings=[],
                    clarifications=[], resolutions=answers)

    def test_archived_ordering_review_keeps_real_omissions_and_does_not_confirm(self):
        order, candidate, review = self.archive("04")
        report, result, calls = self.flow(order, candidate, [review, self.independent_resolution])
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "archive_exhausted")
        self.assertEqual(len([c for c in calls if "conditional_review" in c]), 1)
        repair = calls[-1]
        self.assertIn("board_form", [r["key"] for r in repair["rows"]])
        self.assertIn("serial_rate_error", [r["key"] for r in repair["rows"]])
        self.assertIn("cycle_can_and_log", [r["key"] for r in repair["rows"]])
        self.assertNotIn("annotation", result)

    def test_archived_timeout_question_requires_evidence_and_keeps_temperature_edit(self):
        order, candidate, review = self.archive("05")
        report, result, calls = self.flow(order, candidate, [review, self.independent_resolution])
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "archive_exhausted")
        self.assertIn("risks", report)
        self.assertEqual(calls[-1]["edits"][0]["action"], "add")
        self.assertIn("环境", calls[-1]["edits"][0]["reason"])
        self.assertEqual(len(result["conditional_review"]), 2)
        self.assertNotIn("verified", result)

    def test_silence_stale_version_and_unresolved_answer_do_not_clear_question(self):
        for mode in ("silence","stale","repeat"):
            order, candidate, review = self.archive("05")
            def respond(p):
                if mode=="repeat":
                    return review
                return dict(checked=[r["key"] for r in p["requirements"]], findings=[],
                            **({"verified":"old"} if mode=="stale" else {}))
            report, result, calls = self.flow(order, candidate, [review, respond])
            self.assertFalse(report["handoff"]["ready"])
            self.assertTrue(report["issues"])
            self.assertNotIn("annotation", result)
            self.assertLessEqual(len([c for c in calls if "conditional_review" in c]), 1)

    def test_independent_safety_clarification_and_wrong_source_survive(self):
        order, candidate, review = self.archive("05")
        safety = "[ctrl_timeout] 外部接口安全边界须由用户决定"
        review["clarifications"].append(safety)
        report, result, _ = self.flow(order, candidate, [review, self.independent_resolution])
        self.assertFalse(report["handoff"]["ready"])
        self.assertIn(safety, result["clarifications"])
        def wrong(p):
            answer = self.independent_resolution(p)
            for row in answer["resolutions"]:
                row["quote"] = "不是原文"
            return answer
        report, result, _ = self.flow(order, candidate, [review, wrong])
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["error"], "incomplete_review")

    def test_budget_reserved_does_not_make_extra_call(self):
        order, candidate, review = self.archive("05")
        report, result, calls = self.flow(order, candidate, [review], budget=4)
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "clarification_required")
        self.assertEqual(len(calls), 1)

    def test_explicit_reviewer_evidence_can_clear_only_the_timing_question(self):
        text = "保持导通至 9 ms，在 9～12 ms 内全关。"
        order = work_order("timer", text)
        ref = dict(source="goal",quote=text,start=0,end=len(text))
        leaf = dict(key="state",parent="root",kind="requirement",classification="explicit",priority="hard",
                    statement=text,sources=[ref],acceptance=[dict(given="通电",when="无命令",then=text)])
        question = dict(key="boundary",kind="question",classification="unknown",scope="acceptance",
                        question="保持边界如何判定",affects=["state"],sources=[ref])
        candidate = dict(schema="pcp.proposal.v1",order_id="timer",source_sha256=order["source_sha256"],
                         nodes=[dict(key="root",parent=None,kind="group",label="计时"),leaf],issues=[question])
        review = dict(checked=["state"],findings=["[boundary] 保持边界需用户选择"],
                      clarifications=["[state] 保持端点是否包含"],verified=None)
        def independently_checked(p):
            response = self.independent_resolution(p)
            response["verified"] = p["review_id"]
            return response
        report, result, calls = self.flow(order,candidate,[review,independently_checked])
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(result["timing_checks"][0]["status"], "pending_budget")
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["resolutions"][0]["key"], "boundary")

    def test_serial_order_requires_independent_resolution_and_confirmation(self):
        text = "对端开始回送数据。板端随后发送日志，全部动作在本周期内完成。"
        order = work_order("serial", text)
        ref = dict(source="goal",quote=text,start=0,end=len(text))
        leaf = dict(key="sequence",parent="root",kind="requirement",classification="explicit",priority="hard",
                    statement=text,sources=[ref],acceptance=[dict(given="运行",when="每周期",then=text)])
        candidate = dict(schema="pcp.proposal.v1",order_id="serial",source_sha256=order["source_sha256"],
                         nodes=[dict(key="root",parent=None,kind="group",label="通信"),leaf],issues=[])
        review = dict(checked=["sequence"],findings=[],
                      clarifications=["[sequence] 随后的参照是开始回送还是回送完成？"],verified=None)
        for resolved in (False, True):
            with self.subTest(resolved=resolved):
                def independently_checked(p):
                    response = (self.independent_resolution(p) if resolved else
                                dict(checked=["sequence"],findings=[],resolutions=[]))
                    response["verified"] = p["review_id"]
                    return response
                report, result, calls = self.flow(order,candidate,[review,independently_checked])
                self.assertEqual(report["handoff"]["ready"], resolved)
                self.assertEqual(len(calls), 2)
                condition, = result["conditional_review"]
                self.assertIn("完整接收", condition["condition"])
                self.assertIn("周期", condition["condition"])
                self.assertEqual(candidate["nodes"][-1], leaf)
                if resolved:
                    self.assertEqual(result["annotation"]["expected_leaves"]["sequence"]["acceptance"],
                                     leaf["acceptance"])
                else:
                    self.assertEqual(result["clarifications"], review["clarifications"])
                    self.assertNotIn("annotation", result)

    def test_infeasible_window_blocks_before_any_reviewer(self):
        text = "保持导通至 12 ms，在 9～12 ms 内全关。"
        order = work_order("window", text)
        leaf = dict(key="timeout", parent="root", kind="requirement", classification="explicit", priority="hard",
                    statement=text, sources=[dict(source="goal",quote=text,start=0,end=len(text))],
                    acceptance=[dict(given="通电",when="无命令",then=text)])
        candidate = dict(schema="pcp.proposal.v1",order_id="window",source_sha256=order["source_sha256"],
                         issues=[],nodes=[dict(key="root",parent=None,kind="group",label="窗口"),leaf])
        report, result, calls = self.flow(order, candidate, [])
        self.assertFalse(report["handoff"]["ready"])
        self.assertEqual(result["repair_stop"], "timing_infeasible")
        self.assertEqual(calls, [])
