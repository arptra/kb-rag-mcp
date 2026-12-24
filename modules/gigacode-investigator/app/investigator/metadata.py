"""A short, question-local walk over advertised database structure, never table contents."""

import json
import re
import time

from . import stand
from .code_search import terms

_STEPS = {
    "databases": ("listdatabases", "getdatabases", "showdatabases"),
    "schemas": ("listschemas", "getschemas", "showschemas"),
    "tables": (
        "listtables",
        "gettables",
        "showtables",
        "listschematables",
        "getschema",
        "describeschema",
    ),
    "columns": (
        "describetable",
        "gettablecolumns",
        "listcolumns",
        "getcolumns",
        "gettableschema",
        "gettablemetadata",
    ),
    "links": (
        "getforeignkeys",
        "listforeignkeys",
        "gettableforeignkeys",
        "listtableforeignkeys",
        "getrelationships",
        "listrelationships",
        "getrelations",
        "listrelations",
        "listconstraints",
        "getconstraints",
    ),
}
_DATABASE = {"database", "databasename", "catalog", "catalogname"}
_SCHEMA = {"schema", "schemaname", "tableschema"}
_TABLE = {"table", "tablename"}
_GROUPS = (
    (
        ("кредит", "займ", "ссуд", "заем", "ипотек"),
        {"loan", "loans", "credit", "credits", "lending", "mortgage"},
    ),
    (
        ("платеж", "оплат", "погаш", "взнос"),
        {"payment", "payments", "repayment", "repayments", "installment"},
    ),
    (
        ("списан", "проводк", "зачисл"),
        {"posting", "postings", "payment", "payments", "debit", "ledger"},
    ),
    (("договор",), {"contract", "contracts", "agreement", "agreements"}),
    (("график",), {"schedule", "schedules"}),
    (("заявк", "одобр", "отказ"), {"application", "applications", "decision", "decisions"}),
    (("ставк", "процент"), {"rate", "rates", "interest"}),
    (("перевод",), {"transfer", "transfers"}),
    (("комисси",), {"fee", "fees", "commission"}),
    (("карт",), {"card", "cards"}),
    (("счет",), {"account", "accounts"}),
)


def _key(text):
    return re.sub("[_.-]", "", text).lower()


def _topic(q):
    text = q.get("quote", "").casefold().replace("ё", "е")
    for field in ("operation", "attempt", "id"):
        identity = q.get(field)
        if isinstance(identity, str) and identity:
            text = re.sub(r"(?<!\w)" + re.escape(identity.casefold()) + r"(?!\w)", " ", text)
    keywords = {v for v in terms(text) if v.isascii() and v.isalpha() and len(v) > 2}
    for prefixes, synonyms in _GROUPS:
        if any(p in text for p in prefixes):
            keywords.update(synonyms)
    return keywords


def _identifier(value, q):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", value)
        or re.search(r"\d{3}", value)
    ):
        return False
    return value.casefold() not in {
        str(q.get(k, "")).casefold() for k in ("id", "operation", "attempt")
    }


_VISIBILITY = (
    "Только возвращённые метаданные. Права SELECT могут скрывать FK в information_schema. "
    "Неполный ответ или отсутствие строки не доказывает отсутствие связи."
)


