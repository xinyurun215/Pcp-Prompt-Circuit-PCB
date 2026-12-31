"""Offline end-to-end tests, no production design or live services."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from order_design import prepare, save_approved
from order_window import audit_text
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

    def test_unverified_plan_data_cannot_disappear_from_a_passing_draft(self):
        from pcp_execution.risk import assess_design

        self.initial(self.good)
        data, _, events = read_candidate(self.folder, self.run_dir)
        report = audit(self.folder, data, events, cache=self.root, dc=self.dc)
        self.assertEqual(report["status"], "DESIGN_PASS")
        report["pending_artifacts"] = [dict(prerequisite="io", status="deferred", basis="误差界待核")]
        assess_design(self.good, report)
        self.assertEqual(report["status"], "HOLD")
        self.assertFalse(report["checks_passed"])
        self.assertFalse(report["release"])

    def test_library_rated_passive_and_bench_followup_allow_design_only(self):
        top = next(p for p in self.good["parts"] if p["ref"] == "top")
        top.update(value="1kΩ", sources=[])
        self.pins.pop("top")
        self.good["blockers"] = [dict(refs=["top"], reason="manual unavailable"),
                                 dict(refs=["load"], kind="bench", reason="Measure brightness")]
        self.initial(self.good)
        raw, _, events = read_candidate(self.folder, self.run_dir)
        result = self.repair()
        self.assertEqual(result["stop_reason"], "checks_passed")
        r = read_json(self.dest/"review-00.json")
        self.assertEqual(r["status"], "DESIGN_PASS")
        self.assertFalse(r["release"])
        self.assertEqual(r["manual_pending"], ["top"])
        self.assertEqual(r["pending"], [])
        self.assertEqual(r["component_basis"]["top"], "library_rated")
        self.assertEqual(len(r["deferred_checks"]), 2)
        self.assertEqual(r["stages"], dict(design="DESIGN_PASS", engineering="NOT_REVIEWED",
                                            physical="NOT_TESTED"))
        self.assertEqual(result["calls"], 0)
        text = "\n".join(audit_text(r))
        self.assertIn("设计通过", text)
        self.assertIn("待实测 · load", text)
        self.assertIn("未授权写入", text)
        self.dc["models"]["top"]["params"]["power_max"][0] = 0.000001
        fault = audit(self.folder, raw, events, dc=self.dc, cache=self.root)
        self.assertEqual(fault["status"], "REJECT")
        self.assertIn("top.power_W", str(fault["errors"]))

    def test_wrong_value_and_crosscheck_conflict_cannot_be_waived(self):
        top = next(p for p in self.good["parts"] if p["ref"] == "top")
        top.update(value="10kΩ", sources=[])
        self.pins.pop("top")
        self.good["blockers"] = [dict(refs=["top"], kind="manual", reason="missing")]
        self.initial(self.good)
        raw, _, events = read_candidate(self.folder, self.run_dir)
        r = audit(self.folder, raw, events, dc=self.dc, cache=self.root)
        self.assertEqual(r["status"], "REJECT")
        self.assertIn("top resistance mismatch", r["errors"])
        top["value"] = "1kΩ"
        events[top["library"]["evidence"]-1]["result"]["state"] = "mismatch"
        r = audit(self.folder, json.dumps(self.good).encode(), events, cache=self.root,
                  dc=dict(self.dc, design=fingerprint(self.good)))
        self.assertEqual(r["status"], "REJECT")
        self.assertIn("top component evidence conflict", r["errors"])

    def test_host_reference_must_cover_the_same_active_part_and_overrides(self):
        u = next(p for p in self.good["parts"] if p["ref"] == "u")
        u["sources"] = []
        self.pins.pop("u")
        self.good["blockers"] = [dict(refs=["u"], kind="manual", reason="No manufacturer PDF")]
        self.initial(self.good)
        raw, _, events = read_candidate(self.folder, self.run_dir)
        def assess():
            return audit(self.folder, raw, events, cache=self.root, dc=self.dc)
        self.assertEqual(assess()["pending"], ["u"])
        self.dc["sources"]["supplier"] = dict(kind="reference", component=identity(u),
            url="https://example.org/catalogue", sha256="a"*64, page=1,
            condition="Reviewed distributor specification", supply_range_V=[3, 3.6])
        for param in self.dc["models"]["u"]["params"].values():
            param[2] = "supplier"
        approved = assess()
        self.assertEqual(approved["status"], "DESIGN_PASS")
        self.assertEqual(approved["component_basis"]["u"], "parameter_reference")
        self.dc["sources"]["low_only"] = dict(self.dc["sources"]["supplier"], supply_range_V=[2,3])
        self.dc["cases"][0]["overrides"] = dict(u=dict(low=[0.1,"V","low_only"]))
        self.assertEqual(assess()["dc_pending"][0]["parameter"], "u.low")
        self.dc["cases"][0]["overrides"] = dict(u=dict(offset_max=[0.01,"V","bench"]))
        self.assertEqual(assess()["status"], "HOLD")
        del self.dc["cases"][0]["overrides"]
        self.dc["sources"]["supplier"]["component"]["mpn"] = "different"
        self.assertEqual(assess()["status"], "REJECT")

    def test_capacitor_needs_nonpolar_pins_and_voltage_margin(self):
        from pcp_execution.risk import passive_rating
        part = dict(ref="bypass", value="100nF", pins=[dict(name="1"), dict(name="2")])
        model = dict(kind="capacitor", params=dict(voltage_max=[6.3,"V","bench"]))
        self.assertTrue(passive_rating(part, model, self.dc, []))
        for a, b in (("+","-"), ("A","K")):
            part["pins"] = [dict(name=a), dict(name=b)]
            self.assertFalse(passive_rating(part, model, self.dc, []))
        part["pins"] = [dict(name="1"), dict(name="2")]
        model["params"]["voltage_max"][0] = 0
        self.assertFalse(passive_rating(part, model, self.dc, []))

    def test_known_design_blocker_is_not_a_bench_warning(self):
        self.good["blockers"] = [dict(refs=["top"], kind="design", reason="manual unavailable")]
        self.initial(self.good)
        self.assertEqual(self.repair()["stop_reason"], "pending_evidence")
        report = read_json(self.dest/"review-00.json")
        self.assertEqual(report["design_blockers"], self.good["blockers"])
        self.assertFalse(report["deferred_checks"])

    def test_variable_sensor_and_unclassified_risks_still_block(self):
        bottom = next(p for p in self.good["parts"] if p["ref"] == "bottom")
        bottom.update(value="2kΩ", sources=[])
        self.pins.pop("bottom")
        self.good["blockers"] = [dict(refs=["bottom"], kind="manual", reason="missing")]
        self.initial(self.good)
        raw, _, events = read_candidate(self.folder, self.run_dir)
        result = audit(self.folder, raw, events, cache=self.root, dc=self.dc)
        self.assertEqual(result["pending"], ["bottom"])
        self.assertFalse(result["checks_passed"])
        self.assertFalse(audit(self.folder, raw, events, cache=self.root)["checks_passed"])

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

    def test_missing_input_evidence_stops_without_repair(self):
        self.initial(self.good)
        del self.dc["models"]["u"]["params"]["input_bias_max"]
        del self.dc["sources"]["bench"]["supply_range_V"]
        result = self.repair()
        self.assertEqual((result["stop_reason"], result["calls"]), ("pending_evidence", 0))
        report = read_json(self.dest/"review-00.json")
        self.assertFalse(report["checks_passed"])
        self.assertEqual(report["errors"], [])
        self.assertEqual({g["reason"] for g in report["dc_pending"]},
                         {"missing_input_bias_max", "missing_supply_range"})
        self.assertEqual([g["cases"] for g in report["dc_pending"]], [["high", "low"]]*2)

    def test_bias_error_and_uncovered_supply_reach_repair(self):
        self.initial(self.good)
        self.dc["models"]["u"]["params"]["input_bias_max"][0] = 0.0005
        self.dc["sources"]["bench"]["supply_range_V"] = [3.4, 3.6]
        self.repair(response("request_clarification", dict(question="Which supply?")))
        sent = json.loads(self.send.call_args.args[0]["messages"][1]["content"])["dc"]
        self.assertEqual(len(sent["pending"]), 2)
        self.assertEqual([row["id"] for row in sent["failed_cases"]], ["high"])
        row = sent["failed_cases"][0]
        self.assertAlmostEqual(row["input_error_V"], row["bias_error_V"] + 0.01)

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

    def test_evidence_revision_recovers_only_verified_tools_after_truncation(self):
        from pcp_execution.evidence_revision import revise_evidence
        self.initial(self.good)
        raw = (self.run_dir/"design.json").read_bytes()
        cut = response("submit_design", self.good)
        cut["choices"][0]["finish_reason"] = "length"
        partial = self.root/"partial"
        failed = revise_evidence(self.folder, self.run_dir, partial, self.dc, {}, send=Mock(return_value=cut))
        self.assertEqual(failed["status"], "blocked")
        self.assertFalse((partial/"candidate/design.json").exists())
        send = Mock(return_value=response("submit_design", self.good))
        result = revise_evidence(self.folder, self.run_dir, self.dest, self.dc, {}, send=send, resume=partial)
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual(result["reused"], len(self.actions))
        self.assertEqual(send.call_args.args[0]["max_tokens"], 98304)
        self.assertEqual((self.run_dir/"design.json").read_bytes(), raw)
        event = partial/"candidate/01/evidence.json"
        data = read_json(event)
        data["result"]["state"] = "mismatch"
        event.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "invalid_evidence"):
            revise_evidence(self.folder, self.run_dir, self.root/"wrong", self.dc, {}, send=send, resume=partial)
        send.assert_called_once()

    def test_reassessment_reopens_source_errors_only_and_rechecks_full_packet(self):
        from pcp_execution.evidence_revision import revise_evidence
        from pcp_execution.qualification import review_input
        self.initial(self.good)
        d = deepcopy(self.good)
        top = next(p for p in d["parts"] if p["ref"]=="top")
        link = "https://example.org/alternative"
        top["sources"][0]["url"] = link
        reply = response("submit_design", d)
        reply["usage"] = dict(prompt_tokens=10, completion_tokens=20, total_tokens=30)
        revise_evidence(self.folder, self.run_dir, self.dest, self.dc, {}, send=Mock(return_value=reply))
        run = self.dest/"candidate"
        self.assertFalse((run/"design.json").exists())
        with self.assertRaisesRegex(ValueError, "incomplete_submission"):
            review_input(self.folder, run)
        def lookup(component, pins):
            if component == identity(top):
                return dict(reviewed=dict(url=link, page=3))
        with patch("pcp_execution.catalog.lookup", side_effect=lookup):
            raw, _, _ = review_input(self.folder, run)
            self.assertEqual(raw, reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"].encode())
            path = self.dest/"parent.json"
            parent = read_json(path)
            parent["review_sha256"] = "other"
            path.write_text(json.dumps(parent),encoding="utf8")
            with self.assertRaisesRegex(ValueError, "invalid_parent"):
                review_input(self.folder, run)
        self.assertFalse((run/"design.json").exists())

