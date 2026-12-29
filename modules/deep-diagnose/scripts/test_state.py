import copy
import json
from pathlib import Path
import tempfile
import unittest
from state import init, assess

class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"state.json"
        init(self.path,"Why is the allocated payment different?")
        self.s=json.loads(self.path.read_text())
    def tearDown(self): self.tmp.cleanup()
    def ready(self):
        s=self.s
        for name, kind in [("I","inventory"),("Q","query"),("R","rule"),("C","code"),("P","incident"),("V","review"),("X","synthetic"),("ERR","error")]:
            s["evidence"].append({"id":name,"kind":kind,"locator":"synthetic fixture "+name,"observation":"fixture "+kind})
        s["inventory"]={"complete":True,"server_ids":["mcp-kb","mcp-graph"],"evidence":["I"]}
        s["sources"]=[{"id":i,"status":"CHECKED","evidence":["Q"],"note":"fixture query","material":True} for i in s["inventory"]["server_ids"]]
        for r in s["coverage"]: r.update(status="CHECKED",evidence=["Q"])
        s["hypotheses"]=[{"id":"H1","mechanism":"wrong branch","status":"SUPPORTED","evidence":["P","C"],"material":True},
                         {"id":"H2","mechanism":"duplicate event","status":"REFUTED","evidence":["P"],"material":True}]
        s["claims"]={k:{"text":"fixture","evidence":v} for k,v in {"expected":["R"],"actual":["P"],"divergence":["P"],"mechanism":["C","P"]}.items()}
        s["review"]={"status":"PASSED","independent":True,"evidence":["V"]}
        return s
    def test_new_case(self):
        self.assertEqual(assess(self.s)["section"],"INVENTORY")
        self.assertEqual(init(self.path,"different question")["action"],"RESUME")
        self.assertEqual(json.loads(self.path.read_text())["question"],self.s["question"])
    def test_proven_structure(self):
        self.assertEqual(assess(self.ready())["action"],"ALLOW_PROVEN")
    def test_missing_mcp(self):
        s=self.ready(); s["sources"].pop()
        self.assertEqual(assess(s)["action"],"REPAIR")
    def test_unsearched_mcp(self):
        s=self.ready(); s["sources"][1]["status"]="PENDING"
        self.assertEqual(assess(s)["item"],"mcp-graph")
    def test_truncated_graph(self):
        s=self.ready(); s["coverage"][2]["status"]="PARTIAL"
        self.assertEqual(assess(s)["item"],"service_graph")
    def test_error_is_not_check(self):
        s=self.ready(); s["sources"][0]["evidence"]=["ERR"]
        self.assertEqual(assess(s)["action"],"REPAIR")
    def test_pending_indirect_dependency(self):
        s=self.ready(); s["tasks"].append({"id":"T1","target":"upstream producer","question":"where does value change?","priority":1,"status":"PENDING","material":True,"evidence":[]})
        self.assertEqual(assess(s)["item"],"T1")
    def test_historical_evidence_missing(self):
        s=self.ready(); s["claims"]["actual"]["evidence"]=["X"]
        self.assertEqual(assess(s)["item"],"actual")
    def test_unknown_evidence(self):
        s=self.ready(); s["claims"]["mechanism"]["evidence"]=["FAKE"]
        self.assertEqual(assess(s)["action"],"REPAIR")
    def test_competing_hypothesis(self):
        s=self.ready(); s["hypotheses"][1]["status"]="SUPPORTED"
        self.assertEqual(assess(s)["action"],"CONTINUE")
    def test_blocked_material_source(self):
        s=self.ready(); s["sources"][1].update(status="BLOCKED",note="permission denied",evidence=["ERR"])
        self.assertEqual(assess(s)["action"],"BLOCKED")
    def test_missing_review(self):
        s=self.ready(); s["review"].update(status="UNAVAILABLE",independent=False,evidence=[])
        self.assertEqual(assess(s)["action"],"AMBIGUOUS")
    def test_budget_before_inventory(self):
        self.s["budget"].update(max_seconds=0)
        self.assertEqual(assess(self.s)["action"],"BUDGET_EXHAUSTED")
    def test_actual_budget(self):
        s=self.ready(); s["budget"].update(max_tool_calls=100,tool_calls=101)
        self.assertEqual(assess(s)["action"],"BUDGET_EXHAUSTED")

if __name__=="__main__": unittest.main()
