import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
from test_agent import PinTask, fixture_project, response, restore, run
from pcp_execution.registry import Tool, obj, STRING


def info(task, args, memory):
    return {"design": task.binding["design"]}, None


def extension(handler=info):
    return Tool(
        "design_id",
        "只读查看候选版本",
        obj(),
        obj(design=STRING),
        handler,
        "version",
        lambda task, m: not m,
        "candidate.sha256",
    )


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.task = PinTask(fixture_project(), "U2")
        self.task.registry.register(extension())

    def test_external_read_only_tool(self):
        t = self.task
        self.assertNotIn("design_id", t.registry.allowed(t, []))
        with self.assertRaisesRegex(ValueError, "tool_not_allowed"):
            t.execute("design_id", {}, [])
        t.permissions = t.permissions | {"version"}
        self.assertEqual(
            set(t.registry.allowed(t, [])), {"search_components", "design_id"}
        )
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            dest = Path(folder) / "read"
            r = run(
                t, lambda req: response("design_id", {}), dest, budget=1, mode="fixture"
            )
            m, _ = restore(t, dest)
            self.assertEqual(m[0]["result"], {"design": t.binding["design"]})
            self.assertEqual(r["evidence"], [m[0]["id"]])
            self.assertFalse(r["release"])

    def test_invalid_registration_and_claim(self):
        t = self.task
        with self.assertRaises(ValueError):
            t.registry.register(extension())
        t.permissions = t.permissions | {"version"}
        with self.assertRaisesRegex(ValueError, "argument_mismatch"):
            t.execute("design_id", dict(design="forged"), [])
        for handler in (lambda *a: ({}, None), lambda *a: ({"design": "x"}, "APPROVE")):
            from pcp_execution.registry import Registry

            with self.assertRaises(ValueError):
                Registry(extension(handler)).invoke(t, "design_id", {}, [])
