"""Select a reachable counterexample and check the incident against independent records."""

import asyncio
import json
import re
import time

from . import (
    branches,
    evolution,
    fixture,
    incident,
    provenance,
    resolver,
    search_policy,
    solver,
    trial,
)
from .common import digest, dump
from .discovery import words


def _window(s, query, limit=24):
    """Stratify a bounded prompt by predicted outcome before filling it with similar rivals."""
    alive = set(s["alive"])
    candidates = [h for h in s["model"]["hypotheses"] if h["id"] in alive]
    if len(candidates) <= limit:
        return candidates
    mechanisms = set(s["mechanisms"])
    groups = {}
    for h in candidates:
        hid = h["id"]
        key = (s["predictions"][hid], hid in mechanisms)
        groups.setdefault(key, []).append(h)
    # Give each competing prediction, including unknown, one slot when possible.
    leaders = [search_policy.diverse(group, query, 1)[0] for group in groups.values()]
    if len(leaders) >= limit:
        return search_policy.diverse(leaders, query, limit)
    selected = {h["id"] for h in leaders}
    rest = [h for h in candidates if h["id"] not in selected]
    return leaders + search_policy.diverse(rest, query, limit - len(leaders))


def view(q):
    """Bound model context. Keep complete receipts and the model in the local journal."""
    if not (s := q.get("active")):
        return None
    alive = set(s["alive"])
    visible = _window(s, q.get("quote", ""))
    keys = {h["id"] for h in visible}
    return {
        **{k: s[k] for k in ("observed", "unknown", "conflict", "missing")},
        "model_version": s.get("model_version", 1),
        "versions": s.get("versions", {}),
        "needed_fields": s.get("needed_fields", []),
        "attempts": {
            attempt: {
                **{
                    k: row.get(k)
                    for k in (
                        "observed",
                        "unknown",
                        "versions",
                        "deployed",
                        "conflict",
                        "missing",
                        "disputed_fields",
                        "needed_fields",
                    )
                },
                "alive": [hid for hid in row["alive"] if hid in keys],
                "alive_total": len(row["alive"]),
                "probes": row["probe_ids"],
                "predictions": {hid: row["predictions"][hid] for hid in keys},
            }
            for attempt, row in s.get("attempts", {}).items()
        },
        "alive": sorted(keys),
        "alive_total": len(alive),
        "mechanisms": [hid for hid in s["mechanisms"] if hid in keys],
        "predictions": {hid: s["predictions"][hid] for hid in keys},
        "hypotheses": visible,
        "domains": s["model"]["domains"],
        "fields": s["model"].get("fields", {}),
        "constraints": s["model"].get("constraints", []),
        "recheck_trials": s.get("recheck_trials", []),
        "trials": [
            {
                **{k: r[k] for k in ("id", "sha", "score", "actual_control", "actual", "status")},
                "supported": sorted(keys.intersection(r["supported"])),
            }
            for r in s["trials"][-8:]
        ],
        "probes": [
            {
                **{
                    k: p.get(k)
                    for k in (
                        "id",
                        "source",
                        "field",
                        "fact",
                        "value",
                        "channel",
                        "attempt",
                        "score",
                        "conflict",
                    )
                },
                "supported": sorted(keys.intersection(p["supported"])),
                "unknown": sorted(keys.intersection(p.get("unknown", []))),
            }
            for p in s["probes"][-10:]
        ],
        "coverage": s.get("coverage", [])[:8],
        "search": s.get("search"),
    }


def _history(co, q):
    for row in co.c.rows(q["id"]):
        if row["q"] != q["id"] or row["kind"] not in {"lookup", "call"} or not row["result"]:
            continue
        intent = json.loads(row["intent"])
        if co.history(intent["source"], intent["action"]):
            yield intent["source"], co.c.receipt(row)


def multi_attempt(q):
    return len((q.get("active") or {}).get("attempts", {})) > 1


def _scope(s, attempt):
    row = s["attempts"][attempt]
    scoped = dict(s)
    for k in ("attempts", "binding", "deployed"):
        scoped.pop(k, None)
    scoped.update(row)
    scoped["scoped"] = True
    scoped["probes"] = [p for p in s["probes"] if p.get("attempt") == attempt]
    scoped["trials"] = _current(scoped) if scoped.get("deployed") else []
    return scoped


def scoped_question(q, attempt):
    """Project a question for verification. Never save a projection over the original."""
    if not isinstance(attempt, str) or attempt not in q["active"].get("attempts", {}):
        raise ValueError("Нет первичной записи для этой попытки")
    return dict(q, attempt=attempt, active=_scope(q["active"], attempt))


def _observe(co, q, s):
    s.setdefault("model_version", 1)
    rows = incident.index(co, q, s, _history(co, q))
    previous = s.pop("deployed", None)
    s.pop("binding", None)
    if len(rows) > 1:
        if branch := s.get("branch"):
            # A different revision needs its own read of the same expression.
            matches = branches.mine(co.evidence(q), q["id"])
            for row in rows.values():
                found = [
                    b
                    for b in matches
                    if b["sha"] == row.get("deployed")
                    and all(b[k] == branch[k] for k in ("path", "source", "when"))
                ]
                if len(found) == 1:
                    row["branch"] = found[0]
        s["attempts"] = rows
        # The aggregate is deliberately not a synthetic event. Do not select
        # amounts, timings, versions or predictions from a preferred attempt.
        s.update(
            observed={},
            disputed_fields=[],
            unknown=sorted(s["model"]["domains"]),
            predictions={h["id"]: None for h in s["model"]["hypotheses"]},
            versions={},
            version_evidence={},
            version_conflicts=[],
            attempt="",
        )
        revisions = {v.get("deployed") for v in rows.values()}
        if len(revisions) == 1 and None not in revisions:
            s["deployed"] = revisions.pop()
    else:
        s.pop("attempts", None)
        s.update(next(iter(rows.values())))
    if s.get("deployed") != previous and not s.get("pending"):
        s.pop("test_stop", None)
    if s["trials"]:
        s["coverage"] = search_policy.ochiai(_current(s))


