from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pcp_execution.agent_runtime import store
from pcp_execution.constraint_review import ConstraintReview
from pcp_execution.constraints import evaluate
from pcp_requirements.order import fingerprint


class ConstraintTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        store(self.root / "design.json", dict(schema="pcp.design.v1", parts=[dict(ref="J1", mpn="A")]))
        digest = sha256((self.root / "design.json").read_bytes()).hexdigest()
        review = dict(status="DESIGN_PASS", checks_passed=True, design_sha256=digest, plan_sha256="plan")
        store(self.root / "review.json", review)
        store(self.root / "summary.json", dict(review, qualified=True, controls_passed=True,
                                               review_sha256=fingerprint(review)))
        self.file = self.root / "fab.txt"
        self.file.write_bytes(b"fixture")
        source = dict(kind="fabrication", origin="fixture", section="1", file="fab.txt",
                      sha256=sha256(b"fixture").hexdigest(), when={"layers": 2, "part:J1": "A"})
        self.rules = [
            dict(id="width", metric="w", op="min", value=100, unit="um", source="fab"),
            dict(id="edge", metric="w", op="max", value=5, unit="mil", source="fab"),
            dict(id="center", metric="x", op="eq", value=10, unit="mm", source="fab"),
            dict(id="short", metric="path", op="minimize", unit="mm", source="guide"),
        ]
        self.spec = dict(design_sha256=digest, profile=dict(layers=2), rules=self.rules,
                         sources=dict(fab=source, guide=dict(source, kind="datasheet")))
        self.good = dict(w=[0.1, "mm"], x=[10, "mm"], path=[1, "mm"])

    def check(self, **rows):
        return evaluate(self.root, self.spec, self.root,
                        dict(constraints_sha256=fingerprint(self.spec), candidates=rows))

    def test_inclusive_bounds_conversion_and_ranking_after_hard_checks(self):
        result = self.check(long=self.good, short=dict(self.good, w=[0.127, "mm"], path=[30, "mil"]),
                            narrow=dict(self.good, w=[99, "um"], path=[1, "um"]),
                            wide=dict(self.good, w=[128, "um"]), off=dict(self.good, x=[11, "mm"]))
        self.assertEqual(result["status"], "READY")
        self.assertFalse(result["release"])
        self.assertEqual(result["ranking"], ["short", "long"])
        self.assertEqual(result["bounds_mm"]["w"]["max"]["value"], "0.1270")
        for name, code in (("narrow", "width"), ("wide", "edge"), ("off", "center")):
            row = result["candidates"][name]
            self.assertEqual((row["status"], row["violations"]), ("REJECT", [code]))

    def test_conflict_identifies_tightest_sources_even_without_measurements(self):
        self.rules.append(dict(self.rules[0], id="new", value=128, source="guide"))
        result = self.check(a=self.good)
        self.assertEqual(result["status"], "CONFLICT")
        self.assertEqual(result["conflicts"], [dict(metric="w", lower="new", upper="edge")])
        self.assertEqual(result["ranking"], [])

    def test_missing_hard_input_holds_but_known_violation_still_rejects(self):
        del self.rules[0]["value"]
        result = self.check(a=self.good, b=dict(self.good, x=[0, "mm"]))
        self.assertEqual(result["pending"], [dict(rule="width", source="fab", reason="missing_limit")])
        self.assertEqual(result["candidates"]["a"]["status"], "HOLD")
        self.assertEqual(result["candidates"]["b"]["status"], "REJECT")

    def test_incomplete_rules_report_each_gap(self):
        del self.rules[0]["source"]
        del self.rules[1]["unit"]
        result = self.check(a=self.good)
        self.assertEqual([(item["rule"], item["reason"]) for item in result["pending"]],
                         [("width", "missing_source"), ("edge", "missing_unit")])
        self.assertEqual(result["candidates"]["a"]["status"], "HOLD")

    def test_no_soft_threshold_or_invented_values(self):
        result = self.check(no_path=dict(w=[4, "mil"], x=[10, "mm"]), no_x=dict(w=[4, "mil"]))
        self.assertEqual(result["candidates"]["no_path"]["status"], "FEASIBLE")
        self.assertEqual(result["candidates"]["no_path"]["unscored"], ["path"])
        self.assertEqual(result["candidates"]["no_x"]["missing"], ["x"])
        self.assertEqual(result["candidates"]["no_x"]["status"], "HOLD")
        self.assertEqual(result["ranking"], [])
        del self.spec["sources"]["guide"]
        result = self.check(a=self.good)
        self.assertEqual(result["candidates"]["a"]["status"], "FEASIBLE")
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(result["ranking"], [])

    def test_source_snapshot_and_conditions(self):
        source = self.spec["sources"]["fab"]
        for change, reason in [
            (dict(section=""), "missing_source"), (dict(when={}), "missing_condition"),
            (dict(when={"part:J1": "B"}), "condition_mismatch:part:J1"),
            (dict(when={"layers": 4}), "condition_mismatch:layers"),
            (dict(file="absent"), "missing_snapshot"), (dict(sha256="bad"), "snapshot_mismatch"),
        ]:
            with self.subTest(change=change):
                self.spec["sources"]["fab"] = dict(source, **change)
                result = self.check(a=self.good)
                self.assertEqual(result["pending"][0]["reason"], reason)
                self.assertEqual(result["candidates"]["a"]["status"], "HOLD")

    def test_measurements_bound_to_rules_and_design(self):
        trials = dict(constraints_sha256=fingerprint(self.spec), candidates=dict(a=self.good))
        self.rules[0]["value"] = 99
        with self.assertRaisesRegex(ValueError, "stale measurements"):
            evaluate(self.root, self.spec, self.root, trials)
        self.spec["design_sha256"] = "old"
        with self.assertRaisesRegex(ValueError, "stale constraints"):
            self.check()
        with (self.root / "design.json").open("ab") as stream:
            stream.write(b" ")
        with self.assertRaisesRegex(ValueError, "unqualified design"):
            self.check()

    def test_invalid_data_cannot_pass(self):
        for pair in ([True, "mm"], [float("nan"), "mm"], [0, "V"], [-1, "um"], [1]):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                self.check(a=dict(self.good, w=pair))
        self.rules.append(self.rules[0])
        with self.assertRaisesRegex(ValueError, "invalid rule identity"):
            self.check()

    def model_task(self):
        trials = dict(constraints_sha256=fingerprint(self.spec), candidates=dict(A=self.good))
        materials = {k: dict(text="fixture", sha256=s["sha256"]) for k,s in self.spec["sources"].items()}
        packet = dict(materials=materials, metrics=dict(w="width", x="center", path="path"),
                      checks=dict(X=dict(profile=dict(layers=4))))
        return ConstraintReview(self.root, self.spec, self.root, trials, packet)

    def test_model_context_and_comparison(self):
        task = self.model_task()
        first, tools = task.project([])
        self.assertEqual(set(first), {"profile", "parts", "metrics", "materials"})
        self.assertEqual([t["function"]["name"] for t in tools], ["extract_constraints"])
        rules = [dict(metric=r["metric"], op=r["op"], unit=r["unit"], value=r.get("value"),
                      source=r["source"]) for r in self.rules]
        rules[0].update(value=0.1, unit="mm")
        answer = dict(rules=rules, basis=["fixture"], pending=[])
        result, _ = task.execute("extract_constraints", answer, [])
        memory = [dict(result=result)]
        self.assertNotIn("ranking", task.context(memory))
        claims = dict(states=dict(A="FEASIBLE"), ranking=["A"], issues=dict(A=[]),
                      checks=dict(X=["width", "edge", "center", "short"]), findings=[])
        matched, _ = task.execute("verify_constraints", claims, memory)
        self.assertTrue(matched["match"])
        self.assertFalse(matched["release"])
        for change in (dict(ranking=[]), dict(issues={}), dict(checks={}), dict(states=dict(A="REJECT"))):
            with self.subTest(change=change):
                _, state = task.execute("verify_constraints", claims | change, memory)
                self.assertEqual(state, "HOLD")
        rules[0]["value"] = 0.09
        changed, _ = task.execute("extract_constraints", answer, [])
        self.assertEqual(len(changed["missing"]), 1)
        self.assertEqual(task.execute("verify_constraints", claims, [dict(result=changed)])[1], "HOLD")