def _foreign_keys(out, q, database, schema, table, receipt):
    """Require complete, ordered pairs of columns. Never infer endpoints from the FK name."""
    try:
        data = json.loads(out)
    except (ValueError, TypeError, RecursionError):
        return []
    if isinstance(data, dict):
        root = {_key(k): v for k, v in data.items()}
        if root.get("error") or root.get("truncated") or root.get("hasmore"):
            return []
        if database and any(v != database for k, v in root.items() if k in _DATABASE):
            return []
        data = next(
            (
                root[k]
                for k in ("foreignkeys", "relationships", "constraints", "rows", "results")
                if k in root
            ),
            [],
        )
    if not isinstance(data, list):
        return []
    groups = {}
    invalid = set()
    for raw in data:
        if not isinstance(raw, dict):
            continue
        row = {_key(k): v for k, v in raw.items()}

        def field(*keys, default="", row=row):
            values = [row[k] for k in keys if k in row]
            if not values:
                return default
            return values[0] if all(v == values[0] for v in values) else None

        name = field("constraintname", "fkname", "name")
        if not _identifier(name, q):
            continue
        kind = field("constrainttype", "type")
        if not isinstance(kind, str) or kind.upper().replace("_", " ") not in {"FOREIGN KEY", "FK"}:
            invalid.add(name)
            continue
        db = field(*_DATABASE, "tablecatalog", "sourcedatabase", default=database)
        src = field(*_SCHEMA, "sourceschema", default=schema)
        source = field(*_TABLE, "sourcetable", default=table)
        target_db = field(
            "referencedtablecatalog", "targetdatabase", "referenceddatabase", default=db
        )
        dst = field(
            "referencedtableschema", "referencedschema", "targetschema", "foreigntableschema"
        )
        target = field("referencedtablename", "referencedtable", "targettable", "foreigntable")
        cols = field("columnname", "column", "sourcecolumn", "columns", "sourcecolumns")
        refs = field(
            "referencedcolumnname",
            "referencedcolumn",
            "targetcolumn",
            "foreigncolumnname",
            "referencedcolumns",
            "targetcolumns",
        )
        pos = field("ordinalposition", "position", "ordinal", default=1)
        if not isinstance(cols, list):
            cols = [cols]
        if not isinstance(refs, list):
            refs = [refs]
        if (
            not cols
            or len(cols) != len(refs)
            or type(pos) is not int
            or pos < 1
            or source != table
            or (schema and src != schema)
            or (database and db != database)
            or any(v != "" and not _identifier(v, q) for v in (db, target_db))
            or not all(_identifier(v, q) for v in (src, source, dst, target, *cols, *refs))
        ):
            invalid.add(name)
            continue
        origin = ".".join(v for v in (db, src, source) if v)
        dest = ".".join(v for v in (target_db, dst, target) if v)
        group = groups.setdefault(name, dict(source=origin, target=dest, pairs={}))
        if group["source"] != origin or group["target"] != dest:
            invalid.add(name)
        for i, pair in enumerate(zip(cols, refs, strict=True), pos):
            if i in group["pairs"]:
                invalid.add(name)
            group["pairs"][i] = pair
    result = []
    for name, group in groups.items():
        pairs = group["pairs"]
        if name in invalid or set(pairs) != set(range(1, len(pairs) + 1)):
            continue
        columns, targets = zip(*(pairs[k] for k in sorted(pairs)), strict=True)
        if len(set(columns)) != len(pairs) or len(set(targets)) != len(pairs):
            continue
        result.append(
            dict(
                name=name,
                type="FOREIGN KEY",
                source=group["source"],
                target=group["target"],
                columns=list(columns),
                target_columns=list(targets),
                receipt=receipt,
            )
        )
    return result


def narrative(q):
    reads = q.get("metadata_reads", [])
    if not reads:
        return []
    lines = []
    for row in reads:
        for fk in row.get("foreign_keys", []):
            lines.append(
                f"{fk['receipt']} · {row['source']}/{row['tool']} · {fk['type']} {fk['name']} · "
                f"{fk['source']} ({', '.join(fk['columns'])}) → "
                f"{fk['target']} ({', '.join(fk['target_columns'])})."
            )
        if row.get("limit"):
            lines.append(
                f"{row['id']} · {row['source']} · information_schema, до {row['limit']} строк. "
                "Локальные колонки и имена ограничений не определяют целевую таблицу FK."
            )
    if not any(row.get("foreign_keys") for row in reads):
        lines.append("Направление внешних ключей по доступным полям не подтверждено.")
    lines.append(_VISIBILITY)
    return lines


def _names(out, step, q, database=""):
    """Only take identifiers from the metadata collection matching the requested action."""
    try:
        payload = json.loads(out)
    except (ValueError, TypeError, RecursionError):
        return []

    def matches_database(item):
        return not database or all(v == database for k, v in item.items() if _key(k) in _DATABASE)

    fields = {
        "databases": _DATABASE,
        "schemas": _SCHEMA,
        "tables": _TABLE,
        "columns": {"column", "columnname"},
        "links": {
            "referencedtable",
            "referencedtablename",
            "foreigntable",
            "targettable",
            "reftable",
            "foreignkey",
        },
    }[step]
    if isinstance(payload, dict):
        if not matches_database(payload):
            return []
        keys = {
            "databases": {"databases", "catalogs"},
            "links": {"foreignkeys", "relationships", "relations", "constraints", "links"},
        }.get(step, {step})
        sections = [v for k, v in payload.items() if _key(k) in keys]
        if len(sections) != 1:
            return []
        payload = sections[0]
    if not isinstance(payload, list):
        return []
    names = set()
    for item in payload:
        schema = ""
        if isinstance(item, dict):
            if not matches_database(item):
                continue
            keys = {_key(k): v for k, v in item.items()}
            values = [keys[k] for k in sorted(fields) if k in keys]
            if step == "links" and not values and "constraintname" in keys:
                values.append(keys["constraintname"])
            if "name" in keys and (not values or step != "links"):
                values.append(keys["name"])
            if not values or any(v != values[0] for v in values[1:]):
                continue
            value = values[0]
            if step == "tables":
                prefixes = [keys[k] for k in sorted(_SCHEMA) if k in keys]
                if prefixes:
                    schema = prefixes[0]
                    if not _identifier(schema, q) or any(v != schema for v in prefixes):
                        continue
        else:
            value = item
        if step == "tables" and isinstance(value, str) and value.count(".") == 1:
            prefix, value = value.split(".")
            if not _identifier(prefix, q) or (schema and prefix != schema):
                continue
            schema = prefix
        if _identifier(value, q):
            names.add(f"{schema}.{value}" if schema else value)
    keywords = _topic(q)
    return sorted(names, key=lambda n: (-len(terms(n) & keywords), n))[:16]


