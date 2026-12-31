from copy import deepcopy
import json
from pathlib import Path
import unittest

from pcp_execution.circuit_review import wire_binding
from pcp_requirements.order import fingerprint
import test_circuit_review


class WireTopologyTests(unittest.TestCase):
    def fixture(self, led=False):
        base = test_circuit_review.WireEvidence()
        base.setUp()
        wire, row = deepcopy(base.wire), deepcopy(base.row)
        for part in (wire, row["component"]):
            part.update(mpn="WIRE2", package="WIRE2", lcsc_id="C000000002")
        row["component"].update(uuid="WIRE2", symbol=dict(uuid="WIRE2", name="WIRE2", libraryUuid="public-spec"),
                                footprint=dict(uuid="WIRE2", name="WIRE2", libraryUuid="public-spec"))
        wire["pins"] = wire["pins"][:2]
        row["pins"] = row["pins"][:2]
        wire["ref"] = "J6"
        def device(ref, mpn, **pins):
            return dict(ref=ref, mpn=mpn, pins=[dict(number=str(i), name=k, net=v)
                                               for i, (k,v) in enumerate(pins.items(), 1)])
        amp = device("U4", "amplifier", VDD="rail", VSS="GND", **{"VIN-":"sense", "OUT":"drive"})
        source = deepcopy(wire)
        source.update(ref="J9")
        source["pins"][0]["net"], source["pins"][1]["net"] = "rail", "GND"
        parts = [wire, amp]
        sources = dict(pads=base.sources["pads"], port="J6（BAT+、GND）输入电源。")
        if led:
            sources.update(port="J6（LED+、LED−）接外部灯。", supply="J9（VIN、GND）输入电源。")
            parts.extend([source, device("Q4", "NMOS", D="sink", G="drive", S="sense"),
                          dict(device("R5", "resistor", **{"1":"sense", "2":"GND"}), value="10Ω")])
        wire["pins"][0]["net"] = "rail"
        wire["pins"][1]["net"] = "sink" if led else "GND"
        return wire, row, sources, parts

    def test_supply_and_led_bind_actual_endpoints_and_hashes(self):
        for led in (False, True):
            with self.subTest(led=led):
                wire, row, sources, parts = self.fixture(led)
                bound = wire_binding(wire, row, sources, parts)
                self.assertIsNotNone(bound)
                proof = bound["topology"]
                self.assertEqual(proof["parts"]["U4"], fingerprint(parts[1]))
                self.assertEqual(proof["connector_record"], fingerprint(row))
                self.assertEqual(proof["kind"], "low_side_led" if led else "supply")
                self.assertTrue(proof["endpoints"])

    def test_rs485_polarity_remains_bound_to_physical_pins(self):
        base = test_circuit_review.WireEvidence()
        base.setUp()
        base.sources["io"] = "J8（D+、D−、GND） RS-485，发送逻辑 1 时 D+ 电位高于 D−。"
        base.wire["pins"][0]["net"], base.wire["pins"][1]["net"] = "alpha", "beta"
        peer = test_circuit_review.part("U7", "MAX3485ESA+T", RO="rx", RE="re", DE="de", DI="tx",
                                       GND="GND", A="alpha", B="beta", VCC="rail")
        binding = wire_binding(base.wire, base.row, base.sources, [peer])
        self.assertEqual(binding["rs485_peer"]["ref"], "U7")
        peer["pins"][5]["net"], peer["pins"][6]["net"] = "beta", "alpha"
        self.assertIsNone(wire_binding(base.wire, base.row, base.sources, [peer])["rs485_peer"])

    def test_connector_record_pin_order_and_source_geometry_cannot_be_forged(self):
        for mode in ("names", "pins", "pitch", "source_order", "identity"):
            with self.subTest(mode=mode):
                wire, row, sources, parts = self.fixture()
                if mode == "names":
                    row["pins"][0]["name"] = "2"
                elif mode == "pins":
                    wire["pins"][0]["number"] = "2"
                elif mode == "pitch":
                    sources["pads"] = sources["pads"].replace("2.54", "2.00")
                elif mode == "source_order":
                    sources["port"] = "J6（GND、BAT+）输入电源。"
                else:
                    row["component"]["lcsc_id"] = "C123"
                self.assertIsNone(wire_binding(wire, row, sources, parts))

    def test_reversed_open_short_wrong_endpoint_and_fake_record_are_rejected(self):
        for led in (False, True):
            for mode in ("reverse", "open", "short", "wrong", "fake"):
                with self.subTest(led=led, mode=mode):
                    wire, row, sources, parts = self.fixture(led)
                    a, b = wire["pins"]
                    if mode == "reverse":
                        a["net"], b["net"] = b["net"], a["net"]
                    elif mode == "open":
                        a["net"] = "NC_J6_1"
                    elif mode == "short":
                        b["net"] = a["net"]
                    elif mode == "wrong":
                        (b if led else a)["net"] = "sense"
                    else:
                        row["state"] = "no_match"
                    self.assertIsNone(wire_binding(wire, row, sources, parts))

    def test_literal_names_still_require_connected_endpoints(self):
        for signals, nets in (("BAT+、GND", ("BAT_PLUS", "GND")), ("LED+、LED−", ("LED+", "LED-"))):
            wire, row, sources, _ = self.fixture()
            sources["port"] = f"J6（{signals}）"
            for pin, net in zip(wire["pins"], nets):
                pin["net"] = net
            self.assertIsNone(wire_binding(wire, row, sources, [wire]))
            self.assertIsNotNone(wire_binding(wire, row, sources))

    def test_sense_path_or_gate_drive_cannot_be_substituted_for_led_return(self):
        for field in ("source", "gate", "feedback", "resistor", "drain_source", "input_pin"):
            with self.subTest(field=field):
                wire, row, sources, parts = self.fixture(True)
                if field == "source":
                    parts[3]["pins"][2]["net"] = "open"
                elif field == "gate":
                    parts[3]["pins"][1]["net"] = "open"
                elif field == "feedback":
                    parts[1]["pins"][2]["net"] = "open"
                elif field == "resistor":
                    parts[-1]["value"] = "0Ω"
                elif field == "drain_source":
                    a, b = parts[3]["pins"][0], parts[3]["pins"][2]
                    a["net"], b["net"] = b["net"], a["net"]
                else:
                    parts[2]["pins"][0]["name"] = "VIN"
                self.assertIsNone(wire_binding(wire, row, sources, parts))


