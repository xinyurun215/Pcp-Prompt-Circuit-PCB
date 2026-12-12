import unittest
from unittest.mock import Mock
from examples.proposals import proposal, select
from examples.fixture_io import input_for
from pcp_requirements.service import assess
from order_preview import preview
from order_window import summary


class MissingQuestion(unittest.TestCase):
    def setUp(self):
        self.order,_,_=input_for("hold")
        self.doc=proposal("hold")
        self.node=select(self.doc,"press_on")
        self.node["classification"]="inferred"
        self.producer=Mock()
        self.producer.propose.return_value=self.doc

    def test_strict_default(self):
        r=assess(self.order,self.producer)
        self.assertFalse(r["validation"]["structure"]["passed"])

    def test_interactive_confirmation(self):
        r=assess(self.order,self.producer,ask_missing=True)
        self.assertTrue(r["validation"]["structure"]["passed"])
        self.assertEqual(len(r["issues"]),1)
        self.assertIn(self.node["statement"],summary(r))
        self.assertFalse(r["handoff"]["ready"])
        self.assertEqual(self.doc["issues"],[])
        self.assertEqual(next(n for n in r["nodes"] if n["key"]=="press_on")["commitment"],"pending_confirmation")
        self.assertFalse(preview(r,self.producer,lambda _:None)["draft_batches"])
        self.producer.request_json.assert_not_called()

    def test_multiple(self):
        select(self.doc,"release_off")["classification"]="inferred"
        r=assess(self.order,self.producer,ask_missing=True)
        self.assertEqual(len({i["key"] for i in r["issues"]}),2)

    def test_mixed_fault_stays_invalid(self):
        self.node["sources"][0]["quote"]="invalid"
        r=assess(self.order,self.producer,ask_missing=True)
        self.assertFalse(r["validation"]["structure"]["passed"])
        self.assertFalse(r["handoff"]["ready"])

    def test_explicit_not_asked(self):
        self.node["classification"]="explicit"
        r=assess(self.order,self.producer,ask_missing=True)
        self.assertFalse(r["issues"])
