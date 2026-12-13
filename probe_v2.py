"""Independent transport diagnostic. No model, no preset pin lookup."""

import json
from datetime import datetime
from time import monotonic
from pcp_execution.documents import Documents
from pcp_execution.vendor import transport_log
from v2_cases import cases, CACHE, EVIDENCE


def probe(selected=None):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    rows = []
    for part, _, _ in (cases() if selected is None else selected):
        docs = Documents(CACHE, part)
        for url in docs.urls:
            start = monotonic()
            log = {}
            token = transport_log.set(log)
            try:
                result = docs.safe_fetch(url)
            finally:
                transport_log.reset(token)
            if not log:
                log["client"] = "cache-only"
            row = dict(
                part=part,
                result=result,
                transport=log,
                elapsed_ms=round(1000 * (monotonic() - start)),
            )
            rows.append(row)
            print(
                part["mpn"],
                url,
                result["state"],
                result.get("reason", ""),
                result.get("errno") or "",
                log,
                flush=True,
            )
            if result["state"] == "identified" or result.get("reason") == "gaierror":
                break
    dest = EVIDENCE / datetime.now().strftime("probe-%Y%m%d-%H%M%S-%f.json")
    dest.write_text(json.dumps(rows, indent=2), "utf8")
    print(dest.name)
    return rows


if __name__ == "__main__":
    probe()
