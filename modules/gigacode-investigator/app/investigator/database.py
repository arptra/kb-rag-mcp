"""Identify DB MCP capabilities and restrict free-form SQL to a single read query."""

import re

from .discovery import words

DB_WORDS = {
    "database",
    "db",
    "sql",
    "postgresql",
    "postgres",
    "mysql",
    "oracle",
    "jdbc",
    "clickhouse",
    "sqlite",
    "mssql",
    "tables",
    "schemas",
}
SQL_TOOLS = {
    "execute_sql",
    "run_sql",
    "execute_query",
    "run_query",
    "sql_query",
    "query_sql",
    "read_query",
    "select",
    "sql",
    "query",
}
SQL_FIELDS = {"sql", "statement", "sql_query", "sqlquery", "query", "command", "sql_text"}


def database_tool(server, tool, schema):
    fields = set(schema.get("properties", {}))
    return bool(words(server + "_" + tool) & DB_WORDS or fields & {"sql", "sql_query", "sqlQuery"})


def check_query(server, tool, schema, args):
    if not database_tool(server, tool, schema):
        return
    sql_values = []
    for key, value in args.items():
        if key.lower() in SQL_FIELDS:
            sql_values.append(value)
    if not sql_values and (tool.lower() in SQL_TOOLS or words(tool) & {"exec", "run", "execute"}):
        raise ValueError("Укажите SQL явно в поле sql или query")
    for value in sql_values:
        if not isinstance(value, str):
            raise ValueError("Ожидается одна строка SELECT")
        query = value.strip().removesuffix(";").strip()
        if not re.match(r"(?i)^(select|with)\b", query) or not re.search(r"(?i)\bselect\b", query):
            raise ValueError("Для БД разрешено только чтение через SELECT")
        if re.search(
            r"(?i);|--|/\*|#|\b(insert|delete|update|upsert|replace|merge|truncate|create|alter|drop|"
            r"grant|revoke|copy|into|call|exec|execute|do|set|lock|vacuum|refresh|nextval|setval|"
            r"pg_sleep|pg_advisory_lock|pg_terminate_backend|dblink_exec|load_file|outfile)\b",
            query,
        ):
            raise ValueError("Запрос к БД отклонён. Нужен один SELECT без изменений данных")
