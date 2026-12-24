"""Only fresh, successful observations can support or contradict a report."""

import json
import re
from pathlib import Path

from .common import clean
from .discovery import words
from .routing import code_path
from .stand import CODEGRAPH

_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_FILE_ROW = re.compile(r"(.+?):\d+: (.*)")
_QUERY = {"query", "question", "sql", "statement", "search", "keyword", "term", "prompt"}
_META = _QUERY | {
    "args",
    "arguments",
    "input",
    "params",
    "parameters",
    "request",
    "echo",
    "filter",
    "filters",
    "metadata",
    "meta",
    "url",
    "links",
    "title",
    "source_url",
    "source_path",
    "schema",
    "columns",
    "score",
    "index_id",
    "document_id",
    "page_id",
    "chunk_id",
    "result_count",
    "row_count",
    "total",
    "count",
    "limit",
    "offset",
    "cursor",
    "success",
    "ok",
    "error",
    "iserror",
    "errors",
    "warnings",
    "duration",
    "elapsed_ms",
}
_SETS = ("results", "items", "rows", "values", "records", "data", "result", "hits")
_EMPTY = re.compile(
    r"(?i)(?:no (?:matching )?(?:results|rows|records|matches)(?: found)?|"
    r"0 (?:rows|records|results)|ничего не найдено|нет (?:данных|результатов|совпадений)|"
    r"(?:query|sql|запрос|echo)\s*[:=].*|(?:error|ошибка)\s*:.*)[.!]?"
)


def _kind(co, name, job, tool, result):
    source = co.sources[name]
    typ = source["kind"]
    if typ == "mcp" and tool in CODEGRAPH:
        return "graph"
    if co.history(name, job):
        return "history"
    if _SHA.fullmatch(str(result.get("version") or "")):
        if typ == "git" and job["action"] == "read" and code_path(job["path"]):
            return "code"
        ref = result.get("code_ref") or {}
        if (
            typ == "mcp"
            and ref.get("revision") == result["version"]
            and ref.get("path")
            and code_path(ref["path"])
        ):
            return "code"
    tokens = words(source.get("server", name) + "_" + tool)
    if typ == "graph_http" or (typ in {"mcp", "files"} and "graph" in tokens):
        return "graph"
    if typ in {"kb_http", "files"} or (
        typ == "mcp" and tokens & {"kb", "knowledge", "rag", "confluence", "wiki", "docs", "rules"}
    ):
        return "kb"
    return "other"


def _local_lines(source, text, report, home):
    # file_action emits one "relative/path:line: content" per hit. If the source
    # also contains the case store, filter each hit rather than losing the whole source.
    location = source.get("path") or source.get("url", "")
    local = Path(location).is_absolute()
    base = Path(location).resolve() if local else None
    if base and base.is_file():
        base = base.parent
    for line in text.splitlines():
        match = _FILE_ROW.fullmatch(line)
        if not match:
            continue
        relative, content = match.groups()
        if report and relative == report.name and not base:
            continue
        if source["kind"] == "git" and not code_path(relative):
            continue
        if base:
            try:
                path = (base / relative).resolve()
                if not path.is_relative_to(base) or path.is_relative_to(home) or path == report:
                    continue
                if report and report.exists() and path.exists() and path.samefile(report):
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
        yield content


def _payload(value, kind):
    """Select the data portion only. Never fall back to the query or result metadata."""
    if isinstance(value, list):
        for item in value:
            yield from _payload(item, kind)
    elif isinstance(value, dict):
        if (
            value.get("error")
            or value.get("isError")
            or value.get("errors")
            or value.get("success") is False
            or value.get("ok") is False
            or value.get("result_count") == 0
            or value.get("row_count") == 0
            or any(value.get(k) == [] for k in _SETS)
        ):
            return
        # A row's "result" or "text" can be a column, not an envelope.
        # Keep the outcome, operation, attempt and revision on the same line.
        event = kind == "history" and any(
            k.lower() in {"op", "operation", "operation_id", "attempt", "attempt_id", "sha"}
            for k in value
        )
        if not event:
            for key in _SETS:
                if key in value:
                    yield from _payload(value[key], kind)
                    return
            for field in ("excerpt", "content", "text", "rule", "record", "snippet", "lines"):
                if field in value:
                    yield from _payload(value[field], kind)
                    return
        if kind in {"kb", "code"}:
            return
        # Structured database rows or graph edges. Do not create evidence from
        # transport fields such as the request arguments or a search score.
        fields = {
            k: v
            for k, v in value.items()
            if k.lower() not in _META and isinstance(v, (str, int, float)) and v != ""
        }
        if fields:
            yield json.dumps(fields, ensure_ascii=False)
        for k, v in value.items():
            if k.lower() not in _META and isinstance(v, (list, dict)):
                yield from _payload(v, kind)
    elif isinstance(value, str):
        yield from value.splitlines()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield str(value)


