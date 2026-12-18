import json
import subprocess
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pcp_execution.eda_library import LIMIT, library_tool
from pcp_execution.eda_cli import CliError, local_editor
from pcp_execution.registry import Registry


def reply(value):
    return subprocess.CompletedProcess([], 0, json.dumps(dict(ok=True, value=value)))


def failure(code):
    return subprocess.CompletedProcess(
        [], 1, json.dumps(dict(ok=False, error=dict(cause=dict(code=code))))
    )


class LibraryTests(unittest.TestCase):
    def setUp(self):
        profile = patch("pcp_execution.eda_cli.configured_profile",return_value=None)
        profile.start()
        self.addCleanup(profile.stop)
        runner = patch("pcp_execution.eda_cli.subprocess.run")
        self.run = runner.start()
        self.addCleanup(runner.stop)
        self.tool = library_tool()
        self.registry = Registry(self.tool)
        self.task = SimpleNamespace(permissions={"eda_library_read"})
        self.query = dict(properties=dict(lcsc_id="C123"))
        self.doctor = reply(dict(connected=True, versionMatch=True, bridgeVersion="v1"))
        self.opened = reply(dict(sessionId="own"))
        self.closed = reply(dict(sessionId="own", status="closed"))
        props = {
            "Manufacturer": "ACME",
            "Manufacturer Part": "IC-1A",
            "Supplier Footprint": "PKG-2",
            "Supplier Part": "C123",
        }
        self.row = dict(
            uuid="device",
            libraryUuid="lib",
            otherProperty=props,
            symbol=dict(name="IC", uuid="s", libraryUuid="symbols"),
            footprint=dict(name="PKG", uuid="f", libraryUuid="footprints"),
        )
        self.detail = dict(
            uuid="device",
            libraryUuid="lib",
            property=dict(otherProperty=props),
            symbol=dict(self.row["symbol"]),
            footprint=dict(self.row["footprint"]),
            geometry=[dict(part="A", pins=[["1", "IN"]]), dict(part="B", pins=[["2", "OUT"]])],
        )

    def test_missing_redirect_never_starts_installed_editor(self):
        with TemporaryDirectory() as tmp, self.assertRaisesRegex(CliError,"missing_local_editor"):
            with local_editor(tmp):
                self.fail("unavailable profile was used")
        self.run.assert_not_called()

    def test_no_switch_or_stop_on_existing_owner(self):
        with patch("pcp_execution.eda_cli.EdaCli._check_profile"), TemporaryDirectory() as tmp:
            self.run.side_effect = [self.doctor,reply(dict(mode="OFFLINE"))]
            with self.assertRaisesRegex(CliError,"existing_client_not_half_offline"):
                with local_editor(tmp):
                    self.fail("unexpected mode")
        self.assertEqual([c.args[0][1:] for c in self.run.call_args_list],
                         [["doctor"],["mode","query"]])

    def test_own_empty_service_restores_mode_and_preserves_new_sessions(self):
        with (
            TemporaryDirectory() as tmp,
            patch("pcp_execution.eda_cli.EdaCli._check_profile"),
            patch("pcp_execution.eda_cli.subprocess.Popen") as popen,
            patch("pcp_execution.eda_cli.time.sleep"),
        ):
            popen.return_value.poll.return_value = None
            self.run.side_effect = [reply(dict(connected=False)),self.doctor,reply(dict(mode="OFFLINE")),
                                    reply([]),reply(dict(changed=True)),reply(dict(mode="HALF_OFFLINE")),
                                    reply([dict(status="alive")])]
            with local_editor(tmp) as cli:
                self.assertEqual(Path(cli.env["TEMP"]),Path(tmp).resolve()/"editor-profile/temp")
        commands = [c.args[0][1:] for c in self.run.call_args_list]
        self.assertIn(["mode","switch","--target","half_offline"],commands)
        self.assertNotIn(["stop"],commands)

    def test_profile_permission_denied_stops_before_client(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)/"client"
            app = root/"resources/app"
            app.mkdir(parents=True)
            (root/"lceda-pro.exe").touch()
            (app/"paths.cjs").touch()
            (app/"package.json").write_text('{"main":"./pcp-entry.js"}')
            with patch("tempfile.NamedTemporaryFile", side_effect=PermissionError):
                with self.assertRaisesRegex(CliError,"profile_unavailable"):
                    with local_editor(tmp):
                        self.fail("must not start")
        self.run.assert_not_called()

    def invoke(self, query=None):
        result, terminal = self.registry.invoke(
            self.task, self.tool.name, self.query if query is None else query, []
        )
        self.assertIsNone(terminal)
        return result

    def lookup(self, *responses, query=None):
        self.run.reset_mock()
        self.run.side_effect = [self.doctor, self.opened, *responses, self.closed]
        result = self.invoke(query)
        calls = [c.args[0][1:] for c in self.run.call_args_list]
        self.assertEqual(calls[1], ["open", "--headless", "true"])
        self.assertEqual(calls[-1], ["session", "close", "--session", "own", "--destroy", "true"])
        self.assertTrue(all(c[:3] == ["invoke", "--session", "own"] for c in calls[2:-1]))
        self.assertTrue(all(c.kwargs["shell"] is False for c in self.run.call_args_list))
        return result

    def test_read_all_parts_and_ids(self):
        result = self.lookup(reply([self.row]), reply(self.detail))
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["component"]["mpn"], "IC-1A")
        self.assertEqual(result["component"]["footprint"]["libraryUuid"], "footprints")
        self.assertEqual([p["number"] for p in result["pins"]], ["1", "2"])

    def test_exact_c_number_and_compound_filters(self):
        result = self.lookup(reply([self.row]), reply(self.detail), query=dict(keyword="c123"))
        self.assertEqual(result["state"], "matched")
        args = self.run.call_args_list[2].args[0]
        self.assertEqual(
            json.loads(args[args.index("--args") + 1])["properties"], {"lcsc_id": "C123"}
        )
        query = dict(properties=dict(mpn="IC-1A", manufacturer="acme", package="pkg-2"))
        self.assertEqual(
            self.lookup(reply([self.row]), reply(self.detail), query=query)["state"], "matched"
        )

    def test_permission_and_closed_inputs(self):
        self.task.permissions = {"catalog"}
        with self.assertRaisesRegex(ValueError, "tool_not_allowed"):
            self.invoke()
        self.task.permissions = {"eda_library_read"}
        for args in [
            {},
            dict(keyword=" "),
            dict(keyword="X", code="x"),
            dict(keyword="X", **self.query),
            dict(properties=dict(lcsc_id="--path")),
            dict(properties=dict(mpn="X", session="other")),
        ]:
            with self.assertRaisesRegex(ValueError, "argument_mismatch"):
                self.invoke(args)
        self.run.assert_not_called()

    def test_keyword_is_data(self):
        query = dict(keyword='"); throw Error("test"); //')
        self.assertEqual(self.lookup(reply([]), query=query)["state"], "no_match")
        args = self.run.call_args_list[2].args[0]
        self.assertNotIn(query["keyword"], args[args.index("--code") + 1])
        self.assertEqual(json.loads(args[args.index("--args") + 1])["keyword"], query["keyword"])

    def test_ambiguity_and_search_limit_never_pick_first(self):
        other = dict(self.row, uuid="device2")
        result = self.lookup(reply([self.row, other]), query=dict(keyword="IC"))
        self.assertEqual(result["state"], "ambiguous")
        self.assertNotIn("pins", result)
        result = self.lookup(
            reply(
                [self.row]
                + [
                    dict(
                        other,
                        otherProperty=dict(other["otherProperty"], **{"Supplier Part": "C999"}),
                    )
                ]
                * LIMIT
            )
        )
        self.assertEqual(result["state"], "incomplete")
        self.assertTrue(result["truncated"])

    def test_exact_filter_ignores_only_demonstrably_unrelated_incomplete_rows(self):
        query = dict(properties=dict(mpn="IC-1A"))
        other = dict(otherProperty={"Manufacturer Part": "IC-1AB"})
        result = self.lookup(reply([other, self.row]), reply(self.detail), query=query)
        self.assertEqual(result["state"], "matched")
        for partial in ({}, dict(otherProperty={"Manufacturer Part": "ic-1a"}), None):
            result = self.lookup(reply([partial, self.row]), query=query)
            self.assertEqual(result["reason"], "missing_fields")
        result = self.lookup(reply([other, self.row]), query=dict(keyword="IC-1A"))
        self.assertEqual(result["state"], "incomplete")

    def test_exact_supplier_detail_checks_beyond_the_discovery_page(self):
        partial = dict(self.row)
        del partial["libraryUuid"]
        unrelated = dict(otherProperty={"Supplier Part": "C999"})
        rows = [unrelated] * (LIMIT + 1) + [self.row]
        result = self.lookup(reply([partial]), reply(rows), reply(self.detail))
        self.assertEqual(result["state"], "matched")
        args = self.run.call_args_list[3].args[0]
        limit = json.loads(args[args.index("--args")+1])["limit"]
        self.assertGreater(limit, len(rows))
        conflict = self.lookup(reply([partial]), reply([self.row] + rows))
        self.assertEqual(conflict["state"], "ambiguous")
        cut = self.lookup(reply([partial]), reply([self.row] + [unrelated] * (limit-1)))
        self.assertEqual(cut["reason"], "search_limit")
        self.assertNotIn("pins", cut)

    def test_incomplete_supplier_row_recovers_only_same_record_and_checks_pins(self):
        partial = dict(self.row, symbol=dict(self.row["symbol"], libraryUuid=""),
                       footprint=dict(self.row["footprint"], libraryUuid=""))
        del partial["libraryUuid"]
        other = dict(otherProperty={"Supplier Part": "C999"})
        result = self.lookup(reply([partial]), reply([other, self.row]), reply(self.detail))
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["component"]["lcsc_id"], "C123")
        self.assertEqual(len(result["pins"]), 2)
        args = self.run.call_args_list[3].args[0]
        self.assertEqual(json.loads(args[args.index("--args")+1])["properties"], {"mpn":"IC-1A"})
        for rows in (
            [], [self.row, {}], [self.row, self.row], [self.row] * (LIMIT + 1),
            [dict(self.row, uuid="other")],
            [dict(self.row, otherProperty=dict(self.row["otherProperty"], Manufacturer="other"))],
            [dict(self.row, symbol=dict(self.row["symbol"], uuid="wrong"))],
            [dict(self.row, footprint=dict(self.row["footprint"], uuid="wrong"))],
            [dict(self.row, otherProperty=dict(self.row["otherProperty"], **{"Supplier Part":"C999"}))],
        ):
            with self.subTest(rows=len(rows)):
                result = self.lookup(reply([partial]), reply(rows))
                self.assertIn(result["state"], ("incomplete", "ambiguous"))
                self.assertNotIn("pins", result)
                self.assertEqual(self.run.call_count, 5)
        result = self.lookup(reply([partial]), reply([self.row]), reply(dict(self.detail, geometry=[])))
        self.assertEqual(result["reason"], "invalid_device_detail")
        result = self.lookup(reply([partial]), query=dict(properties=dict(lcsc_id="C123", mpn="WRONG")))
        self.assertEqual(result["state"], "no_match")


    def test_fuzzy_and_ignored_filters_are_rechecked(self):
        for query in [
            dict(keyword="NOPE"),
            dict(properties=dict(mpn="IC-1")),
            dict(properties=dict(lcsc_id="C123", package="SOT-23")),
        ]:
            self.assertEqual(self.lookup(reply([self.row]), query=query)["state"], "no_match")

    def test_missing_or_mixed_records_are_incomplete(self):
        self.assertEqual(self.lookup(reply([{}]))["state"], "incomplete")
        for detail in [
            None,
            dict(self.detail, uuid="other"),
            dict(self.detail, geometry=[]),
            dict(self.detail, property=dict(manufacturerId="IC-2")),
            dict(self.detail, footprint=dict(self.row["footprint"], libraryUuid="wrong")),
            dict(self.detail, symbol=dict(self.row["symbol"], uuid="wrong")),
        ]:
            result = self.lookup(reply([self.row]), reply(detail))
            self.assertEqual(result["state"], "incomplete")
            self.assertNotIn("pins", result)

    def test_only_transient_failure_retries(self):
        with patch("pcp_execution.eda_cli.time.sleep") as sleep:
            cold = failure("DOCUMENT_NOT_READY")
            self.assertEqual(self.lookup(cold, reply([]))["state"], "no_match")
            sleep.assert_called_once()
            self.assertEqual(self.lookup(cold, cold, cold)["state"], "session_failed")
            self.assertEqual(self.lookup(failure("INTERNAL_ERROR"))["reason"], "INTERNAL_ERROR")

    def test_session_failure_is_not_absence(self):
        for response in [
            FileNotFoundError(),
            reply(dict(connected=False)),
            reply(dict(connected=True, versionMatch=False)),
            subprocess.CompletedProcess([], 0, "garbage"),
        ]:
            self.run.side_effect = [response]
            self.assertEqual(self.invoke()["state"], "session_failed")
        self.run.side_effect = [self.doctor, reply(dict(sessionId=""))]
        self.assertEqual(self.invoke()["stage"], "open")
        self.assertEqual(self.lookup(subprocess.TimeoutExpired("invoke", 60))["stage"], "search")
        self.assertEqual(self.lookup(reply(None))["state"], "session_failed")
        self.closed = reply(dict(sessionId="other", status="closed"))
        self.assertEqual(self.lookup(reply([self.row]), reply(self.detail))["stage"], "close")
