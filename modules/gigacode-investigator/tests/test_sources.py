import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import sources
from investigator.engine import Coordinator
from investigator.sources import diagnostic_files, remote, snapshot


class Adapters(unittest.TestCase):
    def test_existing_http_routes_and_parameters(self):
        class Reply:
            headers = {"ETag": "rev-1"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, limit):
                return json.dumps({"documents": ["doc1"]}).encode()

        with patch.object(sources.urllib.request, "build_opener") as factory:
            opener = factory.return_value
            opener.open.return_value = Reply()
            for kind, path in (
                ("kb_http", "/api/v1/search?query=test&top_k=4"),
                ("graph_http", "/api/search?query=test&limit=4"),
            ):
                r = remote({"kind": kind, "url": "http://localhost:9000"}, "test", 10)
                self.assertEqual(
                    opener.open.call_args.args[0].full_url, "http://localhost:9000" + path
                )
                self.assertIn("doc1", r["out"])
                self.assertEqual(r["version"], "rev-1")

    def test_snapshot_changes_and_test_files_stay_in_clone(self):
        with tempfile.TemporaryDirectory() as work:
            p = Path(work) / "rule.md"
            p.write_text("before")
            s = {"kind": "files", "path": work}
            before = snapshot(s)
            p.write_text("after")
            self.assertNotEqual(before, snapshot(s))
        good = {"src/test/java/example/BoundaryTest.java": "class BoundaryTest {}"}
        self.assertEqual(diagnostic_files(good), good)
        for name in (
            "tests/../code.py",
            "src/main/java/Service.java",
            "/tmp/test.py",
            "tests/.hidden.py",
        ):
            with self.assertRaises(ValueError):
                diagnostic_files({name: "x"})

    def test_returned_fixture_requires_configured_runner(self):
        engine = Coordinator.__new__(Coordinator)
        engine.catalog = {
            "service": {"kind": "git", "version": "abc", "checks": ["test"], "new_test_files": True}
        }
        engine.sources = {"service": {"kind": "git"}}
        check = {
            "source": "service",
            "action": "test",
            "check": "test",
            "input": {},
            "predictions": ["applied", "skipped"],
            "hypotheses": ["event clock", "processing clock"],
            "files": {"tests/test_handler.py": "from handler import handle"},
        }
        self.assertEqual(engine.normalize(check)[1]["files"], check["files"])
        engine.catalog["service"]["new_test_files"] = False
        with self.assertRaises(ValueError):
            engine.normalize(check)
