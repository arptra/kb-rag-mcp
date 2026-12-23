"""Recognize copied incident records without treating surrounding prose as file directives."""

import csv
import json
import re

from . import attachments, itinerary, local_history, resolver

_TYPES = {".json", ".jsonl", ".csv", ".log"}
_LABEL = re.compile(
    r"(?i)(?:данные операции|(?:выгрузка|логи) (?:из|с) (?:прода|продакшена|продакшна|production))\s*:"
)
_FENCE = re.compile(r"[ \t]{0,3}(`{3,}|~{3,})([^\r\n]*)")
_SAMPLE = re.compile(
    r"(?i)\b(?:например|пример(?:ы|а|ом)?|образец|шаблон\w*|гипотеза|гипотетич\w*|"
    r"тестов\w*\s+(?:данн|лог|запис|выгруз|пример|операц|сценар)\w*|"
    r"моделир\w*|смоделир\w*|синтетич\w*|демо\w*|сымитир\w*|выдуман\w*|фиктив\w*|ненастоящ\w*|"
    r"не из прода|не реальные|допустим|предположим|example|sample|demo|fake|test|mock|template|synthetic)\b"
)
_NON_RECORD = {
    "sample",
    "example",
    "expected",
    "predictions",
    "hypothesis",
    "template",
    "simulated",
    "synthetic",
    "mock",
    "testdata",
    "istest",
    "isexample",
    "exampledata",
    "ismock",
    "isfixture",
    "issynthetic",
    "hypothetical",
    "prediction",
    "predicted",
    "expectedresult",
    "testcase",
    "fixture",
    "instructions",
    "instruction",
    "script",
    "prompt",
    "command",
}
_PREFIX = re.compile(
    r"(?:\[?\d{4}-\d\d-\d\d[T ][\d:.+Z-]+\]?\s*)?(?:\[?(?:INFO|ERROR|DEBUG|WARN|TRACE)\]?\s*)?"
)


def _log(line):
    """Recognize complete key=value lines, not code or prose mentioning a key."""
    line = _PREFIX.sub("", line.strip(), count=1)
    return bool(line and not resolver._PAIR.sub("", line).strip(" \t,;|") and resolver._plain(line))


def _records(suffix, text):
    if suffix == ".log" and any(
        line.strip() and not line.lstrip().startswith("{") and not _log(line)
        for line in text.splitlines()
    ):
        return
    for raw in local_history._parse(text, suffix):
        if attachments._SECRET.search(json.dumps(raw, ensure_ascii=False)):
            raise ValueError("Обнаружены чувствительные поля")
        row, ids = local_history._normalize(raw)
        synthetic = (
            any(itinerary.field(k) in _NON_RECORD for k in raw)
            or any(
                _SAMPLE.search(v.replace("_", " ")) or itinerary.field(v) == k
                for k, v in ids.items()
            )
            or any(isinstance(v, str) and _SAMPLE.fullmatch(v) for v in row.values())
        )
        yield ids if not synthetic and ids.keys() - {"attempt"} else None


def _inspect(item):
    if not isinstance(item, (list, tuple)) or len(item) != 2:
        raise ValueError("Неверный формат вставки")
    suffix, text = item
    if not isinstance(suffix, str) or suffix not in _TYPES or not isinstance(text, str):
        raise ValueError("Для вставки нужны JSON, JSONL, CSV или лог")
    try:
        snapshot = attachments._checked(suffix, text.encode())
        if r"\u" in text:
            # Check escaped JSON key names too, including keys outside a rows envelope.
            decoded = re.sub(r"\\u([a-fA-F0-9]{4})", lambda m: chr(int(m[1], 16)), text)
            if attachments._SECRET.search(decoded):
                raise ValueError("Удалите чувствительные поля из вставки")
    except UnicodeError:
        raise ValueError("Вставка должна быть в UTF-8") from None
    ids = None
    invalid = False
    try:
        for record in _records(suffix, snapshot[1]):
            if record is None:
                invalid = True
                continue
            if ids is None:
                ids = dict(record)
            else:
                ids = {k: v for k, v in ids.items() if record.get(k) == v}
    except (RecursionError, ValueError, csv.Error):
        raise ValueError(
            "Проверьте формат вставки, однозначность полей и отсутствие секретов"
        ) from None
    return snapshot, None if invalid else ids


def checked(item):
    snapshot, ids = _inspect(item)
    if ids is None:
        raise ValueError("Не найден однозначный идентификатор в записи")
    return snapshot


