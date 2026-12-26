"""Explicit compatibility entry for the historical example."""
from .lamp_layout import EXAMPLE
from .optimization import Trials as LampTrials, congestion, load_baseline, score as _score

LOCAL = tuple(EXAMPLE.optimization["local"])
SENSE, FEEDBACK, OUTPUT = LOCAL


def score(q, base):
    return _score(q, base, EXAMPLE)
