import argparse
import asyncio
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import attachments, code_request, memory
from .access import WAITING, forget_keys, key_path, remembered_key, ssh_url, update_reference
from .common import (
    CASE_HOME,
    DEFAULT_CONFIG,
    ID,
    clean,
    cli_info,
    config,
    digest,
    dump,
    proc,
    write,
)
from .engine import Coordinator
from .pixel_agents import PixelAgents
from .progress import INTERVAL, RUNNING, heartbeat, show, snapshot
from .report import render
from .sources import probe
from .store import MODULE, PROMPT_REV, Case, case_path
from .worker import model


def parser():
    p = argparse.ArgumentParser(
        prog="investigate", description="Расследование бизнесового тикета через GigaCode CLI"
    )
    p.add_argument("--home", type=Path, default=CASE_HOME, help="постоянный каталог дел")
    p.add_argument("--config", type=Path, help="JSON с профилем CLI и источниками")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("forget-ssh", help="забыть ссылки на SSH-ключи для всех профилей в --home")
    d = sub.add_parser("doctor")
    d.add_argument(
        "--smoke", action="store_true", help="проверить живой ответ модели на нейтральный запрос"
    )
    g = sub.add_parser("graph", help="страница локального графа исходников")
    g.add_argument("case_id")
    g.add_argument("tool")
    g.add_argument("term", nargs="?", default="")
    g.add_argument("--question", default="Q1")
    g.add_argument("--source", default="")
    g.add_argument("--offset", type=int, default=0)
    server = sub.add_parser("code-mcp", help="stdio MCP только для чтения графа одного дела")
    server.add_argument("case_id")
    r = sub.add_parser("run")
    r.add_argument(
        "--full-code",
        action="store_true",
        help="передать модели все доступные окна исходников для построчной проверки цитат",
    )
    complaint = r.add_mutually_exclusive_group(required=True)
    complaint.add_argument("--ticket", type=Path)
    complaint.add_argument("--complaint", help="текст жалобы")
    r.add_argument("--repo", type=Path, help="добавить локальный Git-репозиторий")
    r.add_argument(
        "--evidence",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help="приложить локальную выгрузку истории. Параметр можно повторять",
    )
    r.add_argument("--hint", help="подсказка по коду и источникам отдельно от жалобы")
    r.add_argument("--max-workers", type=int)
    r.add_argument("--background", action="store_true", help="вернуть ID сразу и вести дело в фоне")
    r.add_argument(
        "--speculation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="параллельно проверять альтернативные гипотезы",
    )
    r.add_argument(
        "--memory",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="учитывать и сохранять опыт других дел",
    )
    hook = sub.add_parser("chat-hook", help="события интерактивного GigaCode")
    hook.add_argument("--project", type=Path, required=True)
    view = sub.add_parser("chat-read", help="краткая сводка текущего дела для GigaCode")
    view.add_argument("case_id")
    slash = sub.add_parser("slash", help="вызов из команд GigaCode")
    slash.add_argument("--source", type=Path)
    slash.add_argument("--commands-dir", type=Path)
    slash.add_argument(
        "name",
        choices=(
            "office",
            "office-demo",
            "investigate",
            "investigate-status",
            "investigate-memory",
            "investigate-feedback",
            "investigate-report",
            "investigate-verify",
            "investigate-update",
        ),
    )
    slash.add_argument("arguments", nargs="*")
    office = sub.add_parser("office", help="живой пиксельный офис в терминале")
    office.add_argument("case_id", nargs="?", help="по умолчанию последнее начатое дело")
    mode = office.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="один кадр без ожидания")
    mode.add_argument(
        "--demo", action="store_true", help="проверить анимацию на примере без обращения к модели"
    )
    mode.add_argument(
        "--web", action="store_true", help="запустить локальный Pixel Agents через Node.js"
    )
    metrics = sub.add_parser(
        "metrics", help="сопоставить прежние и активные расследования одинаковых жалоб"
    )
    metrics.add_argument("--json", action="store_true")
    evaluation = sub.add_parser(
        "evaluate", help="Сверить версии или закрытые дела с независимой разметкой"
    )
    evaluation.add_argument("manifest", type=Path)
    evaluation.add_argument(
        "--strict",
        action="store_true",
        help="Вернуть 1 при любом промахе в первых пяти версиях или неверном диагнозе",
    )
    m = sub.add_parser("memory", help="рейтинг стратегий по завершённым делам")
    m.add_argument("--rebuild", action="store_true", help="восстановить индекс из журнала дел")
    m.add_argument("--json", action="store_true")
    b = sub.add_parser("report", help="составить разбор для владельца продукта с терминами corp-kb")
    b.add_argument("case_id", nargs="?", default="latest", help="ID завершённого дела")
    v = sub.add_parser("verify", help="проверить готовый отчёт по свежим первоисточникам")
    v.add_argument("case_id", nargs="?", help="ID дела или путь к отчёту")
    v.add_argument("--file", type=Path, help="файл .md, .txt или .html для проверки")
    v.add_argument("--background", action="store_true", help="проверять в фоне и вернуть ID")
    f = sub.add_parser("feedback", help="сохранить подсказку для похожих расследований")
    f.add_argument("case_id", help="ID завершённого дела или latest")
    f.add_argument("question", help="например Q1")
    f.add_argument("hint", nargs="+", help="краткая подсказка без данных клиента или forget")
    for cmd in ("status", "resume", "amend"):
        a = sub.add_parser(cmd)
        if cmd == "status":
            a.add_argument("case_id", nargs="?", help="по умолчанию последнее начатое дело")
            style = a.add_mutually_exclusive_group()
            style.add_argument("--json", action="store_true")
            style.add_argument("--watch", action="store_true", help="следить до завершения")
            a.add_argument(
                "--wait",
                type=int,
                default=0,
                metavar="СЕК",
                help="ждать следующего события до 60 секунд",
            )
        else:
            a.add_argument("case_id")
        if cmd == "resume":
            a.add_argument("--background", action="store_true", help="продолжить дело в фоне")
            a.add_argument(
                "--extend",
                action="store_true",
                help="один раз продлить исчерпанный бюджет частичного дела",
            )
            a.add_argument(
                "--read-code",
                metavar="TEXT",
                help="дочитать код по новому указанию без потери результатов",
            )
            a.add_argument("--coordinator-fd", type=int, help=argparse.SUPPRESS)
        if cmd == "amend":
            a.add_argument(
                "--ticket", type=Path, required=True, help="полная исправленная версия тикета"
            )
    for command in (d, r, v, sub.choices["resume"], sub.choices["amend"]):
        command.add_argument("--ssh-key", metavar="PATH", help="путь к SSH-ключу Bitbucket")
    return p


