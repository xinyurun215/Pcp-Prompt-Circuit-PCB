"""Local changes use the verified parent and an isolated synthetic review."""
from copy import deepcopy
from unittest.mock import Mock
import json
import unittest

from pcp_execution.redesign import adapt_parameters, redesign, signature
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from test_agent import response
import test_revision


class RedesignTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_revision.RevisionTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.initial(f.bad)
        f.repair(response("request_reselection", dict(refs=["u"], error_numbers=[1],
                 reason="Change the comparator network", criteria="Check both states")))
        self.out = f.root / "redesign"

    def play(self, *answers, cache=None):
        self.send = Mock(side_effect=answers)
        f = self.f
        return redesign(f.folder, f.run_dir, f.dest, self.out, send=self.send, cache=cache)

    def proposal(self, design, trims=None):
        return response("propose_redesign", dict(design=design, trims=trims or []))

    def test_positive_controls_and_restore_use_independent_copies(self):
        original = (self.f.run_dir/"design.json").read_bytes()
        result = self.play(self.proposal(self.f.good), cache=self.f.root)
        self.assertEqual(result["stop_reason"], "redesign_reviewed")
        self.assertFalse(result["release"])
        self.assertEqual(result["mode"], "fixture")
        trial = self.out/"trial-01"
        report = read_json(trial/"review.json")
        self.assertEqual(report["parent_sha256"],result["parent"]["design_sha256"])
        self.assertTrue(report["checks_passed"])
        self.assertEqual(report["dc"]["inputs"]["design"],fingerprint(self.f.good))
        self.assertEqual(read_json(trial/"design.json"),self.f.good)
        self.assertEqual((self.f.run_dir/"design.json").read_bytes(),original)
        self.assertIn("u.polarity", str(read_json(trial/"swap.json")["errors"]))
        self.assertIn("library pin mismatch", str(read_json(trial/"wrong-pin.json")["errors"]))
        self.assertTrue(read_json(trial/"restored.json")["checks_passed"])
        self.assertTrue(result["controls_passed"])
        self.assertNotIn("remaining_calls", json.loads(self.send.call_args.args[0]["messages"][1]["content"]))

    def test_new_passive_is_derived_and_missing_proof_cannot_pass(self):
        d = deepcopy(self.f.good)
        extra = deepcopy(next(p for p in d["parts"] if p["ref"]=="top"))
        extra["ref"] = "extra"
        extra["pins"][1]["net"] = "n"
        d["parts"].append(extra)
        result = self.play(self.proposal(d))
        trial = self.out/"trial-01"
        report = read_json(trial/"review.json")
        self.assertEqual(report["dc"]["inputs"]["models"]["extra"],self.f.dc["models"]["top"])
        self.assertEqual(result["stop_reason"],"redesign_reviewed")
        self.assertFalse(report["checks_passed"])
        self.assertFalse(result["controls_passed"])
        self.assertFalse((trial/"swap.json").exists())

    def test_failed_change_is_returned_as_feedback(self):
        d = deepcopy(self.f.bad)
        next(p for p in d["parts"] if p["ref"]=="bias")["pins"][0]["net"]="disconnected"
        result = self.play(self.proposal(d), response("stop_redesign",dict(reason="no safe correction")))
        self.assertEqual(result["stop_reason"],"redesign_blocked")
        self.assertEqual(result["blocker"],"no safe correction")
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["last_review"]["status"],"REJECT")
        self.assertTrue(ctx["last_review"]["errors"])
        self.assertFalse(result["controls_passed"])

    def test_unchanged_connectivity_stops(self):
        result=self.play(self.proposal(dict(self.f.bad,rationale="no physical change")))
        self.assertEqual(result["stop_reason"], "no_progress")
        self.assertFalse((self.out/"trial-01/design.json").exists())

    def test_frozen_supply_or_unknown_component_never_enters_review(self):
        for i,ref in enumerate(("s","u")):
            d=deepcopy(self.f.good)
            p=next(p for p in d["parts"] if p["ref"]==ref)
            if ref=="s":
                p["pins"][0]["net"]="changed"
            else:
                p["mpn"]="different"
            self.out=self.f.root / f"bad-{i}"
            result=self.play(self.proposal(d), self.proposal(self.f.good))
            ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
            self.assertNotIn("decision", ctx)
            self.assertEqual(ctx["last_review"]["status"], "INCOMPLETE")
            self.assertIn(ref, ctx["last_review"]["invalid_refs"])
            self.assertEqual(len(result["reviews"]), 1)
            self.assertEqual(read_json(self.out/"trial-01/design.json"), self.f.good)

    def test_bad_evidence_is_returned_and_repeat_stops(self):
        d = deepcopy(self.f.good)
        d["parts"][0]["library"]["evidence"] = 999
        result = self.play(self.proposal(d), self.proposal(dict(d, rationale="rewrite")))
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertIn("parts.0.library", ctx["last_review"]["errors"])
        self.assertEqual(result["stop_reason"], "no_progress")
        self.assertFalse(result["reviews"])

    def test_trim_cannot_override_arbitrary_components(self):
        result = self.play(self.proposal(self.f.good,[dict(ref="u",fraction=0.2)]))
        self.assertEqual(result["stop_reason"],"invalid_arguments")

    def test_invalid_trim_schema_can_be_corrected_before_review(self):
        result = self.play(self.proposal(self.f.good, [dict(ref="u",fraction=1.1)]),
                           self.proposal(self.f.good))
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["last_review"]["errors"], ["trims.0.fraction"])
        self.assertEqual(len(result["reviews"]), 1)

    def test_new_passive_models_follow_stable_reference_order(self):
        design = deepcopy(self.f.good)
        top = next(p for p in design["parts"] if p["ref"] == "top")
        refs = ["extra-" + str(i) for i in range(9)]
        design["parts"].extend(dict(top, ref=r) for r in reversed(refs))
        params = adapt_parameters(self.f.good, design, self.f.dc, ({"io"}, set(), {"top"}), [])
        self.assertEqual(list(params["models"])[-len(refs):], refs)

    def test_trim_is_a_separate_assumption_without_rewriting_cases(self):
        source = deepcopy(self.f.dc)
        source["models"]["top"].update(kind="potentiometer", params=dict(fraction=[0.5,"1","original"]))
        before = deepcopy(source)
        design = self.f.good
        params = adapt_parameters(design, design, source, ({"io"}, set(), set()),
                                  [dict(ref="top", fraction=0.52)])
        self.assertEqual(source, before)
        self.assertEqual(params["cases"], before["cases"])
        value, unit, key = params["models"]["top"]["params"]["fraction"]
        self.assertEqual((value, unit, params["sources"][key]["kind"]), (0.52, "1", "assumption"))
        self.assertNotEqual(signature(design, source), signature(design, params))

    def test_no_live_transport_from_fixture(self):
        f=self.f
        with self.assertRaisesRegex(ValueError,"fixture_requires_replay"):
            redesign(f.folder,f.run_dir,f.dest,self.out)

