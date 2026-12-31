from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from order_design import prepare, save_approved
from pcp_execution.circuit_review import inspect_circuit, wire_binding
from pcp_execution.design import generate, reference_issues
from pcp_execution.revision import read_candidate
from test_agent import response
from test_design import BOARD, MATCH, desktop


def part(ref, mpn, **pins):
    return dict(ref=ref, mpn=mpn, pins=[
        dict(number=str(i), name=name, net=net) for i, (name, net) in enumerate(pins.items(), 1)
    ])


class WireEvidence(unittest.TestCase):
    def setUp(self):
        self.sources = dict(io="J8（TX、RX、GND）", pads=(
            "J 编号表示顶面焊线口，按括号顺序从 1 脚起单排排列。相邻中心距 2.54，"
            "每个矩形焊盘沿排列方向宽 1.40、垂直方向长 2.40。"))
        self.wire = dict(part("J8", "WIRE3", **{"1": "UART_TX", "2": "UART_RX", "3": "GND"}),
                         manufacturer="CUSTOM", package="WIRE3", lcsc_id="C000000003",
                         library={"evidence": 1}, sources=[])
        link = dict(uuid="WIRE3", name="WIRE3", libraryUuid="public-spec")
        self.row = dict(component=dict(uuid="WIRE3", libraryUuid="public-spec", symbol=link,
                                      footprint=link, **{k: self.wire[k] for k in
                                      ("manufacturer", "mpn", "package", "lcsc_id")}),
                        pins=[dict(number=str(i), name=str(i), part="WIRE3") for i in range(1, 4)],
                        state="matched", version="public-spec")

    def test_bound_to_original_order_and_geometry(self):
        evidence = wire_binding(self.wire, self.row, self.sources)
        self.assertEqual(evidence["pins"]["1"]["signal"], "TX")
        self.assertEqual(evidence["pads"]["1"], [-3.24, -1.2, -1.84, 1.2])
        self.assertEqual(evidence["box"], [-3.24, -1.2, 3.24, 1.2])
        self.assertIsNone(wire_binding(self.wire, self.row, dict(self.sources, pads="待定")))
        self.assertIsNone(wire_binding(self.wire, self.row, dict(self.sources, io="J8（RX、TX、GND）")))
        self.assertIsNone(wire_binding(self.wire, self.row, dict(self.sources, pads=self.sources["pads"].replace("2.54", "2.00"))))
        self.assertIsNone(wire_binding(self.wire, dict(self.row, version="commercial"), self.sources))

    def test_blocker_is_not_a_wire_or_commercial_source(self):
        event = dict(tool="lookup_eda_component", args={}, result=self.row)
        d = dict(parts=[self.wire], states=[], bench=[], calculations=[], blockers=[dict(
            refs=["J8"], reason="unrelated", kind="manual")])
        self.assertEqual(reference_issues(d, [event], [], self.sources), [])
        self.assertIn("parts.0.sources", reference_issues(d, [event], [], {}))
        d = deepcopy(BOARD)
        d["blockers"][0]["kind"] = "design"
        self.assertIn("parts.0.sources", reference_issues(d, [dict(event, result=MATCH)], []))

    def test_rs485_uses_both_physical_endpoints_even_with_literal_net_names(self):
        device = part("U7", "MAX3485ESA+T", RO="rx", RE="g", DE="en", DI="tx",
                      GND="GND", A="alpha", B="beta", VCC="v")
        event = dict(tool="lookup_eda_component", args={}, result=self.row)
        packet = dict(parts=[self.wire, device], states=[], bench=[], calculations=[], blockers=[])
        device.update(library=dict(evidence=2), sources=[], manufacturer="MAXIM",
                      lcsc_id="C12345", package="SO-8")
        packet["blockers"].append(dict(kind="manual", refs=["U7"], reason="missing manual"))
        record = dict(state="matched", component=device, pins=device["pins"])

        def check():
            return reference_issues(packet, [event, dict(event, result=record)], [], self.sources)

        for bus, plus, minus in [("RS-485", "alpha", "beta"), ("RS-485接口", "D+", "D-")]:
            self.sources["io"] = f"J8（D+、D−、GND） {bus}，发送逻辑 1 时 D+ 电位高于 D−。"
            p, m = self.wire["pins"][:2]
            a, b = device["pins"][5:7]
            p["net"] = a["net"] = plus
            m["net"] = b["net"] = minus
            self.assertEqual(check(), [])
            a["net"], b["net"] = minus, plus
            self.assertIn("circuit.J8.differential_pair", check())
            a["net"], b["net"] = plus, minus
            p["net"], m["net"] = minus, plus
            self.assertIn("circuit.J8.differential_pair", check())
            p["net"] = m["net"] = a["net"] = b["net"] = plus
            self.assertIn("circuit.J8.differential_pair", check())
            m["net"] = minus
            b["net"] = "open"
            self.assertIn("circuit.J8.differential_pair", check())

        self.sources.update(io="J8（D+、D−、GND）", protocol="J8 接口为 RS-485，发送逻辑 1 时 D+ 电位高于 D−。")
        p["net"], m["net"] = "D+", "D-"
        a["net"], b["net"] = "D-", "D+"
        self.assertIn("circuit.J8.differential_pair", check())
        a["net"], b["net"] = "D+", "D-"
        bound = wire_binding(self.wire, self.row, self.sources, [device])
        self.assertEqual(bound["rs485_peer"]["ref"], "U7")
        self.assertIn("protocol", bound["sources"])
        self.sources["conflict"] = "J8 接口为 RS-485，发送逻辑 1 时 D+ 电位低于 D−。"
        self.assertIn("circuit.J8.differential_pair", check())
        self.sources["conflict"] = "J8 发送逻辑 1 时 D− 电位高于 D+。"
        self.assertIn("circuit.J8.differential_pair", check())
        self.sources["conflict"] = "J8 发送逻辑 1 时 D+ 电位低于 D−。"
        self.assertIn("circuit.J8.differential_pair", check())
        self.sources["conflict"] = "J80 发送逻辑 1 时 D+ 电位低于 D−。"
        self.assertEqual(check(), [])
        self.sources["conflict"] = "J8 发送逻辑 1 时 D+ 电位高于 D−。"
        self.assertEqual(check(), [])
        self.assertIn("conflict", wire_binding(self.wire, self.row, self.sources, [device])["sources"])
        del self.sources["conflict"]
        self.sources["protocol"] = "J80 接口为 RS-485。"
        self.assertNotIn("rs485_peer", wire_binding(self.wire, self.row, self.sources))
        self.sources["io"] = "维护口J8（D+、D−、GND）"
        self.sources["protocol"] = "通信协议为 RS-485。"
        a["net"], b["net"] = "D-", "D+"
        self.assertIn("circuit.J8.differential_pair", check())


