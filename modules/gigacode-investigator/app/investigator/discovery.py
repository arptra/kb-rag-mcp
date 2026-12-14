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
    for name in sorted(tools, key=lambda n: (n not in {"code_graph_search", "kb_search"}, n)):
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
    if re.fullmatch(r"git@[\w.-]+:[\w./-]+", value):
        return value
    try:
        p = urlsplit(value)
        if (
            p.scheme not in {"https", "ssh"}
            or not p.hostname
            or p.password
            or p.query
            or p.fragment
            or (p.username and not (p.scheme == "ssh" and p.username == "git"))
            or not re.fullmatch(r"/[\w.%~@/-]+", p.path)
        ):
            return None
        _ = p.port
        return value
    except ValueError:
        return None


def repositories(payload, server, tool):
    """Accept repository descriptors, never URLs embedded in complaint text or document prose."""
    graph = tool.startswith("code_graph_") or "graph" in words(server + "_" + tool)
    repository_tool = bool(
        words(server + "_" + tool)
        & {"bitbucket", "repos", "repo", "repository", "repositories", "scm", "git"}
    )
    if words(tool) & {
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

    def add(label, urls):
        valid = [url for url in urls if remote_url(url)]
        if valid:
            url = min(valid, key=lambda value: value.startswith("https://"))
            key = "git-" + digest(url)[:14]
            found.setdefault(key, {"url": url, "description": str(label or url)[:200]})

    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        if not isinstance(node, dict):
            return
        meta = node.get("metadata")
        if graph and node.get("type") in ("Repository", "Service") and isinstance(meta, dict):
            add(
                meta.get("repository") or node.get("label"),
                [meta.get(k) for k in ("source", "git_url", "ssh_url", "sshCloneUrl", "clone_url")],
            )
        if repository_tool:
            label = node.get("slug") or node.get("full_name") or node.get("name")
            links = node.get("links")
            if isinstance(label, str):
                clone = links.get("clone", []) if isinstance(links, dict) else []
                urls = (
                    [v.get("href") for v in clone if isinstance(v, dict)]
                    if isinstance(clone, list)
                    else []
                )
                add(
                    label,
                    urls
                    + [
                        node.get(k)
                        for k in ("clone_url", "git_url", "ssh_url", "httpCloneUrl", "sshCloneUrl")
                    ],
                )
        for key, value in node.items():
            if key in {
                "results",
                "values",
                "items",
                "nodes",
                "service",
                "repository",
                "repositories",
                "data",
                "result",
                "content",
            }:
                visit(value)

    visit(payload)
    return found


def pinned_file(server, tool, args, objects):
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

    names = ("revision", "ref", "sha", "commit", "commit_id", "commitId", "at")
    for item in [*objects, {}]:
        if not isinstance(item, dict):
            continue
        sha = fields(item, names) or fields(args, names)
        if isinstance(item.get("commit"), dict):
            sha = item["commit"].get("hash") or item["commit"].get("id") or sha
        path = fields(item, ("path", "file_path", "filePath")) or fields(
            args, ("path", "file_path", "filePath")
        )
        repo = fields(
            args,
            (
                "repository",
                "repo",
                "repositorySlug",
                "repository_slug",
                "repo_slug",
                "slug",
                "full_name",
            ),
        )
        if (
            path
            and repo
            and isinstance(sha, str)
            and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)
        ):
            return {"path": path, "repository": repo, "revision": sha}
