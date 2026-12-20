"""Manufacturer URL resolvers and bounded, source-linked text extraction."""

import hashlib
import http.client
import json
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

import pymupdf

from . import vendor
from .pin_review import require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def maker(part):
    key = part["manufacturer"].strip().casefold()
    return {
        "texas instruments": "ti",
        "on semiconductor": "onsemi",
        "stmicroelectronics": "st",
    }.get(key, key)


def sources(part):
    """Discovery yields hypotheses only. No URL or family name is accepted from the model."""
    mpn = part["mpn"].upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{1,39}", mpn) or not part["package"].strip():
        return []
    brand = maker(part)
    if brand == "ti":
        # Strip common orderable packing/temperature suffixes. Confirm the full SKU in the PDF.
        family = re.sub(r"[A-Z]?(?:DBV|DBZ|DCK|DGS|DGK|PW|DRL|DR|D|P)R?$", "", mpn)
        stem = re.match(r"[A-Z0-9]*\d", family)
        keys = dict.fromkeys([family, stem[0] if stem else family, mpn])
        return [f"https://www.ti.com/lit/ds/symlink/{k.lower()}.pdf" for k in keys if k]
    if brand == "st":
        family = mpn.removesuffix("TR").lower()
        return (
            [f"https://www.st.com/resource/en/datasheet/{family}.pdf"] if family else []
        )
    if brand == "nexperia":
        return [f"https://assets.nexperia.com/documents/data-sheet/{mpn}.pdf"]
    if brand == "onsemi":
        return [f"https://www.onsemi.com/pdf/datasheet/{mpn.lower()}-d.pdf"]
    return []


def package_key(s):
    return re.sub(r"[\s-]", "", s.upper())


def ordering_row(part, pages):
    """Only an exact ordering row ties a package to a full part number."""
    sku = re.escape(part["mpn"])
    prefix = rf"(?<![\w.-]){sku}(?![\w.-])"
    if maker(part) == "st":
        # Order code, temperature range, footprint and packing in the device summary.
        row = (
            prefix
            + r"[ \t]+[−–-]?\d+\s+to\s+\+?\d+(?:\s*°\s*C)?\s+((?:H?LGA|QFN|TSSOP|SO)-?(\d{1,3})L?)(?=\s|$)"
        )
    elif maker(part) == "ti":
        row = (
            prefix
            + r"\s+(?:(?:Active|Production|ACTIVE|NRND|PREVIEW)\s+){0,3}([\w-]+)\s+\(?([A-Z]{1,4})\)?\s*\|?\s+(\d{1,3})\b"
        )
    else:
        row = (
            prefix
            + r"\s+(SOT-?\w+|SO-?\d+|TSSOP-?\d+)\s+[^;\n]{0,100};\s*(\d{1,3})\s+(?:pins|terminals|leads)\b"
        )
    hits = {}
    for page, text in pages.items():
        for match in re.finditer(row, text, re.I):
            package = package_key(match[1])
            code = match[2].upper() if maker(part) == "ti" else ""
            count = int(match[3] if code else match[2])
            hits.setdefault((package, code, count), dict(page=page, quote=match[0]))
    require(len(hits) == 1, "ambiguous_or_missing_order_code")
    (package, code, count), citation = next(iter(hits.items()))
    return dict(**citation, package=package, code=code, count=count)


def identify(part, pages):
    order = ordering_row(part, pages)
    package, count = order["package"], order["count"]
    requested = part["package"].upper().strip()
    require(
        (requested.count("-") <= 1 and package_key(requested) == package)
        or (
            requested.endswith("-" + str(count))
            and package_key(requested.rsplit("-", 1)[0]) == package
        ),
        "package_mismatch",
    )
    require(1 <= count <= 100, "unsupported_pin_count")
    return order


def numbered_ti_pins(text, order, part):
    """TI shared NAME/NO. table. Bind the family, listed variant and package drawing."""
    title = re.search(r"Pin Functions:\s+([A-Z0-9]+(?:x[0-9]+)?)(?: Dual)?[ \t]*$", text, re.M)
    if not title or len(re.findall(r"\bNAME\s+NO\.", text)) != 1:
        return {}
    family = title[1].replace("x", "[0-9]")
    device = re.fullmatch(f"({family})" + re.escape(order["code"]) + "R?", part["mpn"])
    if not device or not re.search(r"\b"+device[1]+r"\b", text):
        return {}
    drawing = re.findall(r"Figure [\d-]+\. ([A-Z, ]+) Packages\s+(\d+)-Pin ([\w, -]+)", text)
    if not any(order["code"] in codes.split(", ") and int(n) == order["count"]
               and order["package"] in packages.strip().split(", ") for codes, n, packages in drawing):
        return {}
    rows = {}
    for line in re.split(r"\bNAME\s+NO\.", text)[1].splitlines():
        m = re.fullmatch(r"\s*([A-Z][A-Z0-9+–−-]*)\s+(\d+)\s+(?:I|O|Input|Output|—)\s+\S.*", line)
        if m:
            if m[2] in rows:
                return {}
            rows[m[2]] = dict(symbol=m[1].replace("–", "-").replace("−", "-"), quote=line.strip()[:240])
    return rows if set(rows) == {str(i+1) for i in range(order["count"])} else {}


