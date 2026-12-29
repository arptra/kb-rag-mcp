#!/usr/bin/env python3
"""Local structural state gate for Deep Diagnose. No network, no model calls."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import hashlib
import tempfile
import uuid
from provenance import check, policy

GROUPS = ("business_rules", "source_code", "service_graph", "database",
          "logs_events", "incident_evidence", "test_harness")
STATES = {"PENDING", "PARTIAL", "CHECKED", "NOT_RELEVANT", "BLOCKED"}
KINDS = {"incident", "rule", "code", "synthetic", "query", "error", "inventory", "review", "orientation", "graph", "hint", "allegation"}

def init(path, question):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return {"action":"RESUME", "state":str(path)}
    state = {"schema":2,"case_id":uuid.uuid4().hex,"question":question,"started_at":time.time(),
             "source_registry":{"runtime":"RUNTIME"},"causal_chain":[], "frontier":[],
             "inventory":{"complete":False,"server_ids":[],"evidence":[]},
             "coverage":[{"id":g,"status":"PENDING","evidence":[],"note":"","material":True} for g in GROUPS],
             "sources":[],"evidence":[],"tasks":[],"hypotheses":[],
             "claims":{k:{"text":"","evidence":[]} for k in ("expected","actual","divergence","mechanism")},
             "review":{"status":"PENDING","independent":False,"evidence":[],"note":""},
             "budget":{"max_seconds":None,"max_tool_calls":None,"tool_calls":None}}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(state,f,ensure_ascii=False,indent=2)
    return {"action":"INIT","state":str(path)}

def assess(s):
    def out(action, section, item=None, reason=None):
        d={"action":action,"section":section}
        if item is not None: d["item"]=item
        if reason: d["reason"]=reason
        return d
    def unique(rows):
        return isinstance(rows,list) and all(isinstance(r,dict) and isinstance(r.get("id"),str) and r["id"] for r in rows) and len({r["id"] for r in rows})==len(rows)
    if s.get("schema")!=2 or not str(s.get("question","")).strip():
        return out("REPAIR","state",reason="schema or question missing")
    for name in ("coverage","sources","evidence","tasks","hypotheses"):
        if not unique(s.get(name)):
            return out("REPAIR","state",name,"missing/duplicate ID or invalid rows")
    e={r["id"]:r for r in s["evidence"]}
    for r in e.values():
        if r.get("kind") not in KINDS or not r.get("locator") or not r.get("observation"):
            return out("REPAIR","state",r["id"],"incomplete evidence record")
    def refs(row):
        ids=row.get("evidence")
        return isinstance(ids,list) and all(isinstance(i,str) and i in e for i in ids)
    def kinds(row):
        return {e[i]["kind"] for i in row.get("evidence",[]) if i in e}
    for name in ("coverage","sources","tasks","hypotheses"):
        for r in s[name]:
            if not refs(r) or not isinstance(r.get("material"),bool):
                return out("REPAIR","state",r["id"],"invalid evidence refs or material")
    err, ancestry=check(s)
    if err: return out("REPAIR","PROVENANCE",reason=err)
    c={r["id"]:r for r in s["coverage"]}
    if not set(GROUPS)<=c.keys():
        return out("REPAIR","state",reason="required coverage groups missing")
    # Recorded limits only; does not intercept CLI, count unseen calls or prove claims.
    b=s.get("budget",{})
    if not isinstance(b,dict): return out("REPAIR","state","budget")
    if any(b.get(k) is not None and (not isinstance(b[k],(int,float)) or isinstance(b[k],bool) or b[k]<0) for k in ("max_seconds","max_tool_calls","tool_calls")):
        return out("REPAIR","state","budget","invalid number")
    if not isinstance(s.get("started_at"),(int,float)):
        return out("REPAIR","state","started_at")
    if b.get("max_seconds") is not None and time.time()-s["started_at"]>=b["max_seconds"]:
        return out("BUDGET_EXHAUSTED","REPORT",reason="recorded wall-clock limit")
    if b.get("max_tool_calls") is not None and b.get("tool_calls") is not None and b["tool_calls"]>=b["max_tool_calls"]:
        return out("BUDGET_EXHAUSTED","REPORT",reason="recorded tool-call limit")
    inv=s.get("inventory",{})
    if not isinstance(inv,dict) or not refs(inv):
        return out("REPAIR","state","inventory","invalid evidence refs")
    servers=inv.get("server_ids")
    if not isinstance(servers,list) or not all(isinstance(x,str) and x for x in servers) or len(set(servers)) != len(servers):
        return out("REPAIR","state","inventory","invalid server IDs")
    if inv.get("complete") is not True or "inventory" not in kinds(inv):
        return out("CONTINUE","INVENTORY",reason="discover actual MCP/schema inventory; record observation")
    if set(servers)!={r["id"] for r in s["sources"]}:
        return out("REPAIR","INVENTORY",reason="inventory and source rows differ")
    if any(i not in s["source_registry"] for i in servers):
        return out("CONTINUE","INVENTORY",reason="classify all discovered source IDs")
    blocked=[]
    for r in s["sources"]+s["coverage"]:
        status=r.get("status")
        if status not in STATES:
            return out("REPAIR","state",r["id"],"invalid source status")
        if status in {"CHECKED","PARTIAL","BLOCKED"} and not r["evidence"]:
            return out("REPAIR","SOURCE",r["id"],"status requires observation")
        if status=="CHECKED" and not (kinds(r)-{"error"}):
            return out("REPAIR","SOURCE",r["id"],"only errors; not checked")
        if status in {"NOT_RELEVANT","BLOCKED"} and not str(r.get("note","")).strip():
            return out("REPAIR","SOURCE",r["id"],"missing scope/obstacle explanation")
        # Pending inventory rows cannot be skipped by setting material false.
        if status in {"PENDING","PARTIAL"}:
            return out("CONTINUE","SOURCE",r["id"],"inspect or resolve coverage")
        if status=="BLOCKED" and r["material"]:
            blocked.append(r["id"])
    queue=[]
    for r in s["tasks"]:
        if r.get("status") not in {"PENDING","DONE","BLOCKED"} or not r.get("question") or not r.get("target") or not isinstance(r.get("priority"),(int,float)):
            return out("REPAIR","state",r["id"],"invalid task")
        if r["status"] in {"DONE","BLOCKED"} and not r["evidence"]:
            return out("REPAIR","state",r["id"],"task has no receipt")
        if r["status"]=="DONE" and not kinds(r)-{"error"}:
            return out("REPAIR","state",r["id"],"error is not completed check")
        if r["status"]=="PENDING" and r["material"]: queue.append(r)
        if r["status"]=="BLOCKED" and r["material"]: blocked.append(r["id"])
    if queue:
        r=min(queue,key=lambda x:(x["priority"],x["id"]))
        return out("CONTINUE","CODE/GRAPH/DATA/HYPOTHESIS",r["id"],r["question"])
    open_h=[]
    supported=[]
    refuted=[]
    for h in s["hypotheses"]:
        st=h.get("status")
        if st not in {"OPEN","SUPPORTED","REFUTED","BLOCKED"} or not h.get("mechanism"):
            return out("REPAIR","state",h["id"],"invalid hypothesis")
        if st!="OPEN" and (not h["evidence"] or (st!="BLOCKED" and not kinds(h)-{"error"})):
            return out("REPAIR","HYPOTHESIS",h["id"],"verdict without evidence")
        if h["material"]:
            if st=="OPEN": open_h.append(h["id"])
            if st=="SUPPORTED": supported.append(h["id"])
            if st=="REFUTED": refuted.append(h["id"])
            if st=="BLOCKED": blocked.append(h["id"])
    if open_h:
        return out("CONTINUE","HYPOTHESIS",open_h[0],"add a discriminating task or document observed blocker")
    if blocked:
        return out("BLOCKED","REPORT",blocked,"material evidence unavailable; preserve alternatives")
    if not supported:
        return out("CONTINUE","HYPOTHESIS",reason="derive distinct mechanisms and checks from observed facts")
    if len(supported)>1:
        return out("CONTINUE","HYPOTHESIS",supported,"discriminate competing supported mechanisms, or document blocker")
    if not refuted:
        return out("CONTINUE","HYPOTHESIS",reason="test strongest genuine competing mechanism")
    need={"expected":{"rule"},"actual":{"incident"},"divergence":{"incident"},"mechanism":{"code","incident"}}
    claims=s.get("claims",{})
    for key,required in need.items():
        row=claims.get(key,{})
        if not isinstance(row,dict) or not refs(row):
            return out("REPAIR","state",key,"invalid claim evidence")
        if not row.get("text") or not required<=kinds(row):
            return out("CONTINUE","DATA / CODE / RULE",key,"claim lacks required evidence kind")
    chain=s.get("causal_chain")
    if not isinstance(chain,list) or not chain:
        return out("CONTINUE","CODE/GRAPH/DATA/HYPOTHESIS",reason="record forward causal transitions")
    for step in chain:
        if not step.get("from") or not step.get("to") or not step.get("mechanism") or not step.get("guard"):
            return out("REPAIR","CAUSAL_CHAIN",reason="incomplete transition")
        if not {"incident","code"}<=kinds(step):
            return out("CONTINUE","CAUSAL_CHAIN",reason="each material transition needs incident and pinned code evidence")
    for a,b in zip(chain,chain[1:]):
        if a["to"]!=b["from"]:
            return out("REPAIR","CAUSAL_CHAIN",reason="disconnected forward path")
    if s.get("frontier"):
        return out("CONTINUE","GRAPH",reason="material graph frontier remains")
    review=s.get("review",{})
    if not isinstance(review,dict) or not refs(review):
        return out("REPAIR","state","review","invalid review evidence")
    if review.get("status")=="UNAVAILABLE":
        return out("AMBIGUOUS","REPORT",reason="independent review unavailable; structural checks only")
    if review.get("status")!="PASSED" or review.get("independent") is not True or "review" not in kinds(review):
        return out("CONTINUE","REVIEW",reason="independent challenge and receipt required")
    return out("ALLOW_PROVEN","REPORT",supported[0],"structural check passed; validate actual claims, not a truth oracle")

def atomic_new(path, payload):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".dd-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        os.link(tmp,path)  # exclusive, never overwrite
    finally: os.unlink(tmp)

def snapshot(path):
    payload=path.read_bytes()
    state=json.loads(payload)
    result=assess(state)
    if result["action"]=="REPAIR": return result
    digest=hashlib.sha256(payload).hexdigest()
    target=path.parent/"checkpoints"/(str(time.time_ns())+"-"+digest[:12]+".json")
    atomic_new(target,json.dumps({"sha256":digest,"payload":payload.decode("utf-8")},ensure_ascii=False).encode())
    return {"action":"CHECKPOINT","file":str(target),"sha256":digest}

def restore(path,dest):
    data=json.loads(path.read_text())
    payload=data["payload"].encode()
    if hashlib.sha256(payload).hexdigest()!=data["sha256"]:
        raise ValueError("checkpoint digest mismatch")
    state=json.loads(payload)
    if state.get("schema")!=2 or assess(state)["action"]=="REPAIR":
        raise ValueError("invalid checkpoint state")
    atomic_new(dest,payload)
    return {"action":"RESTORED","state":str(dest)}

def migrate(path,dest):
    old=json.loads(path.read_text())
    if old.get("schema")!=1: raise ValueError("only schema 1 migration")
    if dest.exists(): raise ValueError("destination already exists")
    init(dest,old["question"])
    # Preserve original untouched; reuse its task frontier after revalidation,
    # never copy evidence, verdicts or potentially contaminated test records.
    return {"action":"MIGRATED_REVALIDATE","state":str(dest),
            "legacy_state":str(path),"note":"Read old worklist as hints; re-enter safe tasks, revalidate source receipts and provenance. Never import verdicts or raw records."}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["init","next","gate","checkpoint","restore","migrate","authorize"])
    p.add_argument("state",type=Path)
    p.add_argument("--question",default="")
    p.add_argument("--output",type=Path)
    p.add_argument("--source")
    p.add_argument("--operation")
    a=p.parse_args()
    try:
        if a.command=="init":
            if not a.state.exists() and not a.question.strip(): p.error("--question required for new case")
            result=init(a.state,a.question)
        elif a.command=="checkpoint": result=snapshot(a.state)
        elif a.command in {"restore","migrate"}:
            if not a.output: p.error("--output required")
            result=(restore if a.command=="restore" else migrate)(a.state,a.output)
        elif a.command=="authorize":
            if not a.source or not a.operation: p.error("--source and --operation required")
            result=policy(json.loads(a.state.read_text()),a.source,a.operation)
            print(json.dumps(result,ensure_ascii=False))
            return 0 if result["allowed"] else 3
        else:
            result=assess(json.loads(a.state.read_text(encoding="utf-8")))
        print(json.dumps(result,ensure_ascii=False))
        return 2 if result["action"]=="REPAIR" else 0
    except (OSError,ValueError,TypeError,AttributeError,KeyError) as ex:
        print(json.dumps({"action":"REPAIR","section":"state","reason":str(ex)},ensure_ascii=False))
        return 2
if __name__=="__main__": sys.exit(main())
