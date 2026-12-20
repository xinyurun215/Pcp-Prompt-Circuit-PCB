"""Offline replacement workflow, with no real device, account or EDA calls."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from pcp_execution.design import identity
from pcp_execution.reselection import reselect, selection_limits
from pcp_execution.revision import read_candidate
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from test_agent import response
import test_revision


class ReselectionTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_revision.RevisionTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.out = f.root / "replacement"
        self.new = deepcopy(f.good)
        u = self.u = next(p for p in self.new["parts"] if p["ref"] == "u")
        u.update(lcsc_id="C900", mpn="other", value="new comparator",
                 library=dict(evidence=len(f.actions)+1), sources=[])
        self.new["blockers"] = [dict(refs=["u"], reason="manual not verified")]
        record = deepcopy(f.records["test-u"])
        record["component"].update(identity(u))
        self.lookup = self.enterContext(patch("pcp_execution.eda_library.lookup", return_value=record))
        model = deepcopy(f.dc["models"]["u"])
        for value in model["params"].values():
            value[2] = "replacement"
        self.profiles = {"C900": dict(component=identity(u), model=model, value=u["value"],
            sources={"replacement": dict(kind="assumption", condition="Synthetic new component",
                                         supply_range_V=[3, 3.6])})}
        f.dc["models"]["u"]["params"]["offset_max"][0] = 0.6
        f.dc["cases"][1]["overrides"]["u"] = dict(offset_max=[0.7,"V","bench"])
        self.cross = response("lookup_eda_component", dict(keyword="other"))

    def start(self):
        f = self.f
        records = {r["component"]["lcsc_id"]: r for r in f.records.values()}
        self.lookup.side_effect = lambda cli, q: records[q["properties"]["lcsc_id"]]
        f.initial(f.good)
        f.repair(response("request_reselection", dict(refs=["u"], error_numbers=[1],
                 reason="offset too large", criteria="lower offset")))
        self.lookup.side_effect = None
        self.lookup.reset_mock()

    def play(self, *answers):
        self.send = Mock(side_effect=answers)
        f = self.f
        return reselect(f.folder, f.run_dir, f.dest, self.out, profiles=self.profiles, send=self.send)

    def screen(self):
        return response("evaluate_replacements", dict(parts=[self.u]))

    def test_full_reselection_recomputes_updated_board_and_preserves_parent(self):
        self.start()
        original = (self.f.run_dir/"design.json").read_bytes()
        result = self.play(self.cross, self.screen(), response("submit_design", self.new))
        self.assertEqual(result["stop_reason"], "pending_evidence")
        self.assertFalse(result["release"])
        self.assertEqual(result["calls"], 3)
        self.lookup.assert_called_once()
        data, _, _ = read_candidate(self.f.folder, self.out/"candidate")
        self.assertEqual(json.loads(data), self.new)
        r = read_json(self.out/"review.json")
        self.assertEqual(r["parent_sha256"], result["parent"]["design_sha256"])
        self.assertEqual(r["dc"]["inputs"]["design"], fingerprint(self.new))
        self.assertNotIn("u", r["dc"]["inputs"]["cases"][1]["overrides"])
        self.assertEqual(r["dc"]["inputs"]["models"]["u"], self.profiles["C900"]["model"])
        self.assertFalse(r["errors"])
        self.assertEqual((self.f.run_dir/"design.json").read_bytes(), original)
        calls = [c.args[0] for c in self.send.call_args_list]
        self.assertNotIn("submit_design", [t["function"]["name"] for t in calls[0]["tools"]])
        ctx = json.loads(calls[-1]["messages"][1]["content"])
        self.assertEqual(ctx["history"][-1]["result"]["state"], "screened")
        self.assertNotIn("remaining_calls", ctx)

    def test_wrong_pin_cannot_reach_submission(self):
        self.start()
        self.u["pins"][0]["number"] = "99"
        r = self.play(self.cross, self.screen())
        self.assertIn(r["stop_reason"], ("candidate_mismatch","invalid_wiring"))
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_original_library_entry_is_not_replacement_evidence(self):
        self.start()
        self.u["library"]["evidence"] = 1
        r = self.play(self.cross, self.screen())
        self.assertEqual(r["stop_reason"], "candidate_mismatch")
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_unlisted_position_cannot_be_replaced(self):
        self.start()
        self.u["ref"] = "switch"
        r = self.play(self.cross, self.screen())
        self.assertEqual(r["stop_reason"], "candidate_mismatch")

    def test_old_parameter_source_must_not_be_implicitly_inherited(self):
        self.start()
        self.profiles["C900"]["model"]["params"]["offset_max"][2] = "bench"
        r = self.play(self.cross, self.screen())
        self.assertEqual(r["stop_reason"], "missing_evidence")

    def test_replacement_override_reaches_recheck(self):
        self.start()
        self.profiles["C900"]["overrides"] = {"low": {"offset_max": [0.03, "V", "replacement"]}}
        self.play(self.cross, self.screen(), response("submit_design", self.new))
        r = read_json(self.out/"review.json")
        self.assertEqual(r["dc"]["inputs"]["cases"][1]["overrides"]["u"]["offset_max"][0],0.03)

    def test_revised_parent_is_bound_to_its_own_review(self):
        f = self.f
        self.start()
        f.dest = f.root/"second-audit"
        f.repair(response("submit_design", f.bad), response("request_reselection", dict(
            refs=["u"], error_numbers=[1], reason="cannot fix", criteria="replace")))
        r = self.play(response("stop_reselection", dict(reason="no compatible part")))
        self.assertEqual(r["parent"]["design_sha256"],
                         read_json(f.dest/"review-01.json")["design_sha256"])
        self.assertEqual(json.loads(self.send.call_args.args[0]["messages"][1]["content"])["parent"], f.bad)

    def test_changed_wiring_after_calculation_rejected(self):
        self.start()
        edited = deepcopy(self.new)
        edited["parts"][0]["pins"][0]["net"] = "unexpected"
        result = self.play(self.cross, self.screen(), response("submit_design", edited))
        self.assertEqual(result["stop_reason"], "candidate_mismatch")
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_missing_profile_cannot_reuse_parent_parameters(self):
        self.start()
        self.profiles = {}
        r = self.play(self.cross, self.screen(), response("stop_reselection",dict(reason="missing data")))
        self.assertEqual(r["stop_reason"], "reselection_blocked")
        self.assertEqual(r["blocker"], "missing data")
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["history"][-1]["result"]["state"], "missing_parameters")
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_failed_screen_cannot_enable_submission(self):
        self.start()
        self.profiles["C900"]["model"]["params"]["offset_max"][0] = 1
        r = self.play(self.cross, self.screen(), response("submit_design", self.new))
        self.assertEqual(r["stop_reason"], "tool_not_allowed")
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_missing_bias_coverage_cannot_enable_submission(self):
        self.start()
        del self.profiles["C900"]["model"]["params"]["input_bias_max"]
        r = self.play(self.cross, self.screen(), response("submit_design", self.new))
        self.assertEqual(r["stop_reason"], "tool_not_allowed")
        self.assertFalse((self.out/"candidate/design.json").exists())

    def test_mismatched_profile_is_blocked(self):
        self.start()
        self.profiles["C900"]["component"]["mpn"] = "foreign"
        result = self.play(self.cross, self.screen())
        self.assertEqual(result["stop_reason"], "candidate_mismatch")

    def test_tampered_decision_cannot_start(self):
        self.start()
        path = self.f.dest/"summary.json"
        data = read_json(path)
        data["reselection"]["refs"] = ["switch"]
        path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaises(ValueError):
            self.play()
        self.send.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_tampered_receipt_cannot_start(self):
        self.start()
        path = self.f.dest/"revision-01/01/response.json"
        data = read_json(path)
        data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{}"
        path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaises(ValueError):
            self.play()
        self.send.assert_not_called()

    def test_limits_use_closest_opposite_states(self):
        self.start()
        report = read_json(self.f.dest/"review-00.json")
        rows = report["dc"]["rows"]
        rows.append(dict(rows[0], id="closer", delta_V=0.0003))
        rows.append(dict(rows[1], id="edge", delta_V=0.0))
        result = selection_limits(report)
        self.assertAlmostEqual(result["offset_ceiling_V"], 0.00015)
        self.assertEqual(result["fixed_input_offset_ceiling_V"], 0.0)
        self.assertEqual(result["critical_cases"], ["closer","edge"])

    def test_limits_reserve_bias_in_both_directions(self):
        rows = [dict(id="on", delta_V=0.05, bias_error_V=0.01, expect_high=True, nodes_V={"p": 3}),
                dict(id="off", delta_V=-0.03, bias_error_V=0.02, expect_high=False, nodes_V={"p": 3})]
        limits = selection_limits(dict(dc=dict(rows=rows)))
        self.assertAlmostEqual(limits["fixed_input_offset_ceiling_V"], 0.01)
        self.assertAlmostEqual(limits["offset_ceiling_V"], 0.025)

