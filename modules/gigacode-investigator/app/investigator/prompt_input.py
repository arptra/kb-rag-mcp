"""Parse the single literal argument from /investigate without a second shell pass."""

import re
from pathlib import Path

from .common import clean

_DIRECTIVE = re.compile(r"--(ticket|repo|ssh-key|evidence)(?:=|[ \t]+)")
_PATH = re.compile(r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|([^\s"']+))(?=\s|$)""")
_KEY = re.compile(r"(?i)-----BEGIN [^-]*PRIVATE KEY-----|(?:^|\s)--ssh-key\b|(?:^|[\s/])\.ssh/")
_TICKETS = {".md", ".txt", ".html", ".log"}


def _local(value):
    if "://" in value or value.startswith("//") or len(value) > 4096:
        raise ValueError("Нужен локальный путь")
    try:
        return Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError("Проверьте локальный путь") from exc


def _ticket(value):
    path = _local(value)
    if (
        path.suffix.lower() not in _TICKETS
        or path.is_symlink()
        or any(p in {".ssh", ".git", ".aws"} for p in path.resolve().parts)
        or not path.is_file()
    ):
        raise ValueError("Укажите обычный файл тикета .md, .txt, .html или .log")
    return path


def _path(text):
    match = _PATH.match(text)
    if not match:
        raise ValueError("Ожидается путь. Путь с пробелами заключите в кавычки")
    return next(v for v in match.groups() if v is not None), text[match.end() :].lstrip()


def hint_text(value):
    if _KEY.search(value):
        raise ValueError("Путь к ключу укажите в начале через --ssh-key PATH. Не вставляйте ключ")
    hint = clean(value).strip()
    if len(hint.encode()) > 32_000:
        raise ValueError("Подсказка длиннее 32 КБ")
    return hint


# Only complete, labelled clauses can authorize a local read. Keep quoted prose
# together, including multiline SQL literals. Quotes around the *path* are fine.
_CLAUSES = re.compile(
    r"""(?ms)^[ \t]*(?:```|~~~).*?(?:^[ \t]*(?:```|~~~)[^\n]*|\Z)|"""
    r"""/\*.*?(?:\*/|\Z)|<!--.*?(?:-->|\Z)|"""
    r"""(?<!\w)(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|«[^»]*(?:»|\Z)|“[^”]*(?:”|\Z))|"""
    r"""`[^`\n]*`|(?P<end>[.,!?](?=\s|$)|\n|\Z)"""
)
_CODE = re.compile(
    r"(?i)^(?: {4}|\t)|^\s*(?:>|#|--|//|/\*|\*)|[`$|<>;{}\\]|"
    r"\b(?:sql|select|insert|update|delete|with|from|where|join|exec|echo|cat|curl|bash|sh)\b"
)
_MENTION = re.compile(
    r"(?ix)(?:(?:расследуй|разбери|изучи|проверь|посмотри|проанализируй|прочитай|"
    r"прилагаю|прикладываю|приложил[аи]?|возьми)\s+)?"
    r"(?:(?P<ticket>жалоб[ау]|тикет[а]?|обращение)(?:\s+клиента)?|"
    r"(?P<evidence>выгрузк[аиу]|логи\s+сервиса|лог[и]?|журнал|аудит|дамп|экспорт|выписк[ау])"
    r"(?:\s+(?:из|с)\s+(?:прода|продакшена|production|продакшна|бд|базы))?|"
    r"(?P<repo>код|исходники|репо|репозиторий|локальный\s+репозиторий))"
    r"(?=\s|:)(?:\s+(?:в|из|по))?(?:\s+(?:файл(?:а|е)?|папке|каталоге|репозитории))?\s*:?\s*(?P<target>.+)"
)
_LABEL = {"ticket": "тикет", "evidence": "выгрузку", "repo": "репозиторий"}


def _mention(clause):
    match = _MENTION.fullmatch(clause.strip())
    if not match:
        return None
    target = match["target"].strip()
    marked = target.startswith("@")
    target = target.removeprefix("@")
    if len(target) >= 2 and target[0] + target[-1] in ('""', "''", "«»", "“”"):
        target = target[1:-1].removeprefix("@")
    elif re.search(r"""["'«»“”]""", target):
        return None
    elif re.search(r"\s", target):
        # Resolve one unquoted filename with spaces only when the entire clause is a path.
        if (
            not (marked or target.startswith("./"))
            or not re.fullmatch(r"[\w .()/\-]+\.(?:csv|jsonl?|log|txt|md|html)", target, re.I)
            or re.search(r"\.\w+\s", target)
        ):
            return None
    kind = next(k for k in _LABEL if match[k])
    if not marked and not target.startswith((".", "/", "~")):
        if kind == "repo":
            if not re.fullmatch(r"[\w-]{1,120}", target):
                return None
            try:
                if not Path(target).is_symlink() and not Path(target).is_dir():
                    return None
            except OSError:
                return None
        elif not re.fullmatch(r"[\w .-]+\.[a-zA-Z0-9]{1,8}", target):
            return None
    return kind, target


def _within_workspace(kind, target):
    value = Path(target)
    root = Path.cwd()
    if (
        not value.parts
        or value.is_absolute()
        or target.startswith("~")
        or len(target) > 1024
        or any(p.startswith(".") or not re.fullmatch(r"[\w .()\-]+", p) for p in value.parts)
    ):
        raise ValueError
    path = root
    for part in value.parts:
        path /= part
        if path.is_symlink():
            raise ValueError
    if not path.resolve(strict=True).is_relative_to(root):
        raise ValueError
    if kind == "repo":
        git = path / ".git"
        if git.is_symlink() or not git.is_dir():
            raise ValueError
    elif not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError
    elif kind == "ticket":
        if path.suffix.lower() not in _TICKETS or path.stat().st_size > 500_000:
            raise ValueError
        if not path.read_text(encoding="utf-8-sig").strip():
            raise ValueError
    return path


_XLSX = re.compile(
    r"""(?ix)(?:^|(?<=[\s(\[,:!?^&]))@?(?P<file>"""
    r"""["«“'][\w .()/\-]{1,600}\.xlsx["»”']|"""
    r"""(?:\./)?[\w-][\w./-]{0,599}\.xlsx)(?=$|\.(?:\s|$)|[\s),!?\]&])"""
)
_SKIP_XLSX = re.compile(
    r"(?i)\b(?:не\s+(?:(?:нужно|надо)\s+)?(?:чита|смотр|откры|обрабат|подключ|использ|бери|загру|брать|сверя)\w*|"
    r"пример\w*|шаблон\w*|демо|образец|example|sample|mock)\b"
)


def workbook_mentions(text, *, ticket=None, known=(), warnings):
    """Resolve only explicitly named local exports. No recursive search or forwarded paths."""
    if ".xlsx" not in text.lower():
        return text, []
    from . import attachments

    root = Path.cwd()
    parent = Path(ticket).absolute().parent if ticket else root
    bases = list(dict.fromkeys([parent, parent / "attachments", root, root / "attachments"]))
    found = []
    seen = {Path(p).expanduser().absolute() for p in known}

    def prose(m):
        token = m[0]
        if m["end"] is not None or _XLSX.fullmatch(token):
            return token
        # Match offsets in the original submission, including across quoted lines.
        return re.sub(r"[^\n]", " ", token)

    masked = _CLAUSES.sub(prose, text)
    offset = 0
    old = 0
    kept = []
    attempted = set()
    for line in masked.splitlines(keepends=True):
        if not _CODE.search(line) and not _SKIP_XLSX.search(line) and "://" not in line:
            for m in _XLSX.finditer(line):
                name = m["file"].strip('"«»“”' + "'")
                if m[0][0] in "\"«“'" and not line[: m.start()].strip():
                    continue
                kept.extend((text[old : offset + m.start()], "[таблица Excel]"))
                old = offset + m.end()
                if name in attempted:
                    continue
                if len(attempted) >= attachments.MAX_COUNT:
                    if len(attempted) == attachments.MAX_COUNT:
                        warnings.append("Превышен предел числа упомянутых таблиц Excel.")
                        attempted.add(name)
                    continue
                attempted.add(name)
                choices = set()
                if parent.is_relative_to(root):
                    for base in bases if len(Path(name).parts) == 1 else (parent,):
                        try:
                            relative = (base / name).relative_to(root)
                            path = _within_workspace("evidence", str(relative))
                            choices.add(path)
                        except (OSError, ValueError, RuntimeError):
                            continue
                if len(choices) != 1:
                    warnings.append(
                        "Не удалось однозначно подключить таблицу Excel из рабочей папки. Проверьте имя и доступность вложения."
                    )
                elif (path := choices.pop()) not in seen:
                    found.append(path)
                    seen.add(path)
        offset += len(line)
    kept.append(text[old:])
    return "".join(kept), found


def _free_files(text, options):
    from . import attachments

    keep = []
    start = total = 0
    line_end = -1
    protected = False
    seen = set()
    for token in _CLAUSES.finditer(text):
        if token["end"] is None:
            continue
        chunk = text[start : token.end()]
        if start > line_end:
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", start)
            if line_end < 0:
                line_end = len(text)
            protected = _CODE.search(text[line_start:line_end])
        clause = text[start : token.start()]
        # Excel references may form lists or refer to a sibling of a later --ticket.
        # Resolve them together after the ticket and operator hint have been separated.
        candidate = None if protected or ".xlsx" in clause.lower() else _mention(clause)
        start = token.end()
        if not candidate:
            keep.append(chunk)
            continue
        if chunk.endswith("\n") and keep and not keep[-1].endswith("\n"):
            keep.append("\n")
        if candidate in seen:
            continue
        if len(seen) >= attachments.MAX_COUNT + 2:
            message = "Слишком много упоминаний файлов. Остальные файлы не подключены."
            if message not in options.setdefault("warnings", []):
                options["warnings"].append(message)
            continue
        seen.add(candidate)
        kind, target = candidate
        try:
            path = _within_workspace(kind, target)
            if kind == "evidence":
                if path in options.get(kind, []):
                    continue
                total_size = total + path.stat().st_size
                if (
                    len(options.get(kind, [])) >= attachments.MAX_COUNT
                    or total_size > attachments.MAX_TOTAL
                ):
                    raise ValueError
                attachments.collect([path])
                total = total_size
                options.setdefault(kind, []).append(path)
            elif kind in options and options[kind] != path:
                raise ValueError
            else:
                options[kind] = path
        except (ValueError, RuntimeError, OSError):
            options.setdefault("warnings", []).append(
                f"Не удалось подключить {_LABEL[kind]}. Проверьте путь в рабочей папке, формат и доступность."
            )
    if not options:
        return text
    remaining = "".join(keep).strip().rstrip(",").strip()
    if remaining or "ticket" in options:
        return remaining
    return (
        "Проверь приложенные записи."
        if "evidence" in options
        else "Проверь обращение по доступным данным."
    )


def run_options(arguments):
    """Recognize leading options or explicit workspace references. Never execute input."""
    raw = " ".join(arguments).strip("\r\n")
    text = raw.strip()
    options = {}
    while match := _DIRECTIVE.match(text):
        name = match[1].replace("-", "_")
        if name in options and name != "evidence":
            raise ValueError("Повтор параметра " + match[1])
        value, text = _path(text[match.end() :])
        if name == "repo":
            repo = _local(value).resolve()
            if not (repo / ".git").exists():
                raise ValueError("--repo требует путь к корню локального Git-репозитория")
            options[name] = repo
        elif name == "ticket":
            options[name] = _ticket(value)
        elif name == "evidence":
            options.setdefault(name, []).append(_local(value))
        else:
            options[name] = value

    natural = False
    if not options and not text.startswith("--"):
        # Indentation can mark a code block even on the first input line.
        text = _free_files(raw, options)
        natural = bool(options)

    # Legacy standalone ticket syntax and trailing operator notes.
    if not natural and "ticket" not in options and text and not text.startswith("--"):
        candidate = text.removeprefix("@")
        match = _PATH.match(candidate)
        first, _, tail = candidate.partition("\n")
        first = first.strip()
        if match and "://" not in match[0]:
            path, rest = _path(candidate)
            if (
                Path(path).suffix.lower() in _TICKETS
                and not _mention(path)
                and not re.search(r"\s[.@~/]", path)
            ):
                options["ticket"] = _ticket(path)
                text = rest
        if (
            "ticket" not in options
            and first.startswith(("/", "./", "../", "~/"))
            and Path(first).suffix.lower() in _TICKETS
        ):
            options["ticket"] = _ticket(first)
            text = tail.lstrip()

    if _KEY.search(text):
        raise ValueError("Путь к ключу укажите в начале через --ssh-key PATH. Не вставляйте ключ")
    if "ticket" in options:
        options["hint"] = re.sub(r"^--hint(?:\s+|=|$)", "", text)
    else:
        body = re.sub(r"^--complaint(?:\s+|=|$)", "", text)
        if re.match(r"^--[a-zA-Z]", text) and text == body:
            raise ValueError("Используйте --ticket PATH, --repo PATH или --complaint ТЕКСТ")
        parts = re.split(r"\n--hint(?:[ \t]+|=)", body, maxsplit=1)
        options["complaint"] = parts[0]
        if len(parts) == 2:
            options["hint"] = parts[1]
    if not options.get("ticket") and not options.get("complaint", "").strip():
        raise ValueError("Передайте текст жалобы или --ticket PATH")
    return options
