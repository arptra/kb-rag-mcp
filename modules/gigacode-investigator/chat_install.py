"""Install only the named project hooks. Never copy project settings to the CLI backup."""

import json
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

HOOKS = {
    "UserPromptSubmit": "gigacode-investigator-chat",
    "PreToolUse": "gigacode-investigator-chat-tools",
    "Stop": "gigacode-investigator-chat-stop",
}


def _safe_path(path):
    path = Path(path)
    if (
        ".." in path.parts
        or str(path).startswith(("~", "//"))
        or not str(path).isprintable()
        or set(str(path)) & set("$`{}\\;|&<>")
    ):
        raise ValueError(f"Недопустимый путь для подключения чата: {path!s}")
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink() and not (
            str(part) in ("/var", "/tmp") and str(part.resolve()) == "/private" + str(part)
        ):
            raise ValueError(f"Символьная ссылка в пути подключения чата: {part}")
    return path.resolve()


def _user_profile(root):
    override = os.environ.get("GIGACODE_HOME")
    return root in (Path("/"), Path.home().resolve()) or (
        override and root / ".gigacode" == Path(override).expanduser().resolve()
    )


def configure(args):
    """Validate opt-in before the normal installer resolves paths or writes files."""
    project = getattr(args, "chat_project", None)
    if project is None:
        return
    if args.cli_only:
        raise ValueError("--chat-project несовместим с --cli-only")
    project = _safe_path(project)
    if not project.is_dir() or _user_profile(project) or project.stat().st_mode & stat.S_IWOTH:
        raise ValueError(
            "--chat-project требует существующую папку проекта, отдельно от профиля пользователя"
        )
    _safe_path(project / ".gigacode/settings.json")
    args.chat_project = project
    args.commands_dir = _safe_path(args.commands_dir or project / ".gigacode/commands")
    if args.bin_dir:
        args.bin_dir = _safe_path(args.bin_dir)
    for folder in (project / ".gigacode", args.commands_dir, args.bin_dir):
        if (
            folder
            and folder.exists()
            and (not folder.is_dir() or folder.stat().st_mode & stat.S_IWOTH)
        ):
            raise ValueError(f"Недоступный или открытый для общей записи каталог: {folder}")


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Повторяющийся ключ в настройках")
    return result


def _snapshot(path):
    _safe_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Ожидается обычный файл settings.json без ссылок")
        return stream.read(), stat.S_IMODE(info.st_mode)


def _write(path, data, mode):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".hook-") as work:
        staged = Path(work) / path.name
        staged.write_bytes(data)
        staged.chmod(mode)
        os.replace(staged, path)


@dataclass
class ProjectHooks:
    path: Path
    original: tuple
    data: bytes

    @property
    def changed(self):
        return self.original != (self.data, 0o600)

    def apply(self):
        if _snapshot(self.path) != self.original:
            raise ValueError("Настройки проекта изменились во время установки")
        if self.changed:
            _write(self.path, self.data, 0o600)

    def verify(self):
        if _snapshot(self.path) != (self.data, 0o600):
            raise ValueError("Не совпадают настройки хуков проекта")

    def rollback(self):
        if self.changed:
            self.verify()  # Never overwrite concurrent changes made outside the installer.
            data, mode = self.original
            if data is None:
                self.path.unlink()
            else:
                _write(self.path, data, mode)


def _disabled(obj):
    return obj.get("disabled") is True or obj.get("enabled") is False


def _managed(item):
    command = item.get("command")
    if not isinstance(command, str):
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (
        len(args) == 4
        and Path(args[0]).is_absolute()
        and Path(args[0]).name == "investigate"
        and args[1:3] == ["chat-hook", "--project"]
        and Path(args[3]).is_absolute()
    )


def _merge(data, command, explicit):
    if not isinstance(data, dict):
        raise ValueError("settings.json должен содержать объект")
    if data.get("disableAllHooks", False) is not False:
        if explicit:
            raise ValueError("Хуки отключены в настройках проекта (disableAllHooks)")
        return False
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Ожидается объект hooks в settings.json")
    existing = {}
    for event, name in HOOKS.items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Ожидается список hooks.{event}")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"Неверная группа hooks.{event}")
            for item in group["hooks"]:
                if not isinstance(item, dict):
                    raise ValueError(f"Неверное описание хука {event}")
                if item.get("name") != name:
                    continue
                if _disabled(group) or _disabled(item):
                    if explicit:
                        raise ValueError(f"Хук {name} отключён в настройках проекта")
                    return False
                if (
                    event in existing
                    or not _managed(item)
                    or set(group) != {"hooks"}
                    or item.get("type") != "command"
                    or set(item) - {"name", "type", "command", "timeout"}
                ):
                    raise ValueError(
                        f"Конфликт с существующим хуком {name}. Проверьте settings.json"
                    )
                existing[event] = item
    if not explicit and "UserPromptSubmit" not in existing:
        return False
    for event, name in HOOKS.items():
        item = {"type": "command", "name": name, "command": command, "timeout": 15000}
        if event in existing:
            existing[event].update(item)
        else:
            hooks[event].append({"hooks": [item]})
    return True


def plan(args, binary, directory):
    """Explicit opt-in or maintenance of an existing named project hook."""
    project = getattr(args, "chat_project", None)
    explicit = project is not None
    if not explicit:
        if directory is None:
            return None
        project = (
            directory.parent.parent
            if directory.name == "commands" and directory.parent.name == ".gigacode"
            else Path.cwd()
        )
        if _user_profile(project):
            # A global slash command may also be used from an opted-in project.
            project = Path.cwd()
        if _user_profile(project):
            return None
    path = project / ".gigacode/settings.json"
    if not explicit and not path.is_file():
        return None
    original = _snapshot(path)
    raw = original[0]
    if not explicit and HOOKS["UserPromptSubmit"].encode() not in (raw or b""):
        return None
    try:
        data = {} if raw is None else json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
        before = json.dumps(data, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError(
            "Проверьте JSON в настройках проекта. Нужен UTF-8 без повторов ключей"
        ) from None
    binary = _safe_path(binary)
    project = _safe_path(project)
    if project.stat().st_mode & stat.S_IWOTH or (
        path.parent.exists() and path.parent.stat().st_mode & stat.S_IWOTH
    ):
        raise ValueError("Каталог проекта или его настройки открыты для общей записи")
    command = shlex.join([str(binary), "chat-hook", "--project", str(project)])
    if not _merge(data, command, explicit):
        return None
    if json.dumps(data, allow_nan=False) != before:
        raw = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    return ProjectHooks(path, original, raw)
