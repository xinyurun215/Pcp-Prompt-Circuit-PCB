"""Exercise the public revision runner on a different board and fake tool transport."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from order_design import prepare, save_approved
from pcp_execution.agent_runtime import encode
from pcp_execution.design import generate, identity
from pcp_execution.documents import sha
from pcp_execution.revision import read_candidate, revise
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from test_agent import response
from test_controller import fixture
from test_design import BOARD, MATCH, desktop


def match(part):
    return dict(MATCH, component=dict(MATCH["component"], **identity(part)),
                pins=[dict(name=p["name"], number=p["number"], part="") for p in part["pins"]])


class AutoRevisionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = save_approved(self.root, *prepare(self.root, *desktop(self.root)))
        self.run = self.folder/"parent"
        self.out = self.folder/"audit"
        self.evidence = self.root/"evidence"
        self.evidence.mkdir()
        self.profiles = self.root/"profiles"
        self.profiles.mkdir()
        board, self.dc = fixture(self.evidence)
        self.dc["plan_sha256"] = fingerprint(read_json(self.folder/"plan.json"))
        self.board = dict(BOARD, parts=board["parts"], calculations=[dict(BOARD["calculations"][0],refs=["reg"])],
                          blockers=[dict(kind="manual", refs=[p["ref"] for p in board["parts"]], reason="check")])
        self.records = {}
        actions = []
        for i,p in enumerate(self.board["parts"],1):
            p.update(role=p["ref"],sources=[],modules=["io"],library=dict(evidence=i))
            for pin in p["pins"]:
                pin["direction"]="passive"
            self.records[p["mpn"]] = match(p)
            actions.append(response("lookup_eda_component",dict(keyword=p["mpn"])))
        self.enterContext(patch("pcp_execution.eda_library.lookup",
                                side_effect=lambda cli,q:self.records[q["keyword"]]))
        generate(self.folder,self.run,send=Mock(side_effect=actions+[response("submit_design",self.board)]))
        self.dc["design"] = fingerprint(self.board)
        self.dc["conditions"]["theta_C_W"] = None
        self.rate("reg", dropout_at_A=.1, ic_only_W=.25, rating_C=40)
        self.stress = deepcopy(self.dc)
        self.stress["conditions"]["load_A"] = .15

    def rate(self, ref, **changes):
        source = self.dc["sources"][self.dc["models"][ref]["code"]]
        row = read_json(self.evidence/(source["reference"]+".json"))
        row["attributes"].update(changes)
        raw = encode(row)
        source["reference"] = sha(raw)
        (self.evidence/(sha(raw)+".json")).write_bytes(raw)
        return row

    def repair(self, *answers):
        self.send = Mock(side_effect=answers)
        return revise(self.folder,self.run,self.out,dc=self.dc,stress=self.stress,
                      profiles=self.profiles,source_dir=self.evidence,repairs=3,send=self.send)

    def replacement(self):
        updated = deepcopy(self.board)
        reg = updated["parts"][2]
        reg.update(mpn="next",lcsc_id="C900",value="next",library=dict(evidence=len(self.records)+1))
        reg["pins"][0]["net"],reg["pins"][2]["net"] = "wire_vin","wire_supply"
        self.records["next"] = match(reg)
        profile = self.rate("reg")
        profile.update(component=identity(reg),pins={"1":"vin","2":"gnd","3":"supply"})
        profile["attributes"].update(dropout_at_A=.2,ic_only_W=.6)
        raw = encode(profile)
        (self.profiles/(sha(raw)+".json")).write_bytes(raw)
        return response("lookup_eda_component",dict(keyword="next")),response("submit_design",updated)

    def test_pressure_only_trigger_rebind_and_replay(self):
        original = (self.run/"design.json").read_bytes()
        for spec in (self.dc,self.stress):
            spec["models"]["near"]["local_to"] = "reg.1"
        result = self.repair(*self.replacement())
        self.assertEqual((result["calls"],result["stop_reason"]),(2,"pending_evidence"))
        self.assertFalse(result["release"])
        self.assertEqual(original,(self.run/"design.json").read_bytes())
        dest = self.out/"revision-01"
        self.assertEqual(read_json(dest/"parent.json")["changes"]["replaced"],["reg"])
        self.assertEqual(read_json(dest/"parent.json")["design_sha256"],sha(original))
        self.assertEqual(len(read_candidate(self.folder,dest)[2]),15)
        for spec,name,prefix in [(self.dc,"parameters",""),(self.stress,"stress","stress-")]:
            bound = read_json(dest/(name+".json"))
            self.assertEqual(bound["conditions"],spec["conditions"])
            self.assertEqual(bound["models"]["near"]["local_to"],"reg.3")
            report = read_json(self.out/(prefix+"review-01.json"))
            self.assertEqual(report["controller"]["pending"].keys(),{"thermal"})
            self.assertEqual(report["status"],"HOLD")
            self.assertEqual(report["parent_sha256"],sha(original))
        replay = revise(self.folder,dest,self.root/"replay",dc=read_json(dest/"parameters.json"),
                        stress=read_json(dest/"stress.json"))
        self.assertEqual(replay["stop_reason"],"pending_evidence")
        self.assertEqual(read_json(self.root/"replay/stress-review-00.json")["controller"],
                         report["controller"])

    def test_replacing_the_only_output_capacitor_cannot_clear_review(self):
        self.rate("chip",pin_bypass_F={"2":[1e-7]})
        self.dc["models"]["bulk"]["local_to"]="chip.2"
        self.stress = deepcopy(self.dc)
        fixed = deepcopy(self.board)
        fixed["parts"].append(dict(fixed["parts"][8],ref="new"))
        fixed["blockers"][0]["refs"].append("new")
        fixed["parts"].pop(9)
        fixed["blockers"][0]["refs"].remove("bulk")
        result = self.repair(response("submit_design",fixed))
        self.assertEqual(result["stop_reason"],"no_progress")
        self.assertIn("ldo output capacitor", read_json(self.out/"review-01.json")["errors"])

    def test_add_and_remove_passives_against_pin_requirements(self):
        self.rate("chip",pin_bypass_F={"2":[1e-6]})
        self.dc["models"]["near"]["local_to"]="chip.2"
        self.dc["conditions"]["bypass_F"]=[1e-6]
        self.stress = deepcopy(self.dc)
        fixed = deepcopy(self.board)
        fixed["parts"].append(dict(fixed["parts"][9],ref="new"))
        fixed["blockers"][0]["refs"].append("new")
        fixed["parts"].pop(8)
        fixed["blockers"][0]["refs"].remove("near")
        result = self.repair(response("submit_design",fixed))
        self.assertEqual(result["stop_reason"],"pending_evidence")
        dest = self.out/"revision-01"
        delta = read_json(dest/"parent.json")["changes"]
        self.assertEqual((delta["added"],delta["removed"]),(["new"],["near"]))
        self.assertEqual(read_json(self.out/"review-01.json")["controller"]["pin_bypass"]["chip.2"]["matched"],["new"])

    def test_two_rounds_keep_lookup_and_immediate_parent(self):
        self.rate("chip",pin_bypass_F={"2":[1e-7]})
        self.stress["sources"] = deepcopy(self.dc["sources"])
        lookup, first = self.replacement()
        import json
        fixed = json.loads(first["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
        fixed["parts"].append(dict(fixed["parts"][8],ref="new"))
        fixed["blockers"][0]["refs"].append("new")
        result = self.repair(lookup,first,response("submit_design",fixed))
        self.assertEqual((result["calls"],len(result["reviews"])),(3,3))
        self.assertEqual(result["stop_reason"],"pending_evidence")
        child = self.out/"revision-02"
        self.assertEqual(read_json(child/"parent.json")["design_sha256"],
                         result["reviews"][1]["design_sha256"])
        self.assertEqual(read_candidate(self.folder,child)[2][-1]["args"],{"keyword":"next"})
        self.assertEqual(read_json(self.out/"stress-review-02.json")["errors"],[])

    def test_profile_cannot_change_output_voltage(self):
        actions = self.replacement()
        path, = self.profiles.glob("*.json")
        row = read_json(path)
        row["attributes"]["output_V"] = 3.3
        raw = encode(row)
        self.profiles = self.root/"wrong"
        self.profiles.mkdir()
        (self.profiles/(sha(raw)+".json")).write_bytes(raw)
        self.assertEqual(self.repair(*actions)["stop_reason"],"candidate_mismatch")
        self.assertFalse((self.out/"revision-01/design.json").exists())

    def test_unrelated_change_blocked(self):
        other = deepcopy(self.board)
        other["parts"][0]["value"] = "another MCU"
        result = self.repair(response("submit_design",other))
        self.assertEqual(result["stop_reason"],"candidate_mismatch")
        self.assertFalse((self.out/"revision-01/design.json").exists())

    def test_no_progress_stops(self):
        result = self.repair(response("submit_design",dict(self.board,rationale="renamed")))
        self.assertEqual((result["calls"],result["stop_reason"]),(1,"no_progress"))

    def test_stop_for_user(self):
        result = self.repair(response("request_clarification",dict(question="change voltage?")))
        self.assertEqual((result["question"],result["stop_reason"]),("change voltage?","needs_clarification"))
        self.assertEqual(result["calls"],1)

    def test_no_action_for_missing_thermal_measurement(self):
        self.stress = None
        self.assertEqual(self.repair()["stop_reason"],"pending_evidence")
        self.send.assert_not_called()

    def test_cannot_reuse_different_design(self):
        self.stress["design"] = "other"
        with self.assertRaisesRegex(ValueError,"stress binding"):
            self.repair()

    def test_missing_profile_never_inherits_ratings(self):
        actions = self.replacement()
        self.profiles = None
        result = self.repair(*actions)
        self.assertEqual(result["stop_reason"],"pending_evidence")
        report = read_json(self.out/"stress-review-01.json")
        self.assertEqual(report["status"],"HOLD")
        self.assertNotIn("controller",report)
