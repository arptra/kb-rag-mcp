import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import ROOT, Harness, call

sys.path.insert(0, str(ROOT / "app"))
from investigator.access import ssh_url
from investigator.database import check_query
from investigator.memory import features, rank
from investigator.roles import MODEL_ROLES


class Experience(unittest.TestCase):
    def test_installed_recall_and_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp))
            h.run()
            first = h.case
            index = first / "experience.json"
            raw = index.read_text()
            self.assertNotIn("E42", raw)
            self.assertNotIn("A7", raw)
            self.assertNotIn("09:59", raw)
            self.assertNotIn("UNSUPPORTED WRITER CLAIM", (first / "report.md").read_text())
            index.unlink()
            rebuild = call([*h.base_cmd, "memory", "--rebuild", "--json"])
            self.assertEqual(rebuild.returncode, 0, rebuild.stderr)
            self.assertEqual(json.loads(index.read_text()), json.loads(raw))
            best = next(v for v in json.loads(rebuild.stdout) if v["goal"] == "incident")
            self.assertEqual(best["confirmed"], 1)
            self.assertIn("boundary", best["verified_method"]["parameters"])
            self.assertEqual(best["verified_method"]["verification"], "service/fixture")
            note = call(
                [*h.base_cmd, "feedback", first.name, "Q2", "Проверь PaymentHandler через граф"]
            )
            self.assertEqual(note.returncode, 0, note.stderr)
            again = call(
                [*h.base_cmd, "run", "--ticket", str(h.ticket), "--no-speculation"],
                env=dict(os.environ, EXPECT_RECALL="yes"),
            )
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertIn("Найдено похожих стратегий", again.stdout)
            state = json.loads(call([*h.base_cmd, "status", "--json"]).stdout)
            self.assertNotEqual(first.name, state["case"])
            self.assertIn("Подсказки оператора из похожих дел", again.stdout)
            self.assertEqual(state["questions"][0]["hints"], [])
            self.assertEqual(state["questions"][1]["hints"], ["Проверь PaymentHandler через граф"])
            self.assertEqual(
                ["установлен", "установлен"], [q["status"] for q in state["questions"]]
            )
            self.assertNotIn("Исследую альтернативную", again.stdout)
            self.assertIn("Запускаю проверку", again.stdout)
            before = json.loads(call([*h.base_cmd, "memory", "--json"]).stdout)
            for _ in range(2):
                self.assertEqual(
                    before, json.loads(call([*h.base_cmd, "memory", "--json", "--rebuild"]).stdout)
                )
            config = json.loads(h.cfg.read_text())
            config["sources"].pop("audit")
            h.cfg.write_text(json.dumps(config))
            self.assertEqual([], json.loads(call([*h.base_cmd, "memory", "--json"]).stdout))

    def test_semantic_tags_and_negative_experience(self):
        old = features("Деньги сняли повторно", ["дубликат", "платёж"])
        new = features("Два списания по договору", ["дубликат", "платёж"])
        win = dict(
            features=old,
            goal="incident",
            steps=["ops/search"],
            failures=[],
            outcome="incident",
            seconds=12,
            method=None,
            inconclusive=[],
        )
        failed = dict(win, steps=["db/lookup"], failures=["db/query"], outcome="partial")
        ranked = rank([failed, win], new, "incident")
        self.assertEqual(ranked[0]["confirmed"], 1)
        self.assertEqual(ranked[1]["failed_steps"], ["db/query"])
        self.assertEqual(rank([win], features("Тариф", ["комиссия"]), "incident"), [])
        self.assertTrue({"writer", "memory", "devil", "data"} <= MODEL_ROLES)

    def test_database_queries_and_ssh_fallback(self):
        def validate(sql):
            check_query("mcp-db", "execute_sql", {}, {"sql": sql})

        validate("WITH x AS (SELECT id FROM orders) SELECT id FROM x LIMIT 1;")
        for sql in (
            "delete from t",
            "SELECT 1; DROP TABLE t",
            "WITH x AS (UPDATE t SET n=1) SELECT 1",
            "SELECT a INTO b FROM t",
            "SELECT nextval('a')",
            "SELECT 1 -- test",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate(sql)
        self.assertEqual(
            ssh_url("https://bb.example/scm/team/pay.git"), "ssh://git@bb.example:7999/team/pay.git"
        )
        self.assertEqual(
            ssh_url("https://bb.example/scm/team/pay.git", "ssh://git@internal:8022"),
            "ssh://git@internal:8022/team/pay.git",
        )
        self.assertIsNone(ssh_url("https://example.invalid/other/repo.git"))
        self.assertIsNone(ssh_url("/tmp/local-repo"))
