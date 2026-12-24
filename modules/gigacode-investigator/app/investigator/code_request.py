"""Deliver a user request to inspect code without a second coordinator or a new incident."""

from __future__ import annotations

import re
import time

from .common import digest, write
from .prompt_input import hint_text


def pending(case):
    return (case.get("code_requests") or [])[case.get("code_cursor", 0) :]


def enqueue(case, text):
    """Only the owner changes questions. Chat writers add an epoch-bound instruction."""
    text = hint_text(text)
    if not text or len(text) > 4000:
        raise ValueError("Для чтения кода укажите метод, файл или сервис в пределах 4000 символов")
    if case.get("verification"):
        raise ValueError("Укажите исходное дело, а не отчёт о перепроверке")
    case.db.execute("BEGIN IMMEDIATE")
    try:
        items = case.get("code_requests", [])
        ids = sorted(set(re.findall(r"(?i)\bQ[1-9]\d*\b", text.upper())))
        if ids and case.get("split_done") and not set(ids) <= {q["id"] for q in case.questions()}:
            raise ValueError("Такого номера вопроса в деле нет")
        item = dict(epoch=case.get("epoch"), text=text, ids=ids)
        if not items or items[-1] != item or not pending(case):
            items.append(item)
        case.put("code_requests", items)
        case.db.execute("COMMIT")
    except BaseException:
        case.db.execute("ROLLBACK")
        raise


def apply(case):
    """Reopen selected questions and preserve evidence tags, epochs, and input snapshots."""
    if not pending(case) or not case.get("split_done"):
        return False
    case.db.execute("BEGIN IMMEDIATE")
    try:
        requests = [i for i in pending(case) if i["epoch"] == case.get("epoch")]
        questions = case.questions()
        reopened = []
        for q in questions:
            hints = [i["text"] for i in requests if not i["ids"] or q["id"] in i["ids"]]
            if not hints:
                continue
            text = "\n".join(dict.fromkeys(hints))
            for key in ("decision", "local", "implementation"):
                if q.get(key):
                    q.setdefault("previous_decisions", []).append(q.pop(key))
            q["local"] = None
            q["prior_code_hint"] = q.get("prior_code_hint", q.get("code_hints", q["quote"]))
            prior = q.get("code_directions", [])
            q["code_directions"] = list(dict.fromkeys([*prior, text]))
            q["code_hints"] = "\n".join([*reversed(q["code_directions"]), q["prior_code_hint"]])
            from .chat import full_code

            q["full_code"] = bool(q.get("full_code") or full_code(text))
            q.pop("skip_code", None)
            for k in (
                "sweeps",
                "pl_routes",
                "pl_facts",
                "pl_declarations",
                "pl_limits",
                "pl_windows",
                "mechanisms",
                "code_reads",
                "code_conditions",
                "code_alternatives",
                "scan_pending",
                "graph_contacted",
                "graph_pages",
                "graph_log",
                "graph_queue",
                "graph_turn",
                "graph_sent",
                "external_graph",
            ):
                q.pop(k, None)
            q["code_required"] = q["code_directed"] = True
            q.update(goal="incident", status="открыт", decision=None, missing="", stalls=0)
            # Do not erase successful receipts or restart a model turn with a reused tag.
            q["code_offset"] = sum(
                row["q"] == q["id"]
                and row["kind"] in {"read", "search", "test", "lookup", "call", "describe"}
                for row in case.rows(q["id"])
            )
            q["round_offset"] = q["round"]
            for k in (
                "stop",
                "passive_plan",
                "assigned",
                "idle_roles",
                "code_gap",
                "code_progress",
                "code_status",
                "repaired",
                "flow",
            ):
                q.pop(k, None)
            q.setdefault("notes", []).append(
                "Оператор запросил проверку исходников. Сопоставь новые точки с прежними доказательствами."
            )
            from . import source_focus

            source_focus.apply(q, case.get("config", {}).get("sources", {}))
            case.save(q)
            reopened.append(q["id"])
        if reopened:
            if (case.path / "report.md").is_file():
                old = (case.path / "report.md").read_text()
                target = case.path / f"report-before-code-{digest(old)[:16]}.md"
                if not target.exists():
                    write(target, old)
            case.put("summary_order", [])
            case.put("highlights", {})
            case.deadline = time.time() + case.get("config")["case_seconds"]
            case.put("deadline", case.deadline)
        case.put("code_cursor", len(case.get("code_requests", [])))
        case.db.execute("COMMIT")
    except BaseException:
        case.db.execute("ROLLBACK")
        raise
    if reopened:
        case.event("*", "Проверяю код по указанию оператора · " + ", ".join(reopened))
    return bool(reopened)


