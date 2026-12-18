import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf

from pcp_execution.component_check import crosscheck_tool
from pcp_execution.ordering import HEADER
from pcp_execution.registry import Registry


def pdf(brand="Nexperia", sku="EX999", symbols=("G", "S", "D"), conflict=False):
    def table(names):
        return (
            f"{brand} {sku}\nPinning information\nPin Symbol Description\n"
            + "\n".join(f"{n} {s} description" for n, s in enumerate(names, 1))
        )

    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 50), f"{sku} SOT23 plastic; 3 terminals;")
        doc.new_page().insert_text((50, 50), table(symbols))
        if conflict:
            doc.new_page().insert_text((50, 50), table(reversed(symbols)))
        return doc.tobytes()


class ComponentCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = SimpleNamespace(
            permissions={"verify", "eda_library_read", "read", "fetch", "discover"}
        )
        self.query = dict(
            manufacturer="Nexperia", mpn="EX999", package="SOT-23-3", lcsc_id="C123"
        )
        ref = dict(uuid="s", libraryUuid="lib", name="EX999")
        self.row = dict(
            self.query,
            manufacturer="Nexperia(安世)",
            package="SOT-23(SOT-23-3)",
            uuid="dev",
            libraryUuid="lib",
            symbol=ref,
            footprint=dict(ref, name="SOT-23-3_L2.9"),
        )
        self.pins = [
            dict(number=str(n), name=s, part="A")
            for n, s in enumerate(["Gate", "S", "D"], 1)
        ]
        self.record = dict(
            state="matched", version="v1", component=self.row, pins=self.pins
        )
        self.lookup = self.enterContext(
            patch("pcp_execution.eda_library.lookup", return_value=self.record)
        )
        self.download = self.enterContext(
            patch("pcp_execution.vendor.download", return_value=pdf())
        )
        self.net = self.enterContext(
            patch("pcp_execution.ordering.request.build_opener")
        )
        self.registry = Registry(crosscheck_tool(self.root))

    def check(self, expected="unverified", **changes):
        result, status = self.registry.invoke(
            self.task, "crosscheck_component", dict(self.query, **changes), []
        )
        self.assertIsNone(status)
        self.assertFalse(result["release"])
        self.assertEqual(result["state"], expected, result)
        return result

    def test_reordered_pins_and_evidence(self):
        self.pins.reverse()
        r = self.check("matched")
        d = r["documents"][0]
        self.assertEqual((d["order"]["page"], d["pin_page"]), (1, 2))
        self.assertEqual(d["pins"]["1"]["symbol"], "G")
        self.assertEqual(len(d["sha256"]), 64)
        self.assertEqual(r["library"], self.record)
        self.assertEqual(set(r["checks"].values()), {"matched"})

    def test_closed_inputs_permissions(self):
        for field in ("pins", "url", "cache", "sha256", "code", "release"):
            with self.assertRaisesRegex(ValueError, "argument_mismatch"):
                self.check(**{field: "test"})
        for perm in list(self.task.permissions):
            self.task.permissions.remove(perm)
            with self.assertRaisesRegex(ValueError, "tool_not_allowed"):
                self.check()
            self.task.permissions.add(perm)
        self.lookup.assert_not_called()

    def test_identity_before_fetch(self):
        for key, value in [
            ("manufacturer", "TI"),
            ("mpn", "EX999A"),
            ("mpn", "EX999,215"),
        ]:
            self.assertEqual(
                self.check("mismatch", **{key: value})["checks"][key], "mismatch"
            )
        self.download.assert_not_called()

    def test_incomplete_supplier_search_recovers_same_device_by_order_code(self):
        incomplete = dict(state="incomplete", reason="missing_fields", candidates=[],
                          truncated=False, version="v1")
        self.lookup.side_effect = [incomplete, self.record]
        self.check("matched")
        self.assertEqual([c.args[1]["properties"] for c in self.lookup.call_args_list],
                         [dict(lcsc_id="C123"), dict(mpn="EX999")])

    def test_missing_fields_does_not_accept_different_or_ambiguous_device(self):
        incomplete = dict(state="incomplete", reason="missing_fields", candidates=[],
                          truncated=False, version="v1")
        for alternate in (dict(self.record, component=dict(self.row, lcsc_id="C456")),
                          dict(incomplete, state="ambiguous", reason="multiple_candidates")):
            self.lookup.side_effect = [incomplete, alternate]
            self.assertEqual(self.check()["reasons"], ["missing_fields"])
        self.download.assert_not_called()

    def test_library_failure(self):
        self.lookup.return_value = dict(
            state="session_failed", stage="doctor", reason="not_connected"
        )
        self.assertEqual(self.check()["reasons"], ["not_connected"])
        self.download.assert_not_called()

    def test_package_and_footprint(self):
        self.check("mismatch", package="SOT-23-5")
        self.row["footprint"]["name"] = "SOT-323_L1"
        self.assertIn("footprint_package_mismatch", self.check("mismatch")["reasons"])
        self.row["package"] = "SOT-23-5"
        self.assertEqual(self.check("mismatch")["documents"][0]["order"]["page"], 1)

    def test_swap_missing_duplicate_and_unknown(self):
        self.pins[0]["name"], self.pins[1]["name"] = "S", "Gate"
        self.assertEqual(
            self.check("mismatch")["reasons"], ["pin_mismatch:1", "pin_mismatch:2"]
        )
        self.pins[0]["name"], self.pins[1]["name"] = "X", "S"
        self.check()
        self.pins[0]["name"] = "G"
        self.pins.append(self.pins[0])
        self.check("mismatch")
        self.pins.pop()
        self.pins.pop()
        self.check("mismatch")
        self.pins.append(dict(number="4", name="D", part="A"))
        self.check("mismatch")

    def test_incomplete_table(self):
        self.download.return_value = pdf(symbols=["G", "S"])
        self.assertIn("missing_pin_table", self.check()["reasons"])

    def test_conflicting_pages(self):
        self.download.return_value = pdf(conflict=True)
        self.assertIn("conflicting_evidence", self.check("mismatch")["reasons"])

    def test_wrong_pdf_brand(self):
        self.download.return_value = pdf(brand="Elsewhere")
        self.assertIn("missing_manufacturer", self.check()["reasons"])

    def test_pdf_family_only(self):
        self.download.return_value = pdf(sku="EX999A")
        self.assertIn("ambiguous_or_missing_order_code", self.check()["reasons"])

    def test_pdf_hash(self):
        self.check("matched")
        next((self.root / "cache").glob("*.pdf")).write_bytes(b"bad")
        self.assertIn("invalid_cache", self.check()["reasons"])

    def opn(self, *rows):
        self.row["mpn"] = self.query["mpn"] = "EX999,215"
        response = self.net.return_value.open.return_value.__enter__.return_value
        response.code = 200
        response.headers.get_content_type.return_value = "text/html"
        response.read.return_value = (
            "<table>"
            + "".join(
                "<tr>" + "".join(f"<td><a>{s}</a></td>" for s in row) + "</tr>"
                for row in [HEADER, *rows]
            )
            + "</table>"
        ).encode()

    opn_row = ["123456789012", "EX999,215", "EX999", "SOT23 (TO-236AB)", "RFS", "1"]

    def test_opn_bound_and_hashed(self):
        self.opn(self.opn_row)
        e = self.check("matched")["ordering"]
        self.assertEqual(e["row"], self.opn_row)
        self.assertEqual(
            e["url"], "https://www.nexperia.com/chemical-content/EX999.html"
        )
        (self.root / "opn" / (e["snapshot_sha256"] + ".json")).write_bytes(b"bad")
        self.assertIn("invalid_opn_hash", self.check()["reasons"])

    def test_opn_unlisted_suffix(self):
        self.opn(self.opn_row)
        self.row["mpn"] = "EX999,235"
        self.assertIn("missing_full_mpn", self.check(mpn="EX999,235")["reasons"])
        self.download.assert_not_called()

    def test_opn_type_conflict(self):
        self.opn(self.opn_row[:2] + ["EX999A"] + self.opn_row[3:])
        self.assertIn("opn_type_mismatch", self.check("mismatch")["reasons"])

    def test_opn_ambiguity(self):
        self.opn(self.opn_row, self.opn_row)
        self.assertIn("conflicting_order_codes", self.check("mismatch")["reasons"])

    def test_offline_cache_and_expiry(self):
        self.opn(self.opn_row)
        self.check("matched")
        self.registry = Registry(crosscheck_tool(self.root, offline=True))
        self.task.permissions.remove("fetch")
        self.check("matched")
        with patch("pcp_execution.ordering.time.time", return_value=9e9):
            self.assertIn("expired_opn_table", self.check()["reasons"])
        self.net.assert_called_once()
        self.download.assert_called_once()
