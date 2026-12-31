import unittest

from pcp_execution.circuit_review import inspect_circuit


def part(ref, mpn, **nets):
    return dict(ref=ref, mpn=mpn, pins=[
        dict(number=str(i), name=name, net=net)
        for i, (name, net) in enumerate(nets.items(), 1)
    ])


class IndicatorPaths(unittest.TestCase):
    def setUp(self):
        self.controller = part("U7", "MCU", PB5="drive", VSS="return", VDD="supply")
        self.controller["pins"][0]["direction"] = "output"
        self.resistor = dict(part("R8", "R", a="drive", b="tap"), value="1kΩ")
        self.lamp = dict(part("D6", "NCD0603G1", K="return", A="tap"), value="翠绿", role="运行指示灯")
        self.parts = [self.controller, self.resistor, self.lamp]

    def issues(self):
        return inspect_circuit(dict(parts=self.parts), {"r": "运行灯由程序控制"})["issues"]

    def test_pin_polarity_and_control_not_names(self):
        self.assertFalse(self.issues())
        k, a = self.lamp["pins"]
        k["net"], a["net"] = a["net"], k["net"]
        self.assertIn("circuit.run_led", self.issues())
        k["net"], a["net"] = "tap", "supply"
        self.assertFalse(self.issues())
        self.controller["pins"][0]["direction"] = "input"
        self.assertIn("circuit.run_led", self.issues())

    def test_open_and_bypassed_resistor(self):
        self.controller["pins"][0]["net"] = "elsewhere"
        self.assertIn("circuit.run_led", self.issues())
        self.controller["pins"][0]["net"] = "drive"
        self.lamp["pins"][1]["net"] = "drive"
        self.assertTrue({"circuit.run_led", "circuit.D6.current_limit"} <= self.issues().keys())
        self.lamp["pins"][1]["net"] = "tap"
        self.resistor["value"] = "0 Ω"
        self.assertIn("circuit.D6.current_limit", self.issues())

    def test_color_hint_still_requires_a_connected_return(self):
        self.lamp.pop("role")
        self.assertFalse(self.issues())
        self.lamp["pins"][0]["net"] = "GND"  # Only the controller's 'return' is wired.
        self.assertIn("circuit.run_led", self.issues())

    def test_series_on_return_side_and_open_ground(self):
        self.lamp["pins"][1]["net"] = "drive"
        self.lamp["pins"][0]["net"] = "tap"
        self.resistor["pins"][0]["net"] = "return"
        self.assertFalse(self.issues())
        self.resistor["pins"][0]["net"] = "floating"
        self.assertIn("circuit.run_led", self.issues())

    def test_other_diode_is_not_an_indicator(self):
        self.lamp.update(mpn="1N4148", role="钳位", value="开关二极管")
        self.assertIn("circuit.run_led", self.issues())
        self.lamp["pins"][0]["net"], self.lamp["pins"][1]["net"] = "tap", "return"
        self.assertFalse(inspect_circuit(dict(parts=self.parts), {})["issues"])

    def test_run_indicator_missing_or_reversed_with_different_wording(self):
        for wording in ("运行状态指示灯由程序周期控制", "用 LED 指示程序运行状态"):
            with self.subTest(wording=wording):
                req = {"state": wording}
                self.assertFalse(inspect_circuit(dict(parts=self.parts), req)["issues"])
                missing = inspect_circuit(dict(parts=self.parts[:-1]), req)["issues"]
                self.assertEqual(missing["circuit.run_led"]["requirements"], ["state"])
                lamp = dict(self.lamp, pins=part("D6", "lamp", K="tap", A="return")["pins"])
                bad = inspect_circuit(dict(parts=self.parts[:-1] + [lamp]), req)["issues"]
                self.assertIn("circuit.D6.polarity", bad)

    def test_polarity_is_checked_per_device_without_run_requirement(self):
        k, a = self.lamp["pins"]
        for anode, cathode in (("tap", "return"), ("supply", "tap")):
            a["net"], k["net"] = anode, cathode
            self.assertFalse(inspect_circuit(dict(parts=self.parts), {})["issues"])
            a["net"], k["net"] = cathode, anode
            issues = inspect_circuit(dict(parts=self.parts), {})["issues"]
            self.assertIn("circuit.D6.polarity", issues)
        a["net"], k["net"] = "return", "drive"
        self.assertIn("circuit.D6.polarity", inspect_circuit(dict(parts=self.parts), {})["issues"])

    def test_good_indicator_does_not_hide_reversed_second_lamp(self):
        self.parts.extend([part("R9", "R", a="drive", b="other"),
                           part("D7", "LED", ANODE="return", CATHODE="other")])
        self.assertEqual(set(self.issues()), {"circuit.D7.polarity"})


class RegulatorCurrent(unittest.TestCase):
    def setUp(self):
        self.reg = part("U9", "AMS1117-3.3", GND="g", VOUT="s", VIN="in", TAB="s")
        self.calc = dict(refs=["J3", "U9"], formula="Iin=150 mA+10 mA=160 mA",
                         result=160, unit="mA")

    def check(self):
        return inspect_circuit(dict(parts=[self.reg], calculations=[self.calc]), {"p": "整板持续取电"})

    def test_verify_both_reported_values(self):
        report = self.check()
        self.assertFalse(report["issues"])
        self.assertEqual(report["recalculated_mA"], {"0": 160})
        self.assertEqual(report["input_lower_bound_mA"], {"0": 150})
        self.calc["result"] = 1
        self.assertIn("circuit.ldo_input.0", self.check()["issues"])
        self.calc.update(result=160, formula="Iin=150 mA+10 mA=1 mA")
        self.assertIn("circuit.ldo_input.0", self.check()["issues"])
        self.calc.update(result=1)
        self.assertIn("circuit.ldo_input.0", self.check()["issues"])

    def test_must_use_additive_current_for_the_regulator(self):
        self.calc.update(formula="I_VIN≈350 mA×3.3 V/4.75 V", result=243.2)
        self.assertIn("circuit.ldo_input.0", self.check()["issues"])
        self.calc.update(formula="Iin=45mA+0.5mA", result=45.5)
        self.assertEqual(self.check()["recalculated_mA"], {"0": 45.5})
        self.calc["refs"] = ["J3"]
        self.assertIn("circuit.ldo_input.missing", self.check()["issues"])
