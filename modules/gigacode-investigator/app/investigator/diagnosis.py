"""Generate falsifiable leads from a question, scoped events and code. No verdicts here."""

import heapq
import itertools
import re
from collections import defaultdict
from datetime import datetime, time, timezone

from . import contrasts, relations
from .common import digest
from .resolver import _identifier
from .solver_search import references

# Each mechanism covers one or more diagnostic questions. Different mechanisms
# can be required together (delivery retry AND an ineffective deduplication key).
# Costs are ordering heuristics. Neither the ticket nor the ranking is a fact.
_RULES = [
    (
        "retry",
        "Повторная отправка после таймаута",
        "Повторяется ли исходный requestId после таймаута?",
        "requestId retryCount timeout",
        "delivery",
        "timeout attempts",
    ),
    (
        "redelivery",
        "Повторная доставка одного сообщения",
        "Сравнить eventId, partition и offset у обработчика по попыткам",
        "eventId offset deliveryCount",
        "delivery",
        "redelivery broker",
    ),
    (
        "double_request",
        "Два независимых запроса на платёж",
        "Проверить разные исходные requestId и подтверждения клиента",
        "requestId channel",
        "delivery duplicate",
        "requests",
    ),
    (
        "dedup_key",
        "Ключ идемпотентности меняется при повторе",
        "Сверить ключи для одного бизнес-платежа и связанные проводки",
        "idempotencyKey postingId",
        "duplicate",
        "keys",
    ),
    (
        "dedup_race",
        "Конкурирующие обработки прошли проверку дубликата",
        "Проверить пересечение транзакций и уникальный индекс по ключу",
        "transactionId idempotencyKey commitTime",
        "duplicate",
        "parallel samekey",
    ),
    (
        "projection",
        "Одна проводка отображается несколько раз",
        "Сопоставить строки витрины с уникальными идентификаторами проведённых списаний",
        "postingId projectionId",
        "duplicate display",
        "single_post view",
    ),
    (
        "reversal",
        "Сторно или компенсация изменила итог операции",
        "Найти связь reversalOf с исходной проводкой и сравнить итоговые суммы",
        "postingId reversalOf status",
        "balance missing duplicate",
        "reversed",
    ),
    (
        "posting_retry",
        "Повторная запись результата после потерянного подтверждения",
        "Сопоставить commit первой проводки, ack и запуск повтора",
        "postingId ack attempt",
        "duplicate delivery",
        "noack",
    ),
    (
        "outbox",
        "Операция зафиксирована, публикация задержалась в outbox",
        "Проверить commit, состояние outbox и время попыток публикации",
        "outboxId publishedAt status",
        "missing delay",
        "pending",
    ),
    (
        "consumer",
        "Потребитель не применил опубликованное событие",
        "Проверить offset, ack, DLQ и ошибку обработчика для этого eventId",
        "eventId ack errorCode",
        "missing delay",
        "failed published",
    ),
    (
        "ordering",
        "События применены в обратном порядке",
        "Сопоставить версии агрегата, порядок обработки и время событий",
        "sequence version eventId",
        "state missing",
        "order",
    ),
    (
        "time_basis",
        "Выбрано другое время для проверки правила",
        "Сопоставить время создания и обработки относительно момента начала действия правила",
        "created processed active_from",
        "delay missing boundary",
        "crossing",
    ),
    (
        "stale_read",
        "Чтение устаревшей версии состояния",
        "Сравнить версию источника с версией проекции на момент ответа",
        "version updatedAt projectionId",
        "state display",
        "view pending stale",
    ),
    (
        "rollback",
        "Откат транзакции после промежуточного успеха",
        "Проверить итог commit или rollback и наличие записи у получателя",
        "transactionId status errorCode",
        "missing state",
        "rolledback",
    ),
    (
        "guard",
        "Переход заблокирован условием обработчика",
        "Проверить входной статус и фактически сработавшую ветку",
        "state reason branchId",
        "state missing reject",
        "rejected",
    ),
    (
        "rounding",
        "Округление на разных этапах расчёта",
        "Сравнить точные суммы до округления, scale и порядок операций",
        "amount scale roundingMode",
        "balance",
        "round roundingdiff",
    ),
    (
        "period",
        "Расчёт попал в соседний расчётный период",
        "Сверить операционную дату, календарь и границы расчётного периода",
        "businessDate effectiveDate timezone",
        "balance boundary delay",
        "date periodshift",
    ),
    (
        "config",
        "Версия правила или конфигурации отличается между контурами",
        "Сопоставить SHA и параметры развёртывания на момент операции",
        "service sha profile configVersion environment",
        "state reject boundary",
        "flag drift",
    ),
    (
        "routing",
        "Выбран другой обработчик или маршрут операции",
        "Проверить фактический тип операции, маршрут и вызываемый обработчик",
        "operationType service handler",
        "reject missing",
        "route misrouted dispatch",
    ),
    (
        "deadline",
        "Зависимость не ответила до истечения таймаута",
        "Сопоставить длительность вызова с дедлайном и результатом зависимого сервиса",
        "traceId duration timeout",
        "delay reject",
        "timeout",
    ),
]

