"""Print outcomes observed from isolated negative test cases."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "tests"))
from test_v2 import (
    V2Tests,
    PART,
    FETCH,
    READ,
    STOP,
    claim,
    DocumentTask,
    restore,
    read_json,
    sample,
)


def main():
    t = V2Tests()
    t.setUp()
    print("PCP V2  |  OFFLINE rejection tests  |  synthetic data only")

    def case(label, expected, *actions, task=None, reason=None):
        actual = t.play(*actions, task=task, out=label)
        assert actual == expected and not read_json(t.path / "summary.json")["release"]
        metrics = read_json(sorted(t.path.glob("*/metrics.json"))[-1])
        first = t.path / "01/evidence.json"
        detail = metrics.get("error") or (
            read_json(first)["result"].get("reason") if first.exists() else ""
        )
        if reason:
            assert detail == reason, (detail, reason)
        print("PASS  %-28s %-17s %s" % (label, actual, detail or ""))

    try:
        case(
            "01_swapped_pins",
            "pin_mismatch",
            FETCH,
            READ,
            claim(["1", "2"]),
            task=t.candidate(True),
        )
        assert read_json(t.path / "03/evidence.json")["result"]["mismatches"] == [
            "1",
            "2",
        ]
        case(
            "02_package",
            "unverified",
            FETCH,
            STOP,
            task=DocumentTask(dict(PART, package="SOIC8"), t.cache),
            reason="package_mismatch",
        )
        case(
            "03_nonexistent_SKU",
            "unverified",
            FETCH,
            STOP,
            task=DocumentTask(dict(PART, mpn="EX999X"), t.cache),
            reason="ambiguous_or_missing_order_code",
        )
        case(
            "04_unknown_manufacturer",
            "unverified",
            ("search_datasheet", dict(mpn=PART["mpn"])),
            STOP,
            task=DocumentTask(dict(PART, manufacturer="unknown"), t.cache),
        )
        case(
            "05_fabricated_symbol",
            "blocked",
            FETCH,
            READ,
            claim(symbol="LIE"),
            reason="unverified_claim",
        )
        try:
            restore(DocumentTask(dict(PART, mpn="OTHER"), t.cache), t.path)
        except ValueError as exc:
            assert str(exc) == "scope_mismatch"
            print("PASS  06_evidence_other_part       blocked           scope_mismatch")
        else:
            raise AssertionError("stale scope restored")
        case(
            "07_unauthorized_tool",
            "blocked",
            ("approve", {}),
            reason="tool_not_allowed",
        )
        case(
            "08_missing_evidence", "blocked", FETCH, claim(), reason="tool_not_allowed"
        )
        case(
            "09_false_match",
            "blocked",
            FETCH,
            READ,
            claim(),
            task=t.candidate(True),
            reason="unverified_claim",
        )
        t.download.return_value = sample(first="Changed")
        t.task.docs.fetch(t.task.docs.urls[0], refresh=True)
        try:
            restore(t.candidate(True), t.path)
        except ValueError as exc:
            assert str(exc) == "invalid_evidence"
            print(
                "PASS  10_document_changed          blocked           invalid_evidence"
            )
        else:
            raise AssertionError("old hash accepted")
        print("PASS  10/10 | no authorization granted | no EDA operations")
    finally:
        t.doCleanups()


if __name__ == "__main__":
    main()