def ticket_text(file):
    if not file.is_file():
        raise ValueError("Требуется обычный файл тикета")
    if file.stat().st_size > 500_000:
        raise ValueError("Тикет больше 500 КБ; передайте текст тикета без вложенных дампов")
    ticket = clean(file.read_text(encoding="utf-8-sig")).strip()
    if not ticket:
        raise ValueError("Пустой тикет")
    return ticket


async def work(c):
    ticker = asyncio.create_task(heartbeat(c))
    try:
        cfg = c.get("config")
        if "data_mode" not in cfg:
            cfg["data_mode"] = "production"
            c.put("config", cfg)
        if not c.get("cli_version"):
            c.stage("Проверяю доступность GigaCode CLI")
            info = await asyncio.to_thread(cli_info, cfg)
            if not info["available"]:
                reason = clean(info["reason"])
                if c.get("verification") or (
                    not cfg.get("sources") and not c.get("input_warnings")
                ):
                    raise ValueError(
                        reason + ". Проверьте investigate doctor или задайте INVESTIGATE_CLI."
                    )
                c.put("cli_unavailable", reason)
                c.event("*", f"Модель недоступна ({reason}). Продолжаю проверку источников")
            else:
                cfg["cli"]["command"] = info["path"]
                c.put("config", cfg)
                c.put("cli_unavailable", "")
                c.put("cli_version", info["version"] or "неизвестна")
        if c.get("verification"):
            from .verify import Verifier

            await Verifier(c).run()
        else:
            await Coordinator(c).run()
    finally:
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker


