import copy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from examples.fixture_io import annotation, input_for, read, write
from examples.proposals import proposal
from pcp_planning.service import CANDIDATE_SCHEMA, plan, version_binding
from pcp_requirements.order import fingerprint, stable_id, work_order
from pcp_requirements.service import assess

ROOT = Path(__file__).resolve().parents[1]
CHECK = {"given": "a stimulus", "when": "run the module check", "then": "observe the expected result"}


def module(identity, kind, leaves, *, provides=(), requires=(), dependencies=()):
    return {"id": identity, "kind": kind, "description": identity,
            "requirement_ids": [stable_id("hold", "R", key) for key in leaves],
            "provides": list(provides), "requires": list(requires), "dependencies": list(dependencies),
            "acceptance": [CHECK.copy()]}


def depends(identity, status="confirmed"):
    return {"module": identity, "status": status, "basis": "Uses the prerequisite module's output."}


def needs(provider, interface="button-state"):
    return {"provider": provider, "interface": interface}


class Planning(unittest.TestCase):
    def setUp(self):
        self.order, _, _ = input_for("hold")
        doc = proposal("hold")

        class Fixture:
            def propose(self, order):
                return copy.deepcopy(doc)

        self.requirements = assess(self.order, Fixture(), annotation("hold", self.order))
        self.unreviewed = assess(self.order, Fixture())
        self.assertTrue(self.requirements["handoff"]["ready"])
        self.hw = module("button", "hardware", ["press_on"],
                         provides=[{"id": "button-state", "contract": "pressed or released"}])
        self.panel = module("panel", "hardware", ["front_visible"])
        self.fw = module("behavior", "firmware", ["press_on", "release_off"],
                         requires=[needs("button")], dependencies=[depends("button")])
        self.check = module("system", "integration", ["release_off"],
                            dependencies=[depends("behavior"), depends("panel")])
        self.candidate = {"schema": CANDIDATE_SCHEMA, **version_binding(self.order, self.requirements),
                          "modules": [self.fw, self.panel, self.check, self.hw]}

    def report(self):
        return plan(self.order, self.requirements, self.candidate)

    def assert_blocked(self, report, code):
        self.assertFalse(report["ready"])
        self.assertEqual(report["batches"], [])
        self.assertIn(code, [blocker["code"] for blocker in report["blockers"]])

    def test_old_name_only_contract_cannot_release(self):
        self.hw["provides"][0]["contract"] = "按下低，松开高"
        self.fw["description"] = "输入高时灯亮"
        self.assertFalse(self.report()["ready"])

    def test_old_nominal_coverage_cannot_release(self):
        self.fw["acceptance"][0]["then"] = "在按住期间观察到指示灯熄灭"
        self.assertFalse(self.report()["ready"])

    def test_old_report_alone_cannot_release(self):
        self.assertFalse(self.report()["ready"])

    def reviewed_inputs(self):
        review = annotation("hold", self.order)
        for mod in self.candidate["modules"]:
            mod["acceptance"] = [
                dict(check, requirement_id=leaf["id"])
                for leaf in self.requirements["nodes"] if leaf["id"] in mod["requirement_ids"]
                for check in leaf["acceptance"]
            ]
        for port in (self.hw["provides"][0], self.fw["requires"][0]):
            port.update(signal="pressed", active_level="high")
        return review

    def approved(self, review):
        # Simulate a separate reviewer even for hostile inputs to test the checks independently.
        return {"schema": "pcp.plan-approval.v1", "status": "approved",
                "requirements_sha256": fingerprint(self.requirements),
                "review_sha256": fingerprint(review), "candidate_sha256": fingerprint(self.candidate)}

    def evaluate(self, review):
        return plan(self.order, self.requirements, self.candidate,
                    current_review=review, approval=self.approved(review))

    def assert_draft(self, report, code):
        self.assertTrue(report["sortable"])
        self.assertTrue(report["draft_batches"])
        self.assertFalse(report["executable"])
        self.assert_blocked(report, code)

    def test_digital_levels_and_inverter(self):
        review = self.reviewed_inputs()
        self.assertTrue(self.evaluate(review)["ready"])
        self.hw["provides"][0]["active_level"] = "low"
        self.assert_draft(self.evaluate(review), "digital_contract_mismatch")
        adapter = module("invert", "inverter", ["press_on"],
                         provides=[dict(self.hw["provides"][0], active_level="high")],
                         requires=[dict(needs("button"), signal="pressed", active_level="low")],
                         dependencies=[depends("button")])
        adapter["acceptance"] = copy.deepcopy(self.hw["acceptance"])
        self.candidate["modules"].append(adapter)
        self.fw["requires"][0]["provider"] = "invert"
        self.fw["dependencies"] = [depends("invert")]
        self.assertTrue(self.evaluate(review)["executable"])
        adapter["kind"] = "hardware"
        self.assert_draft(self.evaluate(review), "undeclared_inversion")
        adapter["kind"] = "inverter"
        adapter["provides"][0]["active_level"] = "low"
        self.fw["requires"][0]["active_level"] = "low"
        self.assert_draft(self.evaluate(review), "invalid_inversion")

    def test_unknown_levels_and_signal_are_not_wildcards(self):
        review = self.reviewed_inputs()
        port = self.fw["requires"][0]
        port["signal"] = "released"
        self.assert_draft(self.evaluate(review), "digital_contract_mismatch")
        port["signal"] = "pressed"
        port["active_level"] = "unknown"
        self.assert_draft(self.evaluate(review), "digital_contract_incomplete")
        del port["active_level"]
        self.assert_draft(self.evaluate(review), "digital_contract_incomplete")

    def test_every_check_must_match_its_own_requirement(self):
        review = self.reviewed_inputs()
        self.hw["acceptance"][0]["then"] = "在按住期间观察到指示灯熄灭"
        self.assert_draft(self.evaluate(review), "acceptance_mismatch")
        self.hw["acceptance"] = [CHECK.copy()]
        self.assert_draft(self.evaluate(review), "acceptance_unverified")
        self.fw["acceptance"].pop()
        self.assert_draft(self.evaluate(review), "acceptance_missing")

    def test_current_review_and_approval_are_independent(self):
        review = self.reviewed_inputs()
        approval = self.approved(review)
        self.assert_draft(plan(self.order, self.requirements, self.candidate, approval=approval),
                          "current_review_missing")
        self.assert_draft(plan(self.order, self.requirements, self.candidate, current_review=review),
                          "approval_missing")
        self.fw["description"] = "changed after signoff"
        self.assert_draft(plan(self.order, self.requirements, self.candidate,
                               current_review=review, approval=approval), "approval_mismatch")
        review["expected_leaves"]["front_visible"]["priority"] = "hard"
        self.assert_draft(self.evaluate(review), "current_review_failed")

    def test_cli_accepts_only_the_current_reviewed_candidate(self):
        review = self.reviewed_inputs()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            args = [sys.executable, "-B", "-m", "pcp_planning"]
            for flag, value in [("work-order", self.order), ("requirements", self.requirements),
                                ("current-review", review), ("approval", self.approved(review)),
                                ("candidate", self.candidate)]:
                write(path / flag, value)
                args.extend(["--" + flag, str(path / flag)])
            output = path / "result"
            run = subprocess.run([*args, "--out", str(output)], cwd=ROOT, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = read(output)
            self.assertTrue(report["ready"] and report["executable"] and report["sortable"])
            self.assertEqual(report["batches"], [["button", "panel"], ["behavior"], ["system"]])
            self.assertEqual(report["draft_batches"], [])
            self.assertEqual(report["blockers"], [])

    def test_reapproval_after_changed_requirements(self):
        review = self.reviewed_inputs()
        previous = self.approved(review)
        review["expected_leaves"]["front_visible"]["priority"] = "hard"
        revised = proposal("hold")
        next(node for node in revised["nodes"] if node["key"] == "front_visible")["priority"] = "hard"

        class RevisedFixture:
            def propose(self, order):
                return revised

        self.requirements = assess(self.order, RevisedFixture(), review)
        self.candidate.update(version_binding(self.order, self.requirements))
        self.assert_draft(plan(self.order, self.requirements, self.candidate,
                               current_review=review, approval=previous), "approval_mismatch")
        self.assertTrue(self.evaluate(review)["ready"])

    def test_traceability_and_stable_batches(self):
        original = self.report()
        self.assert_draft(original, "current_review_missing")
        self.assertEqual(original["draft_batches"], [["button", "panel"], ["behavior"], ["system"]])
        self.assertEqual(original["work_order_id"], self.order["order_id"])
        self.assertEqual(original["source_sha256"], self.order["source_sha256"])
        self.assertEqual(original["requirements_sha256"], self.candidate["requirements_sha256"])
        self.assertEqual([m["id"] for m in original["modules"]], ["behavior", "button", "panel", "system"])
        self.assertEqual(original["modules"][0]["requirement_ids"], self.fw["requirement_ids"])
        self.assertEqual(original["modules"][0]["acceptance"], [CHECK])
        edge = next(edge for edge in original["edges"] if edge["prerequisite"] == "button")
        self.assertEqual((edge["dependent"], edge["interfaces"], edge["basis"]),
                         ("behavior", ["button-state"], depends("button")["basis"]))
        self.candidate["modules"].reverse()
        self.check["dependencies"].reverse()
        reordered = self.report()
        self.assertEqual(reordered["edges"], original["edges"])
        self.assertEqual(reordered["draft_batches"], original["draft_batches"])

    def test_covers_stated_preference_and_rejects_unknown_requirement(self):
        self.panel["requirement_ids"] = [stable_id("hold", "R", "fabricated")]
        report = self.report()
        self.assert_blocked(report, "uncovered_requirement")
        self.assert_blocked(report, "unknown_requirement")
        self.assertIn({"code": "uncovered_requirement",
                       "requirement_id": stable_id("hold", "R", "front_visible")}, report["blockers"])

    def test_group_is_not_a_requirement(self):
        self.fw["requirement_ids"].append(self.requirements["root_id"])
        self.assert_blocked(self.report(), "unknown_requirement")

    def test_unknown_module_and_interface_provider(self):
        self.fw["dependencies"] = [depends("absent")]
        self.fw["requires"] = [needs("absent")]
        report = self.report()
        self.assert_blocked(report, "unknown_dependency_module")
        self.assert_blocked(report, "unknown_interface_provider")

    def test_missing_port_and_ordering_declaration(self):
        self.hw["provides"].clear()
        self.fw["dependencies"].clear()
        report = self.report()
        self.assert_blocked(report, "missing_required_interface")
        self.assert_blocked(report, "missing_interface_dependency")

    def test_unresolved_edge_blocks_even_with_matching_interface(self):
        self.fw["dependencies"] = [depends("button", status="unresolved")]
        self.assert_blocked(self.report(), "unresolved_dependency")

    def test_cycle_witness_closes_without_non_cycle_modules(self):
        self.hw["dependencies"] = [depends("behavior")]
        report = self.report()
        self.assert_blocked(report, "dependency_cycle")
        witness = next(row["cycle"] for row in report["blockers"] if row["code"] == "dependency_cycle")
        self.assertEqual(witness[0], witness[-1])
        self.assertEqual(set(witness), {"button", "behavior"})

    def test_self_dependency_is_a_cycle(self):
        self.hw["dependencies"] = [depends("button")]
        self.assert_blocked(self.report(), "dependency_cycle")

    def test_duplicate_entities(self):
        self.candidate["modules"].append(self.hw)
        self.hw["provides"] += copy.deepcopy(self.hw["provides"])
        self.fw["requires"] += copy.deepcopy(self.fw["requires"])
        self.fw["dependencies"] += copy.deepcopy(self.fw["dependencies"])
        self.fw["requirement_ids"] += self.fw["requirement_ids"]
        report = self.report()
        for code in ("duplicate_module", "duplicate_provided_interface", "duplicate_required_interface",
                     "duplicate_dependency", "duplicate_requirement_reference"):
            with self.subTest(code=code):
                self.assert_blocked(report, code)

    def test_missing_acceptance_or_basis_is_invalid(self):
        self.hw["acceptance"].clear()
        self.fw["dependencies"][0]["basis"] = " "
        report = self.report()
        self.assert_blocked(report, "module_shape")
        self.assertEqual([f["index"] for f in report["blockers"] if f["code"] == "module_shape"], [0, 3])

    def test_gate_details_cannot_be_overridden_by_candidate(self):
        self.unreviewed["handoff"] = {"ready": True, "blockers": []}
        self.assert_blocked(plan(self.order, self.unreviewed, self.candidate), "requirements_not_ready")
        self.requirements["handoff"]["ready"] = 1
        self.assert_blocked(self.report(), "requirements_not_ready")

    def test_rechecks_released_tree_structure(self):
        self.requirements["nodes"].append(self.requirements["nodes"][0])
        self.assert_blocked(self.report(), "requirements_report_structure")

    def test_changed_order_input_and_inconsistent_fingerprint(self):
        changed = work_order("hold", "Updated source")
        self.assert_blocked(plan(changed, self.requirements, self.candidate),
                            "requirements_work_order_mismatch")
        changed["source_sha256"] = self.order["source_sha256"]
        self.assert_blocked(plan(changed, self.requirements, self.candidate), "invalid_work_order")

    def test_candidate_matches_every_binding_and_detects_same_source_tree_revision(self):
        root = next(node for node in self.requirements["nodes"] if node["id"] == self.requirements["root_id"])
        root["label"] = "另一报告版本"
        report = self.report()
        self.assert_blocked(report, "candidate_version_mismatch")
        self.assertEqual(report["blockers"], [{"code": "candidate_version_mismatch", "field": "requirements_sha256"}])
        self.candidate.update(version_binding(self.order, self.requirements))
        self.assert_draft(self.report(), "current_review_missing")
        self.candidate.update(order_id="another-order", source_sha256="0" * 64)
        self.assertEqual({f["field"] for f in self.report()["blockers"]}, {"order_id", "source_sha256"})

    def test_cli_exit_codes_and_refuses_ambiguous_json_or_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            inputs = [path / filename for filename in ["order.json", "requirements.json", "candidate.json"]]
            for file, value in zip(inputs, [self.order, self.requirements, self.candidate]):
                write(file, value)
            output = path / "report.json"
            args = [sys.executable, "-B", "-m", "pcp_planning",
                    "--work-order", str(inputs[0]), "--requirements", str(inputs[1]),
                    "--candidate", str(inputs[2]), "--out", str(output)]

            def cli(out):
                return subprocess.run(args[:-1] + [str(out)], cwd=ROOT, capture_output=True,
                                      text=True, encoding="utf-8", check=False)

            opened = cli(output)
            self.assertEqual(opened.returncode, 1, opened.stderr)
            self.assert_draft(read(output), "current_review_missing")
            original = output.read_bytes()
            self.assertEqual(cli(output).returncode, 2)
            self.assertEqual(output.read_bytes(), original)
            inputs[2].write_text('{"modules": [], "modules": []}', encoding="utf-8")
            refused = cli(path / "invalid.json")
            self.assertEqual(refused.returncode, 2)
            self.assertIn("duplicate JSON field", refused.stderr)
            self.assertFalse((path / "invalid.json").exists())


if __name__ == "__main__":
    unittest.main()
