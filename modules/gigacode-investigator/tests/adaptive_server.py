"""Small independent stdio MCP. Only a scoped region and product can return the policy."""

import json
import sys
from pathlib import Path


def tool(name, fields, read=True):
    return {
        "name": name,
        "annotations": {"readOnlyHint": read},
        "inputSchema": {
            "type": "object",
            "properties": {k: {"type": v} for k, v in fields.items()},
            "required": list(fields),
        },
    }


def respond(request):
    if request["method"] == "initialize":
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "serverInfo": {"name": "procedures", "version": "1"},
            "capabilities": {"tools": {}},
        }
    if request["method"] == "tools/list":
        return {
            "tools": [
                tool("find_policy", {"regionCode": "string", "productKey": "integer"}),
                tool("get_document", {"documentId": "string"}),
                tool("delete_policy", {"productKey": "integer"}, False),
            ]
        }
    assert request["method"] == "tools/call"
    p = request["params"]
    name, args = p["name"], p["arguments"]
    with Path(sys.argv[1]).open("a") as f:
        print(json.dumps([name, args]), file=f)
    if name == "find_policy" and args == {"regionCode": "UR-2", "productKey": 37}:
        data = {"items": [{"documentId": "RULE-89"}]}
    elif name == "get_document" and args == {"documentId": "RULE-89"}:
        data = {"documentId": "RULE-89", "rule": "A loan of exactly 1000 must be approved."}
    else:
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Use productKey=37 and the assigned regionCode"}],
        }
    return {"content": [{"type": "text", "text": json.dumps(data)}]}


for line in sys.stdin:
    message = json.loads(line)
    if "id" in message:
        print(
            json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": respond(message)}),
            flush=True,
        )
