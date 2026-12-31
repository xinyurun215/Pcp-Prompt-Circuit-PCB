"""Offline transport and approvals for the desktop design agent."""

from copy import deepcopy
import json
import os
from subprocess import CompletedProcess, TimeoutExpired
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch, Mock

from examples.fixture_io import hold_inputs
from examples.proposals import proposal
from order_design import prepare, save_approved, approval_text
import order_window as ui
from pcp_execution.agent_runtime import store
from pcp_execution import codex_design as codex
from pcp_execution.design import generate, load_plan, read_history
from pcp_execution.review import review
from pcp_planning.__main__ import read_json
from pcp_requirements.order import stable_id
from test_agent import response

KEYS = ["press_on", "release_off", "front_visible"]
REQS = [stable_id("hold", "R", key) for key in KEYS]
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
    calculations=[dict(refs=["X1", "X2"], condition="fixture", formula="I=V/R",
                       result=1.0, unit="mA", basis="Assume 1 V and 1 kohm")],
    states=[dict(requirement_ids=[req], condition=key, expected=state)
            for req, key, state in zip(REQS, KEYS, ("on", "off", "front visible"))],
    bench=[dict(requirement_ids=REQS, method="press and release", criterion="visible on then off")],
    blockers=[dict(refs=["X1", "X2"], reason="manual unavailable")],
    parts=[
        dict(
            **PART,
            ref=ref,
            value="X",
            modules=["io"],
            role="indicator", library=dict(evidence=1), sources=[],
            pins=[dict(pin, net=pin["name"], direction="passive") for pin in PINS],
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
            result = self.play([LOOKUP, response("submit_design", d)], budget=2)
            self.assertEqual(result["status"], "blocked", case)
            self.assertTrue((self.out / "02/response.json").is_file())
            self.assertFalse((self.out / "design.json").exists())

    def test_short_requirement_ids_round_trip_without_changing_the_answer(self):
        from pcp_execution.revision import read_candidate

        board = deepcopy(BOARD)
        inputs, plan, _ = load_plan(self.folder)
        reqs = [n["id"] for n in inputs["requirements"]["nodes"] if n["kind"] == "requirement"]
        short = {rid: f"Q{i}" for i, rid in enumerate(reqs, 1)}
        for row in board["states"] + board["bench"]:
            row["requirement_ids"] = [short[r] for r in row["requirement_ids"]]
        board["bench"].append(dict(board["bench"][0], requirement_ids=["Q1"], method="repeat"))
        answer = response("submit_design", board)
        result = self.play([LOOKUP, answer])
        self.assertEqual(result["status"], "candidate_submitted")
        request = self.send.call_args.args[0]
        context = json.loads(request["messages"][1]["content"])
        self.assertEqual([r["id"] for r in context["requirements"]], list(short.values()))
        self.assertEqual(context["modules"][0]["requirement_ids"],
                         [short[r] for r in plan["modules"][0]["requirement_ids"]])
        submit = next(t["function"] for t in request["tools"] if t["function"]["name"] == "submit_design")
        for key in ("states", "bench"):
            field = submit["parameters"]["properties"][key]["items"]["properties"]["requirement_ids"]
            self.assertEqual(field["items"]["enum"], list(short.values()))
            self.assertTrue(field["uniqueItems"])
        self.assertEqual(read_json(self.out / "02/response.json"), answer)
        self.assertEqual(read_json(self.out / "submission.raw.json"), board)
        expected = deepcopy(BOARD)
        expected["bench"].append(dict(BOARD["bench"][0], requirement_ids=reqs[:1], method="repeat"))
        data, _, _ = read_candidate(self.folder, self.out)
        self.assertEqual(json.loads(data), expected)

    def test_bad_short_references_are_never_guessed_or_deduplicated(self):
        for i, ids in enumerate((["Q1", "Q2"], ["Q1", "Q2", "Q3", "Q4"],
                                 ["Q1", "Q2", "Q3", "Q2"], ["Q1", "Q2", "Q3", REQS[0]])):
            with self.subTest(ids=ids):
                self.out = self.root / str(i)
                board = deepcopy(BOARD)
                board["bench"][0]["requirement_ids"] = ids
                result = self.play([LOOKUP, response("submit_design", board)], budget=2)
                self.assertEqual(result["stop_reason"], "incomplete_submission")
                self.assertFalse((self.out / "design.json").exists())

    def test_review_packet_requires_each_field_and_bound_references(self):
        for i, (field, mutate) in enumerate([
            ("parts.0.sources", lambda d: d["parts"][0].pop("sources")),
            ("parts.0.library", lambda d: d["parts"][0].pop("library")),
            ("parts.0.role", lambda d: d["parts"][0].pop("role")),
            ("parts.0.pins.0.direction", lambda d: d["parts"][0]["pins"][0].pop("direction")),
            ("calculations", lambda d: d.pop("calculations")),
            ("states", lambda d: d.pop("states")),
            ("bench", lambda d: d.pop("bench")),
            ("blockers", lambda d: d.pop("blockers")),
            ("calculations", lambda d: d.update(calculations=[])),
            ("calculations.0.refs", lambda d: d["calculations"][0].update(refs=["foreign"])),
            ("states", lambda d: d["states"].pop()),
            ("bench", lambda d: d["bench"][0].update(requirement_ids=["foreign"])),
            ("blockers.0.refs", lambda d: d["blockers"][0].update(refs=["extra"])),
            ("parts.0.library", lambda d: d["parts"][0].update(library=dict(evidence=2))),
            ("parts.0.sources", lambda d: d["parts"][0].update(
                sources=[dict(url="https://example.org/unseen", section="1", claim="pinout")])),
            ("parts.0.sources", lambda d: d.update(blockers=[])),
        ]):
            with self.subTest(field=field):
                self.out = self.root / str(i)
                d = deepcopy(BOARD)
                mutate(d)
                result = self.play([LOOKUP, response("submit_design", d)], budget=2)
                self.assertEqual(result["stop_reason"], "incomplete_submission")
                self.assertIn(field, result["submission_issues"])
                self.assertTrue((self.out / "02/response.json").exists())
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
        result = self.play([LOOKUP, second, LOOKUP, second, LOOKUP])
        self.assertEqual(result["tool_calls"], 2)
        self.assertEqual(result["stop_reason"], "no_progress")
        self.assertEqual(result["calls"], 5)
        self.assertEqual(self.lookup.call_count, 2)

    def test_recall_and_resume_preserve_original_facts(self):
        first = self.play([LOOKUP, LOOKUP, LOOKUP, LOOKUP])
        self.assertEqual(first["stop_reason"], "no_progress")
        self.assertEqual(first["tool_calls"], 1)
        src = self.out
        self.out = self.root / "continued"
        result = self.play([LOOKUP, response("submit_design", BOARD)], resume=src)
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual((result["calls"],result["reused"],result["tool_calls"]), (2,1,1))
        self.lookup.assert_called_once()
        for call in self.send.call_args_list:
            context = json.loads(call.args[0]["messages"][1]["content"])
            self.assertEqual(context["repeated_query"]["previous"]["component"]["mpn"], "X-1")
        from pcp_execution.revision import read_candidate
        data, _, events = read_candidate(self.folder, self.out)
        self.assertEqual(json.loads(data), BOARD)
        self.assertEqual(len(events), 1)
        self.assertFalse((src / "design.json").exists())

    def test_same_supplier_number_in_batch_and_resume_uses_one_lookup(self):
        keyword = response("lookup_eda_component", dict(keyword="c123"))
        by_id = response("lookup_eda_component", dict(properties=dict(lcsc_id="C123")))
        batch = deepcopy(keyword)
        batch["choices"][0]["message"]["tool_calls"].extend(
            by_id["choices"][0]["message"]["tool_calls"])
        self.play([batch], budget=1)
        skipped, = read_json(self.out/"01/metrics.json")["not_executed"]
        self.assertEqual(skipped["reason"], "duplicate")
        self.assertEqual(read_json(self.out/"01/evidence.json")["args"], {"keyword":"c123"})
        src, self.out = self.out, self.root/"resumed"
        filtered = response("lookup_eda_component", dict(properties=dict(lcsc_id="C123", mpn="X-1")))
        result = self.play([by_id, filtered, response("submit_design", BOARD)], resume=src)
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertEqual(self.lookup.call_count, 2)
        ctx = json.loads(self.send.call_args_list[1].args[0]["messages"][1]["content"])
        self.assertEqual(ctx["repeated_query"]["previous"]["query"], {"keyword":"c123"})
        self.assertEqual(len(ctx["history"]), 1)

    def test_supplier_keyword_reuses_incomplete_result_without_promoting_it(self):
        self.lookup.return_value = dict(state="incomplete", version="v", reason="missing_fields",
                                        truncated=False, candidates=[])
        first = response("lookup_eda_component", dict(properties=dict(lcsc_id="C123")))
        again = response("lookup_eda_component", dict(keyword="C123"))
        result = self.play([first, again, again, again])
        self.assertEqual(result["stop_reason"], "no_progress")
        self.assertEqual(result["tool_calls"], 1)
        self.lookup.assert_called_once()
        ctx = json.loads(self.send.call_args_list[2].args[0]["messages"][1]["content"])
        self.assertEqual(ctx["repeated_query"]["previous"]["reason"], "missing_fields")
        self.assertEqual(ctx["design_progress"]["matched_mpn_by_id"], {})

    def test_resume_rejects_changed_evidence_before_request(self):
        self.play([LOOKUP], budget=1)
        src = self.out
        path = src / "01/evidence.json"
        event = read_json(path)
        event["args"]["keyword"] = "tampered"
        path.write_text(json.dumps(event))
        self.out = self.root / "continued"
        with self.assertRaisesRegex(ValueError, "invalid_evidence"):
            self.play([], resume=src)
        self.send.assert_not_called()

    def test_progress_counts_only_distinct_library_matches(self):
        other = deepcopy(MATCH)
        other["component"].update(lcsc_id="C456", mpn="Y")
        miss = dict(state="ambiguous", reason="multiple_candidates", version="v",
                    candidates=[MATCH["component"], other["component"]], truncated=False)
        self.lookup.side_effect = [miss, MATCH, MATCH, miss, other]
        queries = [response("lookup_eda_component", {"keyword": k})
                   for k in ("broad", "X-1", "C123", "more", "Y")]
        board = deepcopy(BOARD)
        for part in board["parts"]:
            part["library"]["evidence"] = 2
        result = self.play([*queries, response("submit_design", board)])
        self.assertEqual(result["status"], "candidate_submitted")
        contexts = [json.loads(c.args[0]["messages"][1]["content"]) for c in self.send.call_args_list]
        self.assertNotIn("design_progress", contexts[0])
        empty, first, duplicate, stalled, advanced = [c["design_progress"] for c in contexts[1:]]
        self.assertEqual(empty["matched_mpn_by_id"], {})
        self.assertIsNone(empty["last_new_match_at"])
        self.assertEqual(first["matched_mpn_by_id"], {"C123": "X-1"})
        self.assertEqual(duplicate["last_new_match_at"], 2)
        self.assertEqual(stalled["without_new_match"], 2)
        self.assertEqual(stalled["required_modules"], ["io"])
        self.assertIn("submit_design", stalled["guidance"])
        self.assertEqual(advanced["matched_mpn_by_id"], {"C123": "X-1", "C456": "Y"})
        self.assertEqual((advanced["last_new_match_at"], advanced["without_new_match"]), (5, 0))
        self.assertNotEqual(stalled["guidance"], advanced["guidance"])

    def test_resume_after_reset_restores_every_batch_result(self):
        batch = deepcopy(LOOKUP)
        other = response("lookup_eda_component", {"keyword": "Y"})
        batch["choices"][0]["message"]["tool_calls"].extend(other["choices"][0]["message"]["tool_calls"])
        self.play([batch, ConnectionResetError()])
        src, self.out = self.out, self.root / "resumed"
        result = self.play([response("submit_design", BOARD)], resume=src)
        first = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertNotIn("not_executed", first)
        self.assertEqual(len(first["history"]), 2)
        self.assertEqual(first["design_progress"]["matched_mpn_by_id"], {"C123": "X-1"})
        self.assertEqual((result["reused"], result["tool_calls"], self.lookup.call_count), (2, 1, 2))

    def test_resume_timeout_restores_recall_and_rejects_modified_request(self):
        self.play([LOOKUP, LOOKUP, TimeoutError()])
        src, self.out = self.out, self.root / "resumed"
        self.play([response("submit_design", BOARD)], resume=src)
        context = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(context["repeated_query"]["previous"]["component"], PART)
        self.lookup.assert_called_once()
        (src / "03/request.json").write_text("{}")
        self.out = self.root / "tampered"
        with self.assertRaisesRegex(ValueError, "invalid_resume"):
            self.play([], resume=src)
        self.send.assert_not_called()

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
        board = deepcopy(BOARD)
        for part in board["parts"]:
            part["library"]["evidence"] = 2
        result = self.play([LOOKUP,response("lookup_eda_component",{"keyword":"Y"}),
                            response("submit_design", board)])
        self.assertEqual(result["status"],"candidate_submitted")
        after = self.send.call_args_list[1].args[0]
        self.assertNotIn("submit_design",[tool["function"]["name"] for tool in after["tools"]])
        self.assertEqual(json.loads(after["messages"][1]["content"])["history"][0]["stage"],"search")

    def test_repeated_unavailable_service_stops(self):
        self.lookup.return_value = dict(state="session_failed",stage="search",reason="incomplete_library_response")
        result = self.play([LOOKUP,response("lookup_eda_component",{"keyword":"Y"})])
        self.assertEqual(result["stop_reason"],"eda_session_failed")
        self.assertEqual(result["calls"],2)

    def test_default_can_submit_after_32_rounds(self):
        progress = []
        queries = [response("lookup_eda_component", {"keyword": f"X-{i}"}) for i in range(1, 33)]
        result = self.play([*queries, response("submit_design", BOARD)], progress=progress.append)
        self.assertEqual(result["status"], "candidate_submitted")
        self.assertIsNone(result["budget"])
        self.assertEqual(result["calls"], 33)
        self.assertEqual(result["tool_calls"], 33)
        self.assertEqual(progress[-1], "deepseek-flash · 第 33 轮")
        context = json.loads(read_json(self.out / "33/request.json")["messages"][1]["content"])
        self.assertNotIn("remaining_calls", context)
        self.assertEqual(len(context["history"]), 32)
        self.assertEqual(read_json(self.out / "design.json"), BOARD)

    def test_stop_after_current_round_keeps_evidence(self):
        stop = Event()
        def send(request):
            stop.set()
            return LOOKUP
        result = generate(self.folder, self.out, send=send, stop=stop)
        self.assertEqual(result["stop_reason"], "user_stopped")
        self.assertEqual(result["calls"], 1)
        self.assertTrue((self.out / "01/evidence.json").is_file())
        self.assertFalse((self.out / "02").exists())

    def test_stop_before_first_request(self):
        stop = Event()
        stop.set()
        result = self.play([], stop=stop)
        self.assertEqual(result["stop_reason"], "user_stopped")
        self.send.assert_not_called()

    def test_budget_and_metrics(self):
        result = self.play([dict(LOOKUP, usage=dict(total_tokens=42))], budget=1)
        context = json.loads(read_json(self.out / "01/request.json")["messages"][1]["content"])
        self.assertEqual(context["remaining_calls"], 1)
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

    def test_read_batch_keeps_each_fact_and_charges_one_request(self):
        batch = deepcopy(LOOKUP)
        calls = batch["choices"][0]["message"]["tool_calls"]
        for keyword in ("Y", "Z", "W"):
            msg = response("lookup_eda_component", {"keyword":keyword})["choices"][0]["message"]
            calls.extend(msg["tool_calls"])
        original = json.dumps(batch,indent=2).encode()
        result = self.play([original,original,response("submit_design",BOARD)], budget=3)
        self.assertEqual(result["status"],"candidate_submitted")
        self.assertEqual((result["tool_calls"], result["calls"]), (5, 3))
        self.assertEqual([c.args[1]["keyword"] for c in self.lookup.call_args_list],["X-1","Y","Z","W"])
        self.assertEqual((self.out/"01/response.json").read_bytes(),original)
        self.assertEqual(len(read_json(self.out/"02/metrics.json")["not_executed"]), 4)
        context = json.loads(self.send.call_args_list[1].args[0]["messages"][1]["content"])
        self.assertEqual((len(context["history"]), context["remaining_calls"]), (4, 2))
        events = read_history(self.folder, self.out)[1]
        self.assertEqual([e["id"] for e in events], result["evidence"])
        (self.out/"06").mkdir()
        (self.out/"04/evidence.json").rename(self.out/"06/evidence.json")
        with self.assertRaisesRegex(ValueError, "invalid_history"):
            read_history(self.folder, self.out)

    def test_batch_failure_preserves_prefix_and_explains_skips(self):
        batch = deepcopy(LOOKUP)
        for keyword in ("Y", "Z"):
            other = response("lookup_eda_component", dict(keyword=keyword))
            batch["choices"][0]["message"]["tool_calls"].extend(other["choices"][0]["message"]["tool_calls"])
        self.lookup.side_effect = [MATCH, TimeoutError()]
        result = self.play([batch], budget=2)
        self.assertEqual((result["stop_reason"], result["calls"], result["tool_calls"]), ("TimeoutError", 1, 2))
        metrics = read_json(self.out/"01/metrics.json")
        self.assertEqual(metrics["failed_index"], 1)
        self.assertEqual(metrics["not_executed"], [dict(index=2, reason="previous_error")])
        self.assertEqual(len(read_history(self.folder, self.out)[1]), 1)
        src, self.out = self.out, self.root/"continued"
        result = self.play([response("submit_design", BOARD)], resume=src, budget=2)
        self.assertEqual((result["status"], result["reused"], result["prior_calls"]), ("candidate_submitted", 1, 1))

    def test_resume_batch_counts_requests_not_evidence_and_preserves_candidates(self):
        batch = deepcopy(LOOKUP)
        for keyword in ("Y", "Z"):
            other = response("lookup_eda_component", dict(keyword=keyword))
            batch["choices"][0]["message"]["tool_calls"].extend(other["choices"][0]["message"]["tool_calls"])
        self.lookup.return_value = dict(state="ambiguous", version="test", reason="multiple",
                                        candidates=[MATCH["component"]], truncated=False)
        self.play([batch, TimeoutError()], budget=3)
        src, self.out = self.out, self.root/"continued"
        self.lookup.return_value = MATCH
        result = self.play([response("lookup_eda_component", dict(keyword="Q"))], resume=src, budget=3)
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual((result["prior_calls"], result["reused"], ctx["remaining_calls"]), (2, 3, 1))
        self.assertEqual([row["candidates"] for row in ctx["history"]], [[PART]] * 3)
        self.assertEqual(len(read_history(self.folder, self.out)[1]), 4)
        (src/"01/response.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "invalid_history"):
            read_history(self.folder, src)

    def test_circuit_rejection_retries_within_budget_and_is_not_evidence(self):
        issues = ["circuit.open_input"]
        submit = response("submit_design", BOARD)
        with patch("pcp_execution.design.reference_issues", side_effect=[issues, []]):
            result = self.play([LOOKUP, submit, submit], budget=3)
        self.assertEqual((result["status"], result["calls"]), ("candidate_submitted", 3))
        ctx = json.loads(self.send.call_args.args[0]["messages"][1]["content"])
        self.assertEqual((ctx["submission_issues"], ctx["remaining_calls"]), (issues, 1))
        self.assertEqual(len(read_history(self.folder, self.out)[1]), 2)
        metrics = self.out/"02/metrics.json"
        self.assertEqual(read_json(metrics)["error"], "incomplete_submission")
        metrics.write_text("{}")
        with self.assertRaisesRegex(ValueError, "invalid_history"):
            read_history(self.folder, self.out)

    def test_circuit_rejection_cannot_extend_budget(self):
        with patch("pcp_execution.design.reference_issues", return_value=["circuit.open_input"]):
            result = self.play([LOOKUP, response("submit_design", BOARD)], budget=2)
        self.assertEqual((result["stop_reason"], result["calls"]), ("incomplete_submission", 2))
        self.assertFalse((self.out/"design.json").exists())
        self.assertEqual(len(read_history(self.folder, self.out, rejected_submission=True)[1]), 1)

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
        self.assertEqual([row["reason"] for row in read_json(self.out/"02/metrics.json")["not_executed"]],
                         ["invalid_batch"] * 3)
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
        self.assertEqual([c.kwargs["timeout"] for c in process.call_args_list], [20, 900, 20, 900])
        self.assertEqual(result["calls"], 2)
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
            ("codex_timeout", [self.LOGIN, TimeoutExpired("cli", 900)]),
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

    def test_codex_item_errors_do_not_veto_a_completed_turn(self):
        diagnostic = dict(type="item.completed", item=dict(type="error"))
        first = self.turn(json.dumps(dict(name="lookup_eda_component", arguments='{"keyword":"X-1"}')),
                          diagnostic, diagnostic)
        last = self.turn(json.dumps(dict(name="submit_design", arguments=json.dumps(BOARD))))
        _, result = self.codex_run(self.LOGIN, first, self.LOGIN, last)
        self.assertEqual(result["status"], "candidate_submitted")
        self.lookup.assert_called_once()
        trace = read_json(self.out/"01/codex-status.json")
        self.assertEqual(trace["items"], ["error", "error", "agent_message"])
        self.assertIsNone(trace["blocked"])

    def test_codex_diagnostics_do_not_mask_failures_or_execution(self):
        diagnostic = dict(type="item.completed", item=dict(type="error"))
        raw = json.dumps(dict(name="lookup_eda_component", arguments='{"keyword":"X-1"}'))
        for i,(kind,expected) in enumerate([
            (dict(type="error"), "codex_failed"),
            (dict(type="turn.failed"), "codex_failed"),
            (dict(type="item.started",item=dict(type="command_execution")), "codex_activity"),
        ]):
            with self.subTest(kind=kind):
                self.out = self.root/str(i)
                _,result = self.codex_run(self.LOGIN, self.turn(raw,kind,diagnostic))
                self.assertEqual(result["stop_reason"],expected)
                self.assertEqual(result["tool_calls"],0)
        self.lookup.assert_not_called()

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
