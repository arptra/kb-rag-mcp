"""Structural reads permitted on a test stand during a production incident.

A tool advertising readOnlyHint can still read customer records. Match its entire
contract, then check the concrete arguments again immediately before dispatch.
"""

import math
import re
from urllib.parse import unquote, unquote_plus

from .discovery import scm_tool, words

_LOCAL = {
    "git": {"clone", "search", "read", "test"},
    "files": {"search", "read"},
    "history_files": {"lookup"},
}
_HISTORY = {
    "logs",
    "log",
    "history",
    "audit",
    "audits",
    "trace",
    "traces",
    "tracing",
    "jira",
    "issues",
    "transactions",
    "operations",
    "splunk",
    "kibana",
    "loki",
}
_DB = {"sql", "db", "database", "postgres", "postgresql", "mysql", "oracle", "jdbc"}
_KB = {"kb", "docs", "documents", "knowledge", "wiki", "confluence", "rag"}
_GRAPH = {"graph", "lineage", "codegraph"}
_SCM = {"bitbucket", "git", "scm", "repos", "repository", "repositories"}
_METADATA = re.compile(
    r"(?:(?:db|database|sql|postgres|postgresql|mysql|oracle|jdbc))?"
    r"(?:get|list|describe|show|inspect)"
    r"(?:databases?|schemas?|tables?|views?|columns?|indices|index(?:es)?|constraints?|"
    r"primarykeys?|foreignkeys?|relations?|relationships?|table(?:schema|metadata|columns|"
    r"constraints|indexes|keys|foreignkeys|primarykeys|relations|relationships)|schemas?tables)"
)
_CODE = re.compile(
    r"(?:bitbucket|git|scm|bb)?(?:get|read|fetch|list|find|search|describe|show|browse)"
    r"(?:(?:project)?(?:repos?|repository|repositories)(?:details|metadata)?|projects?|"
    r"branches|branch|commits?|tags?|diffs?|"
    r"changes|code|files?|source|tree|filecontent|filecontents|repositoryfiles?|repositorytree|"
    r"repositoryfilecontent|repositorybranches|blobs?|pullrequests?|pullrequestdiff)"
)
_DOCS = re.compile(
    r"(?:kb|docs|confluence|wiki)?(?:search|list|get|read|find|fetch)"
    r"(?:documents?|docs?|pages?|articles?|chunks?|rules?|polic(?:y|ies)|knowledgebase|specifications?)"
)
# These exact names belong to the external CodeGraph provider. Keep its
# optional cross-project arguments out of the generic graph contract.
CODEGRAPH = {
    "codegraph_explore": (("query",), {"projectPath", "maxFiles"}),
    "codegraph_search": (("query",), {"projectPath", "kind", "limit"}),
    "codegraph_context": (
        ("task", "query"),
        {"projectPath", "limit", "maxNodes", "depth", "maxCode", "includeCode"},
    ),
    "codegraph_callers": (("symbol",), {"projectPath", "file", "limit", "offset"}),
}
_GRAPH_TOOLS = {
    "codegraphsearch",
    "codegraphservice",
    "codegraphevidence",
    "codegraphdependencies",
    "codegraphdatamodel",
    "codegraphbusinessoperations",
    "codegraphoverview",
    "kbsystemgraph",
    "kbfeaturecontext",
}
_SERVICE = re.compile(
    r"(?:codegraph|graph)?(?:list|get|read|find|search|describe|resolve)"
    r"(?:services?|servicedetails|servicemetadata|servicedependencies|servicegraph|dependencies|"
    r"datamodel|evidence|evidences|symbols?|nodes?)"
)
_PAGE = "limit offset start page pagesize cursor maxresults"
_SEARCH = "query q question search text term keyword keywords searchtext searchquery"
_FIELDS = {
    "database": set(
        (
            _PAGE + " database databasename catalog catalogname schema schemaname table tablename "
            "tableschema column columnname view viewname constraint constraintname"
        ).split()
    ),
    "graph": set(
        (
            _PAGE
            + " "
            + _SEARCH
            + " service servicename serviceid name id ids evidenceid evidenceids "
            "nodeid nodetypes table tablename schema direction depth feature startservice maxhops minconfidence "
            "includeunresolved topkperservice"
        ).split()
    ),
    "code": set(
        (
            _PAGE
            + " "
            + _SEARCH
            + " project projectkey workspace organization name slug repository "
            "repositoryslug repositoryname repo reposlug reponame branch ref at commit commitid "
            "sha revision path filepath filename file line startline endline from to pullrequestid"
        ).split()
    ),
    "kb": set(
        (
            _PAGE + " " + _SEARCH + " id documentid pageid chunkid indexid maxtokens topk minscore "
            "service domain documenttype status authority sourcetype sourceversion asof versionscope "
            "updatedfrom updatedto space spacekey title regioncode productkey"
        ).split()
    ),
}
_SQL = re.compile(
    r"/\*|\*/|--|\b(?:select|insert|update|delete|merge|truncate|drop|alter|create|execute|exec|"
    r"grant|revoke|union|pragma|attach|copy|call|explain|show|describe|values|with)\b(?=\s|\()",
    re.IGNORECASE,
)


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{0,159}", value):
        return ""
    return re.sub(r"[._-]", "", value).lower()


