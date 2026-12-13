"""Explicit vendor allowlist. Download never uses model-provided URLs."""

from pathlib import Path
import hashlib
import json
import re
from contextvars import ContextVar
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
TABLE = json.loads((ROOT / "evidence.json").read_bytes())


def extract(mpn, page):
    text = " ".join(page.replace("−", "-").replace("–", "-").split())
    if mpn == "TLV333IDBVR":
        if "DBV" not in text or "TLV333" not in text:
            raise ValueError("DBV missing")
        pairs = re.findall(r"(?<!\S)(-IN|\+IN|OUT|V-|V\+)\s+([1-5])\b", text)
    elif mpn == "TL431AIDBZR":
        if "DBZ" not in text or "TL431" not in text:
            raise ValueError("DBZ missing")
        pairs = re.findall(r"\b(CATHODE|REF|ANODE)\s+([1-3])\s+[345]\b", text)
    elif mpn == "2N7002":
        if "2N7002" not in text:
            raise ValueError("part missing")
        matches = re.findall(
            r"1\s*-\s*(Gate)\s+2\s*-\s*(Source)\s+3\s*-\s*(Drain)\s+SOT-23", text
        )
        if len(matches) != 1:
            raise ValueError("SOT-23 diagram ambiguous")
        pairs = [(name, str(i)) for i, name in enumerate(matches[0], 1)]
    else:
        raise ValueError("unsupported")
    result = {n: name for name, n in pairs}
    if len(pairs) != len(result) or result != TABLE[mpn]["pins"]:
        raise ValueError("pin table requires review")
    return result


# Diagnostics are local only. Never include headers, credentials or response bodies in agent memory.
transport_log = ContextVar("vendor_transport", default=None)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def note_response(log, response):
    mime = response.headers.get_content_type().lower()
    log.update(
        status=response.code,
        media_type=(
            mime
            if mime
            in {
                "application/pdf",
                "application/octet-stream",
                "text/html",
                "application/json",
                "text/plain",
            }
            else "other"
        ),
        via_present="Via" in response.headers,
        retry_after_present="Retry-After" in response.headers,
    )


def download(source):
    url = urlsplit(source)
    hosts = {"www.ti.com", "www.onsemi.com", "assets.nexperia.com", "www.st.com"}
    if (
        url.scheme != "https"
        or url.netloc not in hosts
        or url.query
        or url.fragment
        or not url.path.lower().endswith(".pdf")
    ):
        raise ValueError("host")
    log = transport_log.get()
    if log is None:
        log = {}
    log["client"] = "urllib-default"
    log["system_proxy_selected"] = bool(
        request.getproxies().get("https")
    ) and not request.proxy_bypass(url.hostname)
    req = request.Request(
        source,
        headers={
            "User-Agent": "PCP-DatasheetReader/2.0",
            "Accept": "application/pdf, application/octet-stream;q=0.8",
        },
    )
    # Use the standard platform policy. One HTTPS request, no redirects or direct retry.
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=15) as response:
            note_response(log, response)
            if response.code != 200:
                raise ValueError("HTTP " + str(response.code))
            size = response.headers.get("Content-Length")
            if size and (not size.isdigit() or int(size) > 16000000):
                raise ValueError("invalid_size")
            pdf = response.read(16000001)
            log["bytes"] = len(pdf)
            if size and int(size) != len(pdf):
                raise ValueError("truncated_pdf")
    except HTTPError as exc:
        try:
            note_response(log, exc)
        finally:
            exc.close()
        raise ValueError("HTTP " + str(exc.code)) from None
    except URLError as exc:
        if isinstance(exc.reason, OSError):
            raise exc.reason from None
        raise ValueError("transport_error") from None
    if len(pdf) > 16000000 or not pdf.startswith(b"%PDF"):
        raise ValueError("invalid_pdf")
    return pdf


def refresh(mpn):
    import pymupdf

    row = TABLE[mpn]
    pdf = download(row["source"])
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        page = doc[row["page"] - 1].get_text()
        result = extract(mpn, page)
    return dict(status="MATCH", pins=result, sha256=hashlib.sha256(pdf).hexdigest())


if __name__ == "__main__":
    report = {}
    for mpn in TABLE:
        try:
            report[mpn] = refresh(mpn)
        except Exception as e:
            report[mpn] = dict(
                status="UNVERIFIED",
                reason=type(e).__name__,
                errno=getattr(e, "errno", None),
            )
    print(report)
    (ROOT / "refresh.json").write_text(json.dumps(report, indent=2), "utf8")
