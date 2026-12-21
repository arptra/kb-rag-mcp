"""Bounded navigation from typed graph evidence to a checkout. Never execute ticket text."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from .common import clean
from .discovery import remote_url, words

CODE = {".java", ".kt", ".py", ".go", ".rs", ".js", ".ts", ".scala", ".cs", ".sql"}
SLUG = re.compile(r"[\w.-]+(?:/[\w.-]+)?")
SYMBOL = re.compile(r"\b(?:[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*|[a-zA-Z]+(?:[_-][a-zA-Z]+)+)\b")


def graph_hits(objects, tool):
    """Compact typed fields from GraphTools, with no snippets, commands or local root paths."""
    if not tool.startswith("code_graph_"):
        return []
    hits = []

    def field(d, key):
        value = d.get(key)
        return clean(value).strip()[:200] if isinstance(value, str) else ""

    def visit(node, owner=""):
        if not isinstance(node, dict) or len(hits) >= 16:
            return
        meta = node.get("metadata")
        meta = meta if isinstance(meta, dict) else {}
        repo = field(meta, "repository") or field(node, "repository")
        label = field(node, "label")
        if node.get("type") == "Repository":
            repo = repo or label
        if not repo and node.get("type") == "Service":
            address = next(
                (
                    meta.get(k)
                    for k in ("source", "ssh_url", "git_url", "sshCloneUrl", "clone_url")
                    if remote_url(meta.get(k))
                ),
                "",
            )
            if address:
                repo = slug(address)
        if not SLUG.fullmatch(repo) or ".." in repo:
            repo = ""
        sid = field(node, "service_id") or owner
        ids = node.get("evidence_ids")
        hit = {"service": sid, "repository": repo, "label": label}
        if isinstance(ids, list):
            hit["ids"] = [v for v in ids[:3] if isinstance(v, str) and 0 < len(v) <= 160]
        path, line = field(node, "file"), node.get("line")
        if repo and code_path(path) and type(line) is int and 0 < line <= 10_000_000:
            hit.update(file=path, line=line)
        if (sid or repo or hit.get("ids")) and hit not in hits:
            hits.append(hit)
        evidence = node.get("evidence")
        if isinstance(evidence, list):
            for item in evidence[:5]:
                visit(item, sid)

    for obj in objects:
        if not isinstance(obj, dict):
            continue
        visit(obj)
        visit(obj.get("service"))
        visit(obj.get("root"))
        for key in ("results", "items", "evidence", "operations", "related_nodes", "nodes"):
            entries = obj.get(key)
            if isinstance(entries, list):
                for entry in entries[:20]:
                    visit(entry)
    return hits[:16]


def code_path(path):
    p = PurePosixPath(path)
    return (
        not p.is_absolute()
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
    if e["code"] or not e["out"].strip():
        return None
    if e.get("code_ref"):
        return e["code_ref"]["path"]
    if job["action"] == "read" and e.get("git") and code_path(job["path"]):
        return job["path"]


def next_step(catalog, sources, evidence, q, initial, *, fallback):
    """Pick one untried edge. Refresh from receipts after each action, also on resume."""
    owned = [e for e in evidence if e["owner"] == q["id"]]
    seen = [(e["source"], e["action"]) for e in evidence]
    reads = [e for e in owned if read_target(e)]
    if reads and (not fallback or len(reads) >= 3):
        return None

    def fresh(raw):
        job = {k: v for k, v in raw.items() if k != "source"}
        return (raw["source"], job) not in seen

    def graph_call(source, tool, args):
        spec = catalog[source].get("tools", {}).get(tool)
        if not spec:
            return None
        schema = spec["schema"]
        raw = {"source": source, "action": "call", "tool": tool, "arguments": args}
        if (
            set(schema.get("required", [])) <= args.keys()
            and args.keys() <= schema.get("properties", {}).keys()
            and fresh(raw)
        ):
            return raw

    # Prefer question-specific observations to the shared ticket search.
    graph = [e for e in evidence if not e["code"] and e.get("graph_hits")]
    graph.sort(
        key=lambda e: (
            e["action"].get("tool") not in {"code_graph_search", "code_graph_evidence"},
            e["owner"] == "*",
        )
    )
    hits = [(e["source"], h) for e in graph for h in e["graph_hits"]]
    tips = " ".join(q.get("hints", []))
    symbols = list(dict.fromkeys(SYMBOL.findall(tips + " " + q["quote"])))
    for term in symbols[:2]:
        for source in catalog:
            if raw := graph_call(source, "code_graph_search", {"query": term}):
                return raw
    if not hits:
        for source in catalog:
            if raw := graph_call(source, "code_graph_search", {"query": initial}):
                return raw
    # Only expand the primary match. Other candidates remain available to specialists.
    primary = next(((src, h) for src, h in hits if h.get("service")), None)
    if primary:
        src, node = primary
        if raw := graph_call(src, "code_graph_service", {"service": node["service"]}):
            return raw
    if primary:
        hits = [
            (src, h)
            for src, h in hits
            if not h["service"] or (src == primary[0] and h["service"] == primary[1]["service"])
        ]
    if not any(h.get("file") for _, h in hits):
        for src, h in hits:
            if h.get("ids"):
                if raw := graph_call(src, "code_graph_evidence", {"evidence_ids": h["ids"]}):
                    return raw
                break
    # Prefer the service owner over a neighbouring service returned by dependency traversal.
    repos = list(dict.fromkeys(h["repository"] for _, h in hits if h["repository"]))
    if not repos and primary:
        label = primary[1]["service"]
        if SLUG.fullmatch(label):
            repos.append(label)
    candidates = {k: v for k, v in sources.items() if v["kind"] == "git" and k in catalog}
    name = None
    for repo in repos[:3]:
        matches = [
            key
            for key, src in candidates.items()
            if slug(repo) in {slug(key), slug(src.get("description", "")), slug(src["url"])}
            and ("/" not in repo or "/" + repo.split("/")[0].lower() + "/" in src["url"].lower())
        ]
        if len(matches) == 1:
            name = matches[0]
            break
        if not matches:
            for raw in repo_lookup(catalog, repo):
                if fresh(raw):
                    return raw
    if not name and fallback:
        configured = [k for k in candidates if "evidence" not in catalog[k]]
        if len(configured) == 1:
            name = configured[0]
    if not name:
        if primary:
            src, node = primary
            for tool in ("code_graph_business_operations", "code_graph_dependencies"):
                if raw := graph_call(src, tool, {"service": node["service"]}):
                    return raw
        return None

    def read(path, line):
        return {"source": name, "action": "read", "path": path, "line": max(1, line - 4)}

    src = candidates[name]
    names = {slug(src["url"]), slug(src.get("description", "")), slug(name)}
    for _, h in hits:
        if h.get("file") and slug(h["repository"]) in names:
            raw = read(h["file"], h["line"])
            if fresh(raw):
                return raw
    for e in reversed(owned):
        if e["source"] == name and e["action"]["action"] == "search" and not e["code"]:
            for path, line in re.findall(r"^([^:\n]+):(\d+): ", e["out"], re.M):
                if code_path(path):
                    raw = read(path, int(line))
                    if fresh(raw):
                        return raw
                    break
    labels = [h["label"] for _, h in hits if h["label"] and slug(h["label"]) not in names]
    terms = list(dict.fromkeys([*symbols, *labels, initial]))
    query = " ".join(terms[:6])[:240].strip()
    raw = {"source": name, "action": "search", "query": query}
    if query and fresh(raw):
        return raw
    if primary:
        src, node = primary
        if raw := graph_call(src, "code_graph_business_operations", {"service": node["service"]}):
            return raw
    return None
