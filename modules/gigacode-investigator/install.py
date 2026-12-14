"""Install offline as one zipapp, independent of the source checkout."""

import argparse
import os
import shlex
import sys
import tempfile
import zipapp
import zipfile
from pathlib import Path

MARKER = "gigacode-investigator"
ROOT = Path(__file__).resolve().parent


def command_text(dest):
    template = (ROOT / "investigate.md").read_text(encoding="utf-8")
    return template.replace("INVESTIGATE_BINARY", shlex.quote(str(dest)))


def build(file):
    zipapp.create_archive(
        ROOT / "app",
        file,
        interpreter=sys.executable,
        filter=lambda p: "__pycache__" not in p.parts and p.suffix != ".pyc",
    )
    file.chmod(0o755)


def install():
    p = argparse.ArgumentParser(
        description="Установить команду investigate для текущего пользователя"
    )
    p.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
    p.add_argument("--commands-dir", type=Path, help="каталог Markdown-команд совместимого CLI")
    args = p.parse_args()
    if sys.version_info < (3, 11) or os.name != "posix":
        p.error("Требуются Python 3.11+ и Linux или macOS")
    dest = args.bin_dir.expanduser().resolve() / "investigate"
    if dest.exists():
        try:
            with zipfile.ZipFile(dest) as z:
                if z.read("INVESTIGATOR-ID").decode().strip() != MARKER:
                    raise ValueError
        except (ValueError, KeyError, zipfile.BadZipFile):
            p.error(f"Имя занято другой программой: {dest}")
    if not args.commands_dir:
        if os.environ.get("INVESTIGATE_COMMANDS_DIR"):
            args.commands_dir = Path(os.environ["INVESTIGATE_COMMANDS_DIR"])
        elif (Path.home() / ".gigacode/commands").is_dir():
            args.commands_dir = Path.home() / ".gigacode/commands"
        elif (
            Path(
                os.environ.get("INVESTIGATE_CLI", os.environ.get("KB_GIGACODE_COMMAND", "gigacode"))
            ).name
            == "qwen"
        ):
            args.commands_dir = (
                Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen")) / "commands"
            )
    if args.commands_dir:
        command = args.commands_dir.expanduser().resolve() / "investigate.md"
        if command.exists() and "<!-- gigacode-investigator -->" not in command.read_text():
            p.error(f"Имя команды уже занято: {command}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        file = Path(temp) / "investigate"
        build(file)
        os.replace(file, dest)
    if args.commands_dir:
        command.parent.mkdir(parents=True, exist_ok=True)
        text = command_text(dest)
        with tempfile.NamedTemporaryFile(dir=command.parent, mode="w", delete=False) as out:
            out.write(text)
        os.replace(out.name, command)
        print("Slash-команда:", command)
    print("Установлен:", dest)
    print("Диагностика:", shlex.quote(str(dest)), "doctor")
    if str(dest.parent) not in os.get_exec_path():
        print("Для вызова investigate по имени добавьте каталог в PATH:")
        print("export PATH=" + shlex.quote(str(dest.parent)) + ':"$PATH"')


if __name__ == "__main__":
    install()
