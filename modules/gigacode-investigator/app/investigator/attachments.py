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
_TYPES = {".txt", ".md", ".log", ".json", ".jsonl", ".csv"}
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


def _read(path):
    if any(ord(c) < 32 for c in str(path)) or re.match(r"^(?://|[a-zA-Z][\w+.-]*:)", str(path)):
        raise ValueError("ожидается локальный путь")
    path = Path(path).expanduser().absolute()
    suffix = path.suffix.lower()
    if suffix not in _TYPES or _PRIVATE.search(path.name):
        raise ValueError("ожидается файл .txt, .md, .log, .json, .jsonl или .csv без секретов")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("требуется обычный файл без символьных ссылок")
    resolved = path.resolve(strict=True)
    if (
        any(part.startswith(".") and part != ".." for part in (*path.parts, *resolved.parts))
        or resolved.parts[1] in {"proc", "dev", "sys", "etc"}
        or resolved.is_relative_to("/private/etc")
        or any(p.is_symlink() and str(p) not in {"/tmp", "/var"} for p in path.parents)
    ):
        raise ValueError("скрытые каталоги, системные файлы и ссылки не допускаются")
    if info.st_size > MAX_BYTES:
        raise ValueError("размер файла превышает 2 МБ")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError("файл изменён перед чтением")
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) != info.st_size or os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
            raise ValueError("файл изменился во время чтения")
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


def collect(paths, *, inline=()):
    """Validate all records before creating the case. Never print their path or contents."""
    if len(paths) + len(inline) > MAX_COUNT:
        raise ValueError("Не более 16 вложений")
    snapshots = []
    total = 0
    for index, item in enumerate([*paths, *inline], 1):
        try:
            if index <= len(paths):
                suffix, text, size = _read(item)
            else:
                from .inline import checked

                suffix, text, size = checked(item)
        except (OSError, RuntimeError, UnicodeError):
            raise ValueError(f"Вложение {index} недоступно или не в UTF-8") from None
        except ValueError as exc:
            raise ValueError(f"Вложение {index} · {exc}") from None
        total += size
        if total > MAX_TOTAL:
            raise ValueError("Общий размер вложений превышает 8 МБ")
        snapshots.append((suffix, text))
    return snapshots


def next_name(sources):
    index = 1
    while f"attachment-{index}" in sources:
        index += 1
    return f"attachment-{index}"


def save(case_path, cfg, snapshots):
    if not snapshots:
        return
    cfg["data_mode"] = "production"
    folder = case_path / "attachments"
    folder.mkdir(mode=0o700)
    for suffix, text in snapshots:
        name = next_name(cfg["sources"])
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