def pin_rows(text, order, part):
    """Handle numbered symbol tables and TI's NAME / package-columns format."""
    rows = {}
    lines = text.splitlines()
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if re.search(r"Pinning information|Pin Functions\b", line, re.I)
        ),
        None,
    )
    if start is None:
        return {}
    block = lines[start : start + order["count"] + 22]
    code = order["code"]
    if code:
        if re.search(r"\bNAME\s+NO\.", text):
            return numbered_ti_pins(text, order, part)
        # Multiple variants often have separate tables. Require the named device and package column.
        title = block[0].split(":", 1)
        if (
            len(title) != 2
            or not re.fullmatch(r"[A-Za-z0-9-]+", title[1].strip())
            or not re.match(re.escape(title[1].strip()) + r"(?!\d)", part["mpn"], re.I)
        ):
            return {}
        header = next(
            (
                i
                for i, line in enumerate(block)
                if re.search(r"\bNAME\b", line, re.I)
                and re.search(rf"\b{code}\b", line)
            ),
            None,
        )
        if header is None:
            return {}
        cols = block[header].split("NAME")[-1].split()
        if code not in cols or cols.count(code) != 1:
            return {}
        col = cols.index(code)
        data = block[header + 1 :]
    else:
        header = next(
            (
                i
                for i, line in enumerate(block)
                if re.search(r"Pin\s+Symbol\s+Description", line, re.I)
            ),
            None,
        )
        if header is None or not re.search(
            r"(?<![\w.-])" + re.escape(part["mpn"]) + r"(?![\w.-])", text, re.I
        ):
            return {}
        data = block[header + 1 :]
    for raw in data:
        line = raw.strip().replace("−", "-").replace("–", "-")
        if re.search(
            r"Ordering information|Pin Functions|Copyright|^Table \d+", line, re.I
        ):
            break
        if code:
            cells = line.split()
            if len(cells) <= len(cols) or not re.fullmatch(
                r"[A-Z+/-][A-Za-z0-9_+/-]*", cells[0]
            ):
                continue
            if not all(re.fullmatch(r"\d+|—|-", v) for v in cells[1 : len(cols) + 1]):
                continue
            num, symbol = cells[1 + col], cells[0]
            if not num.isdigit():
                continue
        else:
            m = re.match(
                r"^(\d+)\s+([A-Za-z][\w+/-]*(?:;\s*[A-Za-z][\w+/-]*)*)\s+\S", line
            )
            if not m:
                continue
            num, symbol = m.groups()
        if num in rows:
            return {}
        rows[num] = dict(symbol=symbol, quote=raw.strip()[:240])
    if set(rows) != {str(i + 1) for i in range(order["count"])}:
        return {}
    return rows


def grid_pins(page, count):
    """Preserve the cell boundaries of multiline pin names and numbered footnotes."""
    matched = []
    for grid in page.find_tables().tables:
        cells = grid.extract()
        if not cells:
            continue
        header = [re.sub(r"\W", "", (v or "").casefold()) for v in cells[0]]
        if header not in (["pin", "name", "function"], ["pinno", "name", "function"]):
            continue
        if len(cells) != count + 1:
            return {}
        rows = {}
        for number, name, description in cells[1:]:
            match = re.fullmatch(r"(\d+)(?:\s*\(\d+\))?", (number or "").strip())
            names = (name or "").split()
            if (
                not match
                or match[1] in rows
                or not names
                or not (description or "").strip()
            ):
                return {}
            if any(not re.fullmatch(r"[A-Za-z][a-zA-Z0-9_/+-]*", v) for v in names):
                return {}
            rows[match[1]] = dict(
                symbol="/".join(names),
                quote="\n".join([number, name, description])[:240],
            )
        if set(rows) != {str(i + 1) for i in range(count)}:
            return {}
        matched.append(rows)
    require(len(matched) <= 1, "conflicting_evidence")
    return matched[0] if matched else {}


def parameters(text):
    """Quote limits with units and the surrounding test conditions. Never infer missing conditions."""
    found = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    section = None
    for i, line in enumerate(lines):
        if re.search(
            r"electrical characteristics|recommended operating conditions|limiting values|absolute maximum ratings|quick reference data|^\d+\.? Characteristics",
            line,
            re.I,
        ):
            section = line[:110]
            continue
        if not section:
            continue
        if re.search(
            r"Pinning information|Ordering information|^Fig\.|^Copyright", line, re.I
        ):
            break
        if re.search(r"\d\s*(?:[pnuµμmkM]?(?:V|A|W|Ω|Hz|F|s)|°C)\b", line):
            conditions = [
                v[:180]
                for v in lines[max(0, i - 2) : i + 1]
                if re.search(r"[=<>≤≥]|unless otherwise|at \d", v, re.I)
            ]
            found.append(
                dict(section=section, quote=line[:240], conditions=conditions or None)
            )
            if len(found) == 4:
                break
    return found


