"""Offline harness fixture with ordinary MCP stdio servers and Bitbucket clone descriptors."""

import json
import sys
from pathlib import Path

role, folder = sys.argv[1:]
data = json.loads((Path(folder) / "stand.json").read_text())
TOOLS = {
    "lineage": {"code_graph_search": "query", "code_graph_service": "service"},
    "docs": {"search_rules": "query"},
    "corp-kb": {"kb_search": "query"},
    "scm-tools": {"bitbucket_find_repositories": "keyword", "delete_repository": "slug"},
    "ops": {"lookup_audit": "order"},
    "mcp-db": {"execute_sql": "sql", "list_tables": "schema"},
}


if data.get("passive"):
    TOOLS["lineage"]["code_graph_evidence"] = "evidence_ids"


def dispatch(name, args):
    if name == "kb_search":
        return {
            "query": args["query"],
            "results": [
                {
                    "document_id": "D-27",
                    "title": "Условия подписки",
                    "excerpt": "Подписка действует с момента начала. Для проверки используется время обработки события. Время создания может отличаться.",
                }
            ],
        }
    if name == "code_graph_evidence":
        assert args == {"evidence_ids": ["edge42"]}
        return {
            "items": [
                {
                    "repository": data["slug"],
                    "file": "subscription.py",
                    "line": 2,
                    "commit": data["sha"],
                }
            ]
        }
    if name == "code_graph_search":
        return {
            "results": [
                {
                    "type": "BusinessOperation",
                    "service_id": "renewal-engine",
                    "label": "ApplySubscription",
                    "evidence_ids": ["edge42"] if data.get("passive") else [],
                }
            ]
        }
    if name == "code_graph_service" and args == {"service": "renewal-engine"}:
        return {
            "service": {
                "type": "Service",
                "label": "renewal-engine",
                "metadata": {"repository": data["slug"]},
            }
        }
    if name == "list_tables":
        return {"tables": ["subscription_events"]}
    if (
        name == "execute_sql"
        and args["sql"]
        == "SELECT status FROM subscription_events WHERE order_id = 'ORD-1943' LIMIT 2"
    ):
        return {"status": "skipped"}
    if name == "search_rules":
        return {"rule": "Подписка проверяется на время обработки."}
    if name == "bitbucket_find_repositories" and args == {"keyword": data["slug"]}:
        return {
            "values": [
                {
                    "slug": s,
                    "links": {
                        "clone": [
                            {
                                "name": "http",
                                "href": "https://bitbucket.example.invalid/scm/pay/" + s + ".git",
                            },
                            {
                                "name": "ssh",
                                "href": "ssh://git@bitbucket.example.invalid:8123/pay/"
                                + s
                                + ".git",
                            },
                        ]
                    },
                }
                for s in ("unrelated", data["slug"])
            ]
        }
    if name == "lookup_audit" and args == {"order": data["order"]}:
        return {
            "record": f"{data['order']} op=E42 attempt=A7 filter=passed created=09:59 processed=10:01 sha={data['sha']}"
        }
    raise ValueError("unexpected tool or arguments")


for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": msg["params"]["protocolVersion"],
            "serverInfo": {"name": role, "version": "1"},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        names = list(TOOLS[role])
        idx = int(msg.get("params", {}).get("cursor", "0"))
        selected = names[idx : idx + 1]
        result = {
            "tools": [
                {
                    "name": n,
                    "description": n,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            TOOLS[role][n]: {
                                "type": "array" if n == "code_graph_evidence" else "string"
                            }
                        },
                        "required": [TOOLS[role][n]],
                    },
                }
                for n in selected
            ]
        }
        if idx + 1 < len(names):
            result["nextCursor"] = str(idx + 1)
    else:
        p = msg["params"]
        with (Path(folder) / "invocations.jsonl").open("a") as out:
            out.write(json.dumps([role, p["name"], p["arguments"]]) + "\n")
        try:
            value = dispatch(p["name"], p["arguments"])
            result = {
                "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                "structuredContent": value,
            }
        except ValueError as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
