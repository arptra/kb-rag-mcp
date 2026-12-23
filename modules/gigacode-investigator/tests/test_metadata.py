"""Only names obtained on this database metadata channel can feed the next request."""

import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import metadata


def spec(*required, **properties):
    return {
        "schema": {
            "properties": {**{k: {"type": "string"} for k in required}, **properties},
            "required": list(required),
        },
        "database": True,
    }


class Coordinator:
    def __init__(self):
        self.tools = {
            "list_tables": spec(),
            "describe_table": spec("table"),
            "get_foreign_keys": spec("table"),
            "execute_sql": spec("sql"),
            "get_payments": spec("operationId"),
        }
        self.sources = {"store": {"kind": "mcp", "server": "store-db"}}
        self.catalog = {"store": {"kind": "mcp", "tools": self.tools}}
        self.c = SimpleNamespace(deadline=time.time() + 10, save=Mock())
        self.cfg = {"checks_per_question": 12}
        self.rows = []
        self.calls = []
        self.answers = {
            "list_schemas": {"schemas": ["credit"]},
            "list_tables": {"tables": [{"name": "loan_payment"}, {"name": "inventory"}]},
            "describe_table": {"columns": [{"column_name": "due_date"}, {"name": "amount"}]},
            "get_foreign_keys": {"foreignKeys": [{"referencedTable": "loan"}]},
        }
        self.error = set()

    def evidence(self, q):
        return list(self.rows)

    async def checks(self, q, reply, *, exploratory, receipts):
        assert exploratory
        (raw,) = reply["checks"]
        name = raw["tool"]
        self.calls.append([name, raw["arguments"]])
        row = {
            "source": raw["source"],
            "action": {k: raw[k] for k in ("action", "tool", "arguments")},
            "owner": q["id"],
            "id": "E" + str(len(self.rows)),
            "out": json.dumps(self.answers[name]),
            "code": int(name in self.error),
        }
        self.rows.append(row)
        receipts.append(row)
        return not row["code"]


