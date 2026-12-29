import unittest
from unittest.mock import Mock
from examples.fixture_io import hold_inputs
from order_preview import preview, sort_modules


def resource(provider, consumer, kind):
    return dict(provider=provider, consumer=consumer, kind=kind, basis="资源依据")


def module(key, kind="hardware"):
    m=dict(id=key,kind=kind,description=key,requirements=["press_on","release_off","front_visible"],dependencies=[])
    if kind=="hardware":
        m["io"]="none"
    return m


class Integrity(unittest.TestCase):
    def setUp(self):
        self.r=hold_inputs()["requirements"]
        self.leaves={n["key"]:n for n in self.r["nodes"] if n["kind"]=="requirement"}
        self.data=dict(modules=[module("power"),dict(module("lamp"),io="output"),module("driver","firmware")],
            decisions=[],links=[dict(source="driver",target="lamp",kind="signal",basis="PWM")],
            resources=[resource("external","power","power"),resource("power","lamp","power")])
        self.patch=dict(modules=[dict(module("platform"),platform="controller and clocks")],resources=[resource("power","platform","power"),
            resource("platform","driver","runtime")],links=[dict(source="platform",target="lamp",kind="physical",basis="PWM")])

    def test_no_runtime(self):
        draft=sort_modules(self.data,self.leaves)
        self.assertFalse(draft["draft_batches"])
        self.assertIn("missing_runtime",str(draft["blockers"]))

    def run_preview(self, patch):
        p=Mock()
        p.request_json.side_effect=[dict(checked=list(self.leaves),findings=[]),self.data,patch]
        result=preview(self.r,p,lambda _:None)
        self.assertEqual(p.request_json.call_count,3)
        self.assertIn("missing_runtime",str(p.request_json.call_args.args[1]["blockers"]))
        return result

    def test_repair(self):
        result=self.run_preview(self.patch)
        self.assertTrue(result["draft_batches"])
        self.assertEqual(len(self.data["modules"]),3)

    def test_no_retry_loop(self):
        result=self.run_preview({})
        self.assertFalse(result["draft_batches"])
        self.assertTrue(result["blockers"])

    def test_correct_only_reversed_roles_and_revalidate(self):
        from order_integrity import append_patch
        data = append_patch(self.data, self.patch)
        data["modules"][1]["io"] = "input"
        p = Mock()
        p.request_json.side_effect = [dict(checked=list(self.leaves), findings=[]), data]
        result = preview(self.r, p, lambda _: None)
        self.assertTrue(result["draft_batches"])
        self.assertEqual(result["io_corrections"], [dict(module="lamp", before="input", after="output")])
        self.assertEqual(data["modules"][1]["io"], "input")
        self.assertEqual(result["links"], data["links"])
        self.assertEqual(p.request_json.call_count, 2)
        data["links"].pop()
        p.request_json.side_effect = [dict(checked=list(self.leaves), findings=[]), data, dict(modules=[])]
        blocked = preview(self.r, p, lambda _: None)
        self.assertIn("signal_path", str(blocked["blockers"]))
        self.assertFalse(blocked["draft_batches"])
        self.assertEqual(blocked["repair_error"], "no_progress")

    def test_missing_reverse_link_does_not_downgrade_both(self):
        self.data["modules"][1]["io"] = "both"
        result = self.run_preview(self.patch)
        self.assertNotIn("io_corrections", result)
        self.assertIn("io_signal_mismatch", str(result["blockers"]))

    def test_no_replacement(self):
        self.patch["modules"].append(module("driver"))
        self.assertFalse(self.run_preview(self.patch)["draft_batches"])

    def test_disconnected_pin(self):
        self.patch.pop("links")
        result=self.run_preview(self.patch)
        self.assertFalse(result["draft_batches"])
        self.assertIn("signal_path",str(result["blockers"]))

    def test_power_cycle(self):
        self.patch["resources"][0]=resource("lamp","platform","power")
        self.data["resources"][1]=resource("platform","lamp","power")
        self.assertFalse(self.run_preview(self.patch)["draft_batches"])

    def test_analog(self):
        self.data["modules"].pop()
        self.data["links"]=[]
        self.assertTrue(sort_modules(self.data,self.leaves)["draft_batches"])

    def test_missing_provider(self):
        self.data["resources"].append(resource("absent","driver","timer"))
        self.assertIn("unknown_resource",str(sort_modules(self.data,self.leaves)["blockers"]))

    def test_unqualified_hardware(self):
        self.patch["modules"][0].pop("platform")
        self.assertIn("undeclared_host", str(self.run_preview(self.patch)["blockers"]))

    def test_added_prerequisite(self):
        self.patch["prerequisites"]=[dict(consumer="driver",module="platform",basis="pin assignment")]
        draft=self.run_preview(self.patch)
        self.assertEqual(draft["draft_batches"][-1],["driver"])
        self.assertEqual(self.data["modules"][-1]["dependencies"],[])

    def test_unowned_decision(self):
        self.data["decisions"]=[dict(module="absent",kind="default",choice="option",reason="basis")]
        self.assertIn("unknown_decision_owner",str(self.run_preview(self.patch)["blockers"]))

    def test_existing_platform_can_take_responsibility(self):
        self.patch["modules"]=[]
        self.patch["resources"]=[resource("power","driver","runtime")]
        self.patch["links"][0]["source"]="power"
        self.patch["platforms"]=[dict(module="power",platform="Integrated controller board")]
        result=self.run_preview(self.patch)
        self.assertTrue(result["draft_batches"])
        self.assertEqual(len(result["modules"]),3)
        self.assertNotIn("platform",self.data["modules"][0])
