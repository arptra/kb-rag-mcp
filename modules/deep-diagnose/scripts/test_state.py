import copy
import json
from pathlib import Path
import tempfile
import unittest
from state import init, assess, snapshot, restore, migrate
from provenance import policy
from memory import retrieve

class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"state.json"
        init(self.path,"Why is the allocated payment different?")
        self.s=json.loads(self.path.read_text())
    def tearDown(self): self.tmp.cleanup()
    def ready(self):
        s=self.s
        records=[("I","inventory","RUNTIME","discover"),("Q","query","RUNTIME","read_receipt"),
                 ("R","rule","REQUIREMENT","read_document"),("C","code","REPOSITORY","read_code"),
                 ("P","incident","INCIDENT_EXPORT","read_case_artifact"),("V","review","RUNTIME","read_receipt"),
                 ("X","synthetic","LOCAL_SYNTHETIC","offline_calculation"),("ERR","error","RUNTIME","read_receipt"),
                 ("T","orientation","TEST","metadata")]
        for name,kind,origin,op in records:
            s["source_registry"][name]=origin
            s["evidence"].append({"id":name,"kind":kind,"origin":origin,"source_id":name,
                "operation":op,"receipt":"fixture receipt "+name,"scope":s["case_id"],
                "contains_rows":False,"locator":"synthetic fixture "+name,"observation":"fixture "+kind})
        s["source_registry"].update({"mcp-kb":"REQUIREMENT","mcp-graph":"GRAPH"})
        s["inventory"]={"complete":True,"server_ids":["mcp-kb","mcp-graph"],"evidence":["I"]}
        s["sources"]=[{"id":i,"status":"CHECKED","evidence":["Q"],"note":"fixture query","material":True} for i in s["inventory"]["server_ids"]]
        for r in s["coverage"]: r.update(status="CHECKED",evidence=["Q"])
        s["hypotheses"]=[{"id":"H1","mechanism":"wrong branch","status":"SUPPORTED","evidence":["P","C"],"material":True},
                         {"id":"H2","mechanism":"duplicate event","status":"REFUTED","evidence":["P"],"material":True}]
        s["claims"]={k:{"text":"fixture","evidence":v} for k,v in {"expected":["R"],"actual":["P"],"divergence":["P"],"mechanism":["C","P"]}.items()}
        s["causal_chain"]=[{"from":"input","to":"wrong output","guard":"observed guard","mechanism":"wrong branch","evidence":["C","P"]}]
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
        self.assertEqual(assess(s)["section"],"PROVENANCE")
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

    def test_test_db_never_historical(self):
        s=self.ready(); s["claims"]["actual"]["evidence"]=["P","T"]
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_fake_incident_from_test(self):
        s=self.ready(); next(r for r in s["evidence"] if r["id"]=="T")["kind"]="incident"
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_origin_mismatch(self):
        s=self.ready(); next(r for r in s["evidence"] if r["id"]=="P")["source_id"]="T"
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_transitive_test_contamination(self):
        s=self.ready()
        s["evidence"] += [
            {"id":"D1","kind":"query","origin":"DERIVED","parents":["T"],"receipt":"fixture","locator":"calc","observation":"derived"},
            {"id":"D2","kind":"incident","origin":"DERIVED","parents":["D1","P"],"receipt":"fixture","locator":"calc","observation":"derived"},
        ]
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_derived_from_historical(self):
        s=self.ready()
        s["evidence"].append({"id":"D","kind":"incident","origin":"DERIVED","parents":["P","R"],"receipt":"fixture","locator":"calc","observation":"derived"})
        s["claims"]["divergence"]["evidence"]=["D"]
        self.assertEqual(assess(s)["action"],"ALLOW_PROVEN")
    def test_test_rows_rejected(self):
        s=self.ready(); next(r for r in s["evidence"] if r["id"]=="T")["contains_rows"]=True
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_same_id_other_case(self):
        s=self.ready(); next(r for r in s["evidence"] if r["id"]=="P")["scope"]="other"
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_test_policy(self):
        s=self.ready()
        self.assertTrue(policy(s,"T","metadata")["allowed"])
        for op in ("read_case_artifact","write","export","query","execute"):
            self.assertFalse(policy(s,"T",op)["allowed"])
        self.assertFalse(policy(s,"unclassified","read_case_artifact")["allowed"])
    def test_refute_using_test_fails(self):
        s=self.ready(); s["hypotheses"][1]["evidence"]=["P","T"]
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_chain_missing_historical(self):
        s=self.ready(); s["causal_chain"][0]["evidence"]=["C"]
        self.assertEqual(assess(s)["action"],"CONTINUE")
    def test_memory_hint_cannot_prove(self):
        s=self.ready();s["source_registry"]["mem"]="MEMORY"
        s["evidence"].append({"id":"M","kind":"hint","origin":"MEMORY","source_id":"mem","operation":"read_method","receipt":"fixture","locator":"mem","observation":"hint"})
        s["claims"]["mechanism"]["evidence"]=["P","C","M"]
        self.assertEqual(assess(s)["section"],"PROVENANCE")
    def test_checkpoint_restore_and_tamper(self):
        s=self.ready(); self.path.write_text(json.dumps(s))
        cp=Path(snapshot(self.path)["file"]); target=self.path.parent/"restore.json"
        restore(cp,target)
        self.assertEqual(target.read_bytes(),self.path.read_bytes())
        raw=json.loads(cp.read_text());raw["payload"]+=" ";cp.write_text(json.dumps(raw))
        with self.assertRaises(ValueError): restore(cp,self.path.parent/"invalid.json")
    def test_legacy_migration_not_trusting_evidence(self):
        old=self.s;old["schema"]=1;old["evidence"]=[{"kind":"incident"}]
        self.path.write_text(json.dumps(old))
        new=self.path.parent/"v2.json"; migrate(self.path,new)
        self.assertEqual(json.loads(new.read_text())["evidence"],[])
        self.assertEqual(json.loads(self.path.read_text())["schema"],1)
    def test_memory_verified_scope_revision_only(self):
        card={"id":"m","status":"VERIFIED","scope":"loans","revision":"v1","contains_case_data":False,"review_receipt":"r","source_ref":"native:rule","cue":"allocation","action":"trace","check":"guard","limitations":"only known rule"}
        cards=[card,dict(card,id="stale",revision="old"),dict(card,id="raw",contains_case_data=True),dict(card,id="draft",status="PROPOSED")]
        self.assertEqual([c["id"] for c in retrieve(cards,"allocation","loans","v1")],["m"])

if __name__=="__main__": unittest.main()
