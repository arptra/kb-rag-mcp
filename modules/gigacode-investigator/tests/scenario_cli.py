#!/usr/bin/env python3
"""Deterministic model double. All observations are produced by real external tools."""

import json
import os
import sys
import time
from pathlib import Path

RULE_Q = "Куда направляется событие подписки?"
INCIDENT_Q = "Почему E42 при попытке A7 пропустил подписку?"
BUSINESS = "Подписка проверяется на время обработки."
ROUTE = "route=subscription.handle"
LINE = 'return "applied" if event["created"] >= active_from else "skipped"'


def check(source, action, predictions, hypotheses, **options):
    return dict(
        source=source,
        action=action,
        predictions=predictions,
        hypotheses=hypotheses,
        artifact=options.pop("artifact", "значение в первичном источнике"),
        **options,
    )


def design(ctx):
    def time_rule(name, field):
        return {
            "id": name,
            "description": "Обработчик проверяет " + field,
            "when": {"op": "ge", "args": ["$" + field, "$start"]},
            "then": "applied",
            "else": "skipped",
        }

    return {
        "model": {
            "domains": {
                "created": ["09:58", "09:59", "10:00"],
                "processed": ["10:01"],
                "start": ["10:00"],
            },
            "constraints": [
                {"op": "ge", "args": ["$created", "09:59"]},
                {"op": "le", "args": ["$created", "$processed"]},
            ],
            "normal": {"created": "10:00"},
            "fields": {"start": "active_from"},
            "outcome_field": "state",
            "hypotheses": [time_rule("creation", "created"), time_rule("processing", "processed")],
            "test": {
                "source": "service",
                "check": "fixture",
                "input": {
                    "normal": {"created": "$normal.created", "processed": "$normal.processed"},
                    "boundary": {
                        "created": "$boundary.created",
                        "processed": "$boundary.processed",
                    },
                    "active_from": "$normal.start",
                },
            },
            "probes": [
                {
                    "source": name,
                    "action": "lookup",
                    "query": "E42 A7",
                    "channel": "consumer",
                    "fact": "Состояние подписки у потребителя",
                    "expected": {"creation": "state=skipped", "processing": "state=applied"},
                }
                for name in ["audit", "alias", "peer"]
            ],
            "missing": "Состояние подписки у потребителя",
        }
    }


def answer(ctx, instructions):
    if '"ok":true' in instructions:
        return {"ok": True}
    if "Выдели каждый" in instructions:
        questions = []
        for quote, goal in [(RULE_Q, "rule"), (INCIDENT_Q, "incident")]:
            if quote in ctx["ticket"]:
                questions.append(
                    dict(
                        quote=quote,
                        expected=BUSINESS,
                        rule_source="регламент",
                        observed=quote,
                        criterion="проверить маршрут"
                        if goal == "rule"
                        else "воспроизвести расхождение",
                        goal=goal,
                        operation="E42" if goal == "incident" else "",
                        attempt="A7" if goal == "incident" else "",
                    )
                )
        return {"questions": questions, "query": "подписка"}
    if "symptom" in ctx:
        return {"concepts": ["подписка", "пропуск"]}
    if "results" in ctx:
        return {"sections": [{"question": "Q2", "text": "UNSUPPORTED WRITER CLAIM"}]}
    if os.getenv("SOLVE_SCENARIO"):
        if ctx.get("attach_phase") and os.getenv("LATE_TEST_SCENARIO"):
            test = design(ctx)["model"]["test"]
            test["revision"] = ctx["test_targets"]["service"]["revision"]
            return {"extension": {"test": test}}
        if ctx.get("active_phase"):
            reply = design(ctx)
            if os.getenv("LATE_TEST_SCENARIO"):
                reply["model"].pop("test")
                return reply
            if os.getenv("BRANCH_SCENARIO"):
                model = reply["model"]
                model.pop("hypotheses")
                model["normal"]["created"] = "10:01"
                model["domains"]["created"].append("10:01")
                model["branch"] = {
                    "id": ctx["branches"][0]["id"],
                    "bind": {"event.created": "created", "active_from": "start"},
                    "then": "applied",
                    "else": "skipped",
                }
                for probe in model["probes"]:
                    probe["expected"] = {
                        "observed_branch": "state=skipped",
                        "rival_branch": "state=applied",
                    }
            return reply
        if ctx.get("specialist") == "code" and os.getenv("BRANCH_SCENARIO"):
            # The valid read is deliberately behind duplicate unusable proposals.
            return {
                "checks": [{"source": "service", "action": "read"}] * 5
                + [{"source": "service", "action": "read", "path": "subscription.py", "line": 1}]
            }
        if ctx.get("specialist") == "logs":
            return plan(ctx)
    if "specialist" in ctx:
        return {"checks": []}
    if "candidate" in ctx:
        return {
            "accept": True,
            "reason": "Проверены цитаты наблюдений, контроль и область применимости.",
        }
    if os.environ.get("EXPECT_RECALL"):
        assert ctx["experience"] and ctx["experience"][0]["confirmed"] == 1
        assert "E42" not in json.dumps(ctx["experience"])
    result = plan(ctx)
    if os.getenv("STALL_UNTIL_EXPERIMENT") and "experiment_pass" not in ctx and "checks" in result:
        result["checks"] = [v for v in result["checks"] if v["action"] != "test"]
    if os.getenv("SOLVE_SCENARIO"):
        # This model can describe rival rules but cannot manufacture a concrete test.
        result["checks"] = [v for v in result.get("checks", []) if v["action"] != "test"]
        if result.get("decision", {}).get("kind") == "incident":
            result["decision"]["hypothesis_id"] = "creation"
            if os.getenv("BRANCH_SCENARIO"):
                result["decision"]["hypothesis_id"] = "observed_branch"
                result["decision"]["code"]["quote"] = LINE.replace(">=", ">")
            if os.getenv("JSON_HARNESS"):
                result["decision"].update(
                    quote='"boundary": "skipped"', control='"normal": "applied"'
                )
    return result


