"""Retrieve small, explicitly reviewed and revision-matched method cards."""
import argparse
import json
import re
from pathlib import Path

def retrieve(cards, query, scope, revision, limit=3):
    terms=set(re.findall(r"\w+", query.casefold()))
    ranked=[]
    for c in cards:
        if (c.get("status")!="VERIFIED" or c.get("scope")!=scope or
            c.get("revision")!=revision or not c.get("review_receipt") or
            not c.get("source_ref") or c.get("contains_case_data") is not False):
            continue
        fields=("cue","action","check","limitations")
        if not all(isinstance(c.get(k),str) and c[k].strip() for k in fields): continue
        # No case data in card; status and review are declarations, not verified here.
        blob=" ".join(c[k] for k in fields)
        if len(blob)>2000: continue
        score=len(terms & set(re.findall(r"\w+",blob.casefold())))
        if score: ranked.append((score,c.get("id",""),{**{k:c[k] for k in fields},"source_ref":c["source_ref"],"id":c.get("id","")}))
    return [r[2] for r in sorted(ranked,key=lambda r:(-r[0],r[1]))[:min(3,max(0,limit))]]
if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["retrieve"]);p.add_argument("cards",type=Path)
    p.add_argument("--query",required=True);p.add_argument("--scope",required=True);p.add_argument("--revision",required=True)
    a=p.parse_args()
    print(json.dumps(retrieve(json.loads(a.cards.read_text()),a.query,a.scope,a.revision),ensure_ascii=False))
