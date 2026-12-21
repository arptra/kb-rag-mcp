#!/usr/bin/env python3
"""Only the model is scripted. It learns the identifiers from tool outputs."""

import json
import os
import re
import sys


def plan(ctx):
    if "results" in ctx:
        return {"sections": [{"question": "Q1", "text": ctx["results"]["Q1"]["summary"]}]}
    if "symptom" in ctx:
        return {"concepts": ["подписка", "пропуск"]}
    if "candidate" in ctx:
        return {"accept": True, "reason": "Проверены тест, регламент и попытка исходного заказа."}
    if "ticket" in ctx:
        return {
            "query": "подписка",
            "questions": [
                {
                    "quote": ctx["ticket"],
                    "goal": "incident",
                    "operation": "",
                    "attempt": "",
                    "expected": "подписка применена",
                    "observed": "пропущена",
                    "criterion": "проверить обработчик и попытку",
                    "rule_source": "регламент",
                }
            ],
        }
    tools = {
        tool: server for server, item in ctx["catalog"].items() for tool in item.get("tools", {})
    }
    assert "delete_repository" not in tools

    def call(tool, args):
        return {
            "source": tools[tool],
            "action": "call",
            "tool": tool,
            "arguments": args,
            "artifact": "данные для следующего шага",
        }

    seen = {
        v["action"].get("tool", v["action"]["action"]): v
        for v in ctx["initial"] + ctx["evidence"]
        if v["code"] == 0
    }
    order = re.search(r"ORD-\d+", ctx["question"]["quote"])[0]
    role = ctx.get("specialist")
    if passive := os.environ.get("PASSIVE_MODEL"):
        # No graph, repository or file proposals. Even an unhelpful model must see source.
        if role or "read" not in seen:
            return {"checks": [], "missing": "Мало данных"}
        assert 'event["created"]' in seen["read"]["out"]
        code = {"id": seen["read"]["id"], "quote": 'event["created"]'}
        if passive == "no_history":
            if ctx.get("implementation"):
                return {"checks": [], "missing": "Нет записи с SHA попытки"}
            return {
                "decision": {
                    "kind": "implementation",
                    "summary": "Проверка использует время создания события.",
                    "code": code,
                }
            }
        if "lookup_audit" not in seen:
            audit = call("lookup_audit", {"order": order})
            return {
                "checks": [
                    dict(
                        audit,
                        predictions=["filter=passed", "filter=blocked"],
                        hypotheses=["вызов состоялся", "вызов заблокирован"],
                    )
                ]
            }
        audit = seen["lookup_audit"]
        return {
            "decision": {
                "kind": "trace",
                "evidence": audit["id"],
                "quote": "filter=passed",
                "history": {"id": audit["id"], "quote": json.loads(audit["out"])["record"]},
                "code": code,
                "rule": {
                    "id": seen["search_rules"]["id"],
                    "quote": "Подписка проверяется на время обработки.",
                },
                "summary": "Обработчик сравнивает время создания, а не обработки.",
                "anchor": order,
                "operation": "E42",
                "attempt": "A7",
            }
        }
    if role == "knowledge":
        return {"pin": [seen["search_rules"]["id"]]}
    if role == "graph":
        service = json.loads(seen["code_graph_search"]["out"])["results"][0]["service_id"]
        return {"checks": [call("code_graph_service", {"service": service})]}
    if role == "logs":
        return {"checks": [call("lookup_audit", {"order": order})]}
    if role == "data":
        assert "delete_repository" not in tools and "lookup_audit" not in tools
        if "list_tables" not in seen:
            return {"checks": [call("list_tables", {"schema": "public"})]}
        assert "subscription_events" in seen["list_tables"]["out"]
        return {
            "checks": [
                call(
                    "execute_sql",
                    {
                        "sql": f"SELECT status FROM subscription_events WHERE order_id = '{order}' LIMIT 2"
                    },
                )
            ]
        }
    if role == "speculator":
        return {"hypotheses": ["альтернатива: задержка доставки"], "checks": []}
    if role == "test_engineer":
        return {"checks": []}
    if "code_graph_service" not in seen:
        service = json.loads(seen["code_graph_search"]["out"])["results"][0]["service_id"]
        return {
            "checks": [
                call("code_graph_service", {"service": service}),
                call("lookup_audit", {"order": order}),
            ]
        }
    slug = json.loads(seen["code_graph_service"]["out"])["service"]["metadata"]["repository"]
    if "bitbucket_find_repositories" not in seen:
        return {"checks": [call("bitbucket_find_repositories", {"keyword": slug})]}
    source = next(
        name
        for name, v in ctx["catalog"].items()
        if v.get("kind") == "git" and v["description"] == slug
    )
    tests = {
        "source": source,
        "hypotheses": ["выбрано время создания", "выбрано время обработки"],
        "artifact": "проверка выбора времени",
    }
    if "test" not in seen or "read" not in seen:
        return {
            "checks": [
                dict(
                    tests,
                    action="read",
                    path="subscription.py",
                    line=1,
                    predictions=['event["created"]', 'event["processed"]'],
                ),
                dict(
                    tests,
                    action="test",
                    check="test",
                    input={},
                    predictions=["boundary=skipped", "boundary=applied"],
                ),
            ]
        }
    record = json.loads(seen["lookup_audit"]["out"])["record"]
    return {
        "decision": {
            "kind": "incident",
            "summary": "Обработчик выбрал время создания события.",
            "evidence": seen["test"]["id"],
            "quote": "boundary=skipped",
            "control": "normal=applied",
            "rule": {
                "id": seen["search_rules"]["id"],
                "quote": "Подписка проверяется на время обработки.",
            },
            "code": {"id": seen["read"]["id"], "quote": 'event["created"]'},
            "history": {"id": seen["lookup_audit"]["id"], "quote": record},
            "anchor": order,
            "operation": "E42",
            "attempt": "A7",
        }
    }


if "--version" in sys.argv or "--help" in sys.argv:
    print("discovery-model-fixture 1.0")
else:
    ctx = json.loads(sys.stdin.read().split("\nJSON вход:\n", 1)[1])
    print(json.dumps(plan(ctx), ensure_ascii=False))
