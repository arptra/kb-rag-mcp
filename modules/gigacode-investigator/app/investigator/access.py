"""Use key paths only for the Git transport. A case can pause before the first remote clone."""

import os
import re
import shlex
from pathlib import Path
from urllib.parse import urlsplit

from .discovery import remote_url

WAITING = "нужен SSH-ключ"


def key_path(raw):
    if not raw:
        return None
    if "\n" in raw or "PRIVATE KEY" in raw or len(raw) > 2048:
        raise ValueError("Нужен путь к файлу SSH-ключа")
    path = Path(raw).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.R_OK) or path.suffix == ".pub":
        raise ValueError("Проверьте путь к доступному приватному SSH-ключу")
    return str(path)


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