def _remote_lines(text, kind):
    try:
        yield from _payload(json.loads(text), kind)
    except RecursionError:
        return
    except json.JSONDecodeError:
        # Some MCP servers return several text blocks. Discard incomplete
        # structured replies rather than promoting an echoed parameter to a fact.
        if text.lstrip().startswith(("{", "[")):
            for block in text.splitlines():
                if block.lstrip().startswith(("{", "[")):
                    try:
                        yield from _payload(json.loads(block), kind)
                    except (json.JSONDecodeError, RecursionError):
                        pass
            return
        yield from text.splitlines()


def _select(lines, job, q):
    args = job.get("arguments", {})
    queries = [job.get("query")] + [
        v for key, v in args.items() if key.lower() in _QUERY | {"text"}
    ]
    echoes = {v.strip().casefold() for v in queries if isinstance(v, str)}
    anchors = [q[k].casefold() for k in ("operation", "attempt") if q.get(k)]
    items = []
    for line in lines:
        line = clean(line).rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.casefold() in echoes or _EMPTY.fullmatch(stripped):
            continue
        items.append(line)
    # Preserve the source order whenever possible, especially for code.
    whole = "\n".join(items)
    if len(whole) <= 5500:
        return whole

    def relevance(line):
        return sum(anchor in line.casefold() for anchor in anchors)

    return "\n".join(sorted(items, key=relevance, reverse=True))[:5500].rstrip()


def evidence(co, q):
    """Read receipts for this claim and discovery steps from this verification only."""
    case = co.c
    meta = case.get("verification") or {}
    report = Path(meta["input_path"]).resolve() if meta.get("input_path") else None
    home = case.path.resolve().parent.parent
    facts = []
    for row in case.rows(q["id"]):
        if not row["result"] or row["kind"] not in {"read", "lookup", "call", "search"}:
            continue
        result = case.receipt(row)
        if not result or result["code"] or result.get("id", row["id"]) != row["id"]:
            continue
        intent = json.loads(row["intent"])
        name, job = intent["source"], intent["action"]
        source = co.sources.get(name)
        if not source or job["action"] != row["kind"]:
            continue
        configured = "read_tool" if row["kind"] == "read" else "tool"
        tool = job.get("tool") or source.get(configured) or row["kind"]
        kind = _kind(co, name, job, tool, result)
        if getattr(co, "production", False) and not co.permitted(name, job):
            continue
        if source.get("attachment"):
            positions = result.get("record_numbers")
            if (
                source.get("attachment") is not True
                or source["kind"] != "history_files"
                or row["kind"] != "lookup"
                or job.get("query") == "@fields"
                or not re.fullmatch(r"[a-f0-9]{64}", str(source.get("version", "")))
                or result.get("version") != source["version"]
                or not isinstance(positions, list)
                or not positions
                or any(type(i) is not int or i < 1 for i in positions)
                or sorted(set(positions)) != positions
                or len(positions) != len(result["out"].split("\n"))
            ):
                continue
            # An explicitly selected input report cannot serve as its own evidence.
            path = Path(source["path"])
            try:
                if report and report.exists() and path.samefile(report):
                    continue
            except OSError:
                continue
            lines = _remote_lines(result["out"], kind)
        elif source["kind"] in {"files", "history_files", "git"}:
            lines = _local_lines(source, result["out"], report, home)
        else:
            lines = _remote_lines(result["out"], kind)
        output = _select(lines, job, q)
        if output:
            facts.append(
                dict(
                    id=row["id"],
                    source=name,
                    action=tool,
                    version=str(result.get("version") or ""),
                    kind=kind,
                    output=output,
                )
            )
    return facts


def validate_citations(citations, facts):
    """Only copy provenance from the coordinator's observations, never from the model."""
    if not isinstance(citations, list) or len(citations) > 8:
        raise ValueError("Ожидается список не более чем из восьми цитат")
    known = {fact["id"]: fact for fact in facts}
    checked = []
    for citation in citations:
        if not isinstance(citation, dict):
            raise ValueError("Для цитаты нужны id, quote и side")
        ref, quote, side = (citation.get(k) for k in ("id", "quote", "side"))
        if not isinstance(ref, str) or ref not in known or side not in ("for", "against"):
            raise ValueError("Нужны ID проверки этого утверждения и сторона for или against")
        fact = known[ref]
        if fact.get("action") in CODEGRAPH:
            raise ValueError(
                "Внешний CodeGraph показывает кандидатов. Для цитаты нужен первоисточник."
            )
        if (
            not isinstance(quote, str)
            or not quote.strip()
            or len(quote) > 500
            or quote not in fact["output"]
        ):
            raise ValueError(f"В результате {ref} нет такой дословной цитаты длиной до 500 знаков")
        fields = {k: fact[k] for k in ("id", "source", "action", "version", "kind")}
        checked.append(dict(fields, quote=quote, side=side))
    return checked
