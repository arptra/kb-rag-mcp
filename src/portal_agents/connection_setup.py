"""Handle the admin connection conversation without sending credentials to a model."""

# ruff: noqa: RUF001 -- Russian chat text.
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from langchain_core.tools import ToolException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from corporate_kb.mcp.servers import McpServerDefinition
from portal_agents.artifacts import probe_git, probe_maven, repository_for
from portal_agents.connections import (
    _HEADERS,
    _ID,
    ConnectionChanged,
    Connections,
    Source,
    Token,
    Workspace,
    _check_workspace,
    _endpoint,
    _images,
    source_config,
    validate_token,
)
from portal_agents.tools import discover_read_tool_catalog

Kind = Literal["git", "maven", "mcp", "docker"]
Step = Literal[
    "kind", "url", "id", "username", "secret", "known_hosts", "token", "tools", "image",
    "coordinates", "repository_url", "details",
]
_COMMAND = re.compile(r"^/(?:подключения|подклбчения|connections)(?=\s|$)", re.IGNORECASE)
_KEY_START = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_KEY = re.compile(r"-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY)-----.*?-----END \1-----", re.DOTALL)
_URL = re.compile(r"""(?i)(?:ssh|https?)://[^\s"'<>\x60{},;()]+""")
_SCP = re.compile(r"\b([\w.-]+@[\w.-]+):([\w./-]+)")
_HOST_KEY = re.compile(
    r"(?m)^[ \t]*(?:@cert-authority[ \t]+)?\S+[ \t]+"
    r"(?:ssh-|ecdsa-|sk-)\S+[ \t]+[A-Za-z0-9+/=]+[^\r\n]*",
)
_COORDINATES = re.compile(r"(?<![/@\w.-])([\w.-]+):([\w.+-]+):([\w.+-]+)(?![/\w.+-])")
_TOOL_NAME = re.compile(r"[\w.:-]{1,128}")
_KINDS: dict[str, Kind] = {"git": "git", "ssh": "git", "maven": "maven", "gradle": "maven",
                           "mcp": "mcp", "docker": "docker"}
_IMAGE_REF = re.compile(r"(?:[\w.-]+(?::\d+)?/)*[\w.-]+:[\w.-]+")
_PROFILE = re.compile(
    r"\b(?:профил[ьяе]|общ(?:ий|ие)\s+(?:ключ|токен|доступ|уч[её]тные данные)"
    r"|(?:для|на)\s+(?:вс(?:ех|е|его|есь)\s+(?:реп\w*|хост\w*|сервер\w*)"
    r"|групп\w*\s+(?:реп\w*|проект\w*)|(?:нескольких|разных|многих|тысяч[иа]?|\d+)\s+реп\w*))\b",
    re.IGNORECASE,
)
_DRAFT_FIELDS = {
    "kind", "url", "id", "name", "username", "secret", "known_hosts", "tools", "image",
    "coordinates", "scope", "repository_url",
}
_LABELS = {
    "id": r"id|идентификатор",
    "name": r"name|название",
    "username": (r"логин(?:ом)?|пользовател(?:ь|ем)|[\w.-]*(?:username|login)"
                 r"|(?:nexus|repo(?:sitory)?|artifact(?:ory)?|maven|gradle)[._-]*user"),
    "secret": r"парол(?:ь|ем)|токен(?:ом)?|[\w.-]*(?:password|token)|Bearer",
}


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)
    text: str = Field(min_length=1, max_length=100000, repr=False)
    expected: Step | None = None


class Conversation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    turns: list[Turn] = Field(min_length=1, max_length=16, repr=False)


@dataclass(frozen=True)
class Reply:
    text: str
    expected: Step | None = None


def is_connection_input(text: str) -> bool:
    """Keep setup commands and pasted PEM keys out of the model endpoint."""
    return bool(_COMMAND.match(text.lstrip()) or _KEY_START.search(text))


def _label(labels: str) -> re.Pattern[str]:
    return re.compile(
        rf"""(?i)(?<![\w.-])(?:{labels})(?:[ \t]*[=:][ \t]*|[ \t]+)"""
        r"""("[^"\r\n]*"|'[^'\r\n]*'|[^\s;,]+)""",
    )


