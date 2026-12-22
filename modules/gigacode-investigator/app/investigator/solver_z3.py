"""Optional finite-domain optimization. Every call owns an independent Z3 context."""

from collections import defaultdict
from time import monotonic


def search(spec, active, tried, deadline):
    try:
        import z3
        from z3 import Z3Exception
    except (ImportError, OSError, RuntimeError):
        return dict(reason="unavailable")
    try:
        return _optimize(z3, spec, active, tried, deadline)
    except TimeoutError:
        return dict(reason="timeout")
    except (AttributeError, TypeError, RuntimeError, ValueError, OSError, KeyError, Z3Exception):
        return dict(reason="backend_error")


def _family(value):
    return type(value) if type(value) in (str, bool) else int


def _optimize(z, spec, active, tried, deadline):
    def remaining():
        ms = int((deadline - monotonic()) * 1000)
        if ms <= 0:
            raise TimeoutError
        return ms

    remaining()
    ctx = z.Context()
    optimizer = z.Optimize(ctx=ctx)
    domains = spec["domains"]
    rules = [h for h in spec["hypotheses"] if h["id"] in active]
    constraints = spec.get("constraints", [])
    kinds = {k: _family(v[0]) for k, v in domains.items()}
    # Encode numeric and Unicode values as exact ordered ranks. This finite
    # DSL has comparisons but no arithmetic. No floating-point conversion or
    # unsupported SMT string comparison is needed.
    literals = {int: set(), str: set()}

    def collect(expr):
        if isinstance(expr, dict):
            for arg in expr["args"]:
                collect(arg)
        elif type(expr) is not bool and not (isinstance(expr, str) and expr.startswith("$")):
            literals[_family(expr)].add(expr)

    for key, values in domains.items():
        if kinds[key] is not bool:
            literals[kinds[key]].update(values)
    for expr in constraints:
        collect(expr)
    for rule in rules:
        collect(rule["when"])
    ranks = {
        kind: {value: i for i, value in enumerate(sorted(values))}
        for kind, values in literals.items()
    }

    def literal(value):
        kind = _family(value)
        if kind is bool:
            return z.BoolVal(value, ctx=ctx)
        return z.IntVal(ranks[kind][value], ctx=ctx)

    def compile_expr(expr, row):
        remaining()
        if isinstance(expr, str) and expr.startswith("$"):
            return kinds[expr[1:]], row[expr[1:]]
        if not isinstance(expr, dict):
            return _family(expr), literal(expr)
        op = expr["op"]
        parts = [compile_expr(arg, row) for arg in expr["args"]]
        values = [v for _, v in parts]
        if op == "and":
            return bool, z.And(values)
        if op == "or":
            return bool, z.Or(values)
        if op == "not":
            return bool, z.Not(values[0])
        if parts[0][0] is not parts[1][0]:
            return bool, literal(op == "ne")
        a, b = values
        if op == "eq":
            return bool, a == b
        if op == "ne":
            return bool, a != b
        if op == "lt":
            return bool, a < b
        if op == "le":
            return bool, a <= b
        if op == "gt":
            return bool, a > b
        return bool, a >= b

    def make_row(label):
        row = {}
        for i, (key, domain) in enumerate(domains.items()):
            ctor = z.Bool if kinds[key] is bool else z.Int
            x = row[key] = ctor(f"{label}_{i}", ctx=ctx)
            equalities = []
            for value in domain:
                remaining()
                equalities.append(x == literal(value))
            optimizer.add(z.Or(equalities))
        for expr in constraints:
            optimizer.add(compile_expr(expr, row)[1])
        return row

    control, boundary = make_row("control"), make_row("case")
    for name, value in spec.get("normal", {}).items():
        optimizer.add(control[name] == literal(value))
    for old in tried:
        remaining()
        if all(old[name] in domains[name] for name in domains):
            optimizer.add(z.Or([boundary[k] != literal(v) for k, v in old.items()]))
    differences = z.Sum([z.If(boundary[k] != control[k], 1, 0) for k in domains])
    optimizer.add(differences > 0)
    choices = defaultdict(list)
    baseline = []
    codes = {}
    for rule in rules:
        present = compile_expr(rule["when"], boundary)[1]
        choices[rule["then"]].append(present)
        choices[rule["else"]].append(z.Not(present))
        yes, no = (codes.setdefault(rule[k], len(codes)) for k in ("then", "else"))
        baseline.append(z.If(compile_expr(rule["when"], control)[1], yes, no))

    # Sum squares of marker counts as sums of successive odd numbers.
    # This keeps the objectives linear in the number of hypotheses without
    # enumerating their Cartesian pairs or multiplying symbolic expressions.
    costs = []
    for group in choices.values():
        count = z.Sum([z.If(term, 1, 0) for term in group])
        for i in range(1, len(group) + 1):
            remaining()
            costs.append(z.If(count >= i, 2 * i - 1, 0))
    split = len(rules) ** 2 - z.Sum(costs)
    optimizer.add(split > 0)
    same = z.And([v == baseline[0] for v in baseline[1:]])
    objectives = [
        optimizer.maximize(split),
        optimizer.maximize(z.If(same, 1, 0)),
        optimizer.minimize(differences),
    ]
    optimizer.set(timeout=remaining(), rlimit=2_000_000)
    status = optimizer.check()
    if status == z.unsat:
        return dict(reason="unsat")
    if status != z.sat or any(not h.lower().eq(h.upper()) for h in objectives):
        return dict(reason="unknown")
    model = optimizer.model()

    def decode(row):
        result = {}
        for key, x in row.items():
            remaining()
            v = model.eval(x)
            kind = kinds[key]
            if kind is bool:
                if not (z.is_true(v) or z.is_false(v)):
                    raise ValueError("Unbound boolean")
                result[key] = z.is_true(v)
            else:
                idx = v.as_long()
                result[key] = {ranks[kind][item]: item for item in domains[key]}[idx]
        return result

    return dict(
        reason="optimal",
        pair=(decode(control), decode(boundary)),
        score=model.eval(split).as_long() // 2,
    )
