import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import order_window as ui
from examples.fixture_io import input_for
from examples.proposals import proposal
from pcp_planning.service import released_leaves, version_binding
from pcp_requirements.chat_producer import ChatError


class DesktopHandoff(unittest.TestCase):
    def setUp(self):
        self.order = input_for("hold")[0]
        self.doc = proposal("hold")
        self.keys = ["press_on", "release_off", "front_visible"]
        self.review = dict(checked=self.keys, findings=[])

    def generate(self, replies):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {ui.local_key.ENV:"offline"}), \
                patch.object(ui, "ChatProducer") as producer:
            client = producer.return_value
            client.propose.return_value = self.doc
            client.request_json.side_effect = replies
            report, draft = ui.generate(self.order, Path(tmp), lambda _: None)
            self.assertEqual(client.request_json.call_count, len(replies))
            for prefix, value in [("requirements", report), ("preview", draft)]:
                path, = Path(tmp).glob(prefix + "-*.json")
                self.assertEqual(json.loads(path.read_text("utf8")), value)
            for k,v in version_binding(self.order, report).items():
                self.assertEqual(draft[k], v)
            return report, draft

    def test_planning_error_does_not_undo_requirements_review(self):
        report, draft = self.generate([self.review, ChatError("timeout")])
        self.assertEqual(report["handoff"], dict(ready=True, blockers=[]))
        self.assertEqual(len(released_leaves(self.order, report, [])), 3)
        self.assertEqual(draft["error"], "timeout")
        self.assertFalse(draft["draft_batches"])
        self.assertNotIn("executable", draft)

    def test_failed_incomplete_or_duplicate_review_stops_before_planning(self):
        for reply in [dict(self.review, findings=["wrong polarity"]),
                      dict(self.review, checked=self.keys[:-1]),
                      dict(self.review, checked=self.keys + self.keys[:1]), ChatError("timeout")]:
            with self.subTest(reply=reply):
                report, draft = self.generate([reply])
                self.assertFalse(report["handoff"]["ready"])
                self.assertNotEqual(report["validation"]["semantic"]["status"], "passed")
                self.assertFalse(draft["draft_batches"])

    def test_stale_source_cannot_be_reviewed(self):
        self.doc["source_sha256"] = "0" * 64
        report, draft = self.generate([])
        self.assertFalse(report["handoff"]["ready"])
        self.assertFalse(draft["draft_batches"])

    def test_changed_report_cannot_reuse_review(self):
        report, draft = self.generate([self.review, ChatError("timeout")])
        report["nodes"][-1]["key"] = "changed"
        with patch.object(ui, "ChatProducer") as client:
            stale = ui.preview(report, client, lambda _: None, reviewed=draft)
            self.assertEqual(stale["error"], "review_version_mismatch")
            self.assertFalse(stale["draft_batches"])
            client.request_json.assert_not_called()
