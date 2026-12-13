"""Desktop DeepSeek only. One isolated output directory per part and attempt."""

from argparse import ArgumentParser
from datetime import datetime
from pathlib import Path
from pcp_execution.agent_runtime import live_client, run
from pcp_execution.document_review import DocumentTask
from v2_cases import cases, st_cases, CACHE, EVIDENCE


def main():
    parser = ArgumentParser()
    parser.add_argument("--part", nargs=3, metavar=("MPN", "MAKER", "PACKAGE"))
    parser.add_argument(
        "--case",
        choices=["all", "known", "new", "new1", "new2", "st", "pending"],
        default="all",
    )
    parser.add_argument("--budget", type=int, default=12, choices=range(1, 25))
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check PDF availability before any paid call. Reuse verified downloads.",
    )
    a = parser.parse_args()
    if a.case == "pending":
        if a.part:
            parser.error("pending cannot be combined with --part")
        a.preflight = True
    if a.resume and (
        a.refresh or a.preflight or (not a.part and a.case in ("all", "new", "st"))
    ):
        parser.error("resume needs one case, no refresh or preflight")
    if a.preflight and a.refresh:
        parser.error("preflight uses the cache; omit refresh")
    client = None
    if a.part:
        selected = [(dict(zip(("mpn", "manufacturer", "package"), a.part)), None, None)]
    elif a.case == "pending":
        selected = list(cases())[1:] + list(st_cases())
    elif a.case == "st":
        selected = list(st_cases())
    else:
        selected = [
            c
            for k, c in zip(("known", "new1", "new2"), cases())
            if a.case in (k, "all") or (a.case == "new" and k.startswith("new"))
        ]
    failed = False
    if a.preflight:
        from probe_v2 import probe

        rows = probe(selected)
        available = [r["part"] for r in rows if r["result"]["state"] == "identified"]
        for part, _, _ in selected:
            if part not in available:
                print(part["mpn"], "SKIPPED: PDF not verified, no model request")
                failed = True
        selected = [item for item in selected if item[0] in available]
        if a.case == "pending":
            print(
                "Preflight:",
                len(selected),
                "/ 4 identified. Model requests only for identified parts.",
                flush=True,
            )
            if not selected:
                print(
                    "No new DeepSeek calls. Full diagnostics in the probe file above."
                )

    for identity, candidate, design in selected:
        if client is None:
            client = live_client()
        task = DocumentTask(
            identity, CACHE, candidate=candidate, design=design, refresh=a.refresh
        )
        dest = EVIDENCE / datetime.now().strftime("live-%Y%m%d-%H%M%S-%f")
        print(identity["mpn"], dest, flush=True)
        result = run(task, client, dest, budget=a.budget, mode="live", resume=a.resume)
        print(result, flush=True)
        if result["status"] not in ("pin_match", "pin_mismatch", "documented"):
            failed = True
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
