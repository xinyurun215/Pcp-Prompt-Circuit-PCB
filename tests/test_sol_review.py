import unittest

from pcp_requirements.order import work_order
from pcp_requirements.sol import bind_proposal, compare_report, validate_inventory


class SolReviewContract(unittest.TestCase):
    def setUp(self):
        self.order = work_order("display", "显示到 9999。后台继续累计。")
        self.inventory = {"conditions": [{"key": "display", "statement": "显示到 9999",
                                          "sources": [{"source": "goal", "quote": "显示到 9999。"}]},
                                         {"key": "storage", "statement": "后台继续累计",
                                          "sources": [{"source": "goal", "quote": "后台继续累计。"}]}],
                          "questions": []}
        self.candidate = {"nodes": [{"key": "visible", "kind": "requirement", "classification": "explicit"},
                                    {"key": "stored", "kind": "requirement", "classification": "explicit"}]}
        self.report = {"coverage": {"display": self.row("covered", "visible"),
                                    "storage": self.row("covered", "stored")},
                       "leaves": {"visible": self.row("supported", "display"),
                                  "stored": self.row("supported", "storage")}, "questions": []}

    def row(self, status, *matches):
        return {"status": status, "matches": list(matches), "detail": "Written review verdict"}

    def test_both_directions_may_pass_with_different_keys(self):
        validate_inventory(self.order, self.inventory)
        self.assertEqual(compare_report(self.candidate, self.inventory, self.report)["status"], "passed")

    def test_missing_leaf_judgment_is_invalid(self):
        del self.report["leaves"]["stored"]
        with self.assertRaisesRegex(ValueError, "incomplete leaves"):
            compare_report(self.candidate, self.inventory, self.report)

    def test_scope_error_and_missing_original_condition_are_blockers(self):
        self.report["coverage"]["storage"] = self.row("missing")
        self.report["leaves"]["stored"] = self.row("unsupported")
        result = compare_report(self.candidate, self.inventory, self.report)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([row["code"] for row in result["findings"]], ["missing", "unsupported"])

    def test_asymmetric_mapping_cannot_pass(self):
        self.report["leaves"]["stored"] = self.row("supported", "display")
        result = compare_report(self.candidate, self.inventory, self.report)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["findings"][0]["code"], "asymmetric_review")

    def test_source_only_question_survives_comparison_with_no_questions(self):
        question = "后台在断电后是否需要保留计数？"
        self.inventory["questions"].append({"key": "persist", "question": question,
                                             "sources": [{"source": "goal", "quote": "后台继续累计。"}]})
        result = compare_report(self.candidate, self.inventory, self.report)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["questions"], [question])

    def test_binding_does_not_correct_model_quotes(self):
        output = bind_proposal(self.order, {"nodes": [{"sources": [{"source": "goal", "quote": "后台继续累计。"}]},
                                                      {"sources": [{"source": "goal", "quote": "后台只到 9999。"}]}], "issues": []})
        self.assertEqual(output["nodes"][0]["sources"][0]["start"], self.order["sources"]["goal"]["text"].index("后台"))
        self.assertNotIn("start", output["nodes"][1]["sources"][0])