def direct(q, ticket, hint, *, single, checkout):
    """The planner can split a ticket, but cannot drop a user's request to read code."""
    from . import chat, routing, source_focus

    text = ticket if single else q["quote"]
    if not single:
        # Only share directions outside the split questions, never their operation IDs.
        extra = [
            line
            for line in ticket.splitlines()
            if chat.requires_code(line)
            and line not in text
            and not re.search(r"(?i)\b(?:Q\d+|[A-Z]+[-_]\d+|\d{6,})\b", line)
        ]
        text = "\n".join(
            dict.fromkeys(
                [text, *q.get("scope_instructions", []), *source_focus.instructions(ticket), *extra]
            )
        )
    hints = q["code_hints"] = (text + "\n" + hint).strip()
    if chat.describes_incident(text):
        q["goal"] = "incident"
    _, repos, methods, paths = routing._targets(hints)
    requested = bool(checkout or chat.requires_code(hints) or repos or paths or methods)
    if re.search(
        r"(?i)\b(?:без (?:чтения |проверки )?кода|не (?:читай|проверяй|смотри) код)\b", hints
    ):
        requested = False
        q["skip_code"] = True
    if not single and q["goal"] == "rule" and not chat.requires_code(q["quote"]):
        # A global code instruction belongs to the incident, not a separate policy question.
        requested = False
    if checkout:
        q["requested_checkout"] = checkout
    if requested:
        q["full_code"] = chat.full_code(hints)
        q.update(code_required=True, code_directed=True, goal="incident")


def inspect(co, q, evidence):
    """Return compact provenance, the unresolved obligation and the exact read receipts."""
    from . import branches, code_walk, repo_plsql, routing

    reads = [e for e in evidence if e["owner"] == q["id"] and routing.read_target(e)]
    if q.get("plsql_only"):
        reads = [e for e in reads if repo_plsql.allowed(routing.read_target(e))]
    visited = {}
    for e in reads:
        path = routing.read_target(e)
        start = e["action"].get("line") or (e.get("code_ref") or {}).get("line")
        location = f"{path}:{start}" if start else path
        visited.setdefault((e["source"], path, e["version"]), []).append((location, e["id"]))
    refs = [
        f"{src} · {locs[0][0]} · {sha} · " + ", ".join(i for _, i in locs)
        for (src, _, sha), locs in visited.items()
    ]
    q["code_progress"] = (
        f"Прочитано файлов с учётом репозитория и версии · {len(refs)}. Чтений · {len(reads)}."
    )
    q["code_reads"] = refs
    q["code_alternatives"] = code_walk.comparisons(reads, q)
    q["code_conditions"] = [
        f"{g['path']}:{g['line']} · {g['expression'][:230]} · {g['evidence']}"
        for g in branches.mine(reads, q["id"])
    ]
    failures = [
        f"{key} · {reason[:280]}"
        for key, reason in co.reasons.items()
        if co.sources.get(key, {}).get("kind") == "git"
        and not co.catalog.get(key, {}).get("version")
    ]
    q["code_failures"] = failures
    targets = routing.pending_targets(co.catalog, co.sources, evidence, q)
    if targets:
        gap = "Не прочитаны указанные исходники · " + ", ".join(targets)
    elif not reads and q.get("plsql_only") and not failures:
        from . import scm_read

        if not scm_read.available(co):
            gap = (
                "Не удалось прочитать исходники PL+. В каталоге дела нет доступного Git или MCP чтения кода. "
                "Укажите локальный Git через --repo или подключите поиск и чтение файлов Bitbucket."
            )
        else:
            gap = (
                "Не удалось прочитать исходный код PL+ по найденным именам. "
                "Проверьте репозиторий, версию и путь к файлу реализации."
            )
    elif not reads:
        gap = "Не удалось прочитать исходный код. " + (
            failures[0] if failures else "Нужен доступный репозиторий или чтение файла через MCP."
        )
    else:
        # Each indexed file has already gone through static review. Other repositories
        # still use the incremental reader. Ambiguous dispatch is checked at decision time.
        catalog = {
            n: v
            for n, v in co.catalog.items()
            if not q.get("sweeps", {}).get(n, {}).get("indexed_route")
        }
        gap = code_walk.pending(catalog, co.sources, evidence, q)
    from . import repo_sweep, source_focus

    missing = source_focus.coverage(q, reads, co)
    q["code_gap"] = repo_sweep.gap(q) or gap or missing
    return reads