def category(source, name):
    """Classify a recognized name for planning. Dispatch additionally requires its schema."""
    return _classify(source, name) or ""


def _classify(source, name):
    key = _key(name)
    if not key or not isinstance(source, dict):
        return
    if source.get("kind") != "mcp" or source.get("role") == "history":
        return
    server = source.get("server", "")
    history = source.get("history_tools", [])
    if not isinstance(server, str) or not isinstance(history, list) or name in history:
        return
    provider = words(server)
    if provider & _HISTORY:
        return
    if _METADATA.fullmatch(key) and not key.endswith(("gettable", "getview", "getdatabase")):
        return "database"
    if name in CODEGRAPH:
        if source.get("role") not in ("data", "database", "logs") and not provider & _DB:
            return "graph"
        return
    if key in _GRAPH_TOOLS:
        return "graph"
    if source.get("role") in ("data", "database") or provider & _DB:
        return
    if (
        _SERVICE.fullmatch(key)
        and (provider & _GRAPH or key.startswith(("graph", "codegraph")) or "service" in key)
    ) or (
        provider & _GRAPH
        and key
        in {
            "search",
            "graphsearch",
            "datamodel",
            "service",
            "dependencies",
            "evidence",
            "overview",
        }
    ):
        return "graph"
    if _CODE.fullmatch(key) and (
        provider & _SCM
        or ("bb" in provider and scm_tool(server, name))
        or key.startswith(("bitbucket", "git", "scm", "bb"))
        or "repository" in key
        or "repositories" in key
    ):
        return "code"
    if (
        key in {"kbsearch", "kbsearchindex", "kbsearchversions", "confluencesearch"}
        or (
            _DOCS.fullmatch(key)
            and (provider & _KB or key.startswith(("kb", "docs", "confluence", "wiki")))
        )
        or (provider & _KB and key == "search")
    ):
        return "kb"


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 8000:
        return False
    decoded = unquote_plus(value)
    return not any(ord(c) < 32 for c in decoded) and not _SQL.search(decoded)


def _value(category, key, value):
    if isinstance(value, list):
        return (
            category == "graph"
            and key in {"ids", "evidenceids", "nodetypes"}
            and 0 < len(value) <= 500
            and all(_text(v) for v in value)
        )
    if type(value) is bool:
        return key == "includeunresolved"
    if type(value) in (int, float):
        return (type(value) is int or math.isfinite(value)) and (
            category != "database" or key in _PAGE.split()
        )
    if not _text(value):
        return False
    if category == "database":
        return bool(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*){0,2}", value)
        )
    if category == "code" and key in {"path", "file", "filename", "filepath"}:
        path = unquote(value)
        return (
            not path.startswith("/")
            and "\\" not in path
            and ".." not in path.split("/")
            and "://" not in path
        )
    return True