_SYMPTOMS = {
    "duplicate": r"дважды|дво[йе]|повторн\w* (?:спис|плат[её]ж)|дубл|два раза|duplicat|twice|double.?(?:debit|charge)",
    "missing": r"пропущ|не (?:поступ|дош|прош|отправ|испол|отраз|сраб|примен|зачис|спис|приш|появ|получ|созда|сформир)|отсутств|missing|skipped|not applied",
    "delay": r"завис|позже|долго|задерж|тайм.?аут|timeout|late\b|delay|pending",
    "reject": r"отказ|отклон|ошибк|блокир|reject|declin|fail|error",
    "state": r"статус|состояни|не обнов|status|state\b",
    "balance": r"остаток|баланс|процент|неверн\w* сумм|лишн\w* сумм|недоплат|переплат|расч[её]т|interest|balance|rounding",
    "boundary": r"границ|лимит|ровно|\bначал[ао]\b|на дат|threshold|limit\b|boundary",
    "display": r"приложени|витрин|отображ|кабинет|display|projection",
}
_CLUES = {
    "broker": r"kafka|offset|брокер|очеред|топик",
    "timeout": r"тайм.?аут|time.?out|deadline|время ожидания",
    "view": r"projection|витрин|отображ",
    "round": r"округл|rounding|setscale",
    "parallel": r"параллел|одновремен|гонк|concurrent",
    "date": r"дат[аеыу]|таймзон|timezone",
    "flag": r"feature.?flag|конфигурац|профил|config",
    "route": r"маршрут|router|routing",
}
# Only explicitly ordered transitions are checked, never the order of MCP responses.
_TRANSITIONS = {
    "created": {"pending", "processing", "posted", "failed", "cancelled", "rejected"},
    "pending": {"processing", "posted", "failed", "cancelled", "rejected"},
    "processing": {"posted", "failed", "cancelled", "rejected", "pending"},
    "posted": {"reversed", "compensated"},
    "failed": set(),
    "rejected": set(),
    "cancelled": set(),
    "reversed": set(),
    "compensated": set(),
}


def symptoms(text):
    return {name for name, expr in _SYMPTOMS.items() if re.search(expr, text, re.I)}


def covers(goals, alternatives, budget=1024, limit=5):
    """Uniform-cost search over irredundant explanations, with explicit uncovered goals."""
    possible = set().union(*(row[1] for row in alternatives))
    wanted = set(goals) & possible
    if not wanted:
        return dict(sets=[], uncovered=sorted(goals), explored=0, complete=True)
    by_goal = {g: [i for i, (_, group, _) in enumerate(alternatives) if g in group] for g in wanted}
    todo = [(0, ())]
    visited = {()}
    results = []
    explored = 0
    while todo and explored < budget and len(results) < limit and wanted:
        cost, selected = heapq.heappop(todo)
        explored += 1
        left = wanted.difference(*(alternatives[i][1] for i in selected))
        if not left:
            if all(
                wanted.difference(*(alternatives[j][1] for j in selected if i != j))
                for i in selected
            ):
                results.append(dict(causes=[alternatives[i][0] for i in selected], cost=cost))
            continue
        rare = min(left, key=lambda g: (len(by_goal[g]), g))
        for i in by_goal[rare]:
            key = tuple(sorted((*selected, i)))
            if key not in visited:
                heapq.heappush(todo, (cost + alternatives[i][2], key))
                visited.add(key)
    return dict(
        sets=results, uncovered=sorted(set(goals) - wanted), explored=explored, complete=not todo
    )


