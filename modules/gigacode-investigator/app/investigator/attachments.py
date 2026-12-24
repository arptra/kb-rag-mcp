"""Explicit local incident records. Preserve the submitted version, not its original locator."""

import hashlib
import os
import re
import stat
from pathlib import Path

from .common import clean, write

MAX_COUNT = 16
MAX_BYTES = 2_000_000
MAX_TOTAL = 8_000_000
_TYPES = {".txt", ".md", ".log", ".json", ".jsonl", ".csv", ".xlsx"}
_PRIVATE = re.compile(
    r"credential|password|private[-_ ]?key|secret|id_(rsa|ed25519)|token\.json", re.I
)
_SECRET_FIELD = (
    r"(?:[\w-]{0,80}(?:password|passwd|secret|token)|api[-_]?key|authorization|"
    r"private[-_]?key|(?:set-)?cookie|pwd|pin|cvv2?|cvc2?|pan|card[-_]?number)"
)
_SECRET = re.compile(
    r"-----BEGIN [^-]*(?:PRIVATE KEY|PRIVATE KEY BLOCK)-----|"
    rf"(?<![\w-]){_SECRET_FIELD}[\"']?\s*[:=]|"
    r"\bBearer\s+\S+|\bBasic\s+[a-z0-9+/=]{8,}|(?:^|/)\.ssh/",
    re.I,
)
_CSV_SECRET = re.compile(
    rf"""(?:^|[,;\t])\s*["']?{_SECRET_FIELD}["']?\s*(?=$|[,;\t])""",
    re.I,
)


def _read(path, info=None):
    if any(ord(c) < 32 for c in str(path)) or re.match(r"^(?://|[a-zA-Z][\w+.-]*:)", str(path)):
        raise ValueError("ожидается локальный путь")
    path = Path(path).expanduser().absolute()
    suffix = path.suffix.lower()
    if suffix not in _TYPES or _PRIVATE.search(path.name):
        raise ValueError(
            "ожидается файл .txt, .md, .log, .json, .jsonl, .csv или .xlsx без секретов"
        )
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or (suffix == ".xlsx" and before.st_nlink != 1):
        raise ValueError("требуется обычный файл без символьных ссылок")
    resolved = path.resolve(strict=True)
    if (
        any(part.startswith(".") and part != ".." for part in (*path.parts, *resolved.parts))
        or resolved.parts[1] in {"proc", "dev", "sys", "etc"}
        or resolved.is_relative_to("/private/etc")
        or any(p.is_symlink() and str(p) not in {"/tmp", "/var"} for p in path.parents)
    ):
        raise ValueError("скрытые каталоги, системные файлы и ссылки не допускаются")
    if before.st_size > MAX_BYTES:
        raise ValueError("размер файла превышает 2 МБ")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(before, os.fstat(fd)):
            raise ValueError("файл изменён перед чтением")
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) != before.st_size or os.fstat(fd).st_mtime_ns != before.st_mtime_ns:
            raise ValueError("файл изменился во время чтения")
    if suffix == ".xlsx":
        from .workbook import convert

        if info is None:
            info = {}
        parsed = convert(raw, info)
        if re.fullmatch(r"attachment-[0-9]{1,18}\.xlsx", path.name, re.I):
            info["label"] = path.name
        suffix, text, size = _checked(".jsonl", parsed)
        return suffix, text, max(size, len(raw))
    return _checked(suffix, raw)


def _checked(suffix, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("размер файла превышает 2 МБ")
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or "\0" in text:
        raise ValueError("нужен непустой текст в UTF-8")
    if (
        _SECRET.search(text)
        or clean(text) != text
        or (suffix == ".csv" and _CSV_SECRET.search(text.lstrip().partition("\n")[0]))
    ):
        raise ValueError("удалите ключи, пароли, заголовки авторизации и управляющие символы")
    return suffix, text, len(raw)


def collect(paths, *, inline=(), automatic=(), workbooks=None, warnings=None):
    """Validate all records before creating the case. Never print their path or contents."""
    if len(paths) + len(inline) > MAX_COUNT:
        raise ValueError("Не более 16 вложений")
    snapshots = []
    total = 0
    for index, item in enumerate([*paths, *inline, *automatic], 1):
        auto = index > len(paths) + len(inline)
        info = {}
        try:
            if auto and len(snapshots) >= MAX_COUNT:
                raise ValueError("Не более 16 вложений")
            if index <= len(paths) or auto:
                suffix, text, size = _read(item, info)
            else:
                from .inline import checked

                suffix, text, size = checked(item)
            if total + size > MAX_TOTAL:
                raise ValueError("Общий размер вложений превышает 8 МБ")
        except (OSError, RuntimeError, UnicodeError):
            if auto and warnings is not None:
                warnings.append(f"Таблица {index} недоступна для чтения.")
                continue
            raise ValueError(f"Вложение {index} недоступно или не в UTF-8") from None
        except ValueError as exc:
            if auto and warnings is not None:
                warnings.append(f"Таблица {index} не подключена · {exc}")
                continue
            raise ValueError(f"Вложение {index} · {exc}") from None
        total += size
        if info and workbooks is not None:
            workbooks[len(snapshots)] = info
            if info["formulas"] and warnings is not None:
                warnings.append(
                    f"Таблица {index} · пропущено формульных ячеек {info['formulas']}. Формулы и их сохранённые результаты не использованы."
                )
        snapshots.append((suffix, text))
    return snapshots


def next_name(sources):
    index = 1
    while f"attachment-{index}" in sources:
        index += 1
    return f"attachment-{index}"


def save(case_path, cfg, snapshots, *, workbooks=None):
    if not snapshots:
        return
    cfg["data_mode"] = "production"
    folder = case_path / "attachments"
    folder.mkdir(mode=0o700)
    for index, (suffix, text) in enumerate(snapshots):
        name = next_name(cfg["sources"])
        if workbooks and index in workbooks:
            workbooks[index]["source"] = name
        path = folder / (name + suffix)
        write(path, text)
        cfg["sources"][name] = {
            "kind": "history_files",
            "role": "history",
            "attachment": True,
            "path": str(path),
            "version": hashlib.sha256(text.encode()).hexdigest(),
            # Several exports can be copies of the same upstream record.
            "origin": "operator-attachments",
        }
        if workbooks and index in workbooks:
            details = workbooks[index]
            details["version"] = cfg["sources"][name]["version"]
            cfg["sources"][name].update(
                input_format="xlsx",
                original_sha256=details.get("original_sha256"),
                sheet_columns={
                    str(sheet["sheet"]): {
                        item["field"]: col for col, item in sheet["columns"].items()
                    }
                    for sheet in details.get("sheets", [])
                },
            )
