"""Read a bounded, value-only OOXML workbook. No office automation or external requests."""

from __future__ import annotations

import hashlib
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
    "идентификаторпроводки": "postingId",
    "проводка": "postingId",
    "типпроводки": "postingType",
    "статуспроводки": "postingStatus",
    "сторно": "reversed",
    "признаксторно": "reversed",
    "исходнаяпроводка": "originalPostingId",
    "idисходнойпроводки": "originalPostingId",
    "сторнируемаяпроводка": "reversalOf",
    "idсторнируемойпроводки": "reversalOf",
    "видсобытия": "eventType",
    "типсобытия": "eventType",
    "типоперации": "operationType",
    "этап": "stage",
    "этапрасчета": "stage",
    "стадия": "stage",
    "ногапроводки": "leg",
    "нога": "leg",
    "сторона": "side",
    "направление": "direction",
    "единица": "unit",
    "единицаизмерения": "unit",
    "единицы": "unit",
    "счет": "account",
    "номерсчета": "accountNumber",
    "счетдебета": "debitAccount",
    "счеткредита": "creditAccount",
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
    "суммакоп": "amount",
    "суммавкопейках": "amount",
    "суммаплатежакоп": "amount",
    "датавалютирования": "valueDate",
    "кодвалюты": "currency",
    "валютаплатежа": "currency",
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
MAX_SHEETS = 64


class _Limit(ValueError):
    pass


def amount_text(value):
    """Only valid three-digit groups may be separated by spaces."""
    value = str(value).strip()
    if not re.fullmatch(
        r"[+-]?(?:\d{1,10}|\d{1,3}(?:[ \u00a0\u202f]\d{3}){1,3})(?:[,.]\d{1,4})?", value
    ):
        return ""
    return re.sub(r"\s", "", value).replace(",", ".")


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


def _records(sheet, ordinal, shared, styles, epoch, info, profile):
    from . import itinerary, local_history

    previous = 0
    headers = {}
    amount_unit = ""
    for row in sheet.findall("{*}sheetData/{*}row"):
        n = int(row.get("r", previous + 1))
        if not previous < n <= 1048576:
            raise ValueError
        previous = n
        if row.get("hidden") in ("1", "true"):
            profile["hidden_rows"] += 1
            continue
        values = {}
        last_col = 0
        for i, c in enumerate(row.findall("{*}c")):
            ref = c.get("r")
            if ref:
                match = re.fullmatch(r"([A-Z]{1,3})(\d+)", ref)
                if not match or int(match[2]) != n:
                    raise ValueError
                col = match[1]
                last_col = 0
                for ch in col:
                    last_col = 26 * last_col + ord(ch) - 64
            else:
                last_col += 1
                col = ""
                number = last_col
                while number:
                    number, r = divmod(number - 1, 26)
                    col = chr(65 + r) + col
            if last_col > 16384:
                raise ValueError
            if col in values or i >= 512:
                raise _Limit("Повтор адреса или более 512 ячеек в строке .xlsx")
            if c.find("{*}f") is not None:
                # Neither the expression nor its cached result attests to a source fact.
                info["formulas"] += 1
                cached = bool(c.findtext("{*}v", "").strip())
                profile["cached" if cached else "uncached"] += 1
                if len(profile["formula_cells"]) < 8:
                    profile["formula_cells"].append([col + str(n), cached])
                values[col] = ""
                continue
            val = _cell(c, shared, styles, epoch)
            info["expanded"] += len(val)
            if info["expanded"] > 8_000_000:
                raise _Limit("Объём значений .xlsx превышает 8 млн символов")
            val = val.strip()
            if len(val) > 32767 or attachments._SECRET.search(val):
                raise ValueError
            values[col] = val
        if not any(values.values()):
            profile["empty_rows"] += 1
            continue
        if not headers:
            labels = {k: _header(v) for k, v in values.items() if v}
            # A report title above the actual header is not a column.
            if not any(labels.values()) or (
                len(labels) == 1
                and not any(itinerary.field(v) in itinerary._KEYS for v in labels.values())
            ):
                profile["skipped_rows"] += 1
                continue
            names = set()
            for col, key in labels.items():
                name = itinerary.field(key)
                if not name or (local_history._PRIVATE.search(name) and name != "accountnumber"):
                    profile["skipped_columns"] += 1
                    continue
                if name in names or name in local_history._SKIP | {"workbooksheet", "workbookrow"}:
                    raise ValueError
                names.add(name)
                headers[col] = key
                title = values[col]
                if key == "amount":
                    if re.search(r"(?i)руб|₽", title):
                        amount_unit = "ruble"
                    elif re.search("(?i)коп", title):
                        amount_unit = "kopeck"
                profile["columns"][col] = dict(
                    field=key,
                    header=title if re.fullmatch(r"[a-zа-яёА-ЯA-Z №_.-]{1,64}", title) else key,
                )
            profile["header_row"] = n
            continue
        record = {key: values[col] for col, key in headers.items() if values.get(col)}
        profile["empty_cells"] += len(headers) - len(record)
        if amount_unit and "amount" in record:
            record["headerUnit"] = amount_unit
        for key, value in record.items():
            field = itinerary.field(key)
            if field == "amount":
                fmt = (
                    "не распознан"
                    if not amount_text(value)
                    else "запятая"
                    if "," in value
                    else "точка"
                    if "." in value
                    else "целое"
                )
                profile["amount_formats"][fmt] = profile["amount_formats"].get(fmt, 0) + 1
            if field.endswith("date") or field == "timestamp":
                fmt = (
                    "не распознан"
                    if not _date(value)
                    else "ISO"
                    if "-" in value[:10]
                    else "ДД.ММ.ГГГГ"
                    if "." in value[:10]
                    else "ДД/ММ/ГГГГ"
                )
                profile["date_formats"][fmt] = profile["date_formats"].get(fmt, 0) + 1
        if record:
            fields, _ = local_history._normalize(record)
            if fields:
                profile["records"] += 1
                profile["ignored_values"] += max(0, len(record) - len(fields))
                yield dict(fields, workbookSheet=ordinal, workbookRow=n)
                continue
        profile["skipped_rows"] += 1


