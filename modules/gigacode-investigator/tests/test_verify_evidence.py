import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.common import dump, write
from investigator.engine import Coordinator
from investigator.sources import file_action
from investigator.store import Case
from investigator.verify_evidence import evidence, validate_citations


class VerificationEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.report = self.root / "complaint.md"
        self.report.write_text("Фильтр пропустил событие.")
        self.case = Case(self.root / "cases/.verifications/verify-1", create=True)
        self.addCleanup(self.case.db.close)
        self.case.put("epoch", 1)
        self.case.put("verification", {"input_path": str(self.report), "origin": ""})
        self.case.put(
            "config",
            {
                "data_mode": "test",
                "sources": {
                    "corp-kb": {"kind": "mcp", "server": "corp-kb"},
                    "history": {"kind": "history_files", "path": str(self.root)},
                    "kb": {"kind": "files", "path": str(self.root)},
                    "repo": {"kind": "git", "url": str(self.root)},
                    "scm": {"kind": "mcp", "server": "bitbucket"},
                    "db": {"kind": "mcp", "server": "mcp-db"},
                },
            },
        )
        self.co = Coordinator(self.case)
        self.co.catalog = {k: {} for k in self.co.sources}
        self.q = {"id": "Q1", "operation": "E42"}

    def add(
        self,
        name,
        content,
        *,
        qid="Q1",
        epoch=1,
        action="call",
        tool=None,
        version="",
        code=0,
        code_ref=None,
        **kwargs,
    ):
        ref = "E" + str(self.case.db.execute("SELECT count(*) FROM attempts").fetchone()[0])
        path = f"evidence/{ref}.json"
        intent = dict(source=name, action=dict(action=action, tool=tool, **kwargs))
        out = content if isinstance(content, str) else dump(content)
        write(
            self.case.path / path,
            dump(dict(id=ref, code=code, version=version, out=out, code_ref=code_ref)),
        )
        self.case.db.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)",
            (ref, ref, epoch, qid, action, dump(intent), int(ref[1:]), 0, path),
        )
        return ref

    def test_local_report_case_artifacts_and_file_aliases_are_not_evidence(self):
        (self.root / "alias.md").hardlink_to(self.report)
        write(self.root / "cases/old/brief.md", "Прежний вывод про фильтр")
        write(self.root / "cases/old/evidence/E1.json", "Фильтр по версии агента")
        write(self.root / "manual.txt", "Фильтр меняет статус после обработки.")
        job = {"query": "фильтр", "action": "search"}
        result = file_action(self.root, job, "", 2)
        self.assertIn("complaint.md", result["out"])
        self.add("kb", result["out"], **job)
        self.add("history", "cases/old/brief.md:1: Вывод оператора", action="lookup")
        facts = evidence(self.co, self.q)
        self.assertEqual([f["output"] for f in facts], ["Фильтр меняет статус после обработки."])
        self.assertEqual(facts[0]["kind"], "kb")

    def test_kb_and_graph_skip_echo_errors_stale_and_unrelated_receipts(self):
        query = "фильтр не сработал"
        for data in (
            {"query": query, "results": []},
            {"results": [{"title": query, "score": 1}]},
            {"query": query, "result_count": 0, "content": query},
            {"results": [{"excerpt": query}]},
            {"error": query, "content": query},
            "Запрос: " + query + "\nНичего не найдено.",
            '{"query": "скрытый запрос", "results": [',
        ):
            self.add("corp-kb", data, tool="kb_search", arguments={"query": query})
        for attrs in (
            {"epoch": 0},
            {"qid": "Q2"},
            {"code": 1},
            {"action": "clone"},
            {"action": "discover"},
            {"action": "describe"},
            {"action": "claim_probe"},
        ):
            self.add("corp-kb", "Ложная улика", tool="kb_search", **attrs)
        first = self.add(
            "corp-kb",
            {"query": query, "results": [{"title": query, "excerpt": "Статус изменён."}]},
            qid="*",
            tool="kb_search",
        )
        second = self.add(
            "corp-kb",
            {"query": query, "results": [{"service_id": "payment", "label": "Handler"}]},
            tool="code_graph_search",
        )
        facts = evidence(self.co, self.q)
        self.assertEqual([(f["id"], f["kind"]) for f in facts], [(first, "kb"), (second, "graph")])
        self.assertEqual(facts[0]["output"], "Статус изменён.")
        self.assertIn("Handler", facts[1]["output"])
        self.assertNotIn(query, facts[1]["output"])

    def test_history_and_source_require_content_and_revision(self):
        sha = "a" * 40
        self.add("history", "audit.log:3: op=E42 attempt=A7 sha=" + sha, action="lookup")
        self.add("db", {"operation": "E42", "rows": []}, tool="execute_sql")
        self.add(
            "db",
            {
                "sql": "не цитировать",
                "rows": [{"operation": "E42", "attempt": "A7", "result": "done", "sha": sha}],
            },
            tool="execute_sql",
        )
        self.add("repo", "app.py:2: return enabled", action="read", version=sha, path="app.py")
        self.add("repo", "app.py:2: return disabled", action="search", version=sha)
        self.add("repo", "app.py:2: return fallback", action="read", version="HEAD", path="app.py")
        ref = dict(revision=sha, path="src/Handler.java", repository="demo")
        self.add(
            "scm",
            {"path": "src/Handler.java", "lines": [{"text": "if (enabled) {"}]},
            version=sha,
            code_ref=ref,
            tool="get_file",
        )
        self.add(
            "scm",
            {"path": "src/Handler.java", "revision": sha},
            version=sha,
            code_ref=ref,
            tool="get_file",
        )
        facts = evidence(self.co, self.q)
        self.assertEqual(
            [f["kind"] for f in facts], ["history", "history", "code", "other", "other", "code"]
        )
        self.assertIn(sha, facts[0]["output"])
        self.assertNotIn("не цитировать", facts[1]["output"])
        self.assertTrue(all(v in facts[1]["output"] for v in ("E42", "A7", sha, "done")))
        self.assertNotIn("\n", facts[1]["output"])
        self.assertEqual(facts[-1]["output"], "if (enabled) {")

    def test_limit_prioritizes_the_operation(self):
        self.add(
            "history",
            "\n".join(f"trace.log:{i}: op=E{i} " + ("x" * 180) for i in range(48)),
            action="lookup",
        )
        (fact,) = evidence(self.co, self.q)
        self.assertLessEqual(len(fact["output"]), 5500)
        self.assertIn("op=E42", fact["output"])

    def test_exact_citation_and_canonical_source(self):
        ref = self.add(
            "corp-kb", {"content": "Сверить время. " + "а" * 501}, tool="kb_get_document"
        )
        facts = evidence(self.co, self.q)
        valid = dict(
            id=ref, quote="Сверить время.", side="against", kind="history", source="подмена"
        )
        (item,) = validate_citations([valid], facts)
        self.assertEqual(
            item,
            dict(
                id=ref,
                source="corp-kb",
                kind="kb",
                action="kb_get_document",
                version="",
                quote=valid["quote"],
                side="against",
            ),
        )
        self.assertEqual(validate_citations([], []), [])
        for data in (
            None,
            [1],
            [valid] * 9,
            [dict(valid, quote="а" * 501)],
            [dict(valid, quote=" ")],
            [dict(valid, quote="Сверить дату.")],
            [dict(valid, id="E404")],
            [dict(valid, side="maybe")],
            [dict(valid, id=[])],
            [dict(valid, side={})],
        ):
            with self.assertRaises(ValueError):
                validate_citations(data, facts)
