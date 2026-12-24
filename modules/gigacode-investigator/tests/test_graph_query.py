"""Exercise all graph readers on a disposable, case-local index, including page boundaries."""

import json
import unittest
from time import monotonic
from unittest.mock import patch

import test_repo_index
from investigator import graph_query, repo_graph, repo_review


class GraphQuery(unittest.TestCase):
    def setUp(self):
        h = test_repo_index.GitIndex()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.h = h
        self.task = "Q-1"
        self.sha = h.commit(
            {
                "gateway/src/api.py": (
                    "class PaymentApi:\n"
                    "    def submit(self, amount):\n"
                    "        # INTERNAL_COMMENT\n"
                    "        return executeDebit(amount)\n"
                ),
                "core/src/debit.py": (
                    "class DebitProcessor(Processor):\n"
                    "    def executeDebit(self, amount):\n"
                    "        if amount >= 1500:\n"
                    "            return writeLedger(amount)\n"
                    "        return 'INTERNAL_LITERAL'\n"
                ),
                "posting/src/ledger.py": (
                    "def writeLedger(amount):\n    return saveEntry(amount)\n"
                ),
                "posting/src/mapper.xml": (
                    '<mapper namespace="db.Mapper"><select id="loadRows">'
                    "SELECT * FROM debit_record</select></mapper>"
                ),
                "config/app.properties": "queue.topic=payments.created\nanything=CONFIDENTIAL_VALUE\n",
                "ignored.yaml": "password: CANNOT_DISCLOSE\n",
                "other/src/sample.py": "def unrelated(): pass\n",
                "tests/loop.py": "def loop():\n" + "    calculateAmount()\n" * 190,
                "readme.md": "No source here",
            }
        )
        self.assertTrue(h.index(self.sha)["complete"])
        self.assertTrue(
            repo_graph.expand(h.db, self.task, "debit", ["submit"], [], set(), monotonic() + 5)
        )

    def page(self, tool, term="", offset=0, **extra):
        result = graph_query.query(self.h.root, self.h.db, self.task, tool, term, offset, **extra)
        self.assertNotIn("error", result)
        self.assertEqual(result["sha"], self.sha)
        self.assertLess(len(json.dumps(result, ensure_ascii=False)), 6000)
        return result

    def collect(self, tool, term):
        offset = 0
        rows = []
        pages = 0
        while offset is not None:
            result = self.page(tool, term, offset)
            rows.extend(result["rows"])
            pages += 1
            if result["next_offset"] is not None:
                self.assertGreater(result["next_offset"], offset)
            offset = result["next_offset"]
        self.assertGreater(pages, 1)
        return rows

    def test_symbol_calls_implementations_and_data_connections(self):
        for tool, key, expected in [
            ("symbols", "Processor", {"kind": "extends", "owner": "DebitProcessor"}),
            ("callers", "executeDebit", {"kind": "call", "scope": "submit", "line": 4}),
            ("callees", "DebitProcessor.executeDebit", {"name": "writeLedger", "line": 4}),
            ("implementations", "Processor", {"owner": "DebitProcessor", "line": 1}),
            ("routes", "payments.created", {"path": "config/app.properties", "line": 1}),
            ("sql", "debit_record", {"scope": "loadRows", "path": "posting/src/mapper.xml"}),
        ]:
            with self.subTest(tool=tool):
                rows = self.page(tool, key)["rows"]
                self.assertTrue(any(expected.items() <= r.items() for r in rows), rows)
        self.assertEqual(self.page("callees", "Unrelated.submit")["rows"], [])
        self.assertEqual(self.page("symbols", "executedebit")["rows"], [])

    def test_path_frontier_and_review_do_not_cross_questions(self):
        end = "posting/src/ledger.py"
        path = self.page("path", end)["rows"]
        self.assertEqual(
            [(r["depth"], r["path"]) for r in path],
            [(0, "gateway/src/api.py"), (1, "core/src/debit.py"), (2, end)],
        )
        self.assertEqual(self.page("path", "other/src/sample.py")["rows"][0]["depth"], -1)
        self.assertEqual(self.page("coverage")["review"]["reviewed"], 0)
        repo_review.review(self.h.root, self.h.db, self.task, monotonic() + 5)
        self.assertTrue(repo_graph.rank(self.h.db, self.task, monotonic() + 5))
        item = self.page("candidates", "core/src/debit.py")["rows"][0]
        self.assertEqual(item["state"], "reviewed")
        self.assertTrue(item["signals"])
        self.assertEqual(item["line"], 3)
        stats = self.page("coverage")
        self.assertEqual(
            (stats["tracked"], stats["indexed"], stats["review"]["reviewed"]), (9, 7, 7)
        )
        self.assertIn("gateway", [r["module"] for r in self.page("modules")["rows"]])
        self.task = "another-task"
        self.assertEqual(self.page("candidates")["rows"], [])
        self.assertEqual(self.page("coverage")["review"]["total"], 0)

    def test_pages_have_no_silent_top_k_and_do_not_skip_duplicates(self):
        for tool, term in [
            ("symbols", "calculateAmount"),
            ("callers", "calculateAmount"),
            ("file", "tests/loop.py:2"),
            ("search", "calculateAmount()"),
        ]:
            with self.subTest(tool=tool):
                rows = self.collect(tool, term)
                self.assertEqual([r["line"] for r in rows], list(range(2, 192)))

    def test_worktree_and_private_material_never_reach_readers(self):
        path = "core/src/debit.py"
        (self.h.root / path).write_text("print('UNCOMMITTED')\n")
        lines = self.page("file", path + ":3")["rows"]
        self.assertEqual(lines[0]["line"], 3)
        self.assertIn("amount >= 1500", lines[0]["text"])
        for secret in (
            "UNCOMMITTED",
            "INTERNAL_LITERAL",
            "INTERNAL_COMMENT",
            "CONFIDENTIAL_VALUE",
            "CANNOT_DISCLOSE",
        ):
            self.assertNotIn(secret, str(lines))
            self.assertEqual(self.page("search", secret)["rows"], [])
        for denied in (
            "config/app.properties",
            "ignored.yaml",
            "posting/src/mapper.xml",
            "../escape.py",
            str(self.h.root / path),
            ".git/config",
            "missing.py",
        ):
            self.assertIn(
                "error", graph_query.query(self.h.root, self.h.db, self.task, "file", denied)
            )
        self.assertEqual(self.page("search", "amount >= 1500")["rows"][0]["line"], 3)

    def test_fixed_sql_validated_inputs_read_only_and_deadlines(self):
        before = self.h.db.read_bytes()
        self.assertFalse(self.page("symbols", "' OR 1=1; DROP TABLE files; --")["rows"])
        for tool, term, offset in [
            ("SELECT 1", "", 0),
            ("symbols", "", -1),
            ("search", "", 0),
            ("file", "x.py:0", 0),
            ("file", "x.py", True),
        ]:
            result = graph_query.query(self.h.root, self.h.db, self.task, tool, term, offset)
            self.assertIn("error", result)
        result = graph_query.query(
            self.h.root, self.h.db, self.task, "symbols", until=monotonic() - 1
        )
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["next_offset"], 0)
        missing = self.h.home / "missing.db"
        graph_query.query(self.h.root, missing, self.task, "coverage")
        self.assertFalse(missing.exists())
        self.assertEqual(self.h.db.read_bytes(), before)

    def test_sparse_search_can_resume_after_time_expires(self):
        original = graph_query._lines

        def interrupted(blob, path, until):
            if path == "posting/src/ledger.py":
                raise TimeoutError
            yield from original(blob, path, until)

        with patch.object(graph_query, "_lines", interrupted):
            partial = self.page("search", "saveEntry(")
        self.assertTrue(partial["timed_out"])
        self.assertGreater(partial["next_offset"], 0)
        self.assertEqual(
            self.page("search", "saveEntry(", partial["next_offset"])["rows"][0]["line"], 2
        )