def advance(c):
    if c.get("status") == "готово":
        print(c.path / ("verify.md" if c.get("verification") else "report.md"))
        return
    cfg = c.get("config")
    if (
        "data_mode" not in cfg
        and not c.get("verification")
        and any(row["kind"] in {"lookup", "call", "search", "test"} for row in c.rows())
    ):
        # An old active ledger may already contain forecasts accepted solely
        # on stand data. Keep the old journal intact, but never inherit that verdict.
        new_revision(c, (c.path / "ticket.md").read_text(), dict(cfg, data_mode="production"))
        c.event(
            "*",
            "Дело начато до разделения контуров. Предыдущие проверки сохранены в старой редакции.",
        )
    c.put("status", "работает")
    c.deadline = c.get("deadline")
    c.office = PixelAgents(c.path)
    try:
        while True:
            paused = c.get("paused_at")
            if paused:
                c.deadline += max(0, time.time() - paused)
                c.put("deadline", c.deadline)
                c.put("paused_at", None)
                if c.ssh_key:
                    c.put("key_attempt", c.get("key_attempt", 0) + 1)
            c.put("ssh_request", None)
            code_request.apply(c)
            c.slots = asyncio.Semaphore(c.get("config")["workers"])
            asyncio.run(work(c))
            requested = c.get("ssh_request")
            if not requested:
                if c.get("verification"):
                    from .verify import finish

                    finish(c)
                    c.put("status", "готово")
                    return
                if code_request.pending(c):
                    continue
                c.stage("Собираю итоговый отчёт")
                render(c)
                if c.get("config").get("memory", True):
                    memory.archive(c)
                # A follow-up can arrive during planning, review, or report rendering.
                # A writer sees either a running coordinator or a completed case.
                c.db.execute("BEGIN IMMEDIATE")
                try:
                    more = bool(code_request.pending(c))
                    if not more:
                        c.event("*", f"Отчёт: {c.path / 'report.md'}")
                        c.put("status", "готово")
                    c.db.execute("COMMIT")
                except BaseException:
                    c.db.execute("ROLLBACK")
                    raise
                if more:
                    continue
                return
            c.put("paused_at", time.time())
            c.put("ssh_prompts", c.get("ssh_prompts", 0) + 1)
            c.stage(f"Для клонирования {requested} нужен путь к SSH-ключу Bitbucket")
            c.event("*", f"Продолжить: investigate resume {c.path.name} --ssh-key /path/to/key")
            c.office.emit(0, "PermissionRequest")
            c.put("status", WAITING)
            if not sys.stdin.isatty():
                return
            try:
                while True:
                    raw = input("Путь к приватному SSH-ключу (Enter — продолжить позже): ").strip()
                    if not raw:
                        return
                    try:
                        c.ssh_key = key_path(raw)
                        break
                    except ValueError as exc:
                        print(exc, flush=True)
            except EOFError:
                return
            c.office.emit(0, "Stop")
            c.put("status", "работает")
    except KeyboardInterrupt:
        c.event("*", "Расследование прервано")
        c.put("status", "прервано")
        raise
    except Exception as exc:
        c.event("*", "Ошибка расследования · " + str(exc))
        c.put("status", "ошибка")
        raise
    finally:
        c.office.close()
        c.office = None


def latest(home):
    cases = []
    for path in home.glob("*/state.sqlite"):
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone():
                continue
            row = db.execute("SELECT v FROM meta WHERE k='created'").fetchone()
            if row:
                cases.append((float(json.loads(row[0])), path.parent.name))
    if not cases:
        raise ValueError("В этом каталоге ещё нет дел. Запустите investigate run.")
    return max(cases)[1]


def wait_status(c, state, seconds):
    end = time.monotonic() + seconds
    while state["state"] in RUNNING:
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.25, left))
        if c.get("last_event") != state["last_event"] or not c.owned():
            updated = snapshot(c)
            if updated["state"] != state["state"] or updated["last_event"] != state["last_event"]:
                return updated
    return snapshot(c)


def display(c, args):
    if not 0 <= args.wait <= 60:
        raise ValueError("--wait принимает число секунд от 0 до 60")
    state = snapshot(c)
    if args.wait:
        state = wait_status(c, state, args.wait)
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
        return
    while True:
        show(state, show_questions=not args.watch)
        if not args.watch or state["state"] not in RUNNING:
            return
        state = wait_status(c, state, INTERVAL)


