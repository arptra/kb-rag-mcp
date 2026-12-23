"""Compare rival mechanisms on observations collected after the predictions."""

import json

from . import prompts

INSTRUCTION = (
    prompts.PLAN
    + """
Предыдущий маршрут не дал ответа. Спроектируй различающий эксперимент. Вывод делает следователь.
Сопоставь конкурирующие причины с наблюдениями. Найди первую границу, на которой ожидаемое и
фактическое состояния могли разойтись. Не переименовывай проверенную версию. Учитывай focus
и comparisons. Если один источник исчерпан, смени его.
Верни {"checks":[...]} с 1–4 независимыми проверками в порядке информативности. Координатор
выполнит до двух новых. Для каждой проверки обязательны artifact (что различит проверка),
hypotheses (ровно две разные причины) и predictions (по одному взаимоисключающему буквальному
фрагменту результата на каждую причину). Не выбирай фрагменты, один из которых входит в другой.
Если известны обработчик и тест, воспроизведи две ситуации на одном SHA. Сохрани обычный вход
как контроль, в пограничном измени одно условие. Не включай в тест выдуманный результат,
вызывай реальный обработчик. Прогоны на синтетических данных не доказывают историю операции.
Не запрашивай запись в БД или внешний вызов с побочными эффектами. Решение не возвращай.
Если нет выполнимой проверки, укажи в missing одно конкретное недостающее наблюдение."""
)

FOCUS = (
    "Сравни правило, код и фактическое состояние. Проверь пограничное значение, время и порядок событий.",
    "Проверь альтернативный путь. Сравни повторы, попытки, отложенную обработку, версию и настройки. Найди независимый след в другом источнике.",
    "Проверь вызывающий сервис, входные параметры и преобразования значений до спорной ветки.",
    "Проверь результат у потребителя, подтверждение, компенсацию и расхождение между записью и отображением.",
)


def meaningful(result):
    if result["code"] or not result["out"].strip():
        return False
    try:
        value = json.loads(result["out"])
    except ValueError:
        return True
    if isinstance(value, dict) and (
        value.get("result_count") == 0
        or any(value.get(k) == [] for k in ("results", "rows", "items", "values"))
    ):
        return False
    return value not in (None, {}, [], "")


def comparisons(case, qid, active=None):
    rows = []
    # Solver runs and resolver reads carry the complete, typed comparison in context.active.
    typed = {r["id"] for key in ("trials", "probes") for r in (active or {}).get(key, [])}
    for row in case.rows(qid):
        if row["q"] != qid or not row["result"] or row["id"] in typed:
            continue
        intent = json.loads(row["intent"])
        if intent.get("artifact", "").startswith("replay:"):
            continue
        predictions = intent.get("predictions", [])
        if len(predictions) != 2:
            continue
        receipt = case.receipt(row)
        matches = [i for i, marker in enumerate(predictions) if marker in receipt["out"]]
        status = "не различены"
        if receipt["code"]:
            status = "ошибка проверки"
        elif meaningful(receipt) and len(matches) == 1:
            status = "совпал прогноз " + str(matches[0] + 1)
        rows.append(
            {
                "id": row["id"],
                "source": intent["source"],
                "action": row["kind"],
                "hypotheses": intent["hypotheses"],
                "predictions": predictions,
                "outcome": status,
            }
        )
    return rows


def proposals(reply):
    """Prefer distinct sources. An invalid or repeated first item must not mask a usable one."""
    options = reply.get("checks")
    if not isinstance(options, list):
        return []
    first, rest, seen = [], [], set()
    for raw in options:
        if not isinstance(raw, dict) or not isinstance(raw.get("source"), str):
            continue
        if raw.get("action") == "describe":
            continue
        if not isinstance(raw.get("artifact"), str) or not raw["artifact"].strip():
            continue
        h, p = raw.get("hypotheses"), raw.get("predictions")
        if not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(v, str) and 0 < len(v.strip()) <= 400 for v in pair)
            and pair[0].strip() != pair[1].strip()
            for pair in (h, p)
        ):
            continue
        if p[0].strip() in p[1].strip() or p[1].strip() in p[0].strip():
            continue
        key = raw["source"]
        (rest if key in seen else first).append(raw)
        seen.add(key)
    return first + rest
