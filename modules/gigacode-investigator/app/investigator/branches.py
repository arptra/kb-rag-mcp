"""Extract typed Java and simple lexical boundaries from versioned Git reads without executing source."""

import ast
import copy
import re

from . import repo_plsql
from .common import digest
from .trial import SHA

_OP = {ast.Gt: "gt", ast.GtE: "ge", ast.Lt: "lt", ast.LtE: "le"}
_RIVAL = {"gt": "ge", "ge": "gt", "lt": "le", "le": "lt"}
_ID = r"[a-zA-Z_]\w*"
_REF = rf"{_ID}(?:\.{_ID})*"
_LITERAL = r"-?(?:0|[1-9]\d*)"


def _operand(node):
    if isinstance(node, ast.Name):
        return "$" + node.id
    if isinstance(node, ast.Attribute):
        return _operand(node.value) + "." + node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        key = node.slice.value
        if isinstance(key, str) and re.fullmatch(_ID, key):
            return _operand(node.value) + "." + key
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _operand(node.operand)
        if type(value) is int:
            return -value
    raise ValueError("Unsupported operand")


def _guard(path, text):
    code = text.strip()
    if path.endswith(".py"):
        if code.startswith(("if ", "elif ")) and ":" in code:
            expr = code.split(" ", 1)[1].split(":", 1)[0]
        elif code.startswith("return "):
            result = ast.parse(code[7:].strip(), mode="eval").body
            if not isinstance(result, ast.IfExp):
                return
            expr = ast.get_source_segment(code[7:].strip(), result.test)
        else:
            return
    elif repo_plsql.allowed(path):
        # Git masks literals/comments across the full PL+ file before making a receipt.
        # Keep the safe subset to one complete numeric comparison, with no function calls.
        match = re.fullmatch(r"(?:if|elsif)\s+(.+?)\s+then", code, re.I)
        if not match:
            return
        expr = match[1].strip()
        if expr.startswith("(") and expr.endswith(")"):
            expr = expr[1:-1].strip()
        if not re.fullmatch(rf"(?:{_REF}|{_LITERAL})\s*[<>]=?\s*(?:{_REF}|{_LITERAL})", expr):
            return
    elif path.endswith((".java", ".kt")):
        match = re.fullmatch(r"(?:}\s*)?(?:else\s+)?if\s*\((.+)\)\s*(?:\{.*|return\b.*)?", code)
        if not match:
            return
        expr = re.sub(r"\.get([A-Z])(\w*)\(\)", lambda m: "." + m[1].lower() + m[2], match[1])
        compare = re.fullmatch(rf"\s*({_REF})\.compareTo\(\s*({_REF})\s*\)\s*([<>]=?)\s*0\s*", expr)
        if compare:
            expr = f"{compare[1]} {compare[3]} {compare[2]}"
        else:
            expr = re.sub(r"(\d)[Ll]\b", r"\1", expr)
            if not re.fullmatch(
                rf"\s*(?:{_REF}|{_LITERAL})\s*[<>]=?\s*(?:{_REF}|{_LITERAL})\s*", expr
            ):
                return
    else:
        return
    node = ast.parse(expr.strip(), mode="eval").body
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or type(node.ops[0]) not in _OP:
        return
    args = [_operand(node.left), _operand(node.comparators[0])]
    if not any(isinstance(arg, str) for arg in args) or args[0] == args[1]:
        return
    return {"op": _OP[type(node.ops[0])], "args": args}


def _boundaries(tree, path=()):
    if not isinstance(tree, dict):
        return
    op, args = tree["op"], tree["args"]
    if op in _RIVAL and args[0] != args[1] and any(isinstance(v, str) for v in args):
        yield path, _RIVAL[op]
    elif op in ("and", "or", "not"):
        for i, sub in enumerate(args):
            yield from _boundaries(sub, (*path, i))


def _conditions(row):
    """Only import trees whose full source span is visible in the pinned receipt."""
    path = row["action"].get("path")
    lines = {}
    for line in row["out"].splitlines():
        hit = re.fullmatch(r"(.+?):([1-9]\d{0,8}): (.{1,479})", line)
        if hit and hit[1] == path:
            lines[int(hit[2])] = hit[3]
    if path and path.endswith(".java") and row.get("java_status", "").startswith("javac:"):
        # An unsupported Java expression, a string or a comment must not be
        # reinterpreted by the lexical fallback after structural inspection.
        for item in row.get("java_guards", []):
            first, last = item["line"], item["end"]
            if last - first >= 40 or not all(n in lines for n in range(first, last + 1)):
                continue
            expr = " ".join(lines[n].strip() for n in range(first, last + 1))
            if "[скрыто]" not in expr and len(expr) <= 1500:
                yield first, expr, item["when"]
        return
    for number, line in lines.items():
        try:
            when = _guard(path, line)
        except (SyntaxError, TypeError, RecursionError, ValueError):
            continue
        if when:
            yield number, line.strip(), when