def _current(s):
    recheck = set(s.get("recheck_trials", []))
    test = s.get("model", {}).get("test", {})
    return [
        t
        for t in s["trials"]
        if t["id"] not in recheck
        and (not s.get("deployed") or t["sha"] == s["deployed"])
        and (not test or t["source"] == test.get("source"))
    ]


def _reconcile(s, p):
    # A human-readable prediction cannot resolve an unknown operand of a
    # machine condition. A truly independent field (e.g. ack_id) is separate.
    value = p["value"]
    if value is None:
        p["supported"] = []
        return
    actual = value if isinstance(value, str) else dump(value)
    if p["field"] == s["model"].get("outcome_field"):
        p["supported"] = [
            hid
            for hid, expected in s["predictions"].items()
            if p["expected"].get(hid) == p["field"] + "=" + actual and expected == actual
        ]
        p["unknown"] = [
            hid
            for hid, expected in s["predictions"].items()
            if hid not in p["expected"] or expected is None
        ]


def _resolve(s):
    if not s.get("attempts"):
        return _resolve_one(s)
    for attempt, row in s["attempts"].items():
        scope = _scope(s, attempt)
        _resolve_one(scope)
        row.update(
            {k: scope[k] for k in ("alive", "conflict", "mechanisms", "missing", "needed_fields")}
        )
        row["probe_ids"] = [p["id"] for p in scope["probes"]]
    rows = s["attempts"].values()
    s["alive"] = sorted({hid for row in rows for hid in row["alive"]})
    s["mechanisms"] = sorted({hid for row in rows for hid in row["mechanisms"]})
    s["conflict"] = any(row["conflict"] for row in rows)
    first = min(rows, key=lambda row: (not row["conflict"], len(row["alive"]) == 1, row["attempt"]))
    s["missing"] = f"Попытка {first['attempt']} · {first['missing']}"
    s["needed_fields"] = first["needed_fields"]
    s["needed_attempt"] = first["attempt"]


def _resolve_one(s):
    # Local runs narrow a mechanism on one revision. Only primary history can
    # discriminate causes of the actual attempt, even if the local run succeeds.
    ids = [h["id"] for h in s["model"]["hypotheses"]]
    mechanisms, alive = set(ids), set(ids)
    for result in _current(s):
        if result["supported"]:
            # Later hypotheses did not predict this run, so it cannot exclude them.
            mechanisms.intersection_update(
                set(result["supported"]) | (set(ids) - result["predictions"].keys())
            )
    for proof in s["probes"]:
        proof["unknown"] = (
            sorted(set(ids) - proof["expected"].keys()) if proof["value"] is not None else []
        )
        _reconcile(s, proof)
        if proof["value"] is not None:
            alive.intersection_update(proof["supported"] + proof.get("unknown", []))
    s["conflict"] = bool(
        s["disputed_fields"]
        or any(p.get("conflict") for p in s["probes"])
        or not mechanisms
        or not alive
        or not mechanisms & alive
    )
    s["mechanisms"] = sorted(mechanisms)
    s["alive"] = sorted(alive if alive else ids)
    remaining = resolver.rank(s["model"].get("probes"), s["alive"], history=s["probes"])
    unknown_outcome = next(
        (
            p
            for p in s["probes"]
            if p["field"] == s["model"].get("outcome_field") and p.get("unknown")
        ),
        None,
    )
    s["needed_fields"] = []
    if s["disputed_fields"]:
        field = s["disputed_fields"][0]
        s["missing"] = f"Значение {field} в первичной записи спорной попытки"
    elif s["conflict"]:
        s["missing"] = (
            "Трасса исходной попытки с фактически выполненной веткой обработчика и её SHA"
        )
    elif len(s["alive"]) == 1:
        s["missing"] = (
            "Запись исполнения обработчика на SHA исходной попытки для проверки оставшейся версии"
        )
    elif s["unknown"] and unknown_outcome:
        actual = unknown_outcome["value"]
        variables = solver.next_observations(
            s["model"],
            {k: v["value"] for k, v in s["observed"].items()},
            s["alive"],
            actual if isinstance(actual, str) else dump(actual),
        )
        if variables:
            fields = s["model"].get("fields", {})
            s["needed_fields"] = [fields.get(v, v) for v in variables]
            label = "Значение поля" if len(variables) == 1 else "Значения полей"
            s["missing"] = f"{label} {', '.join(s['needed_fields'])} в первичной записи"
        else:
            s["missing"] = "Идентификатор выполненной ветки в трассе исходного обработчика"
    elif remaining:
        s["missing"] = remaining[0]["fact"]
    else:
        s["missing"] = s["model"].get("missing") or (
            f"Значение {s['unknown'][0]} в исходной попытке"
            if s["unknown"]
            else "Фактически выполненная ветка обработчика в трассе исходной попытки"
        )


def _room(co, q):
    return (
        time.time() < co.c.deadline
        and sum(e["owner"] == q["id"] for e in co.evidence(q)) < co.cfg["checks_per_question"]
    )


