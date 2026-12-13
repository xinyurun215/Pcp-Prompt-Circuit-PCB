"""Bind Nexperia orderable numbers to PDF type numbers using the manufacturer's OPN table."""

import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib import request

from .documents import atomic, sha
from .pin_review import require
from .vendor import NoRedirect

HEADER = ["12NC", "OPN", "Type No.", "Package", "State", "MSL"]


class Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.cell = None
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def fetch_rows(url):
    with request.build_opener(NoRedirect()).open(url, timeout=15) as response:
        require(
            response.code == 200 and response.headers.get_content_type() == "text/html",
            "invalid_opn_page",
        )
        data = response.read(2000001)
    require(len(data) <= 2000000, "invalid_opn_page")
    parser = Rows()
    parser.feed(data.decode("utf8"))
    parser.close()
    require(parser.rows.count(HEADER) == 1, "missing_opn_table")
    rows = parser.rows[parser.rows.index(HEADER) :]
    return [HEADER] + [
        r for r in rows[1:] if len(r) == len(HEADER) and re.fullmatch(r"\d{12}", r[0])
    ]


def ordering(mpn, directory, offline, evidence):
    """The host owns the directory. A model cannot supply a URL, table, path or digest."""
    match = re.fullmatch(r"([A-Z0-9][A-Z0-9-]{1,39}),[0-9]{3}", mpn)
    require(match, "unsupported_order_code")
    family = match[1]
    url = f"https://www.nexperia.com/chemical-content/{family}.html"
    evidence.update(url=url)
    directory = Path(directory)
    index = directory / (sha(url.encode()) + ".json")
    if index.exists():
        digest = json.loads(index.read_bytes())["sha256"]
        require(
            isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest),
            "invalid_opn_index",
        )
        data = (directory / (digest + ".json")).read_bytes()
        require(sha(data) == digest, "invalid_opn_hash")
        snapshot = json.loads(data)
        require(snapshot["url"] == url, "invalid_opn_origin")
        age = time.time() - snapshot["time"]
        require(age >= 0, "invalid_opn_time")
        if age >= 86400:
            require(not offline, "expired_opn_table")
            snapshot = None
    else:
        snapshot = None
    if snapshot is None:
        require(not offline, "missing_opn_table")
        snapshot = dict(
            url=url, rows=fetch_rows(url), source="vendor_html", time=time.time()
        )
        data = json.dumps(snapshot).encode()
        digest = sha(data)
        directory.mkdir(parents=True, exist_ok=True)
        atomic(directory / (digest + ".json"), data)
        atomic(index, json.dumps(dict(sha256=digest)).encode())
    evidence.update(
        snapshot_sha256=digest, source=snapshot["source"], time=snapshot["time"]
    )
    rows = snapshot["rows"]
    require(rows and rows[0] == HEADER, "invalid_opn_header")
    hits = [r for r in rows[1:] if isinstance(r, list) and len(r) == 6 and r[1] == mpn]
    require(hits, "missing_full_mpn")
    require(len(hits) == 1, "conflicting_order_codes")
    row = hits[0]
    evidence.update(row=row)
    require(re.fullmatch(r"\d{12}", row[0]) and row[2] == family, "opn_type_mismatch")
    package = re.fullmatch(r"([A-Za-z0-9-]+)(?:\s*\([^()]+\))?", row[3])
    require(package, "missing_opn_package")
    return family, package[1]
