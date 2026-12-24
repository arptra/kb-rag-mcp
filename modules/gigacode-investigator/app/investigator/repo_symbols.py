"""Stream lexical navigation hints. This is not type resolution or proof of runtime dispatch."""

from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from collections.abc import Iterable
from pathlib import PurePosixPath

_ID = re.compile(r"(?:[^\W\d]|\$)[\w$]{0,159}")
_CONTROL = set(
    "if else do for foreach while switch when try catch finally throw return yield new typeof "
    "sizeof nameof synchronized assert match with in fun func fn function super this await".split()
)
_TYPES = {"class", "interface", "record", "enum", "object", "trait", "struct"}
_FUN = {"fun", "function", "func", "fn", "def"}
_SECRET = re.compile(
    r"(?i)password|passwd|secret|api[-_.]?key|token|credential|private[-_.]?key|bearer"
)
_ROUTE = re.compile(r"[\w/.{}:$-]{1,150}")
_ENDPOINT = re.compile(
    r"(?i)(?:\w*Mapping|KafkaListener|RabbitListener|JmsListener|EventListener|"
    r"Endpoint|Path|RequestLine|GET|POST|PUT|DELETE|PATCH|Route|SubscribeMapping)"
)
_BEAN = {"Service", "Component", "Repository", "Bean", "Qualifier", "Resource", "Named"}
_SQL = re.compile(
    r"""(?ixs)--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:''|[^'])*(?:'|\Z)|
    \b(?:from|join|update|into|table|truncate|merge\s+into)\s+
    (?:if\s+(?:not\s+)?exists\s+)?(?:["\x60\[]?\w+["\x60\]]?\.)*
    ["\x60\[]?([a-z_]\w*)\b"""
)


def _literal(value):
    """Keep only short structural keys, never defaults, host credentials or query strings."""
    value = value.strip()
    if value.startswith(("${", "#{")) and value.endswith("}"):
        value = value[2:-1].partition(":")[0]
    if (
        _ROUTE.fullmatch(value)
        and not _SECRET.search(value)
        and not re.search(
            r"\d{8}|[a-fA-F0-9]{24}|[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-|://|^[\d.]+$", value
        )
    ):
        return value
    return ""


def _tables(text, first):
    cursor = 0
    for m in _SQL.finditer(text):
        if not m[1] or len(m[1]) > 160 or m[1].lower() in {"set", "select", "values", "only"}:
            continue
        first += text.count("\n", cursor, m.start(1))
        cursor = m.start(1)
        yield m[1], "sql", first


# The lexer discards comments and keeps string tokens separate. In particular,
# "method()" inside a string can never become a call or a method declaration.
_LEX = re.compile(
    r'''//[^\n]*|/\*.*?(?:\*/|\Z)|"""[\s\S]*?(?:"""|\Z)|'''
    r""""(?:\\.|[^"\\\n])*(?:"|(?=\n|\Z))|'(?:\\.|[^'\\\n])*(?:'|(?=\n|\Z))|"""
    r"""\x60(?:\\.|[^\x60\\])*(?:\x60|\Z)|[\w$]+|::|=>|->|[^\s]|\n""",
    re.S,
)
_CONTINUE = re.compile(r"[ \t]*(?:[.{:=]|(?:extends|implements|where|throws)\b)")
_QUOTED = "\"'\x60"


def _statements(text, suffix):
    """Bound working memory by a source statement for ordinary code."""
    row, depth, number = [], 0, 1
    implicit = suffix not in {".java", ".cs", ".rs"}
    for match in _LEX.finditer(text):
        word = match[0]
        if word == "\n":
            number += 1
            if (
                implicit
                and not depth
                and row
                and row[-1][0]
                not in (
                    "=",
                    ",",
                    ".",
                    ":",
                    "->",
                    "=>",
                    "+",
                    "<",
                    "fun",
                    "function",
                    "class",
                    "interface",
                    "extends",
                    "implements",
                )
                and not _CONTINUE.match(text, match.end())
            ):
                yield row, "\n"
                row = []
        elif word.startswith(("//", "/*")):
            number += word.count("\n")
        elif word in ("{", "}", ";") and not depth:
            yield row, word
            row = []
        else:
            if word == "(":
                depth += 1
            elif word == ")":
                depth = max(0, depth - 1)
            row.append((word, number))
            if word[0] in _QUOTED:
                number += word.count("\n")
    if row:
        yield row, ""


