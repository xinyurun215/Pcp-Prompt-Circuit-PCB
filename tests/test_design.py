"""Offline transport and approvals for the desktop design agent."""

from copy import deepcopy
import json
import os
from subprocess import CompletedProcess, TimeoutExpired
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from examples.fixture_io import hold_inputs
from examples.proposals import proposal
from order_design import prepare, save_approved, approval_text
import order_window as ui
from pcp_execution.agent_runtime import store
from pcp_execution import codex_design as codex
from pcp_execution.design import generate, load_plan
from pcp_execution.review import review
from pcp_planning.__main__ import read_json
from test_agent import response

KEYS = ["press_on", "release_off", "front_visible"]
PART = dict(lcsc_id="C123", manufacturer="Fixture", mpn="X-1", package="P2")
PINS = [dict(number="1", name="A"), dict(number="2", name="B")]
SYMBOL = dict(name="X", uuid="x", libraryUuid="lib")
MATCH = dict(
    state="matched",
    version="test",
    component=dict(
        **PART, uuid="x", libraryUuid="lib", symbol=SYMBOL, footprint=SYMBOL
    ),
    pins=[dict(p, part="") for p in PINS],
)
LOOKUP = response("lookup_eda_component", {"keyword": "X-1"})
BOARD = dict(
    schema="pcp.design.v1",
    work_order_id="hold",
    rationale="fixture",
    assumptions=[],
    pending=["manual"],
    parts=[
        dict(
            **PART,
            ref=ref,
            value="X",
            modules=["io"],
            pins=[dict(pin, net=pin["name"]) for pin in PINS],
        )
        for ref in ("X1", "X2")
    ],
)


def desktop(path):
    source = hold_inputs()
    order = source["order"]
    store(path / "order.json", order)
    with (
        patch.dict(os.environ, {ui.local_key.ENV: "offline"}),
        patch.object(ui, "ChatProducer") as producer,
    ):
        producer.return_value.propose.return_value = proposal("hold")
        producer.return_value.request_json.side_effect = [
            dict(
                checked=KEYS,
                findings=[],
                expected_leaves=source["current_review"]["expected_leaves"],
            ),
            dict(
                modules=[
                    dict(
                        id="io",
                        kind="hardware",
                        description="Test",
                        requirements=KEYS,
                        dependencies=[],
                    )
                ],
                decisions=[],
                links=[],
                resources=[
                    dict(
                        provider="external",
                        consumer="io",
                        kind="power",
                        basis="external supply",
                    )
                ],
            ),
        ]
        req, draft = ui.generate(order, path, lambda _: None)
    return order, req, draft


class DesignTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.desktop = desktop(self.root)
        self.inputs, self.report = prepare(self.root, *self.desktop)
        self.folder = save_approved(self.root, self.inputs, self.report)
        self.out = self.root / "run"
        mock = patch("pcp_execution.eda_library.lookup", return_value=MATCH)
        self.lookup = mock.start()
        self.addCleanup(mock.stop)

    def play(self, answers, **kw):
        self.send = Mock(side_effect=answers)
        return generate(self.folder, self.out, send=self.send, **kw)

    def test_approval_bound_to_reviewed_plan(self):
        self.assertEqual(self.report["blockers"], [dict(code="approval_missing")])
        self.assertIn("external supply", approval_text(self.inputs, self.report))
        self.inputs["candidate"]["modules"][0]["description"] = "changed"
        with self.assertRaisesRegex(ValueError, "changed_plan"):
            save_approved(self.root, self.inputs, self.report)

    def test_missing_review_or_changed_preview(self):
        with self.assertRaises(ValueError):
            prepare(
                self.root, *self.desktop[:2], dict(self.desktop[2], draft_batches=[])
            )
        next(self.root.glob("review-*.json")).unlink()
        with self.assertRaises(FileNotFoundError):
            prepare(self.root, *self.desktop)

    def test_each_stale_input_stops_before_transport(self):
        for name in [
            "order",
            "requirements",
            "candidate",
            "current_review",
            "approval",
            "plan",
        ]:
            path = self.folder / (name + ".json")
            before = path.read_bytes()
            path.write_text("{}", encoding="utf8")
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "changed_plan"),
            ):
                self.play([])
            self.send.assert_not_called()
            path.write_bytes(before)
        self.assertFalse(self.out.exists())

    def test_revocation_during_response(self):
        def revoke(_):
            (self.folder / "approval.json").unlink()
            return LOOKUP

        result = generate(self.folder, self.out, send=revoke)
        self.assertEqual(result["stop_reason"], "changed_plan")
        self.lookup.assert_not_called()
        self.assertFalse((self.out / "design.json").exists())

    def test_one_tool_and_no_approval_or_write(self):
        double = deepcopy(LOOKUP)
        double["choices"][0]["message"]["tool_calls"].append(
            response("approve", {})["choices"][0]["message"]["tool_calls"][0]
        )
        for index, answer in enumerate(
            [
                double,
                response("approve", {}),
                response("write_project", {}),
                response("submit_design", BOARD),
                dict(LOOKUP, model="other"),
            ]
        ):
            self.out = self.root / str(index)
            result = self.play([answer])
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["tool_calls"], 0)
            self.assertFalse((self.out / "design.json").exists())
        self.lookup.assert_not_called()

    def test_scoped_context_exact_bytes_and_review_interop(self):
        store(self.folder / "design.json", {"old": "LEAK_MARKER"})
        raw = json.dumps(BOARD, indent=3) + "\n"
        final = response("submit_design", BOARD)
        final["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = raw
        first = json.dumps(LOOKUP, indent=2).encode()
        result = self.play([first, response("crosscheck_component", PART), final])
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual(result["tool_calls"], 3)
        self.assertFalse(result["release"])
        self.assertIsNone(result["totals"])
        self.assertEqual((self.out / "01/response.json").read_bytes(), first)
        data = (self.out / "design.json").read_bytes()
        self.assertEqual(data, raw.encode())
        calls = [c.args[0] for c in self.send.call_args_list]
        self.assertNotIn("LEAK_MARKER", str(calls))
        self.assertNotIn("X-1", str(calls[0]))
        self.assertEqual(
            {t["function"]["name"] for t in calls[0]["tools"]},
            {"lookup_eda_component", "crosscheck_component"},
        )
        history = json.loads(calls[-1]["messages"][1]["content"])["history"]
        self.assertEqual(history[0]["pins"], PINS)
        self.assertEqual(history[-1]["crosscheck"], "unverified")
        inputs, report, binding = load_plan(self.folder)
        self.assertEqual(
            read_json(self.out / "binding.json")["plan_sha256"], binding["plan_sha256"]
        )
        self.assertEqual(review(data, report=report, **inputs)["pending"], ["X1", "X2"])
        with self.assertRaises(FileExistsError):
            self.play([])

    def test_bad_candidates_kept_only_in_raw_trace(self):
        for index, case in enumerate(
            ["mpn", "pin", "ref", "module", "order", "release", "net"]
        ):
            d = deepcopy(BOARD)
            p = d["parts"][0]
            if case == "mpn":
                p["mpn"] = "other"
            if case == "pin":
                p["pins"].pop()
            if case == "ref":
                p["ref"] = "x2"
            if case == "module":
                p["modules"] = ["other"]
            if case == "order":
                d["work_order_id"] = "foreign"
            if case == "release":
                d["release"] = True
            if case == "net":
                for a in p["pins"]:
                    a["net"] += "X"
            self.out = self.root / str(index)
            result = self.play([LOOKUP, response("submit_design", d)])
            self.assertEqual(result["status"], "blocked", case)
            self.assertTrue((self.out / "02/response.json").is_file())
            self.assertFalse((self.out / "design.json").exists())

    def test_distinct_misses_and_repetition(self):
        self.lookup.return_value = dict(
            state="no_match",
            version="v",
            reason="empty",
            candidates=[],
            truncated=False,
        )
        second = response("lookup_eda_component", dict(keyword="Y"))
        result = self.play([LOOKUP, second, LOOKUP])
        self.assertEqual(result["tool_calls"], 2)
        self.assertEqual(result["stop_reason"], "no_progress")

    def test_failed_connection_stops_without_spending_another_turn(self):
        self.lookup.return_value = dict(state="session_failed",stage="doctor",
                                        reason="not_connected")
        result = self.play([LOOKUP])
        self.assertEqual(result["stop_reason"],"eda_session_failed")
        self.assertEqual(result["calls"],1)
        self.assertEqual(read_json(self.out/"01/evidence.json")["result"],self.lookup.return_value)

    def test_bad_search_can_change_query_but_proves_nothing(self):
        failure = dict(state="session_failed",stage="search",reason="incomplete_library_response")
        self.lookup.side_effect = [failure,MATCH]
        result = self.play([LOOKUP,response("lookup_eda_component",{"keyword":"Y"}),
                            response("submit_design", BOARD)])
        self.assertEqual(result["status"],"candidate_submitted")
        after = self.send.call_args_list[1].args[0]
        self.assertNotIn("submit_design",[tool["function"]["name"] for tool in after["tools"]])
        self.assertEqual(json.loads(after["messages"][1]["content"])["history"][0]["stage"],"search")

    def test_repeated_unavailable_service_stops(self):
        self.lookup.return_value = dict(state="session_failed",stage="search",reason="incomplete_library_response")
        result = self.play([LOOKUP,response("lookup_eda_component",{"keyword":"Y"})])
        self.assertEqual(result["stop_reason"],"eda_session_failed")
        self.assertEqual(result["calls"],2)

    def test_budget_and_metrics(self):
        result = self.play([dict(LOOKUP, usage=dict(total_tokens=42))], budget=1)
        self.assertEqual(result["stop_reason"], "budget_exhausted")
        self.assertEqual(result["totals"], {"total_tokens": 42})
        metrics = read_json(self.out / "01/metrics.json")
        self.assertIn("JLCEDA", metrics["source"])
        self.assertIn("tool_ms", metrics)
        self.assertFalse((self.out / "design.json").exists())

    def codex_run(self, *results):
        with (
            patch.object(codex, "executable", return_value="codex.exe"),
            patch.dict(os.environ, {"OPENAI_API_KEY": "unused", "CODEX_API_KEY": "unused"}),
            patch.object(codex.subprocess, "run", side_effect=results) as process,
            patch("pcp_execution.design.live_client", side_effect=AssertionError("fallback")),
        ):
            result = generate(self.folder, self.out, model=codex.MODEL)
        for call in process.call_args_list:
            self.assertNotIn("OPENAI_API_KEY", call.kwargs["env"])
            self.assertNotIn("CODEX_API_KEY", call.kwargs["env"])
        return process, result

    LOGIN = CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")

    def test_read_batch_one_decision_per_round(self):
        batch = deepcopy(LOOKUP)
        calls = batch["choices"][0]["message"]["tool_calls"]
        for keyword in ("Y", "Z", "W"):
            msg = response("lookup_eda_component", {"keyword":keyword})["choices"][0]["message"]
            calls.extend(msg["tool_calls"])
        original = json.dumps(batch,indent=2).encode()
        result = self.play([original,original,response("submit_design",BOARD)])
        self.assertEqual(result["status"],"candidate_submitted")
        self.assertEqual(result["tool_calls"],3)
        self.assertEqual([c.args[1]["keyword"] for c in self.lookup.call_args_list],["X-1","Y"])
        self.assertEqual((self.out/"01/response.json").read_bytes(),original)
        self.assertEqual(read_json(self.out/"02/metrics.json")["selected_index"],1)
        context = json.loads(self.send.call_args_list[1].args[0]["messages"][1]["content"])
        self.assertEqual(len(context["history"]),1)
        self.assertEqual([row["args"]["keyword"] for row in context["not_executed"]],["Y","Z","W"])

    def test_duplicate_reads_use_one_lookup_and_submit_stays_separate(self):
        batch = deepcopy(LOOKUP)
        calls = batch["choices"][0]["message"]["tool_calls"]
        calls *= 2
        mixed = deepcopy(batch)
        mixed["choices"][0]["message"]["tool_calls"].extend(
            response("submit_design",BOARD)["choices"][0]["message"]["tool_calls"]
        )
        result = self.play([batch,mixed])
        self.assertEqual(result["stop_reason"],"require_single_tool")
        self.lookup.assert_called_once()
        self.assertFalse((self.out/"design.json").exists())

    @staticmethod
    def turn(text, *extra):
        item = dict(type="agent_message", text=text)
        events = [*extra, dict(type="item.completed", item=item),
                  dict(type="turn.completed", usage=dict(input_tokens=11, output_tokens=5))]
        return CompletedProcess([], 0, "\n".join(map(json.dumps, events)).encode(), b"")

    def test_codex_turns_bound_and_verbatim(self):
        raw = json.dumps(BOARD, indent=2) + "\n"
        first = json.dumps(dict(name="lookup_eda_component", arguments='{"keyword":"X-1"}'))
        last = json.dumps(dict(name="submit_design", arguments=raw))
        process, result = self.codex_run(self.LOGIN, self.turn(first), self.LOGIN, self.turn(last))
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual(result["model"], codex.MODEL)
        self.assertEqual(read_json(self.out/"binding.json")["model"], codex.MODEL)
        self.assertEqual(result["totals"]["total_tokens"], 32)
        self.assertEqual((self.out/"01/reply-1.txt").read_bytes(), first.encode())
        self.assertEqual((self.out/"design.json").read_bytes(), raw.encode())
        self.assertFalse(result["release"])
        for call in process.call_args_list[1::2]:
            args = call.args[0]
            self.assertIn('forced_login_method="chatgpt"', args)
            self.assertIn("--ignore-user-config", args)
            self.assertIn("read-only", args)
            self.assertIn(codex.MODEL, args)
        self.assertNotIn(b"X-1", process.call_args_list[1].kwargs["input"])
        self.assertIn(b"X-1", process.call_args_list[3].kwargs["input"])

    def test_codex_no_api_or_fallback(self):
        for i, (expected, calls) in enumerate([
            ("codex_login", [CompletedProcess([], 0, b"Logged in using API key", b"")]),
            ("codex_access", [self.LOGIN, CompletedProcess([], 1, b"", b"Error: denied (os error 5)")]),
            ("codex_timeout", [self.LOGIN, TimeoutExpired("cli", 300)]),
            ("codex_activity", [self.LOGIN, self.turn("{}", dict(type="item.started", item=dict(type="command_execution")))]),
            ("require_single_tool", [self.LOGIN, self.turn("[]")]),
            ("tool_not_allowed", [self.LOGIN, self.turn('{"name":"approve","arguments":"{}"}')]),
        ]):
            with self.subTest(expected):
                self.out = self.root / str(i)
                process, result = self.codex_run(*calls)
                self.assertEqual(process.call_count, len(calls))
                self.assertEqual(result["stop_reason"], expected)
                self.assertEqual(result["tool_calls"], 0)
                self.assertFalse((self.out/"design.json").exists())

    def test_codex_metadata_warning_is_not_model_switch(self):
        raw = json.dumps(dict(name="lookup_eda_component", arguments='{"keyword":"X-1"}'))
        first = self.turn(raw,dict(type="thread.started",model=None),
                          dict(type="item.completed",item=dict(type="todo_list")))
        first.stderr = (b"Model metadata for requested model not found. Defaulting to fallback metadata.\n"
                        b"model=gpt-6.2-sol websocket fallback to HTTP")
        with patch.object(codex, "executable", return_value="codex.exe"), patch.object(
            codex.subprocess,"run",side_effect=[self.LOGIN,first]
        ):
            result = generate(self.folder,self.out,model=codex.MODEL,budget=1)
        self.assertEqual(result["tool_calls"],1)
        self.assertTrue(read_json(self.out/"01/codex-status.json")["metadata_fallback"])

    def test_codex_blocks_but_counts_received_message(self):
        raw = json.dumps(dict(name="lookup_eda_component", arguments='{"keyword":"X-1"}'))
        fallback = self.turn(raw)
        fallback.stderr = b"WARNING model fallback to another model"
        for i,(expected,turn) in enumerate([
            ("codex_model_mismatch", self.turn(raw,dict(type="thread.started",model="other"))),
            ("codex_activity",self.turn(raw,dict(type="item.updated",item=dict(type="command_execution")))),
            ("codex_fallback",fallback),
        ]):
            self.out = self.root/str(i)
            _,result = self.codex_run(self.LOGIN,turn)
            self.assertEqual(result["responses"],1)
            self.assertEqual(result["totals"]["total_tokens"],16)
            self.assertEqual(result["stop_reason"],expected)
            self.assertEqual(read_json(self.out/"01/codex-status.json")["blocked"],expected)
            self.assertEqual(result["tool_calls"],0)
            self.lookup.assert_not_called()
