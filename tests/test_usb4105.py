from copy import deepcopy
import unittest

from pcp_execution.usb4105 import MIL, assess, corrected, gap_mm, revised_footprint, spacing, within


def example():
    records = {}
    for n, x, y in [("1",-4.32,4.18), ("2",4.32,4.18), ("3",4.32,0), ("4",-4.32,0)]:
        records[n] = dict(num=n, layerId=12, centerX=x/MIL, centerY=y/MIL, relativeAngle=90, padAngle=0,
                          hole=dict(holeType="SLOT", height=.5/MIL, width=1.5/MIL),
                          defaultPad=dict(padType="OVAL", width=.8/MIL, height=1.8/MIL))
    for side in (-1, 1):
        path = ["CIRCLE", side*2.89/MIL, 3.70/MIL, .325/MIL]
        records["hole"+str(side)] = dict(layerId=12, path=[path])
        records["mark"+str(side)] = dict(layerId=13, path=path.copy())
    return records


def drc(*errors):
    return dict(state="failed" if errors else "passed", totalCount=len(errors), failedItems=0,
                violations=[dict(errorType=x) for x in errors])


class ConnectorTests(unittest.TestCase):
    def test_revised_shell_expands_bounds_without_changing_library(self):
        records = corrected(example())
        pads = [dict(padId=n, padNumber=n, holeType="SLOT", rotation=0,
                     x=records[n]["centerX"], y=records[n]["centerY"]) for n in "1234"]
        source = dict(pads=pads, fullBBox=dict(minX=-180, maxX=180, minY=-80, maxY=180))
        result = revised_footprint(source, records)
        self.assertAlmostEqual(result["fullBBox"]["maxX"]*MIL, 4.82, places=5)
        self.assertAlmostEqual(result["pads"][0]["slotSize"]["width"]*MIL, .60, places=5)
        self.assertEqual(source["fullBBox"]["maxX"], 180)
        pads[0]["x"] += 1
        with self.assertRaisesRegex(ValueError, "unexpected shell"):
            revised_footprint(source, records)

    def test_inclusive_tolerance(self):
        self.assertTrue(within(.55,.60))
        self.assertTrue(within(.65,.60))
        self.assertFalse(within(.549999,.60))
        self.assertFalse(within(.650001,.60))

    def test_drawing_and_clearance_are_independent(self):
        old = example()
        saved = deepcopy(old)
        trial = corrected(old, locators=False)
        self.assertEqual(old,saved)
        self.assertFalse(assess(old,drc())["connector_ready"])
        trial["1"]["hole"]["height"] = .55/MIL
        row = assess(trial,drc("No Connection"))
        self.assertTrue(row["measurements"]["left.locator_y"]["within"])
        self.assertTrue(row["connector_ready"])
        self.assertFalse(row["release"])
        self.assertFalse(assess(trial,drc("Safe Spacing"))["connector_ready"])
        trial["1"]["hole"]["height"] = .54999/MIL
        self.assertEqual(assess(trial,drc())["outside"],["1.slot_width"])

    def test_wrong_slot_and_missing_evidence(self):
        records = example()
        records["1"]["relativeAngle"] = 0
        with self.assertRaisesRegex(ValueError, "orientation"):
            corrected(records)
        with self.assertRaisesRegex(ValueError,"incomplete"):
            assess(example(), dict(drc(),failedItems=1))
        del records["hole1"]
        with self.assertRaisesRegex(ValueError,"locator"):
            assess(records,drc())

    def test_native_scale_and_independent_geometry(self):
        pad = dict(num="B1",layerId=1,padAngle=0,centerX=120.08,centerY=93.39,
                   defaultPad=dict(padType="RECT",width=11.811,height=45.276,radius=0))
        hole = dict(layerId=12,path=[["CIRCLE",113.78,52.25,12.795]])
        records = dict(pad=pad,hole=hole)
        v = dict(obj1="idpad",obj2="idhole",obj1Type="SMD Pad",obj2Type="Slot Region",
                 minDistance=.5711205290388387,clearance=.6)
        self.assertAlmostEqual(spacing(records,"id",[v])[0]["approx_mm"],.1450646144)
        for change in [dict(minDistance=.057112),dict(obj2="foreign")]:
            with self.assertRaises(ValueError):
                spacing(records,"id",[v|change])
        hole["path"][0][2] -= .02/MIL
        self.assertGreater(gap_mm(pad,hole),.1524)
