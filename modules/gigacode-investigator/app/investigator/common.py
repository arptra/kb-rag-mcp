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
    # Never persist one-time login links, including stderr embedded in a CLI error.
    value = re.sub(
        r"(?i)https?://[^/\s]+/(?:services/gigacode/add-account|oauth2?/authorize|device/login)\?[^\s]+",
        "[ссылка входа скрыта]",
        value,
    )
    value = re.sub(r"(?i)\bBearer\s+[^\s,\"';]+", "Bearer [скрыто]", value)
    value = SECRET.sub(r"\1[скрыто]", value)
    value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1", value)
    value = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
        "[закрытый ключ]",
        value,
    )
    return "".join(c for c in value if c >= " " or c in "\n\t")


_SENSITIVE_KEY = re.compile(r"(?:password|passwd|secret|token|api[_-]?key|authorization)$", re.I)
_SCHEMA_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}


def clean_json(text, *, embedded=True):
    """Redact MCP values before serializing. Never run a password regex over JSON syntax."""
    if not text.lstrip().startswith(("{", "[")):
        return clean(text)

    def scrub(value, properties=False):
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            # MCP text blocks can themselves carry a serialized schema or document.
            return clean_json(value, embedded=False) if embedded else clean(value)
        if not isinstance(value, dict):
            return value
        obj = {}
        for name, item in value.items():
            if _SENSITIVE_KEY.search(name):
                if properties and isinstance(item, dict):
                    # Retain only the field's structural type, never a default, example or enum.
                    kind = item.get("type")
                    obj[name] = (
                        {"type": kind} if isinstance(kind, str) and kind in _SCHEMA_TYPES else {}
                    )
                else:
                    obj[name] = "[скрыто]"
            else:
                obj[clean(name)] = scrub(item, name == "properties")
        return obj

    try:
        return json.dumps(scrub(json.loads(text)), ensure_ascii=False)
    except (ValueError, RecursionError):
        return clean(text)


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


def profile_root(file):
    parent = file.parent
    return parent.parent if parent.name in {".gigacode", ".qwen"} else parent


def mcp_profile(file):
    """Load an authorized profile, never searching parent directories or cloned repositories."""
    doc = json.loads(file.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict) or (
        doc.get("mcp") is not None and not isinstance(doc["mcp"], dict)
    ):
        raise ValueError(f"Некорректный профиль MCP: {file}")
    section = doc.get("mcp") or {}
    servers = {}
    for obj, key in (
        (doc, "mcpServers"),
        (section, "servers"),
        (section, "mcpServers"),
        (doc, "mcp_servers"),
    ):
        values = obj.get(key)
        if values is None:
            continue
        if not isinstance(values, dict) or servers.keys() & values.keys():
            raise ValueError(f"Некорректный или неоднозначный список MCP: {file}")
        servers.update(values)
    scopes = []
    for obj, allowed, excluded in (
        (section, "allowed", "excluded"),
        (doc, "allowedMcpServers", "excludedMcpServers"),
    ):
        allow = obj.get(allowed)
        deny = obj.get(excluded, [])
        if (allow is not None and not strings(allow)) or not strings(deny):
            raise ValueError(f"Некорректные ограничения серверов MCP: {file}")
        scopes.append((allow, deny))
    return servers, scopes


def mcp_allowed(name, scopes):
    return all(
        (allow is None or any(fnmatch.fnmatchcase(name, pattern) for pattern in allow))
        and not any(fnmatch.fnmatchcase(name, pattern) for pattern in deny)
        for allow, deny in scopes
    )


def mcp_enabled(server):
    return (
        isinstance(server, dict)
        and not server.get("disabled")
        and server.get("enabled", True) is True
    )


def _executable(command, base):
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Укажите исполняемый файл")
    # Keep symlinks, in particular virtual environment Python interpreters.
    return str(base / Path(command).expanduser()) if "/" in command else command


