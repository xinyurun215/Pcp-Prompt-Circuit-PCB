"""Only component identity is supplied for new parts."""

from pathlib import Path
from pcp_planning.__main__ import read_json
from pcp_execution.vendor import TABLE

HERE = Path(__file__).resolve().parent
EVIDENCE = HERE / "v2-evidence"
CACHE = EVIDENCE / "cache"
FIRST = HERE / "examples" / "agent_pins.json"


def cases(design_path=FIRST):
    design = read_json(design_path)
    (part,) = [p for p in design["parts"] if p["ref"] == "U1"]
    yield {k: part[k] for k in ("mpn", "manufacturer", "package")}, part, design
    for mpn in ("2N7002P", "BAT54S"):
        if mpn in TABLE:
            raise ValueError("not a blind part")
        yield dict(mpn=mpn, manufacturer="Nexperia", package="SOT23"), None, None


def st_cases():
    """Separate blind cohort. The original three cases remain unchanged."""
    for mpn, package in (("LIS2DH12TR", "LGA-12"), ("LIS3DHTR", "LGA-16")):
        if mpn in TABLE:
            raise ValueError("not a blind part")
        yield dict(
            mpn=mpn, manufacturer="STMicroelectronics", package=package
        ), None, None
