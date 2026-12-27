import json
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcp_execution.board_constraints import (connections, fab_limits, locator_gaps, order_limits,
                                             pair_geometry, placed_locators, propose, read_locators)
from pcp_execution.board_profile import BoardProfile
from pcp_execution.documents import sha
from pcp_execution.routing import obstacles, route, usb_escape
from pcp_requirements.order import work_order
from tests.test_controller import fixture


FAB = b"""Min. track width and spacing (1 oz) 1- and 2-layer: 0.11 / 0.12 mm
Multilayer: 0.09 / 0.10 mm Min. track width and spacing (2 oz)
Pad to track clearance (1oz) 0.13mm SMD pad to pad clearance (different nets) 0.15mm"""


class BoardConstraintsTests(unittest.TestCase):
    def test_mechanical_order_evidence_and_conflicts(self):
        goal = "双层板，板框 42 × 29 mm，板厚 1.2 mm，外层铜厚 1 oz。"
        notes = ("右边缘居中放置两针 5 V 电源输入座。以板框左下角为原点，向右为 X 正向、向上为 Y 正向。"
                 "在 (3, 4) mm 和 (3, 25) mm 各开一个直径 2.4 mm 的非金属化安装孔。")
        pending = {}
        limits = order_limits(work_order("new", goal, [("notes", notes)]), False, pending)
        self.assertEqual(pending, {})
        self.assertEqual(limits["supply_edge"]["value"], "right")
        self.assertEqual(limits["thickness_mm"]["value"], 1.2)
        self.assertEqual(limits["outer_copper_oz"]["value"], 1)
        self.assertEqual(limits["mounting_holes_mm"]["value"], [[3,4,2.4],[3,25,2.4]])
        self.assertIn(["notes", notes.split("。")[2]], limits["mounting_holes_mm"]["evidence"])
        for key, change in [("supply_edge","左边缘居中放置电源输入座。"),
                            ("thickness_mm","板厚 1.6 mm。"), ("outer_copper_oz","外层铜厚 2 oz。")]:
            pending = {}
            order_limits(work_order("new",goal+notes,[("change",change)]),False,pending)
            self.assertIn(key,pending)
        for old, new in [("左下角","左上角"), ("向上","向下"), ("非金属化","金属化"),
                         ("(3, 4)","(0.3, 4)"), ("(3, 25)","(4, 4)"), ("2.4 mm","2.4 mil")]:
            pending = {}
            order_limits(work_order("x",goal+notes.replace(old,new)),False,pending)
            self.assertIn("mounting_holes_mm",pending)
        pending = {}
        order_limits(work_order("x",goal.replace("1 oz","2 oz")+"电源输入座靠左上角。"),False,pending)
        self.assertIn("outer_copper_oz",pending)
        self.assertIn("supply_edge",pending)

    def test_board_holes_apply_to_fixed_parts_both_layers_and_vias(self):
        from tests.test_board_chain import fixture as board_fixture
        profile = BoardProfile([28,18],"RETURN",fixed={"X7":[6,6,0]},mounting_holes_mm=[[6,6,2]])
        self.assertNotEqual(profile.digest, BoardProfile([28,18],"RETURN",fixed=profile.fixed).digest)
        board = board_fixture(profile)
        report, _ = board.check({"X7":[6,6,0],"Z9":[18,9,0]})
        self.assertIn("mounting_hole:X7",report["violations"])
        self.assertFalse(board.fits("Z9",[6,6,0],{}))
        blocked, drill = obstacles({}, [], [], [], "PULSE", .2, profile)
        self.assertTrue(blocked[:,120,120].all())
        self.assertTrue(drill[150,120])
        self.assertFalse(drill[160,120])

    def test_native_locators_bind_to_the_reopened_footprint(self):
        records = [
            ("DOCHEAD", dict(docType="FOOTPRINT", uuid="local")),
            ("META", dict(source="catalog|lib")),
            ("PAD", dict(num="1", layerId=1, centerX=0, centerY=0, padAngle=0,
                         defaultPad=dict(padType="RECT", width=10, height=16))),
            ("FILL", dict(layerId=12, path=[["CIRCLE", 50, 10, 5]])),
        ]
        netlist = dict(components={"a": dict(props=dict(Designator="P7", Footprint="local"))})
        frozen = dict(devices={"P7": dict(footprint=dict(uuid="catalog", libraryUuid="lib"))})
        pad = dict(padNumber="1", layerIds=[1], bbox=dict(minX=-5, maxX=5, minY=-8, maxY=8))
        library = dict(geometry={"catalog": dict(pads=[pad])})

        def read(rows):
            source = "\n".join(json.dumps(dict(type=k, id=str(i)))+"||"+json.dumps(v)+"|"
                               for i, (k, v) in enumerate(rows))
            return read_locators(source, netlist, frozen, library)

        local = read(records)
        profile = BoardProfile([12, 10], None)
        holes = placed_locators(local, {"P7": [5, 3, 90]}, {}, profile)
        for value, expected in zip(holes[0], [4.746, 4.27, .127]):
            self.assertAlmostEqual(value, expected)
        with self.assertRaisesRegex(ValueError, "outline"):
            placed_locators(local, {"P7": [0, 0, 90]}, {}, profile)
        with self.assertRaisesRegex(ValueError, "pad"):
            placed_locators(local, {"P7": [5, 3, 90]}, {"U.1": dict(bounds=[4,4,5,5])}, profile)
        for i, change in [(0, dict(uuid="other")), (1, dict(source="wrong|lib")),
                          (2, dict(centerX=1)), (2, dict(layerId=12)),
                          (3, dict(path=[["SLOT", 0, 0, 1]])), (3, dict(path=[["CIRCLE", 0, 0, -1]]))]:
            altered = list(records)
            altered[i] = (records[i][0], records[i][1] | change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                read(altered)

    def test_locator_check_uses_copper_edges_on_both_layers(self):
        hole = [(5, 5, .3)]
        lines = [["V", 2, 2, 6, 8, 6, .2]]
        vias = [["G", 6, 5, .3, .6]]
        gaps = locator_gaps(hole, lines, vias, .3)
        self.assertAlmostEqual(gaps["track_mm"], .6)
        self.assertAlmostEqual(gaps["via_mm"], .4)
        with self.assertRaisesRegex(ValueError, "track"):
            locator_gaps(hole, [["+5V", 1, 2, 5, 8, 5, .3]], [], .3)
        with self.assertRaisesRegex(ValueError, "via"):
            locator_gaps(hole, [], [["G", 5.8, 5, .3, .6]], .3)

    def test_usb_escape_cannot_bypass_locator_clearance(self):
        profile = BoardProfile([24, 20], None, usb_channels=[list("abcde"), list("fghij")], widths_mm=[.3])
        pins = {}
        for sign, channel, net in [(-1, "abcde", "M"), (1, "fghij", "P")]:
            points = [(.75, 4), (-.25, 4), (.95, 7), (.95, 9), (.25, 15)]
            for i, (pin, (offset, y)) in enumerate(zip(channel, points)):
                x = 12+sign*offset
                pins[pin] = dict(x=x, y=y, net=net if i<3 else net.lower(),
                                 bounds=(x-.05, y-.05, x+.05, y+.05))
        self.assertTrue(usb_escape(pins, profile))
        with self.assertRaisesRegex(ValueError, "USB locator"):
            usb_escape(pins, replace(profile, mounting_holes_mm=[[11.75,12,.4]]))
        with self.assertRaisesRegex(ValueError, "USB locator"):
            route(pins, [(11.75, 12, .2)], {}, profile)

    def test_cited_order_facts_and_no_implicit_usb_target(self):
        order = work_order("new", "四层控制器，板框 51.5 mm x 34 mm。", [("usb", "差分阻抗目标为 92 Ω")])
        pending = {}
        limits = order_limits(order, True, pending)
        self.assertEqual(pending, {})
        self.assertEqual(limits["size_mm"]["value"], (51.5, 34))
        self.assertEqual(limits["target_ohm"]["evidence"], [["usb", "差分阻抗目标为 92 Ω"]])
        order["sources"]["goal"]["text"] = "双层板"
        with self.assertRaisesRegex(ValueError, "stale"):
            order_limits(order, True, pending)

    def test_conflicting_size_and_layers_and_missing_target(self):
        order = work_order("new", "双层板，板框 40×30 mm", [("change", "四层，板框 50×30 mm")])
        pending = {}
        self.assertEqual(order_limits(order, True, pending), {})
        self.assertEqual(pending["size_mm"]["reason"], "ambiguous")
        self.assertEqual(pending["layers"]["reason"], "ambiguous")
        self.assertEqual(pending["target_ohm"]["reason"], "missing")

    def test_fab_selects_the_correct_row_and_fails_closed(self):
        for layers, expected in [(2, "0.12"), (4, "0.10")]:
            result = fab_limits(FAB, layers)
            self.assertEqual(result["bounds_mm"]["track_gap_min"]["min"]["value"], expected)
        with self.assertRaises(ValueError):
            fab_limits(FAB.replace(b"Multilayer", b"other"), 4)

    def test_stack_recalculated_not_taken_from_estimate(self):
        snapshot = (b"S4 Stackup Top Layer Copper 0.035mm Prepreg 0.2mm Core Copper 0.015mm "
                    b"1.0mm 0.015mm Prepreg 0.2mm Bottom Layer Copper 0.035mm")
        stack = dict(sha256=sha(snapshot), name="S4", layers=["signal","GND","GND","signal"],
                     target_ohm=90, width_mm=.3, spacing_mm=.2, dielectric_mm=[.2,1,.2],
                     copper_mm=[.035,.015,.015,.035], prepreg_er=4.4, estimated_ohm=1)
        result = pair_geometry(stack, snapshot, 4, 90)
        with self.assertRaisesRegex(ValueError, "stack thickness"):
            pair_geometry(stack | {"nominal_mm":1.6}, snapshot, 4, 90, thickness_mm=1.2)
        self.assertFalse(result["verified"])
        self.assertGreater(result["estimated_ohm"], 80)
        for change in [dict(width_mm=.2), dict(layers=["signal","GND","VCC","signal"]),
                       dict(sha256="changed"), dict(dielectric_mm=[.3,1,.2]), dict(target_ohm=95)]:
            with self.assertRaises(ValueError):
                pair_geometry(stack | change, snapshot, 4, 90)

    def test_synthetic_controller_renamed_and_reversed_passives(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        design, spec = fixture(root)
        library = dict(items={}, geometry={})
        frozen = dict(pins={}, devices={})
        for part in design["parts"]:
            ref = part["ref"]
            part["modules"] = ["power" if ref in ("reg","bulk","in") else "logic"]
            part["role"] = ""
            if ref == "near":
                a, b = part["pins"]
                a["net"], b["net"] = b["net"], a["net"]
            pins = frozen["pins"][ref] = {p["number"]:p["net"] for p in part["pins"]}
            foot = dict(uuid="f"+ref, libraryUuid="L")
            frozen["devices"][ref] = dict(uuid=ref, libraryUuid="L", footprint=foot)
            library["items"][ref] = [ref,"L","f"+ref,"L"]
            pads = []
            for i,n in enumerate(pins):
                x = (i-(len(pins)-1)/2)*35
                pads.append(dict(padNumber=n, layerIds=[1],
                                 bbox=dict(minX=x-8,maxX=x+8,minY=-8,maxY=8)))
            width = len(pins)*18
            library["geometry"]["f"+ref] = dict(uuid="f"+ref, pads=pads,
                fullBBox=dict(minX=-width,maxX=width,minY=-20,maxY=20))
        args = (design, frozen, spec["models"], library, [48,36], 2, fab_limits(FAB,2)["bounds_mm"])
        config, trial = propose(*args)
        self.assertIn(["near.2","chip.2"], config["anchors"])
        self.assertIn(["bulk.1","reg.1"], config["anchors"])
        self.assertIn(["clock.2","chip.6"], config["anchors"])
        self.assertEqual(config["plane"], "wire_gnd")
        self.assertEqual(config["usb_channels"], [])
        self.assertEqual(set(trial["positions"]), set(frozen["pins"]))
        self.assertEqual(trial["profile_sha256"], BoardProfile(**config).digest)
        self.assertEqual(set(trial["strategy"]["order"]), set(trial["strategy"]["nets"]))
        for edge, x in [("left",1.508), ("right",46.492)]:
            limits = dict(supply_edge=dict(value=edge), thickness_mm=dict(value=1.2),
                          outer_copper_oz=dict(value=1), mounting_holes_mm=dict(value=[[45,3,2.2]]))
            cfg, placed = propose(*args, limits=limits)
            self.assertEqual(cfg["fixed"]["feed"][:2], [x,18])
            self.assertEqual(cfg["thickness_mm"],1.2)
            self.assertEqual(cfg["outer_copper_oz"],1)
            self.assertEqual(cfg["mounting_holes_mm"],[[45,3,2.2]])
            self.assertEqual(placed["profile_sha256"],BoardProfile(**cfg).digest)
        with self.assertRaisesRegex(ValueError, "outer copper"):
            propose(*args,limits={"outer_copper_oz":{"value":2}})
        with self.assertRaisesRegex(ValueError, "mounting_hole:feed"):
            propose(*args,limits=dict(supply_edge=dict(value="left"),mounting_holes_mm=dict(value=[[1.5,18,2]])))
        design["parts"].reverse()
        self.assertEqual(propose(*args), (config, trial))
        sources = {ref: {"attributes": {"F": 1e-7}} for ref in frozen["pins"]}
        with self.assertRaisesRegex(ValueError, "locator"):
            propose(*args, try_route=True, sources=sources)
        local = {ref: [] for ref in frozen["pins"]}
        local["feed"] = [(0, 30, 4)]
        failed = dict(failed=["chip.7"], metrics={}, lines=[], vias=[])
        with patch("pcp_execution.board_constraints.route", side_effect=[failed, dict(failed, failed=[])]) as router:
            revised, result = propose(*args, try_route=True, sources=sources, locators=local)
        self.assertEqual(len(result["locators_mm"]), 1)
        for call in router.call_args_list:
            self.assertEqual(call.args[1], result["locators_mm"])
        self.assertNotEqual(revised["anchors"], config["anchors"])
        self.assertEqual(result["original"]["board"], config)
        self.assertEqual(result["original"]["trial"]["routing"]["failed"], ["chip.7"])
        self.assertEqual(result["routing"]["failed"], [])
        self.assertEqual(revised | {"anchors":config["anchors"]}, config)
        with patch("pcp_execution.board_constraints.route", return_value=failed):
            retained, result = propose(*args, try_route=True, sources=sources, locators=local)
        self.assertEqual(retained, config)
        self.assertFalse(result["retry"]["selected"])
        next(p for p in design["parts"] if p["ref"]=="near")["modules"].append("power")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            propose(*args)

    def test_domain_name_must_not_match_a_prefix(self):
        models = dict(cpu=dict(kind="mcu",pins={"1":"supply","2":"supply"}),
                      reg=dict(kind="ldo",pins={"1":"vin","2":"supply"}),
                      cap=dict(kind="capacitor",pins={"1":"gnd","2":"supply"}))
        parts = dict(cpu=dict(modules=["core"],pins=[dict(number="1",name="VDD"),dict(number="2",name="VDDA")]),
                     reg=dict(modules=["power"]),cap=dict(modules=["core"],role="VDDA 去耦"))
        _, anchors, _ = connections(parts, models, {"cap":{"1":"g","2":"v"}}, {"supply":"v","vin":"i"})
        self.assertEqual(anchors, [["cap.2","cpu.2"]])
        models["cap"]["local_to"]="cpu.2"
        parts["cap"]["role"]="local ceramic"
        _, anchors, _ = connections(parts,models,{"cap":{"1":"g","2":"v"}},{"supply":"v","vin":"i"})
        self.assertEqual(anchors,[["cap.2","cpu.2"]])
        parts["cap"]["role"]="VDD"
        with self.assertRaisesRegex(ValueError,"local"):
            connections(parts,models,{"cap":{"1":"g","2":"v"}},{"supply":"v","vin":"i"})
        del models["cap"]["local_to"]
        parts["cap"]["role"] = "pin99"
        with self.assertRaisesRegex(ValueError, "unmatched supply"):
            connections(parts, models, {"cap":{"1":"g","2":"v"}}, {"supply":"v","vin":"i"})

    def test_shared_storage_needs_local_bypasses_on_both_ends(self):
        models = dict(core=dict(kind="mcu",pins={"7":"supply"}),
                      source=dict(kind="ldo",pins={"5":"vin","9":"supply"}))
        parts = dict(core=dict(modules=["logic"]),source=dict(modules=["power"]))
        nets = dict(core={"7":"rail"},source={"5":"raw","9":"rail"})
        roles = dict(vin="raw",supply="rail",gnd="earth")
        for ref,modules,value in [("A",["logic","power"],"4.7 µF 0603"), ("D",["logic"],"100 nF"),
                                  ("E",["power"],"0.1uF")]:
            models[ref] = dict(kind="capacitor",pins={"1":"gnd","2":"supply"})
            parts[ref] = dict(modules=modules,value=value,role="")
            nets[ref] = {"1":"earth","2":"rail"}
        parts["A"]["package"] = "0603"
        shared = {}
        result = connections(parts,models,nets,roles,shared_storage=shared)
        self.assertEqual(shared["A"]["local_capacitors"], {"source":["E"],"core":["D"]})
        self.assertEqual(shared["A"]["trial_target"], "source.9")
        self.assertEqual(result[1], [["D.2","core.7"],["E.2","source.9"],["A.2","source.9"]])
        self.assertEqual(result[2]["rail"], ["source.9","E.2","A.2"])
        parts["A"]["modules"].reverse()
        self.assertEqual(result,connections(parts,dict(reversed(models.items())),nets,roles))
        for ref,pin in [("A","1"),("E","2"),("core","7"),("source","9")]:
            old = nets[ref][pin]
            nets[ref][pin] = "other"
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                connections(parts,models,nets,roles)
            nets[ref][pin] = old
        parts["A"]["value"] = "100nF"
        with self.assertRaisesRegex(ValueError,"ambiguous"):
            connections(parts,models,nets,roles)

    def test_crystal_load_anchors_follow_actual_signal_pads(self):
        models = dict(cpu=dict(kind="mcu",pins={"7":"xin","8":"xout","9":"supply"}),
                      reg=dict(kind="ldo",pins={"1":"vin","2":"supply"}),
                      osc=dict(kind="crystal",pins={"1":"xin","2":"gnd","3":"xout","4":"gnd"}),
                      load=dict(kind="capacitor",pins={"1":"xin","2":"gnd"}))
        nets = dict(cpu={"7":"a","8":"b","9":"v"},osc={"1":"b","2":"g","3":"a","4":"g"},
                    load={"1":"a","2":"g"})
        roles = dict(xin="a",xout="b",supply="v",gnd="g",vin="in")
        _, anchors, _ = connections({},models,nets,roles)
        self.assertEqual(anchors,[["osc.3","cpu.7"],["load.1","osc.3"]])