def mine(evidence, qid):
    guards = {}
    for row in evidence:
        job = row.get("action", {})
        sha = row.get("version")
        if (
            row.get("owner") != qid
            or not row.get("git")
            or row.get("code") != 0
            or not isinstance(sha, str)
            or not SHA.fullmatch(sha)
            or job.get("action") != "read"
        ):
            continue
        path = job.get("path")
        for number, expr, when in _conditions(row):
            mutations = list(_boundaries(when))
            if not mutations:
                continue
            key = "G" + digest([row["source"], sha, path, str(number), when])[:16]
            guards[key] = dict(
                id=key,
                source=row["source"],
                path=path,
                line=number,
                sha=sha,
                evidence=row["id"],
                expression=expr,
                when=when,
                rival=mutations[0][1],
                boundaries=len(mutations),
            )
    return list(guards.values())


def _bind(tree, domains, bindings):
    """Infer finite domains for literals and flags while preserving the original tree."""
    names = set()
    inferred = {}

    def visit(value, op=None, siblings=()):
        if isinstance(value, dict):
            args = [visit(v, value["op"], value["args"]) for v in value["args"]]
            if value["op"] in _RIVAL and args[0] == args[1]:
                raise ValueError("Одна переменная подставлена в обе части сравнения")
            return dict(op=value["op"], args=args)
        if not isinstance(value, str):
            return value
        key = value[1:]
        names.add(key)
        name = bindings.get(key, key)
        if not isinstance(name, str):
            raise ValueError("Нужно имя переменной")
        if name not in domains:
            literal = next((v for v in siblings if type(v) is int), None)
            if op in ("and", "or", "not") or any(type(v) is bool for v in siblings):
                inferred[name] = [False, True]
            elif literal is not None:
                values = inferred.setdefault(name, [])
                for number in (literal - 1, literal, literal + 1):
                    if number not in values:
                        values.append(number)
        return "$" + name

    result = visit(tree)
    if not bindings.keys() <= names:
        raise ValueError("Укажите соответствие переменных кода и модели")
    domains.update(inferred)
    return result


def apply(model, guards):
    """A boundary mutant is a rival prediction. It never rewrites the checkout."""
    if not isinstance(model, dict):
        raise ValueError("Нужна модель в виде JSON-объекта")
    if "branch" not in model:
        return
    spec = model.pop("branch")
    if not isinstance(spec, dict) or set(spec) - {"id", "then", "else", "bind"}:
        raise ValueError("Недопустимое описание границы")
    guard = next((g for g in guards if g["id"] == spec.get("id")), None)
    if not guard:
        raise ValueError("Нужно условие из прочитанного файла на известной ревизии")
    bind = spec.get("bind", {})
    domains = model.setdefault("domains", {})
    if not isinstance(bind, dict) or not isinstance(domains, dict):
        raise ValueError("Укажите соответствие переменных кода и модели")
    original = _bind(guard["when"], domains, bind)
    hypotheses = model.setdefault("hypotheses", [])
    if not isinstance(hypotheses, list):
        raise ValueError("Проверьте список версий и привязку входов")
    test = model.get("test")
    if test is not None:
        if (
            not isinstance(test, dict)
            or test.get("source") != guard["source"]
            or test.setdefault("revision", guard["sha"]) != guard["sha"]
        ):
            raise ValueError("Тест и условие должны относиться к одному репозиторию и SHA")

    def append(hid, expr, label):
        hypotheses.append(
            {
                "id": hid,
                "when": expr,
                "description": label[:400],
                "then": spec.get("then"),
                "else": spec.get("else"),
            }
        )

    append("observed_branch", original, "Условие в исходном коде " + guard["expression"])
    for index, (path, rival) in enumerate(_boundaries(original), start=1):
        variant = copy.deepcopy(original)
        clause = variant
        for part in path:
            clause = clause["args"][part]
        clause["op"] = rival
        name = "rival_branch" if index == 1 else f"rival_branch_{index}"
        left, right = clause["args"]
        append(name, variant, f"Альтернативная граница {index}: {left} {rival} {right}")
    return guard
