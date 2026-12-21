import unittest

from pcp_execution.lamp_layout import (box, congestion, escapes, footprint, gap, inside, pad_gap,
                                       place, tree)
from pcp_execution.schematic_review import compare
from pcp_execution.placement_review import extract


class SchematicTests(unittest.TestCase):
    def setUp(self):
        component = dict(manufacturer="M", mpn="A", lcsc_id="C1", package="S", footprint=dict(name="F"))
        self.parts = {"U1":dict(component, pins=[dict(number="1",net="OUT"),dict(number="2",net="NC_2")])}
        self.lib = {"U1":dict(component=component)}
        self.props = {"Manufacturer":"M","Manufacturer Part":"A","Supplier Part":"C1","Supplier Footprint":"S",
                      "Designator":"U1","FootprintName":"F","Footprint":"id","Convert to PCB":"yes"}
        self.pins = {"1":dict(number="1", net="OUT"), "2":dict(number="2", net="")}
        self.netlist = dict(components=dict(uid=dict(props=self.props,pinInfoMap=self.pins)))
        self.symbols = [dict(ref="U1",mpn="A",supplier="C1",footprint=dict(name="F",uuid="id"),
                             pins=[[n,n=="2"]]) for n in ("2","1")]

    def check(self):
        return compare(self.parts,self.lib,self.netlist,self.symbols)

    def test_multiple_symbols_then_wrong_net_and_restore(self):
        original = self.check()
        self.assertEqual(original, ({"U1":{"1":"OUT","2":"NC_2"}},[]))
        self.pins["1"]["net"]="GND"
        self.assertEqual([e["pin"] for e in self.check()[1]],["U1.1"])
        self.pins["1"]["net"]="OUT"
        self.assertEqual(self.check(),original)

    def test_missing_nc_flag_and_duplicate_pin(self):
        self.symbols[0]["pins"][0][1]=False
        self.assertEqual(self.check()[1][0]["pin"],"U1.2")
        self.symbols.append(self.symbols[0])
        with self.assertRaisesRegex(ValueError,"invalid symbol pin"):
            self.check()

    def test_wrong_footprint_and_part(self):
        for field in ("Footprint","Manufacturer Part","Supplier Part"):
            with self.subTest(field=field):
                old=self.props[field]
                self.props[field]="wrong"
                with self.assertRaises(ValueError):
                    self.check()
                self.props[field]=old


class PlacementTests(unittest.TestCase):
    def test_native_rotation_equivalence_is_exact(self):
        def read(angle):
            source = ('{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"p"}|\n'
                      '{"type":"COMPONENT","id":"a"}||{"angle":%s,"x":5}|' % angle)
            return extract(source, "p")

        self.assertEqual(read(270), read(-90))
        self.assertNotEqual(read(270), read(-89.99))
        self.assertNotEqual(read(270), read(90))

    def test_orthogonal_rotation_and_units(self):
        rect=dict(minX=-50,minY=-100,maxX=150,maxY=50)
        for angle, expected in [(0,(-50,-100,150,50)),(90,(-50,-50,100,150)),
                                (180,(-150,-50,50,100)),(270,(-100,-150,50,50))]:
            self.assertEqual(box(rect,angle),tuple(v*.0254 for v in expected))

    def test_bound_footprint_rejects_bad_pads(self):
        rect=dict(minX=-50,minY=-100,maxX=150,maxY=50)
        pad=dict(padNumber="2",layerIds=[1],bbox=rect)
        g=dict(fullBBox=rect,pads=[pad])
        shape=footprint(g,90,{"2":"NET"})
        body,pads=place(shape,(5,6,90))
        self.assertEqual(pads["2"],(body,"NET",True))
        for wrong in [[],[pad,pad],[dict(pad,padNumber="1")],[dict(pad,layerIds=[2])]]:
            with self.assertRaises(ValueError):
                footprint(dict(g,pads=wrong),0,{"2":"NET"})

    def test_only_connector_body_can_overhang(self):
        self.assertFalse(inside((0,-.1,5,5),40,30))
        self.assertTrue(inside((0,-.1,5,5),40,30,True))
        self.assertFalse(inside((-1,0,5,5),40,30,True))
        self.assertEqual(gap((0,0,1,1),(.5,.5,2,2)),0)

    def test_different_net_surface_mount_gap(self):
        pads=dict(a=((0,0,1,1),"A",True),b=((1,0,2,1),"A",True),
                  c=((2.125,0,3,1),"B",True),d=((2,0,2.1,1),"D",False))
        self.assertEqual(pad_gap(pads),(.125,"b","c"))

    def test_length_and_congestion(self):
        edges=list(tree([(0,0),(4,0),(4,3),(4,3)]))
        self.assertEqual(sum(e[2] for e in edges),7)
        self.assertAlmostEqual(congestion([((0,0),(4,0))]*2,.2)[0],.2)

    def test_escape_with_neighbours_and_no_connect(self):
        pads=dict(a=((2,2,3,3),"A",True))
        self.assertEqual(escapes(pads,5,5,.1,.1),[])
        for i,rect in enumerate(((1,2,1.8,3),(3.2,2,4,3),(2,1,3,1.8),(2,3.2,3,4))):
            pads[str(i)]=(rect,"NC_"+str(i),True)
        self.assertEqual(escapes(pads,5,5,.1,.1),["a"])