def _validate(model):
    solver.validate(model)
    fields = model.get("fields", {})
    if (
        not isinstance(fields, dict)
        or not fields.keys() <= model["domains"].keys()
        or any(
            not isinstance(v, str) or not re.fullmatch(r"[\w.-]{1,64}", v) for v in fields.values()
        )
    ):
        raise ValueError("В fields нужны имена полей из первичной записи")
    outcome = model.get("outcome_field")
    if outcome is not None and (
        not isinstance(outcome, str) or not re.fullmatch(r"[\w.-]{1,64}", outcome)
    ):
        raise ValueError("Нужно имя выходного поля")
    if set(model) - {
        "domains",
        "constraints",
        "normal",
        "hypotheses",
        "fields",
        "probes",
        "test",
        "outcome_field",
        "missing",
    }:
        raise ValueError("Недопустимые поля модели. Значения фактов поступают только из истории.")
    if "test" in model and not isinstance(model["test"], dict):
        raise ValueError("Нужен объект test или модель без теста")
    if "missing" in model and (
        not isinstance(model["missing"], str) or len(model["missing"]) > 560
    ):
        raise ValueError("Укажите одно недостающее наблюдение")
    ids = [h["id"] for h in model["hypotheses"]]
    model["probes"] = [
        p for p in resolver.rank(model.get("probes"), ids) if set(p["expected"]) <= set(ids)
    ]
    if not model.get("test") and not model["probes"] and not outcome:
        raise ValueError("Нужен исполнимый тест или прогноз для первичной записи")


def revision_read(q, owned):
    """Re-open the handler on the recorded build if the audit arrived after checkout."""
    s = q.get("active") or {}
    if multi_attempt(q):
        for attempt in s["attempts"]:
            if read := revision_read(scoped_question(q, attempt), owned):
                return read
        return None
    sha = s.get("deployed")
    if not sha or "sha" in s.get("disputed_fields", []):
        return None
    binding = s.get("branch") or s.get("model", {}).get("test", {})
    reads = [r for r in owned if r.get("git") and r["action"].get("action") == "read"]
    for row in reversed(reads):
        job = row["action"]
        service = s.get("services", {}).get(row["source"], row["source"])
        if s.get("versions") and provenance.revision(s["versions"], service) != sha:
            continue
        if row.get("code") or row["version"] == sha:
            continue
        if binding and (
            binding.get("source") != row["source"]
            or binding.get("path", job["path"]) != job["path"]
        ):
            continue
        if any(
            r["source"] == row["source"]
            and r["action"].get("path") == job["path"]
            and r["action"].get("line") == job.get("line")
            and sha in (r.get("version"), r.get("source_version"))
            for r in reads
        ):
            continue
        return dict(
            source=row["source"],
            action="read",
            path=job["path"],
            line=job.get("line", 1),
            revision=sha,
            artifact="Чтение обработчика на SHA из истории исходной попытки",
        )
    return None


def coverage_read(q, owned):
    """Suggest a Git read on a revision for which the harness supplied coverage."""
    s = q.get("active")
    if not s or not s.get("coverage"):
        return None
    revisions = {(run["source"], run["sha"]) for run in _current(s) if run.get("code") == 0}
    for hit in s.get("coverage", []):
        path, line = hit["path"], hit["line"]
        if (hit["source"], hit["sha"]) not in revisions or hit["score"] <= 0:
            continue
        if (
            not trial.SHA.fullmatch(hit["sha"])
            or not re.fullmatch(r"[\w./$-]+", path)
            or path.startswith(("/", "-"))
            or ".." in path.split("/")
            or line < 1
        ):
            continue
        start = max(1, line - 4)
        if any(
            e["source"] == hit["source"]
            and (e.get("version") or e.get("source_version")) == hit["sha"]
            and e["action"].get("action") == "read"
            and e["action"].get("path") == path
            and (
                e["action"].get("line") == start
                or (not e.get("code") and f"{path}:{line}:" in e.get("out", ""))
            )
            for e in owned
        ):
            continue
        return dict(
            source=hit["source"],
            action="read",
            path=path,
            line=start,
            revision=hit["sha"],
            artifact=f"Проверка строки по покрытию · Ochiai {hit['score']}",
        )
    return None


def _targets(co, q, s):
    """Test contracts must be backed by a checkout and a read belonging to this question."""
    if "sha" in s["disputed_fields"]:
        return {}
    targets = {}
    for row in co.evidence(q):
        if (
            row["owner"] != q["id"]
            or not row.get("git")
            or row["code"]
            or row["action"]["action"] != "read"
            or not row.get("out")
        ):
            continue
        source = row["source"]
        entry = co.catalog.get(source, {})
        service = s.get("services", {}).get(source, source)
        if s.get("versions"):
            sha = provenance.revision(s["versions"], service)
        else:
            sha = s.get("deployed") or entry.get("version")
        if not entry.get("checks") or not sha or sha != row["version"]:
            continue
        branch = s.get("branch")
        if branch and (branch["source"] != source or branch["sha"] != sha):
            continue
        targets[source] = dict(revision=sha, checks=entry["checks"])
    return targets


