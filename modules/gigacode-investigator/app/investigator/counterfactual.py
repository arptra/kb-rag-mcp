"""Bounded interventions on synthetic inputs. These receipts never resolve an incident."""

import time

from . import solver, trial
from .common import dump


class _Stop(Exception):
    """Stop shrinking without turning missing data into a negative observation."""


async def _ddmin(fields, probe):
    """Try subsets and complements, ending with every single-field removal.

    probe returns True only for a measured reproduction. An infeasible input
    returns None and cannot certify 1-minimality.
    """
    current = tuple(fields)
    granularity = 2
    while len(current) > 1:
        n = len(current)
        chunks = [
            current[i * n // granularity : (i + 1) * n // granularity] for i in range(granularity)
        ]
        for chunk in chunks:
            if await probe(chunk):
                current, granularity = chunk, 2
                break
        else:
            decisive = True
            for chunk in chunks:
                removed = set(chunk)
                complement = tuple(k for k in current if k not in removed)
                reproduced = await probe(complement)
                if reproduced:
                    current, granularity = complement, max(2, granularity - 1)
                    break
                if reproduced is None:
                    decisive = False
            else:
                if granularity == n:
                    return current, decisive
                granularity = min(n, granularity * 2)
    return current, True


def _seed(co, q, state):
    """Revalidate the original worker receipt before reusing its fixture."""
    test = state.get("test")
    if not test or state.get("pending") or state.get("conflict") or state.get("disputed_fields"):
        return None
    name = test.get("source")
    source = co.sources.get(name, {})
    if (
        source.get("kind") != "git"
        or test.get("check") not in source.get("checks", {})
        or test.get("check") not in co.catalog.get(name, {}).get("checks", [])
    ):
        return None
    for run in reversed(state.get("trials", [])):
        if (
            run.get("status") != "matched"
            or not run.get("supported")
            or run.get("actual") == run.get("actual_control")
            or state.get("deployed", run["sha"]) != run["sha"]
            or test.get("revision", run["sha"]) != run["sha"]
            or run["id"] in state.get("recheck_trials", [])
            or run["source"] != name
            or run["check"] != test["check"]
        ):
            continue
        changed = sorted(k for k in run["normal"] if run["normal"][k] != run["boundary"][k])
        if len(changed) < 2:
            return None
        row = next(
            (
                r
                for r in co.c.rows(q["id"])
                if r["q"] == q["id"] and r["kind"] == "test" and r["id"] == run["id"]
            ),
            None,
        )
        if row is None:
            return None
        pinned = dict(test, revision=run["sha"])
        solution = {k: run[k] for k in ("normal", "boundary", "control", "predictions", "score")}
        original = trial.record(pinned, solution, co.c.receipt(row), run["contour"])
        if original["status"] != "matched" or any(
            original[k] != run[k] for k in ("id", "actual", "actual_control", "input")
        ):
            return None
        for outcome in (run["actual"], run["actual_control"]):
            if (
                outcome.casefold() in {"unknown", "none", "null", "неизвестно"}
                or "[скрыто]" in outcome
            ):
                return None
        return run, pinned, changed
    return None


def _feasible(model, values):
    domains = model["domains"]
    return (
        domains.keys() == values.keys()
        and all(any(dump(v) == dump(item) for item in domains[k]) for k, v in values.items())
        and all(solver.evaluate(c, values) is True for c in model.get("constraints", []))
    )


async def _replay(co, q, seed, test, candidate):
    """Reproduce the original boundary as the new control on every intervention."""
    target = seed["actual"]
    solution = {
        "normal": seed["boundary"],
        "boundary": candidate,
        "control": {"replay_kept": target, "replay_restored": target},
        "predictions": {"replay_kept": target, "replay_restored": seed["actual_control"]},
        "score": 1,
    }
    prefix = f"replay:{seed['id']}:"
    raw = trial.build(test, solution, artifact_prefix=prefix)
    receipts = []
    await co.checks(q, {"checks": [raw]}, batch=1, receipts=receipts)
    receipt = receipts[0] if len(receipts) == 1 else None
    return trial.record(test, solution, receipt, seed["contour"], artifact_prefix=prefix)


async def advance(co, q):
    """Shrink one divergent fixture per question, using the coordinator's journal and limits."""
    state = q.get("active")
    limit = co.cfg.get("replay_max_checks", 4)
    if not state or type(limit) is not int or not 1 <= limit <= 24:
        return False
    log = state.get("replay")
    if log and log["status"] != "running":
        return False
    try:
        seed = _seed(co, q, state)
        if not seed:
            return False
        run, test, fields = seed
        model = state["model"]
        if not all(_feasible(model, run[key]) for key in ("normal", "boundary")):
            return False
    except (ValueError, KeyError, TypeError, RecursionError):
        return False
    if log and log["base"] != run["id"]:
        return False
    if not log:
        log = state["replay"] = dict(
            base=run["id"],
            sha=run["sha"],
            source=run["source"],
            check=run["check"],
            contour=run["contour"],
            changed=fields,
            retained=fields,
            runs=[],
            status="running",
        )
    before = len(log["runs"])
    memo = {tuple(r["retained"]): r["result"] == "kept" for r in log["runs"]}
    remaining = limit * 16  # Bound CPU even when most subsets violate a constraint.

    async def probe(retained):
        nonlocal remaining
        if retained in memo:
            return memo[retained]
        remaining -= 1
        if remaining < 0 or time.time() >= co.c.deadline:
            raise _Stop("исчерпан бюджет поиска")
        candidate = {**run["normal"], **{k: run["boundary"][k] for k in retained}}
        if not _feasible(model, candidate):
            memo[retained] = None
            return None
        if retained and () not in memo:
            # First swap both inputs. Catch order-dependent checks before shrinking.
            await probe(())
        if len(log["runs"]) >= limit:
            raise _Stop("исчерпан бюджет повторных тестов")
        used = sum(e["owner"] == q["id"] for e in co.evidence(q))
        if used + 2 >= co.cfg["checks_per_question"] or time.time() >= co.c.deadline:
            raise _Stop("достигнут общий лимит с резервом на чтение истории")
        co.c.save(q)
        entry = await _replay(co, q, run, test, candidate)
        keep = entry["supported"] == ["replay_kept"]
        restored = entry["supported"] == ["replay_restored"]
        if not (restored or (keep and retained)):
            log["status"] = "inconclusive"
            log["runs"].append(dict(id=entry["id"], retained=list(retained), result="unknown"))
            raise _Stop("не подтверждены контроль, исход или привязка теста к входу и SHA")
        # Only the original hypotheses made predictions before the intervention.
        predictions = solver.predictions(model, candidate)
        contradicted = sorted(
            hid
            for hid in run["supported"]
            if predictions.get(hid) is not None and predictions[hid] != entry["actual"]
        )
        log["runs"].append(
            dict(
                id=entry["id"],
                retained=list(retained),
                result="kept" if keep else "restored",
                contradicted=contradicted,
            )
        )
        if keep:
            log["retained"] = list(retained)
        co.c.save(q)
        memo[retained] = keep
        return keep

    try:
        best, minimal = await _ddmin(fields, probe)
        log.update(retained=list(best), status="minimal" if minimal else "partial")
        if not minimal:
            log["reason"] = "ограничения модели исключают часть одиночных проверок"
    except _Stop as exc:
        if log["status"] == "running":
            log["status"] = "partial"
        log["reason"] = str(exc)
    except (ValueError, RecursionError):
        log.update(status="inconclusive", reason="не удалось проверить вход или формат ответа")
    co.c.save(q)
    co.c.event(q["id"], narrative(q)[0])
    return len(log["runs"]) > before and log["status"] != "inconclusive"


def view(q):
    """Expose only the active build. Do not copy submitted values into prompts."""
    state = q.get("active") or {}
    log = state.get("replay")
    if (
        not log
        or state.get("deployed", log["sha"]) != log["sha"]
        or log["base"] in state.get("recheck_trials", [])
    ):
        return None
    status = log["status"]
    if state.get("conflict") or state.get("disputed_fields"):
        status = "inconclusive"
    return dict(
        synthetic_only=True,
        status=status,
        base=log["base"],
        sha=log["sha"],
        changed_count=len(log["changed"]),
        retained=log["retained"][:24] if status == "minimal" else [],
        retained_count=len(log["retained"]) if status == "minimal" else None,
        reason=log.get("reason", ""),
        contradicted=sorted({h for r in log["runs"] for h in r.get("contradicted", [])}),
        runs=[{"id": r["id"], "result": r["result"]} for r in log["runs"]],
    )


def narrative(q):
    info = view(q)
    if not info:
        return []
    label = f"Контрфактическая проверка · {info['base']} · SHA {info['sha']}"
    if info["status"] == "minimal":
        kept = ", ".join(info["retained"])
        if info["retained_count"] > len(info["retained"]):
            kept += " и другие"
        result = (
            f"Для воспроизведения оставлено {info['retained_count']} из {info['changed_count']} "
            f"изменений ({kept}). Возврат каждого из них по отдельности восстанавливает "
            "контрольный результат. Проверена минимальность по одному полю."
        )
    else:
        reason = info["reason"] or "недостаточно согласованных наблюдений"
        result = f"Минимальность не подтверждена ({reason})."
    if info["contradicted"]:
        result += " Расхождение с прогнозом версий " + ", ".join(info["contradicted"][:8]) + "."
    refs = ", ".join(r["id"] for r in info["runs"] if r["id"])
    return [
        f"{label} · {result}",
        f"Повторные тесты · {refs or 'нет квитанций'}. "
        "Синтетический сценарий сам по себе не подтверждает причину операции.",
    ]
