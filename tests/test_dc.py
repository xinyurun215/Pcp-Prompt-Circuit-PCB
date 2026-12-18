import json
import unittest
from copy import deepcopy
from examples.execution_fixture import board, approve
from pcp_execution.agent import CircuitTask
from pcp_execution.polarity import dark_on
from pcp_execution.review import review
from pcp_requirements.order import fingerprint


def fixture():
    """Synthetic 3.3 V switch; no catalogue or lamp inputs."""
    design = dict(schema="pcp.design.v1", parts=[])
    models = {}

    def add(ref, kind, nets, params):
        pins = []
        roles = {}
        for i, (role, net) in enumerate(nets.items(), 11):
            roles[role] = str(i)
            pins.append(dict(number=str(i), name=role, net=net))
        design["parts"].append(dict(ref=ref, mpn="test-" + ref, pins=pins))
        models[ref] = dict(
            kind=kind,
            pins=roles,
            params={
                key: [value, unit, "bench"] for key, (value, unit) in params.items()
            },
        )

    add(
        "s",
        "supply",
        {"positive": "p", "return": "n"},
        dict(voltage=(3.3, "V"), current_max=(0.03, "A")),
    )
    for ref, a, b, r in [
        ("top", "p", "x", 1000),
        ("bottom", "x", "n", 2000),
        ("left", "p", "y", 1000),
        ("right", "y", "n", 1000),
        ("bias", "o", "g", 100),
        ("down", "g", "n", 9900),
        ("series", "p", "a", 100),
    ]:
        add(
            ref,
            "resistor",
            dict(a=a, b=b),
            dict(resistance=(r, "ohm"), power_max=(0.1, "W")),
        )
    add(
        "u",
        "comparator",
        {"V+": "p", "V-": "n", "IN+": "x", "IN-": "y", "OUT": "o"},
        dict(
            supply_min=(3, "V"),
            supply_max=(3.6, "V"),
            cm_min=(0.1, "V"),
            cm_max=(3.0, "V"),
            offset_max=(0.01, "V"),
            high_drop=(0.3, "V"),
            low=(0.1, "V"),
            output_max=(0.001, "A"),
            iq=(0.0001, "A"),
        ),
    )
    add(
        "switch",
        "nmos",
        dict(G="g", S="n", D="k"),
        dict(
            drive_min=(2.8, "V"),
            off_max=(0.3, "V"),
            vgs_max=(5, "V"),
            vds_max=(10, "V"),
            ron=(2, "ohm"),
            current_max=(0.05, "A"),
            power_max=(0.1, "W"),
        ),
    )
    add(
        "load",
        "led",
        dict(A="a", K="k"),
        dict(
            vf=(2, "V"),
            current_min=(0.005, "A"),
            current_max=(0.02, "A"),
            power_max=(0.05, "W"),
        ),
    )
    dc = dict(
        schema="pcp.dc.v1",
        design=fingerprint(design),
        models=models,
        sources=dict(
            bench=dict(kind="assumption", condition="Synthetic DC test at 25 C")
        ),
        cases=[
            dict(id="high", expect_high=True, source="bench"),
            dict(
                id="low",
                expect_high=False,
                source="bench",
                overrides=dict(bottom=dict(resistance=[500, "ohm", "bench"])),
            ),
        ],
    )
    return design, dc