def extend(co, q, receipt_id, extra):
    """Append falsifiable alternatives. Do not retrospectively predict earlier outcomes."""
    s = q.get("active")
    if (
        not s
        or not extra
        or s.get("pending")
        or any(e["id"] == receipt_id for e in s.get("extensions", []))
    ):
        return False
    try:
        old = s["model"]
        added = extra.get("hypotheses", []) if isinstance(extra, dict) else []
        model, new_inputs = evolution.expand(old, extra)
        if "test" in extra:
            test = extra["test"]
            if not isinstance(test, dict) or not isinstance(test.get("source"), str):
                raise ValueError("Нужна проверка прочитанного обработчика")
            target = _targets(co, q, s).get(test["source"])
            if (
                not target
                or test.get("check") not in target["checks"]
                or test.get("revision") != target["revision"]
            ):
                raise ValueError("Нужна разрешённая проверка на прочитанной ревизии")
            if (not new_inputs and any(run["supported"] for run in _current(s))) or old.get(
                "test"
            ) == test:
                raise ValueError("Повтор или замена уже подтверждённого эксперимента")
            model["test"] = test
        _validate(model)
        seen = set()
        for i, h in enumerate(model["hypotheses"]):
            key = digest([h["when"], h["then"], h["else"]])
            if key in seen and i >= len(old["hypotheses"]):
                raise ValueError("Такое условие уже проверяется")
            seen.add(key)
        unique = {}
        for p in model["probes"]:
            key = digest(
                [
                    p["source"],
                    p["field"],
                    p["action"],
                    p.get("query"),
                    p.get("tool"),
                    p.get("arguments"),
                ]
            )
            unique.setdefault(key, p)
        model["probes"] = list(unique.values())
        count = len(model["probes"]) - len(old.get("probes", []))
        if (
            not added
            and count <= 0
            and "test" not in extra
            and all(old.get(k) == model.get(k) for k in ("domains", "fields", "constraints"))
        ):
            return False
        recheck = evolution.audit(s, model)
    except (ValueError, RecursionError) as exc:
        q["notes"].append("Расширение отклонено · " + str(exc)[:220])
        return False
    evolution.commit(s, model, extra, receipt_id, count, recheck)
    if new_inputs:
        s.pop("attachment_attempts", None)
        s.pop("test", None)
    if "test" in extra:
        s["extensions"][-1]["test"] = extra["test"]
        co.c.event(
            q["id"], f"Подключаю проверку {test['source']} · {test['check']} · {test['revision']}"
        )
    if added or any(k in extra for k in ("domains", "fields", "constraints", "test")):
        s.pop("test_stop", None)
        s.pop("test_stops", None)
    _observe(co, q, s)
    _resolve(s)
    co.c.save(q)
    co.c.event(
        q["id"],
        f"Добавлено версий {len(added)} · независимых проверок {count} · открыто {len(s['alive'])}",
    )
    return True


async def _design(co, q):
    """A new checkout or a primary record can make a previously invalid model feasible."""
    if not co.cfg.get("active_experiments", True) or not co.cfg.get("experiment_passes", 2):
        return
    # A previous empty model response must not block a later, verified Git read.
    try:
        prepared = fixture.prepare(co, q)
        if prepared:
            model, branch = prepared
            _validate(model)
    except (ValueError, RecursionError) as exc:
        msg = "Шаблон эксперимента отклонён · " + str(exc)[:220]
        if msg not in q["notes"]:
            co.c.event(q["id"], msg)
            q["notes"].append(msg)
        return
    if prepared:
        co.c.event(q["id"], f"Использую разрешённый шаблон · {model['test']['check']}")
        _accept(co, q, model, branch, branch["evidence"], configured=True)
        return
    count = q.get("design_count", 0)
    if count >= co.cfg.get("experiment_passes", 2):
        return
    targets = {k: v.get("checks") for k, v in co.catalog.items() if v.get("checks")}
    history = [r["id"] for _, r in _history(co, q)]
    # Avoid an extra model invocation on the bare complaint. The first real
    # observation or checkout unlocks design, even while search is progressing.
    if not history and (
        not targets or (not q["round"] and not any(co.catalog[k].get("version") for k in targets))
    ):
        return
    signature = digest([targets, history, q.get("code_status")])
    if q.get("design_signature") == signature:
        return
    result = await co.model(
        q["id"],
        "experiment",
        f"design-{count}",
        dict(co.context(q), active_phase=True, specialist="experiment"),
    )
    q.update(design_count=count + 1, design_signature=signature)
    if result["code"]:
        q["notes"].append(result["error"])
        return
    try:
        reply = json.loads(result["out"])
        model = reply.get("model") if isinstance(reply, dict) else None
        if model is None:
            return
        branch = branches.apply(model, branches.mine(co.evidence(q), q["id"]))
        _validate(model)
    except (ValueError, RecursionError) as exc:
        msg = "Проверяемая модель отклонена · " + str(exc)[:220]
        co.c.event(q["id"], msg)
        q["notes"].append(msg)
        q.pop("design_signature", None)
        return
    _accept(co, q, model, branch, result["id"])


def _accept(co, q, model, branch, design, *, configured=False):
    s = q["active"] = dict(model=model, design=design, trials=[], probes=[], skipped=[])
    if configured:
        s["design_source"] = "fixture"
    if branch:
        s["branch"] = branch
        co.pin(q, {"pin": [branch["evidence"]]})
        co.c.event(q["id"], f"Проверяю границу условия · {branch['path']}:{branch['line']}")
    _observe(co, q, s)
    _resolve(s)
    co.c.save(q)
    co.c.event(
        q["id"],
        f"Проверяю {len(s['alive'])} версий · фактов {len(s['observed'])} · неизвестных {len(s['unknown'])}",
    )