def _unquote(word):
    return word[3:-3] if word.startswith('"""') else word[1:-1]


def _annotations(row, pending):
    """Consume balanced annotation arguments and bind them to the following declaration."""
    result, i = [], 0
    while i < len(row):
        word, line = row[i]
        i += 1
        if word != "@" or i >= len(row):
            result.append((word, line))
            continue
        while i + 1 < len(row) and row[i + 1][0] in (".", ":"):
            i += 2
        if i >= len(row):
            break
        name = row[i][0]
        i += 1
        if i >= len(row) or row[i][0] != "(":
            continue
        depth, i, key = 1, i + 1, ""
        while i < len(row) and depth:
            word, line = row[i]
            i += 1
            if word in ("(", ")"):
                depth += 1 if word == "(" else -1
            elif word == "=":
                key = row[i - 2][0]
            elif word[0] in _QUOTED:
                value = _unquote(word)
                if name in {"Query", "Select", "Insert", "Update", "Delete"}:
                    pending.extend(_tables(value, line))
                elif _ENDPOINT.fullmatch(name) and key in {
                    "",
                    "value",
                    "path",
                    "topic",
                    "topics",
                    "destination",
                    "queues",
                    "channel",
                }:
                    if name == "RequestLine" and " " in value:
                        value = value.partition(" ")[2]
                    if route := _literal(value):
                        pending.append((route, "route", line))
                elif (
                    name in _BEAN
                    and key in {"", "value", "name"}
                    and _ID.fullmatch(value)
                    and not _SECRET.search(value)
                ):
                    pending.append((value, "ref", line))
    return result


def _declaration(words, suffix, owner, scope):
    """Indices of class, method, and an optional receiver type declared outside a class."""
    typ = method = receiver = -1
    for i, word in enumerate(words[:-1]):
        if word == "=" and not (i and words[i - 1] == "type"):
            if suffix in (".js", ".ts") and "=>" in words and i:
                method = i - 1
            break
        if i and words[i - 1] in (".", "::"):
            continue
        if (word in _TYPES or (word == "type" and suffix in {".go", ".ts"})) and _ID.fullmatch(
            words[i + 1]
        ):
            typ = i + 1
            break
        if word == "impl" and suffix == ".rs":
            typ = words.index("for") + 1 if "for" in words else i + 1
            break
        if word in _FUN:
            begin = i + 1
            if word == "func" and words[begin] == "(" and ")" in words:
                begin = words.index(")") + 1
                receiver = begin - 2
            for j in range(begin, len(words)):
                if _ID.fullmatch(words[j]) and (
                    j + 1 == len(words) or words[j + 1] in ("(", "<", "=", ":")
                ):
                    method = j
                    break
            break
        if words[i + 1] == "(":
            if (
                not scope
                and word not in _CONTROL
                and _ID.fullmatch(word)
                and (
                    word == owner
                    or (not i and owner and suffix in {".js", ".ts", ".go"})
                    or (
                        i
                        and words[i - 1] not in _CONTROL
                        and (words[i - 1] in (">", "]", "?") or _ID.fullmatch(words[i - 1]))
                    )
                )
            ):
                method = i
            break
        if word in _CONTROL or word in ("(", "->", "=>"):
            break
    return typ, method, receiver


def _parents(row, typ):
    # Skip nested generics and constructor arguments, retain all direct parents.
    nesting = 0
    base = False
    for i in range(typ + 1, len(row)):
        word, n = row[i]
        if word in ("<", "("):
            nesting += 1
        elif word in (">", ")"):
            nesting = max(0, nesting - 1)
        elif not nesting:
            if word in {"extends", "implements", ":", "with", ","}:
                base = True
            elif base and _ID.fullmatch(word) and (i == len(row) - 1 or row[i + 1][0] != "."):
                yield word, "extends", n
                base = False


