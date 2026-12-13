"""Read-only inspection of live attempts. No raw model reasoning is printed."""

import argparse
from pathlib import Path
from pcp_execution.agent_runtime import MODEL, parse, restore
from pcp_execution.document_review import DocumentTask
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from v2_cases import EVIDENCE, FIRST, cases


def trace(folder, known):
    b = read_json(folder / "binding.json")
    part = b["identity"]
    s = read_json(folder / "summary.json")
    assert s["mode"] == "live" and not s["release"] and fingerprint(b) == s["scope"]
    rows = []
    replies = 0
    for path in sorted(folder.glob("*/metrics.json")):
        m = read_json(path)
        req = read_json(path.parent / "request.json")
        assert req["model"] == MODEL and fingerprint(req) == m["request_sha256"]
        allowed = [t["function"]["name"] for t in req["tools"]]
        if "allowed" in m:
            assert m["allowed"] == allowed
        response = path.parent / "response.json"
        if response.exists():
            replies += 1
            raw = read_json(response)
            assert raw.get("usage", {}) == m["usage"]
            if not m.get("error"):
                name, args = parse(raw, set(allowed))
                event = read_json(path.parent / "evidence.json")
                assert (name, args) == (event["tool"], event["args"])
        rows.append(m)
    assert s["calls"] == len(rows) and s["elapsed_ms"] == sum(
        m["elapsed_ms"] for m in rows
    )
    assert replies == s.get("responses", replies)
    for k, v in (s["totals"] or {}).items():
        assert v == sum(m.get("usage", {}).get(k, 0) for m in rows)
    if s["evidence"] and s["status"] in ("pin_match", "pin_mismatch", "documented"):
        c, d = known.get(part["mpn"], (None, None))
        if b["candidate"] == fingerprint(None):
            c, d = None, None
        events, status = restore(
            DocumentTask(part, folder.parent / "cache", candidate=c, design=d), folder
        )
        assert [e["id"] for e in events] == s["evidence"] and status == s["status"]
    print(
        "%-14s %-24s %3d ms   replies %d   %s"
        % (part["mpn"], folder.name[5:], s["elapsed_ms"], replies, s["status"])
    )
    for m in rows:
        if m.get("tool"):
            print(
                " ",
                m["step"],
                m["tool"],
                m["elapsed_ms"],
                "ms",
                m["usage"].get("total_tokens"),
                "tokens",
            )
            step = folder / f"{m['step']:02d}"
            if (step / "evidence.json").exists():
                e = read_json(step / "evidence.json")
                r = e["result"]
                print("  allowed", m.get("allowed"), "chosen", e["args"])
                print(
                    "  evidence",
                    e["id"][:12],
                    {
                        k: r[k]
                        for k in (
                            "state",
                            "reason",
                            "url",
                            "sha256",
                            "page",
                            "pins",
                            "total",
                            "mismatches",
                            "issue",
                        )
                        if k in r
                    },
                )
                if "hits" in r:
                    print("  pages", [h["page"] for h in r["hits"]])
                if (step / "memory.json").exists():
                    snapshot = read_json(step / "memory.json")
                    print(
                        "  progress",
                        snapshot["progress"],
                        "unresolved",
                        snapshot["unresolved"],
                    )
        if m.get("error"):
            print(" ", m["error"], m.get("errno", ""))
    return len(rows), replies, s["elapsed_ms"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=EVIDENCE)
    parser.add_argument("--design", type=Path, default=FIRST)
    args = parser.parse_args()
    print("PCP V2  |  desktop DeepSeek Flash  |  recorded attempts")
    known = {p["mpn"]: (c, d) for p, c, d in cases(args.design)}
    results = [
        trace(f, known)
        for f in sorted(args.evidence.glob("live-*"))
        if (f / "summary.json").exists()
    ]
    if not results:
        print("No recorded model attempts.")
    else:
        print(
            "Attempts %d   responses %d   transport + model %d ms"
            % tuple(map(sum, zip(*results)))
        )
    probes = sorted(args.evidence.glob("probe-*.json"))
    if not probes:
        raise SystemExit(0)
    print("Manufacturer HTTPS | latest independent diagnostic")
    for row in read_json(probes[-1]):
        r = row["result"]
        print(
            row["part"]["mpn"],
            r["state"],
            r.get("reason", ""),
            r.get("errno", ""),
            row["elapsed_ms"],
            "ms",
        )
