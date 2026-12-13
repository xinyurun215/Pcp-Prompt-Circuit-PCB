import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
from test_agent import response, run, restore, read_json
from test_documents import sample, PART
from pcp_execution.document_review import DocumentTask

FETCH = ("fetch_datasheet", dict(candidate=1))
READ = ("read_document_section", dict(page=1))
SEARCH = ("search_document", dict(keyword="pinning"))
STOP = ("request_clarification", dict(issue="source"))


def claim(bad=(), symbol="XX"):
    return "verify_pins", dict(
        page=1,
        pins=[
            dict(number=str(i), symbol=s) for i, s in enumerate([symbol, "YY", "ZZ"], 1)
        ],
        mismatches=list(bad),
    )


class V2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"
        self.task = DocumentTask(PART, self.cache)
        mock = patch("pcp_execution.vendor.download", return_value=sample())
        self.download = mock.start()
        self.addCleanup(mock.stop)

    def candidate(self, swap=False, version=1):
        pins = claim()[1]["pins"]
        row = dict(
            PART, pins=[dict(number=p["number"], name=p["symbol"]) for p in pins]
        )
        if swap:
            row["pins"][0]["name"], row["pins"][1]["name"] = "YY", "XX"
        return DocumentTask(
            PART, self.cache, candidate=row, design=dict(parts=[row], version=version)
        )

    def play(self, *actions, task=None, out="run", resume=None, budget=12):
        self.requests = []
        self.path = self.root / out

        def send(req):
            self.requests.append(req)
            return response(*actions[len(self.requests) - 1])

        with redirect_stdout(StringIO()):
            result = run(
                task or self.task,
                send,
                self.path,
                budget=budget,
                mode="fixture",
                resume=resume,
            )
        self.assertFalse(result["release"])
        return result["status"]

    def test_choices_and_blind_lookup(self):
        self.assertEqual(self.play(FETCH, READ, claim()), "documented")

        def tools(index):
            return {t["function"]["name"] for t in self.requests[index]["tools"]}

        self.assertEqual(
            tools(0), {"search_datasheet", "fetch_datasheet", "request_clarification"}
        )
        self.assertEqual(
            tools(1),
            {"read_document_section", "search_document", "request_clarification"},
        )
        self.assertIn("verify_pins", tools(2))
        self.assertIn("search_document", tools(2))
        self.assertNotIn("XX", str(self.requests[:2]))
        self.assertEqual(
            self.play(
                ("search_datasheet", dict(mpn=PART["mpn"])),
                FETCH,
                SEARCH,
                READ,
                claim(),
                out="long",
            ),
            "documented",
        )
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.play(STOP, out="stop"), "unverified")

    def test_swap_and_positive(self):
        self.assertEqual(
            self.play(FETCH, READ, claim(), task=self.candidate()), "pin_match"
        )
        self.assertEqual(
            self.play(
                FETCH, READ, claim(["1", "2"]), task=self.candidate(True), out="swap"
            ),
            "pin_mismatch",
        )
        self.assertEqual(
            self.play(FETCH, READ, claim(), task=self.candidate(True), out="lie"),
            "blocked",
        )

    def test_forged_pins_and_authority(self):
        for i, actions in enumerate(
            (
                (FETCH, READ, claim(symbol="FAKE")),
                (FETCH, claim()),
                (("approve", {}),),
                (("shell", {}),),
                (("fetch_datasheet", dict(candidate=1, url="https://other.invalid")),),
                (FETCH, SEARCH, SEARCH),
            )
        ):
            self.assertEqual(self.play(*actions, out=str(i)), "blocked")
        self.assertEqual(
            self.play(
                FETCH,
                task=DocumentTask(PART, self.cache, permissions={"clarify"}),
                out="no",
            ),
            "blocked",
        )

    def test_missing_source(self):
        t = DocumentTask(dict(PART, manufacturer="unknown"), self.cache)
        self.assertEqual(
            self.play(("search_datasheet", dict(mpn=PART["mpn"])), STOP, task=t),
            "unverified",
        )
        self.download.assert_not_called()
        self.download.side_effect = OSError(11001, "DNS")
        self.assertEqual(self.play(FETCH, STOP, out="dns"), "unverified")
        self.assertNotIn("verify_pins", str(self.requests[-1]["tools"]))

    def test_wrong_part_and_package(self):
        self.assertEqual(self.play(FETCH, READ, claim()), "documented")
        for identity in (
            dict(PART, mpn="OTHER"),
            dict(PART, package="SO8"),
            dict(PART, manufacturer="TI"),
        ):
            with self.assertRaisesRegex(ValueError, "scope_mismatch"):
                restore(DocumentTask(identity, self.cache), self.path)

    def test_persist_resume_and_version(self):
        t = self.candidate()
        self.assertEqual(self.play(FETCH, READ, task=t, budget=2), "budget_exhausted")
        old = self.path
        m = read_json(old / "memory.json")
        self.assertEqual(m["progress"], "budget_exhausted")
        self.assertEqual(len(m["documents"]), 1)
        self.assertIn("pin_review_incomplete", m["unresolved"])
        self.assertEqual(len(m["history"]), 2)
        (old / "memory.json").write_text('{"progress":"approved"}', "utf8")
        self.assertEqual(
            self.play(claim(), task=t, resume=old, out="restored"), "pin_match"
        )
        self.assertEqual(len(self.requests), 1)
        m = read_json(self.path / "memory.json")
        self.assertEqual(m["confirmed"][-1]["pins"]["1"], "XX")
        self.assertEqual(m["unresolved"], [])
        self.assertEqual(m["confirmed"][-1]["source_id"], m["history"][1]["id"])
        self.assertEqual(self.download.call_count, 1)
        with self.assertRaisesRegex(ValueError, "scope_mismatch"):
            restore(self.candidate(version=2), self.path)
        self.download.return_value = sample(first="Changed")
        t.docs.fetch(t.docs.urls[0], refresh=True)
        with self.assertRaisesRegex(ValueError, "invalid_evidence"):
            restore(t, self.path)

    def test_restore_never_downloads(self):
        self.play(FETCH, READ, claim())
        self.task.docs.index(self.task.docs.urls[0]).unlink()
        with self.assertRaisesRegex(ValueError, "invalid_evidence"):
            restore(self.task, self.path)
        self.assertEqual(self.download.call_count, 1)

    def test_expired_evidence(self):
        self.play(FETCH, READ, claim())
        from time import time

        with patch("pcp_execution.documents.time.time", return_value=time() + 90000):
            with self.assertRaisesRegex(ValueError, "invalid_evidence"):
                restore(self.task, self.path)
        self.assertEqual(self.download.call_count, 1)

    def test_unread_conflicting_table(self):
        import pymupdf

        with pymupdf.open(stream=sample(), filetype="pdf") as doc:
            with pymupdf.open(stream=sample(first="Fake"), filetype="pdf") as other:
                doc.insert_pdf(other, from_page=0, to_page=0)
            self.download.return_value = doc.tobytes()
        self.assertEqual(self.play(FETCH, READ, claim()), "blocked")
        self.assertEqual(
            read_json(self.path / "03/metrics.json")["error"], "conflicting_evidence"
        )

    def test_optional_identity_lookup(self):
        from pcp_execution.vendor import TABLE

        mpn = next(iter(TABLE))
        t = DocumentTask(dict(mpn=mpn, **TABLE[mpn]), self.cache)
        self.assertEqual(
            self.play(("search_components", dict(mpn=mpn)), STOP, task=t), "unverified"
        )
        self.assertNotIn("pins", read_json(self.path / "01/evidence.json")["result"])
        self.assertIn("fetch_datasheet", str(self.requests[0]))