def launch_background(c, lock):
    try:
        with (c.path / "progress.log").open("a") as log:
            subprocess.Popen(
                [
                    sys.executable,
                    MODULE,
                    "--home",
                    str(c.path.parent),
                    "resume",
                    c.path.name,
                    "--coordinator-fd",
                    str(lock.fileno()),
                ],
                env=dict(os.environ, INVESTIGATE_SSH_KEY=c.ssh_key or "", INVESTIGATE_INTERNAL="1"),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )
    except OSError as exc:
        c.event("*", "Ошибка запуска · " + str(exc))
        c.put("status", "ошибка")
        raise
    print(f"Ход расследования: investigate status {c.path.name} --watch", flush=True)


def _solver_probe():
    """Exercise the actual binding. A successful Python fallback is not a Z3 success."""
    from .solver import solve

    model = {
        "domains": {"x": [False, True]},
        "normal": {"x": False},
        "hypotheses": [
            {"id": name, "description": name, "when": test, "then": "yes", "else": "no"}
            for name, test in (("toggle", "$x"), ("never", False))
        ],
    }
    info = {}
    case = solve(model, diagnostics=info, backend="z3", timeout_ms=1000, max_nodes=16)
    if not case or case["predictions"] != {"toggle": "yes", "never": "no"}:
        return "failed"
    return info.get("fallback", info["backend"])


def _solver_status(cfg):
    mode = cfg["solver_backend"]
    print(
        f"Решатель · {mode} · {cfg['solver_timeout_ms']} мс на поиск · "
        f"до {cfg['solver_max_nodes']} узлов Python · {sys.executable}"
    )
    if not cfg["active_experiments"] or not cfg["experiment_passes"]:
        print("Автоматические эксперименты отключены. Решатель не используется.")
        return
    if mode == "python":
        print("Используется Python. Проверка z3-solver не требуется.")
        return
    if mode == "auto":
        print("До 4096 сочетаний включительно используется Python. Выше порога проверяется Z3.")
    # A broken native library can abort or hang on import. Probe in the same interpreter
    # and module path as the CLI, including an installation packaged as a zipapp.
    command = (
        "import sys; sys.path.insert(0,sys.argv[1]); "
        "from investigator.cli import _solver_probe; print(_solver_probe())"
    )
    try:
        code, out, _ = proc([sys.executable, "-B", "-P", "-c", command, MODULE], None, timeout=3)
    except OSError:
        code, out = 1, ""
    status = out.strip()
    if not code and status == "z3":
        print("z3-solver доступен · тест Z3 пройден. Резервный решатель Python не понадобился.")
        return
    if code == 124 or status == "z3:timeout":
        print("Проверка z3-solver превысила бюджет времени.")
    elif not code and status == "z3:unavailable":
        print("z3-solver недоступен в этом интерпретаторе.")
    else:
        print("Проверка z3-solver не пройдена.")
    if not code and status.startswith("z3:"):
        print("Использован резервный решатель Python · тест пройден.")
    else:
        print("Если Z3 не запускается, задайте solver_backend=python.")


def doctor(cfg, smoke, key, home=CASE_HOME):
    print(
        f"Проверки на вопрос · {cfg.get('checks_per_question', 48)} ({cfg.get('_check_origin', 'профиль')}) · раунды {cfg.get('rounds', 18)} · время дела {cfg.get('case_seconds', 2400)} с"
    )
    print(
        f"Приёмка PL+ v2 · очередь по квитанциям · вызовов на дело {cfg.get('case_calls', 4096)} · вход CLI до {cfg.get('case_input_bytes', 134217728)} байт"
    )
    info = cli_info(cfg)
    print("CLI:", dump(info))
    _solver_status(cfg)
    for name, s in cfg["sources"].items():
        address = ssh_url(s["url"], cfg.get("ssh_base")) if s["kind"] == "git" else None
        if address:
            selected = key or remembered_key(home, cfg, address)
            if not selected:
                print(f"{name}: для проверки SSH передайте --ssh-key PATH")
                continue
            s = dict(s, url=address, ssh_key=selected)
        ok, why = probe(s)
        if address and (
            (ok and key)
            or (
                not ok
                and re.search(
                    "permission denied|publickey|load key|bad permissions|identity file", why, re.I
                )
            )
        ):
            update_reference(home, cfg, address, selected, ok)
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


