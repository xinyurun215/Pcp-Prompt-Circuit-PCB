import tempfile
import unittest
from unittest.mock import patch
import pymupdf
from pcp_execution.documents import Documents, sources, pin_rows, identify

PART = dict(mpn="EX999", manufacturer="Nexperia", package="SOT23")


def sample(sku="EX999", first="XX", padding=0):
    with pymupdf.open() as doc:
        for _ in range(padding):
            doc.new_page().insert_text((50, 50), "irrelevant")
        for content in (
            f"{sku}\nPinning information\nPin Symbol Description\n1 {first} synthetic\n2 YY second\n3 ZZ third",
            f"{sku} SOT23 plastic, leaded; 3 terminals;\nQuick reference data\nVL load voltage TA = 25 C  9 V",
        ):
            doc.new_page().insert_text((50, 50), content)
        return doc.tobytes()


class DocumentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.docs = Documents(temp.name, PART)
        self.url = self.docs.urls[0]

    def test_pages_and_cache(self):
        with patch(
            "pcp_execution.vendor.download", return_value=sample(padding=4)
        ) as download:
            d = self.docs.fetch(self.url)
            self.assertEqual(d, self.docs.fetch(self.url))
            self.assertEqual(download.call_count, 1)
        self.assertEqual(d["order"]["page"], 6)
        n = self.docs.search(d, "pinning")["hits"][0]["page"]
        self.assertEqual(n, 5)
        self.assertEqual(self.docs.read(d, n)["pins"]["1"]["symbol"], "XX")
        p = self.docs.read(d, 6)["parameters"][0]
        self.assertIn("25 C", p["conditions"][0])
        self.assertIn("9 V", p["quote"])
        with self.assertRaises(ValueError):
            self.docs.read(d, 7)

    def test_bad_origin_and_bad_pdf(self):
        with patch("pcp_execution.vendor.download", return_value=b"<html>") as mock:
            d = self.docs.safe_fetch("https://www.ti.com.evil.invalid/x.pdf")
            self.assertEqual(d["state"], "unverified")
            mock.assert_not_called()
            self.assertEqual(self.docs.safe_fetch(self.url)["state"], "unverified")
        self.assertEqual(sources(dict(PART, manufacturer="unknown")), [])
        self.assertEqual(sources(dict(PART, mpn="../abc")), [])

    def test_nonexistent_exact_mpn(self):
        with patch("pcp_execution.vendor.download", return_value=sample("EX999X")):
            self.assertEqual(self.docs.fetch(self.url)["state"], "unverified")

    def test_package_mismatch(self):
        wrong = Documents(self.docs.cache, dict(PART, package="SOT-23-5"))
        with patch("pcp_execution.vendor.download", return_value=sample()):
            self.assertEqual(wrong.fetch(self.url)["reason"], "package_mismatch")

    def test_multiple_columns(self):
        part = dict(mpn="FA112XYZR", manufacturer="TI", package="SOIC-2")
        row = "FA112XYZR SOIC XYZ 2"
        order = identify(part, {12: row})
        text = "Pin Functions: FA112\nNAME ABC XYZ\nAAA 1 2 Input\nBBB 2 1 Output"
        self.assertEqual(pin_rows(text, order, part)["1"]["symbol"], "BBB")
        for corrupt in (
            text.replace("XYZ", "YYY"),
            text.replace("BBB 2 1", "BBB 2 2"),
            text.replace("FA112", "FA119"),
        ):
            self.assertFalse(pin_rows(corrupt, order, part))
        with self.assertRaises(ValueError):
            identify(part, {12: row, 13: row.replace("XYZ 2", "ABC 3")})

    def test_shared_numbered_package_table_requires_matching_family_and_drawing(self):
        part = dict(mpn="FA1232DR", manufacturer="TI", package="SOIC-2")
        order = identify(part, {3: "FA1232DR Active Production SOIC (D) | 2"})
        text = ("FA1232, FA1242\nPin Functions: FA12x2 Dual\n"
                "Figure 4-1. D, PW Packages\n2-Pin SOIC, TSSOP\n"
                "NAME NO.\nIN1– 2 I Minus\nOUT1 1 O Output")
        self.assertEqual(pin_rows(text, order, part)["2"]["symbol"], "IN1-")
        for bad in [text.replace("FA1232", "FA1234"), text.replace("12x2", "12x3"),
                    text.replace("D, PW", "K, PW"), text.replace("2-Pin", "4-Pin"),
                    text + "\nOUT2 1 O Wrong"]:
            self.assertFalse(pin_rows(bad, order, part))

    def test_http_identity_and_denial(self):
        from email.message import Message
        from urllib.error import HTTPError
        from unittest.mock import MagicMock
        from pcp_execution.vendor import transport_log

        for status in (403, 567, 302):
            headers = Message()
            headers["Content-Type"] = "text/html; charset=utf-8"
            headers["Set-Cookie"] = "private"
            headers["Via"] = "sensitive"
            body = MagicMock()
            error = HTTPError(self.url, status, "private", headers, body)
            log = {}
            token = transport_log.set(log)
            try:
                with patch("pcp_execution.vendor.request.build_opener") as build:
                    op = build.return_value
                    op.open.side_effect = error
                    result = self.docs.safe_fetch(self.url)
                    self.assertEqual(
                        (result["state"], result["reason"]),
                        ("unverified", f"HTTP {status}"),
                    )
                    op.open.assert_called_once()
                    req = op.open.call_args.args[0]
                    self.assertEqual(req.full_url, self.url)
                    self.assertTrue(req.get_header("User-agent").startswith("PCP-"))
                    self.assertIn("application/pdf", req.get_header("Accept"))
                    self.assertIsNone(
                        build.call_args.args[0].redirect_request(
                            req, None, 302, "", headers, "https://untrusted.invalid"
                        )
                    )
                    body.read.assert_not_called()
            finally:
                transport_log.reset(token)
            self.assertEqual(log["status"], status)
            self.assertTrue(log["via_present"])
            self.assertNotIn("sensitive", str(log))
            self.assertNotIn("private", str(log))
            self.assertNotIn("transport", result)
            self.assertFalse(self.docs.index(self.url).exists())

    def test_default_transport_validates_bytes_and_cache(self):
        from email.message import Message

        data = sample()
        with patch("pcp_execution.vendor.request.build_opener") as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.headers = Message()
            response.headers["Content-Type"] = "application/pdf"
            response.code = 200
            response.read.return_value = data
            response.headers["Content-Length"] = str(len(data) + 1)
            self.assertEqual(self.docs.safe_fetch(self.url)["reason"], "truncated_pdf")
            self.assertFalse(self.docs.index(self.url).exists())
            response.headers.replace_header("Content-Length", str(len(data)))
            d = self.docs.fetch(self.url)
            self.assertEqual(d["state"], "identified")
            self.assertEqual(self.docs.fetch(self.url), d)
            self.assertEqual(build.call_count, 2)

    def test_preflight_skips_unavailable_and_known(self):
        from run_v2 import main

        entries = [(dict(PART, mpn=k), None, None) for k in ("EX111", "EX222", "EX333")]
        with patch("sys.argv", ["run_v2.py", "--case", "new", "--preflight"]), patch(
            "run_v2.cases", return_value=entries
        ), patch("probe_v2.probe", return_value=[]) as probe, patch(
            "run_v2.live_client"
        ) as client, patch(
            "builtins.print"
        ):
            self.assertEqual(main(), 2)
            probe.assert_called_once_with(entries[1:])
            client.assert_not_called()

    def test_pending_group_auto_preflight(self):
        from run_v2 import main
        from v2_cases import cases, st_cases

        with patch("sys.argv", ["run_v2.py", "--case", "pending"]), patch(
            "probe_v2.probe", return_value=[]
        ) as probe, patch("run_v2.live_client") as client, patch("builtins.print"):
            self.assertEqual(main(), 2)
            probe.assert_called_once_with(list(cases())[1:] + list(st_cases()))
            client.assert_not_called()

    def test_integrity(self):
        with patch("pcp_execution.vendor.download", return_value=sample()):
            d = self.docs.fetch(self.url)
        (self.docs.cache / (d["sha256"] + ".pdf")).write_bytes(sample(first="Fake"))
        with self.assertRaisesRegex(ValueError, "invalid_cache"):
            self.docs.read(d, 1)