class TestDC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = board()
        cls.plan = approve(cls.inputs)

    def setUp(self):
        self.d, self.dc = fixture()
        self.parts = {p["ref"]: p["pins"] for p in self.d["parts"]}
        self.models = self.dc["models"]

    def check(self, bind=True):
        if bind:
            self.dc["design"] = fingerprint(self.d)
        result = review(
            json.dumps(self.d).encode(), report=self.plan, dc=self.dc, **self.inputs
        )
        self.assertFalse(result["release"])
        return result

    def test_operating_points(self):
        r = self.check()
        self.assertEqual(r["status"], "HOLD")
        a, b = r["dc"]["rows"]
        self.assertAlmostEqual(a["delta_V"], 0.55)
        self.assertAlmostEqual(b["delta_V"], -0.55)
        self.assertAlmostEqual(a["margins"]["switch.drive_V"], 0.17)
        self.assertAlmostEqual(a["gate_low_V"], 0.099)
        self.assertAlmostEqual(a["on_A"], 1.3 / 102)
        self.assertAlmostEqual(a["limit_A"], 0.013)
        self.assertAlmostEqual(a["power_W"]["series"], 0.0169)
        self.assertAlmostEqual(a["power_W"]["switch"], 0.013**2 * 2)
        self.assertAlmostEqual(
            a["supply_A"], 0.0011 + 0.00165 + 0.0001 + 0.00033 + 0.013
        )
        self.assertEqual(r["dc"]["inputs"], self.dc)

    def open_collector(self):
        # Synthetic switch. Second comparator is unused, supply pins are duplicated.
        for ref in ("right", "down"):
            del self.models[ref]
        self.d["parts"] = [p for p in self.d["parts"] if p["ref"] in self.models]
        self.parts["switch"][0]["net"] = "o"
        self.parts["bias"][1]["net"] = "p"
        self.models["bias"]["params"]["resistance"][0] = 10000
        self.parts["load"][0]["net"] = "p"
        self.parts["load"][1]["net"] = "a"
        self.parts["series"][0]["net"] = "k"
        self.models["left"].update(kind="potentiometer", pins=dict(a="11", b="13", wiper="12"))
        self.parts["left"].append(dict(number="13", name="end", net="n"))
        self.models["left"]["params"]["fraction"] = [0.5, "1", "bench"]
        u = self.models["u"]
        u["kind"] = "dual_open_collector"
        del u["params"]["high_drop"]
        u["params"]["leakage_max"] = [1e-6, "A", "bench"]
        for i, (name, net) in enumerate([("IN+", "n"), ("IN-", "p"), ("OUT", "NC_spare")], 16):
            u["pins"][name+"2"] = str(i)
            self.parts["u"].append(dict(number=str(i), name=name, net=net))
        supply = self.models["s"]
        supply.update(kind="usb_c_sink", pins=dict(VBUS=["1","2"], GND=["3","4"],
                                                  EH=["5"], CC1="6", CC2="7"))
        self.parts["s"].clear()
        for i, (name, net) in enumerate(zip(
                ("VBUS","VBUS","GND","GND","EH","CC1","CC2"), ("p","p","n","n","n","c1","c2")), 1):
            self.parts["s"].append(dict(number=str(i), name=name, net=net))
        for ref in ("c1", "c2"):
            self.models[ref] = deepcopy(self.models["bottom"])
            self.parts[ref] = [dict(number="11", name="a", net=ref), dict(number="12", name="b", net="n")]
            self.d["parts"].append(dict(ref=ref, mpn="test-"+ref, pins=self.parts[ref]))

    def test_open_collector_margins_and_return_limiter(self):
        self.open_collector()
        r = self.check()
        self.assertEqual(r["errors"], [])
        high, low = r["dc"]["rows"]
        self.assertAlmostEqual(high["nodes_V"]["y"], 1.65)
        self.assertAlmostEqual(high["gate_high_V"], 3.29)
        self.assertAlmostEqual(high["margins"]["switch.drive_V"], 0.49)
        self.assertAlmostEqual(high["output_A"], 0.00033)
        self.assertAlmostEqual(high["power_W"]["bias"], 3.3**2/10000)
        self.assertAlmostEqual(high["power_W"]["left"], 3.3**2/1000)
        self.assertAlmostEqual(high["power_W"]["c1"], 3.3**2/2000)
        self.assertAlmostEqual(high["supply_A"], 0.0011+0.0033+0.0001+0.00033+0.013)
        self.assertAlmostEqual(high["on_A"], 1.3/102)
        self.assertIs(high["led_on"], True)
        self.assertIs(low["led_on"], False)
        self.models["left"]["params"]["fraction"][0] = 2/3
        row = self.check()["dc"]["rows"][0]
        self.assertIsNone(row["led_on"])
        self.assertIn("u.indeterminate", row["issues"])

    def test_parallel_pullups_share_voltage_and_sum_current(self):
        self.open_collector()
        for ref in ("pu2", "pu3", "pu4"):
            self.models[ref] = deepcopy(self.models["bias"])
            self.d["parts"].append(dict(ref=ref, mpn="test-"+ref, pins=deepcopy(self.parts["bias"])))
        row = self.check()["dc"]["rows"][0]
        self.assertAlmostEqual(row["gate_high_V"], 3.3 - 1e-6*2500)
        self.assertAlmostEqual(row["output_A"], 3.3/2500)
        for ref in ("bias", "pu2", "pu3", "pu4"):
            self.assertAlmostEqual(row["power_W"][ref], 3.3**2/10000)
        self.models["pu4"]["params"]["resistance"][0] = 100
        self.assertIn("u.output_A", self.check()["dc"]["rows"][0]["issues"])

    def test_open_collector_rejects_wiring_faults(self):
        self.open_collector()
        for ref, index, net in [
            ("s", 1, "n"), ("s", 3, "other"), ("s", 6, "c1"), ("c2", 1, "p"),
            ("u", 7, "o"), ("u", 5, "x"), ("bias", 1, "n"), ("switch", 0, "x"),
            ("series", 0, "n"), ("load", 0, "n"), ("left", 1, "p"),
        ]:
            with self.subTest(ref=ref, index=index):
                pin = self.parts[ref][index]
                old, pin["net"] = pin["net"], net
                result = self.check()
                self.assertEqual(result["status"], "REJECT", result.get("unsupported"))
                self.assertNotIn("dc", result)
                pin["net"] = old

    def test_open_collector_limits_and_input_swap(self):
        self.open_collector()
        u = self.parts["u"]
        u[2]["net"], u[3]["net"] = u[3]["net"], u[2]["net"]
        self.assertEqual(self.check()["errors"], ["high u.polarity", "low u.polarity"])
        u[2]["net"], u[3]["net"] = u[3]["net"], u[2]["net"]
        self.models["u"]["params"]["leakage_max"][0] = 0.00006
        high = self.check()["dc"]["rows"][0]
        self.assertIn("switch.drive_V", high["issues"])
        self.assertIsNone(high["led_on"])
        self.models["left"]["params"]["fraction"][0] = 1.1
        self.assertIn("fraction", self.check()["unsupported"])

    def test_open_collector_polarity_ignores_pin_order(self):
        self.open_collector()
        for p in self.d["parts"]:
            ref = p["ref"]
            module, p["value"] = {
                "s": ("usb_power_input", "connector"),
                "top": ("ambient_light_sensor", "1kohm"),
                "bottom": ("ambient_light_sensor", "LDR"),
                "left": ("threshold_reference", "adjustable"),
                "u": ("comparator_logic", "dual"),
                "bias": ("comparator_logic", "10kohm"),
                "series": ("onboard_led_driver", "100ohm"),
                "switch": ("onboard_led_driver", "switch"),
                "load": ("onboard_led_driver", "LED"),
            }.get(ref, ("usb_power_input", "termination"))
            p["modules"] = [module]
        parts = self.d["parts"]
        check = dark_on(parts)
        self.assertEqual(check["driver"], "nmos_low_side")
        self.assertEqual([r["led_on"] for r in check["cases"]], [True, False])
        self.assertEqual(check["equality"], "unverified")
        parts.append(dict(next(p for p in parts if p["ref"] == "bias"), ref="parallel"))
        self.assertEqual(dark_on(parts), check)
        parts.pop()
        for part in parts:
            part["pins"].reverse()
        self.assertEqual(dark_on(parts[::-1]), check)
        u = self.parts["u"]
        u[-3]["net"], u[-4]["net"] = u[-4]["net"], u[-3]["net"]
        self.assertEqual([r["led_on"] for r in dark_on(parts)["cases"]], [False, True])
        u[0]["net"] = "second-output"
        with self.assertRaises(ValueError):
            dark_on(parts)

    def test_open_collector_rename_and_reorder(self):
        self.open_collector()
        self.check_rename_and_reorder()

    def test_rename_and_reorder(self):
        self.check_rename_and_reorder()

    def check_rename_and_reorder(self):
        expected = self.check()["dc"]["rows"]
        self.d["parts"].reverse()
        self.d["calculations"] = [dict(formula="VREF=999", result="PASS")]
        for part in self.d["parts"]:
            old = part["ref"]
            part.update(ref="z" + old, mpn="other" + old)
            self.models[part["ref"]] = self.models.pop(old)
            part["pins"].reverse()
            for pin in part["pins"]:
                pin["net"] = "wire." + pin["net"]
        change = self.dc["cases"][1]["overrides"]
        change["zbottom"] = change.pop("bottom")
        for row in expected:
            row["nodes_V"] = {"wire." + k: v for k, v in row["nodes_V"].items()}
            for field in ("power_W", "margins"):
                row[field] = {"z" + k: v for k, v in row[field].items()}
        self.assertEqual(expected, self.check()["dc"]["rows"])

    def test_input_swap(self):
        u = self.parts["u"]
        u[2]["net"], u[3]["net"] = u[3]["net"], u[2]["net"]
        r = self.check()
        self.assertEqual(r["errors"], ["high u.polarity", "low u.polarity"])
        self.assertEqual(r["status"], "REJECT")

    def test_equal_is_not_guaranteed_off(self):
        self.models["bottom"]["params"]["resistance"][0] = 1000
        self.dc["cases"][0]["expect_high"] = False
        self.assertIn("high u.indeterminate", self.check()["errors"])

    def test_limits(self):
        for ref, key, value, issue in [
            ("u", "supply_min", 3.31, "supply_min_V"),
            ("u", "cm_max", 2.1, "cm_max_V"),
            ("u", "output_max", 0.0002, "output_A"),
            ("u", "low", 0.4, "off_V"),
            ("switch", "drive_min", 3, "drive_V"),
            ("switch", "vds_max", 3, "vds_V"),
            ("series", "resistance", 60, "max_A"),
            ("series", "power_max", 0.016, "power_W"),
            ("load", "current_min", 0.013, "min_A"),
            ("load", "vf", 3.3, "no_headroom"),
            ("s", "current_max", 0.015, "max_A"),
        ]:
            with self.subTest(key=key):
                param = self.models[ref]["params"][key]
                old = param[0]
                param[0] = value
                r = self.check()
                self.assertEqual(r["status"], "REJECT", r.get("unsupported"))
                self.assertIn(issue, " ".join(r["errors"]))
                param[0] = old

    def test_wiring(self):
        for ref, index, net in [
            ("s", 0, "n"),
            ("u", 1, "p"),
            ("switch", 1, "open"),
            ("load", 1, "n"),
            ("series", 0, "a"),
            ("bias", 0, "open"),
        ]:
            with self.subTest(ref=ref):
                pin = self.parts[ref][index]
                old = pin["net"]
                pin["net"] = net
                self.assertEqual(self.check()["status"], "REJECT")
                pin["net"] = old

    def test_stale_and_invalid(self):
        self.parts["u"][2]["net"] = "other"
        self.assertIn("binding", self.check(bind=False)["unsupported"])
        self.parts["u"][2]["net"] = "x"
        original = deepcopy(self.dc)
        for param in [
            [3.3, "mV", "bench"],
            [3.3, "V", "missing"],
            [True, "V", "bench"],
            [0, "V", "bench"],
            [1e309, "V", "bench"],
        ]:
            self.models["s"]["params"]["voltage"] = param
            r = self.check()
            self.assertIn("unsupported", r)
            self.assertNotIn("dc", r)
        self.dc = original
        self.dc["sources"]["bench"]["kind"] = "datasheet"
        self.assertIn("unsupported", self.check())

    def test_no_stage_assumptions(self):
        self.d["parts"] = self.d["parts"][:3]
        self.dc["models"] = {ref: self.models[ref] for ref in ("s", "top", "bottom")}
        for case in self.dc["cases"]:
            del case["expect_high"]
        r = self.check()
        self.assertAlmostEqual(r["dc"]["rows"][0]["supply_A"], 0.0011)
        self.parts["bottom"][1]["net"] = "open"
        self.assertEqual(self.check()["status"], "REJECT")

    def test_registry_and_binding(self):
        task = CircuitTask((self.inputs, self.plan, self.d), dc=self.dc)
        args = dict(target="current_design")
        result, _ = task.execute("calculate_circuit", args, [])
        self.assertEqual(result["dc"]["failed"], 0)
        self.assertEqual(result["dc"]["inputs_sha256"], task.binding["dc_sha256"])
        with self.assertRaises(ValueError):
            task.execute("calculate_circuit", dict(args, dc=self.dc), [])