class SchemaWalk(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.co = Coordinator()
        self.q = {
            "id": "Q1",
            "operation": "loan_case",
            "attempt": "A12345",
            "quote": "По кредиту не прошёл платёж. Операция loan_case попытка A12345.",
        }

    async def test_table_columns_links_and_restart(self):
        co, q = self.co, self.q
        self.assertTrue(await metadata.collect(co, q))
        self.assertEqual(
            co.calls,
            [
                ["list_tables", {}],
                ["describe_table", {"table": "loan_payment"}],
                ["get_foreign_keys", {"table": "loan_payment"}],
            ],
        )
        self.assertEqual(q["metadata_reads"][1]["names"], ["amount", "due_date"])
        self.assertEqual(q["metadata_reads"][2]["names"], ["loan"])
        self.assertFalse(await metadata.collect(co, q))
        del q["metadata_reads"]
        self.assertFalse(await metadata.collect(co, q))
        self.assertEqual(len(co.calls), 3)
        self.assertEqual([r["id"] for r in q["metadata_reads"]], ["E0", "E1", "E2"])
        self.assertNotIn("A12345", json.dumps(q["metadata_reads"]))

    async def test_schema_is_chosen_from_names_then_passed_to_both_reads(self):
        co, q = self.co, self.q
        co.tools["list_schemas"] = spec()
        co.tools["list_tables"] = spec("schema")
        co.tools["describe_table"] = spec("schemaName", "tableName")
        co.tools["get_foreign_keys"] = spec("schema", "table")
        co.answers["list_schemas"] = {"schemas": [{"name": "archive"}, {"schemaName": "credit"}]}
        self.assertTrue(await metadata.collect(co, q))
        self.assertEqual(
            co.calls,
            [
                ["list_schemas", {}],
                ["list_tables", {"schema": "credit"}],
                ["describe_table", {"schemaName": "credit", "tableName": "loan_payment"}],
                ["get_foreign_keys", {"schema": "credit", "table": "loan_payment"}],
            ],
        )

    async def test_declared_table_enum_is_sufficient(self):
        co = self.co
        del co.tools["list_tables"]
        co.tools["describe_table"] = spec("table", table={"enum": ["loan_payment", "expenses"]})
        self.assertTrue(await metadata.collect(co, self.q))
        self.assertEqual(co.calls[0], ["describe_table", {"table": "loan_payment"}])

    async def test_no_automatic_reads_after_error_deadline_or_when_disabled(self):
        for case in ("disabled", "deadline", "error", "unavailable", "no_metadata"):
            with self.subTest(case=case):
                co = Coordinator()
                if case == "disabled":
                    co.sources["store"]["auto_reads"] = False
                if case == "deadline":
                    co.c.deadline = 0
                if case == "error":
                    co.error.add("list_tables")
                if case == "unavailable":
                    co.tools["list_tables"] = spec("schema")
                if case == "no_metadata":
                    co.tools.clear()
                    co.tools["execute_sql"] = spec("sql")
                self.assertFalse(await metadata.collect(co, dict(self.q)))
                self.assertEqual(len(co.calls), int(case == "error"))

    async def test_refuse_ties_metadata_echo_and_unrelated_tables(self):
        for result in [
            {"tables": ["loan_payment", "payment_loan"]},
            {
                "tables": [
                    {"table": "loan_payment", "schema": "east"},
                    {"table": "loan_payment", "schema": "west"},
                ]
            },
            {"tables": ["inventory"]},
            {"tables": ["loan_case", "loan_12345", "loan; DROP TABLE", "../../loan"]},
            {"rows": [{"name": "loan_payment"}]},
            {"payment": {"tables": ["loan_payment"]}},
        ]:
            with self.subTest(result=result):
                co = Coordinator()
                co.answers["list_tables"] = result
                await metadata.collect(co, dict(self.q))
                self.assertEqual(co.calls, [["list_tables", {}]])

    async def test_reserved_budget_counts_existing_receipts(self):
        for budget, prior, expected in [(2, 0, 0), (3, 0, 1), (4, 0, 2), (4, 1, 1), (8, 1, 3)]:
            with self.subTest(budget=budget, prior=prior):
                co = Coordinator()
                co.cfg["checks_per_question"] = budget
                co.rows.extend({"owner": "Q1", "source": "code"} for _ in range(prior))
                co.rows.append({"owner": "Q2", "source": "code"})
                await metadata.collect(co, dict(self.q))
                self.assertEqual(len(co.calls), expected)

    async def test_no_cross_provider_guess(self):
        co = self.co
        co.sources["other"] = {"kind": "mcp", "server": "other-db"}
        co.catalog["other"] = co.catalog["store"]
        self.assertFalse(await metadata.collect(co, self.q))
        self.assertFalse(co.calls)

    async def test_declared_schema_or_qualified_result_carries_through(self):
        for mode in ("declared", "qualified", "late"):
            with self.subTest(mode=mode):
                co = Coordinator()
                if mode == "declared":
                    co.tools["list_tables"] = spec("schema", schema={"enum": ["credit"]})
                if mode == "qualified":
                    co.answers["list_tables"] = {"tables": ["credit.loan_payment"]}
                if mode == "late":
                    co.tools["list_schemas"] = spec()
                co.tools["describe_table"] = spec("schema", "table")
                co.tools["get_foreign_keys"] = spec("schema", "table")
                self.assertTrue(await metadata.collect(co, dict(self.q)))
                self.assertEqual(
                    co.calls[-1],
                    ["get_foreign_keys", {"table": "loan_payment", "schema": "credit"}],
                )

    async def test_long_archived_catalogue_reuses_full_receipt(self):
        co, q = self.co, self.q
        out = json.dumps({"tables": ["unused_table"] * 300 + ["loan_payment"]})
        prior = {
            "owner": "Q1",
            "source": "store",
            "action": {"action": "call", "tool": "list_tables", "arguments": {}},
            "id": "E0",
            "out": out[:1800],
            "code": 0,
        }
        co.rows.append(prior)
        co.c.rows = lambda qid: [prior]
        co.c.receipt = lambda r: dict(r, out=out)
        await metadata.collect(co, q)
        self.assertEqual([x[0] for x in co.calls], ["describe_table", "get_foreign_keys"])

    async def test_no_conflicting_aliases_or_identity_as_search_hint(self):
        co, q = self.co, self.q
        co.answers["list_tables"] = {
            "tables": [
                {"name": "loan_payment", "tableName": "inventory"},
                {"schema": "credit", "tableSchema": "other", "table": "loan_payment"},
            ]
        }
        await metadata.collect(co, q)
        self.assertEqual(co.calls, [["list_tables", {}]])
        other = {"id": "Q1", "operation": "loan_case", "quote": "Уточните статус loan_case"}
        co = Coordinator()
        await metadata.collect(co, other)
        self.assertEqual(co.calls, [["list_tables", {}]])
