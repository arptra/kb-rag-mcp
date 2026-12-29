"""Fail closed for declared provenance. Does not authenticate tool receipts."""
ORIGINS = {"INCIDENT_EXPORT","COMPLAINT","REQUIREMENT","REPOSITORY","GRAPH","TEST",
           "LOCAL_SYNTHETIC","MEMORY","RUNTIME","UNKNOWN","DERIVED"}
KIND_ALLOWED = {
    "INCIDENT_EXPORT":{"incident","query","error"},
    "COMPLAINT":{"allegation","query","error"},
    "REQUIREMENT":{"rule","query","error"},
    "REPOSITORY":{"code","query","error"},
    "GRAPH":{"graph","query","error"},
    "TEST":{"orientation","error"},
    "LOCAL_SYNTHETIC":{"synthetic","error"},
    "MEMORY":{"hint","error"},
    "RUNTIME":{"inventory","review","error","query"},
    "UNKNOWN":{"inventory","error"},
    "DERIVED":{"incident","rule","code","graph","orientation","synthetic","hint","query","error","allegation"},
}
PROOF = {"INCIDENT_EXPORT","REQUIREMENT","REPOSITORY","GRAPH"}
OPS = {
    "TEST":{"discover","metadata"},
    "UNKNOWN":{"discover"},
    "INCIDENT_EXPORT":{"discover","read_case_artifact"},
    "COMPLAINT":{"discover","read_case_artifact"},
    "REQUIREMENT":{"discover","read_document"},
    "REPOSITORY":{"discover","read_code"},
    "GRAPH":{"discover","read_graph"},
    "LOCAL_SYNTHETIC":{"discover","offline_calculation"},
    "MEMORY":{"discover","read_method"},
    "RUNTIME":{"discover","read_receipt"},
}
def policy(state, source_id, operation):
    origin=state.get("source_registry",{}).get(source_id,"UNKNOWN")
    return {"allowed":operation in OPS.get(origin,set()),"origin":origin,
            "note":"Declared operation check only; actual tool adapter must enforce scope."}
def check(s):
    """Returns error, ancestry map. Every direct record must match classified source."""
    reg=s.get("source_registry")
    if not isinstance(reg,dict) or any(not isinstance(k,str) or not k or v not in ORIGINS-{"DERIVED"} for k,v in reg.items()):
        return "invalid source_registry", {}
    if not s.get("case_id"): return "missing case_id",{}
    records=s.get("evidence",[])
    if not isinstance(records,list): return "invalid evidence",{}
    idx={r["id"]:r for r in records}
    ancestry={}
    def walk(i, active):
        if i in ancestry: return ancestry[i]
        if i in active or i not in idx: raise ValueError("invalid/cyclic evidence lineage "+str(i))
        r=idx[i]; o=r.get("origin"); k=r.get("kind")
        if k not in KIND_ALLOWED.get(o,set()): raise ValueError("invalid origin-kind: "+i)
        parents=r.get("parents",[])
        if not isinstance(parents,list): raise ValueError("invalid parents: "+i)
        if not r.get("receipt"): raise ValueError("missing receipt: "+i)
        if o=="DERIVED":
            if not parents: raise ValueError("missing derivation inputs: "+i)
            a=set().union(*(walk(p,active|{i}) for p in parents))
        else:
            if parents: raise ValueError("direct evidence has parents: "+i)
            if reg.get(r.get("source_id"))!=o: raise ValueError("source origin mismatch: "+i)
            if o=="INCIDENT_EXPORT" and r.get("scope")!=s["case_id"]:
                raise ValueError("incident scope mismatch: "+i)
            if not policy(s,r["source_id"],r.get("operation"))["allowed"]:
                raise ValueError("operation forbidden for source: "+i)
            if o=="TEST" and k=="orientation" and r.get("operation")!="metadata":
                raise ValueError("test orientation requires metadata: "+i)
            if o=="TEST" and r.get("contains_rows") is not False:
                raise ValueError("test record cannot retain rows: "+i)
            a={o}
        if k=="incident" and ("INCIDENT_EXPORT" not in a or not a<=PROOF):
            raise ValueError("historical evidence contaminated: "+i)
        if k=="rule" and ("REQUIREMENT" not in a or not a<=PROOF):
            raise ValueError("rule evidence contaminated: "+i)
        if k=="code" and ("REPOSITORY" not in a or not a<=PROOF):
            raise ValueError("code evidence contaminated: "+i)
        ancestry[i]=a; return a
    try:
        for i in idx: walk(i,set())
        for name,row in s.get("claims",{}).items():
            for i in row.get("evidence",[]):
                if i not in ancestry or not ancestry[i]<=PROOF:
                    raise ValueError("inadmissible claim evidence: "+name+"/"+str(i))
        for h in s.get("hypotheses",[]):
            if h.get("status") in {"SUPPORTED","REFUTED"}:
                refs=h.get("evidence",[])
                if not refs or any(i not in ancestry or not ancestry[i]<=PROOF for i in refs):
                    raise ValueError("inadmissible historical hypothesis verdict: "+h["id"])
                if not any("INCIDENT_EXPORT" in ancestry[i] for i in refs):
                    raise ValueError("historical verdict lacks incident evidence: "+h["id"])
        for edge in s.get("causal_chain",[]):
            refs=edge.get("evidence",[])
            if not refs or any(i not in ancestry or not ancestry[i]<=PROOF for i in refs):
                raise ValueError("inadmissible causal chain evidence")
    except (ValueError,KeyError,TypeError) as ex: return str(ex),{}
    return None,ancestry
