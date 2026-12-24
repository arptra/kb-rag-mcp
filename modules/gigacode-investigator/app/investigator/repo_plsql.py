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


def extract(path, text, *, trace=None):
    """Return lexical declarations, calls and table access with caller and enclosing scope."""
    code = mask(text, identifiers=True)
    container = operation = owner = scope = ""
    stack = []
    active = ("", 0)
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
            if stack and (closing == scope.upper() or (not closing and depth <= stack[-1][-1])):
                owner, scope, active, _ = stack.pop()
                if trace is not None:
                    trace.append((line + 1, *active))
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
                active = (name.upper(), number)
                if trace is not None:
                    trace.append((number, *active))
                yield name, "ref" if decl == "package" else "type", number, owner, ""
                continue
            if decl == "method":
                if re.match(r"\s*;", code[m.end() : m.end() + 100]):
                    yield name, "ref", number, container, name
                    continue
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
                stack.append((owner, scope, active, depth))
                owner, scope = enclosing, name
            active = ((owner + "." + name if owner else name).upper(), number)
            if trace is not None:
                trace.append((number, *active))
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


# These clues describe syntax, not execution or the values of any historical transaction.
_MONEY = re.compile(
    r"(?i)amount|balance|(?:^|[_.])(?:amt|sum|suma|summa|debt|total|principal|pay|fee|share|interest|penalty)(?:$|[_.])"
)
_EXPRESSION = re.compile(
    rf"(?i)(?<![\w$#])(?P<field>{_CHAIN})\s*(?P<op>>=|<=|<>|!=|==|>|<|=|is\s+(?:not\s+)?null\b)\s*(?P<value>[+-]?(?:\d+(?:\.\d+)?|\.\d+)|{_CHAIN})?"
)
_ASSIGN = re.compile(
    rf"(?i)(?<![\w$#])(?P<field>{_CHAIN})\s*(?P<op>:=|=>)\s*(?P<value>[^;]{{1,480}})"
)
_ARG = re.compile(rf"(?i)\b({_ID})\s+((?:in\s+)?out|in)\b")
_FLOW = re.compile(
    rf"(?ix)(?P<dynamic>\b(?:execute\s+immediate|dbms_sql\s*\.|open\s+{_ID}\s+for\s+(?!select\b)|"
    r"pragma\s+macro\s*\(|wrapped\b|dbms_utility\.exec_ddl_statement))|"
    r"(?P<retry>\b(?:\w*retry\w*|reprocess\w*|redeliver\w*|repeat\w*)\b)|"
    r"(?P<rollback>\b(?:rollback|reverse\w*|reversal\w*|storno\w*|cancel\w*)\b)|"
    r"(?P<exception>\b(?:raise\w*|exception|when\s+others)\b)|"
    r"(?P<round>\b(?:round|trunc|ceil|floor)\s*\()|"
    r"(?P<output>\breturn\s+[^;]{1,120})"
)
_SENSITIVE_LINE = re.compile(
    r"(?i)bearer|token|credential|password|secret|private.?key|\d{7}|(?:client|customer|account|card|operation|loan)_?id\b|://"
)
_SINGLE = re.compile(_CHAIN, re.I)
_IF_PREFIX = re.compile(r"(?i)(?:^|;|\bbegin)\s*if\s*(\()?\s*$")
_THEN = re.compile(r"(?i)\s*(\))?\s*then\b")
_BRANCH_OUTCOMES = re.compile(
    rf"(?i)\s+return\s+({_ID})\s*;\s*else\s+return\s+({_ID})\s*;\s*end\s+if\s*;"
)


def _outcomes(code, line, offset, match, op):
    """Only an isolated IF predicate and two direct, unquoted labels have comparable outcomes."""
    prefix = _IF_PREFIX.search(line, 0, match.start())
    right = match.end("op" if op.startswith("is ") else "value")
    then = _THEN.match(code, offset + right)
    if not prefix or not then or bool(prefix[1]) != bool(then[1]):
        return {"simple": False}
    labels = _BRANCH_OUTCOMES.match(code, then.end())
    if labels and labels[1].lower() != labels[2].lower() and not _PRIVATE.search(labels[0]):
        return dict(simple=True, then_label=labels[1], else_label=labels[2])
    return {"simple": True}


def _safe_expr(value):
    return " ".join(value.split())[:200]


