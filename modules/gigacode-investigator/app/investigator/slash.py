"""Bound GigaCode commands. Dispatch literal input to a fixed set of operations."""

import os
import subprocess
import sys
from pathlib import Path

from .common import ID
from .store import MODULE


def update(args, text):
    if not args.commands_dir or not args.source:
        raise ValueError("Запустите /investigate-update из установленной команды GigaCode")
    check = text == "check" or text.startswith("check ")
    if check:
        text = text[5:].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    root = Path(text).expanduser().resolve() if text else args.source
    if (root / "modules/gigacode-investigator").is_dir():
        root = root / "modules/gigacode-investigator"
    marker = root / "app/INVESTIGATOR-ID"
    if (
        not marker.is_file()
        or marker.read_text().strip() != "gigacode-investigator"
        or not (root / "update.py").is_file()
        or not (root / "commands/investigate-update.md").is_file()
    ):
        raise ValueError("Укажите свежую папку модуля через /investigate-update ПУТЬ")
    print("Папка обновления:", root, flush=True)
    command = [
        sys.executable,
        "-B",
        str(root / "update.py"),
        "--commands-dir",
        str(args.commands_dir),
        "--bin-dir",
        str(Path(MODULE).parent),
        "--check" if check else "--smoke",
    ]
    result = subprocess.run(command)
    if check and result.returncode == 1:
        print("Проверка без изменений. Для обновления вызовите /investigate-update с тем же путём.")
        return 0
    return result.returncode


def dispatch(home, args):
    text = " ".join(args.arguments).strip()
    if args.name == "investigate-update":
        return update(args, text)
    if args.name in {"office", "office-demo"}:
        from .managed_office import control

        os.environ.pop("INVESTIGATE_SSH_KEY", None)
        return control(home, args.name, text)
    if args.name == "investigate-status":
        if text and not ID.fullmatch(text):
            raise ValueError("Допустим один ID дела или /investigate-status без аргументов")
        action = ["metrics"] if text == "metrics" else ["status"] + ([text] if text else [])
    elif args.name == "investigate-verify":
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
            text = text[1:-1]
        action = ["verify", "--background"]
        if Path(text).suffix.lower() in {".txt", ".md", ".html"}:
            action += ["--file", text]
        elif text:
            if not ID.fullmatch(text):
                raise ValueError(
                    "Используйте /investigate-verify, ID дела или путь к файлу .md, .txt, .html"
                )
            action.append(text)
    elif args.name == "investigate-report":
        if text and not ID.fullmatch(text):
            raise ValueError("Используйте /investigate-report или /investigate-report ID")
        action = ["report"] + ([text] if text else [])
    elif args.name == "investigate-feedback":
        parts = text.split(maxsplit=2)
        if len(parts) != 3 or not ID.fullmatch(parts[0]):
            raise ValueError("Используйте /investigate-feedback latest Q1 подсказка")
        action = ["feedback", "--", *parts]
    elif args.name == "investigate-memory":
        if text not in ("", "rebuild"):
            raise ValueError("Используйте /investigate-memory или /investigate-memory rebuild")
        action = ["memory"] + (["--rebuild"] if text else [])
    else:
        raise ValueError("Неизвестная команда GigaCode")
    command = [sys.executable, MODULE, "--home", str(home)]
    if args.config:
        command += ["--config", str(args.config)]
    return subprocess.run(command + action).returncode