async def _attach(co, q, s):
    """Revisit a history-only design once a verified Git test becomes available."""
    from .store import ADAPTIVE_REV, ATTACH_REV, DIAGNOSIS_REV, PROMPT_REV

    if (
        s.get("pending")
        or co.c.get("instructions") not in (ATTACH_REV, DIAGNOSIS_REV, PROMPT_REV, ADAPTIVE_REV)
        or not _room(co, q)
    ):
        return False
    test = s["model"].get("test")
    branch = s.get("branch")
    if branch and s.get("deployed") and s["deployed"] != branch["sha"]:
        # A guard read on HEAD cannot be cited as if it came from the incident build.
        matches = [
            b
            for b in branches.mine(co.evidence(q), q["id"])
            if b["sha"] == s["deployed"]
            and b["source"] == branch["source"]
            and b["path"] == branch["path"]
            and b["when"] == branch["when"]
        ]
        if len(matches) != 1:
            return False
        s.setdefault("previous_branches", []).append(branch)
        s["branch"] = matches[0]
        s.pop("test_stop", None)
        co.pin(q, {"pin": [matches[0]["evidence"]]})
        co.c.event(q["id"], "Условие проверено повторно на SHA исходной попытки")
    if any(t["supported"] for t in _current(s)):
        return False
    if test and not s.get("test_stop"):
        return False
    targets = _targets(co, q, s)
    if not targets:
        return False
    signature = digest(targets)
    previous = s.setdefault("attachment_attempts", {})
    if signature in previous or len(previous) >= co.cfg.get("experiment_passes", 2):
        return False
    co.c.event(q["id"], "После чтения кода ищу тест для уже записанных версий")
    result = await co.model(
        q["id"],
        "experiment",
        "attach-" + signature,
        dict(co.context(q), attach_phase=True, specialist="experiment", test_targets=targets),
    )
    previous[signature] = result["id"]
    if result["code"]:
        q["notes"].append(result["error"])
        return False
    try:
        reply = json.loads(result["out"])
    except (ValueError, RecursionError):
        return False
    extension = reply.get("extension") if isinstance(reply, dict) else None
    if not isinstance(extension, dict) or set(extension) != {"test"}:
        return False
    return extend(co, q, result["id"], extension)


def _trial_scope(s, limit):
    if not s.get("attempts"):
        return s
    candidates = []
    for attempt in s["attempts"]:
        scope = _scope(s, attempt)
        sha = scope.get("deployed")
        if s.get("pending"):
            if sha and sha == s["test"].get("revision"):
                return scope
            continue
        if not sha or sha in s.get("test_stops", {}) or "sha" in scope["disputed_fields"]:
            continue
        if scope.get("branch") and scope["branch"]["sha"] != sha:
            continue
        runs = _current(scope)
        if sum(not t["supported"] for t in runs) >= limit:
            continue
        if runs and len(set(scope["mechanisms"]) & set(scope["alive"])) < 2:
            continue
        candidates.append(scope)
    return min(candidates, key=lambda scope: len(scope["trials"]), default=None)


def _stop_test(s, scope, reason):
    if scope.get("scoped"):
        s.setdefault("test_stops", {})[scope["deployed"]] = reason
    else:
        s["test_stop"] = reason


async def _run(co, q, s):
    test = s["model"].get("test")
    if not test:
        return False
    scope = _trial_scope(s, co.cfg.get("experiment_passes", 2))
    if not scope:
        return False
    runs = _current(scope)
    if (
        (not scope.get("scoped") and s.get("test_stop"))
        or "sha" in scope["disputed_fields"]
        or sum(not t["supported"] for t in runs) >= co.cfg.get("experiment_passes", 2)
    ):
        return False
    candidates = set(scope["mechanisms"])
    if runs:
        candidates.intersection_update(scope["alive"])
    if len(candidates) < 2:
        return False
    try:
        search = s.setdefault("search", {})
        solution = s.get("pending") or await asyncio.to_thread(
            solver.solve,
            s["model"],
            candidates,
            [v["boundary"] for v in runs],
            search,
            backend=co.cfg.get("solver_backend", "auto"),
            timeout_ms=max(
                1,
                min(
                    co.cfg.get("solver_timeout_ms", 1500), int((co.c.deadline - time.time()) * 1000)
                ),
            ),
            max_nodes=co.cfg.get("solver_max_nodes", 65536),
        )
        co.c.event(
            q["id"],
            f"Решатель {search.get('backend', '')} · проверено входов {search.get('explored', 0)} · "
            + ("поиск завершён" if search.get("complete") else "поиск ограничен бюджетом"),
        )
        if not solution:
            reason = (
                "В заданных ограничениях больше нет различающих входов"
                if search.get("complete")
                else "За отведённый бюджет различающий вход не найден. Поиск неполон."
            )
            _stop_test(s, scope, reason)
            co.c.event(q["id"], reason)
            return False
        if not s.get("pending"):
            s["test"] = dict(test, revision=scope["deployed"]) if scope.get("deployed") else test
        test = s["test"]
        if scope.get("branch") and (
            test.get("source") != scope["branch"]["source"]
            or test.get("revision") != scope["branch"]["sha"]
        ):
            raise ValueError("Нужна проверка условия на SHA исходной операции")
        raw = trial.build(test, solution)
        source = co.sources.get(raw["source"], {})
        if source.get("kind") != "git" or raw["check"] not in co.catalog[raw["source"]].get(
            "checks", []
        ):
            raise ValueError("В выбранном репозитории нет указанной команды проверки")
        from . import mechanisms

        mechanisms.precommit(q, source, test, solution)
        s["pending"] = solution
        co.c.save(q)
        co.c.event(q["id"], f"Подобран достижимый вход · различает пар версий {solution['score']}")
        receipts = []
        progress = await co.checks(q, {"checks": [raw]}, receipts=receipts)
        if not receipts:
            raise ValueError(q["notes"][-1] if q["notes"] else "Проверка недоступна")
        r = receipts[0]
        if not r.get("intent"):
            row = next(row for row in co.c.rows(q["id"]) if row["id"] == r["id"])
            r = dict(r, intent=json.loads(row["intent"]))
        if r["intent"].get("artifact") != raw["artifact"]:
            raise ValueError("Этот вход уже запускался без прогнозов данной модели")
        contour = source.get("contour") or (
            "docker:" + source["test_image"] if source.get("test_image") else "локальный клон"
        )
        entry = trial.record(test, solution, r, contour)
        entry["requested_sha"] = r["intent"]["source_version"]
        entry["model_version"] = s["model_version"]
        entry["requested_for"] = scope.get("attempt")
        entry["search"] = dict(search)
        s["trials"].append(entry)
        s["coverage"] = search_policy.ochiai(_current(s))
        s.pop("pending")
        _resolve(s)
        co.pin(q, {"pin": [r["id"]]})
        co.c.save(q)
        co.c.event(
            q["id"],
            f"Эксперимент {r['id']} · {entry['actual'] or entry['error']} · совместимо версий {len(entry['supported'])}",
        )
        return progress or bool(entry["supported"])
    except ValueError as exc:
        s.pop("pending", None)
        _stop_test(s, scope, str(exc))
        q["notes"].append(str(exc))
        co.c.event(q["id"], "Эксперимент недоступен · " + str(exc))
        return False


