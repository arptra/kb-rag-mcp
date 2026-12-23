"""Independent fact checking against fresh read-only observations."""

import asyncio
import hashlib
import re
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .brief import report_cli
from .common import ID, clean, config, digest, dump, write
from .discovery import seed_call
from .engine import Coordinator, KeyRequired, object_result, phrase
from .store import Case
from .verify_evidence import evidence, validate_citations
from .verify_input import chunks, load_report
from .verify_prompts import INSTRUCTIONS
from .verify_view import LABELS, render

REV = digest(INSTRUCTIONS)[:16]
KINDS = ("cause", "event", "code", "rule", "fact")


def prepare(home, args, latest):
    origin, file = args.case_id, args.file
    if origin and not file and Path(origin).suffix.lower() in {".md", ".txt", ".html"}:
        file, origin = Path(origin), None
    if origin == "latest" or (not origin and not file):
        origin = latest(home)
    cfg = None
    anchors = []
    if origin:
        if not ID.fullmatch(origin):
            raise ValueError("Нужен ID дела или файл .md, .txt, .html")
        parent = Case(home / origin)
        with closing(parent.db), parent.lock():
            if parent.get("status") != "готово" or parent.get("verification"):
                raise ValueError("Для проверки по ID нужно завершённое расследование")
            cfg = parent.get("config")
            # Use IDs only to address the original operation. Never copy a verdict or a receipt.
            for q in parent.questions():
                if q.get("operation"):
                    anchors.append({k: q.get(k, "") for k in ("id", "operation", "attempt")})
            if not file:
                file = parent.path / "brief.md"
                if not file.exists():
                    file = parent.path / "report.md"
            text = load_report(file)
    else:
        text = load_report(file)
    if args.config and not args.config.is_file():
        raise ValueError("Указанный файл конфигурации не найден")
    original = cfg
    if args.config or not cfg:
        cfg = config(args.config)
    if original:
        from .attachments import next_name

        attached = {n: s for n, s in original["sources"].items() if s.get("attachment")}
        if attached or original.get("data_mode") != "test":
            cfg["data_mode"] = "production"
        if args.config:
            for name, source in attached.items():
                if name in cfg["sources"]:
                    name = next_name(cfg["sources"])
                cfg["sources"][name] = source
    # An untrusted report cannot grant permission to run code or external adapters.
    cfg["memory"] = False
    cfg["cli"] = report_cli(cfg)
    cfg["sources"] = {name: s for name, s in cfg["sources"].items() if s["kind"] != "lookup"}
    if not cfg["sources"]:
        raise ValueError(
            "Нет источников для проверки. Откройте папку с MCP или передайте --config перед verify."
        )
    limit = cfg.setdefault("verify_claims", 16)
    if type(limit) is not int or not 1 <= limit <= 60:
        raise ValueError("verify_claims должен быть целым числом от 1 до 60")
    path = home / ".verifications" / ("verify-" + uuid.uuid4().hex[:12])
    c = Case(path, cfg["workers"], create=True)
    write(path / "input.txt", text)
    c.put(
        "verification",
        dict(
            origin=origin or "",
            target=clean(file.name),
            input_path=str(file.expanduser().absolute()),
            anchors=anchors,
            sha256=hashlib.sha256(text.encode()).hexdigest(),
        ),
    )
    c.put("config", cfg)
    c.put("epoch", 1)
    c.put("created", time.time())
    c.put("deadline", time.time() + cfg["case_seconds"])
    c.put("instructions", REV)
    c.put("status", "запускается")
    return c


def fields(q):
    return {k: q[k] for k in ("id", "quote", "kind", "query", "operation", "attempt", "challenge")}