def new_revision(c, revised, cfg, restored=None):
    """Archive the previous report. Receipts stay in the journal under their old epoch."""
    asyncio.run(c.recover())
    epoch = c.get("epoch")
    extension = c.get("budget_extension", {})
    if extension.get("epoch") == epoch:
        cfg.update(extension["base"])
    write(c.path / f"ticket-v{epoch}.md", (c.path / "ticket.md").read_text())
    (c.path / "experience.json").unlink(missing_ok=True)
    if (c.path / "report.md").exists():
        write(c.path / f"report-v{epoch}.md", (c.path / "report.md").read_text())
    for suffix in ("html", "md"):
        brief = c.path / f"brief.{suffix}"
        if brief.is_file():
            brief.replace(c.path / f"brief-v{epoch}.{suffix}")
    c.db.execute("BEGIN")
    try:
        c.db.execute("DELETE FROM questions")
        c.put("epoch", epoch + 1)
        c.put("resource_stop", "")
        c.put("inventory", {})
        c.put("resources", {})
        c.put("config", {"active_experiments": True, **cfg})
        if restored:
            c.put("cli_version", restored["version"] or "неизвестна")
            c.put("cli_unavailable", "")
        c.put("ssh_prompts", 0)
        c.put("split_done", False)
        c.put("code_cursor", len(c.get("code_requests", [])))
        c.put("instructions", PROMPT_REV)
        c.put("summary_order", [])
        c.put("paused_at", None)
        c.put("status", "исправлен")
        c.put("deadline", time.time() + c.get("config")["case_seconds"])
        c.put("created", time.time())
        c.put("ticket_context", revised[:1800])
        c.put("ticket_text", revised)
        c.db.execute("COMMIT")
    except BaseException:
        c.db.execute("ROLLBACK")
        raise


def extend_budget(c):
    """Continue just the budget-limited questions once in this receipt namespace."""
    if c.get("status") != "готово" or c.get("verification"):
        print("Продление доступно только для завершённого расследования с частичным результатом.")
        return False
    epoch = c.get("epoch")
    if c.get("budget_extension", {}).get("epoch") == epoch:
        print("Для этой редакции дополнительный бюджет уже использован.")
        return False
    cfg = c.get("config")
    # Keep the same caps as common.config. The deadline gives one fresh time window.
    caps = {"rounds": 40, "checks_per_question": 100}
    if c.get("resource_stop") == "calls" and "case_calls" in cfg:
        caps["case_calls"] = 50000
    if c.get("resource_stop") == "tokens" and "case_input_bytes" in cfg:
        caps["case_input_bytes"] = 1073741824
    base = {name: cfg[name] for name in caps}
    limits = {name: min(2 * base[name], maximum) for name, maximum in caps.items()}
    stops = {"Исчерпано время дела", "Исчерпан лимит проверок", "Исчерпан лимит раундов"}
    stops.update({"Исчерпан общий лимит вызовов", "Исчерпан бюджет входа модели"})
    pending = [q for q in c.questions() if q["status"] == "частичный" and q.get("stop") in stops]
    if not pending:
        print("Нет частичных вопросов с исчерпанным лимитом времени, проверок или раундов.")
        return False
    reopen = [
        q
        for q in pending
        if q["round"] - q.get("round_offset", 0) < limits["rounds"]
        and not (
            q["stop"] == "Исчерпан лимит проверок"
            and limits["checks_per_question"] == base["checks_per_question"]
        )
    ]
    if not reopen:
        print("Достигнут верхний предел проверок или раундов. Бюджет не изменён.")
        return False
    previous = c.path / f"report-v{epoch}-before-extend.md"
    write(previous, (c.path / "report.md").read_text())
    reasons = {q["id"]: q["stop"] for q in reopen}
    c.db.execute("BEGIN")
    try:
        for q in reopen:
            q.update(status="открыт", stalls=0)
            q.pop("stop")
            c.save(q)
        c.put("budget_extension", {"epoch": epoch, "base": base, "reasons": reasons})
        c.put("config", {**cfg, **limits})
        c.put("resource_stop", "")
        c.put("deadline", time.time() + cfg["case_seconds"])
        c.put("status", "запускается")
        c.db.execute("COMMIT")
    except BaseException:
        c.db.execute("ROLLBACK")
        raise
    c.event(
        "*",
        f"Продлеваю расследование по вопросам {', '.join(reasons)}. Предыдущий отчёт · {previous.name}",
    )
    return True


