import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from pcp_requirements.board_conventions import BoardConvention
from pcp_requirements.order import fingerprint


class BoardConventionTests(unittest.TestCase):
    def test_explicit_geometry_drives_text_and_clearance(self):
        board = BoardConvention(40, 25, 4, 2, 5, 2.5)
        self.assertIn("W=40 mm", board.supplement)
        self.assertIn("H=25 mm", board.supplement)
        self.assertIn("孔心距相邻两条板边各 5 mm", board.supplement)
        self.assertIn("(35, 20)", board.supplement)
        self.assertEqual(board.holes[-1], [35, 20, 2])
        self.assertEqual(board.hole_gap, 1.5)

    def test_impossible_geometry_is_not_published(self):
        for w, h, diameter, offset, radius in [
            (30, 20, 3.2, 1, 3), (10, 32, 3.2, 4, 3), (30, 20, 3.2, 4, 1.5)
        ]:
            with self.subTest(width=w, offset=offset), self.assertRaises(ValueError):
                BoardConvention(w, h, 2, diameter, offset, radius)


EXAM = Path(__file__).resolve().parents[1]/"evidence/p6/round2-review-t004/exam.py"


@unittest.skipUnless(EXAM.is_file(), "local frozen exam assets required")
class PublicOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("exam_t004", EXAM)
        cls.exam = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(cls.exam)

    def test_declared_order_and_profile_agree(self):
        for i, size, centers in [
            (2, [46, 32], [(4, 4), (4, 28), (42, 4), (42, 28)]),
            (3, [60, 42], [(4, 4), (4, 38), (56, 4), (56, 38)]),
        ]:
            with self.subTest(question=i):
                q = self.exam.problem(i)
                order = self.exam.order_for(i, q)
                source = order["sources"]["board_convention"]
                self.assertEqual(source["kind"], "supplement")
                self.assertEqual(order["source_sha256"], fingerprint(order["sources"]))
                self.assertIn(f"W={size[0]} mm", source["text"])
                self.assertIn(f"H={size[1]} mm", source["text"])
                self.assertIn("孔心距相邻两条板边各 4 mm", source["text"])
                for center in centers:
                    self.assertIn(str(center), source["text"])
                parts = [dict(ref="R1", lcsc_id="C25804", pins={"1":"A", "2":"B"})]
                saved = json.loads(json.dumps(self.exam.get_spec(q, parts)))
                profile = self.exam.board(saved).profile
                self.assertEqual(profile.size_mm, size)
                self.assertEqual(profile.copper_layers, 2)
                self.assertEqual(profile.mounting_holes_mm, [[x,y,3.2] for x,y in centers])
                self.assertEqual(profile.hole_gap_mm + 3.2/2, 3)
                self.assertEqual(saved["board_convention"], source["text"])
                saved["size"].reverse()
                with self.assertRaisesRegex(ValueError, "board_convention_mismatch"):
                    self.exam.board(saved)
                saved["size"].reverse()
                saved["mounting_holes_mm"][1][1] -= 1
                with self.assertRaisesRegex(ValueError, "board_convention_mismatch"):
                    self.exam.board(saved)

    def test_old_or_conflicting_text_cannot_select_an_implicit_board(self):
        original = (self.exam.Q/"public/02.md").read_text(encoding="utf8")
        published = self.exam.problem(2)
        for text in (original, "用户定制板 46 × 32，双层，孔边距 4 mm。",
                     published.replace("W=46 mm", "W=32 mm"),
                     published.replace("孔心距相邻两条板边", "孔边距相邻两条板边"),
                     "用户另指定孔边距 4 mm。\n" + published):
            with self.subTest(text=text[-80:]), self.assertRaisesRegex(ValueError, "board_clarification_required"):
                self.exam.get_spec(text, [])

    def test_different_question_cannot_be_used_as_source(self):
        with self.assertRaisesRegex(ValueError, "board_clarification_required"):
            self.exam.order_for(3, self.exam.problem(2))

    def test_legacy_board_without_declaration_needs_clarification(self):
        with self.assertRaisesRegex(ValueError, "board_clarification_required"):
            self.exam.board(dict(size=[46, 32], layers=2))