def _code(text, suffix):
    owner = scope = ""
    stack, pending = [], []
    for row, end in _statements(text, suffix):
        if any(w == "@" for w, _ in row):
            row = _annotations(row, pending)
        target, local = owner, scope
        if row:
            words = [w for w, _ in row]
            typ, method, receiver = _declaration(words, suffix, owner, scope)
            if 0 <= typ < len(row) and _ID.fullmatch(words[typ]):
                target, local = words[typ], ""
                yield target, "type", row[typ][1], target, ""
                if "impl" in words and "for" in words and typ >= 2:
                    yield words[typ - 2], "extends", row[typ - 2][1], target, ""
                for name, kind, n in _parents(row, typ):
                    yield name, kind, n, target, ""
            if 0 <= method < len(row) and _ID.fullmatch(words[method]):
                if receiver >= 0:
                    target = words[receiver]
                local = words[method]
                yield local, "method", row[method][1], target, local
            for name, kind, n in pending:
                yield name, kind, n, target, local
            pending.clear()
            for i, (name, n) in enumerate(row):
                if i in (typ, method):
                    continue
                prev = words[i - 1] if i else ""
                after = words[i + 1] if i + 1 < len(row) else ""
                if name[0] in _QUOTED:
                    value = _unquote(name)
                    if re.match(r"\s*(?:select|update|insert|delete|merge|with)\b", value, re.I):
                        for table, kind, line in _tables(value, n):
                            yield table, kind, line, target, local
                    elif (
                        i >= 2
                        and words[i - 2]
                        in {"get", "put", "post", "delete", "patch", "route", "HandleFunc"}
                        and prev == "("
                        and value.startswith("/")
                    ):
                        if route := _literal(value):
                            yield route, "route", n, target, local
                elif (
                    (after == "(" or prev == "::") and name not in _CONTROL and _ID.fullmatch(name)
                ):
                    if prev == "new":
                        yield name, "ref", n, target, local
                    yield name, "ref" if prev == "::" and after != "(" else "call", n, target, local
                elif (
                    name[0].isupper()
                    and not name.isupper()
                    and _ID.fullmatch(name)
                    and (after == "." or prev in ("new", "as", ":", "<") or _ID.fullmatch(after))
                ):
                    yield name, "ref", n, target, local
        if end == "{":
            stack.append((owner, scope))
            owner, scope = target, local
        elif end == "}":
            if stack:
                owner, scope = stack.pop()
            pending.clear()
        elif end == ";":
            pending.clear()


def _py_name(node):
    return getattr(node, "id", "") or getattr(node, "attr", "")


def _python_stream(text):
    """Avoid expanding a dense generated module into millions of AST nodes."""
    frames = [("", "")]
    pending = []
    owner = scope = previous = before = ""
    target = None
    decorator = header = base = False
    line = 1
    try:
        for t in tokenize.generate_tokens(io.StringIO(text).readline):
            token = t.string
            if t.type in (tokenize.COMMENT, tokenize.NL):
                continue
            if t.type == tokenize.INDENT:
                frames.append(target or frames[-1])
                target = None
                owner, scope = frames[-1]
                continue
            if t.type == tokenize.DEDENT:
                if len(frames) > 1:
                    frames.pop()
                owner, scope = frames[-1]
                continue
            if t.type == tokenize.NEWLINE:
                owner, scope = frames[-1]
                decorator = header = base = False
                previous = before = ""
                continue
            if not previous:
                target = None
                decorator = token == "@"
            if previous in ("class", "def") and t.type == tokenize.NAME:
                if previous == "class":
                    owner, scope = token, ""
                    base = True
                else:
                    scope = token
                header = True
                target = (owner, scope)
                yield token, "type" if base else "method", t.start[0], owner, scope
                for name, kind, n in pending:
                    yield name, kind, n, owner, scope
                pending.clear()
            elif base and token in (")", ":"):
                base = False
            elif base and t.type == tokenize.NAME and token[0].isupper():
                yield token, "extends", t.start[0], owner, scope
            elif (
                token == "("
                and not header
                and _ID.fullmatch(previous)
                and not keyword.iskeyword(previous)
            ):
                if decorator:
                    pending.append((previous, "call", line))
                else:
                    yield previous, "call", line, owner, scope
            elif t.type == tokenize.STRING:
                value = token.strip("'\"")
                if decorator and before in (
                    "get",
                    "post",
                    "put",
                    "delete",
                    "patch",
                    "route",
                    "path",
                    "subscribe",
                ):
                    if route := _literal(value):
                        pending.append((route, "route", t.start[0]))
                if re.match(r"\s*(?:select|update|insert|delete|merge|with)\b", value, re.I):
                    for name, kind, n in _tables(value, t.start[0]):
                        yield name, kind, n, owner, scope
            elif t.type == tokenize.NAME and token[0].isupper() and not token.isupper():
                yield token, "ref", t.start[0], owner, scope
            if token == "(":
                header = False
            before, previous, line = previous, token, t.start[0]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # Keep already seen definitions in a partial file.
        return


