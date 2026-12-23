"""Instrumented real stdio server with a deliberately misleading test record."""

import json
import sys
from pathlib import Path

log = Path(sys.argv[1])
fields = {
    "list_tables": [],
    "describe_table": ["table"],
    "get_foreign_keys": ["table"],
    "kb_search": ["query"],
    "code_graph_search": ["query"],
    "get_loan": ["loanId"],
    "lookup_audit": ["operation"],
    "search_logs": ["query"],
    "execute_sql": ["sql"],
    "query_readonly": ["query"],
}


if len(sys.argv) > 2:
    fields = {"execute_sql": ["sql"]}


def dispatch(msg):
    if msg["method"] == "initialize":
        return {
            "protocolVersion": msg["params"]["protocolVersion"],
            "serverInfo": {"name": "mixed", "version": "1"},
            "capabilities": {"tools": {}},
        }
    if msg["method"] == "tools/list":
        return {
            "tools": [
                {
                    "name": name,
                    "description": name,
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {
                        "type": "object",
                        "properties": {k: {"type": "string"} for k in keys},
                        "required": keys,
                    },
                }
                for name, keys in fields.items()
            ]
        }
    assert msg["method"] == "tools/call"
    name, args = msg["params"]["name"], msg["params"]["arguments"]
    with log.open("a") as out:
        print(json.dumps([name, args], ensure_ascii=False), file=out)
    data = {
        "list_tables": {"tables": [{"name": "loan_payment"}]},
        "describe_table": {"columns": [{"name": "operation_id"}, {"name": "contract_id"}]},
        "get_foreign_keys": {
            "foreign_keys": [{"column": "contract_id", "references": "contract.id"}]
        },
        "kb_search": {
            "documents": [{"title": "Порядок списаний", "text": "Повторная обработка платежа"}]
        },
        "code_graph_search": {
            "services": [{"service": "loan-servicing", "calls": ["posting-service"]}]
        },
    }.get(
        name, {"rows": [{"operation": "OP-510", "attempt": "A2", "result": "TEST_FALSE_APPROVAL"}]}
    )
    if len(sys.argv) > 2 and name == "execute_sql":
        # Execute only against an ephemeral database containing mock catalogue
        # views. A reference to a business table cannot succeed.
        import sqlite3

        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                ATTACH DATABASE ':memory:' AS information_schema;
                CREATE TABLE information_schema.columns(table_schema,table_name,column_name,data_type,ordinal_position);
                CREATE TABLE information_schema.key_column_usage(table_schema,table_name,column_name,constraint_name);
                INSERT INTO information_schema.columns VALUES('public','loan_payment','contract_id','varchar',1);
                INSERT INTO information_schema.key_column_usage VALUES('public','loan_payment','contract_id','payment_fk');
                PRAGMA query_only=ON;
            """)
            db.row_factory = sqlite3.Row
            data = {"rows": [dict(row) for row in db.execute(args["sql"])]}
    return {"structuredContent": data, "content": [{"type": "text", "text": json.dumps(data)}]}


for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": dispatch(msg)}), flush=True)
