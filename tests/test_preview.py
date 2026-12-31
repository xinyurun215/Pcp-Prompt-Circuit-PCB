import unittest
from unittest.mock import Mock

from examples.fixture_io import hold_inputs
from order_preview import preview


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.report = hold_inputs()["requirements"]
        self.report["validation"]["semantic"] = dict(status="unreviewed", findings=[])
        self.report["handoff"] = dict(ready=False, blockers=["semantic_unreviewed"])
        self.review = dict(checked=["press_on","release_off","front_visible"], findings=[])
        self.decisions = []
        self.links = []
        self.a = dict(id="a",io="output",kind="hardware",description="a",requirements=["press_on"],dependencies=[])
        self.b = dict(id="b",kind="hardware",description="b",requirements=["front_visible"],dependencies=[])
        self.c = dict(id="c",kind="integration",description="c",requirements=["release_off"],
                      dependencies=[dict(module="a",status="confirmed",basis="needs a")])

    def check(self, calls=2):
        producer = Mock()
        mods=[self.c,self.b,self.a]
        resources=[dict(provider="external", consumer=m["id"], kind="power", basis="input")
                   for m in mods if m["kind"]=="hardware"]
        if self.b["kind"]=="firmware":
            self.a["platform"]="integrated platform"
            resources.append(dict(provider="a",consumer="b",kind="runtime",basis="integrated platform"))
        producer.request_json.side_effect=[self.review,dict(modules=mods,resources=resources,
            decisions=self.decisions,links=self.links),{}]
        draft = preview(self.report,producer,lambda _:None)
        self.assertEqual(producer.request_json.call_count,calls)
        self.assertFalse(self.report["handoff"]["ready"])
        self.assertNotIn("batches",draft)
        return draft

    def test_parallel(self):
        self.assertEqual(self.check()["draft_batches"],[["a","b"],["c"]])

    def test_cycle(self):
        self.a["dependencies"]=[dict(module="c",status="confirmed",basis="needs c")]
        self.assertEqual(self.check()["blockers"][0]["code"],"dependency_cycle")

    def test_unresolved(self):
        self.c["dependencies"][0]["status"]="unresolved"
        self.assertFalse(self.check()["draft_batches"])

    def test_pending_artifact_orders_work_without_claiming_verification(self):
        edge = self.c["dependencies"][0]
        edge.update(status="unresolved", basis="需要前置模块提供器件保证值；误差界尚未提供。")
        self.decisions.append(dict(module="a", kind="assumption", choice="误差界尚未提供，待设计核算。",
                                   reason="独立核实后再验收"))
        draft = self.check()
        self.assertEqual(draft["draft_batches"], [["a","b"], ["c"]])
        self.assertEqual(edge["status"], "unresolved")
        carried = draft["modules"][0]["dependencies"][0]
        self.assertEqual(carried["status"], "deferred")
        self.assertEqual(carried["assumptions"], self.decisions)

    def test_producer_cannot_assign_its_own_deferred_status(self):
        self.c["dependencies"][0].update(status="deferred", basis="需要提供误差界；尚未提供。",
                                         assumptions=[dict(module="a", kind="assumption",
                                                           choice="误差界尚未提供", reason="待设计核算")])
        self.assertFalse(self.check()["draft_batches"])

    def test_missing(self):
        self.c["requirements"]=["press_on"]
        self.assertEqual(self.check()["blockers"][0]["code"],"uncovered_requirement")

    def test_unknown_parent(self):
        self.c["dependencies"][0]["module"]="unknown"
        self.assertFalse(self.check()["draft_batches"])

    def test_malformed_review(self):
        self.review["checked"].pop()
        self.assertEqual(self.check(1)["error"],"incomplete_review")

    def test_review_blocks(self):
        self.review["findings"]=["missing duration"]
        self.assertFalse(self.check(1)["draft_batches"])

    def test_clarification(self):
        self.report["issues"]=[dict(kind="question")]
        self.assertFalse(self.check(0)["draft_batches"])

    def test_invalid_structure(self):
        self.report["validation"]["structure"]["passed"]=False
        self.assertFalse(self.check(0)["draft_batches"])

    def test_signal_does_not_order(self):
        self.b["kind"]="firmware"
        self.links.append(dict(source="b",target="a",kind="signal",basis="PWM"))
        self.links.append(dict(source="a",target="b",kind="functional",basis="feedback"))
        self.assertEqual(self.check()["draft_batches"],[["a","b"],["c"]])

    def test_disconnected_firmware(self):
        self.b["kind"]="firmware"
        self.assertEqual(self.check(3)["blockers"][0]["code"],"missing_hw_signal")

    def test_unknown_endpoint(self):
        self.links.append(dict(source="missing",target="a",kind="physical",basis="port"))
        self.assertFalse(self.check()["draft_batches"])

    def test_separate_default(self):
        self.decisions.append(dict(module="a",kind="default",choice="20 ms",reason="机械触点去抖"))
        draft=self.check()
        self.assertEqual(draft["decisions"],self.decisions)
        self.assertNotIn("20 ms",str(self.report))

    def test_bad_decision(self):
        self.decisions.append(dict(module="a",kind="hard",choice="20 ms",reason=""))
        self.assertFalse(self.check()["draft_batches"])

    def test_unsourced_quantity(self):
        n=next(n for n in self.report["nodes"] if n["kind"]=="requirement")
        n["statement"]+="消抖 20ms。"
        self.assertIn("20ms",str(self.check(0)["findings"]))

    def test_no_invented_parameters_in_module(self):
        self.a["description"]="按钮消抖 15ms"
        self.assertFalse(self.check()["draft_batches"])

    def test_shared_display_choice_needs_signal_and_shared_requirement(self):
        self.a["description"]="各三位数码管"
        self.b.update(kind="firmware", description="每路3位，扫描6位")
        self.links.append(dict(source="b",target="a",kind="signal",basis="段选和位选"))
        self.decisions.append(dict(module="b",kind="design",choice="每路3位，合计6位",reason="双路同显"))
        self.assertEqual(self.check()["blockers"][0]["module_id"], "a")
        self.b["requirements"].append("press_on")
        self.assertTrue(self.check()["draft_batches"])
        self.c["description"]="无关模块3位"
        self.assertEqual(self.check()["blockers"],[dict(code="undeclared_parameter",module_id="c",basis="3位")])

    def test_only_declared_design_values_can_appear_in_description(self):
        self.a["description"]="扫描6位"
        choice=dict(module="a",kind="design",choice="扫描3位",reason="备选6位")
        self.decisions.append(choice)
        self.assertFalse(self.check()["draft_batches"])
        choice.update(choice="扫描6位",kind="assumption")
        self.assertFalse(self.check()["draft_batches"])
        choice.update(kind="design")
        self.assertTrue(self.check()["draft_batches"])

    def test_design_cannot_override_required_timing(self):
        n=next(n for n in self.report["nodes"] if n.get("key")=="press_on")
        n["statement"]+="满30ms"
        n["sources"][0]["quote"]+="满30ms"
        self.a["description"]="满35ms"
        self.decisions.append(dict(module="a",kind="design",choice="35ms",reason="采样"))
        self.assertEqual(self.check()["blockers"][0]["basis"],"35ms")

    def test_input_cannot_mask_missing_output(self):
        self.b["kind"]="firmware"
        self.c.update(kind="hardware",io="input")
        self.links.extend([dict(source="c",target="b",kind="signal",basis="button"),
                           dict(source="c",target="a",kind="physical",basis="supply")])
        draft=self.check(3)
        self.assertFalse(draft["draft_batches"])
        self.assertEqual(draft["blockers"],[dict(code="io_signal_mismatch",module_id="a")])
        self.links.append(dict(source="b",target="a",kind="signal",basis="PWM"))
        self.assertTrue(self.check()["draft_batches"])
