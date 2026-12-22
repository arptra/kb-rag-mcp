"""Portable, bounded backtracking with early contradiction checks and targeted witnesses."""

from collections import Counter, defaultdict
from time import monotonic


def references(expr):
    if isinstance(expr, str) and expr.startswith("$"):
        yield expr[1:]
    elif isinstance(expr, dict):
        for arg in expr["args"]:
            yield from references(arg)


def _rows(domains, names, seed, tests, budget, goal=None):
    """Iterative DFS. Check only constraints affected by each new binding."""
    values = dict(seed)
    unknown = [k for k in names if k not in values]
    if goal:
        check, target, relevant = goal
        unknown.sort(key=lambda name: name not in relevant)
    if not unknown:
        if (not goal or check(values) is target) and budget():
            yield values.copy()
        return
    indexes = [0] * len(unknown)
    depth = 0
    while depth >= 0:
        name = unknown[depth]
        if indexes[depth] == len(domains[name]):
            values.pop(name, None)
            indexes[depth] = 0
            depth -= 1
            continue
        if not budget():
            return
        values[name] = domains[name][indexes[depth]]
        indexes[depth] += 1
        if any(allowed(values) is False for allowed in tests[name]):
            continue
        if goal and name in relevant:
            partial = check(values)
            if partial is not None and partial is not target:
                continue
        if depth + 1 == len(unknown):
            if not goal or check(values) is target:
                yield values.copy()
        else:
            depth += 1


def _best(scores, controls, names, deadline, info):
    """Index projections, avoiding a quadratic product of control and boundary rows."""
    if not controls:
        return None
    if len(controls) == 1:
        scores.pop(next(iter(controls)), None)
    if not scores:
        return None
    maximum = max(scores.values())
    cases = [row for row, score in scores.items() if score == maximum]
    shared = [row for row, score in controls.items() if not score]
    bases = shared or list(controls)
    case = cases[0]
    base = next(row for row in bases if row != case)
    for i, _ in enumerate(names):
        if monotonic() >= deadline:
            info.update(complete=False, reason="timeout")
            break
        first, last = {}, {}
        for row in bases:
            key = row[:i] + row[i + 1 :]
            first.setdefault(key, row)
            last[key] = row
        for row in cases:
            key = row[:i] + row[i + 1 :]
            other = first.get(key)
            if other == row:
                other = last[key]
            if other is not None and other != row:
                return other, row
    return base, case


def search(spec, constraints, tests, active, tried, max_nodes, deadline, info):
    domains = spec["domains"]
    fixed = {k: d[0] for k, d in domains.items() if len(d) == 1}
    columns = sorted(domains.keys() - fixed.keys())
    normal = spec.get("normal", {})
    excluded = {
        tuple(old[k] for k in columns)
        for old in tried
        if all(old[k] == v for k, v in fixed.items())
    }
    check = defaultdict(list)
    for expr, allowed in zip(spec.get("constraints", []), constraints, strict=True):
        for name in set(references(expr)):
            check[name].append(allowed)
    # A short domain tends to fail sooner. Break ties by constraint degree
    # and the number of competing rules that reference the variable.
    rules = {h["id"]: set(references(h["when"])) for h in spec["hypotheses"] if h["id"] in active}
    use = Counter(k for refs in rules.values() for k in refs)
    order = sorted(columns, key=lambda k: (len(domains[k]), -len(check[k]), -use[k], k))
    info.update(nodes=0, reason="exhausted", complete=True)
    if any(test(fixed) is False for test in constraints):
        return None

    # Limit the total payload kept for projection matching on very wide models.
    max_rows = 1_000_000 // max(1, len(columns))
    scores, controls = {}, {}
    n = len(active)
    live = [tests[k] for k in rules]
    stop = max_nodes

    def budget():
        if info["nodes"] >= stop:
            if stop == max_nodes:
                info.update(complete=False, reason="node_limit")
            return False
        if monotonic() >= deadline:
            info.update(complete=False, reason="timeout")
            return False
        if info["explored"] >= max_rows:
            info.update(complete=False, reason="row_budget")
            return False
        info["nodes"] += 1
        return True

    def consider(values):
        row = tuple(values[k] for k in columns)
        if row in controls or row in scores:
            return scores.get(row, 0)
        info["explored"] += 1
        counts = Counter(yes if read(values) else no for read, yes, no in live)
        score = (n * n - sum(v * v for v in counts.values())) // 2
        if all(values[k] == v for k, v in normal.items()):
            controls[row] = score
        if score and row not in excluded:
            scores[row] = score
            return score
        return 0

    if info["combinations"] > 4096:
        # Seed a feasible control first. A naive prefix of a large Cartesian
        # product often contains millions of variations of the same outcome.
        seed = {**fixed, **normal}
        if any(allowed(seed) is False for allowed in constraints):
            return None
        base = next(_rows(domains, order, seed, check, budget), None)
        if base is None:
            return None
        consider(base)
        # Evenly populated labels maximize the number of split pairs.
        labels = len({label for _, yes, no in live for label in (yes, no)})
        size, extra = divmod(n, labels)
        bound = (n * n - labels * size * size - (2 * size + 1) * extra) // 2
        # Greedy improvement: flip the next branch and retain the best
        # witness so far as the default for all other inputs.
        current, best = base, 0
        preferred = {k: [base[k]] + [v for v in domains[k] if v != base[k]] for k in columns}
        stop = min(max_nodes, info["nodes"] + max_nodes // 2)
        for key, refs in rules.items():
            if not info["complete"] or info["nodes"] >= stop:
                break
            if not refs.intersection(columns):
                continue
            read = tests[key][0]
            target = (read, not read(current), refs)
            alternative = next(_rows(preferred, order, fixed, check, budget, target), None)
            if alternative:
                score = consider(alternative)
                if (
                    score == bound
                    and not next(iter(controls.values()))
                    and sum(base[k] != alternative[k] for k in columns) == 1
                ):
                    info["reason"] = "bound"
                    return base, alternative
                if score > best:
                    for k in columns:
                        if current[k] != alternative[k]:
                            preferred[k] = [alternative[k]] + [
                                v for v in domains[k] if v != alternative[k]
                            ]
                    current, best = alternative, score
        stop = max_nodes

    if info["complete"]:
        for values in _rows(domains, order, fixed, check, budget):
            consider(values)

    pair = _best(scores, controls, columns, deadline, info)
    if pair:
        return tuple({**fixed, **dict(zip(columns, row, strict=True))} for row in pair)
    return None
