"""Append-only model evolution. A new search space cannot invent historical forecasts."""

from copy import deepcopy

from . import solver
from .common import digest, dump

_KEYS = {"hypotheses", "probes", "test", "domains", "fields", "constraints"}


def expand(old, extra):
    """Build a candidate without mutating a running or rejected model."""
    if (
        not isinstance(extra, dict)
        or set(extra) - _KEYS
        or any(
            not isinstance(extra.get(k, []), list) for k in ("hypotheses", "probes", "constraints")
        )
        or any(not isinstance(extra.get(k, {}), dict) for k in ("domains", "fields"))
    ):
        raise ValueError("Разрешены hypotheses, probes, test, domains, fields и constraints")
    model = deepcopy(old)
    added = extra.get("domains", {})
    new_keys = added.keys() - old["domains"].keys()
    for name, items in added.items():
        if not isinstance(items, list) or not items:
            raise ValueError("Укажите значения расширенного домена")
        if name in new_keys:
            model["domains"][name] = list(items)
        else:
            before = old["domains"][name]
            previous = set(map(dump, before))
            if not previous <= set(map(dump, items)):
                raise ValueError("Нельзя заменять или сужать ранее заданный домен")
            model["domains"][name] = before + [v for v in items if dump(v) not in previous]
    if not extra.get("fields", {}).keys() <= new_keys:
        raise ValueError("Нельзя переименовывать поля ранее записанных переменных")
    if extra.get("fields"):
        model.setdefault("fields", {}).update(extra["fields"])
    if extra.get("constraints"):
        existing = {dump(c) for c in model.get("constraints", [])}
        for c in extra["constraints"]:
            if dump(c) not in existing:
                model.setdefault("constraints", []).append(c)
                existing.add(dump(c))
    if new_keys:
        # The old fixture has no slots for these inputs. It remains in the journal.
        model.pop("test", None)
    model["hypotheses"].extend(extra.get("hypotheses", []))
    model.setdefault("probes", []).extend(extra.get("probes", []))
    return model, bool(new_keys)


def audit(s, model):
    """Reject falsified constraints. Require fresh tests for newly unobserved inputs."""
    old = s["model"]
    invalidated = set(s.get("recheck_trials", []))
    constraints = model.get("constraints", [])[len(old.get("constraints", [])) :]
    if not constraints and model["domains"].keys() == old["domains"].keys():
        return sorted(invalidated)
    for state in (s.get("attempts") or {"": s}).values():
        facts = {k: v["value"] for k, v in state["observed"].items()}
        if any(solver.evaluate(c, facts) is False for c in constraints):
            raise ValueError("Ограничение противоречит фактам исходной попытки")
    for run in s["trials"]:
        for row in (run["normal"], run["boundary"]):
            if row.keys() != model["domains"].keys():
                invalidated.add(run["id"])
            if any(solver.evaluate(c, row) is False for c in constraints):
                raise ValueError("Ограничение исключает ранее проверенный вход")
    return sorted(invalidated)


def commit(s, model, extra, receipt_id, count, recheck):
    """Retain the original model and the complete ordered delta for each transition."""
    version = s.get("model_version", 1) + 1
    old = s["model"]
    s.setdefault("initial_model", old)
    s["model_version"] = version
    s["recheck_trials"] = recheck
    s["model"] = model
    s.setdefault("extensions", []).append(
        dict(
            id=receipt_id,
            version=version,
            previous_digest=digest(old),
            model_digest=digest(model),
            delta=deepcopy(extra),
            hypotheses=[h["id"] for h in extra.get("hypotheses", [])],
            probes=count,
            recheck_trials=recheck,
        )
    )