def _kind(text: str, url: str, key: str | None) -> Kind | None:
    if key or url.startswith("ssh://"):
        return "git"
    for kind, terms in (
        ("mcp", r"\b(?:mcp|мсп)\b"),
        ("docker", r"\b(?:docker|докер\w*|образ\w*|контейнер\w*|песочниц\w*)\b"),
        ("maven", r"\b(?:maven|nexus|artifactory|gradle)\b|\bзависимост\w*\b"),
        ("git", r"\b(?:git|гит|ssh|ссш)\b"),
    ):
        if re.search(terms, text, re.IGNORECASE):
            return _KINDS[kind]
    if url.rstrip("/").endswith("/mcp"):
        return "mcp"
    return None


def _parse(text: str, expected: Step | None) -> dict[str, Any]:
    if text.casefold() in {"повтори", "проверь", "проверить", "retry"}:
        return {}
    # Exact formats such as JSON and PEM are accepted alongside Russian prose.
    fenced = re.fullmatch(r"```\w*\s*\n(.*?)\n```", text, re.DOTALL)
    if fenced:
        text = fenced[1].strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return {"issue": "Пришлите исправленный JSON или опишите подключение текстом."}
        if not isinstance(data, dict):
            return {"issue": "Опишите одно подключение или вставьте его JSON."}
        aliases = {"type": "kind", "password": "secret", "ssh_key": "secret",
                   "token": "secret", "gav": "coordinates", "scope_url": "url"}
        values: dict[str, Any] = {}
        for field, value in data.items():
            name = aliases.get(field, field)
            if name in _DRAFT_FIELDS and isinstance(value, str):
                values[name] = value
        if "scope_url" in data:
            values.setdefault("scope", "prefix")
        if isinstance(tools := data.get("tools"), list) and all(isinstance(t, str) for t in tools):
            values["tools"] = tools
        if isinstance(tools, str):
            values["tools"] = re.split(r"[,\s]+", tools.strip())
        if isinstance(values.get("kind"), str):
            values["kind"] = _KINDS.get(values["kind"].casefold())
        return values

    key = _KEY.search(text)
    # Never interpret keys or known_hosts comments as connection instructions.
    content = _HOST_KEY.sub("", _KEY.sub("", text))
    parsed: dict[str, Any] = {}
    for field, labels in _LABELS.items():
        pattern = _label(labels)
        if match := pattern.search(content):
            parsed[field] = match[1].strip("'\x22")
            content = pattern.sub("", content)
    if (expected in {"id", "username", "secret", "token", "image"} and not parsed and
            re.fullmatch(r"""[^\s]+|"[^"\r\n]+"|'[^'\r\n]+'""", text)
            and not _URL.search(text) and not _SCP.search(text)):
        return {"secret" if expected == "token" else expected: text.strip("'\x22")}
    urls = list(dict.fromkeys(url.rstrip(".,") for url in _URL.findall(content)))
    if len(urls) > 1:
        return {"issue": "Вижу несколько адресов. Сначала пришлите адрес подключения или группы."}
    scp = _SCP.search(content) if not urls else None
    url = urls[0] if urls else f"ssh://{scp[1]}/{scp[2].lstrip('/')}" if scp else ""
    profile = bool(_PROFILE.search(content))
    if profile:
        parsed["scope"] = "prefix"
    if url:
        is_example = (expected == "repository_url" and not profile) or (
            profile and url.startswith("ssh://") and url.rstrip("/").endswith(".git")
        )
        parsed["repository_url" if is_example else "url"] = url
    kind = (
        _kind(content, url, key[0] if key else None)
        if expected != "tools" or url or key else None
    )
    if kind:
        parsed["kind"] = kind
    if key:
        parsed["secret"] = key[0]
    if hosts := _HOST_KEY.findall(_KEY.sub("", text)):
        parsed["known_hosts"] = "\n".join(hosts)
    if (expected == "image" or parsed.get("kind") == "docker") and (
        image := _IMAGE_REF.search(_URL.sub("", content))
    ):
        parsed["kind"] = "docker"
        parsed["image"] = image[0]
    if coordinates := _COORDINATES.search(_URL.sub("", content)):
        parsed["coordinates"] = coordinates[0]
    names = re.search(r"(?im)(?:инструменты|tools)[ \t]*[:=][ \t]*(.+)$", content)
    if names or (expected == "tools" and not parsed):
        raw_names = names[1] if names else content
        parsed["tools"] = [part for part in re.split(r"[,\s`]+", raw_names)
                           if _TOOL_NAME.fullmatch(part) and part not in {"и", "and", "опубликуй"}]
    return parsed