def plan(ctx):
    q = ctx["question"]
    ev = ctx["evidence"]
    rule = next((x for x in ctx["initial"] if BUSINESS in x["out"]), None)
    missing = "Нужна запись попытки A7 операции E42 с deployed SHA и двумя временами события."
    if q["goal"] == "rule":
        route = next((x for x in ev if ROUTE in x["out"]), None)
        if route:
            return dict(
                decision=dict(
                    kind="rule",
                    summary="Событие поступает в subscription.handle.",
                    evidence=route["id"],
                    quote=ROUTE,
                    rule={"id": route["id"], "quote": ROUTE},
                )
            )
        return dict(
            checks=[
                check(
                    "graph",
                    "search",
                    [ROUTE, "route=mail.handle"],
                    ["обработчик подписки", "почтовый обработчик"],
                    query="route",
                )
            ]
        )
    attached = ctx.get("production_case", False)
    name = "attachment-1" if attached else "audit"
    audit = next((x for x in ev if x["source"] == name), None)
    if not audit:
        return dict(
            decision={
                "kind": "incident",
                "summary": "Виноват фильтр",
                "evidence": "E-never",
                "quote": "blocked",
            },
            hypotheses=["фильтр отклонил событие"],
            checks=[
                check(
                    "audit",
                    "lookup",
                    ["filter=blocked", "filter=passed"],
                    ["фильтр отклонил событие", "событие дошло до обработчика"],
                    query="E42 A7",
                )
            ],
            missing=missing,
        )
    test = next((x for x in ev if x["action"]["action"] == "test"), None)
    source = next((x for x in ev if x["action"]["action"] == "read"), None)
    opts = {
        "normal": {"created": "10:00", "processed": "10:01"},
        "boundary": {"created": "09:59", "processed": "10:01"},
        "active_from": "10:00",
    }
    revision = (
        json.loads(audit["out"]).get("sha", "")
        if attached
        else audit["out"].partition(" sha=")[2].strip()
    )
    if not test or not source:
        return dict(
            checks=[
                check(
                    "service",
                    "read",
                    ['event["created"] >= active_from', 'event["processed"] >= active_from'],
                    ["выбор created", "выбор processed"],
                    revision=revision,
                    path="subscription.py",
                    line=1,
                ),
                check(
                    "service",
                    "test",
                    ["boundary=skipped", "boundary=applied"],
                    ["выбор created", "выбор processed"],
                    check="fixture",
                    revision=revision,
                    input=opts,
                    artifact="выход обработчика на обычном и пограничном входах",
                ),
            ],
            missing=missing,
        )
    if test["code"] or not rule:
        return dict(
            checks=[
                check(
                    "service",
                    "test",
                    ["boundary=skipped", "boundary=applied"],
                    ["выбор created", "выбор processed"],
                    check="fixture",
                    revision=revision,
                    input=opts,
                )
            ],
            missing=missing if rule else "Нужен утверждённый регламент выбора времени.",
        )
    pause = os.environ.get("SCENARIO_PAUSE")
    if pause and not Path(pause).exists():
        Path(pause).write_text("все инструментальные результаты получены")
        time.sleep(1.0)
    d = dict(
        kind="component",
        summary="Обработчик сравнивает время создания с началом подписки.",
        evidence=test["id"],
        quote="boundary=skipped",
        rule={"id": rule["id"], "quote": BUSINESS},
        code={"id": source["id"], "quote": LINE},
        control="normal=applied",
    )
    if source["version"] in audit["out"]:
        d.update(
            kind="incident",
            history={
                "id": audit["id"],
                "quote": audit["out"] if attached else audit["out"].split(": ", 1)[1],
            },
        )
    return dict(decision=d, checks=[], missing=missing)


if __name__ == "__main__":
    if "--version" in sys.argv:
        print("scenario-1")
    elif "--help" in sys.argv:
        print("--output-format text; stdin JSON")
    else:
        instructions, raw = sys.stdin.read().split("\nJSON вход:\n", 1)
        if "ticket" in json.loads(raw) and (gate := os.environ.get("SCENARIO_RELEASE_SPLIT")):
            while not Path(gate).exists():
                time.sleep(0.05)
        time.sleep(0.12)
        print(json.dumps(answer(json.loads(raw), instructions), ensure_ascii=False))
