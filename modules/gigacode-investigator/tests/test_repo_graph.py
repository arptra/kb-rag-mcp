"""Interrupt the scan at deterministic page boundaries, including inside one common symbol."""

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from investigator import repo_graph as graph  # noqa: E402
from investigator import repo_index  # noqa: E402


class RepoGraph(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "index.sqlite"
        self.out = self.db.with_suffix(".jsonl")
        self.until = monotonic() + 20
        batch = patch.object(graph, "_BATCH", 3)
        batch.start()
        self.addCleanup(batch.stop)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executescript(repo_index._SCHEMA)
            c.executemany(
                "INSERT INTO files VALUES(?,?,?,'p','indexed','',80)",
                ((i, f"p/F{i}.java", str(i)) for i in range(1, 19)),
            )
            c.execute("INSERT INTO files VALUES(19,'README.md','19','p','excluded','extension',0)")
            c.executemany(
                "INSERT INTO symbols VALUES(?,?,?,?,'','')",
                [
                    (1, "beginPay", "method", 1),
                    *((i, "settle", "call", 9) for i in range(1, 17)),
                    (2, "settle", "method", 30),
                    (16, "finishOp", "call", 12),
                    (17, "finishOp", "method", 25),
                ],
            )

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as c:
            return c.execute(sql).fetchall()

    def expand(self, task="a", until=None):
        return graph.expand(
            self.db, task, "pay", ["beginPay"], [], set(), self.until if until is None else until
        )

    @contextmanager
    def stop_after(self, stage):
        """Exhaust the budget just after one committed checkpoint, without a wall-clock race."""
        marked = False
        mark = graph._mark
        check = graph._check

        def checkpoint(c, task, name, *args):
            nonlocal marked
            mark(c, task, name, *args)
            if name.startswith(stage):
                marked = True

        def clock(until):
            if marked:
                raise TimeoutError
            check(until)

        with patch.object(graph, "_mark", checkpoint), patch.object(graph, "_check", clock):
            yield
        self.assertTrue(marked)

    def reviewed(self):
        self.assertTrue(self.expand())
        with closing(sqlite3.connect(self.db)) as c, c:
            for i in range(1, 19):
                threshold = 11 if i == 16 else 10
                guard = (
                    f"void pay(Type{i} v) {{ if (ok) process(); "
                    f"if (amount > {threshold}) reject(); }}"
                )
                value = dict(score=32, line=3, signals=[f"L17 · условие, перегрузка {i} · {guard}"])
                c.execute(
                    "UPDATE candidates SET state='reviewed',summary=? WHERE file_id=?",
                    (json.dumps(value), i),
                )

    def test_expired_does_not_publish_or_create_a_completed_pass(self):
        self.out.write_text("old")
        self.assertFalse(self.expand(until=0))
        self.assertFalse(graph.rank(self.db, "a", 0))
        self.assertFalse(graph.export(self.db, "a", self.out, "abc", 0))
        self.assertEqual(self.out.read_text(), "old")
        self.assertFalse(self.rows("SELECT name FROM sqlite_master WHERE name='graph_pass'"))
        self.assertTrue(self.expand())
        self.assertFalse(graph.rank(self.db, "a", self.until))

    def test_sql_budget_interrupts_a_single_statement(self):
        self.assertTrue(self.expand())
        now = [0]

        def query(c, until):
            with c:
                c.execute("UPDATE candidates SET state='failed'")
                now[0] = until + 1
                c.execute("""WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL
                              SELECT i+1 FROM n WHERE i<100000) SELECT sum(i) FROM n""").fetchone()

        with patch.object(graph.time, "monotonic", lambda: now[0]):
            self.assertFalse(graph._run(self.db, 1, query))
        self.assertEqual(self.rows("SELECT DISTINCT state FROM candidates"), [("pending",)])

    def test_common_symbol_resumes_inside_one_layer_and_preserves_best_line(self):
        with self.stop_after("walk"):
            self.assertFalse(self.expand())
        self.assertEqual(
            self.rows("SELECT token FROM scan_bookmarks WHERE stage='walk'"), [("settle",)]
        )
        self.assertEqual(self.rows("SELECT count(*) FROM candidates"), [(3,)])
        with self.stop_after("enqueue"):
            self.assertFalse(self.expand())
        with self.stop_after("fill"):
            self.assertFalse(self.expand())
        self.assertTrue(self.expand())
        self.assertTrue(self.expand("control"))
        result = "SELECT file_id,depth,reason,line FROM candidates WHERE task='{}' ORDER BY file_id"
        first = self.rows(result.format("a"))
        self.assertEqual(first, self.rows(result.format("control")))
        self.assertEqual(len(first), 18)
        self.assertEqual(first[1], (2, 1, "method settle ← p/F1.java", 30))
        self.assertEqual(first[-2], (17, 2, "method finishOp ← p/F16.java", 25))
        self.assertEqual(first[-1][1], -1)

    def test_seeding_paths_and_topics_survive_resume(self):
        def path():
            return graph.expand(self.db, "p", "pay", [], [("F16.java", 42)], set(), self.until)

        with self.stop_after("seeds"):
            self.assertFalse(path())
        self.assertTrue(path())
        self.assertEqual(
            self.rows("SELECT file_id,line FROM candidates WHERE task='p' AND depth=0"), [(16, 42)]
        )

        def topic():
            return graph.expand(self.db, "t", "pay", [], [], {"finish"}, self.until)

        with self.stop_after("seeds"):
            self.assertFalse(topic())
        self.assertTrue(topic())
        self.assertEqual(
            self.rows("SELECT file_id FROM candidates WHERE task='t' AND depth=0 ORDER BY file_id"),
            [(16,), (17,)],
        )

    def test_rank_resumes_both_passes_and_keeps_the_unusual_numeric_guard(self):
        self.reviewed()
        with self.stop_after("guards"):
            self.assertFalse(graph.rank(self.db, "a", self.until))
        with patch.object(graph, "_guards", wraps=graph._guards) as guards:
            with self.stop_after("rank"):
                self.assertFalse(graph.rank(self.db, "a", self.until))
            self.assertEqual(guards.call_count, 15)
            self.assertEqual(self.rows("SELECT count(*) FROM ranks"), [(3,)])
            with patch.object(graph, "_score", wraps=graph._score) as score:
                self.assertTrue(graph.rank(self.db, "a", self.until))
                self.assertTrue(graph.rank(self.db, "a", self.until))
                self.assertEqual(score.call_count, 15)
            self.assertEqual(guards.call_count, 15)
        self.assertEqual(
            self.rows("SELECT file_id,line FROM ranks WHERE reason LIKE 'Редкое%'"), [(16, 17)]
        )
        self.assertEqual(graph.top(self.db, "a", 1)[0]["path"], "p/F16.java")

    def test_ledger_resumes_after_tail_write_and_ignores_stale_snapshot(self):
        self.reviewed()
        self.assertTrue(graph.rank(self.db, "a", self.until))
        self.out.write_text("previous ledger")
        with self.stop_after("export:"):
            self.assertFalse(graph.export(self.db, "a", self.out, "abc", self.until))
        self.assertEqual(self.out.read_text(), "previous ledger")
        part = self.out.with_name("." + self.out.name + ".part")
        with part.open("ab") as stream:
            stream.write(b'{"truncated":')
        with patch.object(graph, "_entry", wraps=graph._entry) as entry:
            self.assertTrue(graph.export(self.db, "a", self.out, "abc"))
            self.assertEqual(entry.call_count, 16)
            self.assertTrue(graph.export(self.db, "a", self.out, "abc"))
            self.assertEqual(entry.call_count, 16)
        self.assertFalse(part.exists())
        rows = [json.loads(row) for row in self.out.read_text().splitlines()]
        self.assertEqual([r["oid"] for r in rows], list(map(str, range(1, 20))))
        self.assertNotIn("symbols", rows[-1])
        self.assertEqual(rows[0]["symbols"][1]["name"], "settle")
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO inspected VALUES('a',1)")
        with self.stop_after("export:"):
            self.assertFalse(graph.export(self.db, "a", self.out, "abc", self.until))
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                "INSERT INTO observations VALUES('a',1,1,3,3,'candidate','x','y','z','receipt')"
            )
        self.assertTrue(graph.export(self.db, "a", self.out, "abc", self.until))
        first = json.loads(self.out.read_text().splitlines()[0])
        self.assertEqual(first["model_read"], 1)
        self.assertEqual(first["reviews"][0]["receipt"], "receipt")

    def test_actual_review_keeps_later_guards_on_a_line_without_leaking_ids(self):
        from investigator import repo_review

        self.assertTrue(self.expand())
        with closing(sqlite3.connect(self.db)) as c, c:
            for i in range(1, 19):
                threshold = 91 if i == 18 else 90
                code = (
                    f"void process(Loan{i} loan) {{ if (loan.valid(check())) accept(); "
                    f"if (loanId == 12345) reject(); if (amount >= {threshold}) reject(); }}\n"
                    "if (valid()) run(); if (password == PRIVATE) reject();\n"
                    "// if (amount > 4444) reject();\n"
                )
                summary = repo_review._analyse(code.encode(), ".java", {"amount"}, 0, self.until)
                signals = "\n".join(summary["signals"])
                self.assertIn(f"if (amount >= {threshold})", signals)
                self.assertIn("if (loan.valid(check()))", signals)
                self.assertIn("if (loanId == …)", signals)
                self.assertEqual(summary["counts"]["condition"], 2)
                for value in ("PRIVATE", "12345", "4444"):
                    self.assertNotIn(value, signals)
                c.execute(
                    "UPDATE candidates SET state='reviewed',summary=? WHERE file_id=?",
                    (json.dumps(summary), i),
                )
        self.assertTrue(graph.rank(self.db, "a", self.until))
        self.assertEqual(
            self.rows("SELECT file_id,line FROM ranks WHERE reason LIKE 'Редкое%'"), [(18, 1)]
        )
        self.assertEqual(graph.top(self.db, "a", 1)[0]["path"], "p/F18.java")
