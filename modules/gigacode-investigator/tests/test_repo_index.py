"""Immutable Git inventory, resume boundaries and bounded blob reads. No external repositories."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from time import monotonic
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import repo_index, repo_symbols


class GitIndex(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        work = Path(folder.name).resolve()
        self.home = work / "home"
        self.home.mkdir()
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "PATH": os.environ["PATH"],
                "TMPDIR": str(work),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_ALLOW_PROTOCOL": "",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        self.root = work / "repo"
        self.root.mkdir()
        self.db = work / "case" / "index.sqlite"
        self.git("init", "-q")
        self.git("config", "user.name", "Isolated")
        self.git("config", "user.email", "test@example.invalid")

    def git(self, *args):
        return (
            subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.PIPE)
            .decode()
            .strip()
        )

    def commit(self, files):
        for path, data in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        self.git("add", "-f", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def index(self, sha, **kwargs):
        stats = repo_index.build(self.root, sha, self.db, monotonic() + 20, **kwargs)
        self.assertEqual(
            stats["tracked"], sum(stats[k] for k in ("indexed", "excluded", "pending", "failed"))
        )
        self.assertEqual(sum(stats["reasons"].values()), stats["failed"] + stats["excluded"])
        return stats

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql).fetchall()

    def test_only_the_verified_commit_is_indexed_and_symbols_keep_case(self):
        path = "payments/debit/src/main/java/Svc.java"
        sha = self.commit(
            {
                path: "package x;\npublic class Svc {\n  void postDebit(){ ledger.write(); }\n}\n",
                "main.py": "def handlePayment():\r\n    return 'PRIVATE_TEXT_NOT_A_SYMBOL'",
                "Пример с пробелом.kt": "class Платеж\n",
                "mapper.xml": '<mapper namespace="x.RecordMapper"><select id="loadRecord">SELECT * FROM posting_table</select></mapper>',
                "cfg.properties": "queue.topic=customer.approval\n",
            }
        )
        self.git("rm", "-q", path)
        (self.root / "main.py").write_text("def changed(): pass")
        (self.root / "not_committed.py").write_text("def notTracked(): pass")
        self.git("add", "-A")
        self.git("commit", "-qm", "changed")
        self.git("replace", sha, "HEAD")
        stats = self.index(sha)
        self.assertTrue(stats["complete"])
        self.assertEqual((stats["tracked"], stats["indexed"], stats["lines"]), (5, 5, 9))
        self.assertEqual(
            self.rows("SELECT module FROM files WHERE path LIKE '%Svc.java'"), [("payments/debit",)]
        )
        names = set(self.rows("SELECT name,kind FROM symbols"))
        for item in (
            ("Svc", "type"),
            ("postDebit", "method"),
            ("handlePayment", "method"),
            ("loadRecord", "method"),
            ("posting_table", "sql"),
            ("customer.approval", "route"),
        ):
            self.assertIn(item, names)
        self.assertNotIn(("changed", "method"), names)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"PRIVATE_TEXT_NOT_A_SYMBOL", self.db.read_bytes())
        self.assertNotIn(b"SELECT * FROM posting_table", self.db.read_bytes())
        self.assertGreaterEqual(len(self.rows("PRAGMA index_list('symbols')")), 2)

    def test_account_for_every_tracked_path_without_reading_secrets_links_or_giant_files(self):
        base = self.commit({"safe.py": "def ok(): pass\n"})
        (self.home / "outside.py").write_text("def shouldNotBeRead(): pass")
        (self.root / "linked.py").symlink_to(self.home / "outside.py")
        sha = self.commit(
            {
                "huge.java": b"x" * (repo_index.MAX_FILE + 1),
                "unusual.sql": b"select \x90",
                "binary.go": b"package\0name",
                "file_lfs.kt": "version https://git-lfs.github.com/spec/v1\noid sha256:abc",
                "packed.js": "." * 70000,
                "build/tmp.py": "def notScanned(): pass",
                ".settings/k.kt": "class Hidden",
                "notes.txt": "contents are not indexed",
                "bad\nname.ts": "export const x=2;",
                "secret.xml": "<mapper/>",
                "src/application.yaml": "password: VERY_PRIVATE_SAMPLE",
                "database.json": '{"url":"jdbc:postgresql://app:PRIVATE_DATA@server/db"}',
                "run.py": "raise Exception('PROJECT_CODE_MUST_NOT_RUN')",
            }
        )
        self.git("update-index", "--add", "--cacheinfo", "160000," + base + ",submodule")
        self.git("commit", "-qm", "add gitlink")
        sha = self.git("rev-parse", "HEAD")
        requested = []
        original = repo_index._batch

        def capture(root, oids, until):
            def values():
                for oid in oids:
                    requested.append(oid)
                    yield oid

            yield from original(root, values(), until)

        with patch.object(repo_index, "_batch", capture):
            stats = self.index(sha)
        self.assertTrue(stats["complete"])
        self.assertEqual(stats["tracked"], len(self.git("ls-tree", "-rz", sha).split("\0")) - 1)
        self.assertEqual(stats["indexed"], 2)
        self.assertEqual(stats["failed"], 5)
        for reason in ("too_large", "encoding", "binary", "long_line", "lfs_pointer"):
            self.assertEqual(stats["failed_reasons"][reason], 1)
        for reason in ("submodule", "symlink", "unsupported", "unsafe_path", "hidden", "generated"):
            self.assertEqual(stats["reasons"][reason], 1)
        self.assertEqual(stats["reasons"]["sensitive"], 3)
        for path in ("secret.xml", "linked.py", "huge.java", "build/tmp.py"):
            self.assertNotIn(self.git("rev-parse", sha + ":" + path), requested)
        for marker in (b"VERY_PRIVATE_SAMPLE", b"PRIVATE_DATA", b"PROJECT_CODE_MUST_NOT_RUN"):
            self.assertNotIn(marker, self.db.read_bytes())

    def test_pagination_parameter_does_not_hide_other_methods(self):
        sha = self.commit(
            {
                "Api.java": "class Api {\n String token = MUST_NEVER_APPEAR;\n void postPayment(){ debit(); }\n}\n",
                "app.yaml": "password: MUST_NEVER_APPEAR\n",
            }
        )
        stats = self.index(sha)
        self.assertEqual(stats["indexed"], 1)
        self.assertEqual(stats["excluded"], 1)
        self.assertEqual(self.rows("SELECT line FROM symbols WHERE name='postPayment'"), [(3,)])
        self.assertNotIn(b"MUST_NEVER_APPEAR", self.db.read_bytes())
        oid = self.git("rev-parse", sha + ":Api.java")
        data = list(repo_index.blobs(self.root, [oid], monotonic() + 5))[0][1]
        self.assertNotIn(b"MUST_NEVER_APPEAR", data)
        self.assertIn(b"debit", data)

    def test_checkpoints_resume_inventory_and_index_without_double_work(self):
        sha = self.commit({f"src/a{i}.py": f"def call{i}(): return {i}\n" for i in range(9)})

        def pause_inventory(stats):
            if stats["tracked"] >= 3 and not stats["inventory_complete"]:
                raise TimeoutError

        def pause_index(stats):
            if stats["indexed"] >= 4:
                raise TimeoutError

        with patch.object(repo_index, "_INVENTORY_BATCH", 3):
            first = self.index(sha, progress=pause_inventory)
        self.assertFalse(first["complete"])
        self.assertFalse(first["inventory_complete"])
        self.assertEqual(first["tracked"], 3)
        with patch.object(repo_index, "_BATCH", 4):
            second = self.index(sha, progress=pause_index)
        self.assertEqual((second["indexed"], second["pending"]), (4, 5))
        self.assertTrue(second["inventory_complete"])
        self.assertFalse(second["complete"])
        with patch.object(repo_symbols, "extract", wraps=repo_symbols.extract) as parser:
            final = self.index(sha)
            self.assertEqual(parser.call_count, 5)
        self.assertEqual(len(self.rows("SELECT * FROM files")), 9)
        self.assertEqual(len(self.rows("SELECT * FROM symbols WHERE kind='method'")), 9)
        self.assertTrue(final["complete"] and final["reused"])
        with (
            patch.object(repo_index, "_tree", side_effect=AssertionError("rescanned tree")),
            patch.object(repo_index, "_batch", side_effect=AssertionError("reread blobs")),
        ):
            self.assertEqual(self.index(sha), final)

    def test_interrupted_file_is_atomic_and_parser_errors_are_counted_without_raw_details(self):
        sha = self.commit({"a.py": "def finish(): pass", "z.py": "def crash(): pass"})

        def stop(path, text):
            yield ("part", "type", 1, "", "")
            raise TimeoutError

        with patch.object(repo_symbols, "extract", stop):
            self.assertEqual(self.index(sha)["pending"], 2)
        self.assertFalse(self.rows("SELECT * FROM symbols"))
        parser = repo_symbols.extract

        def parse(path, text):
            if path == "z.py":
                yield ("part", "type", 1, "", "")
                raise ValueError("HIDDEN_PARSER_DETAILS")
            yield from parser(path, text)

        with patch.object(repo_symbols, "extract", parse):
            result = self.index(sha)
        self.assertEqual(result["failed_reasons"], {"extract": 1})
        self.assertEqual(self.rows("SELECT name FROM symbols"), [("finish",)])
        self.assertNotIn(b"HIDDEN_PARSER_DETAILS", self.db.read_bytes())

    def test_oid_validation_order_deadline_and_no_git_filters(self):
        sha = self.commit(
            {"x.py": b"print('test')\n", "y.kt": "class A\n", "unsafe.json": '{"password":"xyz"}'}
        )
        self.git("config", "filter.unsafe.smudge", "touch SHOULD_NOT_RUN")
        (self.root / ".gitattributes").write_text("*.py filter=unsafe\n")
        a, b, secret = [
            self.git("rev-parse", sha + ":" + path) for path in ("x.py", "y.kt", "unsafe.json")
        ]
        data = list(repo_index.blobs(self.root, [a, sha, "0" * 40, b, secret, a], monotonic() + 5))
        self.assertEqual(
            data, [(a, b"print('test')\n"), (b, b"class A\n"), (a, b"print('test')\n")]
        )
        self.assertFalse((self.root / "SHOULD_NOT_RUN").exists())
        with self.assertRaises(TimeoutError):
            list(repo_index.blobs(self.root, [a], monotonic() - 1))
        self.assertFalse(repo_index.build(self.root, sha, self.db, monotonic() - 1)["complete"])
        for value in ("HEAD", "--help", a[:12], a + "\n" + b):
            with self.assertRaises(ValueError):
                self.index(value)
            with self.assertRaises(ValueError):
                list(repo_index.blobs(self.root, [value], monotonic() + 3))
        with self.assertRaises(ValueError):
            self.index(a)

    def test_sha_invalidation_case_isolation_and_private_destination(self):
        first = self.commit({"svc.py": "def original(): pass"})
        other_db = self.home / "other-case" / "index.sqlite"
        self.assertFalse(self.index(first)["reused"])
        second = self.commit({"svc.py": "def later(): pass"})
        self.assertFalse(self.index(second)["reused"])
        self.assertEqual(self.rows("SELECT name FROM symbols"), [("later",)])
        result = repo_index.build(self.root, first, other_db, monotonic() + 3)
        self.assertFalse(result["reused"])
        with closing(sqlite3.connect(other_db)) as other:
            self.assertEqual(other.execute("SELECT name FROM symbols").fetchall(), [("original",)])
        alias = self.home / "alias"
        alias.symlink_to(self.db)
        for target in (alias, self.root / "index.sqlite"):
            with self.assertRaises(ValueError):
                repo_index.build(self.root, first, target, monotonic() + 3)
