import argparse
from pathlib import Path
import tempfile
from pcp_execution.agent import PinTask, load_project
from pcp_execution.agent_runtime import run, restore, parse
from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint

parser = argparse.ArgumentParser(
    description="Replay an existing V1 U2 run without using the network."
)
for field in ("inputs", "design", "run"):
    parser.add_argument("--" + field, type=Path, required=True)
a = parser.parse_args()
live = a.run
project = load_project(a.inputs, a.design)
task = PinTask(project, "U2")
summary = read_json(live / "summary.json")
events, status = restore(task, live)
assert status == summary["status"] == "pin_mismatch"
assert [e["id"] for e in events] == summary["evidence"]
print("PCP  |  DeepSeek Flash  |  recorded live tool calls  |  independent replay")
print("Run", live.name, "| 3 tools, 1 per request | no EDA")
print("Tool                   input     output     total      time(ms)")
totals = {k: 0 for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
elapsed = 0
responses = []
for i, e in enumerate(events, 1):
    p = live / f"{i:02d}"
    req = read_json(p / "request.json")
    response = read_json(p / "response.json")
    metrics = read_json(p / "metrics.json")
    assert fingerprint(req) == metrics["request_sha256"]
    assert len(req["messages"]) == 2 and len(req["tools"]) == 1
    assert req["model"] == response["model"] == "deepseek-flash"
    assert parse(response, {req["tools"][0]["function"]["name"]}) == (
        e["tool"],
        e["args"],
    )
    assert metrics["usage"] == response["usage"]
    assert "TLV333" not in req["messages"][1]["content"]
    for k in totals:
        totals[k] += metrics["usage"][k]
    elapsed += metrics["elapsed_ms"]
    print(
        "%-20s %7d %10d %9d %12d"
        % (e["tool"], *[response["usage"][k] for k in totals], metrics["elapsed_ms"])
    )
    responses.append((req, response))
assert summary["totals"] == totals and elapsed == summary["elapsed_ms"]
print("%-20s %7d %10d %9d %12d" % ("TOTAL", *totals.values(), elapsed))
print("U2 /", task.mpn, "| TI DBZ p.4 | local vendor extract")
for n, pin in events[1]["result"]["pins"].items():
    print("  pin", n, "| design", task.pins[n].ljust(10), "| reference", pin)


def playback(request):
    saved, reply = responses.pop(0)
    assert request == saved
    return reply


with tempfile.TemporaryDirectory() as tmp:
    report = run(task, playback, Path(tmp) / "replay", budget=3, mode="replay")
    assert not responses and report["evidence"] == summary["evidence"]
    assert report["status"] == status and not report["release"]
print("PASS  requests and evidence reproduced | pin_mismatch | no approval")
