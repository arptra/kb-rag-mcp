"""Read a bounded, value-only OOXML workbook. No office automation or external requests."""

from __future__ import annotations

import io
import json
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import attachments

# Ambiguous labels such as «Кредит» are not identities. A contract is also not an operation.
_HEADERS = {
    "операция": "operation",
    "номероперации": "operation",
    "idоперации": "operation",
    "идентификатороперации": "operation",
    "операцияid": "operation",
    "попытка": "attempt",
    "номерпопытки": "attempt",
    "idпопытки": "attempt",
    "номердоговора": "contractNumber",
    "договорномер": "contractNumber",
    "договор": "contractNumber",
    "idдоговора": "contractId",
    "идентификатордоговора": "contractId",
    "номеркредита": "loanNumber",
    "кредитномер": "loanNumber",
    "кредитныйдоговор": "contractNumber",
    "idкредита": "loanId",
    "кредитid": "loanId",
    "идентификаторкредита": "loanId",
    "idплатежа": "paymentId",
    "номерплатежа": "paymentId",
    "идентификаторплатежа": "paymentId",
    "idпроводки": "postingId",
    "номерпроводки": "postingId",
    "idтранзакции": "transactionId",
    "идентификатортранзакции": "transactionId",
    "idсобытия": "eventId",
    "статус": "status",
    "состояние": "status",
    "статусоперации": "status",
    "статусплатежа": "status",
    "результат": "result",
    "кодошибки": "errorCode",
    "сервис": "service",
    "сумма": "amount",
    "суммаплатежа": "amount",
    "суммаоперации": "amount",
    "суммаруб": "amount",
    "суммаплатежаруб": "amount",
    "суммаврублях": "amount",
    "дата": "date",
    "датаплатежа": "paymentDate",
    "датаоперации": "operationDate",
    "датапроводки": "postingDate",
    "датапогашения": "repaymentDate",
    "время": "time",
    "датаивремя": "timestamp",
    "видзадолженности": "debtType",
    "типзадолженности": "debtType",
    "кредит": "credit",
    "дебет": "debit",
    "долг": "debt",
    "задолженность": "debt",
    "остаток": "balance",
    "валюта": "currency",
    "проценты": "interest",
    "основнойдолг": "principal",
}
_SECRET = re.compile(r"(?i)парол|секрет|апиключ|токен|номеркарт|пинкод|^пин$|паспорт")
_PERSONAL = re.compile(
    r"(?i)name|phone|address|email|passport|birth|customer|borrower|client|person|"
    r"card|holder|surname|patronymic|comment|note|description|login|contact|ssn"
)
_NUMBER = re.compile(r"[-+]?\d{1,36}(?:\.\d{0,24})?(?:[eE][-+]?\d{1,2})?")
_BAD = "Нужна обычная .xlsx с заголовками, без паролей, внешних связей и макросов"


def _xml(book, name):
    raw = book.read(name)
    if (
        b"<!DOCTYPE" in raw.upper()
        or b"<!ENTITY" in raw.upper()
        or b"\0" in raw
        or raw.count(b"<") > 480_000
    ):
        raise ValueError
    return ET.fromstring(raw.decode("utf-8-sig"))


def _content(node):
    # Do not concatenate phonetic annotations or other metadata with visible text.
    return "".join(t.text or "" for t in node.findall("{*}t") + node.findall("{*}r/{*}t"))


def _header(value):
    label = re.sub(r"[^a-zа-я0-9]", "", value.lower().replace("ё", "е").replace("№", "номер"))
    if _SECRET.search(label) or attachments._CSV_SECRET.fullmatch(label):
        raise ValueError
    if label in _HEADERS:
        return _HEADERS[label]
    if _PERSONAL.search(label) and label not in ("servicename", "applicationname"):
        return ""
    name = re.sub(r"\s+", "_", value.strip())
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name):
        return name
    return ""


def _styles(book):
    if "xl/styles.xml" not in book.namelist():
        return []
    styles = _xml(book, "xl/styles.xml")
    custom = {
        f.get("numFmtId"): f.get("formatCode", "") for f in styles.findall("{*}numFmts/{*}numFmt")
    }
    values = []
    for xf in styles.findall("{*}cellXfs/{*}xf"):
        fmt = xf.get("numFmtId", "0")
        pattern = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", custom.get(fmt, ""))
        if 14 <= int(fmt) <= 22 or re.search(r"(?i)yy|dd|hh|ss", pattern):
            values.append("date")
        elif re.fullmatch("0{2,24}", pattern):
            values.append(len(pattern))
        else:
            values.append(None)
    return values


