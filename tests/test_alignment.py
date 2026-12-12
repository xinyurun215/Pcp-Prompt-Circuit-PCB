import unittest
from copy import deepcopy
from examples.fixture_io import hold_inputs
from examples.proposals import proposal, select
from pcp_requirements.service import assess


class Alignment(unittest.TestCase):
    def setUp(self):
        self.inputs = hold_inputs()
        self.review = self.inputs["current_review"]
        self.doc = proposal("hold")
        self.press = select(self.doc, "press_on")
        self.press["key"] = "different"

    def propose(self, order):
        return self.doc

    def result(self):
        return assess(self.inputs["order"], self, self.review)

    def test_id_only(self):
        self.assertTrue(self.result()["handoff"]["ready"])

    def test_independently_reviewed(self):
        self.review["expected_leaves"]["press_on"]["alternatives"] = [{
            "statement":"按住按钮的整个期间灯保持亮。",
            "acceptance":[{"given":"按钮可操作","when":"持续按住按钮","then":"整个按住期间指示灯保持亮"}]}]
        self.press.update(statement="按住按钮的整个期间灯保持亮。",
                          acceptance=[dict(given="按钮可操作",when="持续按住按钮",then="整个按住期间指示灯保持亮")])
        self.assertTrue(self.result()["handoff"]["ready"])
        self.press["acceptance"][0]["then"] = "按住瞬间点亮"
        self.assertFalse(self.result()["handoff"]["ready"])

    def test_changed_behavior(self):
        for field, value in [("when","松开按钮"), ("then","按住瞬间点亮"), ("then","按住期间灯灭"),
                             ("then","在按住期间观察到指示灯不保持亮"), ("given","按钮不可操作")]:
            with self.subTest(value=value):
                original = self.press["acceptance"][0].copy()
                self.press["acceptance"][0][field] = value
                result = self.result()
                self.assertFalse(result["handoff"]["ready"])
                finding, = result["validation"]["semantic"]["findings"]
                self.assertEqual(finding["code"], "requirement_mismatch")
                self.assertIn("acceptance", finding["fields"])
                self.press["acceptance"][0] = original

    def test_time_and_units(self):
        self.review["expected_leaves"]["press_on"]["acceptance"][0]["when"] = "按住2 ms"
        for value in ("按住5 ms","按住2 s"):
            self.press["acceptance"][0]["when"] = value
            self.assertFalse(self.result()["handoff"]["ready"])

    def test_duplicate(self):
        self.doc["nodes"].append(dict(self.press, key="press_on"))
        self.assertIn("ambiguous_requirement", str(self.result()["validation"]))

    def test_ambiguous(self):
        leaves = self.review["expected_leaves"]
        leaves["different"] = deepcopy(leaves["press_on"])
        self.assertIn("ambiguous_requirement", str(self.result()["validation"]))

    def test_no_self_approval(self):
        self.press["alternatives"] = []
        self.assertFalse(self.result()["handoff"]["ready"])
