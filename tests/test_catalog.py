import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pcp_execution import catalog


def page(code="C101", mpn="TEST1", maker="Maker", package="SMD", extra=""):
    product = dict(sku=code, mpn=mpn, brand=dict(name=maker))
    product["@type"] = "Product"
    rows = [["Manufacturer", maker], ["Package", package], ["Category", "USB connectors"],
            ["Connector Type", "Type-C"], ["Number of Contacts", "12P"]]
    table = "".join(f"<tr><td></td><td>{k}</td><td>{v}</td></tr>" for k, v in rows)
    return (f'<script type="application/ld+json">{json.dumps(product)}</script>'
            f'<table>{table}{extra}</table>').encode()


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(catalog, "ROOT", self.root))
        self.fetch = self.enterContext(patch.object(catalog, "fetch", return_value=page()))
        self.part = dict(lcsc_id="C101", mpn="TEST1", manufacturer="Maker", package="SMD")

    def test_identity_and_offline_conflict(self):
        self.assertIsNone(catalog.lookup(self.part, []))
        record = catalog.import_part(self.part)
        self.fetch.assert_called_once_with("https://jlcpcb.com/partdetail/C101")
        pins = [dict(number=f"{row}{i}") for row in "AB" for i in range(1, 9)]
        result = catalog.lookup(self.part, pins + [dict(number="1")])
        self.assertEqual(result["scope"], "catalog_only")
        self.assertEqual(result["sha256"], record["sha256"])
        self.assertEqual(result["conflicts"], [dict(field="Number of Contacts", catalog=12, library=16)])
        self.fetch.assert_called_once()
        self.assertEqual(catalog.lookup(dict(self.part, mpn="TEST1A"), pins)["scope"], "unverified")

    def test_bad_sources_cannot_overwrite_previous(self):
        first = catalog.import_part(self.part)
        for data in [page(code="C102"), page(maker="Other"), page(mpn="TEST1-S"),
                     page(package="DIP"), page()+page(), b"bad page",
                     page(extra="<tr><td></td><td>Package</td><td>OTHER</td></tr>")]:
            self.fetch.return_value = data
            with self.assertRaises(ValueError):
                catalog.import_part(self.part)
            self.assertEqual(catalog.lookup(self.part, [])["sha256"], first["sha256"])

    def test_modified_cache_never_becomes_a_fact(self):
        record = catalog.import_part(self.part)
        record["attributes"]["Number of Contacts"] = "16P"
        (self.root/"C101.json").write_text(json.dumps(record), encoding="utf8")
        self.assertEqual(catalog.lookup(self.part, [])["scope"], "unverified")
        catalog.import_part(self.part)
        (self.root/(record["sha256"]+".bin")).write_bytes(b"tampered")
        self.assertEqual(catalog.lookup(self.part, [])["scope"], "unverified")

    def test_no_arbitrary_urls(self):
        with self.assertRaises(ValueError):
            catalog.import_part(dict(self.part, lcsc_id="../C5"))
        self.fetch.assert_not_called()

    def test_independent_extract_binds_to_snapshot(self):
        record = catalog.import_part(self.part)
        folder = self.root / "reviewed"
        folder.mkdir()
        facts = dict(component=self.part, catalog_sha256=record["sha256"], artifact="web_extract",
                     url="https://example.org/TEST1", resolved={"Number of Contacts":16})
        data = json.dumps(facts).encode()
        key = catalog.sha(data)
        (folder/(key+".json")).write_bytes(data)
        path = folder/"C101.json"
        path.write_text(json.dumps(dict(facts, sha256=key)), encoding="utf8")
        self.assertEqual(catalog.lookup(self.part, [])["reviewed"]["sha256"], key)
        self.fetch.return_value = page().replace(b"12P", b"18P")
        with self.assertRaisesRegex(ValueError, "catalog_changed"):
            catalog.import_part(self.part)
        facts["resolved"]["Number of Contacts"] = 18
        path.write_text(json.dumps(dict(facts, sha256=key)), encoding="utf8")
        self.assertEqual(catalog.lookup(self.part, [])["scope"], "unverified")