def facts(text, start=1, *, calls=True):
    """Stream sanitized lexical facts with absolute source positions, never literal strings."""
    code = mask(text)
    line_end = -1
    for n, line in enumerate(code.split("\n"), start):
        line_start = line_end + 1
        line_end = line_start + len(line)
        if _SENSITIVE_LINE.search(line):
            if _FLOW.search(line) and any(m["dynamic"] for m in _FLOW.finditer(line)):
                yield dict(kind="dynamic", line=n, expression="динамический SQL")
            continue
        for m in _FLOW.finditer(line):
            if m.lastgroup == "output" and re.fullmatch(
                r"(?i)return\s+(?:number|varchar2?|integer|boolean|date)(?:\s+(?:as|is))?",
                m[0].strip(),
            ):
                continue
            yield dict(kind=m.lastgroup, line=n, expression=_safe_expr(m[0]))
        for m in _ARG.finditer(line):
            if _MONEY.search(m[1]):
                for direction, kind in (("in", "input"), ("out", "output")):
                    if direction in m[2].lower():
                        yield dict(kind=kind, line=n, field=m[1], expression=_safe_expr(m[0]))
        for m in _ASSIGN.finditer(line):
            field, rhs = m["field"], m["value"].strip()
            if m["op"] == "=>":
                rhs = re.split(r"[,)]", rhs, 1)[0].strip()
            if not _MONEY.search(field) and not _MONEY.search(rhs):
                continue
            yield dict(
                kind="pass" if _SINGLE.fullmatch(rhs) and rhs.upper() != "NULL" else "assign",
                line=n,
                field=field,
                target=_safe_expr(rhs),
                expression=_safe_expr(m[0]),
            )
        for m in _EXPRESSION.finditer(line):
            op = " ".join(m["op"].lower().split())
            if op == "=" and line[m.end("op") :].startswith(">"):
                continue
            val = "null" if op.startswith("is ") else m["value"]
            if (
                not val
                or op.startswith("is ")
                and not re.search(r"\bis\s+(?:not\s+)?null\b", m[0], re.I)
            ):
                continue
            kind = (
                "assign"
                if op == "="
                and re.search(r"(?i)\bset\b", line[: m.start()])
                and not re.search(r"(?i)\bwhere\b", line[: m.start()])
                else "condition"
            )
            if kind == "assign" and not _MONEY.search(m["field"]):
                continue
            if re.match(r"\d", val) and re.match(r"[\w.]", line[m.end() :]):
                continue
            yield dict(
                kind=kind,
                line=n,
                field=m["field"],
                op=op,
                value=val,
                **(_outcomes(code, line, line_start, m, op) if kind == "condition" else {}),
                expression=_safe_expr(
                    m["field"] + " " + op + ("" if op.startswith("is ") else " " + val)
                ),
            )
    if not calls:
        return
    for name, kind, n, _, _ in extract("", text):
        if kind == "call" and not _PRIVATE.search(name):
            yield dict(kind="call", target=name, line=start + n - 1, expression=name + "(…)")


_SYNONYM = re.compile(
    rf"(?i)\bcreate\s+(?:or\s+replace\s+)?(?:public\s+)?synonym\s+({_CHAIN})\s+for\s+({_CHAIN})"
)


def sites(path, text, start=1):
    """Emit positions for the local queue. An enclosing lexical unit may span many read windows."""
    from bisect import bisect_right

    trace = []
    for name, kind, n, owner, scope in extract(path, text, trace=trace):
        if kind == "call":
            symbol = (owner + "." + scope if owner else scope).upper()
            decl = trace[-1][2] if trace else 0
            yield (
                symbol,
                decl + start - 1 if decl else 0,
                dict(kind="call", line=n + start - 1, target=name, expression=name + "(…)"),
            )
    trace.sort(key=lambda t: t[0])
    offsets = [t[0] for t in trace]
    for fact in facts(text, start, calls=False):
        i = bisect_right(offsets, fact["line"] - start + 1) - 1
        _, symbol, decl = trace[i] if i >= 0 else (0, "", 0)
        yield symbol, decl + start - 1 if decl else 0, fact
    masked = mask(text)
    for m in _SYNONYM.finditer(masked):
        if not _PRIVATE.search(m[0]):
            alias, target = key(m[1]).split(".")[-1], key(m[2]).split(".")[-1]
            yield (
                alias,
                0,
                dict(
                    kind="alias",
                    target=target,
                    line=start + masked.count("\n", 0, m.start()),
                    expression=alias + " → " + target,
                ),
            )