ROOT = Path(__file__).resolve().parents[1]/"evidence/p6/round2-review-t008"


@unittest.skipUnless(ROOT.is_dir(), "local T008 records required")
class SavedWireTests(unittest.TestCase):
    def test_original_answers_supply_and_led(self):
        for i, step, ref in ((1, 7, "J1"), (2, 8, "J2")):
            with self.subTest(question=i):
                base = ROOT/f"{i:02}/B"
                read = lambda p: json.loads(p.read_bytes())
                reply = read(base/f"design/pcp/{step:02}/response.json")
                call, = reply["choices"][0]["message"]["tool_calls"]
                design = json.loads(call["function"]["arguments"])
                parts = design["parts"]
                wire = next(p for p in parts if p["ref"] == ref)
                record = read(base/f'design/pcp/{wire["library"]["evidence"]:02}/evidence.json')["result"]
                sources = {k:v["text"] for k,v in read(base/"order.json")["sources"].items()}
                bound = wire_binding(wire, record, sources, parts)
                self.assertIsNotNone(bound)
                self.assertEqual(bound["pins"]["1"]["net"], "VBAT" if i == 1 else "VIN")
                self.assertIn("U1", bound["topology"]["parts"])
                self.assertEqual(bound["topology"]["parts"]["U1"], fingerprint(next(p for p in parts if p["ref"]=="U1")))
