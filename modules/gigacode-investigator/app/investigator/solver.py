"""Finite, deterministic search over a typed JSON model. No model-supplied code."""

import math
import operator
import re
from collections import Counter
from itertools import product

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_ORDER = {"lt": operator.lt, "le": operator.le, "gt": operator.gt, "ge": operator.ge}
_OPS = {"eq", "ne", "and", "or", "not", *_ORDER}
_NODES = 256


def _check(ok, message="Некорректная модель эксперимента"):
    if not ok:
        raise ValueError(message)


def _name(value):
    _check(isinstance(value, str) and _NAME.fullmatch(value), "Некорректное имя в модели")
    return value


def _kind(value):
    """Use one type for all JSON numbers, keeping booleans distinct from 0 and 1."""
    if isinstance(value, bool):
        return bool
    if isinstance(value, int) and value.bit_length() <= 256:
        return float
    if isinstance(value, float) and math.isfinite(value):
        return float
    if isinstance(value, str) and len(value) <= 400:
        return str
    raise ValueError("Ожидается строка, конечное число или логическое значение")


def _apply(op, args):
    if op in ("and", "or", "not"):
        _check(all(x is None or isinstance(x, bool) for x in args))
        if op == "not":
            return None if args[0] is None else not args[0]
        decisive = op == "or"
        if decisive in args:
            return decisive
        return None if None in args else not decisive
    a, b = args
    if a is None or b is None:
        return None
    if op in ("eq", "ne"):
        equal = _kind(a) is _kind(b) and a == b
        return equal if op == "eq" else not equal
    _check(_kind(a) is _kind(b) is not bool, "Несовместимые типы для сравнения")
    return _ORDER[op](a, b)


def _compile(expr, types, budget, depth=0):
    """Check the tree once before enumeration. Standalone evaluation permits absent keys."""
    budget[0] -= 1
    _check(depth <= 12 and budget[0] >= 0, "Слишком сложное условие эксперимента")
    if isinstance(expr, str) and expr.startswith("$"):
        key = _name(expr[1:])
        if types is not None:
            _check(key in types, "Неизвестная переменная в условии")
        return types[key] if types is not None else None, lambda values: values.get(key)
    if expr is None and types is None:
        return None, lambda values: None
    if not isinstance(expr, dict):
        return _kind(expr), lambda values: expr
    op, args = expr.get("op"), expr.get("args")
    _check(len(expr) == 2 and isinstance(op, str) and op in _OPS and isinstance(args, list))
    _check(
        2 <= len(args) <= _NODES if op in ("and", "or") else len(args) == (1 if op == "not" else 2)
    )
    parts = [_compile(item, types, budget, depth + 1) for item in args]
    if types is not None:
        if op in ("and", "or", "not"):
            _check(all(t is bool for t, _ in parts), "Ожидается логическое условие")
        elif op in _ORDER:
            _check(parts[0][0] is parts[1][0] is not bool, "Несовместимые типы для сравнения")
    return bool, lambda values: _apply(op, [read(values) for _, read in parts])


def evaluate(expr, values):
    """Evaluate a condition with three-valued logic. Missing/null is unknown."""
    _check(isinstance(values, dict))
    return _compile(expr, None, [_NODES])[1](values)


def _prepare(spec):
    _check(isinstance(spec, dict))
    domains = spec.get("domains")
    constraints = spec.get("constraints", [])
    hypotheses = spec.get("hypotheses")
    normal = spec.get("normal", {})
    _check(isinstance(domains, dict) and 1 <= len(domains) <= 12)
    _check(isinstance(constraints, list) and len(constraints) <= 32)
    _check(isinstance(hypotheses, list) and 2 <= len(hypotheses) <= 12)
    _check(isinstance(normal, dict) and normal.keys() <= domains.keys())
    types = {}
    for name, items in domains.items():
        _name(name)
        _check(isinstance(items, list) and 1 <= len(items) <= 32)
        _check(len({_kind(x) for x in items}) == 1 and len(set(items)) == len(items))
        types[name] = _kind(items[0])
        if name in normal:
            _check(_kind(normal[name]) is types[name] and normal[name] in items)
    _check(math.prod(map(len, domains.values())) <= 4096, "Больше 4096 комбинаций входов")
    budget = [_NODES]

    def condition(expr):
        kind, read = _compile(expr, types, budget)
        _check(kind is bool, "Ожидается логическое условие")
        return read

    tests = {}
    for h in hypotheses:
        _check(isinstance(h, dict))
        hid = _name(h.get("id"))
        description = h.get("description")
        _check(
            hid not in tests
            and isinstance(description, str)
            and 0 < len(description.strip()) <= 400
        )
        for marker in (h.get("then"), h.get("else")):
            _check(
                isinstance(marker, str)
                and 0 < len(marker) <= 320
                and marker == marker.strip()
                and len(marker.splitlines()) == 1
            )
        _check(h["then"] != h["else"], "Маркеры исходов должны различаться")
        tests[hid] = (condition(h.get("when")), h["then"], h["else"])
    return types, [condition(c) for c in constraints], tests