def _automatic_reads(co, q, channel):
    """Discover additional read-only history tools whose arguments are known from the ticket."""
    if getattr(co, "production", False):
        return
    operation, attempt = q["operation"], q["attempt"]
    for name, source in co.sources.items():
        if not source.get("auto_reads", True):
            continue
        entry = co.catalog.get(name, {})
        tokens = words(name + "_" + source.get("description", ""))
        if source["kind"] in {"lookup", "history_files"} or (
            source["kind"] == "mcp" and source.get("tool")
        ):
            if channel in tokens or (
                channel == "peer_log" and tokens & {"logs", "trace", "audit", "log", "history"}
            ):
                yield dict(source=name, action="lookup", query=operation + " " + attempt)
            continue
        for tool, info in entry.get("tools", {}).items():
            tokens_for_tool = tokens | words(tool)
            if channel not in tokens_for_tool and not (
                channel == "peer_log"
                and tokens_for_tool & {"logs", "trace", "audit", "log", "history"}
            ):
                continue
            schema = info["schema"]
            props = schema.get("properties", {})
            args = {}
            names = provenance.argument_names(source)
            for key in props:
                if key in names["operation"]:
                    args[key] = operation
                elif key in names["attempt"]:
                    args[key] = attempt
            if operation in args.values() and set(schema.get("required", [])) <= args.keys():
                yield dict(source=name, action="call", tool=tool, arguments=args)


def _options(co, q, s):
    # Independence is based on the configured endpoint, not an LLM-provided label.
    used = list(s["observed"].values())
    if s.get("binding"):
        used.append(s["binding"])
    used.extend(p for p in s["probes"] if p["supported"])

    def available(job):
        name = job["source"]
        return name in co.sources and all(
            provenance.independent(co.sources[name], job, co.sources[v["source"]], v) for v in used
        )

    declared = list(s["model"]["probes"])
    outcome = s["model"].get("outcome_field")
    # A missing input abstains for that hypothesis only. Still test any known
    # contrasting pair. Keep explicit probes when no machine split is known.
    expected = {
        hid: f"{outcome}={marker}"
        for hid, marker in s["predictions"].items()
        if outcome and marker is not None
    }
    if outcome and (len(set(expected.values())) > 1 or len(expected) == len(s["predictions"])):
        declared = [dict(p, expected=expected) if p["field"] == outcome else p for p in declared]
        for channel in sorted(resolver.CHANNELS):
            for read in _automatic_reads(co, q, channel):
                if available(read):
                    declared.append(
                        dict(
                            read,
                            fact="Значение поля " + outcome,
                            channel=channel,
                            expected=expected,
                        )
                    )
    # Keep direct reads, and carry the best forecast for each channel to other endpoints.
    expanded = list(declared)
    channels = set()
    for p in resolver.rank(declared, s["alive"], history=s["probes"]):
        if p["channel"] in channels:
            continue
        channels.add(p["channel"])
        for read in _automatic_reads(co, q, p["channel"]):
            if (read["source"], read.get("tool")) != (p["source"], p.get("tool")) and available(
                read
            ):
                expanded.append(
                    dict(read, fact=p["fact"], channel=p["channel"], expected=p["expected"])
                )
    candidates = resolver.rank(
        [p for p in expanded if available(p)], s["alive"], history=s["probes"]
    )
    # An alias may rank ahead of the name used by a previous lookup. Prefer
    # the original name so the coordinator checks the existing receipt first.
    prior = {}
    if candidates:
        for row in co.c.rows(q["id"]):
            if row["q"] != q["id"] or row["kind"] not in {"lookup", "call"} or not row["result"]:
                continue
            intent = json.loads(row["intent"])
            source = intent["source"]
            prior.setdefault(
                (provenance.origin(co.sources[source], intent["action"]), dump(intent["action"])),
                source,
            )
    for p in candidates:
        try:
            name, job, *_ = co.normalize(p)
        except ValueError:
            continue
        # Aliases of the same endpoint cannot supply a fresh copy of the same
        # measurement. Keep accepting the old name-based keys on resume.
        origin = provenance.origin(co.sources[name], job)
        if prior.get((origin, dump(job)), name) != name:
            continue
        key = digest([origin, job, p["field"]])
        keys = {key, digest([name, job, p["field"]])}
        if keys.intersection(s["skipped"]) or any(v["key"] in keys for v in s["probes"]):
            continue
        if not co.history(name, job):
            continue
        args = job.get("query") or list(job.get("arguments", {}).values())
        if s.get("scoped") and not re.search(
            r"(?<![\w-])" + re.escape(q["attempt"]) + r"(?![\w-])", dump(args)
        ):
            continue
        if not re.search(r"(?<![\w-])" + re.escape(q["operation"]) + r"(?![\w-])", dump(args)):
            continue
        # The coordinator caches by source, job and version, independent of
        # forecasts. Bind every forecast, including those outside the wire pair.
        p["artifact"] = "Независимый прогноз · " + digest(
            [q["operation"], q["attempt"], p["field"], p["expected"]]
        )
        yield key, p


