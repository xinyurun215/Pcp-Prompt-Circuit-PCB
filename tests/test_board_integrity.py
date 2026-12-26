import json
import unittest
from math import pi

from pcp_execution.integrity import (controller_nets, copper_loss, differential_sections, geometry, microstrip,
                                     power_screen, stackup, crystal_screen)


STACK = dict(top_mm=.035, bottom_mm=.035, core_mm=1.51, er=4.5)


class IntegrityTests(unittest.TestCase):
    def test_power_roles_are_independent_of_labels_and_reject_crossed_nets(self):
        models = {"A7":dict(kind="ldo",pins={"5":"vin","4":"supply"}),
                  "Z3":dict(kind="mcu",pins={"21":"supply","1":"gnd"})}
        pads = {"A7.5":dict(net="A"),"A7.4":dict(net="B"),"Z3.21":dict(net="B"),"Z3.1":dict(net="C")}
        self.assertEqual(controller_nets(models,pads),dict(vin="A",supply="B",gnd="C"))
        for key in ("Z3.21","Z3.1"):
            with self.assertRaises(ValueError):
                controller_nets(models,pads | {key:dict(net="A")})

    def test_stack_uses_pcb_section_only(self):
        text = ('{"type":"DOCHEAD"}||{"docType":"FOOTPRINT"}|\n'
                '{"type":"LAYER_PHYS"}||{}|\n'
                '{"type":"DOCHEAD"}||{"docType":"PCB"}|\n')
        for key,t in [(1,1.4),(361,59),(2,1.3)]:
            text += ('{"type":"LAYER_PHYS","id":"[\\"LAYER_PHYS\\",%d]"}||'
                     '{"thickness":%s,"permittivity":4.4,"material":"FR4"}|\n') % (key,t)
        result = stackup(text)
        self.assertAlmostEqual(result["top_mm"],.03556)
        self.assertAlmostEqual(result["bottom_mm"],.03302)
        for bad in [text.replace("361","362"),text.replace("4.4","0"),text+text]:
            with self.assertRaises(ValueError):
                stackup(bad)

    def test_microstrip_is_a_reference_section_not_a_net_limit(self):
        self.assertAlmostEqual(microstrip(3,dict(STACK,core_mm=1.6,er=4.4)),50,delta=1)
        self.assertGreater(microstrip(.2,STACK),microstrip(.25,STACK))

    def test_inner_planes_use_adjacent_dielectrics_and_full_barrel(self):
        records = ['{"type":"DOCHEAD"}||{"docType":"PCB"}|']
        for i,(key,t) in enumerate([(1,1.4),(361,8),(15,.6),(362,41),(16,.6),(363,9),(2,1.4)]):
            head = json.dumps(dict(type="LAYER_PHYS",id=json.dumps(["LAYER_PHYS",key])),separators=(",",":"))
            records.append(head+"||"+json.dumps(dict(zIndex=i,thickness=t,permittivity=4.4))+"|")
        text = "\n".join(records)
        stack = stackup(text,4)
        self.assertAlmostEqual(stack["core_mm"],8*.0254)
        self.assertAlmostEqual(stack["bottom_reference"]["core_mm"],9*.0254)
        route = dict(lines=[["P",2,1,1,3,1,.3]],vias=[["P",1,1,.3,.6]])
        loss = copper_loss(route,"P",stack,.1,20,.02)
        self.assertAlmostEqual(loss["via_mohm"],.017241*62*.0254/(pi*.3*.02))
        measured = {"P":dict(length=2,off_plane=.1,interruptions=[])}
        row = geometry(route,{},"G",measured,stack)["P"]
        self.assertAlmostEqual(row["uncovered_mm"],.1)
        self.assertAlmostEqual(row["bottom_reference_ohm"][0]["ohm"],microstrip(.3,stack["bottom_reference"]))
        with self.assertRaisesRegex(ValueError,"stack"):
            stackup(text)
        with self.assertRaisesRegex(ValueError,"stack"):
            stackup("\n".join(records[:-1]),4)

    def test_differential_uses_edge_gap_and_removes_pad_landings(self):
        models = {"C":dict(kind="usb_sink",pins={"1":"dp","2":"dm"}),
                  "M":dict(kind="mcu",pins={"1":"dp","2":"dm"})}
        pads = {"C.1":dict(net="A"),"C.2":dict(net="B"),
                "M.1":dict(net="P",bounds=(2.5,.4,3.5,.6)),
                "M.2":dict(net="N",bounds=(2.5,-.1,3.5,.1))}
        roles = controller_nets(models,pads)
        self.assertEqual(roles,dict(dp="P",dm="N",dp_conn="A",dm_conn="B"))
        route = dict(lines=[["N",1,0,0,3,0,.3],["P",1,3,.5,0,.5,.3]])
        stack = dict(top_mm=.035,core_mm=.2104,er=4.4)
        section, = differential_sections(route,pads,roles,stack)
        self.assertAlmostEqual(section["gap_mm"],.2)
        self.assertAlmostEqual(section["length_mm"],2.5)
        self.assertAlmostEqual(section["estimated_ohm"],90.566,places=2)
        route["lines"][0][1] = 2
        with self.assertRaisesRegex(ValueError,"layer"):
            differential_sections(route,pads,roles,stack)

    def test_renamed_nets_and_gap_do_not_double_count_lower_tracks(self):
        pads = {"P.1":dict(net="RET",through=True,x=4,y=4)}
        route = dict(lines=[["CLK",1,0,1,3,1,.2],["OTHER",2,2,0,2,2,.2],["CLK",2,3,1,4,1,.2]],
                     vias=[["CLK",3,1,.3,.6]])
        measured = {"CLK":dict(length=4,off_plane=1.5,interruptions=[[1.75,1,2.25,1]]),
                    "OTHER":dict(length=2,off_plane=2,interruptions=[])}
        rows = geometry(route,pads,"RET",measured,STACK)
        self.assertEqual(rows["CLK"]["uncovered_top_mm"],.5)
        self.assertEqual(rows["CLK"]["crossings"][0]["net"],"OTHER")
        self.assertAlmostEqual(rows["CLK"]["transitions"][0]["nearest_ground_mm"],10**.5)
        self.assertEqual(rows["OTHER"]["reference_ohm"],[])
        self.assertEqual(geometry(dict(route,lines=route["lines"][::-1]),pads,"RET",measured,STACK),rows)

    def test_copper_units_layer_thickness_and_full_load(self):
        stack = dict(STACK,top_mm=.05,bottom_mm=.025)
        route = dict(lines=[["V",1,0,0,10,0,.2],["V",2,10,0,20,0,.2],["W",1,1,1,10,1,.1]],
                     vias=[["V",10,0,.3,.6]])
        loss = copper_loss(route,"V",stack,.1,20,.020)
        self.assertAlmostEqual(loss["trace_mohm"],.017241*3000)
        self.assertAlmostEqual(loss["via_mohm"],.017241*1.585/(pi*.3*.020))
        self.assertAlmostEqual(loss["drop_mV"],.1*(loss["trace_mohm"]+loss["via_mohm"]))
        self.assertGreater(copper_loss(route,"V",stack,.1,60,.020)["drop_mV"],loss["drop_mV"])
        self.assertEqual(copper_loss(route,"V",stack,0,20,.020)["drop_mV"],0)
        with self.assertRaises(ValueError):
            copper_loss(route,"V",stack,.1,20,0)

    def test_thermal_limit_and_estimated_loss_are_different_findings(self):
        reg = dict(output_V=3.3,dropout_V=1.3,iq_A=.01,max_A=.8,max_C=125,max_input_V=15)
        cpu = dict(min_V=2,max_V=3.6)
        c = dict(min_V=4.75,max_V=5.25,ambient_C=40,load_A=.06,theta_C_W=90)
        estimate = dict(drop_mV=2,external_A_at_10K=1)
        loss = dict(vin=estimate,supply=estimate,gnd=estimate)
        report = power_screen(reg,cpu,c,loss)
        self.assertAlmostEqual(report["headroom_mV"],146)
        self.assertAlmostEqual(report["junction_C"],55.255)
        self.assertFalse(report["violations"])
        limited = power_screen(reg,cpu,dict(c,min_V=4.601),loss)
        self.assertFalse(limited["violations"])
        self.assertIn("input_drop_budget",limited["warnings"])
        hot = power_screen(reg,cpu,dict(c,ambient_C=120,load_A=.81,min_V=4.5),loss)
        self.assertTrue({"ldo_temperature","ldo_current","ldo_dropout"} <= set(hot["violations"]))

    def test_crystal_stray_budget_uses_both_capacitor_corners(self):
        signal = dict(load_low_pF=11.55,load_high_pF=12.45,load_pF=12)
        result = crystal_screen(signal,dict(load_pF=12,frequency_Hz=8e6),dict(stray_pF=3,load_error_pF=.5))
        self.assertAlmostEqual(result["stray_min_pF"],2.95)
        self.assertAlmostEqual(result["stray_max_pF"],3.05)
        self.assertEqual(result["violations"],[])
        self.assertTrue(crystal_screen(signal,dict(load_pF=12,frequency_Hz=8e6),
                                       dict(stray_pF=3,load_error_pF=.3))["violations"])
