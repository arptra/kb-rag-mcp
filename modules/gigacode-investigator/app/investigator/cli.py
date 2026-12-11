import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

from .common import CASE_HOME, ID, clean, cli_info, config, dump, write
from .engine import Coordinator
from .report import render, status
from .sources import probe
from .store import PROMPT_REV, Case
from .worker import model


def parser():
    p = argparse.ArgumentParser(
        prog="investigate", description="Расследование бизнесового тикета через GigaCode CLI"
    )
    p.add_argument("--home", type=Path, default=CASE_HOME, help="постоянный каталог дел")
    p.add_argument("--config", type=Path, help="JSON с профилем CLI и источниками")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor")
    d.add_argument(
        "--smoke", action="store_true", help="проверить живой ответ модели на нейтральный запрос"
    )
    r = sub.add_parser("run")
    complaint = r.add_mutually_exclusive_group(required=True)
    complaint.add_argument("--ticket", type=Path)
    complaint.add_argument("--complaint", help="текст жалобы")
    r.add_argument("--repo", type=Path, help="добавить локальный Git-репозиторий")
    r.add_argument("--max-workers", type=int)
    for cmd in ("status", "resume", "amend"):
        a = sub.add_parser(cmd)
        a.add_argument("case_id")
        if cmd == "status":
            a.add_argument("--json", action="store_true")
        if cmd == "amend":
            a.add_argument(
                "--ticket", type=Path, required=True, help="полная исправленная версия тикета"
            )
    return p


def ticket_text(file):
    if file.stat().st_size > 500_000:
        raise ValueError("Тикет больше 500 КБ; передайте текст тикета без вложенных дампов")
    ticket = clean(file.read_text(encoding="utf-8-sig")).strip()
    if not ticket:
        raise ValueError("Пустой тикет")
    return ticket


def advance(c):
    if c.get("status") == "готово":
        print(c.path / "report.md")
        return
    c.put("status", "работает")
    c.deadline = c.get("deadline")
    asyncio.run(Coordinator(c).run())
    render(c)
    c.put("status", "готово")
    print("Отчёт:", c.path / "report.md", flush=True)


def doctor(cfg, smoke):
    info = cli_info(cfg)
    print("CLI:", dump(info))
    for name, s in cfg["sources"].items():
        ok, why = probe(s)
        print(f"{name}: {'OK' if ok else 'недоступен'} · {why}")
    for name, why in cfg.get("unmapped", {}).items():
        print(f"{name}: пропущен · {why}")
    if not cfg["sources"]:
        print(
            "MCP не найдены. Проверьте папку харнеса и его действующий профиль (INVESTIGATE_MCP_SETTINGS)."
        )
    if smoke and info["available"]:
        r = model(cfg["cli"], "smoke", {}, min(30, cfg["timeout"]))
        ok = not r["code"] and json.loads(r["out"]).get("ok") is True
        print("Smoke:", "OK" if ok else "ошибка · " + (r["error"] or "неверный ответ"))
        return 0 if ok else 1
    return 0 if info["available"] else 1


def main():
    a = parser().parse_args()
    os.umask(0o077)
    home = a.home.expanduser().resolve()
    try:
        if a.cmd in {"run", "doctor"}:
            if a.config and not a.config.is_file():
                raise ValueError("Указанный файл конфигурации не найден")
            cfg = config(a.config, getattr(a, "repo", None))
            if a.cmd == "doctor":
                return doctor(cfg, a.smoke)
            if not cfg["sources"]:
                raise ValueError(
                    "Не обнаружены источники расследования. Запустите investigate doctor из папки харнеса или укажите его действующий профиль в INVESTIGATE_MCP_SETTINGS."
                )
            if a.max_workers is not None:
                if not 1 <= a.max_workers <= 32:
                    raise ValueError("max-workers должен быть от 1 до 32")
                cfg["workers"] = a.max_workers
            ticket = ticket_text(a.ticket) if a.ticket else clean(a.complaint).strip()
            if not ticket or len(ticket.encode()) > 500_000:
                raise ValueError("Нужна непустая жалоба до 500 КБ")
            info = cli_info(cfg)
            if not info["available"]:
                raise ValueError(
                    info["reason"] + ". Проверьте investigate doctor или задайте INVESTIGATE_CLI."
                )
            cfg["cli"]["command"] = info["path"]
            slug = (
                re.sub(r"[^a-zA-Z0-9_-]+", "-", (a.ticket.stem if a.ticket else "case")).strip("-")[
                    :35
                ]
                or "case"
            )
            path = home / (slug + "-" + uuid.uuid4().hex[:12])
            c = Case(path, cfg["workers"], create=True)
            with c.lock():
                c.put("config", cfg)
                c.put("epoch", 1)
                c.put("created", time.time())
                c.put("deadline", time.time() + cfg["case_seconds"])
                c.put("instructions", PROMPT_REV)
                c.put("cli_version", info["version"])
                c.put("ticket_context", ticket[:1800])
                write(c.path / "ticket.md", ticket)
                print("Дело:", c.path.name, flush=True)
                advance(c)
        else:
            if not ID.fullmatch(a.case_id):
                raise ValueError("Неверный ID дела")
            c = Case(home / a.case_id)
            if a.cmd == "status":
                state = status(c)
                if a.json:
                    print(json.dumps(state, ensure_ascii=False))
                else:
                    print(state["case"], state["state"])
                    for q in state["questions"]:
                        print(f"{q['id']} · {q['status']} · {q['quote'][:160]}")
                    for t in state["active"]:
                        print(f"{t['question']} · {t['action']} · {t['id']}")
                    if state["report"]:
                        print(state["report"])
                return 0
            c.slots = asyncio.Semaphore(c.get("config")["workers"])
            with c.lock():
                if a.cmd == "amend":
                    revised = ticket_text(a.ticket)
                    old = (c.path / "ticket.md").read_text()
                    if revised != old:
                        asyncio.run(c.recover())
                        epoch = c.get("epoch")
                        write(c.path / f"ticket-v{epoch}.md", old)
                        if (c.path / "report.md").exists():
                            write(
                                c.path / f"report-v{epoch}.md", (c.path / "report.md").read_text()
                            )
                        c.db.execute("BEGIN")
                        try:
                            c.db.execute("DELETE FROM questions")
                            c.put("epoch", epoch + 1)
                            c.put("split_done", False)
                            c.put("status", "исправлен")
                            c.put("deadline", time.time() + c.get("config")["case_seconds"])
                            c.put("created", time.time())
                            c.put("ticket_context", revised[:1800])
                            c.put("ticket_text", revised)
                            c.db.execute("COMMIT")
                        except BaseException:
                            c.db.execute("ROLLBACK")
                            raise
                if c.get("ticket_text"):
                    write(c.path / "ticket.md", c.get("ticket_text"))
                advance(c)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("Ошибка:", clean(str(exc)), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Прервано. Для продолжения используйте resume с ID дела.", file=sys.stderr)
        return 130