_STATUS_SIGNALS = {
    "pending": {"pending", "unsent"},
    "failed": {
        "failed",
        "dlq",
        "error",
        "dead_letter",
        "dead_lettered",
        "deadletter",
        "deadlettered",
    },
    "published": {"published", "sent"},
    "rolledback": {"rollback", "rolled_back", "rolledback", "aborted"},
    "rejected": {"rejected", "declined"},
    "timeout": {"timeout", "timed_out", "deadline_exceeded", "timedout"},
    "reversed": {"reversed", "compensated"},
}
_KNOWN_STATES = set(_TRANSITIONS).union(*_STATUS_SIGNALS.values())


def _status(row):
    # Some tools expose the transport status next to the domain state.
    # Do not silently choose between two disagreeing lifecycle values.
    values = {str(row.get(k, "")).strip().lower() for k in ("state", "status")} & _KNOWN_STATES
    return values.pop() if len(values) == 1 else None


def _moment(value):
    """Keep local times, naive timestamps and UTC instants on separate axes."""
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r"\d\d:\d\d(?::\d\d(?:\.\d+)?)?", value):
            return "clock", time.fromisoformat(value)
        if re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", value):
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                return "local", dt
            return "utc", dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _chronology(rows, signals):
    # Compare versions only inside the same stream and time domain. An
    # ambiguous timestamp, a midnight wrap or different partitions cannot
    # order two events. Receipt order has no bearing on the result.
    streams = defaultdict(lambda: defaultdict(list))
    for row in rows:
        stream = tuple(row.get(k) for k in ("topic", "partition", "aggregateid", "streamid"))
        for timestamp in ("processedat", "appliedat", "processed"):
            moment = _moment(row.get(timestamp))
            if not moment:
                continue
            axis, stamp = moment
            for key in ("sequence", "eventsequence", "aggregateversion", "eventversion", "offset"):
                if key == "offset" and ("partition" not in row or "topic" not in row):
                    continue
                if type(row.get(key)) is int:
                    streams[stream, timestamp, axis, key][stamp].append((row[key], row["ref"]))
    for (_, _, axis, _), buckets in streams.items():
        for early, late in itertools.pairwise(sorted(buckets)):
            if axis == "clock" and late.hour - early.hour >= 12:
                continue
            before, after = buckets[early], buckets[late]
            if min(v for v, _ in before) > max(v for v, _ in after):
                signals["order"].update(ref for _, ref in before + after)


def _environment_signals(rows, signals):
    # Same input, same service, different environments. A revision mismatch
    # is a reason to compare settings, never proof that it caused the outcome.
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        env = _identifier(row.get("environment", row.get("env")))
        if env is None:
            continue
        for key in ("configversion", "ruleversion", "rulesetversion", "profileversion", "sha"):
            version = _identifier(row.get(key))
            if version is not None:
                groups[_identifier(row.get("inputid")), key][env].append((version, row["ref"]))
    for by_env in groups.values():
        stable = [values for values in by_env.values() if len({v for v, _ in values}) == 1]
        if len({values[0][0] for values in stable}) > 1:
            signals["drift"].update(ref for values in stable for _, ref in values)


