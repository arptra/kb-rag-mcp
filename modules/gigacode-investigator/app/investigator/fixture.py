"""Compile one explicitly configured Git fixture from a read owned by this question."""

from copy import deepcopy
from pathlib import PurePosixPath

from . import branches
from .common import ID, strings
from .discovery import words

_MODEL = {"domains", "normal", "fields", "outcome_field"}
_ALLOWED = _MODEL | {"path", "line", "check", "then", "else", "bind", "input"}


def _match(template, guard):
    return (
        isinstance(template, dict)
        and template.get("path") == guard["path"]
        and type(template.get("line")) is int
        and template["line"] == guard["line"]
    )


def prepare(co, q):
    """Return a model and its pinned code receipt. Do not copy ticket data into the test."""
    sources = getattr(co, "sources", {})
    if not isinstance(sources, dict):
        return
    configured = {
        name: s["fixture"]
        for name, s in sources.items()
        if s.get("kind") == "git" and "fixture" in s
    }
    if not configured:
        return
    evidence = list(co.evidence(q))
    guards = branches.mine(evidence, q["id"])
    matches = [guard for guard in guards if _match(configured.get(guard["source"]), guard)]
    if not matches:
        return
    if len(matches) != 1:
        raise ValueError("Шаблону соответствует несколько условий или ревизий")
    guard = matches[0]
    reads = [r for r in evidence if r.get("id") == guard["evidence"]]
    if (
        len(reads) != 1
        or reads[0].get("source_version", guard["sha"]) != guard["sha"]
        or reads[0]["action"].get("revision", guard["sha"]) != guard["sha"]
    ):
        raise ValueError("Ревизия прочитанного условия расходится с запросом")
    source = guard["source"]
    spec = configured[source]
    path = PurePosixPath(guard["path"])
    if path.is_absolute() or ".." in path.parts or set(spec) - _ALLOWED:
        raise ValueError("В шаблоне допустимы только относительный путь и параметры эксперимента")
    check = spec.get("check")
    entry = co.catalog.get(source, {})
    checks = sources[source].get("checks", {})
    if (
        not isinstance(check, str)
        or not ID.fullmatch(check)
        or not isinstance(checks, dict)
        or not checks.get(check)
        or not strings(checks[check])
        or check not in entry.get("checks", [])
        or entry.get("version") != guard["sha"]
    ):
        raise ValueError("Для шаблона нужен разрешённый Git-тест на прочитанной ревизии")
    model = deepcopy({k: spec[k] for k in _MODEL if k in spec})
    if not model.get("normal") or not isinstance(model["normal"], dict):
        raise ValueError("В шаблоне нужен контрольный вход normal")
    model["branch"] = {
        "id": guard["id"],
        "then": spec.get("then"),
        "else": spec.get("else"),
        "bind": spec.get("bind", {}),
    }
    test = model["test"] = {"source": source, "check": check}
    branches.apply(model, [guard])
    # Numeric comparisons can also involve identifiers. Never invent one from
    # a literal in the handler, including when bind aliases the original name.
    inferred = model["domains"].keys() - spec.get("domains", {}).keys()
    names = [name for name, key in spec.get("bind", {}).items() if key in inferred]
    if any(
        words(name) & {"id", "identifier", "uuid", "pan", "inn"} for name in [*inferred, *names]
    ):
        raise ValueError("Идентификаторы нельзя генерировать по числовой границе")
    if "input" in spec:
        test["input"] = deepcopy(spec["input"])
    else:
        test["input"] = {
            case: {key: f"${case}.{key}" for key in model["domains"]}
            for case in ("normal", "boundary")
        }
    return model, guard