def _python(text):
    if len(text) > 200_000 or text.count(";") > 20_000:
        yield from _python_stream(text)
        return
    try:
        root = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        yield from _python_stream(text)
        return
    stack = [(root, "", "")]
    while stack:
        node, owner, scope = stack.pop()
        if isinstance(node, ast.ClassDef):
            owner, scope = node.name, ""
            yield owner, "type", node.lineno, owner, scope
            for base in node.bases:
                if isinstance(base, ast.Subscript):
                    base = base.value
                if name := _py_name(base):
                    yield name, "extends", base.lineno, owner, scope
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name
            yield scope, "method", node.lineno, owner, scope
        elif isinstance(node, ast.Call):
            name = _py_name(node.func)
            if name:
                yield name, "call", node.func.end_lineno or node.lineno, owner, scope
            if (
                name in {"get", "post", "delete", "put", "patch", "route", "path", "subscribe"}
                and node.args
            ):
                arg = node.args[0]
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and (arg.value.startswith("/") or name in {"subscribe", "path"})
                ):
                    if value := _literal(arg.value):
                        yield value, "route", arg.lineno, owner, scope
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.match(r"\s*(?:select|update|insert|delete|merge|with)\b", node.value, re.I):
                for name, kind, line in _tables(node.value, node.lineno):
                    yield name, kind, line, owner, scope
        elif isinstance(node, ast.Name) and node.id[0].isupper() and not node.id.isupper():
            yield node.id, "ref", node.lineno, owner, scope
        stack.extend((child, owner, scope) for child in reversed(list(ast.iter_child_nodes(node))))