def _cell(c, shared, styles, epoch):
    kind = c.get("t", "n")
    raw = c.findtext("{*}v", "")
    if kind == "inlineStr" and (inline := c.find("{*}is")) is not None:
        return _content(inline)
    if not raw:
        return ""
    if kind == "s" and raw.isdecimal():
        return shared[int(raw)]
    if kind in ("str", "d"):
        return raw
    if kind == "b" and raw in {"0", "1"}:
        return "true" if raw == "1" else "false"
    if kind != "n" or not _NUMBER.fullmatch(raw):
        raise ValueError
    number = Decimal(raw)
    if not c.get("s", "0").isdecimal():
        raise ValueError
    style = styles[int(c.get("s", "0"))] if styles else None
    if style == "date":
        if not 0 <= number < 3000000 or (not epoch and int(number) == 60):
            raise ValueError
        base = datetime(1904, 1, 1) if epoch else datetime(1899, 12, 31)
        stamp = base + timedelta(
            milliseconds=round(number * 86400000), days=-int(not epoch and number >= 61)
        )
        return (
            stamp.isoformat() if stamp.time() != datetime.min.time() else stamp.date().isoformat()
        )
    if number == int(number):
        return str(int(number)).zfill(style or 0)
    return format(number, "f")


def _records(sheet, ordinal, shared, styles, epoch, info):
    from . import itinerary, local_history

    previous = 0
    headers = {}
    for row in sheet.findall("{*}sheetData/{*}row"):
        n = int(row.get("r", previous + 1))
        if not previous < n <= 1048576:
            raise ValueError
        previous = n
        if row.get("hidden") in ("1", "true"):
            continue
        values = {}
        for i, c in enumerate(row.findall("{*}c")):
            ref = c.get("r")
            if ref:
                match = re.fullmatch(r"([A-Z]{1,3})(\d+)", ref)
                if not match or int(match[2]) != n:
                    raise ValueError
                col = match[1]
            else:
                col = str(i)
            if col in values or i >= 512:
                raise ValueError
            if c.find("{*}f") is not None:
                # Neither the expression nor its cached result attests to a source fact.
                info["formulas"] += 1
                values[col] = ""
                continue
            val = _cell(c, shared, styles, epoch)
            info["expanded"] += len(val)
            if info["expanded"] > 8_000_000:
                raise ValueError
            val = val.strip()
            if len(val) > 32767 or attachments._SECRET.search(val):
                raise ValueError
            values[col] = val
        if not any(values.values()):
            continue
        if not headers:
            labels = {k: _header(v) for k, v in values.items() if v}
            # A report title above the actual header is not a column.
            if not any(labels.values()) or (
                len(labels) == 1
                and not any(itinerary.field(v) in itinerary._KEYS for v in labels.values())
            ):
                continue
            names = set()
            for col, key in labels.items():
                name = itinerary.field(key)
                if not name or local_history._PRIVATE.search(name):
                    continue
                if name in names or name in local_history._SKIP | {"workbooksheet", "workbookrow"}:
                    raise ValueError
                names.add(name)
                headers[col] = key
            continue
        record = {key: values[col] for col, key in headers.items() if values.get(col)}
        if record:
            fields, _ = local_history._normalize(record)
            if fields:
                yield dict(fields, workbookSheet=ordinal, workbookRow=n)


def _read(book, info):
    items = book.infolist()
    names = {z.filename for z in items}
    if (
        len(items) > 256
        or len(names) != len(items)
        or sum(z.file_size for z in items) > 16_000_000
        or any(
            z.file_size > 8_000_000
            or z.flag_bits & 1
            or z.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or re.search(r"(?i)(?:^/|\\|(?:^|/)\.\./|\.bin$|externalLinks/|vbaProject)", z.filename)
            for z in items
        )
    ):
        raise ValueError
    workbook = _xml(book, "xl/workbook.xml")
    props = workbook.find("{*}workbookPr")
    epoch = props is not None and props.get("date1904") in {"1", "true"}
    rels = {}
    for rel in _xml(book, "xl/_rels/workbook.xml.rels"):
        if rel.get("TargetMode") == "External":
            raise ValueError
        target = rel.get("Target", "")
        if target.startswith("/xl/"):
            target = target[1:]
        else:
            target = posixpath.join("xl", target)
        if rel.get("Id") in rels:
            raise ValueError
        rels[rel.get("Id")] = target
    shared = []
    if "xl/sharedStrings.xml" in names:
        shared = [_content(si) for si in _xml(book, "xl/sharedStrings.xml").findall("{*}si")]
    styles = _styles(book)
    seen = set()
    for ordinal, node in enumerate(workbook.findall("{*}sheets/{*}sheet"), 1):
        if node.get("state", "visible") != "visible":
            continue
        rid = next((v for k, v in node.attrib.items() if k.endswith("}id")), None)
        target = rels.get(rid, "")
        if not re.fullmatch(r"xl/worksheets/[\w.-]+\.xml", target) or target in seen:
            raise ValueError
        seen.add(target)
        yield from _records(_xml(book, target), ordinal, shared, styles, epoch, info)


