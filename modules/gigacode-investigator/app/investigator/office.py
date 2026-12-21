"""Read-only terminal seats for live cases, plus the optional upstream web office."""

import os
import shutil
import sys
import time

from .access import WAITING
from .common import ID
from .pixel_agents import PixelAgents
from .progress import RUNNING, activity, snapshot
from .store import Case, case_path

RESET = "\033[0m"
SKY, MINT, GOLD, CORAL = 117, 121, 222, 210
PALETTE = {
    "#": 235,
    "h": 60,
    "o": 223,
    "b": 173,
    "w": 231,
    "g": 78,
    "p": 65,
    "d": 137,
    "t": 180,
    "s": 241,
    "m": 238,
    "l": 250,
    "k": 246,
}
ACCENTS = [SKY, MINT, GOLD, 177, CORAL, 150]
SPRITE = (
    "       ######             ",
    "      #hhhhhh#            ",
    "     #hhhhhhhh#           ",
    "     #hhhoooooh#          ",
    "     #hhooooooo#          ",
    "     #hooo#oo#o#          ",
    "     #boooooooo#          ",
    "      #boooboo#           ",
    "   g   ##boo##  ######### ",
    "  gp g #aaowa#  #mmmmmmm# ",
    "  pgp #aaawaa#a #mggggmm# ",
    "  bbb #a#awaa#o #mggmmmm# ",
    "   b  #aoowaa#  ######### ",
    " ttttttttttkkkkktmmmltttt ",
    " dddddddddddddddddddddddd ",
    "  ss    #ss#ss#       ss  ",
    "  ss    #ss#ss#       ss  ",
    "  ss    #######       ss  ",
)
ROLES = {
    "split": "Аналитик",
    "plan": "Следователь",
    "review": "Проверяющий",
    "knowledge": "База знаний",
    "graph": "Граф сервисов",
    "data": "Аналитик БД",
    "logs": "Логи и аудит",
    "code": "Исследователь кода",
    "test_engineer": "Тестировщик",
    "devil": "Оппонент",
    "speculator": "Альтернативы",
    "memory": "Память",
    "experiment": "Эксперименты",
    "writer": "Автор отчёта",
    "claim_extract": "Тезисы",
    "claim_probe": "Проверка фактов",
    "claim_judge": "Оценка",
    "claim_critic": "Рецензент",
    "call": "Инструмент MCP",
    "discover": "Каталог MCP",
    "describe": "Схема MCP",
    "clone": "Клонирование Git",
    "search": "Поиск",
    "read": "Чтение",
    "lookup": "Аудит",
    "test": "Запуск теста",
}


def ink(text, color):
    return f"\033[38;5;{color}m{text}{RESET}"


def person(seat, tick, busy):
    colors = dict(PALETTE, a=ACCENTS[seat % len(ACCENTS)], h=[60, 94, 238, 131][seat % 4])
    pixels = [list(row) for row in SPRITE]
    if (tick + seat * 3) % 19 == 0:
        pixels[5][10] = pixels[5][13] = "b"
    if busy:
        if (tick + seat) % 2:
            pixels[11][14], pixels[12][15] = "#", "o"
            pixels[12][8] = "a"
        pixels[11][20 + tick % 3] = "g"
    else:
        colors["a"] = 244
        colors["g"] = 65
        pixels[10][18:23] = pixels[11][18:23] = "mmmmm"
    for y in range(0, len(pixels), 2):
        line = []
        for top, bottom in zip(pixels[y], pixels[y + 1], strict=True):
            if top == bottom == " ":
                line.append(" ")
            elif top == " ":
                line.append(ink("▄", colors[bottom]))
            elif bottom == " ":
                line.append(ink("▀", colors[top]))
            else:
                line.append(f"\033[38;5;{colors[top]};48;5;{colors[bottom]}m▀{RESET}")
        yield "".join(line)


def fit(s, width):
    return (s if len(s) <= width else s[: width - 1] + "…").center(width)


