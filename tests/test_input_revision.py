"""Only the screened USB input part can change on an existing candidate."""
from copy import deepcopy
import unittest

from pcp_execution.input_revision import options, rebind
from pcp_requirements.order import fingerprint


class InputRevisionTests(unittest.TestCase):
    def setUp(self):
        self.d = dict(parts=[])
        self.spec = dict(schema="pcp.controller.v1", models={}, conditions=dict(max_V=5.5))
        sources = {}
        for i,(ref,cap,volts,package) in enumerate([
                ("inlet",10,10,"A"), ("low",2.2,5,"A"), ("large",12,10,"A"),
                ("other",4.7,16,"B"), ("good",3.3,10,"A")],1):
            code="C"+str(i)
            self.d["parts"].append(dict(ref=ref,mpn=ref,manufacturer="Test",package=package,
                lcsc_id=code,value=str(cap)+"uF",modules=["power"],library=dict(evidence=i),
                pins=[dict(number="a",net="feed" if i==1 else "rail"),dict(number="b",net="return")]))
            self.spec["models"][ref]=dict(kind="capacitor",code=code,pins={"a":"vin" if i==1 else "supply","b":"gnd"})
            sources[ref]=dict(method="catalog",attributes=dict(F=cap*1e-6,V=volts,tolerance=.1,technology="ceramic"))
        self.report=dict(status="HOLD",errors=[],pending=[],unmapped=[],submission_issues=[],design_blockers=[],
                         controller=dict(pending=dict(inrush="over"),sources=sources))
        self.spec["design"]=fingerprint(self.d)

    def test_select_and_rebind_only_input(self):
        target,choices=options(self.d,self.spec,self.report)
        self.assertEqual(target,"inlet")
        self.assertEqual(list(choices),["C5"])
        revised=deepcopy(self.d)
        for k in ("lcsc_id","value","library","mpn"):
            revised["parts"][0][k]=revised["parts"][-1][k]
        result=rebind(self.d,revised,self.spec,target,choices)
        self.assertEqual(result["design"],fingerprint(revised))
        self.assertEqual(result["models"]["inlet"]["code"],"C5")
        self.assertEqual(self.spec["models"]["inlet"]["code"],"C1")
        for n,k,v in [(0,"library",dict(evidence=1)),(0,"pins",[]),(1,"mpn","new"),(2,"modules",["other"])]:
            changed=deepcopy(revised)
            changed["parts"][n][k]=v
            with self.assertRaises(ValueError):
                rebind(self.d,changed,self.spec,target,choices)

    def test_no_change_when_unsupported_or_no_alternative(self):
        for field in ("errors","pending","unmapped","submission_issues","design_blockers"):
            with self.assertRaises(ValueError):
                options(self.d,self.spec,dict(self.report,**{field:["gap"]}))
        self.spec["conditions"]["max_V"]=12
        with self.assertRaisesRegex(ValueError,"no verified"):
            options(self.d,self.spec,self.report)
