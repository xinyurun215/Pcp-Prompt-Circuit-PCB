from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.fixture_io import annotation, input_for, read, write
from examples.proposals import proposal
from pcp_requirements.service import assess

URL = "https://one.invalid:8443/v1/chat/completions"
KEY = "unused-fake-test-secret"


def response(candidate=None, **fields):
    content = json.dumps(proposal("hold") if candidate is None else candidate)
    choice = {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
    return {"choices": [choice], **fields}


class Chat(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.order, goal, supplements = input_for("hold")
        self.review = annotation("hold", self.order)
        (self.root / "goal").write_text(goal, encoding="utf-8")
        write(self.root / "review", self.review)
        self.args = ["--order-id", "hold", "--goal-file", str(self.root / "goal"),
                     "--supplement", "=".join(supplements[0]), "--endpoint", URL,
                     "--model", "local-a", "--key-env", "TEST_CHAT_KEY", "--timeout", "9",
                     "--out", str(self.root / "out")]
        env = patch.dict(os.environ, {"TEST_CHAT_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        mock = patch("http.client.HTTPSConnection")
        self.https = mock.start()
        self.addCleanup(mock.stop)
        self.conn = self.https.return_value
        self.reply = self.conn.getresponse.return_value
        self.reply.status = 200
        self.reply.length = None
        self.body(response())

    def body(self, value):
        self.reply.read.return_value = value if isinstance(value, bytes) else json.dumps(value).encode()

    def producer(self, url=URL, model="local-a", timeout=9):
        from pcp_requirements.chat_producer import ChatProducer
        return ChatProducer(url, model, "TEST_CHAT_KEY", timeout)

    def cli(self, code, *, review=True):
        from pcp_requirements.chat import main
        args = self.args + (["--review", str(self.root / "review")] if review else [])
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main(args), code)
        logs = stdout.getvalue() + stderr.getvalue()
        for private in (KEY, "secret-body", self.order["sources"]["goal"]["text"], "expected_leaves"):
            self.assertNotIn(private, logs)
        return json.loads(logs)

    def test_two_configurations_use_only_work_order_and_fixed_contract(self):
        for url, model, host in [(URL, "local-a", "one.invalid"),
                                 ("https://two.invalid/v1/chat/completions", "local-b", "two.invalid")]:
            result = assess(self.order, self.producer(url, model), self.review)
            self.assertTrue(result["handoff"]["ready"])
            self.assertEqual(self.https.call_args.args[0], host)
            self.assertEqual(self.https.call_args.kwargs["timeout"], 9)
            request = self.conn.request.call_args
            self.assertEqual(request.args[:2], ("POST", "/v1/chat/completions"))
            self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer " + KEY)
            message = json.loads(request.kwargs["body"])
            self.assertEqual(message["model"], model)
            self.assertFalse(message["stream"])
            self.assertEqual(json.loads(message["messages"][1]["content"]), self.order)
            self.assertNotIn("expected_leaves", str(message))
            self.assertNotIn(KEY, str(message))
        self.assertEqual(self.conn.request.call_count, 2)

    def test_unique_quote_with_extra_punctuation(self):
        doc = proposal("hold")
        doc["nodes"][2]["sources"][0]["end"] += 1
        self.body(response(doc))
        producer = self.producer()
        result = assess(self.order, producer, self.review)
        self.assertTrue(result["handoff"]["ready"])
        self.assertEqual(producer.info["span_corrections"], 1)
        self.assertEqual(self.conn.request.call_count, 1)

    def test_question_offset_fix_keeps_clarification_pending(self):
        doc = proposal("hold")
        doc["issues"] = [dict(key="action", kind="question", classification="unknown",
                              scope="function", question="灯亮多久？", affects=["press_on"],
                              sources=[dict(source="goal", start=0, end=8, quote="按住按钮时灯亮")])]
        self.body(response(doc))
        result = assess(self.order, self.producer(), ask_missing=True)
        self.assertTrue(result["validation"]["structure"]["passed"])
        self.assertEqual(result["issues"][0]["sources"][0]["end"], 7)
        self.assertFalse(result["handoff"]["ready"])

    def test_unique_quote_can_move_both_offsets(self):
        doc = proposal("hold")
        doc["nodes"][2]["sources"][0].update(start=3, end=10)
        self.body(response(doc))
        result = assess(self.order, self.producer(), self.review)
        self.assertTrue(result["handoff"]["ready"])

    def test_uncertain_citations_still_block(self):
        for change in (dict(quote="按钮", start=1, end=4), dict(quote="不存在"), dict(source="visibility"),
                       dict(start=False), dict(end=None)):
            with self.subTest(change=change):
                doc = proposal("hold")
                doc["nodes"][2]["sources"][0].update(change)
                self.body(response(doc))
                result = assess(self.order, self.producer(), self.review)
                self.assertFalse(result["validation"]["structure"]["passed"])

    def test_metadata_separate_from_original_report(self):
        self.body(response(model="served", usage={"prompt_tokens": 31, "completion_tokens": 17}))
        info = self.cli(0)
        self.assertEqual(info["requested_model"], "local-a")
        self.assertEqual(info["returned_model"], "served")
        self.assertEqual(info["usage"], {"prompt_tokens": 31, "completion_tokens": 17})
        self.assertGreaterEqual(info["elapsed_ms"], 0)
        report = read(self.root / "out")
        self.assertEqual(report["schema"], "pcp.requirements.v1")
        self.assertNotIn("elapsed_ms", report)
        self.assertTrue(report["handoff"]["ready"])

    def test_no_review_no_release_missing_usage_not_invented(self):
        info = self.cli(1, review=False)
        self.assertFalse(info["ready"])
        self.assertEqual(info["semantic"], "unreviewed")
        self.assertNotIn("usage", info)
        self.assertNotIn("returned_model", info)

    def test_model_cannot_declare_approval(self):
        self.body(response(dict(proposal("hold"), handoff={"ready": True}, review=self.review)))
        self.assertFalse(self.cli(2)["ready"])
        self.assertFalse(read(self.root / "out")["validation"]["structure"]["passed"])

    def test_stale_candidate_cannot_be_rebound(self):
        self.body(response(dict(proposal("hold"), source_sha256="0" * 64)))
        self.assertFalse(self.cli(2)["structure"])

    def test_semantic_reversal_fails_even_if_structure_passes(self):
        candidate = proposal("hold")
        candidate["nodes"][2]["acceptance"][0]["then"] = "secret-body"
        self.body(response(candidate))
        info = self.cli(1)
        self.assertTrue(info["structure"])
        self.assertEqual(info["semantic"], "failed")
        self.assertFalse(info["ready"])

    def test_existing_output_costs_no_request(self):
        (self.root / "out").write_bytes(b"keep")
        self.assertFalse(self.cli(2)["ready"])
        self.https.assert_not_called()
        self.assertEqual((self.root / "out").read_bytes(), b"keep")

    def test_config_fails_before_dispatch(self):
        from pcp_requirements.chat_producer import ChatError
        for url in ("", "http://one.invalid/path", "https://user:pass@one.invalid/path",
                    "https://one.invalid/#fragment", "https://one.invalid:0/path",
                    "https://one.invalid/\r\nheader", "https://one.invalid"):
            with self.subTest(url=url), self.assertRaises(ChatError):
                self.producer(url).propose(self.order)
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ChatError):
                self.producer(timeout=timeout).propose(self.order)
        with self.assertRaises(ChatError):
            self.producer(model=" ").propose(self.order)
        del os.environ["TEST_CHAT_KEY"]
        self.assertEqual(self.cli(2)["error"], "missing_api_key")
        self.https.assert_not_called()

    def test_http_failures_no_retry_redirect_or_error_body(self):
        self.body(b"secret-body")
        for count, status in enumerate([301, 307, 401, 429, 503], 1):
            self.reply.status = status
            info = self.cli(2)
            self.assertEqual(info["error"], f"http_{status}")
            self.assertFalse(info["ready"])
            self.assertEqual(self.conn.request.call_count, count)
        self.reply.read.assert_not_called()

    def test_timeout_and_connection_exception_are_sanitized(self):
        for exc, code in [(TimeoutError(KEY), "timeout"), (OSError("secret-body"), "transport_error")]:
            self.conn.request.side_effect = exc
            self.assertEqual(self.cli(2)["error"], code)
        self.assertEqual(self.conn.request.call_count, 2)

    def test_strict_response_and_candidate(self):
        for raw in (b"", b"\xff", b'{"choices":[],"choices":[]}', b"not JSON", b"null",
                    b'{"choices":[],"other":NaN}', b"x" * (8 * 1024 * 1024 + 1)):
            self.body(raw)
            self.assertFalse(self.cli(2)["ready"])
        for content in ("", "  ", "null", "[]", "{}", "~~~json\n{}\n~~~", '{"x":1,"x":2}',
                        '{"x":NaN}', '{"x":"\\ud800"}', '{"x":1e999}', '{"x":1} extra'):
            data = response()
            data["choices"][0]["message"]["content"] = content
            self.body(data)
            self.assertFalse(self.cli(2)["ready"])
            self.assertFalse((self.root / "out").exists())

    def test_truncation_refusal_tools_and_excess_choices(self):
        for field, value in [("finish_reason", "length"), ("finish_reason", None),
                             ("role", "user"), ("refusal", "secret-body"), ("tool_calls", [1]),
                             ("function_call", {"name": "secret-body"}), ("content", None)]:
            data = response()
            choice = data["choices"][0]
            (choice if field == "finish_reason" else choice["message"])[field] = value
            self.body(data)
            info = self.cli(2)
            self.assertFalse(info["ready"])
            if value == "length":
                self.assertEqual(info["error"], "truncated")
        data = response()
        data["choices"] *= 2
        self.body(data)
        self.assertFalse(self.cli(2)["ready"])

    def test_key_echo_does_not_escape_in_report_or_logs(self):
        candidate = proposal("hold")
        candidate["nodes"][0]["label"] = KEY
        self.body(response(candidate, model=KEY))
        self.assertFalse(self.cli(2)["ready"])
        self.assertFalse((self.root / "out").exists())
