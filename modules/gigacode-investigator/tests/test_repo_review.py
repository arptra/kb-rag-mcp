"""Complete, bounded Git review and reproducible line references."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from investigator import repo_graph, repo_index  # noqa: E402
from investigator import repo_review as review  # noqa: E402


class Review(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "src"
        self.root.mkdir()
        self.db = self.root.parent / "idx.sqlite"
        self.until = time.monotonic() + 45

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.email=test@invalid.example", "-c", "user.name=Test", *args],
            env=dict(PATH=os.environ["PATH"], HOME=str(self.root.parent), GIT_CONFIG_NOSYSTEM="1"),
            cwd=self.root,
            text=True,
        ).strip()

    def prepare(self, files):
        self.git("init", "-q")
        for name, text in files.items():
            (self.root / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "test")
        idx = repo_index.build(self.root, self.git("rev-parse", "HEAD"), self.db, self.until)
        self.assertEqual(idx["indexed"], len(files))
        self.expand("a")

    def expand(self, task):
        self.assertTrue(repo_graph.expand(self.db, task, "loan amount", [], [], set(), self.until))

    def rows(self, task="a"):
        with closing(sqlite3.connect(self.db)) as con:
            return {
                path: json.loads(data or "{}")
                for path, data in con.execute(
                    "SELECT f.path,c.summary FROM files f JOIN candidates c ON c.file_id=f.id WHERE c.task=?",
                    (task,),
                )
            }

    def test_find_the_one_different_boundary_after_the_first_250_handlers(self):
        self.prepare(
            {
                f"Loan{i:03}.java": f"class Loan{i} {{\n"
                + "\n" * 80
                + "void handle(int amount) { if (amount "
                + (">=" if i == 251 else ">")
                + " 1000) reject(); }\n}\n"
                for i in range(260)
            }
        )
        progress = []
        with patch.object(repo_index, "blobs", wraps=repo_index.blobs) as blobs:
            stats = review.review(self.root, self.db, "a", self.until, progress=progress.append)
            self.assertLessEqual(blobs.call_count, 3)
        self.assertEqual(stats["lines"], 83 * 260)
        self.assertEqual(progress[-1], stats)
        self.assertEqual(stats["reviewed"], 260)
        self.assertTrue(repo_graph.rank(self.db, "a", self.until))
        with closing(sqlite3.connect(self.db)) as con:
            result = con.execute(
                "SELECT f.path,r.line FROM files f JOIN ranks r ON r.file_id=f.id WHERE r.task='a' ORDER BY score DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(result, ("Loan251.java", 82))
        self.expand("b")
        with patch.object(repo_index, "blobs", side_effect=AssertionError):
            for task in ("a", "b"):
                self.assertEqual(review.review(self.root, self.db, task, self.until), stats)
        self.assertEqual(self.rows(), self.rows("b"))

    def test_deadline_and_missing_object_leave_auditable_states(self):
        self.prepare({f"Loan{i}.kt": f"fun process{i}() = amount" for i in range(4)})
        original = repo_index.blobs

        def partial(root, oids, until):
            yield from original(root, oids[:2], until)
            raise TimeoutError

        self.assertEqual(review.review(self.root, self.db, "a", 0)["pending"], 4)
        with patch.object(repo_index, "blobs", side_effect=partial):
            before = review.review(self.root, self.db, "a", self.until)
        self.assertEqual((before["reviewed"], before["pending"], before["failed"]), (2, 2, 0))

        def missing(root, oids, until):
            self.assertEqual(len(oids), 2)
            yield from original(root, oids[1:], until)

        with patch.object(repo_index, "blobs", side_effect=missing):
            after = review.review(self.root, self.db, "a", self.until)
        self.assertEqual((after["reviewed"], after["pending"], after["failed"]), (3, 0, 1))
        self.assertEqual(sum(v.get("error") == "missing_blob" for v in self.rows().values()), 1)

    def test_comments_secrets_config_and_ids_are_not_retained(self):
        data = b"""/* if (amount > 4355) throw Error();
same */
@KafkaListener(topics="inbox-1234")
@Transactional
if (loanId == 55661) throw new BadLoan("Some User");
if (passwd == FOO) reject();
if (amount >= 1900 && ledger.existsByIdempotencyKey()) return;
ledger.debit(amount);
ledger.debit(amount);
item.setStatus(Status.DECLINED);
outbox.publishEvent("DO-NOT-KEEP");"""
        result = review._analyse(data, ".java", {"amount"}, 1, self.until)
        raw = json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["counts"]["condition"], 3)
        self.assertEqual(result["scanned_lines"], 11)
        for key in (
            "transaction",
            "entry",
            "duplicate",
            "write",
            "event",
            "repeated_call",
            "status",
            "error",
        ):
            self.assertIn(key, result["counts"])
        self.assertIn("L7", raw)
        self.assertIn(">= 1900", raw)
        for bad in ("4355", "55661", "Some User", "FOO", "inbox-1234", "DO-NOT-KEEP"):
            self.assertNotIn(bad, raw)
        for suffix in review._CONFIG:
            result = review._analyse(
                b"retry.backoff: Customer123456\noutbox.topic=PRIVATE", suffix, set(), 0, self.until
            )
            self.assertIn("retry", result["counts"])
            self.assertNotIn("Customer", str(result))
            self.assertNotIn("PRIVATE", str(result))

    def test_only_pending_rows_can_be_overwritten(self):
        self.prepare({"A.py": "if amount >= 10: debit()\n"})
        original = repo_index.blobs

        def changed(root, oids, until):
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE candidates SET state='failed',summary='{}' WHERE task='a'")
            yield from original(root, oids, until)

        with patch.object(repo_index, "blobs", side_effect=changed):
            result = review.review(self.root, self.db, "a", self.until)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.rows(), {"A.py": {}})