def _samples(spec):
    """Do not accept a schema browser that also promises a sample of table data."""
    text = spec.get("description") or ""
    if not isinstance(text, str) or re.search(
        r"(?i)\b(?:sample|preview|example|actual|first|top|raw)\s+(?:\d+\s+)?(?:rows?|data|records?|values?)\b|"
        r"образц\w* (?:данных|записей)|пример\w* строк|перв\w* (?:\d+ )?строк",
        text,
    ):
        return True
    stack = [spec.get("outputSchema", {})]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if any(
                _key(k)
                in {
                    "samples",
                    "samplerows",
                    "sampledata",
                    "samplevalues",
                    "preview",
                    "tabledata",
                    "rows",
                    "records",
                }
                for k in node
            ):
                return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def _flat(field, group, key):
    """No object or alternate payload hidden behind a familiar argument name."""
    options = field.get("anyOf", [field])
    if not isinstance(options, list) or not options:
        return False
    for option in [field, *options]:
        if not isinstance(option, dict) or option.keys() & {
            "properties",
            "additionalProperties",
            "allOf",
            "oneOf",
            "patternProperties",
            "$ref",
        }:
            return False
        kind = option.get("type")
        if kind == "array":
            if group != "graph" or key not in {"ids", "evidenceids", "nodetypes"}:
                return False
        elif kind not in (None, "integer", "number", "string", "boolean", "null"):
            return False
        if option.get("default") is not None and not _value(group, key, option["default"]):
            return False
    return True


def _contract(source, name, spec):
    group = category(source, name)
    if (
        not group
        or not isinstance(spec, dict)
        or spec.get("name", name) != name
        or (spec.get("database") and group != "database" and _key(name) not in _GRAPH_TOOLS)
    ):
        return
    for hints in (spec, spec.get("annotations", {})):
        if (
            not isinstance(hints, dict)
            or hints.get("readOnlyHint", True) is not True
            or hints.get("destructiveHint", False) is not False
        ):
            return
    if group == "database" and _samples(spec):
        return
    schema = spec.get("schema")
    if (
        not isinstance(schema, dict)
        or schema.get("type", "object") != "object"
        or schema.keys() & {"$ref", "anyOf", "oneOf", "allOf", "patternProperties"}
    ):
        return
    props = schema.get("properties", {})
    required = schema.get("required", [])
    if (
        not isinstance(props, dict)
        or not isinstance(required, list)
        or not all(isinstance(k, str) and k in props for k in required)
    ):
        return
    if name in CODEGRAPH:
        primary, optional = CODEGRAPH[name]
        if (
            spec.get("annotations", {}).get("readOnlyHint") is not True
            or spec.get("database")
            or len(required) != 1
            or required[0] not in primary
            or not props.keys() <= (optional | {required[0]})
        ):
            return
        for key, field in props.items():
            if not isinstance(field, dict) or not _flat(field, group, _key(key)):
                return
            if key in {required[0], "projectPath", "file"} and (
                field.get("type") != "string" or field.get("default") is not None
            ):
                return
        return group, props, required
    for key, field in props.items():
        normalized = _key(key)
        if normalized not in _FIELDS[group] or not isinstance(field, dict):
            return
        if not _flat(field, group, normalized):
            return
        if _key(name) == "codegraphdatamodel" and normalized not in {
            "service",
            "serviceid",
            "servicename",
            "table",
            "tablename",
            "schema",
            "limit",
        }:
            return
    return group, props, required


def tool_allowed(source, name, spec):
    """Filter the discovered catalog before it reaches any planner or specialist."""
    return _contract(source, name, spec) is not None