def _stage_signals(row, signals):
    # Do not let a successful transport status mask a failed domain step.
    stages = {
        "transaction": {"rolledback", "timeout"},
        "consumer": {"failed", "timeout", "rejected"},
        "outbox": {"pending", "published", "failed"},
        "delivery": {"failed", "timeout", "published"},
        "posting": {"reversed", "rejected", "rolledback"},
        "payment": {"rejected", "reversed", "timeout"},
    }
    for stage, allowed in stages.items():
        status = _status({"status": row.get(stage + "status"), "state": row.get(stage + "state")})
        for signal in allowed:
            if status in _STATUS_SIGNALS[signal]:
                if stage == "outbox" and signal == "failed":
                    signal = "pending"
                signals[signal].add(row["ref"])
    if row.get("rollback") is True and row.get("commit") is not True:
        signals["rolledback"].add(row["ref"])
    if row.get("brokerack") is True:
        signals["published"].add(row["ref"])


def _attempt_signals(rows, signals):
    """Same-operation comparisons across attempts in one service or source."""
    attempts = defaultdict(list)
    for row in rows:
        attempt = _identifier(row.get("attempt"))
        if attempt is not None:
            attempts[attempt].append(row)
    _environment_signals(rows, signals)
    for group in attempts.values():
        _chronology(group, signals)
        states = defaultdict(set)
        for row in group:
            sequence = row.get("sequence")
            if type(sequence) is int:
                states[sequence].add(_status(row))
        for a, b in itertools.pairwise(sorted(states)):
            if b - a != 1 or len(states[a]) != 1 or len(states[b]) != 1:
                continue
            x, y = next(iter(states[a])), next(iter(states[b]))
            if x in _TRANSITIONS and y in _TRANSITIONS and x != y and y not in _TRANSITIONS[x]:
                signals["order"].update(v["ref"] for v in group if v.get("sequence") in (a, b))
    if len(attempts) < 2:
        return
    signals["attempts"].update(r["ref"] for group in attempts.values() for r in group)
    if all(
        {r.get("ack") for r in group if type(r.get("ack")) is bool} == {True}
        for group in attempts.values()
    ):
        signals["acknowledged"].update(
            r["ref"] for group in attempts.values() for r in group if r.get("ack") is True
        )

    for name, different, same in (
        ("postingid", "postings", "single_post"),
        ("requestid", "requests", None),
        ("idempotencykey", "keys", "samekey"),
        ("eventid", None, "redelivery"),
    ):
        values = defaultdict(list)
        for attempt, group in attempts.items():
            present = {_identifier(row.get(name)) for row in group} - {None}
            if len(present) == 1:
                # A compound attempt can contain multiple different events or
                # postings. Do not select one arbitrarily as its identifier.
                value = present.pop()
                values[value].append([r["ref"] for r in group if _identifier(r.get(name)) == value])
        if different and len(values) > 1:
            signals[different].update(
                ref for groups in values.values() for refs in groups for ref in refs
            )
        if same and (same != "single_post" or len(values) == 1):
            for groups in values.values():
                if len(groups) > 1:
                    signals[same].update(ref for refs in groups for ref in refs)


def detect(events):
    signals = defaultdict(set)
    grouped = defaultdict(list)
    for row in events:
        key = contrasts.scope(row)
        if key is not None:
            grouped[key].append(row)
        _stage_signals(row, signals)
        status = _status(row)
        for signal, values in _STATUS_SIGNALS.items():
            if status in values:
                signals[signal].add(row["ref"])
        if row.get("ack") is False:
            signals["noack"].add(row["ref"])
        for source, target, label in (
            ("sourceversion", "projectionversion", "stale"),
            ("aggregateversion", "readversion", "stale"),
            ("writerversion", "replicaversion", "stale"),
        ):
            if (
                type(row.get(source)) is int
                and type(row.get(target)) is int
                and row[source] > row[target]
            ):
                signals[label].add(row["ref"])
        for expected, actual, label in (("expectedroundingmode", "roundingmode", "roundingdiff"),):
            if (
                _identifier(row.get(expected))
                and _identifier(row.get(actual))
                and str(row[expected]) != str(row[actual])
            ):
                signals[label].add(row["ref"])
        if row.get("timeout") is True:
            signals["timeout"].add(row["ref"])
        if _identifier(row.get("reversalof")) is not None:
            signals["reversed"].add(row["ref"])
        times = [
            _moment(row.get(k, row.get(k + "at"))) for k in ("created", "processed", "activefrom")
        ]
        if all(times) and len({t[0] for t in times}) == 1:
            a, b, c = (t[1] for t in times)
            if a < c <= b:
                signals["crossing"].add(row["ref"])
    relations.collect(events, signals, _moment)
    for rows in grouped.values():
        _attempt_signals(rows, signals)
    return {k: sorted(v) for k, v in sorted(signals.items())}


