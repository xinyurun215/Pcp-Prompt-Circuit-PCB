from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from pcp_execution.controller import evaluate, topology
from pcp_execution.documents import sha
from pcp_requirements.order import fingerprint


def fixture(root):
    # Independent 12 MHz board with a two-pin supply, arbitrary IDs and net names.
    sources, models, parts = {}, {}, []
    def add(ref, kind, roles, value=None, **attrs):
        code = "C" + str(500 + len(parts))
        identity = dict(lcsc_id=code, manufacturer="Other", package="P", mpn="part-" + ref)
        pins = {str(i): role for i, role in enumerate(roles.split(), 1)}
        models[ref] = dict(code=code, kind=kind, pins=pins)
        parts.append(dict(ref=ref, **identity, value=value or identity["mpn"],
                          pins=[dict(number=i, name=i, net="wire_" + role) for i, role in pins.items()]))
        facts = dict(component=identity, kind=kind, attributes=attrs, url="https://example.org/"+code,
                     section="test pin table", pins=pins)
        raw = json.dumps(facts).encode()
        (root / (sha(raw)+".json")).write_bytes(raw)
        sources[code] = dict(component=identity, reference=sha(raw))
    add("chip","mcu","gnd supply reset boot xout xin tx rx swclk swdio", min_V=2, max_V=3.6, max_Hz=32000000)
    add("feed","supply","vin gnd")
    add("reg","ldo","supply gnd vin", output_V=3, max_input_V=8, dropout_V=0.4,
        max_A=.2, iq_A=.001, max_C=105, min_output_F=1e-6, output_type="ceramic")
    add("port","uart","rx tx gnd")
    add("probe","debug","swclk gnd swdio reset supply")
    add("clock","crystal","xout xin","12MHz", frequency_Hz=12000000, load_pF=11)
    add("bias","resistor","reset supply","4.7k",ohm=4700,W=.1)
    add("strap","resistor","gnd boot","10k",ohm=10000,W=.1)
    for ref,role,val,farads in [("near","supply","100nF",1e-7),("bulk","supply","1uF",1e-6),
                               ("start","reset","10nF",1e-8),("in","vin","1uF",1e-6),
                               ("left","xin","16pF",16e-12),("right","xout","16pF",16e-12)]:
        add(ref,"capacitor",role+" gnd",val,F=farads,V=10,tolerance=.05,technology="ceramic")
    d = dict(parts=parts)
    return d, dict(schema="pcp.controller.v1", design=fingerprint(d),models=models,sources=sources,
                   conditions=dict(min_V=4.5,max_V=5.5,load_A=.05,ambient_C=40,theta_C_W=80,
                       stray_pF=3,load_error_pF=1,clock_ratio=2,baud=57600,baud_error_pct=2,
                       max_reset_s=.01,bypass_F=[1e-7],assumptions=["thermal estimate"]))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d,self.cfg=fixture(self.root)

    def check(self):
        self.cfg["design"]=fingerprint(self.d)
        return evaluate(self.d,self.cfg,self.root)

    def attributes(self,ref,**changes):
        source=self.cfg["sources"][self.cfg["models"][ref]["code"]]
        doc=json.loads((self.root/(source["reference"]+".json")).read_bytes())
        doc["attributes"].update(changes)
        raw=json.dumps(doc).encode()
        source["reference"]=sha(raw)
        (self.root/(sha(raw)+".json")).write_bytes(raw)

    def test_pin_bypass_cannot_borrow_from_the_same_rail_or_reuse_one_cap(self):
        self.attributes("chip",pin_bypass_F={"2":[1e-7]})
        self.cfg["models"]["near"]["local_to"]="chip.2"
        self.assertEqual(self.check()["pin_bypass"]["chip.2"]["matched"],["near"])
        self.attributes("chip",pin_bypass_F={"2":[1e-7,1e-7]})
        self.assertEqual(self.check()["pin_bypass"]["chip.2"]["missing_F"],[1e-7])
        unrelated = self.cfg["sources"].pop(self.cfg["models"]["right"]["code"])
        partial = self.check()
        self.assertIn("right",partial["pending"])
        self.assertIn("chip.2 missing local bypass 1e-07 F",partial["errors"])
        self.cfg["sources"][self.cfg["models"]["right"]["code"]] = unrelated
        self.cfg["models"]["near"]["local_to"]="reg.1"
        self.assertTrue(self.check()["errors"])
        self.cfg["models"]["near"]["local_to"]="chip.3"
        with self.assertRaisesRegex(ValueError,"local"):
            self.check()

    def test_regulator_local_caps_under_bias_and_esr(self):
        self.attributes("reg",min_input_F=8e-7,min_output_F=8e-7,esr_ohm=[.01,.2])
        for ref,pin in [("bulk","1"),("in","3")]:
            self.cfg["models"][ref]["local_to"]="reg."+pin
        r=self.check()
        self.assertIn("stability",r["pending"])
        self.assertAlmostEqual(r["stability"]["supply"]["tolerance_floor_F"],.95e-6)
        limits=dict(min_F=8.5e-7,max_V=6,min_C=-10,max_C=65,esr_ohm=[.02,.1])
        for ref in ("bulk","in"):
            self.attributes(ref,operating=limits)
        self.assertEqual(self.check()["pending"],{})
        self.attributes("bulk",operating=dict(limits,min_F=6e-7))
        self.assertIn("ldo supply effective capacitance",self.check()["errors"])
        self.attributes("bulk",operating=dict(limits,esr_ohm=[.02,.25]))
        self.assertIn("ldo output ESR",self.check()["errors"])
        self.attributes("bulk",operating=dict(limits,max_V=2))
        self.assertIn("stability",self.check()["pending"])
        self.attributes("bulk",operating=dict(min_F=1e-6))
        self.assertIn("stability",self.check()["pending"])
        del self.cfg["models"]["bulk"]["local_to"]
        self.assertIn("ldo supply local capacitor",self.check()["errors"])

    def test_package_screen_keeps_unknown_thermal_conditions_pending(self):
        self.attributes("reg",ic_only_W=.12,rating_C=25,max_C=None,dropout_at_A=.04)
        self.cfg["conditions"]["theta_C_W"]=None
        result=self.check()
        self.assertAlmostEqual(result["power"]["ic_only_margin_W"],-.0105)
        self.assertIsNone(result["power"]["junction_C"])
        self.assertIsNone(result["power"]["dropout_margin_V"])
        self.assertIn("thermal",result["pending"])
        self.assertIn("dropout",result["pending"])
        from order_window import audit_text
        lines=audit_text(dict(status="HOLD",controller=result,library_checked=[],pending=[],
                              component_basis={},deferred_checks=[]))
        self.assertIn("结温 ℃=待核"," ".join(lines))
        self.assertIn("压差余量 V=待核"," ".join(lines))
        self.cfg["conditions"]["load_A"]=.02
        result=self.check()
        self.assertGreater(result["power"]["ic_only_margin_W"],0)
        self.assertIn("thermal",result["pending"])
        self.assertNotIn("dropout",result["pending"])

    def test_operating_point_and_order(self):
        r=self.check()
        self.assertEqual((r["errors"],r["pending"]),([],{}))
        self.assertAlmostEqual(r["power"]["dissipation_W"],.1305)
        self.assertAlmostEqual(r["signal"]["load_pF"],11)
        self.assertEqual(r["signal"]["divider"],417)
        self.d["parts"].reverse()
        for part in self.d["parts"]:
            part["pins"].reverse()
            for pin in part["pins"]:
                pin["net"]="renamed_"+pin["net"]
        again=self.check()
        self.assertEqual(again["signal"],r["signal"])
        self.assertFalse(again["errors"])

    def test_opens_and_short(self):
        for i,j in [(0,1),(2,1),(3,0),(4,0),(5,0),(6,0),(7,0)]:
            with self.subTest(i=i):
                pin=self.d["parts"][i]["pins"][j]
                old=pin["net"]
                pin["net"]="wire_gnd" if old!="wire_gnd" else "split"
                self.assertTrue(self.check()["errors"])
                pin["net"]=old

    def test_limits(self):
        for k,v in [("min_V",3.1),("load_A",.25),("theta_C_W",1000),("stray_pF",7),
                    ("clock_ratio",3),("baud",9000000),("max_reset_s",1e-6)]:
            with self.subTest(k=k):
                saved=deepcopy(self.cfg)
                self.cfg["conditions"][k]=v
                self.assertTrue(self.check()["errors"])
                self.cfg=saved

    def test_passive_value_accepts_only_its_own_package_suffix(self):
        parts = {p["ref"]:p for p in self.d["parts"]}
        parts["near"]["value"] = "100 nF/10V P"
        parts["bias"]["value"] = "4.7 kΩ P"
        self.assertFalse(self.check()["errors"])
        parts["near"]["value"] = "100 nF/16V P"
        self.assertIn("near voltage rating mismatch",self.check()["errors"])
        parts["near"]["value"] = "100 nF OTHER"
        with self.assertRaisesRegex(ValueError,"invalid value"):
            self.check()

    def test_nonpolar_reversal_and_crystal_tolerance(self):
        for i in (5,6,8):
            a,b=self.d["parts"][i]["pins"]
            a["net"],b["net"]=b["net"],a["net"]
        self.assertFalse(self.check()["errors"])
        self.cfg["conditions"]["load_error_pF"]=.3
        self.assertIn("crystal load",self.check()["errors"])

    def test_four_contact_debug_and_grounded_crystal(self):
        models = self.cfg["models"]
        parts = {p["ref"]:p for p in self.d["parts"]}
        def replace_pins(ref, roles):
            model = models[ref]
            pins = model["pins"] = {str(i):role for i,role in enumerate(roles.split(),1)}
            parts[ref]["pins"] = [dict(number=n,name=n,net="wire_"+r) for n,r in pins.items()]
            source = self.cfg["sources"][model["code"]]
            doc = json.loads((self.root/(source["reference"]+".json")).read_bytes())
            raw = json.dumps(doc | {"pins":pins}).encode()
            source["reference"] = sha(raw)
            (self.root/(source["reference"]+".json")).write_bytes(raw)

        replace_pins("probe","gnd swclk supply swdio")
        replace_pins("clock","gnd xin gnd xout")
        r = self.check()
        self.assertEqual((r["errors"],r["pending"]),([],{}))
        self.assertAlmostEqual(r["signal"]["load_pF"],11)
        for ref in ("probe","clock"):
            for pin in parts[ref]["pins"]:
                with self.subTest(ref=ref,pin=pin["number"]):
                    old = pin["net"]
                    pin["net"] = "open"
                    self.assertTrue(self.check()["errors"])
                    pin["net"] = old
        a,b,c,d = parts["clock"]["pins"]
        a["net"],b["net"] = b["net"],a["net"]
        self.assertTrue(self.check()["errors"])
        a["net"],b["net"] = b["net"],a["net"]
        b["net"],d["net"] = d["net"],b["net"]
        self.assertFalse(self.check()["errors"])
        for ref,roles in [("probe","supply swdio swclk reset"),("probe","gnd swclk supply swdio nc"),
                          ("clock","xin gnd xout nc"),("clock","gnd xin xout")]:
            with self.subTest(roles=roles):
                bad = deepcopy(models)
                bad[ref]["pins"] = {str(i):r for i,r in enumerate(roles.split(),1)}
                altered = deepcopy(parts)
                altered[ref]["pins"] = [dict(number=n,net="wire_"+r) for n,r in bad[ref]["pins"].items()]
                with self.assertRaisesRegex(ValueError,ref):
                    topology(altered,bad,{},[])

    def test_supply_short_does_not_reverse_a_correct_capacitor(self):
        entry=self.cfg["sources"]["C509"]
        ref=json.loads((self.root/(entry["reference"]+".json")).read_bytes())
        ref["attributes"].update(technology="tantalum",positive="1")
        data=json.dumps(ref).encode()
        entry["reference"]=sha(data)
        (self.root/(sha(data)+".json")).write_bytes(data)
        self.d["parts"][0]["pins"][0]["net"]="wire_supply"
        errors=self.check()["errors"]
        self.assertTrue(any(e.startswith("short") for e in errors))
        self.assertFalse(any("reversed" in e for e in errors))

    def test_usb_inrush_is_pending_and_swapped_signal_is_rejected(self):
        def update(ref,kind,roles,**attrs):
            part=next(p for p in self.d["parts"] if p["ref"]==ref)
            spec=self.cfg["models"][ref]
            spec.update(kind=kind,pins={str(i):k for i,k in enumerate(roles.split(),1)})
            part["pins"]=[dict(number=n,name=n,net="wire_"+k) for n,k in spec["pins"].items()]
            source=self.cfg["sources"][spec["code"]]
            doc=dict(component=source["component"],kind=kind,pins=spec["pins"],attributes=attrs,
                     url="https://example.org/device",section="pinout")
            raw=json.dumps(doc).encode()
            source["reference"]=sha(raw)
            (self.root/(sha(raw)+".json")).write_bytes(raw)
            return part

        update("feed","usb_sink","vin gnd cc1 cc2",max_A=1,max_input_V=12)
        update("in","capacitor","vin gnd",F=1e-5,V=10,tolerance=.1,technology="ceramic")["value"]="10uF"
        for cc in ("cc1","cc2"):
            self.d["parts"].append(dict(ref=cc,lcsc_id="C"+cc[-1],manufacturer="Other",mpn=cc,package="P",value="5.1k"))
            self.cfg["models"][cc]=dict(code="C"+cc[-1])
            self.cfg["sources"]["C"+cc[-1]]=dict(component=dict(lcsc_id="C"+cc[-1],manufacturer="Other",mpn=cc,package="P"))
            update(cc,"resistor",cc+" gnd",ohm=5100,W=.1)
        r=self.check()
        self.assertEqual(list(r["pending"]),["inrush"])
        self.assertFalse(r["errors"])
        self.assertAlmostEqual(r["usb_input"]["margin_F"],-1e-6)
        self.assertAlmostEqual(r["usb_input"]["downstream_nominal_F"],1.1e-6)
        self.assertEqual(r["usb_input"]["inrush_test"], "NOT_TESTED")
        update("in","capacitor","vin gnd",F=8e-6,V=10,tolerance=.25,technology="ceramic")["value"]="8uF"
        boundary=self.check()
        self.assertFalse(boundary["pending"])
        self.assertAlmostEqual(boundary["usb_input"]["margin_F"],0)
        self.assertEqual(boundary["usb_input"]["inrush_test"],"NOT_TESTED")
        self.d["parts"][-1]["pins"][0]["net"]="wire_cc1"
        self.assertTrue(self.check()["errors"])

    def test_missing_evidence_cannot_mask_fault_or_pass(self):
        self.cfg["sources"].pop("C502")
        self.d["parts"][3]["pins"][0]["net"]="wire_tx"
        r=self.check()
        self.assertTrue(r["pending"])
        self.assertTrue(r["errors"])

    def test_usb_fs_internal_clock_both_orientations_and_flow_through_protection(self):
        def change(ref,kind,roles,**attrs):
            p=next(p for p in self.d["parts"] if p["ref"]==ref)
            pins={str(i):r for i,r in enumerate(roles.split(),1)}
            p["pins"]=[dict(number=i,name=i,net="wire_"+r) for i,r in pins.items()]
            m=self.cfg["models"][ref]
            m.update(pins=pins,kind=kind)
            source=self.cfg["sources"][m["code"]]
            raw=json.dumps(dict(component=source["component"],pins=pins,kind=kind,attributes=attrs,
                                url="https://example.org/"+ref,section="pins")).encode()
            (self.root/(sha(raw)+".json")).write_bytes(raw)
            source["reference"]=sha(raw)
            return p["pins"]
        self.cfg["conditions"].update(usb_clock="hsi48_crs",baud=115200)
        chip=change("chip","mcu","gnd supply reset boot dm dp tx rx swclk swdio",
                    min_V=2,max_V=3.6,max_Hz=48e6,hsi48_Hz=48e6,usb_fs_Mbps=12,usb_min_V=3,usb_max_V=3.6)
        port=change("feed","usb_sink","vin gnd cc1 cc2 dp dm dp dm",max_input_V=12,max_A=1)
        esd=change("clock","usb_esd","dm gnd dp dp vin dm",max_input_V=5.5,max_pF=3.5)
        for ref,cc in [("left","cc1"),("right","cc2")]:
            change(ref,"resistor",cc+" gnd",ohm=5100,W=.1)
            next(p for p in self.d["parts"] if p["ref"]==ref)["value"]="5.1k"
        for pin in port[4:]+[esd[0],esd[2]]:
            pin["net"]+="_port"
        result=self.check()
        self.assertEqual((result["errors"],result["pending"]),([],{}))
        self.assertEqual(result["signal"]["divider"],417)
        self.assertEqual(result["usb_fs"]["impedance"],"NOT_ROUTED")
        for group,a,b in [(chip,4,5),(port,6,7),(esd,0,2),(esd,1,4)]:
            group[a]["net"],group[b]["net"]=group[b]["net"],group[a]["net"]
            self.assertTrue(self.check()["errors"])
            group[a]["net"],group[b]["net"]=group[b]["net"],group[a]["net"]
        port[4]["net"]="wire_dp"
        self.assertIn("feed split USB contacts dp",self.check()["errors"])
        port[4]["net"]="wire_dp_port"
        self.cfg["conditions"]["max_V"]=5.6
        self.assertIn("USB protection voltage",self.check()["errors"])
        self.cfg["conditions"]["max_V"]=5.5
        source=self.cfg["sources"][self.cfg["models"]["chip"]["code"]]
        ref=json.loads((self.root/(source["reference"]+".json")).read_bytes())
        for attr,value,issue in [("hsi48_Hz",24e6,"USB FS clock or speed"),
                                 ("usb_min_V",3.1,"USB transceiver supply")]:
            raw=json.dumps(dict(ref,attributes=ref["attributes"]|{attr:value})).encode()
            (self.root/(sha(raw)+".json")).write_bytes(raw)
            source["reference"]=sha(raw)
            self.assertIn(issue,self.check()["errors"])
        del ref["attributes"]["usb_fs_Mbps"]
        raw=json.dumps(ref).encode()
        (self.root/(sha(raw)+".json")).write_bytes(raw)
        source["reference"]=sha(raw)
        self.assertIn("chip",self.check()["pending"])
        self.cfg["conditions"].pop("usb_clock")
        with self.assertRaises(ValueError):
            self.check()

    def test_wrong_part_value_and_stale_sources(self):
        self.d["parts"][6]["value"]="10k"
        self.assertTrue(self.check()["errors"])
        self.d["parts"][6]["value"]="4.7k"
        self.cfg["sources"]["C501"]=self.cfg["sources"]["C500"]
        self.assertTrue(self.check()["pending"])
        for file in self.root.glob("*.json"):
            file.write_bytes(b"{}")
        self.assertTrue(self.check()["pending"])

    def test_invalid_conditions_and_stale_design(self):
        self.cfg["design"]="wrong"
        with self.assertRaises(ValueError):
            evaluate(self.d,self.cfg,self.root)
        self.cfg["conditions"]["stray_pF"]=float("nan")
        with self.assertRaises(ValueError):
            self.check()
    def test_audit_and_repair_use_approved_plan_and_recheck(self):
        from unittest.mock import Mock, patch
        from order_design import prepare, save_approved
        from order_window import audit_text
        from pcp_execution.design import generate, identity
        from pcp_execution.revision import audit, revise, read_candidate
        from pcp_planning.__main__ import read_json
        from test_agent import response
        from test_design import desktop, BOARD, MATCH

        folder = save_approved(self.root,*prepare(self.root,*desktop(self.root)))
        self.cfg["plan_sha256"] = fingerprint(read_json(folder/"plan.json"))
        records, requests = {}, []
        good = dict(BOARD,parts=self.d["parts"],calculations=[dict(BOARD["calculations"][0],refs=["reg"])],
                    blockers=[dict(kind="manual",refs=[a["ref"] for a in self.d["parts"]],reason="verify"),
                              dict(kind="bench",refs=["clock"],reason="measure startup")])
        for i,p in enumerate(good["parts"],1):
            p.update(role=p["ref"],sources=[],modules=["io"],library=dict(evidence=i))
            for pin in p["pins"]:
                pin["direction"]="passive"
            records[p["mpn"]]=dict(MATCH,component=dict(MATCH["component"],**identity(p)),
                                    pins=[dict(name=b["name"],number=b["number"],part="") for b in p["pins"]])
            requests.append(response("lookup_eda_component",dict(keyword=p["mpn"])))
        bad=deepcopy(good)
        a,b,_=bad["parts"][3]["pins"]
        a["net"],b["net"]=b["net"],a["net"]
        run=self.root/"initial"
        with patch("pcp_execution.eda_library.lookup",side_effect=lambda cli,q:records[q["keyword"]]):
            generate(folder,run,send=Mock(side_effect=requests+[response("submit_design",bad)]))
        raw,_,events=read_candidate(folder,run)
        self.cfg["design"]=fingerprint(bad)
        out=self.root/"check"
        reply=Mock(return_value=response("submit_design",good))
        result=revise(folder,run,out,dc=self.cfg,source_dir=self.root,repairs=1,send=reply)
        self.assertEqual([r["status"] for r in result["reviews"]],["REJECT","DESIGN_PASS"])
        self.assertIn("controller",json.loads(reply.call_args.args[0]["messages"][1]["content"]))
        self.assertEqual((run/"design.json").read_bytes(),raw)
        report=read_json(out/"review-01.json")
        self.assertFalse(report["release"])
        self.assertIn("measure startup"," ".join(audit_text(report)))
        self.assertEqual(report["stages"]["physical"],"NOT_TESTED")
        self.cfg["plan_sha256"]="wrong"
        r=audit(folder,raw,events,dc=self.cfg,source_dir=self.root)
        self.assertEqual(r["status"],"HOLD")
        self.assertIn("binding",r["unsupported"])

    def test_snapshot_collection_pins_identity_and_rejects_tampering(self):
        from pcp_execution.controller import collect
        from test_catalog import page
        from unittest.mock import Mock
        root=self.root/"supplier"
        cap=self.d["parts"][-1]
        fetch=Mock(return_value=page(cap["lcsc_id"],cap["mpn"],"Other","P"))
        sources=collect([cap,cap],root,fetch)
        fetch.assert_called_once()
        self.assertEqual(sources[cap["lcsc_id"]]["catalog_sha256"],sha(fetch.return_value))
        self.assertIn("pending",collect([cap],self.root/"other",lambda url:page())[cap["lcsc_id"]])
