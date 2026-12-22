"""Bounded navigation from typed graph evidence to a checkout. Never execute ticket text."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from pathlib import PurePosixPath

from .code_search import declared, terms
from .common import clean, dump
from .discovery import remote_url, words

CODE = {".java", ".kt", ".py", ".go", ".rs", ".js", ".ts", ".scala", ".cs", ".sql"}
SLUG = re.compile(r"[\w.-]+(?:/[\w.-]+)?")
SYMBOL = re.compile(r"\b(?:[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*|[a-zA-Z]+(?:[_-][a-zA-Z]+)+)\b")


# This is a size bound for one MCP receipt. It does not limit the hypothesis set.
MAX_HITS = 128
_EDGE_COST = {"DECLARED": 1, "HIGH": 2, "MEDIUM": 4, "LOW": 7}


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
    repo = _field(meta, "repository") or _field(node, "repository")
    label = _field(node, "label")
    if node.get("type") == "Repository":
        repo = repo or label
    if not repo and node.get("type") == "Service":
        for key in ("source", "ssh_url", "git_url", "sshCloneUrl", "clone_url"):
            if remote_url(meta.get(key)):
                repo = slug(meta[key])
                break
    if not SLUG.fullmatch(repo) or ".." in repo:
        repo = ""
    service = _field(node, "service_id") or owner
    hit = {"service": service, "repository": repo, "label": label}
    if ids := _ids(node):
        hit["ids"] = ids
    path, line = _field(node, "file"), node.get("line")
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
    return min(24, overlap * 6) - hit.get("cost", 0)


def graph_hits(objects, tool, query=""):
    """Rank all typed GraphTools results before compacting. Never retain snippets or commands."""
    if not tool.startswith("code_graph_"):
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
        for key in ("results", "items", "operations", "related_nodes", "nodes", "related"):
            for node in _items(obj, key):
                route = None
                if key == "nodes" and routes:
                    route = routes.get(_field(node, "id"))
                    if route is None:
                        continue
                visit(node, owner, route)
        rejected, allowed = set(), set()
        for edge in _items(obj, "edges"):
            (rejected if _excluded(edge) else allowed).update(_ids(edge))
        rejected.difference_update(allowed)
        for item in _items(obj, "evidence"):
            if _field(item, "id") not in rejected:
                visit(item, owner)
        for key in ("dependencies", "business", "data_model"):
            dossier(obj.get(key), owner, depth + 1)

    for obj in objects:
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


def repo_lookup(catalog, repo):
    """Only use advertised read metadata tools whose required arguments are known."""
    project, _, name = repo.rpartition("/")
    for source, entry in catalog.items():
        for tool, spec in entry.get("tools", {}).items():
            tokens = words(tool)
            if not (words(source) | tokens) & {
                "bitbucket",
                "scm",
                "git",
                "repository",
                "repositories",
                "repos",
                "repo",
            }:
                continue
            if not tokens & {"repository", "repositories", "repos", "repo"} or tokens & {
                "file",
                "files",
                "content",
                "source",
                "branch",
                "branches",
                "commits",
                "pull",
            }:
                continue
            if not tokens & {"search", "find", "get", "list", "lookup", "describe"}:
                continue
            schema = spec["schema"]
            props = schema.get("properties", {})
            keyword = next(
                (
                    k
                    for k in (
                        "keyword",
                        "query",
                        "name",
                        "search",
                        "filter",
                        "slug",
                        "repositorySlug",
                        "repository_slug",
                        "repo_slug",
                        "repoSlug",
                        "repository",
                        "repo",
                    )
                    if k in props
                ),
                None,
            )
            if not keyword:
                continue
            args = {keyword: name.removesuffix(".git")}
            if project:
                for key in ("project", "projectKey", "project_key", "workspace"):
                    if key in props:
                        args[key] = project
                        break
            if set(schema.get("required", [])) <= args.keys():
                yield {"source": source, "action": "call", "tool": tool, "arguments": args}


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


def _follow(owned, reads, keywords, offer, fallback):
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
        for path, number, line in _ROW.findall(e["out"]):
            if not code_path(path):
                continue
            if int(number) in visited[e["source"], revision, path]:
                continue
            if reads:
                query = action["query"].rsplit(".", 1)[-1].casefold()
                if query not in line.casefold() or line.lstrip().startswith(("//", "#", "*")):
                    continue
                if re.search(r"(?:^|/)tests?/|Test\.", path):
                    continue
            read = dict(raw, path=path, line=max(1, int(number) - 4))
            if offer(88, read, e, "строка из поиска в исходниках"):
                break
    for e in reversed(reads):
        if not e.get("git"):
            continue
        for query, reason in _links(e["out"], fallback):
            priority = 76 if reason == "вызов" else 58
            raw = {"source": e["source"], "action": "search", "query": query[:240]}
            if revision := e["action"].get("revision"):
                raw["revision"] = revision
            offer(priority + min(8, 2 * len(keywords & terms(query))), raw, e, reason + " " + query)
    return visited


def next_step(catalog, sources, evidence, q, initial, *, fallback):
    """Best untried action from current receipts, subject to coordinator budgets."""
    owned = [e for e in evidence if e["owner"] == q["id"]]
    seen = {(e["source"], dump(e["action"])) for e in evidence}
    reads = [e for e in owned if read_target(e)]
    tips = " ".join(q.get("hints", []))
    text = tips + " " + q["quote"]
    symbols = list(dict.fromkeys(SYMBOL.findall(text)))
    initial = initial or ""
    keywords = terms(text + " " + initial)
    options = {}

    def offer(priority, raw, receipt, reason):
        source = raw["source"]
        if source not in catalog:
            return False
        key = (source, dump({k: v for k, v in raw.items() if k != "source"}))
        if key in seen:
            return False
        if key not in options or priority > options[key][0]:
            origin = (receipt.get("id", "") + " ") if receipt else ""
            options[key] = priority, dict(raw, artifact=(origin + reason)[:300])
        return True

    def graph_call(priority, source, tool, args, receipt, reason):
        spec = catalog.get(source, {}).get("tools", {}).get(tool)
        if not spec:
            return
        schema = spec["schema"]
        if (
            set(schema.get("required", [])) <= args.keys()
            and args.keys() <= schema.get("properties", {}).keys()
        ):
            raw = {"source": source, "action": "call", "tool": tool, "arguments": args}
            offer(priority, raw, receipt, reason)

    def service_for(e, h):
        sid = h.get("service") or e["action"].get("arguments", {}).get("service")
        return sid if isinstance(sid, str) else ""

    graph = [(e, h) for e in evidence if not e["code"] for h in e.get("graph_hits", [])]
    if not reads:
        probes = symbols or ([initial] if not graph and initial else [])
        for term in probes:
            # New symbols remain eligible even after earlier misses. Once an actual
            # location appears in the graph, give the targeted read priority.
            priority = 42 if graph else 105
            for source in catalog:
                graph_call(
                    priority,
                    source,
                    "code_graph_search",
                    {"query": term},
                    None,
                    "поиск символа в графе",
                )

    visited = _follow(owned, reads, keywords, offer, fallback)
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
    candidates = {
        k: v for k, v in sources.items() if v["kind"] == "git" and k in catalog and k not in failed
    }
    indexed = defaultdict(list)
    for name, src in candidates.items():
        for alias in {slug(name), slug(src.get("description", "")), slug(src.get("url", ""))}:
            indexed[alias].append(name)
    opened = {
        (e["source"], service_for(e, {}))
        for e in evidence
        if not e["code"] and e["action"].get("tool") == "code_graph_service"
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
        if hit.get("cost"):
            reason += f" ({hit.get('via')}, {hit.get('confidence')}, вес {hit['cost']})"
        if not reads or (fallback and relevance > 0):
            if service:
                args = {"service": service}
                graph_call(60 + score, source, "code_graph_service", args, e, reason)
                for tool in ("code_graph_business_operations", "code_graph_dependencies"):
                    graph_call(22 + score, source, tool, args, e, reason)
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
        if reads and not (fallback and hit.get("file") and relevance > 0):
            continue
        matches = [
            key
            for key in indexed[slug(repo)]
            if "/" not in repo
            or "/" + repo.split("/")[0].lower() + "/" in candidates[key].get("url", "").lower()
        ]
        if not matches:
            if repo not in lookups:
                lookups[repo] = list(repo_lookup(catalog, repo))
            for raw in lookups[repo]:
                offer(
                    (64 if active else 49) + score, raw, e, reason + ", найти репозиторий " + repo
                )
        if len(matches) != 1:
            continue
        name = matches[0]
        if hit.get("file"):
            path, line = hit["file"], hit["line"]
            if line not in visited[name, "", path]:
                raw = {"source": name, "action": "read", "path": path, "line": max(1, line - 4)}
                offer(94 + score, raw, e, reason + ", проверить строку в исходниках")
        elif not reads:
            hints = [v for v in labels[source, service][:4] if slug(v) != slug(repo)]
            keys = " ".join(dict.fromkeys([*symbols, *hints[:3], initial]))[:240].strip()
            if keys:
                raw = {"source": name, "action": "search", "query": keys}
                offer(66 + score, raw, e, reason + ", найти реализацию в коде")

    if fallback and not reads:
        configured = [k for k in candidates if "evidence" not in catalog[k]]
        if len(configured) == 1:
            keys = " ".join(dict.fromkeys([*symbols, initial]))[:240].strip()
            if keys:
                raw = {"source": configured[0], "action": "search", "query": keys}
                offer(10, raw, None, "поиск в явно настроенном репозитории")
    if options:
        return max(options.values(), key=lambda option: option[0])[1]
    return None