# Counter-signals lower priority, never eliminate a rival. Two posting IDs
# could be a debit and its reversal, and a final ACK may follow a failed one.
_COUNTERS = {
    "projection": ("postings", "single_post"),
    "posting_retry": ("acknowledged", "noack"),
    "dedup_key": ("samekey", "keys"),
    "dedup_race": ("keys", "samekey"),
    "outbox": ("published", "pending"),
}


def diagnose(q, events, guards=(), code=()):
    operation = _identifier(q.get("operation"))
    events = [
        row
        for row in events
        if operation is None
        or row.get("operation") is None
        or _identifier(row["operation"]) == operation
    ]
    signs = detect(events)
    goals = symptoms(q["quote"])
    hints = {k for k, p in _CLUES.items() if re.search(p, q["quote"], re.I)}
    # Clues change order only. A matching code symbol is not evidence of execution.
    if "duplicate" in goals and (
        {"attempts", "redelivery", "timeout"} & signs.keys() or "broker" in hints
    ):
        goals.add("delivery")
    if "order" in signs:
        goals.add("state")
    if "crossing" in signs:
        goals.add("boundary")
    if "redelivery" in signs:
        goals.add("delivery")
    candidates = list(contrasts.candidates(events, covers))
    # Do not recommend checking delivery downstream when all observed messages
    # are explicitly unsent and have zero send attempts. Reopen on new facts.
    messages = [r for r in events if _identifier(r.get("messageid")) is not None]
    unsent = bool(messages) and all(
        _status(r) == "unsent" and type(r.get("tries")) is int and r["tries"] == 0 for r in messages
    )

    for name, desc, check, fields, scope, signals in _RULES:
        matched = set(scope.split()) & goals
        clues = set(signals.split())
        observed = clues & signs.keys()
        if name == "consumer" and unsent and not observed:
            continue
        if not matched and not observed:
            continue
        if name == "double_request" and "redelivery" in signs and "requests" not in signs:
            matched.discard("delivery")
        if name == "routing" and observed == {"dispatch"}:
            desc = "Проверить соответствие маршрута исходному поручению"
        refs = sorted({ref for k in observed for ref in signs[k]})
        cost = max(1, 9 - 4 * len(observed) - len(hints & clues))
        if name in {"posting_retry", "double_request"} and not observed:
            cost += 6
        if name in {"projection", "reversal"} and not (observed or hints & clues):
            cost += 3
        contrary, support = _COUNTERS.get(name, (None, None))
        counter_refs = signs.get(contrary, []) if support not in signs else []
        if counter_refs:
            cost += 4
        candidates.append(
            dict(
                id=name,
                description=desc,
                check=check,
                fields=fields.split(),
                covers=sorted(matched),
                refs=refs,
                cost=cost,
                **(
                    {"counter_refs": counter_refs, "counter_signal": contrary}
                    if counter_refs
                    else {}
                ),
            )
        )
    for candidate in candidates:
        if candidate["id"] == "rounding" and "roundingdiff" in signs:
            for row in events:
                if witness := relations.rounding_witness(row):
                    candidate["arithmetic"] = witness
                    candidate["check"] = (
                        f"При округлении каждой позиции получается {witness['per_unit']}, "
                        f"при округлении итога {witness['at_end']}. "
                        f"Записано {witness['booked']}. Сверить порядок с условиями договора и кодом"
                    )
                    break
        if candidate["id"] == "routing" and "misrouted" in signs:
            candidate["check"] = (
                "Сравнить ожидаемый и фактический обработчики, правило выбора и переход в резервную ветку на SHA операции"
            )
    for g in guards:
        candidates.append(
            dict(
                id=g["id"],
                description="Проверить границу условия " + g["expression"][:160],
                check=f"Сравнить исходы вокруг границы в {g['path']}:{g['line']} на той же ревизии",
                fields=sorted(set(references(g["when"]))),
                covers=["boundary"] if "boundary" in goals else [],
                refs=[g["evidence"]],
                cost=4 if "boundary" in goals else 11,
            )
        )
    for row in code:
        if not row.get("git") or row["code"] or row["action"].get("action") != "read":
            continue
        for line in row["out"].splitlines():
            match = re.match(
                r"(.+?):(\d+):\s*(?:.*?\b)?(?:throw new |raise |return (?:Err\w*\.|Failure\.)|catch\s*\()([\w.]+)",
                line,
            )
            if not match:
                continue
            path, n, exc = match.groups()
            candidates.append(
                dict(
                    id="exception_" + digest([path, n, exc, row["version"]])[:12],
                    description=f"Ветка {exc} в {path}:{n}",
                    check=f"Проверить стек вызовов, причину {exc} и обработку исключения в этой попытке",
                    fields=["errorCode", "traceId"],
                    covers=["reject"] if "reject" in goals else [],
                    refs=[row["id"]],
                    cost=6 if "reject" in goals else 12,
                )
            )
    candidates = list({c["id"]: c for c in candidates}.values())
    candidates.sort(key=lambda c: (c["cost"], -len(c["covers"]), c["id"]))
    alternatives = [(c["id"], set(c["covers"]), c["cost"]) for c in candidates]
    explanation = covers(goals, alternatives)
    # A hypothesis is not eliminated solely on a symptom or an unverified hint.
    return dict(signals=signs, goals=sorted(goals), candidates=candidates, explanations=explanation)