def _draft(turns: list[Turn]) -> dict[str, Any]:
    draft: dict[str, Any] = {}
    for turn in turns:
        values = _parse(turn.text, turn.expected)
        if values.pop("issue", None):
            # A multi-endpoint message cannot associate a key with any one host.
            draft = {"issue": "Укажите адрес и данные одного подключения."}
            continue
        kind, url = values.get("kind"), values.get("url")
        if (kind and draft.get("kind") and kind != draft["kind"]) or (
            url and draft.get("url") and url != draft["url"]
        ):
            draft = {key: draft[key] for key in ("kind", "scope") if key in draft
                     and (not kind or kind == draft.get("kind"))}
        if not values:
            continue
        draft.pop("issue", None)
        draft.update({key: value for key, value in values.items() if value is not None})
    return draft


async def _save(
    store: Connections, key: str, data: dict[str, Any], old: dict[str, Any],
    authorize: Callable[[], Awaitable[None]],
) -> None:
    await authorize()
    await asyncio.to_thread(
        store.change, key, lambda _: data, expected_revision=old.get("revision", ""),
    )


async def _source(
    store: Connections, draft: dict[str, Any], rows: dict[str, dict[str, Any]],
    authorize: Callable[[], Awaitable[None]],
) -> Reply:
    kind, url = draft["kind"], draft["url"]
    endpoint = urlsplit(url)
    if kind == "git":
        _endpoint(url, {"ssh"}, ssh=True)
        name = (endpoint.path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
                or (endpoint.hostname or "").split(".")[0])
    else:
        _endpoint(url, {"https"})
        name = (endpoint.hostname or "").split(".")[0]
    existing = [key.removeprefix("source:") for key, row in rows.items()
                if key.startswith("source:") and row["kind"] == kind and row["url"] == url]
    key = draft.get("id") or (existing[0] if len(existing) == 1 else
                             re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:63])
    if not isinstance(key, str) or not _ID.fullmatch(key):
        return Reply("Укажите ID подключения латиницей, например payments-api.", "id")
    old = rows.get("source:" + key, {})
    scope = draft.get("scope", old.get("scope", "repository"))
    username = draft.get("username", old.get("username", ""))
    if old and (old["url"] != url or old["kind"] != kind):
        if scope != "prefix" or old.get("scope") == "prefix" or old["kind"] != kind:
            return Reply("Этот ID уже занят другим подключением. Укажите свободный ID.", "id")
        try:
            repository_for({"kind": kind, "url": url, "username": username, "scope": scope},
                           old["url"])
        except (ToolException, ValueError):
            return Reply("Действующий репозиторий находится вне новой области. "
                         "Укажите свободный ID для профиля.", "id")
    secret = draft.get("secret")
    hosts = draft.get("known_hosts")
    reuse = username == old.get("username", "")
    has_secret = bool(secret if secret is not None else old.get("secret") if reuse else "")
    if kind == "git":
        if not has_secret:
            return Reply("Пришлите закрытый SSH-ключ целиком, вместе со строками BEGIN и END.",
                         "secret")
        if not (hosts if hosts is not None else old.get("known_hosts") if reuse else ""):
            return Reply("Пришлите проверенную строку known_hosts для этого Git-сервера.",
                         "known_hosts")
    elif username and not has_secret:
        return Reply("Пришлите пароль или токен к этому Maven-репозиторию.", "secret")
    elif has_secret and not username:
        return Reply("Теперь нужен логин к Maven-репозиторию.", "username")
    config = Source(kind=kind, url=url, username=username, secret=secret, known_hosts=hosts,
                    scope=scope)
    try:
        source = await asyncio.to_thread(source_config, config, old)
    except ValueError as exc:
        return Reply(str(exc), "details")
    if scope == "prefix" and not (draft.get("repository_url") or source.get("default_repository")):
        return Reply("Пришлите адрес любого репозитория в этой области для проверки доступа.",
                     "repository_url")
    try:
        target = repository_for(source, draft.get("repository_url", ""))
    except (ToolException, ValueError):
        return Reply("Пришлите полный адрес проверочного репозитория внутри области профиля.",
                     "repository_url")
    await authorize()
    if kind == "git":
        try:
            await probe_git(target)
        except (ToolException, OSError, TimeoutError):
            return Reply("Чтение HEAD по SSH не прошло. Пришлите исправленный адрес, ключ "
                         "или строку known_hosts для повторной проверки.", "details")
        checked = "Git ответил на проверку чтения HEAD."
    else:
        coordinates = draft.get("coordinates")
        match = _COORDINATES.fullmatch(coordinates) if isinstance(coordinates, str) else None
        try:
            status = await probe_maven(
                target, (match[1], match[2], match[3]) if match else None,
            )
        except ToolException:
            return Reply("Проверка POM не прошла. Укажите другие координаты доступной "
                         "зависимости или обновите логин и пароль.", "coordinates")
        except (OSError, httpx.HTTPError, TimeoutError):
            return Reply("Maven-репозиторий не ответил. Уточните адрес или напишите "
                         "«повтори», чтобы проверить его ещё раз.", "details")
        if status in {401, 403} and not username:
            return Reply("Репозиторий требует авторизацию. Укажите логин и пароль.", "username")
        if status == 401 or (status == 403 and match):
            return Reply("Репозиторий отклонил учётные данные. Пришлите новый пароль или токен.",
                         "secret")
        if status >= 500 or status in {408, 429}:
            return Reply("Репозиторий временно не ответил на проверку. Напишите «повтори».",
                         "details")
        if not 200 <= status < 300:
            if match:
                return Reply("POM по этим координатам недоступен. Назовите другую зависимость "
                             "или пришлите исправленные реквизиты.", "coordinates")
            return Reply("Репозиторий не отдаёт список файлов по этому адресу. Назовите "
                         "доступную зависимость в формате group:artifact:version.", "coordinates")
        checked = "POM зависимости доступен." if match else "Maven-репозиторий ответил по HTTPS."
    await _save(store, "source:" + key, source, old, authorize)
    if scope == "prefix":
        return Reply(f"{checked} Профиль «{key}» сохранён для этой области. "
                     "В следующих запросах указывайте адрес нужного репозитория.")
    return Reply(f"{checked} Подключение «{key}» сохранено для всех агентов. "
                 "Используйте его ID в запросах к агенту.")