def config(path=None, repo=None):
    path = (path or DEFAULT_CONFIG).expanduser().resolve()
    cfg = read_json(path) if path.is_file() else {}
    if not isinstance(cfg, dict):
        raise ValueError("Конфигурация должна быть JSON-объектом")
    if cfg.setdefault("data_mode", "production") not in ("production", "test"):
        raise ValueError("data_mode должен быть production или test")
    cli = cfg.setdefault("cli", {})
    cli_base = (
        path.parent if cli.get("command") and not os.getenv("INVESTIGATE_CLI") else Path.cwd()
    )
    cli["command"] = (
        os.environ.get("INVESTIGATE_CLI")
        or cli.get("command")
        or os.environ.get("KB_GIGACODE_COMMAND", "gigacode")
    )
    cli["command"] = _executable(cli["command"], cli_base)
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
    launch = Path.cwd()
    root = os.getenv("INVESTIGATE_HARNESS") or cfg.get("harness")
    base = launch if os.getenv("INVESTIGATE_HARNESS") else path.parent
    harness = (base / Path(root).expanduser()).resolve() if root else launch
    if not harness.is_dir():
        raise ValueError(f"Каталог harness отсутствует: {harness}")
    settings = cfg.get("mcp_settings") or os.getenv("INVESTIGATE_MCP_SETTINGS")
    if settings:
        base = path.parent if cfg.get("mcp_settings") else launch
        file = (base / Path(settings).expanduser()).resolve()
        if not file.is_file():
            raise ValueError(f"Файл mcp_settings отсутствует: {file}")
        if not root:
            harness = profile_root(file)
        candidates = [file]
    else:

        def user_home(variable, default):
            return Path(os.getenv(variable) or Path.home() / default).expanduser()

        candidates = [
            user_home("QWEN_HOME", ".qwen") / "settings.json",
            user_home("GIGACODE_HOME", ".gigacode") / "settings.json",
            harness / ".mcp.json",
            harness / ".qwen/settings.json",
            harness / ".gigacode/settings.json",
        ]
    cfg["harness"] = str(harness)
    connections = {}
    scopes = []
    profiles = []
    for entry in candidates:
        file = entry.resolve()
        if not file.is_file():
            continue
        if not settings and entry in candidates[2:] and not file.is_relative_to(harness):
            raise ValueError("Профиль MCP за пределами harness задайте явно в mcp_settings")
        servers, limits = mcp_profile(file)
        profiles.append(str(file))
        scopes.extend(limits)
        for name, server in servers.items():
            connections[name] = (file, server)
    for name, (file, server) in connections.items():
        alias = name if ID.fullmatch(name) else "mcp-" + digest(name)[:12]
        if alias in sources:
            continue
        if not mcp_allowed(name, scopes):
            cfg.setdefault("unmapped", {})[alias] = "отключён правилами mcp.allowed/excluded"
            continue
        if not mcp_enabled(server):
            cfg.setdefault("unmapped", {})[alias] = "выключен или некорректен в профиле MCP"
            continue
        sources[alias] = {
            "kind": "mcp",
            "settings": str(file),
            "server": name,
            "harness": str(harness),
            "mcp_profiles": profiles,
        }
    from .provenance import validate_source

    policies = cfg.get("mcp_policies", {})
    if not isinstance(policies, dict):
        raise ValueError("mcp_policies должен быть словарём")
    for alias, policy in policies.items():
        if not isinstance(policy, dict) or set(policy) - {
            "tool_origins",
            "origin",
            "service",
            "history_fields",
            "tool_outputs",
            "auto_reads",
            "history_tools",
        }:
            raise ValueError("Неверные поля в mcp_policies")
        if (
            alias in sources
            and isinstance(sources[alias], dict)
            and sources[alias].get("kind") == "mcp"
        ):
            sources[alias].update(policy)
    for name, s in sources.items():
        if not ID.fullmatch(name) or not isinstance(s, dict) or s.get("kind") not in KINDS:
            raise ValueError(f"Неверное имя или тип источника: {name}")
        if "attachment" in s:
            raise ValueError("Маркер attachment зарезервирован для файлов --evidence")
        validate_source(name, s)
        outputs = s.get("tool_outputs", {})
        if (
            not isinstance(outputs, dict)
            or any(not strings(v) for v in outputs.values())
            or not strings(s.get("history_tools", []))
            or not isinstance(s.get("auto_reads", True), bool)
        ):
            raise ValueError(f"{name}: неверное описание инструментов чтения")
        for key in ("path", "settings", "version_file", "harness"):
            if key in s:
                s[key] = str((path.parent / Path(s[key]).expanduser()).resolve())
        if s["kind"] == "mcp":
            if "python" in s:
                s["python"] = _executable(s["python"], path.parent)
            if "settings" in s:
                s.setdefault("harness", str(harness if root else profile_root(Path(s["settings"]))))
                s.setdefault("mcp_profiles", profiles)
        if s["kind"] == "mcp" and s.get("tool") == "kb_search":
            s.setdefault("read_tool", "kb_get_document")
            s.setdefault("read_arguments", {})
        if s["kind"] == "git":
            if "contour" in s and (
                not isinstance(s["contour"], str)
                or not s["contour"].strip()
                or len(s["contour"]) > 120
            ):
                raise ValueError(f"{name}: укажите короткое имя контура")
            if "legacy_text_extensions" in s:
                from .legacy_text import SAFE_SUFFIX

                exts = s["legacy_text_extensions"]
                if not strings(exts) or any(not SAFE_SUFFIX.fullmatch(x) for x in exts):
                    raise ValueError("legacy_text_extensions требует список расширений вида .plx")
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
    if not isinstance(cfg.get("full_code", False), bool):
        raise ValueError("full_code требует true или false")
    for k in ("speculation", "memory", "active_experiments"):
        if not isinstance(cfg.setdefault(k, True), bool):
            raise ValueError(f"{k}: требуется true или false")
    cfg["_check_origin"] = "профиль" if "checks_per_question" in cfg else "по умолчанию"
    for k, default, maximum in (
        ("rounds", 18, 40),
        ("workers", 3, 32),
        ("clone_timeout", cfg.get("timeout", 900), 86400),
        ("timeout", 90, 3600),
        ("case_seconds", 2400, 86400),
        ("case_calls", 4096, 50000),
        ("case_input_bytes", 134217728, 1073741824),
        ("checks_per_question", 48, 100),
    ):
        v = cfg.setdefault(k, default)
        if type(v) is not int or not 1 <= v <= maximum:
            raise ValueError(f"{k}: допустимый диапазон 1..{maximum}")
    if cfg.setdefault("planner", "cost") not in ("cost", "mcts", "off"):
        raise ValueError("planner должен быть cost, mcts или off")
    for k, default, maximum in (
        ("planner_nodes", 512, 4096),
        ("mcts_iterations", 128, 2048),
        ("join_budget", 8, 80),
        ("joins_per_round", 3, 12),
        ("replay_max_checks", 4, 24),
    ):
        if type(cfg.setdefault(k, default)) is not int or not 0 <= cfg[k] <= maximum:
            raise ValueError(f"{k}: допустимый диапазон 0..{maximum}")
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


def proc(argv, cwd, stdin="", timeout=90, env=None, cap=LIMIT, *, json_stdout=False):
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
        (clean_json if json_stdout and n == 0 else clean)(bytes(v[:cap]).decode(errors="replace"))
        + ("\n[вывод усечён]" if len(v) > cap else "")
        for n, v in enumerate(output)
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
