"""Explicit compatibility entry for the historical example."""
from pathlib import Path
from pcp_planning.__main__ import read_json
from .board_profile import BoardProfile
from .layout import Board, box, center, congestion, escapes, footprint, gap, inside, pad_gap, place, tree, turn

EXAMPLE = BoardProfile(**read_json(Path(__file__).resolve().parents[1]/"examples/lamp_board.json"))
WEIGHTS = EXAMPLE.weights


class LampBoard(Board):
    def __init__(self, frozen, design, library, bounds):
        super().__init__(frozen,design,library,bounds,EXAMPLE)
        self.port = self.fixed["J1"]