class CircuitChecks(unittest.TestCase):
    def test_feedback_and_recalculation_in_one_budget(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        folder = save_approved(root, *prepare(root, *desktop(root)))
        draft = deepcopy(BOARD)
        reg, cap = draft["parts"]
        reg.update(ref="U4", mpn="TLV70033", lcsc_id="C456",
                   pins=part("U4", "TLV70033", IN="v", GND="g", OUT="s")["pins"])
        cap.update(ref="C3", library={"evidence": 2}, pins=part("C3", "X-1", A="s", B="g")["pins"])
        draft["blockers"][0]["refs"] = ["U4", "C3"]
        calc = draft["calculations"][0]
        calc.update(refs=["U4"], formula="Iin=50 mA+0.02 mA", result=30)
        lookups, records = [], []
        for p in draft["parts"]:
            for pin in p["pins"]:
                pin["direction"] = "passive"
            lookups.append(response("lookup_eda_component", {"keyword": p["mpn"]}))
            records.append(dict(MATCH, component=dict(MATCH["component"], mpn=p["mpn"], lcsc_id=p["lcsc_id"]),
                                pins=[dict(number=a["number"], name=a["name"], part="") for a in p["pins"]]))
        # Give the input rail a second endpoint so the only fault is the sum.
        bypass = deepcopy(cap)
        bypass["ref"] = "C4"
        bypass["pins"][0]["net"] = "v"
        draft["parts"].append(bypass)
        draft["blockers"][0]["refs"].append("C4")
        bad = response("submit_design", draft)
        calc["result"] = 50.02
        send = Mock(side_effect=lookups+[bad, response("submit_design", draft)])
        with patch("pcp_execution.eda_library.lookup", side_effect=records):
            result = generate(folder, root/"run", send=send, budget=4)
        self.assertEqual((result["status"], result["calls"]), ("candidate_submitted", 4))
        ctx = json.loads(send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(ctx["submission_issues"], ["circuit.ldo_input.0"])
        self.assertEqual(ctx["rejected_design"]["calculations"][0]["result"], 30)
        self.assertEqual(ctx["circuit_review"]["recalculated_mA"]["0"], 50.02)
        raw, _, history = read_candidate(folder, root/"run")
        self.assertEqual(len(history), 2)
        self.assertEqual(json.loads(raw)["calculations"][0]["result"], 50.02)

    def test_actual_paths_and_repair(self):
        parts = [part("U7", "LMV331", **{"IN+": "sense", "IN-": "ref", "OUT": "out",
                                          "GND": "GND", "VCC+": "v"}),
                 part("U8", "TL431", REF="ref", CATHODE="ref", ANODE="GND"),
                 part("D9", "LED", A="v", K="out")]
        def issues():
            return inspect_circuit(dict(parts=parts, calculations=[]), {"a": "两门限之间保持状态，红色发光二极管"})["issues"]
        self.assertTrue({"circuit.U7.floating_input", "circuit.U8.shunt_bias",
                         "circuit.D9.current_limit", "circuit.U7.feedback"} <= set(issues()))
        parts.extend([part("R1","R", a="v", b="sense"), part("R2","R", a="GND", b="sense"),
                      part("R3","R", a="out", b="sense"), part("R4","R", a="v", b="ref"),
                      part("R5","R", a="v", b="led")])
        self.assertIn("circuit.D9.current_limit", issues())
        parts[2]["pins"][0]["net"] = "led"
        self.assertFalse(issues())

    def test_required_parts_must_be_connected_and_current_recomputed(self):
        parts = [part("U4","TLV70033", IN="v", GND="g", OUT="s"),
                 part("U6","MCU", NRST="rst", PA0="run", VDD="s", VSS="g"),
                 part("SW1","SW", a="other", b="g"), part("C1","C", a="v", b="g")]
        calc = dict(refs=["U4"], formula="I_VIN=350 mA×3.3 V/4.75 V", result=243.2, unit="mA")
        def check():
            return inspect_circuit(dict(parts=parts, calculations=[calc]), {"r": "手动复位和运行指示灯", "p": "整板持续取电"})
        report = check()
        self.assertTrue({"circuit.manual_reset", "circuit.run_led", "circuit.U4.output_cap",
                         "circuit.ldo_input.0"} <= set(report["issues"]))
        self.assertEqual(report["issues"]["circuit.manual_reset"]["requirements"], ["r"])
        self.assertEqual(report["input_lower_bound_mA"]["0"], 350)
        calc["refs"] = ["U6"]
        self.assertIn("circuit.ldo_input.missing", check()["issues"])
        calc["refs"] = ["U4"]
        parts[2]["pins"][0]["net"] = "rst"
        parts[3]["pins"][0]["net"] = "s"
        parts.extend([part("D1","LED", A="led", K="g"), part("R1","R", a="run", b="led")])
        calc.update(formula="Iin=350 mA+0.02 mA", result=350.02)
        self.assertFalse(check()["issues"])
        self.assertAlmostEqual(check()["recalculated_mA"]["0"], 350.02)
        calc["result"] = 350
        self.assertIn("circuit.ldo_input.0", check()["issues"])