def view(dossier, round_no):
    if not dossier:
        return {}
    candidates = dossier["candidates"]
    ids = {hid for group in dossier["explanations"]["sets"][:2] for hid in group["causes"]}
    leading = [row for row in candidates if row["id"] in ids]
    rest = [row for row in candidates if row["id"] not in ids]
    shift = round_no * 4 % len(rest) if rest else 0
    return dict(
        dossier, candidates=(leading + rest[shift:] + rest[:shift])[:10], total=len(candidates)
    )


GUIDANCE = """
diagnosis.candidates — предположения и проверки, refs — подсказки для чтения. Они не доказывают причину.
explanations.sets — сочетания причин, которые могли бы вместе объяснить симптомы. Проверь каждую часть.
Сначала установи первую точку расхождения с правилом. Сравни сильнейшую версию с альтернативой ДРУГОГО механизма.
Укажи что её опровергнет. Добавь свою версию из кода, даже если такого механизма нет в списке.
Если по данным версия не подходит, смени семейство. Разделяй попытки и SHA разных сервисов.
В составном условии branch возможны rival_branch, rival_branch_2 и далее по числу границ.\nИспользуй data_path для связанных идентификаторов и недостающих входов. Прежде чем просить данные у человека,
проверь путь получения через доступные инструменты. Не расходуй проверки на повтор прежнего результата.
Не придумывай факты и идентификаторы. Синтетические replay не подтверждают операцию.
"""

EXTENSION = """
При появлении другого механизма extension может дополнительно расширять domains, fields и constraints.
Оставь прежние прогнозы в их исходной редакции, для новой версии проведи новую проверку.
При нескольких попытках смотри active.attempts. Для общего решения верни decision с kind="attempts",
summary и attempts — массив полных решений incident или trace, с attempt, operation и отдельными доказательствами для КАЖДОЙ попытки.
Сопоставь результаты и исходные проводки. Повторная доставка сама по себе не доказывает двойное списание.
"""
