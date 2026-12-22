"""Select a reachable counterexample and check the incident against independent records."""

import asyncio
import json
import re
import time

from . import branches, resolver, search_policy, solver, trial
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
        "alive": sorted(keys),
        "alive_total": len(alive),
        "mechanisms": [hid for hid in s["mechanisms"] if hid in keys],
        "predictions": {hid: s["predictions"][hid] for hid in keys},
        "hypotheses": visible,
        "domains": s["model"]["domains"],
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


def _origin(source):
    """Configuration aliases of one endpoint are not independent witnesses."""
    kind = source["kind"]
    if kind == "mcp":
        return (kind, source["server"])
    if kind == "history_files":
        return (kind, source["path"])
    return (kind, dump(source.get("argv")))


def _history(co, q):
    for row in co.c.rows(q["id"]):
        if row["q"] != q["id"] or row["kind"] not in {"lookup", "call"} or not row["result"]:
            continue
        intent = json.loads(row["intent"])
        if co.history(intent["source"], intent["action"]):
            yield intent["source"], co.c.receipt(row)


def _bind(q, s, reads):
    if q["operation"] and q["attempt"]:
        return
    anchors = (
        [q["operation"]]
        if q["operation"]
        else list(
            dict.fromkeys(t for t in re.findall(r"[\w-]{3,}", q["quote"]) if re.search(r"\d", t))
        )
    )
    pairs = {}
    for source, r in reads:
        for anchor in anchors:
            pair = resolver.identity(r, anchor)
            if (
                pair
                and (not q["attempt"] or q["attempt"] == pair[1])
                and (not q["operation"] or q["operation"] == pair[0])
            ):
                pairs[pair] = dict(source=source, id=r["id"], anchor=anchor)
    if len(pairs) == 1:
        pair, s["binding"] = pairs.popitem()
        q["operation"], q["attempt"] = pair


def _observe(co, q, s):
    spec = s["model"]
    reads = list(_history(co, q))
    _bind(q, s, reads)
    fields = {key: spec.get("fields", {}).get(key, key) for key in spec["domains"]}
    records = [
        (
            name,
            r,
            *resolver.observations(r, q["operation"], q["attempt"], set(fields.values()) | {"sha"}),
        )
        for name, r in reads
    ]
    observed, conflicts = {}, []
    for key, field in fields.items():
        measurements = [
            {"id": r["id"], "source": name, "value": values[field]}
            for name, r, values, _ in records
            if field in values
        ]
        if (
            any(field in disputed for _, _, _, disputed in records)
            or len({dump(v["value"]) for v in measurements}) > 1
        ):
            conflicts.append(key)
        elif measurements:
            observed[key] = measurements[0]
    s["observed"] = observed
    s["unknown"] = sorted(spec["domains"].keys() - observed.keys())
    s["predictions"] = solver.predictions(spec, {k: v["value"] for k, v in observed.items()})
    s["disputed_fields"] = conflicts
    # A later historical checkout supersedes a test of HEAD. Keep the original
    # run for audit and never intersect results from two different revisions.
    primary = {name for name, _ in reads} - {p["source"] for p in s["probes"]}
    shas = {
        value
        for name, _, values, _ in records
        if name in primary
        and isinstance(value := values.get("sha"), str)
        and trial.SHA.fullmatch(value)
    }
    if len(shas) > 1 or any(
        "sha" in disputed for name, _, _, disputed in records if name in primary
    ):
        conflicts.append("sha")
    elif shas:
        s["deployed"] = shas.pop()
    if s["trials"]:
        s["coverage"] = search_policy.ochiai(_current(s))


def _current(s):
    return [t for t in s["trials"] if not s.get("deployed") or t["sha"] == s["deployed"]]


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
            if hid in p["expected"] and expected == actual
        ]
        p["unknown"] = [
            hid
            for hid, expected in s["predictions"].items()
            if hid not in p["expected"] or expected is None
        ]


