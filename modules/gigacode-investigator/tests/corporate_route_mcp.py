"""Minimal stdio contract. All data and object IDs are synthetic."""

import json
import sys
from pathlib import Path

calls = Path(sys.argv[1])
catalog = {
    "kb_search": (["query"], []),
    "kb_get_document": ([], ["document_id", "page_id", "max_tokens", "index_id"]),
    "kb_get_chunk": (["chunk_id"], ["max_tokens", "index_id"]),
    "kb_system_graph": (["feature"], ["start_service"]),
    "get_loan": (["loanId"], []),
    "search_logs": (["query"], []),
}
if len(sys.argv) > 2:
    catalog = {
        "search_code": (["query"], []),
        "get_file": (["projectKey", "repositorySlug", "path", "sha"], []),
    }


def schema(tool, required, optional):
    props = {key: dict(type="string") for key in required}
    for key in optional:
        kind = "integer" if key == "max_tokens" else "string"
        props[key] = dict(anyOf=[dict(type=kind), dict(type="null")], default=None)
    return dict(
        name=tool,
        description=tool,
        annotations={"readOnlyHint": True},
        inputSchema=dict(type="object", properties=props, required=required),
    )


def call(tool, args):
    with calls.open("a") as f:
        print(json.dumps([tool, args], ensure_ascii=False), file=f)
    if tool == "kb_search":
        return dict(
            index_id="lending",
            unused_metadata="x" * 38000,  # Links occur after the MCP receipt text limit.
            results=[
                dict(
                    document_id="p1", title="Распределение суммы", chunk_id="c1", excerpt="правило"
                ),
                dict(
                    document_id="p2", title="Гашение просрочки", chunk_id="c2", excerpt="валидация"
                ),
                dict(
                    document_id="p2", title="Гашение просрочки", chunk_id="c2", excerpt="валидация"
                ),
                dict(document_id="p3", title="Открытие счёта", chunk_id="c3", excerpt="счёт"),
            ],
        )
    if tool in ("kb_get_document", "kb_get_chunk"):
        if args.get("max_tokens", 0) > 800:
            return "max_tokens must be between 1 and 800"
        if args.get("index_id") != "lending":
            return "wrong index"
        if args.get("document_id") == "p1":
            return dict(
                document_id="p1",
                content="Первичный расчёт. " + "а" * 1920 + " ASSIGN_BALANCE_TEST",
                truncated=False,
            )
        if args.get("document_id") == "p2":
            return dict(document_id="p2", content="После валидации погашения …", truncated=True)
        if args.get("chunk_id") == "c2":
            return dict(
                document_id="p2",
                chunk_id="c2",
                text="Сумму возвращает PKG_SAMPLE.Calc_Balance",
                truncated=False,
            )
        return "unrelated read"
    if tool == "kb_system_graph":
        if args.get("start_service"):
            return "Unknown service: " + args["start_service"]
        return dict(status="needs_service", candidate_services=[dict(id="loans")])
    if tool == "search_code":
        name = args["query"].rsplit(".", 1)[-1].casefold()
        path = {"assign_balance_test": "src/routine.plp", "calc_balance": "src/logic.pkb"}.get(name)
        return {
            "values": [
                {
                    "repository": {"project": {"key": "CORE"}, "slug": "loans"},
                    "path": path,
                    "commit": "e" * 40,
                }
            ]
            if path
            else []
        }
    if tool == "get_file":
        return dict(
            path=args["path"],
            sha="e" * 40,
            content="procedure ASSIGN_BALANCE_TEST is begin PKG_SAMPLE.Calc_Balance(); end;"
            if args["path"].endswith(".plp")
            else "package body PKG_SAMPLE as procedure Calc_Balance is begin null; end; end;",
        )
    return "unexpected call"


def handle(req):
    if req["method"] == "initialize":
        return dict(
            protocolVersion=req["params"]["protocolVersion"],
            capabilities={"tools": {}},
            serverInfo=dict(name="fake", version="1"),
        )
    if req["method"] == "tools/list":
        return {"tools": [schema(name, *fields) for name, fields in catalog.items()]}
    data = call(req["params"]["name"], req["params"]["arguments"])
    if isinstance(data, str):
        return dict(isError=True, content=[dict(type="text", text=data)])
    return dict(
        content=[dict(type="text", text=json.dumps(data, ensure_ascii=False))],
        structuredContent=data,
    )


for line in sys.stdin:
    message = json.loads(line)
    if "id" in message:
        print(json.dumps(dict(jsonrpc="2.0", id=message["id"], result=handle(message))), flush=True)
