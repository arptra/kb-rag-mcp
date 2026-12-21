"""Model double for the verifier. Its judgments depend on the coordinator's actual reads."""

import json
import os
import sys
from pathlib import Path

FALSE = "Дату погашения никогда не переносят."
MISSING = "Кэшбэк начисляют за покупку билетов."
TRUE = "Досрочное погашение возможно без комиссии."
EXCEPTION = "Если дата погашения выпадает на выходной, её переносят на ближайший рабочий день."
# Neutral query, alternative explanation, supporting lookup and counterexample lookup.
RULES = {
    FALSE: ("график платежей", "Есть ли исключение для выходных?", "ежемесячно", "выходной"),
    MISSING: ("кэшбэк билеты", "Включены ли билеты в исключения?", "кэшбэк", "исключения"),
    TRUE: ("досрочный платёж", "Взимается ли плата по тарифу?", "комиссии", "тариф"),
}


CAUSE = "Подписка для E42 при попытке A7 не применилась из-за проверки времени создания события."


def causal(ctx):
    phase = ctx["phase"]
    if phase == "extract":
        return {
            "claims": [
                dict(
                    quote=CAUSE,
                    kind="cause",
                    operation="E42",
                    attempt="A7",
                    query="подписка событие",
                    challenge="Был ли отказ фильтра на той же попытке?",
                )
            ]
        }
    if phase == "support":
        return {"checks": [dict(source="service", action="read", path="subscription.py", line=1)]}
    if phase == "challenge":
        return {"checks": [dict(source="audit", action="lookup", query="E42 A7 filter")]}
    if phase == "follow_up":
        return {"checks": []}
    if phase == "critic":
        return {"accept": True, "reason": "Нашли ту же версию и попытку."}
    refs = []
    for kind in ("history", "code", "kb"):
        fact = next(f for f in ctx["facts"] if f["kind"] == kind)
        refs.append(dict(id=fact["id"], side="for", quote=fact["output"]))
    return dict(
        status="supported",
        reason="Фильтр пропустил событие, а программа взяла дату создания.",
        next_step="Проверить границу периода действия.",
        evidence=refs,
    )


def answer(ctx):
    if CAUSE in ctx.get("block", "") or ctx.get("claim", {}).get("quote") == CAUSE:
        return causal(ctx)
    phase = ctx["phase"]
    if phase == "extract":
        return {
            "claims": [
                dict(
                    quote=text,
                    kind="rule",
                    operation="",
                    attempt="",
                    query=rule[0],
                    challenge=rule[1],
                )
                for text, rule in RULES.items()
                if text in ctx["block"]
            ]
        }
    text = ctx["claim"]["quote"]
    _, _, direct, counter = RULES[text]
    if phase in ("support", "challenge"):
        if phase == "challenge" and os.environ.get("SKIP_COUNTER") == "yes":
            return {"checks": []}
        query = direct if phase == "support" else counter
        checks = [
            dict(source="specs", action="search", query=query, artifact="Действующее правило")
        ]
        if text == FALSE and phase == "support":
            # Even an otherwise executable test must never run in this mode.
            checks.append(
                dict(
                    source="service",
                    action="test",
                    check="fixture",
                    input={},
                    predictions=["отказ", "успех"],
                    hypotheses=["запрет", "разрешение"],
                    artifact="Проверка запрета запуска",
                )
            )
        return {"checks": checks}
    if phase == "follow_up":
        return {"checks": []}
    if phase == "critic":
        reject = os.environ.get("VERIFY_REJECT") == "yes"
        return dict(
            accept=not reject,
            reason="Уточните период действия правила."
            if reject
            else "Цитата соответствует выводу.",
        )
    assert phase == "judge"
    # MISSING is in the input report itself. Only a self-citation bug can 'confirm' it.
    excerpt = EXCEPTION if text == FALSE else text
    for fact in ctx["facts"]:
        if excerpt in fact["output"]:
            return dict(
                status="contradicted" if text == FALSE else "supported",
                reason=excerpt,
                next_step="Сверить условия с действующей редакцией.",
                evidence=[
                    dict(id=fact["id"], side="against" if text == FALSE else "for", quote=excerpt)
                ],
            )
    return dict(
        status="unknown",
        reason="Правила нет в источниках.",
        next_step="Запросить регламент.",
        evidence=[],
    )


if __name__ == "__main__":
    if "--version" in sys.argv:
        print("verification-1")
    elif "--help" in sys.argv:
        print("--output-format text")
    else:
        ctx = json.loads(sys.stdin.read().split("\nJSON вход:\n", 1)[1])
        if log := os.environ.get("VERIFY_LOG"):
            with Path(log).open("a") as out:
                out.write(json.dumps([ctx["phase"], ctx.get("claim", {}).get("quote")]) + "\n")
        print(json.dumps(answer(ctx), ensure_ascii=False))