def frame(state, tick, width, height, color):
    width = max(12, min(width - 1, 160))
    pending = state["state"] == WAITING
    active = state["active"]
    heading = "GigaCode  /  " + state["case"]
    status = state["state"]
    if state.get("questions"):
        status += f"   {state['questions_finished']}/{len(state['questions'])}"
    if state["state"] in RUNNING:
        status += f"   В работе {len(active)}"
    tint = GOLD if pending else CORAL if state["state"] in {"ошибка", "прервано"} else MINT
    lines = [heading[:width], status[:width], (state["stage"] or "")[:width]]
    if color:
        lines = [ink(lines[0], SKY), ink(lines[1], tint), lines[2]]
    if not color or width < 26 or height < 19:
        for task in active:
            q = task["question"]
            prefix = "" if q == "*" else f"{q} · "
            lines.append(f"{prefix}{task['public_activity']} · {task['elapsed_seconds']} с"[:width])
    else:
        columns = min(max(1, width // 26), max(3, len(active)))
        capacity = columns * max(1, (height - 7) // 13)
        seats = max(columns, min(capacity, len(active)))
        offset = tick // 16 * capacity % len(active) if len(active) > capacity else 0
        tasks = active[offset:] + active[:offset]
        for start in range(0, seats, columns):
            group = []
            for seat in range(start, start + columns):
                task = tasks[seat] if seat < len(tasks) else None
                title = "Свободно"
                detail = timer = ""
                if task:
                    title = ROLES.get(task["action"], "Исполнитель")
                    detail = task["public_activity"]
                    timer = f"{task['elapsed_seconds']} с"
                    if task["question"] != "*":
                        title = task["question"] + " · " + title
                cell = width // columns
                pad = " " * ((cell - 26) // 2)
                art = [
                    pad + row + " " * (cell - 26 - len(pad))
                    for row in person(seat, tick, bool(task))
                ]
                accent = ACCENTS[seat % len(ACCENTS)] if task else 244
                group.append(
                    [
                        ink(fit(title, cell), accent),
                        *art,
                        fit(detail, cell),
                        ink(fit(timer, cell), accent),
                    ]
                )
            lines.append("")
            lines.extend("".join(cells) for cells in zip(*group, strict=True))
    if pending:
        lines.append("Нужен путь к SSH-ключу. Продолжи дело в GigaCode."[:width])
    elif state.get("report"):
        report = state["report"]
        if len(report) > width - 8:
            report = "…" + report[-(width - 9) :]
        lines.append("Отчёт · " + report)
    elif state["state"] == "прервано":
        lines.append(("Продолжить · investigate resume " + state["case"])[:width])
    if color:
        lines.append(ink("Ctrl+C  закрыть офис"[:width], 245))
    return "\n".join(lines[: max(1, height - 1)])


def demo(bridge, tick):
    stages = [
        ("Разбор жалобы", ["split"]),
        ("Проверки по источникам", ["graph", "data", "logs"]),
        ("Проверка гипотез", ["code", "test_engineer", "speculator"]),
        ("Сверка доказательств", ["devil", "review"]),
        ("Итоговый отчёт", ["writer"]),
    ]
    stage, roles = stages[tick // 24 % len(stages)]
    if tick % 24 == 0:
        for aid in list(bridge.reserved):
            bridge.finish(aid, False)
        for i, kind in enumerate(roles):
            bridge.start(f"demo{tick}-{i}", "Q1", kind, {})
    return {
        "case": "Демо",
        "stage": stage,
        "state": "работает",
        "active": [
            {
                "action": kind,
                "public_activity": activity("*", kind, {}),
                "question": "Q1",
                "elapsed_seconds": tick % 24 // 4,
            }
            for kind in roles
        ],
    }


def web_command():
    exe = shutil.which("pixel-agents")
    if exe:
        return [exe, "--no-terminal"]
    npx = shutil.which("npx")
    if not npx:
        raise ValueError(
            "Для веб-офиса нужен Node.js 20+ с npx. Для терминала запусти investigate office"
        )
    return [npx, "--yes", "pixel-agents@1.6.0", "--no-terminal"]


def launch_web():
    print(
        "Pixel Agents · включи Settings → Watch All Sessions для внешних сессий GigaCode.",
        flush=True,
    )
    command = web_command()
    os.execv(command[0], command)


def display_office(home, args, latest):
    if args.case_id and (args.web or args.demo):
        raise ValueError("Укажите ID только для просмотра расследования в терминале")
    if args.web:
        launch_web()
    if args.case_id and not ID.fullmatch(args.case_id):
        raise ValueError("Неверный ID дела")
    interactive = sys.stdout.isatty() and not args.once
    color = interactive and os.environ.get("TERM") != "dumb" and not os.environ.get("NO_COLOR")
    bridge = PixelAgents("demo-" + str(os.getpid())) if args.demo else None
    c = None
    tick = 0
    try:
        if interactive:
            print("\033[?1049h\033[?25l", end="")
        while True:
            if bridge:
                state = demo(bridge, tick)
            else:
                if tick % 8 == 0:
                    try:
                        selected = args.case_id or latest(home)
                    except ValueError:
                        if not interactive:
                            raise
                        selected = None
                    if selected and (not c or selected != c.path.name):
                        if c:
                            c.db.close()
                        c = Case(case_path(home, selected))
                if c:
                    state = snapshot(c)
                else:
                    state = {
                        "case": "Офис",
                        "state": "Ожидаю расследование",
                        "stage": "Запусти /investigate в GigaCode",
                        "active": [],
                    }
            width, height = shutil.get_terminal_size()
            view = frame(state, tick, width, height, color)
            if interactive:
                view = "\033[H" + view.replace("\n", "\033[K\n") + "\033[K\033[J"
            print(view, end="" if interactive else "\n", flush=True)
            if not interactive:
                return 0
            time.sleep(0.25)
            tick += 1
    except KeyboardInterrupt:
        return 0
    finally:
        if interactive:
            print("\033[?25h\033[?1049l", end="", flush=True)
        if bridge:
            bridge.close()
        if c:
            c.db.close()