def _resolve(s):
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
        variable = solver.next_observation(
            s["model"],
            {k: v["value"] for k, v in s["observed"].items()},
            s["alive"],
            actual if isinstance(actual, str) else dump(actual),
        )
        if variable:
            field = s["model"].get("fields", {}).get(variable, variable)
            s["missing"] = f"Значение поля {field} в первичной записи"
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
        if (
            not isinstance(extra, dict)
            or set(extra) - {"hypotheses", "probes"}
            or any(not isinstance(items, list) for items in extra.values())
        ):
            raise ValueError("В extension разрешены только списки hypotheses и probes")
        old = s["model"]
        added = extra.get("hypotheses", [])
        model = dict(
            old,
            hypotheses=old["hypotheses"] + added,
            probes=old.get("probes", []) + extra.get("probes", []),
        )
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
        if not added and count <= 0:
            return False
    except (ValueError, RecursionError) as exc:
        q["notes"].append("Расширение отклонено · " + str(exc)[:220])
        return False
    s["model"] = model
    s.setdefault("extensions", []).append(
        dict(id=receipt_id, hypotheses=[h["id"] for h in added], probes=count)
    )
    if added:
        s.pop("test_stop", None)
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
    s = q["active"] = dict(model=model, design=result["id"], trials=[], probes=[], skipped=[])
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


async def _run(co, q, s):
    test = s["model"].get("test")
    runs = _current(s)
    if (
        not test
        or s.get("test_stop")
        or sum(not t["supported"] for t in s["trials"]) >= co.cfg.get("experiment_passes", 2)
    ):
        return False
    # Ask for a fresh test if the deployed revision was only found later.
    candidates = set(s["mechanisms"])
    if runs:
        candidates.intersection_update(s["alive"])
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
            s["test_stop"] = (
                "В заданных ограничениях больше нет различающих входов"
                if search.get("complete")
                else "За отведённый бюджет различающий вход не найден. Поиск неполон."
            )
            co.c.event(q["id"], s["test_stop"])
            return False
        if not s.get("pending"):
            s["test"] = dict(test, revision=s["deployed"]) if s.get("deployed") else test
        test = s["test"]
        if s.get("branch") and (
            test.get("source") != s["branch"]["source"]
            or test.get("revision") != s["branch"]["sha"]
        ):
            raise ValueError("Нужна проверка условия на SHA исходной операции")
        raw = trial.build(test, solution)
        source = co.sources.get(raw["source"], {})
        if source.get("kind") != "git" or raw["check"] not in co.catalog[raw["source"]].get(
            "checks", []
        ):
            raise ValueError("В выбранном репозитории нет указанной команды проверки")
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
        s["test_stop"] = str(exc)
        q["notes"].append(str(exc))
        co.c.event(q["id"], "Эксперимент недоступен · " + str(exc))
        return False


def _automatic_reads(co, q, channel):
    """Discover additional read-only history tools whose arguments are known from the ticket."""
    operation, attempt = q["operation"], q["attempt"]
    for name, source in co.sources.items():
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
            for key in props:
                if key in {"operation", "operation_id", "operationId", "op"}:
                    args[key] = operation
                elif key in {"attempt", "attempt_id", "attemptId"}:
                    args[key] = attempt
            if operation in args.values() and set(schema.get("required", [])) <= args.keys():
                yield dict(source=name, action="call", tool=tool, arguments=args)


def _options(co, q, s):
    # Independence is based on the configured endpoint, not an LLM-provided label.
    used = {_origin(co.sources[v["source"]]) for v in s["observed"].values()}
    if s.get("binding"):
        used.add(_origin(co.sources[s["binding"]["source"]]))
    used.update(_origin(co.sources[p["source"]]) for p in s["probes"] if p["supported"])
    excluded = {name for name, source in co.sources.items() if _origin(source) in used}
    declared = list(s["model"]["probes"])
    outcome = s["model"].get("outcome_field")
    if outcome and all(s["predictions"].values()):
        expected = {hid: outcome + "=" + marker for hid, marker in s["predictions"].items()}
        declared = [dict(p, expected=expected) if p["field"] == outcome else p for p in declared]
        for channel in sorted(resolver.CHANNELS):
            for read in _automatic_reads(co, q, channel):
                if read["source"] not in excluded:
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
            if read["source"] != p["source"] and read["source"] not in excluded:
                expanded.append(
                    dict(read, fact=p["fact"], channel=p["channel"], expected=p["expected"])
                )
    candidates = resolver.rank(expanded, s["alive"], excluded, history=s["probes"])
    for p in candidates:
        try:
            name, job, *_ = co.normalize(p)
        except ValueError:
            continue
        key = digest([name, job, p["field"]])
        if key in s["skipped"] or any(v["key"] == key for v in s["probes"]):
            continue
        if not co.history(name, job):
            continue
        args = job.get("query") or list(job.get("arguments", {}).values())
        if not re.search(r"(?<![\w-])" + re.escape(q["operation"]) + r"(?![\w-])", dump(args)):
            continue
        yield key, p


