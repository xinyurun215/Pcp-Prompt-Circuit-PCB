import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from examples.execution_fixture import approve, board
from pcp_execution.agent import CircuitTask
from pcp_execution.documents import Documents
from pcp_execution.review import read_evidence, review
from pcp_execution.vendor import TABLE
from pcp_requirements.order import fingerprint
from tests.test_component_check import pdf


class BoardEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = Path(folder.name)
        self.inputs = board()
        self.plan = approve(self.inputs)
        identity = dict(
            manufacturer="Nexperia", mpn="EX999", package="SOT-23-3", lcsc_id="C123"
        )
        self.part = dict(
            identity,
            ref="Q1",
            pins=[
                dict(number=n, name=s, net="net" + n)
                for n, s in [("3", "D"), ("1", "Gate"), ("2", "S")]
            ],
        )
        self.design = dict(schema="pcp.design.v1", parts=[self.part])
        ref = dict(uuid="s", libraryUuid="lib", name="EX999")
        self.library = dict(
            state="matched",
            version="v1",
            component=dict(
                identity,
                uuid="device",
                libraryUuid="lib",
                symbol=ref,
                footprint=dict(ref, name="SOT-23-3_L2.9"),
            ),
            pins=[
                dict(number=str(i), name=s, part="A") for i, s in enumerate("GSD", 1)
            ],
        )
        self.lookup = self.enterContext(
            patch(
                "pcp_execution.eda_library.lookup",
                side_effect=lambda *_: deepcopy(self.library),
            )
        )
        docs = Documents(self.cache / "cache", identity)
        with patch("pcp_execution.vendor.download", return_value=pdf()):
            docs.fetch(docs.urls[0])
        self.enterContext(
            patch(
                "pcp_execution.vendor.download",
                side_effect=AssertionError("unexpected network"),
            )
        )

    def data(self):
        return json.dumps(self.design, indent=2).encode()

    def check(self, evidence=None):
        result = review(
            self.data(),
            report=self.plan,
            cache=self.cache,
            evidence=evidence,
            **self.inputs,
        )
        self.assertFalse(result["release"])
        return result

    def records(self):
        r = self.check()
        self.assertEqual(r["matched"]["Q1"], "EX999", r)
        self.assertEqual(r["status"], "HOLD")
        return r["component_evidence"]

    def blocked(self, evidence, reason):
        r = self.check(evidence)
        self.assertEqual(r["status"], "REJECT", r)
        self.assertNotIn("Q1", r["matched"])
        self.assertIn(reason, " ".join(r["errors"]))

    def test_off_table_replay_and_agent(self):
        self.assertNotIn("EX999", TABLE)
        path = self.cache / "report.json"
        path.write_text(json.dumps(self.check()), encoding="utf8")
        evidence = read_evidence(path)
        r = self.check(evidence)
        self.assertEqual(r["matched"], {"Q1": "EX999"})
        self.assertEqual(r["component_evidence"], evidence)
        task = CircuitTask(
            (self.inputs, self.plan, self.design),
            cache=self.cache,
            evidence=evidence,
            data=self.data(),
        )
        summary, _ = task.execute(
            "calculate_circuit", dict(target="current_design"), []
        )
        self.assertEqual(summary["report_sha256"], fingerprint(r))
        self.assertEqual(self.lookup.call_count, 3)

    def test_swapped_missing_extra_and_wrong_package(self):
        pins = self.part["pins"]
        pins[0]["name"], pins[1]["name"] = "G", "D"
        self.blocked(None, "Q1.1 expected G")
        pins[0]["name"], pins[1]["name"] = "D", "G"
        last = pins.pop()
        self.blocked(None, "Q1.2 expected S")
        pins.extend([last, dict(last, number="4")])
        self.blocked(None, "Q1.4 outside package")
        pins.pop()
        self.part["package"] = "SOT-23-5"
        self.blocked(None, "requested_package_mismatch")

    def test_scope_and_age_checked_before_query(self):
        records = self.records()
        for key in records["Q1"]["binding"]:
            bad = deepcopy(records)
            bad["Q1"]["binding"][key] = "changed"
            self.blocked(bad, "binding mismatch")
        for age in (86400, -1000):
            bad = deepcopy(records)
            bad["Q1"]["issued_at"] -= age
            self.blocked(bad, "expired or invalid")
        self.blocked({}, "reference set")
        self.design["notes"] = "new revision"
        self.blocked(records, "binding mismatch")
        self.assertEqual(self.lookup.call_count, 1)

    def test_same_sku_different_refs(self):
        self.design["parts"].append(dict(self.part, ref="Q2"))
        records = self.records()
        self.blocked(dict(Q1=records["Q2"], Q2=records["Q1"]), "binding mismatch")
        self.assertEqual(self.lookup.call_count, 2)

    def test_rehashed_claim_and_current_library_change(self):
        records = self.records()
        fake = deepcopy(records)
        row = fake["Q1"]
        row["result"]["documents"][0]["pin_page"] = 1
        del row["id"]
        row["id"] = fingerprint(row)
        self.blocked(fake, "replay mismatch")
        self.library["component"]["symbol"]["uuid"] = "replaced"
        self.blocked(records, "replay mismatch")
        self.library["pins"][0]["name"] = "D"
        self.blocked(records, "pin_mismatch")

    def test_pdf_rechecked_and_missing_source_pending(self):
        records = self.records()
        next((self.cache / "cache").glob("*.pdf")).write_bytes(b"changed")
        r = self.check(records)
        self.assertEqual((r["matched"], r["pending"]), ({}, ["Q1"]))
        self.assertIn(
            "invalid_cache", r["component_evidence"]["Q1"]["result"]["reasons"]
        )

    def test_no_fallback_or_model_supplied_source(self):
        self.part.update(
            mpn="2N7002",
            manufacturer="onsemi",
            package="SOT-23",
            evidence={"state": "matched"},
        )
        r = review(self.data(), report=self.plan, **self.inputs)
        self.assertEqual((r["matched"], r["pending"], r["sources"]), ({}, ["Q1"], {}))
        self.lookup.assert_not_called()
        self.blocked(None, "library_mpn_mismatch")
        del self.part["lcsc_id"]
        self.assertEqual(self.check()["matched"], {"Q1": "2N7002"})
        self.assertEqual(self.lookup.call_count, 1)

    def test_plan_gate_before_library(self):
        with self.assertRaisesRegex(ValueError, "unapproved"):
            review(self.data(), report={}, cache=self.cache, **self.inputs)
        self.lookup.assert_not_called()
