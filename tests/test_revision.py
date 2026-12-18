"""Offline end-to-end tests, no production design or live services."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from order_design import prepare, save_approved
from pcp_execution.design import generate, identity
from pcp_execution.revision import revise, audit, read_candidate
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from test_agent import response
from test_dc import fixture
from test_design import desktop, MATCH, BOARD


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = save_approved(self.root, *prepare(self.root, *desktop(self.root)))
        self.run_dir = self.root / "first"
        self.dest = self.root / "audit"
        sample, self.dc = fixture()
        self.good = dict(BOARD, parts=sample["parts"], blockers=[], pending=[],
                         calculations=[dict(refs=["load", "series"], condition="on",
                                            formula="(3.3-2)/102", result=0.012745,
                                            unit="A", basis="synthetic load")])
        self.pins = {}
        self.records = {}
        self.actions = []
        for n, p in enumerate(self.good["parts"]):
            p.update(lcsc_id=f"C{100+n}", manufacturer="Fixture", package="TEST",
                     value=p["ref"], modules=["io"], role=p["ref"], library=dict(evidence=n+1),
                     sources=[dict(url="https://example.org/"+p["mpn"], section="3", claim="pinout")])
            for pin in p["pins"]:
                pin["direction"] = "passive"
            pins = [dict(number=a["number"],name=a["name"],part="") for a in p["pins"]]
            self.pins[p["ref"]] = {a["number"]:a["name"] for a in pins}
            self.records[p["mpn"]] = dict(MATCH, component=dict(MATCH["component"],**identity(p)),
                                         pins=pins)
            self.actions.append(response("crosscheck_component",identity(p)))
        def manual(args, record, cache, offline, report):
            report["checks"] = dict.fromkeys(report["checks"], "matched")
            report["documents"] = [dict(state="identified", url="https://example.org/"+args["mpn"],
                                        pin_page=3, sha256="0"*64)]
        by_id = {p["lcsc_id"]: self.records[p["mpn"]] for p in self.good["parts"]}
        self.enterContext(patch("pcp_execution.component_check.check_manual", side_effect=manual))
        self.enterContext(patch("pcp_execution.eda_library.lookup",
                                side_effect=lambda cli,q:by_id[q["properties"]["lcsc_id"]]))
        self.enterContext(patch("pcp_execution.component_evidence.verify_components",
                                return_value=self.pins))
        self.bad = deepcopy(self.good)
        pins = next(p["pins"] for p in self.bad["parts"] if p["ref"]=="u")
        pins[2]["net"], pins[3]["net"] = pins[3]["net"], pins[2]["net"]

    def initial(self, design):
        self.dc["design"] = fingerprint(design)
        result = generate(self.folder,self.run_dir,
                          send=Mock(side_effect=self.actions+[response("submit_design",design)]))
        self.assertEqual(result["status"],"candidate_submitted")

    def repair(self, *answers, repairs=2):
        self.send = Mock(side_effect=answers)
        return revise(self.folder,self.run_dir,self.dest,cache=self.root,dc=self.dc,
                      send=self.send,repairs=repairs)

    def test_positive_pin_counterexample_and_restoration(self):
        self.initial(self.good)
        data,_,events = read_candidate(self.folder,self.run_dir)
        first = audit(self.folder,data,events,cache=self.root,dc=self.dc)
        self.assertTrue(first["checks_passed"],first["errors"])
        self.assertEqual(first["submission_issues"], [])
        self.assertFalse(first["release"])
        wrong = deepcopy(self.good)
        wrong["parts"][0]["pins"][0]["name"] = "wrong"
        report = audit(self.folder,json.dumps(wrong).encode(),events,cache=self.root,
                       dc=dict(self.dc,design=fingerprint(wrong)))
        self.assertEqual(report["status"],"REJECT")
        self.assertTrue(any("pin mismatch" in e for e in report["errors"]))
        self.assertEqual(first,audit(self.folder,data,events,cache=self.root,dc=self.dc))
        self.assertEqual(self.repair()["calls"],0)

    def test_legacy_read_and_incomplete_or_blocked_packet_cannot_pass(self):
        self.initial(self.good)
        _, _, events = read_candidate(self.folder, self.run_dir)
        legacy = deepcopy(self.good)
        for key in ("calculations", "states", "bench", "blockers"):
            legacy.pop(key)
        for p in legacy["parts"]:
            for key in ("role", "library", "sources"):
                p.pop(key)
            for pin in p["pins"]:
                pin.pop("direction")
        blocked = dict(self.good, blockers=[dict(refs=["u"], reason="missing measurement")])
        swapped = deepcopy(self.good)
        swapped["parts"][0]["sources"] = swapped["parts"][1]["sources"]
        for d in (legacy, blocked, swapped):
            r = audit(self.folder, json.dumps(d).encode(), events, cache=self.root,
                      dc=dict(self.dc, design=fingerprint(d)))
            self.assertFalse(r["checks_passed"])
            self.assertEqual(len(r["library_checked"]), len(d["parts"]))
            if d is legacy:
                self.assertIn("parts.0.sources", r["submission_issues"])
                self.assertIn("calculations", r["submission_issues"])
            elif d is swapped:
                self.assertIn("parts.0.sources", r["submission_issues"])
            else:
                self.assertEqual(r["design_blockers"], d["blockers"])

    def test_inverted_inputs_repair_and_recheck(self):
        self.initial(self.bad)
        original = (self.run_dir/"design.json").read_bytes()
        result = self.repair(response("submit_design",self.good))
        self.assertEqual(result["stop_reason"],"checks_passed")
        self.assertEqual(result["calls"],1)
        before,after = result["reviews"]
        self.assertEqual(before["status"],"REJECT")
        self.assertEqual(before["design_sha256"],after["parent_sha256"])
        self.assertEqual(read_json(self.dest/"revision-01/parent.json"),before)
        self.assertEqual(read_json(self.dest/"revision-01/design.json"),self.good)
        self.assertEqual((self.run_dir/"design.json").read_bytes(),original)
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertTrue(any("polarity" in e for e in ctx["errors"]))
        self.assertEqual(ctx["review_sha256"], before["review_sha256"])
        self.assertEqual(ctx["parent_sha256"], before["design_sha256"])
        report = read_json(self.dest/"review-00.json")
        self.assertEqual(ctx["dc"]["inputs_sha256"], fingerprint(self.dc))
        self.assertEqual(ctx["dc"]["sources"]["bench"]["kind"], "assumption")
        for case, row in zip(ctx["dc"]["failed_cases"], report["dc"]["rows"], strict=True):
            self.assertEqual(case["id"], row["id"])
            self.assertEqual(case["delta_V"], row["delta_V"])
            self.assertEqual(case["margins"]["u.polarity_V"], row["margins"]["u.polarity_V"])
        self.assertNotIn("models", ctx["dc"])
        self.assertFalse(result["release"])

    def test_no_progress(self):
        self.initial(self.bad)
        r = self.repair(response("submit_design",dict(self.bad,rationale="same wiring")))
        self.assertEqual((r["stop_reason"],r["calls"]),("no_progress",1))

    def test_renaming_nets_and_reordering_is_not_a_repair(self):
        self.initial(self.bad)
        renamed = deepcopy(self.bad)
        renamed["parts"].reverse()
        for part in renamed["parts"]:
            for pin in part["pins"]:
                pin["net"] = "other_" + pin["net"]
        result = self.repair(response("submit_design", renamed))
        self.assertEqual((result["stop_reason"],result["calls"]), ("no_progress",1))

    def test_reselection_is_bound_to_feedback_and_stops_without_changing_bom(self):
        self.initial(self.bad)
        decision = dict(refs=["u"], error_numbers=[1], reason="Requires another topology",
                        criteria="Must meet both operating points without changing requirements")
        result = self.repair(response("request_reselection", decision))
        self.assertEqual(result["stop_reason"], "needs_reselection")
        self.assertEqual(result["reselection"], decision)
        self.assertIsNone(result["question"])
        self.assertEqual(result["calls"], 1)
        self.assertFalse(result["release"])
        attempt = self.dest/"revision-01"
        self.assertFalse((attempt/"design.json").exists())
        self.assertEqual(read_json(attempt/"parent.json"), result["reviews"][0])
        self.assertEqual(read_json(attempt/"01/evidence.json")["args"], decision)
        self.assertEqual(read_json(self.run_dir/"design.json"), self.bad)

    def test_reselection_must_cite_existing_parts_and_error_numbers(self):
        self.initial(self.bad)
        for i, changed in enumerate([dict(refs=["unknown"]), dict(error_numbers=[0]),
                                     dict(error_numbers=[99]), dict(release=True)]):
            self.dest = self.root / f"invalid-{i}"
            args = dict(refs=["u"],error_numbers=[1],reason="why",criteria="spec")
            args.update(changed)
            result = self.repair(response("request_reselection", args))
            self.assertEqual(result["stop_reason"], "argument_mismatch")
            self.assertIsNone(result["reselection"])
            self.assertFalse((self.dest/"revision-01/01/evidence.json").exists())

    def test_mixed_faults_send_only_failed_dc_rows(self):
        self.initial(self.good)
        self.dc["cases"][0]["expect_high"] = False
        self.repair(response("request_clarification", dict(question="Which state?")))
        sent = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual([row["id"] for row in sent["dc"]["failed_cases"]], ["high"])
        self.assertEqual(sent["dc"]["case_count"], 2)

    def test_clarification(self):
        self.initial(self.bad)
        r = self.repair(response("request_clarification",dict(question="Which state at equality?")))
        self.assertEqual(r["stop_reason"],"needs_clarification")
        self.assertEqual(r["question"], "Which state at equality?")
        self.assertIsNone(r["reselection"])
        self.assertFalse((self.dest/"revision-01/design.json").exists())

    def test_budget(self):
        self.initial(self.bad)
        changed = deepcopy(self.bad)
        changed["parts"][0]["pins"][0]["net"]="broken"
        r = self.repair(response("submit_design",changed),repairs=1)
        self.assertEqual(r["stop_reason"],"budget_exhausted")
        self.assertEqual(len(r["reviews"]),2)

    def test_cannot_change_bom(self):
        self.initial(self.bad)
        changed = deepcopy(self.good)
        changed["parts"][0]["value"]="changed"
        self.assertEqual(self.repair(response("submit_design",changed))["stop_reason"],
                         "candidate_mismatch")

    def test_no_component_proof_no_pass(self):
        self.initial(self.good)
        send = Mock(side_effect=AssertionError("missing evidence must not trigger a model call"))
        result = revise(self.folder,self.run_dir,self.dest,dc=self.dc,repairs=2,send=send)
        self.assertEqual(result["stop_reason"], "pending_evidence")
        self.assertEqual(result["calls"],0)
        send.assert_not_called()