def retry_partial(c, profile):
    """An explicit resume can retry a partial investigation after the CLI is restored."""
    if (
        c.get("status") != "готово"
        or not c.get("cli_unavailable")
        or c.get("verification")
        or not any(q.get("status") == "частичный" for q in c.questions())
    ):
        return
    cfg = c.get("config")
    if profile:
        if not profile.is_file():
            raise ValueError("Указанный файл конфигурации не найден")
        cfg["cli"] = config(profile)["cli"]
    elif os.getenv("INVESTIGATE_CLI"):
        cfg["cli"]["command"] = os.environ["INVESTIGATE_CLI"]
    info = cli_info(cfg)
    if not info["available"]:
        print("Модель по-прежнему недоступна. Сохраняю частичный отчёт без повторных проверок.")
        return
    cfg["cli"]["command"] = info["path"]
    new_revision(c, (c.path / "ticket.md").read_text(), cfg, restored=info)
    c.event("*", "Модель восстановлена. Начинаю новую редакцию расследования")


def main(argv=None, *, chat_project=None):
    a = parser().parse_args(argv)
    os.umask(0o077)
    home = a.home.expanduser().resolve()
    try:
        if a.cmd in {"chat-hook", "chat-read"}:
            from . import chat

            if a.cmd == "chat-hook":
                print(dump(chat.handle(home, a.config, a.project)))
            else:
                print(chat.summary(chat._state(home, a.case_id, wait=10)))
            return 0
        from_chat = a.cmd == "slash" and a.name == "investigate"
        blocks = []
        warnings = []
        if from_chat:
            from . import inline
            from .prompt_input import run_options

            body, blocks = inline.extract(" ".join(a.arguments))
            options = run_options([body])
            warnings = options.pop("warnings", [])
            locator = inline.hint(blocks)
            if locator:
                options["hint"] = (
                    options.get("hint", "") + "\nКлюч локальной выгрузки · " + locator
                ).strip()
            # --name=value keeps leading dashes in the literal value, never as new switches.
            flags = [f"--evidence={value}" for value in options.pop("evidence", [])]
            flags.extend(f"--{name.replace('_', '-')}={value}" for name, value in options.items())
            a = parser().parse_args(
                ["run", "--background", *flags],
                namespace=argparse.Namespace(home=home, config=a.config),
            )
        elif a.cmd == "slash":
            from .slash import dispatch

            return dispatch(home, a)
        env_key = os.environ.pop("INVESTIGATE_SSH_KEY", None)
        if a.cmd == "forget-ssh":
            print("Удалено ссылок на ключи SSH:", forget_keys(home))
            return 0
        if a.cmd == "evaluate":
            from .evaluation import evaluate

            result = evaluate(home, a.manifest)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return int(
                a.strict
                and any(
                    r["top5"] is False
                    or r["unexpected"]
                    or ("accepted" in r and r.get("correct") is not True)
                    for r in result["results"]
                )
            )
        if a.cmd == "metrics":
            from .metrics import display as show_metrics

            show_metrics(home, a.json)
            return 0
        if a.cmd == "office":
            from .office import display_office

            return display_office(home, a, latest)
        key = key_path(a.ssh_key or env_key) if hasattr(a, "ssh_key") else None
        if a.cmd == "verify":
            from .verify import prepare

            c = prepare(home, a, latest)
            c.ssh_key = key
            with c.lock() as lock:
                if c.get("config").get("data_mode") == "test":
                    c.event("*", "Синтетический режим test. Не используйте его для реальных жалоб.")
                print("Проверка:", c.path.name, flush=True)
                print("Журнал:", c.path / "progress.log", flush=True)
                if a.background:
                    launch_background(c, lock)
                else:
                    advance(c)
            return 0
        if a.cmd in {"run", "doctor", "memory"}:
            if a.config and not a.config.is_file():
                raise ValueError("Указанный файл конфигурации не найден")
            if a.cmd == "run":
                print("Читаю настройки источников расследования…", flush=True)
            cfg = config(a.config, getattr(a, "repo", None))
            cfg["ssh_profile"] = digest(str((a.config or DEFAULT_CONFIG).expanduser().resolve()))
            if a.cmd == "doctor":
                return doctor(cfg, a.smoke, key, home)
            if a.cmd == "memory":
                if a.rebuild:
                    memory.rebuild(home, cfg)
                rows = memory.rank(memory.load_experience(home, cfg))
                if a.json:
                    print(json.dumps(rows, ensure_ascii=False))
                elif not rows:
                    print("Для этого профиля пока нет сохранённых стратегий.")
                else:
                    for row in rows:
                        print(
                            f"{row['goal']} · подтверждено {row['confirmed']}/{row['cases']} · "
                            f"{row['mean_tool_seconds']} с · {', '.join(row['steps'])}"
                        )
                        for hint in row["operator_hints"]:
                            print("Подсказка оператора · " + hint)
                        if row["failed_steps"]:
                            print("Сбои или пустая выдача · " + ", ".join(row["failed_steps"]))
                return 0
            if a.full_code:
                cfg["full_code"] = True
            for option in ("memory", "speculation"):
                if getattr(a, option) is not None:
                    cfg[option] = getattr(a, option)
            from .prompt_input import hint_text, workbook_mentions

            ticket = ticket_text(a.ticket) if a.ticket else clean(a.complaint).strip()
            if not ticket or len(ticket.encode()) > 500_000:
                raise ValueError("Нужна непустая жалоба до 500 КБ")
            hint = hint_text(a.hint or "")
            ticket, tables = workbook_mentions(
                ticket, ticket=a.ticket, known=a.evidence, warnings=warnings
            )
            hint, extras = workbook_mentions(hint, known=[*a.evidence, *tables], warnings=warnings)
            workbooks = {}
            snapshots = attachments.collect(
                a.evidence,
                inline=blocks,
                automatic=[*tables, *extras],
                workbooks=workbooks,
                warnings=warnings,
            )
            if not snapshots and (tables or extras or "[таблица Excel]" in ticket + hint):
                cfg["data_mode"] = "production"
            if (
                from_chat
                and not a.repo
                and not any(s.get("kind") == "git" for s in cfg["sources"].values())
                and (Path.cwd() / ".git").exists()
            ):
                # Treat the open checkout as read-only. Running new test commands
                # always needs an explicit harness configuration.
                label = "workspace" if "workspace" not in cfg["sources"] else "current-worktree"
                cfg["sources"].setdefault(
                    label, {"kind": "git", "url": str(Path.cwd()), "checks": {}}
                )
            if chat_project:
                if not a.repo:
                    code_request.named_checkout(
                        cfg, chat_project, (a.complaint or "") + "\n" + (a.hint or "")
                    )
                # The free-form route always concerns a real support incident.
                cfg["data_mode"] = "production"
            if not cfg["sources"] and not snapshots and from_chat:
                warnings.append(
                    "В этой папке нет MCP, локального репозитория и выгрузок. Будут доступны только сведения обращения."
                )
            if not cfg["sources"] and not snapshots and not from_chat:
                raise ValueError(
                    "Не обнаружены источники расследования. Приложите выгрузку через --evidence PATH. Запустите investigate doctor из папки харнеса или укажите его действующий профиль в INVESTIGATE_MCP_SETTINGS."
                )
            if a.max_workers is not None:
                if not 1 <= a.max_workers <= 32:
                    raise ValueError("max-workers должен быть от 1 до 32")
                cfg["workers"] = a.max_workers
            if from_chat and a.repo:
                cfg["sources"]["workspace"]["checks"] = {}
            slug = (
                re.sub(r"[^a-zA-Z0-9_-]+", "-", (a.ticket.stem if a.ticket else "case")).strip("-")[
                    :35
                ]
                or "case"
            )
            path = home / (slug + "-" + uuid.uuid4().hex[:12])
            c = Case(path, cfg["workers"], create=True)
            c.ssh_key = key
            with c.lock() as lock:
                override_test = bool(snapshots) and cfg.get("data_mode") == "test"
                attachments.save(c.path, cfg, snapshots, workbooks=workbooks)
                if workbooks:
                    c.put("workbook_summaries", list(workbooks.values()))
                c.put("config", cfg)
                if chat_project:
                    c.put("chat_project", str(chat_project))
                if warnings:
                    c.put("input_warnings", warnings)
                    for warning in warnings:
                        c.event("*", warning)
                if a.ticket:
                    c.put("file_ticket", True)
                if a.repo:
                    c.put("requested_checkout", "workspace")
                c.put("epoch", 1)
                c.put("ssh_prompts", 0)
                c.put("created", time.time())
                c.put("deadline", time.time() + cfg["case_seconds"])
                c.put("instructions", PROMPT_REV)
                c.put("status", "запускается")
                if hint:
                    c.put("operator_prompt", hint)
                c.put("ticket_context", ticket[:1800])
                write(c.path / "ticket.md", ticket)
                print("Дело:", c.path.name, flush=True)
                print("Журнал:", c.path / "progress.log", flush=True)
                if override_test:
                    c.event(
                        "*",
                        "Синтетический режим test отключён из-за вложений. Не используйте его для реальных жалоб.",
                    )
                if snapshots:
                    c.event(
                        "*",
                        f"Сохранено локальных снимков · {len(snapshots)}. Режим данных production",
                    )
                if cfg.get("data_mode") == "test":
                    c.event("*", "Синтетический режим test. Не используйте его для реальных жалоб.")
                c.stage("Запуск координатора")
                if a.background:
                    launch_background(c, lock)
                else:
                    advance(c)
        else:
            if (a.cmd == "status" and a.case_id is None) or (
                a.cmd in {"feedback", "report", "graph", "code-mcp"} and a.case_id == "latest"
            ):
                a.case_id = latest(home)
            if not ID.fullmatch(a.case_id):
                raise ValueError("Неверный ID дела")
            c = Case(case_path(home, a.case_id))
            if c.get("verification") and a.cmd not in {"status", "resume"}:
                raise ValueError("Для этой проверки доступны status и resume")
            c.ssh_key = key
            if a.cmd in {"graph", "code-mcp"}:
                from . import graph_agent

                if a.cmd == "code-mcp":
                    graph_agent.serve(c)
                    return 0
                page = graph_agent.inspect(c, vars(a))
                print(dump(page))
                return int(bool(page.get("error")))
            if a.cmd == "status":
                display(c, a)
                return 0
            if a.cmd == "resume" and a.read_code is not None:
                if a.extend or a.coordinator_fd is not None:
                    raise ValueError("Для запроса кода не нужны --extend и --coordinator-fd")
                if chat_project and c.get("chat_project") != str(chat_project):
                    raise ValueError("Дело не привязано к этому проекту GigaCode")
                code_request.enqueue(c, a.read_code)
                if c.owned() and c.get("status") in RUNNING:
                    print("Запрос на чтение кода передан действующему координатору.")
                    return 0
                # A worker can be releasing its lock after setting the final state.
                until = time.monotonic() + 1
                while c.owned() and time.monotonic() < until:
                    time.sleep(0.04)
            if a.cmd == "resume" and a.extend and c.owned():
                print("Расследование уже выполняется. Бюджет не изменён.")
                return 0
            with c.lock(getattr(a, "coordinator_fd", None)) as lock:
                if a.cmd == "report":
                    from .brief import generate

                    if a.config and not a.config.is_file():
                        raise ValueError("Указанный файл конфигурации не найден")
                    cfg = config(a.config) if a.config else c.get("config")
                    generate(c, cfg)
                    return 0
                if a.cmd == "feedback":
                    text = " ".join(a.hint).strip()
                    memory.feedback(c, a.question.upper(), text)
                    message = (
                        "Подсказка удалена"
                        if text == "forget"
                        else "Подсказка сохранена для похожих дел"
                    )
                    print(f"{message} · {c.path.name} · {a.question.upper()}")
                    return 0
                if a.cmd == "amend":
                    revised = ticket_text(a.ticket)
                    if revised != (c.path / "ticket.md").read_text():
                        c.put("file_ticket", True)
                        new_revision(c, revised, c.get("config"))
                elif a.cmd == "resume" and a.coordinator_fd is None:
                    from . import repo_sweep

                    if code_request.pending(c) or repo_sweep.resume(c):
                        c.put("status", "запускается")
                    elif a.extend:
                        if not extend_budget(c):
                            return 0
                    else:
                        retry_partial(c, a.config)
                if c.get("ticket_text"):
                    write(c.path / "ticket.md", c.get("ticket_text"))
                if a.cmd == "resume" and a.background and c.get("status") != "готово":
                    c.put("status", "запускается")
                    c.stage("Возобновляю расследование")
                    launch_background(c, lock)
                else:
                    advance(c)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("Ошибка:", clean(str(exc)), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if a.cmd in {"status", "office"}:
            return 130
        print("Прервано. Для продолжения используйте resume с ID дела.", file=sys.stderr)
        return 130
