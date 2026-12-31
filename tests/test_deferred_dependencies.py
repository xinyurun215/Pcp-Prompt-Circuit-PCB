from copy import deepcopy
import unittest

from pcp_planning.deferred import defer_artifact_dependencies
from pcp_planning.service import dependency_batches, read_modules, validate_modules


class DeferredDependencies(unittest.TestCase):
    def setUp(self):
        self.assumption = dict(module="source", kind="assumption",
                               choice="器件保证值和误差界尚未提供，列为待核假设。",
                               reason="设计取证后独立核算")
        self.edge = dict(module="source", status="unresolved",
                         basis="需要该模块提供器件保证值与误差界；当前误差界尚未提供。")
        self.candidate = dict(modules=[
            dict(id="source", dependencies=[]),
            dict(id="consumer", dependencies=[self.edge])],
            decisions=[self.assumption], links=[])

    def sort(self, candidate):
        rows = [dict(m, kind="hardware", description=m["id"], requirement_ids=["r"],
                     provides=[], requires=[], acceptance=[dict(given="a", when="b", then="c")])
                for m in candidate["modules"]]
        blockers = []
        modules = read_modules(rows, blockers)
        edges = validate_modules(modules, {"r": True}, blockers)
        batches = dependency_batches(modules, edges, blockers) if not blockers else []
        return blockers, edges, batches

    def test_preserve_edge_assumptions_and_direction(self):
        original = deepcopy(self.candidate)
        result = defer_artifact_dependencies(self.candidate)
        self.assertEqual(self.candidate, original)
        edge = result["modules"][1]["dependencies"][0]
        self.assertEqual(edge, dict(self.edge, status="deferred", assumptions=[self.assumption]))
        blockers, edges, batches = self.sort(result)
        self.assertFalse(blockers)
        self.assertEqual(batches, [["source"], ["consumer"]])
        self.assertEqual(edges[0]["status"], "deferred")
        self.assertEqual(edges[0]["assumptions"], [self.assumption])
        self.assertEqual(defer_artifact_dependencies(result), result)

    def test_unknown_relation_interface_safety_and_choice_still_block(self):
        for basis in ("是否依赖该模块尚未确定", "需要该模块提供接口定义；接口兼容性尚未提供。",
                      "需要该模块提供安全数据；当前数据尚未提供。",
                      "需要该模块提供误差界；拓扑尚未选择，当前误差界尚未提供。",
                      "需要该模块提供误差界；需用户决定，当前误差界尚未提供。"):
            with self.subTest(basis=basis):
                self.edge["basis"] = basis
                self.assertEqual(self.sort(defer_artifact_dependencies(self.candidate))[0][0]["code"],
                                 "unresolved_dependency")

    def test_missing_foreign_or_irrelevant_assumption_cannot_clear_wait(self):
        for assumptions in ([], [dict(self.assumption, module="consumer")],
                            [dict(self.assumption, kind="design")],
                            [dict(self.assumption, choice="其它项目的测试计划尚未提供")]):
            self.candidate["decisions"] = assumptions
            self.assertEqual(defer_artifact_dependencies(self.candidate), self.candidate)
        self.candidate["decisions"] = [self.assumption]
        self.edge["module"] = "absent"
        self.assertEqual(self.sort(defer_artifact_dependencies(self.candidate))[0][0]["code"],
                         "unknown_dependency_module")

    def test_deferred_cycle_and_forged_status_still_block(self):
        result = defer_artifact_dependencies(self.candidate)
        result["modules"][0]["dependencies"] = [dict(module="consumer", status="confirmed", basis="needs output")]
        self.assertEqual(self.sort(result)[0][0]["code"], "dependency_cycle")
        result["modules"][0]["dependencies"] = []
        result["modules"][1]["dependencies"][0]["assumptions"] = []
        self.assertEqual(self.sort(result)[0][0]["code"], "module_shape")

    def test_interface_contract_and_original_status_are_preserved(self):
        result = defer_artifact_dependencies(self.candidate)
        self.assertEqual(self.sort(self.candidate)[0][0]["code"], "unresolved_dependency")
        self.assertEqual(result["decisions"], self.candidate["decisions"])
        self.candidate["modules"][0]["dependencies"] = [
            dict(module="consumer", status="confirmed", basis="known")]
        self.assertEqual(defer_artifact_dependencies(self.candidate)["modules"][0],
                         self.candidate["modules"][0])
        rows = [dict(m, kind="hardware", description=m["id"], requirement_ids=["r"],
                     provides=[], requires=[], acceptance=[dict(given="a", when="b", then="c")])
                for m in result["modules"]]
        rows[1]["requires"] = [dict(provider="source", interface="unknown")]
        blockers = []
        modules = read_modules(rows, blockers)
        validate_modules(modules, {"r": True}, blockers)
        self.assertEqual(blockers[0]["code"], "missing_required_interface")

    def test_malformed_proposals_remain_for_existing_validation(self):
        for candidate in ({}, {"modules": ["bad"], "decisions": []},
                          {"modules": [{"id": "source", "dependencies": [{}]}], "decisions": []}):
            self.assertEqual(defer_artifact_dependencies(candidate), candidate)
