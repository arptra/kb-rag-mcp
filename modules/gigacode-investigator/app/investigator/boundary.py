"""Keep production case identifiers local and the test harness structural."""

from __future__ import annotations

import csv
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote_plus

from . import stand

GUIDANCE = """
ПРИОРИТЕТНОЕ ПРАВИЛО ДЛЯ ВСЕХ РОЛЕЙ. Жалоба и вложения относятся к продакшену.
Все внешние инструменты обслуживают ТЕСТОВЫЙ контур, там заведомо нет этой операции.
Не ищи запись, логи, трассу, проводки, строки БД или outbox на стенде. Не предлагай
такие шаги, даже если они названы в тикете, старом плане или примере. Не передавай
идентификаторы клиента, кредита, операции, значения полей и текст жалобы в запросы.
Сначала сопоставь локальные вложения attachment-* по ключам. Для внешних проверок
используй термины БЗ, схемы таблиц, внешние ключи, связи сервисов и код на нужной версии.
Роль data изучает только структуру. Роль logs читает только локальные приложения.
Для воспроизведения подбери вымышленные реквизиты, граничные значения и контроль.
Успешный тест объясняет механизм. Событие у клиента устанавливается только по приложенной
записи той же операции и попытки. Пустая выдача стенда ничего не говорит о продакшене.
Если факта нет, укажи, какая строка локальной выгрузки и какие поля его проверят.
"""

# Classify labels before their values. Keep all occurrences, including ambiguous
# attempts and neighbours in attachments, even when none is a valid proof anchor.
_LABEL = (
    r"(?:loan|credit|contract|agreement|account|card|customer|client|borrower|payment|order|"
    r"transaction|posting|operation|op|trace|correlation|request|attempt|retry|event|message|"
    r"outbox|case|claim|ticket|reference|application|idempotency|session|person|user|deal|"
    r"rrn|pan|phone|email|uuid|iban|кредит[ау]?|договор(?:а|у|ом)?|заявк[аиу]|операци[яию]|"
    r"сч[её]т[ау]?|клиент[ау]?|плат[её]ж[ау]?|попытк[аиу]|заказ[ау]?|телефон[ау]?)"
    r"(?:[_ -]?(?:id|no|number|key|uuid|num|номер))?"
)
_VALUE = re.compile(
    r"""(?ix)(?<!\w)(""" + _LABEL + r""")(?!\w)["']?\s*(?:([№:=\#])\s*)?["']?([\w@./+-]{1,180})"""
)
_KEY = re.compile(r"(?i)(?:" + _LABEL + "|id)")
_PHONE = re.compile(r"(?<!\d)(?:[78][ ()\-.]*)?\(?\d{3}\)?[ -]*\d{3}[ -]*\d\d[ -]*\d\d(?!\d)")
_PERSON = re.compile(
    r"(?i)(?<!\w)(?:фио|full[ _]?name|клиент|за[её]мщик)\s*[:=]\s*([а-яёa-z-]+(?:[ \t]+[а-яёa-z-]+){0,2})"
)
_PRIVATE_FIELDS = {
    "phone",
    "phonenumber",
    "email",
    "fullname",
    "customername",
    "clientname",
    "accountref",
    "debitaccountref",
    "creditaccountref",
    "reversalof",
    "originalpostingid",
    "reversedpostingid",
}
_TOKEN = re.compile(r"[\w@./+-]+")
_STRONG = re.compile(
    r"(?i)(?<!\w)(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:prod|live|real)[_-][\w-]+|\d{7,})(?!\w)"
)
_TOPIC = re.compile(
    r"(?i)(?:кредит|подписк|договор|операци|плат[её]ж|списа|зачисл|перевод|сумм|погаш|гашени|распредел|долг|"
    r"досроч|просроч|остат|сч[её]т|процент|комисси|задолж|лимит|штраф|ставк|расч[её]т|"
    r"повтор|дубл|двойн|дважды|отмен|отказ|отклон|ошиб|проводк|возврат|сторн|"
    r"попытк|начисл|график|реструктуризац|обработ|погранич|идемпотент|"
    r"завис|событи|продукт|заявк|выдач|транзакц|статус|пени|рассроч)[а-яё]*|"
    r"(?:loan|credit|order|account|payment|contract|repayment|debit|charge|fee|balance|"
    r"interest|posting|overdue|limit|retry|duplicate|double|reject|timeout|idempoten|"
    r"outbox|event|status|schedule|revers|refund|ledger|amount|transaction|transfer)[a-z]*"
)
_SYMBOL = re.compile(
    r"[A-Za-z][A-Za-z_]*(?:Handler|Listener|Controller|Service|Processor|Repository|Consumer|"
    r"Validator|Calculator|Gateway|Mapper|Adapter|Facade|Command|Policy|Resolver|Exception|"
    r"Factory|Publisher|UseCase|Scheduler|Strategy|Event|Impl)|"
    r"[a-z]+(?:[-_][a-z]+){1,6}"
)
_SEARCH = {
    "query",
    "q",
    "question",
    "search",
    "text",
    "term",
    "keyword",
    "keywords",
    "searchtext",
    "searchquery",
}