# Read tags, not entities. Neither DTDs nor external references are resolved.
_XML = re.compile(
    r"""<!--.*?(?:-->|\Z)|<!\[CDATA\[(.*?)\]\]>|<(/?)([\w:.-]+)((?:[^<>"']|"[^"]*"|'[^']*')*)>""",
    re.S,
)
_ATTR = re.compile(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_CHANNELS = {
    "topic",
    "queue",
    "channel",
    "input-channel",
    "output-channel",
    "destination",
    "routing-key",
    "path",
    "url-pattern",
}


def _xml(text):
    owner = scope = ""
    stack = []
    start = 0
    sql = []
    line = sql_start = 1
    for tag in _XML.finditer(text):
        if scope and tag.start() > start:
            sql.append(text[start : tag.start()])
        line += text.count("\n", start, tag.start())
        n = line
        start = tag.end()
        line += tag[0].count("\n")
        if tag[3] is None:
            if scope:
                sql.append(tag[1] if tag[1] is not None else "\n" * tag[0].count("\n"))
            continue
        key = tag[3].split(":")[-1]
        if scope:
            sql.append(" " + "\n" * (line - n))
        if tag[2]:
            if key in {"select", "update", "insert", "delete", "sql"} and scope:
                for name, kind, num in _tables("".join(sql), sql_start):
                    yield name, kind, num, owner, scope
                sql = []
            if stack:
                owner, scope = stack.pop()
            continue
        attrs = {}
        positions = {}
        for attr_match in _ATTR.finditer(tag[4]):
            k, left, right = attr_match.groups()
            attrs[k] = left or right
            positions[k] = n + tag[4].count("\n", 0, attr_match.start())
        stack.append((owner, scope))
        if key in {"mapper", "bean"}:
            typ = attrs.get("namespace", attrs.get("class", "")).rsplit(".", 1)[-1]
            if _ID.fullmatch(typ):
                owner = typ
                yield owner, "ref", positions.get("namespace", positions.get("class", n)), owner, ""
        if key in {"select", "update", "insert", "delete", "sql"} and _ID.fullmatch(
            attrs.get("id", "")
        ):
            scope = attrs["id"]
            sql, sql_start = [], line
            yield scope, "method", positions["id"], owner, scope
        for attr, value in attrs.items():
            n = positions[attr]
            if attr in _CHANNELS:
                if route := _literal(value):
                    yield route, "route", n, owner, scope
            elif (
                attr
                in {
                    "ref",
                    "refid",
                    "bean",
                    "resultType",
                    "parameterType",
                    "type",
                    "method",
                    "factory-method",
                    "factory-bean",
                    "init-method",
                }
                or attr.endswith("-ref")
                or (attr == "id" and key == "bean")
            ):
                name = value.rsplit(".", 1)[-1]
                if _ID.fullmatch(name) and not _SECRET.search(name):
                    yield (
                        name,
                        "call" if attr in ("method", "factory-method", "init-method") else "ref",
                        n,
                        owner,
                        scope,
                    )
        if tag[4].rstrip().endswith("/"):
            owner, scope = stack.pop()


_PROPERTY = re.compile(r"""(?:^|[,{]\s*)["']?([\w.-]+)["']?\s*[:=]\s*["']?([^\s"',]+)""")


def _config(text, yaml):
    parents = []
    for n, line in enumerate(text.splitlines(), 1):
        indent = len(line) - len(line.lstrip())
        line = line.strip()
        if not line or line.startswith(("#", "!", "//")):
            continue
        if yaml:
            while parents and parents[-1][0] >= indent:
                parents.pop()
            if re.fullmatch(r"[\w.-]+:", line):
                parents.append((indent, line[:-1]))
                continue
        for key, raw in _PROPERTY.findall(line):
            if parents:
                key = ".".join([*(v for _, v in parents), key])
            tail = key.rsplit(".", 1)[-1].lower()
            if _SECRET.search(key):
                continue
            if tail in _CHANNELS or tail in {"topics", "routingkey", "endpoint", "route"}:
                if value := _literal(
                    raw.removesuffix("}") if raw.endswith("}") and "{" not in raw else raw
                ):
                    if "." in key and _literal(key):
                        yield key, "route", n, "", ""
                    yield value, "route", n, "", ""
            elif tail in {"class", "implementation", "listener", "handler", "mapper"}:
                name = raw.rsplit(".", 1)[-1]
                if _ID.fullmatch(name) and not _SECRET.search(name):
                    yield name, "ref", n, "", ""


def extract(path: str, text: str) -> Iterable[tuple[str, str, int, str, str]]:
    """Yield (name, kind, 1-based line, enclosing type, enclosing method) without executing input."""
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".py":
        yield from _python(text)
    elif suffix == ".xml":
        yield from _xml(text)
    elif suffix == ".sql":
        for name, kind, n in _tables(text, 1):
            yield name, kind, n, "", ""
    elif suffix in {".properties", ".yml", ".yaml", ".json"}:
        yield from _config(text, suffix in {".yaml", ".yml"})
    elif suffix in {".java", ".kt", ".kts", ".go", ".rs", ".ts", ".js", ".cs", ".scala", ".gradle"}:
        yield from _code(text, suffix)
