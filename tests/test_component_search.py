import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pcp_execution.component_check import INPUT
from pcp_execution.eda_library import LIMIT, library_tool
from pcp_execution.registry import Registry


def item(number, description, package="0603"):
    link = dict(uuid=str(number), libraryUuid="lib", name="part")
    component = dict(uuid=str(number), libraryUuid="lib", manufacturer="ACME",
                     mpn=f"P{number}", lcsc_id=f"C{number}", package=package,
                     symbol=link, footprint=link)
    row = dict(version="v1", state="matched", component=component,
               pins=[dict(part="", number="1", name="A")])
    return dict(row=row, description=description)


class PropertySearchTests(unittest.TestCase):
    def invoke(self, tool, **query):
        task = SimpleNamespace(permissions={"eda_library_read"})
        return Registry(tool).invoke(task, tool.name, query, [])[0]

    def search(self, records, **props):
        stock = {v["row"]["component"]["lcsc_id"]: v for v in records}
        return self.invoke(library_tool(stock=stock), properties=props)

    def test_compound_filters_and_keyword_do_not_select_first(self):
        rows = [item(1, "阻值:120Ω;精度:±5%;"), item(2, "阻值:120kΩ;精度:±1%;"),
                item(3, "阻值:120Ω;精度:±1%;", "0402"), item(4, "阻值:120Ω;精度:±1%;"),
                item(5, "精度:±1%;阻值:0.12kΩ;"), item(6, "阻值:120Ω;精度:±0.1%;")]
        result = self.search(rows, resistance="120 ohm", tolerance="1%", package="0603")
        self.assertEqual(result["state"], "ambiguous")
        self.assertFalse(result["truncated"])
        self.assertEqual([r["lcsc_id"] for r in result["candidates"]], ["C4", "C5"])
        stock = {v["row"]["component"]["lcsc_id"]: v for v in rows}
        for keyword in ("120Ω 0603 1%", "120 Ω、0603、±1%"):
            self.assertEqual(self.invoke(library_tool(stock=stock), keyword=keyword), result)
        self.assertEqual(self.search(rows, resistance="120R", lcsc_id="C5"), rows[4]["row"])
        self.assertEqual(self.search(rows, resistance="120R", lcsc_id="C2")["state"], "no_match")

    def test_capacitance_and_ratings(self):
        cap = item(1, "容值:100nF;额定电压:16V;精度:±10%;")
        for value in ("0.1uF", "0.1µF", "0.1 μF", "100000pF"):
            result = self.search([cap], capacitance=value, rated_voltage="16000mV",
                                 package="0603", tolerance="10%")
            self.assertEqual(result, cap["row"])
        self.assertEqual(self.search([cap], capacitance="100nF", rated_voltage="25V")["state"], "no_match")
        resistor = item(2, "阻值:4.7kΩ;功率:1/10W;最大工作电压:75V;")
        self.assertEqual(self.search([resistor], resistance="4700Ω", rated_power="100mW"), resistor["row"])
        self.assertNotEqual(self.search([resistor], resistance="4.7kΩ", rated_voltage="75V")["state"], "matched")
        self.assertEqual(self.search([resistor], resistance="4.7MΩ")["state"], "no_match")
        self.assertEqual(self.search([resistor], resistance="4.7mΩ")["state"], "no_match")
        fuse = item(3, "额定电流:0.5A;额定电压:32V;")
        self.assertEqual(self.search([fuse], rated_current="500mA", rated_voltage="32V"), fuse["row"])

    def test_invalid_queries_missing_data_and_truncation(self):
        rows = [item(i, "阻值:1kΩ;精度:±1%;") for i in range(1, LIMIT + 2)]
        for props in (dict(resistance="1uF"), dict(capacitance="nan"),
                      dict(resistance="1kΩ", capacitance="1μF"), dict(rated_power="1/0W")):
            self.assertEqual(self.search(rows, **props)["state"], "not_queried")
        result = self.search(rows, resistance="1kΩ")
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["candidates"]), LIMIT)
        self.assertNotIn("pins", result)
        self.assertEqual(self.search(rows, resistance="1kΩ", mpn=f"P{LIMIT+1}"), rows[-1]["row"])
        for description in ("阻值:1kΩ;", "阻值:1kΩ;精度:±1%;精度:±5%;"):
            result = self.search([rows[0], item(99, description)], resistance="1kΩ", tolerance="1%")
            self.assertEqual(result["state"], "incomplete")
            self.assertNotIn("pins", result)
        empty = item(99, "阻值:-;精度:-;功率:-;")
        self.assertEqual(self.search([empty], resistance="1kΩ")["state"], "no_match")
        self.assertEqual(self.search([empty], resistance="1kΩ", lcsc_id="C99")["state"], "incomplete")

    def test_empty_inputs_exact_limit_and_default_call_contract(self):
        for query in ({}, {"properties": {}}, {"keyword": ""}):
            with self.assertRaisesRegex(ValueError, "argument_mismatch"):
                self.invoke(library_tool(stock={}), **query)
        self.assertEqual(self.search([], resistance="1kΩ")["state"], "not_queried")
        rows = [item(i, "阻值:1kΩ;") for i in range(1, LIMIT + 1)]
        rows.append(item(99, "阻值:100Ω;"))
        result = self.search(rows, resistance="1kΩ")
        self.assertEqual(result["state"], "ambiguous")
        self.assertEqual(len(result["candidates"]), LIMIT)
        self.assertFalse(result["truncated"])
        cli = object()
        with patch("pcp_execution.eda_library.lookup", return_value=rows[0]["row"]) as lookup:
            self.invoke(library_tool(cli), keyword="C1")
            lookup.assert_called_once_with(cli, {"keyword": "C1"})

    def test_native_index_requires_same_device_and_pin_readback(self):
        cli = Mock()
        cli.blank_session.return_value = nullcontext(("own", "v1"))
        row = item(1, "")["row"]
        component = row["component"]
        attrs = {"Value": "10uF", "Voltage Rated": "16V", "Tolerance": "±10%"}
        query = dict(capacitance="10000nF", rated_voltage="16V", tolerance="10%")
        raw = dict(component, otherProperty={"Supplier Part": "C1", "Manufacturer Part": "P1",
                                            "Manufacturer": "ACME", "Supplier Footprint": "0603"})
        detail = dict(raw, property=raw, geometry=[dict(part="", pins=[["1", "A"]])])
        with patch("pcp_execution.eda_library.local_records", return_value=("v1", [(component, "", attrs)])):
            cli._read.side_effect = [[raw], detail]
            self.assertEqual(self.invoke(library_tool(cli), properties=query), row)
            cli._read.side_effect = [[dict(raw, uuid="other")], dict(detail, uuid="other")]
            result = self.invoke(library_tool(cli), properties=query)
            self.assertEqual(result["state"], "incomplete")
            self.assertNotIn("pins", result)
        with patch("pcp_execution.eda_library.local_records", side_effect=FileNotFoundError):
            self.assertEqual(self.invoke(library_tool(cli), properties=query)["state"], "not_queried")

    def test_identity_fields_stay_independent(self):
        self.assertEqual(set(INPUT["required"]), {"lcsc_id", "mpn", "manufacturer", "package"})