async def _probe(co, q, s):
    if not q["operation"] or not q["attempt"] or (len(s["alive"]) == 1 and not s["conflict"]):
        return False
    for key, p in _options(co, q, s):
        co.c.event(
            q["id"], f"Ищу независимый факт · {p['source']} · {p['fact']} · пар {p['score']}"
        )
        receipts = []
        progress = await co.checks(q, {"checks": [p]}, receipts=receipts)
        if not receipts:
            s["skipped"].append(key)
            continue
        r = receipts[0]
        assessment = resolver.assess(p, r, q["operation"], q["attempt"], s["predictions"])
        if any(v["id"] == r["id"] and v["field"] == p["field"] for v in s["probes"]):
            s["skipped"].append(key)
            continue
        s["probes"].append(
            {
                "key": key,
                "id": r["id"],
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
        return progress or bool(supported) or next(_options(co, q, s), None) is not None
    return False


async def advance(co, q):
    if not q.get("active") and not _room(co, q):
        return False
    if not q.get("active"):
        await _design(co, q)
    s = q.get("active")
    if not s:
        return False
    _observe(co, q, s)
    _resolve(s)
    progress = False
    slots = co.cfg["checks_per_question"] - sum(e["owner"] == q["id"] for e in co.evidence(q))
    if slots == 1 and not s.get("pending") and s.get("trials") and _room(co, q):
        progress = await _probe(co, q, s)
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
    if s["conflict"] or len(s["alive"]) != 1 or decision.get("hypothesis_id") != s["alive"][0]:
        raise ValueError(
            "Нужна одна версия, различённая независимым наблюдением, и её hypothesis_id"
        )
    if not any(s["alive"][0] in p["supported"] for p in s["probes"]):
        raise ValueError("Нужно независимое подтверждение операции и попытки")


def missing(q):
    s = q["active"]
    if not q["operation"] or not q["attempt"]:
        return "Запись, связывающая идентификатор из жалобы с конкретной операцией и попыткой."
    return f"{s['missing'].rstrip('.')} · операция {q['operation']}, попытка {q['attempt']}."


def check_history(co, q, receipt, sha, decision):
    """Validate the same record, avoiding an ID or SHA echoed elsewhere on the line."""
    s = q["active"]
    operation, attempt = q["operation"], q["attempt"]
    source = receipt["intent"]["source"]
    if not operation or not attempt or resolver.observe(receipt, operation, attempt, "sha") != sha:
        raise ValueError("Нужен явный SHA в записи исходной операции и попытки")
    witnesses = [p for p in s["probes"] if decision["hypothesis_id"] in p["supported"]]
    if decision["kind"] == "incident" and not any(
        _origin(co.sources[p["source"]]) != _origin(co.sources[source]) for p in witnesses
    ):
        raise ValueError("История попытки и независимое подтверждение получены из одного источника")
    if decision["kind"] == "trace" and not any(p["id"] == receipt["id"] for p in witnesses):
        raise ValueError("Нужна различающая запись источника, связанная с прогнозом")
    if (
        decision["kind"] == "incident"
        and s["trials"]
        and not any(
            t["id"] == decision["evidence"] and decision["hypothesis_id"] in t["supported"]
            for t in s["trials"]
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
    if s["unknown"]:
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
        lines.append(f"{p['source']} ({p['id']}) · {p['fact']} · {outcome}.")
    if s["conflict"]:
        lines.append(
            "Есть противоречие между наблюдениями и прогнозами. Однозначный вывод невозможен."
        )
    return lines