def _fold(text):
    value = unquote_plus(str(text))
    if "%" in value:
        value = unquote_plus(value)
    return unicodedata.normalize("NFKC", value).casefold()


def _parts(text):
    yield text
    yield from re.split(r"[^a-zа-яё0-9]+", text)


def excluded(source):
    return (
        source["kind"] in {"lookup", "history_files"}
        and not source.get("attachment")
        or source.get("role") in {"history", "logs", "data", "database"}
        and source["kind"] not in {"mcp", "history_files"}
        or source["kind"] == "mcp"
        and source.get("role") == "history"
    )


class Scope:
    def __init__(self, case):
        self.ids = set()
        self.text = case.get("operator_prompt", "")
        for name in ("ticket.md", "input.txt"):
            file = case.path / name
            if file.is_file():
                self.text += "\n" + file.read_text(encoding="utf-8")
        self.remember(self.text)
        # A follow-up can introduce a previously unseen production identifier.
        # Protect it without treating a hint as a source of historical evidence.
        for item in case.get("code_requests", []):
            if item.get("epoch") == case.get("epoch"):
                self.remember(item["text"])
        for src in case.get("config")["sources"].values():
            if src.get("attachment") and src["kind"] == "history_files":
                self._attachment(src)

    def remember(self, text):
        # In "операции loanId=..." the first match consumes the next label.
        # Restart at the value to also capture the actual identifier.
        offset = 0
        while m := _VALUE.search(text, offset):
            offset = m.start(3)
            label, marker, value = m.groups()
            value = value.rstrip(".")
            if (
                not marker
                and value.isdecimal()
                and re.match(
                    r"(?i)\s*(?:руб\w*|₽|rub\b|usd\b|копе\w+|евро)", text[m.end() : m.end() + 24]
                )
            ):
                continue
            if (
                marker
                or any(c.isdigit() for c in value)
                or label.lower().endswith("id")
                or (label.lower().startswith("клиент") and value[:1].isupper())
            ):
                self.add(value)
        # An unlabelled reference in prose must not be replayed as a symbolic search.
        for m in re.finditer(r"(?<![\w-])(?:[A-Za-zА-Яа-я]{1,32}[-_])+\d[\w-]*(?!\w)", text):
            prefix = text[max(0, m.start() - 40) : m.start()]
            if not re.search(
                r"(?i)(?:regioncode|регион|productkey|продукт|index_id|documentid)\s*[:=]?\s*$",
                prefix,
            ):
                self.add(m.group())
        for matched in _PHONE.findall(text):
            digits = re.sub(r"\D", "", matched)[-10:]
            self.ids.update({digits, "7" + digits, "8" + digits})
        for name in _PERSON.findall(text):
            self.add(name)
            for part in name.split():
                self.add(part)
        for value in _STRONG.findall(text):
            self.add(value)

    def add(self, value):
        if type(value) not in (str, int):
            return
        token = _fold(value).strip()
        if token:
            self.ids.add(token)
            if any(c.isdigit() for c in token):
                compact = re.sub(r"[^a-zа-яё0-9]", "", token)
                if len(compact) >= 4:
                    self.ids.add(compact)
            self.ids.update(x for x in _parts(token) if len(x) >= 5 and any(c.isdigit() for c in x))

    def _attachment(self, source):
        from .itinerary import _KEYS, field
        from .local_history import _parse, snapshot_bytes

        path = Path(source["path"])
        try:
            text = snapshot_bytes(source).decode("utf-8-sig")
            self.remember(text)
            for record in _parse(text, path.suffix):
                if isinstance(record, dict):
                    for key, value in record.items():
                        if (
                            field(key) in _KEYS | _PRIVATE_FIELDS
                            or _KEY.fullmatch(str(key))
                            or str(key).lower().endswith(("_id", "uuid"))
                        ):
                            self.add(value)
                            if field(key) in {
                                "fullname",
                                "customername",
                                "clientname",
                            } and isinstance(value, str):
                                for part in value.split():
                                    self.add(part)
        except (ValueError, OSError, csv.Error, RecursionError):
            # local_history.lookup will issue a receipt for unreadable snapshots.
            return

    def contains(self, obj):
        if isinstance(obj, dict):
            return any(self.contains(k) or self.contains(v) for k, v in obj.items())
        if isinstance(obj, (tuple, list)):
            return any(self.contains(v) for v in obj)
        text = _fold(obj)
        if any(re.sub(r"\D", "", phone)[-10:] in self.ids for phone in _PHONE.findall(text)):
            return True
        if text in self.ids:
            return True
        for match in _TOKEN.findall(text):
            token = match.strip("./+-")
            if any(c.isdigit() for c in token) and re.sub(r"[^a-zа-яё0-9]", "", token) in self.ids:
                return True
            if token in self.ids or any(
                piece in self.ids and len(piece) >= 4 for piece in _parts(token)
            ):
                return True
            if any(x in self.ids and len(x) >= 4 for x in re.split(r"[./@]", token)):
                return True
        return False

    def topic(self, text):
        words = re.findall(r"(?<![\w-])[^\W\d_][\w-]{2,72}(?![\w-])", text)
        safe = [
            word
            for word in words
            if (_TOPIC.fullmatch(word) or _SYMBOL.fullmatch(word))
            and not self.contains(word)
            and not any(ch.isdigit() for ch in word)
        ]
        return " ".join(dict.fromkeys(safe[:12]))[:230]

    def initial(self, query):
        return self.topic(query) or self.topic(self.text) or "кредитные операции"

    def allowed(self, source, job, spec=None):
        if excluded(source) or not stand.permitted(source, job, spec):
            return False
        kind, act = source["kind"], job["action"]
        if kind == "history_files":
            return source.get("attachment") is True
        if act in ("discover", "describe", "clone"):
            return True
        if act == "test":
            return not self.contains([job.get("input", {}), job.get("files", [])])
        args = (
            job.get("arguments", {})
            if act == "call"
            else {"query": job.get("query", job.get("path", ""))}
        )
        if self.contains(args):
            return False
        if kind in {"kb_http", "graph_http", "mcp"}:
            if act == "call" and job == stand.catalog_job(source, job.get("tool"), spec):
                return True
            for k, v in args.items():
                if (
                    isinstance(v, str)
                    and _STRONG.search(_fold(v))
                    and not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", v)
                ):
                    return False
                if k.casefold().replace("_", "") in _SEARCH and isinstance(v, str):
                    decoded = _fold(v)
                    if any(marker for _, marker, _ in _VALUE.findall(decoded)):
                        return False
                    if re.search(
                        r"(?i)\b(?:клиент[ау]?|паспорт\w*|телефон\w*|фио|rrn)\b|(?:^|[\s:])\d{3,}",
                        decoded,
                    ):
                        return False
                    if decoded in {
                        "traceid",
                        "operationid",
                        "attemptid",
                        "loanid",
                        "clientid",
                        "customerid",
                    }:
                        return False
        return True


