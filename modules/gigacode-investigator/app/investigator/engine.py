"""Finite case state machine. Only this process may accept a conclusion."""

from __future__ import annotations

import asyncio
import json
import re
import time

from .common import digest, dump
from .discovery import historical, repositories, seed_call
from .sources import KB, available_checks, diagnostic_files, snapshot
from .store import PROMPT_REV


def phrase(obj, key, size=560):
    value = obj.get(key)
    return value.strip()[:size] if isinstance(value, str) else ""


def object_result(r):
    if r and not r["code"]:
        try:
            value = json.loads(r["out"])
        except ValueError:
            return {}
        if isinstance(value, dict):
            return value
    return {}


def split_text(text, limit=9000):
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut + 1 if cut > limit // 2 else limit
        yield text[:cut]
        text = text[cut:]
    if text.strip():
        yield text


class Coordinator:
    def __init__(self, case):
        self.c = case
        self.cfg = case.get("config")
        self.sources = dict(self.cfg["sources"])
        self.repo_locks = {}
        self.repos = case.path / "repos" / str(case.get("epoch"))
        self.repos.mkdir(parents=True, exist_ok=True)
        self.catalog = {}
        self.reasons = {}

    async def model(self, qid, role, tag, payload):
        return await self.c.attempt(
            qid,
            tag,
            role,
            {
                "role": role,
                "input_hash": digest(payload),
                "instructions": PROMPT_REV,
                "redirect": tag.startswith("redirect-"),
            },
            {
                "type": "model",
                "cli": self.cfg["cli"],
                "payload": payload,
                "role": role,
                "version": self.c.get("cli_version", "неизвестна"),
            },
        )

    async def action(
        self,
        qid,
        tag,
        name,
        job,
        *,
        predictions=None,
        hypotheses=None,
        artifact="",
        source_version=None,
    ):
        source = self.sources[name]
        root = str(self.repos / name) if source["kind"] == "git" else None
        version = (
            source_version
            if source_version is not None
            else self.catalog.get(name, {}).get("version", "")
        )
        intent = {
            "source": name,
            "source_label": source.get("description", name) if source["kind"] == "git" else name,
            "action": job,
            "predictions": predictions or [],
            "hypotheses": hypotheses or [],
            "artifact": artifact,
            "source_version": version,
        }
        return await self.c.attempt(
            qid,
            tag,
            job["action"],
            intent,
            {"type": "tool", "source": source, "root": root, "action": job, "version": version},
        )

    async def source(self, name, initial):
        s = self.sources[name]
        kind = s["kind"]
        entry = {
            "kind": kind,
            "role": s.get("role", ""),
            "description": s.get("description", "")[:600],
        }
        if kind == "mcp" and s.get("read_tool"):
            entry["read_document"] = s["read_tool"]
        self.catalog[name] = entry
        if kind == "git":
            entry["description"] = s.get("description", name)
            entry["checks"] = list(s.get("checks", {}))
            entry["checkout"] = "при первом чтении или тесте"
        elif kind == "mcp" and not s.get("tool"):
            result = await self.action("*", "discover-" + name, name, {"action": "discover"})
            if result["code"]:
                self.reasons[name] = result["error"]
                return
            entry["tools"] = result.get("tools", {})
            if not entry["tools"]:
                self.reasons[name] = "Сервер не объявил доступных инструментов чтения"
            job = seed_call(s["server"], entry["tools"], initial)
            if job:
                result = await self.action("*", "index-" + name, name, job)
                self.observe(name, result)
        elif kind in KB and s.get("role") != "history":
            r = await self.action(
                "*", "index-" + name, name, {"action": "search", "query": initial}
            )
            self.observe(name, r)
            if r["code"]:
                self.reasons[name] = r["error"] or "ошибка поиска"

    def observe(self, name, result):
        if result["code"]:
            return
        candidates = result.get("repositories", {})
        if self.sources[name]["kind"] == "graph_http":
            try:
                candidates = repositories(json.loads(result["out"]), name, "code_graph_search")
            except ValueError:
                return
        for key, repo in candidates.items():
            if key in self.sources:
                continue
            self.sources[key] = {"kind": "git", **repo}
            self.catalog[key] = {
                "kind": "git",
                "description": repo["description"],
                "remote": repo["url"],
                "evidence": result["id"],
                "checkout": "при первом чтении или тесте",
            }

    def checkout_result(self, name, result):
        if result["code"]:
            self.reasons[name] = result["error"] or "не удалось клонировать"
            return
        s = self.sources[name]
        self.catalog[name].update(
            version=result["version"],
            checks=list(available_checks(s, self.repos / name)),
            new_test_files=bool(s.get("test_image")),
            revision=s.get("revision") or "текущий HEAD",
            checkout=result["id"],
        )

    async def checkout(self, name):
        async with self.repo_locks.setdefault(name, asyncio.Lock()):
            if "version" not in self.catalog[name]:
                result = await self.action("*", "clone-" + name, name, {"action": "clone"})
                self.checkout_result(name, result)
                if result["code"]:
                    raise ValueError(f"{name}: {self.reasons[name]}")

    def history(self, name, action):
        s = self.sources[name]
        if s["kind"] == "history_files" or s.get("role") == "history":
            return True
        return (
            s["kind"] == "mcp"
            and action.get("action") == "call"
            and historical(s["server"], action["tool"])
        )

    async def start(self):
        ticket = (self.c.path / "ticket.md").read_text()
        questions, queries = [], []
        for i, block in enumerate(split_text(ticket)):
            r = await self.model("*", "split", f"split-{i}", {"ticket": block})
            data = object_result(r)
            candidates = data.get("questions")
            valid = []
            if isinstance(candidates, list):
                for v in candidates:
                    if not isinstance(v, dict):
                        continue
                    quote = phrase(v, "quote", 9000)
                    if not quote or quote not in block:
                        continue
                    valid.append(
                        {
                            k: phrase(v, k)
                            for k in ("expected", "rule_source", "observed", "criterion")
                        }
                        | {
                            "quote": quote,
                            "goal": "rule" if v.get("goal") == "rule" else "incident",
                            **{
                                k: phrase(v, k) if phrase(v, k) in block else ""
                                for k in ("operation", "attempt")
                            },
                        }
                    )
            if not valid or (isinstance(candidates, list) and len(valid) != len(candidates)):
                valid.append(
                    {
                        "quote": block,
                        "goal": "incident",
                        "operation": "",
                        "attempt": "",
                        "expected": "требует уточнения",
                        "rule_source": "тикет",
                        "observed": "см. цитату",
                        "criterion": "установить причину",
                        "warning": "декомпозиция неполна: "
                        + (r["error"] or "CLI не вернул все дословные цитаты"),
                    }
                )
            for q in valid:
                if all(q["quote"] != p["quote"] for p in questions):
                    questions.append(q)
            if phrase(data, "query", 160):
                queries.append(phrase(data, "query", 160))
        for i, v in enumerate(questions, 1):
            q = dict(
                v,
                id=f"Q{i}",
                round=0,
                status="открыт",
                hypotheses=[],
                notes=[],
                local=None,
                decision=None,
                missing="",
                repeats=0,
            )
            self.c.save(q)
            self.c.event(q["id"], q["quote"][:200])
        self.c.put(
            "initial_query",
            " ".join(dict.fromkeys(queries))[:300]
            or next(iter(ticket.splitlines()), "")[:200]
            or ticket.strip()[:200],
        )
        self.c.put("split_done", True)

    def evidence(self, q):
        items = []
        for row in self.c.rows(q["id"]):
            if row["kind"] in {"plan", "split", "review", "discover"}:
                continue
            r = self.c.receipt(row)
            if r:
                items.append(
                    dict(
                        json.loads(row["intent"]),
                        id=r["id"],
                        code=r["code"],
                        error=r["error"],
                        out=r["out"][:1800],
                        version=r["version"],
                        owner=row["q"],
                        repositories=list(r.get("repositories", {})),
                        code_ref=r.get("code_ref"),
                    )
                )
        return items

    def context(self, q):
        evidence = self.evidence(q)
        initial = [e for e in evidence if e["owner"] == "*"]
        recent = [e for e in evidence if e["owner"] != "*"]
        return {
            "question": {
                k: q[k]
                for k in (
                    "id",
                    "quote",
                    "goal",
                    "expected",
                    "rule_source",
                    "observed",
                    "criterion",
                    "operation",
                    "attempt",
                    "local",
                )
            },
            "ticket_context": self.c.get("ticket_context", "")[:1800],
            "catalog": self.model_catalog(),
            "unavailable": self.reasons,
            "hypotheses": q["hypotheses"][-16:],
            "notes": q["notes"][-4:],
            "initial": [dict(e, out=e["out"][:650]) for e in initial[:48]],
            "evidence": recent[-10:],
        }

    def model_catalog(self):
        # Keep names and required arguments visible even for large MCP installations.
        catalog = {}
        for name, entry in self.catalog.items():
            if "tools" not in entry:
                catalog[name] = entry
                continue
            tools = {}
            for tool, spec in entry["tools"].items():
                schema = spec["schema"]
                tools[tool] = {
                    "description": spec["description"][:180],
                    "required": schema.get("required", []),
                    "arguments": {
                        k: v.get("type", v.get("$ref", "")) if isinstance(v, dict) else ""
                        for k, v in schema.get("properties", {}).items()
                    },
                }
            catalog[name] = {**entry, "tools": tools}
        return catalog

    def normalize(self, raw):
        if not isinstance(raw, dict):
            raise ValueError("ожидается объект проверки")
        name, act = phrase(raw, "source"), phrase(raw, "action")
        if name not in self.catalog:
            raise ValueError("выберите источник из каталога")
        kind = self.sources[name]["kind"]
        rules = {
            "files": {"search", "read"},
            "git": {"search", "read", "test"},
            "history_files": {"lookup"},
            "kb_http": {"search"},
            "graph_http": {"search"},
            "lookup": {"lookup"},
            "mcp": {"search", "lookup"},
        }
        if kind == "mcp" and self.sources[name].get("read_tool"):
            rules[kind].add("read")
        if kind == "mcp" and "tools" in self.catalog[name]:
            rules[kind] = {"call", "describe"}
        if act not in rules[kind] or (
            self.sources[name].get("role") == "history" and act not in {"lookup", "call"}
        ):
            raise ValueError("действие не поддерживается источником")
        if kind == "git" and "version" not in self.catalog[name]:
            raise ValueError(self.reasons.get(name, "Git недоступен"))
        job = {"action": act}
        if act == "describe":
            tool = phrase(raw, "tool")
            if tool not in self.catalog[name]["tools"]:
                raise ValueError("Выберите инструмент из каталога")
            job["tool"] = tool
            return name, job, [], [], "схема MCP-инструмента"
        if act == "call":
            tool = phrase(raw, "tool")
            args = raw.get("arguments", {})
            schema = self.catalog[name]["tools"].get(tool, {}).get("schema")
            if schema is None or not isinstance(args, dict) or len(dump(args)) > 8000:
                raise ValueError("Нужны имя доступного MCP-инструмента и JSON-аргументы")
            if not set(schema.get("required", [])) <= args.keys():
                raise ValueError(f"{tool}: обязательные аргументы {schema.get('required', [])}")
            job.update(tool=tool, arguments=args)
        elif act == "test":
            label = phrase(raw, "check")
            data = raw.get("input", {})
            if (
                label not in self.catalog[name]["checks"]
                or not isinstance(data, dict)
                or len(dump(data)) > 8000
            ):
                raise ValueError("нужны настроенная тестовая команда и небольшая JSON-фикстура")
            job.update(check=label, input=data)
            if raw.get("files"):
                if not self.catalog[name]["new_test_files"]:
                    raise ValueError("Доступны настроенные команды и JSON-фикстуры")
                job["files"] = diagnostic_files(raw["files"])
        elif act == "read":
            line = raw.get("line", 1)
            if type(line) is not int or line < 1 or not phrase(raw, "path"):
                raise ValueError("для чтения нужны файл и номер строки")
            job.update(path=phrase(raw, "path"), line=line)
        else:
            query = phrase(raw, "query", 240)
            if not query:
                raise ValueError("нужен узкий поисковый запрос")
            job["query"] = query

        def pair(key):
            v = raw.get(key)
            if (
                not isinstance(v, list)
                or len(v) != 2
                or not all(isinstance(t, str) and t.strip() and len(t) <= 400 for t in v)
                or v[0].strip() == v[1].strip()
            ):
                raise ValueError(f"{key}: требуются две разные версии или наблюдения")
            return [t.strip() for t in v]

        if act == "call" and not raw.get("predictions") and not raw.get("hypotheses"):
            return name, job, [], [], phrase(raw, "artifact")
        return name, job, pair("predictions"), pair("hypotheses"), phrase(raw, "artifact")

    def decide(self, q, d):
        """Check evidence provenance and precommitted predictions before requesting semantic review."""
        if not isinstance(d, dict):
            raise ValueError("нет структуры вывода")
        table = {r["id"]: r for r in self.c.rows(q["id"])}

        def cited(obj, id_key="id"):
            if not isinstance(obj, dict):
                raise ValueError("нужна ссылка на артефакт")
            row = table.get(phrase(obj, id_key))
            if not row or row["kind"] in {
                "plan",
                "split",
                "review",
                "clone",
                "discover",
                "describe",
            }:
                raise ValueError("нет инструментального артефакта по этому вопросу")
            res = self.c.receipt(row)
            quote = phrase(obj, "quote", 1200)
            if not res or res["code"] or not quote or quote not in res["out"]:
                raise ValueError("цитата не найдена в успешном выводе")
            return row, res, json.loads(row["intent"])

        row, res, intent = cited(d, "evidence")
        ps = intent["predictions"]
        if row["q"] != q["id"] or len(ps) != 2 or sum(p in res["out"] for p in ps) != 1:
            raise ValueError("проверка не различила две заранее записанные версии")
        rule, _, rule_intent = cited(d.get("rule"))
        if self.sources[rule_intent["source"]]["kind"] not in KB | {"git"} or rule["kind"] not in {
            "search",
            "read",
            "call",
        }:
            raise ValueError("нужно исходное правило из документа или кода")
        kind = phrase(d, "kind")
        if kind == "rule":
            if q["goal"] != "rule":
                raise ValueError("правило не устанавливает причину отклонения")
        elif kind in {"component", "incident", "trace"}:
            code_row, code, code_intent = cited(d.get("code"))
            sha = code["version"]
            if not (
                (
                    code_row["kind"] == "read"
                    and self.sources[code_intent["source"]]["kind"] == "git"
                )
                or (kind == "trace" and code_row["kind"] == "call" and code.get("code_ref"))
            ) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
                raise ValueError("требуется чтение кода фиксированного SHA")
            if kind != "trace":
                control = phrase(d, "control")
                winner = next(p for p in ps if p in res["out"])
                if (
                    row["kind"] != "test"
                    or sha != res["version"]
                    or intent["source"] != code_intent["source"]
                    or not control
                    or not any(
                        control in line and winner not in line for line in res["out"].splitlines()
                    )
                ):
                    raise ValueError("нужны тест обработчика и отдельный контроль на том же SHA")
            if kind in {"incident", "trace"}:
                hr, _, hi = cited(d.get("history"))
                h = d["history"]["quote"]

                operation = q["operation"] or phrase(d, "operation")
                attempt = q["attempt"] or phrase(d, "attempt")
                if not q["operation"] or not q["attempt"]:
                    anchor = q["operation"] or phrase(d, "anchor")
                    ticket = (self.c.path / "ticket.md").read_text()
                    if (
                        not anchor
                        or anchor not in ticket
                        or len(anchor) < 3
                        or not re.search(r"\d", anchor)
                        or anchor not in h
                    ):
                        raise ValueError(
                            "Свяжите найденные ID с идентификатором из жалобы в той же записи аудита"
                        )
                    d = dict(d, operation=operation, attempt=attempt, anchor=anchor)
                if (
                    "\n" in h
                    or hr["kind"] not in {"lookup", "call"}
                    or not self.history(hi["source"], hi["action"])
                    or not all(
                        x and re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", h)
                        for x in (operation, attempt, sha)
                    )
                ):
                    raise ValueError("нужна запись конкретной операции, попытки и SHA")
                if kind == "trace" and hr["id"] != row["id"]:
                    raise ValueError("трассировка должна быть различающей проверкой")
        else:
            raise ValueError("неизвестный уровень вывода")
        if not phrase(d, "summary"):
            raise ValueError("нет объяснения результата")
        fields = {"kind", "summary", "evidence", "quote", "rule"}
        if kind != "rule":
            fields.add("code")
        if kind in {"component", "incident"}:
            fields.add("control")
        if kind in {"incident", "trace"}:
            fields.add("history")
            fields.update(k for k in ("operation", "attempt", "anchor") if k in d)
        return {key: d[key] for key in fields}

    async def checks(self, q, reply):
        found = False
        for h in reply.get("hypotheses", []) if isinstance(reply.get("hypotheses"), list) else []:
            if isinstance(h, str) and h[:400] not in q["hypotheses"]:
                q["hypotheses"].append(h[:400])
        prior = {
            digest([e["source"], e["action"], e["source_version"]]): e
            for e in self.evidence(q)
            if e["owner"] == q["id"]
        }
        todo = []
        for raw in reply.get("checks", [])[:2] if isinstance(reply.get("checks"), list) else []:
            try:
                name = phrase(raw, "source") if isinstance(raw, dict) else ""
                if self.sources.get(name, {}).get("kind") == "git" and raw.get("action") in (
                    "read",
                    "search",
                    "test",
                ):
                    await self.checkout(name)
                name, job, pred, hyps, art = self.normalize(raw)
                if (
                    job["action"] == "lookup"
                    and q["operation"]
                    and q["operation"] not in job["query"]
                ):
                    raise ValueError("для чтения истории нужен ключ исходной операции")
                version = self.catalog[name].get("version") or await asyncio.to_thread(
                    snapshot, self.sources[name]
                )
                revision = phrase(raw, "revision")
                if revision and revision != version:
                    historic = [
                        e
                        for e in self.evidence(q)
                        if self.history(e["source"], e["action"]) and e["code"] == 0
                    ]
                    if (
                        self.sources[name]["kind"] != "git"
                        or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision)
                        or not any(
                            revision in line
                            and (
                                (
                                    q["operation"]
                                    and q["operation"] in line
                                    and (not q["attempt"] or q["attempt"] in line)
                                )
                                or (
                                    phrase(raw, "anchor")
                                    and phrase(raw, "anchor") in q["quote"]
                                    and phrase(raw, "anchor") in line
                                    and re.search(r"\d", phrase(raw, "anchor"))
                                )
                            )
                            for e in historic
                            for line in e["out"].splitlines()
                        )
                    ):
                        raise ValueError(
                            "Для перехода на другую ревизию нужен SHA из записи исходной попытки"
                        )
                    job["revision"] = version = revision
                key = digest([name, job, version])
                if key in prior:
                    old = prior[key]
                    if old.get("round") != q["round"]:
                        q["repeats"] += 1
                        q["notes"].append(
                            "Этот вход уже проверен; смените границу или источник: "
                            + str(old.get("id", ""))
                        )
                    continue
                if len(prior) >= self.cfg["checks_per_question"]:
                    q["notes"].append("Исчерпан бюджет инструментальных проверок")
                    break
                prior[key] = {"round": q["round"]}
                for h in hyps:
                    if h not in q["hypotheses"]:
                        q["hypotheses"].append(h)
                todo.append(
                    self.action(
                        q["id"],
                        "tool-" + key,
                        name,
                        job,
                        predictions=pred,
                        hypotheses=hyps,
                        artifact=art,
                        source_version=version,
                    )
                )
            except (ValueError, OSError) as exc:
                q["notes"].append(str(exc))
        if todo:
            results = await asyncio.gather(*todo)
            for r in results:
                if r.get("intent"):
                    self.observe(r["intent"]["source"], r)
                found |= bool(not r["code"] and r["out"].strip())
                if r["code"]:
                    q["notes"].append(f"{r['id']}: {r['error']}; сменить источник, версии открыты")
        return found

    async def investigate(self, q):
        if q["status"] != "открыт":
            return
        while q["round"] < self.cfg["rounds"] and time.time() < self.c.deadline:
            n = q["round"]
            ctx = self.context(q)
            plan = await self.model(q["id"], "plan", f"plan-{n}", ctx)
            reply = object_result(plan)
            if plan["code"]:
                q["notes"].append(plan["error"])
            missing = phrase(reply, "missing")
            if missing:
                q["missing"] = missing
            d = reply.get("decision")
            need_review = False
            if d:
                try:
                    d = self.decide(q, d)
                except ValueError as exc:
                    q["notes"].append("Ранний вывод отклонён: " + str(exc))
                    self.c.event(q["id"], q["notes"][-1])
                    need_review = True
                else:
                    # Include cited fragments even if an older check left the short context.
                    refs = [d.get("evidence")] + [
                        v.get("id") for v in d.values() if isinstance(v, dict)
                    ]
                    audit = []
                    for row in self.c.rows(q["id"]):
                        if row["id"] in refs:
                            r = self.c.receipt(row)
                            quotes = [d.get("quote", ""), d.get("control", "")] + [
                                v.get("quote", "") for v in d.values() if isinstance(v, dict)
                            ]
                            lines = r["out"].splitlines()
                            audit.append(
                                {
                                    "intent": json.loads(row["intent"]),
                                    "id": row["id"],
                                    "version": r["version"],
                                    "output": [
                                        line[:1800]
                                        for line in lines
                                        if any(
                                            isinstance(x, str) and x and x in line for x in quotes
                                        )
                                    ][:15],
                                }
                            )
                    review = await self.model(
                        q["id"], "review", f"verdict-{n}", dict(ctx, candidate=d, artifacts=audit)
                    )
                    verdict = object_result(review)
                    if verdict.get("accept") is True and phrase(verdict, "reason"):
                        if d["kind"] == "component":
                            q["local"] = d
                            q["notes"].append(
                                "Компонент воспроизведён. Теперь проверить исторические условия операции и SHA."
                            )
                            self.c.event(q["id"], q["notes"][-1])
                        else:
                            for key in ("operation", "attempt"):
                                if not q[key] and key in d:
                                    q[key] = d[key]
                            q.update(status="установлен", decision=d, missing="")
                            self.c.save(q)
                            self.c.event(q["id"], "Вывод подтверждён проверяющим")
                            return
                    else:
                        q["notes"].append(
                            phrase(verdict, "reason")
                            or review["error"]
                            or "Проверяющий запросил ещё одну проверку"
                        )
                        if verdict.get("checks"):
                            reply = verdict
            progress = await self.checks(q, reply)
            if not progress and (need_review or not d) and time.time() < self.c.deadline:
                review = await self.model(
                    q["id"],
                    "review",
                    f"redirect-{n}",
                    dict(self.context(q), task="Предложи различающую проверку в другом источнике."),
                )
                other = object_result(review)
                if phrase(other, "missing"):
                    q["missing"] = phrase(other, "missing")
                progress = await self.checks(q, other)
            q["round"] += 1
            q["stalls"] = 0 if progress else q.get("stalls", 0) + 1
            self.c.save(q)
            if q["stalls"] >= 2 or (
                q["local"]
                and not any(
                    s["kind"] == "history_files"
                    or s.get("role") == "history"
                    or any(
                        historical(s.get("server", name), tool)
                        for tool in self.catalog[name].get("tools", {})
                    )
                    for name, s in self.sources.items()
                )
            ):
                break
        q["status"] = "частичный"
        if q["local"]:
            q["missing"] = (
                q.get("missing")
                or "Запись исходной попытки с версией обработчика и значениями спорных полей."
            )
        elif not q["missing"]:
            q["missing"] = (
                q["notes"][-1] if q["notes"] else q["criterion"]
            ) or "Нужна запись исходной операции"
        self.c.save(q)
        self.c.event(q["id"], "Частичный результат · " + q["missing"])

    async def run(self):
        if self.c.get("instructions") != PROMPT_REV:
            raise ValueError(
                "Для продолжения нужна версия инструкций, зафиксированная в state.sqlite"
            )
        if any(not row["result"] for row in self.c.rows()):
            self.c.stage("Восстанавливаю результаты прерванных проверок")
            await self.c.recover()
        if not self.c.get("split_done"):
            self.c.stage("Разбор жалобы")
            await self.start()
        self.c.stage("Поиск по подключённым источникам")
        await asyncio.gather(
            *(self.source(n, self.c.get("initial_query")) for n in list(self.sources))
        )
        # Rebuild catalogue entries from completed receipts before resuming the next plan.
        for row in self.c.rows():
            if row["kind"] not in {"call", "read", "search", "clone"}:
                continue
            result = self.c.receipt(row)
            intent = json.loads(row["intent"])
            name = intent["source"]
            if result and name in self.sources:
                if row["kind"] == "clone":
                    self.checkout_result(name, result)
                else:
                    self.observe(name, result)
        self.c.put("catalog", self.catalog)
        self.c.stage("Проверка гипотез по вопросам")
        await asyncio.gather(*(self.investigate(q) for q in self.c.questions()))
        self.c.put("catalog", self.catalog)
        self.c.put("unavailable", self.reasons | self.cfg.get("unmapped", {}))