def validate(spec):
    """Raise ValueError if the finite model exceeds its bounds or is ill-typed."""
    _prepare(spec)


def _predict(tests, values):
    result = {}
    for hid, (when, yes, no) in tests.items():
        value = when(values)
        result[hid] = None if value is None else yes if value else no
    return result


def predictions(spec, values):
    """Predict on measured values only. A synthetic domain never fills in the incident."""
    types, _, tests = _prepare(spec)
    _check(isinstance(values, dict))
    observed = {}
    for key, kind in types.items():
        value = values.get(key)
        if value is not None:
            try:
                if _kind(value) is kind:
                    observed[key] = value
            except ValueError:
                continue
    return _predict(tests, observed)


def solve(spec, alive=None, tried=()):
    """Maximize separated pairs, preferring a shared control and a single changed input."""
    types, constraints, tests = _prepare(spec)
    alive = set(tests) if alive is None else set(alive)
    _check(alive <= tests.keys(), "Неизвестная гипотеза")
    if len(alive) < 2:
        return None
    names = sorted(types)
    domains = spec["domains"]
    normal = spec.get("normal", {})
    excluded = set()
    for old in tried:
        _check(isinstance(old, dict) and old.keys() == types.keys())
        _check(all(_kind(old[k]) is types[k] for k in names))
        excluded.add(tuple(old[k] for k in names))

    scores, controls = {}, {}
    for row in product(*(domains[k] for k in names)):
        values = dict(zip(names, row))
        if not all(allowed(values) for allowed in constraints):
            continue
        outcomes = _predict(tests, values)
        counts = Counter(outcomes[h] for h in alive)
        # Every pair with distinct markers is counted once.
        score = (len(alive) ** 2 - sum(n * n for n in counts.values())) // 2
        if all(values[k] == v for k, v in normal.items()):
            controls[row] = score
        if score and row not in excluded:
            scores[row] = score
    if not controls:
        return None
    if len(controls) == 1:
        scores.pop(next(iter(controls)), None)
    if not scores:
        return None

    def trial(base, case):
        control, boundary = dict(zip(names, base)), dict(zip(names, case))
        return dict(
            normal=control,
            boundary=boundary,
            control=_predict(tests, control),
            predictions=_predict(tests, boundary),
            score=scores[case],
        )

    # Try neighbours of the best rows instead of comparing every pair of inputs.
    best = max(scores.values())
    shared = {row for row, score in controls.items() if not score}
    fallback = None
    for row, score in scores.items():
        if score != best:
            continue
        for i, key in enumerate(names):
            for value in domains[key]:
                if value != row[i]:
                    base = row[:i] + (value,) + row[i + 1 :]
                    if base in (shared or controls):
                        return trial(base, row)
        if fallback is None:
            base = next(c for c in controls if c != row and (not shared or c in shared))
            fallback = trial(base, row)
    return fallback


def next_observation(spec, facts, alive, outcome):
    """Which single unknown can separate the most rival predictions for this event?"""
    types, constraints, tests = _prepare(spec)
    candidates = set(alive)
    known = {}
    for name, value in facts.items():
        try:
            if name in types and _kind(value) is types[name]:
                known[name] = value
        except ValueError:
            continue

    def separated(predicted):
        match = sum(predicted[key] == outcome for key in candidates)
        other = sum(predicted[key] not in (None, outcome) for key in candidates)
        return match * other

    baseline = separated(_predict(tests, known))
    best = None
    for name, domain in spec["domains"].items():
        if name in known:
            continue
        scores = []
        for value in domain:
            values = dict(known, **{name: value})
            try:
                if any(test(values) is False for test in constraints):
                    continue
                predicted = _predict(tests, values)
            except ValueError:
                continue
            scores.append(separated(predicted) - baseline)
        if scores and max(scores):
            rank = (sum(scores) / len(scores), max(scores), name)
            if best is None or rank > best:
                best = rank
    return best[-1] if best else None
