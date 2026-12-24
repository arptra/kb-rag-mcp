"""Database-scoped introspection must not fan out or cross a catalog boundary."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import metadata
from test_metadata import Coordinator, spec


class DatabaseMetadata(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.q = {"id": "Q1", "operation": "client_loan", "quote": "Списание платежа по кредиту"}
        self.co = Coordinator()
        self.co.tools.update(
            list_databases=spec(),
            list_schemas=spec("database"),
            list_tables=spec("databaseName", "schema"),
            describe_table=spec("database_name", "schemaName", "tableName"),
            get_foreign_keys=spec("database", "schema", "table"),
        )
        self.co.answers.update(
            list_databases={"databases": [{"database_name": "audit"}, {"name": "loans"}]},
            list_schemas={"schemas": [{"database": "loans", "schema_name": "payments"}]},
            list_tables={
                "tables": [{"database": "loans", "schema": "payments", "name": "loan_payment"}]
            },
        )

    async def test_carries_same_database_and_reuses_prior_receipt(self):
        co, q = self.co, self.q
        self.assertTrue(await metadata.collect(co, q))
        self.assertEqual(
            co.calls,
            [
                ["list_databases", {}],
                ["list_schemas", {"database": "loans"}],
                ["list_tables", {"databaseName": "loans", "schema": "payments"}],
                [
                    "describe_table",
                    {
                        "database_name": "loans",
                        "schemaName": "payments",
                        "tableName": "loan_payment",
                    },
                ],
            ],
        )
        self.assertEqual(q["metadata_reads"][-1]["names"], ["amount", "due_date"])
        self.assertFalse(await metadata.collect(co, q))
        del q["metadata_reads"]
        self.assertFalse(await metadata.collect(co, q))
        self.assertEqual(len(co.calls), 4)
        self.assertNotIn("client_loan", str(co.calls))

    async def test_ambiguous_invalid_failed_or_unrelated_database_list(self):
        for databases in [
            ["loan_alpha", "loan_beta"],
            ["crm", "reports"],
            ["client_loan", "db_12345", "../loans"],
            [{"database": "loans", "name": "crm"}],
        ]:
            with self.subTest(databases=databases):
                self.setUp()
                self.co.answers["list_databases"] = {"databases": databases}
                await metadata.collect(self.co, self.q)
                self.assertEqual(self.co.calls, [["list_databases", {}]])
        self.setUp()
        self.co.error.add("list_databases")
        self.assertFalse(await metadata.collect(self.co, self.q))
        self.assertEqual(len(self.co.calls), 1)

    async def test_stop_at_conflicting_catalog_or_missing_scope(self):
        for step, answer, allowed in [
            ("list_schemas", {"database": "other", "schemas": ["credit"]}, 2),
            ("list_tables", {"tables": [{"databaseName": "other", "name": "loan_payment"}]}, 3),
        ]:
            with self.subTest(step=step):
                self.setUp()
                self.co.answers[step] = answer
                await metadata.collect(self.co, self.q)
                self.assertEqual(len(self.co.calls), allowed)
        self.setUp()
        self.co.tools["describe_table"] = spec("table")
        self.co.tools["get_foreign_keys"] = spec("table")
        await metadata.collect(self.co, self.q)
        self.assertEqual(len(self.co.calls), 3)

    async def test_optional_database_never_forces_catalog_scan(self):
        co = Coordinator()
        co.tools["list_databases"] = spec()
        co.tools["list_tables"] = spec(database={"type": "string"})
        await metadata.collect(co, self.q)
        self.assertEqual(co.calls[0], ["list_tables", {}])
        self.assertNotIn("list_databases", str(co.calls))

    async def test_declared_database_no_listing_and_database_policy(self):
        co = self.co
        del co.tools["list_databases"]
        co.tools["list_schemas"] = spec("database", database={"enum": ["loans"]})
        await metadata.collect(co, self.q)
        self.assertEqual(
            co.calls[-1],
            [
                "get_foreign_keys",
                {"database": "loans", "schema": "payments", "table": "loan_payment"},
            ],
        )
        self.setUp()
        self.co.permitted = lambda name, job: not job["arguments"]
        await metadata.collect(self.co, self.q)
        self.assertEqual(self.co.calls, [["list_databases", {}]])

    async def test_respects_room_and_does_not_list_when_disabled(self):
        self.co.cfg["checks_per_question"] = 4
        await metadata.collect(self.co, self.q)
        self.assertEqual(len(self.co.calls), 2)
        self.setUp()
        self.co.sources["store"]["auto_reads"] = False
        self.assertFalse(await metadata.collect(self.co, self.q))
        self.assertFalse(self.co.calls)

    async def test_identical_fk_name_can_target_different_tables_in_order(self):
        for target in ("loan", "loan_archive"):
            co = Coordinator()
            co.answers["list_tables"] = {"tables": ["credit.loan_payment"]}
            co.answers["get_foreign_keys"] = {
                "foreignKeys": [
                    dict(
                        constraint_name="payment_fk",
                        constraint_type="FOREIGN KEY",
                        table_schema="credit",
                        table_name="loan_payment",
                        column_name=col,
                        ordinal_position=pos,
                        referenced_table_schema="master",
                        referenced_table_name=target,
                        referenced_column_name=other,
                    )
                    for col, other, pos in [("loan_id", "id", 2), ("tenant", "entity", 1)]
                ]
            }
            q = dict(self.q)
            await metadata.collect(co, q)
            row = q["metadata_reads"][-1]
            self.assertTrue(row.get("foreign_keys"))
            (fk,) = row["foreign_keys"]
            self.assertEqual(
                (fk["source"], fk["target"]), ("credit.loan_payment", "master." + target)
            )
            self.assertEqual(fk["columns"], ["tenant", "loan_id"])
            self.assertEqual(fk["target_columns"], ["entity", "id"])
            self.assertEqual(fk["receipt"], row["id"])
            self.assertIn("master." + target, " ".join(metadata.narrative(q)))

    async def test_missing_target_must_not_assert_a_link(self):
        co = Coordinator()
        co.answers["get_foreign_keys"] = {
            "foreignKeys": [dict(constraint_name="payment_fk", column_name="loan_id")]
        }
        await metadata.collect(co, self.q)
        row = self.q["metadata_reads"][-1]
        self.assertFalse(row.get("foreign_keys"))
        self.assertTrue(row.get("visibility"))

    async def test_inventory_cannot_distinguish_fks_or_assert_absence(self):
        from unittest.mock import AsyncMock

        from investigator import stand

        inventory = [
            dict(
                table_schema="credit",
                table_name="loan_payment",
                column_name="loan_id",
                constraint_name="payment_fk",
            )
        ]
        self.assertNotIn("referenced", stand.CATALOG_SQL.lower())
        self.assertIn("LIMIT 200", stand.CATALOG_SQL)
        co = Coordinator()
        job = dict(action="call", tool="execute_sql", arguments=dict(sql=stand.CATALOG_SQL))
        co.structural_sql = {"store": (None, job)}
        co.permitted = lambda name, action: action == job
        co.action = AsyncMock(return_value=dict(id="E1", code=0, out=str(inventory)))
        await metadata.fallback(co, self.q)
        (row,) = self.q["metadata_reads"]
        self.assertEqual(row["limit"], 200)
        self.assertFalse(row["foreign_keys"])
        self.assertIn("SELECT", row["visibility"])
        self.assertIn("200", str(metadata.narrative(self.q)))

    async def test_incomplete_fk_order_or_scope_is_not_a_link(self):
        row = dict(
            constraint_name="payment_fk",
            constraint_type="FOREIGN KEY",
            table_schema="credit",
            table_name="loan_payment",
            column_name="loan_id",
            ordinal_position=1,
            referenced_table_schema="master",
            referenced_table_name="loan",
            referenced_column_name="id",
        )
        for payload in (
            {"foreign_keys": [row], "truncated": True},
            {"foreign_keys": [dict(row, table_name="wrong_table")]},
            {"foreign_keys": [dict(row, ordinal_position=2)]},
            {"foreign_keys": [row, dict(row, referenced_table_name="archive", ordinal_position=2)]},
            {"foreign_keys": [dict(row, constraint_type="UNIQUE")]},
        ):
            with self.subTest(payload=payload):
                co = Coordinator()
                co.answers["list_tables"] = {"tables": ["credit.loan_payment"]}
                co.answers["get_foreign_keys"] = payload
                q = dict(self.q)
                await metadata.collect(co, q)
                self.assertFalse(q["metadata_reads"][-1]["foreign_keys"])