def grid_pdf(number="2(1)", family="DEMO987"):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((44, 100), "DEMO987TR   -40 to +85   LGA-3\nreel")
        doc.new_page().insert_text((40, 100), "unrelated")
        page = doc.new_page()
        page.insert_text((42, 60), family + "  Pin description")
        for y in range(90, 291, 50):
            page.draw_line((40, y), (500, y))
        for x in (40, 120, 260, 500):
            page.draw_line((x, 90), (x, 290))
        for i, row in enumerate(
            [
                ("Pin#", "Name", "Function"),
                ("1", "CTRL", "Synthetic function"),
                (number, "AUX1\nAUX2", "Two modes"),
                ("3", "RTN", "Reference"),
            ]
        ):
            for x, value in zip((55, 140, 280), row):
                page.insert_text((x, 108 + 50 * i), value)
        return doc.tobytes()


class GridTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.part = dict(
            mpn="DEMO987TR", manufacturer="STMicroelectronics", package="LGA-3"
        )
        self.docs = Documents(tmp.name, self.part)
        self.url = self.docs.urls[0]

    def test_multiline_and_footnote(self):
        self.assertEqual(
            self.url, "https://www.st.com/resource/en/datasheet/demo987.pdf"
        )
        with patch("pcp_execution.vendor.download", return_value=grid_pdf()):
            d = self.docs.fetch(self.url)
        n = self.docs.search(d, "Pin description")["hits"][0]["page"]
        self.assertEqual(n, 3)
        rows = self.docs.read(d, n)["pins"]
        self.assertIn("2(1)", rows["2"]["quote"])
        self.assertEqual(
            self.docs.verify_table(d, n), {"1": "CTRL", "2": "AUX1/AUX2", "3": "RTN"}
        )

    def test_wrong_device_or_duplicate_pin(self):
        for pdf in (grid_pdf(number="1"), grid_pdf(family="DEMO987B")):
            with patch("pcp_execution.vendor.download", return_value=pdf):
                d = self.docs.fetch(self.url, refresh=True)
            self.assertFalse(self.docs.read(d, 3)["pins"])
            with self.assertRaisesRegex(ValueError, "missing_evidence"):
                self.docs.verify_table(d, 3)

    def test_blind_group(self):
        from v2_cases import st_cases, cases
        from pcp_execution.document_review import DocumentTask

        self.assertEqual(
            [p["manufacturer"] for p, _, _ in list(cases())[1:]],
            ["Nexperia", "Nexperia"],
        )
        for part, c, d in st_cases():
            self.assertIsNone(c)
            self.assertIsNone(d)
            t = DocumentTask(part, self.docs.cache)
            ctx, tools = t.project([])
            self.assertNotIn("declared", ctx)
            self.assertNotIn("pin_tables", ctx)
            self.assertNotIn("verify_pins", [x["function"]["name"] for x in tools])
            self.assertNotIn(
                "search_components", [x["function"]["name"] for x in tools]
            )

    def test_st_command_runs_only_identified_and_keeps_new_parts_blind(self):
        from run_v2 import main
        from test_agent import response, read_json
        from pcp_execution.agent_runtime import restore
        from pcp_execution.document_review import DocumentTask

        root = self.docs.cache
        rows = [
            (self.part, None, None),
            (dict(self.part, mpn="OTHER123TR"), None, None),
        ]
        requests = []

        def send(body):
            requests.append(body)
            if len(requests) == 1:
                return response("fetch_datasheet", {"candidate": 1})
            if len(requests) == 2:
                return response("search_document", {"keyword": "Pin description"})
            if len(requests) == 3:
                return response("read_document_section", {"page": 3})
            return response(
                "verify_pins",
                dict(
                    page=3,
                    mismatches=[],
                    pins=[
                        dict(number=str(i), symbol=k)
                        for i, k in enumerate(["CTRL", "AUX1/AUX2", "RTN"], 1)
                    ],
                ),
            )

        with patch("sys.argv", ["run_v2.py", "--case", "st", "--preflight"]), patch(
            "run_v2.st_cases", return_value=rows
        ), patch("run_v2.live_client", return_value=send), patch(
            "run_v2.CACHE", root
        ), patch(
            "probe_v2.CACHE", root
        ), patch(
            "run_v2.EVIDENCE", root
        ), patch(
            "probe_v2.EVIDENCE", root
        ), patch(
            "builtins.print"
        ), patch(
            "pcp_execution.vendor.download",
            side_effect=[grid_pdf(), ValueError("HTTP 403")],
        ) as download:
            self.assertEqual(main(), 2)
            self.assertEqual(download.call_count, 2)
            (folder,) = root.glob("live-*")
            self.assertEqual(read_json(folder / "summary.json")["status"], "documented")
            self.assertEqual(
                restore(DocumentTask(self.part, root), folder)[1], "documented"
            )
        self.assertEqual(len(requests), 4)
        self.assertNotIn("AUX1", str(requests[:3]))
        self.assertNotIn("OTHER123TR", str(requests))
