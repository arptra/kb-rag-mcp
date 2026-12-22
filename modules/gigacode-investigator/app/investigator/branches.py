"""Extract simple boundaries from versioned Git reads without executing source."""

import ast
import re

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
        for line in row["out"].splitlines():
            hit = re.fullmatch(r"(.+?):([1-9]\d{0,8}): (.{1,479})", line)
            if not hit or hit[1] != job.get("path"):
                continue
            try:
                when = _guard(hit[1], hit[3])
            except (SyntaxError, TypeError, RecursionError, ValueError):
                continue
            if not when:
                continue
            key = "G" + digest([row["source"], sha, hit[1], hit[2], when])[:16]
            guards[key] = dict(
                id=key,
                source=row["source"],
                path=hit[1],
                line=int(hit[2]),
                sha=sha,
                evidence=row["id"],
                expression=hit[3].strip(),
                when=when,
                rival=_RIVAL[when["op"]],
            )
    return list(guards.values())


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
    original = guard["when"]["args"]
    names = {arg[1:] for arg in original if isinstance(arg, str)}
    if not isinstance(bind, dict) or not bind.keys() <= names or not isinstance(domains, dict):
        raise ValueError("Укажите соответствие переменных кода и модели")
    args = []
    for arg in original:
        if isinstance(arg, str):
            name = bind.get(arg[1:], arg[1:])
            if not isinstance(name, str):
                raise ValueError("Нужно имя переменной")
            other = next((a for a in original if type(a) is int), None)
            if name not in domains and other is not None:
                domains[name] = [other - 1, other, other + 1]
            args.append("$" + name)
        else:
            args.append(arg)
    hypotheses = model.setdefault("hypotheses", [])
    if not isinstance(hypotheses, list) or args[0] == args[1]:
        raise ValueError("Проверьте список версий и привязку входов")
    test = model.get("test")
    if test is not None:
        if (
            not isinstance(test, dict)
            or test.get("source") != guard["source"]
            or test.setdefault("revision", guard["sha"]) != guard["sha"]
        ):
            raise ValueError("Тест и условие должны относиться к одному репозиторию и SHA")
    for hid, op, label in (
        ("observed_branch", guard["when"]["op"], "Сравнение в исходном коде"),
        ("rival_branch", guard["rival"], "Альтернативная граница сравнения"),
    ):
        hypotheses.append(
            {
                "id": hid,
                "when": dict(op=op, args=args),
                "description": f"{label} {args[0]} {op} {args[1]}",
                "then": spec.get("then"),
                "else": spec.get("else"),
            }
        )
    return guard
