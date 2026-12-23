"""One more bounded pass through unfinished questions, with the original journal."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_acceptance import ROOT, Harness, call

sys.path.insert(0, str(ROOT / "app"))
from investigator.cli import extend_budget
from investigator.store import Case


class Extend(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def harness(self, **limits):
        h = Harness(self.root)
        cfg = json.loads(h.cfg.read_text())
        cfg.update(limits)
        h.cfg.write_text(json.dumps(cfg))
        return h

    def extend(self, h, *args):
        result = call([*h.base_cmd, "resume", h.case.name, "--extend", *args])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def test_existing_receipts_and_completed_question_are_unchanged(self):
        h = self.harness(rounds=2, checks_per_question=2)
        h.run()
        first, second = h.status()["questions"]
        self.assertEqual(first["status"], "установлен")
        self.assertEqual(second["stop"], "Исчерпан лимит проверок")
        report = (h.case / "report.md").read_bytes()
        before = h.journal()
        self.assertEqual(
            [r["kind"] for r, e in before if r["kind"] in {"lookup", "read", "test"}],
            ["lookup", "read"],
        )

        self.extend(h, "--background")
        wait = call([*h.base_cmd, "status", h.case.name, "--watch"])
        self.assertEqual(wait.returncode, 0, wait.stderr)
        first_after, second_after = h.status()["questions"]
        self.assertEqual(first_after, first)
        self.assertEqual(second_after["decision"]["kind"], "incident")
        self.assertEqual((h.case / "report-v1-before-extend.md").read_bytes(), report)
        after = h.journal()
        self.assertEqual(after[: len(before)], before)
        self.assertEqual({r["epoch"] for r, e in after}, {1})
        self.assertEqual(
            [r["kind"] for r, e in after if r["kind"] in {"lookup", "read", "test"}],
            ["lookup", "read", "test"],
        )
        self.assertFalse(any(r["q"] == first["id"] for r, e in after[len(before) :]))
        self.assertIn("уже использован", self.extend(h))
        self.assertEqual(h.journal(), after)

    def test_round_limit_is_extended_exactly_once_even_if_still_partial(self):
        h = self.harness(rounds=1)
        h.run()
        self.assertTrue(any(q["stop"] == "Исчерпан лимит раундов" for q in h.status()["questions"]))
        self.extend(h)
        self.assertEqual(h.status()["questions"][1]["status"], "частичный")
        after = h.journal()
        self.assertIn("уже использован", self.extend(h))
        self.assertEqual(h.journal(), after)

    def test_extension_reads_code_without_waiting_for_the_missing_cli(self):
        h = self.harness(
            rounds=1, checks_per_question=1, cli={"command": str(self.root / "missing")}
        )
        started = call(
            [*h.base_cmd, "run", "--ticket", str(h.ticket), "--hint", "Проверь subscription.py:2"]
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        before = h.journal()
        self.assertEqual([r["kind"] for r, e in before if r["q"] == "Q1"], ["search"])
        self.extend(h)
        after = h.journal()
        self.assertEqual(after[: len(before)], before)
        self.assertEqual([r["kind"] for r, e in after[len(before) :]], ["read"])
        self.assertIn("subscription.py:2", after[-1][1]["out"])
        self.assertEqual({r["epoch"] for r, e in after}, {1})
        self.assertEqual(h.status()["questions"][0]["status"], "частичный")

    def test_time_extension_respects_caps_and_other_reasons(self):
        c = Case(self.root / "partial", create=True)
        self.addCleanup(c.db.close)
        c.put("epoch", 3)
        c.put("status", "готово")
        c.put("deadline", 1)
        c.put("config", {"case_seconds": 200, "rounds": 27, "checks_per_question": 61})
        c.put("cli_unavailable", "ошибка CLI")
        (c.path / "report.md").write_text("Первый отчёт")
        q = {
            "id": "Q1",
            "round": 3,
            "stalls": 2,
            "status": "частичный",
            "stop": "Исчерпано время дела",
        }
        other = dict(q, id="Q2", stop="После смены маршрута новых результатов нет")
        c.save(dict(q, stop=other["stop"]))
        c.save(other)
        self.assertFalse(extend_budget(c))
        self.assertEqual(c.get("deadline"), 1)
        self.assertFalse((c.path / "report-v3-before-extend.md").exists())
        c.save(q)
        now = time.time()
        self.assertTrue(extend_budget(c))
        resumed, unchanged = c.questions()
        self.assertEqual(unchanged, other)
        self.assertEqual((resumed["status"], resumed["stalls"], resumed["round"]), ("открыт", 0, 3))
        self.assertNotIn("stop", resumed)
        self.assertEqual(c.get("epoch"), 3)
        self.assertGreaterEqual(c.get("deadline"), now + 200)
        self.assertEqual(
            c.get("config"), {"case_seconds": 200, "rounds": 40, "checks_per_question": 100}
        )
        self.assertTrue(c.get("cli_unavailable"))
