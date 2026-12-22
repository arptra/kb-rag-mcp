"""Portable configuration, output limits, and supervised child processes."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

VERSION = "1.0"
BASE_ARGS = ["--output-format", "text", "--max-tool-calls", "0", "--max-session-turns", "1"]
CASE_HOME = Path(
    os.environ.get("INVESTIGATE_HOME", Path.home() / ".local/state/gigacode-investigator")
)
DEFAULT_CONFIG = Path(
    os.environ.get("INVESTIGATE_CONFIG", Path.home() / ".config/gigacode-investigator/config.json")
)
LIMIT = 48_000
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
SECRET = re.compile(
    r"(?i)((?:bearer\s+|(?:password|passwd|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?))[^\s,;\"']+"
)
KINDS = {"files", "git", "history_files", "lookup", "kb_http", "graph_http", "mcp"}


def clean(value):
    value = re.sub(r"(?i)\bBearer\s+[^\s,\"';]+", "Bearer [скрыто]", value)
    value = SECRET.sub(r"\1[скрыто]", value)
    value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1", value)
    value = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
        "[закрытый ключ]",
        value,
    )
    return "".join(c for c in value if c >= " " or c in "\n\t")


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def strings(value):
    return isinstance(value, list) and all(
        isinstance(s, str) and s and "\0" not in s for s in value
    )


def config(path=None, repo=None):
    path = (path or DEFAULT_CONFIG).expanduser().resolve()
    cfg = read_json(path) if path.is_file() else {}
    if not isinstance(cfg, dict):
        raise ValueError("Конфигурация должна быть JSON-объектом")
    cli = cfg.setdefault("cli", {})
    cli["command"] = (
        os.environ.get("INVESTIGATE_CLI")
        or cli.get("command")
        or os.environ.get("KB_GIGACODE_COMMAND", "gigacode")
    )
    cli.setdefault("args", BASE_ARGS.copy())
    if not strings(cli["args"]):
        raise ValueError("cli.args должен быть массивом аргументов")
    for flag in cli["args"]:
        if flag.split("=")[0] in {
            "--resume",
            "--continue",
            "-r",
            "-c",
            "-i",
            "--prompt-interactive",
        }:
            raise ValueError("Исполнителю нужна новая неинтерактивная сессия")
    sources = cfg.setdefault("sources", {})
    if not isinstance(sources, dict):
        raise ValueError("sources должен быть объектом с именованными источниками")
    if repo:
        sources["workspace"] = {"kind": "git", "url": str(Path(repo).expanduser().resolve())}
    # Load connections from the launching harness once. Discovered checkouts are never profiles.
    settings = cfg.get("mcp_settings") or os.environ.get("INVESTIGATE_MCP_SETTINGS")
    harness = Path.cwd()
    giga_home = Path(os.environ.get("GIGACODE_HOME", Path.home() / ".gigacode"))
    qwen_home = Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen"))
    candidates = (
        [path.parent / Path(settings).expanduser()]
        if settings
        else [
            qwen_home / "settings.json",
            giga_home / "settings.json",
            harness / ".mcp.json",
            harness / ".qwen/settings.json",
            harness / ".gigacode/settings.json",
        ]
    )
    connections = {}
    scopes = []
    for entry in candidates:
        file = entry.resolve()
        if not file.is_file():
            if settings:
                raise ValueError(f"Файл mcp_settings отсутствует: {file}")
            continue
        doc = read_json(file)
        scopes.append(doc.get("mcp", {}))
        for name, server in doc.get("mcpServers", {}).items():
            if isinstance(server, dict):
                connections[name] = (file, server)
    for name, (file, server) in connections.items():
        alias = name if ID.fullmatch(name) else "mcp-" + digest(name)[:12]
        if alias in sources:
            continue
        if any(
            (
                scope.get("allowed") is not None
                and not any(fnmatch.fnmatchcase(name, pat) for pat in scope["allowed"])
            )
            or any(fnmatch.fnmatchcase(name, pat) for pat in scope.get("excluded", []))
            for scope in scopes
        ):
            cfg.setdefault("unmapped", {})[alias] = "отключён правилами mcp.allowed/excluded"
            continue
        if server.get("disabled"):
            cfg.setdefault("unmapped", {})[alias] = "выключен в профиле MCP"
            continue
        sources[alias] = {
            "kind": "mcp",
            "settings": str(file),
            "server": name,
            "harness": str(harness),
        }
    for name, s in sources.items():
        if not ID.fullmatch(name) or not isinstance(s, dict) or s.get("kind") not in KINDS:
            raise ValueError(f"Неверное имя или тип источника: {name}")
        for key in ("path", "settings", "version_file"):
            if key in s:
                s[key] = str((path.parent / Path(s[key]).expanduser()).resolve())
        if s["kind"] == "mcp" and s.get("tool") == "kb_search":
            s.setdefault("read_tool", "kb_get_document")
            s.setdefault("read_arguments", {"max_tokens": 1500})
        if s["kind"] == "git":
            if "contour" in s and (
                not isinstance(s["contour"], str)
                or not s["contour"].strip()
                or len(s["contour"]) > 120
            ):
                raise ValueError(f"{name}: укажите короткое имя контура")
            url = s["url"]
            if "://" not in url and not re.match(r"[^/]+@[^:]+:", url):
                s["url"] = str((path.parent / Path(url).expanduser()).resolve())
            if re.search(r"://[^/@]+:[^/@]+@", url):
                raise ValueError("Используйте Git credential helper вместо пароля в URL")
        if "test_image" in s and not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]*", s["test_image"]
        ):
            raise ValueError("Укажите допустимое имя локального test_image")
        for argv in s.get("checks", {}).values():
            if not strings(argv) or not argv:
                raise ValueError(f"{name}: ожидается массив аргументов проверки")
        if s["kind"] == "lookup" and not (strings(s.get("argv")) and s["argv"]):
            raise ValueError(f"{name}: требуется argv адаптера чтения")
        if s.get("role", "") == "history" and s["kind"] not in {"lookup", "history_files", "mcp"}:
            raise ValueError("Исторический источник должен читать записи операции")
    if cfg.get("test_image") is not None and (
        not isinstance(cfg["test_image"], str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]*", cfg["test_image"])
    ):
        raise ValueError("Нужно имя локального test_image для найденных репозиториев")
    if "ssh_base" in cfg and not isinstance(cfg["ssh_base"], str):
        raise ValueError("ssh_base должен быть адресом SSH Bitbucket")
    for k in ("speculation", "memory", "active_experiments"):
        if not isinstance(cfg.setdefault(k, True), bool):
            raise ValueError(f"{k}: требуется true или false")
    for k, default, maximum in (
        ("rounds", 12, 40),
        ("workers", 3, 32),
        ("timeout", 90, 3600),
        ("case_seconds", 1200, 86400),
        ("checks_per_question", 24, 100),
    ):
        v = cfg.setdefault(k, default)
        if type(v) is not int or not 1 <= v <= maximum:
            raise ValueError(f"{k}: допустимый диапазон 1..{maximum}")
    attempts = cfg.setdefault("experiment_passes", 2)
    if type(attempts) is not int or not 0 <= attempts <= 4:
        raise ValueError("experiment_passes должен быть от 0 до 4")
    if cfg.setdefault("solver_backend", "auto") not in ("auto", "python", "z3"):
        raise ValueError("solver_backend должен быть auto, python или z3")
    for key, default, maximum in (
        ("solver_max_nodes", 65536, 1_000_000),
        ("solver_timeout_ms", 1500, 60000),
    ):
        value = cfg.setdefault(key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{key} должен быть от 1 до {maximum}")
    return cfg


def proc(argv, cwd, stdin="", timeout=90, env=None, cap=LIMIT):
    """Drain both pipes without buffering unbounded output; kill the process group on timeout."""
    if timeout <= 0:
        return 124, "", "Бюджет времени исчерпан"
    with tempfile.TemporaryFile() as inp:
        inp.write(stdin.encode())
        inp.seek(0)
        child = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=inp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
        deadline = time.monotonic() + timeout
        output = [bytearray(), bytearray()]
        try:
            with selectors.DefaultSelector() as sel:
                for n, pipe in enumerate((child.stdout, child.stderr)):
                    sel.register(pipe, selectors.EVENT_READ, n)
                while sel.get_map():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    for key, _ in sel.select(left):
                        part = os.read(key.fd, 16384)
                        if part:
                            buf = output[key.data]
                            buf.extend(part[: max(0, cap + 1 - len(buf))])
                        else:
                            sel.unregister(key.fileobj)
                code = child.wait(timeout=max(0, deadline - time.monotonic()))
        except (TimeoutError, subprocess.TimeoutExpired):
            code = 124
        finally:
            # Descendants may still hold the pipes or survive a failed/interrupting caller.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            child.stdout.close()
            child.stderr.close()
    out, err = (
        clean(bytes(v[:cap]).decode(errors="replace"))
        + ("\n[вывод усечён]" if len(v) > cap else "")
        for v in output
    )
    return code, out, err


def cli_info(cfg):
    name = cfg["cli"]["command"]
    binary = shutil.which(name)
    if not binary:
        return {"available": False, "reason": f"Исполняемый файл {name} не найден"}
    with tempfile.TemporaryDirectory() as work:
        code, ver, _ = proc([binary, "--version"], work, timeout=12)
        help_code, help_text, _ = proc([binary, "--help"], work, timeout=12)
    return {
        "available": code == help_code == 0,
        "path": binary,
        "version": ver.strip()[:120],
        "reason": "версия и справка прочитаны"
        if code == help_code == 0
        else "ошибка --version или --help",
        "output_flag": "--output-format" in help_text,
        "flags": [a.split("=", 1)[0] for a in cfg["cli"]["args"] if a.startswith("-")],
    }
