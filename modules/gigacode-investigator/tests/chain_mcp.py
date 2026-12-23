"""Small offline MCP where each step requires the ID returned by its predecessor."""

import json
import sys
from pathlib import Path

tools = {
    "find_contract": ("contractNumber", "D-109", [{"contractId": "C-411"}]),
    "list_payments": ("contractId", "C-411", [{"paymentId": "P-123"}]),
    "get_attempts": (
        "paymentId",
        "P-123",
        [
            {
                "operationId": "O-221",
                "attemptId": "A1",
                "eventId": "E-55",
                "idempotencyKey": "K-1",
                "postingId": "POST-91",
            },
            {
                "operationId": "O-221",
                "attemptId": "A2",
                "eventId": "E-55",
                "idempotencyKey": "K-2",
                "postingId": "POST-92",
            },
        ],
    ),
    "delete_contract": ("contractNumber", "D-109", [{"operationId": "WRONG"}]),
}


mode = sys.argv[2]
if mode in {"reversal", "posted"}:
    tools["get_posting"] = ("postingId", None, [{"status": "posted", "reversalOf": ""}])
if mode == "ambiguous":
    tools["list_payments"][2].append({"paymentId": "P-124"})


def schema(fields):
    return {
        "type": "object",
        "properties": {k: {"type": "string"} for k in fields},
        "required": list(fields),
    }


def dispatch(msg):
    if msg["method"] == "initialize":
        return {
            "protocolVersion": msg["params"]["protocolVersion"],
            "serverInfo": {"name": "audit", "version": "1"},
            "capabilities": {"tools": {}},
        }
    if msg["method"] == "tools/list":
        return {
            "tools": [
                {
                    "name": name,
                    "description": name,
                    "annotations": {"readOnlyHint": name != "delete_contract"},
                    "inputSchema": schema([key]),
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "rows": {"type": "array", "items": schema([key, *values[0]])}
                        },
                    },
                }
                for name, (key, _, values) in tools.items()
            ]
        }
    assert msg["method"] == "tools/call"
    name, args = msg["params"]["name"], msg["params"]["arguments"]
    with Path(sys.argv[1]).open("a") as out:
        print(json.dumps([name, args]), file=out)
    key, expected, rows = tools[name]
    if name == "get_posting":
        expected = args[key]
        assert expected in {"POST-91", "POST-92"}
        if mode == "reversal" and expected == "POST-92":
            rows = [{"status": "reversed", "reversalOf": "POST-91"}]
    if name == "get_attempts" and mode == "ambiguous" and args[key] == "P-124":
        expected = args[key]
        rows = []
    assert name != "delete_contract" and args == {key: expected}
    data = {"rows": [{key: expected, **row} for row in rows]}
    return {"structuredContent": data, "content": [{"type": "text", "text": json.dumps(data)}]}


for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": dispatch(msg)}), flush=True)