def _bound_probe(co, q, p, receipt):
    """A previously observed value cannot retroactively confirm a new prediction."""
    intent = receipt.get("intent")
    if not intent:
        row = next((r for r in co.c.rows(q["id"]) if r["id"] == receipt["id"]), None)
        if not row:
            return None
        intent = json.loads(row["intent"])
    if not isinstance(intent, dict) or intent.get("artifact") != p["artifact"]:
        return None
    # The representative pair may change order after reloading sorted JSON.
    pair = intent.get("hypotheses", [])
    if (
        not isinstance(pair, list)
        or len(pair) != 2
        or any(not isinstance(h, str) or h not in p["expected"] for h in pair)
        or p["expected"][pair[0]] == p["expected"][pair[1]]
        or intent.get("predictions") != [p["expected"][h] for h in pair]
    ):
        return None
    return dict(receipt, intent=intent)


def _probe_options(co, q, s):
    if multi_attempt(q):
        # Give each retry a first independent observation before retrying a failed read.
        for attempt in sorted(s["attempts"], key=lambda a: len(s["attempts"][a]["probe_ids"])):
            scoped = scoped_question(q, attempt)
            yield from _probe_options(co, scoped, scoped["active"])
        return
    if not q["operation"] or not q["attempt"] or (len(s["alive"]) == 1 and not s["conflict"]):
        return
    for key, p in _options(co, q, s):
        yield key, p, q["attempt"], s["predictions"]


async def _probe(co, q, s):
    for key, p, attempt, predictions in _probe_options(co, q, s):
        co.c.event(
            q["id"], f"Ищу независимый факт · {p['source']} · {p['fact']} · пар {p['score']}"
        )
        receipts = []
        progress = await co.checks(q, {"checks": [p]}, receipts=receipts)
        if not receipts:
            s["skipped"].append(key)
            continue
        r = _bound_probe(co, q, p, receipts[0])
        if not r:
            s["skipped"].append(key)
            co.c.event(
                q["id"],
                f"Прежнее чтение {receipts[0]['id']} без этого прогноза · ищу другой источник",
            )
            continue
        source = co.sources[p["source"]]
        parsed = provenance.normalized(r, source)
        # Bind the original wire job, then parse only the alias-normalized event fields.
        assessment = resolver.assess(
            p, dict(parsed, intent=r["intent"]), q["operation"], attempt, predictions
        )
        if any(v["id"] == r["id"] and v["field"] == p["field"] for v in s["probes"]):
            s["skipped"].append(key)
            continue
        s["probes"].append(
            {
                "key": key,
                "attempt": attempt,
                "operation": q["operation"],
                "model_version": s["model_version"],
                "id": r["id"],
                **({"tool": p["tool"]} if p.get("tool") else {}),
                "source": p["source"],
                "channel": p["channel"],
                "fact": p["fact"],
                "field": p["field"],
                "score": p["score"],
                "expected": p["expected"],
                "utility": p["utility"],
                "entropy": p["entropy"],
                "coverage": p["coverage"],
                **assessment,
            }
        )
        co.pin(q, {"pin": [r["id"]]})
        _observe(co, q, s)
        _resolve(s)
        supported = s["probes"][-1]["supported"]
        co.c.save(q)
        co.c.event(
            q["id"],
            f"Независимая проверка {r['id']} · "
            + (
                f"осталось версий {len(s['alive'])}" if supported else "однозначного совпадения нет"
            ),
        )
        return progress or bool(supported) or next(_probe_options(co, q, s), None) is not None
    return False


async def advance(co, q):
    had_model = bool(q.get("active"))
    if not q.get("active") and not _room(co, q):
        return False
    if not q.get("active"):
        await _design(co, q)
    s = q.get("active")
    if not s:
        return False
    _observe(co, q, s)
    _resolve(s)
    progress = await _attach(co, q, s) if had_model else False
    slots = co.cfg["checks_per_question"] - sum(e["owner"] == q["id"] for e in co.evidence(q))
    if slots == 1 and not s.get("pending") and s.get("trials") and _room(co, q):
        progress |= await _probe(co, q, s)
    if _room(co, q) or s.get("pending"):
        progress |= await _run(co, q, s)
    if _room(co, q):
        progress |= await _probe(co, q, s)
    co.c.save(q)
    return progress


def check_conclusion(q, decision):
    s = q.get("active")
    if not s or decision.get("kind") not in ("incident", "trace"):
        return
    if multi_attempt(q):
        raise ValueError("Для каждой попытки требуются отдельные доказательства")
    if s["conflict"] or len(s["alive"]) != 1 or decision.get("hypothesis_id") != s["alive"][0]:
        raise ValueError(
            "Нужна одна версия, различённая независимым наблюдением, и её hypothesis_id"
        )
    if not any(s["alive"][0] in p["supported"] for p in s["probes"]):
        raise ValueError("Нужно независимое подтверждение операции и попытки")


def missing(q):
    s = q["active"]
    if multi_attempt(q):
        return f"{s['missing'].rstrip('.')} · операция {q['operation']}."
    if not q["operation"] or not q["attempt"]:
        return "Запись, связывающая идентификатор из жалобы с конкретной операцией и попыткой."
    return f"{s['missing'].rstrip('.')} · операция {q['operation']}, попытка {q['attempt']}."