def _pick(names, q, *, schema=False):
    """Abstain on a tied best match, including equally named tables in two schemas."""
    values = set(names)
    if schema and len(values) == 1:
        return next(iter(values))
    keywords = _topic(q)
    ranks = {name: len(terms(name) & keywords) for name in values}
    score = max(ranks.values(), default=0)
    top = [name for name in ranks if ranks[name] == score]
    return top[0] if score and len(top) == 1 else ""


def _declared(field, q):
    for key in ("const", "default", "enum"):
        if key in field and field[key] is not None:
            values = field[key] if key == "enum" else [field[key]]
            return [v for v in values if _identifier(v, q)] if isinstance(values, list) else []
    return []


def _options(co):
    result = {}
    for name, entry in co.catalog.items():
        src = co.sources.get(name, {})
        if not src.get("auto_reads", True):
            continue
        for tool, spec in entry.get("tools", {}).items():
            if stand.category(src, tool) != "database" or not stand.tool_allowed(src, tool, spec):
                continue
            key = re.sub(
                r"^(?:postgresql|postgres|database|mysql|oracle|jdbc|sql|db)", "", _key(tool)
            )
            for step, choices in _STEPS.items():
                if key in choices:
                    result.setdefault(name, {}).setdefault(step, []).append(
                        (choices.index(key), tool, spec)
                    )
    return result


def _job(co, q, name, step, tools, schema, table, database=""):
    for _, tool, spec in sorted(tools):
        shape = spec["schema"]
        props = shape.get("properties", {})
        args = {}
        for key, field in props.items():
            kind = _key(key)
            if kind in _DATABASE:
                value = database
            elif kind in _SCHEMA:
                value = schema or _pick(_declared(field, q), q, schema=True)
            elif kind in _TABLE:
                value = table
            else:
                value = ""
            if not value:
                continue
            choices = field.get("enum", [value])
            if (
                not isinstance(choices, list)
                or value not in choices
                or field.get("const", value) != value
            ):
                break
            args[key] = value
        else:
            # Never let an unqualified read fall back to a different default database.
            if database and not any(_key(k) in _DATABASE for k in args):
                continue
            if step in ("columns", "links") and not any(_key(k) in _TABLE for k in args):
                continue
            job = dict(action="call", tool=tool, arguments=args)
            if stand.permitted(co.sources[name], job, spec) and (
                not hasattr(co, "permitted") or co.permitted(name, job)
            ):
                return job