def contains_token(text, value):
    return bool(value and re.search(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", text))


def parse_claims(reply, block, anchors):
    items = reply.get("claims")
    if not isinstance(items, list):
        raise ValueError("Нужен список claims")
    output = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Тезис должен быть объектом")
        quote = item.get("quote")
        if (
            not isinstance(quote, str)
            or not 5 <= len(quote.strip()) <= 700
            or quote.strip() not in block
        ):
            raise ValueError("quote должен быть точной непрерывной цитатой из данного фрагмента")
        kind = item.get("kind")
        challenge = clean(phrase(item, "challenge", 500))
        query = " ".join(re.findall(r"[^\W\d_]{2,}", clean(phrase(item, "query", 180)))[:10])
        if kind not in KINDS or not query or not challenge:
            raise ValueError("Заполни kind, query и challenge каждого тезиса")
        operation, attempt = (clean(phrase(item, key, 120)) for key in ("operation", "attempt"))
        if (
            operation
            and not contains_token(block, operation)
            and not any(a["operation"] == operation for a in anchors)
        ):
            operation = ""
        if (
            attempt
            and not contains_token(block, attempt)
            and not any(a["operation"] == operation and a["attempt"] == attempt for a in anchors)
        ):
            attempt = ""
        if not operation and kind in {"event", "cause"} and len(anchors) == 1:
            operation = anchors[0]["operation"]
        related = [a for a in anchors if a["operation"] == operation]
        if not attempt and len(related) == 1:
            attempt = related[0]["attempt"]
        output.append(
            dict(
                quote=quote.strip(),
                kind=kind,
                query=query,
                challenge=challenge,
                operation=operation,
                attempt=attempt,
            )
        )
    return output


def unknown(reason, action, citations=None):
    return dict(status="unknown", reason=reason, next_step=action, evidence=citations or [])


def assess(claim, reply, facts):
    """Keep the semantic decision within the limits of the cited observations."""
    status = reply.get("status")
    reason = clean(phrase(reply, "reason", 950))
    step = clean(phrase(reply, "next_step", 650))
    refs = validate_citations(reply.get("evidence"), facts)
    if status not in tuple(LABELS) or not reason or not step:
        raise ValueError("Нужны status, reason, next_step и evidence")
    if status != "unknown":
        sides = {r["side"] for r in refs}
        expected = {"supported": {"for"}, "contradicted": {"against"}, "mixed": {"for", "against"}}
        if sides != expected[status]:
            raise ValueError(
                "Оценка не соответствует направлению цитат. При конфликте выбирай mixed."
            )
        if status == "mixed" and len({r["id"] for r in refs}) < 2:
            raise ValueError("Для конфликта нужны две разные проверки")
        if status == "mixed" and len({r["quote"] for r in refs}) < 2:
            raise ValueError("Одна и та же выдержка не доказывает конфликт")
        if status == "supported":
            numbers = re.compile(r"(?<!\w)\d+(?:[.,:/-]\d+)*(?!\w)")
            observed = set(numbers.findall(" ".join(r["quote"] for r in refs)))
            if set(numbers.findall(claim["quote"])) - observed:
                raise ValueError(
                    "В подтверждающих цитатах отсутствуют числа, дата или время из проверяемого тезиса"
                )
        for side in sides:
            group = [r for r in refs if r["side"] == side]
            kinds = {r["kind"] for r in group}
            if claim["kind"] == "rule" and "kb" not in kinds:
                raise ValueError("Для утверждения о правиле нужен текст регламента из базы знаний")
            if claim["kind"] == "code" and "code" not in kinds:
                raise ValueError("Нужно чтение исходника с указанием версии")
            if claim["kind"] in {"event", "cause"}:
                keys = [claim["operation"]]
                if claim["attempt"] or claim["kind"] == "cause":
                    keys.append(claim["attempt"])
                history = [
                    r["quote"]
                    for r in group
                    if r["kind"] == "history"
                    and "\n" not in r["quote"]
                    and all(contains_token(r["quote"], v) for v in keys)
                ]
                if not history:
                    raise ValueError(
                        "Нужна строка истории с идентификатором операции и проверяемой попытки"
                    )
                if claim["kind"] == "cause" and not any(
                    contains_token(line, r["version"])
                    for r in group
                    if r["kind"] == "code"
                    for line in history
                ):
                    raise ValueError(
                        "Для причины нужны запись операции с попыткой и полным SHA и чтение кода на том же SHA"
                    )
    return dict(status=status, reason=reason, next_step=step, evidence=refs)


class Verifier(Coordinator):
    """Share discovery, process supervision and read policy, never the original case state."""

    def normalize(self, raw, *, exploratory=True):
        if not isinstance(raw, dict) or raw.get("action") not in (
            "search",
            "read",
            "lookup",
            "call",
            "describe",
        ):
            raise ValueError("В режиме проверки отчёта доступно только чтение")
        return super().normalize(raw, exploratory=True)

    async def checks(self, q, reply, **kwargs):
        # Filter before the base method can open a repository on behalf of a test.
        safe = [v for v in reply["checks"] if isinstance(v, dict) and v.get("action") != "test"]
        return await super().checks(q, {"checks": safe}, **kwargs)

    def warn(self, text):
        messages = self.c.get("warnings", [])
        if text not in messages:
            self.c.put("warnings", [*messages, text])
            self.c.event("*", text)

    async def extract(self):
        c = self.c
        meta = c.get("verification")
        text = (c.path / "input.txt").read_text()
        if hashlib.sha256(text.encode()).hexdigest() != meta["sha256"]:
            raise ValueError("Снимок отчёта изменился. Запустите проверку заново.")
        blocks = chunks(text)
        c.stage(f"Выделяю тезисы из отчёта · фрагментов {len(blocks)}")
        chosen = {}
        for i, block in enumerate(blocks, 1):
            if time.time() >= c.deadline:
                self.warn(f"Время истекло. Не разобрано фрагментов · {len(blocks) - i + 1}.")
                break
            error = ""
            for retry in range(2):
                r = await self.model(
                    "*",
                    "claim_extract",
                    f"extract-{i}-{retry}",
                    dict(phase="extract", block=block, anchors=meta["anchors"], corrections=error),
                )
                try:
                    candidates = parse_claims(object_result(r), block, meta["anchors"])
                    if not candidates:
                        self.warn(f"Фрагмент {i} · проверяемые утверждения не выделены.")
                    for item in candidates:
                        chosen.setdefault((item["quote"], item["operation"], item["attempt"]), item)
                    break
                except ValueError as exc:
                    error = r["error"] or str(exc)
            else:
                self.warn(f"Фрагмент {i} не удалось разобрать · {error[:220]}")
        if not chosen:
            raise ValueError(
                "Не удалось выделить ни одного проверяемого тезиса. Проверьте документ и ответы модели в журнале."
            )
        limit = self.cfg["verify_claims"]
        if len(chosen) > limit:
            self.warn(
                f"Выделено тезисов · {len(chosen)}. Из-за лимита verify_claims пропущено · {len(chosen) - limit}."
            )
        selected = sorted(chosen.values(), key=lambda item: KINDS.index(item["kind"]))[:limit]
        c.db.execute("BEGIN")
        try:
            for idx, item in enumerate(selected, 1):
                c.save(
                    dict(
                        item,
                        id=f"C{idx}",
                        status="открыт",
                        notes=[],
                        hypotheses=[],
                        repeats=0,
                        round=0,
                        goal="rule" if item["kind"] == "rule" else "incident",
                    )
                )
            c.put("initial_query", selected[0]["query"])
            c.put("split_done", True)
            c.db.execute("COMMIT")
        except BaseException:
            c.db.execute("ROLLBACK")
            raise

    async def seed(self, q):
        # Read the original operation independently, even when the planner proposes nothing.
        options = []
        for name, src in list(self.sources.items()):
            if name not in self.catalog:
                continue
            kind = src["kind"]
            if kind == "history_files" or (src.get("role") == "history" and src.get("tool")):
                if q["operation"] and q["kind"] in ("event", "cause"):
                    options.insert(
                        0,
                        dict(
                            source=name,
                            action="lookup",
                            query=(
                                q["operation"] + " " + q["attempt"]
                                if src.get("attachment") and q["attempt"]
                                else q["operation"]
                            ),
                            artifact="Запись операции и альтернативные попытки",
                        ),
                    )
            elif kind in {"kb_http", "files", "mcp"} and q["query"] != self.c.get("initial_query"):
                if self.production:
                    q["query"] = self.scope.initial(q["query"])
                    if q["query"] == self.c.get("initial_query"):
                        continue
                if kind == "mcp" and not src.get("tool"):
                    tools = self.catalog[name].get("tools", {})
                    job = seed_call(
                        src["server"],
                        {"kb_search": tools["kb_search"]} if "kb_search" in tools else tools,
                        q["query"],
                    )
                    if job:
                        options.append(dict(job, source=name))
                elif src.get("role") != "history":
                    options.append(dict(source=name, action="search", query=q["query"]))
        if options:
            await self.checks(q, {"checks": options})

    async def probe(self, q, phase):
        catalog = {
            name: {k: v for k, v in entry.items() if k not in ("checks", "new_test_files")}
            for name, entry in self.model_catalog().items()
        }
        tried = [
            dict(
                source=r["source"],
                action=r["action"],
                error=r["error"][:220],
                schema=r["out"] if r["action"]["action"] == "describe" else "",
            )
            for r in self.evidence(q)
            if r["owner"] == q["id"]
        ]
        payload = dict(
            phase=phase,
            claim=fields(q),
            catalog=catalog,
            tried=tried[-12:],
            objection=q.get("objection", ""),
            facts=evidence(self, q),
            notes=q["notes"][-5:],
        )
        tag = "follow-objection" if q.get("objection") else phase
        result = await self.model(q["id"], "claim_probe", tag, payload)
        options = object_result(result).get("checks")
        if not isinstance(options, list):
            self.warn(f"{q['id']} · модель не вернула план проверки на этапе {phase}.")
            return False
        await self.checks(q, {"checks": options})
        if phase == "challenge":
            # Count tool reads, not the model's assertion that it looked for a counterexample.
            def counter_reads():
                return [
                    e
                    for e in self.evidence(q)
                    if e["owner"] == q["id"]
                    and not e["code"]
                    and e["action"]["action"] in ("call", "lookup", "search", "read")
                    and not any(
                        e["action"] == prior["action"] and e["source"] == prior["source"]
                        for prior in tried
                    )
                ]

            if not counter_reads():
                # Replaying a model step on resume may find its completed checks in the journal.
                if not q.get("challenged"):
                    self.warn(
                        f"{q['id']} · при поиске опровержения не удалось выполнить отдельное чтение."
                    )
            else:
                q["challenged"] = True
                self.c.save(q)
        return True

    async def judge(self, q, *, revised=False):
        facts = evidence(self, q)
        if not facts:
            return unknown(
                "Нет пригодных свидетельств из независимых источников.",
                "Запросите первичный документ или запись операции и повторите проверку.",
            )
        context = dict(claim=fields(q), facts=facts, objection=q.get("objection", ""))
        correction = ""
        for attempt in range(2):
            r = await self.model(
                q["id"],
                "claim_judge",
                f"judge-{int(revised)}-{attempt}",
                dict(context, phase="judge", corrections=correction),
            )
            try:
                draft = assess(q, object_result(r), facts)
                break
            except ValueError as exc:
                correction = r["error"] or str(exc)
        else:
            return unknown("Оценка не прошла проверку источников.", correction[:420])
        if draft["status"] == "unknown":
            return draft
        review = object_result(
            await self.model(
                q["id"],
                "claim_critic",
                "critic-revised" if revised else "critic",
                dict(context, phase="critic", draft=draft),
            )
        )
        reason = clean(phrase(review, "reason"))
        if review.get("accept") is not True or not reason:
            if reason and not revised and time.time() < self.c.deadline:
                self.c.event(q["id"], "Проверяю возражение оппонента по дополнительному источнику")
                q["objection"] = reason
                q["round"] += 1
                if await self.probe(q, "follow_up"):
                    previous = {(f["source"], f["output"]) for f in facts}
                    if any((f["source"], f["output"]) not in previous for f in evidence(self, q)):
                        return await self.judge(q, revised=True)
            return unknown(
                "Оппонент не подтвердил оценку.",
                reason or "Повторите независимую проверку цитат и контекста.",
                draft["evidence"],
            )
        return dict(draft, review=reason)

    async def verify(self, q):
        if q["status"] != "открыт":
            return
        try:
            if time.time() < self.c.deadline:
                await self.seed(q)
            phases = ("support", "challenge", "follow_up")
            ok = True
            for idx, phase in enumerate(phases):
                if time.time() >= self.c.deadline:
                    break
                if idx == 2 and evidence(self, q) and q["kind"] not in ("cause", "event", "code"):
                    break
                q["round"] = idx
                self.c.event(
                    q["id"],
                    ("Ищу прямое подтверждение", "Ищу опровержение", "Проверяю оставшийся пробел")[
                        idx
                    ],
                )
                ok &= await self.probe(q, phase)
                if idx == 0 and q["kind"] in {"cause", "code"}:
                    await self.navigate(q, fallback=True)
            if time.time() >= self.c.deadline:
                decision = unknown(
                    "Время проверки истекло.", "Увеличьте case_seconds и повторите проверку."
                )
            elif not ok:
                decision = unknown(
                    "Один из этапов поиска не выполнен.",
                    "Проверьте журнал и повторите поиск опровержений.",
                )
            else:
                decision = await self.judge(q)
                if decision["status"] == "supported" and not q.get("challenged"):
                    decision = unknown(
                        "Найдено подтверждение, но независимая проверка альтернативы не состоялась.",
                        q["challenge"],
                        decision["evidence"],
                    )
        except KeyRequired as exc:
            self.key_needed = str(exc)
            return
        if self.production and q["kind"] in {"cause", "event"} and decision["status"] == "unknown":
            from .boundary import gap

            decision["next_step"] = gap(
                {"missing": decision["next_step"]},
                any(s.get("attachment") for s in self.sources.values()),
            )
        q.update(decision)
        self.c.save(q)
        self.c.event(q["id"], LABELS[q["status"]])

    async def run(self):
        if self.c.get("instructions") != REV:
            raise ValueError("Изменились инструкции проверки. Запустите verify заново.")
        await self.c.recover()
        if not self.c.get("split_done"):
            await self.extract()
        await self.open_sources()
        self.c.stage("Проверяю утверждения и ищу опровержения")
        await asyncio.gather(*(self.verify(q) for q in self.c.questions()))
        if self.key_needed:
            self.c.put("ssh_request", self.key_needed)
            return
        for name in self.reasons.keys() | self.cfg.get("unmapped", {}).keys():
            self.warn(f"Источник {name} недоступен. Подробности в журнале проверки.")
        failures = {r["source"] for q in self.c.questions() for r in self.evidence(q) if r["code"]}
        for name in failures:
            self.warn(f"Отдельные обращения к {name} завершились ошибкой.")


def finish(c):
    meta = c.get("verification")
    c.stage("Собираю проверку по каждому тезису")
    data = dict(
        id=c.path.name,
        target=meta["target"],
        origin=meta["origin"],
        checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        sha256=meta["sha256"],
        warnings=c.get("warnings", []),
        claims=[
            {
                **fields(q),
                **{k: q[k] for k in ("status", "reason", "next_step", "evidence")},
                "review": q.get("review", ""),
            }
            for q in c.questions()
        ],
    )
    md, html = render(data)
    write(c.path / "verify.json", dump(data))
    write(c.path / "verify.md", md)
    write(c.path / "verify.html", html)
    c.event(
        "*",
        " · ".join(
            f"{label} {sum(q['status'] == key for q in data['claims'])}"
            for key, label in LABELS.items()
        ),
    )
    for name in ("verify.html", "verify.md", "verify.json"):
        print(c.path / name, flush=True)