def parse_pdf(data):
    require(len(data) <= 16000000 and data.startswith(b"%PDF"), "invalid_pdf")
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        require(0 < len(doc) <= 250 and not doc.needs_pass, "invalid_pdf")
        return {i + 1: p.get_text("text", sort=True)[:40000] for i, p in enumerate(doc)}


def atomic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    Path(f.name).replace(path)


class Documents:
    def __init__(self, cache, part):
        self.cache = Path(cache)
        self.part = part
        self.urls = sources(part)
        self.cache.mkdir(parents=True, exist_ok=True)

    def index(self, url):
        require(url in self.urls, "unknown_origin")
        return self.cache / (sha(url.encode()) + ".json")

    def current(self, url):
        path = self.index(url)
        if not path.exists():
            return None
        meta = json.loads(path.read_bytes())
        require(
            meta["url"] == url and re.fullmatch("[0-9a-f]{64}", meta["sha256"]),
            "invalid_cache",
        )
        require(0 <= time.time() - meta["time"] < 86400, "cache_expired")
        return meta["sha256"]

    def checked_bytes(self, url, digest):
        require(self.current(url) == digest, "stale_document")
        data = (self.cache / (digest + ".pdf")).read_bytes()
        require(sha(data) == digest, "invalid_cache")
        return data

    def load(self, url, digest):
        return parse_pdf(self.checked_bytes(url, digest))

    def table(self, doc, page, text, order):
        if maker(self.part) != "st":
            return pin_rows(text, order, self.part)
        family = self.part["mpn"].upper().removesuffix("TR")
        if not re.search(
            r"(?<![\w.-])" + re.escape(family) + r"(?![\w.-])", text, re.I
        ):
            return {}
        if not re.search(r"pin\s*(?:#|no\.?)\s*name\s+function", text, re.I):
            return {}
        data = self.checked_bytes(doc["url"], doc["sha256"])
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            return grid_pins(pdf[page - 1], order["count"])

    def fetch(self, url, refresh=False, offline=False):
        path = self.index(url)
        if not refresh and path.exists():
            try:
                digest = self.current(url)
                pages = self.load(url, digest)
            except ValueError as exc:
                if offline or str(exc) != "cache_expired":
                    raise
                refresh = True
        else:
            refresh = True
        if refresh:
            require(not offline, "missing_cache")
            data = vendor.download(url)
            pages = parse_pdf(data)
            digest = sha(data)
            atomic(self.cache / (digest + ".pdf"), data)
            atomic(
                path,
                json.dumps(dict(url=url, sha256=digest, time=time.time())).encode(),
            )
        doc = dict(url=url, sha256=digest, pages=len(pages))
        try:
            order = identify(self.part, pages)
        except ValueError as exc:
            return dict(**doc, state="unverified", reason=str(exc))
        return dict(**doc, state="identified", order=order)

    def safe_fetch(self, url, **kwargs):
        try:
            return self.fetch(url, **kwargs)
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            RuntimeError,
            KeyError,
            pymupdf.FileDataError,
        ) as e:
            reason = (
                str(e)
                if isinstance(e, ValueError)
                and re.fullmatch(r"[a-z_]+|HTTP \d+", str(e))
                else type(e).__name__
            )
            return dict(
                state="unverified",
                url=url,
                reason=reason,
                errno=getattr(e, "errno", None),
            )

    def verify_table(self, doc, page):
        pages = self.load(doc["url"], doc["sha256"])
        order = identify(self.part, pages)
        require(order == doc["order"] and page in pages, "stale_document")
        selected = self.table(doc, page, pages[page], order)
        require(selected, "missing_evidence")
        pins = {k: r["symbol"] for k, r in selected.items()}
        for n, text in pages.items():
            if n != page and (other := self.table(doc, n, text, order)):
                require(
                    pins == {k: r["symbol"] for k, r in other.items()},
                    "conflicting_evidence",
                )
        return pins

    def search(self, doc, term):
        pages = self.load(doc["url"], doc["sha256"])
        hits = []
        for number, text in pages.items():
            loc = text.casefold().find(term.casefold())
            if loc >= 0:
                hits.append(dict(page=number, quote=text[max(0, loc - 35) : loc + 90]))
        return dict(
            url=doc["url"], sha256=doc["sha256"], hits=hits[:8], total=len(hits)
        )

    def read(self, doc, page, offset=0):
        pages = self.load(doc["url"], doc["sha256"])
        require(page in pages, "page_out_of_range")
        text = pages[page]
        require(offset == 0 or offset < len(text), "invalid_offset")
        order = identify(self.part, pages)
        require(order == doc["order"], "stale_document")
        return dict(
            url=doc["url"],
            sha256=doc["sha256"],
            page=page,
            offset=offset,
            quote=text[offset : offset + 900],
            more=len(text) > offset + 900,
            pins=self.table(doc, page, text, order),
            parameters=parameters(text),
        )
