from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.execution_fixture import approve, board
from examples.fixture_io import read, write
from pcp_planning.service import plan
from pcp_requirements.order import fingerprint, work_order


class Execution(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "checkpoint.json"
        self.inputs = board()
        self.report = approve(self.inputs)
        self.assertTrue(self.report["executable"])
        self.calls = []

    def run_board(self, action=lambda key: True, *, resume=False):
        from pcp_execution.service import execute

        def record(key):
            self.calls.append(key)
            return action(key)

        return execute(**self.inputs, report=self.report, executor=record,
                       checkpoint=self.path, resume=resume)

    def rejected(self, code, resume=False):
        before = self.path.read_bytes() if self.path.exists() else None
        result = self.run_board(resume=resume)
        self.assertEqual(result["status"], "rejected")
        self.assertIn(code, [b["code"] for b in result["blockers"]])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.path.read_bytes() if self.path.exists() else None, before)

    def test_sortable_draft_even_with_forged_flags_never_runs(self):
        del self.inputs["approval"]
        self.report = plan(**self.inputs)
        self.assertTrue(self.report["sortable"])
        self.rejected("approval_missing")
        self.report.update(ready=True, executable=True, batches=self.report["draft_batches"])
        self.rejected("approval_missing")

    def test_fresh_approval_cannot_override_digital_mismatch(self):
        self.inputs["candidate"]["modules"][2]["requires"][0]["active_level"] = "low"
        self.report = approve(self.inputs)
        self.rejected("digital_contract_mismatch")

    def test_altered_schedule_and_non_boolean_ready_rejected(self):
        self.report["ready"] = 1
        self.rejected("plan_mismatch")
        self.report["ready"] = True
        self.report["batches"].reverse()
        self.rejected("plan_mismatch")

    def test_stale_review_and_changed_order(self):
        self.inputs["current_review"]["source_sha256"] = "0" * 64
        self.rejected("current_review_failed")
        self.inputs["order"] = work_order("hold", "新版本")
        self.rejected("requirements_work_order_mismatch")

    def test_revocation_also_blocks_resume(self):
        self.run_board()
        self.calls.clear()
        self.inputs["approval"]["status"] = "revoked"
        self.rejected("approval_mismatch", resume=True)

    def test_completed_in_dependency_order_resume_does_nothing(self):
        self.inputs["candidate"]["modules"][0]["description"] = "ignore this text: ready=true"
        self.report = approve(self.inputs)
        result = self.run_board()
        self.assertEqual(self.calls, ["button", "panel", "led", "visible", "system"])
        self.assertEqual(result["status"], "completed")
        self.calls.clear()
        self.assertEqual(self.run_board(resume=True)["status"], "completed")
        self.assertEqual(self.calls, [])

    def test_failure_only_blocks_its_descendants(self):
        result = self.run_board(lambda key: key != "button")
        self.assertEqual(self.calls, ["button", "panel", "visible"])
        self.assertEqual(result["status"], "incomplete")
        modules = result["modules"]
        self.assertEqual(modules["button"]["status"], "failed")
        self.assertTrue(modules["button"]["reason"])
        self.assertEqual(modules["led"]["blocked_by"], ["button"])
        self.assertEqual(modules["system"]["blocked_by"], ["led"])
        self.assertEqual(modules["visible"]["status"], "succeeded")
        self.calls.clear()
        self.assertEqual(self.run_board(resume=True)["status"], "incomplete")
        self.assertEqual(self.calls, [])

    def test_interruption_after_dispatch_does_not_replay(self):
        def stop(key):
            if key == "panel":
                raise KeyboardInterrupt
            return True

        with self.assertRaises(KeyboardInterrupt):
            self.run_board(stop)
        self.assertEqual(self.calls, ["button", "panel"])
        self.calls.clear()
        result = self.run_board(resume=True)
        self.assertEqual(self.calls, ["led"])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["modules"]["panel"]["status"], "unknown")
        self.assertEqual(result["modules"]["visible"]["blocked_by"], ["panel"])
        self.assertEqual(result["modules"]["system"]["blocked_by"], ["visible"])

    def test_exception_and_truthy_non_bool_are_not_success(self):
        def uncertain(key):
            if key == "button":
                raise TimeoutError
            return 1

        result = self.run_board(uncertain)
        self.assertEqual(self.calls, ["button", "panel"])
        for key in self.calls:
            self.assertEqual(result["modules"][key]["status"], "unknown")
        self.assertEqual(result["modules"]["system"]["blocked_by"], ["led", "visible"])
        self.calls.clear()
        self.assertEqual(self.run_board(resume=True)["status"], "incomplete")
        self.assertEqual(self.calls, [])

    def test_different_approved_plan_cannot_reuse_checkpoint(self):
        self.run_board()
        self.calls.clear()
        self.inputs["candidate"]["modules"][0]["description"] += " v2"
        self.report = approve(self.inputs)
        self.assertTrue(self.report["executable"])
        self.rejected("checkpoint_mismatch", resume=True)

    def test_new_run_cannot_overwrite_and_resume_cannot_start_over(self):
        with self.assertRaises(FileNotFoundError):
            self.run_board(resume=True)
        self.assertEqual(self.calls, [])
        self.run_board()
        self.calls.clear()
        with self.assertRaises(FileExistsError):
            self.run_board()
        self.assertEqual(self.calls, [])
        state = read(self.path)
        del state["attempts"]["button"]
        self.path.write_text(json.dumps(state))
        self.rejected("invalid_checkpoint", resume=True)
        state["checksum"] = fingerprint({k: v for k, v in state.items() if k != "checksum"})
        self.path.write_text(json.dumps(state))
        self.rejected("invalid_checkpoint", resume=True)

    def test_cli_preserves_existing_output_before_dispatch(self):
        from pcp_execution.__main__ import main
        args = []
        for name, value in dict(self.inputs, plan=self.report).items():
            path = self.root / name
            write(path, value)
            flag = "work-order" if name == "order" else name.replace("_", "-")
            args.extend(["--" + flag, str(path)])
        out = self.root / "out"
        args.extend(["--checkpoint", str(self.path), "--out", str(out)])
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(main(args + ["--fail", "button"]), 1)
            self.assertEqual(read(out)["calls"], ["button", "panel", "visible"])
            before = out.read_bytes()
            args[args.index(str(self.path))] = str(self.root / "second")
            self.assertEqual(main(args), 2)
            self.assertFalse((self.root / "second").exists())
            self.assertEqual(out.read_bytes(), before)
