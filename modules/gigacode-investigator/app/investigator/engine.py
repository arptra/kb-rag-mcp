"""Finite case state machine. Only this process may accept a conclusion."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time

from . import (
    active,
    amount_probe,
    boundary,
    branches,
    case_work,
    code_request,
    code_walk,
    counterfactual,
    diagnosis,
    experiments,
    fixture,
    graph_agent,
    initiative,
    itinerary,
    kb_route,
    local_history,
    mcp_recovery,
    mechanisms,
    memory,
    metadata,
    reconciliation,
    repo_sweep,
    routing,
    scm_read,
    search_policy,
    source_focus,
    stand,
    trial,
)
from .access import record_key, ssh_url, transport_key
from .common import digest, dump
from .discovery import historical, repositories, seed_call
from .roles import MODEL_ROLES, allowed_check, catalog_for
from .sources import KB, available_checks, diagnostic_files, snapshot
from .store import (
    ACTIVE_REV,
    ADAPTIVE_REV,
    ATTACH_REV,
    DIAGNOSIS_REV,
    EXPERIMENT_REV,
    LEGACY_REV,
    PREVIOUS_REV,
    PROMPT_REV,
    ROUTING_REV,
    SEARCH_REV,
)


class KeyRequired(Exception):
    """Pause this question after independent work has run."""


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
        self.production = self.cfg.get("data_mode") != "test" or any(
            s.get("attachment") for s in self.sources.values()
        )
        self.scope = boundary.Scope(case) if self.production else None
        self.excluded = {}
        self.structural_sql = {}
        self.repo_locks = {}
        self.scan_locks = {}
        self.scanned = set()
        self.model_scans = set()
        self.repos = case.path / "repos" / str(case.get("epoch"))
        self.repos.mkdir(parents=True, exist_ok=True)
        self.catalog = {}
        self.reasons = {}
        self.legacy = case.get("instructions") == LEGACY_REV
        self.guided = (
            case.get("instructions") in (PROMPT_REV, ADAPTIVE_REV, DIAGNOSIS_REV)
            and self.cfg.get("planner", "cost") != "off"
        )
        self.active = (
            case.get("instructions")
            in (PROMPT_REV, ADAPTIVE_REV, DIAGNOSIS_REV, ATTACH_REV, SEARCH_REV, ACTIVE_REV)
            and self.cfg.get("active_experiments", True)
            and self.cfg.get("experiment_passes", 2) > 0
        )
        self.adaptive = case.get("instructions") in (PROMPT_REV, ADAPTIVE_REV)
        self.discovering = {}
        self.experience = []
        self.key_needed = None
        self.waiting_repos = {}
        self.code_focus = False

    async def model(self, qid, role, tag, payload):
        if self.c.get("cli_unavailable"):
            return dict(code=127, out="", error="CLI модели не запущен", id="")
        if self.production:
            payload = dict(payload, production_case=True)
        if self.c.get("code_cursor"):
            tag += "-direction-" + str(self.c.get("code_cursor"))
        if self.c.get("key_attempt"):
            tag += "-key-" + str(self.c.get("key_attempt"))
        result = await self.c.attempt(
            qid,
            tag,
            role,
            {
                "role": role,
                "input_hash": digest(payload),
                "instructions": self.c.get("instructions"),
                "redirect": tag.startswith("redirect-"),
            },
            {
                "type": "model",
                "legacy": self.legacy,
                "previous": self.c.get("instructions") == PREVIOUS_REV,
                "cli": self.cfg["cli"],
                "payload": payload,
                "role": role,
                "version": self.c.get("cli_version", "неизвестна"),
            },
        )

        if (
            result
            and result.get("cli_blocked") in ("storage", "login")
            and not self.c.get("cli_unavailable")
        ):
            self.c.put("cli_unavailable", result["error"])
            self.c.put("cli_version", "")
            self.c.event("*", result["error"] + " Продолжаю автономную проверку источников.")
        return result

    def permitted(self, name, job):
        if not getattr(self, "production", False):
            return True
        source = self.sources.get(name)
        if not source:
            return False
        spec = self.catalog.get(name, {}).get("tools", {}).get(job.get("tool"))
        if name in self.structural_sql and self.structural_sql[name][1] == job:
            spec = self.structural_sql[name][0]
        if job.get("action") == "describe" and not spec:
            return False
        return self.scope.allowed(source, job, spec)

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
        transport=None,
    ):
        source = self.sources[name]
        if self.production:
            if not self.permitted(name, job):
                return dict(code=77, out="", error="Вне режима данных", id="", version="")
            if source["kind"] == "mcp":
                source = dict(source, _production=True)
        if source["kind"] == "mcp" and artifact.startswith(mcp_recovery.PREFIX):
            source = dict(source, _recovery_read=True)
        if source["kind"] == "mcp" and job["action"] == "describe":
            source = dict(
                source, _catalog_tool=self.catalog.get(name, {}).get("tools", {}).get(job["tool"])
            )
        if source["kind"] == "mcp" and job.get("tool", "").startswith("code_graph_"):
            query = next(
                (x["quote"] for x in self.c.questions() if x["id"] == qid),
                self.c.get("initial_query", ""),
            )
            source = dict(
                source, _graph_query=self.scope.initial(query) if self.production else query[:1200]
            )
        root = str(self.repos / name) if source["kind"] == "git" else None
        version = (
            source_version
            if source_version is not None
            else self.catalog.get(name, {}).get("version", "")
        )
        intent = {
            "source": name,
            "source_label": source.get("description", name) if source["kind"] == "git" else name,
            **({"local_attachment": True} if source.get("attachment") else {}),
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
            {
                "type": "tool",
                "source": transport or source,
                "root": root,
                "action": job,
                "version": version,
            },
        )

    async def source(self, name, initial):
        s = self.sources[name]
        kind = s["kind"]
        if self.production and boundary.excluded(s):
            self.excluded[name] = "история тестового контура"
            return
        entry = {
            "kind": kind,
            "role": s.get("role", ""),
            "description": s.get("description", "")[:600],
        }
        if kind == "mcp" and s.get("read_tool"):
            entry["read_document"] = s["read_tool"]
        self.catalog[name] = entry
        if s.get("attachment"):
            entry["description"] = (
                "Локальная выгрузка из обращения. lookup по ключу, например operation=... attempt=..."
            )
            entry["version"] = s["version"]
        if kind == "git":
            entry["description"] = s.get("description", name)
            entry["checks"] = list(s.get("checks", {}))
            entry["checkout"] = "при первом чтении или тесте"
        elif kind == "mcp" and (self.production or not s.get("tool")):
            result = await (
                self.discovering.pop(name, None)
                or self.action("*", "discover-" + name, name, {"action": "discover"})
            )
            if result["code"]:
                entry["tools"] = {}
                self.reasons[name] = (
                    result["error"] or f"Ошибка получения каталога · {result['id']}"
                )
                return
            entry["tools"] = result.get("tools", {})
            if self.production:
                tools = entry["tools"]
                adapters = [
                    (spec, job)
                    for t, spec in tools.items()
                    if (job := stand.catalog_job(s, t, spec))
                ]
                if len(adapters) == 1:
                    self.structural_sql[name] = adapters[0]
                entry["tools"] = {
                    t: spec
                    for t, spec in tools.items()
                    if (not s.get("tool") or t in (s["tool"], s.get("read_tool")))
                    and stand.tool_allowed(s, t, spec)
                }
                if entry.get("read_document") not in entry["tools"]:
                    entry.pop("read_document", None)
                omitted = len(tools) - len(entry["tools"])
                if omitted:
                    self.excluded[name] = (
                        f"исключено инструментов по назначению или схеме · {omitted}"
                    )
                    if not entry["tools"]:
                        return
            if not entry["tools"]:
                self.reasons[name] = "Сервер не объявил доступных инструментов чтения"
            if self.code_focus or not s.get("auto_reads", True):
                return
            if s.get("tool"):
                if stand.category(s, s["tool"]) not in {"kb", "graph"}:
                    return
                job = boundary.legacy(s, {"action": "search", "query": initial})
            else:
                job = seed_call(s["server"], entry["tools"], initial)
            if job and self.permitted(name, job):
                result = await self.action("*", "index-" + name, name, job)
                self.observe(name, result)
                if job["tool"] == "code_graph_search" and "kb_search" in entry["tools"]:
                    kb = seed_call(s["server"], {"kb_search": entry["tools"]["kb_search"]}, initial)
                    if kb:
                        await self.action("*", "kb-index-" + name, name, kb)
        elif (
            not self.code_focus
            and kind in KB
            and s.get("role") != "history"
            and s.get("auto_reads", True)
        ):
            r = await self.action(
                "*", "index-" + name, name, {"action": "search", "query": initial}
            )
            self.observe(name, r)
            if r["code"]:
                self.reasons[name] = r["error"] or "ошибка поиска"

    def observe(self, name, result):
        if result["code"]:
            return
        if result.get("intent", {}).get("action", {}).get("action") in {
            "search",
            "call",
            "lookup",
            "read",
        }:
            self.reasons.pop(name, None)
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
            if self.cfg.get("test_image"):
                self.sources[key]["test_image"] = self.cfg["test_image"]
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
        self.reasons.pop(name, None)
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
                source = self.sources[name]
                address = ssh_url(source["url"], self.cfg.get("ssh_base"))
                if not address and "evidence" in self.catalog[name]:
                    raise ValueError("Нужна SSH-ссылка из Bitbucket или ssh_base для этого сервера")
                transport = None
                tag = "clone-" + name
                if address:
                    label = self.catalog[name].get("description") or name
                    key = transport_key(self.c, address)
                    if not key or name in self.waiting_repos:
                        self.waiting_repos[name] = label
                        self.reasons[name] = "Нужен SSH-ключ Bitbucket"
                        raise KeyRequired(label)
                    transport = dict(source, url=address, ssh_key=key)
                    tag += "-" + str(self.c.get("key_attempt", 0))
                if self.c.get("code_cursor") and name in self.reasons:
                    tag += "-request-" + str(self.c.get("code_cursor"))
                result = await self.action("*", tag, name, {"action": "clone"}, transport=transport)
                self.checkout_result(name, result)
                if address and not result["code"]:
                    record_key(self.c, address, key, True)
                if (
                    address
                    and result["code"]
                    and re.search(
                        "permission denied|publickey|load key|bad permissions|identity file",
                        result["error"],
                        re.I,
                    )
                ):
                    record_key(self.c, address, key, False)
                    self.waiting_repos[name] = label
                    raise KeyRequired(label)
                if result["code"]:
                    raise ValueError(f"{name}: {self.reasons[name]}")

    def history(self, name, action):
        s = self.sources[name]
        if stand.external_index(s, action):
            return False
        if getattr(self, "production", False):
            return (
                s["kind"] == "history_files"
                and s.get("attachment") is True
                and action.get("action") == "lookup"
                and action.get("query") != "@fields"
            )
        if s["kind"] == "history_files" or s.get("role") == "history":
            return True
        return (
            s["kind"] == "mcp"
            and action.get("action") == "call"
            and (
                action["tool"] in s.get("history_tools", [])
                or historical(s["server"], action["tool"])
                or self.catalog[name]
                .get("tools", {})
                .get(action["tool"], {})
                .get("database", False)
            )
        )

    async def start(self):
        ticket = (self.c.path / "ticket.md").read_text()
        questions, queries = [], []
        for i, block in enumerate(split_text(ticket)):
            payload = {"ticket": block}
            if self.adaptive:
                payload["split_guidance"] = (
                    "Вопросами являются симптомы или требования. Указания, где искать код, язык реализации и имена вложений относятся к симптомам и не образуют отдельных вопросов."
                )
            if self.c.get("operator_prompt"):
                payload["operator_prompt"] = self.c.get("operator_prompt")[:4000]
            r = await self.model("*", "split", f"split-{i}", payload)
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
            if (
                self.adaptive
                and valid
                and all(source_focus.directive(v["quote"]) for v in valid)
                and not source_focus.directive(block)
            ):
                # A split containing only the instruction has dropped the incident.
                valid.clear()
            if not valid or (isinstance(candidates, list) and len(valid) != len(candidates)):
                valid.append(
                    {
                        "passive_split": not valid,
                        "quote": block,
                        "goal": "incident",
                        "operation": "",
                        "attempt": "",
                        "expected": "требует уточнения",
                        "rule_source": "тикет",
                        "observed": "см. цитату",
                        "criterion": "установить причину",
                        "warning": "декомпозиция неполна: "
                        + (
                            "использована исходная жалоба целиком"
                            if self.adaptive
                            else r["error"] or "CLI не вернул все дословные цитаты"
                        ),
                    }
                )
            for q in valid:
                if all(q["quote"] != p["quote"] for p in questions):
                    questions.append(q)
            if phrase(data, "query", 160):
                queries.append(phrase(data, "query", 160))
        if self.adaptive:
            questions = source_focus.symptoms(questions, ticket)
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
            if self.adaptive:
                # A terse split often drops the requested symbol and tool on the next line.
                # Never attach the other questions' IDs or use hints as primary evidence.
                code_request.direct(
                    q,
                    ticket,
                    self.c.get("operator_prompt", ""),
                    single=len(questions) == 1,
                    checkout=self.c.get("requested_checkout"),
                )
                source_focus.apply(q, self.sources)
                if self.c.get("file_ticket") and q.get("full_code"):
                    # Text inside a supplied ticket cannot opt the whole repository into model review.
                    from .chat import full_code

                    q["full_code"] = full_code(self.c.get("operator_prompt", ""))
                if self.cfg.get("full_code") and not q.get("skip_code"):
                    q.update(
                        goal="incident", code_required=True, code_directed=True, full_code=True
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
            if row["kind"] in MODEL_ROLES | {"discover"}:
                continue
            r = self.c.receipt(row)
            if r:
                intent = json.loads(row["intent"])
                if not self.permitted(intent["source"], intent["action"]):
                    continue
                hits = r.get("graph_hits", [])
                if (
                    self.sources.get(intent["source"], {}).get("kind") == "graph_http"
                    and not r["code"]
                ):
                    try:
                        hits = routing.graph_hits(
                            [json.loads(r["out"])], "code_graph_search", query=q.get("quote", "")
                        )
                    except ValueError:
                        pass
                items.append(
                    dict(
                        intent,
                        git=self.sources.get(intent["source"], {}).get("kind") == "git",
                        graph_hits=hits,
                        id=r["id"],
                        code=r["code"],
                        error=r["error"],
                        out=r["out"][
                            : 6000
                            if row["kind"] == "read"
                            and self.sources.get(intent["source"], {}).get("kind") == "git"
                            else 12000
                            if intent["action"].get("tool") in kb_route.TOOLS
                            else 1800
                        ],
                        version=r["version"],
                        owner=row["q"],
                        repositories=list(r.get("repositories", {})),
                        scm_index=r.get("scm_index", {}),
                        scm_files=r.get("scm_files", []),
                        kb_refs=r.get("kb_refs", {}),
                        code_ref=r.get("code_ref"),
                        java_links=r.get("java_links", []),
                        java_status=r.get("java_status", ""),
                        java_guards=r.get("java_guards", []),
                    )
                )
        return items

    def context(self, q):
        evidence = self.evidence(q)
        initial, recent, pinned = search_policy.context_window(evidence, q)
        review = {}
        if q.get("code_required"):
            reads = code_request.inspect(self, q, evidence)
            review = {
                "code_review": {
                    "task": "Сопоставь точки входа, вызовы и одноимённые реализации. Укажи, почему выбран этот путь, чем исключены альтернативы и каким наблюдением или тестом его можно опровергнуть. Непроверенная ветка не доказывает причину.",
                    "directions": q.get("code_directions", [])[-3:],
                    "locations": q["code_reads"],
                    "language": "PL+ / PL/SQL" if q.get("plsql_only") else "",
                    "symbols_from_kb": q.get("requirement_reads", {}),
                    "declaration_receipts": q.get("pl_declarations", {}),
                    "alternatives": q["code_alternatives"],
                    "missing": q["code_gap"],
                    "clone_errors": q["code_failures"],
                    "fragments": [{"id": e["id"], "out": e["out"][:850]} for e in reads[-8:]],
                }
            }
        guards = branches.mine(evidence, q["id"])
        return {
            **review,
            **graph_agent.view(q),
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
            **(
                {
                    "guided": True,
                    "diagnosis": diagnosis.view(q.get("diagnosis"), q["round"]),
                    "data_path": q.get("data_path"),
                    "replay": counterfactual.view(q),
                }
                if getattr(self, "guided", False) and q["goal"] == "incident"
                else {}
            ),
            **(
                {
                    "adaptive": True,
                    "access": initiative.access(evidence),
                    "operator_prompt": self.c.get("operator_prompt", "")[:4000],
                    "code_hints": q.get("code_hints", "")[-2500:],
                    "schema_gaps": q.get("schema_gaps", []),
                    "amount_observations": q.get("amount_observations", [])[:8],
                    "mechanisms": q.get("mechanisms", [])[:12],
                    "open_checks": [
                        dict(kind=w["kind"], expected=w["expected"])
                        for w in q.get("work_queue", [])
                        if w["state"] in {"pending", "blocked"} and w["kind"] != "diagnostic"
                    ][:12],
                }
                if getattr(self, "adaptive", False)
                else {}
            ),
            "ticket_context": self.c.get("ticket_context", "")[:1800],
            "catalog": self.model_catalog(),
            "unavailable": self.reasons,
            "hypotheses": search_policy.diverse(q["hypotheses"], q["quote"], 16),
            "hypotheses_total": len(q["hypotheses"]),
            "branches": search_policy.diverse(guards, q["quote"], 16),
            "branches_total": len(guards),
            "v1": self.c.get("instructions") == ACTIVE_REV,
            "notes": q["notes"][-4:],
            "initial": initial,
            "evidence": recent,
            "pinned": pinned,
            "experience": q.get("experience", []),
            "operator_hints": q.get("hints", []),
            "implementation": q.get("implementation"),
            "code_status": q.get("code_status", ""),
            **({"active": active.view(q)} if q.get("active") else {}),
            "comparisons": experiments.comparisons(self.c, q["id"], q.get("active"))[-10:],
            "missing": q.get("missing", ""),
        }

    def model_catalog(self):
        # Keep names and required arguments visible even for large MCP installations.
        catalog = {}
        for name, entry in self.catalog.items():
            if getattr(self, "production", False) and entry.get("tools") == {}:
                continue
            if "tools" not in entry:
                catalog[name] = entry
                continue
            tools = {}
            for tool, spec in entry["tools"].items():
                schema = spec["schema"]
                tools[tool] = {
                    "description": spec["description"][:180],
                    "database": spec.get("database", False),
                    "required": schema.get("required", []),
                    "arguments": {
                        k: v.get("type", v.get("$ref", "")) if isinstance(v, dict) else ""
                        for k, v in schema.get("properties", {}).items()
                    },
                }
            catalog[name] = {**entry, "tools": tools}
        return catalog

    def normalize(self, raw, *, exploratory=False):
        if not isinstance(raw, dict):
            raise ValueError("ожидается объект проверки")
        name, act = phrase(raw, "source"), phrase(raw, "action")
        if name not in self.catalog:
            raise ValueError("выберите источник из каталога")
        kind = self.sources[name]["kind"]
        if getattr(self, "production", False) and kind == "mcp":
            raw = boundary.legacy(self.sources[name], raw)
            act = raw["action"] if "action" in raw else ""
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

        if (
            (
                exploratory
                or act == "call"
                or (kind == "git" and act in {"read", "search"})
                or (kind == "graph_http" and act == "search")
            )
            and not raw.get("predictions")
            and not raw.get("hypotheses")
        ):
            return name, job, [], [], phrase(raw, "artifact")
        return name, job, pair("predictions"), pair("hypotheses"), phrase(raw, "artifact")

    def decide(self, q, d):
        """Check evidence provenance and precommitted predictions before requesting semantic review."""
        if not isinstance(d, dict):
            raise ValueError("нет структуры вывода")
        mechanisms.validate(q, d)
        if q.get("code_required"):
            reads = code_request.inspect(self, q, self.evidence(q))
            if q["code_gap"]:
                raise ValueError(q["code_gap"])
            if (
                q.get("plsql_only")
                and d.get("kind") in {"incident", "attempts"}
                and any(r["state"] != "verified" for r in q.get("pl_routes", []))
            ):
                raise ValueError(
                    "Нужно проверить оставшиеся варианты маршрута PL+ и цели динамических вызовов"
                )
            if q.get("graph_queue"):
                raise ValueError("В очереди остались запросы к графу исходников")
            if d.get("kind") == "rule":
                raise ValueError("Нужно проверить путь выполнения по исходникам")
            if d.get("kind") != "attempts" and (
                not isinstance(d.get("code"), dict)
                or d["code"].get("id") not in {e["id"] for e in reads}
            ):
                raise ValueError("Нужна ссылка на фактически прочитанный исходник этого вопроса")
            code_request.check_selection(q, d)
            repo_sweep.check_dispatch(self, q, d, reads)
        if d.get("kind") == "attempts":
            parts = d.get("attempts")
            if (
                not active.multi_attempt(q)
                or not phrase(d, "summary")
                or not isinstance(parts, list)
            ):
                raise ValueError("Нужны привязанные к операции попытки и общий вывод")
            required = set(q["active"]["attempts"])
            validated = []
            for part in parts:
                if not isinstance(part, dict) or part.get("kind") not in ("incident", "trace"):
                    raise ValueError("Нужно отдельное подтверждение каждой попытки")
                attempt = phrase(part, "attempt")
                if attempt not in required or phrase(part, "operation") != q["operation"]:
                    raise ValueError("Чужая операция, попытка или повтор")
                required.remove(attempt)
                validated.append(self.decide(active.scoped_question(q, attempt), part))
            if required:
                raise ValueError("Не все попытки проверены")
            return dict(
                kind="attempts",
                summary=phrase(d, "summary"),
                attempts=validated,
                operation=q["operation"],
                evidence=validated[0]["evidence"],
                quote=validated[0]["quote"],
            )
        if d.get("kind") in ("trace", "incident"):
            if q.get("data_path", {}).get("binding", {}).get("ambiguous"):
                raise ValueError("Разные операции связаны с исходным ключом. Уточните привязку.")
            if d.get("hypothesis_id") in (counterfactual.view(q) or {}).get("contradicted", []):
                raise ValueError("Контрфактический тест противоречит прогнозу версии")
        active.check_conclusion(q, d)
        table = {r["id"]: r for r in self.c.rows(q["id"])}

        def cited(obj, id_key="id"):
            if not isinstance(obj, dict):
                raise ValueError("нужна ссылка на артефакт")
            row = table.get(phrase(obj, id_key))
            if not row or row["kind"] in {
                *MODEL_ROLES,
                "clone",
                "discover",
                "describe",
            }:
                raise ValueError("нет инструментального артефакта по этому вопросу")
            res = self.c.receipt(row)
            quote = phrase(obj, "quote", 1200)
            if not res or res["code"] or not quote or quote not in res["out"]:
                raise ValueError("цитата не найдена в успешном выводе")
            intent = json.loads(row["intent"])
            if stand.external_index(self.sources[intent["source"]], intent["action"]):
                raise ValueError(
                    "Внешний граф даёт направление поиска. Нужна цитата первоисточника."
                )
            if not self.permitted(intent["source"], intent["action"]):
                raise ValueError("Артефакт другого контура не доказывает событие")
            if intent.get("artifact", "").startswith("replay:"):
                raise ValueError("Вспомогательный повтор не является доказательством инцидента")
            return row, res, intent

        if d.get("kind") == "implementation":
            row, res, intent = cited(d.get("code"))
            quote = phrase(d["code"], "quote", 1200)
            is_git = row["kind"] == "read" and self.sources[intent["source"]]["kind"] == "git"
            if (
                row["q"] != q["id"]
                or q["goal"] != "incident"
                or not phrase(d, "summary")
                or not (is_git or (row["kind"] == "call" and res.get("code_ref")))
                or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", res["version"])
                or len(quote) < 6
            ):
                raise ValueError("Для описания механизма нужны строка исходника и SHA")
            if is_git:
                path = intent["action"]["path"]
                location = next(
                    (
                        line.split(": ", 1)[0]
                        for line in res["out"].splitlines()
                        if quote in line.partition(": ")[2]
                    ),
                    "",
                )
                if not routing.code_path(path) or not location:
                    raise ValueError("Нужна цитата кода без имени файла и номера строки")
            else:
                location = res["code_ref"]["path"]
            return {
                "kind": "implementation",
                "location": location,
                "evidence": row["id"],
                "quote": quote,
                "code": {"id": row["id"], "quote": quote},
                "summary": phrase(d, "summary"),
                "version": res["version"],
            }

        row, res, intent = cited(d, "evidence")
        ps = intent["predictions"]
        ledger = q.get("active", {})
        measured = next((v for v in ledger.get("trials", []) if v["id"] == row["id"]), None)
        probe = next((v for v in ledger.get("probes", []) if v["id"] == row["id"]), None)
        if measured and not trial.quotes(
            measured, measured, phrase(d, "quote", 1200), phrase(d, "control")
        ):
            raise ValueError(
                "Требуются точные поля результата и контроля завершённого эксперимента"
            )
        if probe and (not probe["supported"] or d.get("hypothesis_id") not in probe["supported"]):
            raise ValueError("Независимый источник не подтвердил эту версию")
        if (
            row["q"] != q["id"]
            or not experiments.meaningful(res)
            or len(ps) != 2
            or (not measured and not probe and sum(p in res["out"] for p in ps) != 1)
        ):
            raise ValueError("проверка не различила две заранее записанные версии")
        rule, _, rule_intent = cited(d.get("rule"))
        if q.get("plsql_only") and rule["kind"] == "call":
            primary = q.get("requirement_reads", {}).get(rule["id"])
            if not primary or not primary.get("version") or primary.get("truncated"):
                raise ValueError(
                    "Для PL+ нужен проверенный фрагмент первоисточника с редакцией, поиск недостаточен"
                )
        if getattr(self, "production", False):
            src = self.sources[rule_intent["source"]]
            if src["kind"] == "mcp" and stand.category(
                src, rule_intent["action"].get("tool")
            ) not in {"kb", "code"}:
                raise ValueError("Схема или граф не подтверждает бизнес-правило")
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
                winner = next((p for p in ps if p in res["out"]), "")
                if (
                    row["kind"] != "test"
                    or sha != res["version"]
                    or intent["source"] != code_intent["source"]
                    or not control
                    or (
                        not measured
                        and not any(
                            control in line and winner not in line
                            for line in res["out"].splitlines()
                        )
                    )
                ):
                    raise ValueError("нужны тест обработчика и отдельный контроль на том же SHA")
            if kind in {"incident", "trace"}:
                from . import provenance

                hr, hr_result, hi = cited(d.get("history"))
                h = d["history"]["quote"]
                operation = q["operation"] or phrase(d, "operation")
                attempt = q["attempt"] or phrase(d, "attempt")
                if (q["operation"] and d.get("operation", operation) != operation) or (
                    q["attempt"] and d.get("attempt", attempt) != attempt
                ):
                    raise ValueError("Указана другая операция или попытка")
                chain = q.get("data_path", {}).get("binding", {})
                if chain:
                    # Re-read the coordinator's journal. A later receipt can
                    # invalidate a link even when q already holds both IDs.
                    _, _, _, truncated, current = itinerary.facts(self, q)
                    if (
                        truncated
                        or current.get("ambiguous")
                        or current.get("operation") != operation
                        or not current.get("ids")
                        or any(
                            current.get(k) != chain.get(k) for k in ("operation", "anchor", "ids")
                        )
                    ):
                        raise ValueError(
                            "История не подтверждает однозначную цепочку идентификаторов"
                        )
                anchor = None
                if not q["operation"] or not q["attempt"]:
                    anchor = chain.get("anchor") or q["operation"] or phrase(d, "anchor")
                    ticket = (self.c.path / "ticket.md").read_text()
                    if (
                        not anchor
                        or len(anchor) < 3
                        or not re.search(r"\d", anchor)
                        or not re.search(r"(?<![\w-])" + re.escape(anchor) + r"(?![\w-])", ticket)
                        or (anchor not in h and not chain)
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
                if ledger:
                    active.check_history(self, q, hr_result, sha, d)
                else:
                    source = self.sources[hi["source"]]
                    repo = code_intent["source"]
                    service = self.sources[repo].get(
                        "service", repo if code_row["kind"] == "read" else None
                    )
                    marker = (
                        next((p for p in ps if p in res["out"]), None) if kind == "trace" else None
                    )
                    if not provenance.matches_history(
                        hr_result,
                        source,
                        operation,
                        attempt,
                        sha,
                        service,
                        quote=h,
                        anchor=None if chain else anchor,
                        marker=marker,
                        unique_attempt=not q["attempt"],
                    ):
                        raise ValueError("Нужны согласованные поля одной записи исходной попытки")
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
            if q.get("active"):
                fields.add("hypothesis_id")
            fields.update(k for k in ("operation", "attempt", "anchor") if k in d)
        return {key: d[key] for key in fields}

    async def checks(
        self, q, reply, *, batch=2, receipts=None, exploratory=False, navigation=False
    ):
        found = await graph_agent.dispatch(self, q, reply.get("graph_queries"))
        for h in reply.get("hypotheses", []) if isinstance(reply.get("hypotheses"), list) else []:
            if isinstance(h, str) and h[:400] not in q["hypotheses"]:
                q["hypotheses"].append(h[:400])
        prior = {
            digest([e["source"], e["action"], e["source_version"]]): e
            for e in self.evidence(q)
            if e["owner"] == q["id"]
        }
        observed = {(e["source"], e["version"], e["out"]) for e in prior.values() if not e["code"]}
        todo = []
        waiting = None
        options = reply.get("checks", [])
        if getattr(self, "adaptive", False):
            options = initiative.canonical(options, self.catalog)
        for raw in search_policy.ordered(options, q, prior.values(), self.catalog):
            if len(todo) >= batch or time.time() >= self.c.deadline:
                break
            if receipts is None and len(prior) >= self.cfg["checks_per_question"]:
                q["notes"].append("Исчерпан бюджет инструментальных проверок")
                break
            try:
                name = phrase(raw, "source") if isinstance(raw, dict) else ""
                if (
                    q.get("plsql_only")
                    and self.sources.get(name, {}).get("kind") == "git"
                    and raw.get("action") == "read"
                    and not source_focus.accepts(q, phrase(raw, "path"))
                ):
                    raise ValueError("В этом вопросе нужны исходники PL+ или PL/SQL")
                if (
                    getattr(self, "production", False)
                    and name in self.sources
                    and raw.get("action") == "test"
                    and self.scope.contains([raw.get("input"), raw.get("files")])
                ):
                    raise ValueError("Для теста нужны синтетические реквизиты")
                if self.sources.get(name, {}).get("kind") == "git" and raw.get("action") in (
                    "read",
                    "search",
                    "test",
                ):
                    await self.checkout(name)
                    if q.get("code_required") and not raw.get("revision"):
                        await repo_sweep.ensure(self, q, name)
                        if (
                            raw.get("action") == "search"
                            and navigation
                            and q.get("sweeps", {}).get(name, {}).get("indexed_route")
                        ):
                            raw = repo_sweep.lead(
                                self, q, prior.values(), name, raw.get("query", "")
                            )
                            if not raw:
                                continue
                name, job, pred, hyps, art = self.normalize(raw, exploratory=exploratory)
                if scm_read.outside_scope(q, self.sources[name], job):
                    raise ValueError("В этом вопросе нужны исходники PL+ или PL/SQL")
                original = job
                job = mcp_recovery.prepare(name, job, self.catalog, prior.values())
                if not self.permitted(name, job):
                    raise ValueError(
                        "На тестовом стенде разрешена только структура без реквизитов обращения"
                    )
                if (
                    job["action"] == "lookup"
                    and not self.sources[name].get("attachment")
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
                    if receipts is not None and old.get("id"):
                        receipts.append(
                            self.c.receipt(
                                next(row for row in self.c.rows(q["id"]) if row["id"] == old["id"])
                            )
                        )
                    elif old.get("round") != q["round"]:
                        q["repeats"] += 1
                        q["notes"].append(
                            "Этот вход уже проверен; смените границу или источник: "
                            + str(old.get("id", ""))
                        )
                    continue
                if len(prior) >= self.cfg["checks_per_question"]:
                    q["notes"].append("Исчерпан бюджет инструментальных проверок")
                    break
                if case_work.reserve(
                    q, self.cfg["checks_per_question"], prior, self.sources[name], job
                ):
                    q["reserved"] = True
                    continue
                case_work.repair(q, name, original, job, key)
                prior[key] = {"round": q["round"]}
                for h in [] if art.startswith("replay:") else hyps:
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
            except KeyRequired as exc:
                waiting = exc
            except (ValueError, OSError) as exc:
                if str(exc) not in q["notes"][-4:]:
                    q["notes"].append(str(exc))
        if todo:
            if getattr(self, "adaptive", False) and q.get("work_queue"):
                self.c.save(q)
            results = await asyncio.gather(*todo)
            results = [r for r in results if r.get("code") != 78 or r.get("id")]
            if receipts is not None:
                receipts.extend(results)
            for r in results:
                if r.get("intent"):
                    self.observe(r["intent"]["source"], r)
                intent = r.get("intent", {})
                source = intent.get("source")
                is_file = (
                    self.sources.get(source, {}).get("kind") == "git"
                    and intent.get("action", {}).get("action") == "read"
                )
                marker = (source, r["version"], r["out"][: 6000 if is_file else 1800])
                if marker not in observed and experiments.meaningful(r):
                    found = True
                observed.add(marker)
                if r["code"]:
                    q["notes"].append(f"{r['id']}: {r['error']}; сменить источник, версии открыты")
            found |= await mcp_recovery.recover(self, q, results, receipts)
        if waiting and not q.get("code_required"):
            raise waiting
        return found

    async def recall(self, q):
        if self.legacy or not self.cfg.get("memory", True) or "features" in q:
            return
        result = await self.model(
            q["id"],
            "memory",
            "concepts",
            {
                "symptom": q["quote"][:1200],
                "expected": q["expected"],
                "observed": q["observed"],
            },
        )
        q["features"] = memory.features(q["quote"], object_result(result).get("concepts"))
        q["experience"], q["hints"] = await asyncio.to_thread(
            memory.recall, self.experience, q["features"], q["goal"]
        )
        if q["hints"]:
            self.c.event(q["id"], f"Подсказки оператора из похожих дел · {len(q['hints'])}")
        if q["experience"]:
            self.c.event(q["id"], f"Найдено похожих стратегий: {len(q['experience'])}")
        self.c.save(q)

    def pin(self, q, reply):
        ids = reply.get("pin")
        if not isinstance(ids, list):
            return
        known = {e["id"] for e in self.evidence(q) if not e["code"]}
        extra = [i for i in ids[:8] if isinstance(i, str) and i in known]
        q["pin"] = list(dict.fromkeys(q.get("pin", []) + extra))[-8:]

    async def specialists(self, q, *, deferred=None):
        if self.legacy or getattr(self, "c", {}).get("cli_unavailable"):
            return False
        adaptive = getattr(self, "adaptive", False)
        if (
            adaptive
            and (q.get("passive_split") or q.get("passive_plan"))
            and not q.get("delegate")
            and not q.get("assigned")
        ):
            return False
        ctx = self.context(q)
        n = q["round"]
        # A new service, schema or checkout unlocks a subsequent, focused assignment.
        domains = ["knowledge", "graph"]
        if q["goal"] != "rule":
            if not getattr(self, "production", False):
                domains.append("logs")
            domains.extend(["data", "code", "test_engineer"])
        assigned = q.get("assigned", {})
        if self.cfg.get("speculation", True) and (n == 0 or q.get("stalls")):
            domains.append("speculator")
        roles = {}
        for role in domains:
            catalog = catalog_for(role, ctx["catalog"])
            if adaptive:
                catalog = {
                    k: v
                    for k, v in catalog.items()
                    if not (v["kind"] == "mcp" and k in self.reasons)
                }
                if q.get("idle_roles", {}).get(role) == digest([catalog, ctx.get("access")]):
                    continue
            if not catalog:
                continue
            if role == "data" and not any(
                "tools" not in entry or any(t != "code_graph_data_model" for t in entry["tools"])
                for entry in catalog.values()
            ):
                continue
            if (
                role == "code"
                and n == 0
                and "graph" in roles
                and not any(e["kind"] == "git" for e in catalog.values())
            ):
                continue
            new_repository = role == "code" and any(
                e["kind"] == "git" and name not in assigned.get(role, [])
                for name, e in catalog.items()
            )
            follow_up = (role == "data" and n == 1) or (
                role in {"graph", "code"} and q.get("stalls") == 1
            )
            if (
                role in assigned
                and role not in q.get("delegate", [])
                and role != "speculator"
                and not new_repository
                and not follow_up
            ):
                continue
            roles[role] = catalog
        if not roles:
            return False

        async def ask(role, catalog):
            result = await self.model(
                q["id"], role, f"{role}-{n}", dict(ctx, catalog=catalog, specialist=role)
            )
            return role, catalog, result

        jobs = [asyncio.create_task(ask(role, catalog)) for role, catalog in roles.items()]
        progress = False
        pending = None
        try:
            # One consumer makes duplicate detection and the check budget atomic per question.
            for done in asyncio.as_completed(jobs):
                role, catalog, result = await done
                reply = object_result(result)
                self.pin(q, reply)
                checks = reply.get("checks", [])
                if adaptive:
                    checks = initiative.canonical(checks, catalog)
                if isinstance(checks, list):
                    reply["checks"] = [v for v in checks if allowed_check(role, v, catalog)]
                if deferred is not None and role == "test_engineer" and isinstance(checks, list):
                    deferred.extend(v for v in reply["checks"] if v.get("action") == "test")
                    reply["checks"] = [v for v in reply["checks"] if v.get("action") != "test"]
                try:
                    gained = (
                        await self.checks(q, reply, batch=1)
                        if role == "speculator"
                        else await self.checks(q, reply)
                    )
                    progress |= gained
                    if adaptive and not gained and not reply.get("checks"):
                        signature = digest([catalog, ctx.get("access")])
                        q.setdefault("idle_roles", {})[role] = signature
                except KeyRequired as exc:
                    pending = exc
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
        if pending:
            raise pending
        q["assigned"] = {**assigned, **{role: list(catalog) for role, catalog in roles.items()}}
        return progress

    async def navigate(self, q, *, fallback=False):
        """Advance dependent reads without waiting for the planner to delegate them."""
        if self.legacy or q.get("skip_code") or (q["goal"] == "rule" and not fallback):
            return False
        progress = False
        required = q.get("code_required")
        blocked = set()
        for step in range(self.cfg["checks_per_question"] + len(self.sources) if required else 8):
            if required and code_request.pending(self.c):
                break
            evidence = self.evidence(q)
            owned = [e for e in evidence if e["owner"] == q["id"]]
            if len(owned) >= self.cfg["checks_per_question"] or time.time() >= self.c.deadline:
                break
            # Once the specified branch is measured, look for the actual attempt.
            # Broad caller expansion from the test helper only rediscovers the same file.
            measured = (q.get("active") or {}).get("design_source") == "fixture" and any(
                t.get("supported") for t in q["active"].get("trials", [])
            )
            catalog = {
                k: v
                for k, v in self.catalog.items()
                if k not in blocked and k not in self.waiting_repos
            }
            if q.get("code_directions"):
                # A new operator request can retry a prior transport failure exactly once.
                evidence = [
                    e
                    for e in evidence
                    if not (
                        e["code"]
                        and e["action"]["action"] == "clone"
                        and e["source"] not in blocked
                    )
                ]
            indexed = {name for name, s in q.get("sweeps", {}).items() if s.get("indexed_route")}
            walk_catalog = {name: entry for name, entry in catalog.items() if name not in indexed}
            raw = active.revision_read(q, owned) or active.coverage_read(q, owned)
            if not raw and (required or not measured):
                # Resolve the requested repository and file first. A walk in a different
                # project cannot complete that obligation, even for a homonymous method.
                targeted = required and routing.pending_targets(catalog, self.sources, evidence, q)
                if required and not targeted:
                    # Yield to the actual experiment as soon as a trusted fixture is ready.
                    # Once it runs, resume navigation to check competing implementations.
                    if (
                        self.active
                        and not q.get("active")
                        and any(
                            "fixture" in self.sources[e["source"]]
                            for e in owned
                            if routing.read_target(e)
                        )
                    ):
                        try:
                            if fixture.prepare(self, q) and not (
                                q.get("plsql_only")
                                and source_focus.coverage(
                                    q, [e for e in owned if routing.read_target(e)], self
                                )
                            ):
                                break
                        except (ValueError, RecursionError):
                            # The normal experiment phase records invalid configurations.
                            pass
                    raw = repo_sweep.lead(self, q, owned) or code_walk.next_step(
                        walk_catalog,
                        self.sources,
                        evidence,
                        q,
                        fallback=fallback,
                        permitted=self.permitted,
                    )
                if not raw:
                    raw = routing.next_step(
                        catalog,
                        self.sources,
                        evidence,
                        q,
                        self.c.get("initial_query"),
                        fallback=fallback,
                        permitted=self.permitted,
                        ssh_base=self.cfg.get("ssh_base"),
                    )
                if not raw and targeted:
                    raw = code_walk.next_step(
                        walk_catalog,
                        self.sources,
                        evidence,
                        q,
                        fallback=fallback,
                        permitted=self.permitted,
                    )
            if not raw:
                break
            if step == 0:
                self.c.event(q["id"], "Проверяю путь от графа к исходникам")
            found = await self.checks(
                q,
                {
                    "checks": [
                        dict(
                            raw,
                            artifact=raw.get("artifact")
                            or "Поиск обработчика по графу и исходникам",
                        )
                    ]
                },
                navigation=True,
            )
            current = [e for e in self.evidence(q) if e["owner"] == q["id"]]
            if len(current) == len(owned):
                if required and raw["source"] not in blocked:
                    blocked.add(raw["source"])
                    continue
                break
            progress |= found
            e = current[-1]
            if found and (routing.read_target(e) or e.get("graph_hits") or e["repositories"]):
                self.pin(q, {"pin": [e["id"]]})
            if routing.read_target(e) and not required:
                break
        return progress

    def code_status(self, q):
        evidence = self.evidence(q)
        reads = [e for e in evidence if e["owner"] == q["id"] and routing.read_target(e)]
        if q.get("code_required"):
            reads = code_request.inspect(self, q, evidence)
        if reads:
            e = reads[-1]
            start = f":{e['action']['line']}" if "line" in e["action"] else ""
            return f"Прочитан {routing.read_target(e)}{start} · {e['version']} · {e['id']}"
        if any(
            e.get("git") and e["owner"] == q["id"] and not e["code"] and e["version"]
            for e in evidence
        ):
            return "Репозиторий открыт, подходящий исходник не прочитан. Уточни символ или путь через граф."
        if any(e.get("graph_hits") for e in evidence):
            return (
                "Есть результат графа. Проверь сервис, метаданные Bitbucket и доступ к исходникам."
            )
        return "Код не прочитан. Проверь поиск в графе, доступные репозитории и чтение файлов через MCP."

    async def experiment(self, q):
        index = q.get("experiment_count", 0)
        if (
            self.legacy
            or index >= self.cfg.get("experiment_passes", 2)
            or time.time() >= self.c.deadline
            or q["round"] + 1 >= self.cfg["rounds"]
            or sum(e["owner"] == q["id"] for e in self.evidence(q))
            >= self.cfg["checks_per_question"]
        ):
            return False
        ctx = self.context(q)
        focus = experiments.FOCUS[index]
        if q.get("local"):
            focus = "Компонент уже воспроизведён. Ищи запись конкретной попытки и SHA, проверь альтернативное объяснение."
        result = await self.model(
            q["id"],
            "experiment",
            f"experiment-{index}",
            dict(ctx, focus=focus, experiment_pass=index + 1),
        )
        reply = object_result(result)
        options = experiments.proposals(reply)
        before = {e["id"] for e in self.evidence(q)}
        progress = await self.checks(q, {"checks": options})
        q["experiment_count"] = index + 1
        if not progress and phrase(reply, "missing"):
            q["missing"] = phrase(reply, "missing")
        new = [v for v in experiments.comparisons(self.c, q["id"]) if v["id"] not in before]
        for item in new:
            self.c.event(q["id"], f"Сравнение версий · {item['id']} · {item['outcome']}")
        self.pin(q, {"pin": [item["id"] for item in new]})
        return progress

    async def investigate(self, q):
        if q["status"] != "открыт":
            return
        try:
            co = self
            if q.get("code_directions") or q.get("scan_pass"):
                co = copy.copy(self)
                co.cfg = dict(
                    self.cfg,
                    checks_per_question=self.cfg["checks_per_question"] + q.get("code_offset", 0),
                    rounds=self.cfg["rounds"] + q.get("round_offset", 0),
                )
            if (
                self.adaptive
                and self.production
                and not q.get("skip_code")
                and q["goal"] == "incident"
                and any(
                    s.get("auto_reads", True)
                    and (
                        s["kind"] == "git"
                        or any(
                            stand.category(s, tool) == "code"
                            for tool in self.catalog.get(name, {}).get("tools", {})
                        )
                    )
                    for name, s in self.sources.items()
                )
            ):
                q["code_required"] = True
            if co.adaptive:
                source_focus.apply(q, self.sources)
                co.update_flow(q)
            await co.recall(q)
            await co.rounds(q)
        except KeyRequired as exc:
            self.key_needed = str(exc)
            self.c.save(q)

    async def refresh_symbols(self, q):
        if not kb_route.collect_symbols(self, q):
            return False
        for name in list(q.get("sweeps", {})):
            if self.catalog.get(name, {}).get("version"):
                await repo_sweep.ensure(self, q, name)
        return True

    async def drain(self, q):
        """Run still actionable, independent obligations before yielding to a stalled planner."""
        if not q.get("work_queue") or time.time() >= self.c.deadline:
            return False
        pending = {
            w["kind"] for w in q["work_queue"] if w["state"] in {"running", "pending", "blocked"}
        }
        before = len(self.evidence(q))
        if sum(e["owner"] == q["id"] for e in self.evidence(q)) >= self.cfg["checks_per_question"]:
            return False
        if self.production and "lookup" in pending and q["goal"] == "incident":
            await local_history.collect(self, q)
        if q.get("plsql_only") and pending & {"lookup", "read", "alternative", "experiment"}:
            await initiative.read(self, q, fallback=True)
            await self.refresh_symbols(q)
        if q.get("code_required") and pending & {"read", "alternative"}:
            await self.navigate(q, fallback=True)
        if len(self.evidence(q)) > before:
            q["code_status"] = self.code_status(q)
            self.update_flow(q)
            return True
        return False

    async def rounds(self, q):
        while q["round"] < self.cfg["rounds"] and time.time() < self.c.deadline:
            if getattr(self, "adaptive", False) and code_request.pending(self.c):
                return
            if self.c.get("resource_stop") == "calls":
                break
            n = q["round"]
            guided = getattr(self, "guided", False) and q["goal"] == "incident"
            if guided:
                itinerary.refresh(self, q)
            try:
                advanced = False
                adaptive = getattr(self, "adaptive", False)
                if adaptive and q.get("plsql_only"):
                    # Local exports and document references can supply the first useful symbol.
                    # A lexical scan of Java must not spend all the evidence slots first.
                    if self.production:
                        advanced |= await local_history.collect(self, q)
                    advanced |= await kb_route.prime(self, q)
                    advanced |= await initiative.read(self, q)
                    advanced |= await self.refresh_symbols(q)
                if q.get("code_required"):
                    if q.get("scan_pass") or q.get("code_directions"):
                        # A follow-up can request a complete review after the last known
                        # read. No new search or clone is required to reopen that checkout.
                        opened = dict.fromkeys(
                            [
                                *q.get("sweeps", {}),
                                *(
                                    row["source"]
                                    for row in self.evidence(q)
                                    if row.get("git")
                                    and row["owner"] == q["id"]
                                    and not row["code"]
                                ),
                            ]
                        )
                        for name in opened:
                            if self.catalog.get(name, {}).get("version"):
                                await repo_sweep.ensure(self, q, name)
                    advanced |= await self.navigate(q)
                    advanced |= await graph_agent.automatic(self, q)
                if getattr(self, "production", False) and q["goal"] == "incident":
                    if not q.get("plsql_only"):
                        advanced |= await local_history.collect(self, q)
                    if n == 0 and (
                        not q.get("code_directed")
                        or (
                            q.get("plsql_only")
                            and not any(
                                src["kind"] == "git"
                                or any(
                                    stand.category(src, tool) == "code"
                                    for tool in self.catalog.get(name, {}).get("tools", {})
                                )
                                for name, src in self.sources.items()
                            )
                        )
                        or re.search(
                            r"(?i)\b(?:схем\w*|таблиц\w*|структур\w*|schema|foreign.key|ddl|бд)\b",
                            q["code_hints"],
                        )
                    ):
                        advanced |= await metadata.collect(self, q)
                        advanced |= await metadata.fallback(self, q)
                    if guided:
                        itinerary.refresh(self, q)
                if adaptive:
                    advanced |= await initiative.read(self, q)
                if guided and q["data_path"].get("route"):
                    advanced |= await itinerary.advance(self, q)
                advanced |= await self.navigate(q)
            except KeyRequired:
                # Preserve independent audit/DB results even when the checkout must wait.
                await self.specialists(q)
                raise
            if adaptive and code_request.pending(self.c):
                return
            proactive = self.active and q["goal"] == "incident"
            deferred = [] if proactive else None
            advanced |= await self.specialists(q, deferred=deferred)
            if guided and not q["data_path"]["steps"]:
                advanced |= await itinerary.advance(self, q)
            advanced |= await self.navigate(q)
            if adaptive:
                advanced |= await initiative.read(self, q)
            if adaptive and await self.refresh_symbols(q):
                advanced = True
                advanced |= await self.navigate(q)
            q["code_status"] = self.code_status(q)
            if adaptive and q.get("pl_facts"):
                advanced |= await amount_probe.run(self, q, mechanisms.hypotheses(q))
            if proactive:
                advanced |= await active.advance(self, q)
                if guided and not active.multi_attempt(q):
                    advanced |= await counterfactual.advance(self, q)
            if q.get("sweeps"):
                advanced |= await graph_agent.automatic(self, q)
                advanced |= await repo_sweep.advance(self, q)
                if code_request.pending(self.c) or time.time() >= self.c.deadline:
                    break
                if q.get("full_code") and advanced:
                    advanced |= await self.navigate(q)
            if deferred and not q.get("active", {}).get("trials"):
                advanced |= await self.checks(q, {"checks": deferred})
            if guided:
                itinerary.refresh(self, q)
            if adaptive:
                self.update_flow(q)
            ctx = self.context(q)
            plan = await self.model(q["id"], "plan", f"plan-{n}", ctx)
            if adaptive and code_request.pending(self.c):
                return
            reply = object_result(plan)
            if proactive and active.extend(self, q, plan["id"], reply.get("extension")):
                reply.pop("decision", None)
                advanced = True
            self.pin(q, reply)
            delegates = reply.get("delegate")
            q["delegate"] = (
                list(dict.fromkeys(r for r in delegates if isinstance(r, str)))
                if isinstance(delegates, list)
                else []
            )
            if plan["code"] and not self.c.get("cli_unavailable"):
                q["notes"].append(
                    plan["error"] if not adaptive else f"Ответ планировщика отклонён · {plan['id']}"
                )
            missing = phrase(reply, "missing")
            if missing and not (adaptive and initiative.denial(missing)):
                q["missing"] = missing
            # A decision cannot anticipate the result of a graph request in the same turn.
            d = (
                None
                if q.get("sweeps")
                and isinstance(reply.get("graph_queries"), list)
                and reply.get("graph_queries")
                else reply.get("decision")
            )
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
                    pieces = [d, *d.get("attempts", [])]
                    refs = [part["evidence"] for part in pieces]
                    refs.extend(
                        v.get("id") for part in pieces for v in part.values() if isinstance(v, dict)
                    )
                    refs.extend(q.get("data_path", {}).get("binding", {}).get("ids", []))
                    audit = []
                    for row in self.c.rows(q["id"]):
                        if row["id"] in refs:
                            r = self.c.receipt(row)
                            quotes = [
                                part.get(k, "") for part in pieces for k in ("quote", "control")
                            ]
                            quotes.extend(
                                v.get("quote", "")
                                for part in pieces
                                for v in part.values()
                                if isinstance(v, dict)
                            )
                            quotes.extend(
                                q.get("data_path", {}).get("binding", {}).get("values", [])
                            )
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
                    candidate = dict(ctx, candidate=d, artifacts=audit)
                    if not self.legacy:
                        challenge = object_result(
                            await self.model(q["id"], "devil", f"devil-{n}", candidate)
                        )
                        objection = phrase(challenge, "objection")
                        if objection:
                            q["notes"].append(objection)
                            self.c.event(q["id"], "Возражение · " + objection)
                        if challenge.get("checks") and await self.checks(q, challenge):
                            q["round"] += 1
                            q["stalls"] = 0
                            self.c.save(q)
                            continue
                        candidate["challenger"] = objection
                    review = await self.model(q["id"], "review", f"verdict-{n}", candidate)
                    verdict = object_result(review)
                    if verdict.get("accept") is True and phrase(verdict, "reason"):
                        if d["kind"] == "implementation":
                            if d["evidence"] != (q.get("implementation") or {}).get("evidence"):
                                advanced = True
                                q["implementation"] = d
                                self.c.event(
                                    q["id"],
                                    "Механизм по коду проверен. Ищу подтверждение по операции",
                                )
                            q["notes"].append(
                                "Механизм описан. Теперь проверь историю, тест и контроль."
                            )
                        elif d["kind"] == "component":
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
                            if adaptive:
                                self.update_flow(q)
                            if q.get("code_required"):
                                q["stop"] = "Вывод прошёл проверку доказательств и рецензию"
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
            planned = await self.checks(q, reply)
            progress = planned or advanced
            if adaptive and not planned and (not d or need_review):
                q["passive_plan"] = True
                before = len(self.evidence(q))
                if q.get("code_required"):
                    progress |= await self.navigate(q, fallback=True)
                if not q.get("code_directed"):
                    progress |= await initiative.read(self, q, fallback=True)
                    if not progress or len(self.evidence(q)) > before:
                        progress |= await self.navigate(q, fallback=True)
                if (
                    not q.get("active")
                    and not self.c.get("cli_unavailable")
                    and (not progress or initiative.denial(missing) or q.get("schema_gaps"))
                    and not q.get("repaired")
                    and sum(e["owner"] == q["id"] for e in self.evidence(q))
                    < self.cfg["checks_per_question"]
                ):
                    prompt = initiative.repair(self, q)
                    if prompt and time.time() < self.c.deadline:
                        self.c.event(
                            q["id"], "Запрашиваю одну исправленную проверку по схеме и журналу"
                        )
                        repair = await self.model(
                            q["id"], "plan", f"repair-{n}", dict(self.context(q), repair=prompt)
                        )
                        fixed = object_result(repair)
                        changed = await self.checks(q, fixed, batch=1)
                        if changed:
                            q.pop("passive_plan", None)
                            q["repaired"] = True
                            progress = True
                        elif phrase(fixed, "missing") and not initiative.denial(
                            phrase(fixed, "missing")
                        ):
                            q["missing"] = phrase(fixed, "missing")
            elif not progress:
                progress = await self.navigate(q, fallback=True)
            elif planned:
                q.pop("passive_plan", None)
            if adaptive and not progress:
                progress = await self.drain(q)
            if (
                adaptive
                and q.get("passive_plan")
                and not progress
                and not d
                and not (q.get("active") or {}).get("pending")
                and (
                    q.get("passive_split")
                    or not any(e.get("checks") for e in self.catalog.values())
                    or q.get("experiment_count")
                )
            ):
                q["round"] += 1
                self.c.save(q)
                break
            if not progress and not q.get("active"):
                progress = await self.experiment(q)
            if (
                not progress
                and (need_review or not d or q.get("implementation"))
                and time.time() < self.c.deadline
            ):
                review = await self.model(
                    q["id"],
                    "review",
                    f"redirect-{n}",
                    dict(self.context(q), task="Предложи различающую проверку в другом источнике."),
                )
                other = object_result(review)
                if phrase(other, "missing") and not (
                    adaptive and initiative.denial(phrase(other, "missing"))
                ):
                    q["missing"] = phrase(other, "missing")
                progress = await self.checks(q, other)
            q["round"] += 1
            q["stalls"] = 0 if progress else q.get("stalls", 0) + 1
            self.c.save(q)
            exhausted = (
                sum(e["owner"] == q["id"] for e in self.evidence(q))
                >= self.cfg["checks_per_question"]
            )
            if q["stalls"] >= max(2, self.cfg.get("experiment_passes", 2)) or (
                exhausted and not progress
            ):
                break
        q["code_status"] = self.code_status(q)
        if q.get("code_required") and self.waiting_repos and q.get("code_gap"):
            self.update_flow(q)
            # Leave a planning turn for the first successful checkout after key handoff.
            q["round"] = min(q["round"], self.cfg["rounds"] - 1)
            raise KeyRequired(next(iter(self.waiting_repos.values())))
        q["status"] = "частичный"
        used = sum(e["owner"] == q["id"] for e in self.evidence(q))
        q["stop"] = (
            "Исчерпан общий лимит вызовов"
            if self.c.get("resource_stop") == "calls"
            else "Исчерпан бюджет входа модели"
            if self.c.get("resource_stop") == "tokens"
            else "Исчерпано время дела"
            if time.time() >= self.c.deadline
            else "Исчерпан лимит проверок"
            if used >= self.cfg["checks_per_question"]
            else "Исчерпан лимит раундов"
            if q["round"] >= self.cfg["rounds"]
            else "Нет проверяемого пути к исходникам · " + q["code_gap"]
            if q.get("code_gap") and not q.get("code_reads")
            else "Нет новых проверок с доступными источниками и входными данными"
        )
        if q.get("sweeps") and (repo_sweep.gap(q) or q.get("graph_queue")):
            q["scan_pending"] = bool(q.get("graph_queue")) or any(
                s.get("phase") != "ready"
                or (s.get("full") and s.get("reader", {}).get("pending", True))
                for s in q["sweeps"].values()
            )
            if q["scan_pending"]:
                q["stop"] = "Обход исходников не завершён · " + (
                    repo_sweep.gap(q) or "остались запросы к графу"
                )
        self.c.event(q["id"], q["stop"] + " · " + q["code_status"])
        if getattr(self, "adaptive", False):
            if initiative.denial(q["missing"]):
                q["missing"] = ""
            if q.get("schema_gaps") and not q.get("active"):
                q["missing"] = q["schema_gaps"][0]
        if q["local"]:
            q["missing"] = (
                q.get("missing")
                or "Запись исходной попытки с версией обработчика и значениями спорных полей."
            )
        elif not q["missing"]:
            q["missing"] = (
                "Нужна запись исходной попытки с SHA и входными значениями для проверки найденного условия."
                if q.get("implementation")
                else q["criterion"] or "Нужна запись исходной операции"
            )
        if q.get("active"):
            q["missing"] = active.missing(q)
        if getattr(self, "guided", False) and q["goal"] == "incident":
            # The last plan may have delivered the very first useful receipt.
            itinerary.refresh(self, q)
            next_fact = itinerary.next_observation(q)
            if next_fact and (
                q.get("data_path", {}).get("binding", {}).get("ambiguous")
                or (
                    not q.get("active")
                    and not q.get("local")
                    and (
                        not q.get("missing")
                        or q["missing"] == q.get("criterion")
                        or q["missing"].lower().strip(". ")
                        in {"мало данных", "недостаточно данных", "установить причину"}
                    )
                )
            ):
                q["missing"] = next_fact
        if getattr(self, "adaptive", False):
            self.update_flow(q)
            if initiative.denial(q["missing"]) or q["missing"].strip(". ").lower() in {
                "установить причину",
                "мало данных",
                "недостаточно данных",
            }:
                q["missing"] = initiative.next_fact(q, self.evidence(q), self.reasons)
        if getattr(self, "production", False) and q["goal"] == "incident":
            q["missing"] = boundary.gap(
                q, any(src.get("attachment") for src in self.sources.values())
            )
        if q.get("amount_observations") and not q.get("active") and not q.get("local"):
            q["missing"] = (
                "Сверить назначение столбца суммы и этап расчёта в каждой выгрузке с входом и результатом обработчика на версии операции."
            )
        if (q.get("code_directed") or q.get("scan_pending")) and q.get("code_gap"):
            q["missing"] = q["code_gap"]
        elif q.get("local_match", {}).get("state") == "ambiguous":
            q["missing"] = (
                "Сопоставить открытые попытки по идентификатору проводки и времени события в локальной выгрузке."
            )
        if getattr(self, "adaptive", False):
            self.update_flow(q)
        self.c.save(q)
        self.c.event(q["id"], "Частичный результат · " + q["missing"])

    def update_flow(self, q):
        evidence = self.evidence(q)
        scoped = [e for e in evidence if e["owner"] == q["id"]]
        data = [e for e in evidence if experiments.meaningful(e)]
        history = [
            e
            for e in data
            if e["owner"] == q["id"]
            and e["action"].get("query") != "@fields"
            and e["action"]["action"] in {"lookup", "call"}
            and self.history(e["source"], e["action"])
        ]
        reads = [
            e
            for e in scoped
            if routing.read_target(e) and source_focus.accepts(q, routing.read_target(e))
        ]
        if any(src.get("attachment") for src in self.sources.values()):
            q["amount_observations"] = reconciliation.observations(self, q, history)
        if q.get("plsql_only"):
            possible_tests = any(self.catalog.get(e["source"], {}).get("checks") for e in reads)
            q["test_gap"] = (
                "Для прочитанных исходников PL+ нет настроенной команды тестового харнеса. "
                "Нужен синтетический запуск с контрольной суммой и значениями на входе и выходе процедуры."
                if reads and not possible_tests
                else ""
            )
        tests = [e for e in scoped if e["action"]["action"] == "test"]
        flow = {
            "checks": len(scoped),
            "limit": self.cfg["checks_per_question"],
            "origin": (
                "продление --extend"
                if self.c.get("budget_extension", {}).get("epoch") == self.c.get("epoch")
                else self.cfg.get("_check_origin", "снимок дела")
            )
            + (" + указание оператора" if q.get("code_directions") else ""),
            "round": q["round"],
            "round_limit": self.cfg["rounds"],
            "calls": sum(e["action"]["action"] == "call" for e in evidence),
            "records": len(history),
            "files": len(reads),
            "tests": len(tests),
            "test_errors": sum(bool(e["code"]) for e in tests),
            "repairs": sum(":repair-" in row["tag"] for row in self.c.rows(q["id"])),
        }
        mechanisms.refresh(self, q, tests)
        case_work.sync(self, q, scoped, history, reads, tests)
        if q.get("flow") != flow:
            q["flow"] = flow
            self.c.save(q)
            self.c.event(q["id"], initiative.progress(flow))
        else:
            self.c.save(q)

    async def write_summary(self):
        if self.legacy or time.time() >= self.c.deadline or self.c.get("cli_unavailable"):
            return
        items = {}
        for q in self.c.questions():
            d = q["decision"] or q["local"] or q.get("implementation") or {}
            refs = {d["evidence"]: d["quote"]} if d else {}
            refs.update({d[k]["id"]: d[k]["quote"] for k in ("history", "rule", "code") if k in d})
            items[q["id"]] = {
                "status": q["status"],
                "summary": d.get("summary"),
                "missing": q["missing"],
                "references": refs,
            }
        reply = {}
        if not self.adaptive or any(item["references"] for item in items.values()):
            reply = object_result(await self.model("*", "writer", "summary", {"results": items}))
        order = []
        highlights = {}
        if isinstance(reply.get("sections"), list):
            for section in reply["sections"]:
                if isinstance(section, dict):
                    qid = phrase(section, "question")
                    if qid in items and qid not in order:
                        order.append(qid)
                        selected = section.get("references")
                        if isinstance(selected, list):
                            verified = items[qid]["references"]
                            highlights[qid] = {
                                ref: verified[ref]
                                for ref in selected[:2]
                                if isinstance(ref, str) and ref in verified
                            }
        self.c.put("highlights", highlights)
        # Bind every line to the coordinator's validated result, including omissions.
        self.c.put("summary_order", order + [qid for qid in items if qid not in order])

    async def run(self):
        if not self.legacy and self.c.get("instructions") not in {
            PROMPT_REV,
            ADAPTIVE_REV,
            DIAGNOSIS_REV,
            ATTACH_REV,
            SEARCH_REV,
            ACTIVE_REV,
            EXPERIMENT_REV,
            ROUTING_REV,
            PREVIOUS_REV,
        }:
            raise ValueError(
                "Для продолжения нужна версия инструкций, зафиксированная в state.sqlite"
            )
        if any(not row["result"] for row in self.c.rows()):
            self.c.stage("Восстанавливаю результаты прерванных проверок")
            await self.c.recover()
        if not self.c.get("split_done"):
            self.c.stage("Разбор жалобы")
            if (
                self.adaptive
                and self.cfg.get("workers", 1) > 1
                and not any(s["kind"] == "git" for s in self.sources.values())
            ):
                # The model does not authorize or launch MCP. Start catalogue queries
                # concurrently with decomposition, even if the CLI later times out.
                self.discovering = {
                    name: asyncio.create_task(
                        self.action("*", "discover-" + name, name, {"action": "discover"})
                    )
                    for name, s in self.sources.items()
                    if s["kind"] == "mcp"
                    and not s.get("tool")
                    and not (self.production and boundary.excluded(s))
                }
            await self.start()
        if code_request.pending(self.c):
            if self.discovering:
                await asyncio.gather(*self.discovering.values())
            return
        await self.open_sources()
        self.c.put("inventory", case_work.inventory(self))
        if not self.legacy and self.cfg.get("memory", True):
            await asyncio.to_thread(memory.rebuild, self.c.path.parent, self.cfg, missing_only=True)
            self.experience = await asyncio.to_thread(
                memory.load_experience, self.c.path.parent, self.cfg, self.c.path
            )
        self.c.stage("Проверка гипотез по вопросам")
        if self.adaptive:
            live = sum(len(e.get("tools", {})) for e in self.catalog.values())
            self.c.event(
                "*",
                f"Каталог MCP · инструментов чтения {live} · ошибок подключения {len(self.reasons)}",
            )
        await asyncio.gather(*(self.investigate(q) for q in self.c.questions()))
        self.c.put("catalog", self.catalog)
        readings = {e["id"]: e for q in self.c.questions() for e in self.evidence(q)}
        self.c.put("access", initiative.access(readings.values()))
        self.c.put("inventory", case_work.inventory(self))
        self.c.put("unavailable", self.reasons | self.cfg.get("unmapped", {}))
        if code_request.pending(self.c):
            return
        if self.key_needed:
            self.c.put("ssh_request", self.key_needed)
            return
        await self.write_summary()

    async def open_sources(self):
        if self.production:
            for q in self.c.questions():
                for key in ("operation", "attempt"):
                    self.scope.add(q.get(key))
            self.c.put("initial_query", self.scope.initial(self.c.get("initial_query", "")))
            self.c.event(
                "*",
                "Продакшен · записи только из вложений · стенд для структуры и синтетических тестов",
            )
        opened = [q for q in self.c.questions() if q["status"] == "открыт"]
        self.code_focus = bool(opened) and all(q.get("code_directed") for q in opened)
        git = [n for n, s in self.sources.items() if s["kind"] == "git"]
        focused = [
            q
            for q in opened
            if q.get("code_directed") and not q.get("code_directions") and not q.get("plsql_only")
        ]
        if focused and git and not any(r["kind"] == "clone" for r in self.c.rows()):
            self.c.stage("Чтение исходников до общего поиска")
            for n in git:
                await self.source(n, self.c.get("initial_query"))
            for q in focused:
                await self.navigate(q)
                self.c.save(q)
        self.c.stage("Поиск по подключённым источникам")
        await asyncio.gather(
            *(
                self.source(n, self.c.get("initial_query"))
                for n in list(self.sources)
                if n not in self.catalog
            )
        )
        self.c.put("excluded_sources", self.excluded)
        # Rebuild catalogue entries from completed receipts before resuming the next plan.
        for row in self.c.rows():
            if row["kind"] not in {"call", "read", "search", "clone"}:
                continue
            result = self.c.receipt(row)
            intent = json.loads(row["intent"])
            name = intent["source"]
            if result and name in self.sources and self.permitted(name, intent["action"]):
                if row["kind"] == "clone":
                    self.checkout_result(name, result)
                else:
                    self.observe(name, result)
        self.c.put("catalog", self.catalog)
