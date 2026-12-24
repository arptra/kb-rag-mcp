import sqlite3
import time
import unittest
from contextlib import closing

import test_repo_index
from investigator import legacy_text


class LegacyExports(unittest.TestCase):
    def test_opt_in_extra_extension_never_proves_a_source(self):
        h = test_repo_index.GitIndex()
        h.setUp()
        self.addCleanup(h.doCleanups)
        sha = h.commit(
            {
                "one.plx": "procedure BUILD_LEDGER is begin null; end;",
                "secret.plx": "password=private\nprocedure BUILD_LEDGER is begin null; end;",
                "bytes.plx": b"not\0text",
                "other.dat": "procedure BUILD_LEDGER is begin null; end;",
            }
        )
        h.index(sha)
        result = legacy_text.scan(
            h.root, h.db, "task", [".plx"], ["BUILD_LEDGER"], time.monotonic() + 5
        )
        self.assertEqual(result["indexed"], 1, result)
        self.assertEqual(result["matches"], 1, result)
        self.assertEqual(result["leads"][0]["path"], "one.plx")
        with closing(sqlite3.connect(h.db)) as db:
            self.assertEqual(
                db.execute("select count(*) from files where state!='excluded'").fetchone()[0], 0
            )
