"""An injectable proposal interface. The included producer replays fixture files."""
import json
from pathlib import Path
from typing import Protocol


class ProducerUnavailable(ValueError):
    """A required producer could not return a candidate."""


class Producer(Protocol):
    def propose(self, order: dict) -> dict:
        """Return a candidate proposal for the exact work-order source version."""
        ...


class OfflineFixture:
    def __init__(self, path: Path):
        self.path = path

    def propose(self, order: dict) -> dict:
        # Binding is checked by the independent validator, not asserted here.
        return json.loads(self.path.read_text(encoding="utf-8"))
