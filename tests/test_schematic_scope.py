import json
import unittest
from hashlib import sha256

from pcp_execution.schematic_io import drawing_plan, schematic_only_plan, write_calls
from pcp_requirements.order import fingerprint


class SchematicScopeTests(unittest.TestCase):
    def setUp(self):
        part = dict(ref="A1",lcsc_id="C1",manufacturer="M",mpn="P",package="S",
                    pins=[dict(number="1",name="NC",net="NC_A1_1")])
        self.raw = json.dumps(dict(parts=[part])).encode()
        self.libs = dict(A1=dict(state="matched",component=dict(part,uuid="d",libraryUuid="l",
                                symbol=dict(uuid="s")),pins=[dict(part="P.1",number="1",name="NC")]))
        self.symbols = {"s":{"P.1":dict(uuid="s",pins=[dict(pinNumber="1",rotation=0)])}}
        self.sections = [dict(labels=[],positions={"A1":[[20,30]]})]
        self.plan = dict(executable=True, modules=[dict(id="pcb",kind="integration"),
                                                  dict(id="core",kind="hardware")])
        self.blocker = dict(kind="design",reason="controlled impedance after routing")
        self.review = dict(status="HOLD",checks_passed=False,release=False,design_blockers=[self.blocker],
                           design_sha256=sha256(self.raw).hexdigest(),plan_sha256=fingerprint(self.plan),
                           library_checked=["A1"],errors=[],pending=[],unmapped=[],submission_issues=[],
                           clarification=None,controller=dict(errors=[],pending={},sources={"A1":{}}))
        self.auth = dict(design_sha256=self.review["design_sha256"],review_sha256=fingerprint(self.review),
                         scope="schematic_only",deferred={fingerprint(self.blocker):["pcb"]},release=False)

    def build(self):
        return schematic_only_plan(self.raw,self.review,self.libs,self.symbols,self.sections,
                                   formal_plan=self.plan,authorization=self.auth)

    def test_limited_plan_does_not_change_normal_gate(self):
        result = self.build()
        approval = dict(self.auth,plan_sha256=fingerprint(self.plan),authorization=self.auth,
                        drawing_sha256=fingerprint(result))
        self.assertEqual(write_calls(result,approval)[0][1]["ops"][0]["pins"],{"1":[0,"NC_A1_1"]})
        with self.assertRaisesRegex(ValueError,"scope"):
            write_calls(result,dict(approval,authorization=None))
        with self.assertRaisesRegex(ValueError,"unapproved"):
            drawing_plan(self.raw,self.review,{},{},[])
        self.assertEqual(self.review["status"],"HOLD")

    def test_unassigned_or_changed_obligations_are_blocked(self):
        for modules in ([],["core"],["unknown"]):
            self.auth["deferred"][fingerprint(self.blocker)] = modules
            with self.assertRaisesRegex(ValueError,"blocker"):
                self.build()
        self.blocker["reason"] = "incorrect pin"
        with self.assertRaisesRegex(ValueError,"stale"):
            self.build()
        self.auth["review_sha256"] = fingerprint(self.review)
        with self.assertRaisesRegex(ValueError,"blocker"):
            self.build()

    def test_electrical_issue_or_missing_evidence_still_blocks(self):
        for key in ("pending","errors"):
            self.review["controller"][key] = ["problem"]
            self.auth["review_sha256"] = fingerprint(self.review)
            with self.assertRaisesRegex(ValueError,"circuit"):
                self.build()
            self.review["controller"][key] = []
        self.auth["review_sha256"] = fingerprint(self.review)
        self.libs["A1"]["state"] = "unverified"
        with self.assertRaisesRegex(ValueError,"circuit"):
            self.build()