def _read(book, info):
    items = book.infolist()
    names = {z.filename for z in items}
    if (
        len(items) > 256
        or sum(z.file_size for z in items) > 16_000_000
        or any(z.file_size > 8_000_000 for z in items)
    ):
        raise _Limit("Лимит .xlsx — 256 частей, 8 МБ на часть и 16 МБ после распаковки")
    if len(names) != len(items) or any(
        z.flag_bits & 1
        or z.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        or re.search(r"(?i)(?:^/|\\|(?:^|/)\.\./|\.bin$|externalLinks/|vbaProject)", z.filename)
        for z in items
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
        if ordinal > MAX_SHEETS:
            raise _Limit(f"Превышен лимит .xlsx · {MAX_SHEETS} листов")
        profile = dict(
            sheet=ordinal,
            columns={},
            header_row=0,
            records=0,
            hidden_rows=0,
            skipped_columns=0,
            skipped_rows=0,
            empty_rows=0,
            empty_cells=0,
            ignored_values=0,
            cached=0,
            uncached=0,
            formula_cells=[],
            amount_formats={},
            date_formats={},
        )
        info["sheets"].append(profile)
        if node.get("state", "visible") != "visible":
            profile["state"] = "hidden"
            continue
        rid = next((v for k, v in node.attrib.items() if k.endswith("}id")), None)
        target = rels.get(rid, "")
        if not re.fullmatch(r"xl/worksheets/[\w.-]+\.xml", target) or target in seen:
            raise ValueError
        seen.add(target)
        yield from _records(_xml(book, target), ordinal, shared, styles, epoch, info, profile)
        profile["state"] = (
            "partial"
            if any(
                profile[k]
                for k in (
                    "hidden_rows",
                    "skipped_rows",
                    "skipped_columns",
                    "ignored_values",
                    "cached",
                    "uncached",
                )
            )
            else "read"
            if profile["records"]
            else "empty"
        )


def convert(data: bytes, info: dict) -> bytes:
    """Emit a pinned JSONL snapshot with sheet and physical row coordinates."""
    output = io.BytesIO()
    info["formulas"] = 0
    info["expanded"] = 0
    info.update(format="xlsx", original_sha256=hashlib.sha256(data).hexdigest(), sheets=[])
    summary = _Summary()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            for row in _read(book, info):
                summary.add(row)
                output.write(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                )
                if output.tell() > attachments.MAX_BYTES:
                    raise _Limit("Снимок .xlsx больше допустимых 2 МБ")
    except _Limit:
        raise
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
    info["complete"] = all(s["state"] in ("read", "empty") for s in info["sheets"])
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
        amount = amount_text(fields.get("amount", ""))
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
        if info.get("version") and info.get("original_sha256"):
            state = "разобрано" if info["complete"] else "разобрано с пропусками"
            lines.append(
                f"  - Зарегистрировано XLSX · {state} · листов {len(info['sheets'])} · SHA-256 файла `{info['original_sha256']}`, снимка `{info['version']}`."
            )
        else:
            lines.append(
                "  - Старая выгрузка. Паспорт книги и исходные адреса колонок не сохранены."
            )
        for sheet in info.get("sheets", []):
            n = sheet["sheet"]
            if sheet["state"] == "hidden":
                lines.append(f"  - Лист {n} скрыт, пропущен.")
                continue
            labels = [f"{col}={value['header']}" for col, value in sheet["columns"].items()]
            lines.append(
                f"  - Лист {n}, строк данных {sheet['records']}, заголовки в строке {sheet['header_row']} · "
                + ", ".join(labels)
            )
            for field, title in (("amount_formats", "Суммы"), ("date_formats", "Даты")):
                if sheet[field]:
                    lines.append(
                        f"    - {title} · "
                        + ", ".join(f"{k} ({v})" for k, v in sheet[field].items())
                    )
            skipped = [
                f"{title} {sheet[field]}"
                for field, title in (
                    ("hidden_rows", "скрыто строк"),
                    ("skipped_rows", "без распознанных данных строк"),
                    ("skipped_columns", "приватных или неизвестных колонок"),
                    ("ignored_values", "неподдержанных значений"),
                    ("empty_rows", "пустых строк"),
                    ("empty_cells", "пустых или неизвестных ячеек"),
                )
                if sheet[field]
            ]
            if skipped:
                lines.append("    - Пропуски · " + ", ".join(skipped))
            if sheet["formula_cells"]:
                examples = ", ".join(
                    f"{cell} · " + ("кэш не проверен" if cached else "неизвестно")
                    for cell, cached in sheet["formula_cells"]
                )
                lines.append(
                    f"    - Формулы без кэша {sheet['uncached']} (значение неизвестно), с непроверенным кэшем {sheet['cached']}. Примеры · "
                    + examples
                )
        lines.extend("  - " + row for row in info["examples"])
    return [*lines, ""]
