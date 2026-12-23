"""Production incidents must not become lookups in a test deployment."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import stand


def source(server, **overrides):
    return {"kind": "mcp", "server": server, **overrides}


def call(name, **args):
    return {"action": "call", "tool": name, "arguments": args}


def spec(*names, **extra):
    return {
        "schema": {"type": "object", "properties": {k: {} for k in names}, "required": list(names)},
        **extra,
    }


class Stand(unittest.TestCase):
    def assert_contract(self, server, category, name, **args):
        src = source(server)
        contract = spec(*args, database=category == "database")
        self.assertEqual(stand.category(src, name), category)
        self.assertTrue(stand.tool_allowed(src, name, contract))
        self.assertTrue(stand.permitted(src, call(name, **args), contract))

    def test_only_local_history_and_code_actions(self):
        allowed = {
            "history_files": {"lookup"},
            "git": {"search", "read", "clone", "test"},
            "files": {"read", "search"},
            "graph_http": {"search"},
            "kb_http": {"search"},
            "lookup": set(),
            "unknown": set(),
        }
        for kind, names in allowed.items():
            for name in (
                "discover",
                "probe",
                "test",
                "read",
                "search",
                "clone",
                "call",
                "lookup",
                "write",
            ):
                with self.subTest(kind=kind, name=name):
                    self.assertEqual(
                        stand.permitted({"kind": kind}, {"action": name, "query": "credit"}),
                        name in names,
                    )

    def test_database_metadata_only(self):
        for name, args in [
            ("list_schemas", {}),
            ("get_schema", {"schema": "credit"}),
            ("list_tables", {"schema": "credit"}),
            ("describe_table", {"schema": "public", "table": "payments"}),
            ("get_columns", {"table_name": "credit.postings"}),
            ("listColumns", {"schemaName": "core", "tableName": "test_2"}),
            ("get_foreign_keys", {"table": "loan"}),
            ("list_relationships", {"table": "loan"}),
            ("db_list_table_constraints", {"database": "main", "table": "loans"}),
        ]:
            with self.subTest(name=name):
                self.assert_contract("mcp-db", "database", name, **args)

    def test_source_graph_is_structural_even_for_business_operations(self):
        for name, args in [
            (
                "code_graph_search",
                {"query": "CreditDecision", "node_types": ["Service", "Rule"], "limit": 100},
            ),
            ("code_graph_data_model", {"service": "lending", "table": "transactions"}),
            ("code_graph_business_operations", {"service": "lending"}),
            ("code_graph_service", {"service": "payments"}),
            ("code_graph_dependencies", {"service": "lending", "direction": "both", "depth": 3}),
            ("code_graph_evidence", {"evidence_ids": ["E-30", "E-39"]}),
            ("code_graph_overview", {}),
            ("get_service_metadata", {"serviceId": "lending"}),
            ("get_evidence", {"id": "graph-symbol-42"}),
            ("kb_system_graph", {"feature": "Credit", "max_hops": 3, "include_unresolved": True}),
        ]:
            with self.subTest(name=name):
                self.assert_contract("lineage", "graph", name, **args)

    def test_kb_and_bitbucket_contracts(self):
        self.assert_contract("kb", "kb", "find_policy", regionCode="UR-2", productKey=37)
        self.assert_contract("kb", "kb", "get_document", documentId="RULE-89")
        self.assert_contract("corp-kb", "kb", "kb_search", query="Граница лимита", top_k=3)
        self.assert_contract("docs", "kb", "search_rules", query="Кредит")
        self.assert_contract(
            "corp-kb", "kb", "kb_get_chunk", index_id="loans", chunk_id="c3", max_tokens=300
        )
        self.assert_contract("scm-tools", "code", "bitbucket_find_repositories", keyword="credit")
        self.assert_contract(
            "bitbucket",
            "code",
            "get_file_content",
            projectKey="P",
            repositorySlug="credit",
            filePath="src/Decision.java",
        )
        self.assert_contract("git", "code", "search_code", query="chargeLoan")

    def test_unknown_and_history_reads_do_not_gain_authority_from_hint(self):
        for server, name in [
            ("jira", "get_issue"),
            ("jira", "kb_search"),
            ("logs", "get_document"),
            ("audit", "get_service"),
            ("unknown", "get_evidence"),
            ("unknown", "search"),
            ("kb", "lookup"),
            ("kb", "get_user"),
            ("graph", "get_operation"),
            ("graph", "code_graph_operations"),
            ("db", "list_table_rows"),
            ("db", "get_table"),
            ("db", "query"),
            ("db", "execute_sql"),
            ("db", "describe_query"),
            ("db", "sample_table"),
            ("graph", "probe_trace"),
            ("kb", "search_transactions"),
            ("logs", "search_logs"),
            ("docs", "get_attempts"),
            ("scm", "bitbucket_update_repository"),
            ("scm", "read_repository_and_push"),
            ("graph", "code_graph_service_lookup_audit"),
        ]:
            with self.subTest(server=server, name=name):
                src = source(server)
                contract = spec("query", annotations={"readOnlyHint": True})
                self.assertEqual(stand.category(src, name), "")
                self.assertFalse(stand.tool_allowed(src, name, contract))
                self.assertFalse(stand.permitted(src, call(name, query="test"), contract))

    def test_no_sql_template_samples_implicit_or_extra_arguments(self):
        src = source("db")
        for value in [
            "select * from loans",
            "a; DROP TABLE users",
            "public/*foo*/",
            "x union select 1",
            "x%20OR%201=1",
            "public..schema",
            {"sql": "SELECT 1"},
            ["credit"],
            True,
            17,
            None,
        ]:
            with self.subTest(value=value):
                self.assertFalse(
                    stand.permitted(src, call("list_tables", schema=value), spec("schema"))
                )
        for key in (
            "query",
            "sql",
            "statement",
            "filter",
            "sampleRows",
            "include_data",
            "includeExamples",
            "operation_id",
            "where",
            "options",
        ):
            with self.subTest(key=key):
                entry = spec("schema")
                entry["schema"]["properties"][key] = {"type": "string"}
                self.assertFalse(stand.tool_allowed(src, "list_tables", entry))
                self.assertFalse(
                    stand.permitted(
                        src, call("list_tables", schema="credit", **{key: "x"}), spec("schema")
                    )
                )
        for extra in [
            {"description": "List columns and sample rows"},
            {"outputSchema": {"properties": {"details": {"properties": {"sampleRows": {}}}}}},
            {"annotations": {"readOnlyHint": False}},
            {"annotations": {"destructiveHint": True}},
        ]:
            self.assertFalse(stand.tool_allowed(src, "list_columns", spec("table", **extra)))
        self.assertFalse(
            stand.permitted(
                src,
                call("execute_sql", sql="SELECT table_name FROM information_schema.tables"),
                spec("sql"),
            )
        )

    def test_no_generic_queries_nested_requests_or_path_escape(self):
        for query in [
            "select * from payments",
            "%53ELECT+account+FROM+payments",
            "/*sql*/ select 1",
            {"query": "select 1"},
            ["SELECT 1"],
        ]:
            self.assertFalse(
                stand.permitted(source("kb"), call("kb_search", query=query), spec("query"))
            )
            self.assertFalse(
                stand.permitted({"kind": "graph_http"}, {"action": "search", "query": query})
            )
        for path in [
            "../customer.csv",
            "/etc/passwd",
            "%2e%2e/data",
            "https://example.invalid/log",
            "a\\..\\secrets",
        ]:
            self.assertFalse(
                stand.permitted(source("bitbucket"), call("get_file", path=path), spec("path"))
            )
        self.assertFalse(
            stand.permitted(
                source("graph"),
                call("code_graph_evidence", evidence_ids=[{"id": "100"}]),
                spec("evidence_ids"),
            )
        )

    def test_discovery_cannot_smuggle_a_call_or_bypass_the_catalogue(self):
        src = source("kb", tool="kb_search")
        self.assertTrue(stand.permitted(src, {"action": "discover"}))
        self.assertTrue(stand.permitted(src, {"action": "describe", "tool": "get_document"}))
        for op in ("discover", "describe", "lookup", "read", "search", "probe"):
            self.assertFalse(
                stand.permitted(
                    src, {"action": op, "tool": "kb_search", "arguments": {"query": "credit"}}
                )
            )
        job = call("kb_search", query="credit")
        self.assertFalse(stand.permitted(src, job))
        self.assertFalse(stand.permitted(src, job, spec("query", "service")))
        self.assertFalse(stand.permitted(src, job, spec("query", database=True)))
        self.assertFalse(stand.permitted(source("kb", role="history"), job, spec("query")))
        self.assertFalse(
            stand.permitted(source("kb", history_tools=["kb_search"]), job, spec("query"))
        )
        self.assertFalse(stand.permitted(src, dict(job, report=True), spec("query")))
        for invalid in [
            None,
            {},
            {"schema": None},
            {"schema": {"required": [{}]}},
            {"schema": {"properties": {"query": None}}},
            {"schema": {"oneOf": [{}]}},
        ]:
            self.assertFalse(stand.tool_allowed(src, "kb_search", invalid))

    def test_graph_metadata_on_combined_provider_and_optional_fields(self):
        src = source("db-graph")
        entry = {
            "database": True,
            "schema": {
                "properties": {
                    "service": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                    "table": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                    "limit": {"type": "integer", "default": 500},
                }
            },
        }
        self.assertTrue(stand.permitted(src, call("code_graph_data_model", table="loan"), entry))
        self.assertFalse(
            stand.permitted(src, call("code_graph_data_model", query="credit"), spec("query"))
        )
        for bad in [
            {"type": "object", "properties": {"sql": {}}},
            {"anyOf": [{"type": "string"}, {"type": "object"}]},
            {"type": "string", "default": "SELECT * FROM loan"},
        ]:
            with self.subTest(bad=bad):
                self.assertFalse(
                    stand.tool_allowed(
                        source("kb"), "kb_search", {"schema": {"properties": {"query": bad}}}
                    )
                )
