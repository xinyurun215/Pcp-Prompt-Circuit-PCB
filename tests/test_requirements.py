import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from examples.fixture_io import annotation, citations, command_arguments, input_for, read, write
from examples.proposals import invented_mcu, omitted_state, proposal, select, substituted_behavior
from pcp_requirements.order import stable_id, work_order
from pcp_requirements.service import assess

ROOT = Path(__file__).resolve().parents[1]


class EntryPoint(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)

    def invoke(self, args):
        return subprocess.run([sys.executable, "-B", "-m", "pcp_requirements", *args], cwd=ROOT,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8",
                                       PYTHONDONTWRITEBYTECODE="1"),
                              capture_output=True, text=True, encoding="utf-8", check=False)

    def run_case(self, case, exit_code, mutate=None, with_review=True, changed_goal=None, name=None):
        prefix = self.path / (name or case)
        order, text, supplements = input_for(case)
        doc = proposal(case)
        if mutate:
            mutate(doc)
        proposal_path = prefix.with_suffix(".proposal.json")
        write(proposal_path, doc)
        review_path = None
        if with_review:
            review_path = prefix.with_suffix(".review.json")
            write(review_path, annotation(case, order))
        out = prefix.with_suffix(".result.json")
        args = command_arguments(case, changed_goal or text, supplements, proposal_path, review_path, out)
        run = self.invoke(args)
        self.assertEqual(run.returncode, exit_code, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["report"], str(out))
        return read(out)

    def test_clear_hold_tree_and_preference_from_supplement(self):
        result = self.run_case("hold", 0)
        self.assertTrue(result["handoff"]["ready"])
        leaves = {node["key"]: node for node in result["nodes"] if node["kind"] == "requirement"}
        self.assertEqual(set(leaves), {"press_on", "release_off", "front_visible"})
        self.assertEqual(leaves["front_visible"]["priority"], "preference")
        self.assertEqual(leaves["front_visible"]["sources"][0]["source"], "visibility")
        self.assertEqual(leaves["release_off"]["sources"][0]["quote"], "松开按钮时灯灭")

    def test_similar_toggle_has_different_requirements(self):
        result = self.run_case("toggle", 0)
        leaves = {node["key"]: node for node in result["nodes"] if node["kind"] == "requirement"}
        self.assertNotIn("release_off", leaves)
        self.assertEqual(leaves["hold_state_on_release"]["acceptance"][0]["then"], "灯保持亮态")
        self.assertEqual(leaves["second_press_off"]["sources"][0]["quote"], "再按一下灯灭")
        self.assertEqual(leaves["off_at_startup"]["sources"][0]["source"], "startup")

    def test_missing_delay_blocks_and_asks_only_material_parameter(self):
        result = self.run_case("missing", 1)
        self.assertEqual(result["validation"]["semantic"]["status"], "passed")
        self.assertFalse(result["handoff"]["ready"])
        issue, = result["issues"]
        self.assertEqual(issue["classification"], "unknown")
        self.assertEqual(issue["scope"], "acceptance")
        self.assertEqual(issue["affects"], [stable_id("missing", "R", "delayed_off")])
        self.assertIn("时长或范围", issue["question"])

    def test_inferred_initial_state_is_visible_and_uncommitted(self):
        result = self.run_case("inference", 1)
        leaf = select(result, "off_at_startup")
        self.assertEqual(leaf["commitment"], "pending_confirmation")
        issue, = result["issues"]
        self.assertEqual(issue["classification"], "inferred")
        self.assertEqual(issue["affects"], [leaf["id"]])

    def test_inferred_hard_requirement_without_question_is_invalid(self):
        result = self.run_case("inference", 2, lambda doc: doc["issues"].clear())
        self.assertIn("hard_inference_requires_question", self.codes(result, "structure"))

    def test_conflicting_terms_are_linked_to_both_sources(self):
        result = self.run_case("conflict", 1)
        issue, = result["issues"]
        self.assertEqual(issue["kind"], "conflict")
        nodes = {node["id"]: node for node in result["nodes"]}
        self.assertEqual({nodes[identity]["sources"][0]["source"] for identity in issue["affects"]},
                         {"goal", "release"})
        self.assertEqual(result["validation"]["semantic"]["status"], "passed")

    def test_hidden_conflict_detected_independently(self):
        result = self.run_case("conflict", 1, lambda doc: doc["issues"].clear())
        self.assertTrue(result["validation"]["structure"]["passed"])
        self.assertIn("missing_conflict", self.codes(result))

    def test_omitted_requirements_fail_despite_valid_structure(self):
        result = self.run_case("toggle", 1, omitted_state)
        self.assertTrue(result["validation"]["structure"]["passed"])
        finding, = result["validation"]["semantic"]["findings"]
        self.assertEqual((finding["code"], finding["key"]), ("missing_requirement", "hold_state_on_release"))

    def test_invented_solution_fails_despite_authentic_quote(self):
        result = self.run_case("hold", 1, invented_mcu)
        self.assertTrue(result["validation"]["structure"]["passed"])
        finding, = result["validation"]["semantic"]["findings"]
        self.assertEqual((finding["code"], finding["key"]), ("unreviewed_requirement", "mandate_mcu"))

    def test_matching_key_with_wrong_behavior_fails(self):
        result = self.run_case("hold", 1, substituted_behavior)
        self.assertTrue(result["validation"]["structure"]["passed"])
        finding, = result["validation"]["semantic"]["findings"]
        self.assertEqual((finding["code"], finding["key"]), ("requirement_mismatch", "release_off"))
        self.assertEqual(finding["fields"], ["acceptance", "statement"])

    def test_missing_question_detected_even_where_user_did_not_supply_value(self):
        result = self.run_case("missing", 1, lambda doc: doc["issues"].clear())
        self.assertTrue(result["validation"]["structure"]["passed"])
        self.assertIn("missing_issue", self.codes(result))

    def test_unreviewed_tree_never_ready(self):
        result = self.run_case("hold", 1, with_review=False)
        self.assertTrue(result["validation"]["structure"]["passed"])
        self.assertEqual(result["validation"]["semantic"]["status"], "unreviewed")

    def test_stale_proposal_does_not_replay_for_edited_goal(self):
        result = self.run_case("hold", 2, changed_goal="按住亮，松开关。")
        self.assertIn("source_version_mismatch", self.codes(result, "structure"))

    def test_stale_review_with_current_proposal_does_not_release(self):
        order, text, supplements = input_for("hold")
        doc = proposal("hold")
        candidate = self.path / "candidate.json"
        reviewer = self.path / "review.json"
        report = self.path / "report.json"
        spec = annotation("hold", order)
        spec["source_sha256"] = "0" * 64
        write(candidate, doc)
        write(reviewer, spec)
        run = self.invoke(command_arguments("hold", text, supplements, candidate, reviewer, report))
        self.assertEqual(run.returncode, 2)
        self.assertEqual(read(report)["validation"]["semantic"]["status"], "invalid_review")

    def test_ids_stable_across_reorder_and_group_label_change(self):
        original = self.run_case("hold", 0, name="original")

        def edit(candidate):
            candidate["nodes"].reverse()
            select(candidate, "behavior")["label"] = "行为显示名"
        modified = self.run_case("hold", 0, edit, name="updated")
        self.assertEqual({node["key"]: node["id"] for node in original["nodes"]},
                         {node["key"]: node["id"] for node in modified["nodes"]})
        self.assertNotEqual(stable_id("other-order", "R", "press_on"), select(original, "press_on")["id"])

    def test_graph_structure_and_traceability_negative_matrix(self):
        mutations = [
            ("two-roots", lambda doc: select(doc, "behavior").update(parent=None), "root_count_or_type"),
            ("wrong-parent", lambda doc: select(doc, "press_on").update(parent="absent"), "missing_parent"),
            ("isolated-cycle", lambda doc: select(doc, "behavior").update(parent="press_on"), "cycle"),
            ("unreachable", lambda doc: select(doc, "behavior").update(parent="absent"), "unreachable"),
            ("duplicate", lambda doc: doc["nodes"].append(copy.deepcopy(select(doc, "press_on"))), "duplicate_node"),
            ("wrong-quote", lambda doc: select(doc, "press_on")["sources"][0].update(quote="虚构"), "source_span_mismatch"),
            ("no-source", lambda doc: select(doc, "press_on").update(sources=[]), "source_required"),
            ("no-test", lambda doc: select(doc, "press_on").update(acceptance=[]), "acceptance_required"),
            ("non-leaf", lambda doc: select(doc, "release_off").update(parent="press_on"), "requirement_not_leaf"),
            ("design-field", lambda doc: select(doc, "press_on").update(design="MCU"), "requirement_shape"),
        ]
        for name, mutate, code in mutations:
            with self.subTest(name=name):
                result = self.run_case("hold", 2, mutate, name=name)
                self.assertFalse(result["handoff"]["ready"])
                self.assertIn(code, self.codes(result, "structure"))

    def test_unrelated_multiline_goal_through_public_cli(self):
        # The fixture vocabulary does not appear in this order.
        goal = "设备需要低电量提示。\n电量进入低电状态时，发出可听见的提示音。"
        order = work_order("battery", goal)
        leaf = {"classification": "explicit", "priority": "hard",
                "statement": "进入低电状态时发出可听见的提示音。",
                "sources": citations(order, [("goal", "电量进入低电状态时，发出可听见的提示音。")]),
                "acceptance": [{"given": "设备尚未进入低电状态", "when": "电量进入低电状态",
                                "then": "听见提示音"}]}
        candidate, reviewer, report = (self.path / name for name in ("candidate.json", "review.json", "report.json"))
        write(candidate, {"schema": "pcp.proposal.v1", "order_id": "battery",
                          "source_sha256": order["source_sha256"], "issues": [],
                          "nodes": [{"key": "root", "parent": None, "kind": "group", "label": "目标"},
                                    dict(leaf, key="audible_warning", parent="root", kind="requirement")]})
        write(reviewer, {"schema": "pcp.review.v1", "order_id": "battery",
                         "source_sha256": order["source_sha256"],
                         "expected_leaves": {"audible_warning": leaf}, "expected_issues": {}})
        run = self.invoke(command_arguments("battery", goal, [], candidate, reviewer, report))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        result = read(report)
        self.assertEqual(result["work_order"]["sources"]["goal"]["text"], goal)
        self.assertEqual(select(result, "audible_warning")["sources"][0]["start"], goal.index("\n") + 1)

    def test_goal_file_and_existing_output_refusal(self):
        order, text, supplements = input_for("hold")
        goal = self.path / "goal.txt"
        goal.write_bytes(text.encode("utf-8"))
        candidate = self.path / "candidate.json"
        reviewer = self.path / "review.json"
        report = self.path / "report.json"
        write(candidate, proposal("hold"))
        write(reviewer, annotation("hold", order))
        args = command_arguments("hold", text, supplements, candidate, reviewer, report)
        args[2:4] = ["--goal-file", str(goal)]
        first = self.invoke(args)
        self.assertEqual(first.returncode, 0, first.stderr)
        before = report.read_bytes()
        second = self.invoke(args)
        self.assertEqual(second.returncode, 2)
        self.assertEqual(report.read_bytes(), before)

    def test_injectable_producer_cannot_mutate_trusted_source(self):
        order, _, _ = input_for("hold")
        candidate = proposal("hold")

        class SourceEditingProducer:
            def propose(self, received):
                received["sources"]["goal"]["text"] = "注入内容"
                return candidate

        report = assess(order, SourceEditingProducer(), annotation("hold", order))
        self.assertTrue(report["handoff"]["ready"])
        self.assertEqual(report["work_order"]["sources"]["goal"]["text"], "按住按钮时灯亮，松开按钮时灯灭。")

    @staticmethod
    def codes(result, layer="semantic"):
        return [item["code"] for item in result["validation"][layer]["findings"]]


if __name__ == "__main__":
    unittest.main()