async def collect(co, q):
    """Spend at most four checks and leave at least two slots for code and reproduction."""
    options = _options(co)
    if not options:
        return False
    name = next(iter(options)) if len(options) == 1 else _pick(options, q)
    if not name:
        return False
    stages = options[name]
    reads = q.setdefault("metadata_reads", [])
    budget = co.cfg["checks_per_question"]
    owned = [row for row in co.evidence(q) if row.get("owner") == q["id"]]
    known = {r.get("id") for r in owned}
    spent = len(owned) + sum(r["id"] not in known for r in reads)
    room = min(4, budget - max(2, min(4, budget // 2)) - spent)
    progress = False
    database = ""

    async def read(step, schema="", table=""):
        nonlocal room, progress
        job = _job(co, q, name, step, stages.get(step, []), schema, table, database)
        if not job:
            return []
        criteria = dict(source=name, tool=job["tool"], arguments=job["arguments"])
        for row in reads:
            if all(row.get(k) == v for k, v in criteria.items()):
                return row["names"]
        receipt = next(
            (r for r in owned if r.get("source") == name and r.get("action") == job), None
        )
        if receipt is not None and len(receipt.get("out", "")) == 1800 and hasattr(co.c, "rows"):
            # evidence() truncates MCP output. Recover the full local receipt on resume.
            record = next((r for r in co.c.rows(q["id"]) if r["id"] == receipt["id"]), None)
            if record:
                receipt = co.c.receipt(record) or receipt
        if receipt is None:
            if room <= 0 or len(reads) >= 4 or time.time() >= co.c.deadline:
                return []
            room -= 1
            receipts = []
            raw = dict(job, source=name, artifact="Структура БД без чтения записей")
            changed = await co.checks(q, {"checks": [raw]}, exploratory=True, receipts=receipts)
            if len(receipts) != 1:
                return []
            receipt = receipts[0]
            progress |= bool(changed and not receipt["code"])
        if receipt.get("intent") and (
            receipt["intent"].get("source") != name or receipt["intent"].get("action") != job
        ):
            return []
        names = _names(receipt.get("out"), step, q, database) if not receipt["code"] else []
        summary = dict(criteria, id=receipt["id"], code=receipt["code"], names=names)
        if step == "links":
            links = (
                _foreign_keys(receipt.get("out"), q, database, schema, table, receipt["id"])
                if not receipt["code"]
                else []
            )
            summary.update(foreign_keys=links, visibility=_VISIBILITY)
        reads.append(summary)
        co.c.save(q)
        return names

    schema = ""
    tables = stages.get("tables", [])

    def requires(step, fields):
        choices = stages.get(step, [])
        return bool(choices) and all(
            any(_key(k) in fields for k in spec["schema"].get("required", []))
            for _, _, spec in choices
        )

    # Prefer the existing direct path if database selection is optional.
    downstream = "columns" if "columns" in stages else "links"
    needs_database = (
        requires("tables", _DATABASE)
        or requires(downstream, _DATABASE)
        or (
            requires("schemas", _DATABASE)
            and (requires("tables", _SCHEMA) or requires(downstream, _SCHEMA) or not tables)
        )
    )
    if needs_database:
        if "databases" in stages:
            candidates = await read("databases")
        else:
            candidates = [
                v
                for step in ("schemas", "tables", downstream)
                for _, _, spec in stages.get(step, [])
                for k, field in spec["schema"].get("properties", {}).items()
                if _key(k) in _DATABASE
                for v in _declared(field, q)
            ]
        database = _pick(candidates, q, schema=True)
        if not database:
            return progress

    proposal = _job(co, q, name, "tables", tables, schema, "", database)
    if proposal:
        schema = next((v for k, v in proposal["arguments"].items() if _key(k) in _SCHEMA), "")
    elif tables:
        schema = _pick(await read("schemas"), q, schema=True)
        if not schema:
            return progress
    names = await read("tables", schema)
    if not tables:
        # A closed enum also authenticates a table name without listing the catalogue.
        names = [
            v
            for step in ("columns", "links")
            for _, _, spec in stages.get(step, [])
            for key, field in spec["schema"].get("properties", {}).items()
            if _key(key) in _TABLE
            for v in _declared(field, q)
        ]
    selected = _pick(names, q)
    if not selected:
        if not tables and not names:
            await read("schemas")
        return progress
    if "." in selected:
        declared, selected = selected.split(".")
        if schema and declared != schema:
            return progress
        schema = declared
    needs_schema = any(
        _key(k) in _SCHEMA
        for step in ("columns", "links")
        for _, _, spec in stages.get(step, [])
        for k in spec["schema"].get("required", [])
    )
    if not schema and needs_schema and "schemas" in stages:
        schema = _pick(await read("schemas"), q, schema=True)
        if not schema:
            return progress
    await read("columns", schema, selected)
    await read("links", schema, selected)
    return progress


async def fallback(co, q):
    """Use one static metadata-only query when native introspection did not run."""
    if len(co.structural_sql) != 1 or q.get("metadata_reads") or time.time() >= co.c.deadline:
        return False
    name, (_, job) = next(iter(co.structural_sql.items()))
    if not co.permitted(name, job):
        return False
    evidence = co.evidence(q)
    spent = sum(row.get("owner") == q["id"] for row in evidence)
    if spent >= co.cfg["checks_per_question"] - 2 or any(
        row["source"] == name and row["action"] == job for row in evidence
    ):
        return False
    result = await co.action(
        q["id"],
        "stand-structure-" + name,
        name,
        job,
        artifact="Только системный каталог information_schema, первые 200 полей и ограничений",
    )
    q.setdefault("metadata_reads", []).append(
        dict(
            source=name,
            tool="information_schema (до 200 строк каталога)",
            arguments={},
            id=result["id"],
            code=result["code"],
            names=[],
            limit=200,
            visibility=_VISIBILITY,
            foreign_keys=[],
        )
    )
    co.c.save(q)
    return not result["code"] and bool(result["out"])
