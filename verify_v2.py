"""Focused offline regression and an observable synthetic path, separate from live evidence."""

import unittest
import sys
from pathlib import Path
from io import StringIO
from contextlib import redirect_stdout

sys.path.insert(0, str(Path(__file__).parent / "tests"))
from test_v2 import V2Tests, FETCH, SEARCH, READ, claim, read_json


def suite():
    total = 0
    for pattern in ("test_registry.py", "test_documents.py", "test_v2.py"):
        tests = unittest.defaultTestLoader.discover("tests", pattern)
        buf = StringIO()
        with redirect_stdout(buf):
            r = unittest.TextTestRunner(stream=buf).run(tests)
        if not r.wasSuccessful():
            print(buf.getvalue())
            raise SystemExit(1)
        print("PASS", pattern, r.testsRun)
        total += r.testsRun
    return total


if __name__ == "__main__":
    print("PCP V2   |   OFFLINE ONLY   |   synthetic PDF and scripted tool calls")
    count = suite()
    print(
        "PASS",
        count,
        "tests | read-only extension, cache, evidence, permission and resume",
    )
    test = V2Tests()
    test.setUp()
    try:
        result = test.play(FETCH, SEARCH, READ, claim(), task=test.candidate())
        assert result == "pin_match"
        for path in sorted(test.path.glob("*/metrics.json")):
            met = read_json(path)
            print(
                " %02d  %-24s  options %d   source %s"
                % (met["step"], met["tool"], len(met["allowed"]), met["source"])
            )
        print(
            "PASS",
            result,
            "| release =",
            read_json(test.path / "summary.json")["release"],
        )
    finally:
        test.doCleanups()
    print("Live DeepSeek and manufacturer transport are audited separately.")
