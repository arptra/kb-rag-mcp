"""Navigate named code with empty model replies and ordinary read-only MCP schemas."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from investigator import routing, sources
from test_chain import exercise


def schema(*args):
    return {"schema": {"properties": {k: {"type": "string"} for k in args}, "required": list(args)}}


def step(catalog, hint, history=()):
    return routing.next_step(
        catalog,
        catalog,
        history,
        {"id": "Q1", "quote": "Два списания", "code_hints": hint},
        "списание",
        fallback=False,
    )


def record(raw, out="", **extra):
    return {
        "source": raw["source"],
        "action": {k: v for k, v in raw.items() if k not in ("source", "artifact")},
        "owner": "Q1",
        "code": 0,
        "out": out,
        "id": "E1",
        **extra,
    }


class PromptNavigation(unittest.TestCase):
    def test_silent_model_reads_a_real_checkout(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()

            def git(*args):
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

            git("init", "-q")
            (root / "src").mkdir()
            (root / "src/charge.py").write_text(
                "# filler\n" * 70 + "def apply_charge():\n    return 'charged'\n"
            )
            git("add", "src/charge.py")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "fixture",
            )
            q, _ = exercise(
                "cost",
                complaint="Проверь метод apply_charge в файле charge.py при повторе платежа",
                sources={"checkout": {"kind": "git", "url": str(root)}},
            )
            self.assertGreaterEqual(q["invocations"].get("read", 0), 1, q["invocations"])
            self.assertIn("src/charge.py", q["report"])

    def test_named_file_wins_and_finds_method_below_first_window(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "src").mkdir()
            (root / "src/charge.py").write_text(
                "# line\n" * 70 + "def apply_charge():\n    return 1\n"
            )
            (root / "other.py").write_text("def apply_charge(): return 0")
            catalog = {"local": {"kind": "git", "url": work}}
            hint = "метод apply_charge в файле charge.py"
            first = step(catalog, hint)
            self.assertEqual(first["query"], "charge.py#apply_charge")
            out = sources.file_action(root, first, "a" * 40, 4)["out"]
            second = step(catalog, hint, [record(first, out, git=True)])
            self.assertEqual(
                (second["action"], second["path"], second["line"]), ("read", "src/charge.py", 67)
            )
            self.assertIn("return 1", sources.file_action(root, second, "a" * 40, 4)["out"])

    def test_named_project_and_source_line_do_not_require_graph(self):
        catalog = {k: {"kind": "git", "url": f"git@host:{k}/debit.git"} for k in ("CORE", "WEB")}
        raw = step(catalog, "репозиторий CORE/debit файл src/Charge.java:85")
        self.assertEqual(
            (raw["source"], raw["action"], raw["path"], raw["line"]),
            ("CORE", "read", "src/Charge.java", 81),
        )
        self.assertIsNone(step(catalog, "repo=debit файл src/Charge.java:85"))
        self.assertIsNone(step(catalog, "repo=OPS/debit файл src/Charge.java:85"))

    def test_different_graph_and_bitbucket_schemas(self):
        catalog = {
            "lineage": {
                "kind": "mcp",
                "tools": {"findSymbol": schema("text"), "getService": schema("serviceId")},
            },
            "bitbucket": {
                "kind": "mcp",
                "tools": {"getRepository": schema("projectKey", "repoName")},
            },
        }
        hint = "Класс ChargeHandler"
        first = step(catalog, hint)
        self.assertEqual(first["arguments"], {"text": "ChargeHandler"})
        hits = routing.graph_hits(
            [{"data": {"services": [{"serviceId": "ledger"}]}}], first["tool"], server="lineage"
        )
        events = [record(first, graph_hits=hits)]
        second = step(catalog, hint, events)
        self.assertEqual(second["arguments"], {"serviceId": "ledger"})
        hits = routing.graph_hits(
            [
                {
                    "serviceId": "ledger",
                    "repository": "CORE/debit",
                    "path": "src/ChargeHandler.kt",
                    "lineNumber": 90,
                }
            ],
            second["tool"],
            server="lineage",
        )
        events.append(record(second, graph_hits=hits))
        third = step(catalog, hint, events)
        self.assertEqual(third["arguments"], {"repoName": "debit", "projectKey": "CORE"})
        events.append(record(third))
        catalog["origin"] = {"kind": "git", "url": "ssh://git@scm/CORE/debit.git", "evidence": "E1"}
        fourth = step(catalog, hint, events)
        self.assertEqual(
            (fourth["source"], fourth["action"], fourth["path"]),
            ("origin", "read", "src/ChargeHandler.kt"),
        )

    def test_repository_search_without_a_graph(self):
        for hint, key, slug in (
            ("сервис card-ledger, класс ChargeHandler", "card-ledger", "card-ledger-service"),
            ("Проверь ChargeHandler", "charge", "charge-service"),
        ):
            with self.subTest(hint=hint):
                catalog = {"scm": {"kind": "mcp", "tools": {"findRepositories": schema("keyword")}}}
                raw = step(catalog, hint)
                self.assertEqual(raw["arguments"], {"keyword": key})
                receipt = record(raw, repositories=["git-b", "noise"])
                for name, remote in [("noise", "unrelated"), ("git-b", slug)]:
                    catalog[name] = {
                        "kind": "git",
                        "url": "ssh://git@scm/CORE/" + remote + ".git",
                        "evidence": "E1",
                    }
                search = step(catalog, hint, [receipt])
                self.assertEqual((search["source"], search["query"]), ("git-b", "ChargeHandler"))
                read = step(
                    catalog,
                    hint,
                    [
                        receipt,
                        record(search, "src/ChargeHandler.kt:90: class ChargeHandler", git=True),
                    ],
                )
                self.assertEqual((read["path"], read["line"]), ("src/ChargeHandler.kt", 86))
                catalog["git-c"] = {
                    "kind": "git",
                    "url": "ssh://git@scm/WEB/" + slug + ".git",
                    "evidence": "E1",
                }
                receipt["repositories"].append("git-c")
                alternative = step(catalog, hint, [receipt])
                self.assertTrue(not alternative or alternative["action"] == "call")

    def test_service_and_class_line(self):
        graph = {"lineage": {"kind": "mcp", "tools": {"getService": schema("serviceName")}}}
        self.assertEqual(step(graph, "сервис ledger")["arguments"], {"serviceName": "ledger"})
        catalog = {"repo": {"kind": "git", "url": "/work/project"}}
        first = step(catalog, "ChargeHandler:77")
        second = step(
            catalog,
            "ChargeHandler:77",
            [record(first, "src/ChargeHandler.java:5: class ChargeHandler", git=True)],
        )
        self.assertEqual(second["line"], 73)

    def test_no_unknown_arguments_commands_or_disabled_tools(self):
        catalog = {
            "graph": {
                "kind": "mcp",
                "tools": {
                    "getService": schema("serviceId", "apiKey"),
                    "deleteAndFindService": schema("service"),
                },
            },
            "bitbucket": {"kind": "mcp", "tools": {"readAndDeleteRepository": schema("repoName")}},
        }
        hint = "service=ledger repository=CORE/debit"
        self.assertIsNone(step(catalog, hint))
        catalog["graph"].update(auto_reads=False, tools={"getService": schema("serviceId")})
        catalog["bitbucket"].update(auto_reads=False, tools={"findRepositories": schema("text")})
        self.assertIsNone(step(catalog, hint))
        for value in (
            "/tmp/file.py",
            "../escape.py",
            "ssh://git@host/ABC/repo.git",
            "../../../../secret.java",
        ):
            self.assertFalse(routing._targets(value)[3])
        self.assertFalse(routing._targets("repo=ssh://git@host/ABC/pay.git")[1])


class CloneRecovery(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.dest = self.root / "project"
        self.source = {"kind": "git", "url": "ssh://git@scm/CORE/debit.git"}

    def test_partial_transfer_is_discarded_then_checkout_is_verified(self):
        origin = self.root / "origin"
        origin.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", str(origin), *args], text=True).strip()

        git("init", "-q")
        (origin / "debit.py").write_text("first")
        git("add", "debit.py")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "first",
        )
        ref = git("rev-parse", "HEAD")
        (origin / "debit.py").write_text("second")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qam",
            "second",
        )
        paths = []
        real = sources.git_remote

        def transfer(source, argv, cwd, timeout):
            path = Path(argv[-1])
            paths.append(path)
            if len(paths) == 1:
                path.mkdir()
                (path / "partial").write_text("discard")
                return sources.response(code=128, err="fatal: early EOF")
            self.assertFalse(paths[0].exists())
            return real(source, argv, cwd, timeout)

        with patch.object(sources, "git_remote", transfer):
            result = sources.prepare(
                dict(self.source, url=str(origin), revision=ref), self.dest, 10
            )
        self.assertEqual(result["code"], 0, result)
        self.assertEqual((result["version"], result["clone_attempts"]), (ref, 2))
        self.assertEqual((self.dest / "debit.py").read_text(), "first")
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual(set(self.root.iterdir()), {self.dest, origin})

    def test_no_retry_for_access_or_non_network_failures(self):
        for error in (
            "Permission denied (publickey). Connection reset by peer",
            "Host key verification failed. fatal: early EOF",
            "repository not found",
            "could not read from remote repository",
        ):
            with (
                self.subTest(error=error),
                patch.object(
                    sources, "git_remote", return_value=sources.response(code=128, err=error)
                ) as clone,
            ):
                self.assertEqual(sources.prepare(self.source, self.dest, 10)["code"], 128)
                self.assertEqual(clone.call_count, 1)
                self.assertFalse(self.dest.exists())

    def test_network_retry_shares_deadline_with_revision_validation(self):
        clock = [0]
        budgets = []

        def transfer(source, argv, cwd, timeout):
            budgets.append(timeout)
            if len(budgets) == 1:
                clock[0] += 7
                return sources.response(code=128, err="connection reset by peer")
            Path(argv[-1]).mkdir()
            clock[0] += 1
            return sources.response()

        def run(argv, cwd, timeout):
            budgets.append(timeout)
            clock[0] += 0.5
            return sources.response("a" * 40 if len(budgets) < 5 else "b" * 40)

        with (
            patch.object(sources, "monotonic", lambda: clock[0]),
            patch.object(sources, "git_remote", transfer),
            patch.object(sources, "subprocess_result", run),
        ):
            result = sources.prepare(self.source, self.dest, 10)
        self.assertEqual(budgets, [10, 3, 2, 1.5, 1])
        self.assertNotEqual(result["code"], 0)
        self.assertFalse(result["version"])
        self.assertFalse(self.dest.exists())

    def test_foreign_project_and_symlinks_are_untouched(self):
        self.dest.mkdir()
        marker = self.dest / "important.txt"
        marker.write_text("untouched")
        alias = self.root / "alias"
        alias.symlink_to(self.dest, target_is_directory=True)
        with patch.object(sources, "git_remote") as clone:
            for path in (self.dest, alias, marker):
                self.assertNotEqual(sources.prepare(self.source, path, 10)["code"], 0)
            clone.assert_not_called()
        self.assertEqual(marker.read_text(), "untouched")
        self.assertTrue(alias.is_symlink())
