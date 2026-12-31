from copy import deepcopy
from types import SimpleNamespace
import unittest

from pcp_execution import eda_library
from pcp_execution.design import compact
from pcp_execution.registry import Registry
from test_component_search import item


def part(number):
    record = item(number, "阻值:120Ω;精度:±1%;")
    record["row"]["pins"].append(dict(number="2", name="B", part=""))
    record["geometry"] = dict(box=[-2, -1, 2, 1], pads={"1": [-2, -1, -1, 1], "2": [1, -1, 2, 1]})
    return record


class LayoutLibraryTests(unittest.TestCase):
    def search(self, stock, query, **options):
        tool = eda_library.library_tool(stock=stock, **options)
        task = SimpleNamespace(permissions={"eda_library_read"})
        result, _ = Registry(tool).invoke(task, tool.name, query, [])
        projected = compact(dict(tool=tool.name, args=query, result=result))
        self.assertEqual("component" in projected, result["state"] == "matched")
        if "reason" in result:
            self.assertEqual(projected["reason"], result["reason"])
        return result

    def test_missing_geometry_cannot_prove_a_match_for_layout(self):
        record = dict(part(1), geometry=None)
        stock = {"C1": record}
        before = deepcopy(stock)
        for query in (dict(properties=dict(lcsc_id="C1")), dict(keyword="C1"), dict(keyword="P1"),
                      dict(properties=dict(resistance="120Ω", tolerance="1%", package="0603"))):
            with self.subTest(query=query):
                self.assertEqual(self.search(stock, query), record["row"])
                result = self.search(stock, query, require_geometry=True)
                self.assertEqual((result["state"], result["reason"]), ("incomplete", "missing_geometry"))
                self.assertNotIn("pins", result)
                self.assertNotIn("component", result)
        self.assertEqual(stock, before)

    def test_valid_pads_include_boundary_and_preserve_evidence(self):
        record = part(1)
        self.assertIsNone(eda_library.geometry_issue(record))
        result = self.search({"C1": record}, dict(keyword="C1"), require_geometry=True)
        self.assertEqual(result, record["row"])

    def test_wrong_or_duplicate_numbers_and_unusable_rectangles(self):
        for issue, change in [
            ("pad_pin_mismatch", lambda r: r["geometry"]["pads"].pop("2")),
            ("pad_pin_mismatch", lambda r: r["geometry"]["pads"].update({"3": r["geometry"]["pads"].pop("2")})),
            ("pad_pin_mismatch", lambda r: r["row"]["pins"].append(r["row"]["pins"][0])),
            ("invalid_footprint_box", lambda r: r["geometry"].update(box=[0, 0, 0, 1])),
            ("invalid_pad_geometry", lambda r: r["geometry"]["pads"].update({"1": [0, 1, 2]})),
            ("invalid_pad_geometry", lambda r: r["geometry"]["pads"].update({"1": [False, 0, 1, 1]})),
            ("invalid_pad_geometry", lambda r: r["geometry"]["pads"].update({"1": [0, 0, float("inf"), 1]})),
            ("pad_outside_footprint", lambda r: r["geometry"]["pads"].update({"1": [-3, -1, -1, 1]})),
        ]:
            with self.subTest(issue=issue):
                record = part(1)
                change(record)
                self.assertEqual(eda_library.geometry_issue(record), issue)
                result = self.search({"C1": record}, dict(keyword="C1"), require_geometry=True)
                self.assertEqual((result["state"], result["reason"]), ("incomplete", issue))

    def test_mixed_candidates_stay_ambiguous_and_name_the_affected_codes(self):
        stock = {"C1": part(1), "C2": dict(part(2), geometry=None), "C3": part(3)}
        del stock["C3"]["geometry"]["pads"]["2"]
        query = dict(keyword="120Ω 0603 1%")
        plain = self.search(stock, query)
        result = self.search(stock, query, require_geometry=True)
        self.assertEqual(result["state"], "ambiguous")
        self.assertEqual(result["candidates"], plain["candidates"])
        self.assertIn("C2:missing_geometry", result["reason"])
        self.assertIn("C3:pad_pin_mismatch", result["reason"])
        self.assertNotIn("C1:", result["reason"])
        self.assertEqual(plain["reason"], "multiple_candidates")

    def test_truncation_and_empty_results_preserve_search_state(self):
        stock = {f"C{i}": dict(part(i), geometry=None) for i in range(1, eda_library.LIMIT + 2)}
        result = self.search(stock, dict(keyword="120Ω 0603 1%"), require_geometry=True)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["state"], "ambiguous")
        self.assertIn("search_limit", result["reason"])
        self.assertEqual(result["reason"].count("missing_geometry"), eda_library.LIMIT)
        for source in (stock, {}):
            query = dict(keyword="C999")
            self.assertEqual(self.search(source, query, require_geometry=True), self.search(source, query))

    def test_board_mode_requires_frozen_stock(self):
        with self.assertRaisesRegex(ValueError, "geometry_requires_stock"):
            eda_library.library_tool(require_geometry=True)
