"""Install the offline zipapp and its GigaCode command set."""

import argparse
import os
import re
import shlex
import shutil
import sys
import tempfile
import zipapp
import zipfile
from pathlib import Path

import chat_install

MARKER = "gigacode-investigator"
ROOT = Path(__file__).resolve().parent
COMMANDS = (
    "investigate",
    "office",
    "office-demo",
    "investigate-status",
    "investigate-memory",
    "investigate-feedback",
    "investigate-report",
    "investigate-verify",
    "investigate-update",
)


def default_commands():
    if directory := os.environ.get("INVESTIGATE_COMMANDS_DIR"):
        return Path(directory)
    cli = os.environ.get("INVESTIGATE_CLI") or os.environ.get("KB_GIGACODE_COMMAND", "gigacode")
    profile, folder = (
        ("QWEN_HOME", ".qwen") if Path(cli).name == "qwen" else ("GIGACODE_HOME", ".gigacode")
    )
    return Path(os.environ.get(profile) or Path.home() / folder) / "commands"


def command_files(directory, binary):
    """Validate the complete namespace before any writes, including legacy TOML names."""
    if not directory:
        return {}
    directory = directory.expanduser().resolve()
    values = {
        "INVESTIGATE_BINARY": binary,
        "INVESTIGATE_COMMANDS": directory,
        "INVESTIGATE_SOURCE": ROOT,
    }
    if any(set(str(path)) & set("{}\n\r`") for path in values.values()):
        raise ValueError(
            "Для команд выберите пути без фигурных скобок, перевода строки и обратных кавычек."
        )
    result = {}
    for name in COMMANDS:
        path = directory / (name + ".md")
        if (
            path.is_symlink()
            or path.with_suffix(".toml").exists()
            or (path.exists() and f"<!-- {MARKER} -->" not in path.read_text(encoding="utf-8"))
        ):
            raise ValueError(f"Чужая команда или имя уже занято: {path}")
        template = ROOT if name == "investigate" else ROOT / "commands"
        text = (template / path.name).read_text(encoding="utf-8")
        text = re.sub("|".join(values), lambda match: shlex.quote(str(values[match[0]])), text)
        result[path] = text.encode("utf-8")
    return result


def build(file):
    zipapp.create_archive(
        ROOT / "app",
        file,
        interpreter=sys.executable,
        filter=lambda p: "__pycache__" not in p.parts and p.suffix != ".pyc",
    )
    file.chmod(0o755)


def replace(source, target):
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        shutil.copy2(source, staged)
        os.replace(staged, target)


def apply_files(changes, backup, verify=None, originals=None, *, chat=None):
    """Keep originals for rollback. New commands have no backup and are removed on failure."""
    for target in originals or changes:
        if target.exists():
            shutil.copy2(target, backup / target.name)
    applied = []
    chat_applied = False
    try:
        for target, source in changes.items():
            replace(source, target)
            applied.append(target)
        if chat:
            chat.apply()
            chat_applied = True
        if verify:
            verify()
        if chat:
            chat.verify()
    except (Exception, KeyboardInterrupt):
        try:
            if chat_applied:
                chat.rollback()
        finally:
            for target in reversed(applied):
                old = backup / target.name
                if old.exists():
                    replace(old, target)
                else:
                    target.unlink(missing_ok=True)
        raise


def stage_commands(tmp, files):
    changes = {}
    for path, data in files.items():
        if not path.exists() or path.read_bytes() != data:
            new = tmp / path.name
            new.write_bytes(data)
            new.chmod(0o600)
            changes[path] = new
    return changes


def install():
    p = argparse.ArgumentParser(
        description="Установить команду investigate для текущего пользователя"
    )
    p.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
    p.add_argument("--chat-project", type=Path, help="подключить чат в проекте GigaCode")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--commands-dir", type=Path, help="каталог Markdown-команд совместимого CLI")
    group.add_argument("--cli-only", action="store_true", help="установить только программу")
    args = p.parse_args()
    if sys.version_info < (3, 11) or os.name != "posix":
        p.error("Требуются Python 3.11+ и Linux или macOS")
    try:
        chat_install.configure(args)
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    dest = args.bin_dir.expanduser().resolve() / "investigate"
    if dest.is_symlink():
        p.error(f"Путь программы является символьной ссылкой: {dest}")
    if dest.exists():
        try:
            with zipfile.ZipFile(dest) as z:
                if z.read("INVESTIGATOR-ID").decode().strip() != MARKER:
                    raise ValueError
        except (ValueError, KeyError, zipfile.BadZipFile):
            p.error(f"Имя занято другой программой: {dest}")
    directory = None if args.cli_only else args.commands_dir or default_commands()
    try:
        commands = command_files(directory, dest)
        chat = chat_install.plan(args, dest, directory) if args.chat_project else None
        dest.parent.mkdir(parents=True, exist_ok=True)
        if commands:
            next(iter(commands)).parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            tmp = Path(temp)
            file = tmp / "investigate"
            build(file)
            backup = tmp / "backup"
            backup.mkdir()
            apply_files({dest: file, **stage_commands(tmp, commands)}, backup, chat=chat)
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    for command in commands:
        print(f"/{command.stem} · {command}")
    print("Установлен:", dest)
    if chat:
        print("Подключён чат GigaCode в проекте:", chat.path)
        print("Откройте новую сессию GigaCode в доверенной папке этого проекта.")
    print("Диагностика:", shlex.quote(str(dest)), "doctor")
    if str(dest.parent) not in os.get_exec_path():
        print("Для вызова investigate по имени добавьте каталог в PATH:")
        print("export PATH=" + shlex.quote(str(dest.parent)) + ':"$PATH"')


if __name__ == "__main__":
    install()