async def _workspace(
    store: Connections, draft: dict[str, Any], old: dict[str, Any],
    authorize: Callable[[], Awaitable[None]],
) -> Reply:
    image = draft.get("image", "")
    await authorize()
    try:
        images = await _images()
        if not image:
            if not images:
                return Reply("На Docker-хосте портала пока нет загруженных образов.", "image")
            return Reply("Какой Docker-образ использовать? Доступны " +
                         ", ".join(images[:8]) + ".", "image")
        if image not in images:
            if not images:
                return Reply("На Docker-хосте портала пока нет загруженных образов.", "image")
            return Reply("Образ не найден. Доступны " + ", ".join(images[:8]) + ".", "image")
        config = Workspace(name=draft.get("name", image), image=image)
        await _check_workspace(config.image)
    except HTTPException as exc:
        return Reply(str(exc.detail), "image")
    await _save(store, "workspace", config.model_dump(), old, authorize)
    return Reply("Контейнер прошёл проверку запуска. Среда сохранена для новых запросов.")


async def _mcp(
    store: Connections, draft: dict[str, Any], rows: dict[str, dict[str, Any]],
    authorize: Callable[[], Awaitable[None]],
) -> Reply:
    if store.registry is None:
        return Reply("Реестр MCP на портале недоступен. Напишите «повтори» после его запуска.",
                     "details")
    url = draft["url"]
    _endpoint(url, {"http", "https"})
    servers = await asyncio.to_thread(store.registry.list)
    server = next((item for item in servers if item.url == url), None)
    old = rows.get("mcp:" + server.id, {}) if server else {}
    if old.get("url") != url:
        previous_tools: list[str] = []
        saved_token = ""
    else:
        previous_tools = old["tools"]
        saved_token = old.get("token", "")
    token = Token(token=draft.get("secret", saved_token)).token or ""
    validate_token(url, token)
    await authorize()
    try:
        catalog = await discover_read_tool_catalog(url, token)
    except Exception:
        return Reply("MCP не вернул инструменты. Проверьте адрес и пришлите токен доступа, "
                     "если сервер требует авторизацию.", "token")
    catalog = {name: readonly for name, readonly in catalog.items() if _TOOL_NAME.fullmatch(name)}
    if not catalog:
        return Reply("MCP ответил, но у него нет подходящих инструментов чтения. "
                     "Уточните адрес MCP-сервера.", "url")
    requested = draft.get("tools") or previous_tools
    names = sorted(set(requested or [name for name, readonly in catalog.items() if readonly]))
    if not names or not set(names) <= catalog.keys() or len(names) > 500:
        visible = ", ".join(sorted(catalog)[:12])
        return Reply("Проверил список MCP. Укажите через запятую, какие инструменты "
                     f"опубликовать из доступных: {visible}.", "tools")
    if server is None:
        definition = McpServerDefinition(
            name=draft.get("name") or urlsplit(url).hostname or "MCP", url=url,
        )
        await authorize()
        try:
            server = await asyncio.to_thread(store.registry.add, definition)
        except ValueError:
            # A concurrent setup may have just registered the same URL. Retry with its grants.
            return Reply("Реестр MCP не сохранил запись. Напишите «повтори» или проверьте "
                         "существующие подключения.", "details")
    await _save(store, "mcp:" + server.id, {"url": url, "token": token, "tools": names}, old,
                authorize)
    return Reply(f"MCP ответил. Опубликовано инструментов: {len(names)}. "
                 f"Подключение «{server.id}» сохранено для новых запросов.")


