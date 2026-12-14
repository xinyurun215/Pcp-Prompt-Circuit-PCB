import json
import unittest
from copy import deepcopy
from examples.execution_fixture import board, approve
from pcp_execution.agent import CircuitTask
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

    def test_rename_and_reorder(self):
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
