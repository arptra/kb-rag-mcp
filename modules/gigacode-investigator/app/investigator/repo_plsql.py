"""Lexical navigation of PL/Plus operations and Oracle packages. Never execute SQL."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

EXT = {
    ".sql",
    ".plp",
    ".pl+",
    ".plplus",
    ".tbp",
    ".vw",
    ".pls",
    ".plsql",
    ".pkb",
    ".pks",
    ".pck",
    ".pkg",
    ".prc",
    ".fnc",
    ".trg",
    ".spc",
    ".bdy",
    ".tpb",
    ".tps",
}
_ID = r"[a-zA-Z_][a-zA-Z_$#0-9]{0,127}"
_PART = rf"(?:\[{_ID}\]|{_ID})"
_CHAIN = rf"{_PART}(?:\s*(?:::|\.)\s*{_PART}){{0,2}}"
_PARTS = re.compile(_ID)
_PRIVATE = re.compile(r"(?i)password|passwd|secret|credential|token|private[_$]?key|bearer|\d{6}")
_HINT_CHAIN = rf"{_PART}(?:(?:::|\.){_PART}){{0,2}}"
_HINT = re.compile(rf"""(?ix)(?<![\w./$#@-])
    (?:(?:пакет[аеу]?|операци[яиюе]|процедур[аеуы]|функци[яию]|метод[аеу]?|
    operation|method|package|procedure|function|class|библиотек[аеуи])\s*[:=]?\s+[\x60"'«]?)?
    ((?:::)?{_HINT_CHAIN})(?![\w$/#@-])""")
_PL = re.compile(r"(?i)\b(?:(?:pl|пл)\s*\+|pl\s*/?\s*(?:plus|sql)\b|цфт\b)")
_INCIDENT = re.compile(
    r"(?i)(?:^|_)(?:id|uuid|key|no|num|guid|phone|iban|rrn|pan|number)\b"
    r"|^(?:op|tx|txn|operation|attempt|ticket|request|payment|account|card|client|customer)_?\d+$"
    r"|^[a-z]{1,12}_?\d+$"
)
_PLAUSIBLE = re.compile(
    rb"(?i)\b(?:class|method|package|procedure|function|trigger|begin|declare|select|insert|"
    rb"update|execute|create|view|commit|return|end)\b"
)


def decode(data: bytes) -> str:
    """Prefer UTF-8, fall back only for plausible Cyrillic source, never arbitrary bytes."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        if (
            not _PLAUSIBLE.search(data)
            or re.search(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]", data)
            or not re.search(rb"[\xc0-\xff]{2}", data)
        ):
            raise
        return data.decode("cp1251")


def source(data, suffix):
    text = decode(data) if suffix in EXT else data.decode("utf-8-sig")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def allowed(path):
    return PurePosixPath(path).suffix.lower() in EXT


def key(value):
    """Use the library and routine for schema.pkg.proc and [class]::[library].proc."""
    return ".".join(_PARTS.findall(value)[-2:]).upper()


def lookup(value):
    if re.fullmatch(rf"(?:::)?{_CHAIN}(?:\(\))?", value.strip()) and not _PRIVATE.search(value):
        return key(value)
    return ""


def hints(text):
    """Only code-like names. An extracted key grants no new repository or network access."""
    text = re.sub(r"(?:[\w+.-]+://|git@)\S+", " ", text)
    explicit = _PL.search(text)
    pl = explicit or re.search(r"\b[A-Z][A-Z0-9_]*_[A-Z_]+\.[A-Za-z_]+", text)
    result = []
    for match in _HINT.finditer(text):
        raw = match[1]
        parts = _PARTS.findall(raw)
        if not parts or _PRIVATE.search(raw) or _INCIDENT.search(raw) or allowed(raw):
            continue
        qualified = len(parts) > 1 and (
            "[" in raw or "::" in raw or "_" in raw or (pl and parts[-2].isupper())
        )
        label = text[match.start() : match.start(1)].lower()
        if (
            label.startswith(("операци", "operation"))
            and not qualified
            and (not explicit or ("_" not in raw and "[" not in raw))
        ):
            continue
        labelled = bool(label)
        if not (
            qualified
            or ("[" in raw and (pl or "::" in raw))
            or (labelled and ("_" in raw or (pl and len(raw) > 2)))
            or (pl and "_" in raw and raw.upper() == raw)
        ):
            continue
        result.append(".".join(parts[-2:]))
    return list(dict.fromkeys(result))


# Ordinary SQL quotes escape by doubling. Oracle's alternative q-quoting can contain
# arbitrary apostrophes and SQL-looking text; never interpret the contents as symbols.
_OPEN = re.compile(
    r"""(?i)--|//|/\*|(?:n?q)'([^\s'])|'|"|\x60|(?<![\w$#])\$(?:[a-z_]\w{0,127})?\$"""
)
_PAIR = {"[": "]", "(": ")", "{": "}", "<": ">"}


def mask(text: str, *, identifiers=False) -> str:
    """Hide comments and literals, preserving physical line numbers, including on truncation."""
    start = 0
    chunks = []
    while m := _OPEN.search(text, start):
        chunks.append(text[start : m.start()])
        if m[0] in ("--", "//"):
            end = text.find("\n", m.end())
            if end < 0:
                end = len(text)
        else:
            stop = _PAIR.get(m[1], m[1]) + "'" if m[1] else "*/" if m[0] == "/*" else m[0]
            end = text.find(stop, m.end())
            if stop in {"'", '"', "\x60"}:
                # Double-quoted delimiters and backslash escapes both occur in SQL exports.
                while end >= 0:
                    i = end
                    while i and text[i - 1] == "\\":
                        i -= 1
                    if (end - i) % 2:
                        end = text.find(stop, end + 1)
                    elif text.startswith(stop, end + 1):
                        end = text.find(stop, end + 2)
                    else:
                        break
            end = end + len(stop) if end >= 0 else len(text)
        if (
            identifiers
            and m[0] == '"'
            and re.fullmatch(_ID, text[m.end() : end - 1])
            and text[end - 1] == '"'
        ):
            chunks.append(text[m.end() : end - 1])
            start = end
            continue
        n = text.count("\n", m.start(), end)
        chunks.append("…" + "\n" * n + ("…" if n and text[end - 1] != "\n" else ""))
        start = end
    chunks.append(text[start:])
    return "".join(chunks)


_TOKEN = re.compile(rf"""(?ix)(?<![\w$#@])
   (?:
     (?P<decl>package(?:\s+body)?|class|method|procedure|function|trigger|view)
       \s+(?P<label>{_CHAIN})
    |(?P<relation>from|join|update|insert\s+into|delete\s+from|merge\s+into|
                   table|truncate|in(?=\s*::\[))\s+(?:if\s+(?:not\s+)?exists\s+)?
       (?P<table>(?:::)?{_CHAIN})
    |(?P<begin>begin)\b
    |(?P<end>end)\b(?:\s+(?P<closing>{_PART}))?\s*(?=;)
    |(?P<invoke>(?:::)?{_CHAIN})\s*(?P<punct>[(]|(?=;))
    |(?P<entity>::\[{_ID}\])
   )""")
_CONTROL = frozenset(
    """IF ELSIF ELSE WHILE WHEN THEN BEGIN RETURN END LOOP CASE EXECUTE
  VALIDATE FOR SELECT WITH VALUES WHERE FROM IN NOT AND OR AS IS NULL COMMIT ROLLBACK
  EXCEPTION RAISE OTHERS EXIT DECLARE OPEN CLOSE FETCH OUT DEFAULT UNIQUE KEY
  NUMBER INTEGER VARCHAR VARCHAR2 DECIMAL NUMERIC CHAR DATE NVARCHAR2 RAW TIMESTAMP
  COALESCE CAST SUM MIN MAX COUNT DECODE NVL TO_DATE TO_CHAR TO_NUMBER LOWER UPPER
  TRUNC ROUND SUBSTR LENGTH PRAGMA INCLUDE MACRO EXISTS DISTINCT INTO BY ON HAVING""".split()
)
_ROUTINE_BODY = re.compile(r"\b(?:is|as|begin)\b|;", re.I)
_STATEMENT = re.compile(r"(?:[;]|\b(?:begin|then|else|loop|execute|call))\s*$", re.I)


def extract(path, text):
    """Return lexical declarations, calls and table access with caller and enclosing scope."""
    code = mask(text, identifiers=True)
    container = operation = owner = scope = ""
    stack = []
    depth = 0
    cursor = 0
    line = 1
    for m in _TOKEN.finditer(code):
        line += code.count("\n", cursor, m.start())
        cursor = m.start()
        if m["begin"]:
            depth += 1
            continue
        if m["end"]:
            closing = (m["closing"] or "").strip("[]").upper()
            if closing in {"IF", "LOOP", "CASE"}:
                continue
            depth = max(0, depth - 1)
            if stack and (closing == scope.upper() or (not closing and depth <= stack[-1][2])):
                owner, scope, _ = stack.pop()
            elif closing and closing == container.upper():
                container = operation = owner = scope = ""
                stack.clear()
            continue
        field = next(k for k in ("label", "table", "invoke", "entity") if m[k])
        raw = m[field]
        if _PRIVATE.search(raw):
            continue
        names = _PARTS.findall(raw)
        name = names[-1]
        number = line + code.count("\n", cursor, m.start(field) + raw.rfind(name))
        if m["decl"]:
            decl = m["decl"].lower()
            if decl.startswith("package") or decl in {"class", "view"}:
                container = owner = name
                operation = scope = ""
                stack.clear()
                depth = 0
                yield name, "type", number, owner, ""
                continue
            if decl == "method":
                operation = scope = name
                owner = container
                stack.clear()
                depth = 0
            else:
                enclosing = names[-2] if len(names) > 1 else operation or container
                marker = _ROUTINE_BODY.search(code, m.end())
                if decl != "trigger" and (not marker or marker[0] == ";"):
                    # A forward declaration or a package specification is not the body.
                    yield name, "ref", number, enclosing, name
                    continue
                stack.append((owner, scope, depth))
                owner, scope = enclosing, name
            yield name, "method", number, owner, scope
        elif m["table"] or m["entity"] or (raw.startswith("::[") and len(names) == 1):
            if name.lower() not in {"set", "values", "select", "only", "table"}:
                yield name, "sql", number, owner, scope
        elif len(names) > 1 or name.upper() not in _CONTROL:
            if not m["punct"] and not _STATEMENT.search(code, max(0, cursor - 80), cursor):
                continue
            if len(names) == 1 and name.upper() == operation.upper() and scope == operation:
                # The PL+ operation repeats its name before the parameter / execute section.
                continue
            yield ".".join(names[-2:]), "call", number, owner, scope


def identifiers(name, kind, owner, scope):
    """Fold only the PL index. Preserve the exact spelling in source-facing symbol rows."""
    short = name.rsplit(".", 1)[-1].upper()
    target = name.upper()
    if kind in {"method", "call", "ref"} and owner and "." not in target:
        target = owner.upper() + "." + target
    caller = (owner + "." if owner else "") + scope
    return short, target, caller.upper()
