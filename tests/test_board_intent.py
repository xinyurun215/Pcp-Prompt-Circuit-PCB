import json
import tempfile
import unittest
from pathlib import Path

from pcp_execution.agent_runtime import run
from pcp_execution.board_intent import BoardIntent, read_intent, unquoted
from pcp_requirements.order import work_order


def sample():
    quotes = {
        "fabricator": "嘉立创",
        "layers": "两层",
        "size_mm": "长 4.2 cm、宽 2.9 cm",
        "thickness_mm": "成品厚度为 1200 µm",
        "outer_copper_oz": "外侧覆铜 1 oz",
        "supply_edge": "进电插座放到最右边的中间",
        "frame": "坐标原点选左下角，X 朝右增大，Y 朝上增大",
        "npth": "非金属化通孔",
        "centers_mm": "（3，4）和（3，25）mm",
        "diameter_mm": "孔径 2.4 mm",
    }
    order = work_order("new", "。".join(quotes.values()))
    facts = [dict(field=k,source="goal",quote=q) for k,q in quotes.items()]
    return order, dict(facts=facts,pending=[])


def response(name,args):
    call = dict(type="function", function=dict(name=name,arguments=json.dumps(args)))
    return dict(model="deepseek-flash", choices=[dict(finish_reason="tool_calls",
                message=dict(role="assistant",tool_calls=[call]))])


class BoardIntentTests(unittest.TestCase):
    def test_preserve_unquoted_text_even_when_review_has_no_findings(self):
        order = work_order("new","顶边正中放电源座，插拔要方便。",[("extra","预留外壳空间。")])
        facts = [dict(source="goal",quote=q) for q in ("顶边正中放电源座","顶边正中")]
        self.assertEqual(unquoted(order,facts),{"goal":["插拔要方便"],"extra":["预留外壳空间"]})

    def test_replay_uses_only_bound_evidence_and_recomputes_units(self):
        order, args = sample()
        task = BoardIntent(order)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))/"live"
        answers = iter([args,dict(checked=["goal"],findings=[])])
        def send(request):
            tool, = request["tools"]
            return response(tool["function"]["name"],next(answers))
        summary = run(task,send,folder,budget=2,mode="fixture")
        self.assertEqual(summary["status"],"candidate_submitted")
        result = read_intent(order,folder)
        self.assertFalse(result["release"])
        limits = result["order_limits"]
        self.assertEqual(limits["size_mm"]["value"],[42,29])
        self.assertEqual(limits["supply_edge"]["value"],"right")
        self.assertEqual(limits["supply_edge"]["alignment"],"center")
        self.assertFalse(limits["mounting_holes_mm"]["plated"])
        self.assertEqual(limits["thickness_mm"]["value"],1.2)
        self.assertEqual(limits["mounting_holes_mm"]["value"],[[3,4,2.4],[3,25,2.4]])
        with self.assertRaisesRegex(ValueError,"scope_mismatch"):
            read_intent(work_order("other",order["sources"]["goal"]["text"]),folder)
        for name in ("request","response"):
            path = folder/("02/"+name+".json")
            saved = path.read_bytes()
            path.write_text(json.dumps(json.loads(saved)|dict(model="changed")),encoding="utf8")
            with self.assertRaises(ValueError):
                read_intent(order,folder)
            path.write_bytes(saved)
        path = folder/"01/evidence.json"
        event = json.loads(path.read_bytes())
        event["result"]["order_limits"]["size_mm"]["value"][0] = 30
        path.write_text(json.dumps(event),encoding="utf8")
        with self.assertRaisesRegex(ValueError,"invalid_evidence"):
            read_intent(order,folder)

    def test_missing_unsupported_conflicting_or_unbound_constraints_stop(self):
        order, args = sample()
        facts = args["facts"]
        for i in range(len(facts)):
            with self.subTest(omit=facts[i]["field"]):
                _, status = BoardIntent(order).execute("extract_board_intent",
                    dict(args,facts=facts[:i]+facts[i+1:]),[])
                self.assertEqual(status,"HOLD")
        for change in [dict(quote="板框 42 × 28 mm"),dict(source="wrong"),dict(field="thickness_mm")]:
            revised = [f|change if f["field"]=="size_mm" else f for f in facts]
            _, status = BoardIntent(order).execute("extract_board_intent",dict(args,facts=revised),[])
            self.assertEqual(status,"HOLD")
        for text in ["补充板框 50 × 20 mm","外层铜厚 2 oz","板宽不能超过 25 mm","孔径 4.5 mm"]:
            other = work_order("new",order["sources"]["goal"]["text"],[("more",text)])
            _, status = BoardIntent(other).execute("extract_board_intent",args,[])
            self.assertEqual(status,"HOLD")
        with self.assertRaisesRegex(ValueError,"argument_mismatch"):
            BoardIntent(order).execute("extract_board_intent",dict(args,release=True),[])

    def test_untrusted_citations_do_not_override_geometry(self):
        order, args = sample()
        for old,new in [("X 朝右增大，Y 朝上","X 朝上增大，Y 朝右"), ("1 oz","2 oz"),
                        ("（3，4）","（2，25）"),("2.9 cm","2.9 mm"),("右边的中间","右上角")]:
            edited = work_order("new",order["sources"]["goal"]["text"].replace(old,new))
            submitted = json.loads(json.dumps(args,ensure_ascii=False).replace(old,new))
            with self.subTest(change=new):
                _,status = BoardIntent(edited).execute("extract_board_intent",submitted,[])
                self.assertEqual(status,"HOLD")
        order = work_order("new","嘉立创双层，外形 36 × 24 mm。")
        facts = [dict(source="goal",field=k,quote=v) for k,v in
                 [("fabricator","嘉立创"),("layers","双层"),("size_mm","6 × 24 mm")]]
        _,status = BoardIntent(order).execute("extract_board_intent",dict(facts=facts,pending=[]),[])
        self.assertEqual(status,"HOLD")

    def test_second_pass_cannot_change_facts_or_skip_sources(self):
        order, args = sample()
        task = BoardIntent(order)
        result, status = task.execute("extract_board_intent",args,[])
        self.assertIsNone(status)
        memory = [dict(args=args,result=result)]
        for checked,findings in [([],[]),(["goal"],["unsupported enclosure"]),(["goal","goal"],[])]:
            _, status = task.execute("review_board_intent",dict(checked=checked,findings=findings),memory)
            self.assertEqual(status,"HOLD")
