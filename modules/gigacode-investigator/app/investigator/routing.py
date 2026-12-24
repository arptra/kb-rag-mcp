"""Bounded navigation from typed graph evidence to a checkout. Never execute ticket text."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from . import repo_plsql, scm_read, source_focus
from .access import ssh_url
from .code_search import declared, terms
from .common import clean, dump
from .discovery import READ_VERBS, WRITE_VERBS, remote_url, repository_name, scm_tool, words

CODE = {".java", ".kt", ".py", ".go", ".rs", ".js", ".ts", ".scala", ".cs", ".sql"} | repo_plsql.EXT
SLUG = re.compile(r"[\w.-]+(?:/[\w.-]+)?")
SYMBOL = re.compile(r"\b(?:[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*|[a-zA-Z]+(?:[_-][a-zA-Z]+)+)\b")
_FILE = re.compile(
    r"(?<![\w/.:\\-])((?:[\w.-]+/)*[\w.-]+\.(?:"
    + "|".join(sorted(re.escape(s[1:]) for s in CODE))
    + r"))(?![\w+])(?:(?::|#L)(\d{1,7}))?",
    re.I,
)
_NAMED = re.compile(
    r"""(?ix)\b(service(?:_?(?:id|name))?|сервис[аеу]?|repo(?:sitory)?(?:_?(?:slug|name))?|репозитор(?:ий|ии|ия|ию)|репо|
    method|метод[аеу]?|class|класс[аеу]?|функци[яию])\b["']?(?:\s*[:=]\s*|\s+)
    [`"'«]?([a-z][\w.-]*(?:/[a-z][\w.-]*)?)(?![\w/@:])"""
)
_QUALIFIED = re.compile(r"\b((?:[\w$]+\.)*[A-Z][\w$]*)(?:#|::|\.)([a-zA-Z_][\w$]*)\b")


_URL = re.compile(r"(?:[\w+.-]+://|git@)\S+")
_BITBUCKET_NAME = re.compile(
    r"(?i)\b(?:bitbucket|битбакет[ае]?)\b(?:\s*[:=]\s*|\s+)"
    r"([a-z][\w.-]*/[a-z][\w.-]*|[a-z][\w]*[-_][\w.-]+)(?![\w/@:])"
)
_BITBUCKET = re.compile(
    r"/(?:projects/([\w.-]+)/repos/([\w.-]+)(?:/browse(?:/([^?#]*))?)?|"
    r"scm/([\w.-]+)/([\w.-]+)\.git)/?$",
    re.I,
)


def _bitbucket_targets(text):
    """Discard host, credentials, revision and query. A pasted link is only a search key."""
    for raw in _URL.findall(text):
        try:
            url = urlsplit(raw.rstrip(".,;)>»\"'"))
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
            ):
                continue
        except ValueError:
            continue
        match = _BITBUCKET.search(url.path)
        if not match:
            continue
        project, name, path, owner, slug = match.groups()
        key = repository_name({"projectKey": project or owner, "slug": name or slug})
        if "/" not in key:
            continue
        path = unquote(path or "").rstrip("/")
        line = re.fullmatch(r"L?(\d{1,7})", url.fragment)
        yield (
            key,
            (path, int(line[1]) if line else 0) if len(path) <= 200 and code_path(path) else None,
        )


def _targets(text):
    """Extract search keys only. A ticket cannot add remotes, revisions or tools."""
    urls = list(_bitbucket_targets(text))
    text = _URL.sub(" ", text)
    services, repos, methods = [], [key for key, _ in urls], []
    repos.extend(
        name.rstrip(".").removesuffix(".git")
        for name in _BITBUCKET_NAME.findall(text)
        if name.isascii() and ".." not in name and len(name) <= 160
    )
    for kind, token in _NAMED.findall(text):
        token = token.rstrip(".")
        if not token or not token.isascii() or len(token) > 160 or ".." in token:
            continue
        if kind.lower().startswith(("repo", "репо")):
            repos.append(token.removesuffix(".git"))
        elif kind.lower().startswith(("serv", "серв")):
            services.append(token)
        elif "/" not in token:
            methods.append(token)
    paths = [pair for _, pair in urls if pair]
    paths.extend((p, int(n or 0)) for p, n in _FILE.findall(text) if code_path(p) and len(p) <= 200)
    for name, line in re.findall(r"\b([A-Z][A-Za-z0-9_$]+)(?::|#L)(\d{1,7})\b", text):
        if name.isupper():
            continue
        paths.append((name + ".java", int(line)))
        methods.append(name)
    for owner, name in _QUALIFIED.findall(text):
        if "." + name.lower() not in CODE:
            methods.insert(0, owner + "." + name)
    methods.extend(re.findall(r"\b([a-zA-Z_]\w{1,80})\s*\(", text))
    methods.extend(repo_plsql.hints(text))
    # The coordinator bounds work. Do not silently lose later files or repositories
    # when checking whether the operator's explicit request was actually completed.
    return tuple(list(dict.fromkeys(v)) for v in (services, repos, methods, paths))


def _repo_paths(text, repos, paths):
    """Bind a file to its URL or adjacent repository label, never by blind zip order."""
    if len(repos) < 2 or len(paths) < 2:
        return {}
    groups = defaultdict(set)
    for repo, pair in _bitbucket_targets(text):
        if pair:
            groups[repo].add(pair)
    text = _URL.sub(" ", text)
    labels = [m for m in _NAMED.finditer(text) if m[1].casefold().startswith(("repo", "репо"))]
    for index, match in enumerate(labels):
        stop = labels[index + 1].start() if index + 1 < len(labels) else len(text)
        for path, n in _FILE.findall(text[match.end() : stop]):
            groups[match[2].rstrip(".").removesuffix(".git")].add((path, int(n or 0)))
    if set(groups) != set(repos) or not set(paths) <= set().union(*groups.values()):
        return {}
    return groups


def _read_only(tool):
    tokens = words(tool)
    return bool(tokens & READ_VERBS) and not tokens & WRITE_VERBS


def _graph_kind(server, tool):
    """Only adapt recognised read contracts on graph providers."""
    if tool in {
        "code_graph_search",
        "code_graph_service",
        "code_graph_evidence",
        "code_graph_dependencies",
        "code_graph_data_model",
        "code_graph_business_operations",
        "code_graph_overview",
    }:
        return tool
    tokens = words(tool)
    if not _read_only(tool) or not (tokens | words(server)) & {"graph", "lineage", "codegraph"}:
        return ""
    if tokens & {"evidence", "evidences"}:
        return "code_graph_evidence"
    if "dependencies" in tokens:
        return "code_graph_dependencies"
    if tokens & {"search", "find", "query", "lookup"}:
        return "code_graph_search"
    if tokens & {"service", "services"}:
        return "code_graph_service"
    return ""


# This is a size bound for one MCP receipt. It does not limit the hypothesis set.
MAX_HITS = 128
_EDGE_COST = {"DECLARED": 1, "HIGH": 2, "MEDIUM": 4, "LOW": 7}
_RELATIONS = {
    "HANDLED_BY",
    "TRIGGERED_BY",
    "CALLS",
    "GUARDED_BY",
    "IMPLEMENTS",
    "EXITS_VIA",
    "READS",
    "WRITES",
    "PUBLISHES",
    "CONSUMES",
    "MAPS_TO",
    "HAS_COLUMN",
    "DECLARES_ENTITY",
    "MANAGES_SCHEMA",
}
_REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _field(node, key):
    value = node.get(key)
    return clean(value[:200]).strip() if isinstance(value, str) else ""


def _items(node, key):
    entries = node.get(key)
    if isinstance(entries, list):
        yield from (item for item in entries if isinstance(item, dict))


def _excluded(node):
    return (
        node.get("type") == "ExternalSystem"
        or node.get("status") in ("rejected", "unresolved")
        or node.get("confidence") == "UNRESOLVED"
    )


def _ids(node):
    values = node.get("evidence_ids", [])
    if isinstance(values, list):
        return [v for v in values if isinstance(v, str) and 0 < len(v) <= 160][:3]
    return []


def _hit(node, owner=""):
    meta = node.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    repo = (
        _field(meta, "repository")
        or _field(node, "repository")
        or _field(node, "repositorySlug")
        or _field(node, "repo")
    )
    for obj in (meta, node):
        nested = obj.get("repository")
        if not repo and isinstance(nested, dict):
            repo = repository_name(nested)
        if not repo and any(k in obj for k in ("repoSlug", "repo_slug", "repository_slug")):
            repo = repository_name(obj)
        if repo and "/" not in repo:
            repo = repository_name(dict(obj, slug=repo)) or repo
    label = _field(node, "label") or _field(node, "name")
    if node.get("type") == "Repository":
        repo = repo or label
    if not repo and node.get("type") in ("Service", "Repository"):
        for key in ("source", "ssh_url", "git_url", "sshCloneUrl", "clone_url"):
            if remote_url(meta.get(key)):
                repo = slug(meta[key])
                break
    if remote_url(repo):
        repo = slug(repo)
    if not SLUG.fullmatch(repo) or ".." in repo:
        repo = ""
    service = _field(node, "service_id") or _field(node, "serviceId") or _field(node, "service")
    if not service and node.get("type") == "Service":
        service = _field(node, "id") or label
    service = service or owner
    hit = {"service": service, "repository": repo, "label": label}
    if kind := _field(node, "type"):
        hit["type"] = kind
    if ref := _field(node, "id"):
        hit["node_id" if kind else "evidence_id"] = ref
    commit = _field(node, "commit") or _field(meta, "commit")
    if _REVISION.fullmatch(commit):
        hit["commit"] = commit
    if ids := _ids(node):
        hit["ids"] = ids
    path = _field(node, "file") or _field(node, "filePath") or _field(node, "path")
    line = node.get("line", node.get("lineNumber"))
    if repo and code_path(path) and type(line) is int and 0 < line <= 10_000_000:
        hit.update(file=path, line=line)
    return hit


def _paths(node, root):
    """Dijkstra on both directions of named dependencies. Never cross rejected edges."""
    services = {
        _field(n, "id")
        for n in _items(node, "nodes")
        if not _excluded(n) and n.get("type") == "Service"
    }
    services.add(root)
    links = defaultdict(list)
    for edge in _items(node, "edges"):
        if edge.get("type") != "DEPENDS_ON" or _excluded(edge):
            continue
        src, dst = _field(edge, "source"), _field(edge, "target")
        if not src or not dst or src not in services or dst not in services:
            continue
        confidence = _field(edge, "confidence")
        weight = _EDGE_COST.get(confidence, 5)
        links[src].append((dst, weight, "outgoing", confidence))
        links[dst].append((src, weight, "incoming", confidence))
    best = {root: {"cost": 0}}
    queue = [(0, root)]
    while queue:
        cost, here = heapq.heappop(queue)
        if best[here]["cost"] != cost:
            continue
        for dest, weight, via, confidence in links[here]:
            total = cost + weight
            if dest not in best or total < best[dest]["cost"]:
                best[dest] = dict(cost=total, via=via, confidence=confidence)
                heapq.heappush(queue, (total, dest))
    return best


def _relevance(hit, keywords):
    text = " ".join(hit.get(k, "") for k in ("service", "repository", "label", "file"))
    overlap = len(keywords & terms(text))
    if link := hit.get("link"):
        linked = len(keywords & terms(" ".join((link["from"], link["to"], link["anchor"]))))
        # A match on the operation also lifts more distant code/table locations.
        score = max(6 * overlap, 6 * linked + 6 - link["distance"] if linked else 0)
        return min(30, score)
    return min(24, overlap * 6) - hit.get("cost", 0)


def _business_links(obj, keywords, rejected):
    """Keep provenance for code, table and event edges separate from service dependencies.

    Start from matched symbols and operations. Also walk backwards (e.g. from a
    posting table to a writer), retaining the original edge direction in the receipt.
    """
    nodes = {
        key: n
        for field in ("operations", "related_nodes", "nodes", "related", "results")
        for n in _items(obj, field)
        if not _excluded(n) and (key := _field(n, "id"))
    }
    edges = []
    adjacent = defaultdict(list)
    for edge in _items(obj, "edges"):
        if _field(edge, "type") not in _RELATIONS or _excluded(edge):
            continue
        a, b = _field(edge, "source"), _field(edge, "target")
        if a not in nodes or b not in nodes or a == b:
            continue
        cost = _EDGE_COST.get(_field(edge, "confidence"), 5)
        adjacent[a].append((b, cost))
        adjacent[b].append((a, cost + 1))
        edges.append((a, b, cost, edge))
    if not edges:
        return [], set()

    labels = {key: _field(nodes[key], "label") or key for key in adjacent}
    best = {}
    queue = []
    for key, label in labels.items():
        overlap = len(keywords & terms(label))
        if overlap or nodes[key].get("type") == "BusinessOperation":
            initial = -min(24, 6 * overlap)
            best[key] = (initial, key, 0)
            heapq.heappush(queue, (initial, key, key, 0))
    while queue:
        score, here, start, distance = heapq.heappop(queue)
        if best[here][0] != score:
            continue
        for dest, weight in adjacent[here]:
            next_score = score + weight
            if dest not in best or next_score < best[dest][0]:
                best[dest] = (next_score, start, distance + weight)
                heapq.heappush(queue, (next_score, dest, start, distance + weight))

    locations = {
        _field(item, "id"): item
        for item in _items(obj, "evidence")
        if not _excluded(item) and _field(item, "id")
    }
    linked_ids = set()
    results = []
    for a, b, cost, edge in edges:
        # When neither endpoint matched, keep the direct relationship anyway.
        start = min((a, b), key=lambda k: best.get(k, (float("inf"),))[0])
        target = b if start == a else a
        _, root, distance = best.get(start, (0, start, 0))
        link = {
            "type": edge["type"],
            "source": a,
            "target": b,
            "from": labels[a][:100],
            "to": labels[b][:100],
            "anchor": labels[root][:100],
            "distance": distance + cost,
            "confidence": _field(edge, "confidence"),
        }
        # A method can have many unrelated call sites. Its other evidence is
        # not evidence for this specific edge, even if the labels match.
        ids = [ref for ref in _ids(edge) if ref not in rejected]
        if not ids:
            ids = [ref for ref in _ids(nodes[target]) if ref not in rejected]
            link["reference"] = "node"
        else:
            link["reference"] = "edge"
        owner = _field(nodes[a], "service_id") or _field(nodes[b], "service_id")
        missing = [ref for ref in ids if ref not in locations]
        if missing or not ids:
            result = _hit(nodes[target], owner)
            result.pop("ids", None)
            if missing:
                result["ids"] = missing[:3]
            results.append(dict(result, link=link))
        for ref in ids:
            if ref in locations:
                item = _hit(locations[ref], owner)
                item.update(link=link, label=labels[target], node_id=target)
                linked_ids.add(ref)
                results.append(item)
    return results, linked_ids


def graph_hits(objects, tool, query="", *, server=""):
    """Rank all typed GraphTools results before compacting. Never retain snippets or commands."""
    if tool == "kb_system_graph":
        # A resolved root can supply a lookup key for an existing SCM provider.
        # Neither suggested next_calls nor clone URLs are grants to execute or fetch.
        roots = {}
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("status") != "ready":
                continue
            for node in _items(obj, "services"):
                repo, service = _field(node, "repository"), _field(node, "id")
                if (
                    node.get("role") != "root"
                    or _excluded(node)
                    or not SLUG.fullmatch(repo)
                    or ".." in repo
                    or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,160}", service)
                ):
                    continue
                roots[service, repo] = _hit(
                    dict(
                        type="Service",
                        id=service,
                        name=_field(node, "name"),
                        repository=repo,
                        commit=_field(node, "commit"),
                    )
                )
        return list(roots.values())[:MAX_HITS]
    if not _graph_kind(server, tool):
        return []
    keywords = terms(query if isinstance(query, str) else "")
    hits = {}

    def add(hit):
        if not (hit["service"] or hit["repository"] or hit.get("ids")):
            return
        key = (
            hit["service"],
            hit["repository"],
            hit["label"],
            hit.get("file"),
            hit.get("line"),
            tuple(hit.get("ids", ())),
            hit.get("commit"),
            hit.get("evidence_id"),
            hit.get("node_id"),
            tuple(hit.get("link", {}).get(k) for k in ("source", "target", "type")),
        )
        if key not in hits or hit.get("cost", 0) < hits[key].get("cost", 0):
            hits[key] = hit

    def visit(node, owner="", route=None):
        if not isinstance(node, dict) or _excluded(node):
            return
        hit = _hit(node, owner)
        hit.update(route or {})
        add(hit)
        for item in _items(node, "evidence"):
            if _excluded(item):
                continue
            child = _hit(item, hit["service"])
            child["label"] = child["label"] or hit["label"]
            child.update(route or {})
            add(child)

    def dossier(obj, owner="", depth=0):
        if not isinstance(obj, dict) or depth > 2 or _excluded(obj):
            return
        root = obj.get("root")
        service = obj.get("service")
        for node in (service, root):
            if isinstance(node, dict) and not _excluded(node):
                owner = _field(node, "service_id") or owner
                visit(node, owner)
        root_id = _field(root, "id") if isinstance(root, dict) else ""
        routes = _paths(obj, root_id) if root_id else {}
        rejected, allowed = set(), set()
        for edge in _items(obj, "edges"):
            (rejected if _excluded(edge) else allowed).update(_ids(edge))
        rejected.difference_update(allowed)
        linked, linked_ids = _business_links(obj, keywords, rejected)
        for hit in linked:
            hit["service"] = hit["service"] or owner
            add(hit)
        for key in (
            "results",
            "items",
            "operations",
            "related_nodes",
            "nodes",
            "related",
            "services",
            "values",
            "data",
        ):
            for node in _items(obj, key):
                route = None
                if key == "nodes" and routes:
                    route = routes.get(_field(node, "id"))
                    if route is None:
                        continue
                if rejected and _ids(node):
                    node = dict(
                        node, evidence_ids=[ref for ref in _ids(node) if ref not in rejected]
                    )
                visit(node, owner, route)
        skip = rejected | linked_ids
        for item in _items(obj, "evidence"):
            if _field(item, "id") not in skip:
                visit(item, owner)
        for key in ("dependencies", "business", "data_model", "data", "result"):
            if key in ("data", "result") and isinstance(obj.get(key), dict):
                visit(obj[key], owner)
            dossier(obj.get(key), owner, depth + 1)

    for obj in (
        v for result in objects for v in (result if isinstance(result, list) else [result])
    ):
        if isinstance(obj, dict) and not _excluded(obj):
            add(_hit(obj))
            dossier(obj)

    def priority(hit):
        return (
            _relevance(hit, keywords)
            + 5 * bool(hit.get("file"))
            + 2 * bool(hit.get("ids"))
            + bool(hit["repository"])
        )

    return heapq.nlargest(MAX_HITS, hits.values(), key=priority)


def code_path(path):
    p = PurePosixPath(path)
    return (
        not p.is_absolute()
        and not re.search(r"[:\\\x00-\x1f]", path)
        and p.suffix.lower() in CODE
        and not any(part.startswith(".") for part in p.parts)
    )


def slug(label):
    return label.rstrip("/").split("/")[-1].removesuffix(".git").casefold()


def _repository_terms(services, methods, symbols, paths):
    """Names for SCM metadata search. Do not construct a clone URL from them."""
    yield from services
    names = [*(PurePosixPath(p).stem for p, _ in paths), *methods, *symbols]
    for symbol in names:
        for component in symbol.split("."):
            if not re.fullmatch(r"[A-Z][A-Za-z0-9]{2,100}", component):
                continue
            root = re.sub(
                r"(Handler|Controller|Service|Listener|Processor|Consumer|Impl|Facade|Manager)+$",
                "",
                component,
            )
            if root and len(root) >= 3 and root != component:
                yield re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", root).lower()
            yield component


_PROJECT = ("projectkey", "project", "workspace", "organization", "owner")
_REPOSITORY = (
    "repositoryslug",
    "reposlug",
    "slug",
    "repositoryname",
    "reponame",
    "repository",
    "repo",
)
_SEARCH = (
    "keyword",
    "keywords",
    "query",
    "searchterm",
    "searchtext",
    "searchquery",
    "search",
    "name",
    "filter",
    "term",
    "text",
    "q",
)


def _similar(key, identifier):
    return key.casefold() == identifier.casefold() or (
        len(key) >= 3
        and bool(
            re.search(
                r"(^|[-_.])" + re.escape(key.casefold()) + r"($|[-_.])", identifier.casefold()
            )
        )
    )


def _project_key(args):
    return next(
        (
            v
            for k, v in args.items()
            if k.replace("_", "").casefold() in _PROJECT and isinstance(v, str)
        ),
        "",
    )


def _scm_keys(source, receipts, repo, fuzzy):
    """A directory's identifiers are meaningful only on the server that returned them."""
    project, _, name = repo.rpartition("/")
    projects, names = {}, set()
    for e in receipts:
        if e["code"] or e["source"] != source:
            continue
        directory = e.get("scm_index") or {}
        projects.update(directory.get("project", {}))
        for label in directory.get("repository", {}):
            owner, _, slug = label.rpartition("/")
            owner = owner or _project_key(e["action"].get("arguments", {}))
            if project and owner.casefold() != project.casefold():
                continue
            if owner and (slug.casefold() == name.casefold() or (fuzzy and _similar(name, slug))):
                names.add((owner, slug))
    exact = {(p, n) for p, n in names if n.casefold() == name.casefold()}
    if len(exact or names) == 1:
        return next(iter(exact or names))
    if project:
        return project, name
    if len(projects) == 1:
        return next(iter(projects)), name
    relevant = [
        p
        for p, title in projects.items()
        if _similar(p, name) or _similar(name, title.replace(" ", "-"))
    ]
    return (relevant[0] if len(relevant) == 1 else ""), name


def _params(schema, pairs):
    args = {}
    props = schema.get("properties", {})
    for k, value in pairs:
        if k and value:
            if not isinstance(props[k], dict) or props[k].get("type", "string") != "string":
                return None
            args[k] = value
    if set(schema.get("required", [])) <= args.keys():
        return args


def repo_lookup(catalog, repo, sources=None, receipts=(), *, fuzzy=False):
    """Read metadata in order: qualified repository, SCM search, scoped list, project discovery."""
    for source, entry in catalog.items():
        tools = entry.get("tools", {})
        if not tools:
            continue
        provider = (sources or {}).get(source, {}).get("server", source)
        project, name = _scm_keys(source, receipts, repo, fuzzy)
        direct, searches, scoped, projects = [], [], [], []
        needs_project = False
        for tool, spec in tools.items():
            kind = scm_tool(provider, tool)
            if not kind or not _read_only(tool):
                continue
            schema = spec.get("schema", {})
            project_arg = _parameter(schema, _PROJECT)
            keyword = _parameter(schema, _REPOSITORY + _SEARCH)
            job = {"source": source, "action": "call", "tool": tool}
            if kind == "project":
                if not project and words(tool) & {"list", "find", "search", "projects"}:
                    args = _params(schema, [(keyword, name)])
                    if args is not None:
                        projects.append(dict(job, arguments=args))
                continue
            if project_arg and not project:
                needs_project = True
            # A list API without a search field can still yield an exact slug and SSH address.
            if not keyword and not words(tool) & {"list", "repositories", "repos"}:
                continue
            args = _params(schema, [(project_arg, project), (keyword, name)])
            if args is None:
                continue
            bucket = (
                direct if keyword and project_arg and project else searches if keyword else scoped
            )
            bucket.append(dict(job, arguments=args))
        yield from direct
        yield from searches
        yield from scoped
        if needs_project:
            yield from projects


def _repository_matches(catalog, sources, candidates, receipts, keys, offer, priority):
    """A fuzzy match is usable only inside one unambiguous metadata lookup."""
    for pos, key in enumerate(keys[:3]):
        for raw in repo_lookup(catalog, key, sources, receipts, fuzzy=True):
            requested = {k: v for k, v in raw.items() if k != "source"}
            receipt = next(
                (
                    e
                    for e in receipts
                    if not e["code"] and e["source"] == raw["source"] and e["action"] == requested
                ),
                None,
            )
            if not receipt:
                offer(priority - pos, raw, None, "поиск репозитория по подсказке " + key)
                continue
            viable = set(receipt.get("repositories", [])) & candidates.keys()
            matches = {
                name for name in viable if _similar(key, slug(candidates[name].get("url", "")))
            }
            exact = {
                name for name in matches if key.casefold() == slug(candidates[name].get("url", ""))
            }
            if len(exact or matches) == 1:
                return exact or matches
    return set()


# Search aliases are local code vocabulary, not observations about this incident.
_DOMAIN = (
    (r"плат[её]ж|оплат", "payment"),
    (r"списа|дебет", "charge debit"),
    (r"двойн|дважды|дубл|повтор|идемпот", "duplicate idempotency retry"),
    (r"проводк|зачисл", "posting ledger"),
    (r"кредит|займ", "loan credit"),
    (r"погаш|гашени", "repayment"),
    (r"задолж|долг|просроч", "debt"),
    (r"распредел", "distribution distr"),
    (r"процент|ставк", "interest rate"),
    (r"график", "schedule"),
    (r"штраф|пени|просроч", "penalty overdue"),
    (r"комисси", "fee commission"),
    (r"лимит", "limit"),
    (r"баланс|остат", "balance"),
    (r"сч[её]т", "account"),
    (r"возврат|сторн|отмен", "refund reversal"),
    (r"подписк", "subscription"),
    (r"событи|очеред|публикац", "event outbox"),
    (r"перевод", "transfer"),
    (r"договор", "contract"),
    (r"статус|завис", "status pending"),
    (r"отказ|отклон", "reject decline"),
)


def _code_queries(text, initial):
    aliases = [eng for pattern, eng in _DOMAIN if re.search(r"\b(?:" + pattern + ")", text, re.I)]
    return list(
        dict.fromkeys(
            v
            for v in (" ".join(aliases[:6]), initial.strip()[:240], "handler service process")
            if v
        )
    )


def _parameter(schema, names):
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        return None
    required = schema.get("required", [])
    matches = {k: k.replace("_", "").casefold() for k in props if isinstance(k, str)}
    return min(
        (k for k in matches if matches[k] in names),
        key=lambda k: (k not in required, names.index(matches[k])),
        default=None,
    )


def _graph_jobs(server, tools, kind, args):
    aliases = {
        "query": (
            "query",
            "searchquery",
            "searchtext",
            "searchterm",
            "text",
            "search",
            "term",
            "keyword",
            "symbol",
            "name",
            "q",
            "servicename",
            "serviceid",
            "service",
        ),
        "service": ("service", "serviceid", "servicename", "name", "id"),
        "evidence_ids": ("evidenceids", "ids", "evidenceid", "id"),
    }
    key, value = next(iter(args.items()))
    for tool, spec in tools.items():
        if _graph_kind(server, tool) != kind:
            continue
        schema = spec.get("schema", {})
        target = _parameter(schema, aliases[key])
        if not target:
            continue
        props = schema["properties"]
        if not isinstance(props[target], dict):
            continue
        scalar = key != "evidence_ids" or not target.lower().endswith("ids")
        if props[target].get("type", "string" if scalar else "array") != (
            "string" if scalar else "array"
        ):
            continue
        for argument in value if key == "evidence_ids" and scalar else [value]:
            params = {target: argument}
            if kind == "code_graph_search" and isinstance(props.get("limit"), dict):
                maximum = props["limit"].get("maximum", 200)
                if type(maximum) is int and maximum > 0:
                    params["limit"] = min(maximum, 200)
            if set(schema.get("required", [])) <= params.keys():
                yield tool, params


def read_target(e):
    job = e["action"]
    if e["code"] or not e.get("out", "").strip():
        return None
    if e.get("code_ref"):
        return e["code_ref"]["path"]
    if job["action"] == "read" and e.get("git") and code_path(job["path"]):
        return job["path"]


_ROW = re.compile(r"^([^:\n]+):(\d{1,8}): (.*)$", re.M)
_CALL = re.compile(r"\b([a-zA-Z]\w*)\.(\w+)\s*\(")
_UTILITY = {
    "log",
    "logger",
    "objects",
    "math",
    "system",
    "string",
    "optional",
    "assertions",
    "list",
    "map",
    "set",
    "collections",
    "arrays",
    "stream",
    "out",
    "responseentity",
}
_METHOD = {"toString", "equals", "hashCode", "get", "set", "build", "builder", "stream", "size"}


def _links(text, fallback):
    """Conservative lexical Java/Kotlin navigation. A call still requires a source read."""
    for _, _, line in _ROW.findall(text):
        line = line.split("//", 1)[0]
        if line.lstrip().startswith(("#", "/*", "*", "import ", "package ")):
            continue
        for receiver, method in _CALL.findall(line):
            if (
                receiver.casefold() not in _UTILITY
                and method not in _METHOD
                and not re.match(r"^(get|set)[A-Z]", method)
            ):
                yield receiver + "." + method, "вызов"
        if fallback and (name := declared(line)):
            m = re.search(r"\b" + re.escape(name) + r"\s*\(", line, re.I)
            if m and len(name) > 4 and name not in ("handle", "apply", "accept"):
                yield line[m.start() : m.start() + len(name)], "поиск вызывающего кода"


_SUPPORT_PATH = re.compile(
    r"(?i:(?:^|/)(?:tests?|testfixtures|fixtures?|mocks?|stubs?|fakes?)(?:/|[._-]))"
    r"|(?:^|/)(?:Test|Mock|Stub|Fake|Fixture)[A-Z][^/]*\."
    r"|(?:^|/)[^/]*(?:Test(?:Case|s)?|Mock|Stub|Fixture|Fake)\."
)
_PYTHON_IMPORT = re.compile(r"^\s*from\s+([a-zA-Z_]\w*(?:\.\w+)*)\s+import\s+([a-zA-Z_]\w*)\b")


def _support_path(path):
    """Test helpers can point at the implementation, but cannot stand in for it."""
    name = PurePosixPath(path).stem
    return bool(_SUPPORT_PATH.search(path) or name.endswith(("_test", "_stub", "_mock")))


def harness_entry(source, path, paths):
    """Recognize a configured test driver, unless the user or fixture points to it."""
    checks = source.get("checks")
    if not isinstance(checks, dict) or any(("/" + path).endswith("/" + p) for p, _ in paths):
        return False
    fixture = source.get("fixture")
    if isinstance(fixture, dict) and fixture.get("path") == path:
        return False
    return any(
        isinstance(arg, str) and not arg.startswith(("-", "/")) and str(PurePosixPath(arg)) == path
        for command in checks.values()
        if isinstance(command, list)
        for arg in command
    )


def _follow(owned, reads, keywords, offer, fallback, paths=()):
    visited = defaultdict(set)
    for e in reads:
        a = e["action"]
        if e.get("git") and a["action"] == "read":
            key = (e["source"], a.get("revision", ""), a["path"])
            start = a.get("line", 1)
            visited[key].update(range(start, start + 40))
    for e in reversed(owned):
        action = e["action"]
        if e["code"] or not e.get("git") or action["action"] != "search":
            continue
        revision = action.get("revision", "")
        raw = {"source": e["source"], "action": "read"}
        if revision:
            raw["revision"] = revision
        rows = _ROW.findall(e["out"])
        if paths:
            rows.sort(key=lambda row: not any(("/" + row[0]).endswith("/" + p) for p, _ in paths))
        for path, number, line in rows:
            if not code_path(path):
                continue
            if int(number) in visited[e["source"], revision, path]:
                continue
            same_source = any(row["source"] == e["source"] for row in reads)
            named = any(("/" + path).endswith("/" + p) for p, _ in paths)
            if not named and path.endswith(".py") and (imp := _PYTHON_IMPORT.match(line)):
                module, symbol = imp.groups()
                filename = module.replace(".", "/") + ".py"
                if (
                    len(filename) + len(symbol) < 240
                    and not _support_path(filename)
                    and terms(module + " " + symbol) & terms(action["query"])
                    and not any(
                        row["source"] == e["source"]
                        and ("/" + read_target(row)).endswith("/" + filename)
                        for row in reads
                    )
                ):
                    search = dict(raw, action="search", query=filename + "#" + symbol)
                    offer(144, search, e, "найти реализацию импортированного обработчика")
                continue
            if not named and _support_path(path):
                continue
            if same_source and not named:
                query = action["query"].rsplit("#", 1)[-1].rsplit(".", 1)[-1].casefold()
                if query not in line.casefold() or line.lstrip().startswith(("//", "#", "*")):
                    continue
            target = next(
                (
                    n
                    for p, n in paths
                    if ("/" + path).endswith("/" + p)
                    and n not in visited[e["source"], revision, path]
                ),
                0,
            )
            if named and not target and visited[e["source"], revision, path]:
                continue
            read = dict(raw, path=path, line=max(1, (target or int(number)) - 4))
            if offer(
                155 if named or (not same_source and not paths) else 88,
                read,
                e,
                "строка из поиска в исходниках",
            ):
                break
    for e in reversed(reads):
        if not e.get("git"):
            continue
        revision = e["action"].get("revision", "")
        resolved = set()
        for link in e.get("java_links", []):
            relation, signature = link["kind"], link["signature"]
            path, number = link["path"], link["line"]
            if not code_path(path) or not path.endswith(".java"):
                continue
            if _support_path(path) and not any(("/" + path).endswith("/" + p) for p, _ in paths):
                continue
            resolved.add(signature.split("#")[-1].partition("(")[0])
            if number in visited[e["source"], revision, path]:
                continue
            priority = {"CALLS": 108, "OVERRIDES": 104, "DECLARES": 86}.get(relation)
            if not priority:
                continue
            raw = dict(source=e["source"], action="read", path=path, line=max(1, number - 4))
            if revision:
                raw["revision"] = revision
            reason = f"javac {relation} {signature} из строки {link['at']}"
            if relation == "OVERRIDES":
                reason += ", проверить активную реализацию"
            offer(priority + min(12, 3 * len(keywords & terms(signature))), raw, e, reason)
        for query, reason in _links(e["out"], fallback):
            if not fallback and query.rsplit(".", 1)[-1] in resolved:
                continue
            priority = 76 if reason == "вызов" else 58
            raw = {"source": e["source"], "action": "search", "query": query[:240]}
            if revision := e["action"].get("revision"):
                raw["revision"] = revision
            offer(priority + min(8, 2 * len(keywords & terms(query))), raw, e, reason + " " + query)
    return visited


def _linked_graph(evidence, keywords):
    """Reattach a resolved location only to the same server's requested graph ID."""
    references = {}
    for row in evidence:
        if row["code"]:
            continue
        job = row["action"]
        args = job.get("arguments", {})
        requested = next(
            (
                v
                for k, v in args.items()
                if k.replace("_", "").lower() in {"evidenceids", "ids", "evidenceid", "id"}
            ),
            [],
        )
        if isinstance(requested, str):
            requested = [requested]
        for hit in row.get("graph_hits", []):
            server = row["source"]
            ref = hit.get("evidence_id")
            if (
                _graph_kind(server, job.get("tool", "")) == "code_graph_evidence"
                and isinstance(requested, list)
                and ref in requested
                and (server, ref) in references
            ):
                parent = references[server, ref]
                hit = dict(
                    hit,
                    link=parent["link"],
                    service=hit["service"] or parent["service"],
                    label=hit["label"] or parent["label"],
                )
            if hit.get("link"):
                for key in hit.get("ids", []):
                    previous = references.get((server, key))
                    if previous is None or _relevance(hit, keywords) > _relevance(
                        previous, keywords
                    ):
                        references[server, key] = hit
            yield row, hit


def _request(q):
    # Memory hints are search suggestions. They cannot impose an extra checkout or file.
    prompt = q.get("code_hints") or ""
    quote = q.get("quote", "")
    text = prompt if quote in prompt else prompt + "\n" + quote
    return "\n".join([text, *q.get("required_symbols", []), *q.get("source_symbols", [])])


def _aliases(name, src, catalog):
    aliases = {slug(src.get("url", ""))}
    if "evidence" not in catalog.get(name, {}):
        aliases.update({slug(name), slug(src.get("description", ""))})
    return aliases - {""}


def _project_matches(repo, src):
    project, _, name = repo.rpartition("/")
    if not project:
        return True
    address = src.get("url", "").rstrip("/").replace(":", "/")
    return (
        ("/" + address)
        .casefold()
        .removesuffix(".git")
        .endswith("/" + project.casefold() + "/" + slug(name))
    )


def _requested_repo(repo, name, sources, catalog, bitbucket):
    src = sources.get(name, {})
    # A harness folder with the same basename is not proof of Bitbucket identity.
    if (name in {"workspace", "current-worktree"} or src.get("local_project")) and (
        bitbucket or "/" in repo
    ):
        if not remote_url(src.get("url")) and repo != name:
            return False
    return slug(repo) in _aliases(name, src, catalog) and _project_matches(repo, src)


def _repo_read(repo, row, sources, catalog, bitbucket):
    if not repo:
        return True
    ref = row.get("code_ref")
    if ref:
        actual = ref.get("repository", "")
        if "/" not in actual and (project := _project_key(row["action"].get("arguments", {}))):
            actual = project + "/" + actual
        return slug(repo) == slug(actual) and _project_matches(repo, {"url": actual})
    return _requested_repo(repo, row["source"], sources, catalog, bitbucket)


def _covers(row, path, line):
    start = row["action"].get("line") or (row.get("code_ref") or {}).get("line") or 1
    actual = read_target(row)
    if not ("/" + actual).endswith("/" + path):
        return False
    if not line:
        return True
    numbers = {int(n) for p, n, _ in _ROW.findall(row["out"]) if p == actual}
    return line in numbers if numbers else start <= line < start + 40


def pending_targets(catalog, sources, evidence, q):
    """What explicit repository/file requests still have no source read in this question?"""
    text = _request(q)
    _, repos, _, paths = _targets(text)
    paths = [p for p in paths if source_focus.accepts(q, p[0])]
    bindings = _repo_paths(text, repos, paths)
    bitbucket = bool(re.search(r"\b(?:bitbucket|битбакет)", text, re.I))
    reads = [
        row
        for row in evidence
        if row["owner"] == q["id"]
        and read_target(row)
        and source_focus.accepts(q, read_target(row))
    ]
    missing = []
    if (checkout := q.get("requested_checkout")) and not any(
        e["source"] == checkout and e.get("git") for e in reads
    ):
        missing.append(checkout)
    scoped = {}
    for repo in repos or [""]:
        scoped[repo] = [e for e in reads if _repo_read(repo, e, sources, catalog, bitbucket)]
        if repo and not scoped[repo]:
            missing.append(repo)
    for path, line in paths:
        owners = [r for r in scoped if not bindings or (path, line) in bindings[r]]
        if not any(_covers(e, path, line) for r in owners for e in scoped[r]):
            label = path + (":" + str(line) if line else "")
            if bindings:
                label = ", ".join(owners) + " · " + label
            missing.append(label)
    return list(dict.fromkeys(missing))


def next_step(catalog, sources, evidence, q, initial, *, fallback, permitted=None, ssh_base=None):
    """Best untried action from current receipts, subject to coordinator budgets."""
    owned = [e for e in evidence if e["owner"] == q["id"]]
    seen = {(e["source"], dump(e["action"])) for e in evidence}
    reads = [e for e in owned if read_target(e) and source_focus.accepts(q, read_target(e))]
    text = _request(q)
    services, repos, methods, paths = _targets(text)
    if q.get("plsql_only"):
        methods = list(dict.fromkeys([*q.get("required_symbols", []), *methods]))
    paths = [p for p in paths if source_focus.accepts(q, p[0])]
    bindings = _repo_paths(text, repos, paths)
    bitbucket = bool(re.search(r"\b(?:bitbucket|битбакет)", text, re.I))
    checkout = q.get("requested_checkout")
    if repos:
        reads = [
            e
            for e in reads
            if e["source"] == checkout
            or any(_repo_read(r, e, sources, catalog, bitbucket) for r in repos)
        ]
    text = _URL.sub(" ", " ".join([text, *q.get("hints", [])]))
    symbols = list(dict.fromkeys(SYMBOL.findall(text)))
    initial = initial or ""
    keywords = terms(text + " " + initial)
    required = q.get("code_required", False)
    domain_queries = _code_queries(text, initial)
    options = {}

    def offer(priority, raw, receipt, reason):
        source = raw["source"]
        if source not in catalog or sources.get(source, {}).get("auto_reads") is False:
            return False
        src = sources.get(source, {})
        if raw.get("action") == "read" and (
            harness_entry(src, raw.get("path", ""), paths)
            or not source_focus.accepts(q, raw["path"])
        ):
            return False
        if (
            repos
            and source != checkout
            and src.get("kind") == "git"
            and not any(
                _requested_repo(repo, source, sources, catalog, bitbucket) for repo in repos
            )
        ):
            return False
        job = {k: v for k, v in raw.items() if k != "source"}
        if permitted and not permitted(source, job):
            return False
        key = (source, dump(job))
        if key in seen:
            return False
        if key not in options or priority > options[key][0]:
            origin = (receipt.get("id", "") + " ") if receipt else ""
            options[key] = priority, dict(raw, artifact=(origin + reason)[:300])
        return True

    def graph_call(priority, source, tool, args, receipt, reason):
        entry = catalog.get(source, {})
        if entry.get("kind") == "graph_http" and tool == "code_graph_search":
            offer(
                priority,
                dict(source=source, action="search", query=args["query"][:240]),
                receipt,
                reason,
            )
        provider = sources.get(source, {}).get("server", source)
        for name, params in _graph_jobs(provider, entry.get("tools", {}), tool, args):
            raw = {"source": source, "action": "call", "tool": name, "arguments": params}
            offer(priority + int(tool == name), raw, receipt, reason)

    def service_for(e, h):
        args = e["action"].get("arguments", {})
        sid = h.get("service") or next(
            (
                v
                for k, v in args.items()
                if k.replace("_", "").lower()
                in {"service", "serviceid", "servicename", "id", "name"}
            ),
            "",
        )
        return sid if isinstance(sid, str) else ""

    graph = list(_linked_graph(evidence, keywords))
    if not reads:
        for service in services:
            for source in catalog:
                graph_call(
                    113,
                    source,
                    "code_graph_service",
                    {"service": service},
                    None,
                    "сервис из запроса",
                )
        probes = list(
            dict.fromkeys(
                [*methods, *services, *(PurePosixPath(p).stem for p, _ in paths), *symbols]
            )
        )
        probes = probes or ([initial] if not graph and initial else [])
        for index, term in enumerate(probes[:5]):
            # New symbols remain eligible even after earlier misses. Once an actual
            # location appears in the graph, give the targeted read priority.
            priority = 42 if graph else 105 - index * 12
            for source in catalog:
                graph_call(
                    priority,
                    source,
                    "code_graph_search",
                    {"query": term},
                    None,
                    "поиск символа в графе",
                )

    visited = _follow(owned, reads, keywords, offer, fallback, paths)
    failed = {
        e["source"]
        for e in evidence
        if e["code"]
        and e["action"]["action"] == "clone"
        and "version" not in catalog.get(e["source"], {})
        and not re.search(
            r"permission denied|publickey|load key|bad permissions|identity file",
            e.get("error", ""),
            re.I,
        )
    }
    candidates = {}
    for name, src in sources.items():
        if (
            src["kind"] != "git"
            or name not in catalog
            or name in failed
            or src.get("auto_reads") is False
        ):
            continue
        # An unusable HTTPS location in the graph must not mask Bitbucket's SSH metadata.
        if "evidence" in catalog[name] and "version" not in catalog[name]:
            try:
                if not ssh_url(src.get("url", ""), ssh_base):
                    continue
            except ValueError:
                continue
        candidates[name] = src
    indexed = defaultdict(list)
    for name, src in candidates.items():
        for alias in _aliases(name, src, catalog):
            indexed[alias].append(name)

    def matching(repo):
        result = {}
        for key in indexed[slug(repo)]:
            src = candidates[key]
            if not _project_matches(repo, src):
                continue
            url = src.get("url", "")
            # Repeated discovery of the same transport is not a second repository.
            # Keep different hosts, ports and projects distinct.
            try:
                address = ssh_url(url, ssh_base) or url
            except ValueError:
                address = url
            priority = (
                "version" in catalog[key],
                "evidence" not in catalog[key],
                not url.startswith("https://"),
            )
            address = address or key
            if address not in result or result[address][0] < priority:
                result[address] = priority, key
        return [key for _, key in result.values()]

    configured = [k for k in candidates if "evidence" not in catalog[k]]
    read_sources = {e["source"] for e in reads}
    if not reads or repos or paths or (checkout and checkout not in read_sources):
        # A supplied slug is a lookup key, never a clone address. Resolve it
        # against configured projects or typed SCM metadata before touching Git.
        targets = set()
        scoped_paths = defaultdict(set)
        for repo in repos:
            matched = [
                name
                for name in matching(repo)
                if _requested_repo(repo, name, sources, catalog, bitbucket)
            ]
            if not matched:
                for raw in repo_lookup(catalog, repo, sources, evidence):
                    offer(132, raw, None, "метаданные репозитория из запроса " + repo)
            if len(matched) == 1:
                targets.update(matched)
                if bindings:
                    scoped_paths[matched[0]].update(bindings[repo])
        if not repos:
            for name in candidates:
                src = candidates[name]
                aliases = _aliases(name, src, catalog)
                if any(
                    alias
                    and len(matching(alias)) == 1
                    and (
                        alias in {v.casefold() for v in services}
                        or (
                            (paths or methods or symbols)
                            and len(alias) >= 3
                            and alias not in {"git", "code", "src", "app", "workspace"}
                            and re.search(
                                r"(?<![\w.-])" + re.escape(alias) + r"(?![\w-])", text, re.I
                            )
                        )
                    )
                    for alias in aliases
                ):
                    targets.add(name)
            graph_repos = any(h.get("repository") and not h.get("cost") for _, h in graph)
            if not targets and not graph_repos:
                graph_services = [
                    h["service"]
                    for _, h in graph
                    if not h.get("cost")
                    and h.get("service")
                    and SLUG.fullmatch(h["service"])
                    and ".." not in h["service"]
                ]
                keys = list(
                    dict.fromkeys(
                        _repository_terms(services or graph_services, methods, symbols, paths)
                    )
                )
                if required and not keys and not configured and not graph:
                    keys = [
                        v.split()[0]
                        for k, v in _DOMAIN
                        if re.search(r"\b(?:" + k + ")", text, re.I)
                    ]
                targets.update(
                    _repository_matches(
                        catalog,
                        sources,
                        candidates,
                        evidence,
                        keys,
                        offer,
                        108 if services else 39,
                    )
                )
            if (
                not targets
                and len(configured) == 1
                and not graph_repos
                and (paths or methods or symbols)
            ):
                targets.add(configured[0])
            if not targets and paths:
                for _, hit in graph:
                    if hit.get("repository") and len(found := matching(hit["repository"])) == 1:
                        targets.update(found)
                if not targets and not graph_repos:
                    targets.update(configured)
        if checkout in configured and checkout not in read_sources:
            targets.add(checkout)
        for name in sorted(targets, key=lambda n: (n in read_sources, n == checkout, n)):
            pending = [
                (p, n)
                for p, n in paths
                if (not bindings or (p, n) in scoped_paths[name])
                and not any(e["source"] == name and _covers(e, p, n) for e in reads)
            ]
            for path, number in pending:
                if "/" in path and (number or not methods):
                    offer(
                        148,
                        dict(source=name, action="read", path=path, line=max(1, number - 4)),
                        None,
                        "файл и строка из запроса",
                    )
                query = path + ("#" + methods[0].rsplit(".", 1)[-1] if methods else "")
                offer(
                    135,
                    dict(source=name, action="search", query=query[:240]),
                    None,
                    "найти указанный файл в исходниках",
                )
            if name in read_sources:
                continue
            queries = (
                methods
                or [s for s in symbols if s not in services]
                or (domain_queries if required else [initial or q["quote"]])
            )
            for index, query in enumerate(queries[:3]):
                if query:
                    offer(
                        (
                            124
                            if methods or repos or name == checkout or name not in configured
                            else 85
                        )
                        - index,
                        dict(source=name, action="search", query=query[:240]),
                        None,
                        "найти указанный символ в исходниках",
                    )
        if required and not repos and not reads:
            for index, query in enumerate(domain_queries):
                for name in sorted(configured, key=lambda n: -len(terms(n) & terms(query))):
                    offer(
                        (112 if not graph and not services and not targets else 37) - index * 10,
                        dict(source=name, action="search", query=query),
                        None,
                        "поиск реализации по предмету жалобы",
                    )
    opened = {
        (e["source"], service_for(e, {}))
        for e in evidence
        if not e["code"]
        and _graph_kind(e["source"], e["action"].get("tool", "")) == "code_graph_service"
    }
    lookups = {}
    labels = defaultdict(list)
    for e, h in graph:
        if h.get("label"):
            labels[e["source"], service_for(e, h)].append(h["label"])

    for e, hit in graph:
        source = e["source"]
        service = service_for(e, hit)
        # Finish a promising dossier before asking for another equally likely service.
        active = (source, service) in opened
        repo = hit.get("repository")
        relevance = _relevance(hit, keywords)
        score = relevance + (3 if e["owner"] == q["id"] else 0)
        reason = "путь по графу"
        link = hit.get("link")
        focused = bool(link and relevance > 0)
        if link:
            reason += f" {link['from'][:50]} {link['type']} {link['to'][:50]}"
            if focused and link["type"] in {"HANDLED_BY", "CALLS", "GUARDED_BY", "WRITES"}:
                score += 4
        if ref := hit.get("evidence_id"):
            reason += " " + ref[:40]
        if commit := hit.get("commit"):
            reason += " SHA графа " + commit[:12]
        if hit.get("cost"):
            reason += f" ({hit.get('via')}, {hit.get('confidence')}, вес {hit['cost']})"
        if not reads or focused or (fallback and relevance > 0):
            if service:
                args = {"service": service}
                graph_call(60 + score, source, "code_graph_service", args, e, reason)
                for tool in ("code_graph_business_operations", "code_graph_dependencies"):
                    graph_call(22 + score, source, tool, args, e, reason)
                if focused and link["type"] in {"WRITES", "READS", "MAPS_TO", "HAS_COLUMN"}:
                    graph_call(40 + score, source, "code_graph_data_model", args, e, reason)
            if hit.get("ids"):
                graph_call(
                    (70 if active else 55) + score,
                    source,
                    "code_graph_evidence",
                    {"evidence_ids": hit["ids"]},
                    e,
                    reason + ", адрес в коде",
                )
        # A service label alone is not an SCM address. A neighbour is a lead for
        # graph traversal, not permission to check out every dependency.
        if not repo or (hit.get("cost") and not (fallback and hit.get("file") and relevance > 0)):
            continue
        if reads and not ((fallback or focused) and hit.get("file") and relevance > 0):
            continue
        if repos and not any(slug(r) == slug(repo) for r in repos):
            continue
        matches = matching(repo)
        if not matches:
            if repo not in lookups:
                lookups[repo] = list(repo_lookup(catalog, repo, sources, evidence))
            for raw in lookups[repo]:
                offer(
                    (100 if hit.get("file") else 64 if active else 49) + score,
                    raw,
                    e,
                    reason + ", найти репозиторий " + repo,
                )
        if len(matches) != 1:
            continue
        name = matches[0]
        if hit.get("file"):
            path, line = hit["file"], hit["line"]
            # A graph commit identifies the indexed source, not a deployment. Only
            # use a non-default revision when independently bound to this incident.
            ledger = q.get("active") or {}
            deployed = ledger.get("deployed")
            revision = ""
            if commit and deployed == commit and "sha" not in ledger.get("disputed_fields", []):
                if catalog[name].get("version") != deployed:
                    revision = deployed
            elif commit and catalog[name].get("version") not in (None, commit):
                reason += ", строка из другой ревизии"
                score -= 12
            if line not in visited[name, revision, path]:
                raw = {"source": name, "action": "read", "path": path, "line": max(1, line - 4)}
                if revision:
                    raw["revision"] = revision
                offer(94 + score, raw, e, reason + ", проверить строку в исходниках")
        elif not reads:
            hints = [v for v in labels[source, service][:4] if slug(v) != slug(repo)]
            keys = " ".join(dict.fromkeys([*symbols, *hints[:3], initial]))[:240].strip()
            for position, query in enumerate([keys, *(domain_queries if required else [])]):
                if query:
                    raw = {"source": name, "action": "search", "query": query}
                    offer(66 + score - position * 10, raw, e, reason + ", найти реализацию в коде")

    if required and not any(e.get("git") for e in reads) and (not configured or fallback):
        scm_read.propose(catalog, sources, owned, q, repos, methods, offer)
    if fallback and not reads and not repos and len(configured) == 1:
        keys = " ".join(dict.fromkeys([*symbols, initial]))[:240].strip()
        if keys:
            raw = {"source": configured[0], "action": "search", "query": keys}
            offer(10, raw, None, "поиск в явно настроенном репозитории")
    if options:
        return max(options.values(), key=lambda option: option[0])[1]
    return None