def check_history(co, q, receipt, sha, decision):
    """Validate the same record, avoiding an ID or SHA echoed elsewhere on the line."""
    s = q["active"]
    operation, attempt = q["operation"], q["attempt"]
    source = receipt["intent"]["source"]
    if s.get("branch") and s["branch"]["sha"] != sha:
        raise ValueError("Условие ещё не проверено на SHA исходной попытки")
    history_source = co.sources[source]
    service = s.get("target_service")
    code_id = decision.get("code", {}).get("id")
    if code_id:
        for row in co.c.rows(q["id"]):
            if row["id"] == code_id:
                repo = json.loads(row["intent"])["source"]
                if co.sources[repo]["kind"] == "git" or co.sources[repo].get("service"):
                    service = co.sources[repo].get("service", repo)
                break
    if s.get("deployed", sha) != sha or not provenance.matches_history(
        receipt,
        history_source,
        operation,
        attempt,
        sha,
        service,
        quote=decision.get("history", {}).get("quote"),
    ):
        raise ValueError("Нужен явный SHA обработчика в записи исходной операции и попытки")
    witnesses = [p for p in s["probes"] if decision["hypothesis_id"] in p["supported"]]
    if decision["kind"] == "incident" and not any(
        provenance.independent(
            co.sources[p["source"]], p, history_source, receipt["intent"]["action"]
        )
        for p in witnesses
    ):
        raise ValueError("История попытки и независимое подтверждение получены из одного источника")
    if decision["kind"] == "trace" and not any(p["id"] == receipt["id"] for p in witnesses):
        raise ValueError("Нужна различающая запись источника, связанная с прогнозом")
    if (
        decision["kind"] == "incident"
        and (s["trials"] or s.get("recheck_trials") or s.get("scoped"))
        and not any(
            t["id"] == decision["evidence"] and decision["hypothesis_id"] in t["supported"]
            for t in _current(s)
        )
    ):
        raise ValueError("Укажите успешный эксперимент, совместимый с названной версией")
    if any(t["supported"] and t["sha"] != sha for t in _current(s)):
        raise ValueError("Эксперимент выполнен на другой ревизии обработчика")


def narrative(q):
    """Stable, evidence-backed text shared by the technical and short reports."""
    s = q.get("active")
    if not s:
        return []
    lines = []
    if s.get("model_version", 1) > 1:
        lines.append(f"Версия модели {s['model_version']}. Прежние прогнозы сохранены в журнале.")
    if s.get("recheck_trials"):
        lines.append(
            "После расширения входов нужны новые проверки вместо "
            + ", ".join(s["recheck_trials"])
            + "."
        )
    for attempt, row in s.get("attempts", {}).items():
        facts = ", ".join(
            f"{key}={dump(v['value'])} ({v['id']})" for key, v in row["observed"].items()
        )
        versions = ", ".join(f"{k or 'обработчик'} {v}" for k, v in row["versions"].items())
        status = (
            "противоречие" if row["conflict"] else "возможные версии " + ", ".join(row["alive"])
        )
        lines.append(
            " · ".join(filter(None, [f"Попытка {attempt}", facts, versions, status])) + "."
        )
    if branch := s.get("branch"):
        lines.append(
            f"Строка с проверяемым условием · {branch['path']}:{branch['line']} "
            f"на SHA {branch['sha']} ({branch['evidence']})."
        )
    if (search := s.get("search")) and "backend" in search:
        lines.append(
            f"Решатель {search['backend']} · сочетаний в модели {search['combinations']} · "
            + (
                "полнота поиска подтверждена."
                if search["complete"]
                else "поиск неполон, могут оставаться другие входы."
            )
        )
    for v in s.get("coverage", [])[:3]:
        lines.append(
            f"Приоритет для чтения по покрытию · {v['path']}:{v['line']} · Ochiai {v['score']}."
        )
    if s["observed"]:
        lines.append(
            "В истории операции зафиксированы "
            + ", ".join(f"{key}={dump(v['value'])} ({v['id']})" for key, v in s["observed"].items())
            + "."
        )
    if s["unknown"] and not s.get("attempts"):
        lines.append("Не установлены значения полей " + ", ".join(s["unknown"]) + ".")
    for h in s["model"]["hypotheses"]:
        if s["conflict"] or h["id"] in s["alive"]:
            label = "Проверенная версия" if q["decision"] else "Возможная причина"
            lines.append(f"{label} ({h['id']}) · {h['description']}")
    for t in s["trials"]:
        observed = (
            f"контроль {t['actual_control']}, проверяемый вход {t['actual']}"
            if t["status"] == "matched"
            else t["error"] or "нет однозначного результата"
        )
        lines.append(
            f"Тест {t['id']} · {t['contour']} · SHA {t['sha'] or 'не получен'} · {observed}."
        )
    if s.get("test_stop"):
        lines.append("Ограничение теста · " + s["test_stop"])
    if any(t["supported"] for t in s["trials"]) and not q["decision"]:
        lines.append(
            "Эксперимент показывает поведение проверенной версии программы. Причина исходного события остаётся открытой."
        )
    for p in s["probes"]:
        outcome = (
            f"{p['field']}={dump(p['value'])}"
            if p["value"] is not None
            else "нет однозначного значения"
        )
        prefix = f"Попытка {p['attempt']} · " if p.get("attempt") else ""
        lines.append(prefix + f"{p['source']} ({p['id']}) · {p['fact']} · {outcome}.")
    if s["conflict"]:
        lines.append(
            "Есть противоречие между наблюдениями и прогнозами. Однозначный вывод невозможен."
        )
    return lines