def hint(blocks):
    """Only a common, explicit navigation key. Never append this to the ticket quotation."""
    common = None
    for block in blocks:
        _, ids = _inspect(block)
        if not ids:
            return ""
        common = ids if common is None else {k: v for k, v in common.items() if ids.get(k) == v}
    if not common:
        return ""
    for key in (*local_history._ORDER, *sorted(common)):
        if key in {"attempt", "retryid"} or key not in common:
            continue
        token = key + "=" + common[key]
        if key == "operation" and "attempt" in common:
            pair = token + " attempt=" + common["attempt"]
            if itinerary.anchors({"quote": pair}).get("attempt") == common["attempt"]:
                token = pair
        if len(token) <= 240 and itinerary.anchors({"quote": token}).get(key) == common[key]:
            return token
    return ""


def _marked(lines, start):
    """End a labelled export at the first non-record line, retaining the ticket verbatim."""
    first = lines[start].strip()
    end = start
    if _log(first):
        while end < len(lines) and _log(lines[end]):
            end += 1
        return ".log", end
    if first.startswith(("{", "[")):
        while end < len(lines) and lines[end].lstrip().startswith(("{", "[")):
            depth = 0
            quoted = escape = False
            while end < len(lines):
                for char in lines[end]:
                    if escape:
                        escape = False
                    elif char == "\\" and quoted:
                        escape = True
                    elif char == '"':
                        quoted = not quoted
                    elif not quoted:
                        depth += int(char in "[{") - int(char in "}]")
                end += 1
                if depth <= 0:
                    break
            if end == len(lines) or depth:
                break
        suffix = (
            ".jsonl"
            if end > start + 1 and all(line.lstrip().startswith("{") for line in lines[start:end])
            else ".json"
        )
        return suffix, end
    delimiter = max((",", ";", "\t"), key=first.count)
    if delimiter in first and any(
        itinerary.field(k) in itinerary._KEYS for k in first.split(delimiter)
    ):
        reader = csv.reader(iter(lines[start:]), delimiter=delimiter, strict=True)
        try:
            header = next(reader)
            end = start + 1
            for values in reader:
                if not values or len(values) != len(header):
                    break
                # A trailing sentence with a comma is part of the complaint.
                if end > start + 1 and not any(
                    itinerary.field(key) in itinerary._KEYS - {"attempt"}
                    and resolver._identifier(value)
                    and value.isascii()
                    for key, value in zip(header, values)
                ):
                    break
                end = start + reader.line_num
        except csv.Error:
            raise ValueError("Проверьте границы строк CSV") from None
        return ".csv", end
    return "", start


def extract(text):
    """Remove only complete supported blocks. Preserve line endings everywhere else."""
    lines = text.splitlines(keepends=True)
    keep = []
    blocks = []
    i = last = total = 0
    while i < len(lines):
        start = i
        label = bool(_LABEL.fullmatch(lines[i].strip()))
        if label:
            start += 1
            while start < len(lines) and not lines[start].strip():
                start += 1
            if start == len(lines):
                break
        fence = _FENCE.fullmatch(lines[start].rstrip("\r\n"))
        if fence:
            mark, lang = fence.groups()
            close = re.compile(re.escape(mark[0]) + "{" + str(len(mark)) + ",}")
            end = next(
                (k for k in range(start + 1, len(lines)) if close.fullmatch(lines[k].strip())),
                len(lines),
            )
            if end == len(lines):
                if ("." + lang.strip().lower()) in _TYPES or label:
                    raise ValueError("Закройте блок вставленной выгрузки")
                break
            start += 1
            suffix = "." + lang.strip().lower()
            if label and not lang.strip() and start < end:
                suffix, _ = _marked(lines, start)
            after = end + 1
        elif label:
            suffix, end = _marked(lines, start)
            after = end
        else:
            i += 1
            continue
        if suffix in _TYPES and start < end:
            before = next((lines[k] for k in range(i - 1, last - 1, -1) if lines[k].strip()), "")
            following = next((lines[k] for k in range(after, len(lines)) if lines[k].strip()), "")
            item = (suffix, "".join(lines[start:end]))
            if _SAMPLE.search(before) or _SAMPLE.search(following):
                # Documentation placeholders need not be well-formed JSON. Keep them as prose
                # after applying the same secret check as to an actual upload.
                attachments._checked(suffix, item[1].encode())
                i = after
                continue
            snapshot, ids = _inspect(item)
            if ids is not None:
                total += snapshot[2]
                if len(blocks) >= attachments.MAX_COUNT or total > attachments.MAX_TOTAL:
                    raise ValueError("Превышено число или общий размер вложений")
                keep.extend(lines[last:i])
                blocks.append(item)
                last = after
        i = after
    keep.extend(lines[last:])
    result = "".join(keep)
    return ("Проверь приложенные записи" if blocks and not result.strip() else result), blocks
