"""Finite, deterministic search over a typed JSON model. No model-supplied code."""

import math
import operator
import re
from collections import Counter, defaultdict
from itertools import combinations, product
from time import monotonic

from . import solver_search

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_ORDER = {"lt": operator.lt, "le": operator.le, "gt": operator.gt, "ge": operator.ge}
_OPS = {"eq", "ne", "and", "or", "not", *_ORDER}
_NODES = 256
_MODEL_UNITS = 16_384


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
    _check(isinstance(domains, dict) and domains)
    _check(isinstance(constraints, list))
    _check(isinstance(hypotheses, list) and len(hypotheses) >= 2)
    _check(isinstance(normal, dict) and normal.keys() <= domains.keys())
    # Bound the size of the parsed input, independently of the number of
    # hypotheses and the size of the implicit Cartesian search space.
    units = _MODEL_UNITS - len(domains) - 3 * len(hypotheses) - len(constraints)
    types = {}
    for name, items in domains.items():
        _name(name)
        _check(isinstance(items, list) and items)
        units -= len(items)
        _check(units >= 0, "Слишком большая модель эксперимента")
        _check(len({_kind(x) for x in items}) == 1 and len(set(items)) == len(items))
        types[name] = _kind(items[0])
        if name in normal:
            _check(_kind(normal[name]) is types[name] and normal[name] in items)

    def condition(expr):
        nonlocal units
        budget = [_NODES]
        kind, read = _compile(expr, types, budget)
        units -= _NODES - budget[0]
        _check(units >= 0, "Слишком большая модель эксперимента")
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


def _score(outcomes, alive):
    counts = Counter(outcomes[h] for h in alive)
    return (len(alive) ** 2 - sum(n * n for n in counts.values())) // 2


def solve(
    spec,
    alive=None,
    tried=(),
    diagnostics=None,
    *,
    backend="auto",
    max_nodes=65_536,
    timeout_ms=1500,
):
    """Choose a feasible, discriminating pair. Check diagnostics before inferring exhaustion."""
    _check(backend in ("auto", "python", "z3"), "Неизвестный решатель")
    _check(type(max_nodes) is int and 0 < max_nodes <= 1_000_000)
    _check(type(timeout_ms) is int and 0 < timeout_ms <= 60_000)
    deadline = monotonic() + timeout_ms / 1000
    types, constraints, tests = _prepare(spec)
    active = set(tests) if alive is None else set(alive)
    _check(active <= tests.keys(), "Неизвестная гипотеза")
    info = {} if diagnostics is None else diagnostics
    info.clear()
    grid = math.prod(map(len, spec["domains"].values()))
    info.update(backend="python", explored=0, complete=False, optimal=False, combinations=grid)
    if len(active) < 2:
        info.update(complete=True, reason="no_rivals")
        return None
    old = []
    for row in tried:
        _check(isinstance(row, dict) and row.keys() == types.keys())
        _check(all(_kind(row[k]) is types[k] for k in types))
        old.append(row)

    def checked(pair):
        # Never treat a backend's output as proof. Validate domains, physical
        # constraints, control, novelty and predictions using the typed DSL.
        if pair is None:
            return None
        control, boundary = pair
        for row in pair:
            if (
                row.keys() != types.keys()
                or any(
                    _kind(row[k]) is not types[k] or row[k] not in spec["domains"][k] for k in types
                )
                or not all(test(row) is True for test in constraints)
            ):
                return None
        if (
            control == boundary
            or boundary in old
            or any(control[k] != v for k, v in spec.get("normal", {}).items())
        ):
            return None
        outcomes = _predict(tests, boundary)
        score = _score(outcomes, active)
        if not score:
            return None
        return dict(
            normal=control,
            boundary=boundary,
            control=_predict(tests, control),
            predictions=outcomes,
            score=score,
        )

    if backend == "z3" or (backend == "auto" and grid > 4096):
        from . import solver_z3

        # Reserve half the remaining time for a native search if the optional
        # binding is absent, times out, or cannot certify the optimum.
        attempt = solver_z3.search(spec, active, old, (monotonic() + deadline) / 2)
        if attempt["reason"] == "unsat":
            info.update(backend="z3", complete=True, reason="unsat")
            return None
        if attempt["reason"] == "optimal":
            result = checked(attempt["pair"])
            if result and result["score"] == attempt["score"]:
                info.update(backend="z3", explored=1, complete=True, optimal=True, reason="optimal")
                return result
            attempt["reason"] = "rejected_witness"
        info["fallback"] = "z3:" + attempt["reason"]

    pair = solver_search.search(spec, constraints, tests, active, old, max_nodes, deadline, info)
    result = checked(pair)
    if pair is not None and result is None:
        info.update(complete=False, reason="rejected_witness")
    info["optimal"] = info["complete"] and result is not None
    return result


def next_observation(spec, facts, alive, outcome):
    """Preserve the single-field API: joint measurements never collapse into a guess."""
    fields = _observation_set(spec, facts, alive, outcome, 1, 4096, 150)
    return fields[0] if fields else None


def next_observations(spec, facts, alive, outcome, *, max_nodes=4096, timeout_ms=150):
    """Request a smallest useful set of fields. Return names, never simulated values.

    A bounded search may miss useful sets. Return an empty list rather than claim
    that a larger set is minimal before completing all smaller cardinalities.
    """
    return _observation_set(spec, facts, alive, outcome, None, max_nodes, timeout_ms)


def _observation_set(spec, facts, alive, outcome, width, max_nodes, timeout_ms):
    _check(type(max_nodes) is int and 0 < max_nodes <= 1_000_000)
    _check(type(timeout_ms) is int and 0 < timeout_ms <= 60_000)
    deadline = monotonic() + timeout_ms / 1000
    types, constraints, tests = _prepare(spec)
    candidates = set(alive)
    _check(candidates <= tests.keys(), "Неизвестная гипотеза")
    if len(candidates) < 2 or outcome is None:
        return []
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

    live = {h: tests[h] for h in candidates}
    baseline = separated(_predict(live, known))
    refs = Counter(
        k
        for h in spec["hypotheses"]
        if h["id"] in live
        for k in set(solver_search.references(h["when"]))
        if k not in known
    )
    names = sorted(refs, key=lambda k: (-refs[k], k))
    domains = spec["domains"]
    affected = defaultdict(list)
    for expr, condition in zip(spec.get("constraints", []), constraints, strict=True):
        for name in set(solver_search.references(expr)):
            affected[name].append(condition)
    constrained = sorted(affected, key=lambda k: (len(domains[k]), k))

    def budget():
        nonlocal max_nodes
        max_nodes -= 1
        return max_nodes >= 0 and monotonic() < deadline

    def feasible(values):
        # Do not use the unmeasured completion to predict the original attempt.
        states = [test(values) for test in constraints]
        if False in states:
            return False
        if None not in states:
            return True
        rows = solver_search._rows(domains, constrained, values, affected, budget)
        return next(rows, None) is not None

    for size in range(1, min(len(names), width or len(names)) + 1):
        best = None
        for fields in combinations(names, size):
            total = peak = count = 0
            for values in product(*(domains[k] for k in fields)):
                if not budget():
                    return list(best[-1]) if best else sorted(fields) if peak else []
                observed = {**known, **dict(zip(fields, values, strict=True))}
                if not feasible(observed):
                    continue
                gain = separated(_predict(live, observed)) - baseline
                peak = max(peak, gain)
                total += gain
                count += 1
            if peak:
                rank = (total / count, peak, tuple(sorted(fields)))
                if best is None or rank > best:
                    best = rank
        if best:
            return list(best[-1])
    return []
