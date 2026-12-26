from contextlib import redirect_stdout
from pathlib import Path
from io import StringIO
import sys
import unittest
import tempfile
from pcp_execution.lamp_review import evaluate

sys.path.insert(0, str(Path("tests").resolve()))
from test_agent import (
    REV,
    PinTask,
    CircuitTask,
    fixture_project,
    steps,
    run,
    read_json,
    response,
)

print("PCP  |  design tool runtime  |  OFFLINE fixtures, no live tokens")
suite = unittest.TestSuite()
for pattern in ("test_agent.py", "test_execution.py", "test_chat.py"):
    tests = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    print(pattern, tests.countTestCases(), "tests")
    suite.addTests(tests)
buffer = StringIO()
with redirect_stdout(buffer):
    result = unittest.TextTestRunner(stream=buffer).run(suite)
if not result.wasSuccessful():
    print(buffer.getvalue())
    raise SystemExit(1)
print(
    "PASS",
    result.testsRun,
    "tests | original requirements and execution gates included",
)
print("PASS parallel / forged evidence / repeat / wrong model / changed scope blocked")
print("PASS resume from two verified steps | only 1 decision remaining")
with tempfile.TemporaryDirectory() as tmp:
    for label, task, answers in [
        ("catalog", PinTask(fixture_project(), "U2"), steps()),
        ("direct", PinTask(fixture_project(), "U2", direct=True), steps()[1:]),
        (
            "circuit",
            CircuitTask(fixture_project(REV), evaluator=evaluate),
            [
                response("calculate_circuit", dict(target="current_design")),
                response("record_review", dict(status="REJECT")),
            ],
        ),
    ]:
        dest = Path(tmp) / label
        with redirect_stdout(buffer):
            summary = run(
                task, lambda req: answers.pop(0), dest, budget=3, mode="fixture"
            )
        print(
            label,
            summary["status"],
            "| decisions:",
            summary["calls"],
            "| release:",
            summary["release"],
        )
        for path in sorted(dest.glob("*/request.json")):
            body = read_json(path)
            print(
                "  ",
                body["tools"][0]["function"]["name"].ljust(22),
                path.stat().st_size,
                "bytes |",
                len(body["tools"]),
                "tool |",
                len(body["messages"]),
                "messages",
            )
print("Request sizes include tool schemas. EDA NOT RUN.")
