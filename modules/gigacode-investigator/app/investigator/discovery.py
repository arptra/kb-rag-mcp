"""Contracts discovered from the harness and typed repository metadata."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .common import digest

READ_VERBS = {
    "get",
    "find",
    "search",
    "list",
    "read",
    "describe",
    "lookup",
    "resolve",
    "fetch",
    "show",
    "query",
}
WRITE_VERBS = {
    "create",
    "delete",
    "update",
    "remove",
    "write",
    "execute",
    "exec",
    "shell",
    "push",
    "merge",
    "upload",
    "install",
    "run",
    "deploy",
    "mutate",
}


def words(name):
    return set(re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name).lower()))


def visible_tool(tool, profile):
    name = tool["name"]
    allowed = profile.get("includeTools")
    if (allowed is not None and name not in allowed) or name in profile.get("excludeTools", []):
        return False
    annotations = tool.get("annotations") or {}
    if annotations.get("destructiveHint") is True or annotations.get("readOnlyHint") is False:
        return False
    if annotations.get("readOnlyHint") is True:
        return True
    if name in {
        "code_graph_service",
        "code_graph_evidence",
        "code_graph_dependencies",
        "code_graph_business_operations",
        "code_graph_data_model",
        "code_graph_overview",
        "kb_system_graph",
        "kb_feature_context",
    }:
        return True
    tokens = words(name)
    return bool(tokens & READ_VERBS) and not bool(tokens & WRITE_VERBS)


def historical(server, tool):
    return bool(
        words(server + "_" + tool)
        & {"audit", "audits", "log", "logs", "trace", "traces", "history", "database", "sql", "db"}
    )


def seed_call(server, tools, query):
    """Choose one primary KB/graph search whose required arguments we can actually supply."""
    for name in sorted(tools, key=lambda n: (n != "code_graph_search", n != "kb_search", n)):
        if not (
            words(name) & {"search", "find"}
            and words(server + "_" + name)
            & {"kb", "knowledge", "rag", "graph", "confluence", "documents", "docs", "wiki"}
        ):
            continue
        schema = tools[name]["schema"]
        props = schema.get("properties", {})
        key = next((k for k in ("query", "question", "text", "search", "term") if k in props), None)
        if key and set(schema.get("required", [])) <= {key}:
            return {"action": "call", "tool": name, "arguments": {key: query}}


def remote_url(value):
    if (
        not isinstance(value, str)
        or len(value) > 1500
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        return None
    if re.fullmatch(r"git@[\w][\w.-]*:[\w./-]+", value):
        return None if ".." in value.split(":", 1)[1].split("/") else value
    try:
        p = urlsplit(value)
        if (
            p.scheme not in {"https", "ssh"}
            or not p.hostname
            or not re.fullmatch(r"[\w:][\w.:-]*", p.hostname)
            or p.password is not None
            or p.query
            or p.fragment
            or (p.username is not None and not (p.scheme == "ssh" and p.username == "git"))
            or not re.fullmatch(r"/[\w.~@/-]+", p.path)
            or ".." in p.path.split("/")
        ):
            return None
        _ = p.port
        return value
    except ValueError:
        return None


_SCM = {"bitbucket", "scm", "git", "bb", "repository", "repositories", "repos", "repo"}
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}")
_CLONE_FIELDS = (
    "clone_url",
    "cloneUrl",
    "git_url",
    "gitUrl",
    "ssh_url",
    "sshUrl",
    "httpCloneUrl",
    "sshCloneUrl",
    "ssh_clone_url",
    "cloneUrlSsh",
)


def scm_tool(server, tool):
    """Classify only SCM directory reads, not files, search results in code or comments."""
    if not (words(server) | words(tool)) & _SCM:
        return ""
    name = re.sub(r"[._-]", "", tool).casefold()
    match = re.fullmatch(
        r"(?:bitbucket|git|scm|bb)?(?:get|read|fetch|list|find|search|describe|show|lookup|resolve)"
        r"(projects?|(?:project)?(?:repos?|repository|repositories)(?:details|metadata)?)",
        name,
    )
    if not match:
        return ""
    return "project" if match[1] in ("project", "projects") else "repository"


def _nodes(payload, depth=0):
    if depth > 6:
        return
    if isinstance(payload, list):
        for item in payload:
            yield from _nodes(item, depth + 1)
    elif isinstance(payload, dict):
        if (
            payload.get("status") in ("rejected", "unresolved")
            or payload.get("confidence") == "UNRESOLVED"
        ):
            return
        yield payload
        for key in (
            "results",
            "values",
            "items",
            "nodes",
            "service",
            "services",
            "root",
            "repository",
            "repositories",
            "repos",
            "projects",
            "data",
            "result",
        ):
            if key in payload:
                yield from _nodes(payload[key], depth + 1)


def _identifier(*values):
    return next(
        (v for v in values if isinstance(v, str) and _IDENTIFIER.fullmatch(v) and ".." not in v), ""
    )


def repository_name(node):
    """Return a search key, never a remote, from a typed repository summary."""
    parent = node.get("project")
    project = _identifier(
        node.get("project_key"),
        node.get("projectKey"),
        parent.get("key") if isinstance(parent, dict) else parent,
        node.get("workspace"),
    )
    full = node.get("full_name") or node.get("fullName")
    owner, _, name = full.rpartition("/") if isinstance(full, str) else ("", "", "")
    project = project or _identifier(owner)
    repo = _identifier(
        node.get("slug"),
        node.get("repositorySlug"),
        node.get("repository_slug"),
        node.get("repoSlug"),
        node.get("repo_slug"),
        name,
        node.get("name"),
    ).removesuffix(".git")
    return f"{project}/{repo}" if project and repo else repo


def scm_index(objects, server, tool):
    """Preserve strictly typed keys before long MCP output is clipped for model context."""
    kind = scm_tool(server, tool)
    if not kind:
        return {}
    entries = {}
    for node in _nodes(objects):
        if kind == "project":
            key = _identifier(node.get("key"), node.get("projectKey"), node.get("project_key"))
            name = node.get("name")
            if key:
                entries[key] = name[:120] if isinstance(name, str) else ""
        elif repo := repository_name(node):
            entries[repo] = ""
        if len(entries) >= 512:
            break
    return {kind: entries} if entries else {}


def _clone_urls(node):
    links = node.get("links")
    clone = links.get("clone", []) if isinstance(links, dict) else []
    if isinstance(clone, dict):
        clone = list(clone.values()) if "href" not in clone else [clone]
    if isinstance(clone, list):
        for item in clone:
            yield item.get("href") if isinstance(item, dict) else item
    for key in _CLONE_FIELDS:
        yield node.get(key)


def repositories(payload, server, tool):
    """Accept repository descriptors, never URLs embedded in complaint text or document prose."""
    graph = tool.startswith("code_graph_") or "graph" in words(server + "_" + tool)
    repository_tool = scm_tool(server, tool) == "repository"
    if not (graph or repository_tool) or words(tool) & {
        "file",
        "files",
        "source",
        "blob",
        "blobs",
        "documents",
        "document",
        "snippet",
    }:
        return {}
    found = {}
    for node in _nodes(payload):
        urls = []
        if graph and node.get("type") in ("Repository", "Service"):
            meta = node.get("metadata")
            meta = meta if isinstance(meta, dict) else {}
            label = meta.get("repository") or node.get("label")
            urls = [meta.get("source"), *_clone_urls(meta), *_clone_urls(node)]
            if isinstance(label, dict):
                urls.extend(_clone_urls(label))
                label = repository_name(label)
        elif repository_tool:
            label = repository_name(node)
            urls = list(_clone_urls(node))
        else:
            continue
        valid = [url for url in urls if remote_url(url)]
        if valid:
            url = min(valid, key=lambda value: value.startswith("https://"))
            key = "git-" + digest(url)[:14]
            found.setdefault(key, {"url": url, "description": str(label or url)[:200]})
    return found


def pinned_file(server, tool, args, objects, text=""):
    """Bitbucket file reads can establish source at a commit even with MCP-only access."""
    if not (
        words(server + "_" + tool) & {"bitbucket", "git", "repository", "repositories", "scm"}
        and words(tool) & {"file", "source", "blob", "content"}
    ):
        return None

    def fields(mapping, names):
        return next(
            (mapping[n] for n in names if isinstance(mapping.get(n), str) and mapping[n]), ""
        )

    from . import routing

    if words(tool) & {"find", "search", "list", "metadata", "stat"}:
        return None
    names = ("revision", "ref", "sha", "commit", "commit_id", "commitId", "at")
    paths = ("path", "file_path", "filePath", "file", "filename")
    repos = (
        "repository",
        "repo",
        "repositorySlug",
        "repository_slug",
        "repo_slug",
        "repoSlug",
        "slug",
        "full_name",
    )
    repo, path, sha = fields(args, repos), fields(args, paths), fields(args, names)
    if not repo or not routing.code_path(path):
        return None
    revisions = {sha} if routing._REVISION.fullmatch(sha) else set()
    # A path and revision in a request, metadata response or search hit do not prove a read.
    content = False
    for item in objects:
        if not isinstance(item, dict):
            continue
        if item.get("error") or item.get("isError"):
            return None
        response_path = fields(item, paths)
        if isinstance(item.get("path"), dict):
            response_path = fields(item["path"], ("toString",))
        if response_path and response_path != path:
            return None
        response_repo = fields(item, repos)
        if isinstance(item.get("repository"), dict):
            response_repo = repository_name(item["repository"])
        if response_repo:
            project = fields(args, ("projectKey", "project_key", "project"))
            expected = project + "/" + repo if project and "/" not in repo else repo
            if response_repo.casefold() != expected.casefold() and (
                "/" in response_repo
                or response_repo.casefold() != repo.rsplit("/", 1)[-1].casefold()
            ):
                return None
        for name in names:
            value = item.get(name)
            if isinstance(value, dict):
                value = fields(value, ("id", "hash"))
            if isinstance(value, str) and routing._REVISION.fullmatch(value):
                revisions.add(value)
        content |= bool(fields(item, ("content", "code", "text", "source")).strip())
        if isinstance(item.get("lines"), list):
            content |= any(
                isinstance(line, dict) and fields(line, ("text",)).strip() for line in item["lines"]
            )
    if not objects and text.strip():
        # Plain source from a raw-file endpoint. Reject bare status messages.
        content = bool(
            re.search(r"[{};]|(?m:^\s*(?:def|class|package|import|procedure|function)\s)", text)
        )
    if content and len(revisions) == 1:
        return {"path": path, "repository": repo, "revision": revisions.pop()}
    return None
