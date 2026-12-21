import json
from unittest import TestCase

from pcp_execution.pcb_probe import pattern, verify


def record(kind, uid, **values):
    return json.dumps(dict(type=kind, id=uid)) + "||" + json.dumps(values) + "|\n"


class ProbeTests(TestCase):
    def setUp(self):
        self.library = record("DOCHEAD", "", docType="FOOTPRINT", uuid="R")
        self.library += record("PAD", "a", num="1", centerX=-29.66, centerY=0, layerId=1)
        self.library += record("PAD", "b", num="2", centerX=29.66, centerY=0, layerId=1)
        self.header = record("DOCHEAD", "", docType="PCB", uuid="P")
        self.data = []
        for name, x, y, rotation, connected in [
            ("R101", 100.125, 100.25, 0, "2"), ("R102", 500.625, 330.41, 90, "1")
        ]:
            self.data.append(record("COMPONENT", name, x=x, y=y, layerId=1, angle=rotation))
            self.data.append(record("ATTR", name+"d", parentId=name, key="Designator", value=name))
            self.data.append(record("ATTR", name+"f", parentId=name, key="Footprint", value="R"))
            for number, pad in [("1", "a"), ("2", "b")]:
                uid = json.dumps(["PAD_NET", name, number, pad], separators=(",", ":"))
                self.data.append(record("PAD_NET", uid, padNet="PCP_PROBE" if connected == number else ""))
        for i, line in enumerate(pattern()["lines"]):
            self.data.append(record("LINE", str(i), layerId=line["layer"], netName=line["net"],
                                    startX=line["x1"], startY=line["y1"], endX=line["x2"],
                                    endY=line["y2"], width=line["width"]))
        for i, via in enumerate(pattern()["vias"]):
            self.data.append(record("VIA", str(i), viaType="NORMAL", netName=via["net"],
                                    centerX=via["x"], centerY=via["y"], holeDiameter=via["hole"],
                                    viaDiameter=via["diameter"]))
        self.doc = self.header + "".join(self.data)
        self.disk = self.library + self.doc

    def test_order_independent_and_getter_rounding_disclosed(self):
        api = pattern()
        api["vias"][1]["hole"] = 13.6
        api["pads"][0]["x"] = 70.5
        result = verify("P", self.disk, self.header + "".join(reversed(self.data)), api)
        self.assertTrue(result["precise_native_readback"])
        self.assertFalse(result["release"])
        self.assertEqual(set(result["getters"]), {"pads", "vias"})

    def test_either_source_can_fail_exact_comparison(self):
        for before, after, group in [
            ("100.125", "100.126", "parts"), ('"angle": 90', '"angle": 0', "parts"),
            ('"padNet": "PCP_PROBE"', '"padNet": ""', "pads"),
            ('"layerId": 2', '"layerId": 1', "lines"), ("8.25", "8.24", "lines"),
            ("129.785", "129.78", "lines"), ("13.5", "13.6", "vias"),
            ('"viaDiameter": 24', '"viaDiameter": 23', "vias"),
        ]:
            with self.subTest(change=before):
                changed = self.doc.replace(before, after, 1)
                for source, disk, document in [
                    ("document", self.disk, changed), ("disk", self.library + changed, self.doc)
                ]:
                    result = verify("P", disk, document, pattern())
                    self.assertFalse(result["precise_native_readback"])
                    self.assertIn(group, result[source])
        self.assertTrue(verify("P", self.disk, self.doc, pattern())["precise_native_readback"])

    def test_missing_extra_and_duplicate(self):
        for doc in (self.doc.removesuffix(self.data[-1]), self.doc + self.data[-1].replace('"1"', '"new"')):
            self.assertFalse(verify("P", self.disk, doc, pattern())["precise_native_readback"])
        with self.assertRaisesRegex(ValueError, "duplicate primitive"):
            verify("P", self.disk, self.doc + self.data[-1], pattern())

    def test_unrelated_or_absent_board_fails_closed(self):
        for pcb, doc in [("other", self.doc), ("P", "")]:
            with self.assertRaisesRegex(ValueError, "PCB"):
                verify(pcb, self.disk, doc, pattern())