def convert(data: bytes, info: dict) -> bytes:
    """Emit a pinned JSONL snapshot with sheet and physical row coordinates."""
    output = io.BytesIO()
    info["formulas"] = 0
    info["expanded"] = 0
    summary = _Summary()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            for row in _read(book, info):
                summary.add(row)
                output.write(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                )
                if output.tell() > attachments.MAX_BYTES:
                    raise ValueError
    except (
        ValueError,
        KeyError,
        IndexError,
        OverflowError,
        InvalidOperation,
        UnicodeError,
        ET.ParseError,
        zipfile.BadZipFile,
        RuntimeError,
        OSError,
        zlib.error,
    ):
        raise ValueError(_BAD) from None
    if not output.tell():
        raise ValueError("В .xlsx не найдены строки под поддерживаемыми заголовками")
    del info["expanded"]
    info.update(summary.result())
    return output.getvalue()


# Summary values are closed categories or strictly parsed numbers and dates.
# A free-form cell (including a formula or a customer name) never reaches the report.
_DEBT = {
    "основной долг": "основной долг",
    "тело кредита": "основной долг",
    "осн. долг": "основной долг",
    "од": "основной долг",
    "principal": "основной долг",
    "проценты": "проценты",
    "interest": "проценты",
    "просроченный основной долг": "просроченный основной долг",
    "просроченные проценты": "просроченные проценты",
    "срочные проценты": "срочные проценты",
    "просроченная задолженность": "просроченная задолженность",
    "начисленные проценты": "начисленные проценты",
    "проценты за пользование кредитом": "проценты за пользование кредитом",
    "неустойка": "неустойка",
    "пеня": "пени",
    "пени": "пени",
    "штраф": "штраф",
    "комиссия": "комиссия",
    "penalty": "неустойка",
    "fee": "комиссия",
    "неустойка по основному долгу": "неустойка по основному долгу",
    "неустойка по процентам": "неустойка по процентам",
}


def _date(raw):
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date().isoformat()
        except ValueError:
            continue
    return ""


class _Summary:
    def __init__(self):
        self.count = 0
        self.sheets = set()
        self.debts = {}
        self.examples = []
        self.dates = []
        self.amounts = []

    def add(self, row):
        self.count += 1
        self.sheets.add(row["workbookSheet"])
        fields = {k.lower().replace("_", ""): str(v).strip() for k, v in row.items()}
        date = _date(
            next(
                (
                    fields[k]
                    for k in ("paymentdate", "postingdate", "operationdate", "date", "timestamp")
                    if k in fields
                ),
                "",
            )
        )
        value = fields.get("amount", "").replace(" ", "").replace("\u00a0", "").replace(",", ".")
        amount = value if re.fullmatch(r"[+-]?\d{1,10}(?:\.\d{1,4})?", value) else ""
        debt = _DEBT.get(fields.get("debttype", "").casefold(), "")
        if debt:
            self.debts[debt] = self.debts.get(debt, 0) + 1
        if amount:
            self.amounts.append(Decimal(amount))
        if date:
            self.dates.append(date)
        facts = [s for s in (date, debt, "сумма " + amount if amount else "") if s]
        if facts and len(self.examples) < 4:
            self.examples.append(
                f"лист {row['workbookSheet']}, строка {row['workbookRow']} · " + " · ".join(facts)
            )

    def result(self):
        details = [f"Листов с данными {len(self.sheets)}, строк {self.count}."]
        if self.dates:
            details.append(f"Даты от {min(self.dates)} до {max(self.dates)}.")
        if self.amounts:
            details.append(f"Суммы от {min(self.amounts)} до {max(self.amounts)}.")
        if self.debts:
            details.append(
                "Виды задолженности · "
                + ", ".join(f"{k} ({n})" for k, n in self.debts.items())
                + "."
            )
        return {"records": self.count, "summary": " ".join(details), "examples": self.examples}


def report(summaries):
    if not summaries:
        return []
    lines = [
        "",
        "### Содержимое таблиц Excel",
        "",
        "Сводка по загруженным строкам. Примеры без сопоставления по идентификатору не подтверждают события конкретной операции.",
        "",
    ]
    for info in summaries:
        label = info.get("label")
        source = info["source"]
        lines.append(f"- {source}" + (f" ({label})" if label else "") + " · " + info["summary"])
        lines.extend("  - " + row for row in info["examples"])
    return [*lines, ""]