def legacy(source, raw):
    """Expand explicit bindings before validating the real tool contract."""
    if not source.get("tool") or raw.get("action") not in {"read", "search"}:
        return raw
    read = raw["action"] == "read"
    if read and not source.get("read_tool"):
        return raw
    args = dict(source.get("read_arguments" if read else "arguments", {}))
    field = source.get("read_field", "document_id") if read else source.get("query_field", "query")
    args[field] = raw.get("path" if read else "query", "")
    return dict(raw, action="call", tool=source["read_tool" if read else "tool"], arguments=args)


def gap(q, has_attachments):
    value = q.get("missing", "")
    if not value or re.search(
        r"(?i)стенд|тестов\w* (?:баз|лог|данн|сред|контур)|ищи|mcp|(?:поиск|провер|запрос|най[тд]|получ|прочит)\w* .{0,35}(?:лог|бд|истори|аудит|трасс|outbox)|^логи?\b",
        value,
    ):
        value = (
            "связь результата с версией обработчика. Сопоставьте operationId, attemptId и SHA в одной записи"
            if q.get("flow", {}).get("records")
            else "строка операции с идентификатором, номером попытки, результатом и SHA обработчика"
        )
    if re.search(
        r"(?i)операци|истори|operationid|попытк|событи|строк|лог[аи]?\b|выписк|аудит|трасс|проводк|договор|идентификатор|факт|outbox|reversal|idempoten",
        value,
    ):
        prefix = (
            "В приложенных материалах не подтверждено"
            if has_attachments
            else "Нужна локальная выгрузка из продакшена (--evidence)"
        )
        return f"{prefix} · {value}"
    return value