def check_selection(q, d):
    """A quote from a namesake cannot identify the target of a call."""
    citation = d.get("code")
    if not isinstance(citation, dict):
        return
    for group in q.get("code_alternatives", ()):
        name = group["name"]
        candidates = group["definitions"]
        chosen = next((site for site in candidates if site["id"] == citation.get("id")), None)
        if not chosen:
            continue
        target = chosen["path"]
        if any(site["linked"] for site in candidates) and not chosen["linked"]:
            raise ValueError(
                f"Для {name} javac указывает на другую реализацию. Сверь вызов с выбранным файлом."
            )
        if d.get("kind") not in {"trace", "incident", "component"} or chosen["linked"]:
            continue
        # A branch-specific test or a handler name on the cited operation can
        # distinguish two files. A SHA shared by both implementations cannot.
        ledger = q.get("active") or {}
        branch = ledger.get("branch") or {}
        fixture = ledger.get("design_source")
        if (
            fixture == "fixture"
            and any(
                t["id"] == d.get("evidence") and t.get("supported")
                for t in q["active"].get("trials", ())
            )
            and branch.get("path") == target
            and branch.get("source") == group["source"]
            and branch.get("sha") == group["version"]
        ):
            continue
        history = d.get("history")
        quote = history.get("quote") if isinstance(history, dict) else ""
        label = target.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if (
            d.get("kind") in {"incident", "trace"}
            and isinstance(quote, str)
            and re.search(r"(?<![\w$])" + re.escape(label) + r"(?![\w$])", quote)
            and len(
                {s["path"] for s in candidates if s["path"].split("/")[-1] == target.split("/")[-1]}
            )
            == 1
        ):
            continue
        raise ValueError(
            f"У {name} несколько реализаций. Нужна привязка обработчика к вызову, конкретному тесту или записи операции."
        )


def named_checkout(cfg, project, prompt):
    """Use only an explicitly named child checkout of the trusted chat project."""
    from . import routing

    if not project or re.search(r"(?i)bitbucket|битбакет|://|git@", prompt):
        return
    services, repos, _, _ = routing._targets(prompt)
    sources = cfg["sources"]
    for name in dict.fromkeys([*repos, *services]):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", name) or ".." in name:
            continue
        if any(
            s.get("kind") == "git" and name.lower() in (key.lower(), routing.slug(s.get("url", "")))
            for key, s in sources.items()
        ):
            continue
        child = project / name
        meta = child / ".git"
        if child.is_symlink() or meta.is_symlink() or not meta.is_dir():
            continue
        sources.setdefault(
            "local-" + name, dict(kind="git", url=str(child), checks={}, local_project=True)
        )
