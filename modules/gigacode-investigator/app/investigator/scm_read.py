"""Follow Bitbucket code-search hits through the same server's file read contract."""

from __future__ import annotations

import re

from . import source_focus, stand
from .discovery import _nodes, repository_name

_SEARCH = re.compile(r"(?:bitbucket|git|scm|bb)?(?:search|find)(?:code|files?|source)")
_READ = re.compile(
    r"(?:bitbucket|git|scm|bb)?(?:get|read|fetch|browse)(?:file|source|blob|filecontents?|repositoryfilecontent)"
)
_REV = ("sha", "commit", "commitid", "ref", "revision", "at")
_PATH = ("filepath", "path", "filename", "file")


def _name(tool):
    return re.sub("[._-]", "", tool).lower()


def available(co):
    for name, src in co.sources.items():
        if not src.get("auto_reads", True):
            continue
        if src["kind"] == "git":
            return True
        for tool, spec in co.catalog.get(name, {}).get("tools", {}).items():
            if (
                stand.category(src, tool) == "code"
                and _READ.fullmatch(_name(tool))
                and stand.tool_allowed(src, tool, spec)
            ):
                return True
    return False


def outside_scope(q, src, job):
    if not q.get("plsql_only") or job["action"] != "call":
        return False
    tool = job["tool"]
    if stand.category(src, tool) != "code":
        return False
    return any(
        _name(k) in _PATH and isinstance(value, str) and not source_focus.accepts(q, value)
        for k, value in job["arguments"].items()
    )


def hits(objects, tool):
    """Retain only typed locations, never an address or a command from a search result."""
    from . import routing

    if not _SEARCH.fullmatch(_name(tool)):
        return []
    seen = {}
    for obj in objects:
        for node in _nodes(obj):
            path = node.get("path") or node.get("filePath") or node.get("file_path")
            if isinstance(path, dict):
                path = path.get("toString")
            if not isinstance(path, str) or len(path) > 240 or not routing.code_path(path):
                continue
            repo = node.get("repository")
            if isinstance(repo, dict):
                repo = repository_name(repo)
            elif not repo:
                repo = repository_name({k: v for k, v in node.items() if k != "name"})
            sha = node.get("commit") or node.get("sha") or node.get("commitId")
            if isinstance(sha, dict):
                sha = sha.get("id") or sha.get("hash")
            if not isinstance(repo, str) or not routing.SLUG.fullmatch(repo) or ".." in repo:
                continue
            if not isinstance(sha, str) or not routing._REVISION.fullmatch(sha):
                sha = ""
            seen[repo, path, sha] = dict(repo=repo, path=path, sha=sha)
    return list(seen.values())


def propose(catalog, sources, owned, q, repos, methods, offer):
    """Use structural symbols only. A code-search match alone cannot satisfy a code request."""
    from . import routing

    for name, entry in catalog.items():
        src = sources.get(name, {})
        if src.get("kind") != "mcp" or not src.get("auto_reads", True):
            continue
        for tool, spec in entry.get("tools", {}).items():
            if stand.category(src, tool) != "code" or not stand.tool_allowed(src, tool, spec):
                continue
            schema = spec["schema"]

            def key(names):
                return routing._parameter(schema, names)

            project, slug = key(routing._PROJECT), key(routing._REPOSITORY)
            base = dict(source=name, action="call", tool=tool)
            if _SEARCH.fullmatch(_name(tool)):
                query = key(routing._SEARCH)
                if not query:
                    continue
                for repo in repos or [""]:
                    owner, _, label = repo.rpartition("/")
                    for symbol in methods:
                        if not re.fullmatch(r"[a-zA-Z_]{2,90}(?:\.[a-zA-Z_]{2,90})?", symbol):
                            continue
                        args = routing._params(
                            schema, [(query, symbol), (project, owner), (slug, label)]
                        )
                        if args and stand.permitted(
                            src, dict(action="call", tool=tool, arguments=args), spec
                        ):
                            offer(
                                116, dict(base, arguments=args), None, "поиск символа в Bitbucket"
                            )
            elif _READ.fullmatch(_name(tool)):
                path, rev = key(_PATH), key(_REV)
                if not path or not slug:
                    continue
                for row in owned:
                    if (
                        row.get("code")
                        or row["source"] != name
                        or not _SEARCH.fullmatch(_name(row["action"].get("tool", "")))
                    ):
                        continue
                    for hit in row.get("scm_files", []):
                        repo = hit["repo"]
                        owner, _, label = repo.rpartition("/")
                        if repos and not any(
                            r.lower() in {repo.lower(), label.lower()} for r in repos
                        ):
                            continue
                        if not source_focus.accepts(q, hit["path"]) or not routing.code_path(
                            hit["path"]
                        ):
                            continue
                        if routing._support_path(hit["path"]):
                            continue
                        args = routing._params(
                            schema,
                            [
                                (project, owner),
                                (slug, label if project else repo),
                                (path, hit["path"]),
                                (rev, hit["sha"]),
                            ],
                        )
                        if args and stand.permitted(
                            src, dict(action="call", tool=tool, arguments=args), spec
                        ):
                            offer(
                                147,
                                dict(base, arguments=args),
                                row,
                                "чтение файла из поиска Bitbucket",
                            )
