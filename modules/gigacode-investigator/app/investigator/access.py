"""Use key paths only for the Git transport. A case can pause before the first remote clone."""

import json
import os
import re
import shlex
import stat
from pathlib import Path
from urllib.parse import urlsplit

from .common import digest, write
from .discovery import remote_url

WAITING = "нужен SSH-ключ"


def key_path(raw):
    if not raw:
        return None
    if any(ord(c) < 32 for c in raw) or "PRIVATE KEY" in raw or len(raw) > 2048:
        raise ValueError("Нужен путь к файлу SSH-ключа")
    try:
        path = Path(raw).expanduser().resolve()
        if path.is_file() and os.access(path, os.R_OK) and path.suffix != ".pub":
            return str(path)
    except (OSError, RuntimeError):
        pass
    raise ValueError("Проверьте путь к доступному приватному SSH-ключу")


def ssh_url(url, base=None):
    if url.startswith(("git@", "ssh://")):
        return url
    p = urlsplit(url)
    if p.scheme != "https":
        return None
    path = p.path.strip("/")
    if path.startswith("scm/"):
        path = path[4:]
        base = base or f"ssh://git@{p.hostname}:7999"
    elif p.hostname == "bitbucket.org":
        base = base or "ssh://git@bitbucket.org"
    if not base or not re.fullmatch(r"[\w.-]+/[\w.-]+", path) or ".." in path.split("/"):
        return None
    address = base.rstrip("/") + "/" + path
    if not address.startswith("ssh://") or not remote_url(address):
        raise ValueError("Проверьте SSH-адрес Bitbucket в ssh_base")
    return address


def git_env(key=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if key:
        env["GIT_SSH_COMMAND"] = shlex.join(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-i",
                key,
            ]
        )
    return env


def _key_directory(home, create=False):
    # Keep key references outside case journals, including exported investigations and memory.
    folder = home.parent / ("." + home.name + "-ssh")
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Каталог ссылок SSH должен принадлежать пользователю и иметь права 0700")
    return folder


def _key_file(home, cfg, address, create=False):
    if (
        os.getenv("INVESTIGATE_SSH_CACHE", "1").lower() not in ("1", "true", "yes", "on")
        or cfg.get("ssh_cache", True) is not True
        or not remote_url(address)
    ):
        return None
    if address.startswith("git@"):
        address = "ssh://" + address.replace(":", "/", 1)
    target = urlsplit(address)
    if target.scheme != "ssh" or not target.hostname:
        return None
    profiles = sorted(
        (name, source.get("settings"), source.get("server"))
        for name, source in cfg["sources"].items()
        if source.get("kind") == "mcp"
    )
    scope = [
        cfg.get("ssh_profile"),
        cfg.get("harness"),
        profiles,
        target.username,
        target.hostname,
        target.port,
    ]
    return _key_directory(home, create) / (digest(scope) + ".json")


def _reference(key):
    # Reject replaced files and symlinks. No key material is read, copied or hashed.
    path = Path(key_path(key))
    info = path.stat()
    if (
        str(path) != key
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
        or not stat.S_ISREG(info.st_mode)
    ):
        raise ValueError("Небезопасный путь к ключу")
    return {"path": key, "file": [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]}


def _read_reference(file):
    info = file.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_size > 16384
    ):
        raise ValueError("Небезопасная ссылка на ключ")
    ref = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
        raise ValueError("Повреждённая ссылка на ключ")
    return ref


def remembered_key(home, cfg, address):
    try:
        file = _key_file(home, cfg, address)
        if file:
            ref = _read_reference(file)
            if ref == _reference(ref["path"]):
                return ref["path"]
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def _home(c):
    folder = c.path.parent
    return folder.parent if folder.name == ".verifications" else folder


def transport_key(c, address):
    """An explicit selection takes precedence. Never copy a cached key to the case."""
    return c.ssh_key or remembered_key(_home(c), c.get("config"), address)


def update_reference(home, cfg, address, key, success):
    try:
        file = _key_file(home, cfg, address, create=success)
        if not file:
            return
        if success:
            write(file, json.dumps(_reference(key), ensure_ascii=False))
        elif _read_reference(file)["path"] == key:
            file.unlink()
    except (OSError, ValueError, TypeError, RuntimeError):
        # A cache failure must not invalidate an authenticated checkout or log a key path.
        pass


def record_key(c, address, key, success):
    if not success or key == c.ssh_key:
        update_reference(_home(c), c.get("config"), address, key, success)


def forget_keys(home):
    try:
        folder = _key_directory(home)
    except FileNotFoundError:
        return 0
    count = 0
    for file in folder.iterdir():
        if re.fullmatch(r"[a-f0-9]{64}\.json", file.name):
            file.unlink()
            count += 1
    return count