def permitted(source, action, spec=None):
    """Check a normalized job. The caller separately checks incident IDs and synthetic tests."""
    if not isinstance(source, dict) or not isinstance(action, dict):
        return False
    kind, act = source.get("kind"), action.get("action")
    if not isinstance(kind, str) or not isinstance(act, str):
        return False
    if kind in _LOCAL:
        return act in _LOCAL[kind]
    if kind in {"kb_http", "graph_http"}:
        return act == "search" and _text(action.get("query"))
    if kind != "mcp":
        return False
    if act == "discover":
        return set(action) == {"action"}
    if act == "describe":
        return set(action) == {"action", "tool"} and bool(_key(action.get("tool")))
    if act != "call" or set(action) - {"action", "tool", "arguments"}:
        return False
    if action == catalog_job(source, action.get("tool"), spec):
        return True
    contract = _contract(source, action.get("tool"), spec)
    if not contract:
        return False
    category, props, required = contract
    args = action.get("arguments", {})
    if (
        not isinstance(args, dict)
        or not args.keys() <= props.keys()
        or not all(k in args for k in required)
    ):
        return False
    if action.get("tool") in CODEGRAPH:
        # No path override, extra parameters or free-text instruction from an incident.
        value = args.get(required[0])
        return (
            set(args) == set(required)
            and _text(value)
            and len(value) <= 240
            and bool(re.fullmatch(r"[A-Za-z_]+(?:[. ][A-Za-z_]+)*", value))
        )
    return all(_value(category, _key(k), v) for k, v in args.items())


# A fixed query over catalogue views for PostgreSQL/MySQL gateways without a
# usable describe tool. No interpolation, filter, offset or literal from a case.
CATALOG_SQL = (
    "SELECT c.table_schema, c.table_name, c.column_name, c.data_type, k.constraint_name "
    "FROM information_schema.columns c "
    "LEFT JOIN information_schema.key_column_usage k "
    "ON k.table_schema = c.table_schema AND k.table_name = c.table_name "
    "AND k.column_name = c.column_name "
    "WHERE c.table_schema NOT IN ('information_schema','pg_catalog','mysql','performance_schema','sys') "
    "ORDER BY c.table_schema, c.table_name, c.ordinal_position LIMIT 200"
)


def catalog_job(source, name, spec):
    """The SQL tool itself is never part of a production model's catalogue."""
    from .database import SQL_FIELDS, SQL_TOOLS

    if not isinstance(name, str) or not isinstance(spec, dict) or name.lower() not in SQL_TOOLS:
        return
    provider = words(source.get("server", ""))
    if (
        source.get("kind") != "mcp"
        or not spec.get("database")
        or provider & (_HISTORY | {"sqlite", "oracle", "mssql", "clickhouse"})
        or (not provider & _DB and source.get("role") not in {"database", "data"})
        or source.get("role") == "history"
        or name in source.get("history_tools", [])
        or source.get("tool")
        and source["tool"] != name
        or not source.get("auto_reads", True)
    ):
        return
    ann = spec.get("annotations", {})
    if not isinstance(ann, dict) or ann.get("destructiveHint") or ann.get("readOnlyHint") is False:
        return
    schema = spec.get("schema", {})
    if (
        not isinstance(schema, dict)
        or schema.get("type", "object") != "object"
        or set(schema)
        - {
            "type",
            "title",
            "description",
            "properties",
            "required",
            "additionalProperties",
            "$schema",
        }
    ):
        return
    required = schema.get("required", [])
    props = schema.get("properties", {})
    if (
        not isinstance(required, list)
        or len(required) != 1
        or not isinstance(required[0], str)
        or required[0].lower() not in SQL_FIELDS
        or not isinstance(props, dict)
        or list(props) != required
    ):
        return
    field = props[required[0]]
    if (
        not isinstance(field, dict)
        or field.get("type") != "string"
        or set(field) - {"type", "title", "description"}
    ):
        return
    return dict(action="call", tool=name, arguments={required[0]: CATALOG_SQL})


def external_index(src, action):
    key = "read_tool" if action.get("action") == "read" else "tool"
    tool = action.get("tool") or src.get(key)
    return src.get("kind") == "mcp" and isinstance(tool, str) and tool in CODEGRAPH