async def setup_connection(
    store: Connections, turns: list[Turn], authorize: Callable[[], Awaitable[None]],
) -> Reply:
    draft = _draft(turns)
    if draft.get("issue"):
        return Reply(draft["issue"], "details")
    rows = await asyncio.to_thread(store.rows)
    if ("url" not in draft and (source := rows.get("source:" + draft.get("id", "")))
            and draft.get("kind", source["kind"]) == source["kind"]):
        draft.update(kind=source["kind"], url=source["url"])
        draft.setdefault("scope", source.get("scope", "repository"))
    if not draft.get("kind"):
        return Reply("Что подключаем: Git по SSH, Maven для Gradle, MCP или Docker?",
                     "kind")
    if draft["kind"] == "docker":
        return await _workspace(store, draft, rows.get("workspace", {}), authorize)
    if not draft.get("url"):
        if draft.get("scope") == "prefix" and draft["kind"] in {"git", "maven"}:
            return Reply("Укажите общий адрес хоста или группы для профиля.", "url")
        protocol = {"git": "SSH-адрес Git", "maven": "HTTPS-адрес Maven",
                    "mcp": "URL сервера MCP"}[draft["kind"]]
        return Reply(f"Укажите {protocol}.", "url")
    if draft["kind"] == "mcp":
        return await _mcp(store, draft, rows, authorize)
    return await _source(store, draft, rows, authorize)


def connection_setup_route(
    store: Connections, manager: Callable[[Request], Awaitable[bool]],
    mutation: Callable[[Request], None], body: Callable[[Request, int], Awaitable[bytearray]],
) -> Route:
    async def conversation(request: Request) -> Response:
        async def authorize() -> None:
            if not await manager(request):
                raise HTTPException(403, "Настройка общих подключений доступна администратору.")

        await authorize()
        mutation(request)
        payload = await body(request, 128 * 1024)
        await authorize()
        try:
            config = Conversation.model_validate_json(payload)
            reply = await setup_connection(store, config.turns, authorize)
        except ConnectionChanged:
            reply = Reply("Подключение изменилось во время проверки. Напишите «повтори», "
                          "чтобы проверить текущие настройки.", "details")
        except (ValidationError, TypeError, ValueError):
            reply = Reply("Проверьте адрес и формат реквизитов. Можно прислать исправление "
                          "следующим сообщением.", "details")
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Хранилище подключений недоступно.") from None
        return JSONResponse({"text": reply.text, "expected": reply.expected}, headers=_HEADERS)

    return Route("/api/connections/setup", conversation, methods=["POST"])
